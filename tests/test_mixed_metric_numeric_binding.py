"""Absolute readings keep their metric when workload and payload share a sentence."""

import pytest
from test_quality_metric_boundaries import numeric_issues, quality_card

from sage_vllm_daily.review.profile import ReportProfile
from sage_vllm_daily.review.rules import _context_numbers, _number_supported

PROFILE = ReportProfile()
QUALITY_SOURCE = (
    "Success rate is evaluated on SyntheticQA. "
    "At d=128 the proposed score and random selection reach 98.4% and 92.0% "
    "at 50% removal (64×)."
)
MIXED_CLAIM = "PCA维度d=128加50%移除时成功率为98.4%、特征负载降低64×，同设置随机选择基线为92.0%"


def readings(claim, source):
    return [
        _number_supported(number, claim, [source], PROFILE)
        for number in _context_numbers(claim, PROFILE)
    ]


def test_absolute_success_and_removal_percentages_do_not_inherit_payload_direction():
    assert all(readings(MIXED_CLAIM, QUALITY_SOURCE))


@pytest.mark.parametrize(
    "claim",
    [
        MIXED_CLAIM.replace("50%移除", "51%移除"),
        MIXED_CLAIM.replace("98.4%", "98.5%"),
        MIXED_CLAIM.replace("92.0%", "92.1%"),
        "成功率为50%。",  # The removal setting is not a success reading.
        "98.4%移除时成功率为92.0%。",  # A success reading is not a removal setting.
        "成功率相对提高98.4%。",  # An endpoint is not its relative gain.
    ],
)
def test_mixed_quality_claim_keeps_value_object_and_absolute_relative_boundaries(claim):
    assert not all(readings(claim, QUALITY_SOURCE))


def test_a_bare_percentage_without_source_quality_context_cannot_supply_success_rate():
    assert not all(readings("成功率为98.4%。", "The proposed method has a value of 98.4%."))


def test_literal_correct_answer_counts_do_not_invent_percentage_units():
    assert all(
        readings("众数答案正确率为59/60。", "The modal answer is correct on 59 of 60 cases.")
    )


RATE_SOURCE = "At 1–16 requests/s, median TPOT overhead is 1.4–3.8%."


def test_rate_condition_does_not_acquire_the_later_tpot_metric():
    claim = "模型在1–16请求/秒的压力设置下，TPOT开销为1.4–3.8%"
    assert all(readings(claim, RATE_SOURCE))


@pytest.mark.parametrize(
    "claim",
    [
        "模型在1–17请求/秒的压力设置下，TPOT开销为1.4–3.8%",
        "模型在1–16词元/秒的压力设置下，TPOT开销为1.4–3.8%",
        "模型在1–16请求/秒的压力设置下，TPOT开销为1.4–3.9%",
    ],
)
def test_rate_condition_cannot_borrow_other_endpoint_unit_or_tpot_value(claim):
    assert not all(readings(claim, RATE_SOURCE))


def test_absolute_accuracy_drop_does_not_borrow_an_unlabelled_time_pair_direction():
    source = (
        "Model: Qwen. Dataset: SyntheticQA. Baseline: Base.\n"
        "HTML anchor: #T1\nMethod | Accuracy (%)\nBase | 91.25\nPlan | 88.19\n"
        "A separate operation goes from 1.6 to 4.3 ms."
    )
    good = quality_card("准确率由91.25%降至88.19%。", source)
    good.evidence_items[0].source_type = "arxiv_table"
    assert not numeric_issues(good)
    wrong = quality_card("准确率由91.25%提升至88.19%。", source)
    wrong.evidence_items[0].source_type = "arxiv_table"
    assert numeric_issues(wrong)
