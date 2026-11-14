"""Program owns chapter boundaries, ordering, numbering, and reference checks."""

import re
import unicodedata
from collections import Counter

from sage_vllm_daily.contracts.daily_report import (
    DailyChapter,
    DailyEntry,
    DailyGroup,
    DailyReport,
    validate_chapter_summary,
)
from sage_vllm_daily.daily_report.adapter import adapt_cards

CHAPTERS = {
    "startup": "三 服务启动与模型准备",
    "scheduling": "四 请求接入与调度",
    "prefill": "五 Prefill 输入上下文处理",
    "pd_transfer": "六 P/D 分离部署的缓存交接",
    "decode": "七 Decode 常规生成",
    "speculative": "八 推测解码",
    "output_return": "九 输出返回与状态更新",
    "resource_reclaim": "十 资源回收与缓存保留",
    "papers": "十一 论文",
}
NODE_CHAPTER = {k: k for k in CHAPTERS if k != "papers"}
PREFIX = {"ascend": "A", "upstream": "V", "paper": "P"}
GROUP_FALLBACK_INTRO = "本章组稿生成待核查，以下按原卡片保留本次已收录条目。"
GROUP_FALLBACK_TITLE = "已收录更新（分组待核查）"


class ReportCheckFailed(ValueError):
    """Safe program-owned diagnostics; never a semantic Card verdict."""

    def __init__(self, code, details):
        self.code, self.details = code, details
        super().__init__(code)


def has_chapter_intro(text):
    """Whether an existing intro can be displayed; never promote a fallback notice."""
    return (
        isinstance(text, str)
        and bool(text.strip())
        and text.strip()
        not in {
            GROUP_FALLBACK_INTRO,
            "本章条目按下列主题展开，具体事实见各条正文。",
        }
    )


def normalized_title(title):
    return " ".join(unicodedata.normalize("NFKC", title).split()).casefold()


def validate_groups(reply, card_ids):
    expected = set(card_ids)
    members = [i for g in reply.groups for i in g.card_ids]
    if set(members) != expected or any(n != 1 for n in Counter(members).values()):
        raise ReportCheckFailed(
            "group_members_not_exact_partition",
            {
                "missing_card_ids": sorted(expected - set(members)),
                "unknown_card_ids": sorted(set(members) - expected),
                "duplicate_card_ids": sorted(i for i, n in Counter(members).items() if n > 1),
            },
        )
    titles = [normalized_title(g.title) for g in reply.groups]
    if len(set(titles)) != len(titles):
        raise ValueError("duplicate normalized group titles")
    for g in reply.groups:
        if re.search(
            r"[\r\n#*`]|^\s*(?:[（(][一二三四五六七八九十0-9]+[)）]|[一二三四五六七八九十0-9]+[、.]\s*|[-+>]\s+)",
            g.title,
        ):
            raise ValueError("group title must not contain Markdown or numbering")
    rank = {card_id: i for i, card_id in enumerate(card_ids)}
    groups = [
        g.model_copy(update={"card_ids": sorted(g.card_ids, key=rank.__getitem__)})
        for g in reply.groups
    ]
    return sorted(groups, key=lambda g: rank[g.card_ids[0]])


def validate_summary(summary):
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("summary must be a nonempty complete body string")
    if (
        summary.lstrip().startswith(("{", "["))
        or "```" in summary
        or re.search(r"(?m)^\s*#{1,6}\s", summary)
    ):
        raise ValueError("summary must be plain prose without JSON, heading, or code fence")


def validate_intro(intro):
    validate_summary(intro)
    if "\n" in intro or "\r" in intro:
        raise ValueError("chapter introduction must be one plain paragraph")


def prose_payload(content):
    if content.body is not None:
        return {"body": content.body}
    return {k: getattr(content, k) for k in ("problem", "optimization", "effects_and_limits")}


def assemble(batch, generator, *, checkpoint=None, reader_mode=False, summary_methods=None):
    from sage_vllm_daily.daily_report.titles import prepare_batch

    batch = prepare_batch(batch, getattr(generator, "polish_title", None))
    cards = adapt_cards(batch)
    by_id = {c.card_id: c for c in cards}
    counts = Counter()
    numbers, chapters, replies = {}, [], {}
    for key, title in CHAPTERS.items():
        current = [c for c in cards if c.content.chapter == key]
        intro = ""
        chapter_summary = None
        if not current:
            groups = []
        else:
            payload = [
                {
                    "card_id": c.card_id,
                    "work_id": c.work_id,
                    "title": c.content.title_zh,
                    "source_links": [link.model_dump() for link in c.content.source_links],
                    **prose_payload(c.content),
                    **(
                        {"needs_review": True, "reader_checked": c.content.reader_checked}
                        if c.needs_review
                        else {}
                    ),
                }
                for c in current
            ]
            if checkpoint:
                checkpoint("phase", ("intro:" if key == "papers" else "group:") + key)
            reply = generator.group(key, payload)
            validate_intro(reply.intro)
            intro = reply.intro
            chapter_summary = reply.chapter_summary
            if key == "papers":
                # Papers need a daily introduction, but retain direct P entries.
                from sage_vllm_daily.contracts.daily_report import Group

                if reply.groups:
                    raise ValueError("paper introduction must not create subgroups")
                groups = [Group(title="论文", card_ids=[c.card_id for c in current])]
            else:
                groups = validate_groups(reply, [card.card_id for card in current])
            replies[key] = {
                **reply.model_dump(exclude_none=True),
                "groups": [g.model_dump() for g in groups],
            }
            if key == "papers":
                replies[key]["groups"] = []
            if checkpoint:
                checkpoint("groups", replies)
        rendered_groups = []
        for group in groups:
            entries = []
            for card_id in group.card_ids:
                card = by_id[card_id]
                prefix = PREFIX[card.source_type]
                counts[prefix] += 1
                numbers[card_id] = prefix + str(counts[prefix])
                entries.append(DailyEntry(number=numbers[card_id], card=card))
            rendered_groups.append(DailyGroup(title=group.title, entries=entries))
        chapters.append(
            DailyChapter(
                key=key,
                title=title,
                groups=rendered_groups,
                intro=intro,
                chapter_summary=chapter_summary,
            )
        )
    entries = [e for chapter in chapters for group in chapter.groups for e in group.entries]
    summary = ""
    if entries:
        if checkpoint:
            checkpoint("phase", "summary")
        inputs = [
            {
                "chapter": chapter.title,
                "title": e.card.content.title_zh,
                **prose_payload(e.card.content),
                **((summary_methods or {}).get(e.card.card_id, {}) if reader_mode else {}),
            }
            for chapter in chapters
            for group in chapter.groups
            for e in group.entries
        ]
        summarize = (
            getattr(generator, "summarize_reader", generator.summarize)
            if reader_mode
            else generator.summarize
        )
        summary = summarize(inputs)
        from sage_vllm_daily.daily_report.reader import PLACEHOLDER, compact_overview_source

        if not summary or PLACEHOLDER.search(summary):
            if getattr(generator, "reader_projection", False):
                raise ReportCheckFailed("reader_summary_unconfirmed", {})
            summary = compact_overview_source(inputs)
        validate_summary(summary)
        if checkpoint:
            checkpoint("summary", summary)
    diagram = {node: [] for node in NODE_CHAPTER}
    for entry in entries:
        for node in entry.card.content.diagram_nodes:
            diagram[node].append(entry.number)
    report = DailyReport(
        day=batch.day,
        synthetic=batch.synthetic,
        coverage_notice=batch.coverage_notice,
        summary=summary,
        chapters=chapters,
        numbers=numbers,
        diagram_numbers=diagram,
    )
    summarize_front_matter = getattr(generator, "summarize_front_matter", None)
    if (
        entries
        and getattr(generator, "require_chapter_summaries", False)
        and summarize_front_matter is not None
    ):
        from sage_vllm_daily.contracts.daily_report import FrontMatterSummaries
        from sage_vllm_daily.daily_report.render import front_matter_sources

        if checkpoint:
            checkpoint("phase", "front_matter_summaries")
        front = FrontMatterSummaries.model_validate(
            summarize_front_matter(front_matter_sources(report)), strict=True
        )
        report.overview_chapter_summary = front.overview_chapter_summary
        report.flow_chapter_summary = front.flow_chapter_summary
        if checkpoint:
            checkpoint("front_matter_summaries", front.model_dump())
    validate_report(report, cards)
    return report


def validate_report(report, cards):
    if [(c.key, c.title) for c in report.chapters] != list(CHAPTERS.items()):
        raise ValueError("chapter template mismatch")
    for chapter in report.chapters:
        if any(not g.entries for g in chapter.groups):
            raise ValueError("empty report group")
        first_keys = [g.entries[0].card.work_id for g in chapter.groups]
        if first_keys != sorted(first_keys):
            raise ValueError("report group order mismatch")
        for group in chapter.groups:
            keys = [e.card.work_id for e in group.entries]
            if keys != sorted(keys):
                raise ValueError("report member order mismatch")
    entries = [(ch, e) for ch in report.chapters for g in ch.groups for e in g.entries]
    actual = [e.card.card_id for _, e in entries]
    if Counter(actual) != Counter(c.card_id for c in cards):
        raise ValueError("report coverage mismatch")
    originals = {c.card_id: c for c in cards}
    counts = Counter()
    expected_numbers = {}
    expected_diagram = {node: [] for node in NODE_CHAPTER}
    for chapter, entry in entries:
        card = entry.card
        if card != originals[card.card_id] or chapter.key != card.content.chapter:
            raise ValueError("original text, sources, or chapter changed")
        expected_nodes = [] if card.source_type == "paper" else [card.content.chapter]
        if card.content.diagram_nodes != expected_nodes:
            raise ValueError("current report requires a unique chapter diagram location")
        if card.content.title_status is None or card.content.original_title is None:
            raise ValueError("current report requires explicit title completion status")
        prefix = PREFIX[card.source_type]
        counts[prefix] += 1
        if entry.number != prefix + str(counts[prefix]):
            raise ValueError("display numbering mismatch")
        expected_numbers[card.card_id] = entry.number
        for node in card.content.diagram_nodes:
            expected_diagram[node].append(entry.number)
    if report.numbers != expected_numbers or report.diagram_numbers != expected_diagram:
        raise ValueError("number or diagram mapping mismatch")
    for text in (report.overview_chapter_summary, report.flow_chapter_summary):
        if text is not None:
            validate_chapter_summary(text)
    for chapter in report.chapters:
        if chapter.groups:
            validate_intro(chapter.intro)
            if chapter.chapter_summary is not None:
                validate_chapter_summary(chapter.chapter_summary)
        elif chapter.intro or chapter.chapter_summary is not None:
            raise ValueError("empty chapter must not invent an introduction or problem summary")
    if cards:
        validate_summary(report.summary)
    elif report.summary or any((report.overview_chapter_summary, report.flow_chapter_summary)):
        raise ValueError("empty report must not invent a summary")
