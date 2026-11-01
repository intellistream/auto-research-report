"""The single rule every same-locator de-duplication entry point uses.

Items are built the way production builds them: an archived item's ID ends with the
digest of the *whole* material, so these tests prove the rule from real identities
rather than from hand-made equal IDs.
"""

import hashlib
from datetime import datetime, timezone

from sage_vllm_daily.evidence_upgrade import (
    CONFLICT,
    KEEP,
    UPGRADE,
    archived_digest,
    merge_same_locator,
)
from sage_vllm_daily.schemas import EvidenceItem

NOW = datetime(2026, 10, 24, 8, tzinfo=timezone.utc)
LOCATOR = "https://github.com/vllm-project/vllm/pull/1#issuecomment-8"
PREFIX = "Kernel measured 12.5 tok/s at 32 concurrent requests."
FULL = PREFIX + " A later profile shows the same throughput on 4 cards."


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def archived(full_text, *, prefix=None):
    """An item exactly as SearchEvents builds it: the ID names the whole material."""
    return EvidenceItem(
        item_id=f"github:pull:vllm-project/vllm:1:issue_comment:8:{digest(full_text)}",
        source_type="issue_comment",
        locator=LOCATOR,
        text=full_text if prefix is None else prefix,
        retrieved_at=NOW,
        retrieved_round=0,
        truncated=prefix is not None,
    )


def observed(text, *, item_id=None):
    """An item as `lookup.github` builds it: the ID names this observation."""
    payload = f'["issue_comment","{LOCATOR}","{text}"]'
    return EvidenceItem(
        item_id=item_id or "github:" + digest(payload),
        source_type="issue_comment",
        locator=LOCATOR,
        text=text,
        retrieved_at=NOW,
        retrieved_round=1,
    )


def test_archived_digest_reads_only_archive_ids():
    assert archived_digest(archived(FULL)) == digest(FULL)
    assert archived_digest(observed(FULL)) is None, "a lookup ID proves no version"
    assert archived_digest(archived(FULL).model_copy(update={"item_id": "github:x"})) is None


def test_the_same_version_completes_the_prefix_and_keeps_the_identity():
    delivered = archived(FULL, prefix=PREFIX)
    action, merged, reason = merge_same_locator(delivered, observed(FULL))

    assert action == UPGRADE and reason is None
    assert merged.item_id == delivered.item_id, "archive identity survives"
    assert merged.locator == delivered.locator
    assert merged.text == FULL and merged.truncated is False
    # The invariant that made the upgrade legal: ID and text agree again.
    assert merged.item_id.endswith(digest(merged.text))


def test_an_edited_comment_is_a_different_version():
    delivered = archived(FULL, prefix=PREFIX)
    edited = FULL + " EDIT: retracted."

    action, merged, reason = merge_same_locator(delivered, observed(edited))

    assert action == CONFLICT
    assert merged is delivered
    assert "different version" in reason


def test_a_shorter_observation_cannot_prove_the_version():
    """A second fetch that is also cut hashes differently, so it proves nothing."""
    delivered = archived(FULL, prefix=PREFIX)
    action, merged, reason = merge_same_locator(delivered, observed(PREFIX + " A later"))

    assert action == CONFLICT
    assert merged.text == PREFIX
    assert "different version" in reason


def test_an_already_complete_item_is_kept():
    delivered = archived(FULL)
    action, merged, _ = merge_same_locator(delivered, observed(FULL))

    assert action == KEEP and merged is delivered


def test_a_complete_item_is_never_replaced_by_another_version():
    delivered = archived(FULL)
    action, merged, reason = merge_same_locator(delivered, observed(FULL + " more"))

    assert action == CONFLICT
    assert merged is delivered
    assert "different version" in reason


def test_a_lookup_item_cannot_be_upgraded_over_archived_evidence():
    """Nothing in a lookup ID says which archived version it came from."""
    delivered = observed(PREFIX)
    action, merged, reason = merge_same_locator(delivered, observed(FULL))

    assert action == CONFLICT
    assert merged is delivered
    assert "no archived version digest" in reason


def test_identical_text_under_one_identity_is_kept():
    delivered = archived(FULL)
    same = delivered.model_copy(update={"retrieved_round": 2})

    action, merged, _ = merge_same_locator(delivered, same)

    assert action == KEEP
    assert merged.text == FULL


def test_an_identity_that_disagrees_with_its_text_is_a_conflict():
    delivered = archived(FULL, prefix=PREFIX)
    broken = delivered.model_copy(update={"text": "different text"})

    action, merged, reason = merge_same_locator(delivered, broken)

    assert action == CONFLICT
    assert "same identity" in reason


def test_matching_digest_cannot_replace_a_mismatched_delivered_prefix():
    delivered = archived(FULL, prefix="unrelated archived prefix")
    action, merged, reason = merge_same_locator(delivered, observed(FULL))

    assert action == CONFLICT and merged is delivered
    assert "does not extend" in reason


def test_same_identity_cannot_skip_the_full_version_proof():
    delivered = archived(FULL, prefix=PREFIX)
    unproved = delivered.model_copy(update={"text": PREFIX + " unverified extension"})
    action, merged, reason = merge_same_locator(delivered, unproved)

    assert action == CONFLICT and merged is delivered
    assert "same identity" in reason
