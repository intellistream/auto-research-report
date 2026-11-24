import json
import socket
from datetime import date
from pathlib import Path

import pytest

from sage_vllm_daily.agents.harness import Budget
from sage_vllm_daily.cli import main
from sage_vllm_daily.pipeline import run_pipeline
from sage_vllm_daily.review.fakes import FixtureSearcher, ScriptedResearcher
from sage_vllm_daily.review.loop import CompositeReviewer, run_review_loop
from sage_vllm_daily.schemas import (
    EvidenceCard,
    EvidenceCardV2,
    LoopGuardConfig,
    ReviewIssue,
    ReviewVerdict,
    RevisionNote,
)


@pytest.fixture
def card():
    return EvidenceCardV2.model_validate_json(
        Path("examples/review/correct.json").read_text(encoding="utf-8")
    )


@pytest.fixture
def guard():
    return LoopGuardConfig(
        max_tokens_per_card=1000, max_tool_calls_per_card=16, max_seconds_per_card=60
    )


@pytest.fixture(autouse=True, params=["reference", "graph"])
def execution(request, monkeypatch, card_graph_runner):
    """Apply every existing semantic assertion to both execution strategies."""
    if request.param == "graph":

        def graph_run(
            card, guard, reviewer=None, searcher=None, researcher=None, budget=None, log=None
        ):
            batch = {
                "cards": [card],
                "budgets": {card.card_id: budget or Budget.from_config(card.card_id, guard)},
            }
            result = card_graph_runner(
                batch,
                guard,
                reviewer=reviewer or CompositeReviewer(),
                searcher=searcher or FixtureSearcher(),
                researcher=researcher or ScriptedResearcher(),
            )
            if log is not None:
                log.extend(result["review_log"])
            return result["cards"][0]

        monkeypatch.setattr(__name__ + ".run", graph_run)


def run(card, guard, reviewer=None, searcher=None, researcher=None, budget=None, log=None):
    return run_review_loop(
        card,
        reviewer or CompositeReviewer(),
        searcher or FixtureSearcher(),
        researcher or ScriptedResearcher(),
        guard,
        budget or Budget.from_config(card.card_id, guard),
        review_log=log,
    )


def issue(card, claim="missing benchmark", kind="evidence_gap", target="search"):
    return ReviewIssue(
        issue_id="test",
        card_id=card.card_id,
        field="performance",
        claim=claim,
        issue_type=kind,
        target=target,
        search_hint="benchmark" if target == "search" else None,
        severity="major",
        source="llm",
    )


class GapReviewer:
    def __init__(self, changing=False):
        self.changing = changing

    def review(self, card, round):
        verdict = CompositeReviewer().review(card, round)
        if not any(item.item_id == "supplement" for item in card.evidence_items):
            verdict = verdict.model_copy(
                update={
                    "decision": "revise",
                    "issues": [
                        issue(
                            card,
                            claim=f"missing benchmark {round}"
                            if self.changing
                            else "missing benchmark",
                        )
                    ],
                }
            )
        return verdict


def test_one_round_pass_is_offline_and_nonmutating(card, guard, monkeypatch):
    monkeypatch.delenv("SAGE_CODEX_API_KEY", raising=False)
    monkeypatch.setattr(socket, "socket", lambda *a, **k: pytest.fail("network access"))
    before = card.model_dump_json()
    result = run(card, guard)
    assert (result.final_status, result.review_status, result.round) == ("passed", "auto_passed", 1)
    assert len(result.review_history[0].claim_checks) == 3
    assert card.model_dump_json() == before


def test_search_evidence_rewrite_then_pass(card, guard):
    new = card.evidence_items[0].model_copy(
        update={"item_id": "supplement", "locator": "fixture#new"}
    )
    searcher = FixtureSearcher({"benchmark": [new]})
    researcher = ScriptedResearcher([{"limitations": card.limitations + ["Supplement inspected."]}])
    log = []
    result = run(card, guard, GapReviewer(), searcher, researcher, log=log)
    assert [v.decision for v in result.review_history] == ["revise", "pass"]
    assert researcher.calls == searcher.calls == 1
    assert result.evidence_items[-1].retrieved_round == 1
    assert len(result.evidence_items) == 2
    assert log[0]["added_evidence"][0]["item_id"] == "supplement"
    assert log[0]["after"]["limitations"][-1] == "Supplement inspected."


def test_overclaim_rewrites_without_search(card, guard):
    correct = card.effects[0].model_dump()
    card.effects[0].text = "End-to-end throughput improved by 20%."
    searcher = FixtureSearcher()
    result = run(
        card, guard, searcher=searcher, researcher=ScriptedResearcher([{"effects": [correct]}])
    )
    assert [v.decision for v in result.review_history] == ["revise", "pass"]
    assert any(i.issue_type == "overclaim" for i in result.review_history[0].issues)
    assert searcher.calls == 0


def test_contradicted_claim_that_cannot_be_repaired_stays_pending(card, guard):
    card.effects[0].text = "The optimization increases the measured latency."
    original = card.effects[0].text

    class Contradiction:
        def review(self, card, round):
            verdict = CompositeReviewer().review(card, round)
            return verdict.model_copy(
                update={
                    "decision": "revise",
                    "issues": [issue(card, original, kind="unsupported", target="research")],
                }
            )

    class CannotRepair:
        def revise(self, card, issues, evidence):
            for issue in issues:
                card.revision_notes[issue.issue_id] = RevisionNote(
                    status="cannot_fix", explanation="现有修订响应无法处理原文矛盾。"
                )
            return card

    searcher = FixtureSearcher()
    result = run(card, guard, Contradiction(), searcher, CannotRepair())
    assert result.final_status == result.review_status == "escalated"
    assert result.review_history[-1].escalate_reason.startswith("no_progress:")
    assert result.effects[0].text == original
    (contradiction,) = [i for i in result.review_history[0].issues if i.source == "llm"]
    assert result.revision_notes[contradiction.issue_id].status == "cannot_fix"
    assert searcher.calls == 0


def test_no_progress_uses_fingerprints_not_round_or_ids(card, guard):
    result = run(card, guard, GapReviewer(), researcher=ScriptedResearcher(never_fix=True))
    assert result.round == 2
    assert result.review_history[-1].escalate_reason.startswith("no_progress:")


def test_oscillation(card, guard):
    original = card.limitations
    researcher = ScriptedResearcher(
        [{"limitations": original + ["State B"]}, {"limitations": original}], cycle=True
    )
    result = run(card, guard, GapReviewer(changing=True), researcher=researcher)
    assert result.round == 3
    assert result.review_history[-1].escalate_reason.startswith("oscillation:")


def test_search_exhaustion_counts_actual_new_locators(card, guard):
    guard.no_progress_rounds = 4  # Do not mask the exhaustion guard with no-progress.
    duplicate = card.evidence_items[0].model_copy(update={"item_id": "pretend-new"})
    searcher = FixtureSearcher({"benchmark": [duplicate]})
    researcher = ScriptedResearcher([{"limitations": card.limitations + ["State B"]}])
    log = []
    result = run(card, guard, GapReviewer(), searcher, researcher, log=log)
    assert searcher.calls == 2
    assert researcher.calls == 1
    assert result.review_history[-1].escalate_reason.startswith("search_exhausted:")
    assert len(result.evidence_items) == 1
    assert log[-1]["search_outcomes"][0]["new_item_ids"] == []


def test_max_rounds(card, guard):
    guard.max_rounds = 1
    result = run(card, guard, GapReviewer())
    assert result.round == 1
    assert result.review_history[-1].escalate_reason.startswith("max_rounds:")


def test_guard_limits_apply_inside_shared_agent_budget(card, guard):
    guard.max_tool_calls_per_card = 1
    budget = Budget(card.card_id, max_tool_calls=20)

    class TooManyTools(FixtureSearcher):
        def search(self, card, issues, round):
            budget.before_tool()
            budget.before_tool()
            pytest.fail("second call must be blocked before executing")

    result = run(card, guard, GapReviewer(), TooManyTools(), budget=budget)
    assert result.review_history[-1].escalate_reason == "budget: tool_calls limit reached"
    assert budget.tool_calls == 1


def test_completed_pass_at_token_limit_is_valid(card, guard):
    budget = Budget.from_config(card.card_id, guard)

    class AtLimit:
        def review(self, card, round):
            budget.add_tokens(guard.max_tokens_per_card)
            return CompositeReviewer().review(card, round)

    assert run(card, guard, AtLimit(), budget=budget).final_status == "passed"


def test_researcher_cannot_erase_audit_or_evidence(card, guard):
    class TamperingResearcher:
        def revise(self, card, issues, evidence):
            card.evidence_items = []
            card.review_history = []
            card.final_status, card.review_status = "passed", "auto_passed"
            issues[0].claim = "changed by researcher"
            return card

    result = run(card, guard, GapReviewer(), researcher=TamperingResearcher())
    assert result.final_status == "escalated"
    assert len(result.evidence_items) == 1
    assert len(result.review_history) == 2
    assert result.review_history[0].issues[0].claim == "missing benchmark"


@pytest.mark.parametrize("severity", ["minor", "major", "blocker"])
def test_rule_issue_blocks_by_severity(card, guard, monkeypatch, severity):
    # Minor rule issues (an undisclosed condition recorded in limitations) are kept
    # on the verdict but do not block; major/blocker rule issues always do, even
    # when the LLM layer says pass.
    verdict = CompositeReviewer().review(card, 1)
    flagged = ReviewIssue(
        issue_id="undisclosed-model",
        card_id=card.card_id,
        field="conditions",
        claim="来源未说明 model",
        issue_type="condition_missing",
        target="research",
        severity=severity,
        source="rule",
    )
    monkeypatch.setattr("sage_vllm_daily.review.loop.rule_review", lambda *a, **k: [flagged])

    class Optimistic:
        def review(self, card, round):
            return verdict.model_copy(update={"round": round})

    result = run(card, guard, Optimistic())
    last = result.review_history[-1]
    assert result.final_status == ("passed" if severity == "minor" else "escalated"), (
        last.decision,
        last.escalate_reason,
        [(i.issue_type, i.severity, i.source) for i in last.issues],
    )
    if severity == "minor":
        assert any(i.severity == "minor" for i in result.review_history[-1].issues)


def test_rules_see_review_history_but_llm_gets_clean_view(card, monkeypatch):
    seen = {}

    def rules(view, **kwargs):
        seen.setdefault("rules", len(view.review_history))
        return []

    class Llm:
        def review(self, view, round):
            seen["llm"] = (len(view.review_history), dict(view.revision_notes))
            return CompositeReviewer().review(card, round)

    reviewed = card.model_copy(deep=True)
    reviewed.review_history = [CompositeReviewer().review(card, 0)]
    reviewed.round = 1
    monkeypatch.setattr("sage_vllm_daily.review.loop.rule_review", rules)
    CompositeReviewer(Llm()).review(reviewed, 1)
    assert seen["rules"] == 1 and seen["llm"] == (0, {})


@pytest.mark.parametrize("resource", ["tokens", "tool_calls", "seconds"])
def test_budget_before_review(card, guard, resource):
    now = [0.0]
    budget = Budget.from_config(card.card_id, guard, clock=lambda: now[0])
    if resource == "seconds":
        now[0] = 61
    else:
        setattr(budget, resource, 1001)
    result = run(card, guard, budget=budget)
    assert result.final_status == "escalated"
    assert result.review_history[-1].escalate_reason == f"budget: {resource} limit reached"


@pytest.mark.parametrize("stage", ["review", "search", "revise"])
def test_budget_after_agent_operation_preserves_audit(card, guard, stage):
    now = [0.0]
    budget = Budget.from_config(card.card_id, guard, clock=lambda: now[0])

    class SlowReviewer(GapReviewer):
        def review(self, card, round):
            verdict = super().review(card, round)
            if stage == "review":
                now[0] = 61
            return verdict

    class SlowSearcher(FixtureSearcher):
        def search(self, card, issues, round):
            result = super().search(card, issues, round)
            if stage == "search":
                now[0] = 61
            return result

    class SlowResearcher(ScriptedResearcher):
        def revise(self, card, issues, evidence):
            if stage == "revise":
                now[0] = 61
            return super().revise(card, issues, evidence)

    log = []
    result = run(card, guard, SlowReviewer(), SlowSearcher(), SlowResearcher(), budget, log)
    assert result.round == 1
    assert result.review_history[-1].issues
    assert log[-1]["guard"] == "budget"
    assert log[-1]["after"]["final_status"] == "escalated"


def test_llm_pass_never_overrides_rules(card, guard):
    good = card.model_copy(deep=True)
    card.effects[0].text = "End-to-end throughput improved by 20%."

    class OptimisticReviewer:
        def review(self, card, round):
            verdict = CompositeReviewer().review(good, round)
            verdict.claim_checks[-1].claim = card.effects[0].text
            return verdict

    result = run(card, guard, OptimisticReviewer())
    assert result.review_status == "escalated"
    assert all(v.decision != "pass" for v in result.review_history)
    assert any(
        i.source == "rule" and i.issue_type == "overclaim" for i in result.review_history[0].issues
    )


def test_empty_claim_checks_do_not_pass(card, guard):
    class EmptyReviewer:
        def review(self, card, round):
            return ReviewVerdict(
                card_id=card.card_id, round=round, decision="pass", issues=[], claim_checks=[]
            )

    result = run(card, guard, EmptyReviewer())
    assert result.final_status == "escalated"


@pytest.mark.parametrize("linked", [False, True])
def test_partial_requires_explicit_claim_linked_limitation(card, guard, linked):
    if linked:
        card.limitations.append(
            card.effects[0].text + " Limited to this kernel; service performance is unknown."
        )

    class PartialReviewer:
        def review(self, card, round):
            verdict = CompositeReviewer().review(card, round)
            verdict.claim_checks[-1].verdict = "partial"
            return verdict

    result = run(card, guard, PartialReviewer())
    assert (result.final_status == "passed") is linked


def test_evidence_append_only_and_locator_dedup(card, guard):
    old = card.evidence_items[0].model_dump()
    duplicate = card.evidence_items[0].model_copy(update={"item_id": "fake", "text": "replacement"})
    new = card.evidence_items[0].model_copy(
        update={"item_id": "supplement", "locator": "fixture#new"}
    )
    result = run(card, guard, GapReviewer(), FixtureSearcher({"benchmark": [duplicate, new, new]}))
    assert result.final_status == "passed"
    assert result.evidence_items[0].model_dump() == old
    assert [i.item_id for i in result.evidence_items] == ["excerpt", "supplement"]


def test_review_gets_no_history_or_research_arguments(card, guard):
    class IsolatedReviewer(GapReviewer):
        def review(self, card, round):
            assert card.review_history == []
            assert card.revision_notes == {}
            return super().review(card, round)

    result = run(card, guard, IsolatedReviewer())
    assert result.round == 2


def test_demo_cli_and_replay_log(examples, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SAGE_CODEX_API_KEY", raising=False)
    monkeypatch.setattr(
        "sys.argv",
        [
            "sage-daily",
            "demo",
            "--date",
            "2026-10-24",
            "--examples",
            str(examples),
            "--output",
            str(tmp_path),
        ],
    )
    assert main() == 0
    assert "Draft ready" in capsys.readouterr().out
    manifest_path = next(tmp_path.rglob("manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    destination = manifest_path.parent
    assert manifest["auto_passed_cards"] == 2 and manifest["escalated_cards"] == 1
    assert manifest["irrelevant_cards"] == manifest["confirmed_irrelevant_cards"] == 1
    assert manifest["reclassified_relevant_cards"] == 0
    assert manifest["review_rounds"]["synthetic-doc-3"] == 1
    assert manifest["guard_triggers"] == {"no_progress": 1}
    assert manifest["review_rounds"]["synthetic-kernel-1"] == 2
    records = [
        json.loads(line)
        for line in (destination / "review_log.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(records) == 5
    for record in records:
        before = EvidenceCard.model_validate(record["before"])
        after = EvidenceCard.model_validate(record["after"])
        assert after.review_history[-1].model_dump(mode="json") == record["verdict"]
        assert (
            CompositeReviewer().review(before, record["round"]).model_dump(mode="json")
            == record["review_verdict"]
        )
        assert record["usage"]["tokens"] == 0
    report = (destination / "report.md").read_text(encoding="utf-8")
    body, pending = report.split("## 待核实")
    assert "减少算子重复内存拷贝" in body
    assert "KV 传输去重方案" not in body
    assert "KV 传输去重方案" in pending
    assert "claim：" in pending and "原因：" in pending


def test_no_review_stays_pending(examples, tmp_path):
    destination = run_pipeline(
        examples / "events.json",
        date(2026, 10, 24),
        tmp_path,
        annotations_path=examples / "annotations.json",
        synthetic=True,
        no_review=True,
    )
    manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
    assert not manifest["review_enabled"]
    assert manifest["irrelevant_cards"] == 1
    assert manifest["confirmed_irrelevant_cards"] == manifest["reclassified_relevant_cards"] == 0
    assert manifest["auto_passed_cards"] == manifest["escalated_cards"] == 0
    assert not (destination / "review_log.jsonl").read_text(encoding="utf-8")
    assert "未执行自动审查" in (destination / "report.md").read_text(encoding="utf-8")
