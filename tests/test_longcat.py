"""Provider boundaries tested through the real harness with offline HTTP."""

import json

import httpx
import pytest
from pydantic import BaseModel

from sage_vllm_daily.agents import AgentHarness, Budget, LLMClient, RoleConfig, ToolRegistry
from sage_vllm_daily.config import ModelConfig, personal_api_key


@pytest.fixture(autouse=True)
def clean_config(monkeypatch):
    for name in (
        "SAGE_DAILY_BACKEND",
        "SAGE_DAILY_MODEL",
        "SAGE_DAILY_BASE_URL",
        "LONGCAT_API_KEY",
        "LONGCAT_THINKING",
        "SAGE_CODEX_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)


class Answer(BaseModel):
    answer: int


def reply(content):
    return httpx.Response(
        200,
        json={
            "model": "LongCat-2.5",
            "choices": [
                {"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        },
    )


def test_defaults_and_legacy_backend_credentials(monkeypatch):
    config = ModelConfig.from_env()
    assert (config.model, config.base_url, config.api_key_env) == (
        "LongCat-2.5",
        "https://api.longcat.chat/openai/v1",
        "LONGCAT_API_KEY",
    )
    monkeypatch.setenv("SAGE_CODEX_API_KEY", "sage-only-offline")
    with pytest.raises(ValueError, match="LONGCAT_API_KEY is missing"):
        personal_api_key(config)
    monkeypatch.setenv("LONGCAT_API_KEY", "longcat-only-offline")
    assert personal_api_key(config) == "longcat-only-offline"
    for backend in ("a100", "a6000"):
        legacy = ModelConfig.from_env(backend)
        assert legacy.model == "Qwen/Qwen3.5-35B-A3B"
        assert personal_api_key(legacy) == "sage-only-offline"


def test_sdk_base_is_normalized_and_cross_provider_overrides_rejected(monkeypatch):
    monkeypatch.setenv("SAGE_DAILY_BASE_URL", "https://api.longcat.chat/openai/")
    assert ModelConfig.from_env("longcat").base_url == "https://api.longcat.chat/openai/v1"
    with pytest.raises(ValueError, match="provider differ"):
        ModelConfig.from_env("a100")
    monkeypatch.setenv("SAGE_DAILY_BASE_URL", "https://a100-engine.sage.org.ai/v1")
    with pytest.raises(ValueError, match="provider differ"):
        ModelConfig.from_env("longcat")


@pytest.mark.parametrize("thinking,temperature", [("disabled", 0.7), ("enabled", 1.0)])
@pytest.mark.parametrize("role", ["research", "review", "search"])
def test_longcat_payload_and_strict_schema(monkeypatch, thinking, temperature, role):
    monkeypatch.setenv("LONGCAT_THINKING", thinking)
    monkeypatch.setenv("LONGCAT_API_KEY", "longcat-offline-key")
    monkeypatch.setenv("SAGE_CODEX_API_KEY", "wrong-provider-key")
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert str(request.url) == "https://api.longcat.chat/openai/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer longcat-offline-key"
        assert payload["model"] == "LongCat-2.5"
        assert payload["thinking"] == {"type": thinking}
        assert payload["temperature"] == temperature
        assert "chat_template_kwargs" not in payload and "response_format" not in payload
        return reply('{"answer": "bad"}' if len(requests) == 1 else '{"answer": 7}')

    with LLMClient(
        ModelConfig.from_env(),
        transport=httpx.MockTransport(handler),
        roles={role: RoleConfig(temperature=0, json_object=True)},
    ) as client:
        result = AgentHarness(client).run_structured(
            role, "Extract", "source", Answer, Budget("test")
        )
        assert result.answer == 7 and len(requests) == 2
        assert "longcat-offline-key" not in json.dumps(client.trace.records)


def test_longcat_search_uses_registered_json_tools_without_capability_probe(monkeypatch):
    monkeypatch.setenv("LONGCAT_API_KEY", "longcat-offline-key")
    registry = ToolRegistry()
    calls = []
    registry.register(
        "lookup",
        {
            "type": "object",
            "properties": {"url": {"type": "string", "format": "uri"}},
            "required": ["url"],
            "additionalProperties": False,
        },
        lambda url: calls.append(url) or "Original source says 7",
        ("example.org",),
    )
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert "tools" not in payload and "tool_choice" not in payload
        assert "Available tools:" in payload["messages"][0]["content"]
        return reply(
            '{"tool":"lookup","args":{"url":"https://example.org/pr/1"}}'
            if len(requests) == 1
            else '{"answer":7}'
        )

    with LLMClient(ModelConfig.from_env(), transport=httpx.MockTransport(handler)) as client:
        result = AgentHarness(client).run_tool_loop(
            "search", "Find original evidence", "gap", registry, Answer, Budget("test"), max_steps=2
        )
    assert result.answer == 7
    assert calls == ["https://example.org/pr/1"] and len(requests) == 2


def test_missing_longcat_key_fails_before_http(monkeypatch):
    monkeypatch.setenv("SAGE_CODEX_API_KEY", "must-not-use-this-key")
    with pytest.raises(ValueError, match="LONGCAT_API_KEY"):
        LLMClient(
            ModelConfig.from_env(),
            transport=httpx.MockTransport(lambda _: pytest.fail("Must fail before HTTP")),
        )


def test_screening_does_not_reuse_qwen_verdicts_for_longcat(tmp_path, monkeypatch):
    from dataclasses import replace
    from functools import partial

    from sage_vllm_daily.operators.search import planning

    monkeypatch.setenv("LONGCAT_API_KEY", "offline-longcat")
    monkeypatch.setenv("SAGE_CODEX_API_KEY", "offline-sage")
    calls = []

    def handler(request):
        calls.append(json.loads(request.content)["model"])
        return reply('{"verdicts":[{"record_id":"p1","verdict":"relevant","reason":"test"}]}')

    monkeypatch.setattr(
        planning, "LLMClient", partial(LLMClient, transport=httpx.MockTransport(handler))
    )
    rows = [{"record_id": "record-1", "title": "Candidate"}]
    for config in (
        ModelConfig.from_env("a100"),
        ModelConfig.from_env("longcat"),
        replace(ModelConfig.from_env("longcat"), thinking=True),
    ):
        screen = planning.ModelScreen(config, tmp_path)
        first = screen(rows)
        assert screen(rows) == first
    assert calls == ["Qwen/Qwen3.5-35B-A3B", "LongCat-2.5", "LongCat-2.5"]
