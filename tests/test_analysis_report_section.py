import json

import httpx
import pytest

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.agents.research import ResearchAgent
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents, InitialAnalysisFailed
from sage_vllm_daily.schemas import Analysis, LoopGuardConfig, ReviewIssue

CONFIG = ModelConfig(base_url="https://offline.invalid/v1", model="test")


def payload_of(call):
    return json.loads(call["messages"][-1]["content"].split("\n", 1)[1].rsplit("\n", 1)[0])


def agent_for(outputs):
    calls = []

    def respond(request):
        calls.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": json.dumps(outputs[len(calls) - 1])},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            },
        )

    return ResearchAgent(
        CONFIG, transport=httpx.MockTransport(respond), api_key="offline-placeholder", max_retries=0
    ), calls


def proposal(**changes):
    return {
        "primary_change": "Common model compute",
        "primary_span_id": "s1",
        "context_only": "None",
        "section_id": "decode",
        "reason": "Common model compute.",
        "evidence_span_ids": ["s1"],
        **changes,
    }


def live_node(agent, *, max_tokens=16384, checkpoint_path=None):
    def factory(config, *, budget, trace):
        agent.budget, agent.trace = budget, trace
        return agent

    return AnalyzeEvents(
        None,
        CONFIG,
        LoopGuardConfig(
            max_tokens_per_card=max_tokens, max_tool_calls_per_card=16, max_seconds_per_card=120
        ),
        agent_factory=factory,
        checkpoint_path=checkpoint_path,
    )


def issue(card, field):
    return ReviewIssue(
        card_id=card.card_id,
        issue_id=field,
        field=field,
        claim=card.analysis.mechanism if field == "mechanism" else "Wrong placement",
        issue_type="unsupported",
        severity="major",
        target="research",
        source="llm",
    )


def test_live_two_calls_isolate_schema_and_share_budget(snapshot, annotation):
    event = snapshot.events[0]
    agent, calls = agent_for([proposal(), annotation])
    batch = live_node(agent).execute({"events": [event]})
    card = batch["cards"][0]
    assert len(calls) == 2
    assert card.analysis == Analysis.model_validate(annotation)
    assert card.report_section.status == "proposed"
    assert card.report_section.evidence_item_ids == [event.event_id + ":body"]
    assert agent.budget is batch["budgets"][event.event_id]
    assert agent.section_classifier().budget is agent.budget
    assert agent.budget.tokens == 40
    short_system = calls[0]["messages"][0]["content"]
    body_system = calls[1]["messages"][0]["content"]
    assert "performance_summary" not in short_system and '"category"' not in short_system
    assert '"report_section"' not in body_system and "stage-role-v4" not in body_system
    assert payload_of(calls[0])["source_kind"] == "pr"
    assert "source_spans" not in payload_of(calls[1])
    assert calls[0]["max_tokens"] == 512


@pytest.mark.parametrize(
    "raw",
    [
        None,
        [],
        "decode",
        {"section_id": ["decode"]},
        proposal(section_id="other"),
        proposal(section_id="papers"),
        proposal(status="confirmed"),
        proposal(evidence_span_ids=["invented"]),
        proposal(evidence_span_ids=[]),
        proposal(section_id=None),
    ],
)
def test_bad_first_classification_preserves_valid_body(snapshot, annotation, raw):
    agent, calls = agent_for([raw, annotation])
    card = live_node(agent).execute({"events": [snapshot.events[0]]})["cards"][0]
    assert len(calls) == 2
    assert card.analysis == Analysis.model_validate(annotation)
    assert card.report_section.status == "needs_review"


def test_research_analysis_alone_is_body_only(snapshot, annotation):
    agent, calls = agent_for([annotation])
    card = agent.analyze(snapshot.events[0])
    assert card.report_section is None
    assert len(calls) == 1
    assert '"report_section"' not in calls[0]["messages"][0]["content"]


@pytest.mark.parametrize("budget_failure", [False, True])
def test_body_failure_keeps_classification_in_durable_checkpoint(
    snapshot, tmp_path, budget_failure
):
    event = snapshot.events[0]
    path = tmp_path / "failure.json"
    agent, calls = agent_for([proposal(), {}])
    node = live_node(agent, max_tokens=20 if budget_failure else 16384, checkpoint_path=path)
    with pytest.raises(InitialAnalysisFailed):
        node.execute({"snapshot": snapshot, "events": [event]})
    data = json.loads(path.read_text("utf-8"))
    assert data["cards"] == []
    failure = data["failures"][0]
    assert failure["event_id"] == event.event_id
    assert failure["error_type"] == ("BudgetExceeded" if budget_failure else "HarnessError")
    assert failure["report_section"]["section_id"] == "decode"
    assert failure["report_section"]["status"] == "proposed"
    assert len(calls) == (1 if budget_failure else 2)


def test_targeted_revision_preserves_all_nonclassification_content(snapshot, annotation):
    from sage_vllm_daily.editorial.card_output import assemble_report_card
    from sage_vllm_daily.editorial.protected_results import UnitPacket

    event = snapshot.events[0]
    agent, calls = agent_for([proposal(), annotation, proposal(section_id="request_scheduling")])
    card = live_node(agent).execute({"events": [event]})["cards"][0]
    source = card.evidence_items[0]
    packet = UnitPacket.model_validate(
        {
            "sources": {source.item_id: source.text},
            "contexts": [{"context_id": "c"}],
            "units": [
                {
                    "kind": "statement",
                    "unit_id": "u",
                    "context_id": "c",
                    "subject": "Source",
                    "metric": "scope",
                    "predicate": "Original statement",
                    "source_refs": [{"source_id": source.item_id, "quote": source.text}],
                }
            ],
        }
    )
    card = assemble_report_card(card, intro="Preserved writer introduction.", packet=packet)
    result = agent.revise(card, [issue(card, "report_section")], card.evidence_items)
    assert len(calls) == 3
    assert result.report_section.section_id == "request_scheduling"
    assert result.report_section.status == "proposed"
    assert result.revision_notes["report_section"].status == "fixed"
    assert "before=" in result.revision_notes["report_section"].explanation
    assert result.report_content is not None
    assert card.model_dump(exclude={"report_section", "revision_notes"}) == result.model_dump(
        exclude={"report_section", "revision_notes"}
    )
    assert "candidate_units" not in payload_of(calls[2])
    assert "new_text" not in json.dumps(calls[2])


def test_mixed_revision_classification_survives_sibling_budget_failure(snapshot, annotation):
    event = snapshot.events[0]
    agent, calls = agent_for([proposal(), annotation, proposal(section_id="request_scheduling")])
    card = live_node(agent).execute({"events": [event]})["cards"][0]
    agent.budget = Budget(event.event_id, max_tokens=20)
    result = agent.revise(
        card, [issue(card, "mechanism"), issue(card, "report_section")], card.evidence_items
    )
    assert len(calls) == 3
    assert agent.budget.tokens == 20
    assert result.report_section.section_id == "request_scheduling"
    assert result.revision_notes["report_section"].status == "fixed"
    assert result.revision_notes["mechanism"].status == "cannot_fix"
    assert result.model_dump(exclude={"report_section", "revision_notes"}) == card.model_dump(
        exclude={"report_section", "revision_notes"}
    )
    assert "candidate_units" not in payload_of(calls[-1])


def test_legacy_fixture_keeps_null(snapshot, annotation):
    node = AnalyzeEvents(
        {snapshot.events[0].event_id: annotation},
        None,
        LoopGuardConfig(
            max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
        ),
    )
    card = node.execute({"events": [snapshot.events[0]]})["cards"][0]
    assert card.report_section is None


def test_explicit_fixture_assignment(snapshot, annotation):
    assignment = {"section_id": None, "reason": "No source position yet.", "status": "needs_review"}
    node = AnalyzeEvents(
        {snapshot.events[0].event_id: {**annotation, "report_section": assignment}},
        None,
        LoopGuardConfig(
            max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
        ),
    )
    card = node.execute({"events": [snapshot.events[0]]})["cards"][0]
    assert card.report_section.reason == assignment["reason"]
