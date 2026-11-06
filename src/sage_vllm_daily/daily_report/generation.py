"""Generate group JSON and a complete summary body using the existing safe transport."""

import json
from pathlib import Path
from typing import Protocol

from sage_vllm_daily.agents.harness import Budget, HarnessError, LLMClient
from sage_vllm_daily.agents.tools import untrusted_source
from sage_vllm_daily.contracts.daily_report import Group, GroupReply
from sage_vllm_daily.daily_report.assembly import (
    ReportCheckFailed,
    validate_groups,
    validate_intro,
    validate_summary,
)
from sage_vllm_daily.daily_report.prose import (
    PLAIN_FIELDS,
    dense_prose_fields,
    entry_writer_material,
    unexplained_english,
    validate_effect_selection,
    validate_entry_prose,
)


class Generator(Protocol):
    def group(self, chapter: str, cards: list[dict]) -> GroupReply: ...
    def summarize(self, entries: list[dict]) -> str: ...


class ModelGenerator:
    reader_view = True
    plain_chinese = True

    def __init__(self, client: LLMClient):
        self.client = client
        self.fallbacks = []

    def _generate(self, prompt, payload, identity, *, require_json, correction="", role="research"):
        system = (Path(__file__).parent / (prompt + ".md")).read_text(encoding="utf-8")
        response = self.client.complete(
            role,
            [
                {"role": "system", "content": system + correction},
                {
                    "role": "user",
                    "content": untrusted_source(json.dumps(payload, ensure_ascii=False), identity),
                },
            ],
            Budget(
                identity,
                max_tokens=1000000,
                max_tool_calls=0,
                max_seconds=self.client.config.timeout_seconds,
            ),
            require_json=require_json,
        )
        return response.message["content"]

    def _validated(self, prompt, payload, identity, validate, fallback, *, require_json):
        correction = ""
        for _ in range(2):
            try:
                return validate(
                    self._generate(
                        prompt,
                        payload,
                        identity,
                        require_json=require_json,
                        correction=correction,
                    )
                )
            except (ValueError, HarnessError) as error:
                reason = (
                    error.code if isinstance(error, ReportCheckFailed) else type(error).__name__
                )
                if isinstance(error, HarnessError) and str(error) != (
                    "Model output failed JSON or protocol validation"
                ):
                    break
                correction = "\n上一次回复未通过结构校验。只按原始输入重答，严格遵守格式。" + (
                    " 核对每个 card_id 在要求的分组中恰好出现一次。" if prompt == "grouping" else ""
                )
        self.fallbacks.append({"stage": identity, "reason": reason})
        return fallback

    def select_effects(self, card_id, payload):
        unit_ids = [unit["unit_id"] for unit in payload["units"]]
        required = set(payload["required_unit_ids"])

        def validate(text):
            reply = json.loads(text)
            if not isinstance(reply, dict) or reply.keys() != {"unit_ids"}:
                raise ValueError("invalid effects selection response")
            return validate_effect_selection(reply["unit_ids"], unit_ids, required)

        return self._validated(
            "effects", payload, "effects:" + card_id, validate, unit_ids, require_json=True
        )

    def _repair_plain_fields(self, identity, draft, material):
        pending = {
            key: unexplained_english(draft[key])
            for key in PLAIN_FIELDS
            if isinstance(draft.get(key), str)
        }
        pending = {key: terms for key, terms in pending.items() if terms}
        source = entry_writer_material(material)
        correction = (
            "\n根据 fields 重新写这几个栏位，只返回与 fields 同键的扁平 JSON。"
            "说清原来发生了什么和改动怎样起作用。源码名用其中文用途代替，"
            "例如文件名改写为对应模块，函数名改写为它执行的动作。"
            "每段只允许使用 allowed_reader_terms 中的英文术语及底稿中的具体型号，"
            "不要保留任何文件名、函数名、参数、代码路径或英文异常文本。"
            "保留触发条件、故障范围和不确定性。"
        )
        for attempt in range(2):
            if not pending:
                break
            payload = {
                "fields": {key: source["fields"][key] for key in pending},
                "plain_chinese": True,
                "needs_review": material.get("needs_review", False),
                "allowed_reader_terms": source["allowed_reader_terms"],
                "untranslated_terms": pending.copy(),
            }
            retry = (
                "\n上一稿仍有栏位未通过。只改本次列出的栏位。"
                "先用中文讲清改动，再写仍沿用的路径或限制。"
                "把 untranslated_terms 列出的英文换成用途描述，例如 API server 写成「接口服务」，"
                "TYPE_CHECKING 写成「仅在类型检查时执行」。"
                if attempt
                else ""
            )
            try:
                simpler = json.loads(
                    self._generate(
                        "skills/vllm-daily-writing/SKILL",
                        payload,
                        identity + (":readability:retry" if attempt else ":readability"),
                        require_json=True,
                        correction=correction + retry,
                    )
                )
            except HarnessError:
                break
            except ValueError:
                continue
            if not isinstance(simpler, dict) or not simpler.keys() <= pending.keys():
                continue
            for key, text in simpler.items():
                try:
                    draft.update(validate_entry_prose({key: text}, material, partial=True))
                except ValueError:
                    if isinstance(text, str) and (terms := unexplained_english(text)):
                        pending[key] = terms
                else:
                    pending.pop(key)
        return draft

    def _simplify_dense_fields(self, identity, draft, material):
        dense = dense_prose_fields(draft)
        if not dense:
            return draft
        source = entry_writer_material(material)
        payload = {"fields": {key: source["fields"][key] for key in dense}, "draft": dense}
        try:
            simpler = json.loads(
                self._generate(
                    "skills/vllm-daily-writing/SKILL",
                    payload,
                    identity + ":readability",
                    require_json=True,
                    correction="\n只改写 draft 中列出的栏位。第一句只讲一个场景或动作，"
                    "第二句讲代价、后果或保留的路径。用组件的作用代替全套类名、函数名和参数名，"
                    "必要时保留最能定位改动的一个代码名。不要写异常类型、英文包装名或实现坐标。"
                    "不能改变触发条件、行为、结论或不确定性。只返回与 draft 同键的扁平 JSON 对象。",
                )
            )
            if (
                isinstance(simpler, dict)
                and simpler.keys() == dense.keys()
                and all(
                    isinstance(text, str) and len(text) < len(dense[key])
                    for key, text in simpler.items()
                )
            ):
                return validate_entry_prose({**draft, **simpler}, material, partial=True)
        except (ValueError, HarnessError):
            pass  # Review the structurally valid first draft when copyediting cannot improve it.
        return draft

    def polish_title(self, card_id, material):
        return self.polish_entry(card_id, {**material, "reader_view": True, "title_only": True})

    def polish_entry(self, card_id, material):
        identity = "prose:" + card_id
        stage = identity
        try:
            shape = (
                '{"title_zh":"…","problem":"…","optimization":"…","effects_and_limits":"…"}'
                if material.get("reader_view")
                else '{"problem":"…","optimization":"…","effects_and_limits":"…"}'
            )
            if material.get("title_only"):
                shape = '{"title_zh":"…"}'
            draft = json.loads(
                self._generate(
                    "skills/vllm-daily-writing/SKILL",
                    material if material.get("title_only") else entry_writer_material(material),
                    identity,
                    require_json=True,
                    correction="\n只返回以下扁平 JSON 对象。" + shape + "\n"
                    "每栏只依据对应栏位。保留决定行为或结果的数字，各栏不添加新数字。"
                    "required_effect_numbers 和 measurement_ranges 由程序核对，原样写入每个范围字符串及单位。"
                    "repeated_measurements 中的读数保留每组的斜线序列，组后写单位。"
                    "合入状态由程序另加。不要输出标签、来源链接或人工核查标记。"
                    + (
                        "本次仅补中文标题，fields仅为上下文，不返回、改写或审查正文。"
                        if material.get("title_only")
                        else ""
                    ),
                )
            )
            if (
                material.get("reader_view")
                and isinstance(draft, dict)
                and draft.keys() == {"title_zh", "fields"}
                and isinstance(draft["fields"], dict)
                and draft["fields"].keys() == material["fields"].keys()
            ):
                draft = {"title_zh": draft["title_zh"], **draft["fields"]}
            reader_view = material.get("reader_view", False)
            if reader_view:
                expected = (
                    {"title_zh"}
                    if material.get("title_only")
                    else material["fields"].keys() | {"title_zh"}
                )
                if not isinstance(draft, dict) or draft.keys() != expected:
                    raise ValueError("invalid entry prose fields")
                if material.get("plain_chinese"):
                    draft = self._repair_plain_fields(identity, draft, material)
                checked = {}
                for key, text in draft.items():
                    try:
                        checked.update(validate_entry_prose({key: text}, material, partial=True))
                    except ValueError as error:
                        self.fallbacks.append({"stage": f"{identity}:{key}", "reason": str(error)})
                if not checked:
                    return None
                draft = checked
            else:
                draft = validate_entry_prose(draft, material)
            first_draft = {}
            if reader_view and not material.get("plain_chinese"):
                edited = self._simplify_dense_fields(identity, draft, material)
                first_draft = {key: text for key, text in draft.items() if edited[key] != text}
                draft = edited
            stage = identity + ":review"
            review_material = {**material, "draft": draft}
            if first_draft:
                review_material["first_draft"] = first_draft
            verdict = json.loads(
                self._generate(
                    "prose_review",
                    review_material,
                    stage,
                    require_json=True,
                    role="review",
                )
            )
            if (
                not isinstance(verdict, dict)
                or verdict.keys() != draft.keys()
                or any(
                    not isinstance(row, dict)
                    or row.keys() - {"use_first"} != {"ok", "reason"}
                    or type(row["ok"]) is not bool
                    or not isinstance(row["reason"], str)
                    or not row["reason"].strip()
                    or (
                        "use_first" in row
                        and (
                            key not in first_draft or row["use_first"] is not True or not row["ok"]
                        )
                    )
                    for key, row in verdict.items()
                )
            ):
                raise ValueError("entry prose review rejected")
            rejected = [key for key, row in verdict.items() if not row["ok"]]
            if rejected and not reader_view:
                raise ValueError("entry prose review rejected")
            for key in rejected:
                self.fallbacks.append(
                    {"stage": f"{stage}:{key}", "reason": "entry prose review rejected"}
                )
            accepted = {
                key: first_draft[key] if verdict[key].get("use_first") else text
                for key, text in draft.items()
                if verdict[key]["ok"]
            }
            return accepted or None
        except (ValueError, HarnessError) as error:
            known = {
                "invalid entry prose fields",
                "entry prose must be plain single paragraphs",
                "entry prose changed numeric literals",
                "invalid Chinese reader title",
                "entry prose changed repeated readings or unit",
                "entry prose changed observed measurement ranges",
                "entry prose asserts a test was not performed",
                "entry prose review rejected",
            }
            reason = str(error) if str(error) in known else type(error).__name__
            self.fallbacks.append({"stage": stage, "reason": reason})
            return None

    def group(self, chapter, cards):
        intro_only = chapter == "papers"
        card_ids = [card["card_id"] for card in cards]

        def validate(text):
            reply = GroupReply.model_validate_json(text, strict=True)
            validate_intro(reply.intro)
            if intro_only:
                if reply.groups:
                    raise ValueError("Paper introduction must not include groups")
            else:
                validate_groups(reply, card_ids)
            return reply

        return self._validated(
            "grouping",
            {"cards": cards, "intro_only": intro_only},
            ("intro:" if intro_only else "group:") + chapter,
            validate,
            GroupReply(
                intro="本章组稿生成待核查，以下按原卡片保留本次已收录条目。",
                groups=[]
                if intro_only
                else [Group(title="已收录更新（分组待核查）", card_ids=card_ids)],
            ),
            require_json=True,
        )

    def summarize(self, entries):
        def validate(text):
            validate_summary(text)
            return text

        return self._validated(
            "summary",
            {"entries": entries},
            "daily-summary",
            validate,
            "本日归纳生成待核查。本次已收录条目见各章。",
            require_json=False,
        )


class ReplayGenerator:
    """Explicit frozen responses for the current plain-summary contract."""

    def __init__(self, responses: dict):
        if (
            set(responses)
            - {"effect_selections", "entry_prose", "entry_titles", "reader_view", "plain_chinese"}
            != {"schema_version", "input_sha256", "groups", "summary"}
            or responses["schema_version"] != "daily-report-responses/0.3"
            or not isinstance(responses["groups"], dict)
            or not isinstance(responses["summary"], str)
            or not isinstance(responses.get("effect_selections", {}), dict)
            or not isinstance(responses.get("entry_prose", {}), dict)
            or not isinstance(responses.get("entry_titles", {}), dict)
            or type(responses.get("reader_view", False)) is not bool
            or type(responses.get("plain_chinese", False)) is not bool
        ):
            raise ValueError(
                "replay requires daily-report-responses/0.3 with a plain summary string"
            )
        self.responses = responses
        self.reader_view = responses.get("reader_view", False)
        self.plain_chinese = responses.get("plain_chinese", False)
        self.calls = []

    def select_effects(self, card_id, payload):
        return self.responses.get("effect_selections", {}).get(
            card_id, [unit["unit_id"] for unit in payload["units"]]
        )

    def polish_entry(self, card_id, material):
        return self.responses.get("entry_prose", {}).get(card_id)

    def polish_title(self, card_id, material):
        return self.responses.get("entry_titles", {}).get(card_id)

    def group(self, chapter, cards):
        self.calls.append((chapter, [c["card_id"] for c in cards]))
        return GroupReply.model_validate(self.responses["groups"][chapter], strict=True)

    def summarize(self, entries):
        return self.responses["summary"]
