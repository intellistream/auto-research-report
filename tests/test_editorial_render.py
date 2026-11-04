"""Measured conditions and values must survive a weak or incomplete writer."""

import importlib
import importlib.util


def renderer():
    name = "sage_vllm_daily.editorial.render"
    try:
        spec = importlib.util.find_spec(name)
    except ModuleNotFoundError:
        spec = None
    assert spec, "The grounded editorial renderer is not implemented"
    return importlib.import_module(name)


def experiment():
    from sage_vllm_daily.contracts.editorial import ExperimentRecord
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.schemas import EvidenceItem

    item = EvidenceItem(
        item_id="source",
        source_type="pr_body",
        locator="https://example.invalid/pr/7",
        text="GPU Z9, TP3, FP8:\nLatency: 8 ms → 10 ms\nMemory/card: 12 GiB → 6 GiB",
        retrieved_at="2026-11-02T00:00:00Z",
        retrieved_round=0,
    )
    catalog = catalog_from_items([item])
    blocks = catalog.blocks

    def ref(n):
        return {"source_id": blocks[n].source_id, "quote": blocks[n].text}

    record = ExperimentRecord.model_validate(
        {
            "experiment_id": "e",
            "group_id": blocks[1].group_id,
            "evidence": [ref(0)],
            "hardware": {"value": "GPU Z9", "evidence": [ref(0)]},
            "model": None,
            "parallelism": {"value": "TP3", "evidence": [ref(0)]},
            "precision": {"value": "FP8", "evidence": [ref(0)]},
            "workload": None,
            "protocol": None,
            "metrics": [
                {
                    "metric_id": "lat",
                    "name": "Latency",
                    "kind": "comparison",
                    "baseline": "8",
                    "candidate": "10",
                    "unit": "ms",
                    "scope": "unspecified",
                    "evidence": [ref(1)],
                },
                {
                    "metric_id": "mem",
                    "name": "Memory/card",
                    "kind": "comparison",
                    "baseline": "12",
                    "candidate": "6",
                    "unit": "GiB",
                    "scope": "per_device",
                    "evidence": [ref(2)],
                },
            ],
        }
    )
    return record, catalog


def test_render_preserves_conditions_and_signed_tradeoff_without_model():
    render = renderer()
    record, catalog = experiment()
    field, requirements = render.render_experiment(record, catalog)
    assert all(
        s in field.text
        for s in ("作者报告", "GPU Z9", "TP3", "FP8", "8→10 ms", "12→6 GiB", "+25.0%", "-50.0%")
    )
    assert "提速" not in field.text
    assert len(field.source_ids) == 3
    assert any("TP3" in r.required_text for r in requirements)


def test_missing_conditions_cannot_pass_by_adding_citation_ids():
    render = renderer()
    from sage_vllm_daily.contracts.editorial import EditorialDocument, EditorialField
    from sage_vllm_daily.editorial.validation import validate_document

    record, catalog = experiment()
    field, requirements = render.render_experiment(record, catalog)
    document = EditorialDocument(
        revision=1,
        fields={
            "measurement": EditorialField(text="作者报告延迟变慢。", source_ids=field.source_ids)
        },
    )
    result = validate_document(document, requirements, catalog)
    assert not result.structural_pass


def test_delta_and_ratio_never_render_as_invented_pairs():
    render = renderer()
    from sage_vllm_daily.contracts.editorial import ExperimentRecord
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.schemas import EvidenceItem

    item = EvidenceItem(
        item_id="d",
        source_type="pr_body",
        locator="https://example.invalid/d",
        text="GPU X:\nReleased/card: 5 GiB\nSpeed: 1.7x",
        retrieved_at="2026-11-02T00:00:00Z",
        retrieved_round=0,
    )
    cat = catalog_from_items([item])
    b = cat.blocks

    def ref(n):
        return {"source_id": b[n].source_id, "quote": b[n].text}

    rec = ExperimentRecord.model_validate(
        {
            "experiment_id": "delta",
            "group_id": b[1].group_id,
            "evidence": [ref(0)],
            **{
                k: None
                for k in ("hardware", "model", "parallelism", "precision", "workload", "protocol")
            },
            "metrics": [
                {
                    "metric_id": "d",
                    "name": "Released/card",
                    "kind": "reported_delta",
                    "value": "5",
                    "unit": "GiB",
                    "scope": "per_device",
                    "evidence": [ref(1)],
                },
                {
                    "metric_id": "r",
                    "name": "Speed",
                    "kind": "ratio",
                    "value": "1.7",
                    "unit": "x",
                    "scope": "unspecified",
                    "evidence": [ref(2)],
                },
            ],
        }
    )
    field, _ = render.render_experiment(rec, cat)
    assert "→" not in field.text and "变化量" in field.text
    assert "为基线的1.7倍" in field.text and "增加1.7倍" not in field.text


def test_draft_uses_chinese_headline_but_keeps_review_warning():
    from sage_vllm_daily.contracts.editorial import EditorialDocument, EditorialField

    _, catalog = experiment()
    source_id = catalog.blocks[0].source_id
    document = EditorialDocument(
        revision=1,
        fields={
            "headline": EditorialField(text="将查表数据留在主机内存", source_ids=[source_id]),
            "method": EditorialField(text="设备按需读取行。", source_ids=[source_id]),
        },
    )
    text = renderer().render_document("Original PR title", document, catalog)
    assert text.startswith("# 将查表数据留在主机内存\n")
    assert "待语义评阅" in text
    assert "https://example.invalid/pr/7" in text
    assert "GPU Z9, TP3, FP8:" in text
    assert "[^s1]" in text


def test_deterministic_render_preserves_whole_system_scope():
    from sage_vllm_daily.contracts.editorial import ExperimentRecord
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.schemas import EvidenceItem

    item = EvidenceItem(
        item_id="scope",
        source_type="pr_body",
        locator="https://example.invalid/scope",
        text="GPU X:\nMemory whole system: 12 GiB → 6 GiB\nSpeed whole system: 1.7x",
        retrieved_at="2026-11-02T00:00:00Z",
        retrieved_round=0,
    )
    catalog = catalog_from_items([item])
    refs = [{"source_id": b.source_id, "quote": b.text} for b in catalog.blocks]
    record = ExperimentRecord.model_validate(
        {
            "experiment_id": "scope",
            "group_id": catalog.blocks[1].group_id,
            "evidence": [refs[0]],
            **{
                k: None
                for k in ("hardware", "model", "parallelism", "precision", "workload", "protocol")
            },
            "metrics": [
                {
                    "metric_id": "m",
                    "name": "Memory",
                    "kind": "comparison",
                    "baseline": "12",
                    "candidate": "6",
                    "unit": "GiB",
                    "scope": "whole_system",
                    "evidence": [refs[1]],
                },
                {
                    "metric_id": "r",
                    "name": "Speed",
                    "kind": "ratio",
                    "value": "1.7",
                    "unit": "x",
                    "scope": "whole_system",
                    "evidence": [refs[2]],
                },
            ],
        }
    )
    field, _ = renderer().render_experiment(record, catalog)
    assert field.text.count("整机") == 2
