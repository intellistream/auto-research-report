"""S3/S4: the report is a projection of the ledger, and it only claims confirmed merges.

Two views exist and must not be confused:

* `audit_inventory` — every candidate, with its evidence and its fate. Never rendered.
* `merged_pr_inventory` — the day's pull requests. Only `date_state == confirmed_in`.
* `report_diagnostics` — everything else, each row led by whether its date was verified.

The point of the split is that a search-index observation can never be read as a merge, and
a candidate that failed, was excluded, or was cut off by the budget is still visible — in the
diagnostics, not disguised as a PR of the day.
"""

import pytest
from test_candidate_ledger import REPO, Day, collect, detail, item

from sage_vllm_daily.daily_report.production import (
    diagnostics_note,
    merged_pr_inventory,
    report_diagnostics,
)
from sage_vllm_daily.retrieval.contracts import Budget, ScreeningReceipt
from sage_vllm_daily.retrieval.storage import save_collection, snapshot_v1


def receipt(record_id, verdict="irrelevant", reason="只更新 benchmark 文档"):
    return ScreeningReceipt(
        record_id=record_id,
        verdict=verdict,
        reason=reason,
        input_sha256="0" * 64,
        policy_version="model-screen-v1",
    )


def record_id(number):
    return f"github:pull:{REPO}:{number}"


def report(bundle, root):
    return {
        candidate.pr_number: candidate
        for candidate in merged_pr_inventory(bundle, root, snapshot_v1(bundle))
    }


def diagnostics(bundle, root, screening=()):
    return {row.pr_number: row for row in report_diagnostics(bundle, root, screening)}


# --- the day's list -----------------------------------------------------------


def test_only_a_detail_confirmed_merge_enters_the_day_list(tmp_path):
    day = Day(
        pages={(REPO, 1): [item(1), item(2, "2026-11-05T08:00:00Z"), item(3)]},
        details={(REPO, 1): detail(1), (REPO, 3): detail(3, "2026-11-05T08:00:00Z")},
    )
    bundle, ledger, staging = collect(tmp_path, day)
    saved = save_collection(bundle, staging, tmp_path / "saved")

    assert set(report(bundle, saved)) == {1}
    pending = diagnostics(bundle, saved)
    assert set(pending) == {2, 3}
    assert pending[2].date_state == "index_only_out"
    assert pending[2].reason.startswith("日期未确认")
    assert pending[3].date_state == "confirmed_out"
    assert pending[3].reason.startswith("日期已核实")
    # The ledger keeps all three: the split is a projection, not a filter.
    assert len(ledger.entries) == 3


def test_an_index_admission_without_a_detail_is_a_diagnostic(tmp_path):
    day = Day(pages={(REPO, 1): [item(1)]})  # detail 404
    bundle, ledger, staging = collect(tmp_path, day)
    (entry,) = ledger.entries
    assert entry.date_state == "index_only_in"

    assert report(bundle, staging) == {}
    (row,) = diagnostics(bundle, staging).values()
    assert row.date_state == "index_only_in"
    assert row.reason.startswith("日期未确认")
    assert "详情采集失败" in row.reason
    assert row.evidence, "a diagnostic must still point at the responses behind it"


def test_a_detail_proven_out_of_window_merge_is_never_reported_as_todays(tmp_path):
    day = Day(
        pages={(REPO, 1): [item(1)]},
        details={(REPO, 1): detail(1, "2026-11-05T08:00:00Z")},
    )
    bundle, ledger, staging = collect(tmp_path, day)
    assert ledger.date_states["confirmed_out"] == 1
    assert report(bundle, staging) == {}
    assert diagnostics(bundle, staging)[1].disposition == "confirmed_out"


def test_a_budget_stop_keeps_whatever_the_detail_confirmed(tmp_path):
    """A confirmed merge the budget cut short stays a PR of the day, with its reason."""
    day = Day(
        pages={(REPO, 1): [item(1), item(2), item(3)]},
        details={(REPO, n): detail(n) for n in (1, 2, 3)},
    )
    bundle, ledger, staging = collect(
        tmp_path, day, budget=Budget(max_requests=200, max_pages=100, max_records=1)
    )
    rows = report(bundle, staging)
    pending = diagnostics(bundle, staging)
    stopped = [entry for entry in ledger.entries if entry.budget_stopped]
    assert stopped, "the budget must have cut something for this test to mean anything"
    for entry in stopped:
        if entry.date_state == "confirmed_in":
            assert rows[entry.number].source_issue == "采集预算中断，未完成详情或扇出"
        else:
            assert entry.number not in rows
            assert "采集预算中断" in pending[entry.number].reason


# --- screening reasons come from the archive ----------------------------------


def test_an_exclusion_is_diagnosed_with_the_archived_reason(tmp_path):
    day = Day(pages={(REPO, 1): [item(1)]}, details={(REPO, 1): detail(1)})
    bundle, ledger, staging = collect(
        tmp_path,
        day,
        candidate_policy="selected-v1",
        selected_records=[],
        screening_receipts=[receipt(record_id(1))],
    )
    (entry,) = ledger.entries
    assert entry.disposition == "screened_out"

    assert report(bundle, staging) == {}
    (row,) = diagnostics(bundle, staging).values()
    assert "历史或策略筛选排除" in row.reason
    assert "相关性排除：" not in row.reason


def test_a_search_plan_cannot_contradict_the_archive(tmp_path):
    day = Day(pages={(REPO, 1): [item(1)]}, details={(REPO, 1): detail(1)})
    bundle, _, staging = collect(
        tmp_path,
        day,
        candidate_policy="selected-v1",
        selected_records=[],
        screening_receipts=[receipt(record_id(1))],
    )
    plan = [{"record_id": record_id(1), "verdict": "relevant", "reason": "看起来相关"}]
    with pytest.raises(ValueError, match="disagrees with the archived receipt"):
        merged_pr_inventory(bundle, staging, snapshot_v1(bundle), plan)
    with pytest.raises(ValueError, match="disagrees with the archived receipt"):
        report_diagnostics(bundle, staging, plan)


def test_a_search_plan_for_another_collection_is_rejected(tmp_path):
    day = Day(pages={(REPO, 1): [item(1)]}, details={(REPO, 1): detail(1)})
    bundle, _, staging = collect(tmp_path, day)
    plan = [{"record_id": record_id(999), "verdict": "relevant", "reason": "别的归档"}]
    with pytest.raises(ValueError, match="never discovered"):
        merged_pr_inventory(bundle, staging, snapshot_v1(bundle), plan)


def test_an_agreeing_plan_is_accepted(tmp_path):
    day = Day(pages={(REPO, 1): [item(1)]}, details={(REPO, 1): detail(1)})
    bundle, _, staging = collect(
        tmp_path,
        day,
        candidate_policy="selected-v1",
        selected_records=[],
        screening_receipts=[receipt(record_id(1))],
    )
    plan = [{"record_id": record_id(1), "verdict": "irrelevant", "reason": "同上"}]
    (row,) = report_diagnostics(bundle, staging, plan)
    assert "外部筛选计划一致" in row.reason


# --- republishing from the archive agrees with the run ------------------------


def test_republishing_from_the_archive_matches_the_run_that_produced_it(tmp_path):
    day = Day(
        pages={(REPO, 1): [item(1), item(2, "2026-11-05T08:00:00Z"), item(3)]},
        details={(REPO, 1): detail(1), (REPO, 3): detail(3, "2026-11-05T08:00:00Z")},
    )
    bundle, _, staging = collect(tmp_path, day)
    # Projection at run time, before publication: `save_collection` *moves* staging into the
    # archive, so reading staging afterwards would test a directory that no longer exists.
    at_run_time = (report(bundle, staging), diagnostics(bundle, staging))
    saved = save_collection(bundle, staging, tmp_path / "saved")

    # `run --collect` executes with a fresh plan directory; `--collection` reads an archive.
    # Both must land on the same rows, because the reasons live in the archive, not the plan.
    assert at_run_time == (report(bundle, saved), diagnostics(bundle, saved))


# --- the projection is complete and disjoint ----------------------------------


def test_report_and_diagnostics_partition_the_ledger(tmp_path):
    day = Day(
        pages={(REPO, 1): [item(1), item(2, "2026-11-05T08:00:00Z"), item(3), item(4)]},
        details={
            (REPO, 1): detail(1),
            (REPO, 3): detail(3, "2026-11-05T08:00:00Z"),
            (REPO, 4): detail(5),  # identity mismatch
        },
    )
    bundle, ledger, staging = collect(tmp_path, day)

    listed = set(report(bundle, staging))
    pending = set(diagnostics(bundle, staging))
    every = {entry.number for entry in ledger.entries}
    assert not listed & pending
    assert listed | pending == every
    assert {e.number for e in ledger.entries if e.date_state == "confirmed_in"} <= listed
    assert {e.number for e in ledger.entries if e.date_state != "confirmed_in"} <= pending

    note = diagnostics_note(report_diagnostics(bundle, staging))
    assert note and "未进入本日清单" in note
    assert f"{len(pending)} 个候选" in note


def test_the_diagnostic_note_names_every_date_state(tmp_path):
    day = Day(
        pages={(REPO, 1): [item(1), item(2, "2026-11-05T08:00:00Z")]},
        details={(REPO, 1): detail(1, "2026-11-05T08:00:00Z")},
    )
    bundle, _, staging = collect(tmp_path, day)
    rows = report_diagnostics(bundle, staging)
    assert {row.date_state for row in rows} == {"index_only_out", "confirmed_out"}
    note = diagnostics_note(rows)
    assert "日期未确认 1 项" in note and "日期已核实 1 项" in note


def test_failed_irrelevant_receipt_is_not_reported_as_a_verified_exclusion(tmp_path):
    rid = record_id(1)
    receipt = ScreeningReceipt(
        record_id=rid,
        verdict="irrelevant",
        reason="Model output could not be verified",
        outcome="failed",
        input_sha256="0" * 64,
        policy_version="model-screen-v2",
    )
    # The search item is in-window, but the detail cannot be retrieved.
    day = Day(pages={(REPO, 1): [item(1)]})
    bundle, _, staging = collect(
        tmp_path,
        day,
        candidate_policy="selected-v1",
        selected_records=[rid],
        screening_receipts=[receipt],
    )
    (row,) = diagnostics(bundle, staging).values()
    assert row.date_state == "index_only_in"
    assert "相关性排除" not in row.reason
    assert "相关性判定：irrelevant（failed）" in row.reason


def test_confirmed_report_does_not_promote_failed_irrelevant_verdict(tmp_path):
    rid = record_id(1)
    receipt = ScreeningReceipt(
        record_id=rid,
        verdict="irrelevant",
        reason="Citation failed validation",
        outcome="failed",
        input_sha256="0" * 64,
        policy_version="model-screen-v2",
    )
    day = Day(pages={(REPO, 1): [item(1)]}, details={(REPO, 1): detail(1)})
    bundle, _, staging = collect(
        tmp_path,
        day,
        candidate_policy="selected-v1",
        selected_records=[rid],
        screening_receipts=[receipt],
    )
    candidate = report(bundle, staging)[1]
    assert candidate.screening == "uncertain"
    assert candidate.exclusion_reason is None
    assert "初筛未验证（failed）" in candidate.source_issue
