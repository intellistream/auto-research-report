"""Source-bound editorial contracts. Structural validity never establishes truth."""

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, model_validator

from sage_vllm_daily.contracts.base import Contract
from sage_vllm_daily.contracts.base import NonEmptyText as Text

Finite = Annotated[Decimal, Field(allow_inf_nan=False)]


class SourceRef(Contract):
    source_id: Text
    quote: Text


Refs = Annotated[list[SourceRef], Field(min_length=1)]


class SourceBlock(Contract):
    source_id: Text
    item_id: Text
    group_id: Text
    source_type: Text
    locator: Text
    text: Text
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)
    ancestry: list[Text]
    truncated: bool


class SourceCatalog(Contract):
    blocks: list[SourceBlock]

    @model_validator(mode="after")
    def unique_ids(self):
        if len({b.source_id for b in self.blocks}) != len(self.blocks):
            raise ValueError("duplicate source IDs")
        return self

    def by_id(self) -> dict[str, SourceBlock]:
        return {block.source_id: block for block in self.blocks}

    def groups(self) -> dict[str, list[SourceBlock]]:
        result: dict[str, list[SourceBlock]] = {}
        for block in self.blocks:
            result.setdefault(block.group_id, []).append(block)
        return result


class BoundText(Contract):
    value: Text
    evidence: Refs


class MetricBase(Contract):
    metric_id: Text
    name: Text
    unit: Text
    scope: Literal["per_device", "whole_system", "unspecified"]
    evidence: Refs


class ComparisonMetric(MetricBase):
    kind: Literal["comparison"]
    baseline: Finite
    candidate: Finite


class DeltaMetric(MetricBase):
    kind: Literal["reported_delta"]
    value: Finite


class AbsoluteMetric(MetricBase):
    kind: Literal["absolute"]
    value: Finite


class RatioMetric(MetricBase):
    kind: Literal["ratio"]
    value: Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]


Metric = Annotated[
    ComparisonMetric | DeltaMetric | AbsoluteMetric | RatioMetric,
    Field(discriminator="kind"),
]


class ExperimentRecord(Contract):
    experiment_id: Text
    group_id: Text
    evidence: Refs
    hardware: BoundText | None
    model: BoundText | None
    parallelism: BoundText | None
    precision: BoundText | None
    workload: BoundText | None
    protocol: BoundText | None
    metrics: Annotated[list[Metric], Field(min_length=1)]


class TestPathObligation(Contract):
    """Program-authored closed grammar, not a general entailment annotation."""

    kind: Literal["independent_reconstruction_not_invocation"] = (
        "independent_reconstruction_not_invocation"
    )
    source_id: Text
    actual_path_quote: Text
    object_text: Text
    object_forms: Annotated[list[Text], Field(min_length=1)]
    function: Text


class CoverageRequirement(Contract):
    requirement_id: Text
    target_field: Text
    description: Text
    evidence: Refs
    required_text: Annotated[list[Text], Field(min_length=1)]
    # Trusted program-authored display aliases; never accept these from the writer.
    accepted_forms: dict[Text, list[Text]] = Field(default_factory=dict)
    # Legacy requirements remain literal checks. This relation must be checked
    # against accepted proposal text, never automatically copied source prefixes.
    test_path: TestPathObligation | None = None

    @model_validator(mode="after")
    def known_alias_keys(self):
        if set(self.accepted_forms).difference(self.required_text):
            raise ValueError("translation aliases require an existing required_text anchor")
        return self


class EditorialField(Contract):
    text: Text
    source_ids: Annotated[list[Text], Field(min_length=1)]


class EditorialDocument(Contract):
    revision: int = Field(ge=0, strict=True)
    fields: dict[Text, EditorialField]


class EditorialIssue(Contract):
    issue_id: Text
    target_field: Text
    code: Text
    message: Text
    requirement_id: Text | None = None


class ValidationReport(Contract):
    issues: list[EditorialIssue] = Field(default_factory=list)
    semantic_status: Literal["needs_semantic_review"] = "needs_semantic_review"

    @property
    def structural_pass(self) -> bool:
        return not self.issues


class ScopedPatch(Contract):
    expected_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    target_field: Text
    replacement: EditorialField
    issue_ids: Annotated[list[Text], Field(min_length=1)]
