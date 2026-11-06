"""Source-audited paired metrics. Model verdicts are not human measurements."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from sage_vllm_daily.contracts.base import Contract, NonEmptyText

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Verdict = Literal["correct", "incorrect", "missing", "unknown"]


class FactAssessment(Contract):
    fact_id: NonEmptyText
    required: bool
    before: Verdict
    after: Verdict
    evidence: NonEmptyText


class FidelityAssessment(Contract):
    case_id: NonEmptyText
    input_digest: Digest
    baseline_digest: Digest | None
    candidate_digest: Digest | None
    reviewer_kind: Literal["human", "assistant"]
    reviewer: NonEmptyText
    facts: list[FactAssessment]
    human_edit_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def unique_and_measured(self):
        if len({f.fact_id for f in self.facts}) != len(self.facts):
            raise ValueError("duplicate_fact")
        if self.reviewer_kind != "human" and self.human_edit_seconds is not None:
            raise ValueError("human editing time requires a human measurement")
        return self


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def summarize(assessments):
    if len({a.case_id for a in assessments}) != len(assessments):
        raise ValueError("duplicate_case")
    facts = [f for a in assessments for f in a.facts]
    result = {
        "cases": len(assessments),
        "facts": len(facts),
        "reviewer_kinds": sorted({a.reviewer_kind for a in assessments}),
    }
    for field, label in (("before", "baseline"), ("after", "candidate")):
        correct = sum(getattr(f, field) == "correct" for f in facts)
        incorrect = sum(getattr(f, field) == "incorrect" for f in facts)
        result[label + "_fact_accuracy"] = ratio(correct, correct + incorrect)
        result[label + "_required_coverage"] = ratio(
            sum(f.required and getattr(f, field) == "correct" for f in facts),
            sum(f.required for f in facts),
        )
    paired = [a for a in assessments if a.baseline_digest and a.candidate_digest]
    protected = [f for a in paired for f in a.facts if f.before == "correct"]
    damage = sum(f.after in {"incorrect", "missing"} for f in protected)
    result["correct_content_damage_rate"] = ratio(damage, len(protected))
    result["new_incorrect_facts"] = sum(
        f.after == "incorrect" and f.before != "incorrect" for f in facts
    )
    result["correct_content_preservation_rate"] = ratio(
        sum(f.after == "correct" for f in protected), len(protected)
    )
    unknown = (
        not facts
        or len(paired) != len(assessments)
        or any(f.before == "unknown" or f.after == "unknown" for f in facts)
    )
    result["comparable_cases"] = len(paired)
    result["unreviewed_facts"] = sum(f.before == "unknown" or f.after == "unknown" for f in facts)
    result["non_regression"] = (
        None
        if unknown
        else (
            damage == 0
            and result["new_incorrect_facts"] == 0
            and sum(f.after == "incorrect" for f in facts)
            <= sum(f.before == "incorrect" for f in facts)
            and sum(f.required and f.after == "correct" for f in facts)
            >= sum(f.required and f.before == "correct" for f in facts)
        )
    )
    times = [a.human_edit_seconds for a in assessments if a.human_edit_seconds is not None]
    result["human_edit_seconds"] = sum(times) if times else None
    result["human_timed_cases"] = len(times)
    # A paired card sample cannot measure full-day discovery/report success.
    result["daily_success_rate"] = None
    result["ready_for_expansion"] = bool(
        result["non_regression"] is True
        and result["candidate_fact_accuracy"] == 1
        and result["candidate_required_coverage"] == 1
    )
    result["scope"] = "paired card facts, not full-day quality or an independent human assessment"
    return result
