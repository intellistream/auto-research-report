"""Translate existing text slots without moving relations or editing evidence."""

import copy
import re
from typing import Literal

from pydantic import Field, create_model

from sage_vllm_daily.contracts.base import Contract, NonEmptyText
from sage_vllm_daily.editorial.writing_validation import WritingValidationError


class Translation(Contract):
    target: NonEmptyText
    text: NonEmptyText = Field(
        description="原槽位的中文等义表达，不加解释、不改对象、阶段、否定和限定词。"
    )


class TranslatedIntroduction(Contract):
    translations: list[Translation]


def translation_targets(data):
    targets = []

    def visit(value, path=(), field=""):
        if isinstance(value, dict):
            for key, item in value.items():
                if key not in {"source_refs", "sources"}:
                    visit(item, (*path, key), key)
        elif isinstance(value, list):
            for i, item in enumerate(value):
                visit(item, (*path, i), field)
        elif (
            isinstance(value, str)
            and field
            in {
                "text",
                "subject",
                "metric",
                "predicate",
                "label",
                "version_boundary",
                "conditions",
                "caveats",
            }
            and re.search(r"[A-Za-z]", value)
            and not re.search(r"[\u3400-\u9fff]", value)
        ):
            targets.append(
                {"target": f"t{len(targets) + 1}", "path": list(path), "original": value}
            )

    visit(data)
    return targets


def translation_schema(targets):
    item = create_model(
        "BoundTranslation",
        __base__=Translation,
        target=(Literal[tuple(t["target"] for t in targets)], ...),
    )
    return create_model(
        "BoundTranslatedIntroduction",
        __base__=TranslatedIntroduction,
        translations=(list[item], Field(min_length=len(targets), max_length=len(targets))),
    )


def locked_terms(text):
    return set(
        re.findall(
            r"`[^`]+`|\b[A-Za-z]\w*_\w+\b|\b[A-Za-z_]\w*\(\)|#\d+|\b(?:v?\d+(?:\.\d+)*|[A-Z]{2,}[A-Za-z0-9.-]*)\b",
            text,
        )
    )


def apply_translations(data, targets, translations):
    expected = {t["target"]: t for t in targets}
    if len(translations) != len(expected) or {r["target"] for r in translations} != expected.keys():
        raise WritingValidationError("translation_scope_mismatch")
    result = copy.deepcopy(data)
    for row in translations:
        target = expected[row["target"]]
        if any(
            not re.search(
                (r"(?<![A-Za-z0-9_.])" if re.match(r"(?:v?\d|#\d)", term) else r"(?<![A-Za-z0-9_])")
                + re.escape(term)
                + r"(?![A-Za-z0-9_.])",
                row["text"],
            )
            for term in locked_terms(target["original"])
        ):
            raise WritingValidationError("translation_identifier_changed")
        node = result
        for part in target["path"][:-1]:
            node = node[part]
        node[target["path"][-1]] = row["text"]
    return result


LITERAL_TRANSLATIONS = {
    "failure is fixed": "故障得到修复",
    "failure is avoided": "避开故障",
    "request eager init": "请求立即初始化",
    "request lazy init": "请求延迟初始化",
    "no behavior change": "行为保持不变",
}


def translate_literals(data):
    targets = [
        t
        for t in translation_targets(data)
        if t["original"].strip().rstrip(".").casefold() in LITERAL_TRANSLATIONS
    ]
    rows = [
        {
            "target": t["target"],
            "text": LITERAL_TRANSLATIONS[t["original"].strip().rstrip(".").casefold()],
        }
        for t in targets
    ]
    return apply_translations(data, targets, rows), [
        {**t, "translated": row["text"]} for t, row in zip(targets, rows)
    ]


TRANSLATION_PROMPT = (
    "只做定向中文转换，不写引言或翻译任务说明。translation_targets是已经确定位置的原文案槽位，"
    "逐一返回同名target及中文text；不重新分析、不增删事实，不跨槽位合句。"
    "仅翻译original，保持对象、时间、条件、否定、范围和动作一致。"
    "技术标识符、函数名、版本、数字、反引号内代码逐字保留，英语自然语言改成中文。"
    "既有中文不会交给你改写；source_refs引用由程序保存，绝不输出或改写引文。"
)
