"""An explicit body edit timestamp must not weaken historical cutoff checks."""

from datetime import datetime, timezone

import pytest

from sage_vllm_daily.lookup import github

CUTOFF = datetime(2026, 10, 30, 16, tzinfo=timezone.utc)
CAPTURED = datetime(2026, 11, 2, tzinfo=timezone.utc)
URL = "https://github.com/vllm-project/vllm-ascend/pull/42"


def observation(edited="2026-10-30T10:00:00Z", **changes):
    cls = getattr(github, "PRBodyObservation", None)
    assert cls is not None, "Body-specific version evidence must be representable"
    node = dict(
        url=URL,
        body="The original measured result.",
        createdAt="2026-10-30T09:00:00Z",
        lastEditedAt=edited,
        updatedAt="2026-10-31T09:00:00Z",
    )
    node.update(changes)
    return cls.from_graphql({"data": {"repository": {"pullRequest": node}}}, captured_at=CAPTURED)


def test_pr_update_does_not_replace_body_edit_time():
    item = observation().item_for("vllm-project/vllm-ascend", 42, as_of=CUTOFF, retrieved_round=1)
    assert item.text == "The original measured result."
    assert item.locator == URL and item.retrieved_round == 1


def test_edited_after_cutoff_body_is_still_excluded():
    assert (
        observation("2026-10-31T10:00:00Z").item_for(
            "vllm-project/vllm-ascend", 42, as_of=CUTOFF, retrieved_round=1
        )
        is None
    )


def test_body_version_cannot_be_reused_for_another_pr():
    with pytest.raises(ValueError, match="identity"):
        observation().item_for("vllm-project/vllm-ascend", 43, as_of=CUTOFF, retrieved_round=1)


def test_unedited_body_uses_creation_and_requires_explicit_edit_field():
    assert observation(None).item_for(
        "vllm-project/vllm-ascend", 42, as_of=CUTOFF, retrieved_round=1
    )
    cls = getattr(github, "PRBodyObservation")
    with pytest.raises(ValueError, match="body version"):
        cls.from_graphql(
            {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "url": URL,
                            "body": "x",
                            "createdAt": "2026-10-30T09:00:00Z",
                        }
                    }
                }
            },
            captured_at=CAPTURED,
        )


def test_snapshot_before_cutoff_cannot_claim_full_day_state():
    old = observation().model_copy(
        update={"captured_at": datetime(2026, 10, 30, 11, tzinfo=timezone.utc)}
    )
    assert old.item_for("vllm-project/vllm-ascend", 42, as_of=CUTOFF, retrieved_round=1) is None


@pytest.mark.parametrize("payload", [None, [], "not a response", {"data": None}])
def test_malformed_graphql_response_is_a_validation_error(payload):
    with pytest.raises(ValueError, match="body version"):
        github.PRBodyObservation.from_graphql(payload, captured_at=CAPTURED)
