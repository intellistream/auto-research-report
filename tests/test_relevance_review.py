"""T14: shared acceptance cases for the reference and actual SAGE feedback graph."""

import html
import json
import socket
from datetime import date

import httpx
import pytest

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.agents.research import ResearchAgent
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.eval.seeds import analysis, load_gold
from sage_vllm_daily.reporting import compose_report, relevance_counts, render_structured_report
from sage_vllm_daily.review.fakes import FixtureSearcher, ScriptedResearcher
from sage_vllm_daily.review.graph import ExplodeCards, is_terminal
from sage_vllm_daily.review.loop import CompositeReviewer, _claims, run_review_loop
from sage_vllm_daily.review.profile import ReportProfile
from sage_vllm_daily.review.report_loop import rule_review_report
from sage_vllm_daily.review.rules import rule_review
from sage_vllm_daily.schemas import (
    Analysis,
    ClaimCheck,
    EvidenceCard,
    EvidenceItem,
    LoopGuardConfig,
    ReviewIssue,
    ReviewVerdict,
)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("SAGE_CODEX_API_KEY", raising=False)
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("network"))


@pytest.fixture
def guard():
    return LoopGuardConfig(
        max_tokens_per_card=10000, max_tool_calls_per_card=16, max_seconds_per_card=60
    )


@pytest.fixture
def gold(snapshot):
    text = (
        "SYNTHETIC fixture. Kernel latency reduced from 100 us to 80 us. "
        "Hardware: synthetic GPU. Model: synthetic model. Workload: synthetic workload. "
        "Baseline revision: fixture-before."
    )
    event = snapshot.events[0].model_copy(update={"body": text}, deep=True)
    return EvidenceCard(
        event=event,
        analysis=Analysis(
            relevant=True,
            relevance_reason="Kernel latency improvement.",
            category="kernel",
            problem="Kernel latency.",
            mechanism="Kernel optimization.",
            evidence_level="microbenchmark",
            performance_summary="Kernel latency reduced from 100 us to 80 us.",
            limitations=[text],
            evidence_quotes=[text],
        ),
        analysis_source="fixture",
        evidence_items=[
            EvidenceItem(
                item_id="body",
                source_type="pr_body",
                locator=str(event.url),
                text=text,
                retrieved_at=event.observed_at,
                retrieved_round=0,
            )
        ],
    )


def irrelevant(card):
    result = card.model_copy(deep=True)
    result.analysis = Analysis(
        relevant=False,
        relevance_reason="Documentation only.",
        category="other",
        problem="",
        mechanism="",
        evidence_level="none",
        performance_summary=None,
        limitations=[],
        evidence_quotes=[],
    )
    return result


@pytest.fixture(params=["reference", "graph"])
def execute(request, card_graph_runner, guard):
    def run(card, researcher, reviewer=None):
        log = []
        budget = Budget.from_config(card.card_id, guard, clock=lambda: 0.0)
        agents = dict(
            reviewer=reviewer or CompositeReviewer(),
            searcher=FixtureSearcher(),
            researcher=researcher,
        )
        if request.param == "reference":
            result = run_review_loop(card, **agents, guard=guard, budget=budget, review_log=log)
        else:
            batch = card_graph_runner(
                {"cards": [card], "budgets": {card.card_id: budget}}, guard, **agents
            )
            result, log = batch["cards"][0], batch["review_log"]
        return result, log

    return run


def researcher_response(response):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": json.dumps(response)}, "finish_reason": "stop"}
                ],
                "usage": {"total_tokens": 20},
            },
        )

    return ResearchAgent(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="offline-placeholder",
        transport=httpx.MockTransport(handler),
        max_retries=0,
    ), requests


def test_false_irrelevance_full_reanalysis_and_normal_review(execute, gold):
    card = irrelevant(gold)
    response = gold.analysis.model_dump()
    response["report_section"] = {
        "section_id": "decode",
        "reason": "优化常规模型计算内核。",
        "evidence_span_ids": ["s1"],
    }
    agent, requests = researcher_response(response)

    class SemanticReviewer:
        def review(self, card, round):
            # This fixture explicitly approves each semantic claim, including placement.
            # Rule-only review must never promote a new proposal to confirmed.
            return ReviewVerdict(
                card_id=card.card_id, round=round, decision="pass", issues=[],
                claim_checks=[ClaimCheck(field=field, claim=claim, verdict="supported",
                                         evidence_item_ids=ids)
                              for field, claim, ids in _claims(card)],
            )

    result, log = execute(card, agent, CompositeReviewer(llm=SemanticReviewer()))
    assert result.analysis == gold.analysis and result.review_status == "auto_passed"
    assert result.report_section.status == "confirmed"
    assert any(check.field == "report_section" for check in result.review_history[-1].claim_checks)
    assert [r["verdict"]["decision"] for r in log] == ["revise", "pass"]
    assert all(i["field"] == "relevance" for i in log[0]["verdict"]["issues"])
    assert result.event == card.event and result.evidence_items == card.evidence_items
    assert all(n.status == "fixed" for n in result.revision_notes.values())
    assert all(n.explanation == "重新分析：判定为性能相关" for n in result.revision_notes.values())
    payload = requests[0]["messages"][1]["content"]
    assert "candidate_units" not in payload and "Documentation only" not in payload
    assert relevance_counts([result], log) == {
        "irrelevant_cards": 1,
        "confirmed_irrelevant_cards": 0,
        "reclassified_relevant_cards": 1,
    }


def test_still_irrelevant_cannot_fix_escalates_into_report(execute, gold):
    card = irrelevant(gold)
    agent, requests = researcher_response(card.analysis.model_dump())
    result, log = execute(card, agent)
    assert not result.analysis.relevant and result.review_status == "escalated"
    assert len(requests) == 1 and log[-1]["guard"] == "no_progress"
    assert all(n.status == "cannot_fix" for n in result.revision_notes.values())
    assert all(n.explanation == "重新分析仍判定为不相关" for n in result.revision_notes.values())
    report = compose_report(date(2026, 10, 24), [result], synthetic=True, collection_complete=True)
    assert [s.key for s in report.sections if s.entries] == ["pending"]
    assert "不相关判定存疑" in render_structured_report(report)
    assert "今日无更新" not in report.notice
    assert rule_review_report(report, [result]) == []


def test_confirmed_irrelevant_passes_without_claim_coverage(execute, examples):
    card = next(c for c in load_gold(examples / "eval") if not c.relevant)

    class Accept:
        def review(self, card, round):
            return ReviewVerdict(
                card_id=card.card_id, round=round, decision="pass", issues=[], claim_checks=[]
            )

    researcher = ScriptedResearcher(never_fix=True)
    result, log = execute(card, researcher, Accept())
    assert result.review_status == "auto_passed" and result.round == 1 and not result.relevant
    assert researcher.calls == 0
    report = compose_report(date(2026, 10, 24), [result], synthetic=True)
    assert all(not section.entries for section in report.sections)
    assert rule_review_report(report, [result]) == []
    assert relevance_counts([result], log)["confirmed_irrelevant_cards"] == 1


def test_v2_production_reanalysis_fails_closed(execute, examples):
    card = load_gold(examples / "eval")[0].model_copy(update={"relevant": False}, deep=True)
    agent, requests = researcher_response({})
    result, log = execute(card, agent)
    assert result.final_status == "escalated" and not result.relevant
    assert not requests and log[-1]["guard"] == "no_progress"
    assert all(n.status == "cannot_fix" for n in result.revision_notes.values())
    assert analysis(result) == analysis(card)


def test_scripted_full_reanalysis(execute, gold):
    result, log = execute(
        irrelevant(gold), ScriptedResearcher(reanalysis=gold.analysis.model_dump())
    )
    assert result.analysis == gold.analysis and result.final_status == "passed"
    assert len(log) == 2


def test_failed_reanalysis_stays_blocking_if_llm_changes_its_mind(execute, gold):
    card = irrelevant(gold)
    card.evidence_items[0].text = "Reuses the cache to avoid redundant projection launches."

    class InconsistentReviewer:
        def review(self, card, round):
            return ReviewVerdict(
                card_id=card.card_id,
                round=round,
                decision="revise" if round == 1 else "pass",
                claim_checks=[],
                issues=[
                    ReviewIssue(
                        issue_id="relevance",
                        card_id=card.card_id,
                        field="relevance",
                        claim="Qualitative inference optimization was misclassified.",
                        issue_type="unsupported",
                        severity="blocker",
                        target="research",
                        source="llm",
                    )
                ]
                if round == 1
                else [],
            )

    result, log = execute(card, ScriptedResearcher(never_fix=True), InconsistentReviewer())
    assert not result.analysis.relevant and result.final_status == "escalated"
    assert log[-1]["guard"] == "no_progress"
    assert all(note.status == "cannot_fix" for note in result.revision_notes.values())


@pytest.mark.parametrize(
    "text",
    [
        "Latency reduced from 10 ms to 8 ms.",
        "Kernel latency: 80 us.",
        "Throughput 1000 tok/s.",
        "Service throughput: 30 req/s.",
        "显存降低至 8 GB。",
        "吞吐提升 20%。",
        "Speedup: 2x.",
        "Speedup of 2.",
        "Benchmark results\n| kernel | latency (us) |\n| --- | --- |\n| before | 100 |\n| after | 80 |",
        "Benchmark results\n| case | before (ms) | after (ms) |\n| --- | --- | --- |\n| decode | 100 | 80 |",
        "CI passed.\nInference latency reduced by 10%.",
    ],
)
def test_rule_detects_performance_in_any_evidence(gold, text):
    card = irrelevant(gold)
    card.evidence_items[0].text = "Documentation only; perf TODO."
    extra = card.evidence_items[0].model_copy(
        update={
            "item_id": "comment",
            "locator": "comment",
            "text": text,
            "source_type": "issue_comment",
        }
    )
    card.evidence_items.append(extra)
    issues = rule_review(card, profile=ReportProfile())
    assert issues and all(
        i.field == "relevance" and i.target == "research" and i.severity == "blocker"
        for i in issues
    )
    assert all(i.claim.startswith("证据含性能测量：") and len(i.claim) < 260 for i in issues)


@pytest.mark.parametrize(
    "text",
    [
        "Correctness tests: 100% passed in 3 ms.",
        "CI latency reduced from 20 s to 10 s.",
        "Kernel correctness: memory comparison passed at 100%.",
        "CI runtime of inference tests reduced to 1 s.",
        "pytest duration 12 s; perf tests disabled.",
        "perf cleanup, no benchmark results.",
        "Accuracy 提升 5%; coverage 提升 20%.",
        "性能文档链接修改，PR 123。",
        "CI\n| job | duration (ms) |\n| --- | --- |\n| pytest | 100 |",
        "Benchmark correctness\n| test | accuracy (%) |\n| --- | --- |\n| matmul | 100 |",
    ],
)
def test_rule_ignores_non_performance_numbers(gold, text):
    card = irrelevant(gold)
    card.evidence_items[0].text = text
    assert rule_review(card, profile=ReportProfile()) == []


def test_routing_only_review_disabled_and_empty_bypass(gold, guard):
    card = irrelevant(gold)
    assert not is_terminal(ExplodeCards("run", guard).execute({"cards": [card]})[0])
    assert is_terminal(ExplodeCards("run", guard, no_review=True).execute({"cards": [card]})[0])
    assert is_terminal(ExplodeCards("run", guard).execute({"cards": []})[0])
    for status in ("passed", "escalated"):
        message = ExplodeCards("run", guard).execute({"cards": [card]})[0]
        message.status = status
        assert is_terminal(message)


def test_reanalysis_uses_later_round_evidence_and_keeps_state(gold):
    card = irrelevant(gold)
    card.round = 2
    card.evidence_items.append(
        card.evidence_items[0].model_copy(
            update={
                "item_id": "later",
                "locator": "later",
                "retrieved_round": 2,
                "text": "New measurement: kernel latency 42 us.",
            }
        )
    )
    issues = rule_review(card, profile=ReportProfile())
    response = gold.analysis.model_dump()
    response["performance_summary"] = "Kernel latency 42 us."
    response["evidence_quotes"] = [card.evidence_items[-1].text]
    agent, requests = researcher_response(response)
    result = agent.revise(card, issues, card.evidence_items[:1])
    assert result.round == 2 and result.evidence_items == card.evidence_items
    wrapped = requests[0]["messages"][1]["content"]
    payload = json.loads(html.unescape(wrapped.split("\n", 1)[1].rsplit("\n", 1)[0]))
    assert len(payload["evidence"]) == 2


@pytest.mark.parametrize("invalid", ["number", "quote"])
def test_reanalysis_keeps_numeric_and_verbatim_quote_checks(gold, invalid):
    card = irrelevant(gold)
    response = gold.analysis.model_dump()
    if invalid == "number":
        response["performance_summary"] = "Latency 987654 us."
    else:
        response["evidence_quotes"] = ["Invented source quotation"]
    agent, _ = researcher_response(response)
    with pytest.raises(ValueError):
        agent.revise(card, rule_review(card, profile=ReportProfile()), card.evidence_items)


def test_legacy_escalated_irrelevant_without_history_still_warns(gold):
    card = irrelevant(gold)
    card.final_status = card.review_status = "escalated"
    report = compose_report(date(2026, 10, 24), [card], synthetic=True)
    pending = next(s for s in report.sections if s.key == "pending")
    assert pending.entries[0].unresolved[0] == "不相关判定存疑"
