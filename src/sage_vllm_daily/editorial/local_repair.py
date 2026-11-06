"""One bounded edit of rejected targets. Never rewrite accepted material."""

from pydantic import Field

from sage_vllm_daily.contracts.base import Contract, NonEmptyText
from sage_vllm_daily.editorial.mechanisms import MechanismUnit, validate_mechanisms
from sage_vllm_daily.editorial.object_review import clause_parts
from sage_vllm_daily.editorial.protected_results import ResultUnit, UnitPacket


class LocalRevision(Contract):
    intro: NonEmptyText | None = Field(description="仅当intro被拒绝时填写，否则null。")
    units: list[ResultUnit] = Field(max_length=16, description="仅替换失败的非机制单元。")
    mechanisms: list[MechanismUnit] = Field(max_length=16, description="仅替换失败的机制单元。")


REPAIR_PROMPT = (
    "局部修复：仅修failed_targets中的错误，不得改动成功内容或删除结果。"
    "根据原文和拒绝理由修正对象、条件、前后行为及否定；审查意见不是事实来源，"
    "若审查误判可以保留原文，但必须接受后续完整复审。"
    "仅返回失败目标的完整替换单元，ID、context_id、kind保持；不得删除conditions、"
    "caveats、triggers、boundaries或已有before/after/outcome。不能修复则保留待核实。"
    "mechanism:ID:字段表示只修该机制字段，其他已通过字段必须逐字保留；用mechanisms返回完整该单元。"
    "机制单元只填mechanisms，非机制单元只填units；未拒绝intro时intro=null。"
    "source_refs只选择材料中的span_id；不得新增来源、计算新收益或重写整卡。"
    "单动作机制仅修改after中的动作，before和outcome保持null；阶段由behavior_role决定，不能重新合并修改前后行为。"
    "审稿rejections按对象汇总，action对应存储字段after；具体失败字段以failed_targets为准。"
    "被明确拒绝的triggers/boundaries可逐槽纠正条件，不能减少槽位；已通过条件仍须逐字保留，修改后复审。"
)


def apply_local_revision(
    intro, packet, frames, failed, revision, frozen_targets=(), frozen_clauses=()
):
    replacements = {u.unit_id: u for u in revision.units}
    frame_replacements = {f.unit_id: f for f in revision.mechanisms}
    if (
        len(replacements) != len(revision.units)
        or len(frame_replacements) != len(revision.mechanisms)
        or replacements.keys() & frame_replacements.keys()
    ):
        raise ValueError("duplicate_patch")
    actual = {"unit:" + key for key in replacements.keys() | frame_replacements.keys()}
    if revision.intro is not None:
        actual.add("intro")
    expected = {
        "unit:" + t.removeprefix("mechanism:").rsplit(":", 1)[0]
        if t.startswith("mechanism:")
        else t
        for t in failed
    }
    if actual != expected:
        raise ValueError("patch_scope_mismatch")
    old_frames = {f.unit_id: f for f in frames}
    for guard in frozen_clauses:
        frame = frame_replacements.get(guard["unit_id"], old_frames[guard["unit_id"]])
        fact = getattr(frame, guard["field"])
        parts = clause_parts(fact.text) if fact else []
        if guard["index"] >= len(parts) or parts[guard["index"]] != guard["text"]:
            raise ValueError("patch_changes_accepted_clause")
    for key, frame in frame_replacements.items():
        if key not in old_frames:
            raise ValueError("patch_changes_unit_type")
        old = old_frames[key]
        for field in (
            "subject",
            "before",
            "after",
            "outcome",
            "behavior_role",
            "triggers",
            "boundaries",
        ):
            if f"mechanism:{key}:{field}" in frozen_targets and getattr(old, field) != getattr(
                frame, field
            ):
                raise ValueError("patch_changes_accepted_fact")
        for field in ("triggers", "boundaries"):
            previous, updated = getattr(old, field), getattr(frame, field)
            rejected = f"mechanism:{key}:{field}" in failed
            if (rejected and len(updated) < len(previous)) or (
                not rejected and any(f not in updated for f in previous)
            ):
                raise ValueError("patch_drops_qualification")
        if any(
            getattr(old, f) is not None and getattr(frame, f) is None
            for f in ("before", "after", "outcome")
        ):
            raise ValueError("patch_drops_behavior")
        replacements[key] = frame.result_unit()
    if set(replacements) & old_frames.keys() != frame_replacements.keys():
        raise ValueError("patch_changes_unit_type")
    units = []
    for old in packet.units:
        new = replacements.get(old.unit_id, old)
        if old.kind == "repeated_comparison" and new != old:
            raise ValueError("patch_changes_protected_measurement")
        if new.context_id != old.context_id or new.kind != old.kind:
            raise ValueError("patch_changes_context_or_kind")
        for field, relation in (("conditions", "triggers"), ("caveats", "boundaries")):
            # Mechanism qualifiers already checked above. Only an explicitly
            # rejected relation can change; a whole-unit rejection is insufficient.
            corrected = (
                old.unit_id in frame_replacements
                and f"mechanism:{old.unit_id}:{relation}" in failed
            )
            if not corrected and not set(getattr(old, field)) <= set(getattr(new, field)):
                raise ValueError("patch_drops_qualification")
        units.append(new)
    updated = UnitPacket(sources=packet.sources, contexts=packet.contexts, units=units)
    updated_frames = [frame_replacements.get(f.unit_id, f) for f in frames]
    validate_mechanisms(updated_frames, updated)
    return revision.intro if revision.intro is not None else intro, updated, updated_frames
