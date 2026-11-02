"""Source inventory and closed configuration-grammar regression tests."""

import importlib
import json
from pathlib import Path

import pytest
from test_editorial_contracts import source_item

from sage_vllm_daily.contracts.editorial import (
    CoverageRequirement,
    EditorialDocument,
    EditorialField,
    ExperimentRecord,
    SourceCatalog,
    SourceRef,
)
from sage_vllm_daily.editorial.cli import read_packet
from sage_vllm_daily.editorial.sources import catalog_from_items
from sage_vllm_daily.editorial.validation import validate_document, validate_experiment

CASES = Path(__file__).resolve().parents[1] / "docs/quality-cases/editorial-contracts-20261102"


def facts_api():
    assert importlib.util.find_spec("sage_vllm_daily.editorial.facts"), "source inventory missing"
    return importlib.import_module("sage_vllm_daily.editorial.facts")


def fixture_catalog(case):
    packet = read_packet(json.loads((CASES / f"{case}-input.json").read_text(encoding="utf-8")))
    return catalog_from_items(packet.evidence_items)


def a7_record():
    raw = json.loads((CASES / "a7-final/result.json").read_text(encoding="utf-8"))
    return SourceCatalog.model_validate(raw["catalog"]), ExperimentRecord.model_validate(
        raw["experiments"][0]
    )


@pytest.mark.parametrize(
    "text,valid",
    [
        ("要求 DP=1、PP=1、PCP=1、DCP=1。", True),
        ("Requires DP = PP = PCP = DCP = 1.", True),
        ("不要求 DP=PP=PCP=DCP=1。", False),
        ("DP=PP=PCP=DCP=1 is not required.", False),
        ("不支持 DP=PP=PCP=DCP=1。", False),
        ("DP=0，同时要求 DP=PP=PCP=DCP=1。", False),
        ("DP=1、PP=1、PCP=1。", False),
    ],
)
def test_configuration_coverage_uses_positive_consistent_equations(text, valid):
    cat = catalog_from_items([source_item("Requires DP=PP=PCP=DCP=1.")])
    block = cat.blocks[0]
    req = CoverageRequirement(
        requirement_id="parallel",
        target_field="scope",
        description="config",
        evidence=[SourceRef(source_id=block.source_id, quote=block.text)],
        required_text=["DP=PP=PCP=DCP=1"],
    )
    doc = EditorialDocument(
        revision=0, fields={"scope": EditorialField(text=text, source_ids=[block.source_id])}
    )
    assert validate_document(doc, [req], cat).structural_pass is valid


def test_source_protocol_cannot_silently_remain_null():
    cat, record = a7_record()
    assert record.protocol is None
    assert any(
        i.code == "reported_condition_missing" for i in validate_experiment(record, cat).issues
    )


def test_measurement_label_is_not_a_protocol_and_split_protocol_renders():
    from sage_vllm_daily.editorial.render import render_experiment

    cat = catalog_from_items(
        [
            source_item(
                "## Device\nIndependent cold start.\n2 warmups + 7 runs.\nSteady-state latency: 12 ms → 9 ms"
            )
        ]
    )
    inventory = facts_api().build_inventory(cat)
    assert len([f for f in inventory.facts if f.role == "performance_protocol"]) == 2
    record = facts_api().enrich_experiment(
        simple_record(cat, name="Steady-state latency"), cat, inventory
    )
    assert validate_experiment(record, cat).structural_pass
    field, required = render_experiment(record, cat)
    doc = EditorialDocument(revision=0, fields={"measurement": field})
    assert validate_document(doc, required, cat).structural_pass


@pytest.mark.parametrize("value", ["Latency: 12 ms → 9 ms", "7 runs"])
def test_nonempty_protocol_cannot_bypass_source_inventory(value):
    from sage_vllm_daily.contracts.editorial import BoundText

    cat = catalog_from_items(
        [
            source_item(
                "## Device\nIndependent cold start, 2 warmups + 7 runs.\nLatency: 12 ms → 9 ms"
            )
        ]
    )
    record = simple_record(cat)
    block = next(b for b in cat.blocks if value in b.text)
    record.protocol = BoundText(
        value=value, evidence=[SourceRef(source_id=block.source_id, quote=block.text)]
    )
    assert not validate_experiment(record, cat).structural_pass
    enriched = facts_api().enrich_experiment(record, cat, facts_api().build_inventory(cat))
    assert enriched.protocol.value == "Independent cold start, 2 warmups + 7 runs."
    assert validate_experiment(enriched, cat).structural_pass


def test_wrong_metric_name_is_rejected_without_relying_on_known_fixture_labels():
    cat = catalog_from_items([source_item("## Experiment\nWidget scratch memory: 17 GiB → 9 GiB")])
    record = simple_record(cat, "Widget scratch memory", "GiB", "17", "9")
    assert validate_experiment(record, cat).structural_pass
    record.metrics[0].name = "Request throughput"
    assert any(i.code == "metric_name_unbound" for i in validate_experiment(record, cat).issues)


def simple_record(cat, name="Latency", unit="ms", before="12", after="9"):
    row = cat.blocks[-1]
    return ExperimentRecord(
        experiment_id="x",
        group_id=row.group_id,
        evidence=[SourceRef(source_id=row.source_id, quote=row.text)],
        **{
            k: None
            for k in ("hardware", "model", "parallelism", "precision", "workload", "protocol")
        },
        metrics=[
            dict(
                kind="comparison",
                metric_id="m",
                name=name,
                unit=unit,
                scope="unspecified",
                baseline=before,
                candidate=after,
                evidence=[dict(source_id=row.source_id, quote=row.text)],
            )
        ],
    )


def test_metric_name_can_bind_to_actual_column_headers():
    cat = catalog_from_items(
        [
            source_item(
                "## Experiment\n| Scenario | Before Latency (ms) | After Latency (ms) |\n|---|---|---|\n| batch=2 | 12 | 9 |"
            )
        ]
    )
    record = simple_record(cat)
    record.metrics[0].evidence.append(
        SourceRef(source_id=cat.blocks[1].source_id, quote=cat.blocks[1].text)
    )
    assert validate_experiment(record, cat).structural_pass
    record.metrics[0].name = "Throughput"
    assert not validate_experiment(record, cat).structural_pass


def test_inventory_enriches_reported_protocol_but_never_uses_correctness_as_workload():
    api = facts_api()
    cat, record = a7_record()
    inventory = api.build_inventory(cat)
    enriched = api.enrich_experiment(record, cat, inventory)
    assert "independent cold start" in enriched.protocol.value
    assert "1 warmup + 5 steady-state" in enriched.protocol.value
    assert enriched.workload is None
    assert validate_experiment(enriched, cat).structural_pass
    assert {test.test_kind for test in inventory.tests} >= {"UT", "E2E"}
    e2e = next(test for test in inventory.tests if test.test_kind == "E2E")
    assert "3 prompts" in e2e.raw_text
    assert e2e.scope and "3 prompts" in e2e.scope
    assert e2e.reference is None
    assert all(f.status == "reported" and f.evidence for f in inventory.facts + inventory.tests)


def test_transfer_preserves_test_references_limits_and_roles_outside_selected_group():
    api = facts_api()
    cat = fixture_catalog("transfer")
    inventory = api.build_inventory(cat)
    accuracy = next(t for t in inventory.tests if t.test_kind == "accuracy")
    assert "FP32 per-image reference" in accuracy.reference
    assert "did not compare generated text" in " ".join(accuracy.limitations)
    assert "small sample" in " ".join(accuracy.limitations)
    scope = api.facts_for_field(inventory, "scope")
    assert any("Not tested" in fact.raw_text for fact in scope)
    assert any("Scope." in fact.raw_text for fact in scope)
    retained = api.material_source_ids(inventory)
    assert accuracy.evidence[0].source_id in retained
    assert all(not f.raw_text.lstrip().startswith("|") for f in inventory.facts + inventory.tests)
    assert not any("pytest tests/" in t.raw_text for t in inventory.tests)


def test_inventory_distinguishes_no_identified_protocol_from_source_not_reporting():
    inventory = facts_api().build_inventory(
        catalog_from_items([source_item("Unclassified prose.")])
    )
    assert inventory.category_status["performance_protocol"] == "not_identified"
    assert inventory.scanned_source_ids


def test_performance_prompts_do_not_create_correctness_coverage_requirements():
    from sage_vllm_daily.editorial.requirements import prose_requirements

    cat = catalog_from_items(
        [
            source_item(
                "## Performance\nBenchmark workload: 100 prompts, batch size 1.\nLatency: 12 ms → 9 ms"
            )
        ]
    )
    assert not facts_api().build_inventory(cat).tests
    assert not any(r.target_field == "validation" for r in prose_requirements(cat))
    correctness = catalog_from_items([source_item("## Correctness\nE2E: 7 prompts verified")])
    assert any(r.target_field == "validation" for r in prose_requirements(correctness))


def test_default_configuration_has_the_same_inventory_and_coverage_role():
    from sage_vllm_daily.editorial.assembly import render_inventory
    from sage_vllm_daily.editorial.requirements import prose_requirements

    cat = catalog_from_items([source_item("Default precision: BF16")])
    fields = render_inventory(facts_api().build_inventory(cat), cat)
    assert "Default precision: BF16" in fields["scope"].text
    doc = EditorialDocument(revision=0, fields=fields)
    assert validate_document(doc, prose_requirements(cat), cat).structural_pass


def test_only_proved_ancestor_protocol_can_be_inherited():
    api = facts_api()
    cat = catalog_from_items(
        [
            source_item(
                "## Evaluation\nIndependent cold start, 2 warmups + 7 runs.\n### Device A\nLatency: 12 ms → 9 ms"
            )
        ]
    )
    record = simple_record(cat)
    assert not validate_experiment(record, cat).structural_pass
    enriched = api.enrich_experiment(record, cat, api.build_inventory(cat))
    assert enriched.protocol and "2 warmups" in enriched.protocol.value
    assert validate_experiment(enriched, cat).structural_pass
    sibling = catalog_from_items(
        [
            source_item(
                "## Device A\nIndependent cold start, 2 warmups + 7 runs.\n## Device B\nLatency: 12 ms → 9 ms"
            )
        ]
    )
    assert (
        api.enrich_experiment(
            simple_record(sibling), sibling, api.build_inventory(sibling)
        ).protocol
        is None
    )


def test_fences_tables_and_truncated_summaries_do_not_create_reported_facts():
    api = facts_api()
    cat = catalog_from_items(
        [
            source_item(
                "```text\nRequires DP=1\nUT: 99 passed\n```\n| UT | 99 passed |\nKnown unsupported: multi-GPU."
            )
        ]
    )
    inventory = api.build_inventory(cat)
    assert not inventory.tests
    assert len(api.facts_for_field(inventory, "scope")) == 1
    assert "unsupported" in inventory.facts[0].raw_text
    assert inventory.excluded_source_ids


def test_explicit_release_action_can_name_a_delta_but_cannot_lend_throughput_name():
    from sage_vllm_daily.editorial.pairs import explicit_metrics

    cat = catalog_from_items([source_item("## Device\n7.25 GiB/card released from GPU to host")])
    record = simple_record(cat)
    record.metrics = explicit_metrics(cat.blocks)
    assert validate_experiment(record, cat).structural_pass
    record.metrics[0].name = "Throughput"
    assert not validate_experiment(record, cat).structural_pass


def test_performance_workload_cannot_be_filled_with_ut_or_e2e_results():
    from sage_vllm_daily.contracts.editorial import BoundText

    cat = catalog_from_items(
        [source_item("## Device\nUT: 17 passed\nE2E: 3 prompts verified\nLatency: 12 ms → 9 ms")]
    )
    record = simple_record(cat)
    block = cat.blocks[2]
    record.workload = BoundText(
        value=block.text, evidence=[SourceRef(source_id=block.source_id, quote=block.text)]
    )
    assert any(i.code == "wrong_condition_role" for i in validate_experiment(record, cat).issues)


@pytest.mark.parametrize(
    "text",
    [
        "DP=1.5",
        "DP=1 or DP=2",
        "DP=1 or PP=1",
        "Not DP=1.",
        "DP=1; DP!=1",
        "DP=1; DP≠1",
        "DP=1 is not necessary",
    ],
)
def test_unsupported_configuration_syntax_cannot_claim_positive_conjunction(text):
    from sage_vllm_daily.editorial.requirements import conditions_cover

    assert conditions_cover(text, "DP=1") is False


def test_negated_test_scope_and_reviewer_attribution_survive_inventory():
    api = facts_api()
    item = source_item("[P2] Unit tests reconstruct the permutation; production branch not tested.")
    item.source_type = "review_comment"
    inventory = api.build_inventory(catalog_from_items([item]))
    assert inventory.tests[0].attribution == "reviewer"
    assert not api.facts_for_field(inventory, "validation")
    assert api.facts_for_field(inventory, "scope")[0].attribution == "reviewer"


def test_single_line_html_table_keeps_caption_limitation_without_cell_facts():
    text = (
        "<table><caption>Not tested: multi-GPU.</caption>"
        "<tr><th>Case</th><th>Latency ms</th></tr>"
        "<tr><td>UT: 999 passed</td><td>12 -> 9</td></tr></table>"
    )
    cat = catalog_from_items([source_item(text)])
    inventory = facts_api().build_inventory(cat)
    assert not inventory.tests
    assert [fact.raw_text for fact in inventory.facts] == ["Not tested: multi-GPU."]
    assert inventory.facts[0].evidence[0].quote == "Not tested: multi-GPU."
    assert inventory.facts[0].evidence[0].source_id == cat.blocks[0].source_id
    assert cat.blocks[0].source_id in inventory.excluded_source_ids


def test_multiline_html_table_captions_retain_complete_limitation_and_source_fragments():
    text = (
        "<table>\n<caption>Not tested:\n multi-GPU.</caption>\n"
        "<tr><th>Case</th><th>ms</th></tr>\n<tr><td>\n"
        "UT: 999 passed\n</td><td>12 -> 9</td></tr>\n</table>\nUT: 17 passed"
    )
    cat = catalog_from_items([source_item(text)])
    inventory = facts_api().build_inventory(cat)
    assert [test.raw_text for test in inventory.tests] == ["UT: 17 passed"]
    fact = next(fact for fact in inventory.facts if fact.role == "limitation")
    assert "Not tested:" in fact.raw_text and "multi-GPU." in fact.raw_text
    assert "<table" not in fact.raw_text and "<td" not in fact.raw_text
    assert len(fact.evidence) == 2
    for ref in fact.evidence:
        assert ref.quote in cat.by_id()[ref.source_id].text


@pytest.mark.parametrize(
    "markup",
    [
        "<table><caption>Not tested: <script>multi-GPU</script></caption><tr><td>UT: 9 passed</td></tr></table>",
        "<table><caption>Not tested: multi-GPU.",
        "```html\n<table><caption>Not tested: multi-GPU.</caption></table>\n```",
    ],
)
def test_complex_unclosed_and_fenced_html_do_not_create_caption_facts(markup):
    inventory = facts_api().build_inventory(catalog_from_items([source_item(markup)]))
    assert not inventory.facts and not inventory.tests


def test_explicit_compiler_source_ids_exclude_table_lines_without_changing_old_api():
    cat = catalog_from_items([source_item("UT: 777 passed\nNot tested: AMD.")])
    inventory = facts_api().build_inventory(cat, table_source_ids={cat.blocks[0].source_id})
    assert not inventory.tests
    assert inventory.facts[0].raw_text == "Not tested: AMD."
