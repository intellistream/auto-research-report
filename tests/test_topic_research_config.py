"""Research model identity and report reuse follow independent reader configuration."""

import pytest

from sage_vllm_daily.config import OPENCODE_GO_MODEL, ModelConfig
from sage_vllm_daily.topics import api
from sage_vllm_daily.topics.storage import ResearchStore


@pytest.fixture(autouse=True)
def isolated_research_configuration(monkeypatch):
    for name in (
        "RESEARCH_MODEL_BACKEND",
        "RESEARCH_MODEL",
        "SAGE_DAILY_BACKEND",
        "SAGE_DAILY_MODEL",
        "SAGE_DAILY_BASE_URL",
        "SAGE_DAILY_MODEL_PROXY",
        "LONGCAT_THINKING",
        "LONGCAT_NATIVE_TOOLS",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("daily_backend", ["longcat", "a100", "unrecognized-daily-backend"])
def test_research_defaults_to_opencode_independently_of_daily_settings(monkeypatch, daily_backend):
    monkeypatch.setenv("SAGE_DAILY_BACKEND", daily_backend)
    monkeypatch.setenv("SAGE_DAILY_MODEL", "daily-only-model")
    config = ModelConfig.for_research()
    assert config.provider == "opencode-go"
    assert config.base_url == "https://opencode.ai/inference/go/openai/v1"
    assert config.model == OPENCODE_GO_MODEL
    assert config.api_key_env == "OPENCODE_GO_API_KEY"


@pytest.mark.parametrize("model", ["deepseek-v4-pro", "openai/gpt-5.4", "Qwen/Qwen3.5-35B-A3B"])
def test_research_model_can_be_selected_without_changing_daily_model(monkeypatch, model):
    monkeypatch.setenv("RESEARCH_MODEL", model)
    assert ModelConfig.for_research().model == model
    assert ModelConfig.for_report("longcat").model == "LongCat-2.5"


@pytest.mark.parametrize(
    "model", ["", " ", "bad model", "model\nname", "../model", "model?key=value", "模型", "x" * 121]
)
def test_invalid_research_model_names_are_rejected(monkeypatch, model):
    monkeypatch.setenv("RESEARCH_MODEL", model)
    with pytest.raises(ValueError, match="Invalid research model name"):
        ModelConfig.for_research()


@pytest.mark.parametrize(
    "backend,model", [(None, None), ("opencode-go", "deepseek-v4-pro"), ("longcat", "LongCat-2.5")]
)
def test_api_model_identity_matches_the_model_used_for_live_queries(monkeypatch, backend, model):
    if backend:
        monkeypatch.setenv("RESEARCH_MODEL_BACKEND", backend)
    if model:
        monkeypatch.setenv("RESEARCH_MODEL", model)
    monkeypatch.setenv("SAGE_DAILY_MODEL", "LongCat-2.5")
    actual = []

    def capture_query(query, *, days, backend, progress):
        config = ModelConfig.for_research(backend)
        actual.append(config)
        return {"query": query, "days": days}

    monkeypatch.setattr(api, "run_query", capture_query)
    api._live_query("KV cache", days=30, progress=lambda stage: None)
    config = actual[0]
    assert api._model_identity() == {
        "backend": backend or "opencode-go",
        "model": config.model,
        "reviewModel": "deepseek-v4-pro" if config.provider == "opencode-go" else config.model,
        "baseUrl": config.base_url,
        "thinking": config.thinking,
    }


@pytest.mark.parametrize(
    "synthesis_status,cacheable",
    [
        ("approved", True),
        ("needs_review", False),
        ("unavailable", False),
        ("insufficient_evidence", False),
        ("missing-status", False),
        ("legacy", True),
    ],
)
def test_cache_requires_research_synthesis_approval_but_keeps_legacy_reports(
    tmp_path, synthesis_status, cacheable
):
    store = ResearchStore(tmp_path)
    first, reused = store.enqueue("KV cache", 30, fingerprint="same-research-request")
    assert not reused
    assert store.claim_next()["id"] == first["id"]
    report = {
        "title": "缓存调研",
        "version": "research-config-test",
        "synthesisStatus": "generated",
        "coverage": {"sources": [{"status": "complete"}]},
        "review": {"status": "approved"},
        "prCoverage": {"pending": 0, "direct": 1, "summarized": 1},
    }
    if synthesis_status != "legacy":
        report["researchSynthesis"] = (
            {} if synthesis_status == "missing-status" else {"status": synthesis_status}
        )
    store.complete(first["id"], report, "<p>已保存的报告</p>")
    assert store.artifacts(first["id"])[0] == report
    second, reused = ResearchStore(tmp_path).enqueue(
        "KV cache", 30, fingerprint="same-research-request"
    )
    assert reused is cacheable
    assert second["cached"] is cacheable
    assert (second["id"] == first["id"]) is cacheable
