from datetime import date

from sage.foundation import BatchFunction, MapFunction
from sage.runtime import StopSignal

from sage_vllm_daily.collectors.snapshot import (
    select_events,
)
from sage_vllm_daily.contracts.stages import PreparedInput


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
    def __init__(self, day: date, max_events: int):
        super().__init__()
        self.day = day
        self.max_events = max_events

    def execute(self, batch):
        batch["events"] = select_events(batch["snapshot"].events, self.day)
        if len(batch["events"]) > self.max_events:
            raise ValueError("Event budget exceeded; narrow the snapshot or increase --max-events")
        return PreparedInput.from_batch(batch).apply_to(batch)
