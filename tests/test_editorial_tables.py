"""Lossless table structure and value compilation, independent of a writer model."""

import importlib
import importlib.util
import json
import re
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from sage_vllm_daily.editorial.sources import catalog_from_items
from sage_vllm_daily.schemas import EvidenceItem


def item(text, **kwargs):
    return EvidenceItem(
        item_id="table-source",
        source_type="pr_body",
        locator="https://example.invalid/p",
        text=text,
        retrieved_at="2026-11-02T00:00:00Z",
        retrieved_round=0,
        **kwargs,
    )


def compile_items(items, catalog=None):
    name = "sage_vllm_daily.editorial.tables"
    assert importlib.util.find_spec(name), "A deterministic source-bound table compiler is missing"
    return importlib.import_module(name).compile_tables(items, catalog or catalog_from_items(items))


def compile_text(text, **kwargs):
    return compile_items([item(text, **kwargs)])


def test_actual_transfer_preserves_every_number_without_averaging_or_pairing():
    path = (
        Path(__file__).resolve().parents[1]
        / "docs/quality-cases/editorial-contracts-20261102/transfer-input.json"
    )
    items = [
        EvidenceItem.model_validate(v)
        for v in json.loads(path.read_text(encoding="utf-8"))["evidence_items"]
    ]
    result = compile_items(items)
    assert not result.issues
    assert len(result.tables) == 3
    assert sum(len(t.rows) for t in result.tables) == 13
    assert len(result.observations) == 45
    assert Counter(o.kind for o in result.observations) == {
        "comparison": 35,
        "sequence": 6,
        "ratio": 2,
        "empty": 2,
    }
    assert sum(len(o.left + o.right + o.values) for o in result.observations) == 108
    sequence_pairs = [o for o in result.observations if len(o.left) > 1 or len(o.right) > 1]
    assert len(sequence_pairs) == 11
    serving = sequence_pairs[0]
    assert [v.value for v in serving.left] == [Decimal("342"), Decimal("334")]
    assert [v.value for v in serving.right] == [Decimal("263")]
    assert serving.unit == "ms" and serving.pairing == "unknown"
    assert serving.row_dimensions["requests"] == "500"
    ratios = [o for o in result.observations if o.kind == "ratio"]
    assert [v.values[0].value for v in ratios] == [Decimal("2.01"), Decimal("1.63")]
    assert all(o.unit == "×" for o in ratios)
    assert all(o.semantic_status == "unknown" for o in result.observations)
    assert all(
        o.unit == "%" and all(v.unit == "%" for v in o.values)
        for o in result.observations
        if o.kind == "sequence"
    )
    catalog = catalog_from_items(items).by_id()
    for table in result.tables:
        assert table.caption and table.notes and table.source_ids and table.group_ids
    for obs in result.observations:
        assert obs.evidence
        assert all(ref.quote in catalog[ref.source_id].text for ref in obs.evidence)
        assert [v.value for v in obs.left + obs.right + obs.values] == [
            Decimal(n) for n in re.findall(r"[-+]?\d+(?:\.\d+)?", obs.text)
        ]


def test_values_are_not_bound_to_fixture_and_models_stay_separate():
    result = compile_text(
        "| images per call | Alpha ms | Beta ms |\n|---|---|---|\n| 3 | 1.25 → 0.75 | 0.9 → 1.1 |"
    )
    assert [o.label for o in result.observations] == ["Alpha ms", "Beta ms"]
    assert [o.left[0].value for o in result.observations] == [Decimal("1.25"), Decimal("0.9")]
    assert all(o.row_dimensions == {"images per call": "3"} for o in result.observations)


def test_escaped_pipes_formatting_and_fences_preserve_physical_line_sources():
    result = compile_text(
        "```\n| Case | ms |\n|---|---|\n| false | 1 |\n```\n\n# Results\n\n| Case | ms |\n|---|---|\n| a\\|b | **7 → 5** |\n"
    )
    assert len(result.tables) == 1
    table, obs = result.tables[0], result.observations[0]
    assert table.line_start == 9 and table.line_end == 11
    assert table.rows[0].line_start == 11
    assert table.rows[0].cells[0].raw_cell == "a\\|b"
    assert obs.raw_cell == "**7 → 5**" and obs.row_dimensions == {"Case": "a|b"}
    assert any(ref.source_id.endswith(":L11") for ref in obs.evidence)


@pytest.mark.parametrize("row", ["| a | 5 | 7 |", "| a |"])
def test_gfm_extra_or_missing_cells_are_reported_and_not_silently_compiled(row):
    result = compile_text("| Case | ms |\n|---|---|\n" + row)
    assert any(i.code == "table_irregular_row" for i in result.issues)
    assert not result.observations
    assert not result.tables[0].supported


def test_truncation_and_unknown_layout_are_explicit():
    result = compile_text("| ??? | ms |\n|---|---|\n| a | 7 |", truncated=True)
    assert {i.code for i in result.issues} >= {"table_truncated_source", "table_unknown_layout"}
    assert not result.observations


def test_all_value_shapes_keep_units_and_order():
    result = compile_text(
        "| Case | result |\n|---|---|\n| a | 1.8-2.0× |\n| b | -2.5 ms |\n| c | 4 / 3 / 5 ms |\n| d | 2e-3 → 1e-3 s |\n| e | unavailable |\n| f | |"
    )
    assert [o.kind for o in result.observations] == [
        "interval",
        "single",
        "sequence",
        "comparison",
        "unparsed",
        "empty",
    ]
    assert [v.value for v in result.observations[0].values] == [Decimal("1.8"), Decimal("2.0")]
    assert all(v.unit == "×" for v in result.observations[0].values)
    assert result.observations[3].left[0].unit == "s"
    assert result.observations[3].left[0].value == Decimal("0.002")
    assert any(i.code == "table_unparsed_value" for i in result.issues)


def test_mixed_units_are_preserved_and_flagged_without_conversion():
    result = compile_text("| Case | ms |\n|---|---|\n| a | 5 ms → 1 s |\n| b | 7 GiB |\n| c | 2× |")
    assert result.observations[0].left[0].unit == "ms"
    assert result.observations[0].right[0].unit == "s"
    assert result.observations[0].unit is None
    assert result.observations[1].unit == "GiB"
    assert result.observations[2].unit == "×"
    assert sum(i.code == "table_unit_conflict" for i in result.issues) == 2


def test_before_after_columns_compile_one_explicit_comparison_per_metric():
    result = compile_text(
        "| Metric | Before | After |\n|---|---|---|\n| Latency (ms) | 7 | 5 |\n| Memory (GiB) | 3 | 4 |"
    )
    assert not result.issues
    assert [o.kind for o in result.observations] == ["comparison", "comparison"]
    assert [o.label for o in result.observations] == ["Latency (ms)", "Memory (GiB)"]
    assert [o.unit for o in result.observations] == ["ms", "GiB"]
    assert result.observations[0].left[0].value == Decimal(7)
    assert result.observations[0].right[0].value == Decimal(5)
    assert len(result.observations[0].related_cell_ids) == 2


def test_html_multilevel_headers_rowspan_colspan_and_caption_have_sources():
    result = compile_text("""<table>
<caption>Experiment A</caption>
<tr><th rowspan="2">Case</th><th colspan="2">Model A</th></tr>
<tr><th>ms</th><th>MiB</th></tr>
<tr><td rowspan="2">small</td><td>8 → 5</td><td>4 → 6</td></tr>
<tr><td>7 → 4</td><td>5 → 8</td></tr>
</table>""")
    assert not result.issues
    assert len(result.tables[0].rows) == 2 and len(result.observations) == 4
    assert result.observations[0].header_path == ["Model A", "ms"]
    assert result.observations[0].row_dimensions == {"Case": "small"}
    assert result.observations[2].row_dimensions == {"Case": "small"}
    assert result.tables[0].caption[0].quote == "<caption>Experiment A</caption>"
    assert result.tables[0].rows[0].cells[0].rowspan == 2
    assert result.tables[0].line_end == 7


@pytest.mark.parametrize(
    "html",
    [
        "<table><tr><th>Case</th><th>ms</th></tr><tr><td>a</td><td><table><tr><td>5</td></tr></table></td></tr></table>",
        "<table><tr><th>Case</th><th>ms</th></tr><tr><td>a</td><td>5",
        '<table><tr><th>Case</th><th>ms</th></tr><tr><td>a</td><td colspan="2">5</td></tr></table>',
    ],
)
def test_unsupported_html_never_guesses_a_numeric_layout(html):
    result = compile_text(html)
    assert result.issues and not result.observations
    assert not result.tables[0].supported


def test_catalog_mismatch_never_creates_nonexistent_source_quotes():
    from sage_vllm_daily.contracts.editorial import SourceCatalog

    items = [item("| Case | ms |\n|---|---|\n| a | 5 |")]
    result = compile_items(items, SourceCatalog(blocks=[]))
    assert any(i.code == "table_source_missing" for i in result.issues)
    assert not result.observations


def test_contracts_forbid_unknown_fields_and_nonfinite_values():
    compile_text("| Case | ms |\n|---|---|\n| a | 1 |")
    contracts = importlib.import_module("sage_vllm_daily.contracts.tables")
    with pytest.raises(ValidationError):
        contracts.NumericAtom(value="NaN", unit=None, raw="NaN")
    with pytest.raises(ValidationError):
        contracts.NumericAtom(value=1, unit=None, raw="1", guessed=True)
    with pytest.raises(ValidationError):
        contracts.TableCompilation(tables=[], observations=[], issues=[], guessed=True)


def test_conflicting_header_units_are_explicit_instead_of_dropped():
    result = compile_text("| Case | duration ms / s |\n|---|---|\n| a | 5 → 3 |")
    assert any(i.code == "table_unit_conflict" for i in result.issues)
    assert result.observations[0].unit is None


def test_numeric_rowspan_does_not_become_repeated_observations():
    result = compile_text("""<table>
<tr><th>Case</th><th>ms</th></tr>
<tr><td>a</td><td rowspan="2">5</td></tr>
<tr><td>b</td></tr>
</table>""")
    assert any(i.code == "table_unsupported_html" for i in result.issues)
    assert not result.tables[0].supported
    assert not result.observations


def test_header_rowspan_into_data_is_rejected():
    result = compile_text("""<table>
<tr><th rowspan="2">Case</th><th>ms</th></tr>
<tr><td>5</td></tr>
</table>""")
    assert any(i.code == "table_unsupported_html" for i in result.issues)
    assert not result.observations


@pytest.mark.parametrize("raw", ["5<br>7", "1<sup>2</sup>", "7 ![0.5](x)", "5<!-- note -->7"])
def test_unsupported_markdown_inline_content_is_not_dropped_or_joined(raw):
    result = compile_text("| Case | ms |\n|---|---|\n| a | " + raw + " |")
    assert any(i.code == "table_unsupported_inline" for i in result.issues)
    assert not result.observations and not result.tables[0].supported
    cell = result.tables[0].rows[0].cells[1]
    assert cell.raw_cell == raw and cell.text == raw


def test_same_physical_line_html_tables_have_unique_stable_cell_identities():
    first = "<table><tr><th>Case</th><th>ms</th></tr><tr><td>a</td><td>5</td></tr></table>"
    second = "<table><tr><th>Case</th><th>ms</th></tr><tr><td>b</td><td>7</td></tr></table>"
    result = compile_text(first + second)
    assert not result.issues
    assert len({t.table_id for t in result.tables}) == 2
    assert len({o.cell_id for o in result.observations}) == 2
    assert [o.values[0].value for o in result.observations] == [Decimal(5), Decimal(7)]
    assert [t.table_id for t in result.tables] == [
        t.table_id for t in compile_text(first + second).tables
    ]


def test_html_tables_retain_markdown_heading_ancestry():
    result = compile_text(
        "# Main\n\n## Experiment X\n\n<table><tr><th>Case</th><th>ms</th></tr><tr><td>a</td><td>5</td></tr></table>"
    )
    assert result.tables[0].heading_path == ["Main", "Experiment X"]


def test_declared_condition_columns_stay_bound_to_each_observation():
    result = compile_text(
        "| Model | Batch size | Latency ms |\n|---|---|---|\n| Alpha | 1 | 12 |\n| Alpha | 8 | 20 |"
    )
    assert not result.issues and len(result.observations) == 2
    assert [o.row_dimensions for o in result.observations] == [
        {"Model": "Alpha", "Batch size": "1"},
        {"Model": "Alpha", "Batch size": "8"},
    ]


def test_duplicate_dimension_headers_cannot_overwrite_conditions():
    result = compile_text("| Model | Model | ms |\n|---|---|---|\n| Alpha | Beta | 7 |")
    assert any(i.code == "table_unknown_layout" for i in result.issues)
    assert not result.observations


def test_html_block_boundaries_cannot_join_numbers():
    result = compile_text(
        "<table><tr><th>Case</th><th>ms</th></tr><tr><td>a</td><td><p>5</p><p>7</p></td></tr></table>"
    )
    assert result.issues
    assert not any(o.kind == "single" for o in result.observations)


def test_before_after_headers_with_units_remain_one_comparison():
    result = compile_text(
        "| Metric | Before (GiB) | After (GiB) |\n|---|---|---|\n| Memory | 12 | 6 |"
    )
    assert not result.issues and len(result.observations) == 1
    observation = result.observations[0]
    assert observation.kind == "comparison" and observation.unit == "GiB"
    assert observation.left[0].value == Decimal(12) and observation.right[0].value == Decimal(6)


def test_before_after_conflicting_column_units_remain_explicit():
    result = compile_text(
        "| Metric | Before (ms) | After (s) |\n|---|---|---|\n| Latency | 12 | 0.006 |"
    )
    assert any(i.code == "table_unit_conflict" for i in result.issues)
    observation = result.observations[0]
    assert observation.kind == "comparison" and observation.unit is None
    assert observation.left[0].unit == "ms" and observation.right[0].unit == "s"
