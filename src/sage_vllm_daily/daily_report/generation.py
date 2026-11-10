"""Generate group JSON and a complete summary body using the existing safe transport."""

import json
import re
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
    PLAIN_TERMS,
    PROSE_FIELDS,
    UNWRITTEN_READER_FIELD,
    dense_prose_fields,
    entry_writer_material,
    source_terms_readable,
    unexplained_english,
    validate_effect_selection,
    validate_entry_prose,
)

_MEASUREMENT_IN_SUMMARY = re.compile(
    r"(?:\d+(?:\.\d+)?|[零一二两三四五六七八九十百千万亿点]+|[个十百千万]位数|[数几][十百千万亿]?)\s*"
    r"(?:毫秒|微秒|纳秒|秒|[%％倍]|ms\b|[µu]s\b|ns\b|tok(?:ens)?/s\b)"
)
_SUMMARY_PHASES = tuple(
    re.compile(pattern, re.I)
    for pattern in (
        r"(?<![A-Za-z])prefill(?![A-Za-z])|预填充",
        r"(?<![A-Za-z])decode(?![A-Za-z])|解码",
        r"(?<![A-Za-z])P\s*/\s*D(?![A-Za-z])|P、D 分离",
    )
)
_PENDING_FACT_FALLBACK = {
    "problem": "问题描述未通过自动核对，具体情况见来源。",
    "optimization": "改动描述未通过自动核对，具体做法见来源。",
    "effects_and_limits": "效果描述未通过自动核对，具体结果见来源。",
}


def _numbered_sources(sources):
    return {f"s{i}": source for i, source in enumerate(sources, 1) if source.strip()}


def _report_sources(entries):
    return _numbered_sources(
        "\n".join(entry[key] for key in ("title", "body", *PROSE_FIELDS) if entry.get(key))
        for entry in entries
    )


class Generator(Protocol):
    def group(self, chapter: str, cards: list[dict]) -> GroupReply: ...
    def summarize(self, entries: list[dict]) -> str: ...


class ModelGenerator:
    reader_view = True
    plain_chinese = True
    reader_projection = True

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

    def _validated(
        self, prompt, payload, identity, validate, fallback, *, require_json, instruction=""
    ):
        correction = ""
        for _ in range(2):
            try:
                return validate(
                    self._generate(
                        prompt,
                        payload,
                        identity,
                        require_json=require_json,
                        correction=instruction + correction,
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
                if reason == "summary_measurement_in_overview":
                    correction = (
                        "\n上一稿转述了测量数值或量级。只概括问题和改动方向，具体测量留给正文。"
                    )
                elif reason == "summary_repeats_entry_detail":
                    correction = (
                        "\n上一次归纳过长或拆成太多段。"
                        "每段围绕一种实际工程问题，只保留少量能说明主线的变化和必要取舍。"
                        "单条材料只写一段，不展开故障树、完整解决步骤或附带测试。"
                    )
                elif reason == "summary_unshared_phase":
                    correction = (
                        "\n首句把不同条目归到了同一阶段或部署方式。"
                        "首句只写具体的共同开销，各条自己的阶段或条件只在讲该条时写。"
                    )
                elif reason == "summary_source_fact_unconfirmed":
                    correction = (
                        "\n上一稿有事实无法由正文直接支持。缩短归纳，只留下来源明确写出的"
                        "原有问题和各项做法。不要合并归因，不补写收益或部署范围。"
                    )
        self.fallbacks.append({"stage": identity, "reason": reason})
        return fallback

    def _fact_check(self, identity, claims, sources, *, source_notes=(), findings=None):
        if not claims:
            return set()
        try:
            verdict = json.loads(
                self._generate(
                    "fact_review",
                    {"claims": claims, "sources": sources, "source_notes": source_notes},
                    identity,
                    require_json=True,
                    role="review",
                )
            )
        except (HarnessError, ValueError):
            return set()
        if not isinstance(verdict, dict):
            return set()
        if findings is not None:
            findings.update({key: row["source_fact"][:250] for key, row in verdict.items()
                             if key in claims and isinstance(row, dict)
                             and isinstance(row.get("source_fact"), str)})
        return {
            key
            for key, row in verdict.items()
            if key in claims
            and isinstance(row, dict)
            and all(
                isinstance(row.get(field), str) and row[field].strip()
                for field in ("source_fact", "claim_fact")
            )
            and row.get("ok") is True
            and isinstance(row.get("source_ids"), list)
            and row["source_ids"]
            and all(isinstance(ref, str) and ref in sources for ref in row["source_ids"])
        }

    def write_reader_entry(self, card_id, source_texts, *, existing=None):
        from sage_vllm_daily.daily_report.reader import FIELDS, paragraph, reader_field, repeated_method

        sources = _numbered_sources(source_texts.values())
        accepted = dict(existing or {})
        if repeated_method(accepted):
            accepted.pop("optimization", None)
        feedback = {}
        drafts = {}
        if not sources:
            return accepted
        for attempt in range(3):
            requested = [key for key in FIELDS if key not in accepted]
            if not requested:
                break
            prompt = "reader_shorten" if drafts else "reader_entry"
            payload = {"requested": requested, "approved": accepted, "review_feedback": feedback}
            payload["drafts" if drafts else "sources"] = drafts or sources
            try:
                reply = json.loads(self._generate(
                    prompt, payload,
                    f"reader-entry:{card_id}:{attempt}", require_json=True,
                    correction=(
                        "\n上一稿对应栏未通过核对。缩到原文明确支持的具体行为和边界。"
                        "把英文术语换成中文。效果栏只写最能确认的一项实际行为或验证结果及触发场景。"
                        "原文明确给出测量才写数字。省去不必要的测试和未测范围判断。"
                        if attempt else ""
                    ),
                ))
            except (HarnessError, ValueError):
                continue
            if not isinstance(reply, dict):
                continue
            drafts = {key: reply[key] for key in requested if isinstance(reply.get(key), str)}
            candidates = {
                key: text for key, raw in drafts.items()
                if reader_field(key, text := paragraph(raw), sources.values())
            }
            if repeated_method(accepted | candidates):
                candidates.pop("optimization", None)
            findings = {}
            passed = self._fact_check(
                f"reader-review:{card_id}:{attempt}", candidates, sources, findings=findings,
            )
            feedback = {
                key: findings.get(key, "简化成通顺中文，写一条原文直接支持的工程事实。")
                for key in requested if key not in passed
            }
            if "optimization" in feedback and repeated_method(accepted | drafts):
                feedback["optimization"] = "写这次新增或替换的具体动作，不复述标题或旧问题。"
            accepted.update({key: value for key, value in candidates.items() if key in passed})
            drafts = {key: drafts[key] for key in feedback if key in drafts and drafts[key].strip()}
            if len(accepted) == len(FIELDS):
                break
        short = {}
        for key in (key for key in FIELDS if key not in accepted):
            try:
                text = paragraph(self._generate(
                    "reader_single",
                    {"requested": key, "sources": sources, "approved": accepted,
                     "review_feedback": feedback.get(key)},
                    f"reader-single:{card_id}:{key}", require_json=False,
                ))
            except (HarnessError, ValueError):
                continue
            if reader_field(key, text, sources.values()):
                short[key] = text
        if repeated_method(accepted | short):
            short.pop("optimization", None)
        if short:
            passed = self._fact_check(f"reader-review:{card_id}:single", short, sources)
            accepted.update({key: value for key, value in short.items() if key in passed})
        feedback = {key: value for key, value in feedback.items() if key not in accepted}
        if feedback:
            self.fallbacks.append({"stage": "reader-entry:" + card_id, "unresolved": feedback})
        return accepted

    def _source_notes(self, identity, sources):
        try:
            extracted = json.loads(
                self._generate(
                    "fact_extract", {"sources": sources}, identity, require_json=True, role="review"
                )
            )
        except (HarnessError, ValueError):
            return []
        facts = extracted.get("facts") if isinstance(extracted, dict) else None
        if not isinstance(facts, list):
            return []
        return [
            {"fact": fact["fact"], "source_id": fact["source_id"]}
            for fact in facts[:6]
            if isinstance(fact, dict)
            and isinstance(fact.get("fact"), str)
            and fact["fact"].strip()
            and isinstance(fact.get("source_id"), str)
            and fact["source_id"] in sources
        ]

    def _rewrite_pending(self, identity, fields, sources, notes, terms, reviewed, *, compact):
        try:
            draft = json.loads(
                self._generate(
                    "pending_prose",
                    {
                        "fields": sorted(fields),
                        "sources": sources,
                        "source_notes": [] if compact else notes,
                        "allowed_reader_terms": sorted(PLAIN_TERMS),
                        "untranslated_terms": terms,
                        "reviewed_drafts": reviewed,
                    },
                    identity,
                    require_json=True,
                    correction=(
                        "\n每栏缩成一句原文明确支持的核心描述，省去次要机制和未确认的细节。"
                        "untranslated_terms 中的词全部改用中文用途或动作描述。"
                        "已有 reviewed_drafts 的栏位只缩写已核对的事实，不重新解释技术细节。"
                        if compact
                        else ""
                    ),
                )
            )
        except (HarnessError, ValueError):
            draft = None
        candidates, rejected = {}, {}
        for key in sorted(fields):
            text = draft.get(key) if isinstance(draft, dict) else None
            if not isinstance(text, str) or not text.strip():
                rejected[key] = "pending_rewrite_missing_text"
                continue
            text = " ".join(text.split())
            material = {
                "fields": {key: text},
                "reader_view": True,
                "repeated_measurements": [],
            }
            try:
                candidates.update(validate_entry_prose({key: text}, material, partial=True))
            except ValueError as error:
                rejected[key] = str(error)
        return candidates, rejected

    def ground_pending(self, card_id, fields, sources):
        """Keep supported prose and retry only fields that need a source-based rewrite."""
        identity = "pending-facts:" + card_id
        sources = _numbered_sources(
            paragraph
            for source in sources
            for paragraph in re.split(r"(?:\r?\n[ \t]*){2,}", source)
        )
        notes = self._source_notes(identity + ":source", sources)
        claims = {key: text for key, text in fields.items() if text != UNWRITTEN_READER_FIELD}
        rejected = fields.keys() - self._fact_check(identity, claims, sources, source_notes=notes)
        approved, supported_with_terms, reasons, terms = {}, {}, {}, {}
        for stage in ("repair", "simplify"):
            if not rejected:
                break
            draft, reasons = self._rewrite_pending(
                f"{identity}:{stage}",
                rejected,
                sources,
                notes,
                terms,
                supported_with_terms,
                compact=stage == "simplify",
            )
            checked = self._fact_check(f"{identity}:{stage}:recheck", draft, sources)
            terms = {
                key: words
                for key in PLAIN_FIELDS
                if key in draft and (words := unexplained_english(draft[key]))
            }
            for key, text in draft.items():
                if key not in checked:
                    continue
                if key not in terms:
                    approved[key] = text
                elif key not in supported_with_terms or source_terms_readable(
                    text, sources.values()
                ):
                    supported_with_terms[key] = text
            rejected -= approved.keys()
        for key in sorted(rejected):
            reviewed = supported_with_terms.get(key)
            retain_terms = reviewed is not None and source_terms_readable(
                reviewed, sources.values()
            )
            approved[key] = reviewed if retain_terms else _PENDING_FACT_FALLBACK[key]
            reason = reasons.get(key, "source_fact_unconfirmed")
            if reviewed is not None:
                reason = (
                    "pending_source_terms_retained" if retain_terms else "pending_prose_unreadable"
                )
            self.fallbacks.append({"stage": f"{identity}:{key}", "reason": reason})
        return approved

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

    def judge_body(self, phase, payload):
        return json.loads(self._generate(phase, payload, phase, require_json=True))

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
                # Translate the already condensed draft. The independent prose
                # review still checks every accepted field against the full input.
                "fields": {key: draft[key] for key in pending},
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
                        "prose_repair",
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
                if isinstance(text, str):
                    text = " ".join(text.split())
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
                    "prose_repair",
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
            reader_view = material.get("reader_view", False)
            title_only = material.get("title_only", False)
            expected = (
                {"title_zh"}
                if title_only
                else material["fields"].keys() | ({"title_zh"} if reader_view else set())
            )
            shape = json.dumps({key: "…" for key in sorted(expected)}, ensure_ascii=False)

            def validate_draft(text):
                draft = json.loads(text)
                if (
                    reader_view
                    and isinstance(draft, dict)
                    and draft.keys() == {"title_zh", "fields"}
                    and isinstance(draft["fields"], dict)
                    and draft["fields"].keys() == material["fields"].keys()
                ):
                    draft = {"title_zh": draft["title_zh"], **draft["fields"]}
                if not isinstance(draft, dict) or draft.keys() != expected:
                    raise ReportCheckFailed("invalid_entry_prose_fields", {})
                return draft

            draft = self._validated(
                "skills/vllm-daily-writing/SKILL",
                material if title_only else entry_writer_material(material),
                identity,
                validate_draft,
                None,
                require_json=True,
                instruction="\n只返回以下扁平 JSON 对象。" + shape + "\n"
                "每栏只依据对应栏位。保留决定行为或结果的数字，各栏不添加新数字。"
                "required_effect_numbers 和 measurement_ranges 由程序核对，原样写入每个范围字符串及单位。"
                "repeated_measurements 中的读数保留每组的斜线序列，组后写单位。"
                "合入状态由程序另加。不要输出标签、来源链接或人工核查标记。"
                + (
                    "本次仅补中文标题，fields仅为上下文，不返回、改写或审查正文。"
                    if title_only
                    else " 围绕 body_focus 提示的正文主题组织已有事实；该提示本身不是原始证据。"
                    if material.get("body_focus")
                    else ""
                ),
            )
            if draft is None:
                return None
            if reader_view:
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
            if reader_view and not material.get("needs_review"):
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

        identity = ("intro:" if intro_only else "group:") + chapter
        fallback = GroupReply(
            intro="本章组稿生成待核查，以下按原卡片保留本次已收录条目。",
            groups=[]
            if intro_only
            else [Group(title="已收录更新（分组待核查）", card_ids=card_ids)],
        )
        reply = self._validated(
            "grouping",
            {"cards": cards, "intro_only": intro_only},
            identity,
            validate,
            fallback,
            require_json=True,
        )
        if reply is not fallback and "intro" not in self._fact_check(
            identity + ":facts", {"intro": reply.intro}, _report_sources(cards)
        ):
            self.fallbacks.append(
                {"stage": identity + ":facts", "reason": "source_fact_unconfirmed"}
            )
            return reply.model_copy(
                update={"intro": "本章条目按下列主题展开，具体事实见各条正文。"}
            )
        return reply

    def summarize(self, entries):
        # A chapter is a placement decision, not evidence of deployment scope.
        entries = [
            {key: value for key, value in entry.items() if key != "chapter"} for entry in entries
        ]
        themes = None
        if len(entries) > 8:
            indexed = {f"e{i}": entry for i, entry in enumerate(entries, 1)}

            def validate_themes(text):
                plan = json.loads(text)
                groups = plan.get("themes") if isinstance(plan, dict) else None
                if (
                    not isinstance(groups, list)
                    or not 1 <= len(groups) <= 2
                    or any(
                        not isinstance(group, list)
                        or not 2 <= len(group) <= 3
                        or not all(isinstance(key, str) and key in indexed for key in group)
                        for group in groups
                    )
                ):
                    raise ValueError("invalid summary theme plan")
                ids = [key for group in groups for key in group]
                if len(ids) != len(set(ids)):
                    raise ValueError("duplicate summary theme entries")
                return [[indexed[key] for key in group] for group in groups]

            themes = self._validated(
                "summary_plan",
                {"entries": indexed},
                "daily-summary:plan",
                validate_themes,
                None,
                require_json=True,
            )
        def overview_entry(entry):
            # Leave measured rows for fact review. The writer needs the
            # qualitative boundary and the actions that connect the entries.
            effects = entry.get("effects_and_limits")
            if effects is None:
                return entry
            clauses = re.findall(r"[^。！？\n]+[。！？]?", effects)
            return {
                **entry,
                "effects_and_limits": "".join(
                    clause for clause in clauses if not _MEASUREMENT_IN_SUMMARY.search(clause)
                ),
            }

        def validate(text):
            validate_summary(text)
            from sage_vllm_daily.daily_report.reader import PLACEHOLDER

            if PLACEHOLDER.search(text):
                raise ReportCheckFailed("summary_source_fact_unconfirmed", {})
            if _MEASUREMENT_IN_SUMMARY.search(text):
                raise ReportCheckFailed("summary_measurement_in_overview", {})
            paragraphs = re.split(r"\n\s*\n", text.strip())
            max_chars = 135 if len(entries) == 1 else 350
            max_paragraphs = 1 if len(entries) == 1 else 2
            if len(text.strip()) > max_chars or len(paragraphs) > max_paragraphs:
                raise ReportCheckFailed("summary_repeats_entry_detail", {})
            return text.strip()

        fallback = "本日归纳生成待核查。本次已收录条目见各章。"

        def reviewed(text, sources, identity):
            if "summary" not in self._fact_check(
                identity + ":facts", {"summary": text}, _report_sources(sources)
            ):
                raise ReportCheckFailed("summary_source_fact_unconfirmed", {})
            return text

        paragraphs = []
        if themes:

            def validate_paragraph(text, group, identity):
                paragraph = validate(text)
                if "\n" in paragraph or len(paragraph) > 210:
                    raise ReportCheckFailed("summary_repeats_entry_detail", {})
                lead = paragraph.split("。", 1)[0]
                sources = _report_sources(group).values()
                if any(
                    phase.search(lead) and not all(phase.search(source) for source in sources)
                    for phase in _SUMMARY_PHASES
                ):
                    raise ReportCheckFailed("summary_unshared_phase", {})
                return reviewed(paragraph, group, identity)

            for index, group in enumerate(themes, 1):
                identity = f"daily-summary:theme:{index}"
                paragraph = self._validated(
                    "summary_theme",
                    {"entries": [overview_entry(entry) for entry in group]},
                    identity,
                    lambda text: validate_paragraph(text, group, identity),
                    None,
                    require_json=False,
                )
                if paragraph:
                    paragraphs.append(paragraph)
            summary = "\n\n".join(paragraphs)
            if len(paragraphs) == len(themes) and len(summary) <= 350:
                return summary

        return self._validated(
            "summary_single" if len(entries) == 1 else "summary",
            {"entries": [overview_entry(entry) for entry in entries]},
            "daily-summary",
            lambda text: reviewed(validate(text), entries, "daily-summary"),
            paragraphs[0] if paragraphs else fallback,
            require_json=False,
        )


class ReplayGenerator:
    """Explicit frozen responses for the current plain-summary contract."""

    def __init__(self, responses: dict):
        if (
            set(responses)
            - {
                "effect_selections",
                "entry_prose",
                "entry_titles",
                "pending_prose",
                "reader_view",
                "plain_chinese",
                "reader_entries",
            }
            != {"schema_version", "input_sha256", "groups", "summary"}
            or responses["schema_version"] != "daily-report-responses/0.3"
            or not isinstance(responses["groups"], dict)
            or not isinstance(responses["summary"], str)
            or not isinstance(responses.get("effect_selections", {}), dict)
            or not isinstance(responses.get("entry_prose", {}), dict)
            or not isinstance(responses.get("entry_titles", {}), dict)
            or not isinstance(responses.get("pending_prose", {}), dict)
            or not isinstance(responses.get("reader_entries", {}), dict)
            or type(responses.get("reader_view", False)) is not bool
            or type(responses.get("plain_chinese", False)) is not bool
        ):
            raise ValueError(
                "replay requires daily-report-responses/0.3 with a plain summary string"
            )
        self.responses = responses
        self.reader_view = responses.get("reader_view", False)
        self.plain_chinese = responses.get("plain_chinese", False)
        self.reader_projection = "reader_entries" in responses
        self.calls = []

    def select_effects(self, card_id, payload):
        return self.responses.get("effect_selections", {}).get(
            card_id, [unit["unit_id"] for unit in payload["units"]]
        )

    def polish_entry(self, card_id, material):
        return self.responses.get("entry_prose", {}).get(card_id)

    def polish_title(self, card_id, material):
        return self.responses.get("entry_titles", {}).get(card_id)

    def ground_pending(self, card_id, fields, sources):
        return self.responses.get("pending_prose", {}).get(card_id, {})

    def write_reader_entry(self, card_id, sources):
        from sage_vllm_daily.daily_report.reader import reader_source_hash

        receipt = self.responses["reader_entries"][card_id]
        if receipt["source_sha256"] != reader_source_hash(sources):
            raise ValueError("Reader prose replay uses different evidence")
        return receipt["fields"]

    def group(self, chapter, cards):
        self.calls.append((chapter, [c["card_id"] for c in cards]))
        return GroupReply.model_validate(self.responses["groups"][chapter], strict=True)

    def summarize(self, entries):
        return self.responses["summary"]
