"""Executable contract for isage 0.3.2.4 local feedback and BFS draining."""

from sage.foundation import BatchFunction, MapFunction, SinkFunction
from sage.runtime import LocalEnvironment, StopSignal


class Numbers(BatchFunction):
    def __init__(self, events):
        super().__init__()
        self.events = events
        self.values = iter([0, 10])

    def execute(self):
        value = next(self.values, None)
        self.events.append(("source", value))
        return StopSignal("done") if value is None else value


class Merge(MapFunction):
    def __init__(self, events):
        super().__init__()
        self.events = events

    def execute(self, value):
        self.events.append(("merge", value))
        return value


class Results(SinkFunction):
    def __init__(self, events):
        super().__init__()
        self.events = events

    def execute(self, value):
        self.events.append(("result", value))


def test_feedback_merge_bfs_and_autostop():
    events = []
    env = LocalEnvironment("minimal-feedback")
    future = env.from_future("rework")
    merged = env.from_batch(Numbers, events).connect(future).map(Merge, events)
    merged.filter(lambda value: value % 10 == 3).sink(Results, events)
    merged.filter(lambda value: value % 10 < 3).map(lambda value: value + 1).fill_future(future)
    try:
        env.submit(autostop=True)
    finally:
        env.close()
    assert events == [
        ("source", 0),
        ("merge", 0),
        ("merge", 1),
        ("merge", 2),
        ("merge", 3),
        ("result", 3),
        ("source", 10),
        ("merge", 10),
        ("merge", 11),
        ("merge", 12),
        ("merge", 13),
        ("result", 13),
        ("source", None),
    ]
