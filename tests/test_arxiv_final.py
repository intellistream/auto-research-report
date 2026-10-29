"""Extra adversarial tests for incomplete archives and version semantics."""

import json
from datetime import date

import httpx
import pytest

from sage_vllm_daily.collectors.arxiv_collect import collect_arxiv
from sage_vllm_daily.collectors.arxiv_replay import replay_arxiv_collection

DAY = date(2017, 6, 13)


def feed(entries, total, start, size=1):
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:os="http://a9.com/-/spec/opensearch/1.1/">'
        f"<os:totalResults>{total}</os:totalResults>"
        f"<os:startIndex>{start}</os:startIndex>"
        f"<os:itemsPerPage>{size}</os:itemsPerPage>{entries}</feed>"
    ).encode()


def paper(arxiv_id, published="2017-06-12T17:57:34Z"):
    return (
        f"<entry><id>https://arxiv.org/abs/{arxiv_id}</id>"
        "<title>LLM Serving</title><summary>Test abstract</summary>"
        '<author><name>Test</name></author><category term="cs.DC"/>'
        f"<published>{published}</published>"
        "<updated>2026-10-01T00:00:00Z</updated></entry>"
    )


def collect(tmp_path, handler, **overrides):
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return collect_arxiv(
            DAY,
            ("LLM Serving",),
            ("cs.DC",),
            tmp_path / "run",
            client=client,
            page_size=1,
            sleep=lambda _: None,
            **overrides,
        )


def test_failed_archive_replays_as_failed(tmp_path):
    manifest = collect(tmp_path, lambda _: httpx.Response(404, content=b"not found"))
    assert manifest["status"] == "failed"
    assert replay_arxiv_collection(tmp_path / "run")["status"] == "verified_failed"


def test_failed_503_archive_replays_as_failed(tmp_path):
    manifest = collect(tmp_path, lambda _: httpx.Response(503, content=b"temporary"))
    assert manifest["status"] == "failed"
    assert replay_arxiv_collection(tmp_path / "run")["status"] == "verified_failed"


def test_partial_second_page_replays(tmp_path):
    def handler(request):
        if int(request.url.params["start"]) == 0:
            return httpx.Response(200, content=feed(paper("1706.03762v2"), 2, 0))
        return httpx.Response(404, content=b"missing second page")

    manifest = collect(tmp_path, handler)
    assert manifest["status"] == "partial"
    assert replay_arxiv_collection(tmp_path / "run")["status"] == "verified_partial"


def test_record_budget_partial_replays(tmp_path):
    def handler(request):
        start = int(request.url.params["start"])
        return httpx.Response(
            200, content=feed(paper("1706.03762v1" if start == 0 else "1706.03763v1"), 2, start)
        )

    manifest = collect(tmp_path, handler, max_records=1)
    assert manifest["status"] == "partial"
    assert manifest["records"] == 1
    assert replay_arxiv_collection(tmp_path / "run")["status"] == "verified_partial"


def test_outside_window_excluded_with_trace(tmp_path):
    manifest = collect(
        tmp_path,
        lambda _: httpx.Response(
            200, content=feed(paper("1706.03762v1", "2017-06-13T17:57:34Z"), 1, 0)
        ),
    )
    assert manifest["status"] == "complete"
    assert manifest["records"] == 0
    assert manifest["queries"][0]["outside_window"] == 1
    assert replay_arxiv_collection(tmp_path / "run")["status"] == "verified"


def test_manifest_count_tampering_fails(tmp_path):
    collect(tmp_path, lambda _: httpx.Response(200, content=feed(paper("1706.03762v1"), 1, 0)))
    path = tmp_path / "run" / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["statistics"]["raw_bytes"] += 1
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="Raw-byte statistics"):
        replay_arxiv_collection(tmp_path / "run")


def test_version_is_observed_latest_not_historical(tmp_path):
    manifest = collect(
        tmp_path, lambda _: httpx.Response(200, content=feed(paper("1706.03762v7"), 1, 0))
    )
    record = json.loads((tmp_path / "run" / "papers.jsonl").read_text(encoding="utf-8"))
    assert record["version"] == "v7"
    assert record["published"].startswith("2017-06-12")
    assert record["updated"].startswith("2026-10-01")
    assert "historical version updates are not exhaustively discoverable" in " ".join(
        manifest["coverage_limitations"]
    )
