"""Offline quality/runtime boundaries; no author-disclosure fiction or approvals."""

import pytest
from test_source_review_recovery import card as synthetic_paper

from sage_vllm_daily.review import ReportProfile, rule_review
from sage_vllm_daily.schemas import Analysis, EvidenceCard, EvidenceItem

SETUP = "Model: Qwen. Dataset: SyntheticQA. Baseline: Base."
WRITTEN_SETUP = "模型为Qwen，数据集为SyntheticQA，相对Base基线。"


def quality_card(claim, source, *, written_setup=WRITTEN_SETUP):
    """Reuse the existing complete synthetic paper identity, with exact new text."""
    card = synthetic_paper(101)
    source = "Experimental results. " + source
    item = EvidenceItem(
        item_id="synthetic-quality-results",
        source_type="arxiv_section",
        locator="https://arxiv.org/html/2612.00101v1#S1",
        text=source,
        retrieved_at=card.event.observed_at,
        retrieved_round=0,
    )
    card.analysis = Analysis(
        relevant=True,
        relevance_reason="推理阶段的候选选择结果。",
        category="other",
        problem="需要核对回答的质量。",
        mechanism="Key idea：在相同输入上比较候选选择。\nDesign：\n1. 核对候选结果。",
        evidence_level="end_to_end",
        performance_summary=written_setup + claim,
        limitations=[],
        evidence_quotes=[source],
    )
    card.evidence_items = [item]
    return EvidenceCard.model_validate(card.model_dump())


def hardware_issues(card):
    return [
        issue
        for issue in rule_review(card, profile=ReportProfile())
        if issue.issue_type == "condition_missing" and "hardware" in issue.claim
    ]


def numeric_issues(card):
    return [
        issue
        for issue in rule_review(card, profile=ReportProfile())
        if issue.issue_type == "number_mismatch"
    ]


@pytest.mark.parametrize("metric", ["accuracy", "准确率", "Win", "win rate", "胜率"])
def test_quality_synonyms_use_existing_paper_policy_without_gpu_disclaimer(metric):
    result = quality_card(f"{metric}为53.1%。", SETUP + f" {metric}: 53.1%.")
    # The source does not say hardware is undisclosed; no such quote is invented.
    assert not hardware_issues(result)
    assert not numeric_issues(result)


@pytest.mark.parametrize(
    "boundary",
    [
        "不能把质量差异当作推理加速。",
        "未测试时延，也未测量吞吐。",
        "No latency or throughput was measured; no speedup is claimed.",
    ],
)
def test_explicitly_negated_runtime_boundary_does_not_require_hardware(boundary):
    claim = "准确率为53.1%。" + boundary
    result = quality_card(claim, SETUP + " Accuracy: 53.1%. " + boundary)
    assert not hardware_issues(result)


@pytest.mark.parametrize(
    "runtime",
    [
        "Measured latency is 10 ms.",
        "Measured throughput is 120 tok/s.",
        "Measured transfer is 120 bytes/s.",
        "Measured memory is 4 MB.",
        "Reported speedup is 1.2x.",
        "不能宣称通用加速，但本次实测时延为10 ms。",
    ],
)
def test_real_runtime_readings_still_require_hardware_even_with_quality(runtime):
    result = quality_card("准确率为53.1%。" + runtime, SETUP + " Accuracy: 53.1%. " + runtime)
    found = hardware_issues(result)
    assert found and all(issue.severity in {"major", "blocker"} for issue in found)


@pytest.mark.parametrize("missing", ["model", "workload", "baseline"])
def test_quality_policy_keeps_other_experimental_conditions(missing):
    setup = {
        "model": ("Model: Qwen.", "模型为Qwen，"),
        "workload": ("Dataset: SyntheticQA.", "数据集为SyntheticQA，"),
        "baseline": ("Baseline: Base.", "相对Base基线。"),
    }
    source_setup = " ".join(value[0] for key, value in setup.items() if key != missing)
    written_setup = "".join(value[1] for key, value in setup.items() if key != missing)
    result = quality_card(
        "准确率为53.1%。", source_setup + " Accuracy: 53.1%.", written_setup=written_setup
    )
    assert any(
        issue.issue_type == "condition_missing" and missing in issue.claim
        for issue in rule_review(result, profile=ReportProfile())
    )


def test_quality_hardware_policy_is_specific_to_papers(snapshot):
    result = quality_card("准确率为53.1%。", SETUP + " Accuracy: 53.1%.")
    result.event = snapshot.events[0]
    result.evidence_items[0].source_type = "pr_body"
    result.evidence_items[0].locator = str(result.event.url)
    assert hardware_issues(result)


QUALITY_TABLE = (
    SETUP + "\nHTML anchor: #T1\nTable 1: Synthetic quality results.\n"
    "Method | Win (%) | Accuracy (%) | Count\n"
    "Base | 53.5 | 91.25 | 75\nPlan | 53.1 | 88.19 | 80\n"
)


@pytest.mark.parametrize(
    "claim",
    ["Win为53.1%。", "胜率为53.1%。", "Accuracy为88.19%。", "准确率为88.19%。"],
)
def test_absolute_quality_percentages_bind_to_their_own_column(claim):
    result = quality_card(claim, QUALITY_TABLE)
    result.evidence_items[0].source_type = "arxiv_table"
    assert not numeric_issues(result)


@pytest.mark.parametrize(
    "claim",
    [
        "Win为88.19%。",  # A real value in Accuracy, not Win.
        "准确率为53.1%。",  # A real value in Win, not Accuracy.
        "胜率为80%。",  # Count does not acquire a percentage unit.
        "Win为53.1 ms。",
        "准确率为88.19 tok/s。",
        "准确率为88.18%。",
    ],
)
def test_quality_percentages_reject_wrong_column_unit_or_value(claim):
    result = quality_card(claim, QUALITY_TABLE)
    result.evidence_items[0].source_type = "arxiv_table"
    assert numeric_issues(result)


@pytest.mark.parametrize("header", ["Win", "Accuracy"])
def test_bare_quality_header_cannot_invent_percent_unit(header):
    source = SETUP + f"\nHTML anchor: #T1\nMethod | {header}\nBase | 53.5\nPlan | 53.1\n"
    result = quality_card(f"{header}为53.1%。", source)
    result.evidence_items[0].source_type = "arxiv_table"
    assert numeric_issues(result)


def test_accuracy_regression_does_not_borrow_unrelated_throughput_direction():
    source = QUALITY_TABLE + "\nDecode throughput rises from 10 tok/s to 12 tok/s."
    result = quality_card("准确率由基线91.25%降至88.19%。", source)
    result.evidence_items[0].source_type = "arxiv_table"
    assert not numeric_issues(result)
    assert not hardware_issues(result)


def test_accuracy_regression_cannot_be_rewritten_as_an_improvement():
    source = QUALITY_TABLE + "\nDecode throughput rises from 10 tok/s to 12 tok/s."
    result = quality_card("准确率由基线91.25%提升至88.19%。", source)
    result.evidence_items[0].source_type = "arxiv_table"
    assert numeric_issues(result)


def test_quality_percentages_do_not_substantiate_runtime_speedup():
    result = quality_card("胜率为53.1%，推理加速53.1%。", QUALITY_TABLE)
    result.evidence_items[0].source_type = "arxiv_table"
    assert numeric_issues(result)
    assert hardware_issues(result)
