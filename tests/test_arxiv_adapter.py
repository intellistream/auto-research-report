from datetime import date, datetime, timezone

import httpx
import pytest

from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
from sage_vllm_daily.retrieval.contracts import (
    ArxivSource,
    Budget,
    GitHubSource,
    QueryTrace,
    RetrievalRequest,
    Window,
)
from sage_vllm_daily.retrieval.dispatch import collect_sources
from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

NOW = datetime(2026, 10, 29, tzinfo=timezone.utc)
DAY = date(2026, 10, 21)
WINDOW = Window.for_day(DAY)


def entry(arxiv_id="2610.00001v1", published="2026-10-21T02:00:00Z", updated=None):
    updated = updated or published
    return (
        "<entry>"
        f"<id>https://arxiv.org/abs/{arxiv_id}</id>"
        "<title>KV cache study</title><summary>Abstract text</summary>"
        "<author><name>A. Author</name></author>"
        '<category term="cs.DC"/>'
        f"<published>{published}</published>"
        f"<updated>{updated}</updated>"
        "</entry>"
    )


def feed(entries, total, start, size=1):
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:os="http://a9.com/-/spec/opensearch/1.1/">'
        f"<os:totalResults>{total}</os:totalResults>"
        f"<os:startIndex>{start}</os:startIndex>"
        f"<os:itemsPerPage>{size}</os:itemsPerPage>"
        f"{entries}</feed>"
    ).encode()


def request(queries=('all:"KV cache"',), categories=("cs.DC",), **budget):
    return RetrievalRequest(
        window=WINDOW,
        sources=[ArxivSource(queries=list(queries), categories=list(categories))],
        budget=Budget(**budget),
    )


def collect(tmp_path, handler, req=None, page_size=1, **options):
    adapter = make_arxiv_adapter(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        now=lambda: NOW,
        sleep=lambda _: None,
        page_size=page_size,
        **options,
    )
    return collect_sources(req or request(), tmp_path, adapters={"arxiv": adapter}, now=lambda: NOW)


def paged(pages):
    """Serve one prepared Atom body per `start` offset."""

    def handler(req):
        offset = int(req.url.params["start"])
        return httpx.Response(200, content=pages[offset])

    return handler


def test_two_pages_complete_with_trace_and_records(tmp_path):
    handler = paged({0: feed(entry("2610.00001v1"), 2, 0), 1: feed(entry("2610.00002v1"), 2, 1)})
    bundle = collect(tmp_path, handler)
    assert bundle.status == "complete"
    assert bundle.schema_version == "1.1"
    assert len(bundle.records) == 2
    trace = bundle.queries[0]
    assert (trace.pages, trace.fetched, trace.total_count, trace.status) == (2, 2, 2, "complete")
    assert bundle.source_outcomes[0].status == "complete"
    assert bundle.source_outcomes[0].completed_scopes == 1
    assert all(m.kind == "paper_abstract" for m in bundle.materials)
    event = bundle.events[0]
    assert event.event_type == "first_submission" and event.time_basis == "arxiv_api.published"
    assert bundle.raw_responses[0].body_format == "atom"
    assert bundle.raw_responses[0].response_id.startswith("arxiv:response:")


def test_cross_query_dedup_keeps_both_query_ids(tmp_path):
    handler = paged({0: feed(entry(), 1, 0)})
    bundle = collect(tmp_path, handler, request(queries=('all:"KV cache"', 'all:"vLLM"')))
    assert bundle.status == "complete"
    assert len(bundle.records) == 1
    assert bundle.discoveries[0].query_ids == sorted(q.query_id for q in bundle.queries)


def test_outside_window_record_is_counted_not_stored(tmp_path):
    handler = paged({0: feed(entry(published="2026-10-22T02:00:00Z"), 1, 0)})
    bundle = collect(tmp_path, handler)
    assert bundle.records == []
    assert bundle.queries[0].outside_window == 1
    assert bundle.status == "complete"


def test_duplicate_page_is_partial_and_keeps_evidence(tmp_path):
    handler = paged({0: feed(entry("2610.00001v1"), 2, 0), 1: feed(entry("2610.00001v1"), 2, 1)})
    bundle = collect(tmp_path, handler)
    assert bundle.status == "partial"
    assert len(bundle.records) == 1
    assert [f.code for f in bundle.failures] == ["duplicate_result_in_query"]
    assert bundle.queries[0].status == "partial"


def test_record_budget_stops_with_partial(tmp_path):
    handler = paged({0: feed(entry("2610.00001v1"), 2, 0), 1: feed(entry("2610.00002v1"), 2, 1)})
    bundle = collect(tmp_path, handler, request(max_records=1))
    assert bundle.status == "partial"
    assert len(bundle.records) == 1
    assert any(failure.code == "record_budget" for failure in bundle.failures)


def test_retry_after_429_is_honoured_then_succeeds(tmp_path):
    calls = []

    def handler(req):
        calls.append(req.url.params["start"])
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "1"}, content=b"slow down")
        return httpx.Response(200, content=feed(entry(), 1, 0))

    bundle = collect(tmp_path, handler)
    assert bundle.status == "complete"
    assert bundle.statistics["requests"] == 2
    assert bundle.raw_responses[0].error == "http_429"
    assert bundle.raw_responses[0].retry_index == 0


def test_conflicting_version_keeps_first_and_reports_failure(tmp_path):
    def handler(req):
        body = (
            feed(entry("2610.00001v7"), 1, 0)
            if "KV cache" in req.url.params["search_query"]
            else feed(entry("2610.00001v8"), 1, 0)
        )
        return httpx.Response(200, content=body)

    bundle = collect(tmp_path, handler, request(queries=('all:"KV cache"', 'all:"vLLM"')))
    assert bundle.status == "partial"
    assert [record.metadata.version for record in bundle.records] == ["v7"]
    assert any(failure.code == "arxiv_metadata_conflict" for failure in bundle.failures)


def test_cache_reuses_capture_without_new_requests(tmp_path):
    calls = []

    def handler(req):
        calls.append(req.url.params["start"])
        return httpx.Response(200, content=feed(entry(), 1, 0))

    cache = tmp_path / "cache"
    first = collect(tmp_path / "a", handler, cache_dir=cache, cache_ttl_seconds=3600)
    second = collect(tmp_path / "b", handler, cache_dir=cache, cache_ttl_seconds=3600)
    assert first.status == second.status == "complete"
    assert len(calls) == 1, "second run must not touch the network"
    cached = [raw for raw in second.raw_responses if raw.origin == "cache"]
    assert len(cached) == 1
    assert cached[0].captured_at == first.raw_responses[0].captured_at
    assert second.source_outcomes[0].requests == 0
    assert second.source_outcomes[0].pages == 1


def test_offline_cache_miss_fails_without_network(tmp_path):
    def handler(req):
        raise AssertionError("offline mode must not perform network requests")

    bundle = collect(tmp_path, handler, cache_dir=tmp_path / "cache", offline=True)
    assert bundle.status == "failed"
    assert bundle.failures[0].code == "cache_miss"
    assert bundle.raw_responses == []


def test_exhausted_retry_after_stops_source(tmp_path):
    def handler(req):
        return httpx.Response(429, headers={"retry-after": "600"}, content=b"later")

    bundle = collect(tmp_path, handler)
    assert bundle.status == "failed"
    assert bundle.failures[0].code == "rate_limit_wait"
    assert bundle.statistics["requests"] == 1, "must not keep probing after the wait is refused"


def test_archive_replays_and_forged_outcome_is_rejected(tmp_path):
    handler = paged({0: feed(entry(), 1, 0)})
    staging = tmp_path / "stage"
    bundle = collect(staging, handler)
    archive = save_collection(bundle, staging, tmp_path / "archive")
    replayed = replay_collection(archive)
    assert replayed.status == bundle.status
    forged = bundle.model_copy(
        update={
            "source_outcomes": [
                bundle.source_outcomes[0].model_copy(
                    update={"status": "failed", "completed_scopes": 0}
                )
            ]
        }
    )
    from sage_vllm_daily.retrieval.replay_dispatch import verify_reconstruction
    from sage_vllm_daily.retrieval.storage import REPLAY_ADAPTERS

    with pytest.raises(ValueError, match="Coverage replay mismatch"):
        verify_reconstruction(forged, archive, adapters=REPLAY_ADAPTERS)


def mixed_request(**budget):
    return RetrievalRequest(
        window=WINDOW,
        sources=[
            GitHubSource(repositories=["vllm-project/vllm"]),
            ArxivSource(queries=['all:"x"']),
        ],
        budget=Budget(**budget),
    )


def empty_github(session):
    session.queries = [
        QueryTrace(
            query_id="github:query:000001",
            repository="vllm-project/vllm",
            qualifier="created",
            start=WINDOW.start,
            end_inclusive=WINDOW.end_exclusive,
            status="complete",
            total_count=0,
        )
    ]
    session.completed_scopes = session.planned_scopes


def test_one_source_failure_isolated_in_mixed_bundle(tmp_path):
    def handler(req):
        return httpx.Response(500, content=b"boom")

    adapter = make_arxiv_adapter(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        now=lambda: NOW,
        sleep=lambda _: None,
    )
    bundle = collect_sources(
        mixed_request(),
        tmp_path,
        adapters={"github": empty_github, "arxiv": adapter},
        now=lambda: NOW,
    )
    assert bundle.status == "partial"
    by_source = {outcome.source_type: outcome for outcome in bundle.source_outcomes}
    assert by_source["github"].status == "complete"
    assert by_source["arxiv"].status == "failed"
    assert all(failure.source_type == "arxiv" for failure in bundle.failures)


def test_both_sources_failing_is_failed_not_empty_success(tmp_path):
    def handler(req):
        return httpx.Response(500, content=b"boom")

    def failing_github(session):
        from sage_vllm_daily.retrieval.errors import CollectionError

        raise CollectionError("rate_limited")

    adapter = make_arxiv_adapter(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        now=lambda: NOW,
        sleep=lambda _: None,
    )
    bundle = collect_sources(
        mixed_request(),
        tmp_path,
        adapters={"github": failing_github, "arxiv": adapter},
        now=lambda: NOW,
    )
    assert bundle.status == "failed"
    assert {outcome.status for outcome in bundle.source_outcomes} == {"failed"}
    assert bundle.records == []


def _archive(tmp_path, handler, req=None, **options):
    staging = tmp_path / "stage"
    bundle = collect(staging, handler, req, **options)
    return bundle, save_collection(bundle, staging, tmp_path / "archive")


def test_retry_after_429_then_success_still_replays(tmp_path):
    calls = []

    def handler(req):
        calls.append(req.url.params["start"])
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "1"}, content=b"slow down")
        return httpx.Response(200, content=feed(entry(), 1, 0))

    bundle, archive = _archive(tmp_path, handler)
    assert bundle.status == "complete"
    # The 429 stays archived but is not consumed by the query.
    assert len(bundle.raw_responses) == 2
    assert len(bundle.queries[0].response_ids) == 1
    assert replay_collection(archive).status == "complete"


def test_record_budget_stop_position_is_reproduced_by_replay(tmp_path):
    handler = paged({0: feed(entry("2610.00001v1"), 2, 0), 1: feed(entry("2610.00002v1"), 2, 1)})
    bundle, archive = _archive(tmp_path, handler, request(max_records=1))
    assert bundle.status == "partial"
    assert bundle.queries[0].status == "partial"
    replayed = replay_collection(archive)
    assert replayed.status == "partial"
    assert len(replayed.records) == 1


def test_budget_stopped_query_without_attempt_replays(tmp_path):
    handler = paged({0: feed(entry(), 1, 0)})
    bundle, archive = _archive(
        tmp_path, handler, request(queries=('all:"a"', 'all:"b"'), max_requests=1)
    )
    assert bundle.status == "partial"
    assert [query.status for query in bundle.queries] == ["complete", "partial"]
    assert bundle.queries[1].response_ids == []
    assert any(failure.code == "request_budget" for failure in bundle.failures)
    assert replay_collection(archive).status == "partial"
