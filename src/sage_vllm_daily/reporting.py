"""Render a reviewable draft with original links, quotes and observed status."""

import html
from datetime import date

from sage_vllm_daily.schemas import EvidenceCard


def plain(value: str) -> str:
    value = html.escape(value).replace("\n", " ").replace("\r", " ")
    for char in ("\\", "*", "_", "[", "]", "`", "#"):
        value = value.replace(char, "\\" + char)
    return value


def render_report(day: date, cards: list[EvidenceCard], *, synthetic: bool) -> str:
    prefix = "【合成样例】" if synthetic else ""
    lines = [
        f"# {prefix}vLLM / vLLM-Ascend 性能情报日报 · {day.isoformat()}",
        "",
        "> 待人工审核。作者报告、模型分析均不代表本项目已复现实验。",
        "",
        "统计时间：北京时间当日 00:00（含）至次日 00:00（不含）。",
        "来源：输入快照；本次运行未自动核验 GitHub 上的采集完整性。",
        "PR 状态按快照抓取时记录，可能晚于统计截止时间。",
        "",
    ]
    if synthetic:
        lines += ["**所有条目都是合成测试材料，不是真实 PR 或真实性能结果。**", ""]
    relevant = [card for card in cards if card.analysis.relevant]
    if not relevant:
        lines += ["当前输入快照中未筛选到性能相关条目。", ""]
    passed = [card for card in relevant if card.review_status == "auto_passed"]
    for index, card in enumerate(passed, 1):
        event, analysis = card.event, card.analysis
        lines += [
            f"## {index}. {plain(event.title)}",
            "",
            f"- 仓库：`{event.repository}`；PR：#{event.pr_number}",
            f"- 事件：{event.event_type}；发生时间：{event.occurred_at.isoformat()}",
            f"- 抓取时状态：**{event.status}**；抓取时间：{event.observed_at.isoformat()}",
            f"- 问题：{plain(analysis.problem)}",
            f"- 机制：{plain(analysis.mechanism)}",
            f"- 证据等级：`{analysis.evidence_level}`",
            f"- 性能证据：{plain(analysis.performance_summary or '未提供可引用的性能数据')}",
            f"- 限制：{plain('；'.join(analysis.limitations) or '未记录；请人工检查')}",
            f"- 来源：[原始条目]({event.url})",
            f"- 分析方式：`{card.analysis_source}`；审核状态：`{card.review_status}`",
            "",
            "原文证据：",
            "",
        ]
        for quote in analysis.evidence_quotes:
            lines += [f"> {plain(quote)}", ""]
    pending = [card for card in relevant if card.review_status != "auto_passed"]
    if pending:
        lines += ["## 待核实", ""]
        for card in pending:
            lines += [
                f"### {plain(card.event.title)}",
                "",
                f"- 来源：[原始条目]({card.event.url})",
                f"- 审核状态：`{card.review_status}`；审查轮数：{len(card.review_history)}",
            ]
            if card.review_history:
                verdict = card.review_history[-1]
                lines.append(f"- 升级原因：{plain(verdict.escalate_reason or '未获放行')}")
                for issue in verdict.issues:
                    # T1 embeds the rule diagnosis in claim and has no reason field.
                    reason = (
                        issue.search_hint
                        or {
                            "unsupported": "缺少支持证据或完整的结论审查",
                            "overclaim": "结论超出证据的适用范围",
                            "number_mismatch": "数字、单位或方向与证据不符",
                            "condition_missing": "实验条件不完整",
                            "evidence_gap": "缺少可定位的证据",
                            "format": "必填字段或格式不符合要求",
                        }[issue.issue_type]
                    )
                    lines.append(
                        f"- `{issue.issue_type}` ({issue.severity})；claim：{plain(issue.claim)}；原因：{plain(reason)}"
                    )
            else:
                lines.append("- 原因：未执行自动审查，不能作为已放行结论。")
            lines.append("")
    lines += [f"输入窗口内事件：{len(cards)}；筛选保留：{len(relevant)}。", ""]
    return "\n".join(lines)
