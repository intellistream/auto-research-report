import hashlib
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from sage_vllm_daily.collectors.arxiv_atom import ArxivFeed, ArxivPaper
from sage_vllm_daily.retrieval.arxiv_mapping import (
    keyword_expression,
    map_paper,
    merge_observations,
    plan_queries,
)
from sage_vllm_daily.retrieval.arxiv_pages import PageState
from sage_vllm_daily.retrieval.budget import BudgetLedger
from sage_vllm_daily.retrieval.contracts import (
    ArxivQueryTrace,
    ArxivSource,
    Budget,
    CollectionBundle,
    GitHubSource,
    QueryTrace,
    RawResponse,
    RetrievalRequest,
    Window,
)
from sage_vllm_daily.retrieval.dispatch import collect_sources
from sage_vllm_daily.retrieval.http import CollectionError
from sage_vllm_daily.retrieval.raw_store import read_blob, write_blob
from sage_vllm_daily.retrieval.replay_dispatch import (
    ReconstructedSource,
    verify_reconstruction,
)

NOW = datetime(2026, 10, 29, tzinfo=timezone.utc)
WINDOW = Window.for_day(date(2017, 6, 13))


def paper():
    return ArxivPaper(
        arxiv_id="1706.03762",
        version="v7",
        title="Synthetic test paper",
        authors=("A",),
        abstract="Synthetic abstract",
        categories=("cs.CL",),
        primary_category="cs.CL",
        abs_url="http://arxiv.org/abs/1706.03762v7",
        pdf_url=None,
        published=datetime(2017, 6, 12, 17, 57, 34, tzinfo=timezone.utc),
        updated=datetime(2023, 8, 2, 0, 41, 18, tzinfo=timezone.utc),
    )


def raw(**changes):
    return RawResponse(
        response_id="arxiv:response:000001",
        source_type="arxiv",
        body_format="atom",
        url="https://export.arxiv.org/api/query",
        captured_at=NOW,
        status_code=200,
        **changes,
    )


def empty_bundle(kind="github", **changes):
    source = GitHubSource() if kind == "github" else ArxivSource(queries=['all:"inference"'])
    data = dict(
        schema_version="1.0",
        run_id="test",
        request=RetrievalRequest(window=WINDOW, sources=[source]),
        started_at=NOW,
        finished_at=NOW,
    )
    data.update(changes)
    return CollectionBundle(**data)


def test_legacy_github_query_loads_without_discriminator():
    bundle = empty_bundle(
        queries=[
            dict(
                query_id="q1",
                repository="vllm-project/vllm",
                qualifier="created",
                start=WINDOW.start,
                end_inclusive=WINDOW.end_exclusive,
            )
        ]
    )
    assert isinstance(bundle.queries[0], QueryTrace)
    assert CollectionBundle.model_validate_json(bundle.model_dump_json()) == bundle


def test_arxiv_query_has_no_fake_repository():
    q = plan_queries(ArxivSource(queries=['all:"inference"']), WINDOW)[0]
    bundle = empty_bundle("arxiv", queries=[q])
    assert isinstance(bundle.queries[0], ArxivQueryTrace)
    assert "repository" not in q.model_dump()


def test_v11_requires_all_requested_source_outcomes():
    with pytest.raises(ValidationError, match="outcome"):
        empty_bundle(schema_version="1.1")


def test_window_query_is_superset_for_subminute_bounds():
    window = Window(start="2026-10-20T16:00:30Z", end_exclusive="2026-10-20T16:02:10Z")
    q = plan_queries(ArxivSource(queries=['all:"KV cache"']), window)[0]
    assert "202610201600 TO 202610201602" in q.expression
    assert not window.contains(datetime.fromisoformat("2026-10-20T16:00:29+00:00"))


def test_keywords_and_expressions_are_distinct_interfaces():
    assert keyword_expression("KV cache") == 'all:"KV cache"'
    with pytest.raises(ValueError):
        keyword_expression('x" OR all:y')


def test_plan_identity_includes_exact_window_and_validates_categories():
    source = ArxivSource(queries=['all:"inference"'])
    shifted = Window(start=WINDOW.start + timedelta(seconds=1), end_exclusive=WINDOW.end_exclusive)
    assert plan_queries(source, WINDOW)[0].query_id != plan_queries(source, shifted)[0].query_id
    with pytest.raises(ValueError):
        plan_queries(ArxivSource(queries=["a"], categories=["cs.CL OR all:x"]), WINDOW)


def test_mapping_does_not_infer_a_version_update_from_updated():
    record, event, material = map_paper(paper(), raw(), "/atom:feed/atom:entry[1]", WINDOW)
    assert record.record_id == "arxiv:1706.03762"
    assert record.metadata.version == "v7"
    assert str(record.metadata.atom_id) == "http://arxiv.org/abs/1706.03762v7"
    assert record.metadata.pdf_url is None
    assert event.event_type == "first_submission"
    assert event.occurred_at == paper().published
    assert material.temporality == "versioned_record"


def test_unversioned_observation_is_not_pinned():
    p = replace(paper(), version=None, abs_url="http://arxiv.org/abs/1706.03762")
    record, _, material = map_paper(p, raw(), "/entry[1]", WINDOW)
    assert record.content_temporality == material.temporality == "captured_state_only"


def test_cross_query_dedup_preserves_both_queries():
    rows = [(paper(), raw(), "/entry[1]", q) for q in ("a", "b")]
    records, events, materials, discoveries = merge_observations(rows, WINDOW)
    assert len(records) == len(events) == len(materials) == 1
    assert discoveries[0].query_ids == ["a", "b"]


@pytest.mark.parametrize(
    "change", [dict(version="v8"), dict(abstract="different"), dict(title="changed")]
)
def test_conflicting_observations_are_not_silently_overwritten(change):
    rows = [
        (paper(), raw(), "/entry[1]", "a"),
        (replace(paper(), **change), raw(), "/entry[1]", "b"),
    ]
    with pytest.raises(ValueError, match="Conflicting"):
        merge_observations(rows, WINDOW)


def test_event_identity_is_stable_across_retrievals():
    _, first, _ = map_paper(paper(), raw(), "/entry[1]", WINDOW)
    later = raw().model_copy(
        update={"captured_at": NOW + timedelta(hours=1), "response_id": "later"}
    )
    _, second, _ = map_paper(paper(), later, "/entry[2]", WINDOW)
    assert first.event_id == second.event_id


def test_paper_outside_window_and_future_metadata_are_rejected():
    with pytest.raises(ValueError, match="outside"):
        map_paper(paper(), raw(), "/entry[1]", Window.for_day(date(2018, 1, 1)))
    with pytest.raises(ValueError, match="follows"):
        map_paper(
            replace(paper(), updated=NOW + timedelta(days=1)),
            raw(),
            "/entry[1]",
            WINDOW,
        )


def test_duplicate_pages_are_incomplete_even_when_counts_match():
    state = PageState(1)
    state.accept(ArxivFeed(2, 0, 1, (paper(),)), "r1")
    with pytest.raises(CollectionError, match="duplicate_result_in_query"):
        state.accept(ArxivFeed(2, 1, 1, (paper(),)), "r2")
    assert not state.complete
    assert state.offset == 1


@pytest.mark.parametrize(
    "feed,code",
    [
        (ArxivFeed(2, 1, 1, ()), "start_index_mismatch"),
        (ArxivFeed(2, 0, 1, ()), "page_count_mismatch"),
    ],
)
def test_inconsistent_page_does_not_advance_state(feed, code):
    state = PageState(1)
    with pytest.raises(CollectionError, match=code):
        state.accept(feed, "r")
    assert state.pages == state.offset == 0


def test_complete_empty_query_is_distinct_from_not_run():
    state = PageState(100)
    assert not state.complete
    state.accept(ArxivFeed(0, 0, 100, ()), "r")
    assert state.complete


def test_shared_request_budget_charges_retries_and_both_sources():
    ledger = BudgetLedger(Budget(max_requests=2))
    ledger.before_request("github")
    ledger.before_request("arxiv")
    with pytest.raises(CollectionError, match="request_budget"):
        ledger.before_request("arxiv")


def test_pacing_and_deadline_use_monotonic_time():
    clock = [0.0]
    waits = []

    def sleep(delay):
        waits.append(delay)
        clock[0] += delay

    ledger = BudgetLedger(Budget(max_elapsed_seconds=5), clock=lambda: clock[0], sleep=sleep)
    ledger.before_request("arxiv", minimum_interval=3)
    ledger.before_request("arxiv", minimum_interval=3)
    with pytest.raises(CollectionError, match="retry_wait_budget"):
        ledger.before_request("arxiv", minimum_interval=3)
    assert waits == [3.0]


def test_raw_and_unique_record_limits_are_global():
    ledger = BudgetLedger(Budget(max_records=1, max_raw_bytes=4))
    assert ledger.reserve_record("arxiv:a")
    assert not ledger.reserve_record("arxiv:a")
    with pytest.raises(CollectionError, match="record_budget"):
        ledger.reserve_record("github:b")
    ledger.consume_bytes(4)
    assert ledger.remaining_bytes() == 0
    with pytest.raises(CollectionError, match="raw_byte_budget"):
        ledger.consume_bytes(1)


def test_generated_ids_are_source_namespaced():
    ledger = BudgetLedger(Budget())
    assert ledger.next_id("arxiv", "response") != ledger.next_id("github", "response")


def test_failed_atom_bytes_are_verified_too(tmp_path):
    body = b"<error>rate limited</error>"
    r = raw(
        body_sha256=hashlib.sha256(body).hexdigest(),
        body_bytes=len(body),
        error="http_429",
    )
    write_blob(tmp_path, r, body)
    assert read_blob(tmp_path, r) == body
    (tmp_path / "raw/sha256" / f"{r.body_sha256}.atom.xml").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="mismatch"):
        read_blob(tmp_path, r)


def test_cached_capture_time_cannot_be_replaced_by_reuse_time():
    with pytest.raises(ValidationError):
        raw(origin="cache")
    r = raw(origin="cache", reused_at=NOW + timedelta(hours=1))
    assert r.captured_at == NOW


def request():
    return RetrievalRequest(window=WINDOW, sources=[GitHubSource(), ArxivSource(queries=["all:x"])])


def succeed_empty(session):
    if session.source.source_type == "github":
        session.queries = [
            QueryTrace(
                query_id="github:query:1",
                repository="vllm-project/vllm",
                qualifier="created",
                start=WINDOW.start,
                end_inclusive=WINDOW.end_exclusive,
                status="complete",
                total_count=0,
            )
        ]
    else:
        session.queries = plan_queries(session.source, WINDOW)
        session.queries[0].status = "complete"
        session.queries[0].total_count = 0
    session.completed_scopes = session.planned_scopes


def fail(session):
    raise CollectionError("rate_limited")


@pytest.mark.parametrize(
    "adapters,status",
    [
        ({"github": succeed_empty, "arxiv": succeed_empty}, "complete"),
        ({"github": succeed_empty, "arxiv": fail}, "partial"),
        ({"github": fail, "arxiv": fail}, "failed"),
        ({"github": succeed_empty}, "partial"),
    ],
)
def test_aggregate_status_preserves_failed_or_missing_source(tmp_path, adapters, status):
    result = collect_sources(request(), tmp_path, adapters=adapters, now=lambda: NOW)
    assert result.status == status
    assert len(result.source_outcomes) == 2
    assert result.records == []


def test_programming_errors_are_not_converted_to_empty_success(tmp_path):
    def broken(session):
        raise RuntimeError("bug")

    with pytest.raises(RuntimeError, match="bug"):
        collect_sources(request(), tmp_path, adapters={"github": broken}, now=lambda: NOW)


def test_replay_rejects_forged_complete_even_with_matching_empty_records(tmp_path):
    bundle = collect_sources(
        request(), tmp_path, adapters={"github": succeed_empty}, now=lambda: NOW
    )

    def replay(source):
        def run(bundle, root, context=None):
            outcome = next(o for o in bundle.source_outcomes if o.source_type == source)
            if source == "github":
                outcome = outcome.model_copy(update={"status": "failed", "completed_scopes": 0})
            return ReconstructedSource([], [], [], [], outcome)

        return run

    with pytest.raises(ValueError, match="Coverage replay mismatch"):
        verify_reconstruction(
            bundle,
            tmp_path,
            adapters={"github": replay("github"), "arxiv": replay("arxiv")},
        )


def test_replay_requires_registered_adapter(tmp_path):
    bundle = empty_bundle()
    with pytest.raises(ValueError, match="adapter missing"):
        verify_reconstruction(bundle, tmp_path, adapters={})


def test_aggregate_model_rejects_wrong_status(tmp_path):
    bundle = collect_sources(
        request(), tmp_path, adapters={"github": succeed_empty}, now=lambda: NOW
    )
    data = bundle.model_dump()
    data["status"] = "complete"
    with pytest.raises(ValidationError):
        CollectionBundle.model_validate(data)
