"""Regression tests for the strict-review findings on PR #7.

Each case reproduces a concrete counter-example: either replay used to reject a
truthful archive, or it used to accept a forged one.
"""

import json
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest
from test_arxiv_adapter import WINDOW, entry, feed, paged, request
from test_github_retrieval import REPO
from test_github_retrieval import handler as github_handler

from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
from sage_vllm_daily.retrieval.budget import BudgetLedger
from sage_vllm_daily.retrieval.contracts import (
    ArxivSource,
    Budget,
    CollectionBundle,
    GitHubSource,
    RetrievalRequest,
    RetryPolicy,
    Window,
)
from sage_vllm_daily.retrieval.dispatch import collect_sources
from sage_vllm_daily.retrieval.github import make_github_adapter
from sage_vllm_daily.retrieval.raw_store import read_blob
from sage_vllm_daily.retrieval.replay_dispatch import verify_reconstruction
from sage_vllm_daily.retrieval.storage import REPLAY_ADAPTERS, replay_collection, save_collection

NOW = datetime(2026, 10, 29, tzinfo=timezone.utc)


def arxiv_collect(root, req, handler, **options):
    adapter = make_arxiv_adapter(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        now=lambda: NOW,
        sleep=lambda _: None,
        page_size=options.pop("page_size", 1),
        **options,
    )
    ledger = BudgetLedger(req.budget, clock=lambda: 0.0, sleep=lambda _: None)
    return collect_sources(req, root, adapters={"arxiv": adapter}, now=lambda: NOW, ledger=ledger)


def github_collect(root, req, handler, *, ledger=None):
    adapter = make_github_adapter(
        client=httpx.Client(transport=httpx.MockTransport(handler)), now=lambda: NOW
    )
    ledger = ledger or BudgetLedger(req.budget, clock=lambda: 0.0, sleep=lambda _: None)
    return collect_sources(req, root, adapters={"github": adapter}, now=lambda: NOW, ledger=ledger)


def archive_of(staging, bundle):
    """Publish a bundle whose blobs already live in `staging`."""
    return save_collection(bundle, staging, staging.parent / "archive")


# F1 · a query-local failure must not look like a stopped source


def test_query_local_failure_does_not_stop_replay(tmp_path):
    def handler(req):
        if "bad" in req.url.params["search_query"]:
            return httpx.Response(200, content=b"<invalid>")
        return httpx.Response(200, content=feed(entry(), 1, 0))

    bundle = arxiv_collect(tmp_path / "run", request(queries=('all:"bad"', 'all:"good"')), handler)
    assert bundle.status == "partial"
    assert [query.status for query in bundle.queries] == ["partial", "complete"]
    assert len(bundle.records) == 1
    assert replay_collection(archive_of(tmp_path / "run", bundle)).status == "partial"


def test_arxiv_replay_rejects_missing_consumed_response_reference(tmp_path):
    bundle = arxiv_collect(tmp_path / "run", request(), paged({0: feed(entry(), 1, 0)}))
    data = bundle.model_dump()
    data["queries"][0]["response_ids"] = []
    forged = CollectionBundle.model_validate(data)

    with pytest.raises(ValueError, match="unexpected responses"):
        verify_reconstruction(forged, tmp_path / "run", adapters=REPLAY_ADAPTERS)


def test_arxiv_terminal_failure_stops_later_queries_during_replay(tmp_path):
    queries = ('all:"first"', 'all:"second"')
    bundle = arxiv_collect(
        tmp_path / "run",
        request(queries=queries),
        paged({0: feed(entry(), 1, 0)}),
    )
    data = bundle.model_dump()
    first, second = data["queries"]
    first_response = first["response_ids"][0]
    second_response = second["response_ids"][0]

    first.update(
        status="partial",
        total_count=None,
        pages=0,
        fetched=0,
        outside_window=0,
        response_ids=[],
    )
    data["raw_responses"] = [
        raw for raw in data["raw_responses"] if raw["response_id"] != first_response
    ]
    for row in [*data["events"], *data["materials"]]:
        if row["response_id"] == first_response:
            row["response_id"] = second_response
    data["discoveries"][0]["query_ids"] = [second["query_id"]]
    data["failures"] = [
        {
            "source_type": "arxiv",
            "scope": first["query_id"],
            "code": "cache_miss",
            "message": "cache miss",
            "response_id": None,
        }
    ]
    data["source_outcomes"][0].update(
        status="partial",
        completed_scopes=1,
        requests=1,
        pages=1,
        raw_bytes=data["raw_responses"][0]["body_bytes"],
    )
    data["status"] = "partial"
    forged = CollectionBundle.model_validate(data)

    with pytest.raises(ValueError, match="stopped source"):
        verify_reconstruction(forged, tmp_path / "run", adapters=REPLAY_ADAPTERS)


# F2 · GitHub split/terminal decisions must be replayed, not inferred


def test_split_budget_exhaustion_replays_as_partial(tmp_path):
    def handler(req):
        if req.url.path == "/search/issues":
            return httpx.Response(
                200, json={"total_count": 1001, "incomplete_results": True, "items": []}
            )
        return github_handler(req)

    req = RetrievalRequest(
        window=Window.for_day(date(2026, 10, 24)),
        sources=[GitHubSource(repositories=[REPO])],
        budget=Budget(max_query_splits=0),
    )
    bundle = github_collect(tmp_path / "run", req, handler)
    assert bundle.status == "failed"
    assert all(query.status == "partial" for query in bundle.queries)
    assert replay_collection(archive_of(tmp_path / "run", bundle)).status == "failed"


def test_invalid_search_payload_page_is_observed(tmp_path):
    def handler(req):
        if req.url.path == "/search/issues":
            return httpx.Response(200, json=[])
        return github_handler(req)

    req = RetrievalRequest(
        window=Window.for_day(date(2026, 10, 24)),
        sources=[GitHubSource(repositories=[REPO])],
    )
    bundle = github_collect(tmp_path / "run", req, handler)
    assert bundle.status == "failed"
    assert bundle.queries[0].pages == 1, "a consumed 200 page must stay counted"
    assert replay_collection(archive_of(tmp_path / "run", bundle)).status == "failed"


# F4 · replay must bind the request, the plan and every archived URL


def test_forged_query_plan_is_rejected(tmp_path):
    handler = paged({0: feed(entry(), 1, 0)})
    bundle = arxiv_collect(tmp_path / "run", request(), handler)
    data = bundle.model_dump()
    data["request"]["sources"][0]["queries"] = ['all:"never-executed"']
    forged = CollectionBundle.model_validate(data)
    with pytest.raises(ValueError, match="planned query set"):
        verify_reconstruction(forged, tmp_path / "run", adapters=REPLAY_ADAPTERS)


def test_forged_request_url_is_rejected(tmp_path):
    handler = paged({0: feed(entry(), 1, 0)})
    bundle = arxiv_collect(tmp_path / "run", request(), handler)
    data = bundle.model_dump()
    data["raw_responses"][0]["url"] = "https://example.org/not-arxiv"
    forged = CollectionBundle.model_validate(data)
    with pytest.raises(ValueError, match="request URL"):
        verify_reconstruction(forged, tmp_path / "run", adapters=REPLAY_ADAPTERS)


# F5 · an attempt that already happened must leave evidence


def test_deadline_during_stream_keeps_attempt(tmp_path):
    clock = [0.0]

    class Slow(httpx.SyncByteStream):
        def __iter__(self):
            clock[0] = 2.0
            yield b"x" * 65536

    req = request(max_requests=1, max_elapsed_seconds=1)
    adapter = make_arxiv_adapter(
        client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=Slow()))
        ),
        now=lambda: NOW,
    )
    ledger = BudgetLedger(req.budget, clock=lambda: clock[0], sleep=lambda _: None)
    bundle = collect_sources(
        req, tmp_path, adapters={"arxiv": adapter}, now=lambda: NOW, ledger=ledger
    )
    assert bundle.statistics["requests"] == 1
    assert len(bundle.raw_responses) == 1
    assert bundle.raw_responses[0].error == "elapsed_budget"
    assert [failure.code for failure in bundle.failures] == ["elapsed_budget"]


def test_stream_error_keeps_received_prefix(tmp_path):
    class Broken(httpx.SyncByteStream):
        def __iter__(self):
            yield b"x" * 65536
            raise httpx.ReadError("stream failed")

    req = request(max_requests=1)
    req.retry = RetryPolicy(max_attempts=1)
    bundle = arxiv_collect(
        tmp_path, req, lambda _: httpx.Response(200, stream=Broken()), page_size=1
    )
    assert sum(raw.body_bytes for raw in bundle.raw_responses) == 65536
    assert bundle.raw_responses[0].error == "transport_error"


# F7 · locators must index inside the blob they reference


def test_locator_stays_inside_referenced_blob(tmp_path):
    import xml.etree.ElementTree as ET

    handler = paged({0: feed(entry("2610.00001v1"), 2, 0), 1: feed(entry("2610.00002v1"), 2, 1)})
    bundle = arxiv_collect(tmp_path, request(), handler, page_size=1)
    raws = {raw.response_id: raw for raw in bundle.raw_responses}
    indexes = []
    for material in bundle.materials:
        index = int(material.locator.split("atom:entry[")[1].rstrip("]/atom:summary"))
        tree = ET.fromstring(read_blob(tmp_path, raws[material.response_id]))
        assert index <= len(tree.findall("{http://www.w3.org/2005/Atom}entry"))
        indexes.append(index)
    assert indexes == [1, 1], "each page-local locator restarts at 1"


# F9 · a page rejected by pagination checks must not become cache


def test_rejected_page_is_not_cached(tmp_path):
    calls = []

    def wrong_offset(req):
        calls.append(1)
        return httpx.Response(200, content=feed(entry(), 1, 1))

    cache = tmp_path / "cache"
    first = arxiv_collect(tmp_path / "one", request(), wrong_offset, cache_dir=cache)
    second = arxiv_collect(tmp_path / "two", request(), wrong_offset, cache_dir=cache)
    assert first.status == second.status == "failed"
    assert len(calls) == 2, "the invalid page must not be served from cache"
    assert all(raw.origin == "network" for raw in second.raw_responses)


# F3 · shared record budget must be replayed, not read back from the output


def test_shared_record_budget_is_recomputed(tmp_path):
    def gh(req):
        if req.url.path == "/search/issues" and " updated:" not in req.url.params["q"]:
            return httpx.Response(
                200, json={"total_count": 0, "incomplete_results": False, "items": []}
            )
        return github_handler(req)

    def ar(req):
        return httpx.Response(
            200, content=feed(entry("2610.00001v1") + entry("2610.00002v1"), 2, 0, size=2)
        )

    req = RetrievalRequest(
        window=WINDOW,
        sources=[GitHubSource(repositories=[REPO]), ArxivSource(queries=['all:"x"'])],
        budget=Budget(max_records=2),
    )
    trading = {
        "github": make_github_adapter(
            client=httpx.Client(transport=httpx.MockTransport(gh)), now=lambda: NOW
        ),
        "arxiv": make_arxiv_adapter(
            client=httpx.Client(transport=httpx.MockTransport(ar)), now=lambda: NOW, page_size=2
        ),
    }
    ledger = BudgetLedger(req.budget, clock=lambda: 0.0, sleep=lambda _: None)
    bundle = collect_sources(
        req, tmp_path / "run", adapters=trading, now=lambda: NOW, ledger=ledger
    )
    assert len(bundle.records) == 2  # one GitHub candidate + one arXiv paper

    data = bundle.model_dump()
    removed = {
        record["record_id"] for record in data["records"] if record["source_type"] == "arxiv"
    }
    for field in ("records", "events", "materials", "discoveries"):
        data[field] = [row for row in data[field] if row["record_id"] not in removed]
    for outcome in data["source_outcomes"]:
        if outcome["source_type"] == "arxiv":
            outcome["status"] = "failed"
            outcome["useful_records"] = 0
    data["status"] = "partial"
    forged = CollectionBundle.model_validate(data)
    with pytest.raises(ValueError, match="arxiv"):
        verify_reconstruction(forged, tmp_path / "run", adapters=REPLAY_ADAPTERS)


# F8 · --page-size must reach the transport


def test_cli_page_size_reaches_transport(tmp_path, monkeypatch):
    import sage_vllm_daily.retrieval.arxiv as arxiv_module
    import sage_vllm_daily.retrieval.pipeline as pipeline
    from sage_vllm_daily import cli

    requested = []

    def responder(req):
        requested.append(req.url.params.get("max_results"))
        return httpx.Response(200, content=feed(entry(), 1, 0, size=1))

    def factory(**options):
        return arxiv_module.make_arxiv_adapter(
            client=httpx.Client(transport=httpx.MockTransport(responder)),
            now=lambda: NOW,
            **options,
        )

    monkeypatch.setattr(pipeline, "make_arxiv_adapter", factory)
    monkeypatch.setattr(
        "sys.argv",
        [
            "sage-daily",
            "collect",
            "--date",
            "2026-10-21",
            "--source",
            "arxiv",
            "--keyword",
            "KV cache",
            "--page-size",
            "1",
            "--output",
            str(tmp_path),
        ],
    )
    assert cli.main() == 0
    assert requested == ["1"]


# F10 · the committed contracts must be the current export


def test_committed_contracts_match_export(tmp_path):
    from sage_vllm_daily.workflow.export import export_contracts

    export_contracts(tmp_path)
    committed = Path(__file__).resolve().parents[1] / "examples" / "workflow"
    names = [
        "CollectionBundle.schema.json",
        "CollectionBundle.example.json",
        "CollectionBundle.1.1-single.example.json",
        "CollectionBundle.1.1-mixed.example.json",
        "CollectionCheckpoint.schema.json",
        "protocol-examples.json",
        "index.json",
    ]
    for name in names:
        fresh = (tmp_path / name).read_text(encoding="utf-8").replace("\r\n", "\n")
        saved = (committed / name).read_text(encoding="utf-8").replace("\r\n", "\n")
        assert fresh == saved, f"committed contract is stale: {name}"

    schema = json.loads((committed / "CollectionBundle.schema.json").read_text(encoding="utf-8"))
    assert "source_outcomes" in schema["properties"]
    single = CollectionBundle.model_validate_json(
        (committed / "CollectionBundle.1.1-single.example.json").read_text(encoding="utf-8")
    )
    mixed = CollectionBundle.model_validate_json(
        (committed / "CollectionBundle.1.1-mixed.example.json").read_text(encoding="utf-8")
    )
    assert single.schema_version == mixed.schema_version == "1.1"
    assert {source.source_type for source in mixed.request.sources} == {"github", "arxiv"}


# F11 · a self-consistent trace/URL must still match the requested GitHub roots


def test_github_request_repository_mutation_is_rejected(tmp_path):
    req = RetrievalRequest(
        window=Window.for_day(date(2026, 10, 24)),
        sources=[GitHubSource(repositories=[REPO])],
    )
    bundle = github_collect(tmp_path / "run", req, github_handler)
    assert bundle.status == "complete"
    data = bundle.model_dump()
    data["request"]["sources"][0]["repositories"] = ["vllm-project/vllm-ascend"]
    forged = CollectionBundle.model_validate(data)
    with pytest.raises(ValueError, match="Request/split plan"):
        verify_reconstruction(forged, tmp_path / "run", adapters=REPLAY_ADAPTERS)


def test_github_split_child_window_mutation_is_rejected(tmp_path):
    def truncated(req):
        if req.url.path == "/search/issues" and "created:" in req.url.params["q"]:
            if "2026-10-23T16:00:00Z" in req.url.params["q"]:
                return httpx.Response(
                    200,
                    json={"total_count": 1, "incomplete_results": True, "items": []},
                )
        return httpx.Response(
            200, json={"total_count": 0, "incomplete_results": False, "items": []}
        )

    req = RetrievalRequest(
        window=Window.for_day(date(2026, 10, 24)),
        sources=[GitHubSource(repositories=[REPO])],
        budget=Budget(max_query_splits=1),
    )
    bundle = github_collect(tmp_path / "run", req, truncated)
    assert any(q.status == "split" for q in bundle.queries)
    over_budget = bundle.model_dump()
    over_budget["request"]["budget"]["max_query_splits"] = 0
    with pytest.raises(ValueError, match="split budget"):
        verify_reconstruction(
            CollectionBundle.model_validate(over_budget),
            tmp_path / "run",
            adapters=REPLAY_ADAPTERS,
        )
    data = bundle.model_dump()
    child = next(q for q in data["queries"] if q["parent_id"] is not None)
    child["start"] = child["start"].replace(year=2025)
    forged = CollectionBundle.model_validate(data)
    with pytest.raises(ValueError, match="Request/split plan"):
        verify_reconstruction(forged, tmp_path / "run", adapters=REPLAY_ADAPTERS)
    assert replay_collection(archive_of(tmp_path / "run", bundle))


# F12 · both HTTP decoding and incomplete_results are part of the state machine


def test_github_incomplete_results_with_exact_count_is_partial(tmp_path):
    def incomplete(req):
        return httpx.Response(200, json={"total_count": 0, "incomplete_results": True, "items": []})

    req = RetrievalRequest(
        window=Window.for_day(date(2026, 10, 24)),
        sources=[GitHubSource(repositories=[REPO])],
        budget=Budget(max_query_splits=0),
    )
    bundle = github_collect(tmp_path / "run", req, incomplete)
    assert all(q.status == "partial" and q.incomplete_results for q in bundle.queries)
    assert replay_collection(archive_of(tmp_path / "run", bundle)).status == "failed"


def test_github_invalid_json_http_200_does_not_count_a_page(tmp_path):
    req = RetrievalRequest(
        window=Window.for_day(date(2026, 10, 24)),
        sources=[GitHubSource(repositories=[REPO])],
    )
    bundle = github_collect(
        tmp_path / "run", req, lambda _: httpx.Response(200, content=b"not-json")
    )
    assert all(q.pages == 0 and q.response_ids == [] for q in bundle.queries)
    assert all(f.code == "invalid_json" for f in bundle.failures)
    assert all(raw.status_code == 200 and raw.error is None for raw in bundle.raw_responses)
    assert replay_collection(archive_of(tmp_path / "run", bundle)).status == "failed"


# F13 · shared deadline can prevent dispatch from starting a later adapter


def test_arxiv_dispatch_time_block_without_query_trace_replays(tmp_path):
    clock = [0.0]
    req = RetrievalRequest(
        window=Window.for_day(date(2026, 10, 24)),
        sources=[GitHubSource(repositories=[REPO]), ArxivSource(queries=['all:"x"'])],
        budget=Budget(max_elapsed_seconds=1),
    )

    def empty(req):
        return httpx.Response(
            200, json={"total_count": 0, "incomplete_results": False, "items": []}
        )

    github_adapter = make_github_adapter(
        client=httpx.Client(transport=httpx.MockTransport(empty)), now=lambda: NOW
    )

    def exhaust_after_github(session):
        github_adapter(session)
        clock[0] = 2.0

    bundle = collect_sources(
        req,
        tmp_path / "run",
        adapters={
            "github": exhaust_after_github,
            "arxiv": lambda _: pytest.fail("started"),
        },
        now=lambda: NOW,
        ledger=BudgetLedger(req.budget, clock=lambda: clock[0], sleep=lambda _: None),
    )
    assert bundle.status == "partial"
    assert [o.status for o in bundle.source_outcomes] == ["complete", "failed"]
    assert not [q for q in bundle.queries if q.source_type == "arxiv"]
    assert [(f.scope, f.code) for f in bundle.failures] == [("arxiv", "elapsed_budget")]

    data = bundle.model_dump()
    data["failures"] = []
    forged = CollectionBundle.model_validate(data)
    with pytest.raises(ValueError, match="dispatch failure"):
        verify_reconstruction(forged, tmp_path / "run", adapters=REPLAY_ADAPTERS)
    assert replay_collection(archive_of(tmp_path / "run", bundle)).status == "partial"


# F14 · received prefixes are charged before an expired deadline stops collection


@pytest.mark.parametrize("kind", ["github", "arxiv"])
def test_deadline_keeps_raw_byte_ledger_consistent(tmp_path, kind):
    clock = [0.0]

    class Slow(httpx.SyncByteStream):
        def __iter__(self):
            clock[0] = 2.0
            yield b"x" * 55

    req = RetrievalRequest(
        window=Window.for_day(date(2026, 10, 24)),
        sources=(
            [GitHubSource(repositories=[REPO])]
            if kind == "github"
            else [ArxivSource(queries=['all:"x"'])]
        ),
        budget=Budget(max_elapsed_seconds=1),
    )
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=Slow()))
    )
    adapter = (
        make_github_adapter(client=client, now=lambda: NOW)
        if kind == "github"
        else make_arxiv_adapter(client=client, now=lambda: NOW, page_size=1)
    )
    bundle = collect_sources(
        req,
        tmp_path / kind,
        adapters={kind: adapter},
        now=lambda: NOW,
        ledger=BudgetLedger(req.budget, clock=lambda: clock[0], sleep=lambda _: None),
    )
    assert bundle.statistics["raw_bytes"] == 55
    assert sum(raw.body_bytes for raw in bundle.raw_responses) == 55
    assert [r.error for r in bundle.raw_responses] == ["elapsed_budget"]
    assert read_blob(tmp_path / kind, bundle.raw_responses[0]) == b"x" * 55


def test_legacy_repository_major_archive_replays_and_rejects_forgery(tmp_path, monkeypatch):
    """Exercise the historical root order observed in the real 2026-10-26 archive."""
    from datetime import timedelta

    from sage_vllm_daily.retrieval.github import GitHubCollector

    repos = ["vllm-project/vllm", "vllm-project/vllm-ascend"]
    req = RetrievalRequest(
        window=Window.for_day(date(2026, 10, 24)),
        sources=[GitHubSource(repositories=repos)],
        budget=Budget(max_query_splits=1),
    )

    def legacy_run(self):
        start = self.request.window.start.astimezone(timezone.utc).replace(microsecond=0)
        end = self.request.window.end_exclusive.astimezone(timezone.utc).replace(microsecond=0)
        for repo in self.session.source.repositories:
            for qualifier in ("created", "merged", "closed", "updated"):
                upper = self.started.replace(microsecond=0) if qualifier == "updated" else end
                self.search(repo, qualifier, start, upper)
        self.session.raw_responses = self.http.responses
        self.session.completed_scopes = self._completed_roots()

    def handler(request):
        query = request.url.params["q"]
        root_start = req.window.start.strftime("%Y-%m-%dT%H:%M:%SZ")
        root_end = req.window.end_exclusive.strftime("%Y-%m-%dT%H:%M:%SZ")
        split = "created:" + root_start + ".." + root_end in query
        return httpx.Response(
            200,
            json={"total_count": 1001 if split else 0, "incomplete_results": split, "items": []},
        )

    monkeypatch.setattr(GitHubCollector, "run", legacy_run)
    bundle = github_collect(tmp_path / "run", req, handler)
    assert bundle.queries[0].status == "split"
    assert replay_collection(archive_of(tmp_path / "run", bundle)).status == bundle.status
    root = tmp_path / "archive"
    for mutation in ("repository", "window", "child", "budget", "order", "url"):
        data = bundle.model_dump()
        if mutation == "repository":
            data["request"]["sources"][0]["repositories"] = list(reversed(repos))
        elif mutation == "window":
            data["request"]["window"]["start"] -= timedelta(seconds=1)
        elif mutation == "child":
            data["queries"][1]["start"] += timedelta(seconds=1)
        elif mutation == "budget":
            data["request"]["budget"]["max_query_splits"] = 0
        elif mutation == "order":
            data["queries"][3], data["queries"][4] = data["queries"][4], data["queries"][3]
        else:
            data["raw_responses"][0]["url"] = "https://api.github.com/search/issues?q=bad"
        forged = CollectionBundle.model_validate(data)
        reason = {"budget": "split budget", "url": "Archived search URL"}.get(
            mutation, "Request/split plan"
        )
        with pytest.raises(ValueError, match=reason):
            verify_reconstruction(forged, root, adapters=REPLAY_ADAPTERS)
