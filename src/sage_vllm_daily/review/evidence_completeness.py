"""Review-side view of what the handoff says analysis did not receive.

Three different losses are kept apart, because they mean different things:

* a gap means the event reached analysis with no admissible evidence, so the card
  is ungrounded until the review loop supplies some;
* `truncated` means the delivered item is a prefix — its quotes are still checkable,
  so it is recorded but does not block;
* `omitted` means some materials of an event that did have evidence were left out
  by budget, cutoff or eligibility. That is a coverage note, not an ungrounded card.

A gap can be cleared by the review loop: items added after the handoff carry
`retrieved_round > 0`, and the card-bound searcher cannot return evidence from
another record. With no such item the gap keeps blocking automatic pass, which is
the conservative default for a card whose initial evidence never arrived.
"""


def completeness(batch, card):
    """Return `(blocking_reason, record_note)` for one card, both optional."""
    card_id = card.card_id
    gaps = batch.get("evidence_gaps") or []
    attachments = batch.get("evidence") or []
    omitted = batch.get("omitted") or []

    gap = next((item for item in gaps if item.event_id == card_id), None)
    truncated = sum(
        1
        for attachment in attachments
        if attachment.event_id == card_id and getattr(attachment, "truncated", False)
    )
    omitted_here = sum(1 for entry in omitted if entry.event_id == card_id)
    backfilled = sum(
        1 for item in getattr(card, "evidence_items", ()) if getattr(item, "retrieved_round", 0) > 0
    )
    if gap is None and not truncated and not omitted_here:
        return None, None
    note = {
        "gap": gap.reason if gap is not None else None,
        "truncated": truncated,
        "omitted": omitted_here,
        "backfilled": backfilled,
    }
    if gap is not None and not backfilled:
        return f"evidence:{gap.reason}", note
    return None, note
