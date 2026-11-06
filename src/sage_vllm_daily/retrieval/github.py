"""Search discovery plus bounded REST evidence retrieval; no relevance filtering."""

import time
from collections import defaultdict, deque
from datetime import timedelta, timezone
from types import SimpleNamespace

import httpx

from sage_vllm_daily.github_urls import base_repository_id
from sage_vllm_daily.retrieval.contracts import QueryTrace
from sage_vllm_daily.retrieval.dispatch import collect_sources
from sage_vllm_daily.retrieval.github_normalize import (
    merged_in_window,
    normalize,
    scan_candidates,
)
from sage_vllm_daily.retrieval.http import ArchivedHTTP, CollectionError, next_link, utcnow
from sage_vllm_daily.retrieval.relevance import RULE_VERSION, gate_decision

LIMITATIONS = [
    "complete means the declared request plan completed, not exhaustive historical GitHub coverage.",
    "Search indexing delays and mutable paginated data can omit records; deleted objects cannot be recovered.",
    "PR body, comments, labels and status are captured state; historical text is not reconstructed.",
    "Commit dates are not PR push times; force-pushed-away commits may be absent.",
    "Latest updated/closed timestamps do not enumerate all earlier edits or close/reopen transitions.",
    "Patch text is archived only when archive_pull_files is set; GitHub exposes per-file patch fragments that may be truncated, and an absent patch cannot distinguish binary files from size limits.",
]


class GitHubCollector:
    """GitHub adapter bound to one SourceSession; it never owns the run budget."""

    def __init__(self, session, *, client: httpx.Client, now=utcnow, sleep=time.sleep):
        self.session = session
        self.request = session.request
        self.root = session.root
        self.ledger = session.ledger
        self.started = session.started_at
        self.queries = session.queries
        self.http = ArchivedHTTP(
            session.request,
            session.root,
            client=client,
            ledger=session.ledger,
            recorder=session.recorder,
            now=now,
            sleep=sleep,
        )

    def view(self):
        """Projection handed to GitHub-only normalization."""
        return SimpleNamespace(
            request=self.request,
            queries=self.queries,
            raw_responses=self.http.responses,
            failures=self.session.failures,
        )

    def page(self, path, params=None, *, query_id=None, offset=None):
        # One reservation per logical page, before the request; retries do not add pages.
        self.ledger.reserve_page()
        return self.http.get(path, params, query_id=query_id, page_offset=offset)

    def search(self, repository, qualifier, start, end, parent=None):
        trace = QueryTrace(
            query_id=self.ledger.next_id("github", "query"),
            repository=repository,
            qualifier=qualifier,
            start=start,
            end_exclusive=end,
            parent_id=parent,
        )
        self.queries.append(trace)

        def stamp(value):
            return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        query = f"repo:{repository} is:pr is:merged merged:>={stamp(start)} merged:<{stamp(end)}"
        target, params = (
            "/search/issues",
            {"q": query, "per_page": 100, "sort": "created", "order": "asc"},
        )
        seen_links, seen_items = set(), set()
        try:
            while target:
                if target in seen_links:
                    raise CollectionError("pagination_cycle")
                seen_links.add(target)
                payload, raw = self.page(
                    target, params, query_id=trace.query_id, offset=trace.pages
                )
                trace.response_ids.append(raw.response_id)
                trace.pages += 1
                if (
                    not isinstance(payload, dict)
                    or not isinstance(payload.get("total_count"), int)
                    or not isinstance(payload.get("incomplete_results"), bool)
                    or not isinstance(payload.get("items"), list)
                ):
                    raise CollectionError("invalid_search_shape", raw.response_id)
                count = payload["total_count"]
                if trace.total_count is not None and trace.total_count != count:
                    raise CollectionError("search_count_changed", raw.response_id)
                trace.total_count = count
                trace.incomplete_results |= payload["incomplete_results"]
                trace.fetched += len(payload["items"])
                for item in payload["items"]:
                    if not isinstance(item, dict) or not isinstance(item.get("number"), int):
                        raise CollectionError("invalid_search_item", raw.response_id)
                    seen_items.add(item["number"])
                if count > 1000 or trace.incomplete_results:
                    seconds = int((end - start).total_seconds())
                    if seconds < 2:
                        raise CollectionError("search_truncated", raw.response_id)
                    try:
                        self.ledger.reserve_split()
                    except CollectionError:
                        raise CollectionError("search_truncated", raw.response_id) from None
                    middle = start + timedelta(seconds=seconds // 2)
                    trace.status = "split"
                    self.search(repository, qualifier, start, middle, trace.query_id)
                    self.search(repository, qualifier, middle, end, trace.query_id)
                    return
                target, params = next_link(raw, "/search/issues"), None
            if len(seen_items) != trace.total_count:
                raise CollectionError("search_count_mismatch")
            trace.status = "complete"
        except CollectionError as exc:
            trace.status = "partial"
            self.session.fail(trace.query_id, exc)

    def lists(self, path, *, query_id=None, repository_id=None):
        target, params, seen = path, {"per_page": 100}, set()
        count = 0
        index = 0
        while target:
            if target in seen:
                raise CollectionError("pagination_cycle")
            seen.add(target)
            payload, raw = self.page(target, params, query_id=query_id, offset=index)
            if not isinstance(payload, list):
                raise CollectionError("invalid_list_shape", raw.response_id)
            count += len(payload)
            index += 1
            if path.endswith("/commits") and count >= 250:
                raise CollectionError("commit_history_limit", raw.response_id)
            target, params = next_link(raw, path, repository_id=repository_id), None

    def _completed_roots(self):
        """A search root counts only when its whole split tree completed."""
        by_id = {query.query_id: query for query in self.queries}
        children = defaultdict(list)
        for query in self.queries:
            if query.parent_id is not None:
                children[query.parent_id].append(query.query_id)

        def done(query_id, seen=()):
            if query_id in seen:
                return False
            query = by_id[query_id]
            if query.status == "complete":
                return True
            if query.status != "split":
                return False
            kids = children.get(query_id, ())
            return bool(kids) and all(done(kid, (*seen, query_id)) for kid in kids)

        return sum(1 for query in self.queries if query.parent_id is None and done(query.query_id))

    def run(self):
        window = self.request.window
        start = window.start.astimezone(timezone.utc).replace(microsecond=0)
        end = window.end_exclusive.astimezone(timezone.utc)
        if end.microsecond:
            end = end.replace(microsecond=0) + timedelta(seconds=1)
        for repository in self.session.source.repositories:
            self.search(repository, "merged", start, end)

        candidates, items = scan_candidates(self.view(), self.root)
        # Every candidate costs one detail request, because the search qualifier is only
        # discovery: `merged_at` on the detail is what admits a pull request. That one
        # request is spent before the gate, so the gate saves the fan-out, not the detail.
        ordered = _interleaved(candidates)
        skipped = {}
        out_of_window = 0
        exhausted = False
        for index, (repository, number) in enumerate(ordered):
            scope = f"github:pull:{repository}:{number}"
            if exhausted:
                continue
            path = f"/repos/{repository}/pulls/{number}"
            try:
                payload, raw = self.http.get(path, query_id=None, page_offset=0)
                if not isinstance(payload, dict):
                    raise CollectionError("invalid_pr_shape", raw.response_id)
            except CollectionError as exc:
                self.session.fail(scope, exc)
                continue
            if payload.get("number") != number:
                continue  # normalizer records the identity mismatch as a failure
            try:
                in_window = merged_in_window(payload, window)
            except ValueError:
                continue  # normalizer records invalid merged_at with its raw response
            if not in_window:
                out_of_window += 1
                continue
            decision = gate_decision(self.request, items[(repository, number)])
            if decision:
                skipped[(repository, number)] = decision
                continue
            try:
                self.ledger.reserve_record(scope)
            except CollectionError as exc:
                self.session.fail(
                    f"github:pulls:remaining:{len(ordered) - index}",
                    CollectionError(exc.code, raw.response_id),
                )
                exhausted = True
                continue
            endpoints = [
                f"/repos/{repository}/issues/{number}/timeline",
                f"/repos/{repository}/issues/{number}/comments",
                path + "/reviews",
                path + "/comments",
                path + "/commits",
            ]
            if self.session.source.archive_pull_files:
                endpoints.append(path + "/files")
            for endpoint in endpoints:
                try:
                    self.lists(endpoint, repository_id=base_repository_id(payload, repository))
                except CollectionError as exc:
                    self.session.fail(scope + ":" + endpoint.rsplit("/", 1)[-1], exc)

        records, events, materials, discoveries, failures = normalize(self.view(), self.root)
        self.session.raw_responses = [
            raw for raw in self.http.responses if raw.source_type == "github"
        ]
        self.session.records = records
        self.session.events = events
        self.session.materials = materials
        self.session.discoveries = discoveries
        self.session.failures.extend(failures)
        self.session.coverage_limitations.extend(LIMITATIONS)
        if self.session.source.discovery_mode == "merged_window":
            self.session.coverage_limitations.append(
                "Discovery covers pull requests merged inside the reporting window only; "
                "same-day comments, reviews and commits on unmerged or earlier-merged pull "
                "requests are out of scope, so `complete` does not mean the repository was quiet."
            )
        if out_of_window:
            self.session.coverage_limitations.append(
                f"{out_of_window} search candidates were excluded after their detail showed "
                "a merged_at outside the window; the search qualifier is discovery, the "
                "detail timestamp is the authority."
            )
        if skipped:
            self.session.coverage_limitations.append(
                f"Performance profile skipped {len(skipped)} of {len(candidates)} merged "
                f"candidates before the deep fan-out (rule {RULE_VERSION}); each skip records "
                "its reason in discoveries.jsonl, and `complete` covers that gated scope, "
                "not every merge in the repository."
            )
        self.session.authentication_mode = self.http.authentication_mode
        self.session.completed_scopes = self._completed_roots()


def _interleaved(candidates):
    """Round-robin across repositories, newest pull request first inside each.

    Deterministic on purpose: budget exhaustion has to fall on the same candidates on
    every run of the same archive, or replay cannot reconstruct what was reserved.
    """
    queues = {
        repository: deque(
            sorted((key for key in candidates if key[0] == repository), key=lambda k: -k[1])
        )
        for repository in sorted({key[0] for key in candidates})
    }
    ordered = []
    while any(queues.values()):
        for queue in queues.values():
            if queue:
                ordered.append(queue.popleft())
    return ordered


def make_github_adapter(*, client=None, now=utcnow, sleep=time.sleep):
    """Bind a GitHub adapter; the caller keeps ownership of an injected client."""

    def run(session):
        own_client = client is None
        http_client = client or httpx.Client()
        try:
            GitHubCollector(session, client=http_client, now=now, sleep=sleep).run()
        finally:
            if own_client:
                http_client.close()

    return run


def collect_github(request, root, *, client=None, now=utcnow, sleep=time.sleep):
    """Single-source compatibility entry point; it shares one global ledger."""
    started = now()
    if request.window.end_exclusive > started:
        raise ValueError("Window must end before collection starts")
    return collect_sources(
        request,
        root,
        adapters={"github": make_github_adapter(client=client, now=now, sleep=sleep)},
        now=now,
    )
