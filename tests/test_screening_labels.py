"""The labelled sample for Issue #49 must stay loadable and self-describing.

This file is small on purpose. It does not assert anything about the model; it guards the
shape of the sample that the evaluation and the reviewers read, so a later edit cannot
quietly drop the basis of a label or invent a fourth verdict.
"""

import json
from pathlib import Path

LABELS = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "quality-cases"
    / "issue38-20261103"
    / "labels.json"
)
VERDICTS = {"relevant", "irrelevant", "uncertain"}


def test_labelled_sample_is_complete_and_unique():
    data = json.loads(LABELS.read_text(encoding="utf-8"))
    items = data["items"]
    keys = {(item["repository"], item["number"]) for item in items}
    assert len(keys) == len(items), "one row per pull request"

    for item in items:
        assert item["label"] in VERDICTS
        assert item["object"].strip() and item["action"].strip()
        assert item["basis"].strip(), f"{item['number']} has no stated basis"

    disputed = {item["number"] for item in items if item["repository"].endswith("/vllm")}
    assert {62966, 61194, 65245, 64312, 64558} <= disputed
    assert any(
        item["repository"].endswith("vllm-ascend") and item["number"] == 20348 for item in items
    )
    labels = {item["label"] for item in items}
    assert labels == VERDICTS, "a sample with one verdict cannot catch a rule change"
