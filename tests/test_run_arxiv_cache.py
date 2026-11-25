"""Exercise the run --collect binding with real adapters and simulated HTTP."""

from datetime import timedelta

import httpx
import pytest
from test_arxiv_adapter import DAY, NOW, entry, feed, request

from sage_vllm_daily.orchestration.daily import run_pipeline
from sage_vllm_daily.retrieval import pipeline
from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
from sage_vllm_daily.retrieval.dispatch import collect_sources


@pytest.mark.parametrize("reuse", [False, True])
@pytest.mark.parametrize("cache_enabled", [False, True])
def test_run_collect_reuses_arxiv_capture(tmp_path, monkeypatch, reuse, cache_enabled):
    calls, bundles, options = [], [], []
    clock = [NOW]

    def handle(req):
        calls.append(req)
        return httpx.Response(200, content=feed(entry(), 1, 0))

    def adapter(**kwargs):
        options.append(dict(kwargs))
        if not cache_enabled:
            kwargs["cache_dir"] = None
        return make_arxiv_adapter(
            **kwargs,
            client=httpx.Client(transport=httpx.MockTransport(handle)),
            now=lambda: clock[0],
            sleep=lambda _: None,
        )

    class Collected(Exception):
        pass

    def capture(req, output_root, *, collector):
        # Stop at the collection boundary; downstream analysis is covered elsewhere.
        bundle = collector(req, tmp_path / f"staging-{len(bundles)}")
        bundles.append(bundle)
        raise Collected

    monkeypatch.setattr(pipeline, "make_arxiv_adapter", adapter)
    monkeypatch.setattr(
        pipeline,
        "collect_sources",
        lambda *args, **kwargs: collect_sources(*args, **kwargs, now=lambda: clock[0]),
    )
    monkeypatch.setattr(pipeline, "run_collection", capture)
    monkeypatch.setattr("sage_vllm_daily.orchestration.daily.personal_api_key", lambda _: "offline")
    roots = [tmp_path / "previous"] if reuse else []
    for _ in range(2):
        with pytest.raises(Collected):
            run_pipeline(
                None,
                DAY,
                tmp_path / "outputs",
                collection_request=request(),
                collection_root=tmp_path / "collections",
                reuse_collections=roots,
            )
        clock[0] += timedelta(minutes=1)

    assert all(bundle.status == "complete" for bundle in bundles)
    assert len(calls) == (1 if cache_enabled else 2)
    assert [b.source_outcomes[0].requests for b in bundles] == [1, 0 if cache_enabled else 1]
    assert all(o["cache_ttl_seconds"] == 3600 for o in options)
    assert all(o["cache_dir"] == tmp_path / "collections/.cache/arxiv" for o in options)
    if cache_enabled:
        raw = bundles[1].raw_responses[0]
        assert raw.origin == "cache"
        assert raw.captured_at == bundles[0].raw_responses[0].captured_at
        assert raw.reused_at == NOW + timedelta(minutes=1)
