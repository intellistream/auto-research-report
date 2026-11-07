from datetime import date, datetime, timezone

import httpx
import pytest

from sage_vllm_daily.retrieval.contracts import GitHubSource, RetrievalRequest, Window
from sage_vllm_daily.retrieval.github import collect_github


def test_daily_discovery_uses_only_half_open_merged_queries(tmp_path):
    requests = []

    def responder(request):
        requests.append(request)
        return httpx.Response(
            200, json={"total_count": 0, "incomplete_results": False, "items": []}
        )

    window = Window.for_day(date(2026, 11, 6))
    request = RetrievalRequest(window=window, sources=[GitHubSource(discovery_scope="merged")])
    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        result = collect_github(
            request,
            tmp_path,
            client=client,
            now=lambda: datetime(2026, 11, 7, tzinfo=timezone.utc),
            sleep=lambda _: None,
        )
    assert result.status == "complete"
    assert len(requests) == 2
    for request in requests:
        query = request.url.params["q"]
        # One range qualifier, inclusive end derived from the half-open window. Two
        # `merged:` qualifiers in one query silently cancel the date constraint.
        assert query.count("merged:") == 1
        assert "merged:>=2026" not in query and "merged:<2026" not in query
        assert "merged:2026-11-05T16:00:00Z..2026-11-06T15:59:59Z" in query
        assert all(word not in query for word in ("created:", "closed:", "updated:"))
    assert {query.repository for query in result.queries} == {
        "vllm-project/vllm",
        "vllm-project/vllm-ascend",
    }


def test_merged_empty_archive_replays(tmp_path):
    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

    request = RetrievalRequest(
        window=Window.for_day(date(2026, 11, 6)), sources=[GitHubSource(discovery_scope="merged")]
    )
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, json={"total_count": 0, "incomplete_results": False, "items": []}
            )
        )
    ) as client:
        staging = tmp_path / "staging"
        result = collect_github(
            request,
            staging,
            client=client,
            now=lambda: datetime(2026, 11, 7, tzinfo=timezone.utc),
            sleep=lambda _: None,
        )
        path = save_collection(result, staging, tmp_path / "saved")
    assert replay_collection(path) == result


def test_detail_merged_at_filters_before_deep_retrieval_and_replays(tmp_path):
    from test_github_retrieval import pr

    from sage_vllm_daily.retrieval.contracts import Budget
    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

    requests = []
    merged = {
        1: "2026-11-05T16:00:00Z",  # inclusive start
        2: "2026-11-06T15:59:59.999999Z",  # before end
        3: "2026-11-06T16:00:00Z",  # exclusive end
        4: "2026-11-05T15:59:59Z",  # previous day
        5: None,  # search false positive, no merge proof
    }

    def response(request):
        requests.append(request.url.path)
        if request.url.path == "/search/issues":
            return httpx.Response(
                200,
                json={
                    "total_count": 5,
                    "incomplete_results": False,
                    "items": [dict(number=n, title="[Perf] faster kernel") for n in merged],
                },
            )
        for number, timestamp in merged.items():
            if request.url.path.endswith(f"/pulls/{number}"):
                row = pr(number)
                row.update(
                    merged_at=timestamp,
                    closed_at=timestamp,
                    created_at="2026-11-05T15:00:00Z",
                    updated_at="2026-11-07T00:00:00Z",
                )
                return httpx.Response(200, json=row)
        return httpx.Response(200, json=[])

    request = RetrievalRequest(
        window=Window.for_day(date(2026, 11, 6)),
        sources=[GitHubSource(repositories=["vllm-project/vllm"], discovery_scope="merged")],
        budget=Budget(max_requests=100),
    )
    staging = tmp_path / "staging"
    with httpx.Client(transport=httpx.MockTransport(response)) as client:
        bundle = collect_github(
            request,
            staging,
            client=client,
            now=lambda: datetime(2026, 11, 8, tzinfo=timezone.utc),
            sleep=lambda _: None,
        )
    assert {r.metadata.pr_number for r in bundle.records} == {1, 2}
    assert all(f"/pulls/{n}/reviews" not in requests for n in (3, 4, 5))
    assert bundle.status != "complete" and any(
        f.code == "invalid_merged_at" for f in bundle.failures
    )
    assert replay_collection(save_collection(bundle, staging, tmp_path / "saved")) == bundle


def test_outside_merge_does_not_consume_shared_arxiv_record_budget(tmp_path):
    from test_arxiv_adapter import entry, feed
    from test_github_retrieval import pr

    from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
    from sage_vllm_daily.retrieval.contracts import ArxivSource, Budget
    from sage_vllm_daily.retrieval.dispatch import collect_sources
    from sage_vllm_daily.retrieval.github import make_github_adapter
    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

    window = Window.for_day(date(2026, 10, 21))
    req = RetrievalRequest(
        window=window,
        sources=[
            GitHubSource(repositories=["vllm-project/vllm"], discovery_scope="merged"),
            ArxivSource(queries=['all:"x"']),
        ],
        budget=Budget(max_records=1),
    )

    def github(req):
        if req.url.path == "/search/issues":
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "incomplete_results": False,
                    "items": [{"number": 1, "title": "candidate"}],
                },
            )
        row = pr()
        row.update(merged_at="2026-10-20T01:00:00Z")
        return httpx.Response(200, json=row)

    with (
        httpx.Client(transport=httpx.MockTransport(github)) as g,
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, content=feed(entry(), 1, 0))
            )
        ) as a,
    ):

        def now():
            return datetime(2026, 10, 29, tzinfo=timezone.utc)

        staging = tmp_path / "staging"
        bundle = collect_sources(
            req,
            staging,
            adapters={
                "github": make_github_adapter(client=g, now=now, sleep=lambda _: None),
                "arxiv": make_arxiv_adapter(client=a, now=now, sleep=lambda _: None, page_size=1),
            },
            now=now,
        )
    assert bundle.status == "complete" and [r.source_type for r in bundle.records] == ["arxiv"]
    assert replay_collection(save_collection(bundle, staging, tmp_path / "saved")) == bundle


def test_missing_merge_time_failure_cannot_be_erased_from_archive(tmp_path):
    from test_github_retrieval import pr

    from sage_vllm_daily.retrieval.contracts import CollectionBundle
    from sage_vllm_daily.retrieval.replay_dispatch import verify_reconstruction
    from sage_vllm_daily.retrieval.storage import REPLAY_ADAPTERS

    def responder(request):
        if request.url.path == "/search/issues":
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "incomplete_results": False,
                    "items": [{"number": 1, "title": "candidate"}],
                },
            )
        row = pr()
        row["merged_at"] = None
        return httpx.Response(200, json=row)

    request = RetrievalRequest(
        window=Window.for_day(date(2026, 10, 24)),
        sources=[GitHubSource(repositories=["vllm-project/vllm"], discovery_scope="merged")],
    )
    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        bundle = collect_github(
            request,
            tmp_path,
            client=client,
            now=lambda: datetime(2026, 10, 26, tzinfo=timezone.utc),
            sleep=lambda _: None,
        )
    assert any(f.code == "invalid_merged_at" for f in bundle.failures)
    data = bundle.model_dump()
    data["failures"] = []
    data["status"] = "complete"
    data["source_outcomes"][0]["status"] = "complete"
    forged = CollectionBundle.model_validate(data)
    with pytest.raises(ValueError, match="invalid merged"):
        verify_reconstruction(forged, tmp_path, adapters=REPLAY_ADAPTERS)


def test_new_half_open_trace_rejects_legacy_inclusive_url(tmp_path):
    from sage_vllm_daily.retrieval.contracts import CollectionBundle
    from sage_vllm_daily.retrieval.replay_dispatch import verify_reconstruction
    from sage_vllm_daily.retrieval.storage import REPLAY_ADAPTERS

    request = RetrievalRequest(
        window=Window.for_day(date(2026, 11, 6)),
        sources=[GitHubSource(repositories=["vllm-project/vllm"], discovery_scope="merged")],
    )
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, json={"total_count": 0, "incomplete_results": False, "items": []}
            )
        )
    ) as client:
        bundle = collect_github(
            request,
            tmp_path,
            client=client,
            now=lambda: datetime(2026, 11, 7, tzinfo=timezone.utc),
            sleep=lambda _: None,
        )
    data = bundle.model_dump(mode="json")
    old_query = "repo:vllm-project/vllm is:pr merged:2026-11-05T16:00:00Z..2026-11-06T16:00:00Z"
    data["raw_responses"][0]["url"] = str(
        httpx.URL(data["raw_responses"][0]["url"]).copy_set_param("q", old_query)
    )
    forged = CollectionBundle.model_validate(data)
    with pytest.raises(ValueError, match="Archived search URL"):
        verify_reconstruction(forged, tmp_path, adapters=REPLAY_ADAPTERS)


# --- merged_at boundary matrix ---------------------------------------------

DAY = date(2026, 11, 6)


def _stamp(value):
    """GitHub reports second-precision UTC; keep the fixture in the same currency."""
    if value is None or isinstance(value, str):
        return value
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _one_candidate(tmp_path, *, zone, merged_at, created_at="2026-11-01T00:00:00Z"):
    """Collect a single candidate whose detail carries `merged_at`."""
    from test_github_retrieval import pr

    merged_at = _stamp(merged_at)
    created_at = _stamp(created_at)

    def responder(request):
        if request.url.path == "/search/issues":
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "incomplete_results": False,
                    "items": [{"number": 1, "title": "candidate"}],
                },
            )
        if not request.url.path.endswith("/pulls/1"):
            return httpx.Response(200, json=[])
        row = pr()
        row.update(merged_at=merged_at, closed_at=merged_at, created_at=created_at)
        return httpx.Response(200, json=row)

    request = RetrievalRequest(
        window=Window.for_day(DAY, zone),
        sources=[GitHubSource(repositories=["vllm-project/vllm"], discovery_scope="merged")],
    )
    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        return collect_github(
            request,
            tmp_path,
            client=client,
            now=lambda: datetime(2026, 11, 9, tzinfo=timezone.utc),
            sleep=lambda _: None,
        )


@pytest.mark.parametrize("zone", ["UTC", "Asia/Shanghai"])
@pytest.mark.parametrize(
    "case, expected",
    [
        ("start", True),  # merged exactly at the window start
        ("before_end", True),  # one instant before the exclusive end
        ("at_end", False),  # exactly at the exclusive end
        ("before_window", False),  # merged the day before
        ("after_window", False),  # merged the day after
        ("not_merged", False),  # search said merged, detail has no merge time
    ],
)
def test_merged_at_boundaries_follow_the_half_open_window(tmp_path, zone, case, expected):
    from datetime import timedelta

    window = Window.for_day(DAY, zone)
    merged_at = {
        "start": window.start,
        "before_end": window.end_exclusive - timedelta(seconds=1),
        "at_end": window.end_exclusive,
        "before_window": window.start - timedelta(seconds=1),
        "after_window": window.end_exclusive + timedelta(seconds=1),
        "not_merged": None,
    }[case]

    bundle = _one_candidate(tmp_path, zone=zone, merged_at=merged_at)
    assert bool(bundle.records) is expected
    if case == "not_merged":
        assert any(f.code == "invalid_merged_at" for f in bundle.failures), (
            "a missing merge time must be an auditable failure, not a silent empty result"
        )


@pytest.mark.parametrize("zone", ["UTC", "Asia/Shanghai"])
def test_creation_time_does_not_decide_membership(tmp_path, zone):
    """Only the merge date matters: old PRs merged today are in, new ones unmerged are out."""
    from datetime import timedelta

    window = Window.for_day(DAY, zone)
    outside_creation = _one_candidate(
        tmp_path / "old",
        zone=zone,
        merged_at=window.start + timedelta(hours=1),
        created_at="2025-01-01T00:00:00Z",
    )
    inside_creation = _one_candidate(
        tmp_path / "new",
        zone=zone,
        merged_at=window.start - timedelta(days=1),
        created_at=window.start + timedelta(hours=1),
    )
    assert outside_creation.records, "created last year but merged today is in"
    assert not inside_creation.records, "created today but merged before the window is out"


def test_merged_search_false_positive_never_reaches_the_fan_out(tmp_path):
    """Order is: merged discovery -> merged_at proof -> reservation -> fan-out."""
    from test_github_retrieval import pr

    requests = []

    def responder(request):
        requests.append(request.url.path)
        if request.url.path == "/search/issues":
            return httpx.Response(
                200,
                json={
                    "total_count": 2,
                    "incomplete_results": False,
                    "items": [
                        {"number": 1, "title": "Speed up the KV cache"},
                        {"number": 2, "title": "Speed up the KV cache"},
                    ],
                },
            )
        if request.url.path.count("/") == 5 and "/pulls/" in request.url.path:
            row = pr(int(request.url.path.rsplit("/", 1)[-1]))
            # Pull request 2 is a search false positive: merged the previous day.
            row.update(
                merged_at="2026-11-05T08:00:00Z" if row["number"] == 2 else "2026-11-06T08:00:00Z"
            )
            return httpx.Response(200, json=row)
        return httpx.Response(200, json=[])

    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=["vllm-project/vllm"], discovery_scope="merged")],
    )
    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        bundle = collect_github(
            request,
            tmp_path,
            client=client,
            now=lambda: datetime(2026, 11, 9, tzinfo=timezone.utc),
            sleep=lambda _: None,
        )
    assert [r.metadata.pr_number for r in bundle.records] == [1]
    assert not any("/pulls/2/reviews" in path for path in requests)
    assert not any("/pulls/2/commits" in path for path in requests)
    assert "github:pull:vllm-project/vllm:2" not in {d.record_id for d in bundle.discoveries}
    # The search page said nothing about PR 2's merge date, so it was fetched; the detail
    # rejected it. The count stays in the archive instead of the candidate vanishing.
    assert any(
        "1 more were excluded after their detail disagreed" in note
        for note in bundle.coverage_limitations
    )


# --- Gate B: a candidate may not vanish without a recorded reason ----------


def _one_detail(tmp_path, *, row):
    """Collect one search hit whose detail is whatever `row` says."""

    def responder(request):
        if request.url.path == "/search/issues":
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "incomplete_results": False,
                    "items": [{"number": 1, "title": "Speed up the KV cache"}],
                },
            )
        if request.url.path == "/repos/vllm-project/vllm/pulls/1":
            return httpx.Response(200, json=row)
        return httpx.Response(200, json=[])

    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=["vllm-project/vllm"], discovery_scope="merged")],
    )
    staging = tmp_path / "staging"
    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        return collect_github(
            request,
            staging,
            client=client,
            now=lambda: datetime(2026, 11, 9, tzinfo=timezone.utc),
            sleep=lambda _: None,
        )


def test_detail_naming_another_pull_request_is_a_failure_not_a_silent_drop(tmp_path):
    """A detail that answers for PR 2 when PR 1 was asked for proves nothing."""
    from test_github_retrieval import pr

    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

    row = pr(2)
    row.update(merged_at="2026-11-06T08:00:00Z")
    bundle = _one_detail(tmp_path, row=row)

    assert bundle.records == []
    failures = [f for f in bundle.failures if f.code == "detail_identity_mismatch"]
    assert len(failures) == 1
    assert failures[0].scope == "github:pull:vllm-project/vllm:1"
    assert failures[0].response_id, "a failure without the response id cannot be audited"
    assert [d.resolution for d in bundle.discoveries] == ["fetch_failed"]
    assert bundle.status != "complete"
    staging = tmp_path / "staging"
    assert replay_collection(save_collection(bundle, staging, tmp_path / "saved")) == bundle


def test_detail_without_its_own_number_is_a_failure(tmp_path):
    from test_github_retrieval import pr

    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

    row = pr(1)
    row.pop("number")
    row.update(merged_at="2026-11-06T08:00:00Z")
    bundle = _one_detail(tmp_path, row=row)

    assert bundle.records == []
    assert [f.code for f in bundle.failures] == ["detail_identity_missing"]
    staging = tmp_path / "staging"
    assert replay_collection(save_collection(bundle, staging, tmp_path / "saved")) == bundle


def test_erasing_a_detail_from_the_archive_cannot_make_a_candidate_disappear(tmp_path):
    """An out-of-window candidate is excluded by the detail. Remove the detail, and the
    archive no longer explains the exclusion — so replay must refuse it."""
    from test_github_retrieval import pr

    from sage_vllm_daily.retrieval.contracts import CollectionBundle
    from sage_vllm_daily.retrieval.replay_dispatch import verify_reconstruction
    from sage_vllm_daily.retrieval.storage import REPLAY_ADAPTERS, save_collection

    row = pr(1)
    row.update(merged_at="2026-11-05T08:00:00Z", closed_at="2026-11-05T08:00:00Z")
    bundle = _one_detail(tmp_path, row=row)
    assert bundle.records == [] and bundle.failures == []
    staging = tmp_path / "staging"
    save_collection(bundle, staging, tmp_path / "saved")

    data = bundle.model_dump()
    data["raw_responses"] = [
        raw
        for raw in data["raw_responses"]
        if not str(raw["url"]).endswith("/repos/vllm-project/vllm/pulls/1")
    ]
    forged = CollectionBundle.model_validate(data)
    with pytest.raises(ValueError, match="merge-eligibility"):
        verify_reconstruction(forged, tmp_path / "saved", adapters=REPLAY_ADAPTERS)


def test_replay_rejects_the_two_qualifier_query_that_started_this_issue(tmp_path):
    """The P0 regression guard: an archive written with `merged:>=A merged:<B` must not
    replay as if it had been bounded."""
    from sage_vllm_daily.retrieval.contracts import CollectionBundle
    from sage_vllm_daily.retrieval.replay_dispatch import verify_reconstruction
    from sage_vllm_daily.retrieval.storage import REPLAY_ADAPTERS

    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=["vllm-project/vllm"], discovery_scope="merged")],
    )
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, json={"total_count": 0, "incomplete_results": False, "items": []}
            )
        )
    ) as client:
        bundle = collect_github(
            request,
            tmp_path,
            client=client,
            now=lambda: datetime(2026, 11, 9, tzinfo=timezone.utc),
            sleep=lambda _: None,
        )
    data = bundle.model_dump(mode="json")
    broken = (
        "repo:vllm-project/vllm is:pr is:merged "
        "merged:>=2026-11-05T16:00:00Z merged:<2026-11-06T16:00:00Z"
    )
    data["raw_responses"][0]["url"] = str(
        httpx.URL(data["raw_responses"][0]["url"]).copy_set_param("q", broken)
    )
    with pytest.raises(ValueError, match="Archived search URL"):
        verify_reconstruction(
            CollectionBundle.model_validate(data), tmp_path, adapters=REPLAY_ADAPTERS
        )


@pytest.mark.parametrize("zone", ["UTC", "Asia/Shanghai"])
@pytest.mark.parametrize(
    "case, merged_offset, created_at, expected",
    [
        # A pull request opened yesterday and merged today is today's news.
        ("merged_today_created_yesterday", 3600, "2026-11-05T20:00:00Z", True),
        # Opened and merged the same day: still one merge inside the window.
        ("opened_and_merged_today", 7200, "2026-11-06T01:00:00Z", True),
        # Merged yesterday, active today: the comment is out of this scope.
        ("merged_yesterday", -7200, "2026-11-01T00:00:00Z", False),
    ],
)
def test_the_daily_candidate_matrix(tmp_path, zone, case, merged_offset, created_at, expected):
    """`merged` scope admits a pull request by its merge instant only, in both zones."""
    from datetime import timedelta

    window = Window.for_day(DAY, zone)
    bundle = _one_candidate(
        tmp_path / case,
        zone=zone,
        merged_at=window.start + timedelta(seconds=merged_offset),
        created_at=created_at,
    )
    assert bool(bundle.records) is expected, case


def test_failed_fanout_still_preserves_reserved_merged_pr(tmp_path):
    """Five failed list calls must not look like an unreserved PR detail."""
    from test_github_retrieval import pr

    from sage_vllm_daily.retrieval.contracts import Budget, RetryPolicy
    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

    merged_at = "2026-11-06T08:00:00Z"
    # Candidate priority visits the higher PR number first: 2 is reserved, while
    # 1 is fetched next but cannot reserve a second record.
    called = []

    def responder(request):
        path = request.url.path
        called.append(path)
        if path == "/search/issues":
            return httpx.Response(
                200,
                json={
                    "total_count": 2,
                    "incomplete_results": False,
                    "items": [
                        {
                            "number": n,
                            "title": "Optimize kernel",
                            "pull_request": {"merged_at": merged_at},
                        }
                        for n in (1, 2)
                    ],
                },
            )
        if path in {f"/repos/vllm-project/vllm/pulls/{n}" for n in (1, 2)}:
            number = int(path.rsplit("/", 1)[-1])
            item = pr(number)
            item.update(merged_at=merged_at, closed_at=merged_at)
            return httpx.Response(200, json=item)
        if "/2/" in path:
            return httpx.Response(503, json={"message": "temporary failure"})
        raise AssertionError("PR 1 must not be fanned out after record budget exhaustion")

    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=["vllm-project/vllm"], discovery_scope="merged")],
        budget=Budget(max_records=1, max_requests=40),
        retry=RetryPolicy(max_attempts=1),
    )
    staging = tmp_path / "run"
    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        bundle = collect_github(
            request,
            staging,
            client=client,
            now=lambda: datetime(2026, 11, 9, tzinfo=timezone.utc),
            sleep=lambda _: None,
        )
    assert [record.metadata.pr_number for record in bundle.records] == [2]
    assert any(f.code == "record_budget" for f in bundle.failures)
    assert len([raw for raw in bundle.raw_responses if raw.status_code == 503]) == 5
    assert all(f"/pulls/1/{kind}" not in called for kind in ("reviews", "comments", "commits"))
    assert bundle.status == "partial"
    saved = save_collection(bundle, staging, tmp_path / "archive")
    assert replay_collection(saved) == bundle


def test_replay_rejects_duplicate_merge_eligibility_failure(tmp_path):
    """A forged duplicate Failure is not equivalent to an honest archive."""
    from test_github_retrieval import pr

    from sage_vllm_daily.retrieval.contracts import CollectionBundle
    from sage_vllm_daily.retrieval.replay_dispatch import verify_reconstruction
    from sage_vllm_daily.retrieval.storage import REPLAY_ADAPTERS

    row = pr(2)
    row["merged_at"] = "2026-11-06T08:00:00Z"
    bundle = _one_detail(tmp_path, row=row)
    assert [failure.code for failure in bundle.failures] == ["detail_identity_mismatch"]
    forged = bundle.model_dump()
    forged["failures"].append(dict(forged["failures"][0]))
    with pytest.raises(ValueError, match="merge-eligibility"):
        verify_reconstruction(
            CollectionBundle.model_validate(forged),
            tmp_path / "staging",
            adapters=REPLAY_ADAPTERS,
        )


def test_merged_report_inventory_uses_detail_merge_time_without_crashing(tmp_path):
    """Conflicting search and detail dates may not abort the whole daily report."""
    from test_github_retrieval import pr

    from sage_vllm_daily.daily_report.production import merged_pr_inventory
    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection, snapshot_v1

    window = Window.for_day(date(2026, 11, 3))
    announced = "2026-11-03T08:00:00Z"

    for number, authoritative in (
        (1, "2026-11-03T08:01:00Z"),  # still within the day
        (2, "2026-11-03T16:00:00Z"),  # precisely on the next-day boundary
    ):

        def responder(request):
            if request.url.path == "/search/issues":
                return httpx.Response(
                    200,
                    json={
                        "total_count": 1,
                        "incomplete_results": False,
                        "items": [
                            {
                                "number": number,
                                "title": "Reduce inference overhead",
                                "pull_request": {"merged_at": announced},
                            }
                        ],
                    },
                )
            if request.url.path == f"/repos/vllm-project/vllm/pulls/{number}":
                row = pr(number)
                row.update(
                    merged_at=authoritative,
                    closed_at=authoritative,
                    created_at="2026-11-01T00:00:00Z",
                )
                return httpx.Response(200, json=row)
            return httpx.Response(200, json=[])

        root = tmp_path / str(number)
        staging = root / "staging"
        req = RetrievalRequest(
            window=window,
            sources=[
                GitHubSource(
                    repositories=["vllm-project/vllm"],
                    discovery_scope="merged",
                )
            ],
        )
        with httpx.Client(transport=httpx.MockTransport(responder)) as client:
            bundle = collect_github(
                req,
                staging,
                client=client,
                now=lambda: datetime(2026, 11, 5, tzinfo=timezone.utc),
                sleep=lambda _: None,
            )
        archive = save_collection(bundle, staging, root / "archive")
        assert replay_collection(archive) == bundle
        inventory = merged_pr_inventory(bundle, archive, snapshot_v1(bundle))
        if number == 1:
            assert len(inventory) == 1
            assert inventory[0].event_id
            assert "以详情为准" in inventory[0].source_issue
        else:
            assert inventory == []
            assert not bundle.records
            assert any(
                "excluded after their detail disagreed" in note
                for note in bundle.coverage_limitations
            )


def test_replay_accepts_legacy_inclusive_merged_archive(tmp_path):
    """Older mainline merged archives used an inclusive QueryTrace interval."""
    from sage_vllm_daily.retrieval.contracts import CollectionBundle
    from sage_vllm_daily.retrieval.search_query import build_query
    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

    request = RetrievalRequest(
        window=Window.for_day(date(2026, 11, 6)),
        sources=[
            GitHubSource(
                repositories=["vllm-project/vllm"], discovery_scope="merged"
            )
        ],
    )
    staging = tmp_path / "staging"

    def empty_search(_):
        return httpx.Response(
            200, json={"total_count": 0, "incomplete_results": False, "items": []}
        )

    with httpx.Client(transport=httpx.MockTransport(empty_search)) as client:
        bundle = collect_github(
            request,
            staging,
            client=client,
            now=lambda: datetime(2026, 11, 7, tzinfo=timezone.utc),
            sleep=lambda _: None,
        )
    legacy = bundle.model_dump(mode="json")
    trace = legacy["queries"][0]
    trace["end_inclusive"] = trace.pop("end_exclusive")
    # The legacy collector searched through the declared inclusive end.
    old_q = build_query(
        "vllm-project/vllm",
        "merged",
        request.window.start,
        request.window.end_exclusive,
        exclusive=False,
    )
    legacy["raw_responses"][0]["url"] = str(
        httpx.URL(legacy["raw_responses"][0]["url"]).copy_set_param("q", old_q)
    )
    older = CollectionBundle.model_validate(legacy)
    archive = save_collection(older, staging, tmp_path / "legacy")
    assert replay_collection(archive) == older
