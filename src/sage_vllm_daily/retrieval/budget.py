"""One sequential run owns one ledger; every adapter/retry/cache read uses it."""

import time
from collections import defaultdict
from contextlib import contextmanager

from sage_vllm_daily.retrieval.errors import CollectionError


class BudgetLedger:
    def __init__(self, budget, *, clock=time.monotonic, sleep=time.sleep):
        self.budget, self.clock, self.sleep = budget, clock, sleep
        self.deadline = clock() + budget.max_elapsed_seconds
        self.counts = defaultdict(int)
        self.last_request = {}
        self.identities = set()
        self.sequence = defaultdict(int)
        self._scoped_request_cap = None
        self._scoped_deadline = None

    @contextmanager
    def request_scope(self, *, max_requests: int, max_seconds: float):
        """Temporarily hard-limit each network attempt, including pages and retries.

        A scoped limit is local to the sequential collection stage. It never changes
        the request's declared run-wide budget and is restored on every exit path.
        Cache hits do not invoke ``before_request`` and consume no request slot.
        """
        if self._scoped_request_cap is not None:
            raise RuntimeError("Nested network request scopes are unsupported")
        if max_requests < 0 or max_seconds < 0:
            raise ValueError("Negative scoped request budget")
        self._scoped_request_cap = self.counts["request"] + max_requests
        self._scoped_deadline = self.clock() + max_seconds
        try:
            yield
        finally:
            self._scoped_request_cap = None
            self._scoped_deadline = None

    def next_id(self, source, kind):
        self.sequence[source, kind] += 1
        return f"{source}:{kind}:{self.sequence[source, kind]:06d}"

    def remaining_seconds(self):
        deadline = self.deadline
        if self._scoped_deadline is not None:
            deadline = min(deadline, self._scoped_deadline)
        return max(0.0, deadline - self.clock())

    def check_time(self):
        if self.remaining_seconds() <= 0:
            raise CollectionError("elapsed_budget")

    def _charge(self, name, limit, amount=1):
        self.check_time()
        if amount < 0:
            raise ValueError("Negative budget charge")
        if self.counts[name] + amount > limit:
            raise CollectionError(f"{name}_budget")
        self.counts[name] += amount

    def before_request(self, source, *, minimum_interval=0.0, retry_delay=0.0):
        """Call before EVERY actual network attempt, including failed retries."""
        self.check_time()
        if self.counts["request"] >= self.budget.max_requests:
            raise CollectionError("request_budget")
        if (
            self._scoped_request_cap is not None
            and self.counts["request"] >= self._scoped_request_cap
        ):
            raise CollectionError("request_budget")
        previous = self.last_request.get(source)
        pacing = 0.0 if previous is None else previous + minimum_interval - self.clock()
        delay = max(0.0, pacing, retry_delay)
        if delay >= self.remaining_seconds():
            raise CollectionError("retry_wait_budget")
        if delay:
            self.sleep(delay)
        self._charge("request", self.budget.max_requests)
        self.last_request[source] = self.clock()

    def reserve_page(self):
        # Reserve once per logical page BEFORE requesting it, not per retry.
        self._charge("page", self.budget.max_pages)

    def reserve_split(self):
        self._charge("query_split", self.budget.max_query_splits)

    def remaining_bytes(self):
        return max(0, self.budget.max_raw_bytes - self.counts["raw_byte"])

    def consume_bytes(self, amount):
        # The transport must stream and cap the chunk at remaining_bytes().
        self._charge("raw_byte", self.budget.max_raw_bytes, amount)

    def consume_received_bytes(self, amount):
        """Account bytes already received, even if the deadline just expired.

        The network transports retain a capped prefix before checking time.
        An elapsed budget stops subsequent work, but cannot erase bytes that
        have already arrived and will be written to the archive.
        """
        if amount < 0:
            raise ValueError("Negative budget charge")
        if amount > self.remaining_bytes():
            raise CollectionError("raw_byte_budget")
        self.counts["raw_byte"] += amount

    def reserve_record(self, record_id):
        if record_id in self.identities:
            return False
        self._charge("record", self.budget.max_records)
        self.identities.add(record_id)
        return True

    def snapshot(self):
        return {
            "requests": self.counts["request"],
            "pages_reserved": self.counts["page"],
            "raw_bytes": self.counts["raw_byte"],
            "unique_records": self.counts["record"],
            "query_splits": self.counts["query_split"],
        }
