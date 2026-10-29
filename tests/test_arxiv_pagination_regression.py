"""Same-query pagination drift must not become a false complete result."""

from datetime import date

import httpx

from sage_vllm_daily.collectors.arxiv_collect import collect_arxiv
from sage_vllm_daily.collectors.arxiv_replay import replay_arxiv_collection

DAY = date(2017, 6, 13)


def _feed(offset: int, paper_id: str, *, total: int = 2, size: int = 1):
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:os="http://a9.com/-/spec/opensearch/1.1/">'
        f"<os:totalResults>{total}</os:totalResults>"
        f"<os:startIndex>{offset}</os:startIndex>"
        f"<os:itemsPerPage>{size}</os:itemsPerPage>"
        "<entry>"
        f"<id>https://arxiv.org/abs/{paper_id}</id>"
        "<title>LLM inference optimization</title><summary>Abstract</summary>"
        "<author><name>Test Author</name></author>"
        '<category term="cs.LG"/>'
        "<published>2017-06-12T17:57:34Z</published>"
        "<updated>2017-06-12T17:57:34Z</updated>"
        "</entry></feed>"
    ).encode()


def _collect(tmp_path, second_id: str):
    def handler(request):
        offset = int(request.url.params["start"])
        return httpx.Response(
            200,
            content=_feed(offset, "1706.03762v1" if offset == 0 else second_id),
        )

    output = tmp_path / "run"
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        manifest = collect_arxiv(
            DAY,
            ("LLM inference",),
            ("cs.LG",),
            output,
            client=client,
            page_size=1,
            max_pages=3,
            max_requests=3,
            sleep=lambda _: None,
        )
    return manifest, output


def test_duplicate_between_pages_is_partial_and_replays(tmp_path):
    manifest, output = _collect(tmp_path, "1706.03762v1")
    assert manifest["status"] == "partial"
    assert manifest["records"] == 1
    assert manifest["errors"][0]["code"] == "duplicate_result_in_query"
    assert replay_arxiv_collection(output)["status"] == "verified_partial"


def test_distinct_pages_are_complete_and_replay(tmp_path):
    manifest, output = _collect(tmp_path, "1706.03763v1")
    assert manifest["status"] == "complete"
    assert manifest["records"] == 2
    assert replay_arxiv_collection(output)["status"] == "verified"
