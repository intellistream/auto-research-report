import json
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from sage_vllm_daily.schemas import InputEvent, Snapshot

REPORT_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")


def read_snapshot(path: Path) -> Snapshot:
    return Snapshot.model_validate(json.loads(path.read_text(encoding="utf-8")))


def daily_window(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, tzinfo=REPORT_TZ)
    return start, start + timedelta(days=1)


def select_events(events: list[InputEvent], day: date) -> list[InputEvent]:
    start, end = daily_window(day)
    selected: dict[str, InputEvent] = {}
    for event in events:
        if not start <= event.occurred_at < end:
            continue
        previous = selected.get(event.event_id)
        if previous is not None and previous != event:
            raise ValueError("Conflicting records share an event_id")
        selected[event.event_id] = event
    return sorted(selected.values(), key=lambda item: (item.occurred_at, item.event_id))
