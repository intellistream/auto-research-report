"""Compose grounded report data, then render without inference or card access.

ReportProfile extends T2 policy without changing shared contracts. Provenance:
read word/document.xml and word/styles.xml in 性能优化日报_20261023/24/25/
25_优化定位图版/26.docx (2026-10-28). Style 3 is heading 1 (sections); style 4
is heading 2 (entries). The 23/24 samples group by repository; later samples
also group by optimization topic. Keep the requested repository sections and
normalize 论文与官方动态 to 论文与文章. 待核实 is a workflow addition.
No document files or document contents are needed at runtime.
"""

import html
import json
from datetime import date
from typing import Literal
from urllib.parse import quote

from pydantic import Field, model_validator

from sage_vllm_daily.contracts.report_sections import (
    SECTION_DEFINITIONS,
    SectionId,
    valid_section_verification,
)
from sage_vllm_daily.review.profile import ReportProfile as CardReportProfile
from sage_vllm_daily.schemas import (
    Contract,
    EvidenceCard,
    EvidenceCardV2,
    PaperEvent,
    PaperSubject,
    PullRequestSubject,
    ReviewIssue,
    card_paper,
    card_pull_request,
)

Card = EvidenceCard | EvidenceCardV2
SectionKey = (
    Literal["highlights", "process", "ascend", "upstream", "publications", "pending"] | SectionId
)


class SectionDefinition(Contract):
    key: SectionKey
    title: str
    purpose: str
    sample_heading: str | None = None


class ReportProfile(CardReportProfile):
    layout: Literal["legacy", "inference-v2"] = "legacy"
    sections: tuple[SectionDefinition, ...] = (
        SectionDefinition(
            key="highlights",
            title="本日重点",
            purpose="已放行条目的重点及排序理由",
            sample_heading="一 本日重点 / 一 本日归纳",
        ),
        SectionDefinition(
            key="ascend",
            title="vLLM-Ascend",
            purpose="Ascend 性能相关进展",
            sample_heading="二 vLLM Ascend 十七项性能相关进展",
        ),
        SectionDefinition(
            key="upstream",
            title="上游 vLLM",
            purpose="上游可借鉴进展，不推断 Ascend 收益",
            sample_heading="三 上游 vLLM 的十九项可借鉴进展",
        ),
        SectionDefinition(
            key="publications",
            title="论文与文章",
            purpose="论文、官方博客和技术文章",
            sample_heading="四 论文与官方动态",
        ),
        SectionDefinition(key="pending", title="待核实", purpose="未放行卡片及全部未解决问题"),
    )
    max_highlights: int = Field(default=3, ge=0)
    evidence_priority: tuple[str, ...] = (
        "end_to_end",
        "microbenchmark",
        "analytic_estimate",
        "correctness_only",
        "proposal",
        "none",
    )

    @classmethod
    def inference(cls, **kwargs) -> "ReportProfile":
        """Opt in to the fixed taxonomy and its mandatory card review policy."""
        return cls(
            layout="inference-v2",
            required_report_taxonomy="inference-v2",
            sections=(
                SectionDefinition(key="highlights", title="一 本日归纳", purpose="汇总接口"),
                SectionDefinition(
                    key="process", title="二 推理流程与优化位置", purpose="流程汇总接口"
                ),
                *(
                    SectionDefinition(key=key, title=title, purpose="确认栏目条目")
                    for key, title in SECTION_DEFINITIONS
                ),
            ),
            **kwargs,
        )

    @model_validator(mode="after")
    def check_layout(self):
        if self.layout == "inference-v2":
            expected = [("highlights", "一 本日归纳"), ("process", "二 推理流程与优化位置")]
            expected.extend(SECTION_DEFINITIONS)
            if self.required_report_taxonomy != self.layout:
                raise ValueError("inference layout requires matching taxonomy review policy")
            if [(s.key, s.title) for s in self.sections] != expected:
                raise ValueError("inference layout requires the fixed registry order and titles")
        elif len(self.sections) != 5 or {s.key for s in self.sections} != {
            "highlights",
            "ascend",
            "upstream",
            "publications",
            "pending",
        }:
            raise ValueError("ReportProfile must define each of the five sections exactly once")
        return self


class ReportEntry(Contract):
    card_id: str
    title: str
    source_url: str
    status: str
    body: str | None = None
    facts: dict[str, str] = Field(default_factory=dict)
    quotes: list[str] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)
    ranking_reason: str | None = None


class ReportSection(Contract):
    key: SectionKey
    title: str
    entries: list[ReportEntry] = Field(default_factory=list)


class StructuredReport(Contract):
    day: date
    synthetic: bool
    collection_complete: bool | None
    collection_notes: list[str] = Field(default_factory=list)
    notice: str
    total_cards: int
    relevant_cards: int
    sections: list[ReportSection]
    layout: Literal["legacy", "inference-v2"] = "legacy"
    pending_entries: list[ReportEntry] = Field(default_factory=list)
    event_chains: dict[str, list[str]] = Field(default_factory=dict)

    @property
    def report_id(self) -> str:
        return f"report:{self.day.isoformat()}"


def is_relevant(card: Card) -> bool:
    return card.analysis.relevant if isinstance(card, EvidenceCard) else card.relevant


def needs_verification(card: Card) -> bool:
    return card.review_status != "auto_passed" and (
        is_relevant(card) or card.review_status == "escalated"
    )


def relevance_counts(cards: list[Card], review_log: list[dict]) -> dict[str, int]:
    """Count initial exclusions, their confirmed subset, and recovered relevant cards."""
    initial = {}
    for record in review_log:
        before = record["before"]
        initial.setdefault(record["card_id"], before.get("analysis", before)["relevant"])
    excluded = [card for card in cards if not initial.get(card.card_id, is_relevant(card))]
    return {
        "irrelevant_cards": len(excluded),
        "confirmed_irrelevant_cards": sum(
            not is_relevant(card)
            and card.review_status == "auto_passed"
            and bool(card.review_history)
            for card in excluded
        ),
        "reclassified_relevant_cards": sum(is_relevant(card) for card in excluded),
    }


def card_section(card: Card, profile: ReportProfile | None = None) -> SectionKey:
    if profile is not None and profile.layout == "inference-v2":
        assignment = card.report_section
        if assignment is None or assignment.status != "confirmed" or assignment.section_id is None:
            raise ValueError("Report card requires confirmed classification")
        if assignment.taxonomy_version != profile.required_report_taxonomy:
            raise ValueError("Report classification taxonomy mismatch")
        if assignment.verification is not None and not valid_section_verification(card):
            raise ValueError("Report classification verification is stale")
        return assignment.section_id
    if isinstance(card, EvidenceCard):
        if card_paper(card) is not None:
            return "publications"
        repository = card.event.repository
    elif card.origin.kind == "github_pr":
        repository = card.origin.repository
    else:
        return "publications"
    return "ascend" if repository.endswith("/vllm-ascend") else "upstream"


def evidence_level(card: Card, profile: ReportProfile) -> str:
    if isinstance(card, EvidenceCard):
        return card.analysis.evidence_level
    levels = {measurement.level for measurement in card.measurements}
    return next((level for level in profile.evidence_priority if level in levels), "none")


def _pending_reasons(card: Card) -> list[str]:
    relevance_warning = ["不相关判定存疑"] if not is_relevant(card) else []
    if not card.review_history:
        return relevance_warning + ["未执行自动审查，不能作为已放行结论。"]
    verdict = card.review_history[-1]
    reasons = relevance_warning + ["升级原因：" + (verdict.escalate_reason or "未获放行")]
    for issue in verdict.issues:
        reason = (
            issue.search_hint
            or {
                "unsupported": "缺少支持证据或完整的结论审查",
                "overclaim": "结论超出证据的适用范围",
                "number_mismatch": "数字、单位或方向与证据不符",
                "condition_missing": "实验条件不完整",
                "evidence_gap": "缺少可定位的证据",
                "format": "必填字段或格式不符合要求",
            }[issue.issue_type]
        )
        reasons.append(
            f"{issue.issue_type} ({issue.severity})；claim：{issue.claim}；原因：{reason}"
        )
    return reasons


def _legacy_source_facts(card: EvidenceCard) -> dict[str, str]:
    event = card.event
    if isinstance(event, (PaperEvent, PaperSubject)):
        facts = {
            "arXiv": event.arxiv_id,
            "版本": event.version or "未固定",
            "抓取时间": event.observed_at.isoformat(),
        }
        if isinstance(event, PaperSubject):
            facts["当日事件"] = json.dumps(
                [
                    {
                        "event_id": activity.event_id,
                        "event_type": activity.event_type,
                        "occurred_at": activity.occurred_at.isoformat(),
                    }
                    for activity in event.activity_events
                ],
                ensure_ascii=False,
            )
        else:
            facts.update(
                事件=event.event_type,
                发生时间=event.occurred_at.isoformat(),
            )
        return facts
    facts = {
        "仓库": event.repository,
        "PR": f"#{event.pr_number}",
        "抓取时状态": event.status,
        "抓取时间": event.observed_at.isoformat(),
    }
    if not isinstance(event, PullRequestSubject):
        return {
            **facts,
            "事件": event.event_type,
            "发生时间": event.occurred_at.isoformat(),
        }
    patch = event.version.patch
    delivered = (
        next((item for item in card.evidence_items if item.item_id == patch.material_id), None)
        if patch is not None
        else None
    )
    return {
        **facts,
        "当日事件": json.dumps(
            [
                {
                    "event_id": activity.event_id,
                    "event_type": activity.event_type,
                    "occurred_at": activity.occurred_at.isoformat(),
                    "locator": activity.locator,
                    "version_relation": activity.version_relation,
                }
                for activity in event.activity_events
            ],
            ensure_ascii=False,
        ),
        "分析版本": f"{event.version.base_sha}..{event.version.head_sha}",
        "版本选择": event.version.selection,
        "Patch覆盖": (
            json.dumps(patch.model_dump(mode="json"), ensure_ascii=False)
            if patch is not None
            else "未归档可用 patch；仅声明观察版本"
        ),
        "Patch交付": (
            "未归档"
            if patch is None
            else "未进入本卡证据"
            if delivered is None
            else "预算截断前缀"
            if delivered.truncated
            else "已交付归档 API 片段"
        ),
    }


def entry_from_card(card: Card, *, highlight: bool, profile: ReportProfile) -> ReportEntry:
    """Verbatim projection; full limitations prevent selective overclaim."""
    legacy = isinstance(card, EvidenceCard)
    if legacy and card.report_content is not None:
        card = EvidenceCard.model_validate(card.model_dump(mode="json"))
    entry = ReportEntry(
        card_id=card.card_id,
        title=card.event.title if legacy else card.title,
        source_url=str(card.event.url if legacy else card.origin.url),
        status=card.review_status,
    )
    source_facts = _legacy_source_facts(card) if legacy else {}
    if card.review_status != "auto_passed":
        entry.unresolved = _pending_reasons(card)
        entry.facts = {**source_facts, "审查轮数": str(len(card.review_history))}
        if not legacy:
            entry.unresolved.extend(card.unknowns)
        return entry
    if legacy:
        analysis = card.analysis
        entry.facts = {
            **source_facts,
            "问题": analysis.problem,
            "机制": analysis.mechanism,
            "证据等级": analysis.evidence_level,
            "性能证据": analysis.performance_summary or "未提供可引用的性能数据",
            "限制": "；".join(analysis.limitations) or "未记录；请人工检查",
            "分析方式": card.analysis_source,
        }
        entry.quotes = list(analysis.evidence_quotes)
        if card.report_content is not None:
            entry.body = card.report_content.text
            # Report prose comes from the accepted assembly, not a second copy of
            # the older analysis paragraphs. Analysis remains on Card for joining.
            for key in ("问题", "机制", "性能证据", "限制"):
                entry.facts.pop(key)
    else:
        entry.facts = {
            "事件": card.event.kind,
            "发生时间": card.event.time.model_dump_json(),
            "时间说明": card.event.date_note,
            "抓取时间": card.observed_at.isoformat(),
            "证据时效": card.evidence_temporality,
            "问题": card.problem.text,
            "机制": "；".join(claim.text for claim in card.mechanism),
            "性能证据": "；".join(claim.text for claim in card.effects)
            or card.no_measurement_reason
            or "参见测量及条件",
            # Keep scope, units, attribution, conditions and limitations together.
            "测量及条件": json.dumps(
                [m.model_dump(mode="json") for m in card.measurements], ensure_ascii=False
            ),
            "限制": "；".join(card.limitations) or "未记录；请人工检查",
            "未知项": "；".join(card.unknowns) or "未记录",
        }
        if card.origin.kind == "github_pr":
            entry.facts["仓库"] = card.origin.repository
            entry.facts["抓取时状态"] = card.origin.status_observed
        entry.quotes = [span.quote for span in card.evidence]
    if highlight:
        entry.ranking_reason = (
            f"按证据等级 {evidence_level(card, profile)} 优先；同级按 card_id 排序，"
            "不代表跨项目性能收益排名。"
        )
    return entry


def compose_report(
    day: date,
    cards: list[Card],
    *,
    synthetic: bool,
    collection_complete: bool | None = None,
    collection_notes: list[str] | None = None,
    profile: ReportProfile | None = None,
) -> StructuredReport:
    profile = profile or ReportProfile()
    profile = ReportProfile.model_validate(profile.model_dump())
    if profile.layout == "inference-v2":
        return _compose_inference(
            day,
            cards,
            synthetic=synthetic,
            collection_complete=collection_complete,
            collection_notes=collection_notes,
            profile=profile,
        )
    if len({card.card_id for card in cards}) != len(cards):
        raise ValueError("Duplicate report card IDs")
    relevant = [card for card in cards if is_relevant(card)]
    pending = [card for card in cards if needs_verification(card)]
    passed = [card for card in relevant if card.review_status == "auto_passed"]
    rank = {level: index for index, level in enumerate(profile.evidence_priority)}
    passed.sort(key=lambda card: (rank.get(evidence_level(card, profile), len(rank)), card.card_id))
    if collection_complete is False:
        notice = "采集失败或不完整；不能判断今日是否无更新。"
    elif not relevant and pending:
        notice = "不相关判定存疑，条目列入待核实；不能判断今日是否无更新。"
    elif not relevant and collection_complete is True:
        notice = "今日无更新（仅指本次已完成采集的输入范围内，未筛选到性能相关条目）。"
    elif not relevant:
        notice = "采集完整性未知；当前输入无性能相关条目，不能判断今日是否无更新。"
    elif not passed:
        notice = "相关条目尚未放行，全部列入待核实；不代表今日无更新。"
    else:
        notice = "正文仅采用自动审查放行卡片；仍待人工审核。"
    sections = [ReportSection(key=s.key, title=s.title) for s in profile.sections]
    by_key = {section.key: section for section in sections}
    for card in passed:
        by_key[card_section(card)].entries.append(
            entry_from_card(card, highlight=False, profile=profile)
        )
    by_key["highlights"].entries = [
        entry_from_card(card, highlight=True, profile=profile)
        for card in passed[: profile.max_highlights]
    ]
    by_key["pending"].entries = [
        entry_from_card(card, highlight=False, profile=profile)
        for card in sorted(pending, key=lambda card: card.card_id)
    ]
    return StructuredReport(
        day=day,
        synthetic=synthetic,
        collection_complete=collection_complete,
        collection_notes=list(collection_notes or []),
        notice=notice,
        total_cards=len(cards),
        relevant_cards=len(relevant),
        sections=sections,
    )


def _event_recency(card: Card) -> tuple[float, float, str]:
    """Newest event wins; observation time and ID break ties deterministically."""
    if isinstance(card, EvidenceCard):
        return card.event.occurred_at.timestamp(), card.event.observed_at.timestamp(), card.card_id
    # V2 may have only a date/unknown time. Use observation time in that case;
    # precise event timestamps retain the same ordering as V1 cards.
    occurred = card.event.time.timestamp or card.observed_at
    return occurred.timestamp(), card.observed_at.timestamp(), card.card_id


def _compose_inference(day, cards, *, synthetic, collection_complete, collection_notes, profile):
    if len({card.card_id for card in cards}) != len(cards):
        raise ValueError("Duplicate report card IDs")
    # Revalidate to reject mutated assignments, foreign citations and PR->papers.
    cards = [type(card).model_validate(card.model_dump()) for card in cards]
    sections = [ReportSection(key=s.key, title=s.title) for s in profile.sections]
    by_key = {s.key: s for s in sections}
    groups = {}
    pending = []
    event_chains = {}
    relevant = [card for card in cards if is_relevant(card)]
    for card in cards:
        if is_relevant(card):
            identity = card_pull_request(card) or ("card", card.card_id)
            groups.setdefault(identity, []).append(card)
        elif needs_verification(card):
            pending.append(entry_from_card(card, highlight=False, profile=profile))
    for group in groups.values():
        reasons = []
        if any(card.review_status != "auto_passed" for card in group):
            reasons.append("同一来源事件链仍有未放行卡片。")
        assignments = [card.report_section for card in group]
        if any(
            a is not None and a.taxonomy_version != profile.required_report_taxonomy
            for a in assignments
        ):
            reasons.append("一级分类协议与报告要求不匹配。")
        if any(a is None or a.status != "confirmed" for a in assignments):
            reasons.append("报告栏目缺失或尚未确认。")
        if any(
            a is not None and a.verification is not None and not valid_section_verification(c)
            for c, a in zip(group, assignments, strict=True)
        ):
            reasons.append("栏目复核记录与当前内容不一致。")
        if len({a.section_id for a in assignments if a is not None and a.section_id}) > 1:
            reasons.append("同一 PR 的事件存在栏目冲突，需重新审查。")
        selected = max(group, key=_event_recency)
        event_chains[selected.card_id] = [c.card_id for c in sorted(group, key=_event_recency)]
        if reasons:
            for card in sorted(group, key=lambda c: c.card_id):
                entry = entry_from_card(card, highlight=False, profile=profile)
                entry.body = None
                entry.facts = {}
                entry.quotes = []
                entry.unresolved.extend(reasons)
                pending.append(entry)
            continue
        by_key[card_section(selected, profile)].entries.append(
            entry_from_card(selected, highlight=False, profile=profile)
        )
    for section in sections:
        section.entries.sort(key=lambda entry: entry.card_id)
    notice = "正文仅采用自动审查且栏目确认的卡片；仍待人工审核。"
    if pending:
        notice = f"待处理卡片 {len(pending)} 张；栏目或卡片审查未解决，报告不能正式放行。"
    elif collection_complete is False:
        notice = "采集失败或不完整；不能判断今日是否无更新。"
    elif not relevant:
        notice = (
            "今日无更新（仅指本次已完成采集的输入范围内）。"
            if collection_complete
            else "采集完整性未知；不能判断今日是否无更新。"
        )
    return StructuredReport(
        day=day,
        synthetic=synthetic,
        collection_complete=collection_complete,
        collection_notes=list(collection_notes or []),
        notice=notice,
        total_cards=len(cards),
        relevant_cards=len(relevant),
        sections=sections,
        layout=profile.layout,
        pending_entries=sorted(pending, key=lambda e: e.card_id),
        event_chains=event_chains,
    )


def plain(value: str) -> str:
    value = html.escape(value).replace("\n", " ").replace("\r", " ")
    for char in ("\\", "*", "_", "[", "]", "`", "#"):
        value = value.replace(char, "\\" + char)
    return value


def render_structured_report(
    report: StructuredReport,
    *,
    escalated: bool = False,
    issues: list[ReviewIssue] | None = None,
    escalate_reason: str | None = None,
) -> str:
    """Template only: no selection, composition, review, or access to cards."""
    prefix = ("【报告审查升级：需人工处理】" if escalated else "") + (
        "【合成样例】" if report.synthetic else ""
    )
    lines = [
        f"# {prefix}vLLM / vLLM-Ascend 性能情报日报 · {report.day.isoformat()}",
        "",
        "> 待人工审核。作者报告、模型分析均不代表本项目已复现实验。",
        "",
        "统计时间：北京时间当日 00:00（含）至次日 00:00（不含）。",
        "来源：输入快照；本次运行未自动核验外部来源的采集完整性。",
        "PR 状态按快照抓取时记录，可能晚于统计截止时间。",
        "",
        plain(report.notice),
        "",
    ]
    if report.synthetic:
        lines += ["**所有条目都是合成测试材料，不是真实 PR 或真实性能结果。**", ""]
    if escalated:
        lines += [
            "**报告未获自动放行；以下为卡片原文投影，待人工处理报告问题。**",
            f"- 升级原因：{plain(escalate_reason or '未获放行')}",
        ]
        lines += [f"- 报告问题：{plain(issue.claim)}" for issue in issues or []]
        lines.append("")
    lines += [f"- 采集说明：{plain(note)}" for note in report.collection_notes]
    for section in report.sections:
        lines += [f"## {plain(section.title)}", ""]
        if not section.entries:
            lines += ["本栏无条目。", ""]
        for entry in section.entries:
            url = quote(entry.source_url, safe=":/?&=%#@+~,;")
            lines += [
                f"### {plain(entry.title)}",
                "",
                f"- card_id：{plain(entry.card_id)}",
                f"- 来源：[原始条目](<{url}>)",
                f"- 审核状态：{plain(entry.status)}",
            ]
            if entry.ranking_reason:
                lines.append(f"- 重点排序理由：{plain(entry.ranking_reason)}")
            lines += [f"- {plain(key)}：{plain(value)}" for key, value in entry.facts.items()]
            if entry.body is not None:
                lines.append("")
                for paragraph in entry.body.split("\n\n"):
                    lines += [plain(paragraph), ""]
            lines += [f"- {plain(reason)}" for reason in entry.unresolved]
            if entry.quotes:
                lines += ["", "原文证据：", ""]
                for value in entry.quotes:
                    lines += [f"> {plain(value)}", ""]
            lines.append("")
    lines += [f"输入窗口内事件：{report.total_cards}；筛选保留：{report.relevant_cards}。", ""]
    return "\n".join(lines)


def render_report(day: date, cards: list[Card], *, synthetic: bool) -> str:
    """Compatibility wrapper; pipeline uses the two explicit stages instead."""
    return render_structured_report(compose_report(day, cards, synthetic=synthetic))
