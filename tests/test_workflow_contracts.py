import json
from pathlib import Path

import pytest
from pydantic import ValidationError


def test_analysis_revision_requires_binding_for_every_claim():
    from sage_vllm_daily.contracts.research import AnalysisRevision

    card = json.loads(
        (Path(__file__).parents[1] / "examples/evidence/ascend-19409.json").read_text(
            encoding="utf-8"
        )
    )
    with pytest.raises(ValidationError, match="claim"):
        AnalysisRevision(task_id="t1", revision=1, card=card, claim_ids={})
    claims = {"/problem": "problem"}
    for name in ("mechanism", "effects"):
        claims.update({f"/{name}/{i}": f"{name}-{i}" for i in range(len(card[name]))})
    revision = AnalysisRevision(task_id="t1", revision=1, card=card, claim_ids=claims)
    assert AnalysisRevision.model_validate_json(revision.model_dump_json()) == revision


def test_review_pass_cannot_hide_blocking_finding():
    from sage_vllm_daily.contracts.research import VerificationResult

    with pytest.raises(ValidationError):
        VerificationResult(
            task_id="t",
            analysis_revision=1,
            verdict="pass",
            findings=[
                {
                    "finding_id": "f",
                    "claim_id": "c",
                    "category": "unsupported_generalization",
                    "severity": "blocking",
                    "reason": "microbenchmark is not serving throughput",
                    "suggested_action": "revise",
                    "resolution_criteria": "narrow claim",
                }
            ],
        )


def test_controller_stops_when_no_progress_and_never_passes_failed_review():
    from sage_vllm_daily.contracts.research import DecisionInput, VerificationResult
    from sage_vllm_daily.review.decision import decide

    review = VerificationResult(
        task_id="t",
        analysis_revision=2,
        verdict="needs_evidence",
        findings=[
            {
                "finding_id": "f",
                "claim_id": "c",
                "category": "missing_conditions",
                "severity": "blocking",
                "reason": "hardware unknown",
                "suggested_action": "retrieve",
                "resolution_criteria": "hardware source",
            }
        ],
    )
    state = DecisionInput(
        review=review,
        round=1,
        max_rounds=2,
        remaining_requests=4,
        remaining_tokens=1000,
        repeated_findings_without_progress=True,
    )
    assert decide(state).action == "unresolved"
    assert (
        decide(state.model_copy(update={"repeated_findings_without_progress": False})).action
        == "retrieve"
    )
    assert decide(state.model_copy(update={"round": 2})).action == "unresolved"


def test_exported_templates_validate_against_their_operator_types(tmp_path):
    from sage_vllm_daily.devtools.export_contracts import export_contracts, operator_contracts

    export_contracts(tmp_path)
    index = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
    assert set(index) == set(operator_contracts())
    for name, (input_type, output_type) in operator_contracts().items():
        for side, model in [("input", input_type), ("output", output_type)]:
            path = tmp_path / index[name][side]["schema"]
            assert json.loads(path.read_text(encoding="utf-8")) == model.model_json_schema()
            template = json.loads(
                (tmp_path / index[name][side]["example"]).read_text(encoding="utf-8")
            )
            model.model_validate(template)


def test_promotion_requires_independent_holdout_and_matching_versions():
    from sage_vllm_daily.contracts.improvement import PromotionInput
    from sage_vllm_daily.devtools.export_contracts import examples_by_type

    valid = examples_by_type()[PromotionInput].model_dump(mode="json")
    valid["evaluation"]["dataset_role"] = "development"
    with pytest.raises(ValidationError, match="holdout"):
        PromotionInput.model_validate(valid)


def test_review_cannot_reference_another_task_or_unknown_claim():
    from sage_vllm_daily.contracts.research import (
        AnalysisRevision,
        Decision,
        ReviewedAnalysis,
        VerificationResult,
    )
    from sage_vllm_daily.devtools.export_contracts import examples_by_type

    examples = examples_by_type()
    review = examples[VerificationResult].model_dump(mode="json")
    review["findings"][0]["claim_id"] = "does-not-exist"
    with pytest.raises(ValidationError, match="claim"):
        ReviewedAnalysis(
            analysis=examples[AnalysisRevision], review=review, decision=examples[Decision]
        )
