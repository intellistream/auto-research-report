"""Outer-loop contracts only; automatic evaluation/deployment is a later milestone."""

from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, model_validator

from sage_vllm_daily.retrieval.contracts import Digest, Text
from sage_vllm_daily.schemas import Contract

Metric = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class ArtifactRef(Contract):
    artifact_id: Text
    path: Text
    sha256: Digest


class StepTrace(Contract):
    schema_version: Literal["1.0"] = "1.0"
    run_id: Text
    task_id: Text
    step_id: Text
    operator: Text
    operator_version: Text
    policy_version: Text
    prompt_version: str | None
    model: str | None
    started_at: AwareDatetime
    finished_at: AwareDatetime
    inputs: list[ArtifactRef]
    outputs: list[ArtifactRef]
    status: Literal["success", "partial", "failed", "skipped"]
    error_code: str | None = None
    requests_used: int = Field(ge=0)
    tokens_used: int = Field(ge=0)

    @model_validator(mode="after")
    def time_order(self):
        if self.finished_at < self.started_at:
            raise ValueError("Step trace time order is invalid")
        return self


class FeedbackBatch(Contract):
    baseline_version: Text
    traces: list[StepTrace]
    reviewed_cases: list[ArtifactRef] = Field(min_length=1)


class ChangeCandidate(Contract):
    candidate_id: Text
    baseline_version: Text
    candidate_version: Text
    component: Literal["query", "prompt", "configuration", "code", "graph"]
    change_artifact: ArtifactRef
    motivating_case_ids: list[Text] = Field(min_length=1)
    hypothesis: Text

    @model_validator(mode="after")
    def new_version(self):
        if self.baseline_version == self.candidate_version:
            raise ValueError("Candidate must be a new version")
        return self


class EvaluationInput(Contract):
    candidate: ChangeCandidate
    dataset: ArtifactRef
    dataset_role: Literal["development", "holdout"]
    evidence_manifest: ArtifactRef
    rubric: ArtifactRef
    max_model_requests: int = Field(ge=1)


class EvaluationResult(Contract):
    evaluation_id: Text
    candidate_id: Text
    baseline_version: Text
    candidate_version: Text
    dataset: ArtifactRef
    dataset_role: Literal["development", "holdout"]
    rubric: ArtifactRef
    status: Literal["complete", "partial", "failed"]
    case_count: int = Field(ge=0)
    baseline_metrics: dict[Text, Metric]
    candidate_metrics: dict[Text, Metric]
    passed_thresholds: bool
    failures: list[Text]

    @model_validator(mode="after")
    def valid_pass(self):
        if self.passed_thresholds and (
            self.status != "complete" or self.case_count == 0 or self.failures
        ):
            raise ValueError(
                "Passing evaluation requires completed nonempty cases without failures"
            )
        if set(self.baseline_metrics) != set(self.candidate_metrics):
            raise ValueError("Compare the same metrics for baseline and candidate")
        if self.passed_thresholds and not self.baseline_metrics:
            raise ValueError("Passing evaluation requires metrics")
        return self


class PromotionInput(Contract):
    candidate: ChangeCandidate
    evaluation: EvaluationResult
    current_version: Text
    deployment_mode: Literal["manual", "canary"] = "manual"

    @model_validator(mode="after")
    def independent_evaluation(self):
        if self.evaluation.dataset_role != "holdout":
            raise ValueError("Promotion requires an independent holdout evaluation")
        if (
            self.candidate.candidate_id != self.evaluation.candidate_id
            or self.candidate.candidate_version != self.evaluation.candidate_version
            or self.candidate.baseline_version != self.evaluation.baseline_version
            or self.current_version != self.candidate.baseline_version
        ):
            raise ValueError("Candidate, baseline and evaluation versions must match")
        return self


class PromotionDecision(Contract):
    candidate_id: Text
    evaluation_id: Text
    action: Literal["reject", "needs_review", "canary"]
    reason: Text
    rollback_version: Text
