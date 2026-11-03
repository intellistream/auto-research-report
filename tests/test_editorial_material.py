"""Preserve limiting evidence while keeping raw tables out of writing calls."""

import importlib

from sage_vllm_daily.editorial.sources import catalog_from_items
from sage_vllm_daily.schemas import EvidenceItem


def test_material_keeps_accuracy_and_limitations_after_other_experiment_selected():
    module = importlib.import_module("sage_vllm_daily.agents.editorial")
    select = getattr(module, "writing_material", None)
    assert select is not None, "Role-preserving material selection is missing"
    item = EvidenceItem(
        item_id="x",
        source_type="pr_body",
        locator="https://example.invalid/x",
        text="## Encoder\n| model | ms |\n|---|---|\n| X | 8 → 4 |\n\n"
        "## Accuracy\nOnly 3 inputs, no generated text compared.\n"
        "## Details\nNot tested: multi-GPU.\n",
        retrieved_at="2026-11-02T00:00:00Z",
        retrieved_round=0,
    )
    catalog = catalog_from_items([item])
    table_ids = {b.source_id for b in catalog.blocks if "|" in b.text}
    selected = select(catalog, excluded_ids=table_ids)
    text = "\n".join(b.text for b in selected)
    assert "Only 3 inputs" in text and "Not tested" in text
    assert "8 → 4" not in text and "| model |" not in text


def test_repeated_source_origins_are_sent_once():
    from sage_vllm_daily.agents import Budget
    from sage_vllm_daily.agents.editorial import EditorialAgent
    from sage_vllm_daily.agents.editorial_claims import ClaimText
    from sage_vllm_daily.agents.harness import HarnessError

    item = EvidenceItem(
        item_id="x",
        source_type="pr_body",
        locator="https://example.invalid/x",
        text="First line\nSecond line",
        retrieved_at="2026-11-02T00:00:00Z",
        retrieved_round=0,
    )
    catalog = catalog_from_items([item])

    class Capture:
        def run_structured(self, role, system, user, schema, budget):
            import json

            self.payload = json.loads(user)
            raise HarnessError("capture")

    harness = Capture()
    editor = EditorialAgent(harness, Budget("x", max_tokens=10000, max_tool_calls=0))
    try:
        editor._call("claim_patch", catalog.blocks, ClaimText)
    except HarnessError:
        pass
    payload = harness.payload
    assert len(payload.get("source_origins", {})) == 1
    for metadata in payload["source_metadata"].values():
        assert metadata["source_type"] == "pr_body"
        assert payload["source_origins"][metadata["origin"]]["locator"] == item.locator
        assert "item_id" not in metadata
