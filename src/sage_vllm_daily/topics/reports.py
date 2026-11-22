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
    paper_items = [
        (paper, f"首次提交于 {_beijing_day(paper['publishedAt'])} · arXiv 摘要")
        for paper in report["papers"]
    ]
    yield "papers", "论文进展", paper_items, "本次检索范围内没有可展示的论文。"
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


def html_report(report):
    """Escaped, standalone paper HTML with linked citations and print pagination."""

    version = report["version"][:12]

    def p(text):
        return f"<p>{escape(str(text))}</p>"

    def source_link(url, title):
        _http_url(url)
        attributes = ' target="_blank" rel="noopener noreferrer"'
        return f'<a href="{escape(url, quote=True)}"{attributes}>{escape(title)}</a>'

    def cites(ids):
        return (
            '<p class="citations">证据：'
            + " ".join(f'<a href="#ref-{escape(x, quote=True)}">[{escape(x)}]</a>' for x in ids)
            + "</p>"
        )

    reference_ids = {reference["id"] for reference in report["references"]}
    known_source_ids = {
        source["id"] for source in [*report["papers"], *report["pullRequests"]] if "id" in source
    }

    def process_cites(ids):
        links = []
        for source_id in ids:
            label = escape(source_id)
            if source_id in reference_ids:
                anchor = f"ref-{source_id}"
            elif source_id in known_source_ids:
                anchor = f"source-{source_id}"
            else:
                links.append(f"[{label}]（未关联来源）")
                continue
            links.append(f'<a href="#{escape(anchor, quote=True)}">[{label}]</a>')
        return '<p class="citations">涉及来源 ' + " ".join(links) + "</p>"

    chunks = [
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>',
        escape(report["title"]),
        "</title><style>body{font-family:serif;color:#203b33;max-width:850px;margin:3rem auto;padding:0 1.5rem;line-height:1.8}h1{font-size:2rem}h2{margin-top:2rem;border-bottom:1px solid #ccd7cf}h3{margin-top:1.5rem}a{color:#23684f;overflow-wrap:anywhere}table{width:100%;border-collapse:collapse;font-size:.9rem}td,th{border:1px solid #ccd7cf;padding:.6rem;vertical-align:top}small,.citations{color:#61746c}li{margin:.5rem 0}.notice{background:#f0f5f1;padding:1rem}@page{size:A4;margin:22mm}@media print{body{max-width:none;margin:0;padding:0}h2,h3{break-after:avoid}tr{break-inside:avoid}a{color:inherit}}</style></head><body><article>",
        f"<h1>{escape(report['title'])}</h1>",
        p(f"版本 {report['revision']} · 资料截止 {report['asOf']} · {version}"),
        '<p class="notice">' + escape(report["publication"]["notice"]) + "</p>",
    ]
    chunks.append(
        '<nav aria-label="调研报告目录"><a href="#papers">论文进展</a> · '
        '<a href="#pull-requests">近期 PR 历史</a> · <a href="#gaps">Research Gap</a></nav>'
    )
    chunks += [
        "<h2>摘要</h2>",
        p(report["abstract"]),
        "<h2>研究问题</h2><ol>",
    ]
    chunks += [f"<li>{escape(q)}</li>" for q in report["researchQuestions"]]
    chunks += ["</ol><h2>检索与综合方法</h2>"]
    method = report["methodology"]
    for key, label in (
        ("type", "综述类型"),
        ("searchDate", "检索日期"),
        ("scope", "范围"),
        ("searchStrategy", "检索策略"),
        ("synthesis", "综合方法"),
    ):
        chunks.append(p(f"{label}：{method[key]}"))
    for key, label in (("inclusionCriteria", "纳入标准"), ("exclusionCriteria", "排除标准")):
        chunks += [
            f"<h3>{label}</h3><ul>",
            *[f"<li>{escape(text)}</li>" for text in method[key]],
            "</ul>",
        ]
    chunks += [
        "<h2>检索覆盖</h2><ul>",
        *[f"<li>{escape(line)}</li>" for line in query_coverage_lines(report)],
        "</ul>",
    ]
    for heading, rows in query_process_sections(report):
        chunks.append(f"<h2>{escape(heading)}</h2>")
        for text, source_ids in rows:
            chunks.append(p(text))
            if source_ids:
                chunks.append(process_cites(source_ids))

    for section in report["sections"]:
        chunks += [
            f'<h2 id="section-{escape(section["id"], quote=True)}">{escape(section["title"])}</h2>',
            *[p(text) for text in section["paragraphs"]],
            cites(section["sourceIds"]),
        ]
    if report["taxonomy"]:
        chunks += [
            "<h2>技术方法比较</h2><table><thead><tr><th>核心问题</th><th>方法</th><th>取舍与边界</th><th>证据</th></tr></thead><tbody>"
        ]
        for row in report["taxonomy"]:
            chunks += [
                "<tr>",
                *[f"<td>{escape(row[key])}</td>" for key in ("problem", "approach", "tradeoff")],
                f"<td>{cites(row['sourceIds'])}</td></tr>",
            ]
        chunks += ["</tbody></table>"]
    chunks.append('<h2 id="gaps">Research Gap 与未来方向</h2>')
    if not report["gaps"]:
        chunks.append(p(query_gap_notice(report)))
    for gap in report["gaps"]:
        chunks += [
            f"<h3>{escape(gap['title'])} ({escape(gap['status'])})</h3>",
            p(f"观察：{gap['observation']}"),
            p(f"研究问题：{gap['question']}"),
            p(f"验证路径：{gap['validation']}"),
            cites(gap["sourceIds"]),
        ]
    for key, label, entries, empty in query_evidence_groups(report):
        chunks.append(f'<h2 id="{key}">{label}</h2>')
        if not entries:
            chunks.append(p(empty))
        for entry, details in entries:
            anchor = f' id="source-{escape(entry["id"], quote=True)}"' if entry.get("id") else ""
            chunks += [
                f"<h3{anchor}>{source_link(entry['url'], entry['title'])}</h3>",
                f"<p><small>{escape(details)}</small></p>",
            ]
            if entry["summary"]:
                chunks.append(p(entry["summary"]))
    chunks += ["<h2>局限与有效性威胁</h2><ul>"]
    chunks += [f"<li>{escape(text)}</li>" for text in report["limitations"]]
    chunks += ["</ul>"]
    if report["references"]:
        chunks += ["<h2>参考文献</h2><ol>"]
        for ref in report["references"]:
            chunks += [
                f'<li id="ref-{escape(ref["id"], quote=True)}">[{escape(ref["id"])}] {source_link(ref["url"], ref["title"])}. {escape(str(ref.get("year", "")))} [{escape(ref["kind"])} / {escape(ref["evidenceLevel"])}]',
                p(ref.get("note", "")),
                "</li>",
            ]
        chunks += ["</ol>"]
    chunks += ["</article></body></html>"]
    return "".join(chunks)
