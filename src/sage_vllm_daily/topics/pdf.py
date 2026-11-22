"""Typeset a versioned research report as a searchable, linked Chinese PDF."""

import os
from pathlib import Path
from xml.sax.saxutils import escape

from sage_vllm_daily.topics.reports import (
    _http_url,
    query_coverage_lines,
    query_evidence_groups,
    query_gap_notice,
    query_process_sections,
)


def render_pdf(report, path, font_path=None):
    """Create the complete paper from the same validated report used by the website.

    Fonts are embedded. Set TOPIC_PDF_FONT on non-Windows hosts; we never silently
    replace Chinese with a font that lacks its glyphs. No remote assets are fetched.
    """
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import (
        HRFlowable,
        LongTable,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        TableStyle,
    )

    font_path = font_path or os.environ.get("TOPIC_PDF_FONT")
    if not font_path:
        font_path = next(
            (
                p
                for p in (
                    "C:/Windows/Fonts/simhei.ttf",
                    "/usr/share/fonts/truetype/arphic/uming.ttc",
                    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
                )
                if Path(p).is_file()
            ),
            None,
        )
    if not font_path or not Path(font_path).is_file():
        raise ValueError("Chinese PDF font missing; set TOPIC_PDF_FONT to a CJK TrueType font")
    font = "TopicCJK"
    pdfmetrics.registerFont(TTFont(font, str(font_path)))
    ink, green, muted = (
        colors.HexColor("#203b33"),
        colors.HexColor("#23684f"),
        colors.HexColor("#61746c"),
    )
    styles = {
        "title": ParagraphStyle(
            "Title",
            fontName=font,
            fontSize=22,
            leading=31,
            textColor=ink,
            spaceAfter=15,
            wordWrap="CJK",
        ),
        "body": ParagraphStyle(
            "Body",
            fontName=font,
            fontSize=10,
            leading=15,
            textColor=ink,
            spaceAfter=5,
            wordWrap="CJK",
        ),
        "heading": ParagraphStyle(
            "Heading",
            fontName=font,
            fontSize=14,
            leading=21,
            textColor=green,
            spaceBefore=12,
            spaceAfter=6,
            keepWithNext=True,
            wordWrap="CJK",
        ),
        "small": ParagraphStyle(
            "Small",
            fontName=font,
            fontSize=8,
            leading=12,
            textColor=muted,
            spaceAfter=7,
            wordWrap="CJK",
        ),
        "cell": ParagraphStyle(
            "Cell", fontName=font, fontSize=8, leading=12, textColor=ink, wordWrap="CJK"
        ),
    }

    styles["reference"] = ParagraphStyle(
        "Reference", parent=styles["small"], leading=11, spaceAfter=5
    )
    styles["cited"] = ParagraphStyle("CitedBody", parent=styles["body"], keepWithNext=True)
    styles["sourceTitle"] = ParagraphStyle(
        "SourceTitle", parent=styles["body"], spaceBefore=8, spaceAfter=3, keepWithNext=True
    )
    styles["sourceDetails"] = ParagraphStyle(
        "SourceDetails", parent=styles["small"], spaceAfter=4, keepWithNext=True
    )

    def p(value, style="body"):
        return Paragraph(escape(str(value)).replace("\n", "<br/>"), styles[style])

    references = report.get("references", [])
    numbers = {ref["id"]: i for i, ref in enumerate(references, 1)}
    evidence = {
        source["id"]: source
        for source in [*report["papers"], *report["pullRequests"]]
        if "id" in source
    }

    def citations(ids):
        return " ".join(
            f'<link href="#ref-{numbers[x]}" color="#23684f">[{numbers[x]}]</link>' for x in ids
        )

    def process_citations(ids):
        links = []
        for source_id in ids:
            if source_id in numbers:
                links.append(citations([source_id]))
            elif source_id in evidence:
                url = evidence[source_id]["url"]
                _http_url(url)
                url = escape(url, {'"': "&quot;"})
                links.append(f'<link href="{url}" color="#23684f">[{escape(source_id)}]</link>')
            else:
                links.append(f"[{escape(source_id)}]（未关联来源）")
        return " ".join(links)

    story = [p("研究查询 / 专题调研报告", "small"), p(report["title"], "title")]
    version = report.get("version", "")
    date = report.get("asOf", "")
    story += [
        p(f"版本 {version[:12]}  |  资料截止 {date}  |  研究报告", "small"),
        HRFlowable(width="100%", thickness=1.2, color=green),
    ]
    if report.get("publication", {}).get("notice"):
        story.append(p(report["publication"]["notice"], "small"))
    story.append(p("摘要", "heading"))
    abstract = report["abstract"]
    for paragraph in abstract if isinstance(abstract, list) else [abstract]:
        story.append(p(paragraph))
    story += [p("研究问题", "heading")]
    for i, question in enumerate(report["researchQuestions"], 1):
        story.append(p(f"RQ{i}. {question}"))
    story.append(p("研究范围与方法", "heading"))
    method = report["methodology"]
    if isinstance(method, dict):
        method_labels = {
            "type": "综述类型",
            "searchDate": "检索日期",
            "scope": "覆盖范围",
            "searchStrategy": "检索策略",
            "inclusionCriteria": "纳入标准",
            "exclusionCriteria": "排除标准",
            "synthesis": "综合方法",
        }
        for key, value in method.items():
            text = "；".join(map(str, value)) if isinstance(value, list) else str(value)
            story.append(p(f"{method_labels.get(key, key)}：{text}"))
    else:
        for paragraph in method if isinstance(method, list) else [method]:
            story.append(p(paragraph))

    story.append(p("检索覆盖", "heading"))
    story.extend(p(line) for line in query_coverage_lines(report))
    for heading, rows in query_process_sections(report):
        story.append(p(heading, "heading"))
        for text, ids in rows:
            story.append(p(text))
            if ids:
                story.append(Paragraph("涉及来源 " + process_citations(ids), styles["small"]))

    if report["taxonomy"]:
        story.append(p("技术路线与适用边界", "heading"))
        rows = [[p(x, "cell") for x in ("核心问题", "技术路线", "代价与边界")]]
        for row in report["taxonomy"]:
            row_cells = [p(row[key], "cell") for key in ("problem", "approach", "tradeoff")]
            row_cells[-1] = Paragraph(
                escape(row["tradeoff"]) + " " + citations(row.get("sourceIds", [])), styles["cell"]
            )
            rows.append(row_cells)
        table = LongTable(
            rows, colWidths=[107, 176, 196], repeatRows=1, hAlign="LEFT", splitInRow=1
        )
        table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e6efe9")),
                    (
                        "ROWBACKGROUNDS",
                        (0, 1),
                        (-1, -1),
                        [colors.white, colors.HexColor("#f6f8f6")],
                    ),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("TOPPADDING", (0, 0), (-1, -1), 8),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.6, colors.HexColor("#b4cbbd")),
                ]
            )
        )
        story += [table, Spacer(1, 8)]
    for i, section in enumerate(report["sections"], 1):
        story.append(p(f"{i}. {section['title']}", "heading"))
        paragraphs = section["paragraphs"]
        story.extend(p(text) for text in paragraphs[:-1])
        story.append(p(paragraphs[-1], "cited"))
        if section.get("sourceIds"):
            story.append(Paragraph("证据来源 " + citations(section["sourceIds"]), styles["small"]))
    story.append(p("Research Gaps 与未来研究方向", "heading"))
    if not report["gaps"]:
        story.append(p(query_gap_notice(report)))
    for i, gap in enumerate(report["gaps"], 1):
        story.append(p(f"G{i}. {gap['title']}", "heading"))
        story.append(p("研究假设 / 本次证据范围内待验证", "small"))
        for key, label in (
            ("observation", "已有证据"),
            ("question", "待验证问题"),
            ("validation", "验证方案"),
        ):
            story.append(p(f"{label}：{gap[key]}"))
        story.append(Paragraph("证据范围 " + citations(gap.get("sourceIds", [])), styles["small"]))
    for _key, heading, entries, empty in query_evidence_groups(report):
        story.append(p(heading, "heading"))
        if not entries:
            story.append(p(empty))
        for entry, details in entries:
            _http_url(entry["url"])
            url = escape(entry["url"], {'"': "&quot;"})
            title = escape(entry["title"])
            story.append(
                Paragraph(
                    f'<link href="{url}" color="#23684f">{title}</link>', styles["sourceTitle"]
                )
            )
            story.append(p(details, "sourceDetails" if entry["summary"] else "small"))
            if entry["summary"]:
                story.append(p(entry["summary"]))
    story.append(p("局限性", "heading"))
    story += [p(x) for x in report["limitations"]]
    if references:
        story.append(p("参考文献与工程证据", "heading"))
    for i, ref in enumerate(references, 1):
        _http_url(ref["url"])
        title = escape(ref["title"])
        url = escape(ref["url"], {'"': "&quot;"})
        meta = escape(str(ref.get("evidenceLevel", "")))
        note = f"<br/>{escape(ref['note'])}" if ref.get("note") else ""
        story.append(
            Paragraph(
                f'<a name="ref-{i}"/>[{i}] {title}. {escape(str(ref.get("year", "")))} '
                f"[{escape(ref['kind'])} · {meta}]<br/>"
                f'<link href="{url}" color="#23684f">{url}</link>{note}',
                styles["reference"],
            )
        )

    def footer(canvas, doc):
        canvas.saveState()
        width, height = A4
        canvas.setStrokeColor(colors.HexColor("#dbe5dd"))
        canvas.line(58, 47, width - 58, 47)
        canvas.setFont(font, 8)
        canvas.setFillColor(muted)
        canvas.drawString(58, 32, f"专题调研报告 | {version[:12]}")
        canvas.drawRightString(width - 58, 32, str(doc.page))
        canvas.restoreState()

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        leftMargin=58,
        rightMargin=58,
        topMargin=52,
        bottomMargin=63,
        title=report["title"],
        author="Community Research Reports",
        pageCompression=1,
        invariant=1,
    )
    document.build(story, onFirstPage=footer, onLaterPages=footer)
    return path
