"""Explicit unreviewed preview of actual model fields; never grants approval."""

from sage_vllm_daily.contracts.daily_report import DailyReportInput
from sage_vllm_daily.daily_report.production import SECTION_CHAPTER
from sage_vllm_daily.retrieval.contracts import Window
from sage_vllm_daily.schemas import card_paper


def preview_input(cards, day, *, selected_events, initial_failures):
    if initial_failures < 0 or len(cards) + initial_failures != selected_events:
        raise ValueError("Preview coverage must account for every selected event")
    window = Window.for_day(day)
    delivered, unclassified, irrelevant = [], [], []
    for card in cards:
        if not window.contains(card.event.occurred_at):
            raise ValueError("Preview Card belongs to a different report day")
        if not card.analysis.relevant:
            irrelevant.append(card.card_id)
            continue
        section = card.report_section
        if section is None or section.section_id not in SECTION_CHAPTER:
            unclassified.append(card.card_id)
            continue
        original = card.model_dump(mode="json")
        original["card_id"] = card.card_id
        original["display_needs_review"] = True
        analysis = card.analysis
        effects = [analysis.performance_summary] if analysis.performance_summary else []
        if not analysis.performance_summary or analysis.evidence_level not in {
            "end_to_end",
            "microbenchmark",
        }:
            effects.append("未报告量化结果。")
        effects.extend(analysis.limitations)
        paper = card_paper(card)
        if paper is not None:
            label = "论文原文"
        else:
            label = (
                "Ascend" if card.event.repository.endswith("/vllm-ascend") else "vLLM"
            ) + f" #{card.event.pr_number}"
        original["display_content"] = {
            "chapter": SECTION_CHAPTER[section.section_id],
            "title_zh": card.event.title,
            "body_source": "analysis_projection",
            "problem": analysis.problem.strip() or "当前材料未说明原有问题。",
            "optimization": analysis.mechanism.strip() or "当前材料未说明优化方法。",
            "effects_and_limits": "\n".join(dict.fromkeys(t.strip() for t in effects if t.strip())),
            "source_links": [{"label": label, "url": str(card.event.url)}],
            # Placement follows the delivered chapter, without granting approval.
            "diagram_nodes": [SECTION_CHAPTER[section.section_id]],
        }
        delivered.append(original)
    notice = (
        f"【未审核预览】报告日内可核实事件涉及 {selected_events} 个分析对象。"
        f"本稿展示系统已分析、初步判为相关且有栏目建议的 {len(delivered)} 项；"
        f"另有 {len(unclassified)} 项待分类、{len(irrelevant)} 项初步判为无关、"
        f"{initial_failures} 项分析失败。"
        "正文来自本次真实模型输出，尚未完成完整 Agent 审查；相关性和栏目不是确认收录结论。"
    )
    synthetic = any(c.event.provenance == "synthetic" for c in cards)
    if synthetic:
        notice += "【合成测试材料，不是真实性能结果】"
    from sage_vllm_daily.daily_report.titles import prepare_batch

    return prepare_batch(
        DailyReportInput(
            schema_version="daily-report-input/0.2",
            day=day,
            synthetic=synthetic,
            coverage_notice=notice,
            cards=delivered,
        )
    ), {
        "unclassified": unclassified,
        "initially_irrelevant": irrelevant,
        "initial_failures": initial_failures,
        "displayed": len(delivered),
    }
