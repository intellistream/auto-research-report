"""SearchEvents: turn a verified collection into prepared initial-analysis input.

prepare_collection plans daily scope and relevance before missing-detail fetch.
The batch source then selects the day's verified events, keeps the compatibility
snapshot, and attaches only materials that pass the shared eligibility predicate.
"""

from datetime import date, datetime

from sage.foundation import BatchFunction
from sage.runtime import StopSignal

from sage_vllm_daily.collectors.snapshot import daily_window, select_events
from sage_vllm_daily.contracts.stages import PreparedInput
from sage_vllm_daily.operators.search._initial_evidence import (
    evidence_attachments,
    plan_evidence,
)
from sage_vllm_daily.operators.search.input import collapse_work_events
from sage_vllm_daily.retrieval.storage import snapshot_v1


class SearchEvents(BatchFunction):
    """Emit one `PreparedInput` batch; the collection must already be verified."""

    @staticmethod
    def prepare_collection(request, directory, **dependencies):
        """Plan date membership and relevance before filling missing PR evidence."""
        from sage_vllm_daily.operators.search.planning import prepare_daily_collection

        return prepare_daily_collection(request, directory, **dependencies)

    def __init__(
        self,
        collection,
        day: date,
        max_events: int = 20,
        *,
        max_chars_per_event: int = 8000,
        max_total_chars: int = 60000,
        as_of: datetime | None = None,
        one_event_per_work: bool = False,
    ):
        super().__init__()
        if max_events < 1:
            raise ValueError("max_events must be positive")
        if max_chars_per_event < 1 or max_total_chars < 1:
            raise ValueError("Evidence character budgets must be positive")
        self.one_event_per_work = one_event_per_work
        self.collection = collection
        self.day = day
        self.max_events = max_events
        self.max_chars_per_event = max_chars_per_event
        self.max_total_chars = max_total_chars
        start, end = daily_window(day)
        if as_of is not None and (as_of.tzinfo is None or not start <= as_of < end):
            raise ValueError("Intraday cutoff must be timezone-aware and inside the report day")
        self.as_of = as_of
        self.done = False

    def execute(self):
        if self.done:
            return StopSignal("search-events-complete")
        self.done = True
        if self.collection.status != "complete" and not self.collection.complete_merge_discovery:
            raise ValueError("Collection is incomplete; initial analysis is blocked")
        snapshot = snapshot_v1(self.collection)
        if not snapshot.collection_complete:
            raise ValueError("Snapshot export is incomplete; initial analysis is blocked")
        events = select_events(snapshot.events, self.day)
        if self.as_of is not None:
            events = [event for event in events if event.occurred_at <= self.as_of]
        raw_count = len(events)
        chains = {}
        if self.one_event_per_work:
            events, chains = collapse_work_events(events)
        total_chars = (
            max(self.max_total_chars, self.max_chars_per_event * len(events))
            if self.one_event_per_work
            else self.max_total_chars
        )
        if len(events) > self.max_events:
            raise ValueError("Event budget exceeded; narrow the window or raise --max-events")
        # The cutoff is the end of the report window: a material captured later is a
        # fresh observation, and one last edited later cannot be attributed to the day.
        _, cutoff = daily_window(self.day)
        cutoff = self.as_of or cutoff
        plan = plan_evidence(
            self.collection,
            [event.event_id for event in events],
            as_of=cutoff,
            max_chars=self.max_chars_per_event,
            max_total_chars=total_chars,
        )
        attachments = evidence_attachments(
            self.collection,
            plan.selections,
            as_of=cutoff,
            max_chars=self.max_chars_per_event,
            max_total_chars=total_chars,
            limits=plan.limits,
            excerpts=plan.excerpts,
        )
        batch = PreparedInput(
            snapshot=snapshot,
            events=events,
            evidence=attachments,
            evidence_gaps=plan.gaps,
            omitted=plan.omitted,
            evidence_as_of=cutoff,
            # snapshot_v1 joins several materials into one body string; the agent
            # must not re-label that digest as the original PR body.
            body_semantics="flattened_summary",
        ).apply_to({})
        # Runtime note for operators/logs; not part of the versioned handoff.
        batch["search"] = {
            "events": len(events),
            "evidence": len(attachments),
            "events_without_evidence": sorted(gap.event_id for gap in plan.gaps),
            "gap_reasons": {gap.event_id: gap.reason for gap in plan.gaps},
            "truncated_materials": sum(1 for attachment in attachments if attachment.truncated),
            "omitted_materials": len(plan.omitted),
        }
        if self.one_event_per_work:
            batch["search"].update(
                raw_events=raw_count,
                one_event_per_work=True,
                event_chains=chains,
                max_total_chars=total_chars,
            )
        return batch
