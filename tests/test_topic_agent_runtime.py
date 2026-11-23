"""Exercise real SAGE dispatch, completion, and failure cleanup without a model."""

import pytest

from sage_vllm_daily.topics import agent_runtime


@pytest.mark.parametrize("result", [{"sections": [{"title": "Cache reuse"}]}, None])
def test_real_sage_graph_preserves_one_result_and_runs_once(result):
    calls = []

    class Workflow:
        def collect(self, terms):
            calls.append(("collect", terms))
            return terms

        def run_collected(self, terms):
            calls.append(("investigate", terms))
            return result

    actual, receipt = agent_runtime.run_research_graph(Workflow(), ["KV cache"])

    assert actual is result
    assert calls == [("collect", ["KV cache"]), ("investigate", ["KV cache"])]
    assert receipt["engine"] == "sage-local"
    assert receipt["version"]
    assert receipt["status"] == "completed"
    assert receipt["nodes"] == [
        "QueryTermsSource",
        "CollectEvidence",
        "InvestigateEvidence",
        "CaptureResearch",
    ]
    assert receipt["elapsedSeconds"] >= 0


@pytest.mark.parametrize("stage", ["collect", "investigate", "synthesis"])
def test_real_sage_failure_propagates_and_closes_environment(monkeypatch, stage):
    closed = []
    local_environment = agent_runtime.LocalEnvironment

    class TrackedEnvironment(local_environment):
        def close(self):
            super().close()
            closed.append(self.env_uuid)

    class ResearchError(RuntimeError):
        pass

    failure = ResearchError("Evidence source could not be read")

    class Workflow:
        def collect(self, terms):
            if stage == "collect":
                raise failure
            return terms

        def run_collected(self, terms):
            if stage == "investigate":
                raise failure
            return {"sections": []}

    def synthesize(result):
        if stage == "synthesis":
            raise failure
        return result

    monkeypatch.setattr(agent_runtime, "LocalEnvironment", TrackedEnvironment)
    with pytest.raises(ResearchError) as caught:
        agent_runtime.run_research_graph(Workflow(), ["KV cache"], synthesis=synthesize)

    assert caught.value is failure
    assert caught.value.sage_runtime_receipt["status"] == "failed"
    expected = ["QueryTermsSource", "CollectEvidence"]
    if stage in {"investigate", "synthesis"}:
        expected.append("InvestigateEvidence")
    if stage == "synthesis":
        expected.append("SynthesizeResearch")
    assert caught.value.sage_runtime_receipt["nodes"] == expected
    assert closed == [None]


def test_synthesis_is_a_real_graph_node_and_receives_evidence_only_result():
    calls = []

    class Workflow:
        def collect(self, terms):
            return terms

        def run_collected(self, terms):
            return None

    def synthesize(result):
        calls.append(result)
        return {"abstract": "An evidence-bound research judgement"}

    result, receipt = agent_runtime.run_research_graph(
        Workflow(), ["KV cache"], synthesis=synthesize
    )

    assert calls == [None]
    assert result == {"abstract": "An evidence-bound research judgement"}
    assert receipt["nodes"] == [
        "QueryTermsSource",
        "CollectEvidence",
        "InvestigateEvidence",
        "SynthesizeResearch",
        "CaptureResearch",
    ]
