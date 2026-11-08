from datetime import date, datetime, timezone

import httpx
import pytest

NOW = datetime(2026, 10, 26, tzinfo=timezone.utc)
REPO = "vllm-project/vllm"


def request(**budget):
    from sage_vllm_daily.retrieval.contracts import Budget, GitHubSource, RetrievalRequest, Window

    return RetrievalRequest(
        window=Window.for_day(date(2026, 10, 24)),
        sources=[GitHubSource(repositories=[REPO])],
        budget=Budget(**budget),
    )


def pr(number=1):
    return dict(
        number=number,
        node_id=f"PR_{number}",
        title="Kernel improvement",
        body="",
        html_url=f"https://github.com/{REPO}/pull/{number}",
        user={"login": "dev"},
        draft=False,
        state="closed",
        merged_at="2026-10-24T08:00:00Z",
        closed_at="2026-10-24T08:00:00Z",
        created_at="2026-10-23T16:00:00Z",
        updated_at="2026-10-25T12:00:00Z",
        labels=[],
        head={"sha": "a" * 40},
        base={"sha": "b" * 40},
    )


def handler(req):
    path = req.url.path
    if path == "/search/issues":
        return httpx.Response(
            200, json={"total_count": 1, "incomplete_results": False, "items": [pr()]}
        )
    if path == f"/repos/{REPO}/pulls/1":
        return httpx.Response(200, json=pr())
    if path.endswith("/issues/1/comments"):
        return httpx.Response(
            200,
            json=[
                dict(
                    id=8,
                    body="Measured kernel latency only.",
                    html_url=f"https://github.com/{REPO}/pull/1#issuecomment-8",
                    created_at="2026-10-24T07:00:00Z",
                    updated_at="2026-10-25T07:00:00Z",
                )
            ],
        )
    if path.endswith("/commits"):
        return httpx.Response(
            200,
            json=[
                dict(
                    sha="c" * 40,
                    html_url=f"https://github.com/{REPO}/commit/" + "c" * 40,
                    commit={
                        "message": "optimize",
                        "author": {"date": "2026-10-24T02:00:00Z"},
                        "committer": {"date": "2026-10-24T03:00:00Z"},
                    },
                )
            ],
        )
    return httpx.Response(200, json=[])


def merged_request(**budget):
    """The production daily scope: one merged query per repository, half-open window."""
    from sage_vllm_daily.retrieval.contracts import Budget, GitHubSource, RetrievalRequest, Window

    return RetrievalRequest(
        window=Window.for_day(date(2026, 10, 24)),
        sources=[GitHubSource(repositories=[REPO], discovery_scope="merged")],
        budget=Budget(**budget),
    )


def collect(tmp_path, responder=handler, req=None):
    from sage_vllm_daily.retrieval.github import collect_github

    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        return collect_github(
            req or request(), tmp_path, client=client, now=lambda: NOW, sleep=lambda _: None
        )


def test_real_adapter_preserves_events_and_separates_uncertain_commit_time(tmp_path):
    result = collect(tmp_path, req=merged_request())
    assert result.status == "complete"
    assert len(result.records) == 1 and result.records[0].content == ""
    kinds = [e.event_type for e in result.events if e.date_membership == "in_window"]
    assert sorted(kinds) == ["issue_comment", "merged", "opened"]
    commit = next(e for e in result.events if e.event_type == "code_revision")
    assert commit.date_membership == "uncertain"
    assert "push" in commit.date_note
    comment = next(m for m in result.materials if m.kind == "issue_comment")
    assert comment.updated_at > result.request.window.end_exclusive
    assert comment.temporality == "captured_state_only"
    # Discovery is merged-only now: one half-open query, not four lifecycle sweeps.
    (query,) = result.queries
    assert query.qualifier == "merged"
    assert query.end_exclusive == datetime(2026, 10, 24, 16, 0, tzinfo=timezone.utc)
    assert query.end_inclusive is None
    assert len(result.discoveries[0].query_ids) == 1


def test_search_splits_truncation_and_deduplicates(tmp_path):
    calls = 0

    def responder(req):
        nonlocal calls
        if req.url.path == "/search/issues":
            calls += 1
            if calls == 1:
                return httpx.Response(
                    200, json={"total_count": 1001, "incomplete_results": True, "items": []}
                )
        return handler(req)

    result = collect(tmp_path, responder)
    assert result.status == "complete"
    assert any(q.status == "split" for q in result.queries)
    assert len(result.records) == 1


def test_search_pagination_detects_missing_items(tmp_path):
    def responder(req):
        if req.url.path == "/search/issues":
            return httpx.Response(
                200, json={"total_count": 2, "incomplete_results": False, "items": [pr()]}
            )
        return handler(req)

    result = collect(tmp_path, responder)
    assert result.status != "complete"
    assert any(f.code == "search_count_mismatch" for f in result.failures)


def test_follows_pagination_links_and_rejects_external_links(tmp_path):
    def responder(req):
        if req.url.path.endswith("/issues/1/comments") and "page" not in req.url.params:
            return httpx.Response(
                200, json=[], headers={"link": '<https://evil.example/steal>; rel="next"'}
            )
        return handler(req)

    result = collect(tmp_path, responder)
    assert result.status == "partial"
    assert any(f.code == "unsafe_pagination" for f in result.failures)
    assert all("evil.example" not in str(raw.url) for raw in result.raw_responses)


def test_retry_and_request_budget_are_recorded(tmp_path):
    from sage_vllm_daily.retrieval.http import ArchivedHTTP

    attempts = []
    waits = []

    def responder(req):
        attempts.append(req)
        return (
            httpx.Response(429, headers={"Retry-After": "2"})
            if len(attempts) == 1
            else httpx.Response(200, json=[])
        )

    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        http = ArchivedHTTP(
            request(max_requests=2), tmp_path, client=client, now=lambda: NOW, sleep=waits.append
        )
        payload, _ = http.get("/repos/vllm-project/vllm/pulls/1")
        assert payload == [] and waits == [2]
        assert [r.status_code for r in http.responses] == [429, 200]
        with pytest.raises(Exception, match="request_budget"):
            http.get("/repos/vllm-project/vllm/pulls/2")


@pytest.mark.parametrize("mode", ["timeout", "limit", "bytes", "invalid_json"])
def test_failures_never_look_like_empty_success(tmp_path, mode):
    def responder(req):
        if mode == "timeout":
            raise httpx.ReadTimeout("do not log secrets", request=req)
        if mode == "limit":
            return httpx.Response(
                403,
                headers={
                    "x-ratelimit-remaining": "0",
                    "x-ratelimit-reset": str(int(NOW.timestamp()) + 3600),
                },
            )
        if mode == "bytes":
            return httpx.Response(200, content=b"x" * 100)
        return httpx.Response(200, text="not json")

    result = collect(tmp_path, responder, request(max_raw_bytes=20) if mode == "bytes" else None)
    assert result.status == "failed" and result.failures
    assert "do not log secrets" not in result.model_dump_json()


def test_empty_success_is_auditable_and_budget_failure_retains_evidence(tmp_path):
    def empty(req):
        return httpx.Response(
            200, json={"total_count": 0, "incomplete_results": False, "items": []}
        )

    result = collect(tmp_path / "empty", empty, req=merged_request())
    assert result.status == "complete" and not result.records and len(result.queries) == 1
    assert result.queries[0].qualifier == "merged"
    limited = collect(tmp_path / "limited", req=request(max_requests=5))
    assert limited.status == "partial"
    assert len(limited.raw_responses) == 5
    assert (tmp_path / "limited/raw/index.jsonl").is_file()


def test_archive_is_token_free(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "test-token-never-save")
    result = collect(tmp_path)
    assert result.authentication_mode == "token"
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert b"test-token-never-save" not in path.read_bytes()


def test_normalization_replay_and_tamper_detection(tmp_path):
    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

    result = collect(tmp_path / "staging")
    destination = save_collection(result, tmp_path / "staging", tmp_path / "final")
    replay = replay_collection(destination)
    assert replay.records == result.records
    assert replay.events == result.events
    assert replay.materials == result.materials
    raw = next((destination / "raw/sha256").iterdir())
    raw.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="hash"):
        replay_collection(destination)


def test_two_page_comments_edit_event_and_exact_end_boundary(tmp_path):
    def responder(req):
        if req.url.path.endswith("/issues/1/comments"):
            if req.url.params.get("page") == "2":
                return httpx.Response(
                    200,
                    json=[
                        dict(
                            id=12,
                            body="next day",
                            html_url=pr()["html_url"],
                            created_at="2026-10-24T16:00:00Z",
                            updated_at="2026-10-24T16:00:00Z",
                        )
                    ],
                )
            return httpx.Response(
                200,
                json=[
                    dict(
                        id=11,
                        body="edited measurement",
                        html_url=pr()["html_url"],
                        created_at="2026-10-23T10:00:00Z",
                        updated_at="2026-10-24T05:00:00Z",
                    )
                ],
                headers={
                    "link": f'<https://api.github.com/repos/{REPO}/issues/1/comments?per_page=100&page=2>; rel="next"'
                },
            )
        return handler(req)

    result = collect(tmp_path, responder)
    assert result.status == "complete"
    assert any(e.event_type == "issue_comment_edited" for e in result.events)
    assert not any(":12" in e.event_id for e in result.events)


def test_unresolvable_search_split_is_not_complete(tmp_path):
    def responder(req):
        return httpx.Response(
            200, json={"total_count": 1001, "incomplete_results": False, "items": []}
        )

    result = collect(tmp_path, responder, request(max_query_splits=0))
    assert result.status == "failed"
    assert all(f.code == "search_truncated" for f in result.failures)


def test_conflicting_native_comment_identity_is_reported(tmp_path):
    def responder(req):
        if req.url.path.endswith("/issues/1/comments"):
            return httpx.Response(
                200,
                json=[
                    dict(
                        id=8,
                        body="same",
                        html_url=pr()["html_url"],
                        created_at=value,
                        updated_at=value,
                    )
                    for value in ["2026-10-24T04:00:00Z", "2026-10-24T05:00:00Z"]
                ],
            )
        return handler(req)

    result = collect(tmp_path, responder)
    assert result.status != "complete"
    assert any(f.code == "invalid_source_shape" for f in result.failures)


def test_malformed_search_body_still_produces_failure_bundle(tmp_path):
    result = collect(tmp_path, lambda _: httpx.Response(200, json={"items": [42]}))
    assert result.status == "failed"
    assert result.failures


def test_rate_limit_without_retry_after_waits_at_least_a_minute(tmp_path):
    from sage_vllm_daily.retrieval.http import ArchivedHTTP

    waits, calls = [], []

    def responder(req):
        calls.append(req)
        return (
            httpx.Response(403, json={"message": "secondary rate limit"})
            if len(calls) == 1
            else httpx.Response(200, json=[])
        )

    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        api = ArchivedHTTP(request(), tmp_path, client=client, now=lambda: NOW, sleep=waits.append)
        api.get("/repos/vllm-project/vllm/pulls/1")
        assert waits == [60]


def test_record_budget_is_fair_across_repositories(tmp_path):
    from sage_vllm_daily.retrieval.contracts import GitHubSource

    def responder(req):
        if req.url.path == "/search/issues":
            return httpx.Response(
                200, json={"total_count": 2, "incomplete_results": False, "items": [pr(1), pr(2)]}
            )
        if req.url.path.endswith("/pulls/1") or req.url.path.endswith("/pulls/2"):
            data = pr(int(req.url.path.rsplit("/", 1)[1]))
            data["html_url"] = "https://github.com/" + req.url.path.removeprefix("/repos/").replace(
                "/pulls/", "/pull/"
            )
            return httpx.Response(200, json=data)
        return httpx.Response(200, json=[])

    req = request(max_records=2).model_copy(update={"sources": [GitHubSource()]})
    result = collect(tmp_path, responder, req)
    assert {r.metadata.repository for r in result.records} == {
        "vllm-project/vllm",
        "vllm-project/vllm-ascend",
    }
    assert result.status == "partial"


def test_same_comment_version_with_conflicting_content_is_detected(tmp_path):
    def responder(req):
        if req.url.path.endswith("/issues/1/comments"):
            return httpx.Response(
                200,
                json=[
                    dict(
                        id=8,
                        body=body,
                        html_url=pr()["html_url"],
                        created_at="2026-10-24T04:00:00Z",
                        updated_at="2026-10-24T04:00:00Z",
                    )
                    for body in ["original", "conflicting"]
                ],
            )
        return handler(req)

    result = collect(tmp_path, responder)
    assert result.status != "complete"
    assert any(f.code == "invalid_source_shape" for f in result.failures)


def test_budget_prioritizes_lifecycle_hits_before_updated_only_candidates(tmp_path):
    def responder(req):
        if req.url.path == "/search/issues":
            items = [pr(1)] if " updated:" in req.url.params.get("q", "") else [pr(2)]
            return httpx.Response(
                200, json={"total_count": 1, "incomplete_results": False, "items": items}
            )
        if req.url.path.endswith("/pulls/2"):
            return httpx.Response(200, json=pr(2))
        return handler(req)

    result = collect(tmp_path, responder, request(max_records=1))
    assert [r.metadata.pr_number for r in result.records] == [2]


def test_commit_endpoint_limit_cannot_claim_full_history(tmp_path):
    def responder(req):
        if req.url.path.endswith("/commits"):
            return httpx.Response(200, json=handler(req).json() * 250)
        return handler(req)

    result = collect(tmp_path, responder)
    assert result.status == "partial"
    assert any(f.code == "commit_history_limit" for f in result.failures)


def test_each_repository_gets_one_merged_query(tmp_path):
    from sage_vllm_daily.retrieval.contracts import (
        Budget,
        GitHubSource,
        RetrievalRequest,
        Window,
    )

    req = RetrievalRequest(
        window=Window.for_day(date(2026, 10, 24)),
        sources=[
            GitHubSource(
                repositories=["vllm-project/vllm", "vllm-project/vllm-ascend"],
                discovery_scope="merged",
            )
        ],
        budget=Budget(max_pages=6, max_records=1),
    )
    result = collect(tmp_path, req=req)
    order = [(query.repository, query.qualifier) for query in result.queries]
    assert order == [
        ("vllm-project/vllm", "merged"),
        ("vllm-project/vllm-ascend", "merged"),
    ]
    for query in result.queries:
        assert query.end_exclusive is not None and query.end_inclusive is None


def test_exhausted_record_budget_emits_one_range_failure(tmp_path):
    def responder(req):
        if req.url.path == "/search/issues":
            return httpx.Response(
                200,
                json={
                    "total_count": 3,
                    "incomplete_results": False,
                    "items": [pr(1), pr(2), pr(3)],
                },
            )
        tail = req.url.path.rsplit("/", 1)[1]
        if "/pulls/" in req.url.path and tail.isdigit():
            number = int(tail)
            data = pr(number)
            data["html_url"] = f"https://github.com/{REPO}/pull/{number}"
            return httpx.Response(200, json=data)
        return httpx.Response(200, json=[])

    result = collect(tmp_path, responder, request(max_records=1))
    budget = [f for f in result.failures if f.code == "record_budget"]
    assert len(budget) == 1
    assert budget[0].scope.startswith("github:pulls:remaining:")
    assert len(result.records) == 1


def files_handler(req):
    if req.url.path.endswith("/pulls/1/files"):
        return httpx.Response(
            200,
            json=[
                {
                    "filename": "csrc/attention.cpp",
                    "status": "modified",
                    "additions": 12,
                    "deletions": 3,
                    "patch": "@@ -1 +1 @@",
                },
                {
                    "filename": "csrc/kernel.cu",
                    "status": "added",
                    "additions": 40,
                    "deletions": 0,
                    "patch": "@@ -0,0 +1 @@",
                },
            ],
        )
    return handler(req)


def files_request(*, versioned=True, **budget):
    req = request(**budget)
    return req.model_copy(
        update={
            "sources": [
                req.sources[0].model_copy(
                    update={"archive_pull_files": True, "versioned_patch_evidence": versioned}
                )
            ]
        }
    )


def test_pull_files_are_archived_and_versioned_by_head(tmp_path):
    import json

    result = collect(tmp_path, files_handler, files_request())
    diffs = [material for material in result.materials if material.kind == "code_diff"]
    assert len(diffs) == 1, "one diff per observed head, not one per file"
    payload = json.loads(diffs[0].content)
    assert payload["head_sha"] == "a" * 40
    assert payload["base_sha"] == "b" * 40
    assert [entry["filename"] for entry in payload["files"]] == [
        "csrc/attention.cpp",
        "csrc/kernel.cu",
    ]
    assert payload["patch_scope"] == "github_files_api_fragments_may_be_truncated"
    assert all(entry["patch_status"] == "available_fragment" for entry in payload["files"])
    assert payload["files"][0]["patch"] == "@@ -1 +1 @@"
    assert f":files:{'a' * 40}:" in diffs[0].material_id
    assert diffs[0].temporality == "versioned_record"
    # A diff shows content; it must not be invented into a lifecycle event.
    assert all(diffs[0].material_id not in event.material_ids for event in result.events)


def test_pull_files_are_not_requested_by_default(tmp_path):
    seen = []

    def tracking(req):
        seen.append(req.url.path)
        return handler(req)

    result = collect(tmp_path, tracking)
    assert not any(path.endswith("/files") for path in seen)
    assert not [material for material in result.materials if material.kind == "code_diff"]


def test_archive_with_pull_files_replays(tmp_path):
    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

    staging = tmp_path / "run"
    bundle = collect(staging, files_handler, files_request())
    archive = save_collection(bundle, staging, tmp_path / "archive")
    replayed = replay_collection(archive)
    assert replayed.status == bundle.status
    assert [material.kind for material in replayed.materials].count("code_diff") == 1


def test_legacy_file_summary_archive_retains_its_replay_format(tmp_path):
    import json

    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

    staging = tmp_path / "run"
    bundle = collect(staging, files_handler, files_request(versioned=False))
    assert "versioned_patch_evidence" not in bundle.request.sources[0].model_dump()
    diff = next(material for material in bundle.materials if material.kind == "code_diff")
    assert json.loads(diff.content) == {
        "base_sha": "b" * 40,
        "head_sha": "a" * 40,
        "files": [
            {
                "filename": "csrc/attention.cpp",
                "status": "modified",
                "additions": 12,
                "deletions": 3,
            },
            {"filename": "csrc/kernel.cu", "status": "added", "additions": 40, "deletions": 0},
        ],
    }
    archive = save_collection(bundle, staging, tmp_path / "archive")
    assert replay_collection(archive).materials == bundle.materials


def test_tampered_pull_files_blob_is_rejected_by_replay(tmp_path):
    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

    staging = tmp_path / "run"
    bundle = collect(staging, files_handler, files_request())
    archive = save_collection(bundle, staging, tmp_path / "archive")
    blob = archive / "raw" / "sha256"
    target = sorted(blob.glob("*.json"))[0]
    target.write_bytes(target.read_bytes() + b" ")
    with pytest.raises((ValueError, OSError)):
        replay_collection(archive)
