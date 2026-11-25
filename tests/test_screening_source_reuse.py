"""Screening source identities survive collection-local response ID reassignment."""

import hashlib
import json

import httpx
import pytest
from test_candidate_ledger import DAY, NOW, REPO, Day, detail, item

from sage_vllm_daily.daily_report.production import merged_pr_inventory
from sage_vllm_daily.retrieval.budget import BudgetLedger
from sage_vllm_daily.retrieval.contracts import (
    Budget,
    GitHubSource,
    ReportSelection,
    RetrievalRequest,
    ScreenCitation,
    ScreeningReceipt,
    Window,
)
from sage_vllm_daily.retrieval.github import collect_github
from sage_vllm_daily.retrieval.storage import replay_collection, save_collection, snapshot_v1
from sage_vllm_daily.retrieval.transport import RawRecorder

QUOTE = "Only documentation changed."


def archive_detail(root, number, body=QUOTE):
    recorder = RawRecorder(root, BudgetLedger(Budget()), now=lambda: NOW)
    return recorder.record(
        source_type="github",
        url=f"https://api.github.com/repos/{REPO}/pulls/{number}",
        status=200,
        headers={},
        body=json.dumps({**detail(number), "body": body}).encode(),
        page_offset=0,
    )


def request_for(raw, *, shared=False):
    citation = ScreenCitation(
        segment_id="s1",
        quote=QUOTE,
        start=0,
        end=len(QUOTE),
        sha256=hashlib.sha256(QUOTE.encode()).hexdigest(),
        response_id=raw.response_id,
        source_field="/body",
    )
    receipt = ScreeningReceipt(
        record_id=f"github:pull:{REPO}:1",
        verdict="relevant" if shared else "irrelevant",
        reason="Documented comparison",
        stage="bounded_review",
        outcome="judged",
        input_sha256="0" * 64,
        input_rule_version="screen-input-v2",
        policy_version="editorial-v2",
        citations=[citation],
        report_selection=ReportSelection(
            status="duplicate",
            reason="The same work was reported before",
            prior_record_ids=[f"github:pull:{REPO}:99"],
            evidence=citation,
        )
        if shared
        else None,
    )
    return RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[
            GitHubSource(
                repositories=[REPO],
                discovery_scope="merged",
                candidate_policy="selected-v1",
                selected_records=[],
                screening_receipts=[receipt],
            )
        ],
    )


def collect(request, tmp_path, roots):
    search = item(1)
    search["body"] = QUOTE
    day = Day(pages={(REPO, 1): [search]})
    with httpx.Client(transport=httpx.MockTransport(day)) as client:
        bundle = collect_github(
            request,
            tmp_path / "staging",
            client=client,
            now=lambda: NOW,
            reuse_roots=roots,
        )
    assert day.pulls == [], "excluded PR evidence is copied without a fresh detail request"
    return bundle


@pytest.mark.parametrize("shared", [False, True])
def test_rebinds_colliding_ids_and_preserves_missing_exclusion_sources(tmp_path, shared):
    wrong = tmp_path / "another-plan"
    plan = tmp_path / "plan"
    other = archive_detail(wrong, 2)
    original = archive_detail(plan, 1)
    assert other.response_id == original.response_id
    request = request_for(original, shared=shared)
    if shared:
        receipt = request.sources[0].screening_receipts[0]
        assert receipt.citations[0] is receipt.report_selection.evidence

    bundle = collect(request, tmp_path, [wrong, plan])
    receipt = bundle.request.sources[0].screening_receipts[0]
    assert receipt.citations[0].response_id != original.response_id
    by_id = {raw.response_id: raw for raw in bundle.raw_responses}
    bound = by_id[receipt.citations[0].response_id]
    assert str(bound.url).endswith("/pulls/1")
    assert bound.body_sha256 == original.body_sha256
    assert bound.origin == "cache"
    assert request.sources[0].screening_receipts[0].citations[0].response_id == original.response_id
    if shared:
        assert receipt.report_selection.evidence.response_id == bound.response_id

    saved = save_collection(bundle, tmp_path / "staging", tmp_path / "saved")
    replayed = replay_collection(saved)
    assert replayed.request == bundle.request
    (candidate,) = merged_pr_inventory(replayed, saved, snapshot_v1(replayed))
    assert candidate.exclusion_reason


def test_a_same_quote_from_another_pr_cannot_supply_the_receipt(tmp_path):
    plan = tmp_path / "plan"
    unrelated = archive_detail(plan, 2)
    request = request_for(unrelated)
    with pytest.raises(ValueError, match="no unambiguous source"):
        collect(request, tmp_path, [plan])


def test_colliding_ids_with_ambiguous_source_versions_are_rejected(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    original = archive_detail(first, 1)
    archive_detail(second, 1, QUOTE + "\nA later description has different context.")
    request = request_for(original)
    with pytest.raises(ValueError, match="no unambiguous source"):
        collect(request, tmp_path, [first, second])
