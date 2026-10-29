import json
from datetime import date

import httpx

from sage_vllm_daily.collectors.arxiv_collect import collect_arxiv


def feed(entries, total, start, page=1):
    return f"""<feed xmlns="http://www.w3.org/2005/Atom" xmlns:os="http://a9.com/-/spec/opensearch/1.1/">
    <os:totalResults>{total}</os:totalResults><os:startIndex>{start}</os:startIndex><os:itemsPerPage>{page}</os:itemsPerPage>{entries}</feed>""".encode()


def item(pid="1706.03762v7", pub="2017-06-12T17:57:34Z"):
    return f"""<entry><id>https://arxiv.org/abs/{pid}</id><title>Attention Is All You Need</title><summary>Test summary</summary><author><name>A. Author</name></author><category term="cs.LG"/><published>{pub}</published><updated>2026-10-01T00:00:00Z</updated></entry>"""


def test_dedup_across_queries(tmp_path):
    urls = []

    def handler(request):
        urls.append(str(request.url))
        return httpx.Response(200, content=feed(item(), 1, 0, 1))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        m = collect_arxiv(
            date(2017, 6, 13),
            ("Attention", "Transformer"),
            ("cs.LG",),
            tmp_path / "collect",
            page_size=1,
            client=client,
            sleep=lambda _: None,
        )
    assert m["status"] == "complete"
    assert len(m["attempts"]) == 2
    rows = [json.loads(x) for x in (tmp_path / "collect/papers.jsonl").read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["version"] == "v7"
    assert len(rows[0]["matched_query_ids"]) == 2


def test_pagination_and_non200(tmp_path):
    def handler(req):
        start = int(req.url.params["start"])
        return httpx.Response(
            200, content=feed(item() if start == 0 else item("1706.03763v1"), 2, start, 1)
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        m = collect_arxiv(
            date(2017, 6, 13),
            ("Attention",),
            ("cs.LG",),
            tmp_path / "ok",
            page_size=1,
            client=client,
            sleep=lambda _: None,
        )
    assert m["status"] == "complete" and m["records"] == 2
    assert m["queries"][0]["pages"] == 2

    def err(req):
        return httpx.Response(503, content=b"bad")

    with httpx.Client(transport=httpx.MockTransport(err)) as client:
        m = collect_arxiv(
            date(2017, 6, 13),
            ("Attention",),
            (),
            tmp_path / "bad",
            page_size=1,
            client=client,
            sleep=lambda _: None,
        )
    assert m["status"] == "failed" and len(m["errors"]) == 1
    assert len(m["attempts"]) == 3


def test_budget_partial(tmp_path):
    def handler(req):
        return httpx.Response(200, content=feed(item(), 1, 0, 1))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        m = collect_arxiv(
            date(2017, 6, 13),
            ("Attention", "Transformers"),
            (),
            tmp_path / "limited",
            page_size=1,
            max_requests=1,
            client=client,
            sleep=lambda _: None,
        )
    assert m["status"] == "partial"
    assert m["records"] == 1
    assert m["errors"][0]["code"] == "request_budget"
