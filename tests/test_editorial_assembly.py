"""Program-owned fields preserve source scope, units and unpaired measurements."""

import importlib
import importlib.util
import json
from pathlib import Path

import pytest

from sage_vllm_daily.contracts.editorial import ExperimentRecord, SourceCatalog
from sage_vllm_daily.contracts.editorial_facts import FactInventory
from sage_vllm_daily.contracts.tables import TableCompilation
from sage_vllm_daily.editorial.facts import build_inventory
from sage_vllm_daily.editorial.sources import catalog_from_items
from sage_vllm_daily.editorial.tables import compile_tables
from sage_vllm_daily.schemas import EvidenceItem

CASES = Path(__file__).resolve().parents[1] / "docs/quality-cases/editorial-contracts-20261102"


def api():
    name = "sage_vllm_daily.editorial.assembly"
    assert importlib.util.find_spec(name), "deterministic editorial assembly is missing"
    return importlib.import_module(name)


def item(text, *, source_type="pr_body", item_id="body"):
    return EvidenceItem(
        item_id=item_id,
        source_type=source_type,
        locator="https://example.invalid/pr/1",
        text=text,
        retrieved_at="2026-11-02T00:00:00Z",
        retrieved_round=0,
    )


def case(name):
    raw = json.loads((CASES / f"{name}-input.json").read_text(encoding="utf-8"))
    items = [EvidenceItem.model_validate(value) for value in raw["evidence_items"]]
    return items, catalog_from_items(items)


def assembled(text):
    cat = catalog_from_items([item(text)])
    return api().render_inventory(build_inventory(cat), cat), cat


@pytest.mark.parametrize("passed,prompts", [(19, 7), (271, 11)])
def test_correctness_is_grouped_and_bounded_without_performance_protocol(passed, prompts):
    fields, cat = assembled(
        "## Device A\n"
        f"UT: {passed} passed\nE2E: {prompts} prompts verified\n"
        "Independent cold start, 2 warmups + 9 runs.\n"
        "## Device B\nUT: 8 passed\n"
    )
    assert set(fields) == {"scope", "validation"}
    validation = fields["validation"].text
    assert f"{passed} 项单测通过" in validation
    assert f"{prompts} 条提示词" in validation
    assert "Device A" in validation and "Device B" in validation
    assert validation.index("Device A") < validation.index(f"{passed} 项")
    assert validation.index("Device B") < validation.index("8 项")
    assert "E2E" in validation and "UT" in validation
    assert "cold start" not in validation and "warmups" not in validation
    assert "完整正确性" in validation and "不能" in validation
    assert set(fields["validation"].source_ids) <= set(cat.by_id())


def test_group_filter_keeps_global_limitations_and_does_not_borrow_sibling_tests():
    cat = catalog_from_items(
        [item("Not tested: multi-GPU.\n## Device A\nUT: 19 passed\n## Device B\nUT: 8 passed")]
    )
    group = next(b.group_id for b in cat.blocks if "19 passed" in b.text)
    fields = api().render_inventory(build_inventory(cat), cat, allowed_group_ids={group})
    assert "19 项单测通过" in fields["validation"].text
    assert "8 项单测通过" not in fields["validation"].text
    assert "multi-GPU" in fields["scope"].text


def test_scope_preserves_full_default_configuration_and_reviewer_attribution():
    cat = catalog_from_items(
        [
            item(
                "Offload remains disabled by default. Requires DP=PP=PCP=DCP=1, BF16. Shared tables and THP are rejected."
            ),
            item(
                "[P2] Unit tests reconstruct the permutation; production branch not tested.",
                source_type="review_comment",
                item_id="review",
            ),
        ]
    )
    fields = api().render_inventory(build_inventory(cat), cat)
    scope = fields["scope"].text
    assert "默认关闭" in scope
    assert "DP=PP=PCP=DCP=1" in scope and "BF16" in scope
    assert "Shared tables and THP are rejected" in scope
    assert "评审指出" in scope and "production branch" in scope
    assert "reconstruct" not in fields["validation"].text


def test_unknown_test_language_is_quoted_without_inventing_a_translation():
    fields, _ = assembled("UT: 13 passed; zorbulation sentinel retained.")
    assert "zorbulation sentinel retained" in fields["validation"].text


def test_unidentified_facts_do_not_claim_the_source_has_no_tests():
    fields, _ = assembled("Some unrelated source prose.")
    assert "未识别" in fields["scope"].text
    assert "未识别" in fields["validation"].text
    assert "未报告" not in fields["validation"].text
    assert api().render_inventory(FactInventory(), SourceCatalog(blocks=[])) == {}


def test_inventory_rejects_unknown_or_unbound_source_evidence():
    cat = catalog_from_items([item("UT: 19 passed")])
    inventory = build_inventory(cat)
    inventory.tests[0].evidence[0].source_id = "missing"
    with pytest.raises(ValueError, match="source"):
        api().render_inventory(inventory, cat)
    inventory = build_inventory(cat)
    inventory.tests[0].evidence[0].quote = "UT: 999 passed"
    with pytest.raises(ValueError, match="quote"):
        api().render_inventory(inventory, cat)


def test_existing_reference_cannot_authorize_different_fact_text():
    cat = catalog_from_items([item("UT: 19 passed")])
    inventory = build_inventory(cat)
    inventory.tests[0].raw_text = "UT: 999 passed; complete correctness proved."
    with pytest.raises(ValueError, match="fact"):
        api().render_inventory(inventory, cat)


def test_reference_type_is_authoritative_even_if_fact_attribution_is_wrong():
    cat = catalog_from_items(
        [item("UT: 19 passed; production branch not tested.", source_type="review_comment")]
    )
    inventory = build_inventory(cat)
    inventory.tests[0].attribution = "author"
    inventory.tests[0].source_type = "pr_body"
    for fact in inventory.facts:
        fact.attribution = "author"
        fact.source_type = "pr_body"
    fields = api().render_inventory(inventory, cat)
    assert "19 项单测通过" not in fields["validation"].text
    assert "评审指出" in fields["scope"].text


def test_actual_a7_keeps_a3_a5_checks_separate_and_all_configuration_clauses():
    _, cat = case("a7")
    fields = api().render_inventory(build_inventory(cat), cat)
    text = fields["validation"].text
    assert "126 项单测通过" in text and "3 条提示词" in text
    assert "Ascend 910 (A3), TP8, BF16" in text
    assert "Ascend 950 (A5), TP4" in text
    assert text.index("Ascend 950 (A5)") < text.index("Host lookup")
    assert "independent cold start" not in text
    scope = fields["scope"].text
    assert "默认关闭" in scope and "Model Runner V2" in scope
    assert "PCP=DCP=1" in scope and "ETP=TP" in scope
    assert "THP" in scope and "ubatching" in scope
    assert "评审指出" in scope and "DP=PP=PCP=DCP=1" in scope


def test_actual_accuracy_retains_reference_small_sample_and_untested_scope():
    _, cat = case("transfer")
    fields = api().render_inventory(build_inventory(cat), cat)
    text = fields["validation"].text
    assert "accuracy" in text and "FP32 per-image reference" in text
    assert "small sample" in text and "did not compare generated text" in text
    scope = fields["scope"].text
    for token in ("Real-weights serving", "V4.1 serving", "AMD", "multi-GPU"):
        assert token in scope


def test_actual_table_displays_first_last_loads_and_every_metric_without_mutating_inventory():
    items, cat = case("transfer")
    compiled = compile_tables(items, cat)
    before = compiled.model_dump_json()
    field, selected, table_id = api().render_table_measurement(compiled, cat)
    assert table_id == compiled.tables[0].table_id
    assert "images per call=2" in field.text and "images per call=32" in field.text
    for token in (
        "44.9",
        "25.3",
        "141",
        "142",
        "45.8",
        "29.3",
        "120",
        "189",
        "723.7",
        "340.1",
        "144",
        "506",
        "734.3",
        "425.9",
        "190",
        "670",
    ):
        assert token in field.text
    assert "V4 peak MiB" in field.text and "V4.1 peak MiB" in field.text
    assert "H100" in field.text and "FlashAttention" in field.text
    assert "54 multi-image calls" in field.text and "shuffled call order" in field.text
    assert "首" in field.text and "末" in field.text and "展示" in field.text
    assert "平均" in field.text and "不" in field.text
    assert len(selected) == 8
    assert "381.0" not in field.text and "2.01" not in field.text
    assert compiled.model_dump_json() == before
    assert set(field.source_ids) <= set(cat.by_id())


def test_changed_numbers_units_entities_and_sequence_sides_are_preserved():
    text = """## Serving
H200, Dummy backend, 2 language-model layers, one value per server run.
| workload | requests | Alpha median TTFT ms | Beta peak MiB | ratio ms |
|---|---|---|---|---|
| load one | 71 | 91 / 89 → 63 | 4 → 9 | 2.17× |
| load two | 97 | 51 / 53 → 47 / 45 | 6 → 8 | 1.29× |
"""
    items = [item(text)]
    cat = catalog_from_items(items)
    compiled = compile_tables(items, cat)
    field, selected, _ = api().render_table_measurement(compiled, cat)
    assert "91 / 89 → 63" in field.text
    assert "51 / 53 → 47 / 45" in field.text
    assert "requests=71" in field.text and "requests=97" in field.text
    assert "Alpha median TTFT ms" in field.text and "Beta peak MiB" in field.text
    assert "2.17×" in field.text and "1.29×" in field.text
    assert "2.17 ms" not in field.text
    assert "Dummy backend" in field.text and "2 language-model layers" in field.text
    assert "不" in field.text and "配对" in field.text
    assert len(selected) == 6


def test_explicit_accuracy_table_is_skipped_even_when_it_has_comparison_values():
    text = """## Accuracy
Relative error against FP32 reference.
| model | relative error % |
|---|---|
| Alpha | 0.7 → 0.9 |

## Serving
H200, --load-format dummy, two layers.
| workload | latency ms |
|---|---|
| a | 17 → 12 |
"""
    items = [item(text)]
    cat = catalog_from_items(items)
    compilation = compile_tables(items, cat)
    field, _, selected_table = api().render_table_measurement(compilation, cat)
    assert selected_table == compilation.tables[1].table_id
    assert "17 → 12" in field.text and "dummy" in field.text
    assert "0.7 → 0.9" not in field.text
    assert len(compilation.tables) == 2


def test_table_selection_excludes_summary_rows_and_preserves_an_empty_metric():
    items = [
        item(
            "| images per call | A ms | B MiB |\n|---|---|---|\n| 1 | 9 → 7 | |\n| total | 1.3× | 2× |"
        )
    ]
    cat = catalog_from_items(items)
    compilation = compile_tables(items, cat)
    field, selected, _ = api().render_table_measurement(compilation, cat)
    assert "images per call=1" in field.text and "B MiB" in field.text
    assert "空" in field.text
    assert "1.3" not in field.text and len(selected) == 2
    assert api().render_table_measurement(TableCompilation(), cat) == (None, [], None)


def experiment(name="KV cache/card", baseline="9.88", candidate="21.81"):
    cat = catalog_from_items([item(f"{name}: {baseline} GiB → {candidate} GiB")])
    ref = dict(source_id=cat.blocks[0].source_id, quote=cat.blocks[0].text)
    return ExperimentRecord(
        experiment_id="synthetic",
        group_id=cat.blocks[0].group_id,
        evidence=[ref],
        hardware=None,
        model=None,
        parallelism=None,
        precision=None,
        workload=None,
        protocol=None,
        metrics=[
            dict(
                kind="comparison",
                metric_id="cache",
                name=name,
                unit="GiB",
                scope="per_device",
                baseline=baseline,
                candidate=candidate,
                evidence=[ref],
            )
        ],
    )


def test_metric_interpretation_is_neutral_about_undefined_kv_cache():
    record = experiment()
    field = api().render_metric_interpretation(record)
    assert "9.88" in field.text and "21.81" in field.text and "GiB" in field.text
    assert "KV cache/card" in field.text
    assert "不等同" in field.text and "代价" in field.text and "并发" in field.text
    assert "容量" not in field.text and "因此" not in field.text
    assert field.source_ids == [record.evidence[0].source_id]
    assert api().render_metric_interpretation(None) is None


def test_metric_interpretation_preserves_changed_numbers_and_avoids_unrelated_kv_claims():
    field = api().render_metric_interpretation(experiment("Scratch bytes", "13.2", "7.7"))
    assert "13.2" in field.text and "7.7" in field.text
    assert "KV" not in field.text and "并发" not in field.text


def test_html_caption_scope_and_table_context_never_include_raw_table_markup():
    items = [
        item(
            "<table><caption>Not tested: multi-GPU.</caption>"
            "<tr><th>Case</th><th>Latency ms</th></tr>"
            "<tr><td>a</td><td>12 -> 9</td></tr></table>"
        )
    ]
    cat = catalog_from_items(items)
    fields = api().render_inventory(build_inventory(cat), cat)
    measurement, _, _ = api().render_table_measurement(compile_tables(items, cat), cat)
    assert "Not tested: multi-GPU." in fields["scope"].text
    assert "Not tested: multi-GPU." in measurement.text
    for field in [*fields.values(), measurement]:
        assert "<table" not in field.text and "<tr>" not in field.text
        assert "<td>" not in field.text and "<th>" not in field.text
    assert "12" not in fields["scope"].text


def test_multiline_caption_limitation_is_rendered_as_one_complete_bound_fact():
    fields, _ = assembled(
        "<table>\n<caption>Not tested:\n multi-GPU.</caption>\n"
        "<tr><td>UT: 999 passed</td></tr>\n</table>"
    )
    assert "Not tested:" in fields["scope"].text and "multi-GPU" in fields["scope"].text
    assert "999" not in fields["validation"].text


def test_caption_line_that_looks_like_heading_cannot_leak_into_later_test_context():
    fields, _ = assembled(
        "<table><caption>Not tested:\n multi-GPU.</caption>\n"
        "<tr><td>UT: 999 passed</td></tr>\n</table>\nUT: 17 passed"
    )
    assert "17 项单测通过" in fields["validation"].text
    assert all(
        "<table" not in field.text and "<caption" not in field.text for field in fields.values()
    )


def test_single_line_html_raw_table_never_reaches_real_writer_payload():
    from test_editorial_compiled_path import Writer

    from sage_vllm_daily.agents import Budget
    from sage_vllm_daily.agents.editorial import EditorialAgent

    items = [
        item(
            "<table><caption>Not tested: multi-GPU.</caption>"
            "<tr><th>Case</th><th>Latency ms</th></tr>"
            "<tr><td>a</td><td>12 -> 9</td></tr></table>"
        )
    ]
    harness = Writer()
    result = EditorialAgent(
        harness, Budget("html-caption", max_tokens=36000, max_tool_calls=0)
    ).write("html-caption", "HTML table", items)
    assert "Not tested: multi-GPU." in result.document.fields["scope"].text
    assert "<table" not in json.dumps(harness.calls)
    assert "<td>" not in json.dumps(harness.calls)


def test_table_measurement_keeps_hardware_heading_and_following_protocol_notes():
    items = [
        item(
            "## H100, BF16, TP8\nH100, same binary.\n"
            "| Case | Latency ms |\n|---|---|\n| a | 12 -> 9 |\n\n"
            "Independent cold start, 2 warmups + 7 runs."
        )
    ]
    cat = catalog_from_items(items)
    field, _, _ = api().render_table_measurement(compile_tables(items, cat), cat)
    assert "H100, BF16, TP8" in field.text
    assert "Independent cold start, 2 warmups + 7 runs." in field.text
    assert cat.blocks[0].source_id in field.source_ids
    assert cat.blocks[-1].source_id in field.source_ids


def test_table_measurement_inherits_only_ancestor_protocol_not_sibling_protocol():
    items = [
        item(
            "## Evaluation\nIndependent cold start, 2 warmups + 7 runs.\n"
            "### H100\n| Case | Latency ms |\n|---|---|\n| a | 12 -> 9 |\n"
            "### H200\nIndependent cold start, 9 warmups + 99 runs."
        )
    ]
    cat = catalog_from_items(items)
    field, _, _ = api().render_table_measurement(compile_tables(items, cat), cat)
    assert "2 warmups + 7 runs" in field.text
    assert "9 warmups + 99 runs" not in field.text
