"""A signed speedup summary is not an unambiguous absolute multiplier."""

import pytest

from sage_vllm_daily.daily_report.observed_comparisons import (
    ambiguous_positive_multiplier,
    observed_comparison_issues,
)
from sage_vllm_daily.daily_report.reader import paragraph, reader_field_issue
from sage_vllm_daily.daily_report.reader_delivery import (
    bind_reader_review,
    replay_reader_review,
    review_passages,
)

SOURCE = "E2E throughput: +1.6-1.8x. TPOT reduced by 30%."
DISPLAY = "端到端吞吐达到原来的1.6–1.8倍，每个输出词元耗时降低30%。"


@pytest.mark.parametrize(
    "source,display",
    [
        (SOURCE, DISPLAY),
        (SOURCE, "吞吐达到原来的1.6–1.8倍，每个输出词元耗时降低30%。"),
        ("E2E throughput: +1.6x.", "端到端吞吐达到原来的1.6倍，测试范围仅为当前配置。"),
        ("E2E throughput: +1.6×–+1.8×.", DISPLAY),
        ("E2E throughput: +1.6-1.8x.", "端到端吞吐增至原来的2.6至2.8倍，测试范围仅为当前配置。"),
        ("TPOT: +1.6x.", "每个输出词元耗时为原来的1.6倍，测试范围仅为当前配置。"),
    ],
)
def test_signed_multiplier_requires_a_targeted_repair(source, display):
    note = reader_field_issue("effects_and_limits", display, (source,))
    assert "正号倍数" in note
    assert "成对原始读数" in note
    assert "口径待核" in note
    assert paragraph(display, (source,)) == display


@pytest.mark.parametrize(
    "source,display",
    [
        ("E2E throughput is 1.6-1.8x baseline. TPOT reduced by 30%.", DISPLAY),
        ("E2E throughput is 1.6-1.8 times as high as baseline. TPOT reduced by 30%.", DISPLAY),
        ("E2E throughput: 1.6x.", "端到端吞吐达到原来的1.6倍，测试范围仅为当前配置。"),
        ("TPOT: +1.6-1.8x. E2E throughput is 1.6-1.8x baseline. TPOT reduced by 30%.", DISPLAY),
        (
            "E2E throughput: +1.6x. TPOT is 1.6 times baseline.",
            "每个输出词元耗时为原来的1.6倍，测试范围仅为当前配置。",
        ),
        (
            "Request throughput: +1.6x. Output throughput is 1.6x baseline.",
            "输出吞吐达到原来的1.6倍，测试范围仅为当前配置。",
        ),
        (SOURCE, "每个输出词元耗时降低30%，吞吐倍数的计算口径待核。"),
        (SOURCE, "端到端吞吐达到原来的1.6至1.8倍这一说法口径待核，暂不作确定结论。"),
    ],
)
def test_unsigned_ratios_other_metrics_and_explicit_uncertainty_are_not_blocked(source, display):
    assert ambiguous_positive_multiplier(display, (source,)) is None
    assert reader_field_issue("effects_and_limits", display, (source,)) is None
    assert paragraph(display, (source,)) == display


@pytest.mark.parametrize(
    "readings",
    [
        "E2E throughput increased from 100 tok/s to 160 tok/s.",
        "| Metric | Baseline | Optimized |\n| --- | --- | --- |\n| E2E throughput (tok/s) | 100 | 160 |",
        "| Variant | E2E throughput (tok/s) |\n| --- | --- |\n| baseline | 100 |\n| optimized | 160 |",
    ],
)
def test_matching_absolute_readings_support_the_ratio(readings):
    source = "E2E throughput: +1.6x.\n\n" + readings
    display = "端到端吞吐达到原来的1.6倍，测试范围仅为当前配置。"
    assert ambiguous_positive_multiplier(display, (source,)) is None
    assert reader_field_issue("effects_and_limits", display, (source,)) is None


def test_both_range_endpoints_need_matching_absolute_pairs():
    table = (
        "| Metric | Baseline | Optimized |\n| --- | --- | --- |\n"
        "| E2E throughput short (tok/s) | 100 | 160 |\n"
        "| E2E throughput long (tok/s) | 100 | 180 |"
    )
    assert ambiguous_positive_multiplier(DISPLAY, (SOURCE, table)) is None
    assert ambiguous_positive_multiplier(DISPLAY, (SOURCE, table.rsplit("\n", 1)[0]))


@pytest.mark.parametrize(
    "readings",
    [
        "TPOT increased from 100 ms to 160 ms.",
        "E2E throughput increased from 100 tok/s to 140 tok/s.",
        "| Metric | Baseline | Optimized |\n| --- | --- | --- |\n| TPOT (ms) | 100 | 160 |",
        "| Metric | Baseline | Optimized |\n| --- | --- | --- |\n| E2E throughput | 1.0x | 1.6x |",
    ],
)
def test_unrelated_wrong_or_relative_readings_do_not_resolve_the_ambiguity(readings):
    source = "E2E throughput: +1.6x.\n\n" + readings
    display = "端到端吞吐达到原来的1.6倍，测试范围仅为当前配置。"
    assert ambiguous_positive_multiplier(display, (source,))


def test_unqualified_display_still_needs_pairs_for_the_original_metric():
    sources = (
        "E2E throughput: +1.6x.",
        "Output throughput increased from 100 tok/s to 160 tok/s.",
    )
    assert ambiguous_positive_multiplier("吞吐达到原来的1.6倍。", sources)


def test_the_source_bound_review_overrides_an_incorrect_positive_receipt(monkeypatch):
    from sage_vllm_daily.daily_report import observed_comparisons

    sources = {"body": SOURCE}
    _, catalog = review_passages(sources)
    issues = observed_comparison_issues(DISPLAY, catalog)
    assert len(issues) == 1
    assert "+1.6-1.8x" in issues[0].citations[0]["quote"]
    fields = {
        "title_zh": "减少输出词元的处理耗时",
        "problem": "原路径处理每个输出词元需要更多时间。",
        "optimization": "改用新的计算路径处理输出词元。",
        "effects_and_limits": DISPLAY,
    }
    citation = next(iter(catalog))
    reply = {
        "fields": {key: {"ok": True, "citations": [citation]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": DISPLAY,
                "display_refs": ["d4"],
                "citations": [citation],
            }
        ],
    }
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["status"] == "needs_revision"
    assert receipt["fields"]["effects_and_limits"]["ok"] is False
    # Recreate a receipt accepted before this guard existed, bound to the same sources.
    with monkeypatch.context() as old_policy:
        old_policy.setattr(observed_comparisons, "_ambiguous_positive_multipliers", lambda *_: ())
        previous = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert previous["status"] == "verified"
    with pytest.raises(ValueError):
        replay_reader_review(previous, fields, sources, current_provenance_check=True)
