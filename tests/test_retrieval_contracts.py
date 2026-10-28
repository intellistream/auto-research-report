from datetime import date, datetime

import pytest
from pydantic import ValidationError


def test_window_requires_aware_ordered_bounds_and_is_half_open():
    from sage_vllm_daily.retrieval.contracts import Window

    window = Window.for_day(date(2026, 10, 24))
    assert window.contains(datetime.fromisoformat("2026-10-23T16:00:00+00:00"))
    assert not window.contains(datetime.fromisoformat("2026-10-24T16:00:00+00:00"))
    with pytest.raises(ValidationError):
        Window(start="2026-10-24T00:00:00", end_exclusive="2026-10-25T00:00:00Z")
    with pytest.raises(ValidationError):
        Window(start=window.end_exclusive, end_exclusive=window.start)


def test_request_supports_arxiv_without_pr_fields_and_rejects_secret_fields():
    from sage_vllm_daily.retrieval.contracts import RetrievalRequest, Window

    data = dict(
        window=Window.for_day(date(2026, 10, 24)),
        sources=[{"source_type": "arxiv", "queries": ['all:"LLM inference"']}],
    )
    assert RetrievalRequest(**data).sources[0].source_type == "arxiv"
    with pytest.raises(ValidationError):
        RetrievalRequest(**data, token="secret")
    with pytest.raises(ValidationError):
        RetrievalRequest(window=data["window"], sources=[])


def test_source_rejects_duplicate_repositories_and_bad_budget():
    from sage_vllm_daily.retrieval.contracts import Budget, GitHubSource

    with pytest.raises(ValidationError):
        GitHubSource(repositories=["vllm-project/vllm"] * 2)
    with pytest.raises(ValidationError):
        Budget(max_requests=0)


def test_material_versions_are_content_addressed_and_empty_body_is_valid():
    from sage_vllm_daily.retrieval.contracts import Material

    args = dict(
        record_id="github:pull:vllm-project/vllm:1",
        object_id="comment:2",
        kind="issue_comment",
        url="https://github.com/vllm-project/vllm/pull/1",
        captured_at="2026-10-25T00:00:00Z",
        response_id="a1",
        locator="/0/body",
    )
    first = Material.create(content="", **args)
    changed = Material.create(content="edited", **args)
    assert first.object_id == changed.object_id
    assert first.material_id != changed.material_id
    with pytest.raises(ValidationError):
        Material.model_validate({**changed.model_dump(), "content": "tampered"})


def test_bundle_roundtrip_and_dangling_event_rejected():
    from sage_vllm_daily.retrieval.contracts import CollectionBundle, RetrievalRequest, Window

    args = dict(
        run_id="test",
        request=RetrievalRequest(window=Window.for_day(date(2026, 10, 24))),
        started_at="2026-10-25T00:00:00Z",
        finished_at="2026-10-25T00:00:01Z",
    )
    bundle = CollectionBundle(**args)
    assert CollectionBundle.model_validate_json(bundle.model_dump_json()) == bundle
    with pytest.raises(ValidationError):
        CollectionBundle(
            **args,
            events=[
                dict(
                    event_id="e",
                    record_id="missing",
                    event_type="opened",
                    occurred_at="2026-10-24T01:00:00Z",
                    date_membership="in_window",
                    time_basis="created_at",
                    response_id="a1",
                    locator="/created_at",
                    material_ids=[],
                    date_note="test",
                )
            ],
        )


def test_equivalent_timezone_windows_have_same_canonical_form():
    from sage_vllm_daily.retrieval.contracts import Window

    left = Window.for_day(date(2026, 10, 24))
    right = Window(start="2026-10-24T00:00:00+08:00", end_exclusive="2026-10-25T00:00:00+08:00")
    assert left.model_dump_json() == right.model_dump_json()


def test_query_references_must_resolve_to_archived_responses():
    from sage_vllm_daily.retrieval.contracts import CollectionBundle, RetrievalRequest, Window

    with pytest.raises(ValidationError, match="response"):
        CollectionBundle(
            run_id="test",
            request=RetrievalRequest(window=Window.for_day(date(2026, 10, 24))),
            started_at="2026-10-25T00:00:00Z",
            finished_at="2026-10-25T00:00:01Z",
            queries=[
                dict(
                    query_id="q1",
                    repository="vllm-project/vllm",
                    qualifier="created",
                    start="2026-10-23T16:00:00Z",
                    end_inclusive="2026-10-24T16:00:00Z",
                    response_ids=["missing"],
                )
            ],
        )
