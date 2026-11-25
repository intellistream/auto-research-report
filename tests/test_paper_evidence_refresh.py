"""A paper's three fields must reflect the evidence available after search."""

import json
from datetime import datetime, timezone

import pytest
from test_research_agent import CONFIG, agent_for

from sage_vllm_daily.agents import Budget, BudgetExceeded
from sage_vllm_daily.agents.research import PAPER_PROMPT, REVISE_PROMPT
from sage_vllm_daily.agents.section import SectionClassifier
from sage_vllm_daily.contracts.report_sections import valid_section_verification
from sage_vllm_daily.operators.review.review import _request_paper_body
from sage_vllm_daily.operators.review.search import SearchAgentNode
from sage_vllm_daily.reporting import ReportProfile
from sage_vllm_daily.review.graph import CardBatch, CardMessage, GraphTrace
from sage_vllm_daily.review.loop import _revise_round
from sage_vllm_daily.review.rules import rule_review
from sage_vllm_daily.runtime.card import _begin_round
from sage_vllm_daily.schemas import (
    Analysis,
    EvidenceCard,
    EvidenceItem,
    LoopGuardConfig,
    PaperEvent,
    PaperSubject,
    ReviewIssue,
    ReviewVerdict,
    SearchOutcome,
)

ABSTRACT = "A scheduler moves KV cache before execution. Experiments show lower latency."
FULL_TEXT = (
    "Evaluation on H100. Model: ExampleLM. Workload: synthetic request replay. "
    "Compared with the earlier server, experiments report latency 100 ms versus 200 ms."
)


def paper_with_search_evidence(source_type="arxiv_section", retrieved_round=1):
    now = datetime(2026, 10, 21, tzinfo=timezone.utc)
    activity = PaperEvent(
        event_id="arxiv:2610.00001:first_submission",
        arxiv_id="2610.00001",
        version="v1",
        title="Synthetic KV serving study",
        url="https://arxiv.org/abs/2610.00001v1",
        event_type="first_submission",
        occurred_at=now,
        observed_at=now,
        abstract=ABSTRACT,
        provenance="synthetic",
    )
    subject = PaperSubject(
        subject_id="arxiv:2610.00001@v1",
        arxiv_id=activity.arxiv_id,
        version=activity.version,
        title=activity.title,
        url=activity.url,
        observed_at=now,
        provenance="synthetic",
        activity_events=[activity],
    )
    initial = EvidenceItem(
        item_id="abstract",
        source_type="arxiv_abstract",
        locator=str(subject.url),
        text=ABSTRACT,
        retrieved_at=now,
        retrieved_round=0,
    )
    added = EvidenceItem(
        item_id="experiment",
        source_type=source_type,
        locator="https://arxiv.org/html/2610.00001v1#S4",
        text=FULL_TEXT,
        retrieved_at=now,
        retrieved_round=retrieved_round,
    )
    card = EvidenceCard(
        event=subject,
        analysis=Analysis(
            relevant=True,
            relevance_reason="推理服务调度。",
            category="kv_cache",
            problem="请求等待缓存搬运。",
            mechanism="Key idea：提前搬运缓存。\nDesign：\n1. 调度器提前发起搬运。",
            evidence_level="end_to_end",
            performance_summary="摘要报告响应延迟降低。",
            limitations=["STALE_ABSTRACT_ONLY：只有摘要，尚未取得实验材料。", "Ascend 未验证。"],
            evidence_quotes=[ABSTRACT],
        ),
        analysis_source="fixture",
        evidence_items=[initial, added],
        round=1,
        review_history=[
            ReviewVerdict(
                card_id=subject.subject_id, round=0, decision="pass", issues=[], claim_checks=[]
            )
        ],
    )
    issue = ReviewIssue(
        card_id=card.card_id,
        issue_id="conditions",
        field="conditions",
        claim="需要实验配置和对照结果。",
        issue_type="condition_missing",
        severity="major",
        target="search",
        source="rule",
        search_hint="Read the experimental setup.",
    )
    return card, issue


def refreshed_analysis():
    return {
        "relevant": True,
        "relevance_reason": "直接优化推理服务缓存调度。",
        "category": "kv_cache",
        "problem": "请求在缓存准备期间等待。",
        "mechanism": "Key idea：提前安排缓存。\nDesign：\n1. 调度器将缓存搬运提前到请求执行之前。",
        "evidence_level": "end_to_end",
        "performance_summary": "在 H100、ExampleLM 和请求回放中，时延为 100 ms，对照为 200 ms。",
        "limitations": ["Ascend 未验证。"],
        "evidence_quotes": [FULL_TEXT],
    }


@pytest.mark.parametrize("source_type", ["arxiv_section", "arxiv_table"])
def test_new_paper_experiment_refreshes_all_fields_and_remains_pending(source_type):
    card, issue = paper_with_search_evidence(source_type)
    budget = Budget(card.card_id)
    card.report_section = SectionClassifier(CONFIG, budget=budget).verify(card).report_section
    assert valid_section_verification(card)
    before = card.model_dump(mode="json")
    response = refreshed_analysis()
    agent, requests = agent_for(response, budget=budget)
    verdict = ReviewVerdict(
        card_id=card.card_id, round=card.round, decision="revise", issues=[issue], claim_checks=[]
    )

    revised = _revise_round(card, verdict, agent, budget)

    assert revised.analysis == Analysis.model_validate(response)
    assert revised.analysis.limitations == ["Ascend 未验证。"]
    assert revised.event == card.event
    assert revised.evidence_items == card.evidence_items
    assert revised.review_history == card.review_history
    assert revised.round == card.round == 1
    assert revised.final_status == "pending" and revised.review_status == "needs_review"
    assert not valid_section_verification(revised)
    assert card.model_dump(mode="json") == before
    assert len(requests) == 1 and budget.tokens == 20
    assert PAPER_PROMPT in requests[0]["messages"][0]["content"]
    payload = json.loads(requests[0]["messages"][1]["content"].split("\n", 1)[1].rsplit("\n", 1)[0])
    assert {x["item_id"] for x in payload["evidence"]} == {"abstract", "experiment"}
    assert "STALE_ABSTRACT_ONLY" not in requests[0]["messages"][1]["content"]
    assert agent.trace.records[-1]["kind"] == "paper_evidence_refresh"


@pytest.mark.parametrize("retrieved_round,card_round", [(0, 1), (1, 2)])
def test_old_full_text_does_not_repeat_whole_paper_refresh(retrieved_round, card_round):
    card, issue = paper_with_search_evidence(retrieved_round=retrieved_round)
    card.round = card_round
    agent, requests = agent_for(
        {
            "rewrites": [
                {
                    "issue_id": issue.issue_id,
                    "action": "cannot_fix",
                    "explanation": "No additional evidence.",
                }
            ]
        }
    )
    revised = agent.revise(card, [issue], card.evidence_items)
    assert revised.analysis == card.analysis
    assert len(requests) == 1
    assert REVISE_PROMPT in requests[0]["messages"][0]["content"]
    assert not any(x["kind"] == "paper_evidence_refresh" for x in agent.trace.records)


def test_new_metadata_alone_does_not_trigger_full_text_refresh():
    card, issue = paper_with_search_evidence(source_type="arxiv_abstract")
    agent, requests = agent_for(
        {
            "rewrites": [
                {
                    "issue_id": issue.issue_id,
                    "action": "cannot_fix",
                    "explanation": "No full-text evidence.",
                }
            ]
        }
    )
    revised = agent.revise(card, [issue], card.evidence_items)
    assert revised.analysis == card.analysis
    assert REVISE_PROMPT in requests[0]["messages"][0]["content"]


def test_classification_only_fix_does_not_regenerate_paper_prose():
    card, issue = paper_with_search_evidence()
    issue = issue.model_copy(update={"field": "report_section", "target": "research"})
    agent, requests = agent_for(None)
    revised = agent.revise(card, [issue], card.evidence_items)
    assert revised.analysis == card.analysis
    assert revised.report_section.section_id == "papers"
    assert requests == []


def test_paper_refresh_obeys_the_existing_card_budget():
    card, issue = paper_with_search_evidence()
    budget = Budget(card.card_id, max_tokens=20)
    budget.tokens = 20
    agent, requests = agent_for(refreshed_analysis(), budget=budget)
    with pytest.raises(BudgetExceeded):
        agent.revise(card, [issue], card.evidence_items)
    assert requests == []


def test_relevant_abstract_only_card_requests_primary_experiment_before_pass():
    card, _ = paper_with_search_evidence()
    complete = ReviewVerdict(
        card_id=card.card_id, round=card.round, decision="pass", issues=[], claim_checks=[]
    )
    assert _request_paper_body(card, complete) is complete
    card.evidence_items = card.evidence_items[:1]
    routed = _request_paper_body(card, complete)
    assert routed.decision == "revise"
    assert routed.issues[0].target == "search"
    assert routed.issues[0].needs_evidence
    assert "paper_tables paper_sections" in routed.issues[0].search_hint


def test_partial_paper_search_reaches_fresh_analysis_and_preserves_the_missed_issue():
    card, issue = paper_with_search_evidence()
    original, found = card.evidence_items
    card.evidence_items = [original]
    other = ReviewIssue(
        card_id=card.card_id,
        issue_id="other-setting",
        field="conditions",
        claim="需要明确上下文长度。",
        issue_type="condition_missing",
        target="search",
        severity="major",
        source="rule",
        search_hint="Read the context length.",
    )

    class PaperSearch:
        def search(self, card, issues, round):
            return [found], [
                SearchOutcome(issue_id=issue.issue_id, found=True, new_item_ids=[found.item_id]),
                SearchOutcome(issue_id=other.issue_id, found=False, new_item_ids=[]),
            ]

    context = CardBatch("paper-run", {"trace": GraphTrace()}, (card.card_id,))
    message = CardMessage("paper-run", card, Budget(card.card_id), context)
    _begin_round(message)
    message.verdict = ReviewVerdict(
        card_id=card.card_id,
        round=message.round,
        decision="revise",
        issues=[issue, other],
        claim_checks=[],
    )
    guard = LoopGuardConfig(
        max_tokens_per_card=4096, max_tool_calls_per_card=5, max_seconds_per_card=30
    )
    SearchAgentNode(guard, agent=PaperSearch(), targeted_rework=True).step(message)
    assert message.status == "in_loop"
    assert card.evidence_items == [original, found]
    assert [outcome["found"] for outcome in message.record["search_outcomes"]] == [True, False]


def test_paper_quality_needs_a_dataset_and_comparators_without_an_unrelated_gpu():
    card, _ = paper_with_search_evidence(source_type="arxiv_table")
    table = (
        "Table 2\nTable 2: Reconstruction Quality\nModel | FAD\n"
        "AudioCodec | 1.17\nOriginalCodec | 2.30"
    )
    card.evidence_items[1] = card.evidence_items[1].model_copy(update={"text": table})
    card.analysis.evidence_quotes = [table]
    card.analysis.limitations = []
    result = "在音频评测集上，AudioCodec 的音质 FAD 为 1.17，相比对照 OriginalCodec 的 2.30 更低。"
    card.analysis.performance_summary = result
    issues = rule_review(card, profile=ReportProfile.inference())
    assert not any(issue.issue_type == "condition_missing" for issue in issues)
    implicit = "在音频评估集上，AudioCodec 的音质 FAD 为 1.17，低于 OriginalCodec 的 2.30。"
    card.analysis.performance_summary = implicit
    issues = rule_review(card, profile=ReportProfile.inference())
    assert not any(issue.issue_type == "condition_missing" for issue in issues)
    card.analysis.performance_summary = implicit.replace("OriginalCodec", "UnknownCodec")
    issues = rule_review(card, profile=ReportProfile.inference())
    assert any(
        issue.issue_type == "condition_missing" and "baseline" in issue.claim for issue in issues
    )
    card.analysis.performance_summary = result + "推理速度提升 3%。"
    issues = rule_review(card, profile=ReportProfile.inference())
    assert any(
        issue.issue_type == "condition_missing" and "hardware" in issue.claim for issue in issues
    )


@pytest.mark.parametrize("citation,accepted", [("s3", True), ("s1", False), ("unknown", False)])
def test_paper_refresh_repairs_omitted_setup_span_without_rewriting_claims(citation, accepted):
    card, issue = paper_with_search_evidence()
    setup = card.evidence_items[-1].model_copy(
        update={
            "item_id": "setup",
            "locator": "https://arxiv.org/html/2610.00001v1#S3",
            "text": "The 16 GPUs used replayed server requests.",
        }
    )
    card.evidence_items.append(setup)
    analysis = refreshed_analysis()
    analysis["evidence_quotes"] = []
    analysis["evidence_span_ids"] = ["s1", "s2"]
    analysis["performance_summary"] = "在 16 块 H100 上，时延为 100 ms，对照为 200 ms。"
    agent, requests = agent_for(None, sequence=[analysis, {"evidence_span_ids": [citation]}])

    proposed = agent.revise(card, [issue], card.evidence_items)

    assert len(requests) == 2
    assert proposed.analysis.performance_summary == analysis["performance_summary"]
    assert (setup.text in proposed.analysis.evidence_quotes) is accepted
    assert proposed.final_status == "pending"
