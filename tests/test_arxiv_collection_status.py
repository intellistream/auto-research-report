import httpx
import pytest
from test_arxiv_adapter import NOW, feed

from sage_vllm_daily.cli import main
from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
from sage_vllm_daily.retrieval.dispatch import collect_sources
from sage_vllm_daily.retrieval.pipeline import run_collection


@pytest.mark.parametrize("mode", ["empty", "failed", "partial"])
def test_collection_cli_distinguishes_empty_from_incomplete(tmp_path, monkeypatch, capsys, mode):
    def handle(req):
        expression = req.url.params["search_query"]
        if mode == "failed" or (mode == "partial" and "two" in expression):
            raise httpx.ReadTimeout("offline timeout")
        return httpx.Response(200, content=feed("", 0, 0))

    def local(request, root):
        adapter = make_arxiv_adapter(
            client=httpx.Client(transport=httpx.MockTransport(handle)),
            now=lambda: NOW,
            sleep=lambda _: None,
        )
        return collect_sources(request, root, adapters={"arxiv": adapter}, now=lambda: NOW)

    monkeypatch.setattr(
        "sage_vllm_daily.retrieval.cli.run_collection",
        lambda request, output, **kwargs: run_collection(request, output, collector=local),
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "sage-daily",
            "collect",
            "--date",
            "2026-10-21",
            "--source",
            "arxiv",
            "--query",
            'all:"one"',
            "--query",
            'all:"two"',
            "--output",
            str(tmp_path),
        ],
    )
    code = main()
    output = capsys.readouterr().out
    assert code == (0 if mode == "empty" else 2)
    if mode == "empty":
        assert "请求成功，本次查询结果为 0" in output
    else:
        assert ("部分完成" if mode == "partial" else "请求失败，结果未确认") in output
        assert "未完成查询/范围" in output
        assert "本次查询结果为 0" not in output
