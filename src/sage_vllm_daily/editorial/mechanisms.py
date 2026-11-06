"""Source-bound mechanism relations; rendering is deterministic, truth is reviewed."""

from typing import Literal

from pydantic import Field, model_validator

from sage_vllm_daily.contracts.base import Contract, NonEmptyText
from sage_vllm_daily.contracts.editorial import SourceRef
from sage_vllm_daily.editorial.protected_results import ResultUnit


class AnchoredFact(Contract):
    text: NonEmptyText = Field(description="简短中文事实；保持否定、状态及技术标识符。")
    source_refs: list[SourceRef] = Field(min_length=1, max_length=8)


class AtomicBehavior(Contract):
    """Production wire: a single actor/action/phase, no shared before/after scope."""

    unit_id: NonEmptyText
    context_id: NonEmptyText
    behavior_role: Literal[
        "prior_behavior",
        "pr_change",
        "unchanged",
        "workaround",
        "existing_behavior",
        "validation",
        "proposal",
    ]
    subject: AnchoredFact = Field(
        description="只写对象身份；开关状态、部署环境、版本等条件放triggers，不把with enabled之类状态塞进对象名。"
    )
    triggers: list[AnchoredFact] = Field(
        max_length=8,
        description="只属于当前阶段和当前动作的前提；不得把故障发生条件扩成所有修复的生效条件。",
    )
    action: AnchoredFact = Field(
        description="只写当前对象在当前阶段的一个行为；另一阶段或另一对象另建单元。"
    )
    boundaries: list[AnchoredFact] = Field(max_length=8)

    def mechanism(self):
        data = self.model_dump(mode="json")
        action = data.pop("action")
        return MechanismUnit(**data, before=None, after=action, outcome=None)


class MechanismUnit(Contract):
    unit_id: NonEmptyText
    context_id: NonEmptyText
    behavior_role: Literal[
        "legacy_change",
        "prior_behavior",
        "pr_change",
        "unchanged",
        "workaround",
        "existing_behavior",
        "validation",
        "proposal",
    ] = Field(
        default="legacy_change",
        description="区分本次代码修改、保持不变、临时绕过、既有行为、验证与提案。legacy_change仅用于读取历史凭据。",
    )
    subject: AnchoredFact = Field(description="一个明确对象；引用须包含对象及其行为。")
    triggers: list[AnchoredFact] = Field(max_length=8)
    before: AnchoredFact | None = Field(description="修改前行为；材料未说明则null。")
    after: AnchoredFact | None = Field(
        description="该对象的行为；由behavior_role确定是修改、保留、绕过或验证，不能混放。"
    )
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
                (ROLE_LABELS[self.behavior_role] + "：", self.after),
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


ROLE_LABELS = {
    "legacy_change": "修改后",
    "prior_behavior": "修改前",
    "pr_change": "本次修改",
    "unchanged": "保持不变",
    "workaround": "绕过方法",
    "existing_behavior": "既有行为",
    "validation": "验证行为",
    "proposal": "拟议修改",
}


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
