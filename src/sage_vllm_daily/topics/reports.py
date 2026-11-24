"""Shared research-query formatting and standalone HTML export."""

import json
import re
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import escape
from urllib.parse import urlsplit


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
        or parsed.username
        or parsed.password
    ):
        raise ValueError("reference.url: expected public HTTP(S) source")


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
    for period, key, heading, empty in (
        ("recent", "papers", "近期论文（本期首次提交）", "本期没有纳入可展示的近期论文。"),
        (
            "background",
            "background-papers",
            "经典与背景（早于本期，不计近期进展）",
            "本次没有纳入经典与背景论文。",
        ),
    ):
        paper_items = [
            (paper, _paper_metadata(paper))
            for paper in sorted(
                report["papers"],
                key=lambda p: (
                    p.get("readingCard", {}).get("status") != "approved",
                    p.get("triage", {}).get("priority", 5),
                ),
            )
            if paper.get("period", "recent") == period
        ]
        yield key, heading, paper_items, empty
    states = {"open": "开放", "merged": "已合入", "closed": "已关闭"}
    events = {"created": "创建", "updated": "更新", "merged": "合入", "closed": "关闭"}
    pr_items = []
    for pr in report["pullRequests"]:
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


def _paper_metadata(paper):
    parts = [f"首次提交于 {_beijing_day(paper['publishedAt'])}"]
    authors = [
        author.get("name", "") if isinstance(author, dict) else str(author)
        for author in paper.get("authors", [])
    ]
    if authors:
        parts.append("作者 " + "、".join(author for author in authors if author))
    parts.append(paper.get("evidenceLevel") or "预印本摘要")
    return " · ".join(parts)


def _paper_text(value):
    if isinstance(value, list):
        return "\n".join(str(item) for item in value if item)
    return str(value) if value else ""


def _paper_anchor_text(anchor, blocks):
    block_id = anchor.get("blockId", "")
    block = blocks.get(block_id, {})
    if not block:
        child = re.fullmatch(r"(.+):chars-(\d+)-(\d+)", block_id)
        if child:
            block = blocks.get(child[1], {})
    location = []
    if block.get("page") is not None:
        location.append(f"第 {block['page']} 页")
    if block.get("section"):
        location.append(str(block["section"]))
    if block_id:
        location.append(f"原文块 {block_id}")
    parts = ["定位：" + " · ".join(location)] if location else []
    if anchor.get("quote"):
        parts.append("原文：“" + str(anchor["quote"]) + "”")
    return "\n".join(parts)


def reader_paper_details(paper):
    """Keep access, download and approved reading separate in both exports."""
    full_text = paper.get("fullText") or {}
    card = paper.get("readingCard") or {}
    full_status = full_text.get("status")
    access = card.get("accessLevel")
    approved = card.get("status") == "approved"
    full_read = approved and access == "full_text_read" and full_status == "available"
    partial_read = (
        approved
        and access in {"full_text_read", "full_text_partial"}
        and (full_status in {"available", "partial"})
    )
    acquisition = {
        "available": "全文已获取",
        "partial": "部分全文已获取",
        "unavailable": "全文未获取",
    }.get(full_status, "未记录全文获取")
    if full_read:
        reading = "全文精读通过"
    elif partial_read:
        reading = "部分全文精读通过（不代表全文已读）"
    elif approved and access == "abstract_only":
        reading = "摘要研读通过（非全文精读）"
    elif card.get("status") == "needs_review":
        reading = "精读未完成（待核查）"
    else:
        reading = "精读未完成"
    status = " · ".join(
        ["摘要已获取" if paper.get("summary") else "摘要未获取", acquisition, reading]
    )
    rows = []
    if approved:
        blocks = {
            block.get("id", block.get("blockId")): block
            for block in full_text.get("blocks", [])
            if isinstance(block, dict)
        }

        def field_text(field):
            text = _paper_text(card.get(field))
            anchors = [
                _paper_anchor_text(anchor, blocks)
                for anchor in card.get("support", [])
                if anchor.get("field") == field
            ]
            return "\n".join([text, *anchors]) if text else ""

        for field, label in (("problem", "研究问题"), ("method", "方法")):
            text = field_text(field)
            if text:
                rows.append((label, text))
        for finding in card.get("findings", []):
            text = str(finding.get("claim", ""))
            anchor = _paper_anchor_text(finding, blocks)
            if anchor:
                text += "\n" + anchor
            if text:
                rows.append(("作者结果", text))
        for field, label in (
            ("conditions", "适用条件"),
            ("limitations", "局限"),
            ("transfer", "可借鉴点（建议）"),
            ("readingGuide", "阅读路线（建议）"),
        ):
            text = field_text(field)
            if text:
                rows.append((label, text))
    limitations = _paper_text(full_text.get("visualLimitations"))
    if full_status in {"available", "partial"}:
        limitations = "图像与表格未进行视觉解读；以下内容基于提取文本。" + (
            "\n" + limitations if limitations else ""
        )
    return {
        "status": status,
        "summary": paper.get("summary", ""),
        "rows": rows,
        "visualLimitations": limitations,
        "fullTextUrl": full_text.get("url") if full_status in {"available", "partial"} else None,
    }


def reader_paper_coverage(report):
    """Paper coverage/review is independent of the PR review outcome."""
    coverage = report.get("paperCoverage") or {}
    statuses = {
        "complete": "已完成",
        "approved": "通过",
        "needs_review": "仍需核查",
        "unavailable": "未完成",
        "limited": "覆盖受限",
        "insufficient_evidence": "证据不足",
        "available": "已找到相关论文",
        "pending_triage": "候选尚待筛选",
        "empty_after_supplement": "本次检索未纳入相关论文",
    }
    rows = []
    if coverage.get("status"):
        rows.append("论文检索：" + statuses.get(coverage["status"], coverage["status"]))
    for period, label in (("recent", "近期论文"), ("background", "经典与背景")):
        counts = coverage.get(period)
        if not isinstance(counts, dict):
            continue
        parts = [
            f"{name} {counts[key]} 篇"
            for key, name in (
                ("fetched", "获取"),
                ("accepted", "纳入"),
                ("fullTextRead", "全文精读"),
            )
            if key in counts
        ]
        if counts.get("status"):
            parts.append(statuses.get(counts["status"], counts["status"]))
        rows.append(label + "：" + " · ".join(parts))
    if "supplementRounds" in coverage:
        rounds = coverage["supplementRounds"]
        rows.append(f"论文独立补查 {len(rounds) if isinstance(rounds, list) else rounds} 轮。")
    if coverage.get("searchTerms"):
        rows.append("论文检索词：" + "、".join(coverage["searchTerms"]))
    for query in coverage.get("queries", []):
        if isinstance(query, dict) and (query.get("query") or query.get("expression")):
            period = "经典与背景" if query.get("period") == "background" else "近期论文"
            rows.append(f"{period}检索式：{query.get('query') or query['expression']}")
    review = report.get("paperReview") or {}
    if review.get("status"):
        rows.append("论文独立审查：" + statuses.get(review["status"], review["status"]))
    if review.get("notice"):
        rows.append(review["notice"])
    return rows


def query_gap_notice(report):
    review_status = report.get("review", {}).get("status")
    review_notices = {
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
    }[report["synthesisStatus"]]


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
    yield "PR 与研究问题证据审查" if "paperReview" in report else "自动证据审查", rows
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
    paper_scope = (
        "论文材料（摘要/全文）与 PR 作者说明"
        if any(paper.get("fullText") for paper in report.get("papers", []))
        else "论文摘要与 PR 作者说明"
    )
    parts = [f"{start} 至 {end}", paper_scope, "有限检索"]
    if any(source["status"] == "unavailable" for source in coverage.get("sources", [])):
        parts.append("部分来源暂不可用")
    if report.get("review", {}).get("status") in ("needs_review", "unavailable"):
        parts.append(
            "部分材料待核查"
            if report.get("researchSynthesis", {}).get("status") == "approved"
            else "综合结论待核查"
        )
    return " · ".join(parts)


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
        for source in [*report["references"], *report["papers"], *report["pullRequests"]]
        if "id" in source
    }


def reader_gaps(report):
    review = report.get("review")
    if review is None:
        return report["gaps"]
    if review["status"] != "approved":
        return []
    assessments = {
        assessment["gapId"]: assessment["verdict"]
        for assessment in review.get("gapAssessments", [])
    }
    return [gap for gap in report["gaps"] if assessments.get(gap.get("id")) == "supported"]


def reader_analysis(report):
    """Keep substantive research prose and bind every detailed item to real evidence."""
    sources = reader_sources(report)

    def bound(row):
        ids = row.get("sourceIds", [])
        return bool(ids) and len(set(ids)) == len(ids) and set(ids) <= sources.keys()

    sections = [
        row
        for row in report.get("sections", [])
        if bound(row)
        and row.get("title", "").strip()
        and any(paragraph.strip() for paragraph in row.get("paragraphs", []))
    ]
    taxonomy = [
        row
        for row in report.get("taxonomy", [])
        if bound(row)
        and all(row.get(key, "").strip() for key in ("problem", "approach", "tradeoff"))
    ]
    status = report.get("researchSynthesis", {}).get(
        "status", report.get("review", {}).get("status")
    )
    abstract = (
        report.get("abstract", "").strip()
        if sources and (report.get("synthesisStatus") == "generated" or status == "approved")
        else ""
    )
    questions = [question for question in report.get("researchQuestions", []) if question.strip()]
    if not abstract and not sections and not taxonomy:
        return None
    return {
        "abstract": abstract,
        "questions": questions,
        "sections": sections,
        "taxonomy": taxonomy,
        "notice": (
            "研究综合尚待核查，以下内容仅供阅读与验证时参考。" if status != "approved" else ""
        ),
    }


def reader_excerpt(text, limit=320):
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit].rstrip() + " […]"


def html_report(report):
    """Render a responsive PR-first report with direct evidence links."""

    def p(text, css_class=None):
        attribute = f' class="{css_class}"' if css_class else ""
        return f"<p{attribute}>{escape(str(text))}</p>"

    def source_link(url, title):
        _http_url(url)
        return (
            f'<a href="{escape(url, quote=True)}" target="_blank" '
            f'rel="noopener noreferrer">{escape(title)}</a>'
        )

    sources = reader_sources(report)

    def evidence_links(ids):
        links = []
        for source_id in ids:
            source = sources.get(source_id)
            if source is None:
                continue
            title = source.get("title", source_id)
            if "number" in source:
                title = f"{source['repository']} #{source['number']}"
            links.append(source_link(source["url"], title))
        return '<p class="citations">' + " · ".join(links) + "</p>" if links else ""

    css = """
*{box-sizing:border-box}
html{width:100%;color:#203b33;background:#fff}
body{width:100%;max-width:54rem;margin:2rem auto;padding:0 clamp(1rem,4vw,2rem);font-family:system-ui,-apple-system,'Microsoft YaHei',sans-serif;line-height:1.8;overflow-wrap:anywhere}
article,section,nav,dl,dd{min-width:0;max-width:100%}
h1{font-size:clamp(1.5rem,5vw,2.15rem);line-height:1.35;margin:0 0 .75rem}
h2{font-size:1.35rem;margin:2rem 0 1rem;padding-bottom:.4rem;border-bottom:1px solid #dbe5dd}
h3{font-size:1.05rem;line-height:1.6;margin:0 0 .35rem}
h4{font-size:1rem;line-height:1.6;margin:.75rem 0 .35rem}
p{margin:.45rem 0}
a{color:#23684f;text-underline-offset:.15em;overflow-wrap:anywhere}
.meta,.citations{color:#61746c;font-size:.85rem}
nav{display:flex;flex-wrap:wrap;gap:.5rem 1.25rem;margin:1rem 0 1.5rem}
.pr-entry{border-left:3px solid #bdd3c5;padding:0 0 0 1rem;margin:1.5rem 0 2rem}
dl{margin:.75rem 0 0}
dt{font-weight:650;color:#304e40}
dd{margin:.15rem 0 .8rem}
.paper,.gap,.pr-candidate{margin:1.25rem 0}
.pr-inventory{margin:1.25rem 0}
.pr-inventory summary{cursor:pointer;font-weight:650;color:#304e40}
@media(max-width:600px){body{margin:1.25rem auto}h2{font-size:1.2rem}.pr-entry{padding-left:.75rem}}
@page{size:A4;margin:20mm}
@media print{body{max-width:none;margin:0;padding:0;font-size:10pt}nav{display:none}h2,h3,dt{break-after:avoid}a{color:inherit}.pr-entry{border-left:0;padding-left:0}}
"""
    analysis = reader_analysis(report)
    chunks = [
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>{escape(report['title'])}</title><style>{css}</style></head><body><article>",
        f"<h1>{escape(report['title'])}</h1>",
        p(reader_metadata(report), "meta"),
        '<nav aria-label="调研报告目录">',
    ]
    if analysis:
        chunks.append('<a href="#research-analysis">研究综合</a>')
        if analysis["taxonomy"]:
            chunks.append('<a href="#mechanism-comparison">机制比较</a>')
    chunks.append(
        '<a href="#pull-requests">PR 进展</a><a href="#papers">相关论文</a>'
        '<a href="#gaps">Research Gap</a></nav>'
    )
    if analysis:
        chunks.append('<section id="research-analysis"><h2>研究综合</h2>')
        if analysis["notice"]:
            chunks.append(p(analysis["notice"], "meta"))
        if analysis["abstract"]:
            chunks.append(p(analysis["abstract"]))
        if analysis["questions"]:
            chunks.append("<h3>本次关注的问题</h3><ul>")
            chunks.extend(f"<li>{escape(question)}</li>" for question in analysis["questions"])
            chunks.append("</ul>")
        for section in analysis["sections"]:
            chunks.append(f"<h3>{escape(section['title'])}</h3>")
            chunks.extend(p(paragraph) for paragraph in section["paragraphs"] if paragraph.strip())
            chunks.append(evidence_links(section["sourceIds"]))
        chunks.append("</section>")
        if analysis["taxonomy"]:
            chunks.append('<section id="mechanism-comparison"><h2>机制比较</h2>')
            for comparison in analysis["taxonomy"]:
                chunks.append(f"<h3>{escape(comparison['problem'])}</h3><dl>")
                chunks.append(f"<dt>方法与借鉴</dt><dd>{escape(comparison['approach'])}</dd>")
                chunks.append(
                    f"<dt>代价与适用条件</dt><dd>{escape(comparison['tradeoff'])}</dd></dl>"
                )
                chunks.append(evidence_links(comparison["sourceIds"]))
            chunks.append("</section>")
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
            text = progress.get(field) or "本次尚未形成该项总结。"
            chunks.append(f"<dt>{label}</dt><dd>{escape(text)}</dd>")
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
            chunks.append(p(reader_excerpt(excerpt)))
        chunks.append("</section>")
    chunks.append('</section><section id="papers"><h2>相关论文</h2>')
    chunks.extend(p(line, "meta") for line in reader_paper_coverage(report))
    for key, heading, items, empty in query_evidence_groups(report):
        if key == "pull-requests":
            continue
        chunks.append(f'<section id="{key}-group"><h3>{heading}</h3>')
        if not items:
            chunks.append(p(empty))
        for paper, metadata in items:
            details = reader_paper_details(paper)
            anchor = f' id="source-{escape(paper["id"], quote=True)}"' if paper.get("id") else ""
            chunks.extend(
                [
                    f'<section class="paper"{anchor}>',
                    f"<h4>{source_link(paper['url'], paper['title'])}</h4>",
                    p(metadata, "meta"),
                    p(details["status"], "meta"),
                ]
            )
            if details["fullTextUrl"]:
                chunks.append(
                    '<p class="meta">全文来源：'
                    + source_link(details["fullTextUrl"], "打开全文")
                    + "</p>"
                )
            if details["summary"]:
                chunks.append("<details><summary>论文摘要</summary>")
                chunks.append(p(details["summary"]) + "</details>")
            if details["rows"]:
                chunks.append("<dl>")
                for label, text in details["rows"]:
                    chunks.append(
                        f"<dt>{label}</dt><dd>{escape(text).replace(chr(10), '<br>')}</dd>"
                    )
                chunks.append("</dl>")
            if details["visualLimitations"]:
                chunks.append(p(details["visualLimitations"], "meta"))
            chunks.append("</section>")
        chunks.append("</section>")
    chunks.append('</section><section id="gaps"><h2>Research Gap</h2>')
    gaps = reader_gaps(report)
    if not gaps:
        chunks.append(p(query_gap_notice(report)))
    for gap in gaps:
        chunks.extend(
            [
                '<section class="gap">',
                f"<h3>{escape(gap['title'])}</h3>",
                p("本次证据范围内的待验证问题", "meta"),
                f"<dl><dt>已有证据</dt><dd>{escape(gap['observation'])}</dd>",
                f"<dt>待验证问题</dt><dd>{escape(gap['question'])}</dd>",
                f"<dt>验证方案</dt><dd>{escape(gap['validation'])}</dd></dl>",
                evidence_links(gap.get("sourceIds", [])),
                "</section>",
            ]
        )
    chunks.append("</section></article></body></html>")
    return "".join(chunks)
