"""SearchEvents: turn a verified collection into prepared initial-analysis input.

This is the minimal seam for Issue #8: it does not fetch, filter by relevance or
classify. It selects the day's events from the collection, keeps the compatibility
snapshot for old consumers, and attaches only materials that pass the shared
eligibility predicate. The snapshot it hands on is the typed projection, so papers
are selected alongside GitHub events instead of disappearing at the export step.
"""

from datetime import date

from sage.foundation import BatchFunction
from sage.runtime import StopSignal

from sage_vllm_daily.collectors.snapshot import daily_window, select_events
from sage_vllm_daily.contracts.stages import PreparedInput
from sage_vllm_daily.operators.search._initial_evidence import (
    evidence_attachments,
    plan_evidence,
)
from sage_vllm_daily.retrieval.projection import project_events
from sage_vllm_daily.schemas import AnalysisUnit, PaperEvent


def units_for(events):
    """One analysis unit per event, but only when the batch needs units.

    A paper cannot be an event-scoped card: `EvidenceCard.event` is a GitHub event,
    and a paper has no PR body, status or number. So a batch containing a paper is
    expressed as units, and every event in it needs one to satisfy the partition rule.

    A GitHub-only batch keeps the legacy one-event-one-card mapping, so its cards,
    report and review keys stay exactly as they were. Stage 3 replaces this interim
    grouping with one unit per pull request; nothing else here should have to change.
    """
    if not any(isinstance(event, PaperEvent) for event in events):
        return []
    units = []
    for event in events:
        if isinstance(event, PaperEvent):
            units.append(
                AnalysisUnit.create(
                    source_type="arxiv",
                    source_identity=event.arxiv_id,
                    version_identity=event.version,
                    event_ids=[event.event_id],
                    title=event.title,
                    url=str(event.url),
                )
            )
        else:
            units.append(
                AnalysisUnit.create(
                    source_type="github",
                    source_identity=f"{event.repository}#{event.pr_number}",
                    version_identity=None,
                    event_ids=[event.event_id],
                    title=event.title,
                    url=str(event.url),
                )
            )
    return units


class SearchEvents(BatchFunction):
    """Emit one `PreparedInput` batch; the collection must already be verified."""

    def __init__(
        self,
        collection,
        day: date,
        max_events: int = 20,
        *,
        max_chars_per_event: int = 8000,
        max_total_chars: int = 60000,
    ):
        super().__init__()
        if max_events < 1:
            raise ValueError("max_events must be positive")
        if max_chars_per_event < 1 or max_total_chars < 1:
            raise ValueError("Evidence character budgets must be positive")
        self.collection = collection
        self.day = day
        self.max_events = max_events
        self.max_chars_per_event = max_chars_per_event
        self.max_total_chars = max_total_chars
        self.done = False

    def execute(self):
        if self.done:
            return StopSignal("search-events-complete")
        self.done = True
        if self.collection.status != "complete":
            raise ValueError("Collection is incomplete; initial analysis is blocked")
        snapshot = project_events(self.collection)
        if not snapshot.collection_complete:
            raise ValueError("Snapshot export is incomplete; initial analysis is blocked")
        events = select_events(snapshot.events, self.day)
        if len(events) > self.max_events:
            raise ValueError("Event budget exceeded; narrow the window or raise --max-events")
        # The cutoff is the end of the report window: a material captured later is a
        # fresh observation, and one last edited later cannot be attributed to the day.
        _, cutoff = daily_window(self.day)
        plan = plan_evidence(
            self.collection,
            [event.event_id for event in events],
            as_of=cutoff,
            max_chars=self.max_chars_per_event,
            max_total_chars=self.max_total_chars,
        )
        attachments = evidence_attachments(
            self.collection,
            plan.selections,
            as_of=cutoff,
            max_chars=self.max_chars_per_event,
            max_total_chars=self.max_total_chars,
            limits=plan.limits,
        )
        batch = PreparedInput(
            snapshot=snapshot,
            events=events,
            units=units_for(events),
            evidence=attachments,
            evidence_gaps=plan.gaps,
            omitted=plan.omitted,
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
        return batch
