"""Same-locator evidence merging, and the version proof it needs.

Two identifiers meet at one locator and they are not interchangeable:

* an archived item is identified by ``{record}:{object}:sha256(full material)``,
  so its ID names a *version* of the source, not the text currently carried;
* a lookup item is identified by ``github:sha256([kind, locator, text])``, so its
  ID names *this observation*.

They can never be equal, even for the same comment. Treating "different ID" as
"different evidence" made every real backfill a conflict; treating it as "same
evidence" would let an edited comment overwrite archived text. The way out is to
prove the version instead of asserting it: an archived ID carries the digest of the
whole material, so an observation whose text hashes to that digest is byte-for-byte
the version the archive holds, and only then may it complete the delivered prefix.

Consequences worth keeping in mind:

* a completion keeps the archived ID, so afterwards the ID and the text agree again:
  "a content-addressed ID never names other content" still holds;
* an edited comment hashes differently and is refused, never merged;
* an item with no archived digest (a lookup observation) cannot prove a version, so
  it is never upgraded over archived evidence.

Every de-duplication entry point (SearchAgent, the review loop, ExplodeCards) uses
this one rule; three copies of it would eventually disagree.
"""

import hashlib
import re
from typing import Literal

from sage_vllm_daily.schemas import EvidenceItem

KEEP: Literal["keep"] = "keep"
UPGRADE: Literal["upgrade"] = "upgrade"
CONFLICT: Literal["conflict"] = "conflict"

Action = Literal["keep", "upgrade", "conflict"]

_DIGEST = re.compile(r"[0-9a-f]{64}")


def archived_digest(item: EvidenceItem) -> str | None:
    """The full-material digest an archived ID encodes, if this ID encodes one.

    Archived IDs look like ``github:pull:repo:1:issue_comment:8:<digest>``; lookup
    IDs look like ``github:<digest>``. Requiring a colon inside the prefix keeps the
    two apart, so a lookup ID is never mistaken for a version proof.
    """
    head, sep, tail = item.item_id.rpartition(":")
    if not sep or ":" not in head or not _DIGEST.fullmatch(tail):
        return None
    return tail


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def merge_same_locator(
    delivered: EvidenceItem, observed: EvidenceItem
) -> tuple[Action, EvidenceItem, str | None]:
    """Decide what to keep for two observations of one locator.

    Returns the action, the item to keep and, for a conflict, a short machine
    readable reason. Callers must not persist `observed` on a conflict.
    """
    if delivered.item_id == observed.item_id:
        if delivered.text == observed.text:
            return KEEP, delivered, None
        if (
            delivered.truncated
            and observed.text.startswith(delivered.text)
            and archived_digest(delivered) == _digest(observed.text)
        ):
            # One archived version can be observed with different amounts of its
            # text: the search agent completes the prefix, then the loop sees the
            # already-complete item against the prefix still on the card.
            return (
                UPGRADE,
                delivered.model_copy(
                    update={
                        "text": observed.text,
                        "truncated": observed.truncated,
                        "retrieved_at": observed.retrieved_at,
                    }
                ),
                None,
            )
        # Same identity, different text: the ID no longer describes its content.
        return CONFLICT, delivered, "same identity, different text"

    digest = archived_digest(delivered)
    if digest is None:
        return CONFLICT, delivered, "no archived version digest to prove a completion"
    if _digest(observed.text) != digest:
        return CONFLICT, delivered, "observation is a different version of the source"
    if not observed.text.startswith(delivered.text):
        return CONFLICT, delivered, "observation does not extend the delivered prefix"
    if delivered.text == observed.text and not delivered.truncated:
        return KEEP, delivered, None
    # Same version, and the observation carries more of it. Keeping the archived ID
    # is what makes the completion safe: the ID and the text agree again afterwards.
    return (
        UPGRADE,
        delivered.model_copy(
            update={
                "text": observed.text,
                "truncated": False,
                "retrieved_at": observed.retrieved_at,
            }
        ),
        None,
    )
