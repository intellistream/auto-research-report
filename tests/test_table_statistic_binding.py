"""Synthetic table shapes only; no paper IDs, runtime archives or model verdicts."""

import pytest

from sage_vllm_daily.review.profile import ReportProfile
from sage_vllm_daily.review.rules import _number_supported, _table_cells, extract_numbers

PROFILE = ReportProfile()


def supported(claim, source):
    number = extract_numbers(claim)[-1]
    return _number_supported(number, claim, [source], PROFILE)


def test_mean_sd_keeps_only_the_mean_in_its_explicit_column_and_body_rowspan():
    source = (
        "Table 1\nTable 1: Decode and latency (mean±sample SD).\n"
        "HTML anchor: https://example.invalid/#T1\n"
        "Model | Method | Decode (tok/s) | Latency (ms)\n"
        "Model-A [rowspan=3] | Base | 2.5±0.1 | 8.5±0.2\n"
        "Patch | 3.5±0.3 | 7.5±0.4\n"
        "Other | 4.5±0.5 | 6.5±0.6\n"
    )
    for value in ("2.5", "3.5", "4.5"):
        assert supported(f"Decode throughput {value} tok/s", source)
    for value in ("8.5", "7.5", "6.5"):
        assert supported(f"Latency {value} ms", source)
    for claim in (
        "Decode throughput 0.1 tok/s",  # SD is not the mean.
        "Decode throughput 0.3 tok/s",
        "Decode throughput 8.5 tok/s",  # Adjacent column.
        "Latency 3.5 ms",
        "Decode throughput 3.5%",
        "Latency 7.5 tok/s",
        "Decode throughput 9.5 tok/s",  # No such row/value.
    ):
        assert not supported(claim, source), claim


def test_more_than_eight_explicit_body_rows_and_infeasible_annotation_keep_alignment():
    source = (
        "Table 1: Decode throughput (mean±SD).\nHTML anchor: https://example.invalid/#T1\n"
        "Model | Method | Decode (tok/s) | Latency (ms)\n"
        "Model-A [rowspan=9] | Config-0 | 1.5±0.1 | 15\n"
        + "".join(f"Config-{i} | {i + 1}.5±0.1 | {15 - i}\n" for i in range(1, 9))
        + "Model-B [rowspan=2] | Base | Infeasible: 9 GB required, 5 GB free [colspan=2]\n"
        + "Patch | 12.5±0.2 | 2\n"
    )
    assert supported("Decode throughput 9.5 tok/s", source)
    assert supported("Decode throughput 12.5 tok/s", source)
    assert not supported("Decode throughput 9 tok/s", source)
    assert not supported("Decode throughput 5 tok/s", source)


@pytest.mark.parametrize("cell", ["2.5±-0.1", "2.5±0.1±0.2", "2.5/0.1", "2.5 [colspan=2]"])
def test_ambiguous_or_invalid_statistic_cell_does_not_supply_a_mean(cell):
    source = (
        "Table 1: Values (mean±SD).\nHTML anchor: https://example.invalid/#T1\n"
        "Method | Latency (ms)\nBase | " + cell
    )
    assert not supported("Latency 2.5 ms", source)


def sr_table(caption="Suite-A and Suite-B results (SR %, ↑)."):
    return (
        "Table 2\nTable 2: " + caption + "\nHTML anchor: https://example.invalid/#T2\n"
        " | Suite-A [colspan=2] | Suite-B | Latency (ms)\n"
        "Method | Original | Noise | Held-out | Latency (ms)\n"
        "Base | 80.5 | 70.5 | 60.5 | 10.5\n"
        "Other methods [colspan=5]\n"
        "Patch | 90.5 | 85.5 | 75.5 | 8.5\n"
    )


def test_empty_first_cell_grouped_headings_and_separators_keep_sr_results_aligned():
    source = sr_table()
    parsed = [cell for row in _table_cells(source, PROFILE) for cell in row]
    assert ("Suite-A Noise", "85.5", "%", "success_rate") in [
        (heading, number.raw, number.unit, metric) for heading, number, metric in parsed
    ]
    for claim in (
        "Suite-A success rate 90.5%",
        "Suite-A success rate 85.5%",
        "在Suite-A上成功率90.5%",
        "Suite-B success rate 75.5%",
        "Suite-B 60.5%",
        "Latency 8.5 ms",
    ):
        assert supported(claim, source), claim
    for claim in (
        "Suite-A success rate 8.5%",  # Latency column is not SR.
        "Suite-A throughput 90.5 tok/s",
        "Latency 85.5 ms",
        "Suite-C 85.5%",  # No explicit SR label or matching result group.
        "Suite-C success rate 85.5%",  # An unmeasured group cannot borrow a reading.
        "Suite-AB success rate 85.5%",
        "Suite-A speedup 90.5%",  # Absolute SR is not a relative speedup.
        "Suite-A success rate improved by 90.5%",
        "Suite-A success rate 99.5%",
    ):
        assert not supported(claim, source), claim


@pytest.mark.parametrize("label", ["SR %", "SR%", "success rate %"])
def test_explicit_sr_caption_spacing_is_not_semantic(label):
    assert supported(
        "Suite-B success rate 75.5%", sr_table(f"Suite-A and Suite-B results ({label}, ↑).")
    )


@pytest.mark.parametrize(
    "caption",
    [
        "Other results (SR %, ↑).",
        "Suite-A results (score %, ↑).",
        "Suite-A results (SR %, ↑), memory GB.",
    ],
)
def test_absent_group_ambiguous_units_and_non_sr_caption_do_not_type_values(caption):
    assert not supported("Suite-A success rate 90.5%", sr_table(caption))


def test_rowspan_header_and_explicit_neighbouring_units_take_precedence_over_sr():
    source = (
        "Table 1: Suite results (SR%, ↑).\nHTML anchor: https://example.invalid/#T1\n"
        "Method [rowspan=2] | Suite [colspan=2] | Decode (tok/s) [rowspan=2]\n"
        "Task A | Task B\nBase | 80.5 | 75.5 | 6.5\nPatch | 90.5 | 85.5 | 7.5\n"
    )
    assert supported("Suite success rate 90.5%", source)
    assert supported("Decode throughput 7.5 tok/s", source)
    assert not supported("Suite success rate 7.5%", source)
    assert not supported("Decode throughput 90.5 tok/s", source)


def test_direct_sr_column_is_an_absolute_reading_and_not_a_ratio():
    source = "Method | SR (%) | Latency (ms)\nBase | 75.5 | 8.5\nPatch | 90.5 | 7.5"
    assert supported("success rate 90.5%", source)
    assert not supported("throughput improvement 90.5%", source)
    assert not supported("success rate increase by 90.5%", source)


def test_model_size_identifier_is_not_a_physical_runtime_reading():
    from sage_vllm_daily.review.rules import _paper_runtime_asserted

    assert not _paper_runtime_asserted("Llama-3.1-8B-Instruct accuracy is 90%.", PROFILE)
    assert _paper_runtime_asserted("Llama-3.1-8B-Instruct latency is 10 ms.", PROFILE)
