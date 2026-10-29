"""Fixed operator I/O; model-backed operators are staged separately from these contracts."""

from typing import Literal

from pydantic import Field, model_validator

from sage_vllm_daily.evidence import EvidenceCardV2
from sage_vllm_daily.retrieval.contracts import CollectionBundle, Material, Text, Window
from sage_vllm_daily.schemas import Contract


class ResearchTask(Contract):
    schema_version: Literal["1.0"] = "1.0"
    task_id: Text
    record_id: Text
    event_ids: list[Text] = Field(min_length=1)
    material_ids: list[Text]
    window: Window
    questions: list[Text] = Field(min_length=1)
    max_rounds: int = Field(default=2, ge=0, le=5)


class TaskBatch(Contract):
    collection_run_id: Text
    tasks: list[ResearchTask]
    excluded_record_ids: list[Text] = Field(default_factory=list)


class AnalysisRevision(Contract):
    schema_version: Literal["1.0"] = "1.0"
    task_id: Text
    revision: int = Field(ge=1)
    previous_revision: int | None = Field(default=None, ge=1)
    card: EvidenceCardV2
    claim_ids: dict[str, Text]
    change_reason: str = ""

    @model_validator(mode="after")
    def bindings(self):
        expected = {"/problem"} | {
            f"/{key}/{i}"
            for key in ("mechanism", "effects")
            for i in range(len(getattr(self.card, key)))
        }
        if set(self.claim_ids) != expected or len(set(self.claim_ids.values())) != len(expected):
            raise ValueError("Every claim path requires a unique claim_id")
        if self.revision == 1 and self.previous_revision is not None:
            raise ValueError("First revision has no previous_revision")
        if self.revision > 1 and (
            self.previous_revision != self.revision - 1 or not self.change_reason.strip()
        ):
            raise ValueError("Revision requires its predecessor and change_reason")
        return self


class Finding(Contract):
    finding_id: Text
    claim_id: Text
    category: Literal[
        "invalid_reference",
        "wrong_number",
        "missing_conditions",
        "unsupported_generalization",
        "temporal_mismatch",
        "contradiction",
        "other",
    ]
    severity: Literal["blocking", "warning"]
    evidence_ids: list[Text] = Field(default_factory=list)
    reason: Text
    suggested_action: Literal["revise", "retrieve", "human_review"]
    resolution_criteria: Text


class VerificationResult(Contract):
    task_id: Text
    analysis_revision: int = Field(ge=1)
    verdict: Literal["pass", "needs_revision", "needs_evidence", "unresolved"]
    findings: list[Finding]
    checks_executed: list[Text] = Field(default_factory=list)
    reviewer_version: Text = "1.0"

    @model_validator(mode="after")
    def verdict_matches(self):
        if self.verdict == "pass" and any(f.severity == "blocking" for f in self.findings):
            raise ValueError("Passing review cannot contain blocking findings")
        if self.verdict != "pass" and not self.findings:
            raise ValueError("Non-passing review requires findings")
        if len({f.finding_id for f in self.findings}) != len(self.findings):
            raise ValueError("Duplicate finding IDs")
        return self


class ResearchInput(Contract):
    task: ResearchTask
    materials: list[Material]
    previous: AnalysisRevision | None = None
    feedback: VerificationResult | None = None

    @model_validator(mode="after")
    def related(self):
        if any(m.record_id != self.task.record_id for m in self.materials):
            raise ValueError("Research materials belong to another record")
        if set(self.task.material_ids) != {m.material_id for m in self.materials}:
            raise ValueError("Research task material references mismatch")
        if self.previous and self.previous.task_id != self.task.task_id:
            raise ValueError("Previous analysis belongs to another task")
        if self.feedback and (
            not self.previous
            or self.feedback.task_id != self.task.task_id
            or self.feedback.analysis_revision != self.previous.revision
        ):
            raise ValueError("Feedback must target previous analysis revision")
        return self


class VerifyInput(Contract):
    task: ResearchTask
    analysis: AnalysisRevision
    materials: list[Material]

    @model_validator(mode="after")
    def same_task(self):
        if self.task.task_id != self.analysis.task_id:
            raise ValueError("Task and analysis must match")
        return self


class DecisionInput(Contract):
    review: VerificationResult
    round: int = Field(ge=0)
    max_rounds: int = Field(default=2, ge=0, le=5)
    remaining_requests: int = Field(ge=0)
    remaining_tokens: int = Field(ge=0)
    repeated_findings_without_progress: bool = False


class Decision(Contract):
    task_id: Text
    analysis_revision: int = Field(ge=1)
    action: Literal["accept", "revise", "retrieve", "unresolved", "human_review"]
    finding_ids: list[Text]
    reason: Text


class SupplementInput(Contract):
    task: ResearchTask
    review: VerificationResult
    decision: Decision

    @model_validator(mode="after")
    def related(self):
        if not self.task.task_id == self.review.task_id == self.decision.task_id:
            raise ValueError("Supplement inputs must belong to the same task")
        if (
            self.review.analysis_revision != self.decision.analysis_revision
            or self.decision.action != "retrieve"
        ):
            raise ValueError("Supplement requires a retrieve decision for this review")
        return self


class RetrievalTask(Contract):
    retrieval_id: Text
    task_id: Text
    finding_ids: list[Text] = Field(min_length=1)
    record_id: Text
    question: Text
    material_kinds: list[
        Literal[
            "pr_body",
            "issue_comment",
            "review",
            "review_comment",
            "commit",
            "code_diff",
            "paper_abstract",
            "metadata",
        ]
    ] = Field(min_length=1)
    target_revision: str | None = None
    historical_cutoff: str | None = None
    max_requests: int = Field(default=10, ge=1)
    resolution_criteria: Text


class SupplementResult(Contract):
    retrieval_id: Text
    task_id: Text
    status: Literal["found", "not_found", "partial", "failed"]
    materials: list[Material]
    notes: list[Text]
    requests_used: int = Field(ge=0)


class ReviewedAnalysis(Contract):
    analysis: AnalysisRevision
    review: VerificationResult
    decision: Decision

    @model_validator(mode="after")
    def matching(self):
        known_claims = set(self.analysis.claim_ids.values())
        if any(f.claim_id not in known_claims for f in self.review.findings):
            raise ValueError("Review references an unknown claim")
        if not set(self.decision.finding_ids) <= {f.finding_id for f in self.review.findings}:
            raise ValueError("Decision references an unknown finding")
        if not self.analysis.task_id == self.review.task_id == self.decision.task_id:
            raise ValueError("ReviewedAnalysis task mismatch")
        if (
            not self.analysis.revision
            == self.review.analysis_revision
            == self.decision.analysis_revision
        ):
            raise ValueError("ReviewedAnalysis revision mismatch")
        if self.decision.action == "accept" and self.review.verdict != "pass":
            raise ValueError("Cannot accept a failed review")
        return self


class ReportInput(Contract):
    run_id: Text
    window: Window
    items: list[ReviewedAnalysis]
    coverage_limitations: list[Text]


class ReportDraft(Contract):
    run_id: Text
    markdown: Text
    included_task_ids: list[Text]
    unresolved_task_ids: list[Text]
    review_status: Literal["needs_review"] = "needs_review"


class ReportCheckInput(Contract):
    draft: ReportDraft
    source: ReportInput


class ReportCheckResult(Contract):
    run_id: Text
    passed: bool
    issues: list[Text]

    @model_validator(mode="after")
    def consistent(self):
        if self.passed and self.issues:
            raise ValueError("Passing report check cannot contain issues")
        return self


class CollectionCheckpoint(Contract):
    collection: CollectionBundle
    artifact_directory: Text
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
