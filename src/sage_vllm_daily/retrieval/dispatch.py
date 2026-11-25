"""Source-neutral collect-only orchestration. Source HTTP belongs to adapters."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from uuid import uuid4

from sage_vllm_daily.retrieval.budget import BudgetLedger
from sage_vllm_daily.retrieval.contracts import (
    CollectionBundle,
    Failure,
    SourceOutcome,
)
from sage_vllm_daily.retrieval.http import CollectionError
from sage_vllm_daily.retrieval.transport import RawRecorder


@dataclass
class SourceSession:
    source: object
    request: object
    root: Path
    ledger: BudgetLedger
    started_at: datetime
    planned_scopes: int
    completed_scopes: int = 0
    authentication_mode: str = "not_applicable"
    # Shared blob/index writer so every source appends to the same attempt ledger.
    recorder: object = None
    queries: list = field(default_factory=list)
    raw_responses: list = field(default_factory=list)
    records: list = field(default_factory=list)
    events: list = field(default_factory=list)
    materials: list = field(default_factory=list)
    discoveries: list = field(default_factory=list)
    failures: list = field(default_factory=list)
    coverage_limitations: list = field(default_factory=list)

    def fail(self, scope, error):
        self.failures.append(
            Failure(
                source_type=self.source.source_type,
                scope=scope,
                code=error.code,
                message=error.code.replace("_", " "),
                response_id=error.response_id,
            )
        )

    def outcome(self):
        all_queries_done = bool(self.queries) and all(
            q.status in ("complete", "split") for q in self.queries
        )
        done = self.completed_scopes == self.planned_scopes and all_queries_done
        if done and not self.failures:
            status = "complete"
        elif (
            self.records
            or self.completed_scopes
            or any(q.status == "complete" for q in self.queries)
        ):
            status = "partial"
        else:
            status = "failed"
        return SourceOutcome(
            source_type=self.source.source_type,
            status=status,
            planned_scopes=self.planned_scopes,
            completed_scopes=self.completed_scopes,
            useful_records=len(self.records),
            # A cache hit is an observation, but not a network request.
            requests=sum(r.origin == "network" for r in self.raw_responses),
            pages=sum(q.pages for q in self.queries),
            raw_bytes=sum(r.body_bytes for r in self.raw_responses),
        )


def collect_sources(request, root: Path, *, adapters: dict[str, Callable], now=None, ledger=None):
    # Collected citations are rebound to collection-local response IDs. Keep the
    # caller's selection plan and its original source locators immutable.
    request = request.model_copy(deep=True)
    now = now or (lambda: datetime.now(timezone.utc))
    started = now()
    if request.window.end_exclusive > started:
        raise ValueError("Window must end before collection starts")
    ledger = ledger or BudgetLedger(request.budget)
    root.mkdir(parents=True, exist_ok=True)
    recorder = RawRecorder(root, ledger, now)
    sessions = []
    for source in request.sources:
        kind = source.source_type
        planned = (
            len(source.search_qualifiers) * len(source.repositories)
            if kind == "github"
            else len(source.queries)
        )
        session = SourceSession(source, request, root, ledger, started, planned, recorder=recorder)
        sessions.append(session)
        if kind not in adapters:
            session.fail(kind, CollectionError("adapter_not_installed"))
            continue
        try:
            ledger.check_time()
            adapters[kind](session)
        except CollectionError as exc:
            # Keep already accumulated evidence and continue the other source.
            session.fail(kind, exc)
        # Programming/validation errors propagate. They are not empty source results.
    outcomes = [s.outcome() for s in sessions]
    statuses = [s.status for s in outcomes]
    status = (
        "complete"
        if all(s == "complete" for s in statuses)
        else "failed"
        if all(s == "failed" for s in statuses)
        else "partial"
    )
    fields = (
        "queries",
        "raw_responses",
        "records",
        "events",
        "materials",
        "discoveries",
        "failures",
        "coverage_limitations",
    )
    data = {name: [item for s in sessions for item in getattr(s, name)] for name in fields}
    return CollectionBundle(
        schema_version="1.1",
        run_id=uuid4().hex[:12],
        request=request,
        started_at=started,
        finished_at=now(),
        status=status,
        source_outcomes=outcomes,
        statistics=ledger.snapshot(),
        authentication_mode=(
            "token"
            if any(s.authentication_mode == "token" for s in sessions)
            else "anonymous"
            if any(s.authentication_mode == "anonymous" for s in sessions)
            else "not_applicable"
        ),
        **data,
    )
