"""Same-locator evidence merging.

Initial analysis may deliver only a prefix of a material and mark the item
`truncated`. When a later round observes the same location again, the observation
is normally refused because the locator is already known. That refusal is correct
for different content and wrong for a genuine completion, so the rule lives here
and every de-duplication entry point uses it:

* identical text  -> keep the delivered item (optionally clearing `truncated`);
* prefix -> longer text that starts with it -> upgrade the item in place, keeping
  its `item_id` and `locator` so existing citations stay valid;
* anything else   -> refuse, never overwrite observed evidence.

The rule never synthesises identity: an upgrade keeps the original ID, and a
different `item_id` at the same locator is a conflict, not a rename.
"""

from typing import Literal

from sage_vllm_daily.schemas import EvidenceItem

KEEP: Literal["keep"] = "keep"
UPGRADE: Literal["upgrade"] = "upgrade"
CONFLICT: Literal["conflict"] = "conflict"

Action = Literal["keep", "upgrade", "conflict"]


def merge_same_locator(
    delivered: EvidenceItem, observed: EvidenceItem
) -> tuple[Action, EvidenceItem, str | None]:
    """Decide what to keep for two observations of one locator.

    Returns the action, the item to keep and, for a conflict, a short machine
    readable reason. Callers must not persist `observed` on a conflict.
    """
    if delivered.item_id != observed.item_id:
        return CONFLICT, delivered, "same locator, different evidence identity"
    if delivered.text == observed.text:
        if delivered.truncated and not observed.truncated:
            # The text is identical and the new observation proves it is complete.
            return KEEP, delivered.model_copy(update={"truncated": False}), None
        return KEEP, delivered, None
    if not delivered.truncated:
        return CONFLICT, delivered, "same locator, different text, not a known prefix"
    if len(observed.text) > len(delivered.text) and observed.text.startswith(delivered.text):
        return (
            UPGRADE,
            delivered.model_copy(
                update={
                    "text": observed.text,
                    # A longer observation can itself be cut (the later fetch has a
                    # budget too), so completeness comes from the observation, never
                    # from the fact that it grew.
                    "truncated": observed.truncated,
                    # The delivered text is now the later observation; keep the ID and
                    # locator so quotes written against the prefix remain valid.
                    "retrieved_at": observed.retrieved_at,
                }
            ),
            None,
        )
    return CONFLICT, delivered, "same locator, text is not an extension of the prefix"
