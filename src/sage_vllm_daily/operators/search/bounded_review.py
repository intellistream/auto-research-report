"""Bounded verification for the candidates the first screen could not settle.

Why this exists
---------------
The initial screen reads what the *search* response carried, and GitHub's search API caps
a body long before the author stops writing: on the 2026-11-03 capture the median body is
exactly 1200 characters — the cap — and the checklist that follows it is cut off. On that
material the screen can form a reading ("this looks like a documentation change") but it
cannot prove the scope of the change, so the gate that guards automatic exclusion refuses
to act on it. The measured consequence: 69 candidates in, 69 out, and 414 requests spent on
collection for pull requests the search page had already made uninteresting.

This module keeps the reading instead of discarding it — it is stored as ``likely``, not as
a decision — and buys the one thing that turns it into a decision: the pull request's own
body plus the list of files it actually touched, in one request pair.

* Both requests are served from the archive when this run (or a reused one) already has
  them, so a second pass over the same day costs no network.
* Both go through the collector, so they are budgeted, recorded and archived like every
  other response, and replay can re-check the quote a decision rests on.
* The decision is made by the *same* screen, with the *same* prompt and the *same*
  validation, on material that is strictly more informative. Nothing here loosens a rule,
  and nothing here converts "we could not tell" into an exclusion.

The material is the body followed by the changed-file listing, because the two claims are
inseparable: a body that says "docs only" next to a modified ``csrc/attention/*.cu`` is a
runtime change, and a runtime-sounding title next to ``docs/`` files only is not.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import httpx

from sage_vllm_daily.operators.search.screen_input import prepare
from sage_vllm_daily.retrieval.errors import CollectionError
from sage_vllm_daily.retrieval.github_normalize import (
    REVIEW_SEPARATOR,
    files_complete,
    files_document,
    read_body,
)

#: The body is the whole detail now, not the search-page excerpt, so it gets its own budget
#: on top of the file listing's rather than sharing one.
REVIEW_BODY_BUDGET = 14000

#: The listing is the evidence an exclusion rests on, so it gets the larger share: one line
#: per file costs about 85 characters, and a 4000-character budget cut the listing of a
#: 60-file documentation pull request in half. That truncation is what kept three
#: "irrelevant" readings from being confirmed on the first real run.
REVIEW_FILES_BUDGET = 12000

#: Beyond this many declared files the listing no longer fits the budget above, and a pull
#: request that large is not a candidate for silent exclusion anyway: it is kept, with the
#: reason recorded, instead of spending a dozen pages to prove what its size already implies.
MAX_DECLARED_FILES = 120

#: Rows per model call. Review rows carry a body *and* a listing, so fewer fit per call.
REVIEW_BATCH_ROWS = 4
REVIEW_BATCH_CHARS = 30000

#: Most severe first; a row's state is the worst state either half of its material has.
_SEVERITY = (
    "absent",
    "template_only",
    "budget_truncated",
    "source_truncated",
    "source_unknown",
    "unstructured",
    "complete",
)


@dataclass
class ReviewBudget:
    """What this stage may spend. Exhaustion leaves candidates unresolved, never excluded.

    ``max_candidates`` defaults to None: there is no count cap, because a count cap is a
    Top-N in disguise — it decides *which* candidates get checked by their position in a
    list. The real bound is the request and time budget, both of which are reported.

    ``requests`` counts **network requests actually issued**, read back from the recorder,
    not the number of logical operations the stage asked for. A file listing of 400 files is
    five pages, and a retry is another attempt; charging one per endpoint call understated
    the cost by the factor this stage exists to control. Cache hits are counted separately
    because they are free, and the run-level ``BudgetLedger`` remains the hard stop for both
    requests and elapsed time — this budget decides when to stop *starting* work, the ledger
    makes the request itself fail.
    """

    max_candidates: int | None = None
    max_requests: int = 400
    max_seconds: float = 900.0
    candidates: int = 0
    requests: int = 0
    cache_hits: int = 0
    started: float = field(default_factory=time.monotonic)
    exhausted: str | None = None

    def expired(self) -> bool:
        if time.monotonic() - self.started > self.max_seconds:
            self.exhausted = self.exhausted or "seconds"
            return True
        return False

    def may_start(self) -> bool:
        """Claim a slot for one candidate. True means the caller now owns it."""
        if self.max_candidates is not None and self.candidates >= self.max_candidates:
            self.exhausted = self.exhausted or "candidates"
            return False
        if self.expired():
            return False
        if self.requests >= self.max_requests:
            self.exhausted = self.exhausted or "requests"
            return False
        self.candidates += 1
        return True

    def spend_requests(self, count: int) -> bool:
        """Charge what was actually sent. False means the stage is over its budget.

        The charge happens after the fact because pagination decides how many pages a
        listing needs, and the honest number is the one in the archive. The caller stops
        starting new candidates on False; the candidate already in hand keeps its material
        and is judged, because the requests are already spent and dropping the answer would
        waste them.
        """
        if count <= 0:
            return not self.expired()
        if self.requests + count > self.max_requests:
            self.requests += count
            self.exhausted = self.exhausted or "requests"
            return False
        self.requests += count
        return not self.expired()


def needs_review(verdict) -> bool:
    """Which candidates are worth one more request pair.

    Two kinds qualify, and only two:

    * an exclusion the screen already believes but could not prove (``likely``) — the case
      that used to be silently kept while dragging a full fan-out behind it;
    * **any** ``uncertain`` answer that came from a real judgment.

    The second used to require the stated gap to match one of four fixed strings. The gap is
    free text in the model's own words (``缺少具体改动内容：shim 层修改了哪些函数``), so in
    practice nothing ever matched and the branch was dead: the first real run left six
    uncertain rows unreviewed, four of them closable by reading the pull request itself. A
    gap that material cannot close costs two requests and comes back uncertain, which is a
    much smaller error than never looking.

    A ``relevant`` answer passes, and a failed call produced no answer to confirm.
    """
    if verdict["verdict"] == "irrelevant":
        return verdict["outcome"] == "likely"
    if verdict["verdict"] == "uncertain":
        return verdict["outcome"] == "judged"
    return False


def split_record_id(record_id):
    _, _, tail = record_id.partition("github:pull:")
    repository, _, number = tail.rpartition(":")
    return repository, int(number)


def _segment(entry):
    return {
        "id": entry.segment_id,
        "kind": entry.kind,
        "text": entry.text,
        "start": entry.start,
        "end": entry.end,
        "sha256": entry.sha256,
    }


def _worst(left, right):
    return left if _SEVERITY.index(left) <= _SEVERITY.index(right) else right


def review_row(base, body, files, *, repository, complete):
    """The row the screen sees at verification, and the material it can prove.

    The two halves are prepared separately and then expressed in the coordinates of one
    document, so a citation stays a slice of text a reviewer can rebuild:
    ``body + REVIEW_SEPARATOR + files_document(files)``. File segments are re-identified
    with an ``f`` prefix because both halves number their own segments from one.
    """
    body_input = prepare(body, repository, budget=REVIEW_BODY_BUDGET, source_complete=True)
    listing = files_document(files)
    files_input = prepare(listing, repository, budget=REVIEW_FILES_BUDGET, source_complete=complete)
    offset = len(body or "") + len(REVIEW_SEPARATOR)
    segments = [_segment(entry) for entry in body_input.segments]
    for entry in files_input.segments:
        shifted = _segment(entry)
        shifted.update(
            id=f"f{entry.segment_id}", start=entry.start + offset, end=entry.end + offset
        )
        segments.append(shifted)
    state = _worst(body_input.material_state, files_input.material_state)
    if not complete:
        # A listing that does not cover every declared file cannot prove the scope, even when
        # the text of what it does list was selected without loss.
        state = _worst(state, "source_truncated")
    if not files_input.segments:
        state = _worst(state, "absent")
    return {
        "record_id": base["record_id"],
        "number": base["number"],
        "title": base["title"],
        "labels": base.get("labels", []),
        "date_scope": base.get("date_scope", {}),
        "material_state": state,
        "input_rule_version": "screen-input-v1+detail+files",
        "input_kind": "detail+files",
        "input_chars": sum(len(entry["text"]) for entry in segments),
        "segments": segments,
    }


def list_entries(directory, path, responses):
    """Every item of one archived list endpoint, in page order, deduplicated by page URL."""
    wanted = path.rstrip("/")
    seen, entries = set(), []
    for raw in responses:
        if raw.status_code != 200 or raw.error or raw.body_sha256 is None:
            continue
        if httpx.URL(str(raw.url)).path.rstrip("/") != wanted:
            continue
        if raw.response_id in seen:
            continue
        seen.add(raw.response_id)
        page = read_body(directory, raw)
        if isinstance(page, list):
            entries.extend(item for item in page if isinstance(item, dict))
    return entries


def _batches(rows):
    batch, size = [], 0
    for row in rows:
        cost = row.get("input_chars") or 0
        if batch and (len(batch) >= REVIEW_BATCH_ROWS or size + cost > REVIEW_BATCH_CHARS):
            yield batch
            batch, size = [], 0
        batch.append(row)
        size += cost
    if batch:
        yield batch


def _screen(screen, entries):
    """One batched pass over the review rows; returns decisions and what stayed open.

    The row that produced each decision travels with it: a receipt has to describe the
    material its own judgment saw, not the first screen's excerpt.
    """
    decided, still_open, materials = {}, [], {}
    by_id = {row["record_id"]: (verdict, row) for verdict, row in entries}
    for batch in _batches([row for _verdict, row in entries]):
        answers = screen(batch)
        for answer in answers:
            verdict, row = by_id[answer["record_id"]]
            if answer["outcome"] == "judged" and answer["verdict"] in {"relevant", "irrelevant"}:
                decided[verdict["record_id"]] = {**answer, "stage": "bounded_review", "attempt": 2}
                materials[verdict["record_id"]] = row
            else:
                still_open.append((answer, row))
    return decided, still_open, materials


def _settle(collector, start, budget):
    """Charge the requests the archive actually holds, and count the free ones separately.

    Reading the recorder is what makes ``requests`` true: a listing of 400 files is five
    pages, a retry is another attempt, and a response served from the reuse archive costs
    nothing at all. Counting the calls this function makes instead would miss all three.
    """
    fresh = collector.http.responses[start:]
    network = sum(1 for raw in fresh if raw.origin == "network")
    budget.cache_hits += len(fresh) - network
    return budget.spend_requests(network)


def _fetch(collector, directory, repository, number, budget):
    """Detail + file listing for one candidate. Returns ``(payload, files, error)``."""
    path = f"/repos/{repository}/pulls/{number}"
    start = len(collector.http.responses)
    files: list = []
    try:
        # The run-wide ledger remains authoritative; this narrower scope also stops
        # pagination/retries BEFORE they exceed the review stage's own budget.
        remaining_requests = max(0, budget.max_requests - budget.requests)
        remaining_seconds = max(0.0, budget.max_seconds - (time.monotonic() - budget.started))
        with collector.http.ledger.request_scope(
            max_requests=remaining_requests, max_seconds=remaining_seconds
        ):
            payload, _raw = collector.http.get(path, query_id=None, page_offset=0)
            if not isinstance(payload, dict):
                return None, None, "invalid_pr_shape"
            declared = payload.get("changed_files")
            if isinstance(declared, int) and declared > MAX_DECLARED_FILES:
                # An oversized file listing cannot prove the change is out of scope.
                return None, None, "scope_too_large"
            collector.lists(path + "/files")
            files = list_entries(directory, path + "/files", collector.http.responses)
    except Exception as error:  # noqa: BLE001 - a review fetch is never fatal to the plan
        if isinstance(error, CollectionError):
            if error.code == "request_budget":
                budget.exhausted = budget.exhausted or "requests"
            elif error.code in {"elapsed_budget", "retry_wait_budget"}:
                budget.exhausted = budget.exhausted or "seconds"
        return None, None, f"{type(error).__name__}:{error}"
    finally:
        _settle(collector, start, budget)
    return payload, files, None


def run_bounded_review(
    verdicts,
    rows_by_id,
    *,
    screen,
    collector,
    directory,
    budget,
    log=print,
):
    """Verify the likely exclusions and the closable gaps, in one pass.

    Returns ``(decided, materials, report)``. ``decided`` maps record id to the final verdict
    for every candidate this stage reached; everything else keeps its initial verdict
    untouched. A candidate whose material stayed incomplete comes back with its original
    reading and a receipt that says so: reviewed and still unresolved is a result, not a
    failure, and never an exclusion.
    """
    ordered = [verdict for verdict in verdicts if needs_review(verdict)]
    report = {
        "considered": len(ordered),
        "requests": 0,
        "cache_hits": 0,
        "logical_operations": 0,
        "documents": 0,
        "skipped": [],
        "errors": {},
        "exhausted": None,
    }

    entries = []
    for index, verdict in enumerate(ordered):
        if not budget.may_start():
            report["skipped"].extend(v["record_id"] for v in ordered[index:])
            break
        record_id = verdict["record_id"]
        repository, number = split_record_id(record_id)
        payload, files, error = _fetch(collector, directory, repository, number, budget)
        if error is not None:
            report["skipped"].append(record_id)
            report["errors"][record_id] = error
            continue
        body = payload.get("body")
        entries.append(
            (
                verdict,
                review_row(
                    rows_by_id[record_id],
                    body if isinstance(body, str) else "",
                    files,
                    repository=repository,
                    complete=files_complete(files, payload),
                ),
            )
        )

    decided: dict[str, dict] = {}
    materials: dict[str, dict] = {}
    if entries:
        report["documents"] = len(entries)
        step_decided, still_open, step_rows = _screen(screen, entries)
        decided.update(step_decided)
        materials.update(step_rows)
        excluded = sum(1 for v in step_decided.values() if v["verdict"] == "irrelevant")
        log(
            f"SearchEvents review: {len(step_decided)}/{len(entries)} decided on body+files, "
            f"{excluded} excluded",
            flush=True,
        )
    else:
        still_open = []

    # Anything still open *was* reviewed and resolved to "not yet". That is a result too: the
    # receipt must say which material was examined and why it was not enough, instead of
    # looking like a candidate nobody looked at twice.
    for answer, row in still_open:
        decided.setdefault(answer["record_id"], {**answer, "stage": "bounded_review", "attempt": 2})
        materials.setdefault(answer["record_id"], row)

    # `requests` is the network cost the run actually paid; `logical_operations` is how
    # many candidates the stage asked about, which is what a reader means by "reviewed".
    report["requests"] = budget.requests
    report["cache_hits"] = budget.cache_hits
    report["logical_operations"] = len(entries) + len(report["errors"])
    report["exhausted"] = budget.exhausted
    report["reviewed"] = len(decided)
    report["excluded"] = sum(1 for v in decided.values() if v["verdict"] == "irrelevant")
    report["kept_uncertain"] = sum(1 for v in decided.values() if v["verdict"] == "uncertain")
    report["reconfirmed_relevant"] = sum(
        1 for v in decided.values() if v["verdict"] == "relevant" and v["outcome"] == "judged"
    )
    return decided, materials, report
