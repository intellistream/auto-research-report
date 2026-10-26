"""Shared contracts between collection, analysis and delivery."""

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl, model_validator

Repository = Literal["vllm-project/vllm", "vllm-project/vllm-ascend"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RawEvent(Contract):
    schema_version: Literal["1.0"] = "1.0"
    event_id: str = Field(min_length=1)
    repository: Repository
    pr_number: int = Field(gt=0)
    title: str = Field(min_length=1)
    url: HttpUrl
    event_type: Literal["opened", "updated", "merged", "closed"]
    occurred_at: AwareDatetime
    observed_at: AwareDatetime
    status: Literal["open", "merged", "closed"]
    body: str = Field(min_length=1)
    provenance: Literal["github", "synthetic"]

    @model_validator(mode="after")
    def check_identity(self):
        if self.observed_at < self.occurred_at:
            raise ValueError("observed_at must not precede occurred_at")
        if self.provenance == "github":
            expected = f"https://github.com/{self.repository}/pull/{self.pr_number}"
            if str(self.url).rstrip("/") != expected:
                raise ValueError("PR URL must match repository and pr_number")
        return self


class Snapshot(Contract):
    schema_version: Literal["1.0"] = "1.0"
    collection_complete: bool
    collection_notes: list[str] = Field(default_factory=list)
    events: list[RawEvent]


class Analysis(Contract):
    relevant: bool
    category: Literal[
        "kv_cache", "scheduling", "quantization", "kernel", "communication", "memory", "other"
    ]
    problem: str
    mechanism: str
    evidence_level: Literal["end_to_end", "microbenchmark", "correctness_only", "proposal", "none"]
    performance_summary: str | None
    limitations: list[str]
    evidence_quotes: list[str]

    @model_validator(mode="after")
    def require_evidence(self):
        if self.relevant and not any(q.strip() for q in self.evidence_quotes):
            raise ValueError("Relevant entries require at least one source quote")
        return self


class EvidenceCard(Contract):
    event: RawEvent
    analysis: Analysis
    analysis_source: Literal["fixture", "llm"]
    model: str | None = None
    review_status: Literal["needs_review"] = "needs_review"

    @model_validator(mode="after")
    def check_quotes(self):
        for quote in self.analysis.evidence_quotes:
            if not quote.strip() or quote not in self.event.body:
                raise ValueError("Every evidence quote must occur verbatim in the source body")
        return self
