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
    for index, card in enumerate(relevant, 1):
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
    lines += [f"输入窗口内事件：{len(cards)}；筛选保留：{len(relevant)}。", ""]
    return "\n".join(lines)
