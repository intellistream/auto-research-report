import json
from pathlib import Path

import pytest

from sage_vllm_daily.collectors.snapshot import read_snapshot

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture
def examples():
    return EXAMPLES


@pytest.fixture
def snapshot():
    return read_snapshot(EXAMPLES / "events.json")


@pytest.fixture
def annotation():
    return json.loads((EXAMPLES / "annotations.json").read_text(encoding="utf-8"))[
        "synthetic-kernel-1"
    ]


@pytest.fixture
def legacy_topic_pipeline(monkeypatch):
    """Keep original PR workflow tests independent of the separately tested reader."""
    from sage_vllm_daily.topics import query

    class SkipReader:
        result = {}
        receipt = {"status": "unavailable"}

        def step(self, action):
            return "complete" if action == "finish_research" else "finish_research"

        def abort(self, reason):
            return None

    monkeypatch.setattr(query, "_make_reader_session", lambda *args, **kwargs: SkipReader())
    monkeypatch.setattr(query, "_make_paper_session", lambda *args, **kwargs: None)


@pytest.fixture
def card_graph_runner(monkeypatch):
    """Run the production wiring, optionally injecting the same reference agents."""
    from sage.foundation import BatchFunction, SinkFunction
    from sage.runtime import LocalEnvironment, StopSignal

    from sage_vllm_daily.review import graph

    class Source(BatchFunction):
        def __init__(self, batch):
            super().__init__()
            self.batch = batch

        def execute(self):
            batch, self.batch = self.batch, None
            return batch if batch is not None else StopSignal("done")

    class Output(SinkFunction):
        def __init__(self, results):
            super().__init__()
            self.results = results

        def execute(self, batch):
            self.results.append(batch)

    def run(batch, guard, *, reviewer=None, searcher=None, researcher=None, **options):
        env = LocalEnvironment("test-card-graph")
        resources = graph.CardGraphResources()
        outputs = []
        with monkeypatch.context() as patch:
            for node, agent in (
                (graph.ReviewAgentNode, reviewer),
                (graph.SearchAgentNode, searcher),
                (graph.ResearchAgentNode, researcher),
            ):
                if agent is not None:
                    patch.setattr(node, "make_agent", lambda self, msg, agent=agent: agent)
            try:
                graph.build_card_review_graph(
                    env,
                    env.from_batch(Source, batch),
                    "test-run",
                    guard,
                    resources=resources,
                    **options,
                ).sink(Output, outputs)
                env.submit(autostop=True)
            finally:
                try:
                    resources.close()
                finally:
                    env.close()
        assert len(outputs) == 1
        return outputs[0]

    return run


@pytest.fixture(autouse=True)
def deny_real_network(monkeypatch, request):
    """Fail loudly if a test tries to reach a real host.

    `httpx.MockTransport` bypasses the default transport entirely, so offline
    tests keep working; anything using a live transport fails at send time.
    A test marked `live` opts out on purpose — it exists to prove the API agrees
    with the query we send, which no mock can establish.
    """
    import httpx

    if request.node.get_closest_marker("live") is not None:
        return

    def blocked(self, transport_request):
        raise AssertionError(f"real network access is disabled in tests: {transport_request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
