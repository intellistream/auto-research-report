import json

import httpx
import pytest

from sage_vllm_daily.agents.research import ResearchAgent
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
from sage_vllm_daily.schemas import Analysis, LoopGuardConfig, ReviewIssue


def payload_of(call):
    return json.loads(call["messages"][-1]["content"].split("\n", 1)[1].rsplit("\n", 1)[0])


def agent_for(outputs):
    calls = []

    def respond(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": json.dumps(outputs[len(calls) - 1])},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        })

    agent = ResearchAgent(
        ModelConfig(base_url="https://offline.invalid/v1", model="test"),
        transport=httpx.MockTransport(respond), api_key="offline-placeholder", max_retries=0,
    )
    return agent, calls


def proposal(**changes):
    return {"section_id": "decode", "reason": "修改常规模型计算内核。",
            "evidence_span_ids": ["s1"], **changes}


def test_initial_single_call_resolves_item_ids(snapshot, annotation):
    agent, calls = agent_for([{**annotation, "report_section": proposal()}])
    card = agent.analyze(snapshot.events[0])
    assert len(calls) == 1
    assert card.analysis.problem == annotation["problem"]
    assert card.report_section.status == "proposed"
    assert card.report_section.evidence_item_ids == [card.evidence_items[0].item_id]
    payload = payload_of(calls[0])
    assert payload["source_kind"] == "pr"
    assert "startup_model_prep" in payload["classification_rules"]


@pytest.mark.parametrize("raw", [
    None, [], "decode", {"section_id": ["decode"]},
    proposal(section_id="other"), proposal(section_id="papers"),
    proposal(status="confirmed"), proposal(evidence_span_ids=["invented"]),
    proposal(evidence_span_ids=[]), proposal(section_id=None),
])
def test_bad_classification_preserves_analysis(snapshot, annotation, raw):
    agent, calls = agent_for([{**annotation, "report_section": raw}])
    card = agent.analyze(snapshot.events[0])
    assert len(calls) == 1
    assert card.analysis == Analysis.model_validate(annotation)
    assert card.report_section.status == "needs_review"


def test_missing_live_classification_needs_review(snapshot, annotation):
    agent, _ = agent_for([annotation])
    assert agent.analyze(snapshot.events[0]).report_section.status == "needs_review"


def test_legacy_fixture_keeps_null(snapshot, annotation):
    node = AnalyzeEvents({snapshot.events[0].event_id: annotation}, None, LoopGuardConfig(
        max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120,
    ))
    batch = node.execute({"events": [snapshot.events[0]]})
    assert batch["cards"][0].report_section is None


def test_targeted_revision_preserves_all_other_content(snapshot, annotation):
    agent, calls = agent_for([
        {**annotation, "report_section": proposal()},
        proposal(section_id="request_scheduling", reason="修改模型执行前的主机元数据准备。"),
    ])
    card = agent.analyze(snapshot.events[0])
    issue = ReviewIssue(
        card_id=card.card_id, issue_id="section", field="report_section",
        claim="主要改动对象是运行前准备", issue_type="unsupported", severity="major",
        target="research", source="llm",
    )
    result = agent.revise(card, [issue], card.evidence_items)
    assert len(calls) == 2
    assert result.report_section.section_id == "request_scheduling"
    assert result.report_section.status == "proposed"
    assert result.revision_notes["section"].status == "fixed"
    assert "before=" in result.revision_notes["section"].explanation
    assert card.model_dump(exclude={"report_section", "revision_notes"}) == result.model_dump(
        exclude={"report_section", "revision_notes"})
    payload = payload_of(calls[1])
    assert "candidate_units" not in payload
    assert "new_text" not in json.dumps(calls[1])


def test_explicit_fixture_assignment(snapshot, annotation):
    assignment = {"section_id": None, "reason": "缺少定位证据。", "status": "needs_review"}
    node = AnalyzeEvents(
        {snapshot.events[0].event_id: {**annotation, "report_section": assignment}},
        None, LoopGuardConfig(max_tokens_per_card=16384, max_tool_calls_per_card=16,
                              max_seconds_per_card=120),
    )
    card = node.execute({"events": [snapshot.events[0]]})["cards"][0]
    assert card.report_section.reason == assignment["reason"]


def test_classification_keeps_sibling_repairs(snapshot, annotation):
    event = snapshot.events[0]
    revised = "复用缓冲区，减少分配开销。"
    agent, calls = agent_for([
        {**annotation, "report_section": proposal()},
        {"rewrites": [{"issue_id": "mechanism", "action": "rewrite", "new_text": revised,
                       "citations": [{"evidence_item_id": event.event_id + ":body",
                                      "quote": event.body}],
                       "explanation": "依照原文修订机制。"}]},
        proposal(section_id="request_scheduling"),
    ])
    card = agent.analyze(event)
    issues = [ReviewIssue(card_id=card.card_id, issue_id=field, field=field,
                          claim=card.analysis.mechanism if field == "mechanism" else "归属不当",
                          issue_type="unsupported", severity="major", target="research",
                          source="llm") for field in ("mechanism", "report_section")]
    result = agent.revise(card, issues, card.evidence_items)
    assert len(calls) == 3
    assert result.analysis.mechanism == revised
    assert result.report_section.section_id == "request_scheduling"
    assert all(result.revision_notes[issue.issue_id].status == "fixed" for issue in issues)
    assert payload_of(calls[-1])["mechanism"] == revised
