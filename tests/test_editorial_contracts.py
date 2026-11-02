import importlib
import json
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from sage_vllm_daily.schemas import EvidenceItem


@pytest.fixture
def api():
    name = "sage_vllm_daily.contracts.editorial"
    assert importlib.util.find_spec(name), "editorial contracts are not implemented"
    return importlib.import_module(name)


def test_editorial_contract_module_exists():
    assert importlib.util.find_spec("sage_vllm_daily.contracts.editorial"), (
        "editorial contracts are not implemented"
    )


def source_item(text, item_id="body"):
    return EvidenceItem(
        item_id=item_id,
        source_type="pr_body",
        locator="https://example.test/pr/7",
        text=text,
        retrieved_at="2026-11-02T00:00:00Z",
        retrieved_round=0,
    )


@pytest.fixture
def catalog(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items

    return catalog_from_items(
        [
            source_item(
                "# Results\nOrion X7, TP6, FP16:\n"
                "- Independent cold start, 2 warmups + 7 runs\n"
                "- Memory/card: 52.4 GiB → 29.1 GiB\n"
                "- Latency: 3.18s → 3.32s\n"
                "Orion X9, TP3:\n14.6 GiB/card released\nv0.2\n"
            )
        ]
    )


def ref(block, quote=None):
    return {"source_id": block.source_id, "quote": quote or block.text}


def record_data(catalog):
    blocks = catalog.blocks
    heading = next(b for b in blocks if "TP6" in b.text)
    memory = next(b for b in blocks if "52.4" in b.text)
    protocol = next(b for b in blocks if "warmups" in b.text)
    return {
        "experiment_id": "run-x7",
        "group_id": heading.group_id,
        "evidence": [ref(heading), ref(protocol)],
        "hardware": {"value": "Orion X7", "evidence": [ref(heading)]},
        "parallelism": {"value": "TP6", "evidence": [ref(heading)]},
        "precision": {"value": "FP16", "evidence": [ref(heading)]},
        "protocol": {"value": protocol.text, "evidence": [ref(protocol)]},
        "model": None,
        "workload": None,
        "metrics": [
            {
                "kind": "comparison",
                "metric_id": "memory",
                "name": "Memory",
                "unit": "GiB",
                "scope": "per_device",
                "baseline": "52.4",
                "candidate": Decimal("29.1"),
                "evidence": [ref(memory)],
            }
        ],
    }


def test_catalog_preserves_exact_lines_and_group_boundaries(api, catalog):
    from sage_vllm_daily.editorial.sources import catalog_from_items

    assert catalog == catalog_from_items(
        [
            source_item(
                "# Results\nOrion X7, TP6, FP16:\n"
                "- Independent cold start, 2 warmups + 7 runs\n"
                "- Memory/card: 52.4 GiB → 29.1 GiB\n"
                "- Latency: 3.18s → 3.32s\n"
                "Orion X9, TP3:\n14.6 GiB/card released\nv0.2\n"
            )
        ]
    )
    x7 = next(b for b in catalog.blocks if "TP6" in b.text)
    x9 = next(b for b in catalog.blocks if "TP3" in b.text)
    assert x7.group_id != x9.group_id
    memory = next(b for b in catalog.blocks if "52.4" in b.text)
    assert memory.group_id == x7.group_id
    assert memory.line_start == memory.line_end == 4
    assert x7.source_id in memory.ancestry
    assert catalog.by_id()[memory.source_id].text == "- Memory/card: 52.4 GiB → 29.1 GiB"


def test_bold_section_leads_separate_groups(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items

    cat = catalog_from_items(
        [source_item("**Encoder.**\n| M | ms |\n| Q | 31 |\n**Serving.** next\n| Q | 42 |")]
    )
    assert cat.blocks[2].group_id != cat.blocks[-1].group_id


def test_valid_source_bound_experiment_still_needs_semantic_review(api, catalog):
    from sage_vllm_daily.editorial.validation import validate_experiment

    record = api.ExperimentRecord.model_validate(record_data(catalog))
    result = validate_experiment(record, catalog)
    assert result.structural_pass
    assert result.semantic_status == "needs_semantic_review"
    assert record.metrics[0].baseline == Decimal("52.4")


@pytest.mark.parametrize("value", ["NaN", "Infinity", Decimal("-Infinity"), float("nan")])
def test_numeric_nonfinite_rejected(api, catalog, value):
    data = record_data(catalog)
    data["metrics"][0]["baseline"] = value
    with pytest.raises(ValidationError):
        api.ExperimentRecord.model_validate(data)


def test_explicit_nullable_conditions_are_required(api, catalog):
    data = record_data(catalog)
    del data["workload"]
    with pytest.raises(ValidationError):
        api.ExperimentRecord.model_validate(data)


def test_reported_delta_cannot_invent_baseline(api, catalog):
    metric = record_data(catalog)["metrics"][0]
    metric.update(kind="reported_delta", value="14.6")
    with pytest.raises(ValidationError):
        api.ExperimentRecord.model_validate({**record_data(catalog), "metrics": [metric]})


@pytest.mark.parametrize(
    "failure",
    ["cross_group", "wrong_unit", "wrong_scope", "missing_number", "fake_quote", "reversed_pair"],
)
def test_metric_evidence_is_local(api, catalog, failure):
    from sage_vllm_daily.editorial.validation import validate_experiment

    data = record_data(catalog)
    metric = data["metrics"][0]
    if failure == "cross_group":
        metric["evidence"] = [ref(next(b for b in catalog.blocks if "released" in b.text))]
    elif failure == "wrong_unit":
        metric["unit"] = "MiB"
    elif failure == "wrong_scope":
        metric["scope"] = "whole_system"
    elif failure == "missing_number":
        metric["candidate"] = "0"
    elif failure == "fake_quote":
        metric["evidence"][0]["quote"] = "Memory/card: 52.4 GiB → 0 GiB"
    else:
        metric["baseline"], metric["candidate"] = metric["candidate"], metric["baseline"]
    assert not validate_experiment(
        api.ExperimentRecord.model_validate(data), catalog
    ).structural_pass


def test_group_context_cannot_supply_metric_scope(api, catalog):
    from sage_vllm_daily.editorial.validation import validate_experiment

    data = record_data(catalog)
    latency = next(b for b in catalog.blocks if "3.18s" in b.text)
    data["metrics"] = [
        {
            "kind": "comparison",
            "metric_id": "latency",
            "name": "Latency",
            "unit": "s",
            "scope": "per_device",
            "baseline": "3.18",
            "candidate": "3.32",
            "evidence": [ref(latency)],
        }
    ]
    assert not validate_experiment(
        api.ExperimentRecord.model_validate(data), catalog
    ).structural_pass
    data["metrics"][0]["scope"] = "unspecified"
    assert validate_experiment(api.ExperimentRecord.model_validate(data), catalog).structural_pass


def test_condition_value_must_appear_in_its_own_source(api, catalog):
    from sage_vllm_daily.editorial.validation import validate_experiment

    data = record_data(catalog)
    data["hardware"]["value"] = "Orion X9"
    assert not validate_experiment(
        api.ExperimentRecord.model_validate(data), catalog
    ).structural_pass


def test_saved_a7_effect_omits_required_conditions_despite_metric_citations(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_document

    root = Path(__file__).resolve().parents[1]
    saved = json.loads(
        (root / "docs/quality-cases/a7-auto-20370/records/bounded-entry-assisted.json").read_text(
            encoding="utf-8"
        )
    )
    cat = catalog_from_items([source_item("Ascend 910 (A3), TP8, BF16:")])
    text = " ".join(p["text"] for p in saved["result"]["effect_parts"]["measurement"])
    requirement = api.CoverageRequirement(
        requirement_id="conditions",
        target_field="effect",
        description="preserve representative conditions",
        evidence=[ref(cat.blocks[0])],
        required_text=["TP8", "BF16"],
    )
    document = api.EditorialDocument(
        revision=0,
        fields={"effect": api.EditorialField(text=text, source_ids=[cat.blocks[0].source_id])},
    )
    result = validate_document(document, [requirement], cat)
    assert not result.structural_pass
    assert result.issues[0].code == "missing_coverage"


def test_numeric_binding_rejects_truncated_item(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    item = source_item("Chip Z, TP2:\nMemory/card: 19 GiB → 12 GiB")
    item.truncated = True
    cat = catalog_from_items([item])
    data = dict(
        experiment_id="x",
        group_id=cat.blocks[0].group_id,
        evidence=[ref(cat.blocks[0])],
        hardware=None,
        model=None,
        parallelism=None,
        precision=None,
        workload=None,
        protocol=None,
        metrics=[
            dict(
                kind="comparison",
                metric_id="mem",
                name="Memory",
                unit="GiB",
                scope="per_device",
                baseline="19",
                candidate="12",
                evidence=[ref(cat.blocks[1])],
            )
        ],
    )
    assert not validate_experiment(api.ExperimentRecord.model_validate(data), cat).structural_pass


def test_adding_unrelated_metric_row_does_not_lend_scope(api, catalog):
    from sage_vllm_daily.editorial.validation import validate_experiment

    data = record_data(catalog)
    latency = next(b for b in catalog.blocks if "3.18s" in b.text)
    memory = next(b for b in catalog.blocks if "52.4" in b.text)
    data["metrics"] = [
        {
            "kind": "comparison",
            "metric_id": "latency",
            "name": "Latency",
            "unit": "s",
            "scope": "per_device",
            "baseline": "3.18",
            "candidate": "3.32",
            "evidence": [ref(latency), ref(memory)],
        }
    ]
    assert not validate_experiment(
        api.ExperimentRecord.model_validate(data), catalog
    ).structural_pass


def test_table_header_can_supply_unit_for_its_actual_column(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items(
        [
            source_item(
                "## Chip Z\n| Test | Before (ms) | After (ms) |\n| --- | --- | --- |\n| lookup | 34 | 21 |"
            )
        ]
    )
    data = dict(
        experiment_id="x",
        group_id=cat.blocks[0].group_id,
        evidence=[ref(cat.blocks[0])],
        hardware=None,
        model=None,
        parallelism=None,
        precision=None,
        workload=None,
        protocol=None,
        metrics=[
            dict(
                kind="comparison",
                metric_id="time",
                name="lookup",
                unit="ms",
                scope="unspecified",
                baseline="34",
                candidate="21",
                evidence=[ref(cat.blocks[1]), ref(cat.blocks[3])],
            )
        ],
    )
    assert validate_experiment(api.ExperimentRecord.model_validate(data), cat).structural_pass


def test_unit_cannot_be_borrowed_from_other_metric(api, catalog):
    from sage_vllm_daily.editorial.validation import validate_experiment

    data = record_data(catalog)
    latency = next(b for b in catalog.blocks if "3.18s" in b.text)
    data["metrics"][0]["unit"] = "s"
    data["metrics"][0]["evidence"].append(ref(latency))
    assert not validate_experiment(
        api.ExperimentRecord.model_validate(data), catalog
    ).structural_pass


def test_ambiguous_multi_value_table_row_is_rejected(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items(
        [
            source_item(
                "## Models\n| Model | A (ms) | B (ms) | C (ms) |\n| --- | --- | --- | --- |\n| M | 15 | 23 | 18 |"
            )
        ]
    )
    record = api.ExperimentRecord(
        experiment_id="x",
        group_id=cat.blocks[0].group_id,
        evidence=[ref(cat.blocks[0])],
        hardware=None,
        model=None,
        parallelism=None,
        precision=None,
        workload=None,
        protocol=None,
        metrics=[
            dict(
                kind="comparison",
                metric_id="m",
                name="M",
                unit="ms",
                scope="unspecified",
                baseline="15",
                candidate="23",
                evidence=[ref(cat.blocks[1]), ref(cat.blocks[3])],
            )
        ],
    )
    assert not validate_experiment(record, cat).structural_pass


def test_arrow_pair_cannot_be_reinterpreted_as_candidate_and_delta(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items([source_item("## Run Z\nMemory/card: 52.4 GiB → 29.1 GiB, -23.3 GiB")])
    record = api.ExperimentRecord(
        experiment_id="x",
        group_id=cat.blocks[0].group_id,
        evidence=[ref(cat.blocks[0])],
        hardware=None,
        model=None,
        parallelism=None,
        precision=None,
        workload=None,
        protocol=None,
        metrics=[
            dict(
                kind="comparison",
                metric_id="m",
                name="Memory",
                unit="GiB",
                scope="per_device",
                baseline="29.1",
                candidate="-23.3",
                evidence=[ref(cat.blocks[1])],
            )
        ],
    )
    assert not validate_experiment(record, cat).structural_pass


@pytest.mark.parametrize(
    "kind, line, value, unit",
    [
        ("reported_delta", "Memory/card: 14.6 GiB released", "14.6", "GiB"),
        ("absolute", "Throughput: 280 tok/s", "280", "tok/s"),
        ("ratio", "Speed: 1.7x", "1.7", "x"),
    ],
)
def test_single_observation_metric_types(api, kind, line, value, unit):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items([source_item("## Run Z\n" + line)])
    record = api.ExperimentRecord(
        experiment_id="x",
        group_id=cat.blocks[0].group_id,
        evidence=[ref(cat.blocks[0])],
        hardware=None,
        model=None,
        parallelism=None,
        precision=None,
        workload=None,
        protocol=None,
        metrics=[
            dict(
                kind=kind,
                metric_id="m",
                name=line.split(":", 1)[0],
                unit=unit,
                scope="per_device" if kind == "reported_delta" else "unspecified",
                value=value,
                evidence=[ref(cat.blocks[1])],
            )
        ],
    )
    assert validate_experiment(record, cat).structural_pass


def test_unknown_reference_reusing_real_quote_is_reported_not_crashed(api, catalog):
    from sage_vllm_daily.editorial.validation import validate_experiment

    data = record_data(catalog)
    data["metrics"][0]["evidence"].append(
        {"source_id": "unknown", "quote": data["metrics"][0]["evidence"][0]["quote"]}
    )
    assert not validate_experiment(
        api.ExperimentRecord.model_validate(data), catalog
    ).structural_pass


def test_catalog_deduplicates_items_but_rejects_identity_collision(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items

    item = source_item("## Run Z\nObserved: 2ms")
    assert catalog_from_items([item, item]) == catalog_from_items([item])
    with pytest.raises(ValueError, match="conflicting"):
        catalog_from_items([item, source_item("different text")])


def test_single_line_code_is_not_a_section_heading(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items

    catalog = catalog_from_items(
        [source_item("## mechanism\n```python\nelse:\n    pass\n```\n## tests")]
    )
    assert catalog.blocks[2].group_id == catalog.blocks[0].group_id
    assert catalog.blocks[-1].group_id != catalog.blocks[0].group_id


@pytest.mark.parametrize("unit", ["s", "tok"])
def test_compound_unit_cannot_be_truncated_to_a_component(api, unit):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items([source_item("## Run Z\nThroughput: 280 tok/s")])
    record = api.ExperimentRecord(
        experiment_id="x",
        group_id=cat.blocks[0].group_id,
        evidence=[ref(cat.blocks[0])],
        hardware=None,
        model=None,
        parallelism=None,
        precision=None,
        workload=None,
        protocol=None,
        metrics=[
            dict(
                kind="absolute",
                metric_id="m",
                name="Throughput",
                unit=unit,
                scope="unspecified",
                value="280",
                evidence=[ref(cat.blocks[1])],
            )
        ],
    )
    assert not validate_experiment(record, cat).structural_pass


def comparison_record(api, catalog, baseline, candidate, unit, scope="unspecified"):
    return api.ExperimentRecord(
        experiment_id="run",
        group_id=catalog.blocks[0].group_id,
        evidence=[ref(catalog.blocks[0])],
        hardware=None,
        model=None,
        parallelism=None,
        precision=None,
        workload=None,
        protocol=None,
        metrics=[
            dict(
                kind="comparison",
                metric_id="measure",
                name=(
                    catalog.blocks[-1].text.strip().strip("|").split("|")[0].strip()
                    if "|" in catalog.blocks[-1].text
                    else catalog.blocks[-1].text.split(":", 1)[0]
                ),
                unit=unit,
                scope=scope,
                baseline=baseline,
                candidate=candidate,
                evidence=[ref(block) for block in catalog.blocks[1:]],
            )
        ],
    )


@pytest.mark.parametrize(
    "columns, unit, scope",
    [
        ("Before (ms) | After (s)", "ms", "unspecified"),
        ("Before (GiB/card) | After (GiB whole system)", "GiB", "per_device"),
        ("Before (GiB/card) | After (GiB whole system)", "GiB", "unspecified"),
    ],
)
def test_each_table_column_must_bind_its_own_unit_and_scope(api, columns, unit, scope):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items(
        [source_item(f"## Run\n| Test | {columns} |\n| --- | --- | --- |\n| M | 15 | 23 |")]
    )
    assert not validate_experiment(
        comparison_record(api, cat, "15", "23", unit, scope), cat
    ).structural_pass


@pytest.mark.parametrize(
    "line, baseline, candidate",
    [
        ("14.6 GiB released on 2 devices", "14.6", "2"),
        ("Memory: 1,000 GiB released", "1", "0"),
        ("Memory: 1,000 GiB → 900 GiB", "0", "900"),
    ],
)
def test_prose_pairs_need_explicit_comparator_and_unambiguous_number_format(
    api, line, baseline, candidate
):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items([source_item("## Run\n" + line)])
    assert not validate_experiment(
        comparison_record(api, cat, baseline, candidate, "GiB"), cat
    ).structural_pass


def test_table_without_outer_pipes_cannot_use_prose_comparison_path(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items(
        [
            source_item(
                "## Run\nModel | Latency (ms) | Throughput (tok/s)\n--- | --- | ---\nM | 15ms -> 23ms | 18 tok/s"
            )
        ]
    )
    assert not validate_experiment(
        comparison_record(api, cat, "15", "23", "tok/s"), cat
    ).structural_pass


def test_plain_bold_experiment_heading_separates_source_groups(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items

    cat = catalog_from_items(
        [source_item("**Orion X7**\nMemory: 5 GiB → 4 GiB\n**Orion X9**\nMemory: 2 GiB → 1 GiB")]
    )
    assert cat.blocks[0].group_id == cat.blocks[1].group_id
    assert cat.blocks[2].group_id == cat.blocks[3].group_id
    assert cat.blocks[0].group_id != cat.blocks[2].group_id


def test_bold_heading_with_external_colon_separates_source_groups(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items

    cat = catalog_from_items(
        [source_item("**Orion X7**:\nMemory: 5 GiB → 4 GiB\n**Orion X9**:\nMemory: 2 GiB → 1 GiB")]
    )
    assert cat.blocks[0].group_id != cat.blocks[2].group_id


def test_table_row_label_can_supply_shared_metric_unit_and_scope(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items(
        [
            source_item(
                "## Run\n| Test | Before | After |\n| --- | --- | --- |\n| Memory (GiB/card) | 15 | 23 |"
            )
        ]
    )
    record = comparison_record(api, cat, "15", "23", "GiB", "per_device")
    record.metrics[0].name = "Memory"
    assert validate_experiment(record, cat).structural_pass


@pytest.mark.parametrize("unit", ["ms", "s"])
def test_numeric_cell_explicit_unit_conflicting_with_header_is_rejected(api, unit):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items(
        [
            source_item(
                "## Run\n| Test | Before (ms) | After (ms) |\n| --- | --- | --- |\n| Time | 15 s | 23 s |"
            )
        ]
    )
    assert not validate_experiment(
        comparison_record(api, cat, "15", "23", unit), cat
    ).structural_pass


def test_unicode_minus_cannot_be_read_as_a_positive_observation(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items([source_item("## Run\nTime: −5 ms → −3 ms")])
    assert not validate_experiment(comparison_record(api, cat, "5", "3", "ms"), cat).structural_pass
    assert validate_experiment(comparison_record(api, cat, "-5", "-3", "ms"), cat).structural_pass


def test_shared_row_label_units_must_be_present_in_the_actual_quote(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items(
        [
            source_item(
                "## Run\n| Test | Before | After |\n| --- | --- | --- |\n| Memory (GiB/card) | 15 | 23 |"
            )
        ]
    )
    record = comparison_record(api, cat, "15", "23", "GiB", "per_device")
    record.metrics[0].name = "Memory"
    record.metrics[0].evidence[-1].quote = "15 | 23"
    assert not validate_experiment(record, cat).structural_pass


def test_cropped_quote_cannot_hide_conflicting_full_row_unit(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items(
        [
            source_item(
                "## Run\n| Test | Before (ms) | After (ms) |\n| --- | --- | --- |\n| Time (s) | 15 | 23 |"
            )
        ]
    )
    record = comparison_record(api, cat, "15", "23", "ms")
    record.metrics[0].name = "Time"
    record.metrics[0].evidence[-1].quote = "15 | 23"
    assert not validate_experiment(record, cat).structural_pass


def test_unicode_minus_table_cells_keep_sign_without_inventing_unit(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items(
        [
            source_item(
                "## Run\n| Test | Before (ms) | After (ms) |\n| --- | --- | --- |\n| Time | −5 | −3 |"
            )
        ]
    )
    record = comparison_record(api, cat, "-5", "-3", "ms")
    assert validate_experiment(record, cat).structural_pass


@pytest.mark.parametrize(
    "table",
    [
        "| Test | Before (ms) | After (ms) |\n| --- | --- | --- |\n| Time | 15 | 23 |\n\n| Memory | 52 | 29 |",
        "| Test | Before (ms) | After (ms) |\n| --- | --- |\n| Memory | 52 | 29 |",
    ],
)
def test_table_header_requires_contiguous_rows_and_matching_separator_columns(api, table):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items([source_item("## Run\n" + table)])
    assert not validate_experiment(
        comparison_record(api, cat, "52", "29", "ms"), cat
    ).structural_pass


def test_cropped_quote_cannot_hide_conflicting_full_row_scope(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items(
        [
            source_item(
                "## Run\n| Test | Before (GiB whole system) | After (GiB whole system) |\n| --- | --- | --- |\n| Memory (GiB/card) | 15 | 23 |"
            )
        ]
    )
    record = comparison_record(api, cat, "15", "23", "GiB", "whole_system")
    record.metrics[0].name = "Memory"
    record.metrics[0].evidence[-1].quote = "15 | 23"
    assert not validate_experiment(record, cat).structural_pass


@pytest.mark.parametrize(
    "line",
    [
        "Latency (ms): 5 ms -> 3 s",
        "Latency: 5 ms -> 3 s (p95 = 4 ms)",
    ],
)
def test_prose_comparison_unit_must_agree_with_each_actual_value(api, line):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items([source_item("## Run\n" + line)])
    assert not validate_experiment(comparison_record(api, cat, "5", "3", "ms"), cat).structural_pass


@pytest.mark.parametrize("table", [False, True])
def test_explicit_metric_scope_cannot_be_dropped_to_unspecified(api, table):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    source = (
        "| Test | Before (ms/card) | After (ms/card) |\n| --- | --- | --- |\n| Time | 5 | 3 |"
        if table
        else "Latency: 5 ms/card -> 3 ms/card"
    )
    cat = catalog_from_items([source_item("## Run\n" + source)])
    assert not validate_experiment(comparison_record(api, cat, "5", "3", "ms"), cat).structural_pass
    assert validate_experiment(
        comparison_record(api, cat, "5", "3", "ms", "per_device"), cat
    ).structural_pass


def test_prose_quote_cannot_borrow_unit_from_omitted_prefix(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items([source_item("## Run\nLatency (ms): 5 -> 3")])
    record = comparison_record(api, cat, "5", "3", "ms")
    assert validate_experiment(record, cat).structural_pass
    record.metrics[0].evidence[0].quote = "5 -> 3"
    assert not validate_experiment(record, cat).structural_pass


def test_absolute_metric_cannot_borrow_conflicting_prefix_unit(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items([source_item("## Run\nLatency (ms): 3 s")])
    record = comparison_record(api, cat, "5", "3", "ms")
    data = record.model_dump()
    data["metrics"] = [
        {
            "kind": "absolute",
            "metric_id": "measure",
            "name": "Latency",
            "unit": "ms",
            "scope": "unspecified",
            "value": "3",
            "evidence": [ref(cat.blocks[1])],
        }
    ]
    assert not validate_experiment(api.ExperimentRecord.model_validate(data), cat).structural_pass


def test_parenthesized_prose_value_unit_cannot_be_hidden_by_prefix_unit(api):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items([source_item("## Run\nLatency (ms): 5 (s) -> 3 (s)")])
    assert not validate_experiment(comparison_record(api, cat, "5", "3", "ms"), cat).structural_pass


@pytest.mark.parametrize(
    "suffix", ["(whole system)", ", whole system", "; measured for whole system"]
)
def test_trailing_prose_scope_conflict_cannot_be_hidden_by_context_trimming(api, suffix):
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_experiment

    cat = catalog_from_items([source_item("## Run\nMemory per card: 5 GiB -> 3 GiB " + suffix)])
    assert not validate_experiment(
        comparison_record(api, cat, "5", "3", "GiB", "per_device"), cat
    ).structural_pass
