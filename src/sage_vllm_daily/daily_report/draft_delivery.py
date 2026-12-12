"""Written-draft delivery is independent of automatic publication permission."""

from sage_vllm_daily.contracts.paper_screening import (
    completion_readiness,
    delivery_result,
    disposition_table,
)
from sage_vllm_daily.daily_report.adapter import adapt_cards
from sage_vllm_daily.daily_report.assembly import ReportCheckFailed
from sage_vllm_daily.daily_report.reader import FIELDS, PLACEHOLDER


def complete_fields(fields):
    return isinstance(fields, dict) and all(
        isinstance(fields.get(key), str)
        and fields[key].strip()
        and not PLACEHOLDER.search(fields[key])
        for key in FIELDS
    )


def retain_written_drafts(batch, entries, deliveries, *, expected_ids=(), failures=()):
    """Keep exact final/draft prose, including entries with no review receipt."""
    all_cards = adapt_cards(
        batch.model_copy(
            update={
                "reader_ready_ids": None,
                "reader_draft_ids": None,
                "pending_in_body": True,
                "pending_papers_in_body": True,
            }
        )
    )
    written = {}
    for card in all_cards:
        cid = card.card_id
        assessment = deliveries.get(cid, {}).get(
            "assessment", entries.get(cid, {}).get("assessment", {})
        )
        if any(not row["content_usable"] or row["fact_risks"] for row in assessment.values()):
            continue
        if entries.get(cid, {}).get("error_code") in {
            "reader_source_unavailable",
            "reader_source_budget_exceeded",
        }:
            continue
        record = deliveries.get(cid, {})
        fields = record.get("final")
        if not complete_fields(fields):
            fields = entries.get(cid, {}).get("fields")
        if not complete_fields(fields) and card.content.reader_checked:
            fields = {key: getattr(card.content, key) for key in FIELDS}
        if complete_fields(fields):
            written[cid] = {key: fields[key] for key in FIELDS}
    expected = (
        set(expected_ids)
        | {card.card_id for card in all_cards}
        | {row.event_id if hasattr(row, "event_id") else row["event_id"] for row in failures}
    )
    readiness = {
        **completion_readiness(len(written), len(expected)),
        "basis": "written_drafts",
        "written_item_ids": sorted(written),
        "expected_item_ids": sorted(expected),
        "failed_item_ids": sorted(
            {row.event_id if hasattr(row, "event_id") else row["event_id"] for row in failures}
        ),
    }
    for raw in batch.cards:
        if (fields := written.get(raw["card_id"])) is not None:
            raw["display_content"].update(
                **fields,
                body=None,
                reader_checked=True,
                original_title=raw["display_content"].get("original_title") or fields["title_zh"],
                title_status="generated",
                title_error=None,
            )
    for card in batch.pending_cards:
        if (fields := written.get(card.card_id)) is not None:
            card.content = card.content.model_copy(
                update={
                    **fields,
                    "body": None,
                    "reader_checked": True,
                    "original_title": card.content.original_title or fields["title_zh"],
                    "title_status": "generated",
                    "title_error": None,
                }
            )
    batch.reader_ready_ids = None
    batch.reader_draft_ids = sorted(written)
    batch.pending_in_body = batch.pending_papers_in_body = True
    return readiness


def require_written_drafts(manifest, readiness, *, selection=None, batch=None):
    manifest["automation_readiness"] = readiness
    manifest["completion_ratio"] = readiness["decided_ratio"]
    manifest["min_completion_ratio"] = readiness["minimum_ratio"]
    manifest["written_cards"] = readiness["decided"]
    manifest["expected_cards"] = readiness["total"]
    expected = set(readiness["expected_item_ids"])
    paper_ids = sorted(cid for cid in expected if cid.startswith("arxiv:"))
    selection = selection or {
        "eligible_card_ids": paper_ids,
        "selected_card_ids": paper_ids,
        "excluded_card_ids": [],
        "pending_card_ids": [],
    }
    table = disposition_table(
        sorted(expected - set(paper_ids)),
        selection,
        readiness["written_item_ids"],
        failed_ids=sorted(
            set(readiness.get("failed_item_ids", []))
            | (set(paper_ids) - set(selection["selected_card_ids"]))
        ),
    )
    result = delivery_result(table, minimum_written=readiness["minimum_ratio"])
    manifest["disposition_table"] = table
    manifest["delivery_result"] = result
    manifest.update(
        {
            key: result[key]
            for key in (
                "artifact_valid",
                "screen_coverage",
                "written_coverage",
                "review_required",
                "publication_ready",
            )
        }
    )
    if not result["artifact_valid"]:
        raise ReportCheckFailed("report_completion_below_minimum", readiness)
    if batch is not None:
        previous_notice = manifest.get("coverage_statistics_notice")
        if previous_notice and (batch.coverage_notice or "").startswith(previous_notice):
            batch.coverage_notice = batch.coverage_notice[len(previous_notice) :].lstrip()
        n = table["counts"]
        notice = (
            f"本期已写 {n['total']} 条（工程 {n['engineering']} 条、论文 {n['papers']} 篇）；"
            f"工程应写 {n['engineering_expected']} 条、待写 {n['engineering_pending']} 条。"
            f"论文候选 {n['candidates']} 篇 = 保留 {n['kept']} + 排除 {n['excluded']} + 待筛 {n['screen_pending']}；"
            f"保留论文中已写 {n['papers']} 篇、待写 {n['paper_writing_pending']} 篇。"
        )
        if result["state"] == "partial_draft":
            notice = "内部部分稿：覆盖不足或来源缺口，仅供内部审稿，禁止公开导入和发布。" + notice
        manifest["coverage_statistics_notice"] = notice
        batch.coverage_notice = "\n\n".join(filter(None, [notice, batch.coverage_notice]))


def review_checklist(
    rows,
    *,
    titles=None,
    failures=(),
    entries=None,
    deliveries=None,
    publication=None,
    expected_ids=(),
    written_ids=(),
):
    """One row per item, with all original reasons, stages and statuses retained."""
    titles, entries, deliveries = titles or {}, entries or {}, deliveries or {}
    rows = list(rows)
    for failure in failures:
        value = failure.model_dump(mode="json") if hasattr(failure, "model_dump") else failure
        rows.append(
            {
                "card_id": value["event_id"],
                "stage": "analysis",
                "status": "needs_review",
                "reason": value["error_type"],
                "categories": ["analysis_failed"],
                "original_status": "failed",
            }
        )
    for cid in sorted(set(expected_ids) | entries.keys() | deliveries.keys()):
        receipt = deliveries.get(cid, {}).get("receipt") or {}
        status = receipt.get("status", "missing_receipt")
        if status != "verified":
            rows.append(
                {
                    "card_id": cid,
                    "stage": "reader",
                    "status": "needs_review",
                    "reason": receipt.get("reason") or status,
                    "original_status": status,
                    "categories": [status],
                }
            )
    for cid in sorted(set(expected_ids) - set(written_ids)):
        rows.append(
            {
                "card_id": cid,
                "stage": "writing",
                "status": "needs_review",
                "reason": "未写出完整读者草稿，核对原文并补齐正文。",
                "categories": ["draft_missing"],
            }
        )
    if publication:
        for key in ("expert_required_items", "retryable_items", "blocked_items"):
            for item in publication.get(key, []):
                rows.append(
                    {
                        "card_id": item["item_id"],
                        "stage": "publication",
                        "status": "needs_review",
                        "original_status": item["status"],
                        "reason": ",".join(item.get("reasons", [])) or item["status"],
                        "categories": item.get("categories", []),
                    }
                )
    result = {}
    rows = [
        part
        for row in rows
        for part in [
            row,
            *(
                {**check, "card_id": row["card_id"], "title": row.get("title")}
                for check in row.get("checks", [])
            ),
        ]
    ]
    for row in rows:
        cid = row["card_id"]
        item = result.setdefault(
            cid,
            {
                "card_id": cid,
                "title": titles.get(cid) or row.get("title") or cid,
                "stage": row["stage"],
                "status": "needs_review",
                "reasons": [],
                "categories": [],
                "checks": [],
                "hint": "对照原文核对论点、数值、条件和来源，修订后由人工签字。",
            },
        )
        reason = row.get("reason") or row.get("status") or "needs_review"
        if reason not in item["reasons"]:
            item["reasons"].append(reason)
        for category in row.get("categories", [row["stage"]]):
            if category not in item["categories"]:
                item["categories"].append(category)
        check = {
            key: value for key, value in row.items() if key not in {"card_id", "title", "checks"}
        }
        if check not in item["checks"]:
            item["checks"].append(check)
        item["reason"] = "；".join(item["reasons"])
    # Screening uncertainty is a potential omitted contribution, ahead of prose notes.
    return sorted(
        result.values(), key=lambda row: ("paper_screen" not in row["categories"], row["card_id"])
    )
