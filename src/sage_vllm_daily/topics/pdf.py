"""Typeset the saved research body and evidence as a linked Chinese PDF."""

import os
from pathlib import Path
from xml.sax.saxutils import escape

from sage_vllm_daily.topics.reports import (
    COMPARISON_HEADERS,
    _beijing_day,
    query_gap_notice,
    reader_appendix_sections,
    reader_comparison_tables,
    reader_diagnostic_sections,
    reader_excerpt,
    reader_gap_label,
    reader_gaps,
    reader_inventory_reason,
    reader_metadata,
    reader_pr_coverage,
    reader_pr_entries,
    reader_pr_groups,
    reader_pr_text,
    reader_quality_lines,
    reader_research_sections,
    reader_safe_url,
    reader_sources,
)


def render_pdf(report, path, font_path=None):
    """Render the same reader content as HTML using an embedded CJK font."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Table, TableStyle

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
        url = reader_safe_url(url)
        if url is None:
            return p(title, "entry")
        url = escape(url, {'"': "&quot;", "'": "&apos;"})
        return Paragraph(
            f'<link href="{url}" color="#23684f">{escape(str(title))}</link>',
            styles["entry"],
        )

    sources = reader_sources(report)

    def evidence_links(ids):
        links = []
        for source_id in ids:
            source = sources.get(source_id)
            if source is None:
                continue
            title = f"[{source_id}] " + source.get("title", source_id)
            if "number" in source:
                title = f"[{source_id}] {source['repository']} #{source['number']}"
            url = reader_safe_url(source.get("url"))
            if url is None:
                links.append(escape(title))
            else:
                url = escape(url, {'"': "&quot;", "'": "&apos;"})
                links.append(f'<link href="{url}" color="#23684f">{escape(title)}</link>')
        return Paragraph(" · ".join(links), styles["meta"]) if links else None

    story = [
        p(report.get("title", "主题研究"), "title"),
        *(p(line) for line in reader_quality_lines(report)),
        p(reader_metadata(report), "meta"),
        p("原始问题：" + report.get("query", ""), "meta"),
        HRFlowable(width="100%", thickness=1, color=colors.HexColor("#c5d8cb")),
    ]
    for heading, rows in reader_research_sections(report):
        story.append(p(heading, "heading"))
        for text, ids in rows:
            story.append(p(text))
            links = evidence_links(ids)
            if links is not None:
                story.append(links)
    table_style = ParagraphStyle(
        "ComparisonCell", parent=body, fontSize=7, leading=11, spaceAfter=0
    )
    for heading, rows in reader_comparison_tables(report):
        story.append(p(heading, "heading"))
        data = [[Paragraph(escape(label), table_style) for label in COMPARISON_HEADERS]]
        for cells, ids in rows:
            data.append(
                [Paragraph(escape(cell).replace("\n", "<br/>"), table_style) for cell in cells]
                + [evidence_links(ids) or p("暂无来源", "meta")]
            )
        table = Table(
            data, colWidths=[60, 112, 80, 80, 68, 79], repeatRows=1, splitByRow=1, splitInRow=1
        )
        table.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#c5d8cb")),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#edf4ef")),
                    ("LEFTPADDING", (0, 0), (-1, -1), 4),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ]
            )
        )
        story.append(table)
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
            story.append(p(f"{label}　{reader_pr_text(progress, field)}"))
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
            story.append(p(reader_excerpt(reader_pr_text(progress, "optimization", excerpt))))
    story.append(p("相关论文", "heading"))
    if not report.get("papers"):
        story.append(p("本次检索范围内没有可展示的论文。"))
    for paper in report.get("papers", []):
        summary = reader_excerpt(paper.get("summary", ""))
        story.extend(
            [
                linked_title(paper["url"], paper["title"]),
                p(
                    f"首次提交于 {_beijing_day(paper['publishedAt'])} · 预印本摘要",
                    "metaLead" if summary else "meta",
                ),
            ]
        )
        if summary:
            story.append(p(summary))
    story.append(p("Research Gap", "heading"))
    gaps = reader_gaps(report)
    if not gaps or report.get("review", {}).get("status") not in (None, "approved"):
        story.append(p(query_gap_notice(report)))
    for gap in gaps:
        story.append(p(gap["title"], "entry"))
        story.append(p(reader_gap_label(report, gap), "metaLead"))
        for field, label in (
            ("observation", "已有证据"),
            ("question", "待验证问题"),
            ("validation", "验证方案"),
        ):
            story.append(p(f"{label}　{gap[field]}"))
        links = evidence_links(gap.get("sourceIds", []))
        if links is not None:
            story.append(links)

    for heading, rows in reader_appendix_sections(report):
        story.append(p(heading, "heading"))
        story.extend(p(text) for text, _ids in rows)
    if report.get("references"):
        story.append(p("参考来源", "heading"))
        for source in report["references"]:
            label = f"[{source.get('id', '')}] {source.get('title', '')}"
            story.append(linked_title(source.get("url"), label))

    version = report.get("version", "")[:12]
    for heading, rows in reader_diagnostic_sections(report):
        story.append(p(heading, "heading"))
        story.extend(p(text) for text, _ids in rows)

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
        title=report.get("title", "主题研究"),
        author="Community Research Reports",
        pageCompression=1,
        invariant=1,
    )
    document.build(story, onFirstPage=footer, onLaterPages=footer)
    return path
