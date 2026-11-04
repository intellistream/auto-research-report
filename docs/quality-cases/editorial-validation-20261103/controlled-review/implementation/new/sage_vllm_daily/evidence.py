"""Version 2 evidence contract, independent of the existing version 1 runner.

Structural validation establishes referential integrity, not factual truth.
Captured excerpts and AI annotations still require a domain review.
"""

import hashlib
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    model_validator,
)

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
GitSha = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
Number = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
PositiveNumber = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
EvidenceIds = Annotated[list[Text], Field(min_length=1)]
REPORT_TZ = timezone(timedelta(hours=8))


class ContractV2(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TemporalValue(ContractV2):
    precision: Literal["exact", "date", "unknown"]
    timestamp: AwareDatetime | None = None
    day: date | None = None
    timezone: Literal["UTC", "Asia/Shanghai"] | None = None
    unknown_reason: Text | None = None

    @model_validator(mode="after")
    def consistent_precision(self):
        if self.precision == "exact" and (self.timestamp is None or self.day is not None):
            raise ValueError("exact time requires only a timezone-aware timestamp")
        if self.precision == "date" and (self.day is None or self.timestamp is not None):
            raise ValueError("date-only time requires a day and no invented timestamp")
        if self.precision == "unknown" and (
            self.timestamp is not None or self.day is not None or not self.unknown_reason
        ):
            raise ValueError("unknown time requires a reason and no timestamp/day")
        return self


def date_membership(value: TemporalValue, report_day: date) -> str:
    """Classify this specific event, not the whole paper/PR, in a Beijing day."""
    start = datetime.combine(report_day, time.min, REPORT_TZ)
    end = start + timedelta(days=1)
    if value.precision == "exact":
        return "in_window" if start <= value.timestamp < end else "outside_window"
    if value.precision == "date" and value.timezone is not None:
        source_tz = REPORT_TZ if value.timezone == "Asia/Shanghai" else timezone.utc
        earliest = datetime.combine(value.day, time.min, source_tz)
        latest = earliest + timedelta(days=1)
        if start <= earliest and latest <= end:
            return "in_window"
        if latest <= start or earliest >= end:
            return "outside_window"
    return "uncertain"


class PullRequestOrigin(ContractV2):
    kind: Literal["github_pr"]
    repository: Literal["vllm-project/vllm", "vllm-project/vllm-ascend"]
    pr_number: int = Field(gt=0)
    url: HttpUrl
    head_sha: GitSha
    base_sha: GitSha
    status_observed: Literal["open", "closed", "merged"]

    @model_validator(mode="after")
    def check_identity(self):
        expected = f"https://github.com/{self.repository}/pull/{self.pr_number}"
        if str(self.url).rstrip("/") != expected:
            raise ValueError("PR URL must match repository and pr_number")
        return self


class PaperOrigin(ContractV2):
    kind: Literal["paper"]
    url: HttpUrl
    identifier: Text
    version: Text


class ArticleOrigin(ContractV2):
    kind: Literal["article"]
    url: HttpUrl
    publisher: Text
    article_type: Literal["official_blog", "technical_article"]


Origin = Annotated[PullRequestOrigin | PaperOrigin | ArticleOrigin, Field(discriminator="kind")]


class SourceSnapshot(ContractV2):
    source_id: Text
    url: HttpUrl
    kind: Literal["pr_body", "code_diff", "article", "paper", "metadata"]
    version: Text
    captured_at: AwareDatetime
    scope: Literal["selected_excerpt", "full_text"]
    content: str = Field(min_length=1)
    sha256: Sha256

    @model_validator(mode="after")
    def verify_hash(self):
        if hashlib.sha256(self.content.encode("utf-8")).hexdigest() != self.sha256:
            raise ValueError("Source sha256 does not match UTF-8 content")
        return self


class EvidenceSpan(ContractV2):
    evidence_id: Text
    source_id: Text
    locator: Text
    quote: str = Field(min_length=1)


class SupportedClaim(ContractV2):
    text: Text
    basis: Literal["author_statement", "code_reading", "author_measurement", "inference"]
    evidence_ids: EvidenceIds


class ProgressEvent(ContractV2):
    kind: Literal[
        "opened",
        "merged",
        "closed",
        "code_revision",
        "new_measurement",
        "first_submission",
        "publication",
        "article_revision",
    ]
    time: TemporalValue
    evidence_ids: EvidenceIds
    date_note: Text


class ExperimentConditions(ContractV2):
    # Required keys with nullable values make omissions visible to reviewers.
    hardware: Text | None
    model: Text | None
    precision: Text | None
    parallelism: Text | None
    workload: Text | None
    baseline_revision: Text | None
    candidate_revision: Text | None
    repetitions: int | None = Field(ge=1)


class Measurement(ContractV2):
    measurement_id: Text
    metric: Text
    unit: Text
    level: Literal["end_to_end", "microbenchmark", "analytic_estimate"]
    direction: Literal["higher", "lower"]
    baseline: Number | None = None
    optimized: Number | None = None
    ratio_min: PositiveNumber | None = None
    ratio_max: PositiveNumber | None = None
    comparison: Literal["matched_pair", "unmatched", "absolute", "reported_ratio"]
    attribution: Literal["isolated", "combined", "uncertain"]
    statistic: Text
    conditions: ExperimentConditions
    evidence_ids: EvidenceIds
    limitations: list[Text]

    @model_validator(mode="after")
    def consistent_measurement(self):
        if self.comparison == "reported_ratio":
            if self.baseline is not None or self.optimized is not None:
                raise ValueError("ratio-only evidence must not invent baseline/optimized values")
            if self.ratio_min is None or self.ratio_max is None or self.ratio_min > self.ratio_max:
                raise ValueError("reported ratio requires an ordered positive range")
        else:
            if self.ratio_min is not None or self.ratio_max is not None:
                raise ValueError("ratios must use reported_ratio comparison")
            if self.optimized is None:
                raise ValueError("measurement requires an optimized/observed value")
            if self.comparison == "matched_pair" and self.baseline is None:
                raise ValueError("matched comparison requires a baseline")
            if self.comparison == "absolute" and self.baseline is not None:
                raise ValueError("absolute measurement cannot contain a baseline")
        return self

    def improvement_percent(self) -> Decimal | None:
        """Signed arithmetic change; it is not a statistical-significance test."""
        if self.comparison != "matched_pair" or self.attribution != "isolated" or not self.baseline:
            return None
        change = (self.optimized - self.baseline) / self.baseline * 100
        return change if self.direction == "higher" else -change


class EvidenceCardV2(ContractV2):
    schema_version: Literal["2.0"] = "2.0"
    card_id: Text
    title: Text
    origin: Origin
    observed_at: AwareDatetime
    event: ProgressEvent
    evidence_temporality: Literal["captured_state_only", "versioned_record"]
    relevant: bool
    relevance_reason: Text
    category: Literal[
        "kv_cache", "scheduling", "quantization", "kernel", "communication", "memory", "other"
    ]
    problem: SupportedClaim
    mechanism: list[SupportedClaim] = Field(min_length=1)
    effects: list[SupportedClaim]
    measurements: list[Measurement]
    no_measurement_reason: Text | None = None
    limitations: list[Text]
    unknowns: list[Text]
    sources: list[SourceSnapshot] = Field(min_length=1)
    evidence: list[EvidenceSpan] = Field(min_length=1)
    annotation_origin: Literal["assistant_source_checked", "llm", "human"]
    review_status: Literal["needs_review"] = "needs_review"

    @model_validator(mode="after")
    def check_evidence_graph(self):
        sources = {source.source_id: source for source in self.sources}
        evidence = {span.evidence_id: span for span in self.evidence}
        if len(sources) != len(self.sources) or len(evidence) != len(self.evidence):
            raise ValueError("Duplicate source/evidence IDs")
        if len({m.measurement_id for m in self.measurements}) != len(self.measurements):
            raise ValueError("Duplicate measurement IDs")
        for source in self.sources:
            if source.captured_at > self.observed_at:
                raise ValueError("source capture must not follow card observation")
        if self.event.time.timestamp is not None and self.event.time.timestamp > self.observed_at:
            raise ValueError("event time must not follow observation")
        for span in self.evidence:
            if span.source_id not in sources:
                raise ValueError("Unknown source reference")
            if not span.quote.strip() or span.quote not in sources[span.source_id].content:
                raise ValueError("Every quote must occur verbatim in its source snapshot")
        for item in [self.event, self.problem, *self.mechanism, *self.effects, *self.measurements]:
            if not set(item.evidence_ids) <= evidence.keys():
                raise ValueError("Unknown evidence reference")
        if not self.measurements and not self.no_measurement_reason:
            raise ValueError("Missing measurements require no_measurement_reason")
        if self.measurements and self.no_measurement_reason:
            raise ValueError("no_measurement_reason conflicts with measurements")
        return self
