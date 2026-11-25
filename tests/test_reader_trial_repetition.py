from sage_vllm_daily.daily_report.reader_delivery import (
    review_passages,
    unreported_comparison_context,
)

QUALITY = "GSM8K strict match went from 1225/1319 to 1219/1319. One temperature-0 run per arm."
SPEED = "Three-run median total token throughput: 3567.37 → 4097.71 tokens/s (+14.87%)."
MERGED = "2048/512 档吞吐中位数提高约 14.9%，但同轮GSM8K从 1225/1319 降至 1219/1319。"


def test_same_run_claim_cannot_merge_trials_with_different_repeat_counts():
    sources = {"body": f"{QUALITY}\n\n{SPEED}"}
    catalog = review_passages(sources)[1]
    issue = unreported_comparison_context(MERGED, catalog)
    assert issue is not None
    assert "每个对照只测 1 次" in issue.note
    assert "3 次运行" in issue.note
    assert [row["quote"] for row in issue.citations] == [QUALITY, SPEED]
    corrected = "吞吐取三次中位数，提高约 14.9%。GSM8K 单独各测一次，从 1225/1319 降至 1219/1319。"
    assert unreported_comparison_context(corrected, catalog) is None


def test_repeat_scope_does_not_merge_unrelated_results_or_alternative_performance_counts():
    for sources in (
        {"quality": QUALITY, "performance": SPEED},
        {"body": f"{QUALITY}\n\n{SPEED}\n\nOne-run mean total token throughput was unchanged."},
        {"body": f"{QUALITY.replace('1225/1319', '1200/1319')}\n\n{SPEED}"},
        {"body": f"{QUALITY}\n\n{SPEED.replace('14.87%', '11.87%')}"},
        {"body": f"{QUALITY}\n\n{SPEED.replace('Three-run', 'One-run')}"},
    ):
        assert unreported_comparison_context(MERGED, review_passages(sources)[1]) is None
