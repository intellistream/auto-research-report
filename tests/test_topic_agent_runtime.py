"""Execute native SAGE feedback, repeat branches, and fail without fallback."""

from collections import Counter
from dataclasses import FrozenInstanceError

import pytest

from sage_vllm_daily.topics import agent_runtime


class ScriptedController:
    def __init__(self, actions, result):
        self.actions = iter(actions)
        self.result = result
        self.calls = []
        self.guarded = []
        self.current_action = "collect_evidence"

    def guard(self, action):
        self.guarded.append(action)
        return action

    def step(self, action):
        self.calls.append(action)
        expected, next_action = next(self.actions)
        assert action == expected
        # Mutate shared state before sibling filters run. Routing must still
        # use the immutable packet, never the mutable controller state.
        self.current_action = next_action
        return next_action


def script(path):
    return list(zip(path, [*path[1:], "complete"]))


@pytest.mark.parametrize("result", [{"sections": [{"title": "Cache reuse"}]}, None])
def test_real_sage_feedback_preserves_one_terminal_result(result):
    path = [
        "collect_evidence",
        "assess_evidence",
        "finish_pr",
        "prepare_research",
        "finish_research",
    ]
    controller = ScriptedController(script(path), result)
    actual, receipt = agent_runtime.run_research_graph(controller, ["KV cache"])

    assert actual is result
    assert controller.calls == path
    assert controller.guarded == [*path, "complete"]
    assert receipt["engine"] == "sage-local" and receipt["version"]
    assert receipt["status"] == "completed" and receipt["nativeFeedback"] is True
    assert receipt["graphVersion"] == "sage-research-paper-feedback-v3"
    assert receipt["visits"]["CaptureResearch"] == 1
    assert receipt["visits"]["FeedbackTransition"] == len(path)
    assert receipt["steps"] == len(path)
    assert receipt["elapsedSeconds"] >= 0


def test_forced_supplement_reads_and_review_revisions_reenter_real_nodes():
    path = [
        "collect_evidence",
        "assess_evidence",
        "plan_supplement",
        "fetch_supplement",
        "assess_evidence",
        "draft_pr",
        "repair_pr_fields",
        "review_pr",
        "route_pr",
        "prepare_pr_revision",
        "revise_pr",
        "review_pr",
        "route_pr",
        "finish_pr",
        "prepare_research",
        "prepare_reader_attempt",
        "draft_research",
        "route_research",
        "wait_model",
        "draft_research",
        "read_evidence",
        "draft_research",
        "read_evidence",
        "draft_research",
        "validate_research",
        "review_research",
        "route_research",
        "revise_research",
        "validate_research",
        "review_research",
        "route_research",
        "finish_research",
    ]
    controller = ScriptedController(script(path), {"approved": True})
    result, receipt = agent_runtime.run_research_graph(controller, ["KV cache"])

    assert result == {"approved": True}
    assert controller.calls == path
    assert receipt["visits"]["ReadEvidence"] == 2
    assert receipt["visits"]["ReviewPR"] == 2
    assert receipt["visits"]["ReviewResearch"] == 2
    assert receipt["visits"]["ReviseResearch"] == 1
    assert receipt["visits"]["RepairPRFields"] == 1
    assert receipt["visits"]["WaitModel"] == 1
    assert receipt["visits"]["CaptureResearch"] == 1
    assert receipt["visits"]["GuardAction"] == len(path) + 1
    assert Counter(row["from"] for row in receipt["transitions"]) == Counter(path)
    assert [row["to"] for row in receipt["transitions"]] == [*path[1:], "complete"]

    topology = receipt["topology"]
    actions = [node for node in topology["nodes"] if "action" in node]
    assert len(actions) == 37
    assert {node["action"] for node in actions} == {
        node.action for node in agent_runtime.ACTION_NODES
    }
    assert all(node["operator"] == "MapTransformation" for node in actions)
    assert len({node["function"] for node in actions}) == 37
    paper_actions = {
        "plan_paper_search",
        "search_recent_papers",
        "search_background_papers",
        "triage_papers",
        "assess_paper_coverage",
        "plan_paper_supplement",
        "fetch_paper_supplement",
        "select_paper_full_texts",
        "fetch_paper_full_text",
        "read_paper_chunk",
        "assemble_paper_card",
        "draft_paper_finding",
        "review_paper_card",
        "route_paper_card",
        "revise_paper_card",
        "finish_papers",
    }
    assert paper_actions <= {node["action"] for node in actions}
    assert {"from": "FeedbackTransition", "to": "GuardAction"} in topology["edges"]
    assert topology["futureBinding"] == {
        "future": "research_feedback",
        "from": "FeedbackTransition",
        "to": "GuardAction",
    }
    for node in actions:
        assert {"from": "Select_" + node["action"], "to": node["id"]} in topology["edges"]
        assert {"from": node["id"], "to": "FeedbackTransition"} in topology["edges"]
    assert receipt["visits"] == dict(Counter(receipt["nodes"]))


def test_paper_findings_reenter_a_distinct_native_map_before_each_card_review():
    path = [
        "assemble_paper_card",
        "draft_paper_finding",
        "draft_paper_finding",
        "review_paper_card",
        "route_paper_card",
        "revise_paper_card",
        "draft_paper_finding",
        "review_paper_card",
        "route_paper_card",
        "finish_papers",
    ]
    controller = ScriptedController(script(path), {"approved": True})
    controller.initial_action = path[0]

    result, receipt = agent_runtime.run_research_graph(controller, ["KV cache"])

    assert result is controller.result
    assert controller.calls == path
    assert receipt["visits"]["DraftPaperFinding"] == 3
    assert receipt["visits"]["ReviewPaperCard"] == 2
    assert receipt["visits"]["RevisePaperCard"] == 1
    assert receipt["visits"]["CaptureResearch"] == 1
    assert receipt["visits"]["FeedbackTransition"] == len(path)
    transitions = {(row["from"], row["to"], row["node"]) for row in receipt["transitions"]}
    assert {
        ("assemble_paper_card", "draft_paper_finding", "AssemblePaperCard"),
        ("draft_paper_finding", "draft_paper_finding", "DraftPaperFinding"),
        ("revise_paper_card", "draft_paper_finding", "RevisePaperCard"),
        ("draft_paper_finding", "review_paper_card", "DraftPaperFinding"),
    } <= transitions
    finding_nodes = [
        node for node in receipt["topology"]["nodes"] if node.get("action") == "draft_paper_finding"
    ]
    assert finding_nodes == [
        {
            "id": "DraftPaperFinding",
            "operator": "MapTransformation",
            "function": "DraftPaperFinding",
            "action": "draft_paper_finding",
        }
    ]
    assert {"from": "Select_draft_paper_finding", "to": "DraftPaperFinding"} in receipt["topology"][
        "edges"
    ]
    assert {"from": "DraftPaperFinding", "to": "FeedbackTransition"} in receipt["topology"]["edges"]


def test_guard_can_route_an_expired_phase_to_finish_without_executing_it():
    class Controller(ScriptedController):
        def guard(self, action):
            self.guarded.append(action)
            return "finish_research" if action == "draft_research" else action

    controller = Controller(
        [("collect_evidence", "draft_research"), ("finish_research", "complete")], None
    )
    result, receipt = agent_runtime.run_research_graph(controller, ["KV cache"])

    assert result is None
    assert controller.calls == ["collect_evidence", "finish_research"]
    assert "DraftResearch" not in receipt["nodes"]
    assert {"from": "draft_research", "to": "finish_research", "node": "GuardAction"} in receipt[
        "transitions"
    ]


@pytest.mark.parametrize("stage", ["guard", "step", "result"])
def test_exception_propagates_and_closes_real_environment(monkeypatch, stage):
    closed = []
    local_environment = agent_runtime.LocalEnvironment

    class TrackedEnvironment(local_environment):
        def close(self):
            super().close()
            closed.append(self.env_uuid)

    class ResearchError(RuntimeError):
        pass

    failure = ResearchError("Evidence source could not be read")

    class Controller:
        def guard(self, action):
            if stage == "guard":
                raise failure
            return action

        def step(self, action):
            if stage == "step":
                raise failure
            return "complete"

        @property
        def result(self):
            if stage == "result":
                raise failure
            return None

    monkeypatch.setattr(agent_runtime, "LocalEnvironment", TrackedEnvironment)
    with pytest.raises(ResearchError) as caught:
        agent_runtime.run_research_graph(Controller(), ["KV cache"])

    assert caught.value is failure
    assert caught.value.sage_runtime_receipt["status"] == "failed"
    assert caught.value.sage_runtime_receipt["nativeFeedback"] is True
    assert closed == [None]


@pytest.mark.parametrize("target", ["step", "guard"])
def test_unknown_action_fails_instead_of_disappearing_from_graph(target):
    class Controller:
        result = None

        def guard(self, action):
            return "unknown" if target == "guard" else action

        def step(self, action):
            return "unknown"

    with pytest.raises(agent_runtime.UnknownResearchAction) as caught:
        agent_runtime.run_research_graph(Controller(), ["KV cache"])
    assert caught.value.sage_runtime_receipt["status"] == "failed"


def test_cyclic_controller_hits_native_dispatch_limit_without_python_fallback():
    calls = []

    class Controller:
        result = None

        def guard(self, action):
            return action

        def step(self, action):
            calls.append(action)
            return "collect_evidence"

        def run(self, *args):
            pytest.fail("A Python fallback must never run")

        def run_collected(self, *args):
            pytest.fail("A wrapped business loop must never run")

    with pytest.raises(agent_runtime.ResearchGraphStepLimit) as caught:
        agent_runtime.run_research_graph(Controller(), ["KV cache"])

    receipt = caught.value.sage_runtime_receipt
    assert len(calls) == receipt["steps"] == receipt["maxSteps"] == 160
    assert receipt["visits"]["CollectEvidence"] == 160
    assert "CaptureResearch" not in receipt["nodes"]


def test_dispatch_envelope_is_immutable():
    packet = agent_runtime.ActionEnvelope("collect_evidence", ("KV cache",))
    with pytest.raises(FrozenInstanceError):
        packet.action = "review_research"


def test_transition_receipts_include_only_safe_optional_controller_snapshot():
    class Controller(ScriptedController):
        def snapshot(self):
            return {
                "phase": self.current_action,
                "readerAttempt": 2,
                "readSourceIds": ["arxiv-example"],
                "sourceText": "Do not expose arbitrary controller fields",
            }

    controller = Controller([("collect_evidence", "complete")], {})
    _, receipt = agent_runtime.run_research_graph(controller, ["KV cache"])
    assert receipt["transitions"][0]["state"] == {
        "phase": "complete",
        "readerAttempt": 2,
        "readSourceIds": ["arxiv-example"],
    }


def test_reader_only_controller_starts_at_its_actual_action_without_fake_collection():
    path = [
        "prepare_reader_attempt",
        "draft_research",
        "validate_research",
        "review_research",
        "route_research",
        "finish_research",
    ]
    controller = ScriptedController(script(path), {"abstract": "Reviewed evidence"})
    controller.initial_action = "prepare_reader_attempt"

    result, receipt = agent_runtime.run_research_graph(controller, [])

    assert result == controller.result
    assert controller.calls == path
    assert "CollectEvidence" not in receipt["nodes"]
    assert "DraftPR" not in receipt["nodes"]
    assert receipt["visits"]["CaptureResearch"] == 1


def test_unknown_initial_action_is_rejected_and_closed(monkeypatch):
    closed = []
    real_environment = agent_runtime.LocalEnvironment

    class TrackedEnvironment(real_environment):
        def close(self):
            super().close()
            closed.append(self.env_uuid)

    controller = ScriptedController([], None)
    controller.initial_action = "unknown"
    monkeypatch.setattr(agent_runtime, "LocalEnvironment", TrackedEnvironment)
    with pytest.raises(agent_runtime.UnknownResearchAction) as caught:
        agent_runtime.run_research_graph(controller, [])
    assert caught.value.sage_runtime_receipt["status"] == "failed"
    assert closed == [None]
