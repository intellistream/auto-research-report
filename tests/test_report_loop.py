"""Offline report state machine, adversarial drafts and real SAGE integration."""

import html
import json
import socket
from datetime import date

import httpx
import pytest

from sage_vllm_daily.agents import Budget, LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.pipeline import RenderDraft, ReportReviewLoopOperator, SaveRun, run_pipeline
from sage_vllm_daily.reporting import (
    ReportProfile,
    StructuredReport,
    compose_report,
    plain,
    render_structured_report,
)
from sage_vllm_daily.review.report_loop import (
    ExtractiveComposer,
    LLMReportReviewer,
    report_content_hash,
    rule_review_report,
    run_report_review_loop,
)
from sage_vllm_daily.schemas import (
    Analysis,
    EvidenceCard,
    EvidenceCardV2,
    LoopGuardConfig,
    ReviewIssue,
    ReviewVerdict,
)

DAY = date(2026, 10, 24)


@pytest.fixture
def cards(snapshot, examples):
    annotations = json.loads((examples / "annotations.json").read_text(encoding="utf-8"))
    cards = [
        EvidenceCard(
            event=event,
            analysis=Analysis.model_validate(annotations[event.event_id]),
            analysis_source="fixture",
        )
        for event in snapshot.events
        if event.event_id in annotations
    ]
    passed = next(card for card in cards if card.card_id == "synthetic-kernel-1")
    pending = next(card for card in cards if card.analysis.relevant and card is not passed)
    passed.review_status, passed.final_status = "auto_passed", "passed"
    pending.review_status, pending.final_status, pending.round = "escalated", "escalated", 1
    pending.review_history = [
        ReviewVerdict(
            card_id=pending.card_id,
            round=1,
            decision="escalate",
            issues=[
                ReviewIssue(
                    issue_id="missing",
                    card_id=pending.card_id,
                    field="performance",
                    claim="Missing comparable benchmark",
                    issue_type="evidence_gap",
                    target="human",
                    severity="major",
                    source="rule",
                )
            ],
            claim_checks=[],
            escalate_reason="Missing comparable benchmark",
        )
    ]
    return [passed, pending]


@pytest.fixture
def guard():
    return LoopGuardConfig(
        max_tokens_per_card=100, max_tool_calls_per_card=4, max_seconds_per_card=60
    )


def compose(cards, **kwargs):
    return compose_report(DAY, cards, synthetic=True, collection_complete=True, **kwargs)


def section(report, key):
    return next(item for item in report.sections if item.key == key)


def body_entry(report):
    return next(
        s.entries[0] for s in report.sections if s.key in {"ascend", "upstream"} and s.entries
    )


class NeverFix:
    def revise(self, report, cards, issues, **kwargs):
        return report


class Dispute:
    def __init__(self, changing=False):
        self.changing = changing

    def review(self, report, cards, *, budget, profile):
        issue = ReviewIssue(
            issue_id=f"model-{budget.round}",
            card_id=report.report_id,
            field="format",
            claim="ranking requires review" + (str(budget.round) if self.changing else ""),
            issue_type="format",
            target="research",
            severity="major",
            source="llm",
        )
        return ReviewVerdict(
            card_id=report.report_id,
            round=budget.round,
            decision="revise",
            issues=[issue],
            claim_checks=[],
        )


def test_pass_offline_without_mutation(cards, guard, monkeypatch):
    monkeypatch.delenv("SAGE_CODEX_API_KEY", raising=False)
    monkeypatch.setattr(socket, "socket", lambda *a, **kw: pytest.fail("network access"))
    report = compose(cards)
    original = report.model_dump_json(), [c.model_dump_json() for c in cards]
    result = run_report_review_loop(report, cards, guard)
    assert result.status == "auto_passed"
    assert [v.decision for v in result.history] == ["pass"]
    assert result.review_log[0]["usage"]["tokens"] == 0
    assert original == (report.model_dump_json(), [c.model_dump_json() for c in cards])
    assert [s.title for s in report.sections] == [
        "本日重点",
        "vLLM-Ascend",
        "上游 vLLM",
        "论文与文章",
        "待核实",
    ]
    text = render_structured_report(report)
    main, pending = text.split("## 待核实")
    assert plain(cards[1].event.title) not in main
    assert plain(cards[1].event.title) in pending
    assert "Missing comparable benchmark" in pending
    assert all(entry.source_url for s in report.sections for entry in s.entries)


def test_revise_then_pass_restores_numbers_and_status(cards, guard):
    report = compose(cards)
    body_entry(report).facts["性能证据"] = "Latency decreased from 100 us to 1 us."
    body_entry(report).facts["抓取时状态"] = "closed"
    result = run_report_review_loop(report, cards, guard)
    assert [v.decision for v in result.history] == ["revise", "pass"]
    assert any(i.issue_type == "number_mismatch" for i in result.history[0].issues)
    assert result.report == compose(cards)
    for record in result.review_log:
        before = StructuredReport.model_validate(record["before"])
        assert [i.model_dump(mode="json") for i in rule_review_report(before, cards)] == (
            record["review_verdict"]["issues"]
        )


def test_escalation_saves_manifest_title_issues_and_safe_fallback(cards, guard, snapshot, tmp_path):
    batch = {"cards": cards, "snapshot": snapshot, "events": [c.event for c in cards]}
    RenderDraft(DAY, True).execute(batch)
    body_entry(batch["report_structured"]).facts["性能证据"] = "invented 999x improvement"
    ReportReviewLoopOperator(guard, composer=NeverFix()).execute(batch)
    assert batch["report_review"] == "escalated"
    assert len(batch["report_review_log"]) == 2
    assert batch["report_review_reason"].startswith("no_progress:")
    assert "报告审查升级" in batch["report"].splitlines()[0]
    assert "invented 999x improvement" not in body_entry(batch["report_structured"]).facts.values()
    destination = tmp_path / "report-run"
    SaveRun(destination, {}).execute(batch)
    manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["report_review"] == "escalated"
    assert manifest["report_review_issues"]
    assert manifest["report_guard_triggers"] == {"no_progress": 1}
    assert (destination / "report_review_log.jsonl").exists()
    assert StructuredReport.model_validate_json((destination / "report.json").read_text("utf-8"))


@pytest.mark.parametrize(
    "fault",
    [
        "source",
        "pending_missing",
        "pending_reason",
        "section",
        "new_fact",
        "nonpassed",
        "wrong_section",
        "quote",
        "limitation",
        "status",
        "unknown_id",
        "ranking",
    ],
)
def test_rule_failures_are_repaired(cards, guard, fault):
    report = compose(cards)
    entry = body_entry(report)
    if fault == "source":
        entry.source_url = ""
    elif fault == "pending_missing":
        section(report, "pending").entries = []
    elif fault == "pending_reason":
        section(report, "pending").entries[0].unresolved = []
    elif fault == "section":
        report.sections.pop(3)
    elif fault == "new_fact":
        entry.facts["新增结论"] = "Supports every model and device."
    elif fault == "nonpassed":
        section(report, "highlights").entries.append(section(report, "pending").entries[0])
    elif fault == "wrong_section":
        section(report, "publications").entries.append(entry)
    elif fault == "quote":
        entry.quotes = ["Fabricated evidence"]
    elif fault == "limitation":
        entry.facts.pop("限制")
    elif fault == "status":
        entry.status = "needs_review"
    elif fault == "unknown_id":
        entry.card_id = "unknown"
    else:
        section(report, "highlights").entries[0].ranking_reason = "Best performance overall."
    assert rule_review_report(report, cards)
    result = run_report_review_loop(report, cards, guard)
    assert [v.decision for v in result.history] == ["revise", "pass"]


def test_llm_pass_cannot_override_rules(cards, guard):
    class Optimistic:
        def review(self, report, cards, *, budget, profile):
            return ReviewVerdict(
                card_id=report.report_id,
                round=budget.round,
                decision="pass",
                issues=[],
                claim_checks=[],
            )

    report = compose(cards)
    body_entry(report).source_url = ""
    result = run_report_review_loop(
        report, cards, guard, reviewer=Optimistic(), composer=NeverFix()
    )
    assert result.status == "escalated"
    assert all(v.decision != "pass" for v in result.history)


def test_empty_collection_failure_and_pending_have_distinct_notices(cards, guard):
    empty = compose([])
    assert empty.notice.startswith("今日无更新")
    assert not rule_review_report(empty, [])
    failed = compose_report(DAY, [], synthetic=True, collection_complete=False)
    assert failed.notice.startswith("采集失败")
    failed.notice = empty.notice
    result = run_report_review_loop(failed, [], guard)
    assert result.status == "escalated"
    assert result.report.notice.startswith("采集失败")
    unknown = compose_report(DAY, [], synthetic=True)
    assert unknown.notice.startswith("采集完整性未知")
    pending = compose([cards[1]])
    assert pending.notice.startswith("相关条目尚未放行")


def test_budget_checked_before_and_after_agents(cards, guard):
    report = compose(cards)
    now = [0.0]
    budget = Budget.from_config(report.report_id, guard, clock=lambda: now[0])

    class Slow(Dispute):
        def review(self, *args, **kwargs):
            verdict = super().review(*args, **kwargs)
            now[0] = 61
            return verdict

    result = run_report_review_loop(report, cards, guard, budget=budget, reviewer=Slow())
    assert result.history[-1].escalate_reason == "budget: seconds limit reached"
    assert result.history[-1].issues
    result = run_report_review_loop(report, cards, guard, budget=budget)
    assert result.history[-1].escalate_reason == "budget: seconds limit reached"


@pytest.mark.parametrize("resource", ["tokens", "tool_calls"])
def test_shared_budget_is_clamped_and_enforced(cards, guard, resource):
    report = compose(cards)
    budget = Budget(report.report_id, max_tokens=10000, max_tool_calls=10000)

    class Spend(Dispute):
        def review(self, *args, **kwargs):
            if resource == "tokens":
                budget.add_tokens(guard.max_tokens_per_card + 1)
            else:
                for _ in range(guard.max_tool_calls_per_card + 1):
                    budget.before_tool()
            pytest.fail("must hit budget")

    result = run_report_review_loop(report, cards, guard, budget=budget, reviewer=Spend())
    assert result.history[-1].escalate_reason == f"budget: {resource} limit reached"


def test_max_rounds_and_oscillation(cards, guard):
    report = compose(cards)
    guard.max_rounds = 1
    result = run_report_review_loop(report, cards, guard, reviewer=Dispute())
    assert result.history[-1].escalate_reason.startswith("max_rounds:")
    guard.max_rounds = 8

    class Cycle:
        def revise(self, report, cards, issues, *, budget, profile):
            report.notice = "different wording" if budget.round % 2 else compose(cards).notice
            return report

    result = run_report_review_loop(report, cards, guard, reviewer=Dispute(True), composer=Cycle())
    assert len(result.history) == 3
    assert result.history[-1].escalate_reason.startswith("oscillation:")


def test_fingerprint_ignores_citation_changes(cards, guard):
    report = compose(cards)
    before = report_content_hash(report)
    body_entry(report).source_url += "#changed"
    body_entry(report).quotes = []
    assert report_content_hash(report) == before
    body_entry(report).facts["性能证据"] = "changed conclusion"
    assert report_content_hash(report) != before
    result = run_report_review_loop(compose(cards), cards, guard, reviewer=Dispute())
    assert len(result.history) == 2
    assert result.history[-1].escalate_reason.startswith("no_progress:")


def test_agents_cannot_change_cards_or_collection_scope(cards, guard):
    class Tamper:
        def revise(self, report, cards, issues, **kwargs):
            cards[0].analysis.performance_summary = "invented 999x improvement"
            report.collection_complete = False
            return compose_report(report.day, cards, synthetic=True, collection_complete=False)

    original = [card.model_dump_json() for card in cards]
    result = run_report_review_loop(
        compose(cards), cards, guard, reviewer=Dispute(), composer=Tamper()
    )
    assert result.status == "escalated"
    assert original == [card.model_dump_json() for card in cards]
    assert result.report == compose(cards)


def test_v2_papers_and_measurement_conditions(examples, guard):
    card = EvidenceCardV2.model_validate_json((examples / "review/correct.json").read_text("utf-8"))
    card.review_status, card.final_status = "auto_passed", "passed"
    data = card.model_dump()
    data["origin"] = {
        "kind": "paper",
        "url": "https://example.org/paper",
        "identifier": "fixture",
        "version": "v1",
    }
    card = EvidenceCardV2.model_validate(data)
    report = compose([card])
    entry = section(report, "publications").entries[0]
    assert "conditions" in entry.facts["测量及条件"]
    assert "80" in entry.facts["测量及条件"]
    assert not rule_review_report(report, [card])
    entry.facts["测量及条件"] = "80 us on all hardware"
    result = run_report_review_loop(report, [card], guard)
    assert [v.decision for v in result.history] == ["revise", "pass"]


def test_optional_llm_uses_fresh_context_zero_temperature_and_mock_transport(cards, guard):
    requests = []
    report = compose(cards)

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        wrapped = payload["messages"][-1]["content"]
        data = json.loads(html.unescape(wrapped.split("\n", 1)[1].rsplit("\n", 1)[0]))
        assert not data["cards"][0]["review_history"]
        assert all(not card["revision_notes"] for card in data["cards"])
        assert "issues" not in data and "history" not in data
        result = (
            Dispute()
            .review(
                report,
                cards,
                budget=Budget(report.report_id, round=data["round"]),
                profile=ReportProfile(),
            )
            .model_dump(mode="json")
        )
        if data["round"] == 2:
            result.update(decision="pass", issues=[])
        result["checked_aspects"] = ["contradictions", "ranking", "new_claims"]
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(result)}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 10},
            },
        )

    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="fixture"),
        transport=httpx.MockTransport(handler),
        api_key="offline-test",
    ) as client:
        result = run_report_review_loop(report, cards, guard, reviewer=LLMReportReviewer(client))
    assert [v.decision for v in result.history] == ["revise", "pass"]
    assert result.review_log[-1]["usage"]["tokens"] == 20
    assert all(request["temperature"] == 0 and "tools" not in request for request in requests)
    assert all(len(request["messages"]) == 2 for request in requests)


def test_pipeline_runs_report_review_after_render(examples, tmp_path, monkeypatch):
    monkeypatch.delenv("SAGE_CODEX_API_KEY", raising=False)
    destination = run_pipeline(
        examples / "events.json",
        DAY,
        tmp_path,
        annotations_path=examples / "annotations.json",
        synthetic=True,
    )
    manifest = json.loads((destination / "manifest.json").read_text("utf-8"))
    assert manifest["report_review"] == "auto_passed"
    assert manifest["report_review_mode"] == "rule_only"
    assert manifest["report_review_rounds"] == 1
    assert not manifest["report_review_issues"]
    assert len((destination / "report_review_log.jsonl").read_text("utf-8").splitlines()) == 1


def test_profile_section_titles_drive_compose_and_review(cards):
    profile = ReportProfile()
    profile.sections[3].title = "论文与文章（来源核验）"
    report = compose(cards, profile=profile)
    assert not rule_review_report(report, cards, profile=profile)
    assert "## 论文与文章（来源核验）" in render_structured_report(report)
    assert rule_review_report(report, cards)


def test_budget_after_compose_retains_issues(cards, guard):
    report = compose(cards)
    now = [0.0]
    budget = Budget.from_config(report.report_id, guard, clock=lambda: now[0])

    class SlowCompose(ExtractiveComposer):
        def revise(self, *args, **kwargs):
            output = super().revise(*args, **kwargs)
            now[0] = 61
            return output

    result = run_report_review_loop(
        report, cards, guard, reviewer=Dispute(), composer=SlowCompose(), budget=budget
    )
    assert result.history[-1].escalate_reason == "budget: seconds limit reached"
    assert result.history[-1].issues
