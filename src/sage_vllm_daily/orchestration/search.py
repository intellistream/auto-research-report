"""Stable snapshot input seam; future collectors supply a validated Snapshot here."""

from sage_vllm_daily.operators.search.events import SearchEvents
from sage_vllm_daily.operators.search.input import SelectDailyEvents, SnapshotSource


def build_search_stage(env, snapshot, day, max_events=20, *, source=SnapshotSource):
    return env.from_batch(source, snapshot).map(SelectDailyEvents, day, max_events)


def build_collection_search_stage(
    env, collection, day, max_events=20, *, max_chars_per_event=8000, max_total_chars=60000
):
    """Issue #8 seam: a verified collection replaces snapshot + day selection."""
    return env.from_batch(
        SearchEvents,
        collection,
        day,
        max_events,
        max_chars_per_event=max_chars_per_event,
        max_total_chars=max_total_chars,
    )
