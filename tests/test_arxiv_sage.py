"""Offline bridge checks; true SAGE graph smoke is a manual acceptance command."""

from datetime import date

import httpx
import pytest

from sage_vllm_daily.collectors.arxiv_collect import collect_arxiv

try:
    from sage_vllm_daily.collectors import arxiv_sage
except ModuleNotFoundError as exc:
    if exc.name == "sage":
        pytest.skip("SAGE runtime unavailable in this Python environment", allow_module_level=True)
    raise


def _feed():
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:os="http://a9.com/-/spec/opensearch/1.1/">'
        "<os:totalResults>1</os:totalResults>"
        "<os:startIndex>0</os:startIndex><os:itemsPerPage>1</os:itemsPerPage>"
        "<entry><id>https://arxiv.org/abs/1706.03762v7</id>"
        "<title>Attention Is All You Need</title><summary>Abstract</summary>"
        '<author><name>Author</name></author><category term="cs.LG"/>'
        "<published>2017-06-12T17:57:34Z</published>"
        "<updated>2026-10-01T00:00:00Z</updated></entry></feed>"
    ).encode()


def test_source_emits_exactly_one_collection_and_verified_receipt(tmp_path, monkeypatch):
    def offline_collect(day, keywords, categories, output, **budgets):
        with httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, content=_feed()))
        ) as client:
            return collect_arxiv(
                day, keywords, categories, output, client=client, sleep=lambda _: None, page_size=1
            )

    monkeypatch.setattr(arxiv_sage, "collect_arxiv", offline_collect)
    output = tmp_path / "collection"
    source = arxiv_sage.ArxivCollectionSource(
        date(2017, 6, 13), ("Attention",), ("cs.LG",), output, {}
    )
    message = source.execute()
    assert message["status"] == "complete"
    arxiv_sage.VerifyCollectionSink().execute(message)
    assert (output / "manifest.json").exists()
    assert source.done
    assert type(source.execute()).__name__ == "StopSignal"
