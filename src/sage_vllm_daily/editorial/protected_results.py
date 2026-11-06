"""Opt-in, source-located result slots; structural checks do not certify facts.

Only the introduction is a writer slot. The caller retains the original packet
as the ledger's trust anchor. Digests detect edits, not malicious replacement of
both that anchor and the ledger. This module has no default-pipeline hooks.
"""

import hashlib
import json
from decimal import Decimal, localcontext
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from sage_vllm_daily.contracts.base import Contract
from sage_vllm_daily.contracts.base import NonEmptyText as Text
from sage_vllm_daily.contracts.editorial import SourceRef


def bounded_decimal(value: Decimal) -> Decimal:
    """Bound fixed-point rendering and exact arithmetic without rounding."""
    parts = value.as_tuple()
    if not value.is_finite() or len(parts.digits) > 128 or abs(parts.exponent) > 128:
        raise ValueError("numeric_render_bound")
    return value


class ResultValue(Contract):
    value: Annotated[Decimal, Field(allow_inf_nan=False)]
    unit: Text
    origin: Literal["observed", "calculated", "author_estimate"]
    operands: list["ResultValue"] = Field(default_factory=list)

    @field_validator("value")
    @classmethod
    def bounded_value(cls, value):
        return bounded_decimal(value)

    @model_validator(mode="after")
    def exact_sum(self):
        if self.origin != "calculated":
            if self.operands:
                raise ValueError("only calculated values have operands")
            return self
        if len(self.operands) < 2:
            raise ValueError("calculated values require at least two addition operands")
        if any(operand.unit != self.unit for operand in self.operands):
            raise ValueError("addition operands must have the result unit")
        # Avoid the ambient Decimal precision silently changing a claimed sum.
        numbers = [operand.value for operand in self.operands] + [self.value]
        precision = (
            max(n.adjusted() for n in numbers)
            - min(n.as_tuple().exponent for n in numbers)
            + len(str(len(numbers)))
            + 2
        )
        with localcontext() as ctx:
            ctx.prec = max(28, precision)
            if sum((operand.value for operand in self.operands), Decimal(0)) != self.value:
                raise ValueError("calculated value does not equal the operand sum")
        return self


class LabeledValue(Contract):
    label: Text
    value: ResultValue


class ReadingSeries(Contract):
    label: Text
    values: list[Annotated[Decimal, Field(allow_inf_nan=False)]] = Field(
        min_length=2, max_length=64
    )

    @field_validator("values")
    @classmethod
    def bounded_readings(cls, values):
        return [bounded_decimal(value) for value in values]


class RepeatedComparison(Contract):
    unit: Text
    baseline: ReadingSeries
    candidate: ReadingSeries

    @model_validator(mode="after")
    def same_run_count(self):
        if len(self.baseline.values) != len(self.candidate.values):
            raise ValueError("repeated measurement run counts differ")
        return self


class ResultContext(Contract):
    context_id: Text
    conditions: list[Text] = Field(default_factory=list)
    version_boundary: Text | None = None


class ResultUnit(Contract):
    kind: Literal["comparison", "observation", "statement", "repeated_comparison"]
    unit_id: Text
    context_id: Text
    subject: Text
    metric: Text
    conditions: list[Text] = Field(default_factory=list)
    source_refs: Annotated[list[SourceRef], Field(min_length=1)]
    caveats: list[Text] = Field(default_factory=list)
    baseline: LabeledValue | None = None
    candidate: LabeledValue | None = None
    value: ResultValue | None = None
    predicate: Text | None = None
    repeated: RepeatedComparison | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def shape(self):
        present = {
            name
            for name in ("baseline", "candidate", "value", "predicate", "repeated")
            if getattr(self, name) is not None
        }
        expected = {
            "comparison": {"baseline", "candidate"},
            "observation": {"value"},
            "statement": {"predicate"},
            "repeated_comparison": {"repeated"},
        }
        if present != expected[self.kind]:
            raise ValueError(f"invalid fields for {self.kind}")
        if self.kind == "comparison":
            if self.baseline.value.unit != self.candidate.value.unit:
                raise ValueError("comparison units differ")
        return self


class UnitPacket(Contract):
    sources: dict[Text, Text]
    contexts: Annotated[list[ResultContext], Field(min_length=1)]
    units: Annotated[list[ResultUnit], Field(min_length=1)]

    @model_validator(mode="after")
    def bindings(self):
        context_ids = [context.context_id for context in self.contexts]
        unit_ids = [unit.unit_id for unit in self.units]
        if len(set(context_ids)) != len(context_ids) or len(set(unit_ids)) != len(unit_ids):
            raise ValueError("duplicate context or unit IDs")
        for unit in self.units:
            if unit.context_id not in context_ids:
                raise ValueError("unknown context ID")
            for ref in unit.source_refs:
                if ref.source_id not in self.sources:
                    raise ValueError("unknown source ID")
                if ref.quote not in self.sources[ref.source_id]:
                    raise ValueError("quote is not verbatim in source")
        return self


class ResultSpan(Contract):
    unit_id: Text
    context_id: Text
    start: int
    end: int
    text_digest: str
    unit_digest: str
    source_refs: list[SourceRef]


class ResultAssembly(Contract):
    intro: str
    text: str
    spans: list[ResultSpan]
    packet_digest: str
    intro_digest: str


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _contract_digest(value: Contract) -> str:
    return _digest(json.dumps(value.model_dump(mode="json"), sort_keys=True, ensure_ascii=False))


def _number(value: Decimal) -> str:
    return format(bounded_decimal(value), "f")


def _value(value: ResultValue) -> str:
    result = f"{_number(value.value)} {value.unit}"
    if value.origin == "author_estimate":
        return result + "（作者估算）"
    if value.origin == "calculated":
        return result + "（由" + "+".join(_value(v) for v in value.operands) + "相加）"
    return result


def render_unit(unit: ResultUnit) -> str:
    """Render a validated unit with every qualifier attached to its own value."""
    unit = ResultUnit.model_validate(unit.model_dump(mode="python"))
    prefix = "在" + "、".join(unit.conditions) + "条件下，" if unit.conditions else ""
    prefix += unit.subject
    if not (unit.kind == "statement" and unit.metric == "结果"):
        prefix += "的" + unit.metric
    if unit.kind == "comparison":
        body = (
            f"从{unit.baseline.label}的{_value(unit.baseline.value)}"
            f"变为{unit.candidate.label}的{_value(unit.candidate.value)}"
        )
    elif unit.kind == "observation":
        body = "为" + _value(unit.value)
    elif unit.kind == "repeated_comparison":
        series = unit.repeated
        body = "各次读数为" + "，".join(
            f"{arm.label} {' / '.join(_number(value) for value in arm.values)} {series.unit}"
            for arm in (series.baseline, series.candidate)
        )
    else:
        body = "：" + unit.predicate
    suffix = "；" + "；".join(unit.caveats) if unit.caveats else ""
    return (prefix + body + suffix).rstrip("。") + "。"


def assemble_results(intro: str, packet: UnitPacket) -> ResultAssembly:
    """Copy/revalidate inputs; generate all result text independently of intro.

    Context blocks follow first appearance in units, and preserve order within
    each block. Different context IDs never share a heading, even if equal in
    content. Span offsets count Python Unicode characters, with exclusive ends.
    """
    packet = UnitPacket.model_validate(packet.model_dump(mode="python"))
    text = intro + ("\n\n" if intro else "")
    spans = []
    contexts = {context.context_id: context for context in packet.contexts}
    for index, context_id in enumerate(dict.fromkeys(unit.context_id for unit in packet.units)):
        if index:
            text += "\n\n"
        context = contexts[context_id]
        if context.conditions:
            text += (
                "测试条件："
                + "；".join(condition.rstrip("。；") for condition in context.conditions)
                + "。"
            )
        for unit in (unit for unit in packet.units if unit.context_id == context_id):
            rendered = render_unit(unit)
            start = len(text)
            text += rendered
            spans.append(
                ResultSpan(
                    unit_id=unit.unit_id,
                    context_id=unit.context_id,
                    start=start,
                    end=len(text),
                    text_digest=_digest(rendered),
                    unit_digest=_contract_digest(unit),
                    source_refs=unit.source_refs,
                )
            )
        if context.version_boundary:
            text += context.version_boundary.rstrip("。") + "。"
    return ResultAssembly(
        intro=intro,
        text=text,
        spans=spans,
        packet_digest=_contract_digest(packet),
        intro_digest=_digest(intro),
    )


def verify_assembly(assembly: ResultAssembly, packet: UnitPacket) -> bool:
    """Compare against a fresh render from the caller's retained trusted packet."""
    try:
        expected = assemble_results(assembly.intro, packet)
        return assembly.model_dump(mode="json") == expected.model_dump(mode="json")
    except (ValueError, TypeError, AttributeError):
        return False
