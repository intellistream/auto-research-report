"""Execute native SAGE feedback, repeat branches, and fail without fallback."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from threading import Event

import pytest
from sage.runtime import LocalEnvironment

from sage_vllm_daily.topics import agent_runtime
from sage_vllm_daily.topics.feedback_controller import (
    PAPER_ACTIONS,
    PR_ACTIONS,
    READER_ACTIONS,
    ReaderController,
)
from sage_vllm_daily.topics.verification import Deadline

PROGRESS_KEYS = {
    "stage",
    "papersFetched",
    "papersTriaged",
    "papersCoreTotal",
    "papersCoreDone",
    "papersSecondaryTotal",
    "papersSecondaryDone",
    "papersExcluded",
    "prsFetched",
    "prsTriaged",
    "prsCoreTotal",
    "prsCoreDone",
    "prsSecondaryTotal",
    "prsSecondaryDone",
    "prsExcluded",
    "graphSteps",
    "maxGraphSteps",
    "elapsedSeconds",
    "budgetSeconds",
    "hardLimitSeconds",
    "waitingFor",
    "seq",
    "runId",
    "attemptId",
}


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


def test_all_34_actions_bind_and_execute_the_real_sage_future(monkeypatch):
    environments, bindings = [], []

    class ObservedEnvironment(LocalEnvironment):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            environments.append(self)
            self.was_closed = False

        def from_future(self, name):
            assert name == "research_feedback"
            future = super().from_future(name)
            real_fill_future = type(future).fill_future

            def fill_feedback(stream, target):
                assert target is future
                bindings.append((stream.transformation.basename, name))
                return real_fill_future(stream, target)

            monkeypatch.setattr(type(future), "fill_future", fill_feedback)
            return future

        def close(self):
            super().close()
            self.was_closed = True

    monkeypatch.setattr(agent_runtime, "LocalEnvironment", ObservedEnvironment)
    path = [node.action for node in agent_runtime.ACTION_NODES]
    controller = ScriptedController(script(path), {"native": True})
    result, receipt = agent_runtime.run_research_graph(controller, ["KV cache"])

    assert agent_runtime.GRAPH_VERSION == "sage-research-report-v2.5-venue-feedback-v5"
    assert len(path) == len(set(path)) == 34
    venue = path.index("search_accepted_venue_papers")
    assert path[venue - 1 : venue + 2] == [
        "search_recent_papers",
        "search_accepted_venue_papers",
        "search_background_papers",
    ]
    assert controller.calls == path and result is controller.result
    assert len(environments) == 1 and isinstance(environments[0], LocalEnvironment)
    assert environments[0].was_closed is True
    assert bindings == [("FeedbackTransition", "research_feedback")]
    assert receipt["steps"] == receipt["visits"]["FeedbackTransition"] == 34
    assert receipt["visits"]["GuardAction"] == 35
    assert receipt["visits"]["QueryTermsSource"] == receipt["visits"]["CaptureResearch"] == 1
    assert receipt["filterVisits"] == {"Select_" + action: 35 for action in [*path, "complete"]}
    assert [row["from"] for row in receipt["transitions"]] == path
    assert [row["to"] for row in receipt["transitions"]] == [*path[1:], "complete"]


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
    assert receipt["graphVersion"] == "sage-research-report-v2.5-venue-feedback-v5"
    assert receipt["visits"]["CaptureResearch"] == 1
    assert receipt["visits"]["FeedbackTransition"] == len(path)
    assert receipt["steps"] == len(path)
    assert receipt["elapsedSeconds"] >= 0


@pytest.mark.parametrize("capture_count", [0, 2])
def test_native_graph_rejects_missing_or_duplicate_terminal_results(monkeypatch, capture_count):
    capture = agent_runtime.CaptureResearch

    class InvalidCapture(capture):
        def execute(self, envelope):
            for _ in range(capture_count):
                super().execute(envelope)

    monkeypatch.setattr(agent_runtime, "CaptureResearch", InvalidCapture)
    controller = ScriptedController([("collect_evidence", "complete")], {})
    with pytest.raises(RuntimeError, match="exactly one request") as caught:
        agent_runtime.run_research_graph(controller, [])
    assert caught.value.sage_runtime_receipt["status"] == "failed"
    assert controller.calls == ["collect_evidence"]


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
        "draft_research",
        "wait_model",
        "draft_research",
        "polish_research",
        "review_research",
        "route_research",
        "revise_research",
        "review_research",
        "route_research",
        "finish_research",
    ]
    controller = ScriptedController(script(path), {"approved": True})
    result, receipt = agent_runtime.run_research_graph(controller, ["KV cache"])

    assert result == {"approved": True}
    assert controller.calls == path
    assert receipt["visits"]["DraftResearch"] == 2
    assert receipt["visits"]["PolishResearch"] == 1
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
    assert len(actions) == 34
    assert {node["action"] for node in actions} == {
        node.action for node in agent_runtime.ACTION_NODES
    }
    assert all(node["operator"] == "MapTransformation" for node in actions)
    assert len({node["function"] for node in actions}) == 34
    paper_actions = {
        "plan_paper_search",
        "search_recent_papers",
        "search_accepted_venue_papers",
        "search_background_papers",
        "triage_papers",
        "assess_paper_coverage",
        "plan_paper_supplement",
        "fetch_paper_supplement",
        "select_paper_full_texts",
        "fetch_paper_full_text",
        "assemble_paper_card",
        "review_paper_card",
        "route_paper_card",
        "revise_paper_card",
        "finish_papers",
    }
    configured = {node["action"] for node in actions}
    assert paper_actions == PAPER_ACTIONS
    assert len(paper_actions) == 15
    assert len(PR_ACTIONS) == 11 and len(READER_ACTIONS) == 8
    assert configured == paper_actions | PR_ACTIONS | READER_ACTIONS
    assert (
        not {
            "prepare_reader_attempt",
            "read_evidence",
            "validate_research",
            "draft_paper_finding",
            "read_paper_chunk",
        }
        & configured
    )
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


def test_paper_card_review_reenters_its_own_native_map_after_revision():
    path = [
        "assemble_paper_card",
        "review_paper_card",
        "route_paper_card",
        "revise_paper_card",
        "review_paper_card",
        "route_paper_card",
        "finish_papers",
    ]
    controller = ScriptedController(script(path), {"approved": True})
    controller.initial_action = path[0]

    result, receipt = agent_runtime.run_research_graph(controller, ["KV cache"])

    assert result is controller.result
    assert controller.calls == path
    assert receipt["visits"]["AssemblePaperCard"] == 1
    assert receipt["visits"]["ReviewPaperCard"] == 2
    assert receipt["visits"]["RevisePaperCard"] == 1
    assert receipt["visits"]["CaptureResearch"] == 1
    assert receipt["visits"]["FeedbackTransition"] == len(path)
    transitions = {(row["from"], row["to"], row["node"]) for row in receipt["transitions"]}
    assert {
        ("assemble_paper_card", "review_paper_card", "AssemblePaperCard"),
        ("review_paper_card", "route_paper_card", "ReviewPaperCard"),
        ("route_paper_card", "revise_paper_card", "RoutePaperCard"),
        ("revise_paper_card", "review_paper_card", "RevisePaperCard"),
    } <= transitions
    review_nodes = [
        node for node in receipt["topology"]["nodes"] if node.get("action") == "review_paper_card"
    ]
    assert review_nodes == [
        {
            "id": "ReviewPaperCard",
            "operator": "MapTransformation",
            "function": "ReviewPaperCard",
            "action": "review_paper_card",
        }
    ]
    assert {"from": "Select_review_paper_card", "to": "ReviewPaperCard"} in receipt["topology"][
        "edges"
    ]
    assert {"from": "ReviewPaperCard", "to": "FeedbackTransition"} in receipt["topology"]["edges"]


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
@pytest.mark.parametrize("invalid_action", ["unknown", None, {}])
def test_unknown_action_fails_instead_of_disappearing_from_graph(target, invalid_action):
    class Controller:
        result = None

        def guard(self, action):
            return invalid_action if target == "guard" else action

        def step(self, action):
            return invalid_action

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
                "deliveryGatePassed": False,
                "routeCount": 2,
                "sourceText": "Do not expose arbitrary controller fields",
            }

    controller = Controller([("collect_evidence", "complete")], {})
    _, receipt = agent_runtime.run_research_graph(controller, ["KV cache"])
    assert receipt["transitions"][0]["state"] == {
        "phase": "complete",
        "readerAttempt": 2,
        "readSourceIds": ["arxiv-example"],
        "deliveryGatePassed": False,
        "routeCount": 2,
    }


def test_reader_only_controller_starts_at_its_actual_action_without_fake_collection():
    path = [
        "draft_research",
        "polish_research",
        "review_research",
        "route_research",
        "finish_research",
    ]
    session = ScriptedController(script(path), {"abstract": "Reviewed evidence"})
    session.next_action = "draft_research"
    session.receipt = {"attempts": [], "readSourceIds": []}
    controller = ReaderController(session, Deadline())

    result, receipt = agent_runtime.run_research_graph(controller, [])

    assert result == controller.result
    assert session.calls == path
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


@pytest.mark.parametrize(
    "explicit,instance,expected", [(7, 3, 7), (None, 9, 9), (None, 9999, 2048)]
)
def test_v26_instance_step_limits_match_guard_and_receipt(explicit, instance, expected):
    controller = ScriptedController(script(["collect_evidence"]), {})
    controller.max_graph_steps = instance
    guard = agent_runtime.GuardAction(controller, agent_runtime.GraphAudit(), explicit)
    _, receipt = agent_runtime.run_research_graph(controller, [], max_steps=explicit)
    assert guard.max_steps == receipt["maxSteps"] == expected


@pytest.mark.parametrize("explicit", [None, 160])
def test_v26_graph_expands_during_triage_and_enforces_latest_limit(explicit):
    class ExpandingController:
        max_graph_steps = 160
        initial_action = "triage_papers"
        result = {"expanded": True}

        def guard(self, action):
            return action

        def step(self, action):
            self.max_graph_steps = 387
            return "triage_papers"

    controller = ExpandingController()
    events = []
    with pytest.raises(agent_runtime.ResearchGraphStepLimit) as caught:
        agent_runtime.run_research_graph(
            controller, [], max_steps=explicit, on_progress=events.append
        )
    receipt = caught.value.sage_runtime_receipt
    assert receipt["maxSteps"] == receipt["steps"] == 387
    assert events[0]["maxGraphSteps"] == 160
    assert all(event["maxGraphSteps"] == 387 for event in events[1:])
    guard = agent_runtime.GuardAction(controller, agent_runtime.GraphAudit())
    assert guard.max_steps == 387
    controller.max_graph_steps = 9000
    assert guard.max_steps == 2048 == agent_runtime.MAX_DYNAMIC_GRAPH_STEPS


def test_v26_node_progress_is_complete_ordered_and_does_not_dispatch_extra_actions():
    path = ["collect_evidence", "wait_model", "finish_research"]
    controller = ScriptedController(script(path), {})
    stages, events = [], []
    _, receipt = agent_runtime.run_research_graph(
        controller, [], progress=stages.append, on_progress=events.append
    )
    assert receipt["steps"] == len(path)
    assert len(events) == 2 * len(path)
    assert all(set(event) == PROGRESS_KEYS for event in events)
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
    assert stages == []
    assert [event["graphSteps"] for event in events] == [0, 1, 1, 2, 2, 3]
    assert all(event["waitingFor"] == "model" for event in events if event["stage"] == "wait_model")
    assert events[-1]["stage"] == "complete" and events[-1]["waitingFor"] is None
    assert [event["elapsedSeconds"] for event in events] == sorted(
        event["elapsedSeconds"] for event in events
    )


@pytest.mark.parametrize(
    "initial,finish",
    [
        ("triage_papers", "finish_papers"),
        ("draft_pr", "finish_pr"),
        ("review_research", "finish_research"),
    ],
)
@pytest.mark.parametrize("explicit_event", [False, True])
def test_v26_cancellation_runs_only_the_matching_finish(initial, finish, explicit_event):
    event = Event()
    event.set()
    controller = ScriptedController(script([finish]), {"stop_reason": "cancelled"})
    controller.initial_action = initial
    aborted = []
    controller.abort = aborted.append
    if not explicit_event:
        controller.cancel_event = event
    result, receipt = agent_runtime.run_research_graph(
        controller, [], cancel_event=event if explicit_event else None
    )
    assert aborted == ["cancelled"]
    assert controller.calls == [finish]
    assert result["stop_reason"] == "cancelled"
    assert receipt["steps"] == 1 and receipt["status"] == "completed"


def test_v26_cancellation_between_nodes_at_step_limit_still_finishes():
    event = Event()

    class CancellingController(ScriptedController):
        def step(self, action):
            event.set()
            return super().step(action)

    controller = CancellingController(
        [("collect_evidence", "draft_pr"), ("finish_pr", "complete")], {}
    )
    reasons = []
    controller.abort = reasons.append
    _, receipt = agent_runtime.run_research_graph(controller, [], max_steps=1, cancel_event=event)
    assert controller.calls == ["collect_evidence", "finish_pr"]
    assert reasons == ["cancelled"] and receipt["steps"] == 2


def test_v26_progress_reporter_threads_deepcopy_and_callback_isolation():
    events, stages = [], []
    reporter = agent_runtime.ProgressReporter(
        stages.append,
        events.append,
        run_id="run",
        attempt_id="attempt",
        budget_seconds=720,
        hard_limit_seconds=5400,
        max_graph_steps=387,
    )
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda i: reporter.emit(stage="reading", papersCoreDone=i), range(80)))
    assert len(events) == 80
    assert stages == []
    assert [event["seq"] for event in events] == list(range(1, 81))
    assert all(set(event) == PROGRESS_KEYS for event in events)
    events[-1]["papersCoreDone"] = -123
    reporter("reviewing")
    reporter.stage("synthesizing")
    assert stages == ["reviewing", "synthesizing"]
    assert len(events) == 82
    assert [event["stage"] for event in events[-2:]] == ["reviewing", "synthesizing"]
    assert events[-1]["papersCoreDone"] >= 0
    assert events[-1]["runId"] == "run" and events[-1]["attemptId"] == "attempt"
    assert events[-1]["budgetSeconds"] == 720 and events[-1]["hardLimitSeconds"] == 5400

    def broken(_):
        raise RuntimeError("observer failed")

    reporter.progress = broken
    reporter("finishing")
    assert events[-1]["stage"] == "finishing"
    reporter.on_progress = broken
    reporter("complete")


def test_v26_controller_owned_progress_and_reentrant_callback():
    events = []
    reporter = agent_runtime.ProgressReporter(on_progress=events.append)
    controller = ScriptedController(script(["collect_evidence"]), {})
    controller.progress_reporter = reporter
    _, receipt = agent_runtime.run_research_graph(controller, [])
    assert len(events) == 2 and receipt["steps"] == 1

    def callback(event):
        events.append(event)
        if event["stage"] == "outer":
            reporter("inner")

    reporter.on_progress = callback
    reporter("outer")
    assert [event["stage"] for event in events[-2:]] == ["outer", "inner"]


@pytest.mark.parametrize("same_callback", [False, True])
def test_v26_graph_reuses_accumulated_progress_and_attaches_callbacks_once(same_callback):
    events, extra_events, stages, extra_stages = [], [], [], []
    reporter = agent_runtime.ProgressReporter(
        progress=stages.append,
        on_progress=events.append,
        max_graph_steps=160,
        budget_seconds=720,
        hard_limit_seconds=5400,
    )
    reporter.emit(papersCoreDone=25)
    extra_cb = events.append if same_callback else extra_events.append
    extra_stage_cb = stages.append if same_callback else extra_stages.append

    class Controller(ScriptedController):
        def step(self, action):
            following = super().step(action)
            self.progress_reporter.stage(action, papersCoreDone=25 + len(self.calls))
            return following

    path = ["collect_evidence", "assess_evidence", "finish_pr"]
    controller = Controller(script(path), {})
    controller.progress_reporter = reporter
    controller.max_graph_steps = 387
    for _ in range(2):
        reporter.attach(progress=extra_stage_cb, on_progress=extra_cb)
    _, receipt = agent_runtime.run_research_graph(
        controller, [], progress=extra_stage_cb, on_progress=extra_cb
    )

    assert controller.progress_reporter is reporter
    assert receipt["steps"] == len(path)
    assert len(events) == 1 + 3 * len(path)
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
    counts = [event["papersCoreDone"] for event in events]
    assert min(counts) >= 25 and counts == sorted(counts)
    assert all(event["maxGraphSteps"] == 387 for event in events[1:])
    assert all(event["budgetSeconds"] == 720 for event in events)
    assert all(event["hardLimitSeconds"] == 5400 for event in events)
    assert stages == path
    if same_callback:
        assert extra_events == extra_stages == []
    else:
        assert extra_events == events[1:] and extra_stages == stages


def test_v26_progress_attach_is_thread_safe_and_properties_replace_callbacks():
    events, stages = [], []
    reporter = agent_runtime.ProgressReporter()
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(
            pool.map(
                lambda _: reporter.attach(progress=stages.append, on_progress=events.append),
                range(80),
            )
        )
    reporter.attach(max_graph_steps=387, budget_seconds=1200, hard_limit_seconds=5400)
    reporter.stage("reading", papersCoreDone=25)
    assert stages == ["reading"] and len(events) == 1
    assert events[0]["maxGraphSteps"] == 387
    assert events[0]["budgetSeconds"] == 1200 and events[0]["hardLimitSeconds"] == 5400
    assert reporter.progress == stages.append and reporter.on_progress == events.append

    replacement_events, replacement_stages = [], []
    reporter.progress = replacement_stages.append
    reporter.on_progress = replacement_events.append
    reporter("reviewing")
    assert stages == ["reading"] and len(events) == 1
    assert replacement_stages == ["reviewing"] and len(replacement_events) == 1
    reporter.progress = reporter.on_progress = None
    reporter("complete")
    assert replacement_stages == ["reviewing"] and len(replacement_events) == 1
