"""Independent reverse coverage and simple narrative-language checks."""

import json
import re
from typing import Literal

from pydantic import Field, StrictBool, create_model

from sage_vllm_daily.contracts.base import Contract, NonEmptyText


class WritingValidationError(ValueError):
    pass


_COMMAND_LABEL = re.compile(
    r"(?:ruff (?:check|format)|pre-commit run|(?:pytest |python3? )?tests/[A-Za-z0-9_./-]+)"
    r"(?: -k (?:[\w.-]+|\"[\w .()-]+\"|'[\w .()-]+'))?(?: --[a-z-]+)*"
)
_OPTION_LABEL = re.compile(
    r"(?:--[a-z][a-z0-9-]*(?:[ =][\d.]+)?)(?: --[a-z][a-z0-9-]*(?:[ =][\d.]+)?)*"
)


def _source_bound_command(command, sources):
    if not (_COMMAND_LABEL.fullmatch(command) or _OPTION_LABEL.fullmatch(command)):
        return False
    for source in sources:
        if f"`{command}`" in source:
            return True
        for raw in source.splitlines():
            line = raw.strip()
            if line == command or (
                command.startswith("--")
                and line.startswith("vllm serve ")
                and line.endswith(" " + command)
            ):
                return True
    return False


class SourceCheck(Contract):
    target: NonEmptyText
    covered: StrictBool
    unit_ids: list[NonEmptyText]
    reason: NonEmptyText = Field(max_length=300)


class SourceCoverage(Contract):
    source_checks: list[SourceCheck]


COVERAGE_PROMPT = (
    "反向覆盖审查。只根据原始来源逐段检查正文是否保留信息，不参考先前审查结论。"
    "source_targets中的每一段独立输出一次target。只有该段全部相关机制、条件、测试结果、"
    "否定、保持不变的行为和版本差异都被正文明确保留才covered=true，给出对应unit_ids。"
    "总体相似、仅引用原文或笼统写语义不变，不能代表具体exists/put行为已写出。"
    "dense、sparse、compressed等对象分别核对；测试中某对象的行为不得因另一对象已覆盖而省略。"
    "版本特有开关与main实现的区别必须显式呈现。表格必须按编译结构核对各行列条件与结果。"
    "不需要扩写无关背景或纯链接，但列出的机制、实验和边界不能标为无关。"
    "理由简短中文。缺失时covered=false，不自行修正文稿，不建议重复搜索。"
)


def source_targets(material):
    targets = []
    last_source, checklist_depth, unchecked = None, 0, False
    for row in material["prose"]:
        text = row["text"].strip()
        if row["source_id"] != last_source:
            last_source, checklist_depth, unchecked = row["source_id"], 0, False
        heading = re.match(r"^(#{1,6})\s+(.+)$", text)
        if heading:
            depth = len(heading[1])
            if heading[2].casefold() == "checklist":
                checklist_depth = depth
            elif depth <= checklist_depth:
                checklist_depth = 0
            unchecked = False
        if checklist_depth and re.match(r"^[-*+]\s+\[ \]\s+", text):
            unchecked = True
            continue
        if unchecked and row["text"].startswith(("  ", "\t")):
            continue
        unchecked = False
        if (
            (text.startswith(("#", "```")) and not row.get("fenced"))
            or text.casefold() == "feedback on the implementation:"
            or re.fullmatch(r"-{3,}", text)
            or re.fullmatch(r"[-\w\s:]*https?://\S+", text)
        ):
            continue
        targets.append(
            {
                "target": f"source:{len(targets) + 1}",
                "source_id": row["source_id"],
                "text": text,
                **({"program_unit_id": row["program_unit_id"]} if "program_unit_id" in row else {}),
            }
        )
    for table in material["tables"]["tables"]:
        targets.append(
            {
                "target": f"source:{len(targets) + 1}",
                "source_id": table["item_id"],
                "table_id": table["table_id"],
                "text": json.dumps(table, ensure_ascii=False),
                "table": True,
                "source_quotes": [ref["quote"] for ref in table["evidence"]],
            }
        )
    return targets


def coverage_schema(targets):
    if not targets:
        return SourceCoverage
    check = create_model(
        "BoundSourceCheck",
        __base__=SourceCheck,
        target=(Literal[tuple(t["target"] for t in targets)], ...),
    )
    return create_model(
        "BoundSourceCoverage",
        __base__=SourceCoverage,
        source_checks=(list[check], Field(min_length=len(targets), max_length=len(targets))),
    )


def validate_source_coverage(review, targets, packet):
    expected = {t["target"]: t for t in targets}
    if (
        len(review.source_checks) != len(expected)
        or {c.target for c in review.source_checks} != expected.keys()
    ):
        raise WritingValidationError("source_coverage_protocol")
    units = {u.unit_id: u for u in packet.units}
    for check in review.source_checks:
        if not check.covered or not check.unit_ids:
            raise WritingValidationError("source_coverage_rejected")
        if (
            len(set(check.unit_ids)) != len(check.unit_ids)
            or not set(check.unit_ids) <= units.keys()
        ):
            raise WritingValidationError("source_coverage_unknown_unit")
        target = expected[check.target]
        # A general statement elsewhere cannot silently stand in for this source
        # paragraph. Require a linked unit that quotes this paragraph or table.
        refs = [
            r
            for key in check.unit_ids
            for r in units[key].source_refs
            if r.source_id == target["source_id"]
        ]
        quotes = target["source_quotes"] if target.get("table") else [target["text"]]
        if not any(r.quote in quote or quote in r.quote for r in refs for quote in quotes):
            raise WritingValidationError("source_coverage_unbound")


def validate_chinese_narrative(content, mechanisms=()):
    """Reject prose copied as English; this is not a Chinese style quality score."""
    texts = [content.intro, *(fact.text for frame in mechanisms for fact in frame.facts())]
    for unit in content.packet.units:
        texts.extend([unit.subject, unit.metric, *unit.conditions, *unit.caveats])
        if unit.predicate:
            texts.append(unit.predicate)
    for context in content.packet.contexts:
        texts.extend(context.conditions)
        if context.version_boundary:
            texts.append(context.version_boundary)
    for text in texts:
        if (
            not re.search(r"[\u3400-\u9fff]", text)
            and len(re.findall(r"\b[A-Za-z]{2,}\b", text)) >= 4
        ):
            commands = [
                re.sub(r"\s*[（(](?:main|this PR)[）)]$", "", value).strip(" `")
                for value in text.split("、")
            ]
            if all(
                _source_bound_command(command, content.packet.sources.values())
                for command in commands
            ):
                continue
            raise WritingValidationError("untranslated_narrative")
