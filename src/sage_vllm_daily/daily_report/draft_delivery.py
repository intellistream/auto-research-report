"""Written-draft delivery is independent of automatic publication permission."""

from sage_vllm_daily.contracts.paper_screening import completion_readiness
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


def require_written_drafts(manifest, readiness):
    manifest["automation_readiness"] = readiness
    manifest["completion_ratio"] = readiness["decided_ratio"]
    manifest["min_completion_ratio"] = readiness["minimum_ratio"]
    manifest["written_cards"] = readiness["decided"]
    manifest["expected_cards"] = readiness["total"]
    if not readiness["can_continue"]:
        raise ReportCheckFailed("report_completion_below_minimum", readiness)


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
    return [result[cid] for cid in sorted(result)]
