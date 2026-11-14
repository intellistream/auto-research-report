"""Shared paragraph stream for Markdown and editable Word export."""

import html
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from zipfile import ZipFile

from sage_vllm_daily.daily_report.assembly import GROUP_FALLBACK_INTRO, GROUP_FALLBACK_TITLE

TITLE = "vLLM 与 vLLM Ascend 性能优化日报"
INTRO = "本报告按推理流程整理 vLLM 与 vLLM Ascend 的性能优化，重点说明已有开销、改动位置，以及实验能支持的收益和适用边界。"
REVIEW_SUFFIX = "需要人工核查。"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/package/2006/relationships}"
WORD_FONT = "Microsoft YaHei"
WORD_STYLES = ("Normal", "Title", "Subtitle", "Heading 1", "Heading 2", "Heading 3", "Caption")


def set_word_font(properties):
    """Explicit script fonts must not retain higher-priority theme overrides."""
    fonts = properties.get_or_add_rFonts()
    fonts.attrib.clear()
    for script in ("ascii", "hAnsi", "eastAsia", "cs"):
        fonts.set(W + script, WORD_FONT)


@dataclass(frozen=True)
class Block:
    kind: str
    text: str
    label: str = ""
    links: tuple = ()
    suffix: str = ""
    empty_chapter: bool = False

    def content_runs(self):
        if self.label:
            yield self.label, True
        yield self.text, False

    @property
    def visible_text(self):
        return (
            "".join(text for text, _ in self.content_runs())
            + ("（" + "；".join(s.label for s in self.links) + "）" if self.links else "")
            + self.suffix
        )


def chinese_number(number):
    digits = "零一二三四五六七八九"
    if number < 10:
        return digits[number]
    if number < 20:
        return "十" + (digits[number % 10] if number % 10 else "")
    if number < 100:
        return digits[number // 10] + "十" + (digits[number % 10] if number % 10 else "")
    return str(number)


def compact_numbers(labels):
    parts = []
    for prefix in ("A", "V", "P"):
        values = sorted(int(label[1:]) for label in labels if label.startswith(prefix))
        if not values:
            continue
        start = end = values[0]
        for value in [*values[1:], None]:
            if value is not None and value == end + 1:
                end = value
                continue
            parts.append(f"{prefix}{start}" + (f"—{prefix}{end}" if end != start else ""))
            start = end = value
    return "、".join(parts)


def blocks(report):
    result = [
        Block("title", TITLE),
        Block("date", f"{report.day.year} 年 {report.day.month} 月 {report.day.day} 日"),
        Block("text", INTRO),
    ]
    if report.coverage_notice:
        result.append(Block("text", report.coverage_notice))
    result.append(Block("h1", "一 本日归纳"))
    if report.overview_chapter_summary:
        result.append(Block("chapter_summary", report.overview_chapter_summary, "问题总结："))
    if report.summary:
        result.append(Block("summary", report.summary))
    if not report.summary:
        result.append(Block("text", "本日无收录条目。"))
    result.extend(
        [
            Block("h1", "二 推理流程与优化位置"),
            *(
                [Block("chapter_summary", report.flow_chapter_summary, "问题总结：")]
                if report.flow_chapter_summary
                else []
            ),
            Block("image", "flow.png"),
            Block("caption", "图 1 单个请求的推理主线与优化位置"),
            Block("text", "推测解码：准备候选草稿 → 主模型批量验证 → 接受或拒绝候选并输出。"),
            Block(
                "text",
                "常规生成与推测解码是可选分支。图中 A、V 对应正文工程条目，每项只标一次。P 对应论文。",
            ),
        ]
    )
    if report.coverage_notice and report.coverage_notice.startswith("【未审核预览】"):
        positions = [
            chapter.title
            + "："
            + compact_numbers([entry.number for group in chapter.groups for entry in group.entries])
            for chapter in report.chapters
            if chapter.groups
        ]
        result.append(
            Block("text", "本次预览的初步栏目与编号对应如下：" + "；".join(positions) + "。")
        )
    provisional = [
        entry.number
        + "（"
        + (
            "按标题线索暂列"
            if entry.card.content.location_basis == "title_hint"
            else "无分类及标题线索，暂列"
        )
        + chapter.title.split(" ", 1)[1]
        + "）"
        for chapter in report.chapters
        for group in chapter.groups
        for entry in group.entries
        if entry.card.content.location_basis in {"title_hint", "default_scheduling"}
        and not entry.card.content.reader_checked
    ]
    if provisional:
        result.append(
            Block(
                "text",
                "以下条目缺少可用的上游一级分类，图中位置为临时安排，仍待分类核对："
                + "；".join(provisional)
                + "。",
            )
        )
    for chapter in report.chapters:
        result.append(Block("h1", chapter.title, empty_chapter=not chapter.groups))
        if chapter.chapter_summary:
            result.append(Block("chapter_summary", chapter.chapter_summary, "问题总结："))
        if chapter.intro not in {
            "",
            GROUP_FALLBACK_INTRO,
            "本章条目按下列主题展开，具体事实见各条正文。",
        }:
            result.append(Block("chapter_intro" if chapter.groups else "text", chapter.intro))
        if not chapter.groups:
            text = (
                "本日未收录新的相关论文。"
                if chapter.key == "papers"
                else "本日未收录该环节的新优化。"
            )
            if report.coverage_notice:
                text = "本次交付范围内未收录该章条目；来源范围见报告开头说明。"
            result.append(Block("text", text))
        for i, group in enumerate(chapter.groups, 1):
            has_group_heading = chapter.key != "papers" and group.title != GROUP_FALLBACK_TITLE
            if has_group_heading:
                result.append(Block("h2", f"（{chinese_number(i)}）{group.title}"))
            for entry in group.entries:
                c = entry.card.content
                suffix = REVIEW_SUFFIX if entry.card.needs_review and not c.reader_checked else ""
                result.append(
                    Block(
                        "h3" if has_group_heading else "h2",
                        entry.number + " " + c.title_zh,
                    )
                )
                if c.title_status == "failed":
                    result.append(
                        Block("text", "该条中文展示标题生成未完成，原始标题保存在运行记录中。")
                    )
                if c.body is not None:
                    result.append(Block("body", c.body))
                    result.append(
                        Block("text", "来源：", links=tuple(c.source_links), suffix=suffix)
                    )
                    continue
                result.extend(
                    [
                        Block("field", c.problem, "问题："),
                        Block("field", c.optimization, "优化方法："),
                        Block(
                            "field",
                            c.effects_and_limits,
                            "效果与边界：",
                            tuple(c.source_links),
                            suffix,
                        ),
                    ]
                )
    return result


def front_matter_sources(report):
    """Use the exact delivered text, including provisional position notices."""
    flow = []
    in_flow = False
    for block in blocks(report):
        if block.kind == "h1":
            if in_flow:
                break
            in_flow = block.text == "二 推理流程与优化位置"
            continue
        if in_flow and block.kind not in {"image", "chapter_summary"}:
            flow.append(block.visible_text)
    return {"overview": report.summary, "flow": "\n".join(flow)}


def escape(text):
    value = html.escape(text, quote=False)
    return (
        re.sub(r"([\\`*_{}\[\]()#+.!|>~-])", r"\\\1", value)
        .replace("\n", "<br>")
        .replace("\r", "&#13;")
    )


def markdown(report):
    lines = []
    for b in blocks(report):
        prefix = {"title": "# ", "h1": "## ", "h2": "### ", "h3": "#### "}.get(b.kind, "")
        if b.kind == "body":
            lines.extend(["\n\n".join(escape(p) for p in b.text.split("\n\n")), ""])
            continue
        if b.kind == "summary":
            lines.extend([b.text, ""])
            continue
        if b.kind == "image":
            line = "![单个请求的推理主线与优化位置](flow.png)"
        else:
            line = prefix + "".join(
                f"**{escape(text)}**" if bold else escape(text) for text, bold in b.content_runs()
            )
            if b.links:
                line += (
                    "（"
                    + "；".join(
                        f"[{escape(s.label)}](<{html.escape(s.url, quote=False)}>)" for s in b.links
                    )
                    + "）"
                )
        lines.extend([line + escape(b.suffix), ""])
    return "\n".join(lines)


def word_blocks(report):
    for block in blocks(report):
        if block.kind in {"summary", "body"}:
            for paragraph in block.text.split("\n\n"):
                if paragraph:
                    yield Block("text", paragraph)
        else:
            yield block


def word(report, output, image):
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Inches, Pt, RGBColor

    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Inches(8.27), Inches(11.69)
    section.top_margin = section.bottom_margin = Cm(1.8)
    section.left_margin = section.right_margin = Cm(2.0)
    defaults = doc.styles.element.find(W + "docDefaults/" + W + "rPrDefault/" + W + "rPr")
    set_word_font(defaults)
    for name in WORD_STYLES:
        style = doc.styles[name]
        set_word_font(style.element.get_or_add_rPr())
        linked = style.element.find(W + "link")
        if linked is not None:
            target = doc.styles.element.find(f"{W}style[@{W}styleId='{linked.get(W + 'val')}']")
            set_word_font(target.get_or_add_rPr())
        style.font.color.rgb = RGBColor(0, 0, 0)
        style.font.size = Pt(
            {"Title": 19, "Heading 1": 14, "Heading 2": 11.5, "Heading 3": 11}.get(name, 10.5)
        )
        style.paragraph_format.space_after = Pt(5)
        if name.startswith("Heading"):
            style.paragraph_format.space_before = Pt(12 if name == "Heading 1" else 8)
        for border in list(style.element.findall(".//" + qn("w:pBdr"))):
            border.getparent().remove(border)
    doc.styles["Normal"].paragraph_format.line_spacing = 1.12
    doc.styles["Title"].paragraph_format.space_after = Pt(8)
    doc.styles["Title"].paragraph_format.line_spacing = 1.0
    for b in word_blocks(report):
        style = {
            "title": "Title",
            "date": "Subtitle",
            "h1": "Heading 1",
            "h2": "Heading 2",
            "h3": "Heading 3",
            "caption": "Caption",
        }.get(b.kind)
        para = doc.add_paragraph(style=style)
        if b.kind in {"image", "caption"}:
            para.alignment = WD_ALIGN_PARAGRAPH.CENTER
        if b.kind == "image":
            para.paragraph_format.keep_with_next = True
            para.add_run().add_picture(str(image), width=Inches(5.25))
            continue
        if b.kind == "caption":
            para.paragraph_format.keep_with_next = False
        if b.kind in {"chapter_intro", "chapter_summary"}:
            para.paragraph_format.keep_with_next = True
        if b.empty_chapter:
            para.paragraph_format.space_before = Pt(6)
            para.paragraph_format.space_after = Pt(3)
        if b.kind == "field":
            para.paragraph_format.keep_together = True
        for text, bold in b.content_runs():
            run = para.add_run(text)
            if bold:
                run.bold = True
        if b.links:
            para.add_run("（")
            for i, link in enumerate(b.links):
                if i:
                    para.add_run("；")
                rel = para.part.relate_to(
                    link.url,
                    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
                    is_external=True,
                )
                hyperlink = OxmlElement("w:hyperlink")
                hyperlink.set(qn("r:id"), rel)
                run = OxmlElement("w:r")
                props = OxmlElement("w:rPr")
                color = OxmlElement("w:color")
                color.set(qn("w:val"), "0563C1")
                props.append(color)
                run.append(props)
                text = OxmlElement("w:t")
                text.text = link.label
                run.append(text)
                hyperlink.append(run)
                para._p.append(hyperlink)
            para.add_run("）")
        if b.suffix:
            para.add_run(b.suffix)
    # Include ordinary runs and OOXML hyperlinks; do not rely on app theme inheritance.
    for run in doc.element.iter(W + "r"):
        if run.find(W + "t") is not None:
            set_word_font(run.get_or_add_rPr())
    doc.save(output)


def verify_exports(report, directory):
    from PIL import Image

    directory = Path(directory)
    if (directory / "report.md").read_text(encoding="utf-8") != markdown(report):
        raise ValueError("Markdown differs from frozen report")
    with ZipFile(directory / "report.docx") as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
        styles = ET.fromstring(archive.read("word/styles.xml"))
        properties = [styles.find(W + "docDefaults/" + W + "rPrDefault/" + W + "rPr")]
        for name in WORD_STYLES:
            style = styles.find(f"{W}style[@{W}styleId='{name.replace(' ', '')}']")
            properties.append(style.find(W + "rPr") if style is not None else None)
            linked = style.find(W + "link") if style is not None else None
            if linked is not None:
                target = styles.find(f"{W}style[@{W}styleId='{linked.get(W + 'val')}']")
                properties.append(target.find(W + "rPr") if target is not None else None)
        properties.extend(
            run.find(W + "rPr") for run in root.iter(W + "r") if run.find(W + "t") is not None
        )
        expected_fonts = {W + script: WORD_FONT for script in ("ascii", "hAnsi", "eastAsia", "cs")}
        for props in properties:
            fonts = props.find(W + "rFonts") if props is not None else None
            if fonts is None or fonts.attrib != expected_fonts:
                raise ValueError("Word font settings differ from the explicit report font")
        captions = {b.visible_text for b in blocks(report) if b.kind == "caption"}
        actual = []
        for para in root.iter(W + "p"):
            # Preserve tabs and line breaks introduced for raw text.
            text = "".join(
                n.text or ""
                if n.tag == W + "t"
                else "\n"
                if n.tag == W + "br"
                else "\t"
                if n.tag == W + "tab"
                else ""
                for n in para.iter()
            )
            if para.find(".//" + W + "drawing") is not None or text in captions:
                alignment = para.find(W + "pPr/" + W + "jc")
                if alignment is None or alignment.get(W + "val") != "center":
                    raise ValueError("Word figure or caption is not centered")
            if text:
                actual.append(text)
        if actual != [
            b.visible_text.replace("\r\n", "\n").replace("\r", "\n")
            for b in word_blocks(report)
            if b.kind != "image"
        ]:
            raise ValueError("Word text differs from frozen report")
        rels = ET.fromstring(archive.read("word/_rels/document.xml.rels"))
        actual_links = {r.attrib["Target"] for r in rels if r.attrib["Type"].endswith("/hyperlink")}
        expected_links = {s.url for b in blocks(report) for s in b.links}
        if actual_links != expected_links:
            raise ValueError("Word sources differ from original links")
        by_rel = {r.attrib["Id"]: r.attrib["Target"] for r in rels}
        relationship_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
        actual_pairs = [
            (
                "".join(t.text or "" for t in link.iter(W + "t")),
                by_rel[link.attrib[relationship_ns + "id"]],
            )
            for link in root.iter(W + "hyperlink")
        ]
        expected_pairs = [(s.label, s.url) for b in blocks(report) for s in b.links]
        if actual_pairs != expected_pairs:
            raise ValueError("Word link labels and targets differ from original ordered sources")
        media = [n for n in archive.namelist() if n.startswith("word/media/")]
        if len(media) != 1 or archive.read(media[0]) != (directory / "flow.png").read_bytes():
            raise ValueError("Word diagram image mismatch")
    with Image.open(directory / "flow.png") as image:
        if image.size != (2200, 2100):
            raise ValueError("diagram image dimensions changed")
