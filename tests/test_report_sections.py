import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.contracts.report_sections import (
    SECTION_DEFINITIONS,
    ReportSectionAssignment,
    classification_claim,
)
from sage_vllm_daily.review.fakes import FixtureSearcher, ScriptedResearcher
from sage_vllm_daily.review.loop import CompositeReviewer, _claims, run_review_loop
from sage_vllm_daily.schemas import (
    ClaimCheck,
    EvidenceCardV2,
    LoopGuardConfig,
    ReviewVerdict,
    card_content_hash,
)


@pytest.fixture
def card():
    card = EvidenceCardV2.model_validate_json(
        Path("examples/review/correct.json").read_text("utf-8")
    )
    card.report_section = ReportSectionAssignment(
        section_id="papers", reason="原始来源为论文实体", evidence_item_ids=["excerpt"]
    )
    return card


def test_taxonomy_matches_user_report():
    assert len(SECTION_DEFINITIONS) == 9
    data = json.loads(Path("examples/eval/report-sections-20261102.json").read_text("utf-8"))
    assert len(data["cases"]) == 36
    assert sum(c["source_kind"] == "github_pr" for c in data["cases"]) == 33
    assert {c["expected_section"] for c in data["cases"]} == {
        "startup_model_prep",
        "request_scheduling",
        "prefill",
        "pd_cache_handoff",
        "decode",
        "speculative_decoding",
        "output_reclamation",
        "papers",
    }


@pytest.mark.parametrize(
    "change",
    [
        dict(section_id=["prefill", "decode"]),
        dict(section_id="other"),
        dict(section_id=None, status="confirmed"),
        dict(evidence_item_ids=[]),
        dict(taxonomy_version="future"),
    ],
)
def test_invalid_assignments_rejected(card, change):
    with pytest.raises(ValidationError):
        ReportSectionAssignment.model_validate({**card.report_section.model_dump(), **change})


def test_source_kind_and_references_validated(card):
    for change in [dict(section_id="decode"), dict(evidence_item_ids=["absent"])]:
        data = card.model_dump(mode="json")
        data["report_section"].update(change)
        with pytest.raises(ValidationError):
            EvidenceCardV2.model_validate(data)


def test_classification_hash_ignores_status_not_decision(card):
    before = card_content_hash(card)
    card.report_section.status = "confirmed"
    assert card_content_hash(card) == before
    card.report_section.reason = "另一项依据"
    assert card_content_hash(card) != before


class CoveredReviewer:
    def __init__(self, include=True):
        self.include = include

    def review(self, card, round):
        return ReviewVerdict(
            card_id=card.card_id,
            round=round,
            decision="pass",
            issues=[],
            claim_checks=[
                ClaimCheck(field=f, claim=t, verdict="supported", evidence_item_ids=ids)
                for f, t, ids in _claims(card)
                if self.include or f != "report_section"
            ],
        )


def test_reference_loop_discovers_independent_verifier_and_shares_budget(card):
    from sage_vllm_daily.contracts.report_sections import (
        SECTION_POLICY_REVISION,
        SectionVerification,
        section_input_digest,
        valid_section_verification,
    )

    guard = LoopGuardConfig(
        max_rounds=1, max_tokens_per_card=1000, max_tool_calls_per_card=4, max_seconds_per_card=60
    )
    budget = Budget.from_config(card.card_id, guard)
    seen = []

    class Independent:
        def verify(self, current):
            assert self.budget is budget
            seen.append(current.card_id)
            result = current.model_copy(deep=True)
            result.report_section.status = "confirmed"
            result.report_section.verification = SectionVerification(
                policy_revision=SECTION_POLICY_REVISION,
                model="test",
                input_digest=section_input_digest(result, result.report_section),
            )
            return result

    class Research(ScriptedResearcher):
        def section_classifier(self, card_id):
            assert card_id == card.card_id
            return Independent()

    result = run_review_loop(
        card,
        CompositeReviewer(CoveredReviewer(False)),
        FixtureSearcher(),
        Research(),
        guard,
        budget,
    )
    assert seen == [card.card_id]
    assert valid_section_verification(result)
    assert result.final_status == "passed"


@pytest.mark.parametrize("graph", [False, True])
@pytest.mark.parametrize("covered", [False, True])
def test_production_loop_requires_explicit_classification_review(
    card, graph, covered, card_graph_runner
):
    guard = LoopGuardConfig(
        max_rounds=1, max_tokens_per_card=1000, max_tool_calls_per_card=10, max_seconds_per_card=60
    )
    reviewer = CompositeReviewer(CoveredReviewer(covered))
    if graph:
        result = card_graph_runner(
            {"cards": [card], "budgets": {card.card_id: Budget.from_config(card.card_id, guard)}},
            guard,
            reviewer=reviewer,
        )["cards"][0]
    else:
        result = run_review_loop(
            card,
            reviewer,
            FixtureSearcher(),
            ScriptedResearcher(),
            guard,
            Budget.from_config(card.card_id, guard),
        )
    assert result.final_status == ("passed" if covered else "escalated")
    assert result.report_section.status == ("confirmed" if covered else "proposed")


@pytest.mark.parametrize("status", ["proposed", "confirmed"])
def test_rule_only_does_not_approve_new_classification(card, status):
    card.report_section.status = status
    verdict = CompositeReviewer().review(card, 1)
    assert verdict.decision != "pass"
    assert any(i.field == "report_section" for i in verdict.issues)
    assert classification_claim(card.report_section) in [c for f, c, _ in _claims(card)]


def test_graph_keeps_strict_policy_for_injected_reviewer(card, card_graph_runner):
    from sage_vllm_daily.review.profile import ReportProfile

    card.report_section = None
    guard = LoopGuardConfig(
        max_rounds=1, max_tokens_per_card=1000, max_tool_calls_per_card=10, max_seconds_per_card=60
    )
    result = card_graph_runner(
        {"cards": [card], "budgets": {card.card_id: Budget.from_config(card.card_id, guard)}},
        guard,
        reviewer=CoveredReviewer(),
        profile=ReportProfile(required_report_taxonomy="inference-v2"),
    )["cards"][0]
    assert result.final_status == "escalated"
    assert any(i.field == "report_section" for i in result.review_history[-1].issues)


def test_confirmation_records_the_evidence_actually_reviewed(card):
    from sage_vllm_daily.review.loop import _finalize_round

    card.evidence_items.append(card.evidence_items[0].model_copy(update={"item_id": "reviewed"}))
    card.round = 1
    verdict = ReviewVerdict(
        card_id=card.card_id,
        round=1,
        decision="pass",
        issues=[],
        claim_checks=[
            ClaimCheck(
                field="report_section",
                claim=classification_claim(card.report_section),
                verdict="supported",
                evidence_item_ids=["reviewed"],
            )
        ],
    )
    result = _finalize_round(card, verdict, 1, Budget(card.card_id), {})
    assert result.report_section.evidence_item_ids == ["reviewed"]


def test_v2_semantic_revision_revokes_classification_confirmation(card):
    from sage_vllm_daily.review.loop import _revise_round

    card.report_section.status = "confirmed"

    class Research:
        def revise(self, current, issues, evidence):
            current.problem.text += " revised interpretation"
            return current

    verdict = ReviewVerdict(
        card_id=card.card_id, round=1, decision="revise", issues=[], claim_checks=[]
    )
    result = _revise_round(card, verdict, Research(), Budget(card.card_id))
    assert result.report_section.status == "proposed"
