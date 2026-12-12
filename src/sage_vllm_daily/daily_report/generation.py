"""Generate group JSON and a complete summary body using the existing safe transport."""

import copy
import json
import re
from html import unescape
from pathlib import Path
from typing import Protocol

from pydantic import ValidationError

from sage_vllm_daily.agents.harness import (
    Budget,
    BudgetExceeded,
    HarnessError,
    LLMClient,
    ModelRateLimited,
    _InvalidFinalJSON,
    _OutputTruncated,
)
from sage_vllm_daily.agents.tools import untrusted_source
from sage_vllm_daily.contracts.daily_report import Group, GroupReply
from sage_vllm_daily.daily_report.assembly import (
    GROUP_FALLBACK_INTRO,
    GROUP_FALLBACK_TITLE,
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
from sage_vllm_daily.daily_report.publication import READER_VALIDATOR_VERSION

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
_METHOD_WITH_RETAINED_EFFECT = (
    "\n只重写 requested 中的优化方法。approved 已有的效果与边界会由程序保留。"
    "在方法中不要再写跑分、测试结果、任何吞吐或耗时读数。"
    "写清本次哪个部件用什么数据做了什么，保留会改变新旧路径选择的条件。"
    "用一两句自然中文，省略不影响动作的函数名、配置代号和测试步骤。"
)
_ENVIRONMENT_DEFAULT_NOTE = (
    "\nruntime_defaults 指向合入差异中的开关默认值及同一路径的用法。"
    "默认打开的开关不能写成需要手动启用，默认关闭也不能写成自动开启。"
    "默认值只说明开关取值，硬件、数据格式和其他分流条件仍按使用处核对。"
    "用中文交代改变使用方式的默认行为，省去内部开关名。"
)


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


class ReportModelUnavailable(RuntimeError):
    """The model could not be reached after applying its transport retry policy."""

    def __init__(self, retry_after: int | None, *, delivery_state=None):
        self.retry_after = retry_after
        self.delivery_state = delivery_state
        super().__init__("Model rate limit interrupted report generation")


class ModelGenerator:
    reader_view = True
    plain_chinese = True
    reader_projection = True
    structured_overview = False
    bound_theme_examples = False
    reader_dispatch_evidence = False
    reader_headline_actions = False
    reader_limit_context = True

    def __init__(self, client: LLMClient):
        self.client = client
        self.fallbacks = []
        self.reader_summary_review = None
        self.source_bound_overview = False

    def _request_client(self, prompt, payload, identity, role):
        return self.client

    def _record_reader_candidate(self, card_id, reply, sources):
        """Persist the complete wire candidate before normalization or field filtering."""
        records = getattr(self, "reader_candidates", None)
        if records is None:
            self.reader_candidates = records = {}
        records.setdefault(card_id, []).append(copy.deepcopy(reply))
        if sink := getattr(self, "reader_candidate_sink", None):
            sink(records)

    def _generate(self, prompt, payload, identity, *, require_json, correction="", role="research"):
        template = (
            "summary_day_structured"
            if self.structured_overview and prompt == "summary_day"
            else prompt
        )
        system = (Path(__file__).parent / (template + ".md")).read_text(encoding="utf-8")
        client = self._request_client(prompt, payload, identity, role)
        upstream_only = prompt == "reader_upstream_resolution"
        try:
            response = client.complete(
                role,
                [
                    {"role": "system", "content": system + correction},
                    {
                        "role": "user",
                        "content": untrusted_source(
                            json.dumps(payload, ensure_ascii=False), identity
                        ),
                    },
                ],
                Budget(
                    identity,
                    max_tokens=65536 if upstream_only else 1000000,
                    max_tool_calls=0,
                    max_seconds=min(120, client.config.timeout_seconds)
                    if upstream_only
                    else client.config.timeout_seconds,
                ),
                require_json=require_json,
                **(
                    {"retry_rate_limit": False}
                    if upstream_only or prompt == "model_priority"
                    else {}
                ),
            )
        except ModelRateLimited as error:
            if self.source_bound_overview and not upstream_only:
                raise ReportModelUnavailable(
                    error.retry_after, delivery_state=error.delivery_state
                ) from error
            raise
        return response.message["content"]

    def resolve_upstream_alerts(self, card_id, native, fields, sources, *, upstream_card):
        """One bounded review of old alerts; never change a verified body receipt."""
        from sage_vllm_daily.daily_report.publication import (
            ResolutionStatus,
            UpstreamResolutionReply,
            decide_publication,
            receipt_from_native,
            upstream_alerts,
            upstream_history_hash,
        )
        from sage_vllm_daily.daily_report.reader import reader_source_hash

        alerts = upstream_alerts(upstream_card)
        if (
            native.get("status") != "verified"
            or not alerts
            or getattr(self, "client", None) is None
        ):
            return native
        body = {
            k: v
            for k, v in native.items()
            if k
            not in {"upstream_history_hash", "upstream_resolutions", "upstream_resolution_failure"}
        }
        try:
            saved = receipt_from_native(native, fields, sources, upstream_card=upstream_card)
            if (
                decide_publication(
                    card_id, saved, fields, sources, upstream_card=upstream_card
                ).status
                == "ready"
            ):
                return native
        except (KeyError, TypeError, ValueError):
            pass
        try:
            # Stale or malformed resolutions never invalidate the body or get reused.
            checked = receipt_from_native(body, fields, sources, upstream_card=upstream_card)
            decision = decide_publication(
                card_id, checked, fields, sources, upstream_card=upstream_card
            )
            if any(
                not reason.startswith("upstream_alert_unresolved:") for reason in decision.reasons
            ):
                return native
        except (KeyError, TypeError, ValueError):
            return native

        value = json.loads(checked.upstream_card_json)
        payload = {
            "source_hash": reader_source_hash(sources),
            "fields_hash": reader_source_hash(fields),
            "upstream_history_hash": upstream_history_hash(upstream_card),
            "sources": sources,
            "fields": fields,
            "claim_checks": [row.model_dump(mode="json") for row in checked.claim_checks],
            "upstream_alerts": [row.model_dump(mode="json") for row in alerts],
            "upstream_review_history": value.get("review_history", []),
        }
        try:
            reply = UpstreamResolutionReply.model_validate_json(
                self._generate(
                    "reader_upstream_resolution",
                    payload,
                    f"reader-upstream:{card_id}",
                    require_json=True,
                    role="review",
                )
            )
            if any(
                getattr(reply, key) != payload[key]
                for key in ("source_hash", "fields_hash", "upstream_history_hash")
            ):
                raise ValueError("binding")
            if len(reply.upstream_resolutions) != len(alerts) or {
                row.alert_id for row in reply.upstream_resolutions
            } != {row.alert_id for row in alerts}:
                raise ValueError("binding")
            candidate = {
                **copy.deepcopy(body),
                "upstream_history_hash": reply.upstream_history_hash,
                "upstream_resolutions": [
                    r.model_dump(mode="json") for r in reply.upstream_resolutions
                ],
            }
            validated = receipt_from_native(candidate, fields, sources, upstream_card=upstream_card)
            decision = decide_publication(
                card_id, validated, fields, sources, upstream_card=upstream_card
            )
            # Honest unresolved verdicts are retained. A purported resolution must
            # actually pass the existing native validator for that exact alert.
            unresolved = set(decision.unresolved_alert_ids)
            if any(
                row.status == ResolutionStatus.RESOLVED and row.alert_id in unresolved
                for row in reply.upstream_resolutions
            ) or any(
                not reason.startswith("upstream_alert_unresolved:") for reason in decision.reasons
            ):
                raise ValueError("binding")
            return candidate
        except (HarnessError, ValueError, TypeError, KeyError):
            # Body status and all old alerts remain unchanged and publication still blocks.
            return {
                **copy.deepcopy(body),
                "upstream_resolution_failure": "reader_upstream_resolution_failed",
            }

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
                elif reason == "summary_implementation_detail":
                    correction = (
                        "\n上一稿写了具体开关、门槛或成组的内部名称。改为解释在什么情况下改变做法，"
                        "省下什么工作，保留影响判断的适用范围。精确门槛和算法代号留给正文。"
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
                    if prompt == "summary_day" and payload.get("approved_paragraphs"):
                        correction += (
                            " approved_paragraphs 中是程序会保留在原位置的已核对段落。"
                            "按输出格式保留这些位置，只改其他段落。用同一批正文补回独立工程方向，避免重复已用例子。"
                        )
                    if prompt == "summary_day" and payload.get("lead_only"):
                        correction = (
                            "\n本轮只修需要改的主题句。verified_examples 中的例子已核对，程序会原样保留。"
                            "只用该段已核对例子的来源归纳它们关注的工程问题。"
                            "做法关注不同问题时并列具体任务，分别说明各自减少的是工作量、等待还是资源占用。"
                            "不要重复例子的实现细节。只返回 first、second 两个键，"
                            "lead_only 指定的段落只给 lead，其他段返回 null。"
                        )
                        if self.structured_overview or self.bound_theme_examples:
                            correction = (
                                "\n只修 lead_only 指定的主题，程序保留已核对的例子。"
                                "只有共同问题时给 lead，例子分属不同任务时给 lead_parts 并逐项填出处。"
                                "只返回 first 和 second，待修段给 lead 和 lead_parts，其余段返回 null。"
                            )
                elif reason == "summary_missing_theme":
                    correction = "\n要保留两个不同主题，各用一个短自然段，中间空一行。"
        self.fallbacks.append({"stage": identity, "reason": reason})
        return fallback

    def _fact_check(
        self,
        identity,
        claims,
        sources,
        *,
        source_notes=(),
        findings=None,
        prompt="fact_review",
        receipts=None,
        checked_methods=None,
        checked_overview_fields=None,
    ):
        if not claims:
            return set()
        if (
            prompt == "summary_bound_review"
            and source_notes
            and (checked_methods or checked_overview_fields)
        ):
            from sage_vllm_daily.daily_report.method_scope import (
                method_scope_conflict,
                parallel_scope_conflict,
            )
            from sage_vllm_daily.daily_report.overview_scope import overview_scope_issues

            blocked = {}
            for key, text in claims.items():
                allowed = source_notes.get(key, ())
                if (
                    allowed
                    and checked_overview_fields
                    and all(ref in checked_overview_fields for ref in allowed)
                ):
                    issues = overview_scope_issues(
                        text, (checked_overview_fields[ref] for ref in allowed)
                    )
                    if issues:
                        blocked[key] = " ".join(issues)
                        continue
                if (
                    not checked_methods
                    or not key.startswith("example_")
                    or len(allowed) != 1
                    or allowed[0] not in checked_methods
                ):
                    continue
                method = checked_methods[allowed[0]]
                issue = method_scope_conflict(text, method["text"]) or parallel_scope_conflict(
                    text, method["excerpts"]
                )
                if issue:
                    blocked[key] = issue
            if blocked:
                if findings is not None:
                    findings.update(blocked)
                claims = {key: text for key, text in claims.items() if key not in blocked}
                source_notes = {key: refs for key, refs in source_notes.items() if key in claims}
                sources = {
                    ref: text
                    for ref, text in sources.items()
                    if any(ref in refs for refs in source_notes.values())
                }
                if not claims:
                    return set()
        payload = {"claims": claims, "sources": sources, "source_notes": source_notes}
        correction = ""
        if prompt == "summary_bound_review":
            from sage_vllm_daily.daily_report.overview import (
                EXAMPLE_BOUND_THEME_REVIEW,
                IMPLEMENTATION_PATH_REVIEW,
                overview_boundary_cues,
            )

            correction = (
                "\n主题句并列具体工程任务时，分别核对每项及其对应来源。"
                "若主题说各条都解决同一问题或具有同一收益，才逐项核对共同断言。"
                "例子仍只核对自己的唯一来源。"
            )
            if source_notes and (cues := overview_boundary_cues(sources, source_notes)):
                payload["boundary_cues"] = cues
                kinds = {cue["kind"] for allowed in cues.values() for cue in allowed}
                if kinds - {"implementation_path"}:
                    correction += (
                        "\nboundary_cues 逐字引用本句已允许的正文。先核对对应条件，再按正文判断。"
                        "原文说旧故障未复现时，避免启动失败等确定性说法应改成降低风险；"
                        "仅写有证据的机制可以通过。明确是可选开关或需显式启用的行为，"
                        "简写仍要交代选用路径，可以省去开关名。条件只跟随它所限制的改动。"
                    )
                if "implementation_path" in kinds:
                    correction += IMPLEMENTATION_PATH_REVIEW
            if (self.structured_overview or self.bound_theme_examples) and any(
                key.startswith("theme_") and "_part_" in key for key in claims
            ):
                correction += (
                    EXAMPLE_BOUND_THEME_REVIEW
                    if self.bound_theme_examples
                    else (
                        "\n拆开的主题句各只有一个来源。即使其他条目也谈到相似问题，"
                        "只看 source_notes 中本句的编号能否独立支持动作及因果关系。"
                    )
                )
        try:
            verdict = json.loads(
                self._generate(
                    prompt,
                    payload,
                    identity,
                    require_json=True,
                    role="review",
                    correction=correction,
                )
            )
        except (HarnessError, ValueError):
            return set()
        if not isinstance(verdict, dict):
            return set()
        if prompt == "summary_bound_review" and verdict.keys() == {"claims"}:
            wrapped = verdict["claims"]
            if isinstance(wrapped, dict) and wrapped.keys() == claims.keys():
                verdict = wrapped
        if findings is not None:
            for key, row in verdict.items():
                if key in claims and isinstance(row, dict):
                    note = row.get("correction") or row.get("source_fact")
                    if isinstance(note, str) and note.strip():
                        findings[key] = note[:250]
        passed = {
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
        if receipts is not None:
            receipts.update({key: verdict[key]["source_ids"] for key in passed})
        return passed

    def draft_reader_entry(self, card_id, source_texts, *, existing=None, evidence=None):
        """Draft locally valid prose for the separate source-bound whole-entry review."""
        from sage_vllm_daily.daily_report.environment_scope import environment_default_witnesses
        from sage_vllm_daily.daily_report.reader import (
            FIELDS,
            compact_reader_sources,
            measurement_passages,
            paragraph,
            reader_dispatch_hunks,
            reader_field_issue,
            repeated_method,
        )
        from sage_vllm_daily.daily_report.reader_delivery import validate_reader_evidence

        if evidence is not None:
            evidence = validate_reader_evidence(evidence, source_texts)
        original = _numbered_sources(source_texts.values())
        sources = compact_reader_sources(original)
        dispatch = (
            {
                key: [hunk.splitlines()[0] for hunk in hunks]
                for key, hunks in reader_dispatch_hunks(sources).items()
            }
            if self.reader_dispatch_evidence
            else {}
        )
        accepted = {
            key: text
            for key, text in (existing or {}).items()
            if key in FIELDS and not reader_field_issue(key, text, original.values())
        }
        runtime_defaults = environment_default_witnesses(source_texts)
        if not sources:
            return accepted
        feedback = {}
        previous = None
        for attempt in range(2):
            if repeated_method(accepted):
                accepted.pop("optimization", None)
                feedback["optimization"] = "写本次改变的具体动作，避免重复标题和旧行为。"
            requested = [key for key in FIELDS if key not in accepted]
            if not requested:
                return accepted
            prompt = "reader_entry"
            hints = measurement_passages(sources)[:4] if "effects_and_limits" in requested else []
            payload = {
                "requested": requested,
                "sources": sources,
                "approved": accepted,
                "review_feedback": feedback,
                **({"result_excerpts": hints} if hints else {}),
            }
            if isinstance(previous, dict):
                prompt = "reader_edit"
                payload = {
                    "requested": requested,
                    "approved": accepted,
                    "material": {
                        key: {
                            "issue": feedback.get(key, "补齐该栏的具体事实。"),
                            "draft": previous.get(key),
                            "source_context": sources,
                        }
                        for key in requested
                    },
                }
            if evidence is not None:
                payload["bound_result"] = next(
                    fact for fact in evidence["key_facts"] if fact["kind"] == "result"
                )
                payload["bound_boundary"] = next(
                    (fact for fact in evidence["key_facts"] if fact["kind"] == "boundary"), None
                )
            correction = ""
            if dispatch and "optimization" in requested:
                payload["runtime_dispatch"] = dispatch
                correction = (
                    "\n按 runtime_dispatch 标出的代码找到改动的分流和实际判断。"
                    "方法把必须同时成立的条件与新动作放在同一句。保留会改变分流的硬件、开关、数据格式和阈值。"
                    "用中文解释，省去内部变量及单纯的测试设置；其余情况确实回退时，交代走哪条路径。"
                )
            if evidence is not None:
                correction += (
                    "\nbound_result和bound_boundary是本次共用的、已绑定原文的结果与边界计划。"
                    "先据此确定三段的同一主题，标题、问题和方法须解释这组结果对应的系统或路径。"
                    "不能把全系统收益归因于一个未被单独测量的子策略，也不能换成另一组实验。"
                    "涉及整模型对照时，标题和方法先交代整套方法；关键局部动作可以作为其中一步。"
                    "问题段只写作者提出的原有瓶颈。结果中用 may、likely 等提出的解释仍是推测，不提前写成已得到因果验证。"
                    "若原文明示方法有几个阶段，交代每一阶段作用和顺序。放置策略改变通信路径时，别写成改了模型的路由选择。"
                    "写并行配置时，分别核对专家并行度、张量并行度和总设备数所对应的条件。"
                    "必要的论文表头指标与参评模型可以保留原名，首次出现时用中文说明指标含义。"
                    "结果段限180字，只写 bound_result 的一个主指标及适用范围。"
                    "端到端主实验与分项延迟、质量实验与下游评测，不要在这一段并列。"
                    "单机、跨机的硬件或并行设置有区别时，把设备、对照和对应读数写在同一句。"
                    "这些事实仍须根据citations中的原文核对，不代表本次草稿已通过独立审查。"
                    "正文只写自然中文；s/p等取证编号与审查意见不能写进正文。"
                    "dummy model用替代模型表述，保留原文明确给出的模型架构和实验条件。"
                )
            if requested == ["optimization"] and "effects_and_limits" in accepted:
                correction += _METHOD_WITH_RETAINED_EFFECT
            if runtime_defaults and {"optimization", "effects_and_limits"}.intersection(requested):
                payload["runtime_defaults"] = {
                    name: proof["enabled"] for name, proof in runtime_defaults.items()
                }
                correction += _ENVIRONMENT_DEFAULT_NOTE
            try:
                reply = json.loads(
                    self._generate(
                        prompt,
                        payload,
                        f"reader-draft:{card_id}:{attempt}",
                        require_json=True,
                        correction=correction,
                    )
                )
            except (HarnessError, ValueError):
                continue
            previous = reply
            self._record_reader_candidate(card_id, reply, source_texts)
            for key in requested:
                value = reply.get(key) if isinstance(reply, dict) else None
                for candidate in value[:2] if isinstance(value, list) else [value]:
                    text = (
                        paragraph(candidate, original.values())
                        if isinstance(candidate, str)
                        else candidate
                    )
                    if key == "title_zh" and isinstance(text, str):
                        text = text.removeprefix("标题：").strip().rstrip("。")
                    issue = reader_field_issue(key, text, original.values())
                    if issue:
                        feedback[key] = issue
                    else:
                        accepted[key] = text
                        break
        if repeated_method(accepted):
            accepted.pop("optimization", None)
            feedback["optimization"] = "写本次改变的具体动作，避免重复标题和旧行为。"
        unresolved = {
            key: feedback.get(key, "正文栏位缺失。") for key in FIELDS if key not in accepted
        }
        if unresolved:
            self.fallbacks.append({"stage": "reader-entry:" + card_id, "unresolved": unresolved})
        return accepted

    def confirm_reader_section(self, card_id, title, sources, *, candidate=None):
        from sage_vllm_daily.agents.section import SectionClassifier
        from sage_vllm_daily.daily_report.placement_scope import pipeline_intermediate_placement
        from sage_vllm_daily.daily_report.reader import reader_source_hash

        if placement := pipeline_intermediate_placement(sources):
            return placement
        config = self.client.config
        classifier = SectionClassifier(
            config,
            connection=self.client,
            trace=self.client.trace,
            budget=Budget(
                "reader-placement:" + card_id,
                max_tokens=24000,
                max_tool_calls=0,
                max_seconds=config.timeout_seconds,
            ),
        )
        try:
            confirmed = classifier.confirm_archived(title, sources, candidate=candidate)
        except ModelRateLimited:
            return None
        except (ValueError, HarnessError):
            return None
        return {"source_sha256": reader_source_hash(sources), **confirmed} if confirmed else None

    def write_reader_entry(self, card_id, source_texts, *, existing=None):
        from sage_vllm_daily.daily_report.benchmarks import protected_benchmark
        from sage_vllm_daily.daily_report.reader import (
            FIELDS,
            anchored_reader_quotes,
            compact_reader_sources,
            measurement_passages,
            paragraph,
            prefer_measured_effect,
            reader_field_issue,
            repeated_method,
        )

        original = _numbered_sources(source_texts.values())
        sources = compact_reader_sources(original)
        accepted = dict(existing or {})
        if benchmark := protected_benchmark(original):
            accepted["effects_and_limits"] = benchmark.render()
        if repeated_method(accepted):
            accepted.pop("optimization", None)
        feedback = {}
        if not sources:
            return accepted

        def ask(prompt, payload, suffix):
            try:
                return json.loads(
                    self._generate(
                        prompt,
                        payload,
                        f"reader-entry:{card_id}:{suffix}",
                        require_json=True,
                    )
                )
            except (HarnessError, ValueError):
                return None

        def assess(requested, reply, suffix):
            self._record_reader_candidate(card_id, reply, source_texts)
            candidates, issues, owners = {}, {}, {}
            for key in requested:
                raw = reply.get(key) if isinstance(reply, dict) else None
                variants = raw[:2] if isinstance(raw, list) else [raw]
                for index, value in enumerate(variants):
                    text = paragraph(value, original.values()) if isinstance(value, str) else value
                    if key == "title_zh" and isinstance(text, str):
                        text = text.removeprefix("标题：").strip().rstrip("。")
                    issue = reader_field_issue(key, text, original.values())
                    if issue:
                        issues[key] = issue
                    else:
                        label = key if not index else f"{key}:alternate"
                        candidates[label] = text
                        owners[label] = key
            preferred = {key: candidates[key] for key in requested if key in candidates}
            if repeated_method(accepted | preferred):
                key = "optimization" if "optimization" in preferred else "problem"
                if key in candidates:
                    del candidates[key]
                    issues[key] = "问题说清旧行为，方法只写这次新增或替换的具体动作。"
            findings = {}
            passed = set()
            for prompt in ("reader_review", "reader_effect_review"):
                claims = {
                    label: text
                    for label, text in candidates.items()
                    if (owners[label] == "effects_and_limits") == (prompt == "reader_effect_review")
                }
                if not claims:
                    continue
                identity = f"reader-review:{card_id}:{suffix}:{prompt}"
                # Keep the result attached to the mechanism this entry explains.
                # These are reading cues. The reviewer still verifies against original evidence.
                context = {
                    key: accepted[key] for key in ("problem", "optimization") if key in accepted
                }
                if prompt == "reader_effect_review":
                    for label in candidates:
                        key = owners[label]
                        if (
                            label in passed
                            and key in {"problem", "optimization"}
                            and key not in context
                        ):
                            context[key] = candidates[label]
                source_notes = [context] if prompt == "reader_effect_review" and context else []
                passed.update(
                    self._fact_check(
                        identity,
                        claims,
                        original,
                        source_notes=source_notes,
                        findings=findings,
                        prompt=prompt,
                    )
                )
                unanswered = {key: text for key, text in claims.items() if key not in findings}
                if unanswered:
                    passed.update(
                        self._fact_check(
                            identity + ":retry",
                            unanswered,
                            original,
                            source_notes=source_notes,
                            findings=findings,
                            prompt=prompt,
                        )
                    )
            for label, text in candidates.items():
                key = owners[label]
                if label in passed and key not in accepted:
                    if not repeated_method(accepted | {key: text}):
                        accepted[key] = text
                        continue
                    issues[key] = "不要重复标题或旧问题，写清改动动作。"
                elif label in findings:
                    issues[key] = findings[label]
            return {
                key: issues.get(key, "把这一栏改为来源直接支持的具体行为。")
                for key in requested
                if key not in accepted
            }

        effect_key = "effects_and_limits"

        def prefer_result():
            effect = accepted.get(effect_key)
            if effect is None or not prefer_measured_effect(sources, effect):
                return
            del accepted[effect_key]
            result = ask(
                "reader_result",
                {
                    "sources": sources,
                    "measurements": measurement_passages(sources),
                    "mechanism": accepted.get("optimization"),
                    "correction": "原文有实测对照。选择一组最能说明改动的测量，写清对照值、测试范围和必要反例。",
                },
                "prefer-measured",
            )
            alternatives = result.get(effect_key) if isinstance(result, dict) else None
            if not isinstance(alternatives, list):
                alternatives = [alternatives]
            result = {
                effect_key: [
                    text
                    for text in alternatives
                    if isinstance(text, str) and not prefer_measured_effect(sources, text)
                ]
            }
            if assess([effect_key], result, "prefer-measured"):
                accepted[effect_key] = effect

        requested = [key for key in FIELDS if key not in accepted]
        if not requested:
            return accepted
        hints = measurement_passages(sources)[:4] if effect_key in requested else []
        draft = ask(
            "reader_entry",
            {
                "requested": requested,
                "sources": sources,
                "approved": accepted,
                **({"result_excerpts": hints} if hints else {}),
            },
            "draft",
        )
        feedback = assess(requested, draft, "draft")
        if not feedback:
            if effect_key in requested:
                prefer_result()
            return accepted

        quotes = anchored_reader_quotes(
            ask(
                "reader_evidence",
                {"requested": list(feedback), "sources": original, "review_feedback": feedback},
                "evidence",
            ),
            feedback,
            original,
        )
        revision = {}
        for key, issue in feedback.items():
            text = draft.get(key) if isinstance(draft, dict) else None
            material = {
                "issue": issue,
                "draft": text[:420] if isinstance(text, str) else "",
                "excerpts": quotes.get(key, []),
            }
            if not (material["draft"] or material["excerpts"]):
                material["source_context"] = [value[:1600] for value in list(sources.values())[:2]]
            revision[key] = material
        retry = ask(
            "reader_edit",
            {"requested": list(feedback), "material": revision, "approved": accepted},
            "rewrite",
        )
        feedback = assess(feedback, retry, "rewrite")

        short = {}
        for key, issue in feedback.items():
            try:
                short[key] = self._generate(
                    "reader_single",
                    {
                        "requested": key,
                        "approved": accepted,
                        "review_feedback": issue,
                        **({"excerpts": quotes[key]} if key in quotes else {"sources": sources}),
                    },
                    f"reader-single:{card_id}:{key}",
                    require_json=False,
                )
            except (HarnessError, ValueError):
                continue
        if feedback:
            feedback = assess(feedback, short, "single")
        if feedback:
            rescue = ask(
                "reader_rescue",
                {
                    "requested": list(feedback),
                    "approved": accepted,
                    "material": {
                        key: {"issue": issue, "excerpts": quotes.get(key, [])}
                        for key, issue in feedback.items()
                    },
                    "sources": {key: value[:2000] for key, value in list(sources.items())[:3]},
                },
                "behavior",
            )
            feedback = assess(feedback, rescue, "behavior")
        if effect_key in feedback:
            correction = feedback.pop(effect_key)
            result = ask(
                "reader_result",
                {
                    "sources": sources,
                    "excerpts": quotes.get(effect_key, []),
                    "measurements": measurement_passages(sources),
                    "correction": correction,
                    "mechanism": accepted.get("optimization"),
                },
                "result",
            )
            feedback.update(assess([effect_key], result, "result"))
        if feedback:
            last = ask(
                "reader_resolve",
                {
                    "requested": list(feedback),
                    "material": {
                        key: {"review_feedback": issue, "excerpts": quotes.get(key, [])}
                        for key, issue in feedback.items()
                    },
                    "source_lead": next(iter(sources.values()))[:1500],
                },
                "resolve",
            )
            feedback = assess(feedback, last, "resolve")
        if effect_key in requested and effect_key not in feedback:
            prefer_result()
        if feedback:
            self.fallbacks.append({"stage": "reader-entry:" + card_id, "unresolved": feedback})
        return accepted

    def audit_paper_relations(self, card_id, fields, sources):
        from sage_vllm_daily.daily_report.reader_delivery import review_passages
        from sage_vllm_daily.daily_report.relation_audit import (
            RelationAuditError,
            bind_relation_audit,
        )

        passages, catalog = review_passages(sources)
        method = fields["optimization"]
        iteration_hint = ""
        if re.search(r"当前|本轮|本块|\bcurrent\b", method, re.I) and re.search(
            r"下一|下轮|下块|\bnext\b", method, re.I
        ):
            iteration_hint = (
                "\n稿件明确提到当前和下一项。若原文描述相邻迭代，先按原文列出每个动作属于 j 还是 j+1，"
                "再独立列出稿件中的对应项。允许交换描述顺序，每个动作所属的迭代必须相同。"
            )
        raw = self._generate(
            "reader_relations",
            {"fields": fields, "sources": passages},
            "paper-relations:" + card_id,
            require_json=True,
            role="review",
            correction=(
                iteration_hint
                + "\n把标题、问题、方法和结果连起来看。先用原文确认实验比较的是整模型、整系统还是单个动作。"
                "如果稿件标题和方法只描述子步骤、结果却是整套方案之间的比较，判定归因不成立，"
                "即使数字抄对。声称随规模一直改善时核对原表的每一档。"
            ),
        )
        try:
            receipt = bind_relation_audit(json.loads(raw), fields, sources, catalog)
            from sage_vllm_daily.daily_report.paper_relations import paper_relation_findings

            for dimension, note in paper_relation_findings(fields, sources).items():
                refs = [
                    ref
                    for ref in catalog.values()
                    if dimension in paper_relation_findings(fields, {"passage": ref["quote"]})
                ]
                if refs:
                    receipt.setdefault("rule_overrides", {})[dimension] = {
                        "model_verdict": receipt["checks"][dimension]["verdict"],
                        "reason": note,
                    }
                    receipt["checks"][dimension].update(
                        verdict="contradicted",
                        reason=note,
                        citations=refs[:8],
                        source_quote=refs[0]["quote"],
                    )
                    receipt["status"] = "needs_revision"
            return receipt
        except RelationAuditError as error:
            from sage_vllm_daily.daily_report.binding_diagnostics import record_binding_failure

            record_binding_failure(
                self,
                stage="paper_relations",
                card_id=card_id,
                error_code=str(error),
                raw=raw,
                reply=json.loads(raw),
                fields=fields,
                sources=sources,
                catalog=catalog,
            )
            raise
        except ValueError:
            raise RelationAuditError("paper_relation_invalid_response") from None

    def plan_reader_evidence(self, card_id, source_texts):
        from sage_vllm_daily.daily_report.reader_delivery import (
            ReaderReviewProtocol,
            bind_reader_citation_repair,
            bind_reader_evidence,
            reader_evidence_number_gaps,
            review_passages,
        )

        passages, catalog = review_passages(source_texts)
        payload = {"sources": passages}
        guidance = (
            "\n优先选论文主实验的代表结果与关键边界。辅助消融或模拟器准确度验证不能替代主结果。"
            "区分算子微基准、完整模型和服务实验，不能因一个子策略存在就把全系统结果归给它。"
            "每个数值及模型、硬件、输入形状等条件都必须在所引段落中出现，必要时补上对应设置段的引用。"
            "result 只保留一个主指标。单机和多机为不同配置时，分别记录设备和读数。"
            "不要在同一个事实中同时保留端到端与分项尾时延、音质与下游指标等不同测量。"
            "涉及消融时逐行核对保留和去除的对象；一行只写去掉一个步骤，不能补成同时去掉其他步骤。"
        )
        for attempt in range(2):
            repair_citations = bool(attempt and payload.get("number_gaps"))
            raw = self._generate(
                "reader_citation_repair" if repair_citations else "reader_evidence_plan",
                payload,
                "reader-evidence-plan:" + card_id + (":retry" if attempt else ""),
                require_json=True,
                role="review",
                correction=guidance,
            )
            reply = raw
            try:
                reply = json.loads(raw)
                if repair_citations:
                    return bind_reader_citation_repair(
                        reply, payload["previous_plan"], source_texts, catalog=catalog
                    )
                return bind_reader_evidence(reply, source_texts, catalog=catalog)
            except (json.JSONDecodeError, ReaderReviewProtocol) as error:
                code = (
                    "reader_evidence_invalid_json"
                    if isinstance(error, json.JSONDecodeError)
                    else str(error)
                )
                if self.client is not None:
                    self.client.trace.record(
                        kind="reader_evidence_plan",
                        card_id=card_id,
                        attempt=attempt + 1,
                        status="binding_failed",
                        error_code=code,
                    )
                from sage_vllm_daily.daily_report.binding_diagnostics import record_binding_failure

                record_binding_failure(
                    self,
                    stage="reader_evidence_plan",
                    card_id=card_id,
                    error_code=code,
                    raw=raw,
                    reply=reply,
                    candidate=getattr(
                        error, "_reader_evidence_candidate", None if repair_citations else reply
                    ),
                    input_plan=payload["previous_plan"] if repair_citations else None,
                    sources=source_texts,
                    catalog=catalog,
                    attempt=attempt + 1,
                )
                if attempt:
                    raise
                payload = {"sources": passages, "previous_plan": reply, "validation_error": code}
                if code == "reader_evidence_unanchored_number":
                    payload["number_gaps"] = reader_evidence_number_gaps(
                        reply, source_texts, catalog=catalog
                    )
                    candidate_ids = list(
                        dict.fromkeys(
                            ref
                            for gap in payload["number_gaps"]
                            for ref in gap.get("candidate_citations", ())
                        )
                    )
                    payload["citation_repair_candidates"] = {
                        ref: catalog[ref] for ref in candidate_ids
                    }
                guidance += (
                    "\nprevious_plan未通过程序的原文绑定，validation_error给出具体错误代码。"
                    "核对每项事实与全部引用，不猜数字、不删除核验。"
                )
                guidance += (
                    "number_gaps列出所属事实、当前引用和未找到的数值；本次仅返回repairs引用补丁，"
                    "不得修改fact、scope或未报错项。找不到支持原文时返回空citations，停止并交由人工处理。"
                    if payload.get("number_gaps")
                    else "从同一原文重新提取并完整返回计划。"
                )
                diagnostic = {
                    "validation_error": code
                    if re.fullmatch(r"reader_[a-z0-9_]+", code)
                    else "reader_evidence_binding_failed",
                    **({"number_gaps": payload["number_gaps"]} if "number_gaps" in payload else {}),
                }
                guidance += (
                    "\n以下JSON是程序生成的可信绑定诊断，区别于不可信原文。"
                    "candidate_citations只是按缺失数值检索得到的候选段落编号，必须回原文核对条件与单位，"
                    "由你重新选择引用；程序没有替你加引用或更改事实。\n"
                    + json.dumps(diagnostic, ensure_ascii=False)
                )

    def resume_reader_review(self, card_id, fields, sources, checkpoint):
        from sage_vllm_daily.daily_report.reader import reader_source_hash
        from sage_vllm_daily.daily_report.reader_delivery import (
            checkpoint_reader_evidence,
            rejected_reader_claims,
        )

        evidence, replan = checkpoint_reader_evidence(checkpoint, sources)
        if replan:
            try:
                evidence = self.plan_reader_evidence(card_id, sources)
            except (HarnessError, ValueError):
                evidence = None
        previous = checkpoint.get("receipt") if isinstance(checkpoint, dict) else None
        local_issues = previous.get("local_repair_issues") if isinstance(previous, dict) else None
        shorten_repair = (
            isinstance(local_issues, dict)
            and previous.get("source_sha256") == reader_source_hash(sources)
            and bool(re.match(r"当前有 \d+ 字，", str(local_issues.get("effects_and_limits", ""))))
        )
        return self.audit_reader_entry(
            card_id,
            fields,
            sources,
            evidence=evidence,
            shorten_repair=shorten_repair,
            prior_claims=rejected_reader_claims(checkpoint, sources),
        )

    def audit_reader_entry(
        self,
        card_id,
        fields,
        source_texts,
        *,
        required_facts=(),
        evidence=None,
        show_comparisons=False,
        retained_fact_quotes=(),
        shorten_repair=False,
        prior_claims=(),
        method_reference=None,
    ):
        from sage_vllm_daily.daily_report.benchmark_scope import (
            configured_concurrency_conflict,
            unbound_table_scope,
        )
        from sage_vllm_daily.daily_report.comparison_metrics import comparison_metric_scope
        from sage_vllm_daily.daily_report.environment_scope import environment_default_witnesses
        from sage_vllm_daily.daily_report.measurement_hints import earlier_comparison_tables
        from sage_vllm_daily.daily_report.merged_method import (
            merged_method_references,
            retired_method_references,
        )
        from sage_vllm_daily.daily_report.reader import (
            FIELDS,
            LIMITS,
            method_without_repeated_readings,
            missing_execution_destination,
            paragraph,
            reader_dispatch_hunks,
            reader_field,
            reader_field_issue,
            reader_source_hash,
            repeated_effect,
            repeated_method,
        )
        from sage_vllm_daily.daily_report.reader_delivery import (
            ReaderReview,
            ReaderReviewProtocol,
            bind_reader_review,
            checkpoint_reader_evidence,
            correct_runtime_scope,
            describes_alternate_build_experiment,
            describes_limited_runtime,
            describes_separate_evaluation,
            display_passages,
            earlier_table_scope,
            headline_action_clauses,
            headline_method_passages,
            mixed_comparison_rows,
            qualify_alternate_build,
            reader_key_facts,
            remove_optional_profile_comparison,
            remove_unattributed_experiments,
            review_passages,
            unreported_comparison_context,
            validate_reader_evidence,
        )
        from sage_vllm_daily.daily_report.runtime_settings import runtime_setting
        from sage_vllm_daily.daily_report.serving_log import serving_throughput_conflict
        from sage_vllm_daily.daily_report.startup_outcomes import measured_startup_recovery
        from sage_vllm_daily.editorial.measurement_provenance import OTHER_REVISION

        if evidence is not None:
            if required_facts or evidence["source_sha256"] != reader_source_hash(source_texts):
                raise ValueError("Reader evidence plan does not match this review")
            evidence = validate_reader_evidence(evidence, source_texts)
            required_facts = reader_key_facts(evidence)
        phase = "reader-brief-review" if required_facts and evidence is None else "reader-delivery"
        identity = f"{phase}:{card_id}"
        sources = _numbered_sources(source_texts.values())
        passages, catalog = review_passages(source_texts)
        runtime_defaults = {
            name: {
                "enabled": proof["enabled"],
                "source_refs": [
                    ref
                    for ref, location in catalog.items()
                    if location["source_id"] == proof["source_id"]
                ],
            }
            for name, proof in environment_default_witnesses(source_texts).items()
        }
        original_method_refs = (
            [ref for ref, locator in catalog.items() if locator in method_reference["citations"]]
            if method_reference
            else []
        )
        merged_code, merged_correction = merged_method_references(source_texts, catalog)
        retired_method = retired_method_references(catalog, merged_correction)
        if merged_code and merged_correction:
            # Keep passage IDs stable while putting the current implementation before the early description.
            passages = dict(
                sorted(
                    passages.items(),
                    key=lambda item: (
                        not any(ref in item[1] for ref in merged_correction),
                        not any(ref in item[1] for ref in merged_code),
                    ),
                )
            )
        dispatch = reader_dispatch_hunks(source_texts) if self.reader_dispatch_evidence else {}
        dispatch_refs = [
            ref
            for ref, locator in catalog.items()
            if any(
                locator["quote"] in hunk or hunk.splitlines()[0] in locator["quote"]
                for hunk in dispatch.get(locator["source_id"], ())
            )
        ]
        linked_notes = {note_ref for note_ref, _, _ in earlier_comparison_tables(catalog)}
        earlier_measurements = {
            ref: locator
            for ref, locator in catalog.items()
            if ref in linked_notes
            or OTHER_REVISION.search(locator["quote"])
            or describes_alternate_build_experiment(locator["quote"])
        }
        separate_evaluations = {
            ref: locator
            for ref, locator in catalog.items()
            if describes_separate_evaluation(locator["quote"])
        }
        scoped_runtime = [
            ref for ref, locator in catalog.items() if describes_limited_runtime(locator["quote"])
        ]
        startup = measured_startup_recovery(catalog)
        evaluation_note = (
            "按原文区分性能和准确率各自的测试。即使读数放在同一张表，也按各自的样本和条件归因。"
            "准确率变化会影响结论时，单独说明变化及其测试口径。"
        )
        comparisons = mixed_comparison_rows(catalog) if show_comparisons else []
        fields = {key: fields.get(key) for key in FIELDS}
        prior_claim_prompt = {
            f"r{i}": {
                "draft": finding["draft"],
                "quote": finding["quote"],
                "note": finding["note"],
                "source_refs": [
                    ref
                    for ref, location in catalog.items()
                    if any(
                        citation["source_id"] == location["source_id"]
                        and location["start"] < citation["end"]
                        and citation["start"] < location["end"]
                        for citation in finding["citations"]
                    )
                ],
            }
            for i, finding in enumerate(prior_claims, 1)
        }

        def unverified(draft, reason):
            return {
                "status": "unverified",
                "validator_version": READER_VALIDATOR_VERSION,
                "source_sha256": reader_source_hash(source_texts),
                "fields_sha256": reader_source_hash(draft),
                "reason": reason,
                **({"rejected_claims": list(prior_claims)} if prior_claims else {}),
            }

        if not sources or not all(
            reader_field(key, text, sources.values()) for key, text in fields.items()
        ):
            return fields, unverified(fields, "reader_fields_or_sources_missing")

        def review(draft, stage, correction=""):
            try:
                payload = {
                    "fields": draft,
                    "sources": passages,
                    "display_passages": display_passages(draft)[0],
                }
                if runtime_defaults:
                    payload["runtime_defaults"] = runtime_defaults
                    correction += _ENVIRONMENT_DEFAULT_NOTE + " 不符时退回相应栏位并引用这些段落。"
                if original_method_refs and draft["optimization"] != method_reference["text"]:
                    payload["checked_method"] = {
                        "text": method_reference["text"],
                        "source_refs": original_method_refs,
                    }
                    correction += (
                        "\nchecked_method 是同一原文下已核对的完整方法。先看原文，再逐项比较改写的动作、对象和条件。"
                        "省略内部步骤或用自然中文改述可以通过。不能把逐项条件换成全批条件、"
                        "把只改变读取写成也改变写入，或删去一个有独立影响的运行分支。"
                        "适用条件在其他栏清楚对应同一动作时算保留。发生上述变化时退回 optimization，"
                        "指出具体差异并引用原文。"
                    )
                headline_clauses = (
                    headline_action_clauses(draft["title_zh"])
                    if self.reader_headline_actions
                    else {}
                )
                if headline_clauses:
                    payload["headline_actions"] = headline_clauses
                    payload["method_passages"] = headline_method_passages(draft["optimization"])
                    correction += (
                        "\n对 headline_actions 的每一段，先核对原文，再找优化方法中实际解释这项动作的文字。"
                        '添加对象 "headline_action_reviews":{"a1":{"disposition":"covered",'
                        '"method_refs":["m1"],"citations":["p2"]},"a2":{"disposition":"missing",'
                        '"citations":["p4"]}}。a、m、p 编号和判断以输入为准，逐项填齐。'
                        "covered 表示 method_passages 所选 m 段解释了这项动作，允许中文改述。"
                        "m 编号只取优化方法，原文已写清也不能替代方法。数字、效果或测试设置本身不能说明做法。"
                        "不同 a 项使用不同的 m 编号。"
                        "missing 表示原文确认该改动但方法未解释，引用能写出具体做法的 p 段。"
                        "purpose 表示后段只是前面同一操作的目的或直接结果，引用能确认关系的 p 段。"
                        "unsupported 表示合入材料不支持标题动作或范围，引用实际实现。"
                        "后三种不填 method_refs，citations 只填支持判断的 p 编号。"
                    )
                if prior_claim_prompt:
                    payload["prior_claims"] = prior_claim_prompt
                    correction += (
                        "\nprior_claims 是同一份原文曾被退回的具体断言。note 只用于定位，仍以 p 原文为准。"
                        "重新检查改写或缩写后是否仍表达原断言，尤其是对照组、因果归属和范围，不能仅看字面。"
                        "返回 prior_claim_reviews 对象，每个 r 编号恰好一次。"
                        '断言已撤下填 {"disposition":"removed"}。仍存在且未被原文支持填 '
                        '{"disposition":"retained","display_ref":"对应的 d 编号"}。'
                        '已修正范围或改用有原文依据的事实，填 {"disposition":"corrected",'
                        '"display_ref":"对应的 d 编号","citations":["实际支撑的 p 编号"]}。'
                        "仅换说法或引用无法支撑原断言的实验仍填 retained。"
                    )
                if shorten_repair and not required_facts:
                    correction += (
                        "\n前次效果栏修订超长。标题列了多个工程动作时，逐项核对优化方法是否讲到。"
                        "若稿件只解释其中一项，收窄标题或补写主要改动。"
                        "效果优先保留能说明一个独立贡献的代表结果和范围，省去缺少同条件对照的读数。"
                    )
                if repeated_effect(draft):
                    correction += (
                        "\n效果段逐句复述了方法。效果应交代能证实的变化和会改变读者判断的边界。"
                        "若只提供合入差异，优先说明减少的工作或进入路径、拒绝和收尾的具体条件，不猜实测。"
                    )
                if missing_execution_destination(draft):
                    correction += (
                        "\n对照标题和方法。标题明确写把处理迁到另一个执行位置，方法应写出迁移的实际步骤。"
                        "只写另一个真实的次要设置不能覆盖这项改动。按原文确定是改方法还是收窄标题。"
                    )
                if dispatch_refs:
                    payload["runtime_dispatch"] = dispatch_refs
                    correction += (
                        "\n单独核对 runtime_dispatch 所指的改动分支。"
                        "方法要保留源代码实际要求同时满足的条件，测试设置不得提升为启用条件。"
                        "如果遗漏会让读者误解哪些请求能走新路径，退回 optimization 并引用包含条件的原文。"
                    )
                if setting := runtime_setting(draft["optimization"], source_texts):
                    refs = [
                        ref
                        for ref, locator in catalog.items()
                        if any(
                            line["source_id"] == locator["source_id"]
                            and locator["start"] <= line["start"] < line["end"] <= locator["end"]
                            for line in setting.citations
                        )
                    ]
                    if refs:
                        payload["applied_runtime_setting"] = {
                            "quote": setting.display_quote,
                            "source_refs": refs,
                        }
                        correction += (
                            "\n核对 applied_runtime_setting 所指方法与合入代码的定义及同路径比较。"
                            "方法和该代码一致时即通过这一项，无需说明早期正文里的不同值。"
                            "不要把当前代码值赋给没有说明该值的实测，实测按原始记录核对。"
                        )
                if required_facts:
                    payload["required_key_facts"] = [
                        {"kind": kind, "fact": fact} for kind, fact in required_facts
                    ]
                if startup is not None:
                    payload["measured_startup_recovery"] = startup.source_ref
                    correction += (
                        "\nmeasured_startup_recovery 指向同一配置的启动前后实测。"
                        "效果栏保留恢复到可用的结果和被测配置，区分其他配置的性能或准确率对照。"
                        + ("" if required_facts else "优先把这项功能结果放进 key_facts 的 result。")
                    )
                if retained_fact_quotes:
                    payload["retained_fact_quotes"] = retained_fact_quotes
                    correction += (
                        "\nretained_fact_quotes 来自这次未改动的效果栏。若事实仍适用于短稿，可以在对应的 "
                        "key_facts 项逐字填入 display_quote、令 display_refs 为空。"
                        "仍须独立核对新写的问题、方法和四栏之间的条件是否一致。"
                    )
                if evidence is not None:
                    payload["review_scope"] = evidence.get("scope", "source_plan")
                if earlier_measurements:
                    payload["earlier_measurement_notes"] = list(earlier_measurements)
                    correction += (
                        "\n原文存在实验版本说明。先检查编号指向的说明关联哪组读数。"
                        " 其他分支或旧版本的数据只可作为标明来源的参考；本次合入的变化另按当前证据核对。"
                    )
                if merged_code and merged_correction:
                    payload["merged_method"] = {
                        "diff": merged_code,
                        "correction": merged_correction,
                        "retired": retired_method,
                    }
                    correction += (
                        "\nmerged_method 指明已合入的代码及解释该版本的修订提交。"
                        "标题和方法的每项现行行为按这两组段落核对，包括范围是否仍包含早期接口。"
                        "标题选一个能直接支撑对象和动作的 diff 段号。"
                        "方法选至多三个最直接的 diff 或 correction 段号，至少一个来自 diff。"
                        "这两栏的 citations 只填 merged_method 内的编号。"
                        "retired 所指的旧方案已被撤回，其运行限制也不能写成本次改动的效果或使用条件。"
                        "效果和试验条件仍按各自原始记录；不要把早期运行写成新接口的复测。"
                    )
                if separate_evaluations:
                    payload["separate_evaluation_notes"] = list(separate_evaluations)
                    correction += "\n" + evaluation_note
                if scoped_runtime:
                    payload["scoped_runtime_notes"] = scoped_runtime
                    correction += (
                        "\n标出的原文说明运行验证的范围。请区分不再崩溃、正常返回和精度验证，"
                        "按各自试验说明所用的替代权重或模拟传输。"
                        "试验设置只限定该试验结果，不要加在单独说明的启用条件或未测平台前。"
                        "并行两端的角色、方向和设备型号按原文逐项核对。"
                    )
                if comparisons:
                    payload["mixed_comparison_rows"] = comparisons
                    correction += (
                        "\n同一指标有方向相反的对照行。先回到 source_ref 核对基线、单位和条件。"
                        " 保留对应行的测试条件，并用 context_refs 核对试验说明和波动，避免把观察到的差异写成稳定回退。"
                        " 若确属同一改动，正文只写改善一侧且会误导读者时，将代表性的反例列为边界；"
                        " 缺漏时标 present=false。引用原表中的反例，不能把另一指标的变化归给它。"
                    )
                reply = json.loads(
                    self._generate(
                        "reader_delivery_review",
                        payload,
                        f"{identity}:{stage}",
                        require_json=True,
                        correction=correction,
                        role="review",
                    )
                )
                try:
                    receipt = bind_reader_review(
                        reply,
                        draft,
                        source_texts,
                        catalog=catalog,
                        prior_claims=prior_claims,
                        headline_clauses=headline_clauses,
                        required_facts=required_facts,
                    )
                except ValidationError as error:
                    issues = error.errors(include_input=False)
                    if any(issue["type"] != "extra_forbidden" for issue in issues):
                        raise
                    # Keep strict validation of the required fields and all source anchors.
                    projected = ReaderReview.model_validate(reply, extra="ignore")
                    receipt = bind_reader_review(
                        projected.model_dump(),
                        draft,
                        source_texts,
                        catalog=catalog,
                        prior_claims=prior_claims,
                        headline_clauses=headline_clauses,
                        required_facts=required_facts,
                    )
                    receipt["ignored_wire_fields"] = len(issues)
                covered = {(kind, unescape(fact)) for kind, fact in reader_key_facts(receipt)}
                required_keys = {(kind, unescape(fact)) for kind, fact in required_facts}
                if evidence is not None and required_keys != covered:

                    def bounded_facts(facts):
                        return [
                            {"kind": kind, "fact": fact[:300]} for kind, fact in list(facts)[:6]
                        ]

                    return {
                        **unverified(draft, "reader_required_facts_mismatch"),
                        "expected_required_facts": bounded_facts(required_facts),
                        "returned_required_facts": bounded_facts(reader_key_facts(receipt)),
                    }
                if evidence is None and not required_keys <= covered:
                    return unverified(draft, "reader_brief_required_facts_missing")
                if evidence is not None:
                    receipt["review_scope"] = payload["review_scope"]
                receipt["test_evidence_checked"] = True
                if startup is not None and not startup.is_stated(draft["effects_and_limits"]):
                    check = receipt["fields"]["effects_and_limits"]
                    check["ok"] = False
                    check["note"] = " ".join(filter(None, [check["note"], startup.note]))
                    if startup.citation not in check["citations"]:
                        check["citations"].append(startup.citation)
                    receipt["status"] = "needs_revision"
                return receipt
            except ReaderReviewProtocol as error:
                receipt = unverified(draft, str(error))
                if diagnostics := getattr(error, "display_span_diagnostics", None):
                    receipt["display_span_diagnostics"] = diagnostics
                    if self.client is not None:
                        self.client.trace.record(
                            kind="reader_display_span_binding",
                            card_id=card_id,
                            stage=stage,
                            status="binding_failed",
                            error_code=str(error),
                            fields_sha256=receipt["fields_sha256"],
                            display_span_diagnostics=diagnostics,
                        )
                return receipt
            except ValidationError as error:
                return {
                    **unverified(draft, "reader_review_wire_shape"),
                    "error_types": sorted(
                        {row["type"] for row in error.errors(include_input=False)}
                    ),
                }
            except (BudgetExceeded, _OutputTruncated):
                return unverified(draft, "runtime_budget")
            except _InvalidFinalJSON:
                return unverified(draft, "reader_review_protocol")
            except HarnessError as error:
                reason = (
                    "reader_review_rate_limited"
                    if isinstance(error, ModelRateLimited)
                    else "reader_review_model_unavailable"
                )
                return unverified(draft, reason)
            except ValueError:
                return unverified(draft, "reader_review_protocol")

        def checked_review(draft, stage):
            first = review(draft, stage)
            if (
                first["status"] != "unverified"
                or first.get("reason") == "reader_review_rate_limited"
            ):
                return first
            correction = (
                "\n保留四个栏位的完整键名，citations 只填原文 p 编号。"
                "display_refs 优先选一条能表达事实的 d 句，多句必须同栏且相邻。"
            )
            if "string_too_long" in first.get("error_types", ()):
                correction += (
                    " 上次文字字段超长。note 至多 400 字，fact 至多 300 字，"
                    f"display_quote 至多 {LIMITS['effects_and_limits']} 字。"
                )
            if "extra_forbidden" in first.get("error_types", ()):
                keys = (
                    "fields、key_facts 和 prior_claim_reviews"
                    if prior_claims
                    else "fields 和 key_facts"
                )
                correction += f" 顶层只输出 {keys}，内部也只使用规定的键，去掉说明字段。"
            if first.get("reason") == "reader_review_unknown_span":
                correction += " 引文编号必须出现在本次 sources 中，不要使用稿件编号或自造段号。"
            if first.get("reason") == "reader_required_facts_mismatch":
                correction += (
                    " required_key_facts 的每项 (kind, fact) 必须逐字原样保留，不能改写、增删或替换。"
                    "逐项核对后返回以下精确列表；未获支持的项仍保留原文并标 present=false：\n"
                    + json.dumps(
                        [{"kind": kind, "fact": fact} for kind, fact in required_facts],
                        ensure_ascii=False,
                    )
                )
            if first.get("reason") == "reader_review_disjoint_display_spans":
                correction += (
                    " 上次把不同栏或不相邻的句子放进了同一个事实。每项优先选一条完整的 d 句。"
                    " 结果只用效果与边界栏，条件可以单列为 boundary。稿件没有明确表达该事实时填 present=false。"
                )
            if first.get("reason", "").startswith("reader_review_headline_"):
                correction += (
                    " headline_action_reviews 是以 a 编号为键的对象。covered 用 method_refs 选对应的 m 编号，"
                    "不同项不得使用同一 m 编号。原文确认而方法未写的动作应标 missing，不填 method_refs。"
                )
            if first.get("reason") == "reader_review_metric_fact":
                correction += (
                    " 对照表的每组读数只对应自己的列和测量对象。关键事实也须写出单位或指标名称。"
                    " 缓存显存和可容纳的词元数等不同口径分别核对。"
                )
            suffix = "protocol-retry" if stage == "initial" else stage + ":protocol-retry"
            return {**review(draft, suffix, correction), "initial": first}

        if not required_facts:
            fields["optimization"] = method_without_repeated_readings(fields, sources.values())
        setting = None if required_facts else runtime_setting(fields["optimization"], source_texts)
        if (
            setting
            and setting.corrected_method
            and reader_field(
                "optimization",
                setting.corrected_method,
                sources.values(),
            )
        ):
            fields["optimization"] = setting.corrected_method
        effect_key = "effects_and_limits"
        revision_scope = (
            None if required_facts else earlier_table_scope(fields[effect_key], catalog)
        )
        if revision_scope and reader_field(
            effect_key, revision_scope.qualified_display, sources.values()
        ):
            fields[effect_key] = revision_scope.qualified_display
        else:
            revision_scope = None
        concurrency = (
            None if required_facts else configured_concurrency_conflict(fields[effect_key], catalog)
        )
        if concurrency and reader_field(
            effect_key, concurrency.qualified_display, sources.values()
        ):
            fields[effect_key] = concurrency.qualified_display
        else:
            concurrency = None
        metric = None if required_facts else comparison_metric_scope(fields[effect_key], catalog)
        if metric and reader_field(effect_key, metric.qualified_display, sources.values()):
            fields[effect_key] = metric.qualified_display
        else:
            metric = None
        serving_fix = (
            None
            if required_facts
            else serving_throughput_conflict(fields[effect_key], source_texts)
        )
        table_scope = (
            None
            if required_facts
            else unbound_table_scope("", fields[effect_key], catalog.values())
        )
        if (
            serving_fix
            and serving_fix.corrected_display
            and reader_field(
                effect_key,
                serving_fix.corrected_display,
                sources.values(),
            )
        ):
            fields[effect_key] = serving_fix.corrected_display
            first = checked_review(fields, "serving-log")
            if effect_review := first.get("fields", {}).get(effect_key):
                if serving_fix.citation not in effect_review["citations"]:
                    effect_review["citations"].append(serving_fix.citation)
        elif (
            table_scope
            and table_scope.qualified_display
            and reader_field(
                effect_key,
                table_scope.qualified_display,
                sources.values(),
            )
        ):
            fields[effect_key] = table_scope.qualified_display
            first = checked_review(fields, "table-scope")
            if effect_review := first.get("fields", {}).get(effect_key):
                if table_scope.citation not in effect_review["citations"]:
                    effect_review["citations"].append(table_scope.citation)
        else:
            first = checked_review(fields, "concurrency-cap" if concurrency else "initial")
        if concurrency and (effect_review := first.get("fields", {}).get(effect_key)):
            for citation in concurrency.citations:
                if citation not in effect_review["citations"]:
                    effect_review["citations"].append(citation)
        if revision_scope and (effect_review := first.get("fields", {}).get(effect_key)):
            for citation in revision_scope.citations:
                if citation not in effect_review["citations"]:
                    effect_review["citations"].append(citation)
        if metric and (effect_review := first.get("fields", {}).get(effect_key)):
            effect_review["citations"].extend(
                ref for ref in metric.citations if ref not in effect_review["citations"]
            )
        if first["status"] != "needs_revision" or (required_facts and evidence is None):
            return fields, first
        if (qualified := qualify_alternate_build(fields, first)) and reader_field(
            "effects_and_limits",
            qualified["effects_and_limits"],
            sources.values(),
        ):
            checked = checked_review(qualified, "measured-build")
            if checked["status"] == "verified":
                return qualified, {**checked, "initial": first}
        if not required_facts and (trimmed := remove_unattributed_experiments(fields, first)):
            checked = checked_review(trimmed, "earlier-experiment")
            if checked["status"] == "verified":
                return trimmed, {**checked, "initial": first}
        if not required_facts and (
            trimmed := remove_optional_profile_comparison(fields, first, catalog)
        ):
            checked = checked_review(trimmed, "profile-comparison")
            if checked["status"] == "verified":
                return trimmed, {**checked, "initial": first}

        source_only = {key for key, row in first["fields"].items() if row.get("repair_citations")}
        material = {
            key: {
                "issue": row["note"],
                "draft": "" if key in source_only else fields[key],
                "excerpts": row.get("repair_citations", row["citations"]),
            }
            for key, row in first["fields"].items()
            if not row["ok"]
        }
        planned = (
            {(fact["kind"], fact["fact"]): fact["citations"] for fact in evidence["key_facts"]}
            if evidence is not None
            else {}
        )
        for fact in first["key_facts"]:
            if not fact["present"]:
                effect = material.setdefault(
                    "effects_and_limits",
                    {
                        "issue": "",
                        "draft": fields["effects_and_limits"],
                        "excerpts": [],
                    },
                )
                effect.setdefault("missing_facts", []).append(
                    {"kind": fact["kind"], "fact": fact["fact"]}
                )
                effect["excerpts"] += planned.get((fact["kind"], fact["fact"]), fact["citations"])
        if separate_evaluations and "effects_and_limits" in material:
            effect = material["effects_and_limits"]
            effect["issue"] += " " + evaluation_note + " 修订意见与这些原文条件冲突时，以原文为准。"
            effect["excerpts"] += list(separate_evaluations.values())
        if earlier_measurements and "effects_and_limits" in material:
            effect = material["effects_and_limits"]
            effect["issue"] += (
                " 按原文区分早期测量和当前版本。保留早期读数时，交代被测版本或发生在哪项调整之前。"
                " 若待修事实和实测原文都指明同一被测版本号，写出该版本号。"
            )
            effect["excerpts"] += list(earlier_measurements.values())
        for key, entry in material.items():
            entry["max_characters"] = LIMITS[key]
            if entry["excerpts"]:
                entry["excerpts"] = list(dict.fromkeys(ref["quote"] for ref in entry["excerpts"]))
            else:
                entry["source_context"] = [text[:1600] for text in list(sources.values())[:2]]
        revised = dict(fields)
        pending = material
        local_issues = {}
        comparison_repair = first["fields"].get(effect_key, {}).get("runtime_scope_issue")

        def read_replacement(reply, key, previous):
            self._record_reader_candidate(card_id, reply, source_texts)
            candidates = reply.get(key) if isinstance(reply, dict) else None
            candidates = candidates[:2] if isinstance(candidates, list) else [candidates]
            issue = "改写没有返回此栏。"
            text = previous
            for candidate in candidates:
                if not isinstance(candidate, str):
                    continue
                text = paragraph(candidate, source_texts.values())
                if key == "title_zh":
                    text = text.rstrip("。")
                if issue := reader_field_issue(key, text, sources.values()):
                    continue
                if text == previous:
                    issue = "这个候选仍是待修原句，请改写该栏。"
                    continue
                if key == effect_key:
                    if repeated_effect({**revised, effect_key: text}):
                        issue = "效果仍逐句复述方法。保留有依据的变化或适用边界。"
                        continue
                    if comparison_repair and (
                        context := unreported_comparison_context(
                            text, catalog, sources=source_texts
                        )
                    ):
                        issue = context.note
                        continue
                return text, None
            return text, issue

        for suffix in (":repair", ":repair-local"):
            if not pending:
                break
            missing_facts = pending.get("effects_and_limits", {}).get("missing_facts")
            correction = ""
            if missing_facts:
                correction = (
                    "\n根据 missing_facts 把缺少的结果和会改变判断的边界写进一个短段。"
                    "先写最能说明改动价值的结果，再写适用条件、负面结果或不同测试口径。"
                    + (
                        "这批事实来自独立取证，保留其中的关键读数与适用范围。"
                        if evidence is not None
                        else "原文有多个同向读数时只选一组代表值。不要复述同方向的各档读数、源码名或测试流程。"
                    )
                )
            if (
                startup is not None
                and effect_key in pending
                and not required_facts
                and not startup.is_stated(fields[effect_key])
            ):
                correction += (
                    "\n先写同一被测配置从启动失败恢复到可用，再保留一项改变部署判断的代价或限制。"
                    "其他配置的次要读数若与核对意见有分歧，可以省略。保留时须与它自己的原表和条件对应。"
                )
            if "optimization" in pending and missing_execution_destination(fields):
                correction += (
                    "\n方法先用中文写标题所述迁移的实际数据处理或同步变化，再写决定适用的运行器和旧路径。"
                    "保留原文确认且会改变使用方式的默认设置，省略重复效果和内部名称。"
                )
            if list(pending) == ["optimization"] and effect_key not in material:
                correction += _METHOD_WITH_RETAINED_EFFECT
            if suffix == ":repair-local":
                correction += (
                    "\n只改本地检查未通过的栏。效果段优先保留一项代表结果及一项会改变判断的范围或反例。"
                    "原文的其他同方向读数、次要测试步骤和重复的方法说明可以省略。"
                )
            if (
                effect_key in pending
                and not required_facts
                and (shorten_repair or local_issues.get(effect_key, "").startswith("当前有 "))
            ):
                correction += (
                    "\n效果只保留一项代表结果，并交代省略后会改变判断的适用范围或代价。"
                    "同一 PR 有彼此独立的跑分时，选能说明优化方法中主要改动的一组。"
                    "没有同配置的基线时，只写实际观察到的行为，省去跨配置的准确率比较。"
                )
            try:
                reply = json.loads(
                    self._generate(
                        "reader_edit",
                        {
                            "requested": list(pending),
                            "material": pending,
                            "approved": {k: v for k, v in fields.items() if k not in material},
                        },
                        identity + suffix,
                        require_json=True,
                        correction=correction,
                    )
                )
            except (HarnessError, ValueError):
                local_issues = dict.fromkeys(pending, "改写回复无法解析")
                continue
            retry = {}
            local_issues = {}
            for key, context in pending.items():
                text, issue = read_replacement(reply, key, context["draft"])
                if issue:
                    local_issues[key] = issue
                    retry[key] = {
                        **context,
                        "draft": "" if key in source_only else text[:420],
                        "issue": context["issue"] + " " + issue,
                    }
                else:
                    revised[key] = text
            pending = retry
        if local_issues:
            first = {**first, "local_repair_issues": local_issues}
        if revised == fields or repeated_method(revised):
            return fields, first
        second = checked_review(revised, "recheck")
        if second["status"] == "verified":
            return revised, {**second, "initial": first}
        retry_draft, retry_review = revised, second
        if (
            second["status"] == "needs_revision"
            and (corrected := correct_runtime_scope(revised, second))
            and reader_field(
                "effects_and_limits", corrected["effects_and_limits"], sources.values()
            )
        ):
            checked = checked_review(corrected, "bound-runtime-scope")
            if checked["status"] == "verified":
                return corrected, {**checked, "initial": first, "recheck": second}
            second = {**second, "bound_scope_recheck": checked}
            retry_draft, retry_review = corrected, checked
        remaining = [key for key, row in retry_review.get("fields", {}).items() if not row["ok"]]
        if (
            not required_facts
            and retry_review["status"] == "needs_revision"
            and len(remaining) == 1
        ):
            scope_key = remaining[0]
            scope = retry_review["fields"][scope_key]
        else:
            scope = None
        if (
            scope
            and scope["citations"]
            and (
                scope_key == effect_key or all(row["present"] for row in retry_review["key_facts"])
            )
        ):
            if "repair_citations" in scope:
                excerpts = [ref["quote"] for ref in scope["repair_citations"]]
            else:
                excerpts = list(
                    dict.fromkeys(
                        [
                            *(ref["quote"] for ref in scope["citations"]),
                            *material.get(scope_key, {}).get("excerpts", ()),
                        ]
                    )
                )
            scoped_instruction = (
                "\n只修意见点出的结果或限制，沿用修订稿已写对的条件。"
                "每项结果和它自己的试验范围写在同一句，省去次要测试读数。"
                if scope_key == effect_key
                else "\n只修本栏，保留其他已核对栏位。按原文用中文写明涉及的对象、操作和条件，"
                "不要把核对意见里的源码变量、参数名或函数名带进正文。"
            )
            try:
                reply = json.loads(
                    self._generate(
                        "reader_edit",
                        {
                            "requested": [scope_key],
                            "approved": {
                                key: text for key, text in retry_draft.items() if key != scope_key
                            },
                            "material": {
                                scope_key: {
                                    "draft": ""
                                    if "repair_citations" in scope
                                    else retry_draft[scope_key],
                                    "excerpts": excerpts,
                                    "issue": scope["note"],
                                    "max_characters": LIMITS[scope_key],
                                }
                            },
                        },
                        identity + ":repair-scope",
                        require_json=True,
                        correction=scoped_instruction,
                    )
                )
                text, issue = read_replacement(reply, scope_key, retry_draft[scope_key])
            except (HarnessError, ValueError):
                issue = "范围修订回复无法解析"
            if issue:
                second = {**second, "scope_repair_issue": issue}
            elif text != retry_draft[scope_key]:
                scoped = {**retry_draft, scope_key: text}
                if not repeated_method(scoped):
                    checked = checked_review(scoped, "scope-recheck")
                    if checked["status"] == "verified":
                        return scoped, {**checked, "initial": first, "recheck": second}
                    second = {**second, "scope_recheck": checked}
        stopped = {**first, "recheck": second}
        if evidence is None and not required_facts:
            _, replan = checkpoint_reader_evidence(
                {"receipt": stopped, "final": fields}, source_texts
            )
            if replan:
                try:
                    plan = self.plan_reader_evidence(card_id, source_texts)
                except (HarnessError, ValueError):
                    return fields, stopped
                recovered, checked = self.audit_reader_entry(
                    card_id,
                    fields,
                    source_texts,
                    evidence=plan,
                    prior_claims=prior_claims,
                )
                if checked["status"] == "verified":
                    return recovered, {**checked, "prior_boundary_reviews": stopped}
                stopped["source_replan"] = checked
        return fields, stopped

    def compress_reader_entry(self, card_id, fields, receipt, sources):
        from sage_vllm_daily.daily_report.layout import (
            BRIEF_HAN_TARGET,
            FIELDS,
            brief_columns,
            brief_scope_clauses,
            display_columns,
            fits_brief,
            missing_brief_conditions,
        )
        from sage_vllm_daily.daily_report.method_scope import method_scope_conflict
        from sage_vllm_daily.daily_report.reader import paragraph, repeated_method
        from sage_vllm_daily.daily_report.reader_delivery import (
            reader_key_facts,
            reader_method_reference,
            rejected_reader_claims,
            review_passages,
        )
        from sage_vllm_daily.daily_report.runtime_settings import retained_cache_weight_scope
        from sage_vllm_daily.daily_report.startup_outcomes import measured_startup_recovery

        required = reader_key_facts(receipt)
        if receipt["status"] != "verified" or not required:
            return None, {"status": "unverified", "reason": "reader_brief_original_unverified"}
        effect = fields["effects_and_limits"]
        startup = measured_startup_recovery(review_passages(sources)[1])
        if startup is not None and not startup.is_stated(effect):
            return None, {"status": "unverified", "reason": "reader_brief_original_startup_omitted"}
        checks = receipt.get("fields", {})
        method_reference = reader_method_reference(receipt, fields, sources)
        conditions = {
            key: clauses
            for key in ("problem", "optimization")
            if checks.get(key, {}).get("ok")
            and checks[key].get("citations")
            and (clauses := brief_scope_clauses(key, fields[key]))
        }
        cache_scope = retained_cache_weight_scope(fields, sources)
        condition_columns = {
            key: sum(display_columns(text) for text in clauses)
            for key, clauses in conditions.items()
        }
        if cache_scope is not None and not cache_scope.is_stated(
            {**fields, "problem": "", "optimization": ""}
        ):
            condition_columns["optimization"] = condition_columns.get(
                "optimization", 0
            ) + display_columns(cache_scope.condition)
        protected_columns = sum(condition_columns.values())
        remaining = BRIEF_HAN_TARGET - (display_columns(effect) + 1) // 2
        retained = [
            {key: fact[key] for key in ("kind", "fact", "display_quote")}
            for fact in receipt["key_facts"]
            if fact.get("display_field") == "effects_and_limits"
            and fact.get("display_quote")
            and fact["display_quote"] in effect
        ]
        problem_room = remaining - (display_columns(fields["optimization"]) + 1) // 2
        keep_method = (
            method_reference is not None
            and retained
            and not fits_brief(fields)
            and problem_room >= max(25, (condition_columns.get("problem", 0) + 1) // 2 + 8)
        )
        if keep_method:
            prompt, keys = "reader_brief_compact", {"problem"}
            payload = {
                "fields": fields,
                "max_characters": {"problem": min(50, problem_room)},
                "required_in_rewrite": [
                    fact["fact"]
                    for fact in receipt["key_facts"]
                    if fact.get("display_field") not in {"optimization", "effects_and_limits"}
                ],
            }
            identities = [f"reader-brief-compact:{card_id}:{attempt}" for attempt in range(2)]
        elif remaining >= 75 and retained and protected_columns + 12 < 2 * remaining:
            limits = {
                "problem": min(32, remaining * 2 // 5),
                "optimization": min(46, remaining * 3 // 5),
            }
            if condition_columns:
                # Give the unchanged effect and the existing conditions room before shortening the rest.
                method_floor = (condition_columns.get("optimization", 0) + 1) // 2
                problem_floor = (condition_columns.get("problem", 0) + 1) // 2
                limits["problem"] = max(
                    problem_floor + 3, 10, min(limits["problem"], remaining - method_floor - 6)
                )
                limits["optimization"] = remaining - limits["problem"]
            retained_keys = {(row["kind"], row["fact"]) for row in retained}
            prompt, keys = "reader_brief_compact", set(limits)
            payload = {
                "fields": fields,
                "max_characters": limits,
                "required_in_rewrite": [
                    fact for kind, fact in required if (kind, fact) not in retained_keys
                ],
            }
            identities = [f"reader-brief-compact:{card_id}:{attempt}" for attempt in range(2)]
        else:
            retained = []
            prompt, keys = "reader_brief", set(FIELDS)
            payload = {
                "fields": fields,
                "target_han_characters": BRIEF_HAN_TARGET,
                "required_key_facts": [{"kind": kind, "fact": fact} for kind, fact in required],
            }
            identities = ["reader-brief:" + card_id]
        if conditions:
            if protected_columns >= 2 * BRIEF_HAN_TARGET:
                return None, {"status": "unverified", "reason": "reader_brief_scope_width"}
            payload["keep_scope_clauses"] = conditions
        correction = (
            (
                "\nkeep_scope_clauses 是已核对的适用条件。每段逐字保留在标出的栏位中，"
                "可调整其前后标点，勿拆开其中的条件与动作。"
                "优先压缩其余步骤及重复描述。"
                "若有 missing_scope_clauses，补回缺少的片段，缩短其他内容。"
            )
            if conditions
            else ""
        )
        if cache_scope is not None:
            payload["cache_validity_condition"] = cache_scope.condition
            correction += "\n压缩后须保留 cache_validity_condition 的含义，可用自然中文改写。"
        if startup is not None and "effects_and_limits" in keys:
            correction += "\n" + startup.note
        original_columns = brief_columns(fields)
        for identity in identities:
            try:
                reply = json.loads(
                    self._generate(
                        prompt, payload, identity, require_json=True, correction=correction
                    )
                )
            except (HarnessError, ValueError):
                return None, {"status": "unverified", "reason": "reader_brief_protocol"}
            if (
                not isinstance(reply, dict)
                or reply.keys() != keys
                or any(not isinstance(value, str) or not value.strip() for value in reply.values())
            ):
                return None, {"status": "unverified", "reason": "reader_brief_protocol"}
            candidate = {
                **fields,
                **{key: paragraph(value, sources.values()) for key, value in reply.items()},
            }
            columns = brief_columns(candidate)
            size = {
                "characters": sum(len(candidate[key]) for key in FIELDS),
                "columns": columns,
                "original_columns": original_columns,
            }
            missing = missing_brief_conditions(candidate, conditions)
            method_issue = None
            if method_reference is not None and candidate["optimization"] != fields["optimization"]:
                method_issue = method_scope_conflict(
                    "。".join((candidate["optimization"], candidate["effects_and_limits"])),
                    method_reference["text"],
                    complete_entry=True,
                    title=candidate["title_zh"],
                )
                if method_issue:
                    missing.setdefault("optimization", []).append(method_issue)
            if cache_scope is not None and not cache_scope.is_stated(candidate):
                missing.setdefault("optimization", []).append(cache_scope.condition)
            if startup is not None and not startup.is_stated(candidate["effects_and_limits"]):
                missing.setdefault("effects_and_limits", []).append(startup.note)
            if not missing and columns < original_columns and fits_brief(candidate):
                break
            payload["overlong_draft"] = reply
            if missing or conditions or cache_scope is not None:
                payload["missing_scope_clauses"] = missing
        else:
            if method_issue:
                return None, {
                    "status": "unverified",
                    "reason": "reader_brief_method_scope",
                    "note": method_issue,
                    **size,
                }
            if missing:
                reason = "reader_brief_scope_omitted"
            else:
                reason = (
                    "reader_brief_not_shorter"
                    if columns >= original_columns
                    else "reader_brief_length"
                )
            return None, {"status": "unverified", "reason": reason, **size}
        if repeated_method(candidate):
            return None, {"status": "unverified", "reason": "reader_brief_repeated_method"}
        review_options = {"retained_fact_quotes": retained} if retained else {}
        if method_reference is not None and candidate["optimization"] != fields["optimization"]:
            review_options["method_reference"] = method_reference
        if previous := rejected_reader_claims({"receipt": receipt, "final": fields}, sources):
            review_options["prior_claims"] = previous
        final, audit = self.audit_reader_entry(
            card_id,
            candidate,
            sources,
            required_facts=required,
            **review_options,
        )
        return (final if audit["status"] == "verified" else None), {**audit, **size}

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

    def judge_layout(self, phase, payload):
        return json.loads(self._generate(phase, payload, phase, require_json=True, role="review"))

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
            intro=GROUP_FALLBACK_INTRO,
            groups=[] if intro_only else [Group(title=GROUP_FALLBACK_TITLE, card_ids=card_ids)],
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

    def summarize_reader(self, entries):
        self.reader_summary_review = None
        return self._summarize(entries, bind_actions=True)

    def summarize(self, entries):
        return self._summarize(entries, bind_actions=False)

    def _summarize(self, entries, *, bind_actions):
        # A chapter is a placement decision, not evidence of deployment scope.
        entries = [
            {key: value for key, value in entry.items() if key != "chapter"} for entry in entries
        ]

        def plan_themes(available, limit, identity):
            indexed = {f"e{i}": entry for i, entry in enumerate(available, 1)}

            def resolve_groups(groups):
                if (
                    not isinstance(groups, list)
                    or not 1 <= len(groups) <= limit
                    or any(
                        not isinstance(group, list)
                        or not (1 if bind_actions else 2) <= len(group) <= 3
                        or not all(isinstance(key, str) and key in indexed for key in group)
                        for group in groups
                    )
                ):
                    raise ValueError("invalid summary theme plan")
                ids = [key for group in groups for key in group]
                if len(ids) != len(set(ids)):
                    raise ValueError("duplicate summary theme entries")
                return [[indexed[key] for key in group] for group in groups]

            def validate_json_themes(text):
                plan = json.loads(text)
                return resolve_groups(plan.get("themes") if isinstance(plan, dict) else None)

            payload = {"entries": indexed, "max_themes": limit}
            if bind_actions:
                payload["allow_singleton"] = True
            themes = self._validated(
                "summary_plan",
                payload,
                identity,
                validate_json_themes,
                None,
                require_json=True,
            )
            if themes:
                return themes

            def validate_lines(text):
                lines = [line.strip() for line in text.splitlines() if line.strip()]
                return resolve_groups([re.findall(r"\be[0-9]+\b", line) for line in lines])

            return self._validated(
                "summary_plan_lines",
                payload,
                identity + ":lines",
                validate_lines,
                None,
                require_json=False,
            )

        themes = (
            plan_themes(entries, 2, "daily-summary:plan")
            if (len(entries) > 8 and not (bind_actions and self.source_bound_overview))
            else None
        )
        reader_groups = []
        reader_fallback = ""
        if bind_actions:
            from sage_vllm_daily.daily_report.overview import (
                implementation_detail,
                render_overview,
                select_themes,
            )

            reader_groups = select_themes(
                entries, themes or (), limit=2 if len(entries) >= 4 else 1
            )
            reader_fallback = render_overview(reader_groups)
            if self.client is None:
                return reader_fallback

        def overview_entry(entry):
            # Leave measured rows for fact review. The writer needs the
            # qualitative boundary and the actions that connect the entries.
            fields = PROSE_FIELDS if bind_actions else ("effects_and_limits",)
            projected = dict(entry)
            for key in fields:
                if entry.get(key):
                    clauses = re.findall(r"[^。！？\n]+[。！？]?", entry[key])
                    projected[key] = "".join(
                        clause
                        for clause in clauses
                        if not _MEASUREMENT_IN_SUMMARY.search(clause)
                        and not (bind_actions and implementation_detail(clause))
                    )
            return projected

        def validate(text):
            validate_summary(text)
            from sage_vllm_daily.daily_report.reader import PLACEHOLDER

            if PLACEHOLDER.search(text):
                raise ReportCheckFailed("summary_source_fact_unconfirmed", {})
            if _MEASUREMENT_IN_SUMMARY.search(text):
                raise ReportCheckFailed("summary_measurement_in_overview", {})
            paragraphs = re.split(r"\n\s*\n", text.strip())
            if bind_actions and any(implementation_detail(part) for part in paragraphs):
                raise ReportCheckFailed("summary_implementation_detail", {})
            max_chars = 135 if len(entries) == 1 else 350
            max_paragraphs = 1 if len(entries) == 1 else 2
            if len(text.strip()) > max_chars or len(paragraphs) > max_paragraphs:
                raise ReportCheckFailed("summary_repeats_entry_detail", {})
            return text.strip()

        if bind_actions and self.source_bound_overview and reader_groups:
            return self._bound_overview(entries, overview_entry, validate, reader_fallback)

        fallback = "本日归纳生成待核查。本次已收录条目见各章。"

        def reviewed(text, sources, identity, payload):
            findings, receipts = {}, {}
            claims = (
                {f"paragraph_{i}": paragraph for i, paragraph in enumerate(text.split("\n\n"), 1)}
                if bind_actions
                else {"summary": text}
            )
            passed = self._fact_check(
                identity + ":facts",
                claims,
                _report_sources(sources),
                findings=findings,
                prompt="summary_review",
                receipts=receipts,
            )
            if passed != claims.keys():
                feedback = [
                    findings[key] for key in claims if key not in passed and key in findings
                ]
                if feedback:
                    payload["review_feedback"] = " ".join(feedback)
                raise ReportCheckFailed("summary_source_fact_unconfirmed", {})
            if bind_actions:
                self.reader_summary_review = [
                    {"text": paragraph, "source_ids": receipts[key]}
                    for key, paragraph in claims.items()
                ]
            return text

        paragraphs = []
        if themes and not bind_actions:

            def write_theme(group, identity):
                payload = {"entries": [overview_entry(entry) for entry in group]}

                def validate_paragraph(text, review_payload=payload):
                    paragraph = validate(text)
                    if "\n" in paragraph or len(paragraph) > 165:
                        raise ReportCheckFailed("summary_repeats_entry_detail", {})
                    lead = paragraph.split("。", 1)[0]
                    sources = _report_sources(group).values()
                    if any(
                        phase.search(lead) and not all(phase.search(source) for source in sources)
                        for phase in _SUMMARY_PHASES
                    ):
                        raise ReportCheckFailed("summary_unshared_phase", {})
                    return reviewed(paragraph, group, identity, review_payload)

                result = self._validated(
                    "summary_theme",
                    payload,
                    identity,
                    validate_paragraph,
                    None,
                    require_json=False,
                )
                if result:
                    return result

                compact = {
                    "entries": [
                        {
                            key: entry[key]
                            for key in ("title", "problem", "optimization", "body")
                            if key in entry
                        }
                        for entry in group
                    ]
                }

                def validate_compact(text):
                    reply = json.loads(text)
                    lead = reply.get("lead") if isinstance(reply, dict) else None
                    actions = reply.get("actions") if isinstance(reply, dict) else None
                    if (
                        not isinstance(lead, str)
                        or not 8 <= len(lead.strip()) <= 44
                        or not isinstance(actions, list)
                        or not 2 <= len(actions) <= len(group)
                        or not all(
                            isinstance(item, str) and 8 <= len(item.strip()) <= 54
                            for item in actions
                        )
                    ):
                        raise ReportCheckFailed("summary_repeats_entry_detail", {})
                    clauses = [item.strip().rstrip("。！？；") for item in [lead, *actions]]
                    paragraph = "。".join(clauses) + "。"
                    return validate_paragraph(paragraph, compact)

                return self._validated(
                    "summary_compact",
                    compact,
                    identity + ":compact",
                    validate_compact,
                    None,
                    require_json=True,
                )

            for index, group in enumerate(themes, 1):
                paragraph = write_theme(group, f"daily-summary:theme:{index}")
                if paragraph:
                    paragraphs.append(paragraph)
            if len(paragraphs) == len(themes):
                return "\n\n".join(paragraphs)
            if len(paragraphs) == 1:
                planned = {id(entry) for group in themes for entry in group}
                remaining = [entry for entry in entries if id(entry) not in planned]
                replacement = plan_themes(remaining, 1, "daily-summary:replacement-plan")
                if replacement and (
                    paragraph := write_theme(replacement[0], "daily-summary:replacement")
                ):
                    return "\n\n".join([*paragraphs, paragraph])

        # The planner reads the full day. Give the prose writer only the
        # representative actions on busy days, so it does not enumerate the ledger.
        drafting_entries = (
            [entry for group in reader_groups for entry in group]
            if bind_actions and len(entries) > 8
            else entries
        )
        payload = {"entries": [overview_entry(entry) for entry in drafting_entries]}
        if reader_groups:
            payload["themes"] = [[entry["title"] for entry in group] for group in reader_groups]

        def validate_overview(text):
            if bind_actions:
                reply = json.loads(text)
                paragraphs = reply.get("paragraphs") if isinstance(reply, dict) else None
                if not isinstance(paragraphs, list) or not all(
                    isinstance(p, str) for p in paragraphs
                ):
                    raise ReportCheckFailed("summary_repeats_entry_detail", {})
                paragraphs = [
                    " ".join(line.strip() for line in part.splitlines() if line.strip())
                    for paragraph in paragraphs
                    for part in re.split(r"\r?\n\s*\r?\n", paragraph.replace("\\n", "\n"))
                    if part.strip()
                ]
                if not 1 <= len(paragraphs) <= 2 or any(
                    "\n" in item or len(item) > 165 for item in paragraphs
                ):
                    raise ReportCheckFailed("summary_repeats_entry_detail", {})
                text = "\n\n".join(paragraphs)
            summary = validate(text)
            if themes and len(themes) == 2 and not re.search(r"\n\s*\n", summary):
                raise ReportCheckFailed("summary_missing_theme", {})
            return reviewed(summary, entries, "daily-summary", payload)

        return self._validated(
            "summary_single" if len(entries) == 1 else "summary",
            payload,
            "daily-summary",
            validate_overview,
            reader_fallback or fallback,
            require_json=bind_actions,
            instruction=(
                '\n只返回 JSON 对象 {"paragraphs":["第一段","第二段"]}。'
                "每段只讲一项共同问题和至多两个代表改动，用两句写完，段内不换行。"
                "每段目标八十到一百二十字，至多一百六十五字。只有一个主题时用一个元素。"
                if bind_actions
                else ""
            ),
        )

    def _bound_overview(self, entries, project, validate, fallback):
        from sage_vllm_daily.daily_report.overview import (
            EXAMPLE_BOUND_THEME_WRITE,
            STRUCTURED_OVERVIEW_WRITE,
            implementation_detail,
            structured_lead,
        )
        from sage_vllm_daily.daily_report.reader import paragraph as reader_paragraph

        catalog = {}
        for index, entry in enumerate(entries, 1):
            row = project(entry)
            row.pop("effects_and_limits", None)
            row.pop("method_excerpts", None)
            if entry.get("optimization") and not row.get("optimization"):
                row["optimization"] = entry["optimization"]
            catalog[f"s{index}"] = row
        payload = {"entries": catalog, "secondary_allowed": len(entries) > 1}
        retained = []
        retained_with_actions = []
        approved_paragraphs = {}
        approved_leads = {}
        checked_examples = set()
        attempted_slots = set()
        limited_repair = False
        split_themes = self.structured_overview or self.bound_theme_examples
        structure_note = (
            EXAMPLE_BOUND_THEME_WRITE
            if self.bound_theme_examples
            else STRUCTURED_OVERVIEW_WRITE
            if self.structured_overview
            else ""
        )

        def coverage(paragraphs):
            return (
                sum(p.get("lead_verified", True) for p in paragraphs),
                sum(len(p["examples"]) for p in paragraphs),
            )

        def review(text):
            nonlocal retained, retained_with_actions, limited_repair
            if payload.get("lead_only"):
                limited_repair = len(payload["entries"]) < len(catalog)
            reply = json.loads(text)
            if (
                payload.get("lead_only")
                and isinstance(reply, dict)
                and reply.keys() == {"first", "second"}
            ):
                for i, slot in enumerate(("first", "second"), 1):
                    if i in approved_paragraphs:
                        reply[slot] = {}
                    elif slot in payload["lead_only"] and isinstance(reply[slot], dict):
                        examples = payload["verified_examples"][slot]
                        reply[slot] = {
                            "lead": reply[slot].get("lead"),
                            "examples": examples,
                            "source_ids": [example["source_id"] for example in examples],
                            **(
                                {"lead_parts": reply[slot].get("lead_parts")}
                                if split_themes
                                else {}
                            ),
                        }
            if (
                not isinstance(reply, dict)
                or reply.keys() != {"first", "second"}
                or not isinstance(reply["first"], dict)
                or (
                    reply["second"] is not None
                    and (not payload["secondary_allowed"] or not isinstance(reply["second"], dict))
                )
            ):
                raise ReportCheckFailed("summary_missing_theme", {})
            rows = [reply["first"], reply["second"]]
            claims, scopes, paragraphs, part_owners = {}, {}, {}, {}
            used_examples = {
                example["source_id"]
                for paragraph in approved_paragraphs.values()
                for example in paragraph["examples"]
            }
            for i, row in enumerate(rows, 1):
                if i in approved_paragraphs or row is None:
                    continue
                lead = row.get("lead")
                actions = row.get("examples")
                theme = row.get("source_ids")
                if (
                    not isinstance(actions, list)
                    or not 1 <= len(actions) <= 2
                    or not isinstance(theme, list)
                    or not theme
                    or any(not isinstance(key, str) or key not in catalog for key in theme)
                    or len(set(theme)) != len(theme)
                ):
                    raise ReportCheckFailed("summary_repeats_entry_detail", {})
                parts = row.get("lead_parts") if split_themes else None
                action_refs = tuple(
                    action.get("source_id") if isinstance(action, dict) else None
                    for action in actions
                )
                repairing_example = False
                if i in approved_leads:
                    approved_lead, lead_sources, example_sources, approved_examples = (
                        approved_leads[i]
                    )
                    if set(theme) <= set(lead_sources):
                        if any(
                            not isinstance(ref, str) or ref not in theme for ref in action_refs
                        ) or len(set(action_refs)) != len(action_refs):
                            raise ReportCheckFailed("summary_source_fact_unconfirmed", {})
                        verified = {example["source_id"]: example for example in approved_examples}
                        replacements = [
                            action for action in actions if action["source_id"] not in verified
                        ]
                        if len(replacements) != 1:
                            raise ReportCheckFailed("summary_source_fact_unconfirmed", {})
                        # A two-example paragraph with a verified lead has one open example slot.
                        actions = [verified.get(ref, replacements[0]) for ref in example_sources]
                        lead, theme = approved_lead, lead_sources
                        repairing_example = True
                if parts is not None:
                    try:
                        lead, _ = structured_lead(lead, parts, action_refs)
                    except ValueError as error:
                        raise ReportCheckFailed("summary_source_fact_unconfirmed", {}) from error
                elif isinstance(lead, str):
                    lead = reader_paragraph(lead)
                if not isinstance(lead, str) or not 8 <= len(lead) <= 54:
                    raise ReportCheckFailed("summary_repeats_entry_detail", {})
                lead = lead.strip()
                owner = f"theme_{i}"
                if not split_themes:
                    claims[owner], scopes[owner] = lead, theme
                sentences, examples = [lead.strip()], []
                for action in actions:
                    source_id = action.get("source_id") if isinstance(action, dict) else None
                    sentence = action.get("text") if isinstance(action, dict) else None
                    if isinstance(sentence, str):
                        sentence = reader_paragraph(sentence)
                    if (
                        not isinstance(source_id, str)
                        or source_id not in theme
                        or source_id in used_examples
                        or not isinstance(sentence, str)
                        or len(sentence) < 10
                        or re.search(
                            r"^(?:前者|后者|这项|该项|该结果|这组结果|该测试|该验证|同一测试|同一服务|也)",
                            sentence.strip(),
                        )
                    ):
                        raise ReportCheckFailed("summary_source_fact_unconfirmed", {})
                    used_examples.add(source_id)
                    if (
                        len(sentence) > 80
                        or implementation_detail(sentence)
                        or sum(len(value) + 1 for value in [*sentences, sentence]) > 165
                    ):
                        continue
                    examples.append({"source_id": source_id, "text": sentence.strip()})
                    key = f"example_{i}_{len(examples)}"
                    claims[key], scopes[key] = sentence.strip(), [source_id]
                    sentences.append(sentence.strip())
                if not examples or (repairing_example and len(examples) != len(actions)):
                    raise ReportCheckFailed("summary_implementation_detail", {})
                theme_keys = [owner]
                if split_themes:
                    try:
                        _, lead_claims = structured_lead(
                            lead, parts, [e["source_id"] for e in examples]
                        )
                    except ValueError as error:
                        raise ReportCheckFailed("summary_source_fact_unconfirmed", {}) from error
                    theme_keys = []
                    for j, (source_id, text) in enumerate(lead_claims, 1):
                        key = f"{owner}_part_{j}"
                        claims[key], scopes[key] = text, [source_id]
                        part_owners[key] = i
                        theme_keys.append(key)
                paragraph = "。".join(sentence.rstrip("。！？；") for sentence in sentences) + "。"
                if len(paragraph) > 165 or "\n" in paragraph:
                    raise ReportCheckFailed("summary_repeats_entry_detail", {})
                paragraphs[i] = {
                    "text": paragraph,
                    "examples": examples,
                    "lead": lead,
                    "theme_keys": theme_keys,
                }
            attempted_slots.update(paragraphs)
            current = paragraphs | approved_paragraphs
            validate("\n\n".join(current[i]["text"] for i in sorted(current)))
            receipts = {
                key: scopes[key]
                for key, text in claims.items()
                if key.startswith("example_") and (scopes[key][0], text) in checked_examples
            }
            pending = {key: text for key, text in claims.items() if key not in receipts}
            findings = {}
            reused = set(receipts)
            relevant_sources = {ref for key in pending for ref in scopes[key]}
            sources = {
                ref: source
                for ref, source in _report_sources(entries).items()
                if ref in relevant_sources
            }
            checked_methods = {
                f"s{index}": {"text": entry["optimization"], "excerpts": entry["method_excerpts"]}
                for index, entry in enumerate(entries, 1)
                if f"s{index}" in relevant_sources and "method_excerpts" in entry
            }
            checked_fields = {
                f"s{index}": entry
                for index, entry in enumerate(entries, 1)
                if f"s{index}" in relevant_sources
            }
            approved = (
                self._fact_check(
                    "daily-summary:bound:facts",
                    pending,
                    sources,
                    source_notes={key: scopes[key] for key in pending},
                    prompt="summary_bound_review",
                    receipts=receipts,
                    findings=findings,
                    checked_overview_fields=checked_fields,
                    **({"checked_methods": checked_methods} if checked_methods else {}),
                )
                | reused
            )
            confirmed = {key for key in approved if set(receipts[key]) <= set(scopes[key])}
            checked_examples.update(
                (scopes[key][0], claims[key]) for key in confirmed if key.startswith("example_")
            )
            checked = dict(approved_paragraphs)
            action_only = {}
            complete = {}
            for i, paragraph in paragraphs.items():
                theme_keys = paragraph["theme_keys"]
                examples = [
                    example
                    for j, example in enumerate(paragraph["examples"], 1)
                    if f"example_{i}_{j}" in confirmed
                ]
                if not examples:
                    continue
                if not all(key in confirmed for key in theme_keys):
                    action_only[i] = {
                        "text": "。".join(e["text"].rstrip("。！？；") for e in examples) + "。",
                        "examples": examples,
                        "source_ids": [e["source_id"] for e in examples],
                        "lead_verified": False,
                    }
                    continue
                sentences = [paragraph["lead"], *(example["text"] for example in examples)]
                theme_sources = [source for key in theme_keys for source in receipts[key]]
                checked[i] = {
                    "text": "。".join(sentence.rstrip("。！？；") for sentence in sentences) + "。",
                    "examples": examples,
                    "source_ids": list(
                        dict.fromkeys([*theme_sources, *(e["source_id"] for e in examples)])
                    ),
                }
                if len(examples) == len(paragraph["examples"]):
                    complete[i] = checked[i]
                elif not split_themes:
                    approved_leads[i] = (
                        paragraph["lead"],
                        scopes[theme_keys[0]],
                        tuple(example["source_id"] for example in paragraph["examples"]),
                        examples,
                    )
            ordered = [checked[i] for i in sorted(checked)]
            if coverage(ordered) > coverage(retained):
                retained = ordered
            recoverable = action_only | checked
            recovered = [recoverable[i] for i in sorted(recoverable)]
            if coverage(recovered) > coverage(retained_with_actions):
                retained_with_actions = recovered
            if confirmed != claims.keys():
                approved_paragraphs.update(complete)
                payload["approved_paragraphs"] = {
                    ("first" if i == 1 else "second"): paragraph
                    for i, paragraph in approved_paragraphs.items()
                }
                payload["verified_examples"] = {
                    ("first" if i == 1 else "second"): paragraph["examples"]
                    for i, paragraph in recoverable.items()
                    if i not in approved_paragraphs
                }
                feedback = {}
                for key in (key for key in claims if key not in confirmed):
                    issue = findings.get(key, "仅按本句允许的正文条目核对对象和动作。")
                    if (owner := part_owners.get(key)) is None:
                        feedback[key] = {
                            "issue": issue,
                            "source_ids": scopes[key],
                            "draft": claims[key],
                        }
                        continue
                    row = feedback.setdefault(
                        f"theme_{owner}",
                        {
                            "issue": "",
                            "source_ids": [],
                            "draft": paragraphs[owner]["lead"],
                        },
                    )
                    row["issue"] = " ".join(filter(None, [row["issue"], issue]))
                    row["source_ids"].extend(scopes[key])
                payload["review_feedback"] = feedback
                if action_only and set(payload["review_feedback"]) == {
                    f"theme_{i}" for i in action_only
                }:
                    payload["lead_only"] = list(payload["verified_examples"])
                    refs = {
                        e["source_id"]
                        for examples in payload["verified_examples"].values()
                        for e in examples
                    }
                    payload["entries"] = {ref: row for ref, row in catalog.items() if ref in refs}
                    payload["review_feedback"] = {
                        key: {"issue": row["issue"]}
                        for key, row in payload["review_feedback"].items()
                    }
                raise ReportCheckFailed("summary_source_fact_unconfirmed", {})
            if (
                not ordered
                or not attempted_slots <= checked.keys()
                or coverage(ordered) < coverage(retained)
            ):
                raise ReportCheckFailed("summary_source_fact_unconfirmed", {})
            if 1 not in checked:
                ordered[0]["text"] = re.sub(
                    r"^(?:另一条主线|另一个方向|另一个重点|第二条主线)是",
                    "本日重点之一是",
                    ordered[0]["text"],
                )
            result = validate("\n\n".join(paragraph["text"] for paragraph in ordered))
            self.reader_summary_review = ordered
            return result

        result = self._validated(
            "summary_day",
            payload,
            "daily-summary:bound",
            review,
            None,
            require_json=True,
            instruction=(
                "\n优先归纳当天相近的具体工程问题，再选需要单独交代的重要改动。"
                "几个重要变化分属不同问题时，主题句可并列两项具体任务，各例子写各自做法。"
                "只有实际相同的开销、结果或适用范围才用“都”或“共同”概括。"
            )
            + structure_note,
        )
        if result is not None:
            return result
        if limited_repair:
            # Individually verified actions need not support a useful shared theme.
            # Keep complete paragraphs and let the remaining theme choose new examples.
            payload["entries"] = catalog
            payload.pop("lead_only", None)
            payload.pop("verified_examples", None)
            try:
                result = review(
                    self._generate(
                        "summary_day",
                        payload,
                        "daily-summary:bound:reselect",
                        require_json=True,
                        correction=(
                            "\n保留 approved_paragraphs 中已经核对的段落，只重新组织缺少主题的段落。"
                            "从全日条目另选能说明同一个具体开销或工程问题的做法。"
                            "用一句中文说清改动方向，各举例只写动作和省去的工作，内部名称留给正文。"
                            "已保留的段落用空对象占位，其他段落按原格式返回。"
                        )
                        + structure_note,
                    )
                )
            except (ValueError, HarnessError):
                pass
            else:
                self.fallbacks.pop()
                return result
        if coverage(retained_with_actions) > coverage(retained):
            retained = retained_with_actions
        if retained:
            retained[0]["text"] = re.sub(
                r"^(?:另一条主线|另一个方向|另一个重点|第二条主线)是",
                "本日重点之一是",
                retained[0]["text"],
            )
            result = validate("\n\n".join(paragraph["text"] for paragraph in retained))
            self.reader_summary_review = retained
            self.fallbacks[-1]["reason"] = (
                "summary_verified_actions"
                if any(not p.get("lead_verified", True) for p in retained)
                else "summary_verified_subset"
            )
            return result
        return fallback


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
                "reader_limit_context",
                "plain_chinese",
                "reader_entries",
                "reader_delivery",
                "reader_receipts",
                "brief_delivery",
                "report_layout",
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
            or not isinstance(responses.get("reader_delivery", {}), dict)
            or not isinstance(responses.get("reader_receipts", {}), dict)
            or not isinstance(responses.get("brief_delivery", {}), dict)
            or not isinstance(responses.get("report_layout", {}), dict)
            or type(responses.get("reader_view", False)) is not bool
            or type(responses.get("reader_limit_context", False)) is not bool
            or type(responses.get("plain_chinese", False)) is not bool
        ):
            raise ValueError(
                "replay requires daily-report-responses/0.3 with a plain summary string"
            )
        self.responses = responses
        self.reader_view = responses.get("reader_view", False)
        self.reader_limit_context = responses.get("reader_limit_context", False)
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

    def audit_reader_entry(self, card_id, fields, sources):
        from sage_vllm_daily.daily_report.reader import reader_source_hash
        from sage_vllm_daily.daily_report.reader_delivery import replay_reader_review

        record = self.responses["reader_delivery"][card_id]
        if record["draft_sha256"] != reader_source_hash(fields):
            raise ValueError("Reader review replay uses a different draft")
        final, receipt = record["final"], record["receipt"]
        replay_reader_review(receipt, final, sources)
        return final, receipt

    def group(self, chapter, cards):
        self.calls.append((chapter, [c["card_id"] for c in cards]))
        return GroupReply.model_validate(self.responses["groups"][chapter], strict=True)

    def summarize(self, entries):
        return self.responses["summary"]
