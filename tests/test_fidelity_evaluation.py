import pytest


def test_new_error_cannot_be_offset_by_fixing_another_fact():
    from sage_vllm_daily.editorial.fidelity_eval import FidelityAssessment, summarize

    sheet = FidelityAssessment(
        case_id="same",
        input_digest="a" * 64,
        baseline_digest="b" * 64,
        candidate_digest="c" * 64,
        reviewer_kind="assistant",
        reviewer="audit",
        facts=[
            {
                "fact_id": "fixed",
                "required": True,
                "before": "incorrect",
                "after": "correct",
                "evidence": "fixed",
            },
            {
                "fact_id": "invented",
                "required": False,
                "before": "missing",
                "after": "incorrect",
                "evidence": "new unsupported condition",
            },
        ],
    )
    assert summarize([sheet])["non_regression"] is False


def test_fidelity_metrics_count_damage_and_missing_without_faking_human_time():
    from sage_vllm_daily.editorial import fidelity_eval

    sheet = fidelity_eval.FidelityAssessment(
        case_id="same-material",
        input_digest="a" * 64,
        baseline_digest="b" * 64,
        candidate_digest="c" * 64,
        reviewer_kind="assistant",
        reviewer="source-audited",
        facts=[
            {
                "fact_id": "mechanism",
                "required": True,
                "before": "correct",
                "after": "incorrect",
                "evidence": "eager became lazy",
            },
            {
                "fact_id": "boundary",
                "required": True,
                "before": "correct",
                "after": "missing",
                "evidence": "missing deployment constraint",
            },
            {
                "fact_id": "number",
                "required": True,
                "before": "correct",
                "after": "correct",
                "evidence": "100 us",
            },
        ],
    )
    result = fidelity_eval.summarize([sheet])
    assert result["correct_content_damage_rate"] == pytest.approx(2 / 3)
    assert result["candidate_required_coverage"] == pytest.approx(1 / 3)
    assert result["candidate_fact_accuracy"] == 0.5
    assert result["human_edit_seconds"] is None
    assert result["daily_success_rate"] is None
    assert result["non_regression"] is False


def test_unknown_review_cannot_be_reported_as_quality_success():
    from sage_vllm_daily.editorial import fidelity_eval

    sheet = fidelity_eval.FidelityAssessment(
        case_id="unknown",
        input_digest="a" * 64,
        baseline_digest=None,
        candidate_digest=None,
        reviewer_kind="assistant",
        reviewer="pending",
        facts=[
            {
                "fact_id": "q",
                "required": True,
                "before": "unknown",
                "after": "unknown",
                "evidence": "not yet reviewed",
            }
        ],
    )
    assert fidelity_eval.summarize([sheet])["non_regression"] is None


def test_assistant_elapsed_time_cannot_become_human_edit_time():
    from sage_vllm_daily.editorial import fidelity_eval

    with pytest.raises(ValueError, match="human"):
        fidelity_eval.FidelityAssessment(
            case_id="x",
            input_digest="a" * 64,
            baseline_digest=None,
            candidate_digest=None,
            reviewer_kind="assistant",
            reviewer="test",
            facts=[],
            human_edit_seconds=10,
        )
