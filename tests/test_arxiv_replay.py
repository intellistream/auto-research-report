import json
from datetime import date

import httpx
import pytest

from sage_vllm_daily.collectors.arxiv_collect import collect_arxiv
from sage_vllm_daily.collectors.arxiv_replay import replay_arxiv_collection


def feed(entries, total, start, page=1):
    return (
        f'<feed xmlns="http://www.w3.org/2005/Atom" '
        f'xmlns:os="http://a9.com/-/spec/opensearch/1.1/">'
        f"<os:totalResults>{total}</os:totalResults>"
        f"<os:startIndex>{start}</os:startIndex>"
        f"<os:itemsPerPage>{page}</os:itemsPerPage>{entries}</feed>"
    ).encode()


def item(pid):
    return (
        f"<entry><id>https://arxiv.org/abs/{pid}</id>"
        "<title>LLM Inference</title><summary>Test abstract</summary>"
        '<author><name>A. Author</name></author><category term="cs.LG"/>'
        "<published>2017-06-12T17:57:34Z</published>"
        "<updated>2017-06-13T00:00:00Z</updated></entry>"
    )


def archive(tmp_path, *, keywords=("Attention", "Transformer"), max_requests=10):
    def handler(request):
        start = int(request.url.params["start"])
        return httpx.Response(
            200,
            content=feed(item("1706.03762v2") if start == 0 else item("1706.03763v1"), 2, start, 1),
        )

    path = tmp_path / "run"
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        manifest = collect_arxiv(
            date(2017, 6, 13),
            keywords,
            ("cs.LG",),
            path,
            page_size=1,
            max_requests=max_requests,
            client=client,
            sleep=lambda _: None,
        )
    return path, manifest


def test_replay_two_queries_two_pages_and_dedup(tmp_path):
    path, manifest = archive(tmp_path)
    assert manifest["status"] == "complete"
    assert replay_arxiv_collection(path) == {
        "status": "verified",
        "queries": 2,
        "responses": 4,
        "papers": 2,
    }


def test_replay_rejects_modified_raw_xml(tmp_path):
    path, manifest = archive(tmp_path)
    raw = path / manifest["attempts"][0]["raw_file"]
    raw.write_bytes(raw.read_bytes() + b" ")
    with pytest.raises(ValueError, match="SHA-256"):
        replay_arxiv_collection(path)


def test_replay_rejects_modified_normalized_record(tmp_path):
    path, _ = archive(tmp_path)
    saved = path / "papers.jsonl"
    records = [json.loads(x) for x in saved.read_text(encoding="utf-8").splitlines()]
    records[0]["title"] = "Altered title"
    saved.write_text("".join(json.dumps(x) + "\n" for x in records), encoding="utf-8")
    with pytest.raises(ValueError, match="Saved papers differ"):
        replay_arxiv_collection(path)


def test_replay_rejects_tampered_query_trace(tmp_path):
    path, _ = archive(tmp_path)
    p = path / "manifest.json"
    manifest = json.loads(p.read_text(encoding="utf-8"))
    manifest["queries"][0]["expression"] = 'all:"unrelated"'
    p.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="Query trace"):
        replay_arxiv_collection(path)


def test_replay_partial_is_verified_but_not_complete(tmp_path):
    path, manifest = archive(tmp_path, max_requests=1)
    assert manifest["status"] == "partial"
    result = replay_arxiv_collection(path)
    assert result["status"] == "verified_partial"
    assert result["papers"] == 1


def test_replay_empty_success(tmp_path):
    path = tmp_path / "empty"
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=feed("", 0, 0, 1)))
    ) as client:
        manifest = collect_arxiv(
            date(2017, 6, 13), ("missing",), (), path, page_size=1, client=client
        )
    assert manifest["status"] == "complete"
    assert replay_arxiv_collection(path)["papers"] == 0
