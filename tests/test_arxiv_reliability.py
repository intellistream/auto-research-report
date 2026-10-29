"""All scenarios are offline; no arXiv service or model key required."""

import json
from datetime import date

import httpx
import pytest

from sage_vllm_daily.collectors.arxiv_collect import collect_arxiv
from sage_vllm_daily.collectors.arxiv_replay import replay_arxiv_collection

DAY = date(2017, 6, 13)


def atom(*, total=1, index=0, page_size=1):
    body = (
        (
            "<entry><id>https://arxiv.org/abs/1706.03762v7</id>"
            "<title>Attention Is All You Need</title><summary>Abstract</summary>"
            '<author><name>Author</name></author><category term="cs.LG"/>'
            "<published>2017-06-12T17:57:34Z</published>"
            "<updated>2026-10-01T00:00:00Z</updated></entry>"
        )
        if total
        else ""
    )
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:os="http://a9.com/-/spec/opensearch/1.1/">'
        f"<os:totalResults>{total}</os:totalResults>"
        f"<os:startIndex>{index}</os:startIndex>"
        f"<os:itemsPerPage>{page_size}</os:itemsPerPage>{body}</feed>"
    ).encode()


def collect(tmp_path, handler, **opts):
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return collect_arxiv(
            DAY,
            ("Attention",),
            ("cs.LG",),
            tmp_path / "run",
            page_size=1,
            client=client,
            sleep=lambda _: None,
            **opts,
        )


def test_503_then_success_keeps_both_attempts_and_replays(tmp_path):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return (
            httpx.Response(503, content=b"temporarily down")
            if len(calls) == 1
            else httpx.Response(200, content=atom())
        )

    manifest = collect(tmp_path, handler)
    assert manifest["status"] == "complete"
    assert manifest["records"] == 1
    assert manifest["statistics"]["requests"] == 2
    assert manifest["attempts"][0]["error_code"] == "http_503"
    assert manifest["attempts"][1]["error_code"] is None
    assert replay_arxiv_collection(tmp_path / "run")["responses"] == 2


def test_429_retry_after_honored_with_injected_clock(tmp_path):
    elapsed = [100.0]
    waits = []

    def clock():
        return elapsed[0]

    def sleep(seconds):
        waits.append(seconds)
        elapsed[0] += seconds

    seen = [0]

    def handler(request):
        seen[0] += 1
        if seen[0] == 1:
            return httpx.Response(429, headers={"Retry-After": "7"}, content=b"slow")
        return httpx.Response(200, content=atom())

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        manifest = collect_arxiv(
            DAY, ("Attention",), (), tmp_path / "run", client=client, clock=clock, sleep=sleep
        )
    assert manifest["status"] == "complete"
    assert waits == [7.0]
    assert replay_arxiv_collection(tmp_path / "run")["status"] == "verified"


def test_503_exhausts_retries_and_preserves_audit(tmp_path):
    manifest = collect(tmp_path, lambda _: httpx.Response(503, content=b"no"))
    assert manifest["status"] == "failed"
    assert manifest["errors"][0]["code"] == "http_503"
    assert len(manifest["attempts"]) == 3
    assert all(x["raw_file"] for x in manifest["attempts"])


def test_non_retryable_404_is_single_attempt(tmp_path):
    manifest = collect(tmp_path, lambda _: httpx.Response(404, content=b"missing"))
    assert manifest["status"] == "failed"
    assert manifest["errors"][0]["code"] == "http_404"
    assert len(manifest["attempts"]) == 1


def test_timeout_retry_then_success(tmp_path):
    seen = [0]

    def handler(request):
        seen[0] += 1
        if seen[0] == 1:
            raise httpx.ReadTimeout("simulated", request=request)
        return httpx.Response(200, content=atom())

    manifest = collect(tmp_path, handler)
    assert manifest["status"] == "complete"
    assert manifest["attempts"][0]["error_code"] == "timeout"
    assert manifest["statistics"]["requests"] == 2
    assert replay_arxiv_collection(tmp_path / "run")["status"] == "verified"


def test_request_budget_counts_failed_attempts(tmp_path):
    manifest = collect(tmp_path, lambda _: httpx.Response(503, content=b"busy"), max_requests=1)
    assert manifest["status"] == "failed"
    assert manifest["errors"][0]["code"] == "request_budget"
    assert manifest["statistics"]["requests"] == 1


def test_raw_byte_budget_prevents_processing_truncated_xml(tmp_path):
    manifest = collect(tmp_path, lambda _: httpx.Response(200, content=atom()), max_raw_bytes=30)
    assert manifest["status"] == "failed"
    assert manifest["errors"][0]["code"] == "raw_byte_budget"
    assert manifest["attempts"][0]["body_truncated"] is True
    assert manifest["statistics"]["raw_bytes"] == 30
    raw_file = tmp_path / "run" / manifest["attempts"][0]["raw_file"]
    assert len(raw_file.read_bytes()) == 30


def test_elapsed_budget_is_distinct_from_empty_query(tmp_path):
    elapsed = [0.0]

    def clock():
        elapsed[0] += 1.0
        return elapsed[0]

    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=atom()))
    ) as client:
        manifest = collect_arxiv(
            DAY,
            ("Attention",),
            (),
            tmp_path / "run",
            client=client,
            clock=clock,
            sleep=lambda _: None,
            max_elapsed_seconds=0.1,
        )
    assert manifest["status"] == "failed"
    assert manifest["errors"][0]["code"] == "elapsed_budget"
    assert manifest["records"] == 0


def test_replay_catches_mutated_retry_blob(tmp_path):
    calls = [0]

    def handler(request):
        calls[0] += 1
        return (
            httpx.Response(503, content=b"server temporarily unavailable")
            if calls[0] == 1
            else httpx.Response(200, content=atom())
        )

    manifest = collect(tmp_path, handler)
    path = tmp_path / "run" / manifest["attempts"][0]["raw_file"]
    path.write_bytes(path.read_bytes() + b"tampered")
    with pytest.raises(ValueError, match="SHA-256"):
        replay_arxiv_collection(tmp_path / "run")


def test_manifest_contains_declared_budgets(tmp_path):
    collect(
        tmp_path, lambda _: httpx.Response(200, content=atom()), max_requests=2, max_raw_bytes=10000
    )
    saved = json.loads((tmp_path / "run" / "manifest.json").read_text(encoding="utf-8"))
    assert saved["request"]["max_attempts"] == 3
    assert saved["request"]["max_requests"] == 2
    assert saved["request"]["max_raw_bytes"] == 10000
    assert saved["statistics"]["pages"] == 1
