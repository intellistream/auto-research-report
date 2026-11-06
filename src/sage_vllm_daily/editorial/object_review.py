"""Compact object verdicts expand to complete, field-addressable audit checks."""

import json
import re
from typing import Annotated, Literal, Union

from pydantic import Field, StrictBool, create_model

from sage_vllm_daily.contracts.base import Contract, NonEmptyText
from sage_vllm_daily.contracts.editorial import SourceRef
from sage_vllm_daily.editorial.mechanisms import ROLE_LABELS
from sage_vllm_daily.editorial.writing_validation import WritingValidationError


class ObjectCheck(Contract):
    target: NonEmptyText
    unsupported_fields: list[NonEmptyText] = Field(
        description="逐字段核对，列出不被原文支持的字段；全部支持才为空。包含第二分句及条件归属。"
    )
    reason: NonEmptyText
    source_refs: list[SourceRef] = Field(min_length=1)


class ObjectReview(Contract):
    groups: list[ObjectCheck]
    coverage_complete: StrictBool
    coverage_reason: NonEmptyText
    omissions: list[NonEmptyText]


FIELDS = ("subject", "triggers", "before", "after", "outcome", "boundaries", "behavior_role")


def review_chunks(groups, size=4):
    return [groups[i : i + size] for i in range(0, len(groups), size)]


def reusable_groups(review, previous, current):
    if review is None or not review.coverage_complete or review.omissions:
        return []
    old = {g["target"]: g for g in previous}
    new = {g["target"]: g for g in current}
    return [
        g
        for g in review.groups
        if not g.unsupported_fields and g.target in new and old.get(g.target) == new[g.target]
    ]


def clause_parts(text):
    return [s.strip() for s in re.split(r"[，；。]", text) if s.strip()]


def accepted_clauses(review, groups):
    rejected = {v.target: set(v.unsupported_fields) for v in review.groups}
    guards = []
    for group in groups:
        for field, value in group["fields"].items():
            match = re.fullmatch(r"(before|after|outcome|action)\[(\d+)\]", field)
            if match and field not in rejected[group["target"]]:
                guards.append(
                    {
                        "unit_id": group["target"].removeprefix("unit:"),
                        "field": "after" if match[1] == "action" else match[1],
                        "index": int(match[2]) - 1,
                        "text": value["focus"],
                    }
                )
    return guards


def atomic_fields(frame):
    """Expose clauses separately for review only; never alter source or output text."""
    result = {}
    single = (
        frame["before"] is None
        and frame["outcome"] is None
        and frame["behavior_role"] != "legacy_change"
    )
    for key in FIELDS:
        value = frame[key]
        exposed_key = "action" if single and key == "after" else key
        if value is None:
            continue
        if key in {"before", "after", "outcome"}:
            clauses = clause_parts(value["text"])
            if len(clauses) > 1:
                for n, clause in enumerate(clauses, 1):
                    result[f"{exposed_key}[{n}]"] = {
                        "owner": frame["subject"]["text"],
                        "sentence": value["text"],
                        "focus": clause,
                        "source_refs": value["source_refs"],
                    }
                continue
        result[exposed_key] = (
            {"code": value, "meaning": ROLE_LABELS[value]}
            if single and key == "behavior_role"
            else value
        )
    return result


def object_groups(content, mechanisms):
    frames = {frame.unit_id: frame for frame in mechanisms}
    spans = {span.unit_id: span for span in content.spans}
    groups = [{"target": "intro", "fields": {"text": content.intro}}]
    for unit in content.packet.units:
        span = spans[unit.unit_id]
        text = content.text[span.start : span.end]
        fields = {"text": text}
        if unit.unit_id in frames:
            frame = frames[unit.unit_id].model_dump(mode="json")
            fields = {"unit": text, **atomic_fields(frame)}
        groups.append(
            {
                "target": "unit:" + unit.unit_id,
                "fields": fields,
                "source_refs": [r.model_dump(mode="json") for r in unit.source_refs],
            }
        )
    for context in content.packet.contexts:
        if context.conditions or context.version_boundary:
            groups.append(
                {
                    "target": "context:" + context.context_id,
                    "fields": {
                        "text": json.dumps(context.model_dump(mode="json"), ensure_ascii=False),
                    },
                }
            )
    return groups


def field_target(group, field):
    if field in {"text", "unit"}:
        return group["target"]
    base = field.split("[", 1)[0]
    return (
        "mechanism:"
        + group["target"].removeprefix("unit:")
        + ":"
        + ("after" if base == "action" else base)
    )


def object_schema(groups):
    variants = tuple(
        create_model(
            f"ObjectCheck{i}",
            __base__=ObjectCheck,
            target=(Literal[group["target"]], ...),
            unsupported_fields=(
                list[Literal[tuple(group["fields"])]],
                Field(max_length=len(group["fields"])),
            ),
        )
        for i, group in enumerate(groups)
    )
    check = (
        variants[0]
        if len(variants) == 1
        else Annotated[Union[variants], Field(discriminator="target")]
    )
    return create_model(
        "BoundObjectReview",
        __base__=ObjectReview,
        groups=(list[check], Field(min_length=len(groups), max_length=len(groups))),
    )


def expand_review(review, groups):
    expected = {g["target"]: g for g in groups}
    if len(review.groups) != len(expected) or {g.target for g in review.groups} != expected.keys():
        raise WritingValidationError("object_review_coverage")
    checks = {}
    for verdict in review.groups:
        group = expected[verdict.target]
        rejected = verdict.unsupported_fields
        if len(set(rejected)) != len(rejected) or not set(rejected) <= group["fields"].keys():
            raise WritingValidationError("object_review_unknown_field")
        for field in group["fields"]:
            target = field_target(group, field)
            if target not in checks:
                checks[target] = {
                    "target": target,
                    "supported": True,
                    "reason": verdict.reason,
                    "source_refs": [r.model_dump(mode="json") for r in verdict.source_refs],
                }
            checks[target]["supported"] &= field not in rejected
    return {
        "checks": list(checks.values()),
        "coverage_complete": review.coverage_complete,
        "coverage_reason": review.coverage_reason,
        "omissions": review.omissions,
    }


OBJECT_REVIEW_PROMPT = (
    "独立语义审查：按required_groups逐对象审查，不把结构合法或逐字引用当成事实成立。"
    "每组只输出一次target。逐一检查fields中所有字段，包括整句的第二分句；"
    "字段带[1]/[2]是同一句的检查定位：sentence保留完整断言，focus仅标出本次检查片段。"
    "必须连同sentence的时间和条件核对，不能把逗号前的时间状语当成孤立断言。"
    "同时核对owner：另一对象的结果或保持不变不能附到当前对象；引用同段不能证明归属。"
    "unsupported_fields填写被否定的字段名，不能只检查首句，不能把遗漏检查当成全部支持。"
    "subject：原文究竟说谁；triggers：条件是否只限定该对象，有无把后端/版本条件扩到相邻对象；"
    "对象名里夹带的状态也要核对：若对象名说开关开启、triggers说关闭，不能同时放行这两个前提。"
    "action的阶段按behavior_role的中文meaning核对，不能把所有action看作本次新增。"
    "兼容before/after按behavior_role解释：pr_change核对本次改动；existing_behavior和unchanged允许前后相同，"
    "原文说明一直如此即可，不能因没有新增改动而拒绝既有行为；validation核对测试行为，workaround核对避障措施。"
    "outcome：发生什么，不能把相邻对象结果移过来；"
    "behavior_role：pr_change为本次代码修改，unchanged为明确保留行为，workaround为临时绕过，"
    "prior_behavior为修改前行为；"
    "existing_behavior为既有背景，validation为测试行为，proposal为未落实提案。"
    "关闭开关能避开故障不自动意味着PR删除或关闭该开关；still/unchanged不能写成本次新增。"
    "接受原文支持的中文同义转述，角色是语义分类，原文不必出现schema中的英文角色名。"
    "原文不必把条件写成名为triggers的列表，也不必把括号补充标为boundaries；"
    "仅在实际句意错误、前提错配或缺证据时拒绝，不因原文没有使用这些结构标签而拒绝。"
    "unit/text：核对完整呈现，包含条件、否定、比较方向、每个分句和未覆盖边界。"
    "以完整source为准：引用段落只提供线索，必须检查其他段落是否限制、反驳或解释该对象。"
    "自然语言必须是中文，保留必要技术标识符，但不能整句复制英文充当中文条件或行为。"
    "reason用简短中文指出支持关系或具体错误，选择最相关span_id。"
    "本次仅审核指定groups，coverage_complete表示这些组是否全部审核（全部核对即true，即使有unsupported_fields）；omissions仅列缺失的审核目标。"
    "不因其他对象未出现在本批而报事实遗漏，完整来源覆盖由后续独立审查执行。不得为求通过改写原文。"
)
