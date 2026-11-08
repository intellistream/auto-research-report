"""Bounded, on-demand re-decision for candidates whose first screen ran out of material.

Why this exists
---------------
The initial screen only has the body GitHub returned in the *search* response, and nothing in
that response says whether the body is whole. `proven_source()` therefore reports
``source_unknown`` for every candidate on a fresh day, and the screening gate correctly
refuses to exclude anything on material it cannot vouch for. The consequence is not subtle:
on the captured 2026-11-03 vLLM day all 69 candidates are ``source_unknown``, so even a
screen that answers "irrelevant" for every one of them excludes none, and the collection then
pays for 69 details and 345 fan-out requests.

This module spends a bounded amount of work on exactly the candidates the first screen could
not decide, so that a real exclusion rests on material that can be proved:

* **L1** the detail is already archived (this run or a reused one) — zero network;
* **L2** otherwise one ``GET /repos/{r}/pulls/{n}``, through the collector, so it is
  budgeted, recorded and archived like every other response;
* **L3** when the detail body still cannot settle it, one ``/pulls/{n}/files`` listing to see
  what the change actually touches.

Nothing here decides on its own. It hands rows back to the same screen, with the same prompt
and the same validation, so a review decision is a judgment about better material rather than
a second, looser filter. A candidate that is still unclear afterwards stays unclear: this
stage never converts an unverified answer into an exclusion.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import httpx

from sage_vllm_daily.operators.search.screen_input import prepare
from sage_vllm_daily.retrieval.github_normalize import (
    files_complete,
    files_document,
    read_body,
)

#: Gaps the review can plausibly close by fetching more of the same pull request. A model
#: failure is deliberately absent: spending requests cannot fix a call that did not return.
REVIEWABLE_GAPS = frozenset(
    {
        "material_incomplete_for_exclusion",
        "material_gap_unspecified",
        "object_action_missing",
        "exclusion_without_citation",
    }
)

#: The review reads a whole body, so its input budget is larger than the initial excerpt's.
REVIEW_INPUT_BUDGET = 8000

#: Rows per model call. The review rows are much larger than the initial ones, so the batch
#: is smaller than the initial screen's 20 even before the character budget applies.
REVIEW_BATCH_ROWS = 6
REVIEW_BATCH_CHARS = 48000


@dataclass
class ReviewBudget:
    """What this stage may spend. Exhaustion leaves candidates unresolved, never excluded."""

    max_candidates: int = 40
    max_requests: int = 60
    max_seconds: float = 180.0
    candidates: int = 0
    requests: int = 0
    started: float = field(default_factory=time.monotonic)
    exhausted: str | None = None

    def may_start(self) -> bool:
        """Claim a slot for one candidate. True means the caller now owns it."""
        if self.candidates >= self.max_candidates:
            self.exhausted = self.exhausted or "candidates"
            return False
        if time.monotonic() - self.started > self.max_seconds:
            self.exhausted = self.exhausted or "seconds"
            return False
        self.candidates += 1
        return True

    def spend_request(self) -> bool:
        if self.requests >= self.max_requests:
            self.exhausted = self.exhausted or "requests"
            return False
        self.requests += 1
        return True


def needs_review(verdict) -> bool:
    """Only a judgment that ran but ran out of material is worth another request.

    A relevant answer already passes, a failed one produced no answer at all, and a verified
    exclusion does not need revisiting. Only `uncertain` gaps that more material can close
    qualify.
    """
    if verdict["verdict"] != "uncertain" or verdict["outcome"] != "judged":
        return False
    return verdict.get("gap") in REVIEWABLE_GAPS


def split_record_id(record_id):
    _, _, tail = record_id.partition("github:pull:")
    repository, _, number = tail.rpartition(":")
    return repository, int(number)


def _segments(screened):
    return [
        {
            "id": segment.segment_id,
            "kind": segment.kind,
            "text": segment.text,
            "start": segment.start,
            "end": segment.end,
            "sha256": segment.sha256,
        }
        for segment in screened.segments
    ]


def review_row(base, document, *, repository, material, complete, budget=REVIEW_INPUT_BUDGET):
    """The row the screen sees at this step, carrying what the material can prove.

    ``input_rule_version`` records the material so replay knows where to look for the quote:
    ``screen-input-v1+detail`` is a pull-request body, ``+files`` is a file listing.
    """
    screened = prepare(document, repository, budget=budget, source_complete=complete)
    return {
        "record_id": base["record_id"],
        "number": base["number"],
        "title": base["title"],
        "labels": base.get("labels", []),
        "date_scope": base.get("date_scope", {}),
        "material_state": screened.material_state,
        "input_rule_version": f"{screened.rule_version}+{material}",
        "input_kind": material,
        "input_chars": screened.selected_chars,
        "segments": _segments(screened),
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


def _screen(screen, entries, *, step):
    """One batched call per group; returns the decided verdicts and what is still open.

    The row that produced each decision travels with it: a receipt has to describe the
    material its own judgment saw, not the first screen's excerpt.
    """
    decided, still_open, materials = {}, [], {}
    by_id = {row["record_id"]: (verdict, payload, row) for verdict, payload, row in entries}
    rows = [row for _verdict, _payload, row in entries]
    for batch in _batches(rows):
        answers = screen(batch)
        for answer in answers:
            verdict, payload, row = by_id[answer["record_id"]]
            if answer["outcome"] == "judged" and answer["verdict"] in {"relevant", "irrelevant"}:
                decided[verdict["record_id"]] = {
                    **answer,
                    "stage": "bounded_review",
                    "attempt": 2 if step == "detail" else 3,
                }
                materials[verdict["record_id"]] = row
            else:
                still_open.append((answer, payload, row))
    return decided, still_open, materials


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
    """Re-decide the undecided, in at most two batched steps.

    Returns ``(updates, report)``. ``updates`` maps record id to the final verdict for every
    candidate this stage reached; everything else keeps its initial verdict untouched.
    """
    ordered = [verdict for verdict in verdicts if needs_review(verdict)]
    report = {
        "considered": len(ordered),
        "requests": 0,
        "steps": {"detail": 0, "files": 0},
        "skipped": [],
        "errors": {},
        "exhausted": None,
    }

    first = []
    for index, verdict in enumerate(ordered):
        if not budget.may_start():
            report["skipped"].extend(v["record_id"] for v in ordered[index:])
            break
        record_id = verdict["record_id"]
        repository, number = split_record_id(record_id)
        if not budget.spend_request():
            report["skipped"].append(record_id)
            continue
        try:
            payload, _raw = collector.http.get(
                f"/repos/{repository}/pulls/{number}", query_id=None, page_offset=0
            )
            if not isinstance(payload, dict):
                raise ValueError("invalid_pr_shape")
        except Exception as error:  # noqa: BLE001 - a review fetch is never fatal to the plan
            report["skipped"].append(record_id)
            report["errors"][record_id] = f"{type(error).__name__}:{error}"
            continue
        body = payload.get("body")
        first.append(
            (
                verdict,
                payload,
                review_row(
                    rows_by_id[record_id],
                    body if isinstance(body, str) else "",
                    repository=repository,
                    material="detail",
                    complete=True,
                ),
            )
        )

    decided: dict[str, dict] = {}
    materials: dict[str, dict] = {}
    if first:
        report["steps"]["detail"] = len(first)
        step_decided, still_open, step_rows = _screen(screen, first, step="detail")
        decided.update(step_decided)
        materials.update(step_rows)
        log(f"SearchEvents review: detail {len(step_decided)}/{len(first)} decided", flush=True)
    else:
        still_open = []

    if still_open:
        second = []
        for verdict, payload, row in still_open:
            repository, number = split_record_id(verdict["record_id"])
            if not budget.spend_request():
                report["skipped"].append(verdict["record_id"])
                continue
            path = f"/repos/{repository}/pulls/{number}/files"
            try:
                collector.lists(path)
            except Exception as error:  # noqa: BLE001
                report["skipped"].append(verdict["record_id"])
                report["errors"][verdict["record_id"]] = f"{type(error).__name__}:{error}"
                continue
            files = list_entries(directory, path, collector.http.responses)
            second.append(
                (
                    verdict,
                    payload,
                    review_row(
                        row,
                        files_document(files),
                        repository=repository,
                        material="files",
                        complete=files_complete(files, payload),
                    ),
                )
            )
        if second:
            report["steps"]["files"] = len(second)
            step_decided, still_open, step_rows = _screen(screen, second, step="files")
            decided.update(step_decided)
            materials.update(step_rows)
            log(f"SearchEvents review: files {len(step_decided)}/{len(second)} decided", flush=True)

    # Anything still open after the last step *was* reviewed and resolved to "not yet".
    # That is a result too: the receipt must say which material was examined and why it was
    # not enough, instead of looking like a candidate nobody looked at twice.
    for answer, _payload, row in still_open:
        decided.setdefault(
            answer["record_id"],
            {
                **answer,
                "stage": "bounded_review",
                "attempt": 3 if row.get("input_kind") == "files" else 2,
            },
        )
        materials.setdefault(answer["record_id"], row)

    report["requests"] = budget.requests
    report["exhausted"] = budget.exhausted
    report["reviewed"] = len(decided)
    report["excluded"] = sum(1 for v in decided.values() if v["verdict"] == "irrelevant")
    report["kept_uncertain"] = sum(1 for v in decided.values() if v["verdict"] == "uncertain")
    return decided, materials, report
