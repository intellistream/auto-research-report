"""Production handoff: reuse inference-v1 selection; never issue review verdicts."""

from sage_vllm_daily.contracts.daily_report import DailyReportInput
from sage_vllm_daily.reporting import ReportProfile, compose_report
from sage_vllm_daily.schemas import EvidenceCard

SECTION_CHAPTER = {
    "startup_model_prep": "startup",
    "request_scheduling": "scheduling",
    "prefill": "prefill",
    "pd_cache_handoff": "pd_transfer",
    "decode": "decode",
    "speculative_decoding": "speculative",
    "output_reclamation": "output",
    "papers": "papers",
}


def measurement_prose(measurements):
    """Project every business field without IDs, arithmetic, or Decimal conversion."""
    labels = {
        "metric": "指标",
        "unit": "单位",
        "level": "测量范围",
        "direction": "改善方向",
        "baseline": "基线值",
        "optimized": "候选值",
        "ratio_min": "报告比值下限",
        "ratio_max": "报告比值上限",
        "comparison": "比较方式",
        "attribution": "归因",
        "statistic": "统计方法",
    }
    condition_labels = {
        "hardware": "硬件",
        "model": "模型",
        "precision": "精度",
        "parallelism": "并行配置",
        "workload": "工作负载",
        "baseline_revision": "基线版本",
        "candidate_revision": "候选版本",
        "repetitions": "重复次数",
    }

    def display(value):
        return "未提供" if value is None else str(value)

    paragraphs = []
    for measurement in measurements:
        fields = [f"{label}：{display(getattr(measurement, key))}" for key, label in labels.items()]
        fields.extend(
            f"{label}：{display(getattr(measurement.conditions, key))}"
            for key, label in condition_labels.items()
        )
        fields.append("测量限制：" + ("；".join(measurement.limitations) or "未记录"))
        paragraphs.append("；".join(fields))
    return "\n\n".join(paragraphs) or "未提供测量"


class WritingHandoffError(ValueError):
    """Safe failure code; never include evidence or model responses."""


def enforce_writing_handoff(selected, cards, writing_audit):
    from sage_vllm_daily.operators.report.write_content import (
        WritingReceipt,
        valid_writing_receipt,
        writing_input_digest,
    )

    by_id = {c.card_id: c for c in cards}
    if len(by_id) != len(cards):
        raise WritingHandoffError("duplicate_card_identity")
    receipts = {}
    for raw in writing_audit or []:
        try:
            receipt = WritingReceipt.model_validate(raw)
        except (ValueError, TypeError):
            raise WritingHandoffError("invalid_writing_receipt") from None
        if receipt.card_id in receipts:
            raise WritingHandoffError("duplicate_writing_receipt")
        card = by_id.get(receipt.card_id)
        if card is None:
            raise WritingHandoffError("unknown_writing_receipt")
        if receipt.input_digest != writing_input_digest(card):
            raise WritingHandoffError("stale_writing_receipt")
        if receipt.status in {"written", "reused"} and not valid_writing_receipt(card, raw):
            raise WritingHandoffError("invalid_writing_receipt")
        if receipt.status == "failed" and not receipt.error_code:
            raise WritingHandoffError("invalid_failed_receipt")
        receipts[receipt.card_id] = receipt
    for section in selected.sections:
        kept = []
        for entry in section.entries:
            receipt = receipts.get(entry.card_id)
            if receipt is None or receipt.status == "skipped":
                raise WritingHandoffError("missing_writing_receipt")
            if receipt.status == "failed":
                entry.body = None
                entry.facts = {}
                entry.quotes = []
                entry.unresolved.append("正文生成失败：" + receipt.error_code)
                if not any(e.card_id == entry.card_id for e in selected.pending_entries):
                    selected.pending_entries.append(entry)
            else:
                entry.body = by_id[entry.card_id].report_content.text
                kept.append(entry)
        section.entries = kept
    if any(r.status == "failed" for r in receipts.values()):
        selected.notice = "部分正文生成失败，相关条目列入待核实；报告仍需人工审核。"
    return selected


def production_input(
    cards,
    day,
    *,
    synthetic=False,
    collection_complete=None,
    collection_notes=None,
    writing_audit=None,
    allow_legacy_analysis=False,
    initial_failure_count=0,
):
    """Return full selected cards plus a separately named display projection and audit."""
    # A caller flag may add a synthetic warning, but cannot erase known provenance.
    # Inspect the full input, including pending cards that selection may exclude.
    synthetic = synthetic or any(
        isinstance(card, EvidenceCard) and card.event.provenance == "synthetic" for card in cards
    )
    selected = compose_report(
        day,
        cards,
        synthetic=synthetic,
        collection_complete=collection_complete,
        collection_notes=collection_notes,
        profile=ReportProfile.inference(),
    )
    if not allow_legacy_analysis or writing_audit:
        enforce_writing_handoff(selected, cards, writing_audit)
    by_id = {c.card_id: c for c in cards}
    audits = {r["card_id"]: r for r in (writing_audit or [])}
    delivered = []
    for section in selected.sections:
        for entry in section.entries:
            chapter = SECTION_CHAPTER[section.key]
            original = by_id[entry.card_id].model_dump(mode="json")
            original["card_id"] = entry.card_id
            body = entry.body
            source = "assembled_report_content" if body is not None else "analysis_projection"
            if body is None:
                facts = dict(entry.facts)
                if "测量及条件" in facts:
                    facts["测量及条件"] = measurement_prose(by_id[entry.card_id].measurements)
                body = "\n\n".join(
                    f"{k}：{facts[k]}"
                    for k in ("问题", "机制", "性能证据", "测量及条件", "限制", "未知项")
                    if k in facts
                )
            identity = original.get("event", original.get("origin", {}))
            repository = identity.get("repository")
            label = (
                ("Ascend" if repository == "vllm-project/vllm-ascend" else "vLLM")
                + f" #{identity['pr_number']}"
                if repository in {"vllm-project/vllm", "vllm-project/vllm-ascend"}
                else "论文原文"
            )
            original["display_content"] = {
                "chapter": chapter,
                "title_zh": entry.title,
                "body": body,
                "body_source": source,
                "source_links": [{"label": label, "url": entry.source_url}],
                # The output chapter combines two positions; its assignment proves neither.
                # Papers do not occupy a request execution position.
                "diagram_nodes": [] if chapter in {"output", "papers"} else [chapter],
            }
            if not allow_legacy_analysis or writing_audit:
                from sage_vllm_daily.daily_report.prose import three_field_prose
                from sage_vllm_daily.editorial.mechanisms import MechanismUnit

                fields, mapping = three_field_prose(
                    by_id[entry.card_id].report_content,
                    [
                        MechanismUnit.model_validate(f)
                        for f in audits[entry.card_id].get("mechanisms", [])
                    ],
                )
                original["display_content"].update(body=None, **fields)
                original["display_provenance"] = {
                    "policy": "three-fields/1.0",
                    "unit_ids": mapping,
                    "intro_field": "problem",
                }
            delivered.append(original)
    pending_ids = {entry.card_id for entry in selected.pending_entries}
    writing_failures = sum(
        r["status"] == "failed" and r["card_id"] in pending_ids for r in (writing_audit or [])
    )
    notice = (
        f"本次正文 {len(delivered)} 项，待核实 {len(selected.pending_entries)} 项"
        f"（其中正文生成失败 {writing_failures} 项）；初始分析失败 {initial_failure_count} 项。"
        "仅覆盖本次输入材料，不代表全量更新；仍需人工审核。"
    )
    if collection_complete is False:
        notice += "采集不完整。"
    elif collection_complete is None:
        notice += "采集完整性未确认。"
    if synthetic:
        notice = "【合成测试材料，不是真实性能结果】" + notice
    if allow_legacy_analysis:
        notice = "【旧分析兼容模式，正文未经过生产写作校验】" + notice
    return DailyReportInput(
        schema_version="daily-report-input/0.1",
        day=day,
        synthetic=synthetic,
        coverage_notice=notice,
        cards=delivered,
    ), selected
