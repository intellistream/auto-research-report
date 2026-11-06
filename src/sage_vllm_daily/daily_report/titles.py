"""One final Chinese display title, with explicit failure and original text."""

from sage_vllm_daily.contracts.daily_report import DailyReportInput, ReportContent
from sage_vllm_daily.daily_report.prose import PROSE_FIELDS, validate_entry_prose

TITLE_UNAVAILABLE = "中文标题暂未生成"


def title_material(content, original):
    fields = (
        {"body": content.body}
        if content.body is not None
        else {key: getattr(content, key) for key in PROSE_FIELDS}
    )
    return {
        "title": original,
        "fields": fields,
        "reader_view": True,
        "title_only": True,
        "repeated_measurements": [],
    }


def valid_title(title, material):
    try:
        validate_entry_prose({"title_zh": title}, material, partial=True)
        return True
    except ValueError:
        return False


def finalize_title(content, card_id, original=None, polish_title=None):
    original = content.original_title or original or content.title_zh
    material = title_material(content, original)
    # A failed placeholder is not a completed Chinese title. Do not retry it
    # within the same run, nor accidentally mark it reused during assembly.
    if content.title_status == "failed":
        return content.model_copy(
            update={
                "title_zh": TITLE_UNAVAILABLE,
                "original_title": original,
                "title_error": content.title_error or "title_generation_failed",
            }
        )
    if valid_title(content.title_zh, material):
        return content.model_copy(
            update={
                "original_title": original,
                "title_status": content.title_status or "reused",
                "title_error": None,
            }
        )
    error = "title_generator_unavailable"
    if polish_title is not None:
        try:
            draft = polish_title(card_id, material)
            if (
                isinstance(draft, dict)
                and draft.keys() == {"title_zh"}
                and valid_title(draft["title_zh"], material)
            ):
                return content.model_copy(
                    update={
                        "original_title": original,
                        "title_zh": draft["title_zh"],
                        "title_status": "generated",
                        "title_error": None,
                    }
                )
            error = "title_generation_rejected"
        except Exception:
            # Safe code only: source or model exception text may contain secrets.
            error = "title_generation_failed"
    return content.model_copy(
        update={
            "original_title": original,
            "title_zh": TITLE_UNAVAILABLE,
            "title_status": "failed",
            "title_error": error,
        }
    )


def prepare_batch(batch, polish_title=None):
    """Complete titles and upgrade unchanged display chapters without guessing v1 output.

    Old reports/inputs remain readable. A legacy merged output chapter must be
    upgraded upstream from its source evidence before generating current reports.
    """
    from sage_vllm_daily.daily_report.assembly import ReportCheckFailed

    result = batch.model_copy(deep=True)
    for raw in result.cards:
        key = "display_content" if "display_content" in raw else "report_content"
        content = ReportContent.model_validate(raw[key])
        assignment = raw.get("report_section")
        legacy_assignment = (
            assignment is not None
            and assignment.get("taxonomy_version", "inference-v1") != "inference-v2"
        )
        if content.chapter == "output" or (
            legacy_assignment and not raw.get("display_needs_review", False)
        ):
            raise ReportCheckFailed(
                "legacy_section_upgrade_required",
                {"card_id": raw.get("card_id", raw.get("event", {}).get("event_id"))},
            )
        original = raw.get("title") or raw.get("event", {}).get("title") or content.title_zh
        identity = raw.get("card_id", raw.get("event", {}).get("event_id"))
        content = finalize_title(content, identity, original, polish_title)
        # Preserve all historical input fields, including its old diagram claims.
        # Only the separately named display projection is current-format data.
        if result.schema_version == "daily-report-input/0.1":
            content.diagram_nodes = (
                []
                if content.chapter == "papers" or raw.get("display_needs_review", False)
                else [content.chapter]
            )
        raw["display_content"] = content.model_dump(mode="json")
    for pending in result.pending_cards:
        if pending.content.chapter == "output":
            raise ReportCheckFailed("legacy_section_upgrade_required", {"card_id": pending.card_id})
        pending.content = finalize_title(
            pending.content, pending.card_id, polish_title=polish_title
        )
    result.schema_version = "daily-report-input/0.2"
    return DailyReportInput.model_validate(result.model_dump())
