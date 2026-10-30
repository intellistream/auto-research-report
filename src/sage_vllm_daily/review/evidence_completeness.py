"""Review-side view of what the handoff says analysis did not receive.

A gap means the event entered analysis with no admissible evidence, so nothing
grounds whatever the model concluded: such a card must not pass automatically.
Truncation is different — the retained prefix *is* the item and its quotes stay
checkable — so it is recorded in the round log instead of blocking.
"""


def completeness(batch, card_id):
    """Return `(blocking_reason, record_note)` for one card, both optional."""
    gaps = batch.get("evidence_gaps") or []
    attachments = batch.get("evidence") or []
    gap = next((item for item in gaps if item.event_id == card_id), None)
    truncated = sum(
        1
        for attachment in attachments
        if attachment.event_id == card_id and getattr(attachment, "truncated", False)
    )
    if gap is None and not truncated:
        return None, None
    note = {"gap": gap.reason if gap is not None else None, "truncated": truncated}
    if gap is not None:
        return f"evidence:{gap.reason}", note
    return None, note
