from datetime import date

import httpx
import pytest
from test_github_retrieval import REPO, collect, handler, pr, request


def performance_request(limit=2):
    req = request()
    req.sources[0] = type(req.sources[0])(
        repositories=[REPO], candidate_policy="performance-v1", candidate_limit=limit
    )
    return req


def test_policy_limits_before_details_and_replays_audit(tmp_path):
    from sage_vllm_daily.retrieval.replay_dispatch import verify_reconstruction
    from sage_vllm_daily.retrieval.replay_github import replay_github

    items = [
        dict(pr(i), title=title)
        for i, title in enumerate(
            [
                "docs cleanup",
                "[Perf] faster attention kernel",
                "Scheduler optimization",
                "Fix KV cache memory allocation",
                "Update dependency",
            ],
            1,
        )
    ]
    items[0]["body"] = "[Perf] faster attention kernel"
    fetched = []

    def respond(req):
        if req.url.path == "/search/issues":
            return httpx.Response(
                200, json=dict(total_count=len(items), incomplete_results=False, items=items)
            )
        if "/pulls/" in req.url.path and req.url.path.rsplit("/", 1)[-1].isdigit():
            number = int(req.url.path.rsplit("/", 1)[-1])
            fetched.append(number)
            return httpx.Response(200, json=items[number - 1])
        return httpx.Response(200, json=[])

    result = collect(tmp_path, respond, performance_request())
    assert result.status == "complete"
    assert len(fetched) == 2
    excluded = [d for d in result.discoveries if d.resolution == "excluded_by_policy"]
    assert len(excluded) == 3
    assert all(d.candidate_decision for d in result.discoveries)
    assert any(d.candidate_decision.reason == "rank_limit" for d in excluded)
    rebuilt = replay_github(result, tmp_path)
    assert rebuilt.discoveries == result.discoveries
    assert rebuilt.reserved == 2
    result.discoveries[0].candidate_decision.score += 1
    with pytest.raises(ValueError, match="replay mismatch"):
        verify_reconstruction(result, tmp_path, adapters={"github": replay_github})


def test_policy_splits_over_one_page_and_default_stays_unsplit(tmp_path):
    from sage_vllm_daily.retrieval.replay_github import replay_github

    calls = 0

    def respond(req):
        nonlocal calls
        if req.url.path == "/search/issues":
            calls += 1
            if calls == 1:
                return httpx.Response(
                    200, json=dict(total_count=101, incomplete_results=False, items=[])
                )
        return handler(req)

    result = collect(tmp_path, respond, performance_request())
    assert result.status == "complete"
    assert result.queries[0].status == "split"
    assert replay_github(result, tmp_path).outcome.status == "complete"


def test_policy_excludes_nonruntime_titles_and_future_creation(tmp_path):
    items = [
        dict(pr(i), title=title, labels=[{"name": "performance"}])
        for i, title in enumerate(
            [
                "[Doc][Misc] Optimize cache tutorial",
                "[CI] performance attention nightly",
                "[Sync] Merge main into branch",
                "[Style] Format kernel",
                "Fix attention memory allocation",
                "[Perf] Future kernel",
            ],
            1,
        )
    ]
    items[-1]["created_at"] = "2026-10-25T00:00:00Z"

    def respond(req):
        if req.url.path == "/search/issues":
            return httpx.Response(
                200, json=dict(total_count=len(items), incomplete_results=False, items=items)
            )
        if req.url.path.endswith("/pulls/5"):
            return httpx.Response(200, json=items[4])
        return httpx.Response(200, json=[])

    result = collect(tmp_path, respond, performance_request(10))
    assert [r.metadata.pr_number for r in result.records] == [5]
    assert result.discoveries[-1].candidate_decision.reason == "created_after_window"
    assert all(
        d.candidate_decision.reason == "nonruntime_title_scope" for d in result.discoveries[:4]
    )


def test_repository_fairness_lifecycle_priority_and_all_default(tmp_path):
    from sage_vllm_daily.retrieval.contracts import GitHubSource

    other = "vllm-project/vllm-ascend"
    req = performance_request(2)
    req.sources[0].repositories.append(other)

    def respond(request):
        if request.url.path == "/search/issues":
            query = request.url.params["q"]
            numbers = [1, 2] if " updated:" in query else [1]
            items = [dict(pr(i), title="[Perf] kernel attention cache") for i in numbers]
            return httpx.Response(
                200, json=dict(total_count=len(items), incomplete_results=False, items=items)
            )
        if request.url.path.rsplit("/", 1)[-1].isdigit():
            item = pr(int(request.url.path.rsplit("/", 1)[-1]))
            item["html_url"] = "https://github.com/" + request.url.path.removeprefix(
                "/repos/"
            ).replace("/pulls/", "/pull/")
            return httpx.Response(200, json=item)
        return httpx.Response(200, json=[])

    result = collect(tmp_path / "performance", respond, req)
    selected = [d for d in result.discoveries if d.candidate_decision.selected]
    assert {d.record_id for d in selected} == {f"github:pull:{repo}:1" for repo in [REPO, other]}
    req.sources[0] = GitHubSource(repositories=[REPO, other])
    all_result = collect(tmp_path / "all", respond, req)
    assert len(all_result.records) == 4
    assert all(d.candidate_decision is None for d in all_result.discoveries)


def test_cli_performance_scope_is_explicit():
    from argparse import Namespace

    from sage_vllm_daily.cli import collection_request_for_run

    args = Namespace(
        collect=True,
        repository=[REPO],
        keyword=None,
        category=None,
        date=date(2026, 10, 24),
        performance_candidates=24,
    )
    req = collection_request_for_run(args)
    assert req.sources[0].candidate_policy == "performance-v1"
    assert req.sources[0].candidate_limit == 24
    assert req.budget.max_query_splits == 128
    args.collect = False
    with pytest.raises(ValueError, match="requires"):
        collection_request_for_run(args)
    args.collect = True
    args.performance_candidates = 0
    with pytest.raises(ValueError, match="positive"):
        collection_request_for_run(args)
