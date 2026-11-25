"""Shared research-query formatting and standalone HTML export."""

import json
import re
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import escape
from urllib.parse import urlsplit

from sage_vllm_daily.topics.report_schema import (
    ResearchReportV2,
    _substantive,
    is_placeholder_pr_text,
)


def digest(value):
    encoded = (
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


def _http_url(value):
    error = "reference.url: expected public HTTP(S) source"
    if not isinstance(value, str) or re.search(r"[\x00-\x20\x7f]", value):
        raise ValueError(error)
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme in {"http", "https"}
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and "\\" not in parsed.netloc
        )
        parsed.port  # Reject malformed ports using the same public error contract.
    except ValueError:
        raise ValueError(error) from None
    if not valid:
        raise ValueError(error)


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


def _normalize_paper_period(period):
    return (
        "background" if str(period or "").strip().lower() in {"background", "classic"} else "recent"
    )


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
            if _normalize_paper_period(paper.get("period")) == period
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
    parts = []
    published_at = paper.get("publishedAt")
    if isinstance(published_at, str) and published_at.strip():
        published_at = published_at.strip()
        if re.fullmatch(r"[0-9]{4}", published_at):
            parts.append(f"首次提交于 {published_at}")
        else:
            try:
                datetime.fromisoformat(published_at)
                published_day = _beijing_day(published_at)
            except (ValueError, OverflowError):
                pass
            else:
                parts.append(f"首次提交于 {published_day}")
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
    page = block.get("page", anchor.get("page"))
    section = block.get("section") or anchor.get("section")
    if page is not None:
        location.append(f"第 {page} 页")
    if section:
        location.append(str(section))
    if block_id and not re.match(r"^arxiv:[^:]+:(?:html|pdf):b\d+", block_id, re.I):
        location.append(f"原文块 {block_id}")
    parts = ["定位：" + " · ".join(location)] if location else []
    if anchor.get("quote"):
        quote = str(anchor["quote"])
        if len(quote) > 220 or _has_pipe_table(quote):
            quote = sanitize_evidence_quote(quote, 220)
        parts.append("原文：“" + quote + "”")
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
    provenance = []
    if approved and isinstance(paper.get("readingCardV2"), dict):
        v2_card = _normalize_v2(paper["readingCardV2"])
        for heading, fields in _v2_card_sections(v2_card, paper=True):
            text = "\n".join(
                f"{label}：{cleaned}"
                for label, value in fields
                if (cleaned := sanitize_prose(value))
            )
            if text:
                rows.append((heading.split(". ", 1)[-1], text))
        relation = "\n".join(
            f"{label}：{cleaned}"
            for key, label in (
                ("vllm_relation", "vLLM 关联"),
                ("ascend_relevance", "Ascend 相关性"),
            )
            if (cleaned := sanitize_prose(v2_card.get(key)))
        )
        if relation:
            rows.append(("vLLM / Ascend 关联", relation))
        provenance = [
            {
                "ref_id": sanitize_prose(ref.get("ref_id") or f"ref-{index}"),
                "section": sanitize_prose(ref.get("section")),
                "quote": sanitize_evidence_quote(ref.get("quote_excerpt") or ref.get("quote"), 200),
            }
            for index, ref in enumerate(v2_card.get("evidence_refs", []), 1)
        ]
    elif approved:
        blocks = {
            block.get("id", block.get("blockId")): block
            for block in full_text.get("blocks", [])
            if isinstance(block, dict)
        }
        seen_anchors = set()

        def anchor_text(anchor, field):
            if (anchor.get("field") or field) != field:
                return ""
            key = (anchor.get("blockId"), anchor.get("quote"))
            if key in seen_anchors:
                return ""
            text = _paper_anchor_text(anchor, blocks)
            if text:
                seen_anchors.add(key)
            return text

        def field_text(field):
            text = _paper_text(card.get(field))
            if not text:
                return ""
            anchors = [
                anchor_text(anchor, field)
                for anchor in [*card.get("support", []), *card.get("findings", [])]
                if anchor.get("field") == field
            ]
            return "\n".join(part for part in [text, *anchors] if part)

        for field, label in (("problem", "研究问题"), ("method", "方法")):
            text = field_text(field)
            if text:
                rows.append((label, text))
        for finding in card.get("findings", []):
            text = str(finding.get("claim", ""))
            anchor = anchor_text(finding, "findings")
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
    summary = paper.get("summary", "")
    suppress_pdf_summary = approved and len(summary) > 280
    if suppress_pdf_summary:
        summary = _compact_excerpt(sanitize_prose(summary), 240)
    elif not approved and len(summary) > 280:
        summary = _compact_excerpt(sanitize_prose(summary), 280)
    return {
        "status": status,
        "summary": summary,
        "rows": rows,
        "provenance": provenance,
        "suppressPdfSummary": suppress_pdf_summary,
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
        if period == "background" and not isinstance(counts, dict):
            counts = coverage.get("classic")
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
            period = _normalize_paper_period(query.get("period"))
            period_label = "经典与背景" if period == "background" else "近期论文"
            source_prefix = f"[{query['source']}] " if query.get("source") else ""
            rows.append(
                f"{period_label}检索式：{source_prefix}{query.get('query') or query['expression']}"
            )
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
    decisions = {
        entry.get("sourceId") or entry.get("id"): entry for entry in report.get("prDecisions", [])
    }
    appendix = {
        entry.get("id") or entry.get("sourceId"): entry
        for entry in report.get("pendingPrAppendix", [])
    }
    entries = []
    for key, _heading, items, _empty in query_evidence_groups(report):
        if key != "pull-requests":
            continue
        for source, metadata in items:
            source_id = source.get("id")
            base_progress = progress.get(source_id, {})
            entry = dict(base_progress, _hasProgressCard=bool(base_progress))
            for ledger in (decisions.get(source_id, {}), appendix.get(source_id, {})):
                for field in ("relevance", "cardStatus", "cardReason"):
                    if not entry.get(field) and ledger.get(field):
                        entry[field] = ledger[field]
                if not entry.get("relevanceReason"):
                    reason = ledger.get("reason") or ledger.get("relevanceReason")
                    if reason:
                        entry["relevanceReason"] = reason
            entries.append((source, metadata, entry))
    return sorted(entries, key=lambda row: row[2].get("status") != "reviewed")


def reader_pr_groups(report):
    entries = reader_pr_entries(report)
    classified = any(
        key in report for key in ("prCoverage", "prDecisions", "pendingPrAppendix")
    ) or any("relevance" in row[2] for row in entries)
    if not classified:
        return None
    groups = {key: [] for key in ("direct", "failed_direct", "related", "excluded", "pending")}
    for row in entries:
        relevance = row[2].get("relevance", "pending")
        if relevance == "direct" and (
            row[2].get("cardStatus") == "failed" or not row[2]["_hasProgressCard"]
        ):
            relevance = "failed_direct"
        groups.get(relevance, groups["pending"]).append(row)
    return groups


def reader_pr_coverage(groups):
    if groups is None:
        return None
    fetched = sum(len(entries) for entries in groups.values())
    pending = len(groups["pending"])
    direct = len(groups["direct"])
    failed_direct = len(groups.get("failed_direct", []))
    direct_total = direct + failed_direct
    summarized = sum(row[2].get("status") == "reviewed" for row in groups["direct"])
    if failed_direct:
        unfinished = direct_total - summarized - failed_direct
        unfinished_text = f"，待总结 {unfinished} 条" if unfinished > 0 else ""
        return (
            f"本次获取 {fetched} 条 PR 候选，已筛选 {fetched - pending} 条。"
            f"直接相关 {direct_total} 条（已成卡 {summarized} 条，"
            f"校验失败待修 {failed_direct} 条{unfinished_text}），"
            f"相关背景 {len(groups['related'])} 条，已排除 {len(groups['excluded'])} 条，"
            f"待筛选 {pending} 条。"
        )
    return (
        f"本次获取 {fetched} 条 PR 候选，已筛选 {fetched - pending} 条。"
        f"直接相关 {direct} 条（已总结 {summarized} 条，待总结 {direct - summarized} 条），"
        f"相关背景 {len(groups['related'])} 条，已排除 {len(groups['excluded'])} 条，"
        f"待筛选 {pending} 条。"
    )


def reader_inventory_reason(progress, relevance):
    defaults = {
        "failed_direct": "直接相关，但工程卡片校验未通过，待补充核查。",
        "related": "当前作为相关背景材料。",
        "excluded": "本次判断为与研究问题无直接关联。",
        "pending": "尚未完成相关性筛选，需要人工核查。",
    }
    reason = sanitize_prose(progress.get("relevanceReason") or progress.get("reason"))
    card_reason = sanitize_prose(progress.get("cardReason"))
    if relevance in {"failed_direct", "pending"} and card_reason and card_reason not in reason:
        parts = (card_reason, reason) if relevance == "failed_direct" else (reason, card_reason)
        parts = [_compact_excerpt(part, 100) for part in parts if part]
        for index, part in enumerate(parts):
            if index:
                part = part.lstrip("；;， ")
            if index < len(parts) - 1:
                part = part.rstrip("。；;， ")
            parts[index] = part
        reason = "；".join(part for part in parts if part)
    if relevance == "failed_direct" and reason:
        reason = "校验失败待修；" + reason.lstrip("；;， ")
    reason = sanitize_prose(reason or defaults[relevance])
    reason = re.sub(r"[。；;](?:\s*[；;])+", "；", reason)
    return _compact_excerpt(reason, 220)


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


_TABLE_RULE = re.compile(r"\|\s*:?-{3,}:?\s*\|")
_PROSE_BLOCK_ALIAS = re.compile(
    r"(?<![A-Za-z0-9_])(?!B[123]00(?![A-Za-z0-9_]))B\d{3,}(?![A-Za-z0-9_])"
)
_PROSE_ENUM_LABELS = {
    "paper_prototype": "论文原型",
    "not_verified_in_vllm": "vLLM 未核验",
    "ascend_native": "昇腾原生支持",
    "ascend_pr_available": "已有昇腾 PR",
    "portable_framework": "框架通用可迁移",
    "cuda_specific_needs_port": "CUDA 绑定需移植",
}
_PROSE_ENUM_OR_URL = re.compile(
    r"(?:[A-Za-z][A-Za-z0-9+.-]*://|www\.)[^\s<>\"']+|"
    r"(?<![A-Za-z0-9_])(?:" + "|".join(_PROSE_ENUM_LABELS) + r")(?![A-Za-z0-9_])"
)
_TABLE_NOTICE = "（原摘录为不完整表格片段，已过滤断表，请通过来源链接查看原文对应章节）"
_V2_CHAPTERS = (
    ("exec-summary", "核心结论与一页决策速览"),
    ("background-taxonomy", "问题背景与技术路线分类体系"),
    ("route-chapters", "分技术路线深度解析"),
    ("engineering-roadmap", "vLLM 与 Ascend 工程落地路线图与开放缺口"),
    ("appendices", "可折叠附录与溯源目录"),
)
_V2_VLLM = {
    "merged_core": ("主干已合入", "green"),
    "merged_recent": ("近期已合入", "green"),
    "open_pr": ("开放 PR", "blue"),
    "rfc_or_draft": ("RFC / 草案", "gray"),
    "paper_prototype": ("论文原型", "indigo"),
    "not_verified_in_vllm": ("vLLM 未核验", "gray"),
}
_V2_ASCEND = {
    "ascend_native": ("原生支持", "green"),
    "ascend_pr_available": ("已有昇腾 PR", "green"),
    "portable_framework": ("框架通用·可迁移", "blue"),
    "cuda_specific_needs_port": ("CUDA 绑定·需移植", "orange"),
    "unverified": ("待验证", "gray"),
}
_V2_SOURCE_TYPES = {"paper_and_pr": "论文+PR", "paper": "学术论文", "pr": "工程PR"}
_V2_ROADMAP = (
    ("ready_for_ascend", "已有 Ascend 实现（有条件试用）", "green"),
    ("needs_porting_or_validation", "需移植或性能验证", "blue"),
    ("hardware_blocked", "受硬件限制暂不适用", "orange"),
    ("open_gaps", "值得跟进的研究与工程缺口", "indigo"),
)
_V2_COVERAGE = (
    ("academic_classic_fetched", "经典学术"),
    ("academic_recent_fetched", "近期学术"),
    ("accepted_venue_papers", "顶会录用检索"),
    ("ccf_a_papers_read", "CCF-A 精读数"),
    ("vllm_historical_fetched", "vLLM 历史"),
    ("vllm_recent_fetched", "vLLM 近期"),
    ("ascend_fetched", "Ascend"),
    ("daily_corpus_hits", "日报语料命中"),
    ("fulltext_read_count", "全文精读数"),
)
_V2_GATE_CHECKS = {
    "direct_answer_present": "直接回答与速查表完整",
    "route_chapters_coverage": "技术路线与来源绑定完整",
    "anti_pseudo_taxonomy": "反伪分类体系检查",
    "shell_pr_ratio_within_limit": "空壳 PR 比例上限",
    "fulltext_paper_depth": "全文精读论文深度",
    "prose_cleanliness": "正文洁净度（无断表/无内码）",
    "ascend_coverage_when_requested": "Ascend 适用性分析覆盖",
    "direct_pr_card_coverage": "直接相关 PR 成卡覆盖率",
    "exhaustive_coverage_complete": "分层全量核查完整性",
}

_V26_COVERAGE = (
    ("checking_mode", "核查模式"),
    ("uncapped_mode", "全量无上限模式"),
    ("verification_complete", "核查是否完整"),
    ("pr_window_days", "PR 时间窗（天）"),
    ("pr_historical_backfill_used", "PR 历史补检"),
    ("paper_candidates_total", "论文候选总数"),
    ("paper_prefiltered_count", "论文预筛排除数"),
    ("core_papers_total", "核心入选论文数"),
    ("core_papers_read", "核心论文已读数"),
    ("merged_papers_count", "同类合并论文数"),
    ("secondary_papers_total", "次要参考论文数"),
    ("secondary_papers_verified", "次要论文已核查数"),
    ("excluded_papers_count", "初筛排除论文数"),
    ("pr_candidates_total", "PR 候选总数"),
    ("pr_prefiltered_count", "PR 预筛排除数"),
    ("core_prs_total", "核心入选 PR 数"),
    ("core_prs_carded", "核心 PR 已成卡数"),
    ("merged_prs_count", "同类合并 PR 数"),
    ("secondary_prs_total", "次要参考 PR 数"),
    ("secondary_prs_verified", "次要 PR 已核查数"),
    ("excluded_prs_count", "初筛排除 PR 数"),
)
_V26_BUDGET = (
    ("budget_seconds_allocated", "分配预算（秒）"),
    ("budget_seconds_used", "已用预算（秒）"),
    ("max_graph_steps_allocated", "分配图步骤数"),
    ("max_graph_steps_used", "已用图步骤数"),
    ("stop_reason", "停止原因"),
)


def _is_v26_report(data):
    appendix = data.get("appendices") or {}
    coverage = appendix.get("retrieval_coverage_summary") or {}
    return (
        (data.get("report_contract_revision") or 0) >= 3
        or coverage.get("checking_mode") == "tiered_full"
        or coverage.get("uncapped_mode") is True
        or any(
            coverage.get(key) is not None
            for key in (
                "pr_window_days",
                "pr_historical_backfill_used",
                "paper_prefiltered_count",
                "pr_prefiltered_count",
                "merged_papers_count",
                "merged_prs_count",
            )
        )
        or any(
            appendix.get(key)
            for key in (
                "secondary_papers",
                "secondary_prs",
                "excluded_papers",
                "excluded_prs",
                "verification_issues",
                "merged_items",
            )
        )
    )


def _v26_metric(value):
    if value is None:
        return "未记录"
    if isinstance(value, bool):
        return "是" if value else "否"
    return value


def _v26_coverage_rows(coverage, context):
    """Shared label/value rows; absent optional metrics must not imply zero."""
    rows = [(label, coverage.get(key, 0)) for key, label in _V2_COVERAGE]
    if context.get("is_v26"):
        totals = _v26_funnel_totals(context)
        fallback = {
            "paper_prefiltered_count": totals["paper_prefiltered"],
            "pr_prefiltered_count": totals["pr_prefiltered"],
            "core_papers_total": totals["core_papers"],
            "core_prs_total": totals["core_prs"],
            "merged_papers_count": totals["merged_papers"],
            "merged_prs_count": totals["merged_prs"],
            "secondary_papers_total": totals["secondary_papers"],
            "secondary_prs_total": totals["secondary_prs"],
            "excluded_papers_count": totals["excluded_papers"],
            "excluded_prs_count": totals["excluded_prs"],
        }
        rows.extend(
            (label, _v26_metric(fallback[key] if key in fallback else coverage.get(key)))
            for key, label in _V26_COVERAGE
        )
    return rows


def _v26_funnel_totals(context):
    """Prefer recorded integer counts; use deduplicated inventories otherwise."""
    coverage = (context["data"].get("appendices") or {}).get("retrieval_coverage_summary") or {}
    merged = {}
    for item in [
        *context.get("merged_items", []),
        *(item for items in context.get("companions_by_card", {}).values() for item in items),
    ]:
        if item.get("source_id"):
            merged.setdefault(item["source_id"], item)

    def count(key, fallback):
        value = coverage.get(key)
        return value if type(value) is int else fallback

    totals = {
        "paper_prefiltered": count("paper_prefiltered_count", 0),
        "pr_prefiltered": count("pr_prefiltered_count", 0),
        "core_papers": count("core_papers_total", len(context.get("papers", {}))),
        "core_prs": count("core_prs_total", len(context.get("prs", {}))),
        "merged_papers": count(
            "merged_papers_count",
            sum(item.get("source_type") == "paper" for item in merged.values()),
        ),
        "merged_prs": count(
            "merged_prs_count", sum(item.get("source_type") == "pr" for item in merged.values())
        ),
        "secondary_papers": count(
            "secondary_papers_total", len(context.get("secondary_papers", []))
        ),
        "secondary_prs": count("secondary_prs_total", len(context.get("secondary_prs", []))),
        "excluded_papers": count("excluded_papers_count", len(context.get("excluded_papers", []))),
        "excluded_prs": count("excluded_prs_count", len(context.get("excluded_prs", []))),
    }
    for total, paper, pr in (
        ("prefiltered_total", "paper_prefiltered", "pr_prefiltered"),
        ("include_total", "core_papers", "core_prs"),
        ("merge_total", "merged_papers", "merged_prs"),
        ("supplement_total", "secondary_papers", "secondary_prs"),
        ("ledger_total", "excluded_papers", "excluded_prs"),
    ):
        totals[total] = totals[paper] + totals[pr]
    return totals


def _v26_budget_rows(coverage):
    if not any(coverage.get(key) is not None for key, _ in _V26_BUDGET):
        return []
    return [(label, _v26_metric(coverage.get(key))) for key, label in _V26_BUDGET]


def _v2_check_scope_label(scope):
    return {
        "abstract": "摘要核查",
        "fulltext_excerpt": "全文片段核查",
        "pr_body": "PR 正文核查",
        "metadata": "元数据核查",
    }.get(scope, scope or "未记录")


def _v2_check_status_label(status):
    return {"verified": "已核查", "unchecked_limit": "达上限未审"}.get(status, status or "未记录")


def _has_pipe_table(text):
    return bool(_TABLE_RULE.search(text)) or any(line.count("|") >= 3 for line in text.splitlines())


_EXCERPT_BRACKETS = {"（": "）", "(": ")", "【": "】", "[": "]"}


def _unclosed_excerpt_brackets(text):
    """Return positions and expected closers, ignoring unmatched closing brackets."""
    stack = []
    for offset, char in enumerate(text):
        if char in _EXCERPT_BRACKETS:
            stack.append((offset, _EXCERPT_BRACKETS[char]))
        elif char in _EXCERPT_BRACKETS.values():
            for index in range(len(stack) - 1, -1, -1):
                if stack[index][1] == char:
                    stack.pop(index)
                    break
    return stack


def _compact_excerpt(text, limit):
    """Bound the visible excerpt, including the ellipsis and any bracket closers."""
    text = " ".join(str(text).split())
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    head = text[: limit - 1].rstrip()
    while True:
        # Polish the initial cut and any later cut needed to make room for closers.
        if head and text[len(head) : len(head) + 1].isascii() and head[-1].isascii():
            boundary = head.rfind(" ")
            if boundary >= len(head) * 0.75:
                head = head[:boundary]
        for open_idx, _ in _unclosed_excerpt_brackets(head):
            prefix = head[:open_idx].rstrip(" ,;，；、:：")
            if len(prefix) >= max(1, (limit - 1) // 2):
                head = prefix
                break
        head = head.rstrip(" ,;，；、:：-")
        # A shortened excerpt must not end in an opener with no content inside it.
        while head and head[-1] in _EXCERPT_BRACKETS:
            head = head[:-1].rstrip(" ,;，；、:：-")
        unclosed = _unclosed_excerpt_brackets(head)
        closers = "".join(closer for _, closer in reversed(unclosed))
        if len(head) + 1 + len(closers) <= limit:
            return head + "…" + closers
        head = head[: limit - 1 - len(closers)].rstrip()


def sanitize_prose(text):
    """Remove extraction debris without interpreting prose as HTML or Markdown."""
    text = "" if text is None else str(text)
    lines = [
        re.sub(r"^\s*>\s+", "", line)
        for line in text.splitlines()
        if not _TABLE_RULE.search(line) and line.count("|") < 3
    ]
    # Recover a legacy UTF-8 en dash plus B misdecoded as GB18030.
    mojibake_dash = "–B".encode("utf-8").decode("gb18030")
    alias = _PROSE_BLOCK_ALIAS.pattern
    clean_lines = []
    for line in lines:
        line = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"\1", line)
        line = line.replace(mojibake_dash, "–B")
        had_alias = bool(_PROSE_BLOCK_ALIAS.search(line))
        line = re.sub(rf"(?:{alias})(?:\s*[-–—~至、]\s*(?:{alias}))+", "", line)
        line = _PROSE_BLOCK_ALIAS.sub("", line)
        line = re.sub(r"\[\s*\]|\(\s*\)|（\s*）", "", line)
        if had_alias:
            line = re.sub(r"^\s*[-–—,，;；:：]+\s*|\s*[-–—,，;；:：]+\s*$", "", line)
        clean_lines.append(line)
    text = "\n".join(clean_lines)
    text = re.sub(r"""["'](?:block_id|blockId)["']\s*:\s*["'][^"']*["']\s*,?""", "", text)
    text = re.sub(r"""["'](?:quote_excerpt|quoteExcerpt|block_id|blockId)["']\s*:\s*""", "", text)
    text = re.sub(r"[ \t]+", " ", text).strip()
    text = re.sub(r"\s+([，。；、,;])", r"\1", text)
    text = _PROSE_ENUM_OR_URL.sub(lambda match: _PROSE_ENUM_LABELS.get(match[0], match[0]), text)
    # Deduplicate exact sentences/lines, including repeated retrieval boilerplate.
    seen = set()
    clean = []
    for line in text.splitlines():
        parts = []
        for sentence in re.split(r"(?<=[。！？!?])|(?<=[A-Za-z]\.)(?=\s)", line):
            key = " ".join(sentence.split())
            if key and (len(key) < 6 or key not in seen):
                if len(key) >= 6:
                    seen.add(key)
                parts.append(sentence)
        if parts:
            clean.append("".join(parts).strip())
    return "\n".join(clean)


def sanitize_evidence_quote(text, limit=260):
    text = str(text or "").replace("`", "")
    lines = [line for line in text.splitlines() if line.strip()]
    table_size = sum(len(line.strip()) for line in lines if _has_pipe_table(line))
    total_size = sum(len(line.strip()) for line in lines)
    cleaned = sanitize_prose(text)
    if table_size and (table_size >= total_size / 2 or not cleaned):
        cleaned = _TABLE_NOTICE
    return _compact_excerpt(cleaned, limit)


def _normalize_v2(value):
    """Copy models and dictionaries into a single, recursive snake_case view."""
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    if isinstance(value, Mapping):
        normalized, aliases = {}, {}
        for key, child in value.items():
            snake = re.sub(
                r"([a-z0-9])([A-Z])",
                r"\1_\2",
                re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", key),
            ).lower()
            target = normalized if key == snake else aliases
            target[snake] = _normalize_v2(child)
        return {**normalized, **aliases}
    if isinstance(value, (tuple, list)):
        return [_normalize_v2(child) for child in value]
    return value


def _is_v2_payload(candidate):
    if isinstance(candidate, ResearchReportV2):
        return True
    if not isinstance(candidate, Mapping):
        return False
    summary = candidate.get("executiveSummary", candidate.get("executive_summary"))
    routes = candidate.get("routeChapters", candidate.get("route_chapters"))
    if not isinstance(summary, Mapping) or not isinstance(routes, list):
        return False
    return bool(
        routes
        or any(candidate.get(key) for key in ("paperCards", "paper_cards", "prCards", "pr_cards"))
        or any(
            summary.get(key)
            for key in (
                "directAnswer",
                "direct_answer",
                "keyTakeaways",
                "key_takeaways",
                "decisionMatrix",
                "decision_matrix",
            )
        )
    )


def is_v2_report(report):
    if isinstance(report, ResearchReportV2):
        return True
    if not isinstance(report, Mapping):
        return False
    if "reportV2" in report or "report_v2" in report:
        return any(_is_v2_payload(report.get(key)) for key in ("reportV2", "report_v2"))
    if _is_v2_payload(report):
        return True
    if report.get("schemaVersion", report.get("schema_version")) != "research-report-v2":
        return False
    summary = report.get("executiveSummary", report.get("executive_summary", {}))
    routes = report.get("routeChapters", report.get("route_chapters", []))
    if not isinstance(summary, Mapping) or not isinstance(routes, list):
        return False
    # Standalone drafts may omit core fields; degraded envelopes still need content.
    has_core = _is_v2_payload({**report, "executiveSummary": summary, "routeChapters": routes})
    return has_core or not any(
        key in report
        for key in (
            "papers",
            "pullRequests",
            "pull_requests",
            "secondaryPapers",
            "secondary_papers",
            "secondaryPrs",
            "secondary_prs",
            "excludedPapers",
            "excluded_papers",
            "excludedPrs",
            "excluded_prs",
            "verificationIssues",
            "verification_issues",
            "prProgress",
            "pr_progress",
            "prDecisions",
            "pr_decisions",
        )
    )


def extract_v2_report(report, *, validate_urls=True):
    """Return a detached normalized V2 view, or None for legacy reports.

    Draft dictionaries deliberately need not pass delivery validation to render.
    Envelope metadata wins; legacy inventories are retained only for archiving.
    """
    if not is_v2_report(report):
        return None
    normalized = _normalize_v2(report)
    data = normalized
    if isinstance(report, Mapping):
        for key in ("reportV2", "report_v2"):
            if _is_v2_payload(report.get(key)):
                data = _normalize_v2(report[key])
                break
    if data is not normalized:
        for key in (
            "title",
            "as_of",
            "version",
            "generation",
            "coverage",
            "pull_requests",
            "pr_progress",
            "pr_decisions",
            "pending_pr_appendix",
            "research_synthesis",
            "synthesis_status",
            "audience",
            "job_id",
            "days",
            "generated_at",
            "report_contract_revision",
        ):
            if key in normalized:
                data[key] = normalized[key]
        # An envelope's explicit review status takes precedence over nested metadata.
        if "research_synthesis" in normalized or "synthesis_status" in normalized:
            synthesis = normalized.get("research_synthesis") or {}
            data["synthesis_status"] = synthesis.get("status") or normalized.get("synthesis_status")
            data["research_synthesis"] = synthesis

    def check_urls(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {"url", "source_url"} and child is not None and child != "":
                    _http_url(child)
                else:
                    check_urls(child)
        elif isinstance(value, list):
            for child in value:
                check_urls(child)

    if validate_urls:
        check_urls(data)
    return data


def _v2_slug(value):
    # Encode unsafe characters injectively, preserving the familiar route/ref IDs.
    return (
        "".join(
            char if re.fullmatch(r"[A-Za-z0-9_-]", char) else f"~{ord(char):x}~"
            for char in str(value)
        )
        or "~empty~"
    )


def _v2_url(source):
    url = source.get("url") or source.get("source_url")
    if url:
        _http_url(url)
        return url
    arxiv = str(source.get("arxiv_id") or "").strip()
    if re.fullmatch(r"(?:\d{4}\.\d{4,5}|[A-Za-z][A-Za-z.-]*/\d{7})(?:v\d+)?", arxiv):
        url = f"https://arxiv.org/abs/{arxiv}"
    else:
        repo, number = source.get("repository") or "", str(source.get("number", ""))
        if re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", repo
        ) and re.fullmatch(r"[1-9]\d*", number):
            url = f"https://github.com/{repo}/pull/{number}"
    if url:
        _http_url(url)
    return url or None


def _v2_source_label(source, fallback="来源"):
    if source.get("number"):
        return f"{source.get('repository', '')} #{source['number']}".strip()
    return _compact_excerpt(sanitize_prose(source.get("title") or fallback), 64)


def _v2_companion_label(item):
    label = (
        f"{item['repository']}#{item['number']}"
        if item.get("source_type") == "pr" and item.get("repository") and item.get("number")
        else item.get("title") or item.get("source_id") or "来源"
    )
    label = _compact_excerpt(sanitize_prose(label), 64)
    note = _compact_excerpt(sanitize_prose(item.get("relation_note")), 64)
    return f"{label}（{note}）" if note else label


def _v2_companions_by_card(papers, prs, merged_items):
    result = {}
    for key, card in {**papers, **prs}.items():
        companions = {}
        for item in [
            *(card.get("merged_companions") or []),
            *(item for item in merged_items if item.get("merged_into") == key),
        ]:
            if item.get("source_id"):
                companions.setdefault(item["source_id"], item)
        result[key] = list(companions.values())
    return result


def _v2_core_evidence(data, papers, prs):
    """Index core/narrative provenance without importing secondary-only refs."""
    source_ids = set(papers) | set(prs)
    ref_ids = set()

    def collect(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key == "source_id" and isinstance(child, str):
                    source_ids.add(child)
                elif key == "ref_id" and isinstance(child, str):
                    ref_ids.add(child)
                elif key in {"source_ids", "paper_ids", "pr_ids", "evidence_ref_ids"}:
                    target = ref_ids if key == "evidence_ref_ids" else source_ids
                    target.update(item for item in (child or []) if isinstance(item, str))
                else:
                    collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    for key in ("route_chapters", "executive_summary", "engineering_roadmap"):
        collect(data.get(key))
    evidence = {}

    def add(ref, owner=None):
        ref_id = ref.get("ref_id")
        if not ref_id:
            return
        source_id = ref.get("source_id") or owner
        target = evidence.setdefault(ref_id, {})
        if source_id and target.get("source_id") and source_id != target["source_id"]:
            return
        for key, value in ref.items():
            if key == "metrics":
                target[key] = list(dict.fromkeys([*target.get(key, []), *(value or [])]))
            elif value and not target.get(key):
                target[key] = value
        if source_id and not target.get("source_id"):
            target["source_id"] = source_id

    for source_id, card in {**papers, **prs}.items():
        for ref in card.get("evidence_refs") or []:
            add(ref, source_id)
    for ref in (data.get("appendices") or {}).get("evidence_catalog") or []:
        if (
            ref.get("source_id") in source_ids
            or ref.get("ref_id") in ref_ids
            or ref.get("ref_id") in evidence
        ):
            add(ref)
    return evidence


def _v2_shell(card):
    effects = card.get("effects_and_limits") or {}
    effects_text = "\n".join(
        f"{label}：{effects.get(key, '')}"
        for key, label in (
            ("result_summary", "效果"),
            ("experimental_conditions", "实验条件"),
            ("limitations", "局限"),
        )
    )
    return bool(card.get("is_placeholder")) or is_placeholder_pr_text(
        sanitize_prose(card.get("problem")),
        sanitize_prose(card.get("optimization")),
        sanitize_prose(effects_text),
    )


def _v2_archive_identity(card):
    if card.get("repository") and card.get("number") is not None:
        return card["repository"], card["number"]
    return card.get("pr_id") or card.get("id") or card.get("url") or card.get("title")


def _v2_context(report, *, validate_urls=True):
    data = extract_v2_report(report, validate_urls=validate_urls)
    outer = _normalize_v2(report)
    envelope = {
        key: outer[key] if key in outer else data[key]
        for key in (
            "audience",
            "job_id",
            "days",
            "as_of",
            "generated_at",
            "version",
            "title",
            "query",
        )
        if key in outer or key in data
    }
    is_v26 = _is_v26_report(data)
    warnings = []

    def deduplicate(items, id_key, collection):
        seen, result = set(), []
        for item in items:
            key = item.get(id_key)
            if key and key in seen:
                warnings.append(f"Duplicate source ID {key!r} in {collection}; kept first entry.")
                continue
            if key:
                seen.add(key)
            result.append(item)
        return result

    appendix = data.get("appendices") or {}
    merged_items = deduplicate(appendix.get("merged_items") or [], "source_id", "merged_items")
    tiers = {
        key: deduplicate(appendix.get(key) or [], id_key, key)
        for key, id_key in (
            ("secondary_papers", "paper_id"),
            ("secondary_prs", "pr_id"),
            ("excluded_papers", "source_id"),
            ("excluded_prs", "source_id"),
        )
    }
    issues = list(appendix.get("verification_issues") or [])
    paper_issues = [item for item in issues if item.get("source_type") == "paper"]
    pr_issues = [item for item in issues if item.get("source_type") == "pr"]
    papers = {card["paper_id"]: card for card in data.get("paper_cards", [])}
    all_prs = {card["pr_id"]: card for card in data.get("pr_cards", [])}
    prs = {key: card for key, card in all_prs.items() if not _v2_shell(card)}
    companions_by_card = _v2_companions_by_card(papers, prs, merged_items)
    archive = [
        dict(card, archive_reason="内容待补充，未纳入核心 PR")
        for key, card in all_prs.items()
        if key not in prs
    ]
    known = {_v2_archive_identity(card) for card in all_prs.values()}
    progress = {entry.get("source_id"): entry for entry in data.get("pr_progress", [])}
    decisions = {
        entry.get("source_id") or entry.get("id"): entry for entry in data.get("pr_decisions", [])
    }
    pending = {
        entry.get("id") or entry.get("source_id"): entry
        for entry in data.get("pending_pr_appendix", [])
    }
    pr_sources = {
        source_id: dict(
            source, id=source_id, repository=source.get("repository") or source.get("repo")
        )
        for source_id, source in pending.items()
        if source_id
    }
    pr_sources.update({source["id"]: source for source in data.get("pull_requests", [])})
    archived = {_v2_archive_identity(card): card for card in archive}
    for source in pr_sources.values():
        source_id = source.get("id")
        base_progress = progress.get(source_id, {})
        entry = dict(base_progress)
        for ledger in (decisions.get(source_id, {}), pending.get(source_id, {})):
            for field in ("relevance", "card_status", "card_reason"):
                if not entry.get(field) and ledger.get(field):
                    entry[field] = ledger[field]
            if not entry.get("relevance_reason"):
                entry["relevance_reason"] = ledger.get("reason") or ledger.get("relevance_reason")
        relevance = entry.get("relevance", "pending")
        if relevance not in {"direct", "related", "excluded", "pending"}:
            relevance = "pending"
        if relevance == "direct" and (entry.get("card_status") == "failed" or not base_progress):
            relevance = "failed_direct"
        identity = _v2_archive_identity(source)
        if relevance in {"failed_direct", "related", "excluded", "pending"}:
            reason = reader_inventory_reason(
                {
                    "relevanceReason": entry.get("relevance_reason"),
                    "reason": entry.get("reason"),
                    "cardReason": entry.get("card_reason"),
                },
                relevance,
            )
            if identity in archived:
                archived[identity]["archive_reason"] = reason
            elif identity not in known:
                archive.append(dict(source, archive_reason=reason))
                archived[identity] = archive[-1]
                known.add(identity)
    sources = {item["paper_id"]: item for item in appendix.get("unread_paper_index", [])}
    sources.update(papers)
    sources.update(all_prs)
    owners = {}
    registered = set(papers) | set(all_prs)
    for collection, items, id_key in (
        ("paper_cards", data.get("paper_cards", []), "paper_id"),
        ("pr_cards", data.get("pr_cards", []), "pr_id"),
        ("secondary_papers", tiers["secondary_papers"], "paper_id"),
        ("secondary_prs", tiers["secondary_prs"], "pr_id"),
        ("excluded_papers", tiers["excluded_papers"], "source_id"),
        ("excluded_prs", tiers["excluded_prs"], "source_id"),
    ):
        for item in items:
            key = item.get(id_key)
            if not key:
                continue
            if key in owners:
                warnings.append(f"Source ID {key!r} collision: {owners[key]} / {collection}.")
            else:
                owners[key] = collection
            if collection.startswith("secondary_"):
                if key not in registered:
                    sources[key] = item
                    registered.add(key)
    evidence = {}
    metric_keys = {}

    def add_ref(ref, owner=None):
        ref_id = ref.get("ref_id")
        if not ref_id:
            return
        target = evidence.setdefault(ref_id, {})
        source_id = ref.get("source_id") or owner
        conflict = source_id and target.get("source_id") and source_id != target["source_id"]
        if conflict:
            warnings.append(
                f"Conflicting ref_id {ref_id!r}: source_id {target['source_id']!r} / {source_id!r}; kept first source."
            )
        for key, value in ref.items():
            if key == "metrics":
                seen = metric_keys.setdefault(ref_id, set())
                metrics = target.setdefault(key, [])
                for metric in value or []:
                    if metric not in seen:
                        seen.add(metric)
                        metrics.append(metric)
            elif not conflict and value and not target.get(key):
                target[key] = value
        if owner and not target.get("source_id"):
            target["source_id"] = owner

    for ref in appendix.get("evidence_catalog", []):
        add_ref(ref)
    for source_id, card in {**papers, **all_prs}.items():
        for ref in card.get("evidence_refs", []):
            add_ref(ref, source_id)
    for card in [*tiers["secondary_papers"], *tiers["secondary_prs"]]:
        for ref in card.get("evidence_refs", []):
            add_ref(ref, card.get("paper_id") or card.get("pr_id"))
    routes = {chapter["route_id"]: chapter for chapter in data.get("route_chapters", [])}
    routed_papers = {key for route in routes.values() for key in route.get("paper_ids", [])}
    routed_prs = {key for route in routes.values() for key in route.get("pr_ids", [])}
    failed_archive = [
        item for item in archive if str(item.get("archive_reason", "")).startswith("校验失败待修")
    ]
    failed_pr_count = len(failed_archive)
    if is_v26:
        failed_ids = {
            item.get("source_id") or item.get("pr_id") or item.get("id") for item in failed_archive
        } - {None, ""}
        failed_pairs = {
            (item["repository"], item["number"])
            for item in failed_archive
            if item.get("repository") and item.get("number") is not None
        }
        for item in pr_issues:
            key = item.get("source_id")
            pair = (item.get("repository"), item.get("number"))
            if (not key or key not in failed_ids) and pair not in failed_pairs:
                failed_pr_count += 1
            if key:
                failed_ids.add(key)
            if pair[0] and pair[1] is not None:
                failed_pairs.add(pair)
    covered_papers = (
        set(papers)
        | {item.get("paper_id") for item in tiers["secondary_papers"]}
        | {item.get("source_id") for item in tiers["excluded_papers"]}
    )
    if is_v26:
        covered_papers.update(item.get("source_id") for item in paper_issues)
        covered_papers.update(
            item.get("source_id")
            for item in [
                *merged_items,
                *(item for items in companions_by_card.values() for item in items),
            ]
            if item.get("source_type") == "paper"
        )
    legacy_unread = deduplicate(
        [
            item
            for item in appendix.get("unread_paper_index", [])
            if item.get("paper_id") not in covered_papers
        ],
        "paper_id",
        "unread_paper_index",
    )
    covered_prs = [*tiers["secondary_prs"], *tiers["excluded_prs"], *pr_issues]
    if is_v26:
        covered_prs.extend(
            item
            for item in [
                *merged_items,
                *(item for items in companions_by_card.values() for item in items),
            ]
            if item.get("source_type") == "pr"
        )
    covered_ids = {item.get("pr_id") or item.get("source_id") for item in covered_prs} - {None, ""}
    covered_pairs = {
        (item["repository"], item["number"])
        for item in covered_prs
        if item.get("repository") and item.get("number") is not None
    }
    legacy_archive = [
        item
        for item in archive
        if (item.get("pr_id") or item.get("id")) not in covered_ids
        and _v2_archive_identity(item) not in covered_pairs
    ]
    if is_v26:
        unique_archive = {}
        for item in legacy_archive:
            unique_archive.setdefault(_v2_archive_identity(item), item)
        legacy_archive = list(unique_archive.values())
    return {
        "data": data,
        "envelope": envelope,
        "is_v26": is_v26,
        **tiers,
        "verification_issues": issues,
        "paper_issues": paper_issues,
        "pr_issues": pr_issues,
        "render_warnings": list(dict.fromkeys(warnings)),
        "failed_pr_count": failed_pr_count,
        "legacy_unread": legacy_unread,
        "legacy_archive": legacy_archive,
        "papers": papers,
        "prs": prs,
        "archive": archive,
        "sources": sources,
        "evidence": evidence,
        "core_evidence": _v2_core_evidence(data, papers, prs),
        "merged_items": merged_items,
        "companions_by_card": companions_by_card,
        "routes": routes,
        "unrouted_papers": [card for key, card in papers.items() if key not in routed_papers],
        "unrouted_prs": [card for key, card in prs.items() if key not in routed_prs],
    }


def _v2_gate(gate):
    if gate.get("passed") is True:
        return "交付门禁通过", "green"
    checks, failures = gate.get("checks", []), gate.get("failures", [])
    if not checks and not failures:
        return "门禁未评估", "gray"
    count = max(sum(check.get("passed") is not True for check in checks), len(set(failures)))
    return f"待复核（{count} 项未通过）", "orange"


def _v2_check_label(name):
    label = _V2_GATE_CHECKS.get(name)
    return f"{label} ({name})" if label else name


def _v2_failed_direct_count(context):
    if context is not None and "failed_pr_count" in context:
        return context["failed_pr_count"]
    return sum(
        str(item.get("archive_reason", "")).startswith("校验失败待修")
        for item in (context or {}).get("archive", [])
    )


def _v2_gate_metrics(gate, context=None):
    ratio_label = "未成卡 / 占位 PR 比例" if _v2_failed_direct_count(context) else "占位 PR 比例"
    passed_label = "通过" if gate.get("passed") is True else "未通过"
    if (context or {}).get("is_v26") and _v2_gate(gate)[1] == "gray":
        passed_label = "未评估"
    return [
        ("通过", passed_label),
        (ratio_label, f"{float(gate.get('shell_pr_ratio', 0)):.1%}"),
        ("全文精读数", gate.get("fulltext_paper_count", 0)),
        ("路线数", gate.get("route_count", 0)),
    ]


def _v2_gate_check_detail(check, context):
    detail = sanitize_prose(check.get("detail"))
    if check.get("name") != "shell_pr_ratio_within_limit" or "placeholder PR cards" not in detail:
        return detail
    failed_direct = _v2_failed_direct_count(context)
    dropped = re.search(r"\bdropped\s*=\s*(\d+)", detail)
    if not failed_direct or not dropped:
        return detail
    dropped = int(dropped.group(1))
    return (
        f"含校验失败待修 PR {min(failed_direct, dropped)} 条、"
        f"来源占位空壳 PR {max(0, dropped - failed_direct)} 条；原核查：{detail}"
    )


def _v2_has_taxonomy_details(data):
    return any(
        _substantive(sanitize_prose(row.get(key)))
        for row in (data.get("background_and_taxonomy") or {}).get("taxonomy_overview", [])
        for key in ("core_idea_summary", "vllm_ascend_status")
    )


def _v2_is_v25_overview(data):
    """Use one master overview unless this is a populated, legacy V2 matrix."""
    return not (data.get("executive_summary") or {}).get(
        "decision_matrix"
    ) or _v2_has_taxonomy_details(data)


def _v2_chapters(data):
    if _is_v26_report(data):
        return tuple(
            (key, title)
            for key, (_, title) in zip(
                ("summary", "taxonomy", "routes", "roadmap", "appendices"), _V2_CHAPTERS
            )
        )
    if _v2_is_v25_overview(data):
        return (
            ("exec-summary", "核心结论"),
            ("background-taxonomy", "核心瓶颈与技术路线总览"),
            *_V2_CHAPTERS[2:],
        )
    return _V2_CHAPTERS


def _v2_taxonomy_headers(data):
    if _v2_has_taxonomy_details(data):
        return [
            "技术路线",
            "核心思路（怎么做的）",
            "解决的关键瓶颈",
            "主要代价与边界",
            "代表论文与 vLLM/Ascend 落地",
        ]
    return ["技术路线", "核心机制", "解决的关键瓶颈", "主要代价与权衡", "代表来源"]


def _v2_content_review(data):
    status = (data.get("research_synthesis") or {}).get("status") or data.get("synthesis_status")
    if status == "approved" or (
        status == "generated" and (data.get("delivery_gate") or {}).get("passed") is True
    ):
        return "内容审查通过", "green"
    return {
        "needs_review": ("内容待复核", "orange"),
        "unavailable": ("审查未完成", "gray"),
        "generated": ("内容待复核", "orange"),
    }.get(status)


def _v2_venue_badge(card):
    venue = sanitize_prose(card.get("venue_name"))
    tier = card.get("venue_tier")
    if tier == "ccf_a":
        return f"CCF-A · {venue}" if venue else "CCF-A 顶会", "gold"
    if tier in {"top_venue", "peer_reviewed"}:
        label, color = ("顶会录用", "indigo") if tier == "top_venue" else ("正式录用", "teal")
        return f"{label} · {venue}" if venue else label, color
    if tier == "preprint":
        return "arXiv 预印本", "gray"
    return None


def _v2_route_count(papers, prs):
    count = f"{len(papers)} 篇核心论文 · {len(prs)} 条核心 PR"
    ccf_a = sum(card.get("venue_tier") == "ccf_a" for card in papers)
    return count + (f" · 含 {ccf_a} 篇 CCF-A" if ccf_a else "")


def _v2_route_lead(route):
    lead = sanitize_prose(route.get("brief_lead")) or sanitize_prose(
        route.get("comparative_narrative")
    )
    fields = []
    for key, label in (
        ("bottleneck_solved", "针对核心瓶颈"),
        ("vllm_ascend_summary", "vLLM / Ascend 落地速评"),
        ("tradeoff_summary", "权衡与选型要点"),
    ):
        value = sanitize_prose(route.get(key))
        redundant = re.sub(r"\W", "", value).casefold() in re.sub(r"\W", "", lead).casefold()
        if value and (key != "tradeoff_summary" or not redundant):
            fields.append((label, _compact_excerpt(value, 160)))
    return lead, fields


def _v2_engineering_applicability(card):
    effects = card.get("effects_and_limits") or {}
    return sanitize_prose(effects.get("engineering_applicability")) or _compact_excerpt(
        "；".join(
            value
            for key in ("vllm_relation", "ascend_relevance")
            if (value := sanitize_prose(card.get(key)))
        ),
        120,
    )


def _v2_header(context):
    data = context["data"]
    if context.get("is_v26"):
        data = {**data, **context["envelope"]}
    title = sanitize_prose(data.get("title") or data.get("query") or "研究调研报告")
    query = sanitize_prose(data.get("query"))
    subtitle = (
        query
        if query and re.sub(r"\W", "", query).casefold() not in re.sub(r"\W", "", title).casefold()
        else ""
    )
    date = data.get("as_of") or (data.get("generation") or {}).get("captured_at")
    papers = list(context["papers"].values())
    total = len(papers)
    ft = sum(card.get("read_depth") == "fulltext" for card in papers)
    ccf_a = sum(card.get("venue_tier") == "ccf_a" for card in papers)
    if not any(card.get("venue_tier") not in {None, "", "unknown"} for card in papers):
        coverage = (data.get("appendices") or {}).get("retrieval_coverage_summary") or {}
        ccf_a = coverage.get("ccf_a_papers_read", 0)
    depth = f"全文 {ft} 篇"
    if ccf_a:
        depth = (depth + "，" if ft < total else "") + f"含 {ccf_a} 篇 CCF-A 顶会/顶刊"
    meta = [
        f"精读论文 {total} 篇（{depth}）",
        f"核心 PR {len(context['prs'])} 条",
        f"技术路线 {len(context['routes'])} 条",
    ]
    if context.get("is_v26"):
        checked = sum(
            item.get("check_status") == "verified"
            for item in [*context["secondary_papers"], *context["secondary_prs"]]
        )
        meta.append(f"次要已检 {checked} 项")
    if date:
        try:
            meta.append("生成于 " + _beijing_day(str(date)))
        except (ValueError, TypeError):
            pass  # An invalid draft timestamp must not fabricate a generation date.
    return title, subtitle, meta


def _v2_card_sections(card, paper=False, *, editorial=False):
    """The shared three-part card contract, with independently scannable fields."""
    effects = card.get("effects_and_limits") or {}
    if paper:
        problem, method = card.get("problem") or {}, card.get("method") or {}
        return [
            (
                "1. 研究问题",
                [
                    ("场景", problem.get("scenario")),
                    ("已有 Gap", problem.get("existing_gap")),
                    ("影响", problem.get("impact")),
                ],
            ),
            (
                "2. 优化方法",
                [
                    ("Key idea", method.get("key_idea")),
                    ("具体 Design", method.get("concrete_design")),
                ],
            ),
            (
                "3. 效果与边界",
                [
                    ("性能结果", effects.get("performance_summary")),
                    ("实验条件", effects.get("experimental_conditions")),
                    ("适用限制", effects.get("limitations")),
                    *(
                        [("vLLM / Ascend 适用性", _v2_engineering_applicability(card))]
                        if editorial
                        else []
                    ),
                ],
            ),
        ]
    return [
        ("1. 研究问题", [("", card.get("problem"))]),
        ("2. 优化方法", [("", card.get("optimization"))]),
        (
            "3. 效果与边界",
            [
                ("性能与验证结果", effects.get("result_summary")),
                ("实验条件", effects.get("experimental_conditions")),
                ("适用限制", effects.get("limitations")),
                ("Ascend 适用性依据", card.get("ascend_evidence")),
            ],
        ),
    ]


def _v2_paper_meta(card):
    venue_or_year = sanitize_prose(card.get("venue_or_year"))
    venue_badge = _v2_venue_badge(card)
    normalized_venue = re.sub(r"\W", "", venue_or_year).casefold()
    redundant = (
        venue_badge
        and normalized_venue
        and normalized_venue in re.sub(r"\W", "", venue_badge[0]).casefold()
    )
    meta = [] if redundant else [venue_or_year]
    if card.get("citation_count") is not None:
        meta.append(f"引用 {card['citation_count']}")
    authors = card.get("authors", [])
    if authors:
        meta.append("作者 " + "、".join(authors[:3]) + (" 等" if len(authors) > 3 else ""))
    return [item for item in meta if item]


def _v2_pr_hardware_label(card):
    """Keep PR header metadata at hardware-family granularity without changing evidence."""
    raw = sanitize_prose(card.get("hardware_dependency"))
    if not raw:
        return ""
    source_path = r"[\w./\\-]+\.(?:py|cu|cuh|cpp|cc|h|hpp)(?![A-Za-z0-9_])"
    symbol = r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+(?![A-Za-z0-9_])"
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9_]*", raw.casefold())
    unverified = re.search(r"尚未取得|无法确定|待核验|待验证", raw)
    if (
        len(raw) <= 36
        and not re.search(source_path, raw, re.IGNORECASE)
        and not re.search(r"(?:后端线索|硬件专用后端|执行接口)\s*[:：]", raw)
        and not re.search(symbol, raw)
        and len(tokens) == len(set(tokens))
        and not unverified
    ):
        return raw
    labels = [
        label
        for pattern, label in (
            (r"ascend|cann|vllm[-_]ascend|昇腾|910b", "Ascend NPU / CANN"),
            (r"cuda|nvidia|flashinfer|cutlass|triton|cudagraph", "CUDA / NVIDIA 后端"),
            (r"rocm|hip\b|aiter|gfx9|mi3\d\d|amd", "AMD ROCm / HIP 后端"),
            (r"框架配置|执行接口|调度|scheduler", "框架调度 / 配置层"),
        )
        if re.search(pattern, raw, re.IGNORECASE)
    ]
    if labels:
        return " · ".join(labels)
    if unverified:
        return "硬件依赖待核验"
    clean = re.sub(source_path, "", raw, flags=re.IGNORECASE)
    clean = re.sub(symbol, "", clean)
    clean = re.sub(r"[,;，；]\s*(?=[,;，；]|$)", "", clean)
    return _compact_excerpt(clean.strip(" ，,;；:：·"), 36)


def _v2_pr_state(card):
    state = {"open": "开放", "closed": "已关闭", "merged": "已合入"}.get(
        card.get("state"), card.get("state", "")
    )
    if card.get("merged_at"):
        try:
            return "已合入 " + _beijing_day(card["merged_at"])
        except ValueError:
            return "已合入"
    return state


def html_report(report):
    """Render a responsive PR-first report with direct evidence links."""
    if is_v2_report(report):
        return _html_report_v2(report)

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
            ("failed_direct", "校验失败待修 PR"),
            ("related", "相关背景 PR"),
            ("excluded", "已排除 PR"),
            ("pending", "待筛选 PR"),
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
                label = (
                    "英文原摘要（已精读，节选）" if details["suppressPdfSummary"] else "论文摘要"
                )
                chunks.append(f"<details><summary>{label}</summary>")
                chunks.append(p(details["summary"]) + "</details>")
            if details["rows"]:
                chunks.append("<dl>")
                for label, text in details["rows"]:
                    chunks.append(
                        f"<dt>{label}</dt><dd>{escape(text).replace(chr(10), '<br>')}</dd>"
                    )
                chunks.append("</dl>")
            if details["provenance"]:
                chunks.append(
                    '<details class="paper-provenance"><summary>'
                    f"原文溯源（{len(details['provenance'])} 条）</summary>"
                )
                for ref in details["provenance"]:
                    label = f"[{ref['ref_id']}] {ref['section']}".strip()
                    chunks.append(p(label + (" · " + ref["quote"] if ref["quote"] else ""), "meta"))
                chunks.append("</details>")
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


_V2_CSS = """
*{box-sizing:border-box}
html{background:#f8fafc;color:#334155;scroll-behavior:smooth}
body{margin:0;font-family:system-ui,-apple-system,'PingFang SC','Microsoft YaHei','Noto Sans CJK SC',sans-serif;line-height:1.75;overflow-wrap:anywhere}
.sheet{max-width:1040px;margin:32px auto;background:#fff;padding:clamp(18px,4vw,48px);border:1px solid #e2e8f0;border-radius:12px}
h1,h2,h3,h4{color:#0f172a;line-height:1.4;break-after:avoid}
h1{font-size:clamp(1.7rem,4vw,2.5rem);margin:.7rem 0}
h2{font-size:1.55rem;border-bottom:2px solid #e2e8f0;padding-bottom:12px;margin:42px 0 22px}
h3{font-size:1.22rem;margin:24px 0 12px}h4{font-size:1.05rem;margin:0 0 8px}
p{margin:.6em 0}a{color:#1d4ed8;text-underline-offset:3px}section,article,div{min-width:0}
.eyebrow{font-size:.75rem;letter-spacing:.16em;color:#64748b}.subtitle{color:#475569}
.meta-strip,.chips{display:flex;flex-wrap:wrap;gap:7px;align-items:center}
.pill,.source-chip,.route-chip,.ref-chip{display:inline-block;border-radius:5px;padding:2px 8px;background:#f1f5f9;font-size:.76rem;line-height:1.65;text-decoration:none}
.green{color:#166534;background:#ecfdf5}.blue{color:#1e40af;background:#eff6ff}.orange{color:#9a3412;background:#fff7ed}.gray{color:#475569;background:#f1f5f9}.indigo{color:#4338ca;background:#eef2ff}
.gold{color:#92400e;background:#fef3c7;border:1px solid #fcd34d}.teal{color:#0f766e;background:#f0fdfa}
.toc{margin:24px 0;padding:18px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px}
.toc ol{display:grid;grid-template-columns:1fr 1fr;gap:8px 24px;margin:0 0 14px;padding-left:24px;font-size:.88rem}
.toc .chips{border-top:1px solid #e2e8f0;padding-top:12px}.toc a{color:#334155}
.callout{border-left:4px solid #0f766e;background:#f0fdfa;border:1px solid #ccfbf1;border-left-width:4px;border-left-color:#0f766e;padding:16px 20px;border-radius:0 8px 8px 0}
.takeaways{margin-bottom:0;padding-left:22px}.takeaways li{padding:4px 0}
.table-wrap{overflow-x:auto;margin:16px 0;border:1px solid #e2e8f0;border-radius:8px}
table{width:100%;border-collapse:collapse;font-size:.82rem;text-align:left}
th{background:#f1f5f9;color:#0f172a;font-weight:650}th,td{padding:10px;vertical-align:top;border-bottom:1px solid #e2e8f0}
tbody tr:nth-child(even){background:#f8fafc}tr:last-child td{border-bottom:0}
.decision-table{min-width:850px}.taxonomy-table{min-width:700px}.table-wrap .chips{gap:4px;margin-top:6px}
.taxonomy-table th{background:#1e293b;color:#fff}.taxonomy-table th:nth-child(1){width:15%}.taxonomy-table th:nth-child(2){width:23%}.taxonomy-table th:nth-child(3),.taxonomy-table th:nth-child(4){width:19%}.taxonomy-table th:nth-child(5){width:24%}
.bottleneck-grid{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin:18px 0 26px}
.bottleneck-card{background:#f8fafc;border:1px solid #e2e8f0;border-top:3px solid #4f46e5;border-radius:10px;padding:18px 20px}
.bottleneck-card:nth-child(4n+2){border-top-color:#0d9488}.bottleneck-card:nth-child(4n+3){border-top-color:#d97706}.bottleneck-card:nth-child(4n+4){border-top-color:#2563eb}
.bottleneck-card header{display:flex;gap:10px;align-items:baseline}.bottleneck-card h4{font-size:1.04rem;color:#0f172a}.bottleneck-card .pill{font-variant-numeric:tabular-nums}.bottleneck-card p{font-size:14.5px;line-height:1.72;color:#334155}
.route-header{padding:18px 20px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px}.route-header h3{margin:0 0 10px}
.route-lead{margin:12px 0 20px;padding:14px 20px;border-left:3px solid #2563eb;border-radius:0 8px 8px 0;background:#eff6ff;font-size:15px;line-height:1.75}
.route-lead .lead-detail{font-size:14px;color:#475569;margin:.45em 0}.route-lead strong{color:#1e40af}
.reading-card{border:1px solid #dbeafe;border-left:4px solid #2563eb;border-radius:8px;margin:20px 0;overflow:hidden}
.reading-card.pr-card{border-color:#ccfbf1;border-left-color:#0d9488}
.card-header{padding:16px 20px;background:#eff6ff}.pr-card .card-header{background:#f0fdfa}
.card-body{padding:4px 20px 12px;font-size:15px}.card-section{padding:12px 0;border-bottom:1px solid #e2e8f0}
.key-idea-box{background:#eef2ff;border-left:3px solid #4f46e5;border-radius:0 6px 6px 0;padding:10px 14px;margin:6px 0 12px;font-size:15px;color:#0f172a}.key-idea-box strong{display:block;color:#4338ca;font-size:.78rem;letter-spacing:.04em}
.design-list{margin:8px 0}.design-item{background:#f8fafc;border:1px solid #e2e8f0;border-radius:6px;padding:10px 14px;margin:8px 0}.design-item header{display:flex;flex-wrap:wrap;gap:6px 10px;align-items:baseline}.design-item strong{color:#0f172a}.design-challenge{font-size:13px;color:#64748b}.design-item p{font-size:14.5px;line-height:1.72;color:#1e293b}
.card-section:last-child{border:0}.card-section h4{color:#1e40af;font-size:.92rem}.pr-card .card-section h4{color:#0f766e}
.card-section dl{margin:0}.card-section dl.field-grid{display:grid;grid-template-columns:7.5rem 1fr;gap:6px 14px}.card-section dt{font-size:.82rem;color:#64748b;font-weight:600;margin:0}.card-section dd{margin:0}.card-section dd p:first-child{margin-top:0}.card-section dd p:last-child{margin-bottom:0}
.card-footer{border-top:1px solid #e2e8f0;padding:9px 20px;font-size:.78rem;color:#64748b}.ref-chip{vertical-align:super;font-size:.68rem;padding:0 5px;margin:0 2px}
.roadmap-grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}.roadmap-panel{padding:18px;border:1px solid #e2e8f0;border-top:4px solid currentColor;border-radius:7px}.roadmap-panel h3{font-size:1.05rem;margin:0 0 14px}.roadmap-item{color:#334155;border-top:1px solid #cbd5e1;padding-top:12px;margin-top:12px}.roadmap-item h4{font-size:.94rem}.roadmap-item p{font-size:.88rem}
.appendix-block{border:1px solid #e2e8f0;border-radius:7px;margin:12px 0;padding:12px 16px}.appendix-block summary{cursor:pointer;font-weight:600;color:#334155}.appendix-block table{font-size:.75rem}.appendix-block td,.appendix-block th{padding:7px}.appendix-block .table-wrap{border-radius:4px}.evidence-quote{color:#64748b;font-size:.78rem}
.muted{color:#64748b;font-size:.82rem}.report-footer{margin-top:32px;border-top:1px solid #e2e8f0;padding-top:12px;color:#64748b;font-size:.75rem}
:target{scroll-margin-top:16px;outline:2px solid #93c5fd;outline-offset:4px}
@media(max-width:680px){.sheet{margin:0;border:0;border-radius:0}.toc ol,.roadmap-grid,.bottleneck-grid,.card-section dl.field-grid{grid-template-columns:1fr}h2{font-size:1.3rem}.card-header,.card-body,.card-footer{padding-left:14px;padding-right:14px}}
@page{size:A4;margin:16mm}
@media print{html{background:#fff}.sheet{max-width:none;padding:0;margin:0;border:0}body{font-size:9pt}.table-wrap{overflow:visible}.decision-table,.taxonomy-table{min-width:0}th,td{padding:5px;font-size:7.5pt}.toc{padding:10px}.roadmap-grid{display:block}.roadmap-panel{margin:12px 0}h2{margin-top:24px}a{color:inherit}.appendix-block::details-content{content-visibility:visible}.appendix-block> :not(summary){display:block}.reading-card{box-decoration-break:clone}thead{display:table-header-group}}
"""


_V26_CSS = """
.nested-details{margin:16px 0 8px 16px;padding:10px 14px;border-left:2px solid #dce5ef;background:#fafbfd}
.nested-details>summary{cursor:pointer;font-weight:650;padding:4px 0}
@media print{details, details[open]{display:block}details::details-content{content-visibility:visible}details> :not(summary){display:block}.nested-details{margin-left:8px}}
"""


def _html_v26_appendices(context):
    """Compact V2.6 appendices; complete audit records remain in report.json."""

    def raw(value):
        return escape(str(value) if value is not None else "", quote=True)

    def prose(value):
        return raw(sanitize_prose(value))

    def compact(value, limit=180):
        return raw(_compact_excerpt(sanitize_prose(value), limit))

    def link(item, label):
        url = _v2_url(item)
        label = raw(label)
        return (
            f'<a href="{raw(url)}" target="_blank" rel="noopener noreferrer">{label}</a>'
            if url
            else label
        )

    def pill(label, color="gray"):
        return f'<span class="pill {color}">{raw(label)}</span>'

    def table(headers, rows, ids=None):
        if not rows:
            return '<p class="muted">本次暂无条目。</p>'
        head = "".join(f'<th scope="col">{raw(label)}</th>' for label in headers)
        body = []
        for index, row in enumerate(rows):
            attr = f' id="{raw(ids[index])}"' if ids else ""
            body.append(f"<tr{attr}>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>")
        return f'<div class="table-wrap"><table><thead><tr>{head}</tr></thead><tbody>{"".join(body)}</tbody></table></div>'

    def details(label, content):
        return f'<details class="appendix-block"><summary>{raw(label)}</summary>{content}</details>'

    def issues(items):
        return table(
            ["来源", "阶段", "可重试", "原因"],
            [
                [
                    link(item, item.get("source_id")),
                    raw(item.get("stage")),
                    pill(_v26_metric(item.get("retryable"))),
                    compact(item.get("reason")),
                ]
                for item in items
            ],
        )

    secondary_papers, secondary_prs = context["secondary_papers"], context["secondary_prs"]
    totals = _v26_funnel_totals(context)
    paper_excluded = totals["paper_prefiltered"] + totals["excluded_papers"]
    pr_excluded = totals["pr_prefiltered"] + totals["excluded_prs"]
    content = table(
        ["编号 / 标题", "出处 / 路线", "一句话要点"],
        [
            [
                raw(item.get("paper_id")) + " · " + link(item, sanitize_prose(item.get("title"))),
                " · ".join(
                    prose(value)
                    for value in (item.get("venue_or_year"), item.get("route_id"))
                    if value
                ),
                compact(item.get("light_summary")),
            ]
            for item in secondary_papers
        ],
    )
    if context["paper_issues"]:
        content += "<h3>论文核查说明</h3>" + issues(context["paper_issues"])
    if context["legacy_unread"]:
        content += table(
            ["编号", "标题", "来源 / 年份", "说明"],
            [
                [
                    raw(item.get("paper_id")),
                    link(item, sanitize_prose(item.get("title"))),
                    prose(item.get("venue_or_year")),
                    prose(item.get("one_line_note")),
                ]
                for item in context["legacy_unread"]
            ],
        )
    content += (
        f'<p class="muted">论文排除汇总：预筛排除 {totals["paper_prefiltered"]} 篇'
        f" · 初筛排除 {totals['excluded_papers']} 篇 · 同类合并 {totals['merged_papers']} 篇；"
        "完整排除台账见同任务 report.json。</p>"
    )
    parts = [
        details(
            f"附录 A：次要参考论文与核查说明（次要 {len(secondary_papers)} 篇 · 排除 {paper_excluded} 篇）",
            content,
        )
    ]
    rows = []
    for ref_id, ref in context["core_evidence"].items():
        source = context["sources"].get(ref.get("source_id"), {})
        rows.append(
            [
                raw(ref_id),
                link(
                    {"url": ref.get("source_url") or _v2_url(source)},
                    ref.get("source_id") or "原始来源",
                )
                + " · "
                + prose(ref.get("section")),
                prose(sanitize_evidence_quote(ref.get("quote_excerpt"), limit=140))
                + " "
                + " ".join(pill(metric) for metric in ref.get("metrics", [])),
            ]
        )
    parts.append(
        details(
            f"附录 B：核心证据引文溯源目录（{len(rows)} 条）",
            table(
                ["引文编号", "来源 / 章节", "摘录与指标"],
                rows,
                ["ev-" + _v2_slug(key) for key in context["core_evidence"]],
            )
            + '<p class="muted">注：仅展示核心精读卡片溯源，完整原始引文目录与次要参考证据已留存于同任务 report.json。</p>',
        )
    )
    rows = []
    for item in secondary_prs:
        badges = pill(_v2_pr_state(item)) if item.get("state") else ""
        if value := item.get("ascend_applicability"):
            badges += " " + pill(*_V2_ASCEND.get(value, (value, "gray")))
        rows.append(
            [
                link(item, f"{item.get('repository', '')}#{item.get('number', '')}"),
                compact(item.get("title"), 100) + " " + badges,
                compact(item.get("light_summary")),
            ]
        )
    content = table(["PR", "标题 / 状态", "一句话要点"], rows)
    if context["pr_issues"]:
        content += "<h3>PR 核查说明</h3>" + issues(context["pr_issues"])
    content += (
        f'<p class="muted">PR 排除汇总：预筛排除 {totals["pr_prefiltered"]} 条'
        f" · 初筛排除 {totals['excluded_prs']} 条 · 同类合并 {totals['merged_prs']} 条；"
        "完整排除台账见同任务 report.json。</p>"
    )
    if context["legacy_archive"]:
        content += "<h3>历史归档兼容</h3>" + table(
            ["PR", "标题", "状态 / 原因"],
            [
                [
                    link(item, item.get("pr_id") or item.get("id") or item.get("title")),
                    prose(item.get("title")),
                    prose(item.get("archive_reason")),
                ]
                for item in context["legacy_archive"]
            ],
        )
    parts.append(
        details(
            f"附录 C：次要参考 PR 与核查说明（次要 {len(secondary_prs)} 条 · 待修 {len(context['pr_issues'])} 条 · 排除 {pr_excluded} 条）",
            content,
        )
    )
    data = context["data"]
    coverage = (data.get("appendices") or {}).get("retrieval_coverage_summary") or {}
    gate = data.get("delivery_gate") or {}
    content = "<h3>两级漏斗覆盖与核查完整性</h3>" + table(
        ["指标", "值"],
        [[raw(label), raw(value)] for label, value in _v26_coverage_rows(coverage, context)],
    )
    content += "".join(f"<p>{prose(note)}</p>" for note in dict.fromkeys(coverage.get("notes", [])))
    if budget := _v26_budget_rows(coverage):
        content += "<h3>弹性预算与停止原因</h3>" + table(
            ["指标", "值"],
            [[raw(label), raw(value)] for label, value in budget],
        )
    content += "<h3>交付门禁</h3>" + pill(*_v2_gate(gate))
    content += table(
        ["指标", "值"],
        [[raw(label), raw(value)] for label, value in _v2_gate_metrics(gate, context)],
    )
    content += table(
        ["检查项", "状态", "说明"],
        [
            [
                raw(_v2_check_label(item.get("name"))),
                pill(
                    "通过" if item.get("passed") is True else "未通过",
                    "green" if item.get("passed") is True else "orange",
                ),
                prose(_v2_gate_check_detail(item, context)),
            ]
            for item in gate.get("checks", [])
        ],
    )
    if gate.get("failures"):
        content += (
            "<p>未通过项："
            + raw("、".join(_v2_check_label(key) for key in dict.fromkeys(gate["failures"])))
            + "</p>"
        )
    if context["render_warnings"]:
        content += (
            "<h4>渲染诊断</h4><ul>"
            + "".join(f"<li>{raw(warning)}</li>" for warning in context["render_warnings"])
            + "</ul>"
        )
    content += '<p class="muted">完整排除台账与原始引文目录见同任务 report.json。</p>'
    parts.append(details("附录 D：两级漏斗覆盖、弹性预算与交付门禁核查详情", content))
    return "".join(parts)


def _html_report_v2(report):
    context = _v2_context(report)
    data = context["data"]
    evidence = context["core_evidence"] if context["is_v26"] else context["evidence"]
    chapters = _v2_chapters(data)
    v25_overview = _v2_is_v25_overview(data)
    taxonomy_details = _v2_has_taxonomy_details(data)

    def text(value):
        return escape(sanitize_prose(value), quote=True)

    def inline(value):
        clean = sanitize_prose(value)
        parts, start = [], 0
        for match in re.finditer(r"\[([^\[\]\n]+)\]", clean):
            if match[1] in evidence:
                parts.append(escape(clean[start : match.start()], quote=True))
                parts.append(ref_link(match[1]))
                start = match.end()
        parts.append(escape(clean[start:], quote=True))
        return "".join(parts)

    def prose(value):
        return "".join(
            f"<p>{inline(line)}</p>" for line in sanitize_prose(value).splitlines() if line.strip()
        )

    def link(source, label=None):
        label = text(label if label is not None else _v2_source_label(source))
        url = _v2_url(source)
        if not url:
            return label
        return f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">{label}</a>'

    def pill(label, color="gray"):
        return f'<span class="pill {color}">{text(label)}</span>'

    def status(value, mapping):
        return pill(*mapping.get(value, ("待验证", "gray")))

    def route_link(route_id, label=None):
        route = context["routes"].get(route_id)
        label = text(label or (route or {}).get("title") or route_id or "未指定路线")
        return (
            f'<a class="route-chip" href="#route-{_v2_slug(route_id)}">{label}</a>'
            if route
            else label
        )

    def source_links(ids):
        return (
            '<div class="chips">'
            + " ".join(
                '<span class="source-chip">'
                + link(
                    context["sources"].get(key, {}),
                    _v2_source_label(context["sources"].get(key, {}), key),
                )
                + "</span>"
                for key in dict.fromkeys(ids)
            )
            + "</div>"
        )

    def ref_link(ref_id):
        return f'<a class="ref-chip" href="#ev-{_v2_slug(ref_id)}">[{text(ref_id)}]</a>'

    def refs(card):
        ids = dict.fromkeys(ref.get("ref_id") for ref in card.get("evidence_refs", []))
        links = " ".join(ref_link(key) for key in ids if key in evidence)
        if context["is_v26"]:
            companions = context["companions_by_card"].get(
                card.get("paper_id") or card.get("pr_id")
            )
            if companions:
                merged = "；".join(link(item, _v2_companion_label(item)) for item in companions)
                provenance = "<br>溯源：" + links if links else ""
                return (
                    '<footer class="card-footer">同类合并项：' + merged + provenance + "</footer>"
                )
        return '<footer class="card-footer">溯源：' + links + "</footer>" if links else ""

    def table(headers, rows, css="", row_ids=None):
        if not rows:
            return '<p class="muted">本次暂无条目。</p>'
        head = "".join(f'<th scope="col">{text(label)}</th>' for label in headers)
        body = []
        for index, row in enumerate(rows):
            attr = f' id="{row_ids[index]}"' if row_ids else ""
            body.append(f"<tr{attr}>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>")
        return f'<div class="table-wrap"><table class="{css}"><thead><tr>{head}</tr></thead><tbody>{"".join(body)}</tbody></table></div>'

    def chapter(index):
        key, title = chapters[index - 1]
        return f'<section id="{key}"><h2>{index}. {title}</h2>'

    def card_body(card, paper=False):
        parts = ['<div class="card-body">']
        for section_index, (heading, fields) in enumerate(
            _v2_card_sections(card, paper, editorial=True)
        ):
            parts.append(f'<section class="card-section"><h4>{heading}</h4>')
            if paper and section_index == 1:
                method = card.get("method") or {}
                parts.append(
                    '<div class="key-idea-box"><strong>Key Idea</strong>'
                    + prose(method.get("key_idea"))
                    + "</div>"
                )
                if points := method.get("design_points"):
                    parts.append('<div class="design-list" aria-label="核心 Design">')
                    for index, point in enumerate(points, 1):
                        parts.append(
                            '<div class="design-item"><header>'
                            + pill(f"Design {index}", "indigo")
                            + f"<strong>【{text(point.get('title'))}】</strong>"
                            + '<span class="design-challenge">解决挑战：'
                            + inline(point.get("challenge_addressed"))
                            + "</span></header>"
                            + prose(point.get("mechanism"))
                            + "</div>"
                        )
                    parts.append("</div></section>")
                    continue
                fields = [("具体 Design", method.get("concrete_design"))]
            grid = ' class="field-grid"' if any(label for label, _ in fields) else ""
            parts.append(f"<dl{grid}>")
            for label, value in fields:
                if label:
                    parts.append(f"<dt>{label}</dt>")
                parts.append(f"<dd>{prose(value)}</dd>")
            parts.append("</dl></section>")
        return "".join(parts) + "</div>" + refs(card)

    def paper_card(card):
        full = card.get("read_depth") == "fulltext"
        metadata = "".join(pill(item) for item in _v2_paper_meta(card))
        if venue := _v2_venue_badge(card):
            metadata = pill(*venue) + metadata
        metadata += pill("全文精读" if full else "基于摘要", "green" if full else "gray")
        if card.get("arxiv_id"):
            metadata += (
                '<span class="source-chip">'
                + link({"arxiv_id": card["arxiv_id"]}, "arXiv " + card["arxiv_id"])
                + "</span>"
            )
        return (
            '<article class="reading-card paper-card"><header class="card-header">'
            + f"<h4>{link(card, card.get('title'))}</h4>"
            + '<div class="chips">'
            + metadata
            + "</div></header>"
            + card_body(card, True)
            + "</article>"
        )

    def pr_card(card):
        return (
            '<article class="reading-card pr-card"><header class="card-header">'
            + '<div class="muted">'
            + link(card)
            + "</div>"
            + f'<h4>{text(card.get("title"))}</h4><div class="chips">'
            + status(card.get("vllm_status"), _V2_VLLM)
            + status(card.get("ascend_applicability"), _V2_ASCEND)
            + "".join(
                pill(value) for value in (_v2_pr_hardware_label(card), _v2_pr_state(card)) if value
            )
            + "</div></header>"
            + card_body(card)
            + "</article>"
        )

    title, subtitle, meta = _v2_header(context)
    css = _V2_CSS + (_V26_CSS if context["is_v26"] else "")
    revision = "V2.6" if context["is_v26"] else "V2.5"
    chunks = [
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f'<title>{text(title)}</title><style>{css}</style></head><body><article class="sheet">',
        f'<header class="hero"><div class="eyebrow">RESEARCH REPORT / {revision}</div>',
        f"<h1>{text(title)}</h1>",
        f'<p class="subtitle">{text(subtitle)}</p>' if subtitle else "",
        '<div class="meta-strip">' + " ".join(pill(item) for item in meta),
        pill(*_v2_gate(data.get("delivery_gate") or {})),
        pill(*review) if (review := _v2_content_review(data)) else "",
        "</div></header>",
        '<nav class="toc" aria-label="调研报告目录"><ol>',
    ]
    chunks.extend(f'<li><a href="#{key}">{label}</a></li>' for key, label in chapters)
    chunks.append('</ol><div class="chips">')
    chunks.extend(route_link(key) for key in context["routes"])
    chunks.append("</div></nav>")

    summary = data.get("executive_summary") or {}
    chunks.extend(
        [
            chapter(1),
            '<div class="callout"><h3>核心结论</h3>',
            prose(summary.get("direct_answer")),
            '<ul class="takeaways">',
        ]
    )
    chunks.extend(f"<li>{inline(item)}</li>" for item in summary.get("key_takeaways", []))
    chunks.append("</ul></div>")
    if not v25_overview:
        chunks.append("<h3>核心决策矩阵</h3>")
        chunks.append(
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
                        route_link(row.get("route_id"), row.get("route_name")),
                        text(row.get("method_name"))
                        + "<br>"
                        + pill(_V2_SOURCE_TYPES.get(row.get("source_type"), "来源"))
                        + source_links(row.get("source_ids", [])),
                        status(row.get("vllm_status"), _V2_VLLM),
                        status(row.get("ascend_applicability"), _V2_ASCEND),
                        inline(row.get("key_gain")),
                        inline(row.get("limitation")),
                    ]
                    for row in summary.get("decision_matrix", [])
                ],
                "decision-table",
            )
        )
    background = data.get("background_and_taxonomy") or {}
    chunks.extend(
        [
            "</section>",
            chapter(2),
            "<h3>问题界定</h3>",
            prose(background.get("problem_framing")),
            "<h3>核心瓶颈分析</h3>",
        ]
    )
    if bottlenecks := background.get("bottleneck_cards"):
        chunks.append('<div class="bottleneck-grid">')
        for index, card in enumerate(bottlenecks, 1):
            chunks.append(
                '<article class="bottleneck-card"><header>'
                + pill(f"{index:02d}", ("indigo", "teal", "gold", "blue")[(index - 1) % 4])
                + f"<h4>{text(card.get('title'))}</h4></header>"
                + prose(card.get("summary"))
                + "</article>"
            )
        chunks.append("</div>")
    else:
        chunks.append(prose(background.get("bottleneck_analysis")))
    chunks.append("<h3>技术路线总览对比表</h3>" if v25_overview else "<h3>技术路线对比矩阵</h3>")
    chunks.append(
        table(
            _v2_taxonomy_headers(data),
            [
                [
                    route_link(row.get("route_id"), row.get("name")),
                    inline(
                        sanitize_prose(row.get("core_idea_summary")) or row.get("core_mechanism")
                        if taxonomy_details
                        else row.get("core_mechanism")
                    ),
                    inline(row.get("problem_addressed")),
                    inline(row.get("tradeoff")),
                    (prose(row.get("vllm_ascend_status")) if taxonomy_details else "")
                    + source_links(row.get("source_ids", [])),
                ]
                for row in background.get("taxonomy_overview", [])
            ],
            "taxonomy-table",
        )
    )
    chunks.extend(["</section>", chapter(3)])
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
        lead, lead_fields = _v2_route_lead(route)
        chunks.extend(
            [
                f'<section class="route" id="route-{_v2_slug(route_id)}"><header class="route-header">',
                f"<h3>3.{index} {text(route.get('title'))}</h3>",
                pill(_v2_route_count(papers, prs)),
                "</header>",
                '<div class="route-lead">'
                + prose(lead)
                + "".join(
                    f'<p class="lead-detail"><strong>{label}：</strong>{inline(value)}</p>'
                    for label, value in lead_fields
                )
                + "</div>"
                if lead or lead_fields
                else "",
            ]
        )
        chunks.extend(paper_card(card) for card in papers)
        chunks.extend(pr_card(card) for card in prs)
        chunks.append("</section>")
    if context["unrouted_papers"] or context["unrouted_prs"]:
        chunks.append('<section class="unrouted"><h3>其他未归类核心来源</h3>')
        chunks.extend(paper_card(card) for card in context["unrouted_papers"])
        chunks.extend(pr_card(card) for card in context["unrouted_prs"])
        chunks.append("</section>")
    chunks.extend(["</section>", chapter(4), '<div class="roadmap-grid">'])
    roadmap = data.get("engineering_roadmap") or {}
    for key, label, color in _V2_ROADMAP:
        chunks.append(f'<section class="roadmap-panel {color}"><h3>{label}</h3>')
        items = roadmap.get(key, [])
        if not items:
            chunks.append('<p class="muted">本次未列出条目。</p>')
        for item in items:
            chunks.extend(
                [
                    '<article class="roadmap-item">',
                    f"<h4>{text(item.get('title'))}</h4>",
                    route_link(item.get("route_id")),
                    source_links(item.get("source_ids", [])),
                    "<p><strong>依据与现状：</strong>" + inline(item.get("rationale")) + "</p>",
                    "<p><strong>行动建议 / 阻塞点：</strong>"
                    + inline(item.get("action_or_blocker"))
                    + "</p></article>",
                ]
            )
        chunks.append("</section>")
    chunks.extend(["</div></section>", chapter(5)])

    if context["is_v26"]:
        chunks.append(_html_v26_appendices(context))
        chunks.append(
            '</section><footer class="report-footer">研究调研报告 | '
            + text(data.get("version") or "Research Report V2.6")
            + "</footer></article></body></html>"
        )
        return "".join(chunks)

    def appendix(label, content):
        return f'<details class="appendix-block"><summary>{label}</summary>{content}</details>'

    appendices = data.get("appendices") or {}
    chunks.append(
        appendix(
            f"附录 A：泛读 / 背景候选文献索引（{len(appendices.get('unread_paper_index', []))} 篇）",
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
                        text(_compact_excerpt(sanitize_prose(item.get("one_line_note")), 180)),
                    ]
                    for item in appendices.get("unread_paper_index", [])
                ],
            ),
        )
    )
    rows = []
    for ref_id, ref in evidence.items():
        source = context["sources"].get(ref.get("source_id"), {})
        source_url = ref.get("source_url") or _v2_url(source)
        label = _v2_source_label(source, ref.get("source_id") or "原始来源")
        rows.append(
            [
                text(ref_id),
                link({"url": source_url}, label) + "<br>" + text(ref.get("section")),
                '<div class="evidence-quote">'
                + text(sanitize_evidence_quote(ref.get("quote_excerpt")))
                + "</div>"
                + " ".join(pill(metric) for metric in ref.get("metrics", [])),
            ]
        )
    chunks.append(
        appendix(
            f"附录 B：证据引文溯源目录（{len(evidence)} 条）",
            table(
                ["引文编号", "来源 / 章节", "摘录与指标"],
                rows,
                row_ids=["ev-" + _v2_slug(key) for key in evidence],
            ),
        )
    )
    if context["archive"]:
        chunks.append(
            appendix(
                f"附录 C：归档 / 低优先级或待补充 PR 索引（{len(context['archive'])} 条）",
                table(
                    ["PR", "标题", "状态 / 原因"],
                    [
                        [
                            link(card),
                            text(card.get("title")),
                            text(_v2_pr_state(card)) + "<br>" + text(card.get("archive_reason")),
                        ]
                        for card in context["archive"]
                    ],
                ),
            )
        )
    coverage = appendices.get("retrieval_coverage_summary") or {}
    gate = data.get("delivery_gate") or {}
    details = table(
        ["检索通道", "数量"],
        [[text(label), text(coverage.get(key, 0))] for key, label in _V2_COVERAGE],
    )
    notes = dict.fromkeys(sanitize_prose(note) for note in coverage.get("notes", []))
    details += prose("\n".join(notes))
    details += "<h4>交付门禁</h4>" + pill(*_v2_gate(gate))
    details += table(
        ["指标", "值"],
        [[text(label), text(value)] for label, value in _v2_gate_metrics(gate, context)],
    )
    details += table(
        ["检查项", "状态", "说明"],
        [
            [
                text(_v2_check_label(check.get("name"))),
                pill(
                    "通过" if check.get("passed") is True else "未通过",
                    "green" if check.get("passed") is True else "orange",
                ),
                text(_v2_gate_check_detail(check, context)),
            ]
            for check in gate.get("checks", [])
        ],
    )
    if gate.get("failures"):
        details += (
            '<p class="muted">未通过项：'
            + text("、".join(_v2_check_label(name) for name in dict.fromkeys(gate["failures"])))
            + "</p>"
        )
    chunks.append(appendix("附录 D：检索覆盖与交付门禁核查详情", details))
    chunks.append(
        '</section><footer class="report-footer">研究调研报告 | '
        + text(data.get("version") or "Research Report V2.5")
        + "</footer></article></body></html>"
    )
    return "".join(chunks)
