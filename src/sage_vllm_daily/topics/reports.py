"""Shared research-query formatting and standalone HTML export."""

import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import escape
from urllib.parse import urlsplit

from markdown_it import MarkdownIt

from .pr_evidence import pr_markdown_blocks
from .quality import _REASONS


def digest(value):
    encoded = (
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


def _http_url(value):
    if not isinstance(value, str):
        raise ValueError("reference.url: expected public HTTP(S) source")
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or "@" in parsed.netloc
        or any(
            character.isspace() or unicodedata.category(character) == "Cc" for character in value
        )
    ):
        raise ValueError("reference.url: expected public HTTP(S) source")


def reader_safe_url(value):
    """Invalid source URLs remain readable as plain titles, never active links."""
    try:
        _http_url(value)
    except ValueError:
        return None
    return value


def reader_markdown_text(value):
    """A shared plain-text Markdown subset; renderers still escape every character."""
    lines = []
    for token in MarkdownIt("commonmark", {"html": False}).parse(pr_markdown_blocks(value)):
        if token.type == "fence" and token.info.strip().casefold() == "mermaid":
            lines.append("作者提供了架构图，图示细节未独立核验。")
        elif token.type in {"fence", "code_block"}:
            lines.append(token.content.rstrip())
        elif token.type == "inline":
            parts, links = [], []
            for child in token.children or []:
                if child.type in {"text", "code_inline"}:
                    parts.append(child.content)
                elif child.type in {"softbreak", "hardbreak"}:
                    parts.append("\n")
                elif child.type == "link_open":
                    links.append(reader_safe_url(child.attrGet("href")))
                elif child.type == "link_close" and links:
                    if url := links.pop():
                        parts.append("（" + url + "）")
                elif child.type == "image":
                    parts.append(child.content)
            lines.append("".join(parts))
    return re.sub(r"\n{2,}", "\n", "\n".join(lines)).strip()


def reader_pr_text(progress, field, default="本次尚未形成该项总结。"):
    text = progress.get(field) or default
    # New fallback cards have already been transcribed before clipping. Parsing
    # them twice would reinterpret code identifiers such as __init__ as bold.
    return text if progress.get("textFormat") == "plain" else reader_markdown_text(text)


def reader_quality_lines(report):
    quality = report.get("quality", {})
    status = quality.get("status", "unknown")
    labels = {
        "sufficient": "研究质量：证据充分（限本次检索与阅读范围）。",
        "limited": "研究质量受限：仅形成部分有据回答，不能视为完整综述。",
        "insufficient": "研究证据不足：尚未完整回答问题，不能视为完整综述。",
        "unavailable": "研究综合不可用：尚未形成可核查结论，不能视为完整综述。",
        "unknown": "研究质量未知：旧版报告未记录质量状态。",
    }
    yield labels.get(status, "研究质量未知：未能识别质量状态。")
    outputs = {
        "mechanism_comparison": "机制比较",
        "evidence_limits": "证据与适用边界",
        "minimal_validation": "最小验证方案",
        "papers": "论文证据",
        "papers_read": "论文原文阅读",
        "papers_cited_in_body": "已读论文的正文引用与独立审阅",
        "paper_reading_review": "论文阅读核查",
        "substantive_body": "实质研究正文",
        "direct_evidence": "直接证据",
        "valid_citations": "有效来源引用",
        "research_questions": "研究问题",
        "independent_review": "独立审阅",
        "research_synthesis": "研究综合",
        "complete_sources": "完整来源覆盖",
        "research_budget": "研究预算与时间",
        "source_traceability": "来源可追溯性",
        "local_claim_review": "局部声明核验",
    }
    outputs.update(
        {
            f"question:{row['id']}": "研究问题"
            for row in report.get("queryPlan", {}).get("questions", [])
        }
    )
    missing = quality.get("missingRequirements", [])
    if missing:
        labels = list(dict.fromkeys(outputs.get(item, "其他证据要求") for item in missing))
        yield (
            "待补齐："
            + "、".join(labels[:4])
            + (f"等 {len(missing)} 项。" if len(labels) > 4 else "。")
        )
    warnings = report.get("needsReview", [])
    reasons = quality.get("reasonCodes", [])
    if warnings or reasons:
        yield f"核验记录：{len(warnings)} 条待复核，{len(reasons)} 类限制；详见文末核验诊断附录与 JSON。"


def reader_diagnostic_sections(report):
    rows = [
        (_REASONS.get(code, str(code)), [])
        for code in report.get("quality", {}).get("reasonCodes", [])
    ]
    rows.extend(
        (
            "待复核："
            + warning.get("sourceId", "")
            + " · "
            + warning.get("path", "")
            + " · "
            + warning.get("reason", warning.get("reasonCode", "")),
            [],
        )
        for warning in report.get("needsReview", [])
    )
    rows.extend(
        (
            "已撤回（保留修订记录）：" + warning.get("path", "") + " · " + warning.get("claim", ""),
            [],
        )
        for warning in report.get("withdrawnClaims", [])
    )
    if rows:
        yield "核验诊断附录", rows


def reader_research_sections(report):
    """The same full research prose, in the same order, for HTML and PDF."""
    if report.get("abstract"):
        yield "摘要", [(report["abstract"], report.get("abstractSourceIds", []))]
    if report.get("researchQuestions"):
        yield "研究问题", [(text, []) for text in report["researchQuestions"]]
    for section in report.get("sections", []):
        rows = [(text, []) for text in section.get("paragraphs", [])]
        if rows:
            text, _ids = rows[-1]
            rows[-1] = (text, section.get("sourceIds", []))
        yield section.get("title", "研究正文"), rows
    if report.get("taxonomy"):
        rows = []
        for item in report["taxonomy"]:
            for key, label in (
                ("problem", "问题"),
                ("approach", "方法"),
                ("tradeoff", "取舍与边界"),
            ):
                if item.get(key):
                    ids = item.get("sourceIds", []) if key == "tradeoff" else []
                    rows.append((f"{label}：{item[key]}", ids))
        yield "方法分类", rows


COMPARISON_HEADERS = ("方法/路线", "核心机制", "工程实现状态", "硬件/平台条件", "证据等级", "来源")
COMPARISON_FIELDS = ("method", "mechanism", "implementation", "platform", "evidenceLevel")
EVIDENCE_DEPTH_LABELS = {
    "full_text_sections": "全文核心章节（未复现）",
    "abstract_only": "仅摘要",
    "metadata_excerpt": "PR 作者描述（未核验 diff）",
    "mixed": "混合来源（见阅读范围）",
}


def reader_comparison_tables(report):
    for table in report.get("comparisonTables", []):
        rows = []
        for row in table.get("rows", []):
            cells = [str(row.get(key, "未证实")) for key in COMPARISON_FIELDS]
            cells[-1] = EVIDENCE_DEPTH_LABELS.get(cells[-1], cells[-1])
            rows.append((cells, row.get("sourceIds", [])))
        if rows:
            yield table.get("title", "方法与工程边界对比"), rows


def reader_appendix_sections(report):
    methodology = report.get("methodology", {})
    rows = []
    for key, label in (
        ("type", "研究类型"),
        ("searchDate", "检索日期"),
        ("scope", "范围"),
        ("searchStrategy", "检索策略"),
        ("synthesis", "综合方法"),
        ("inclusionCriteria", "纳入条件"),
        ("exclusionCriteria", "排除条件"),
    ):
        value = methodology.get(key)
        if value:
            values = value if isinstance(value, list) else [value]
            for text in values:
                rows.append((f"{label}：{text}", []))
    if rows:
        yield "检索与综合方法", rows
    if report.get("limitations"):
        yield "局限性", [(text, []) for text in report["limitations"]]


def reader_gap_label(report, gap):
    review = report.get("review", {})
    approved = review.get("status") == "approved" and any(
        row.get("gapId") == gap.get("id") and row.get("verdict") == "supported"
        for row in review.get("gapAssessments", [])
    )
    return "本次证据范围内的待验证问题" if approved else "待核查研究线索：尚未获完整证据支持。"


def query_coverage_lines(report):
    coverage = report["coverage"]
    yield f"检索区间（北京时间） {coverage['startDate']} 至 {coverage['endDate']}"
    if coverage["searchTerms"]:
        yield "检索词 " + "、".join(coverage["searchTerms"])
    statuses = {"complete": "已完成", "limited": "覆盖受限", "unavailable": "暂不可用"}
    for source in coverage["sources"]:
        label = source.get("repository") or source["source"]
        status = statuses[source["status"]]
        count = f"收录 {source['returned']} 条"
        if source.get("total") is not None:
            count += f"，来源报告 {source['total']} 条匹配"
        parts = [label, status, count, source["note"]]
        yield " · ".join(part for part in parts if part)


def _beijing_day(value):
    if len(value) == 10:
        return value
    return datetime.fromisoformat(value).astimezone(timezone(timedelta(hours=8))).date().isoformat()


def query_evidence_groups(report):
    paper_items = [
        (paper, f"首次提交于 {_beijing_day(paper['publishedAt'])} · {_paper_scope(paper)}")
        for paper in report.get("papers", [])
    ]
    yield "papers", "论文进展", paper_items, "本次检索范围内没有可展示的论文。"
    states = {"open": "开放", "merged": "已合入", "closed": "已关闭"}
    events = {"created": "创建", "updated": "更新", "merged": "合入", "closed": "关闭"}
    pr_items = []
    for pr in report.get("pullRequests", []):
        recent_event = f"{_beijing_day(pr['eventAt'])} {events[pr['event']]}"
        description = (
            f"{pr['repository']} #{pr['number']} · {recent_event} · 当前状态 {states[pr['state']]}"
        )
        summary = re.sub(
            r"^#{1,6}\s+(?:What this PR does\s*/\s*why we need it\??|Purpose)\s+",
            "",
            pr["summary"],
            flags=re.IGNORECASE,
        )
        if len(summary) > 450:
            summary = summary[:450].rstrip() + " […]"
        if summary:
            description += " · 作者说明节选"
        pr_items.append(({**pr, "summary": summary}, description))
    yield "pull-requests", "近期 PR 历史", pr_items, "本次检索范围内没有可展示的 PR。"


def query_gap_notice(report):
    review_status = report.get("review", {}).get("status")
    review_notices = {
        "needs_revision": "本次研究缺口的依据仍需核查。",
        "needs_review": "本次研究缺口的依据仍需核查。",
        "unavailable": "本次研究缺口的证据审查尚未完成。",
        "insufficient_evidence": "现有材料不足以形成有证据支持的研究缺口。",
    }
    if review_status in review_notices:
        return review_notices[review_status]
    return {
        "unavailable": "综合分析暂不可用。可以通过论文和 PR 原始链接继续核查。",
        "insufficient_evidence": "本次检索证据不足，尚未形成有来源支撑的研究缺口。",
        "generated": "本次综合未形成有来源支撑的研究缺口。",
    }.get(report.get("synthesisStatus"), "本次尚未形成有来源支撑的研究缺口。")


def query_process_sections(report):
    """Select public provenance fields for matching HTML and PDF disclosures."""
    generation = report.get("generation", {})
    provenance = []
    if generation.get("capturedAt"):
        cutoff = datetime.fromisoformat(generation["capturedAt"]).astimezone(
            timezone(timedelta(hours=8))
        )
        provenance.append((f"检索截止时间 {cutoff:%Y-%m-%d %H:%M:%S}（北京时间）", []))
    if generation.get("model"):
        model = " · ".join(
            str(value) for value in (generation.get("provider"), generation["model"]) if value
        )
        provenance.append((f"综合模型 {model}", []))
    if provenance:
        yield "报告生成记录", provenance

    process = report.get("researchProcess")
    if process is not None:
        rounds = process.get("supplementRounds", [])
        if not rounds:
            yield "补查记录", [("本次未追加检索。", [])]
        statuses = {"complete": "已完成", "limited": "覆盖受限", "unavailable": "暂不可用"}
        for round_ in rounds:
            rows = [(f"补查原因 {round_['reason']}", [])]
            for query in round_["queries"]:
                source = query.get("repository") or query["source"]
                status = statuses.get(query["status"], query["status"])
                rows.append(
                    (
                        f"{source} · 检索词 {query['query']} · {status} · 返回 {query['returned']} 条",
                        [],
                    )
                )
            ids = round_["addedSourceIds"]
            rows.append((f"本轮新增 {len(ids)} 条来源。", ids))
            yield f"第 {round_['round']} 轮补查", rows
        if process.get("stopReason"):
            reasons = {
                "completed": "已完成本次调研与证据审查。",
                "deadline": "已达到本次调研时间预算。",
                "supplement_limit": "已达到本次补查轮数上限。",
                "model_unavailable": "模型综合暂不可用。",
                "review_unavailable": "证据审查暂不可用。",
                "review_rejected": "本轮证据审查仍有待核查意见。",
                "insufficient_evidence": "本次材料不足以支撑综合结论。",
                "no_new_queries": "当前没有可继续执行的补查检索词。",
                "source_unavailable": "补查来源暂不可用。",
                "citation_error": "稿件引用未通过来源匹配检查。",
            }
            reason = reasons.get(process["stopReason"], process["stopReason"])
            yield "补查停止原因", [(reason, [])]

    review = report.get("review")
    if review is None:
        return
    labels = {
        "approved": "本轮证据审查通过",
        "needs_review": "仍需核查",
        "unavailable": "审查未完成",
        "insufficient_evidence": "证据不足",
    }
    rows = [
        (labels.get(review["status"], review["status"]), []),
        (
            f"已补查 {review['roundsUsed']} 轮 · "
            + ("已执行一次修订" if review["revisionUsed"] else "本次未执行修订"),
            [],
        ),
    ]
    if review.get("evidenceIds"):
        rows.append(("引用匹配表示能找到本次审查使用的来源。", review["evidenceIds"]))
    if review.get("notice"):
        rows.append((review["notice"], []))
    if "reviewedGapCount" in review:
        rows.append((f"已核查 {review['reviewedGapCount']} 项研究问题。", []))
    yield "自动证据审查", rows
    gap_titles = {gap["id"]: gap["title"] for gap in report["gaps"] if "id" in gap}
    verdicts = {
        "supported": "本次所给证据支持的待验证问题",
        "unsupported": "当前表述缺少相应证据支持",
        "needs_evidence": "需要补充证据",
    }
    for index, assessment in enumerate(review.get("gapAssessments", []), 1):
        title = gap_titles.get(assessment["gapId"], f"第 {index} 项研究问题")
        verdict = verdicts.get(assessment["verdict"], assessment["verdict"])
        yield (
            f"研究问题核验 · {title}",
            [(verdict, []), (assessment["reason"], assessment.get("sourceIds", []))],
        )
    checks = review.get("checks", [])
    for check in checks:
        status = "本轮通过" if check["approved"] else "仍有待核查意见"
        if "reviewedGapCount" in check:
            status += f" · 已核查 {check['reviewedGapCount']} 项研究问题"
        rows = [(status, check.get("evidenceIds", []))]
        citation_check = check.get("citationCheck")
        if citation_check is not None:
            ids = citation_check["sourceIds"]
            rows.append(
                (
                    f"程序引用检查 · 已检查 {citation_check['checkedStatements']} 项带引文表述"
                    f" · 能找到 {len(set(ids))} 个来源",
                    ids,
                )
            )
        yield (
            f"第 {check['pass']} 次审查",
            [*rows, *_review_issue_rows(check["issues"])],
        )
    if not checks:
        issues = list(_review_issue_rows(review.get("issues", [])))
        if issues:
            yield "待核查意见", issues


def _review_issue_rows(issues):
    labels = {
        "unsupported_claim": "结论依据",
        "overstated_gap": "研究缺口范围",
        "scope_mismatch": "适用范围",
        "missing_evidence": "证据缺失",
        "citation_error": "来源引用",
    }
    for issue in issues:
        label = labels.get(issue["kind"], issue["kind"])
        yield f"{label} · 待核查表述 {issue['claim']}", []
        yield issue["reason"], issue.get("sourceIds", [])


def reader_metadata(report):
    coverage = report.get("coverage", {})
    start = coverage.get("startDate", report.get("asOf", ""))
    end = coverage.get("endDate", report.get("asOf", ""))
    scope = (
        "论文核心章节/摘要与 PR 作者说明"
        if any(
            row.get("readDepth") == "full_text_sections" and row.get("readStatus") == "read"
            for row in report.get("evidenceReadings", [])
        )
        else "论文摘要与 PR 作者说明"
    )
    parts = [f"{start} 至 {end}", scope, "有限检索"]
    if any(source["status"] == "unavailable" for source in coverage.get("sources", [])):
        parts.append("部分来源暂不可用")
    if report.get("review", {}).get("status") in ("needs_review", "unavailable"):
        parts.append("综合结论待核查")
    return " · ".join(parts)


def _paper_scope(paper):
    if paper.get("readDepth") == "full_text_sections" and paper.get("readStatus") == "read":
        return "预印本摘要 · 已读全文核心章节"
    return "arXiv 摘要"


def reader_pr_entries(report):
    progress = {entry["sourceId"]: entry for entry in report.get("prProgress", [])}
    entries = []
    for key, _heading, items, _empty in query_evidence_groups(report):
        if key != "pull-requests":
            continue
        for source, metadata in items:
            entry = progress.get(source.get("id"), {})
            entries.append((source, metadata, entry))
    return sorted(entries, key=lambda row: row[2].get("status") != "reviewed")


def reader_pr_groups(report):
    entries = reader_pr_entries(report)
    classified = "prCoverage" in report or any("relevance" in row[2] for row in entries)
    if not classified:
        return None
    groups = {key: [] for key in ("direct", "related", "excluded", "pending")}
    for row in entries:
        relevance = row[2].get("relevance", "pending")
        groups.get(relevance, groups["pending"]).append(row)
    return groups


def reader_pr_coverage(groups):
    if groups is None:
        return None
    fetched = sum(len(entries) for entries in groups.values())
    pending = len(groups["pending"])
    direct = len(groups["direct"])
    summarized = sum(row[2].get("status") == "reviewed" for row in groups["direct"])
    return (
        f"本次获取 {fetched} 条 PR 候选，已筛选 {fetched - pending} 条。"
        f"直接相关 {direct} 条（已总结 {summarized} 条，待总结 {direct - summarized} 条），"
        f"相关背景 {len(groups['related'])} 条，已排除 {len(groups['excluded'])} 条，"
        f"待筛选 {pending} 条。"
    )


def reader_inventory_reason(progress, relevance):
    defaults = {
        "related": "当前作为相关背景材料。",
        "excluded": "本次判断为与研究问题无直接关联。",
        "pending": "尚未完成相关性筛选，需要人工核查。",
    }
    return progress.get("relevanceReason") or defaults[relevance]


def reader_sources(report):
    return {
        source["id"]: source
        for source in [
            *report.get("references", []),
            *report.get("papers", []),
            *report.get("pullRequests", []),
        ]
        if "id" in source
    }


def reader_gaps(report):
    # Preserve saved material even when review fails; label each gap honestly.
    return report.get("gaps", [])


def reader_excerpt(text, limit=320):
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit].rstrip() + " […]"


def html_report(report):
    """Render saved research prose, evidence and limitations with safe links."""

    def p(text, css_class=None):
        attribute = f' class="{css_class}"' if css_class else ""
        return f"<p{attribute}>{escape(str(text))}</p>"

    def source_link(url, title):
        url = reader_safe_url(url)
        if url is None:
            return escape(str(title))
        return (
            f'<a href="{escape(url, quote=True)}" target="_blank" '
            f'rel="noopener noreferrer">{escape(str(title))}</a>'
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
            links.append(source_link(source.get("url"), title))
        return '<p class="citations">' + " · ".join(links) + "</p>" if links else ""

    css = """
*{box-sizing:border-box}
html{width:100%;color:#203b33;background:#fff}
body{width:100%;max-width:54rem;margin:2rem auto;padding:0 clamp(1rem,4vw,2rem);font-family:system-ui,-apple-system,'Microsoft YaHei',sans-serif;line-height:1.8;overflow-wrap:anywhere}
article,section,nav,dl,dd{min-width:0;max-width:100%}
h1{font-size:clamp(1.5rem,5vw,2.15rem);line-height:1.35;margin:0 0 .75rem}
h2{font-size:1.35rem;margin:2rem 0 1rem;padding-bottom:.4rem;border-bottom:1px solid #dbe5dd}
h3{font-size:1.05rem;line-height:1.6;margin:0 0 .35rem}
p{margin:.45rem 0}
a{color:#23684f;text-underline-offset:.15em;overflow-wrap:anywhere}
.meta,.citations{color:#61746c;font-size:.85rem}
.quality{border-left:4px solid #b78229;background:#fff9ec;padding:.75rem 1rem;margin:1rem 0}
nav{display:flex;flex-wrap:wrap;gap:.5rem 1.25rem;margin:1rem 0 1.5rem}
.pr-entry{border-left:3px solid #bdd3c5;padding:0 0 0 1rem;margin:1.5rem 0 2rem}
dl{margin:.75rem 0 0}
dt{font-weight:650;color:#304e40}
dd{margin:.15rem 0 .8rem}
.paper,.gap,.pr-candidate{margin:1.25rem 0}
.pr-inventory{margin:1.25rem 0}
.pr-inventory summary{cursor:pointer;font-weight:650;color:#304e40}
.comparison-scroll{overflow-x:auto;margin:1rem 0}.comparison{border-collapse:collapse;width:100%;min-width:650px;table-layout:fixed}
.comparison th,.comparison td{border:1px solid #c5d8cb;padding:.5rem;vertical-align:top;overflow-wrap:anywhere}.comparison th{background:#edf4ef}
@media(max-width:600px){body{margin:1.25rem auto}h2{font-size:1.2rem}.pr-entry{padding-left:.75rem}}
@page{size:A4;margin:20mm}
@media print{body{max-width:none;margin:0;padding:0;font-size:10pt}nav{display:none}h2,h3,dt{break-after:avoid}a{color:inherit}.pr-entry{border-left:0;padding-left:0}}
"""
    research_sections = list(reader_research_sections(report))
    anchors = (
        (["abstract"] if report.get("abstract") else [])
        + (["research-questions"] if report.get("researchQuestions") else [])
        + [f"section-{index}" for index in range(1, len(report.get("sections", [])) + 1)]
        + (["taxonomy"] if report.get("taxonomy") else [])
    )
    chunks = [
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>{escape(report.get('title', '主题研究'))}</title><style>{css}</style></head><body><article>",
        f"<h1>{escape(report.get('title', '主题研究'))}</h1>",
        '<aside class="quality" aria-label="研究质量">',
        *(p(line) for line in reader_quality_lines(report)),
        "</aside>",
        p(reader_metadata(report), "meta"),
        p("原始问题：" + report.get("query", ""), "meta"),
        '<nav aria-label="调研报告目录">',
        *(
            f'<a href="#{anchor}">{escape(heading)}</a>'
            for anchor, (heading, _) in zip(anchors, research_sections, strict=True)
        ),
        '<a href="#pull-requests">PR 进展</a>',
        '<a href="#papers">相关论文</a><a href="#gaps">Research Gap</a></nav>',
    ]
    for anchor, (heading, rows) in zip(anchors, research_sections, strict=True):
        chunks.append(f'<section id="{anchor}"><h2>{escape(heading)}</h2>')
        for text, ids in rows:
            chunks.extend([p(text), evidence_links(ids)])
        chunks.append("</section>")
    for heading, rows in reader_comparison_tables(report):
        chunks.append(
            f'<section><h2>{escape(heading)}</h2><div class="comparison-scroll"><table class="comparison"><thead><tr>'
        )
        chunks.extend(f'<th scope="col">{escape(label)}</th>' for label in COMPARISON_HEADERS)
        chunks.append("</tr></thead><tbody>")
        for cells, ids in rows:
            chunks.append("<tr>")
            chunks.extend(f"<td>{escape(cell)}</td>" for cell in cells)
            chunks.append("<td>" + evidence_links(ids) + "</td></tr>")
        chunks.append("</tbody></table></div></section>")
    chunks.append('<section id="pull-requests"><h2>PR 进展</h2>')
    entries = reader_pr_entries(report)
    groups = reader_pr_groups(report)
    if groups is None:
        summarized = [row for row in entries if row[2].get("status") == "reviewed"]
        candidates = [row for row in entries if row[2].get("status") != "reviewed"]
    else:
        summarized = groups["direct"]
        candidates = []
        chunks.append(p(reader_pr_coverage(groups), "meta"))
        chunks.append(p("统计范围为本次检索返回的 PR 候选。", "meta"))
    if not entries:
        chunks.append(p("本次检索范围内没有可展示的 PR。"))
    for source, metadata, progress in summarized:
        anchor = f' id="source-{escape(source["id"], quote=True)}"' if source.get("id") else ""
        chunks.extend(
            [
                f'<section class="pr-entry"{anchor}>',
                f"<h3>{source_link(source['url'], progress.get('title') or source['title'])}</h3>",
                p(metadata, "meta"),
            ]
        )
        if groups is not None and progress.get("status") != "reviewed":
            chunks.append(p("直接相关 · 三段总结待完成，需人工核查。", "meta"))
        chunks.append("<dl>")
        for field, label in (
            ("problem", "问题"),
            ("optimization", "优化方法"),
            ("effects_and_limits", "效果与边界"),
        ):
            text = reader_pr_text(progress, field)
            chunks.append(f"<dt>{label}</dt><dd>{escape(text).replace(chr(10), '<br>')}</dd>")
        chunks.append("</dl></section>")
    if groups is not None:
        for relevance, title in (
            ("pending", "待筛选 PR"),
            ("related", "相关背景 PR"),
            ("excluded", "已排除 PR"),
        ):
            inventory = groups[relevance]
            if not inventory:
                continue
            chunks.append(
                f'<details class="pr-inventory"><summary>{title}（{len(inventory)} 条）</summary>'
            )
            for source, metadata, progress in inventory:
                chunks.extend(
                    [
                        '<section class="pr-candidate">',
                        f"<h3>{source_link(source['url'], source['title'])}</h3>",
                        p(metadata, "meta"),
                        p(reader_inventory_reason(progress, relevance)),
                        "</section>",
                    ]
                )
            chunks.append("</details>")
    if candidates and summarized:
        chunks.append("<h3>其他近期 PR</h3>")
        chunks.append(p("以下为检索线索，相关性与优化结论待核查。", "meta"))
    elif candidates:
        chunks.append(p("以下为已找到的 PR 材料，具体优化结论待核查。", "meta"))
    for source, metadata, progress in candidates:
        anchor = f' id="source-{escape(source["id"], quote=True)}"' if source.get("id") else ""
        chunks.extend(
            [
                f'<section class="pr-candidate"{anchor}>',
                f"<h3>{source_link(source['url'], source['title'])}</h3>",
                p(metadata, "meta"),
            ]
        )
        excerpt = progress.get("optimization") or source.get("summary", "")
        if excerpt and not summarized:
            chunks.append(p(reader_excerpt(reader_pr_text(progress, "optimization", excerpt))))
        chunks.append("</section>")
    chunks.append('</section><section id="papers"><h2>相关论文</h2>')
    if not report.get("papers"):
        chunks.append(p("本次检索范围内没有可展示的论文。"))
    for paper in report.get("papers", []):
        anchor = f' id="source-{escape(paper["id"], quote=True)}"' if paper.get("id") else ""
        chunks.extend(
            [
                f'<section class="paper"{anchor}>',
                f"<h3>{source_link(paper['url'], paper['title'])}</h3>",
                p(
                    f"首次提交于 {_beijing_day(paper['publishedAt'])} · {_paper_scope(paper)}",
                    "meta",
                ),
                p(reader_excerpt(paper.get("summary", ""))),
                "</section>",
            ]
        )
    chunks.append('</section><section id="gaps"><h2>Research Gap</h2>')
    gaps = reader_gaps(report)
    if not gaps or report.get("review", {}).get("status") not in (None, "approved"):
        chunks.append(p(query_gap_notice(report)))
    for gap in gaps:
        chunks.extend(
            [
                '<section class="gap">',
                f"<h3>{escape(gap['title'])}</h3>",
                p(reader_gap_label(report, gap), "meta"),
                f"<dl><dt>已有证据</dt><dd>{escape(gap['observation'])}</dd>",
                f"<dt>待验证问题</dt><dd>{escape(gap['question'])}</dd>",
                f"<dt>验证方案</dt><dd>{escape(gap['validation'])}</dd></dl>",
                evidence_links(gap.get("sourceIds", [])),
                "</section>",
            ]
        )
    chunks.append("</section>")
    for heading, rows in reader_appendix_sections(report):
        chunks.append(f"<section><h2>{escape(heading)}</h2>")
        chunks.extend(p(text) for text, _ids in rows)
        chunks.append("</section>")
    if report.get("references"):
        chunks.append('<section id="references"><h2>参考来源</h2>')
        for source in report["references"]:
            label = f"[{source.get('id', '')}] {source.get('title', '')}"
            chunks.append("<p>" + source_link(source.get("url"), label) + "</p>")
        chunks.append("</section>")
    for heading, rows in reader_diagnostic_sections(report):
        chunks.append(f"<section><h2>{escape(heading)}</h2>")
        chunks.extend(p(text) for text, _ids in rows)
        chunks.append("</section>")
    chunks.append("</article></body></html>")
    return "".join(chunks)
