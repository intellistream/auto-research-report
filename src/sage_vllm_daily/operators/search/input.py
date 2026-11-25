from datetime import date

from sage.foundation import BatchFunction, MapFunction
from sage.runtime import StopSignal

from sage_vllm_daily.collectors.snapshot import (
    select_events,
)
from sage_vllm_daily.contracts.stages import PreparedInput


def collapse_work_events(events):
    chains = {}
    for event in events:
        identity = (
            ("github", event.repository, event.pr_number)
            if hasattr(event, "repository")
            else ("arxiv", event.arxiv_id, event.version)
        )
        chains.setdefault(identity, []).append(event)
    chosen, audit = [], {}
    for chain in chains.values():
        chain = sorted(chain, key=lambda event: (event.occurred_at, event.event_id))
        chosen.append(chain[-1])
        audit[chain[-1].event_id] = [event.event_id for event in chain]
    chosen.sort(key=lambda event: (event.occurred_at, event.event_id))
    return chosen, audit


class SnapshotSource(BatchFunction):
    def __init__(self, snapshot):
        super().__init__()
        self.snapshot = snapshot
        self.done = False

    def execute(self):
        if self.done:
            return StopSignal("snapshot-complete")
        self.done = True
        return {"snapshot": self.snapshot}


class SelectDailyEvents(MapFunction):
    def __init__(self, day: date, max_events: int, *, one_event_per_work=False):
        super().__init__()
        self.day = day
        self.max_events = max_events
        self.one_event_per_work = one_event_per_work

    def execute(self, batch):
        batch["events"] = select_events(batch["snapshot"].events, self.day)
        raw_count = len(batch["events"])
        chains = {}
        if self.one_event_per_work:
            batch["events"], chains = collapse_work_events(batch["events"])
        batch["search"] = {
            "raw_events": raw_count,
            "events": len(batch["events"]),
            "one_event_per_work": self.one_event_per_work,
            "event_chains": chains,
        }
        if len(batch["events"]) > self.max_events:
            raise ValueError("Event budget exceeded; narrow the snapshot or increase --max-events")
        return PreparedInput.from_batch(batch).apply_to(batch)
