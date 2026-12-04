"""Synthetic source bindings for literal quantities, identifiers and table units."""

import pytest

from sage_vllm_daily.review.profile import ReportProfile
from sage_vllm_daily.review.rules import _number_supported, extract_numbers

PROFILE = ReportProfile()


def supported(claim, source, index=0):
    number = extract_numbers(claim)[index]
    return _number_supported(number, claim, [source], PROFILE)


@pytest.mark.parametrize(
    ("source", "claim"),
    [
        (
            "We use 32 concurrent requests, each generating 512 tokens, and eight visible "
            "compute-enabled satellites.",
            "在8颗可见计算卫星的实验中测量吞吐。",
        ),
        ("We evaluate eight satellites.", "Using 8 satellites, we measure throughput."),
        ("We evaluate one satellite.", "使用1颗卫星进行实验。"),
        ("We evaluate sixteen satellites.", "使用16颗卫星进行实验。"),
    ],
)
def test_spelled_cardinal_matches_its_actual_satellite_quantity(source, claim):
    assert supported(claim, source)


@pytest.mark.parametrize(
    "source",
    [
        "We evaluate eight GPUs; satellites are discussed separately.",
        "We evaluate satellites. Related work is listed in bibliography [8].",
        "We evaluate satellites with a utilization of 8%.",
        "We use eight requests per batch; satellites are discussed separately.",
        "We evaluate four satellites and eight GPUs.",
    ],
)
def test_satellite_count_cannot_borrow_a_reference_percentage_or_another_object(source):
    assert not supported("在8颗可见计算卫星的实验中测量吞吐。", source)


def test_spelled_quantity_does_not_support_a_different_count():
    assert not supported("Using 9 satellites, we measure throughput.", "We use eight satellites.")


MODEL_SOURCE = "Model: Llama-3.1-8B-Instruct. Measured latency was 30 ms."


def test_full_literal_model_identifier_is_a_condition_not_a_performance_number():
    claim = "Using Llama-3.1-8B-Instruct, latency was 30 ms."
    assert all(
        _number_supported(number, claim, [MODEL_SOURCE], PROFILE)
        for number in extract_numbers(claim)
    )


@pytest.mark.parametrize(
    "identifier",
    [
        "Llama-3.1-70B-Instruct",  # The matching 3.1 alone cannot validate this model.
        "Llama-3.2-8B-Instruct",
        "Llama-3.10-8B-Instruct",
        "Llama-3.1-8B-Base",
    ],
)
def test_unknown_or_changed_model_identifier_is_not_exempt(identifier):
    assert not supported(f"Using {identifier}, latency was 30 ms.", MODEL_SOURCE)


def test_model_identifier_prefix_and_model_number_do_not_support_other_claims():
    claim = "Using Llama-3.1-8B-Instruct, latency was 30 ms."
    longer = "Model: Llama-3.1-8B-Instruct-Extra. Measured latency was 30 ms."
    assert not supported(claim, longer)
    assert not supported("吞吐改善3.1。", MODEL_SOURCE)


@pytest.mark.parametrize("unit", ["requests/s", "req/s", "请求/秒"])
@pytest.mark.parametrize("endpoint", ["1", "16"])
def test_explicit_rate_range_supplies_both_endpoints_in_equivalent_units(endpoint, unit):
    assert supported(f"Throughput {endpoint} {unit}", "Throughput ranges from 1–16 requests/s.")


@pytest.mark.parametrize(
    "claim",
    ["Throughput 17 req/s", "Throughput 1 ms", "Latency 16 ms", "Throughput 1 tok/s"],
)
def test_rate_range_does_not_supply_another_endpoint_or_dimension(claim):
    assert not supported(claim, "Throughput ranges from 1–16 requests/s.")


def test_rate_range_does_not_borrow_a_neighbouring_latency_columns_endpoint():
    source = (
        "Method | Throughput | Latency\n"
        "Base | 1–16 requests/s | 20–30 ms\n"
        "Patch | 2–18 requests/s | 10–15 ms"
    )
    assert supported("Throughput 1 req/s", source)
    assert supported("Throughput 16 req/s", source)
    assert not supported("Throughput 20 req/s", source)
    assert not supported("Latency 1 ms", source)


WALL_CLOCK_TABLE = (
    "Table 3\nTable 3: Measured wall-clock in ms.\n"
    "HTML anchor: https://example.invalid/#T3\n"
    "Sequence | Model | Descriptor | Before | After | Throughput (req/s)\n"
    "7 | 3.1 | 128 | 40 | 30 | 2.5\n"
)


def test_wall_clock_caption_only_supplies_measurement_result_columns():
    assert supported("Latency 40 ms", WALL_CLOCK_TABLE)
    assert supported("Latency 30 ms", WALL_CLOCK_TABLE)
    assert supported("Throughput 2.5 req/s", WALL_CLOCK_TABLE)


@pytest.mark.parametrize("value", ["7", "3.1", "128", "2.5"])
def test_wall_clock_caption_does_not_type_sequence_model_descriptor_or_rate(value):
    assert not supported(f"Latency {value} ms", WALL_CLOCK_TABLE)


def test_wall_clock_caption_cannot_override_an_explicit_result_column_unit():
    source = (
        "Table 3: Measured wall-clock in ms.\n"
        "HTML anchor: https://example.invalid/#T3\n"
        "Method | Before (s) | After (s)\nBase | 40 | 30"
    )
    assert supported("Latency 40 s", source)
    assert not supported("Latency 40 ms", source)


@pytest.mark.parametrize(
    "claim",
    [
        "成功率提升90.5%",
        "成功率提高90.5%",
        "成功率增加90.5%",
        "success rate improved 90.5%",
        "success rate increased 90.5%",
    ],
)
def test_relative_sr_change_cannot_borrow_an_absolute_final_reading(claim):
    source = "Method | SR (%)\nBase | 75.5\nPatch | 90.5"
    assert not supported(claim, source)


@pytest.mark.parametrize("claim", ["成功率提高至90.5%", "success rate improved to 90.5%"])
def test_absolute_sr_endpoint_is_distinct_from_a_relative_change(claim):
    source = "Method | SR (%)\nBase | 75.5\nPatch | 90.5"
    assert supported(claim, source)


def test_comma_separated_mean_sd_is_valid_but_sd_is_not_the_mean():
    source = (
        "Table 1: Decode throughput (mean±SD).\n"
        "HTML anchor: https://example.invalid/#T1\n"
        "Method | Decode (tok/s)\nBase | 2,000±1,000"
    )
    assert supported("Decode throughput 2000 tok/s", source)
    assert not supported("Decode throughput 1000 tok/s", source)
    assert not supported("Latency 2000 ms", source)
