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
