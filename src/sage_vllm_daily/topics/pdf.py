"""Typeset the PR-first research report as a linked Chinese PDF."""

import os
from pathlib import Path
from xml.sax.saxutils import escape

from sage_vllm_daily.topics.reports import (
    _http_url,
    query_evidence_groups,
    query_gap_notice,
    reader_analysis,
    reader_excerpt,
    reader_gaps,
    reader_inventory_reason,
    reader_metadata,
    reader_paper_coverage,
    reader_paper_details,
    reader_pr_coverage,
    reader_pr_entries,
    reader_pr_groups,
    reader_sources,
)


def render_pdf(report, path, font_path=None):
    """Render the same reader content as HTML using an embedded CJK font."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate

    font_path = font_path or os.environ.get("TOPIC_PDF_FONT")
    if not font_path:
        font_path = next(
            (
                candidate
                for candidate in (
                    "C:/Windows/Fonts/simhei.ttf",
                    "/usr/share/fonts/truetype/arphic/uming.ttc",
                    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
                )
                if Path(candidate).is_file()
            ),
            None,
        )
    if not font_path or not Path(font_path).is_file():
        raise ValueError("Chinese PDF font missing; set TOPIC_PDF_FONT to a CJK TrueType font")
    font = "TopicCJK"
    pdfmetrics.registerFont(TTFont(font, str(font_path)))
    ink = colors.HexColor("#203b33")
    green = colors.HexColor("#23684f")
    muted = colors.HexColor("#61746c")
    body = ParagraphStyle(
        "ReaderBody",
        fontName=font,
        fontSize=10,
        leading=16,
        textColor=ink,
        spaceAfter=8,
        wordWrap="CJK",
    )
    styles = {
        "body": body,
        "title": ParagraphStyle(
            "ReaderTitle",
            parent=body,
            fontSize=21,
            leading=29,
            spaceAfter=12,
        ),
        "heading": ParagraphStyle(
            "ReaderHeading",
            parent=body,
            fontSize=14,
            leading=21,
            spaceBefore=16,
            spaceAfter=10,
            textColor=green,
            keepWithNext=True,
        ),
        "entry": ParagraphStyle(
            "ReaderEntry",
            parent=body,
            fontSize=11,
            leading=17,
            spaceBefore=12,
            spaceAfter=4,
            textColor=green,
            keepWithNext=True,
        ),
        "meta": ParagraphStyle(
            "ReaderMeta",
            parent=body,
            fontSize=8,
            leading=12,
            textColor=muted,
            spaceAfter=8,
        ),
    }
    styles["metaLead"] = ParagraphStyle("ReaderMetaLead", parent=styles["meta"], keepWithNext=True)

    def p(text, style="body"):
        return Paragraph(escape(str(text)).replace("\n", "<br/>"), styles[style])

    def linked_title(url, title):
        _http_url(url)
        url = escape(url, {'"': "&quot;"})
        return Paragraph(
            f'<link href="{url}" color="#23684f">{escape(title)}</link>',
            styles["entry"],
        )

    sources = reader_sources(report)

    def evidence_links(ids):
        links = []
        for source_id in ids:
            source = sources.get(source_id)
            if source is None:
                continue
            _http_url(source["url"])
            title = source.get("title", source_id)
            if "number" in source:
                title = f"{source['repository']} #{source['number']}"
            url = escape(source["url"], {'"': "&quot;"})
            links.append(f'<link href="{url}" color="#23684f">{escape(title)}</link>')
        return Paragraph(" · ".join(links), styles["meta"]) if links else None

    story = [
        p(report["title"], "title"),
        p(reader_metadata(report), "meta"),
        HRFlowable(width="100%", thickness=1, color=colors.HexColor("#c5d8cb")),
    ]
    analysis = reader_analysis(report)
    if analysis:
        story.append(p("研究综合", "heading"))
        if analysis["notice"]:
            story.append(p(analysis["notice"], "meta"))
        if analysis["abstract"]:
            story.append(p(analysis["abstract"]))
        if analysis["questions"]:
            story.append(p("本次关注的问题", "entry"))
            story.extend(
                p(f"{index}. {question}") for index, question in enumerate(analysis["questions"], 1)
            )
        for section in analysis["sections"]:
            story.append(p(section["title"], "entry"))
            story.extend(p(paragraph) for paragraph in section["paragraphs"] if paragraph.strip())
            links = evidence_links(section["sourceIds"])
            if links is not None:
                story.append(links)
        if analysis["taxonomy"]:
            story.append(p("机制比较", "heading"))
            for comparison in analysis["taxonomy"]:
                story.append(p(comparison["problem"], "entry"))
                story.append(p(f"方法与借鉴　{comparison['approach']}"))
                story.append(p(f"代价与适用条件　{comparison['tradeoff']}"))
                links = evidence_links(comparison["sourceIds"])
                if links is not None:
                    story.append(links)
    story.append(p("PR 进展", "heading"))
    entries = reader_pr_entries(report)
    groups = reader_pr_groups(report)
    if groups is None:
        summarized = [row for row in entries if row[2].get("status") == "reviewed"]
        candidates = [row for row in entries if row[2].get("status") != "reviewed"]
    else:
        summarized = groups["direct"]
        candidates = []
        story.append(p(reader_pr_coverage(groups), "meta"))
        story.append(p("统计范围为本次检索返回的 PR 候选。", "meta"))
    if not entries:
        story.append(p("本次检索范围内没有可展示的 PR。"))
    for source, metadata, progress in summarized:
        story.extend(
            [
                linked_title(source["url"], progress.get("title") or source["title"]),
                p(metadata, "metaLead"),
            ]
        )
        if groups is not None and progress.get("status") != "reviewed":
            story.append(p("直接相关 · 三段总结待完成，需人工核查。", "metaLead"))
        for field, label in (
            ("problem", "问题"),
            ("optimization", "优化方法"),
            ("effects_and_limits", "效果与边界"),
        ):
            text = progress.get(field) or "本次尚未形成该项总结。"
            story.append(p(f"{label}　{text}"))
    if groups is not None:
        for relevance, title in (
            ("pending", "待筛选 PR"),
            ("related", "相关背景 PR"),
            ("excluded", "已排除 PR"),
        ):
            inventory = groups[relevance]
            if not inventory:
                continue
            story.append(p(f"{title}（{len(inventory)} 条）", "heading"))
            for source, metadata, progress in inventory:
                story.append(linked_title(source["url"], source["title"]))
                story.append(p(metadata, "metaLead"))
                story.append(p(reader_inventory_reason(progress, relevance)))
    if candidates and summarized:
        story.append(p("其他近期 PR", "heading"))
        story.append(p("以下为检索线索，相关性与优化结论待核查。", "meta"))
    elif candidates:
        story.append(p("以下为已找到的 PR 材料，具体优化结论待核查。", "meta"))
    for source, metadata, progress in candidates:
        excerpt = "" if summarized else progress.get("optimization") or source.get("summary", "")
        story.append(linked_title(source["url"], source["title"]))
        story.append(p(metadata, "metaLead" if excerpt else "meta"))
        if excerpt:
            story.append(p(reader_excerpt(excerpt)))
    story.append(p("相关论文", "heading"))
    story.extend(p(line, "meta") for line in reader_paper_coverage(report))
    for key, heading, items, empty in query_evidence_groups(report):
        if key == "pull-requests":
            continue
        story.append(p(heading, "entry"))
        if not items:
            story.append(p(empty))
        for paper, metadata in items:
            details = reader_paper_details(paper)
            story.extend(
                [
                    linked_title(paper["url"], paper["title"]),
                    p(metadata, "metaLead"),
                    p(details["status"], "metaLead"),
                ]
            )
            if details["fullTextUrl"]:
                story.append(linked_title(details["fullTextUrl"], "打开全文"))
            if details["summary"]:
                story.append(p("论文摘要　" + details["summary"]))
            for label, text in details["rows"]:
                story.append(p(label + "　" + text))
            if details["visualLimitations"]:
                story.append(p(details["visualLimitations"], "meta"))
    story.append(p("Research Gap", "heading"))
    gaps = reader_gaps(report)
    if not gaps:
        story.append(p(query_gap_notice(report)))
    for gap in gaps:
        story.append(p(gap["title"], "entry"))
        story.append(p("本次证据范围内的待验证问题", "metaLead"))
        for field, label in (
            ("observation", "已有证据"),
            ("question", "待验证问题"),
            ("validation", "验证方案"),
        ):
            story.append(p(f"{label}　{gap[field]}"))
        links = evidence_links(gap.get("sourceIds", []))
        if links is not None:
            story.append(links)

    version = report.get("version", "")[:12]

    def footer(canvas, document):
        width, _height = A4
        canvas.saveState()
        canvas.setStrokeColor(colors.HexColor("#dbe5dd"))
        canvas.line(54, 46, width - 54, 46)
        canvas.setFont(font, 8)
        canvas.setFillColor(muted)
        canvas.drawString(54, 31, f"研究调研报告 | {version}")
        canvas.drawRightString(width - 54, 31, str(document.page))
        canvas.restoreState()

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        leftMargin=54,
        rightMargin=54,
        topMargin=48,
        bottomMargin=61,
        title=report["title"],
        author="Community Research Reports",
        pageCompression=1,
        invariant=1,
    )
    document.build(story, onFirstPage=footer, onLaterPages=footer)
    return path
