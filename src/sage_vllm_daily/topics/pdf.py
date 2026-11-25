"""Typeset the PR-first research report as a linked Chinese PDF."""

import os
from pathlib import Path
from xml.sax.saxutils import escape

from sage_vllm_daily.topics.reports import (
    _V2_ASCEND,
    _V2_COVERAGE,
    _V2_ROADMAP,
    _V2_SOURCE_TYPES,
    _V2_VLLM,
    _compact_excerpt,
    _http_url,
    _v2_card_sections,
    _v2_chapters,
    _v2_check_label,
    _v2_check_scope_label,
    _v2_check_status_label,
    _v2_content_review,
    _v2_context,
    _v2_gate,
    _v2_gate_check_detail,
    _v2_gate_metrics,
    _v2_has_taxonomy_details,
    _v2_header,
    _v2_is_v25_overview,
    _v2_paper_meta,
    _v2_pr_hardware_label,
    _v2_pr_state,
    _v2_route_count,
    _v2_route_lead,
    _v2_source_label,
    _v2_taxonomy_headers,
    _v2_url,
    _v2_venue_badge,
    _v26_budget_rows,
    _v26_coverage_rows,
    is_v2_report,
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
    sanitize_evidence_quote,
    sanitize_prose,
)

DEFAULT_CJK_FONT_PATHS = (
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "/usr/share/fonts/wqy-zenhei/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/wqy-microhei/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
    "/usr/share/fonts/arphic/uming.ttc",
    "/usr/share/fonts/truetype/arphic/ukai.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/usr/share/fonts/google-droid/DroidSansFallbackFull.ttf",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
)


def _register_cjk_font(font_path):
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    if font_path.suffix.lower() == ".ttc":
        font = TTFont("TopicCJK", str(font_path), subfontIndex=0)
    else:
        font = TTFont("TopicCJK", str(font_path))
    pdfmetrics.registerFont(font)


def resolve_cjk_font(font_path=None):
    """Find and register a loadable CJK TrueType font, returning its path."""
    font_path = font_path or os.environ.get("TOPIC_PDF_FONT")
    error = "Chinese PDF font missing; set TOPIC_PDF_FONT to a CJK TrueType font"
    if font_path:
        resolved_path = Path(font_path)
        if not resolved_path.is_file():
            raise ValueError(error)
        _register_cjk_font(resolved_path)
        return resolved_path
    for candidate in DEFAULT_CJK_FONT_PATHS:
        resolved_path = Path(candidate)
        if not resolved_path.is_file():
            continue
        try:
            _register_cjk_font(resolved_path)
        except Exception:
            continue
        return resolved_path
    raise ValueError(error)


def render_pdf(report, path, font_path=None):
    """Render the same reader content as HTML using an embedded CJK font."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate

    resolve_cjk_font(font_path)
    font = "TopicCJK"
    if is_v2_report(report):
        return _render_pdf_v2(report, path, font)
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
            ("failed_direct", "校验失败待修 PR"),
            ("related", "相关背景 PR"),
            ("excluded", "已排除 PR"),
            ("pending", "待筛选 PR"),
        ):
            inventory = groups[relevance]
            if not inventory:
                continue
            story.append(p(f"{title}（{len(inventory)} 条）", "heading"))
            for source, _metadata, progress in inventory:
                _http_url(source["url"])
                url = escape(source["url"], {'"': "&quot;"})
                label = f"{source['repository']} #{source['number']} · {source['title']}"
                reason = _compact_excerpt(reader_inventory_reason(progress, relevance), 120)
                story.append(
                    Paragraph(
                        f'<link href="{url}" color="#23684f">{escape(label)}</link>'
                        f" — {escape(reason)}",
                        styles["meta"],
                    )
                )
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
            if details["summary"] and not details.get("suppressPdfSummary"):
                compact = (
                    paper.get("readingCard", {}).get("status") != "approved"
                    and len(paper.get("summary", "")) > 280
                )
                summary = (
                    _compact_excerpt(details["summary"], 215) if compact else details["summary"]
                )
                story.append(p("论文摘要　" + summary, "meta" if compact else "body"))
            for label, text in details["rows"]:
                story.append(p(label + "　" + text))
            if details["provenance"]:
                refs = " · ".join(
                    f"[{ref['ref_id']}] {ref['section']}".strip() for ref in details["provenance"]
                )
                story.append(p("溯源：" + refs, "meta"))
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
        canvas.line(42, 46, width - 42, 46)
        canvas.setFont(font, 8)
        canvas.setFillColor(muted)
        canvas.drawString(42, 31, f"研究调研报告 | {version}")
        canvas.drawRightString(width - 42, 31, f"第 {document.page} 页")
        if document.page >= 2:
            canvas.line(42, _height - 35, width - 42, _height - 35)
            canvas.drawString(42, _height - 26, _compact_excerpt(report["title"], 65))
        canvas.restoreState()

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        leftMargin=42,
        rightMargin=42,
        topMargin=48,
        bottomMargin=61,
        title=report["title"],
        author="Community Research Reports",
        pageCompression=1,
        invariant=1,
    )
    document.build(story, onFirstPage=footer, onLaterPages=footer)
    return path


def _render_pdf_v2(report, path, font):
    """Typeset the shared V2 view using bounded-width, splittable card rows."""
    import re

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import (
        BaseDocTemplate,
        CondPageBreak,
        Frame,
        LongTable,
        PageTemplate,
        Paragraph,
        Spacer,
        Table,
        TableStyle,
    )

    context = _v2_context(report)
    data, evidence = context["data"], context["evidence"]
    chapters = _v2_chapters(data)
    v25_overview = _v2_is_v25_overview(data)
    taxonomy_details = _v2_has_taxonomy_details(data)
    width = A4[0] - 84
    palette = {
        "green": ("#166534", "#ecfdf5"),
        "blue": ("#1e40af", "#eff6ff"),
        "orange": ("#9a3412", "#fff7ed"),
        "gray": ("#475569", "#f1f5f9"),
        "indigo": ("#4338ca", "#eef2ff"),
        "teal": ("#0f766e", "#f0fdfa"),
        "gold": ("#b45309", "#fef3c7"),
    }
    body = ParagraphStyle(
        "V2Body",
        fontName=font,
        fontSize=9.8,
        leading=14.8,
        wordWrap="CJK",
        textColor=colors.HexColor("#334155"),
        spaceAfter=6,
    )
    styles = {
        "body": body,
        "title": ParagraphStyle(
            "V2Title",
            parent=body,
            fontSize=22,
            leading=29,
            textColor=colors.HexColor("#0f172a"),
            spaceAfter=12,
            keepWithNext=True,
        ),
        "heading": ParagraphStyle(
            "V2Heading",
            parent=body,
            fontSize=15,
            leading=21,
            textColor=colors.HexColor("#0f172a"),
            spaceBefore=17,
            spaceAfter=9,
            keepWithNext=True,
        ),
        "entry": ParagraphStyle(
            "V2Entry",
            parent=body,
            fontSize=11,
            leading=16,
            textColor=colors.HexColor("#1e40af"),
            spaceBefore=10,
            spaceAfter=5,
            keepWithNext=True,
        ),
        "meta": ParagraphStyle(
            "V2Meta",
            parent=body,
            fontSize=8,
            leading=11.5,
            textColor=colors.HexColor("#64748b"),
            spaceAfter=5,
        ),
        "cell": ParagraphStyle("V2Cell", parent=body, fontSize=8.4, leading=12.2, spaceAfter=0),
        "small": ParagraphStyle("V2Appendix", parent=body, fontSize=7.2, leading=9.6, spaceAfter=0),
        "card": ParagraphStyle(
            "V2Card",
            parent=body,
            fontSize=9.4,
            leading=14.2,
            spaceAfter=0,
            allowWidows=0,
        ),
        "lead": ParagraphStyle("V2Lead", parent=body, fontSize=9.6, leading=14.5, spaceAfter=0),
        "keyIdea": ParagraphStyle(
            "V25KeyIdea",
            parent=body,
            fontSize=9.6,
            leading=14.5,
            textColor=colors.HexColor("#0f172a"),
            spaceAfter=0,
        ),
        "bottleneck": ParagraphStyle(
            "V25Bottleneck",
            parent=body,
            fontSize=9.3,
            leading=14,
            spaceAfter=0,
        ),
        "bottleneckHead": ParagraphStyle(
            "V25BottleneckHead",
            parent=body,
            fontSize=10.2,
            leading=15,
            textColor=colors.HexColor("#0f172a"),
            spaceAfter=5,
        ),
        "cardHead": ParagraphStyle(
            "V2CardHead",
            parent=body,
            fontSize=10.6,
            leading=15.0,
            spaceAfter=0,
            textColor=colors.HexColor("#0f172a"),
        ),
    }
    if context["is_v26"]:
        styles.update(
            v26Head=ParagraphStyle(
                "v26Head",
                parent=body,
                fontSize=8.0,
                leading=11.0,
                spaceBefore=3,
                spaceAfter=1,
                textColor=colors.HexColor("#0f172a"),
                keepWithNext=True,
            ),
            v26Body=ParagraphStyle(
                "v26Body",
                parent=body,
                fontSize=7.5,
                leading=10.5,
                spaceBefore=0,
                spaceAfter=4,
                textColor=colors.HexColor("#1e293b"),
            ),
            v26Excluded=ParagraphStyle(
                "v26Excluded",
                parent=body,
                fontSize=7.2,
                leading=9.6,
                spaceBefore=0,
                spaceAfter=2,
                textColor=colors.HexColor("#334155"),
            ),
        )

    def text(value):
        return escape(sanitize_prose(value), {'"': "&quot;", "'": "&apos;"})

    def inline(value):
        clean = sanitize_prose(value)
        pieces, start = [], 0
        for match in re.finditer(r"\[([^\[\]\n]+)\]", clean):
            if match[1] in evidence:
                pieces.append(text(clean[start : match.start()]))
                pieces.append(f'<font color="#64748b" size="7.5">[{text(match[1])}]</font>')
                start = match.end()
        pieces.append(text(clean[start:]))
        return "".join(pieces).replace("\n", "<br/>")

    def p(value, style="body", markup=False):
        return Paragraph(value if markup else inline(value), styles[style])

    def joined(parts, separator="<br/>"):
        return separator.join(part for part in parts if part)

    def badge(label, color="gray"):
        return f'<font color="{palette[color][0]}">[{text(label)}]</font>'

    def status(value, mapping):
        return badge(*mapping.get(value, ("待验证", "gray")))

    def link(source, label=None):
        label = text(label if label is not None else _v2_source_label(source))
        url = _v2_url(source)
        if not url:
            return label
        return f'<link href="{escape(url, {chr(34): "&quot;"})}" color="#1d4ed8">{label}</link>'

    def source_links(ids):
        return " · ".join(
            link(
                context["sources"].get(key, {}),
                _v2_source_label(context["sources"].get(key, {}), key),
            )
            for key in dict.fromkeys(ids)
        )

    def route_label(route_id, label=None):
        route = context["routes"].get(route_id, {})
        return text(label or route.get("title") or route_id or "未指定路线")

    story = []
    table_row_heights = {}

    def block_height(flowables):
        total = 0.0
        prev_space_after = 0.0
        for index, item in enumerate(flowables):
            space_before = item.getSpaceBefore() if hasattr(item, "getSpaceBefore") else 0.0
            total += space_before if index == 0 else max(space_before - prev_space_after, 0.0)
            total += (
                sum(table_row_heights[id(item)])
                if id(item) in table_row_heights
                else item.wrap(width, A4[1])[1]
            )
            prev_space_after = item.getSpaceAfter() if hasattr(item, "getSpaceAfter") else 0.0
            total += prev_space_after
        return total

    def table(
        headers, rows, proportions, small=False, heading=None, master=False, break_before=True
    ):
        if not rows:
            if heading:
                story.append(p(heading, "entry"))
            story.append(p("本次暂无条目。", "meta"))
            return
        # Explicit widths sum to the entire usable page width, including rounding.
        widths = [width * part / sum(proportions) for part in proportions]
        widths[-1] = width - sum(widths[:-1])
        style = "small" if small else "cell"
        values = [
            [
                p(
                    f'<font color="#ffffff">{text(label)}</font>' if master else text(label),
                    style,
                    True,
                )
                for label in headers
            ]
        ]
        values.extend([[p(cell, style, True) for cell in row] for row in rows])
        horizontal_padding, vertical_padding = (4, 2.5) if small else (5, 6)
        row_heights = [
            max(
                cell.wrap(cell_width - 2 * horizontal_padding, A4[1])[1]
                for cell, cell_width in zip(row, widths)
            )
            + 2 * vertical_padding
            for row in values
        ]
        oversized = any(height > A4[1] - 105 - row_heights[0] for height in row_heights[1:])
        table_type = LongTable if context["is_v26"] and small and len(rows) > 30 else Table
        result = table_type(
            values,
            colWidths=widths,
            repeatRows=1,
            splitByRow=1,
            splitInRow=int(oversized),
            hAlign="LEFT",
        )
        table_row_heights[id(result)] = row_heights
        result.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    (
                        "BACKGROUND",
                        (0, 0),
                        (-1, 0),
                        colors.HexColor("#1e293b" if master else "#e2e8f0"),
                    ),
                    (
                        "ROWBACKGROUNDS",
                        (0, 1),
                        (-1, -1),
                        [colors.white, colors.HexColor("#f8fafc")],
                    ),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.6, colors.HexColor("#cbd5e1")),
                    ("LINEBELOW", (0, 1), (-1, -1), 0.25, colors.HexColor("#e2e8f0")),
                    ("LEFTPADDING", (0, 0), (-1, -1), horizontal_padding),
                    ("RIGHTPADDING", (0, 0), (-1, -1), horizontal_padding),
                    ("TOPPADDING", (0, 0), (-1, -1), vertical_padding),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), vertical_padding),
                ]
            )
        )
        if heading:
            title = p(heading, "entry")
            title.keepWithNext = False
            first_rows_height = sum(row_heights[:2])
            # Keep the table title with the first row, rather than moving a whole
            # multi-page table to a fresh page and wasting the current page's space.
            minimum_height = (
                title.wrap(width, A4[1])[1]
                + title.getSpaceBefore()
                + title.getSpaceAfter()
                + first_rows_height
            )
            if break_before:
                story.append(CondPageBreak(min(minimum_height, A4[1] - 105)))
            story.append(title)
        story.extend([result, Spacer(1, 5 if small else 7)])

    def panel(header, rows, color="blue", card=False):
        ink, tint = palette[color]
        values = [[p(header, "cardHead", True)]]
        values.extend(
            [[row if isinstance(row, Paragraph) else p(row, "card", True)] for row in rows if row]
        )
        horizontal_padding, vertical_padding = (9, 5.5) if card else (10, 7)
        heights = [
            row[0].wrap(width - 2 * horizontal_padding, A4[1])[1] + 2 * vertical_padding
            for row in values
        ]
        oversized = any(height > A4[1] - 105 - heights[0] for height in heights[1:])
        result = Table(
            values,
            colWidths=[width],
            repeatRows=1,
            splitByRow=1,
            splitInRow=int(oversized),
            hAlign="LEFT",
        )
        result.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(tint)),
                    (
                        "LINEBEFORE",
                        (0, 0),
                        (0, -1),
                        3,
                        colors.HexColor("#2563eb" if color == "blue" else ink),
                    ),
                    ("BOX", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
                    ("LINEBELOW", (0, 0), (-1, -1), 0.3, colors.HexColor("#e2e8f0")),
                    ("LEFTPADDING", (0, 0), (-1, -1), horizontal_padding),
                    ("RIGHTPADDING", (0, 0), (-1, -1), horizontal_padding),
                    ("TOPPADDING", (0, 0), (-1, -1), vertical_padding),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), vertical_padding),
                ]
            )
        )
        for index, row in enumerate(values):
            if row[0].style.name == "V25KeyIdea":
                result.setStyle(
                    TableStyle(
                        [
                            ("BACKGROUND", (0, index), (-1, index), colors.HexColor("#eef2ff")),
                        ]
                    )
                )
            elif row[0].style.name == "V2Lead":
                result.setStyle(
                    TableStyle(
                        [
                            ("BACKGROUND", (0, index), (-1, index), colors.HexColor("#eff6ff")),
                        ]
                    )
                )
        if card and not oversized and len(values) > 1 and sum(heights[:2]) < 200:
            # Keep a small header with its first row; oversized cards can still split.
            result.setStyle(TableStyle([("NOSPLIT", (0, 0), (-1, 1))]))
        story.extend([result, Spacer(1, 7 if card else 10)])

    def chapter(index):
        if index >= 2:
            story.append(CondPageBreak(175))
        story.append(p(f"{index}. {chapters[index - 1][1]}", "heading"))

    def paragraphs(value):
        story.extend(p(line) for line in sanitize_prose(value).splitlines() if line.strip())

    def bottleneck_cards(cards):
        card_w = (width - 12) / 2
        accents = ("#4338ca", "#0d9488", "#d97706", "#2563eb")
        for offset in range(0, len(cards), 2):
            cells = ["", "", ""]
            commands = [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 11),
                ("RIGHTPADDING", (0, 0), (-1, -1), 11),
                ("TOPPADDING", (0, 0), (-1, -1), 9),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
                ("LEFTPADDING", (1, 0), (1, 0), 0),
                ("RIGHTPADDING", (1, 0), (1, 0), 0),
            ]
            for slot, card in enumerate(cards[offset : offset + 2]):
                index, column = offset + slot, slot * 2
                accent = colors.HexColor(accents[index % 4])
                cells[column] = [
                    p(
                        f'<font color="{accents[index % 4]}">[{index + 1:02d}]</font> '
                        + text(card.get("title")),
                        "bottleneckHead",
                        True,
                    ),
                    p(card.get("summary"), "bottleneck"),
                ]
                # Style only populated cells: an odd final card has no ghost box.
                commands.extend(
                    [
                        ("BACKGROUND", (column, 0), (column, 0), colors.HexColor("#f8fafc")),
                        ("BOX", (column, 0), (column, 0), 0.5, colors.HexColor("#cbd5e1")),
                        ("LINEABOVE", (column, 0), (column, 0), 2.5, accent),
                    ]
                )
            pair = Table(
                [cells], colWidths=[card_w, 12, card_w], splitByRow=1, splitInRow=1, hAlign="LEFT"
            )
            pair.setStyle(TableStyle(commands))
            story.extend([pair, Spacer(1, 12)])

    def card_rows(card, paper=False):
        rows = []
        for section_index, (heading, fields) in enumerate(
            _v2_card_sections(card, paper, editorial=True)
        ):
            color = "#1e40af" if paper else "#0f766e"
            content = f'<font color="{color}">{heading}</font>'
            if paper and section_index == 1:
                method = card.get("method") or {}
                rows.append(
                    p(
                        content
                        + '<br/><font size="8.4" color="#4338ca">Key Idea</font><br/>'
                        + inline(method.get("key_idea")),
                        "keyIdea",
                        True,
                    )
                )
                if points := method.get("design_points"):
                    # Separate rows let long designs split without pinning the entire method.
                    for index, point in enumerate(points, 1):
                        rows.append(
                            f'<font color="#4338ca">Design {index}</font> '
                            + f'<font color="#0f172a">【{text(point.get("title"))}】</font>'
                            + '<br/><font size="8.4" color="#64748b">解决挑战：'
                            + inline(point.get("challenge_addressed"))
                            + '</font><br/><font color="#1e293b">'
                            + inline(point.get("mechanism"))
                            + "</font>"
                        )
                else:
                    rows.append(
                        '<font color="#64748b">具体 Design：</font>'
                        + inline(method.get("concrete_design"))
                    )
                continue
            if (
                paper
                and section_index == 2
                and sanitize_prose(fields[0][1])
                and any(sanitize_prose(value) for _, value in fields[1:])
            ):
                label, value = fields[0]
                rows.append(
                    content + f'<br/><font color="#64748b">{label}：</font>' + inline(value)
                )
                content = ""
                fields = fields[1:]
            for label, value in fields:
                prefix = f'<font color="#64748b">{label}：</font>' if label else ""
                content += ("<br/>" if content else "") + prefix + inline(value)
            rows.append(content)
        ids = dict.fromkeys(ref.get("ref_id") for ref in card.get("evidence_refs", []))
        refs = " ".join(f"[{text(key)}]" for key in ids if key in evidence)
        if refs:
            footer = f'<font size="7.5" color="#64748b">溯源：{refs}</font>'
            if rows:
                rows[-1] += "<br/>" + footer
            else:
                rows.append(footer)
        return rows

    def paper_card(card):
        full = card.get("read_depth") == "fulltext"
        metadata = [text(item) for item in _v2_paper_meta(card)]
        if venue := _v2_venue_badge(card):
            metadata.insert(0, badge(*venue))
        metadata.append(badge("全文精读" if full else "基于摘要", "green" if full else "gray"))
        if card.get("arxiv_id"):
            metadata.append(link({"arxiv_id": card["arxiv_id"]}, "arXiv " + card["arxiv_id"]))
        header = joined([link(card, card.get("title")), joined(metadata, " · ")])
        panel(header, card_rows(card, True), "blue", True)

    def pr_card(card):
        header = joined(
            [
                link(card),
                text(card.get("title")),
                status(card.get("vllm_status"), _V2_VLLM)
                + " "
                + status(card.get("ascend_applicability"), _V2_ASCEND),
                joined([text(_v2_pr_hardware_label(card)), text(_v2_pr_state(card))], " · "),
            ]
        )
        panel(header, card_rows(card), "teal", True)

    title, subtitle, meta = _v2_header(context)
    edition = "V2.6" if context["is_v26"] else "V2.5"
    story.extend([p(f"RESEARCH REPORT / {edition}", "meta"), p(title, "title")])
    if subtitle:
        story.append(p(subtitle, "meta"))
    story.append(
        p(
            " · ".join(text(item) for item in meta)
            + "<br/>"
            + badge(*_v2_gate(data.get("delivery_gate") or {}))
            + (" · " + badge(*review) if (review := _v2_content_review(data)) else ""),
            "meta",
            True,
        )
    )
    routes = context["routes"]
    if context["is_v26"] or len(routes) > 6:
        toc_rows = []
        for index, (_, label) in enumerate(chapters, 1):
            toc_rows.append(
                text(f"{index}. {label}" + (f"（{len(routes)} 条路线）" if index == 3 else ""))
            )
            if index == 3:
                for route_index, (route_id, route) in enumerate(routes.items(), 1):
                    papers = [
                        context["papers"][key]
                        for key in dict.fromkeys(route.get("paper_ids", []))
                        if key in context["papers"]
                    ]
                    prs = [
                        context["prs"][key]
                        for key in dict.fromkeys(route.get("pr_ids", []))
                        if key in context["prs"]
                    ]
                    toc_rows.append(
                        text(
                            f"3.{route_index} {route.get('title', route_id)}"
                            f"（{_v2_route_count(papers, prs)}）"
                        )
                    )
        panel("章节索引 / 路线速览", toc_rows)
    else:
        table(
            ["章节索引", "路线速览"],
            [
                [
                    "<br/>".join(text(f"{i}. {label}") for i, (_, label) in enumerate(chapters, 1)),
                    "<br/>".join(route_label(key) for key in context["routes"]),
                ]
            ],
            [1, 1],
            True,
        )

    chapter(1)
    summary = data.get("executive_summary") or {}
    panel(
        "核心结论",
        [
            inline(summary.get("direct_answer")),
            *[
                text(f"{index}. ") + inline(item)
                for index, item in enumerate(summary.get("key_takeaways", []), 1)
            ],
        ],
        color="teal",
    )
    if not v25_overview:
        table(
            [
                "技术路线",
                "代表方法 / 来源",
                "vLLM 实现状态",
                "Ascend 适用性",
                "核心收益（附条件）",
                "主要边界",
            ],
            [
                [
                    route_label(row.get("route_id"), row.get("route_name")),
                    joined(
                        [
                            inline(row.get("method_name")),
                            badge(_V2_SOURCE_TYPES.get(row.get("source_type"), "来源")),
                            source_links(row.get("source_ids", [])),
                        ]
                    ),
                    status(row.get("vllm_status"), _V2_VLLM),
                    status(row.get("ascend_applicability"), _V2_ASCEND),
                    inline(row.get("key_gain")),
                    inline(row.get("limitation")),
                ]
                for row in summary.get("decision_matrix", [])
            ],
            [13, 23, 13, 15, 18, 18],
            heading="核心决策矩阵",
        )
    chapter(2)
    background = data.get("background_and_taxonomy") or {}
    story.append(p("问题界定", "entry"))
    paragraphs(background.get("problem_framing"))
    story.append(p("核心瓶颈分析", "entry"))
    if cards := background.get("bottleneck_cards"):
        bottleneck_cards(cards)
    else:
        paragraphs(background.get("bottleneck_analysis"))
    table(
        _v2_taxonomy_headers(data),
        [
            [
                route_label(row.get("route_id"), row.get("name")),
                inline(
                    sanitize_prose(row.get("core_idea_summary")) or row.get("core_mechanism")
                    if taxonomy_details
                    else row.get("core_mechanism")
                ),
                inline(row.get("problem_addressed")),
                inline(row.get("tradeoff")),
                joined(
                    [
                        inline(row.get("vllm_ascend_status")) if taxonomy_details else "",
                        source_links(row.get("source_ids", [])),
                    ]
                ),
            ]
            for row in background.get("taxonomy_overview", [])
        ],
        [15, 23, 19, 19, 24],
        heading="技术路线总览对比表" if v25_overview else "技术路线对比矩阵",
        master=True,
    )
    chapter(3)
    for index, (route_id, route) in enumerate(context["routes"].items(), 1):
        papers = [
            context["papers"][key]
            for key in dict.fromkeys(route.get("paper_ids", []))
            if key in context["papers"]
        ]
        prs = [
            context["prs"][key]
            for key in dict.fromkeys(route.get("pr_ids", []))
            if key in context["prs"]
        ]
        story.append(p(f"3.{index} {route.get('title', route_id)}", "entry"))
        lead, lead_fields = _v2_route_lead(route)
        panel(
            badge(_v2_route_count(papers, prs)),
            [
                *([p(lead, "lead")] if lead else []),
                *[
                    p(
                        f'<font size="8.4" color="#1e40af">{label}：</font>' + inline(value),
                        "lead",
                        True,
                    )
                    for label, value in lead_fields
                ],
            ],
            "blue",
        )
        for card in papers:
            paper_card(card)
        for card in prs:
            pr_card(card)
    if context["unrouted_papers"] or context["unrouted_prs"]:
        story.append(p("其他未归类核心来源", "entry"))
        for card in context["unrouted_papers"]:
            paper_card(card)
        for card in context["unrouted_prs"]:
            pr_card(card)
    chapter(4)
    roadmap = data.get("engineering_roadmap") or {}
    for key, label, color in _V2_ROADMAP:
        rows = []
        for item in roadmap.get(key, []):
            rows.append(
                text(item.get("title"))
                + "<br/>"
                + joined(
                    [route_label(item.get("route_id")), source_links(item.get("source_ids", []))],
                    " · ",
                )
                + "<br/>依据与现状："
                + inline(item.get("rationale"))
                + "<br/>行动建议 / 阻塞点："
                + inline(item.get("action_or_blocker"))
            )
        panel(text(label), rows or ["本次未列出条目。"], color)
    chapter(5)
    appendices = data.get("appendices") or {}
    if context["is_v26"]:
        secondary_papers, secondary_prs = context["secondary_papers"], context["secondary_prs"]
        excluded_papers, excluded_prs = context["excluded_papers"], context["excluded_prs"]
        total_excluded = len(excluded_papers) + len(excluded_prs)
        if total_excluded <= 40:
            paper_excluded_limit, pr_excluded_limit = len(excluded_papers), len(excluded_prs)
        else:
            # Frozen #288: share 40 audit slots without starving either source type.
            paper_excluded_limit = min(len(excluded_papers), max(20, 40 - len(excluded_prs)))
            pr_excluded_limit = min(len(excluded_prs), 40 - paper_excluded_limit)

        def check_badges(item):
            return joined(
                [
                    badge(_v2_check_scope_label(item.get("check_scope"))),
                    badge(
                        _v2_check_status_label(item.get("check_status")),
                        "green" if item.get("check_status") == "verified" else "orange",
                    ),
                ],
                " ",
            )

        def secondary_body(item):
            summary = sanitize_prose(item.get("light_summary"))
            parts = [inline(summary)]
            reason = sanitize_prose(item.get("relevance_reason"))
            if reason and reason != summary:
                parts.append("相关性：" + inline(reason))
            if ascend_evidence := sanitize_prose(item.get("ascend_evidence")):
                parts.append("Ascend 证据：" + inline(ascend_evidence))
            ids = dict.fromkeys(ref.get("ref_id") for ref in item.get("evidence_refs", []))
            refs = " ".join(f"[{text(key)}]" for key in ids if key in evidence)
            if refs:
                parts.append("来源：" + refs)
            return p(joined(parts), "v26Body", True)

        def issue_entries(items):
            for item in items:
                source = context["sources"].get(item.get("source_id")) or item
                retryable = item.get("retryable")
                retry_label = (
                    "可重试"
                    if retryable is True
                    else "不可重试"
                    if retryable is False
                    else "未记录"
                )
                story.extend(
                    [
                        p(
                            joined(
                                [
                                    f"[{link(source, item.get('source_id'))}]",
                                    text(item.get("stage")),
                                    badge(retry_label),
                                ],
                                " · ",
                            ),
                            "v26Head",
                            True,
                        ),
                        p(item.get("reason"), "v26Body"),
                    ]
                )

        def exclusion_entries(items, limit, paper=False):
            if total_excluded > 40:
                shown = f"{limit} 篇排除论文" if paper else f"{limit} 条排除 PR"
                story.append(
                    p(
                        f"排除审计合计 {total_excluded} 条（论文 {len(excluded_papers)} 篇"
                        f" · PR {len(excluded_prs)} 条），PDF 展示前 {shown}（合计前 40 条）；"
                        "完整排除清单见 HTML 附录与 JSON。",
                        "meta",
                    )
                )
            for item in items[:limit]:
                label = (
                    _v2_source_label(item)
                    if not paper and item.get("number")
                    else item.get("title")
                )
                story.append(
                    p(
                        joined(
                            [
                                f"[{text(item.get('source_id'))}]",
                                link(item, label),
                                f"[{text(item.get('reason_code'))}]",
                                inline(item.get("reason")),
                            ],
                            " · ",
                        ),
                        "v26Excluded",
                        True,
                    )
                )

        # No break before Appendix A: keep the chapter and its first entry together.
        story.append(
            p(
                f"附录 A：次要已检论文与论文审计（次要 {len(secondary_papers)} 篇"
                f" · 排除 {len(excluded_papers)} 篇）",
                "entry",
            )
        )
        story.append(
            p(
                f"A.1 次要 / 低相关已检论文（全量 1–2 句轻摘要；{len(secondary_papers)} 篇）",
                "v26Head",
            )
        )
        for item in secondary_papers:
            story.extend(
                [
                    p(
                        joined(
                            [
                                f"[{text(item.get('paper_id'))}]",
                                link(item, item.get("title")),
                                text(item.get("venue_or_year")),
                                route_label(item["route_id"]) if item.get("route_id") else "",
                                check_badges(item),
                            ],
                            " · ",
                        ),
                        "v26Head",
                        True,
                    ),
                    secondary_body(item),
                ]
            )
        if not secondary_papers:
            story.append(p("本次暂无次要已检论文。", "meta"))
        if context["paper_issues"] or context["legacy_unread"]:
            story.append(p("A.2 未完成 / 待补充与历史未读论文", "v26Head"))
            issue_entries(context["paper_issues"])
            for item in context["legacy_unread"]:
                story.extend(
                    [
                        p(
                            joined(
                                [
                                    badge("旧记录"),
                                    f"[{text(item.get('paper_id'))}]",
                                    link(item, item.get("title")),
                                    text(item.get("venue_or_year")),
                                ],
                                " · ",
                            ),
                            "v26Head",
                            True,
                        ),
                        p(item.get("one_line_note"), "v26Body"),
                    ]
                )
        if excluded_papers:
            story.append(p(f"A.3 已排除论文审计（{len(excluded_papers)} 篇）", "v26Head"))
            exclusion_entries(excluded_papers, paper_excluded_limit, paper=True)
    else:
        table(
            ["编号", "标题", "年份 / 来源", "引用数", "一句话相关性"],
            [
                [
                    text(item.get("paper_id")),
                    link(item, item.get("title")),
                    text(item.get("venue_or_year")),
                    text(
                        item.get("citation_count")
                        if item.get("citation_count") is not None
                        else "—"
                    ),
                    text(_compact_excerpt(sanitize_prose(item.get("one_line_note")), 120)),
                ]
                for item in appendices.get("unread_paper_index", [])
            ],
            [13, 28, 15, 7, 37],
            True,
            heading=f"附录 A：泛读 / 背景候选文献索引（{len(appendices.get('unread_paper_index', []))} 篇）",
            break_before=False,
        )
    rows = []
    for ref_id, ref in evidence.items():
        source = context["sources"].get(ref.get("source_id"), {})
        label = _compact_excerpt(_v2_source_label(source, ref.get("source_id") or "原始来源"), 40)
        url = ref.get("source_url") or _v2_url(source)
        quote = text(sanitize_evidence_quote(ref.get("quote_excerpt"), limit=140))
        metrics = joined([text(metric) for metric in ref.get("metrics", [])], " · ")
        rows.append(
            [
                text(ref_id),
                joined([link({"url": url}, label), text(ref.get("section"))], " · "),
                joined(
                    [
                        quote,
                        f'<font color="#64748b">{metrics}</font>' if metrics else "",
                    ],
                    " · ",
                ),
            ]
        )
    table(
        ["引文编号", "来源 / 章节", "摘录与指标"],
        rows,
        [12, 24, 64],
        True,
        heading=f"附录 B：证据引文溯源目录（{len(evidence)} 条）",
    )
    if context["is_v26"]:
        story.append(
            p(
                f"附录 C：次要已检 PR、待修项与排除审计（次要 {len(secondary_prs)} 条"
                f" · 待修 {len(context['pr_issues'])} 条 · 排除 {len(excluded_prs)} 条）",
                "entry",
            )
        )
        story.append(
            p(f"C.1 次要 / 相关已检 PR（全量 1–2 句轻摘要；{len(secondary_prs)} 条）", "v26Head")
        )
        for item in secondary_prs:
            badges = [badge(_v2_pr_state(item))] if _v2_pr_state(item) else []
            for key, mapping in (("vllm_status", _V2_VLLM), ("ascend_applicability", _V2_ASCEND)):
                if item.get(key):
                    badges.append(badge(*mapping.get(item[key], (item[key], "gray"))))
            story.extend(
                [
                    p(
                        joined(
                            [
                                f"[{text(item.get('pr_id'))}]",
                                link(item),
                                text(item.get("title")),
                                *badges,
                                check_badges(item),
                            ],
                            " · ",
                        ),
                        "v26Head",
                        True,
                    ),
                    secondary_body(item),
                ]
            )
        if not secondary_prs:
            story.append(p("本次暂无次要已检 PR。", "meta"))
        if context["pr_issues"]:
            story.append(
                p(f"C.2 核心待修 / 核查失败 PR（{len(context['pr_issues'])} 条）", "v26Head")
            )
            issue_entries(context["pr_issues"])
        if excluded_prs:
            story.append(p(f"C.3 已排除 PR 审计（{len(excluded_prs)} 条）", "v26Head"))
            exclusion_entries(excluded_prs, pr_excluded_limit)
        if context["legacy_archive"]:
            story.append(p("C.4 历史归档兼容", "v26Head"))
            for item in context["legacy_archive"]:
                story.extend(
                    [
                        p(
                            joined(
                                [link(item), text(item.get("title")), text(_v2_pr_state(item))],
                                " · ",
                            ),
                            "v26Head",
                            True,
                        ),
                        p(item.get("archive_reason"), "v26Body"),
                    ]
                )
    elif context["archive"]:
        table(
            ["PR", "标题", "状态 / 原因"],
            [
                [
                    link(card),
                    text(card.get("title")),
                    joined(
                        [
                            text(_v2_pr_state(card)),
                            text(_compact_excerpt(sanitize_prose(card.get("archive_reason")), 90)),
                        ],
                        " — ",
                    ),
                ]
                for card in context["archive"]
            ],
            [22, 34, 44],
            True,
            heading=f"附录 C：归档 / 低优先级或待补充 PR 索引（{len(context['archive'])} 条）",
        )
    coverage = appendices.get("retrieval_coverage_summary") or {}
    appendix_d_start = len(story)
    if context["is_v26"]:
        coverage_items = [
            *_v26_coverage_rows(coverage, context),
            *_v26_budget_rows(coverage),
        ]
        coverage_rows = []
        for index in range(0, len(coverage_items), 2):
            row = [text(value) for item in coverage_items[index : index + 2] for value in item]
            coverage_rows.append(row if len(row) == 4 else [*row, "", ""])
        table(
            ["指标", "数值", "指标", "数值"],
            coverage_rows,
            [28, 22, 28, 22],
            True,
            heading="附录 D：检索覆盖、弹性预算与交付门禁核查详情",
            break_before=False,
        )
    else:
        table(
            [label for _, label in _V2_COVERAGE],
            [[text(coverage.get(key, 0)) for key, _ in _V2_COVERAGE]],
            [1] * len(_V2_COVERAGE),
            True,
            heading="附录 D：检索覆盖与交付门禁核查详情",
            break_before=False,
        )
    notes = sanitize_prose("\n".join(coverage.get("notes", [])))
    if notes and not context["is_v26"]:
        story.extend([p(notes, "small"), Spacer(1, 6)])
    gate = data.get("delivery_gate") or {}
    gate_badge = p(badge(*_v2_gate(gate)), "meta", True)
    gate_badge.keepWithNext = True
    story.append(gate_badge)
    metrics = _v2_gate_metrics(gate, context)
    table(
        [label for label, _ in metrics],
        [[text(value) for _, value in metrics]],
        [1] * len(metrics) if context["is_v26"] else [1, 1, 1, 1],
        True,
        heading=None,
    )
    checks_start = len(story)
    table(
        ["检查项", "状态", "说明"],
        [
            [
                text(_v2_check_label(check.get("name"))),
                badge(
                    "通过" if check.get("passed") is True else "未通过",
                    "green" if check.get("passed") is True else "orange",
                ),
                text(_v2_gate_check_detail(check, context)),
            ]
            for check in gate.get("checks", [])
        ],
        [34, 11, 55],
        True,
    )
    if gate.get("failures"):
        story.append(
            p(
                "未通过项："
                + "、".join(_v2_check_label(name) for name in dict.fromkeys(gate["failures"])),
                "small",
            )
        )

    if context["is_v26"]:
        if notes:
            story.extend([p(notes, "small"), Spacer(1, 6)])
        story.extend(p(warning, "small") for warning in context["render_warnings"])

    # Leave 1pt below the usable frame height to avoid a break on a fresh page.
    frame_limit = A4[1] - 106
    appendix_d_height = block_height(story[appendix_d_start:])
    if appendix_d_height <= frame_limit:
        required_height = appendix_d_height
    else:
        lead_height = block_height(story[appendix_d_start:checks_start])
        if checks_start < len(story) and id(story[checks_start]) in table_row_heights:
            lead_height += sum(table_row_heights[id(story[checks_start])][:2])
        elif checks_start < len(story):
            lead_height += block_height(story[checks_start : checks_start + 1])
        required_height = min(lead_height, frame_limit)
    story.insert(appendix_d_start, CondPageBreak(required_height))

    version = _compact_excerpt(sanitize_prose(data.get("version") or edition), 32)

    def decorate(canvas, document):
        canvas.saveState()
        canvas.setStrokeColor(colors.HexColor("#cbd5e1"))
        canvas.setFillColor(colors.HexColor("#64748b"))
        canvas.setFont(font, 7.5)
        canvas.line(42, 43, A4[0] - 42, 43)
        canvas.drawString(42, 29, f"研究调研报告 | {version}")
        canvas.drawRightString(A4[0] - 42, 29, f"第 {document.page} 页")
        if document.page >= 2:
            canvas.line(42, A4[1] - 35, A4[0] - 42, A4[1] - 35)
            canvas.drawString(42, A4[1] - 26, _compact_excerpt(title, 65))
        canvas.restoreState()

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = BaseDocTemplate(
        str(path),
        pagesize=A4,
        leftMargin=42,
        rightMargin=42,
        topMargin=48,
        bottomMargin=57,
        title=title,
        author="Community Research Reports",
        pageCompression=1,
        invariant=1,
    )
    # Zero frame padding makes usable width exactly A4[0] - 84, not W - 12.
    frame = Frame(
        42,
        57,
        width,
        A4[1] - 105,
        leftPadding=0,
        rightPadding=0,
        topPadding=0,
        bottomPadding=0,
        id="v2-body",
    )
    document.addPageTemplates(PageTemplate(id="research-v2", frames=[frame], onPage=decorate))
    document.build(story)
    return path
