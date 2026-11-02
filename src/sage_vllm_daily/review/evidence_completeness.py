"""Review-side view of what the handoff says analysis did not receive.

Three different losses are kept apart, because they mean different things:

* a gap means the event reached analysis with no admissible evidence, so the card
  is ungrounded until the review loop supplies some;
* `truncated` means the delivered item is a prefix — its quotes are still checkable,
  so it is recorded but does not block;
* `omitted` means some materials of an event that did have evidence were left out
  by budget, cutoff or eligibility. That is a coverage note, not an ungrounded card.

A gap can be cleared by the review loop, but only by evidence that belongs to the
same pull request: "some content arrived" is not "the missing evidence arrived". An
item found at another PR, or at a locator that cannot be attributed to this event,
leaves the gap blocking.

This block/clear boundary is a candidate rule for the Review maintainers to sign
off. The conservative default — keep blocking — is what a missing sign-off falls
back to, and what the code does whenever attribution is uncertain.
"""

import re

from sage_vllm_daily.schemas import EvidenceCard, card_pull_request

_PR_LOCATOR = re.compile(r"^https://github\.com/([^/]+/[^/]+)/(?:pull|issues)/(\d+)")


def _belongs_to_event(item, card) -> bool:
    """Whether an item can be attributed to the card's event, not merely to its repo."""
    pull = card_pull_request(card)
    if pull is None:
        # No PR identity means nothing can be attributed: keep the gap closed.
        return False
    repository, number = pull
    match = _PR_LOCATOR.match(item.locator)
    return bool(match) and match.group(1) == repository and int(match.group(2)) == number


def _covered_events(card) -> set[str]:
    """The events a card speaks for: a unit may cover several, a legacy card one.

    Gaps, truncation and omissions are recorded per event, so looking them up by the
    card ID alone would miss every loss behind a unit card — including a paper whose
    abstract arrived without usable text.
    """
    if isinstance(card, EvidenceCard) and card.unit is not None:
        return set(card.unit.event_ids)
    return {card.card_id}


def completeness(batch, card):
    """Return `(blocking_reason, record_note)` for one card, both optional."""
    covered = _covered_events(card)
    gaps = [item for item in (batch.get("evidence_gaps") or []) if item.event_id in covered]
    attachments = batch.get("evidence") or []
    omitted = batch.get("omitted") or []

    gap = gaps[0] if gaps else None
    truncated = sum(
        1 for attachment in attachments if attachment.event_id in covered and attachment.truncated
    )
    omitted_here = sum(1 for entry in omitted if entry.event_id in covered)
    backfilled = sum(
        1
        for item in card.evidence_items
        if item.retrieved_round > 0 and _belongs_to_event(item, card)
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
