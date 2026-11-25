"""Review-side view of what the handoff says analysis did not receive.

Three different losses are kept apart, because they mean different things:

* a gap means the event reached analysis with no admissible evidence, so the card
  is ungrounded until the review loop supplies some;
* `truncated` means the delivered item is a prefix — its quotes are still checkable,
  so it is recorded but does not block;
* `omitted` means some materials of an event that did have evidence were left out
  by budget, cutoff or eligibility. That is a coverage note, not an ungrounded card.

A gap can be cleared by the review loop only with evidence attributed to the same
pull request or the same pinned arXiv paper. Unrelated content leaves it blocking.

This block/clear boundary is a candidate rule for the Review maintainers to sign
off. The conservative default — keep blocking — is what a missing sign-off falls
back to, and what the code does whenever attribution is uncertain.
"""

import re

from sage_vllm_daily.schemas import card_paper, card_pull_request

_PR_LOCATOR = re.compile(r"^https://github\.com/([^/]+/[^/]+)/(?:pull|issues)/(\d+)")
_ARXIV_LOCATOR = re.compile(r"^https?://(?:www\.)?arxiv\.org/(?:abs|pdf|html)/([^/?#]+)")


def _belongs_to_event(item, card) -> bool:
    """Whether an item can be attributed to the card's event, not merely to its repo."""
    pull = card_pull_request(card)
    if pull is None:
        paper = card_paper(card)
        match = _ARXIV_LOCATOR.match(item.locator)
        if paper is None or match is None:
            return False
        identifier, version = paper
        return match.group(1).removesuffix(".pdf") == identifier + version
    repository, number = pull
    match = _PR_LOCATOR.match(item.locator)
    return bool(match) and match.group(1) == repository and int(match.group(2)) == number


def completeness(batch, card):
    """Return `(blocking_reason, record_note)` for one card, both optional."""
    card_id = card.card_id
    gaps = batch.get("evidence_gaps") or []
    attachments = batch.get("evidence") or []
    omitted = batch.get("omitted") or []

    gap = next((item for item in gaps if item.event_id == card_id), None)
    truncated = sum(
        1 for attachment in attachments if attachment.event_id == card_id and attachment.truncated
    )
    omitted_here = sum(1 for entry in omitted if entry.event_id == card_id)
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
