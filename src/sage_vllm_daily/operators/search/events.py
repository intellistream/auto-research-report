"""SearchEvents: turn a verified collection into prepared initial-analysis input.

This is the minimal seam for Issue #8: it does not fetch, filter by relevance or
classify. It selects the day's events from the collection, keeps the compatibility
snapshot for old consumers, and attaches only materials that pass the shared
eligibility predicate.
"""

from datetime import date

from sage.foundation import BatchFunction
from sage.runtime import StopSignal

from sage_vllm_daily.collectors.snapshot import daily_window, select_events
from sage_vllm_daily.contracts.stages import PreparedInput
from sage_vllm_daily.operators.search._initial_evidence import (
    evidence_attachments,
    select_material_ids,
)
from sage_vllm_daily.retrieval.storage import snapshot_v1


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
        snapshot = snapshot_v1(self.collection)
        if not snapshot.collection_complete:
            raise ValueError("Snapshot export is incomplete; initial analysis is blocked")
        events = select_events(snapshot.events, self.day)
        if len(events) > self.max_events:
            raise ValueError("Event budget exceeded; narrow the window or raise --max-events")
        # The cutoff is the end of the report window: a material captured later is a
        # fresh observation, and one last edited later cannot be attributed to the day.
        _, cutoff = daily_window(self.day)
        selections = {
            event.event_id: select_material_ids(self.collection, event.event_id, as_of=cutoff)
            for event in events
        }
        attachments = evidence_attachments(
            self.collection,
            selections,
            as_of=cutoff,
            max_chars=self.max_chars_per_event,
            max_total_chars=self.max_total_chars,
        )
        batch = PreparedInput(snapshot=snapshot, events=events, evidence=attachments).apply_to({})
        # Runtime note for operators/logs; not part of the versioned handoff.
        batch["search"] = {
            "events": len(events),
            "evidence": len(attachments),
            "events_without_evidence": sorted(
                event.event_id for event in events if not selections.get(event.event_id)
            ),
        }
        return batch
