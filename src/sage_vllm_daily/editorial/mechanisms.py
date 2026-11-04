"""Source-bound mechanism relations; rendering is deterministic, truth is reviewed."""

from pydantic import Field, model_validator

from sage_vllm_daily.contracts.base import Contract, NonEmptyText
from sage_vllm_daily.contracts.editorial import SourceRef
from sage_vllm_daily.editorial.protected_results import ResultUnit


class AnchoredFact(Contract):
    text: NonEmptyText = Field(description="简短中文事实；保持否定、状态及技术标识符。")
    source_refs: list[SourceRef] = Field(min_length=1, max_length=8)


class MechanismUnit(Contract):
    unit_id: NonEmptyText
    context_id: NonEmptyText
    subject: AnchoredFact = Field(description="一个明确对象；引用须包含对象及其行为。")
    triggers: list[AnchoredFact] = Field(max_length=8)
    before: AnchoredFact | None = Field(description="修改前行为；材料未说明则null。")
    after: AnchoredFact | None = Field(description="修改后或保持不变的行为；未说明则null。")
    outcome: AnchoredFact | None = Field(description="已观察结果或明确的提案，不能推测收益。")
    boundaries: list[AnchoredFact] = Field(max_length=8)

    @model_validator(mode="after")
    def has_behavior(self):
        if self.before is None and self.after is None and self.outcome is None:
            raise ValueError("mechanism_without_behavior")
        return self

    def facts(self):
        return [
            self.subject,
            *self.triggers,
            *(fact for fact in (self.before, self.after, self.outcome) if fact is not None),
            *self.boundaries,
        ]

    def result_unit(self):
        refs = []
        for fact in self.facts():
            for ref in fact.source_refs:
                if ref not in refs:
                    refs.append(ref)
        predicate = "；".join(
            label + fact.text.rstrip("。；")
            for label, fact in (
                ("原行为：", self.before),
                ("修改后：", self.after),
                ("结果：", self.outcome),
            )
            if fact is not None
        )
        return ResultUnit(
            kind="statement",
            unit_id=self.unit_id,
            context_id=self.context_id,
            subject=self.subject.text,
            metric="结果",
            predicate=predicate,
            conditions=[f.text for f in self.triggers],
            caveats=[f.text for f in self.boundaries],
            source_refs=refs,
        )


def validate_mechanisms(frames, packet):
    """Bind every relation and quote to the actual published unit, not just its ID."""
    if len({frame.unit_id for frame in frames}) != len(frames):
        raise ValueError("duplicate_mechanism")
    units = {unit.unit_id: unit for unit in packet.units}
    for frame in frames:
        if units.get(frame.unit_id) != frame.result_unit():
            raise ValueError("mechanism_render_mismatch")
        for fact in frame.facts():
            for ref in fact.source_refs:
                if ref.quote not in packet.sources.get(ref.source_id, ""):
                    raise ValueError("mechanism_source_binding")
