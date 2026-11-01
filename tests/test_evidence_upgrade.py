"""The single rule every same-locator de-duplication entry point uses."""

from datetime import datetime, timezone

import pytest

from sage_vllm_daily.evidence_upgrade import CONFLICT, KEEP, UPGRADE, merge_same_locator
from sage_vllm_daily.schemas import EvidenceItem

NOW = datetime(2026, 10, 24, 8, tzinfo=timezone.utc)
LOCATOR = "https://github.com/vllm-project/vllm/pull/1#issuecomment-8"
PREFIX = "Kernel measured 12.5 tok/s at 32 concurrent requests."


def item(text, *, item_id="github:pull:vllm-project/vllm:1:issue_comment:8", truncated=False):
    return EvidenceItem(
        item_id=item_id,
        source_type="issue_comment",
        locator=LOCATOR,
        text=text,
        retrieved_at=NOW,
        retrieved_round=0,
        truncated=truncated,
    )


def test_a_prefix_is_extended_in_place_keeping_identity():
    delivered = item(PREFIX, truncated=True)
    observed = item(PREFIX + " A later profile shows the same throughput.", truncated=False)

    action, merged, reason = merge_same_locator(delivered, observed)

    assert action == UPGRADE and reason is None
    assert merged.item_id == delivered.item_id, "existing citations must stay valid"
    assert merged.locator == delivered.locator
    assert merged.text == observed.text


def test_an_extension_that_is_still_a_prefix_stays_marked():
    """A later observation can be cut too: completeness must not be invented."""
    delivered = item(PREFIX, truncated=True)
    longer = PREFIX + " A later profile shows the same throughput and more."
    observed = item(longer, truncated=True)

    action, merged, _ = merge_same_locator(delivered, observed)

    assert action == UPGRADE
    assert merged.text == longer
    assert merged.truncated is True, "the upgrade is longer, not necessarily complete"


def test_identical_text_and_a_complete_observation_clears_the_flag():
    delivered = item(PREFIX, truncated=True)
    observed = item(PREFIX, truncated=False)

    action, merged, _ = merge_same_locator(delivered, observed)

    assert action == KEEP
    assert merged.truncated is False


def test_different_text_at_a_known_locator_is_a_conflict():
    delivered = item(PREFIX, truncated=True)
    observed = item("Rewritten text that never extended the prefix.", truncated=False)

    action, merged, reason = merge_same_locator(delivered, observed)

    assert action == CONFLICT
    assert merged is delivered, "observed evidence is never persisted over delivered evidence"
    assert reason


def test_a_different_identity_at_the_same_locator_is_a_conflict():
    delivered = item(PREFIX, truncated=True)
    observed = item(PREFIX + " more", item_id="github:pull:other:1:issue_comment:8")

    action, merged, reason = merge_same_locator(delivered, observed)

    assert action == CONFLICT
    assert merged is delivered
    assert "identity" in reason


@pytest.mark.parametrize("delivered_text,observed_text", [(PREFIX, PREFIX[:10])])
def test_a_shorter_observation_never_replaces_the_delivered_text(delivered_text, observed_text):
    action, merged, _ = merge_same_locator(
        item(delivered_text, truncated=True), item(observed_text, truncated=False)
    )

    assert action == CONFLICT
    assert merged.text == delivered_text
