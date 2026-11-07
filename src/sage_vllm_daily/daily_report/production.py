"""Production handoff: reuse inference-v1 selection; never issue review verdicts."""

import re
from functools import partial

from sage_vllm_daily.collectors.snapshot import REPORT_TZ
from sage_vllm_daily.contracts.daily_report import (
    DailyReportInput,
    DisplayCard,
    PRCandidate,
    PROutcome,
)
from sage_vllm_daily.daily_report.adapter import REPOSITORIES
from sage_vllm_daily.reporting import ReportProfile, compose_report, is_relevant
from sage_vllm_daily.schemas import EvidenceCard, PullRequestSubject, card_pull_request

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

_TITLE_CHAPTERS = (
    ("speculative", r"推测解码|\bspeculat|\bdraft model\b"),
    ("startup", r"启动|预热|权重加载|\b(?:warmup|startup|model loader|import error|lazy import)\b"),
    ("pd_transfer", r"缓存交接|\bp/d\b|\bdisaggregat|\bkv (?:transfer|connector)\b"),
    ("prefill", r"\bprefill\b|预填充"),
    ("output", r"流式输出|\b(?:streaming|detokeniz\w*|completion response)\b"),
    ("decode", r"\bdecode\b|解码"),
)


def pending_display_card(*, card=None, candidate=None, failure=None):
    """Display available facts without turning a draft into a review receipt."""
    assignment = (
        card.report_section if card is not None else getattr(failure, "report_section", None)
    )
    pr = candidate.identity if candidate is not None else card_pull_request(card)
    if pr:
        repository, number = pr
        source_type = REPOSITORIES[repository]
        title = (
            candidate.title
            if candidate
            else (card.event.title if isinstance(card, EvidenceCard) else card.title)
        )
        work_id = f"github:{repository}#{number}"
        source = {
            "label": f"{'Ascend' if source_type == 'ascend' else 'vLLM'} #{number}",
            "url": f"https://github.com/{repository}/pull/{number}",
        }
        chapter = SECTION_CHAPTER.get(getattr(assignment, "section_id", None))
        if chapter in {None, "papers"}:
            chapter = next(
                (key for key, pattern in _TITLE_CHAPTERS if re.search(pattern, title, re.I)),
                "scheduling",
            )
    else:
        source_type, chapter = "paper", "papers"
        title = card.title
        work_id = "paper:" + card.origin.identifier
        source = {"label": "论文原文", "url": str(card.origin.url)}
    card_id = card.card_id if card is not None else candidate.event_id or work_id
    problem, method, effect, limits = "", "", "", []
    if isinstance(card, EvidenceCard):
        problem, method = card.analysis.problem, card.analysis.mechanism
        effect, limits = card.analysis.performance_summary, card.analysis.limitations
    elif card is not None:
        problem = card.problem.text
        method = "；".join(claim.text for claim in card.mechanism)
        effect = "；".join(claim.text for claim in card.effects) or card.no_measurement_reason
        limits = card.limitations
    disputed = (
        {issue.field for issue in card.review_history[-1].issues if issue.severity != "minor"}
        if card is not None and card.review_history
        else set()
    )
    if "problem" in disputed:
        problem = ""
    if "mechanism" in disputed:
        method = ""
    if disputed & {"performance", "conditions"}:
        effect = None
    if disputed & {"conditions", "limitations"}:
        limits = []
    return DisplayCard(
        card_id=card_id,
        work_id=work_id,
        source_type=source_type,
        needs_review=True,
        content={
            "chapter": chapter,
            "title_zh": title,
            "body_source": "analysis_projection",
            "problem": problem.strip() or "现有材料尚不足以概括原有问题。",
            "optimization": method.strip() or f"原始条目描述的改动为「{title}」。",
            "effects_and_limits": "\n\n".join(
                item.strip() for item in [effect, *limits] if item and item.strip()
            )
            or "现有材料尚不足以确认效果和适用边界。",
            "source_links": [source],
            "diagram_nodes": [],
        },
    )


#: The only two states the report never shows, because both say the merge belongs to
#: another day. Everything else — including a failure or a budget stop — stays visible so
#: that nothing disappears from the run without a line in the outcome table.
OUT_OF_RANGE = ("confirmed_out", "index_out_unverified")


def audit_inventory(collection, root):
    """Every candidate the search pages mentioned, with its evidence and its fate.

    This is the audit view: it is never rendered as the report's candidate list, and it
    exists so that `report_inventory` can be narrower without being a silent filter.
    """
    from sage_vllm_daily.retrieval.candidate_ledger import from_archive

    return from_archive(collection, root)


def merged_pr_inventory(collection, root, snapshot, screening=()):
    """The report's candidate list: one row per candidate that is not dated out of range.

    Sourced from the candidate ledger rather than by re-walking the search pages, so the
    report and the audit view cannot disagree about who was a candidate. A merge the detail
    placed outside the window, or one the index placed outside and nobody fetched, is
    excluded here and kept in the ledger with its evidence; it must not resurface as a
    pending report item, which is exactly what the old `continue` on a missing discovery
    allowed.
    """
    ledger = audit_inventory(collection, root)
    events = {(event.repository, event.pr_number): event for event in snapshot.events}
    decisions = {row["record_id"]: row for row in screening}
    rows = {entry.record_id: entry for entry in ledger.entries}

    for event in snapshot.events:
        if event.event_type != "merged":
            continue
        entry = rows.get(f"github:pull:{event.repository}:{event.pr_number}")
        if entry is None or entry.date_state != "confirmed_in":
            raise ValueError("Merged event has no confirmed ledger row")

    inventory = {}
    for entry in ledger.entries:
        if entry.disposition in OUT_OF_RANGE:
            continue
        key = (entry.repository, entry.number)
        event = events.get(key)
        decision = decisions.get(entry.record_id, {})
        # The index announced a different merge instant than the detail proved. Only a
        # detail timestamp decides eligibility, but the disagreement is worth a note.
        conflict = (
            entry.index_merged_at is not None
            and entry.detail_merged_at is not None
            and entry.index_merged_at != entry.detail_merged_at
        )
        excluded = entry.disposition == "screened_out"
        reason = decision.get("reason") if excluded else None
        inventory[key] = PRCandidate(
            repository=entry.repository,
            pr_number=entry.number,
            title=entry.title or f"PR #{entry.number}",
            event_id=entry.record_id if event else None,
            screening=None if entry.screening == "not_screened" else entry.screening,
            exclusion_reason=reason,
            source_issue=(
                f"PR 详情采集失败（{entry.failure}）"
                if entry.disposition == "failed"
                else "采集预算中断，未完成详情或扇出"
                if entry.disposition == "budget_stopped"
                else "缺少原筛选回执，需核查排除依据"
                if excluded and not reason
                else "合入事件未在详情中核实"
                if event is None and not excluded
                else "搜索索引与PR详情合入时间不一致；以详情为准"
                if conflict
                else None
            ),
        )
    return list(inventory.values())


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


def _pr_outcomes(pr_candidates, cards, selected, delivered, analysis_failures):
    candidates = [PRCandidate.model_validate(row) for row in pr_candidates]
    keys = {candidate.identity for candidate in candidates}
    events = {candidate.event_id for candidate in candidates if candidate.event_id}
    if len(keys) != len(candidates) or len(events) != sum(bool(c.event_id) for c in candidates):
        raise ValueError("Duplicate PR or event in merged inventory")
    by_event = {card.card_id: card for card in cards if card_pull_request(card)}
    failed = {failure.event_id: failure for failure in analysis_failures}
    if (
        (by_event.keys() | failed.keys()) - events
        or by_event.keys() & failed.keys()
        or len(failed) != len(analysis_failures)
    ):
        raise ValueError("Cards and failures do not match the merged inventory")
    pending = {entry.card_id: entry for entry in selected.pending_entries}
    included = {card["card_id"] for card in delivered}
    rows = []
    for candidate in sorted(candidates, key=lambda c: c.identity):
        event = candidate.event_id
        card = by_event.get(event)
        if card and card_pull_request(card) != candidate.identity:
            raise ValueError("Card PR identity differs from merged inventory")
        if candidate.exclusion_reason:
            if event in included or card or event in failed:
                raise ValueError("Screening exclusion conflicts with analyzed PR")
            status, reason = "excluded", candidate.exclusion_reason
        elif event in included:
            status, reason = "included", "正文和栏目已通过本次检查"
        elif event in failed:
            status, reason = "pending", f"初步分析失败（{failed[event].error_type}）"
        elif event in pending:
            status, reason = "pending", " ".join(pending[event].unresolved) or "卡片审查未完成"
        elif card and card.review_status == "auto_passed" and not is_relevant(card):
            if candidate.screening in {"relevant", "uncertain"}:
                status, reason = "pending", "筛选与卡片相关性结论需要人工核对"
            else:
                status = "excluded"
                reason = getattr(card.analysis, "relevance_reason", "").strip()
                reason = reason or "通过卡片审查的无关判定"
        else:
            status, reason = (
                "pending",
                candidate.source_issue or "缺少已审核卡片，需核查取材或执行记录",
            )
        rows.append(PROutcome(candidate=candidate, status=status, reason=reason))
    return rows


def production_input(
    cards,
    day,
    *,
    synthetic=False,
    collection_complete=None,
    collection_notes=None,
    writing_audit=None,
    allow_legacy_analysis=False,
    pr_candidates=None,
    analysis_failures=(),
    failed_events=(),
    select_effects=None,
    polish_entry=None,
    reader_view=False,
    plain_chinese=False,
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
                "diagram_nodes": []
                if pr_candidates is not None or chapter in {"output", "papers"}
                else [chapter],
            }
            if not allow_legacy_analysis or writing_audit:
                from sage_vllm_daily.daily_report.prose import (
                    entry_prose_material,
                    plain_chinese_fallback,
                    three_field_prose,
                    validate_entry_prose,
                )
                from sage_vllm_daily.editorial.mechanisms import MechanismUnit

                card = by_id[entry.card_id]
                units = card.report_content.packet.units
                fields, mapping = three_field_prose(
                    card.report_content,
                    [
                        MechanismUnit.model_validate(f)
                        for f in audits[entry.card_id].get("mechanisms", [])
                    ],
                    select_effects=partial(select_effects, entry.card_id)
                    if select_effects
                    else None,
                )
                shown = {unit_id for unit_ids in mapping.values() for unit_id in unit_ids}
                omitted = [unit.unit_id for unit in units if unit.unit_id not in shown]
                policy = "three-fields/1.1" if omitted else "three-fields/1.0"
                if polish_entry:
                    material = entry_prose_material(
                        entry.title,
                        fields,
                        card.report_content.packet,
                        set(mapping["effects_and_limits"]),
                        reader_view=reader_view,
                    )
                    if plain_chinese:
                        material["plain_chinese"] = True
                    draft = polish_entry(entry.card_id, material)
                    if reader_view and material["measurement_ranges"]:
                        fields = dict(material["fields"])
                        policy = "three-fields/1.3"
                    if draft is not None:
                        fields = {
                            **fields,
                            **validate_entry_prose(draft, material, partial=reader_view),
                        }
                        policy = "three-fields/1.3" if reader_view else "three-fields/1.2"
                        if isinstance(card, EvidenceCard):
                            activity = (
                                card.event.activity_events
                                if isinstance(card.event, PullRequestSubject)
                                else [card.event]
                            )
                            merged_today = any(
                                event.event_type == "merged"
                                and event.occurred_at.astimezone(REPORT_TZ).date() == day
                                for event in activity
                            )
                            if merged_today and "已合入" not in fields["effects_and_limits"]:
                                fields["effects_and_limits"] = (
                                    f"{day.month} 月 {day.day} 日已合入。"
                                    + fields["effects_and_limits"]
                                )
                plain_fallback = plain_chinese_fallback(fields) if plain_chinese else {}
                fields.update(plain_fallback)
                original["display_content"].update(body=None, **fields)
                original["display_provenance"] = {
                    "policy": policy,
                    "unit_ids": mapping,
                    "intro_field": "problem",
                    **({"omitted_effect_unit_ids": omitted} if omitted else {}),
                    **(
                        {"plain_chinese_fallback_fields": list(plain_fallback)}
                        if plain_fallback
                        else {}
                    ),
                }
                if policy == "three-fields/1.3" and material["measurement_ranges"]:
                    original["display_provenance"]["measurement_ranges"] = material[
                        "measurement_ranges"
                    ]
            delivered.append(original)
    notice = ""
    if collection_complete is False:
        notice = "合入清单完整，部分详情采集失败。" if pr_candidates is not None else "采集不完整。"
    elif collection_complete is None:
        notice = "本次输入的采集完整性未确认。"
    if synthetic:
        notice = "【合成测试材料，不是真实性能结果】" + notice
    if allow_legacy_analysis:
        notice = "【旧分析兼容模式，正文未经过生产写作校验】" + notice
    outcomes = None
    drafts = []
    if pr_candidates is not None:
        if allow_legacy_analysis:
            raise ValueError("Merged inventory requires the strict writing handoff")
        outcomes = _pr_outcomes(pr_candidates, cards, selected, delivered, analysis_failures)
        failed = {failure.event_id: failure for failure in analysis_failures}
        drafts = [
            pending_display_card(
                card=by_id.get(row.candidate.event_id),
                candidate=row.candidate,
                failure=failed.get(row.candidate.event_id),
            )
            for row in outcomes
            if row.status == "pending"
        ]
    elif not allow_legacy_analysis:
        # The structured report keeps each rejected event for diagnosis. A readable
        # daily report prints each PR once, preferring the selected event of its chain.
        by_work = {}
        for entry in selected.pending_entries:
            draft = pending_display_card(card=by_id[entry.card_id])
            if draft.work_id not in by_work or entry.card_id in selected.event_chains:
                by_work[draft.work_id] = draft
        failed = {failure.event_id: failure for failure in analysis_failures}
        for event in failed_events:
            draft = pending_display_card(
                candidate=PRCandidate(
                    repository=event.repository,
                    pr_number=event.pr_number,
                    title=event.title,
                    event_id=event.event_id,
                ),
                failure=failed[event.event_id],
            )
            by_work.setdefault(draft.work_id, draft)
        # An independently rejected non-relevant event can refer to a work that
        # already has a selected, verified entry. Its issue stays in diagnostics.
        delivered_prs = {card_pull_request(by_id[item["card_id"]]) for item in delivered}
        delivered_papers = {
            item["origin"]["identifier"]
            for item in delivered
            if item.get("origin", {}).get("kind") == "paper"
        }
        delivered_work = {f"github:{repo}#{number}" for repo, number in delivered_prs - {None}}
        delivered_work.update("paper:" + identifier for identifier in delivered_papers)
        drafts = [draft for work_id, draft in by_work.items() if work_id not in delivered_work]
    if reader_view and polish_entry:
        from sage_vllm_daily.daily_report.prose import (
            PROSE_FIELDS,
            plain_chinese_fallback,
            validate_entry_prose,
        )

        for pending in drafts:
            material = {
                "title": pending.content.title_zh,
                "fields": {key: getattr(pending.content, key) for key in PROSE_FIELDS},
                "reader_view": True,
                "needs_review": True,
                "repeated_measurements": [],
            }
            if plain_chinese:
                material["plain_chinese"] = True
            draft = polish_entry(pending.card_id, material) if pending.card_id in by_id else None
            update = (
                validate_entry_prose(draft, material, partial=True) if draft is not None else {}
            )
            if plain_chinese:
                update = {**update, **plain_chinese_fallback({**material["fields"], **update})}
            if update:
                pending.content = pending.content.model_copy(update=update)
    return DailyReportInput(
        schema_version="daily-report-input/0.1",
        day=day,
        synthetic=synthetic,
        coverage_notice=notice or None,
        cards=delivered,
        pr_outcomes=outcomes,
        pending_cards=drafts,
    ), selected
