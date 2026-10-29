"""Stable snapshot input seam; future collectors supply a validated Snapshot here."""

from sage_vllm_daily.operators.search.input import SelectDailyEvents, SnapshotSource


def build_search_stage(env, snapshot, day, max_events=20, *, source=SnapshotSource):
    return env.from_batch(source, snapshot).map(SelectDailyEvents, day, max_events)
