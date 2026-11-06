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
    assert any("merged_at outside the window" in note for note in bundle.coverage_limitations)
