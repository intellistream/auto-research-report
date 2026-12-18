"""Production handoff: reuse current inference selection; never issue review verdicts."""

import re
from functools import partial

from sage_vllm_daily.collectors.snapshot import REPORT_TZ
from sage_vllm_daily.contracts.daily_report import (
    CandidateDiagnostic,
    DailyReportInput,
    DisplayCard,
    PRCandidate,
    PROutcome,
)
from sage_vllm_daily.daily_report.adapter import REPOSITORIES
from sage_vllm_daily.daily_report.body_selection import make_row, validate_plan
from sage_vllm_daily.reporting import ReportProfile, compose_report, is_relevant
from sage_vllm_daily.retrieval.contracts import ReportSelection
from sage_vllm_daily.schemas import (
    EvidenceCard,
    PaperEvent,
    PullRequestSubject,
    card_paper,
    card_pull_request,
)

SECTION_CHAPTER = {
    "startup_model_prep": "startup",
    "request_scheduling": "scheduling",
    "prefill": "prefill",
    "pd_cache_handoff": "pd_transfer",
    "decode": "decode",
    "speculative_decoding": "speculative",
    "output_return": "output_return",
    "resource_reclaim": "resource_reclaim",
    "papers": "papers",
}

_TITLE_CHAPTERS = (
    ("speculative", r"推测解码|\bspeculat|\bdraft model\b"),
    ("startup", r"启动|预热|权重加载|\b(?:warmup|startup|model loader|import error|lazy import)\b"),
    ("pd_transfer", r"缓存交接|\bp/d\b|\bdisaggregat|\bkv (?:transfer|connector)\b"),
    ("prefill", r"\bprefill\b|预填充"),
    ("output_return", r"流式输出|\b(?:streaming|detokeniz\w*|completion response)\b"),
    ("decode", r"\bdecode\b|解码"),
)
_EFFECTS_REVIEW_PENDING = "现有结果与适用条件仍待核对。"


def pending_display_card(*, card=None, candidate=None, failure=None, paper_event=None):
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
        location_basis = "delivered_chapter"
        if chapter in {None, "papers"}:
            chapter = next(
                (key for key, pattern in _TITLE_CHAPTERS if re.search(pattern, title, re.I)),
                None,
            )
            location_basis = "title_hint" if chapter else "default_scheduling"
            chapter = chapter or "scheduling"
    else:
        source_type, chapter = "paper", "papers"
        location_basis = "delivered_chapter"
        paper = (paper_event.arxiv_id, paper_event.version) if paper_event else card_paper(card)
        if paper is None:
            raise ValueError("Pending non-PR card has no paper identity")
        identifier, version = paper
        if paper_event:
            title = paper_event.title
            url = str(paper_event.url)
        elif isinstance(card, EvidenceCard):
            title = card.event.title
            url = str(card.event.url)
        else:
            title = card.title
            url = str(card.origin.url)
        work_id = "paper:" + identifier + (version or "")
        source = {"label": "论文原文", "url": url}
    card_id = (
        card.card_id
        if card is not None
        else failure.event_id
        if paper_event
        else candidate.event_id or work_id
    )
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
        effect = _EFFECTS_REVIEW_PENDING
    if disputed & {"conditions", "limitations"}:
        limits = []
    missing_problem = (
        "首次分析未完成，暂缺问题说明。"
        if failure is not None
        else "现有材料尚不足以概括原有问题。"
    )
    return DisplayCard(
        card_id=card_id,
        work_id=work_id,
        source_type=source_type,
        needs_review=True,
        content={
            "chapter": chapter,
            "title_zh": title,
            "body_source": "analysis_projection",
            "problem": problem.strip() or missing_problem,
            "optimization": method.strip() or f"原始条目描述的改动为「{title}」。",
            "effects_and_limits": "\n\n".join(
                item.strip() for item in [effect, *limits] if item and item.strip()
            )
            or "现有材料尚不足以确认效果和适用边界。",
            "source_links": [source],
            "diagram_nodes": [] if chapter == "papers" else [chapter],
            "location_basis": location_basis,
        },
    )


#: The only date state the report treats as a candidate for this day. Everything else is
#: still in the ledger and appears in the diagnostics list — never as a merged PR of today.
REPORTABLE_DATE = "confirmed_in"


def audit_inventory(collection, root):
    """Every candidate the search pages mentioned, with its evidence and its fate.

    This is the audit view: it is never rendered as the report's candidate list, and it
    exists so that the report projection can be narrower without being a silent filter.
    """
    from sage_vllm_daily.retrieval.candidate_ledger import from_archive

    return from_archive(collection, root)


def screening_receipts(collection):
    """The archived screening decisions. The archive is the only source of a reason."""
    source = next(
        (source for source in collection.request.sources if source.source_type == "github"), None
    )
    return {receipt.record_id: receipt for receipt in (source.screening_receipts if source else ())}


def _reconciled_plan(rows, receipts, ledger_rows):
    """Check an external search plan against the archive; it may explain, never overrule.

    A plan produced in the same run agrees with the receipts by construction. A plan carried
    in from another directory is useful context, but if it names a candidate this collection
    never discovered, or states a verdict the archive does not, the two artifacts describe
    different runs and one of them is wrong.
    """
    reconciled = {}
    for row in rows:
        record_id = row.get("record_id")
        if record_id not in ledger_rows:
            raise ValueError("Search plan names a candidate this collection never discovered")
        receipt = receipts.get(record_id)
        if receipt is None:
            raise ValueError("Search plan verdict has no archived screening receipt")
        if row.get("verdict") != receipt.verdict:
            raise ValueError("Search plan verdict disagrees with the archived receipt")
        raw_selection = row.get("report_selection")
        selection = (
            ReportSelection.model_validate(raw_selection) if raw_selection is not None else None
        )
        # Response IDs are local to each archive; collection rebinds the plan's
        # citations while retaining the exact source field, quote and digest.
        comparison = {"evidence": {"response_id"}}
        planned = selection.model_dump(exclude=comparison) if selection is not None else None
        archived = (
            receipt.report_selection.model_dump(exclude=comparison)
            if receipt.report_selection is not None
            else None
        )
        if planned != archived:
            raise ValueError("Search plan report selection disagrees with the archived receipt")
        reconciled[record_id] = row
    return reconciled


def _conflict(entry):
    return (
        entry.index_merged_at is not None
        and entry.detail_merged_at is not None
        and entry.index_merged_at != entry.detail_merged_at
    )


def merged_pr_inventory(collection, root, snapshot, screening=()):
    """The report's candidate list: only merges whose detail confirmed the date.

    Sourced from the candidate ledger rather than by re-walking the search pages, so the
    report and the audit view cannot disagree about who was a candidate. A candidate dated
    by the index but never read, or one the detail placed outside the window, stays in the
    ledger and in the diagnostics list; it must not resurface here as a merged PR of the
    day, which is what the old `continue` on a missing discovery allowed.
    """
    ledger = audit_inventory(collection, root)
    receipts = screening_receipts(collection)
    rows = {entry.record_id: entry for entry in ledger.entries}
    # Validation side effect: a plan carried in from elsewhere must not contradict the
    # archive it is being applied to.
    _reconciled_plan(screening, receipts, rows)
    events = {(event.repository, event.pr_number): event for event in snapshot.events}

    for event in snapshot.events:
        if event.event_type != "merged":
            continue
        entry = rows.get(f"github:pull:{event.repository}:{event.pr_number}")
        if entry is None or entry.date_state != REPORTABLE_DATE:
            raise ValueError("Merged event has no confirmed ledger row")

    inventory = {}
    for entry in ledger.entries:
        if entry.date_state != REPORTABLE_DATE:
            continue
        key = (entry.repository, entry.number)
        event = events.get(key)
        receipt = receipts.get(entry.record_id)
        policy_excluded = entry.disposition == "screened_out"
        screening_pending = receipt is not None and receipt.screening_pending
        excluded = (
            policy_excluded and receipt is not None and receipt.excludes and not screening_pending
        )
        legacy_exclusion = policy_excluded and not excluded and not screening_pending
        reason = receipt.reason if excluded else None
        selection = receipt.report_selection if receipt else None
        if excluded and selection is not None and selection.status == "duplicate":
            reason = selection.reason
        if excluded and receipt is not None and receipt.shortlist is not None:
            status = "候补待核" if receipt.shortlist.status == "reserve" else "暂不取材"
            reason = f"高价值初选（{status}）：{receipt.shortlist.reason}"
        if receipt is None:
            verified_screening = None
        elif receipt.outcome != "judged":
            verified_screening = "uncertain"
        else:
            verified_screening = receipt.verdict
        if screening_pending:
            issue = receipt.shortlist.reason
        elif entry.disposition == "failed":
            issue = f"PR 详情采集失败（{entry.failure}）"
        elif entry.disposition == "budget_stopped":
            issue = "采集预算中断，未完成详情或扇出"
        elif legacy_exclusion:
            issue = "历史或策略筛选排除，缺少已验证的相关性依据"
        elif receipt is not None and receipt.outcome != "judged":
            issue = f"相关性初筛未验证（{receipt.outcome}），保留候选"
        elif event is None and not excluded:
            issue = "合入事件未在详情中核实"
        elif _conflict(entry):
            issue = "搜索索引与PR详情合入时间不一致；以详情为准"
        else:
            issue = None
        inventory[key] = PRCandidate(
            repository=entry.repository,
            pr_number=entry.number,
            title=entry.title or f"PR #{entry.number}",
            event_id=entry.record_id if event else None,
            screening=verified_screening,
            exclusion_reason=reason,
            source_issue=issue,
        )
    return list(inventory.values())


#: How each date state is described to a reader. The first word is always whether the
#: date was verified, because that is the difference between a merge of this day and a
#: candidate somebody mentioned.
DATE_NOTE = {
    "index_only_in": "日期未确认：搜索索引称合并发生在窗口内，但未取 PR 详情核实",
    "index_only_out": "日期未确认：搜索索引称合并发生在窗口外，未取 PR 详情核实；按未验证排除处理",
    "confirmed_out": "日期已核实：PR 详情 merged_at 在窗口外，不属于本报告日",
    "unresolved": "日期未确认：归档证据不足以判定合并日期",
}


def report_diagnostics(collection, root, screening=()):
    """Every candidate that is not a confirmed merge of this day, with the reason spelled out.

    This is the "pending diagnostics" list: it is reported next to the day's inventory, never
    as part of it. A candidate whose date nobody verified appears here with that fact first,
    so an index observation can never be read as a merge.
    """
    ledger = audit_inventory(collection, root)
    receipts = screening_receipts(collection)
    plan = _reconciled_plan(screening, receipts, {e.record_id: e for e in ledger.entries})
    rows = []
    for entry in ledger.entries:
        if entry.date_state == REPORTABLE_DATE:
            continue
        receipt = receipts.get(entry.record_id)
        parts = [DATE_NOTE[entry.date_state]]
        if entry.failure:
            parts.append(f"详情采集失败：{entry.failure}")
        if entry.budget_stopped:
            parts.append("采集预算中断，未完成该候选")
        if receipt is not None and receipt.verdict == "irrelevant" and receipt.relevance_excludes:
            parts.append(f"相关性排除：{receipt.reason}")
        elif receipt is not None and receipt.shortlist is not None and receipt.excludes:
            status = "候补待核" if receipt.shortlist.status == "reserve" else "暂不取材"
            parts.append(f"高价值初选（{status}）：{receipt.shortlist.reason}")
        elif receipt is not None and receipt.excludes and receipt.report_selection is not None:
            parts.append(f"往期重复：{receipt.report_selection.reason}")
        elif entry.disposition == "screened_out":
            parts.append(
                "历史或策略筛选排除（未验证本版本相关性依据）"
                if receipt is not None
                else "候选筛选器排除，归档中没有相关性回执"
            )
        elif receipt is not None:
            parts.append(f"相关性判定：{receipt.verdict}（{receipt.outcome}）")
        if entry.record_id in plan:
            parts.append("外部筛选计划一致")
        rows.append(
            CandidateDiagnostic(
                record_id=entry.record_id,
                repository=entry.repository,
                pr_number=entry.number,
                title=entry.title,
                url=entry.url,
                date_state=entry.date_state,
                disposition=entry.disposition,
                reason="；".join(parts),
                evidence=sorted(
                    {
                        *entry.index_response_ids,
                        *([entry.detail_response_id] if entry.detail_response_id else []),
                    }
                ),
            )
        )
    return rows


def diagnostics_note(diagnostics):
    """One line per date state, for the report's coverage notes."""
    if not diagnostics:
        return None
    counts = {}
    for row in diagnostics:
        counts[row.date_state] = counts.get(row.date_state, 0) + 1
    parts = [
        f"{DATE_NOTE[state].split('：')[0]} {count} 项" for state, count in sorted(counts.items())
    ]
    return (
        f"另有 {len(diagnostics)} 个候选未进入本日清单（{('，'.join(parts))}）；"
        "逐项原因见 pr-inventory.json 的 diagnostics，均未按已核实合入处理。"
    )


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


def _pr_outcomes(pr_candidates, cards, selected, delivered, analysis_failures, body_decisions):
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
        decision = (body_decisions or {}).get(event)
        if card and card_pull_request(card) != candidate.identity:
            raise ValueError("Card PR identity differs from merged inventory")
        if candidate.exclusion_reason:
            if event in included or card or event in failed:
                raise ValueError("Screening exclusion conflicts with analyzed PR")
            status, reason = "excluded", candidate.exclusion_reason
        elif event in included:
            status, reason = "included", decision.claim if decision else "正文和栏目已通过本次检查"
        elif decision and decision.action in {"ledger", "merge"}:
            status, reason = "excluded", decision.reason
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
        disposition = None
        if body_decisions is not None:
            disposition = (
                decision.action if decision else ("supplement" if status == "pending" else "ledger")
            )
        rows.append(
            PROutcome(
                candidate=candidate,
                status=status,
                reason=reason,
                body_disposition=disposition,
                body_target_card_id=decision.target if decision and decision.target else None,
            )
        )
    return rows


def _body_filter(selected, by_id, select_body, body_history):
    rows = []
    entries = {e.card_id: e for section in selected.sections for e in section.entries}
    for card_id, entry in entries.items():
        card = by_id[card_id]
        identity = card_pull_request(card)
        if identity is None:
            continue
        rows.append(
            make_row(
                card_id,
                *identity,
                entry.title,
                [
                    {
                        "source_id": item.item_id,
                        "kind": item.source_type,
                        "text": item.text,
                        "truncated": item.truncated,
                    }
                    for item in card.evidence_items
                ],
                body_history,
            )
        )
    decisions = validate_plan(select_body(rows), rows)
    merged = {}
    for decision in decisions.values():
        if decision.action == "supplement":
            entry = entries[decision.id]
            entry.body, entry.facts, entry.quotes = None, {}, []
            entry.unresolved.append(decision.reason)
            selected.pending_entries.append(entry)
        if decision.action == "merge":
            repository, number = card_pull_request(by_id[decision.id])
            label = "Ascend" if repository == "vllm-project/vllm-ascend" else "vLLM"
            merged.setdefault(decision.target, []).append(
                {"label": f"{label} #{number}（合并来源）", "url": entries[decision.id].source_url}
            )
    for section in selected.sections:
        section.entries = [
            entry
            for entry in section.entries
            if entry.card_id not in decisions or decisions[entry.card_id].action == "include"
        ]
    return decisions, merged


def production_input(
    cards,
    day,
    *,
    synthetic=False,
    collection_complete=None,
    collection_notes=None,
    writing_audit=None,
    allow_legacy_analysis=False,
    direct_reader_writing=False,
    pr_candidates=None,
    analysis_failures=(),
    failed_events=(),
    unscreened_paper_ids=(),
    select_effects=None,
    polish_entry=None,
    polish_title=None,
    ground_pending=None,
    reader_view=False,
    plain_chinese=False,
    edit_pending=True,
    select_body=None,
    body_history=None,
    paper_selected_card_ids=None,
    paper_failure_coverage=None,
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
    if paper_selected_card_ids is not None:
        # Publication is a separate projection. Keep every original Card and
        # its relevance/review decision in the upstream archive.
        paper_ids = {card.card_id for card in cards if card_paper(card) is not None}
        keep = set(paper_selected_card_ids)
        covered = set()
        if paper_failure_coverage is not None:
            from sage_vllm_daily.contracts.paper_screening import validate_analysis_failure_coverage

            covered = validate_analysis_failure_coverage(
                paper_failure_coverage,
                cards,
                day=day,
                analysis_failures=analysis_failures,
                failed_events=failed_events,
            )
        if not keep <= paper_ids | covered:
            raise ValueError("Paper publication selection contains an unknown native paper")
        for section in selected.sections:
            section.entries = [
                entry
                for entry in section.entries
                if entry.card_id not in paper_ids or entry.card_id in keep
            ]
        selected.pending_entries = [
            entry
            for entry in selected.pending_entries
            if entry.card_id not in paper_ids or entry.card_id in keep
        ]
    use_writer = not direct_reader_writing and (not allow_legacy_analysis or bool(writing_audit))
    if use_writer:
        enforce_writing_handoff(selected, cards, writing_audit)
    by_id = {c.card_id: c for c in cards}
    body_decisions, merged_links = (
        _body_filter(selected, by_id, select_body, body_history or {}) if select_body else ({}, {})
    )
    audits = {r["card_id"]: r for r in (writing_audit or [])}
    delivered = []
    for section in selected.sections:
        for entry in section.entries:
            chapter = SECTION_CHAPTER[section.key]
            original = by_id[entry.card_id].model_dump(mode="json")
            original["card_id"] = entry.card_id
            body = None if direct_reader_writing else entry.body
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
                "original_title": entry.title,
                "body": body,
                "body_source": source,
                "source_links": [
                    {"label": label, "url": entry.source_url},
                    *merged_links.get(entry.card_id, ()),
                ],
                "diagram_nodes": [] if chapter == "papers" else [chapter],
            }
            if use_writer:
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
                    if entry.card_id in body_decisions:
                        material["body_focus"] = body_decisions[entry.card_id].claim
                    draft = polish_entry(entry.card_id, material)
                    if reader_view and material["measurement_ranges"]:
                        fields = dict(material["fields"])
                        policy = "three-fields/1.3"
                    if draft is not None:
                        accepted = validate_entry_prose(draft, material, partial=reader_view)
                        from sage_vllm_daily.daily_report.titles import valid_title

                        if "title_zh" in accepted:
                            if valid_title(entry.title, {**material, "reader_view": True}):
                                accepted.pop("title_zh")
                            else:
                                original["display_content"]["title_status"] = "generated"
                        fields = {**fields, **accepted}
                        policy = "three-fields/1.3" if reader_view else "three-fields/1.2"
                        if isinstance(card, EvidenceCard) and card_pull_request(card) is not None:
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
                from sage_vllm_daily.operators.report.write_content import BOUNDED_DIFF_EXCLUSION

                if any(
                    row.get("reason") == BOUNDED_DIFF_EXCLUSION
                    for row in audits[entry.card_id].get("source_exclusions", [])
                ):
                    fields["effects_and_limits"] += (
                        "\n\n正文依据已核对的 PR 材料，取材时只获得部分代码差异。"
                    )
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
    source_bound_papers = (
        set(paper_selected_card_ids or ()) & {card.card_id for card in cards if card_paper(card)}
        if direct_reader_writing
        else set()
    )
    delivered_ids = {row["card_id"] for row in delivered}
    for card_id in sorted(source_bound_papers - delivered_ids):
        card = by_id[card_id]
        draft = pending_display_card(card=card)
        delivered.append(
            {
                **card.model_dump(mode="json"),
                "card_id": card_id,
                "display_content": draft.content.model_dump(mode="json"),
            }
        )
    for row in delivered:
        if row["card_id"] in source_bound_papers:
            row["display_source_bound_candidate"] = True
            row["display_needs_review"] = True
    notice = ""
    if collection_complete is False:
        notice = "合入清单完整，部分详情采集失败。" if pr_candidates is not None else "采集不完整。"
    elif collection_complete is None:
        notice = "本次输入的采集完整性未确认。"
    if synthetic:
        notice = "【合成测试材料，不是真实性能结果】" + notice
    if allow_legacy_analysis:
        notice = "【旧分析兼容模式，正文未经过生产写作校验】" + notice
    # Raw collection notes remain in the selection and diagnostics artifacts.
    outcomes = None
    drafts = []
    paper_failures = {
        failure_id for failure_id, event in failed_events if isinstance(event, PaperEvent)
    }
    if pr_candidates is not None:
        if allow_legacy_analysis:
            raise ValueError("Merged inventory requires the strict writing handoff")
        outcomes = _pr_outcomes(
            pr_candidates,
            cards,
            selected,
            delivered,
            [failure for failure in analysis_failures if failure.event_id not in paper_failures],
            body_decisions if select_body else None,
        )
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
    if not allow_legacy_analysis:
        # The structured report keeps each rejected event for diagnosis. A readable
        # daily report prints each PR once, preferring the selected event of its chain.
        by_work = {}
        for entry in selected.pending_entries:
            if entry.card_id in source_bound_papers:
                continue  # This native paper has one independent reader candidate.
            if pr_candidates is not None and card_pull_request(by_id[entry.card_id]):
                continue  # Already represented by its merged inventory row.
            draft = pending_display_card(card=by_id[entry.card_id])
            if draft.work_id not in by_work or entry.card_id in selected.event_chains:
                by_work[draft.work_id] = draft
        failed = {failure.event_id: failure for failure in analysis_failures}
        for failure_id, event in failed_events:
            if failure_id in unscreened_paper_ids:
                continue
            if isinstance(event, PaperEvent):
                draft = pending_display_card(paper_event=event, failure=failed[failure_id])
            else:
                draft = pending_display_card(
                    candidate=PRCandidate(
                        repository=event.repository,
                        pr_number=event.pr_number,
                        title=event.title,
                        event_id=event.event_id,
                    ),
                    failure=failed[failure_id],
                )
            by_work.setdefault(draft.work_id, draft)
        # An independently rejected non-relevant event can refer to a work that
        # already has a selected, verified entry. Its issue stays in diagnostics.
        delivered_prs = {card_pull_request(by_id[item["card_id"]]) for item in delivered}
        delivered_papers = {
            paper for item in delivered if (paper := card_paper(by_id[item["card_id"]]))
        }
        delivered_work = {f"github:{repo}#{number}" for repo, number in delivered_prs - {None}}
        delivered_work.update(
            "paper:" + identifier + version for identifier, version in delivered_papers
        )
        drafts.extend(draft for work_id, draft in by_work.items() if work_id not in delivered_work)
    if reader_view and polish_entry and edit_pending:
        from sage_vllm_daily.daily_report.prose import (
            PLAIN_FIELDS,
            PROSE_FIELDS,
            plain_chinese_fallback,
            source_terms_readable,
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
            if pending.content.effects_and_limits.startswith(_EFFECTS_REVIEW_PENDING):
                # A disputed measurement was withheld. Copyediting cannot infer source absence.
                update = {
                    key: value for key, value in update.items() if key != "effects_and_limits"
                }
            if plain_chinese:
                update = {**update, **plain_chinese_fallback({**material["fields"], **update})}
            from sage_vllm_daily.daily_report.titles import valid_title

            if "title_zh" in update:
                if valid_title(pending.content.title_zh, material):
                    update.pop("title_zh")
                else:
                    update["original_title"] = pending.content.title_zh
                    update["title_status"] = "generated"
            if update:
                pending.content = pending.content.model_copy(update=update)
            original = by_id.get(pending.card_id)
            if ground_pending is not None and original is not None and original.evidence_items:
                sources = []
                remaining = 16000
                for item in sorted(
                    original.evidence_items,
                    key=lambda item: item.source_type not in {"pr_body", "arxiv_abstract"},
                ):
                    if not remaining:
                        break
                    sources.append(item.text[:remaining])
                    remaining -= len(sources[-1])
                fields = {key: getattr(pending.content, key) for key in PROSE_FIELDS}
                if fields["effects_and_limits"].startswith(_EFFECTS_REVIEW_PENDING):
                    del fields["effects_and_limits"]
                replacements = ground_pending(pending.card_id, fields, sources)
                if replacements:
                    if (
                        not isinstance(replacements, dict)
                        or not replacements.keys() <= fields.keys()
                    ):
                        raise ValueError("invalid pending fact replacements")
                    validate_entry_prose(
                        replacements,
                        {**material, "fields": replacements, "plain_chinese": False},
                        partial=True,
                    )
                    if plain_chinese and any(
                        key in PLAIN_FIELDS and not source_terms_readable(text, sources)
                        for key, text in replacements.items()
                    ):
                        raise ValueError("invalid source terms in pending fact replacements")
                    pending.content = pending.content.model_copy(update=replacements)
    from sage_vllm_daily.daily_report.titles import prepare_batch

    return prepare_batch(
        DailyReportInput(
            schema_version="daily-report-input/0.2",
            day=day,
            synthetic=synthetic,
            coverage_notice=notice or None,
            cards=delivered,
            pr_outcomes=outcomes,
            pending_cards=drafts,
            pending_papers_in_body=not direct_reader_writing
            or not any(draft.source_type == "paper" for draft in drafts),
        ),
        polish_title,
    ), selected
