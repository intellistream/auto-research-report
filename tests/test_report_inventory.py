"""S3: the report's candidate list is a projection of the ledger, not a re-walk.

Two views exist and must not be confused:

* `audit_inventory` — every candidate, with its evidence and its fate. Never rendered.
* `merged_pr_inventory` — the report's rows. It drops exactly the two out-of-range states
  and keeps everything else, including failures and budget stops, so a run cannot lose a
  candidate without a line in the outcome table.
"""

from test_candidate_ledger import REPO, Day, collect, detail, item

from sage_vllm_daily.retrieval.storage import save_collection


# --- S3: audit inventory is not the report's candidate list -------------------
def _report(bundle, root):
    from sage_vllm_daily.daily_report.production import merged_pr_inventory
    from sage_vllm_daily.retrieval.storage import snapshot_v1

    return merged_pr_inventory(bundle, root, snapshot_v1(bundle))


def test_an_unverified_exclusion_never_becomes_a_pending_report_item(tmp_path):
    day = Day(
        pages={(REPO, 1): [item(1), item(2, "2026-11-05T08:00:00Z")]},
        details={(REPO, 1): detail(1)},
    )
    bundle, ledger, staging = collect(tmp_path, day)
    saved = save_collection(bundle, staging, tmp_path / "saved")

    report = _report(bundle, saved)
    assert [candidate.pr_number for candidate in report] == [1]

    from sage_vllm_daily.daily_report.production import audit_inventory

    audit_ledger = audit_inventory(bundle, saved)
    audit = {entry.number: entry for entry in audit_ledger.entries}
    assert set(audit) == {1, 2}, "the audit view keeps the candidate the report drops"
    assert audit[2].disposition == "index_out_unverified"
    assert audit[2].index_merged_at is not None


def test_a_detail_proven_out_of_window_merge_is_not_reported(tmp_path):
    day = Day(
        pages={(REPO, 1): [item(1)]},
        details={(REPO, 1): detail(1, "2026-11-05T08:00:00Z")},
    )
    bundle, ledger, staging = collect(tmp_path, day)
    assert ledger.date_states["confirmed_out"] == 1
    assert _report(bundle, staging) == []


def test_a_failed_detail_stays_visible_as_a_pending_row(tmp_path):
    day = Day(pages={(REPO, 1): [item(1)]})  # no detail at all
    bundle, _, staging = collect(tmp_path, day)
    (candidate,) = _report(bundle, staging)
    assert candidate.pr_number == 1
    assert candidate.event_id is None
    assert "详情采集失败" in candidate.source_issue


def test_a_policy_exclusion_is_reported_as_excluded_not_pending(tmp_path):
    day = Day(pages={(REPO, 1): [item(1)]}, details={(REPO, 1): detail(1)})
    bundle, ledger, staging = collect(
        tmp_path, day, candidate_policy="selected-v1", selected_records=[]
    )
    (entry,) = ledger.entries
    assert entry.disposition == "screened_out"
    assert entry.policy == "excluded"
    (candidate,) = _report(bundle, staging)
    assert candidate.event_id is None
    assert "需核查排除依据" in candidate.source_issue
