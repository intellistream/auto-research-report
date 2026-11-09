"""One auditable row per unique search candidate, derived from archived bytes.

Why this module exists
----------------------
Discovery used to end in two places that could not be reconciled: `scan_candidates`
returned a set of admitted pull requests and a *count* of the ones its search page dated
outside the window, and everything else lived in `discoveries.jsonl`, which only has rows
for candidates that reached the fan-out. A candidate the search page excluded, or one whose
detail was never fetched, left no row at all — so "the cohort is complete" and "every
candidate is accounted for" could not both be checked from the archive.

The ledger is the third thing: every unique `(repository, number)` any admitted search page
mentioned, with

* **where it came from** — the queries and response ids that reported it;
* **what the index said** about its merge time (`index_date`), which is an observation;
* **what the detail proved** (`detail_date`), which is the authority;
* **what screening decided** (a receipt, or `not_screened`);
* **whether the candidate filter kept it** (`policy`), and **what failed** if anything did.

Two axes, one state
-------------------
`index_date` and `detail_date` are separate fields on purpose: `index_only_in` means "the
search page said inside the window and no detail was ever read". It is *not* a confirmed
merge, and `date_state` says so. Only `confirmed_in` — a detail timestamp inside the window
— may be reported as merged.

`draft`/`disposition` is the single current business state, derived from those axes by
`disposition_of`. It is re-derived and compared inside the model validator, so a row whose
axes do not support its disposition cannot exist, let alone be replayed.

Persistence
-----------
The ledger is a pure function of `(CollectionBundle, archive root)`. `save_collection`
writes it as `candidates.jsonl` *before* the manifest is hashed, so the file is covered by
the archive's own integrity check; `replay_collection` re-derives it and compares. That is
what makes the ledger auditable without a temporary working directory: the evidence it is
derived from — search pages, details, receipts, failures — is all inside the archive.

Scope
-----
The ledger is defined for the daily report's `merged` protocol, where the business date
question is "did this pull request merge inside the window". An `activity` archive gets an
empty ledger with a note; inventing a merge-date state for a scope that does not make that
claim would be worse than saying nothing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

import httpx
from pydantic import AwareDatetime, Field, HttpUrl, model_validator

from sage_vllm_daily.contracts.base import Contract
from sage_vllm_daily.retrieval.contracts import CollectionBundle, QueryTrace, Window
from sage_vllm_daily.retrieval.github_normalize import (
    ADMITTED,
    OUTSIDE,
    announced_scope,
    detail_verdict,
    merge_time,
    timestamp,
)

LEDGER_VERSION = "candidate-ledger-v1"

DATE_STATES = (
    "confirmed_in",
    "confirmed_out",
    "index_only_in",
    "index_only_out",
    "unresolved",
)
DISPOSITIONS = (
    "confirmed_out",
    "index_out_unverified",
    "failed",
    "screened_out",
    "budget_stopped",
    "retained",
    "not_screened",
    "date_unconfirmed",
)
SCREENING = ("not_screened", "relevant", "uncertain", "irrelevant")

DateState = Literal[
    "confirmed_in", "confirmed_out", "index_only_in", "index_only_out", "unresolved"
]
Disposition = Literal[
    "confirmed_out",
    "index_out_unverified",
    "failed",
    "screened_out",
    "budget_stopped",
    "retained",
    "not_screened",
    "date_unconfirmed",
]
IndexDate = Literal["in", "out", "unknown"]
DetailDate = Literal["in", "out", "unmerged", "invalid", "absent"]


def date_state_of(index_date: str, detail_date: str) -> DateState:
    """The merge-date verdict: detail wins, and an index observation never confirms one."""
    if detail_date == "in":
        return "confirmed_in"
    if detail_date == "out":
        return "confirmed_out"
    if detail_date == "absent":
        if index_date == "in":
            return "index_only_in"
        if index_date == "out":
            return "index_only_out"
    return "unresolved"


def disposition_of(
    date_state: str,
    screening: str,
    policy: str,
    failure: str | None,
    *,
    detail_date: str = "absent",
    budget_stopped: bool = False,
) -> Disposition:
    """The single current state of a candidate, in the order the report cares about.

    Ordering rationale, one line each:

    * `confirmed_out` first: a detail-proven exclusion is the strongest statement.
    * `index_out_unverified` second, and *distinct* from it: the search page said outside
      and nobody checked. Collapsing the two would turn an observation into a proof.
    * `failed` before screening: a candidate whose detail failed did not reach analysis,
      whatever the screen said about its title.
    * `screened_out` reflects the collector's actual policy exclusion, never a failed
      model answer that happened to say `irrelevant`.
    * `budget_stopped` means the run never finished this candidate — the one state that is
      neither a verdict nor a failure.
    * `retained` does not require `confirmed_in`: a retained candidate that is index-only
      must still be resolved before analysis, and the analysis gate reads `date_state`.
    * `not_screened` needs a confirmed date, otherwise the last row applies.
    """
    if date_state == "confirmed_out":
        return "confirmed_out"
    if date_state == "index_only_out":
        return "index_out_unverified"
    if failure is not None:
        return "failed"
    if policy == "excluded":
        return "screened_out"
    if budget_stopped:
        return "budget_stopped"
    if policy == "selected" or screening in ("relevant", "uncertain"):
        return "retained"
    if date_state == "confirmed_in" and detail_date in ("in", "out"):
        return "not_screened"
    return "date_unconfirmed"


class CandidateEntry(Contract):
    """One unique search candidate and everything the archive knows about it."""

    record_id: str = Field(pattern=r"^github:pull:[^:]+/[^:]+:\d+$")
    repository: str
    number: int = Field(gt=0)
    title: str | None = None
    url: HttpUrl
    query_ids: list[str] = Field(default_factory=list)
    index_response_ids: list[str] = Field(default_factory=list)

    # The index observation. `index_merged_at` is what the search page said; it may be
    # stale, absent, or contradicted by the detail below.
    index_date: IndexDate
    index_merged_at: AwareDatetime | None = None
    # Two search hits disagreeing about the merge time. Not an error: the index lags.
    index_conflict: bool = False

    # The authority. `absent` means no detail response was archived at all.
    detail_date: DetailDate = "absent"
    detail_merged_at: AwareDatetime | None = None
    detail_response_id: str | None = None
    # The index and the detail disagree about whether the merge is in the window.
    date_conflict: bool = False

    screening: Literal["not_screened", "relevant", "uncertain", "irrelevant"] = "not_screened"
    policy: Literal["none", "selected", "excluded"] = "none"
    failure: str | None = None
    failure_response_id: str | None = None
    # The run stopped on its record budget before this candidate's detail was requested.
    budget_stopped: bool = False

    date_state: DateState
    disposition: Disposition

    @model_validator(mode="after")
    def derived_fields_agree(self):
        expected_date = date_state_of(self.index_date, self.detail_date)
        if self.date_state != expected_date:
            raise ValueError(
                f"date_state {self.date_state} disagrees with its axes ({expected_date})"
            )
        expected = disposition_of(
            self.date_state,
            self.screening,
            self.policy,
            self.failure,
            detail_date=self.detail_date,
            budget_stopped=self.budget_stopped,
        )
        if self.disposition != expected:
            raise ValueError(f"disposition {self.disposition} disagrees with its axes ({expected})")
        if self.record_id != f"github:pull:{self.repository}:{self.number}":
            raise ValueError("record_id must match repository and number")
        return self


class CandidateLedger(Contract):
    """A closed, conserved view over the candidates of one collection."""

    version: Literal["candidate-ledger-v1"] = LEDGER_VERSION
    scope: Literal["merged", "activity"] = "merged"
    window: Window
    entries: list[CandidateEntry] = Field(default_factory=list)
    date_states: dict[str, int] = Field(default_factory=dict)
    dispositions: dict[str, int] = Field(default_factory=dict)
    screening: dict[str, int] = Field(default_factory=dict)
    #: False when discovery itself is incomplete: a failed page, an unreadable response.
    discovery_complete: bool = False
    unreadable_responses: list[str] = Field(default_factory=list)
    budget_truncated: bool = False
    notes: list[str] = Field(default_factory=list)

    def entries_with(self, disposition: str) -> list[CandidateEntry]:
        return [entry for entry in self.entries if entry.disposition == disposition]

    @property
    def conservation(self) -> dict[str, bool]:
        """The three axes must each partition the candidate set. Checked at validation."""
        return {
            "date_states": sum(self.date_states.values()) == len(self.entries),
            "dispositions": sum(self.dispositions.values()) == len(self.entries),
            "screening": sum(self.screening.values()) == len(self.entries),
        }

    @model_validator(mode="after")
    def conserved(self):
        if len({entry.record_id for entry in self.entries}) != len(self.entries):
            raise ValueError("Duplicate candidate in ledger")
        for axis, expected in (
            ("date_states", DATE_STATES),
            ("dispositions", DISPOSITIONS),
            ("screening", SCREENING),
        ):
            counts = getattr(self, axis)
            if tuple(counts) != expected:
                raise ValueError(f"{axis} keys must be the closed set, in order")
            if sum(counts.values()) != len(self.entries):
                raise ValueError(f"{axis} does not account for every candidate")
        for entry in self.entries:
            if self.date_states[entry.date_state] < 1:
                raise ValueError("entry date_state has no count")
        if not all(self.conservation.values()):
            raise ValueError("Ledger counts do not conserve")
        return self


def _counts(values, closed) -> dict[str, int]:
    materialised = list(values)
    return {key: sum(1 for value in materialised if value == key) for key in closed}


def _read(root: Path, raw) -> object | None:
    """Read an archived response body, or None when it is absent or unparseable."""
    if raw is None or not raw.body_sha256:
        return None
    path = Path(root) / "raw/sha256" / f"{raw.body_sha256}.json"
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None


def _review_document(root: Path, receipt, detail_raws, by_path, repository):
    """Rebuild the exact text a review decision cited, or None when it is not archived."""
    from sage_vllm_daily.retrieval.github_normalize import combined_document, files_document

    rule = receipt.input_rule_version or ""
    _, _, number = receipt.record_id.rpartition(":")
    entries, listing = [], None
    if rule.endswith("+files"):
        pages = by_path.get(f"/repos/{repository}/pulls/{number}/files", [])
        for raw in pages:
            payload = _read(root, raw)
            if isinstance(payload, list):
                entries.extend(item for item in payload if isinstance(item, dict))
        listing = files_document(entries) if entries else None
    if rule.endswith("+detail+files"):
        # Verification reads the body and the listing as one document, so the citation is
        # an offset into that concatenation. Rebuilding either half alone would put the
        # quote in the wrong place — a mismatch, not a moved file.
        if not detail_raws or listing is None:
            return None
        payload = _read(root, detail_raws[-1])
        body = payload.get("body") if isinstance(payload, dict) else None
        if not isinstance(body, str):
            return None
        return combined_document(body, entries)
    if rule.endswith("+files"):
        return listing
    if not detail_raws:
        return None
    payload = _read(root, detail_raws[-1])
    body = payload.get("body") if isinstance(payload, dict) else None
    return body if isinstance(body, str) else None


def build(bundle: CollectionBundle, root: Path) -> CandidateLedger:
    """Derive the ledger from the archive. Pure: same bytes, same ledger."""
    root = Path(root)
    source = next((s for s in bundle.request.sources if s.source_type == "github"), None)
    window = bundle.request.window
    if source is None or source.discovery_scope != "merged":
        return CandidateLedger(
            scope="activity" if source is None else source.discovery_scope,
            window=window,
            date_states=_counts((), DATE_STATES),
            dispositions=_counts((), DISPOSITIONS),
            screening=_counts((), SCREENING),
            notes=["The ledger covers the merged daily protocol; this request is not one."],
        )

    raws = {r.response_id: r for r in bundle.raw_responses if r.source_type == "github"}
    unreadable: list[str] = []

    def payload_of(response_id: str) -> object | None:
        payload = _read(root, raws.get(response_id))
        if payload is None:
            unreadable.append(response_id)
        return payload

    # 1. Every pull request any merged search page mentioned, whatever the query's status:
    #    a partial query still discovered candidates, and they must still be accounted for.
    index: dict[tuple[str, int], dict] = {}
    merged_queries = [
        query
        for query in bundle.queries
        if isinstance(query, QueryTrace) and query.qualifier == "merged"
    ]
    for query in merged_queries:
        for response_id in query.response_ids:
            payload = payload_of(response_id)
            if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
                continue
            for item in payload["items"]:
                if not isinstance(item, dict):
                    continue
                number = item.get("number")
                if type(number) is not int or number < 1:
                    continue
                row = index.setdefault(
                    (query.repository, number),
                    {"queries": set(), "responses": set(), "items": []},
                )
                row["queries"].add(query.query_id)
                row["responses"].add(response_id)
                row["items"].append(item)

    # 2. Detail responses, by path. The last successful capture is the authority, which is
    #    also what the normalizer reads.
    by_path: dict[str, list] = {}
    for raw in raws.values():
        if raw.status_code != 200 or raw.error:
            continue
        by_path.setdefault(httpx.URL(str(raw.url)).path, []).append(raw)
    for responses in by_path.values():
        responses.sort(key=lambda raw: raw.captured_at)

    receipts = {receipt.record_id: receipt for receipt in source.screening_receipts}
    discoveries = {discovery.record_id: discovery for discovery in bundle.discoveries}
    records = {record.record_id: record for record in bundle.records}
    failures = {
        failure.scope: failure
        for failure in bundle.failures
        if failure.source_type == "github" and failure.scope.startswith("github:pull:")
    }
    # A run that stopped on `max_records` recorded one range failure, not one per
    # candidate. The candidates behind it are unresolved, not failed.
    budget_truncated = any(failure.code == "record_budget" for failure in bundle.failures)

    entries: list[CandidateEntry] = []
    for repository, number in sorted(index):
        row = index[(repository, number)]
        record_id = f"github:pull:{repository}:{number}"
        items = row["items"]

        # One conflicting hit is enough to keep the candidate: skipping it on ambiguous
        # index data is exactly the silent exclusion this module exists to prevent.
        scopes = {announced_scope(window, item) for item in items}
        if "inside" in scopes:
            index_date = "in"
        elif scopes <= {"outside"}:
            index_date = "out"
        else:
            index_date = "unknown"
        observed = []
        for item in items:
            try:
                observed.append(merge_time(item))
            except ValueError:
                continue
        index_merged_at = observed[0] if observed else None
        index_conflict = len(scopes) > 1 or len(set(observed)) > 1

        detail_date: str = "absent"
        detail_merged_at = None
        detail_response_id = None
        detail_raws = by_path.get(f"/repos/{repository}/pulls/{number}", [])
        if detail_raws:
            detail_raw = detail_raws[-1]
            detail_response_id = detail_raw.response_id
            payload = _read(root, detail_raw)
            if not isinstance(payload, dict):
                detail_date = "invalid"
            else:
                verdict = detail_verdict(window, number, payload)
                if verdict == ADMITTED:
                    detail_date = "in"
                elif verdict == OUTSIDE:
                    detail_date = "out"
                elif payload.get("number") == number and payload.get("merged_at") is None:
                    detail_date = "unmerged"
                else:
                    detail_date = "invalid"
                if detail_date in ("in", "out"):
                    detail_merged_at = timestamp(payload["merged_at"])

        failure = failures.get(record_id)
        receipt = receipts.get(record_id)
        if receipt is not None and receipt.stage == "bounded_review" and receipt.citations:
            # A review decision rests on material the plan fetched later: a pull-request
            # body or a file listing. Both are rebuildable from this archive, so the quote
            # is checked against the rebuilt document rather than against its own hash.
            document = _review_document(root, receipt, detail_raws, by_path, repository)
            if document is None:
                raise ValueError(f"Review citation has no archived material: {record_id}")
            for citation in receipt.citations:
                if document[citation.start : citation.end] != citation.quote:
                    raise ValueError(f"Review citation not found in archived material: {record_id}")
        if (
            receipt is not None
            and receipt.stage == "initial"
            and receipt.input_rule_version == "screen-input-v1"
        ):
            # The generated receipt must point back to a real, archived search
            # body. A self-consistent quote/hash pair is not source provenance.
            search_bodies = [str(item.get("body") or "") for item in items]
            for citation in receipt.citations:
                matched = False
                for body in search_bodies:
                    if body[citation.start : citation.end] == citation.quote:
                        matched = True
                        break
                if not matched:
                    raise ValueError(
                        f"Screening citation not found in archived source: {record_id}"
                    )
        discovery = discoveries.get(record_id)
        policy = "none"
        if discovery is not None:
            if discovery.resolution == "excluded_by_policy":
                policy = "excluded"
            elif discovery.candidate_decision is not None and discovery.candidate_decision.selected:
                policy = "selected"

        # A record exists only for an admitted detail. If the archive holds one whose
        # merge time is out of window, the archive contradicts itself; say so rather than
        # pick a side.
        record = records.get(record_id)
        if record is not None:
            metadata = record.metadata
            if detail_date != "in" or metadata.merged_at != detail_merged_at:
                raise ValueError(f"Record disagrees with its detail: {record_id}")

        # The budget can stop a candidate before its detail is read *or* between its detail
        # and the fan-out. Both mean the run did not finish it, so both are the same state.
        stopped = budget_truncated and failure is None and record is None
        entry = CandidateEntry(
            record_id=record_id,
            repository=repository,
            number=number,
            title=items[0].get("title") if isinstance(items[0].get("title"), str) else None,
            url=f"https://github.com/{repository}/pull/{number}",
            query_ids=sorted(row["queries"]),
            index_response_ids=sorted(row["responses"]),
            index_date=index_date,
            index_merged_at=index_merged_at,
            index_conflict=index_conflict,
            detail_date=detail_date,
            detail_merged_at=detail_merged_at,
            detail_response_id=detail_response_id,
            date_conflict=index_date in ("in", "out")
            and detail_date in ("in", "out")
            and index_date != detail_date,
            screening=receipt.verdict if receipt else "not_screened",
            policy=policy,
            failure=failure.code if failure else None,
            failure_response_id=failure.response_id if failure else None,
            budget_stopped=stopped,
            date_state=date_state_of(index_date, detail_date),
            disposition=disposition_of(
                date_state_of(index_date, detail_date),
                receipt.verdict if receipt else "not_screened",
                policy,
                failure.code if failure else None,
                detail_date=detail_date,
                budget_stopped=stopped,
            ),
        )
        entries.append(entry)

    # Discovery is complete only when every configured repository was actually swept: a
    # missing repository leaves candidates nobody ever asked about, which no per-query
    # status can report. Split parents are excluded from the check — they are containers,
    # their children carry the coverage.
    parents = {query.query_id for query in merged_queries if query.status == "split"}
    leaves = [query for query in merged_queries if query.query_id not in parents]
    discovery_complete = (
        bundle.complete_merge_discovery
        and bool(leaves)
        and {query.repository for query in leaves} >= set(source.repositories)
        and all(query.status == "complete" and query.response_ids for query in leaves)
        and not unreadable
    )

    notes = []
    unverified_out = sum(1 for entry in entries if entry.disposition == "index_out_unverified")
    if unverified_out:
        notes.append(
            f"{unverified_out} candidates were dated outside the window by the search page "
            "and no detail was fetched for them; they are not counted as verified exclusions."
        )
    if budget_truncated:
        notes.append(
            "The run stopped on its record budget; candidates behind the stop are "
            "unresolved, not failed."
        )
    return CandidateLedger(
        scope="merged",
        window=window,
        entries=entries,
        date_states=_counts((entry.date_state for entry in entries), DATE_STATES),
        dispositions=_counts((entry.disposition for entry in entries), DISPOSITIONS),
        screening=_counts((entry.screening for entry in entries), SCREENING),
        discovery_complete=discovery_complete,
        unreadable_responses=sorted(set(unreadable)),
        budget_truncated=budget_truncated,
        notes=notes,
    )


def read_ledger(path: Path) -> CandidateLedger:
    """Load an archived ledger. Re-validating on read means a hand-edited row is rejected."""
    return CandidateLedger.model_validate_json(Path(path).read_bytes())


def from_archive(bundle: CollectionBundle, root: Path) -> CandidateLedger:
    """Prefer the ledger the archive published; derive it only when it predates this file.

    Reading the stored ledger keeps the report on the audited artifact. It is re-validated
    on load (conservation, and each row's axes against its state), so a hand-edited file is
    rejected rather than trusted; `replay_collection` additionally checks it against the
    evidence.
    """
    path = Path(root) / "candidate-ledger.json"
    return read_ledger(path) if path.is_file() else build(bundle, root)
