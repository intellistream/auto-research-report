"""Compatibility exports only; use sage_vllm_daily.contracts.improvement."""

from sage_vllm_daily.contracts.improvement import (
    ArtifactRef,
    ChangeCandidate,
    EvaluationInput,
    EvaluationResult,
    FeedbackBatch,
    Metric,
    PromotionDecision,
    PromotionInput,
    StepTrace,
)

__all__ = [
    "ArtifactRef",
    "StepTrace",
    "FeedbackBatch",
    "ChangeCandidate",
    "EvaluationInput",
    "EvaluationResult",
    "PromotionInput",
    "PromotionDecision",
    "Metric",
]
