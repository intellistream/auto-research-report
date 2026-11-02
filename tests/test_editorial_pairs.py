"""Machine-readable pairs are preserved without asking Qwen to reclassify them."""

import importlib
import importlib.util

from sage_vllm_daily.editorial.sources import catalog_from_items
from sage_vllm_daily.schemas import EvidenceItem


def pairs(text):
    name = "sage_vllm_daily.editorial.pairs"
    assert importlib.util.find_spec(name), "No deterministic comparison reader"
    mod = importlib.import_module(name)
    cat = catalog_from_items(
        [
            EvidenceItem(
                item_id="s",
                source_type="pr_body",
                locator="https://example.invalid/p",
                text=text,
                retrieved_at="2026-11-02T00:00:00Z",
                retrieved_round=0,
            )
        ]
    )
    return mod.explicit_pairs(cat.blocks)


def test_comparison_row_with_delta_keeps_pair_and_metric_scope():
    result = pairs("Weights/card: 52.4 GiB → 40.1 GiB, -12.3 GiB\nLatency: 3.18s → 3.27s, +2.8%")
    assert len(result) == 2
    assert str(result[0].baseline) == "52.4" and str(result[0].candidate) == "40.1"
    assert result[0].scope == "per_device" and result[1].scope == "unspecified"


def test_ambiguous_rows_and_unit_conversion_need_other_reader():
    assert not pairs(
        "Memory: 5 GiB released on 2 devices\nTime: 5ms → 1s\nM | 5ms → 3ms | 42GiB\nTime: 5/6ms → 3/4ms"
    )


def test_plain_percent_and_commas_are_not_fabricated_pairs():
    assert not pairs("Memory: 1,000 GiB\nSpeed increased 20%\nA: 1,000GiB → 900GiB")


def test_explicit_release_remains_a_delta_when_no_pair_exists():
    from sage_vllm_daily.editorial import pairs as module

    assert hasattr(module, "explicit_metrics"), "Delta rows also need a deterministic reader"
    cat = catalog_from_items(
        [
            EvidenceItem(
                item_id="release",
                source_type="pr_body",
                locator="https://example.invalid/r",
                text="  7.25 GiB/card released from GPU to host",
                retrieved_at="2026-11-02T00:00:00Z",
                retrieved_round=0,
            )
        ]
    )
    result = module.explicit_metrics(cat.blocks)
    assert len(result) == 1 and result[0].kind == "reported_delta"
    assert str(result[0].value) == "7.25" and result[0].scope == "per_device"
    assert "baseline" not in result[0].model_dump()
