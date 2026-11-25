"""Provider boundaries tested through the real harness with offline HTTP."""

import json
import sys

import httpx
import pytest
from pydantic import BaseModel

from sage_vllm_daily.agents import AgentHarness, Budget, LLMClient, RoleConfig, ToolRegistry
from sage_vllm_daily.agents.harness import HarnessError
from sage_vllm_daily.config import ModelConfig, personal_api_key


@pytest.fixture(autouse=True)
def clean_config(monkeypatch):
    for name in (
        "SAGE_DAILY_BACKEND",
        "SAGE_DAILY_MODEL",
        "SAGE_DAILY_BASE_URL",
        "SAGE_DAILY_MODEL_PROXY",
        "LONGCAT_API_KEY",
        "LONGCAT_THINKING",
        "LONGCAT_NATIVE_TOOLS",
        "OPENCODE_GO_API_KEY",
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


def test_defaults_use_opencode_without_falling_back_to_other_provider_keys(monkeypatch):
    config = ModelConfig.from_env()
    assert config == ModelConfig.for_report()
    assert (config.model, config.base_url, config.provider, config.api_key_env) == (
        "deepseek-v4.1-flash",
        "https://opencode.ai/inference/go/openai/v1",
        "opencode-go",
        "OPENCODE_GO_API_KEY",
    )
    monkeypatch.setenv("LONGCAT_API_KEY", "wrong-longcat-key")
    monkeypatch.setenv("SAGE_CODEX_API_KEY", "wrong-sage-key")
    with pytest.raises(ValueError, match="OPENCODE_GO_API_KEY is missing"):
        personal_api_key(config)
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "go-offline-key")
    assert personal_api_key(config) == "go-offline-key"


@pytest.mark.parametrize("entry", [ModelConfig.from_env, ModelConfig.for_report])
def test_opencode_backend_environment_uses_fixed_paid_route(entry, monkeypatch):
    monkeypatch.setenv("SAGE_DAILY_BACKEND", "opencode-go")
    monkeypatch.setenv("SAGE_DAILY_MODEL", "LongCat-2.5")
    monkeypatch.setenv("SAGE_DAILY_BASE_URL", "https://api.longcat.chat/openai/v1")
    config = entry()
    assert config.provider == "opencode-go"
    assert config.model == "deepseek-v4.1-flash"
    assert config.base_url == "https://opencode.ai/inference/go/openai/v1"


def test_explicit_longcat_and_legacy_backend_credentials(monkeypatch):
    config = ModelConfig.from_env("longcat")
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


def test_explicit_longcat_report_rejects_model_from_another_provider(monkeypatch):
    monkeypatch.setenv("SAGE_DAILY_MODEL", "deepseek-v4.1-flash")
    with pytest.raises(ValueError, match="LongCat model"):
        ModelConfig.for_report("longcat")


def test_sdk_base_is_normalized_and_cross_provider_overrides_rejected(monkeypatch):
    monkeypatch.setenv("SAGE_DAILY_BASE_URL", "https://api.longcat.chat/openai/")
    assert ModelConfig.from_env("longcat").base_url == "https://api.longcat.chat/openai/v1"
    with pytest.raises(ValueError, match="provider differ"):
        ModelConfig.from_env("a100")
    monkeypatch.setenv("SAGE_DAILY_BASE_URL", "https://a100-engine.sage.org.ai/v1")
    with pytest.raises(ValueError, match="provider differ"):
        ModelConfig.from_env("longcat")


@pytest.mark.parametrize("entry", ["explicit_report", "default_report", "default_analysis"])
def test_go_uses_paid_model_and_stable_session(entry, monkeypatch):
    monkeypatch.setenv("SAGE_DAILY_MODEL", "deepseek-v4.1-flash-free")
    monkeypatch.setenv("SAGE_DAILY_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("LONGCAT_API_KEY", "longcat-only-key")
    config = (
        ModelConfig.for_report("opencode-go")
        if entry == "explicit_report"
        else ModelConfig.for_report()
        if entry == "default_report"
        else ModelConfig.from_env()
    )
    with pytest.raises(ValueError, match="OPENCODE_GO_API_KEY is missing"):
        personal_api_key(config)
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "go-offline-key")
    sessions = []

    def handler(request):
        assert str(request.url) == "https://opencode.ai/inference/go/openai/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer go-offline-key"
        assert request.headers["User-Agent"].startswith("sage-vllm-daily/")
        sessions.append(request.headers["x-opencode-session"])
        payload = json.loads(request.content)
        assert payload["model"] == "deepseek-v4.1-flash"
        assert payload["reasoning_effort"] == "none"
        assert "chat_template_kwargs" not in payload
        data = reply('{"answer": 7}').json()
        data["model"] = "deepseek-v4.1-flash"
        data["usage"]["opencode"] = {
            "billing_source": "go" if len(sessions) == 1 else "free",
            "allowance": 0.001,
            "tokens": {"reasoning": 0},
        }
        return httpx.Response(200, json=data)

    with LLMClient(config, transport=httpx.MockTransport(handler)) as client:
        messages = [{"role": "user", "content": "Return the answer as JSON"}]
        client.complete("research", messages, Budget("write"))
        with pytest.raises(HarnessError, match="not billed to a Go plan"):
            client.complete("review", messages, Budget("review"))
        assert client.trace.records[0]["billing_source"] == "go"
        assert client.trace.records[0]["go_allowance_usd"] == 0.001
        assert client.trace.records[0]["reasoning_tokens"] == 0
    assert sessions[0] and sessions[0] == sessions[1]


@pytest.mark.parametrize("backend", [None, "opencode-go"])
def test_run_analysis_accepts_default_and_explicit_opencode(backend, monkeypatch, tmp_path):
    from sage_vllm_daily import cli

    seen = []

    def run(*args, **kwargs):
        seen.append(ModelConfig.from_env(kwargs["backend"]))
        return tmp_path / "result"

    argv = ["sage-daily", "run", "--input", "input.json", "--date", "2026-11-24"]
    if backend:
        argv.extend(["--backend", backend])
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(cli, "run_pipeline", run)
    assert cli.main() == 0
    assert len(seen) == 1
    assert seen[0].provider == "opencode-go"
    assert seen[0].model == "deepseek-v4.1-flash"


def test_editorial_and_evaluation_accept_opencode():
    import argparse

    from sage_vllm_daily.editorial.cli import add_editorial_command
    from sage_vllm_daily.eval.runner import add_eval_command

    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    add_editorial_command(commands)
    add_eval_command(commands)
    editorial = parser.parse_args(
        ["write-entry", "--input", "card.json", "--output", "out", "--backend", "opencode-go"]
    )
    evaluation = parser.parse_args(["eval", "--backend", "opencode-go"])
    assert editorial.backend == evaluation.backend == "opencode-go"


@pytest.mark.parametrize(
    "retry_after,max_seconds,retry_enabled,second_status,waited",
    [
        ("29", 90, True, 200, [29]),
        ("29", 20, True, 200, []),
        ("90", 120, True, 200, []),
        (None, 90, True, 200, []),
        ("29", 90, False, 200, []),
        ("29", 90, True, 429, [29]),
    ],
)
def test_go_rate_limit_obeys_service_delay_budget_and_one_retry(
    monkeypatch,
    retry_after,
    max_seconds,
    retry_enabled,
    second_status,
    waited,
):
    from sage_vllm_daily.agents import harness

    calls, sleeps = [], []
    monkeypatch.setattr(harness.time, "sleep", sleeps.append)
    config = ModelConfig.for_report("opencode-go")

    def handler(request):
        calls.append(request.content)
        if len(calls) == 1 or second_status == 429:
            return httpx.Response(429, headers={"Retry-After": retry_after} if retry_after else {})
        data = reply('{"answer": 7}').json()
        data["model"] = config.model
        data["usage"]["opencode"] = {"billing_source": "go"}
        return httpx.Response(200, json=data)

    with LLMClient(
        config, transport=httpx.MockTransport(handler), api_key="go-offline-key"
    ) as client:
        budget = Budget("one", max_seconds=max_seconds)
        if waited and second_status == 200:
            assert client.complete("review", [], budget).message["content"] == '{"answer": 7}'
        else:
            with pytest.raises(harness.ModelRateLimited, match="HTTP 429") as raised:
                client.complete("review", [], budget, retry_rate_limit=retry_enabled)
            assert raised.value.retry_after == (int(retry_after) if retry_after else None)
        assert client.trace.records[0]["http_status"] == 429
        assert client.trace.records[0].get("retry_after_seconds") == (
            int(retry_after) if retry_after else None
        )
        assert len(client.trace.records) == len(calls) == 1 + bool(waited)
        assert sleeps == waited
        assert all(call == calls[0] for call in calls)


def test_report_entry_rejects_legacy_backend_environment(monkeypatch, tmp_path):
    from sage_vllm_daily.cli import main

    monkeypatch.setenv("SAGE_DAILY_BACKEND", "a6000")
    monkeypatch.setenv("LONGCAT_API_KEY", "offline-key")
    monkeypatch.setenv("SAGE_CODEX_API_KEY", "offline-legacy-key")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "sage-daily",
            "assemble-report",
            "--model",
            "--input",
            str(tmp_path / "cards.jsonl"),
            "--output",
            str(tmp_path / "report"),
            "--date",
            "2026-11-04",
        ],
    )
    assert main() == 2
    assert not (tmp_path / "report").exists()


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
        ModelConfig.from_env("longcat"),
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

    with LLMClient(
        ModelConfig.from_env("longcat"), transport=httpx.MockTransport(handler)
    ) as client:
        result = AgentHarness(client).run_tool_loop(
            "search", "Find original evidence", "gap", registry, Answer, Budget("test"), max_steps=2
        )
    assert result.answer == 7
    assert calls == ["https://example.org/pr/1"] and len(requests) == 2


def test_longcat_native_tools_use_the_same_registered_gate(monkeypatch):
    monkeypatch.setenv("LONGCAT_API_KEY", "longcat-offline-key")
    monkeypatch.setenv("LONGCAT_NATIVE_TOOLS", "enabled")
    requests = []
    registry = ToolRegistry()
    registry.register("lookup", {"type": "object", "additionalProperties": False}, lambda: "7")

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert payload["tools"][0]["function"]["name"] == "lookup"
        if len(requests) == 1:
            return httpx.Response(
                200,
                json={
                    "model": "LongCat-2.5",
                    "usage": {"total_tokens": 20},
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "tool_calls": [
                                    {
                                        "id": "call-1",
                                        "type": "function",
                                        "function": {"name": "lookup", "arguments": "{}"},
                                    }
                                ]
                            },
                        }
                    ],
                },
            )
        result = payload["messages"][-1]
        assert result["role"] == "tool" and result["tool_call_id"] == "call-1"
        assert "\n7\n" in result["content"]
        return reply('{"answer":7}')

    budget = Budget("test")
    with LLMClient(
        ModelConfig.from_env("longcat"), transport=httpx.MockTransport(handler)
    ) as client:
        result = AgentHarness(client).run_tool_loop(
            "search", "Find original evidence", "gap", registry, Answer, budget, max_steps=2
        )
    assert result.answer == 7 and budget.tool_calls == 1


def test_missing_longcat_key_fails_before_http(monkeypatch):
    monkeypatch.setenv("SAGE_CODEX_API_KEY", "must-not-use-this-key")
    with pytest.raises(ValueError, match="LONGCAT_API_KEY"):
        LLMClient(
            ModelConfig.from_env("longcat"),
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


@pytest.mark.parametrize(
    "proxy", ["http://127.0.0.1:7890", "https://proxy.example.invalid:8443", ""]
)
def test_explicit_model_proxy_configuration(monkeypatch, proxy):
    monkeypatch.setenv("SAGE_DAILY_MODEL_PROXY", proxy)
    assert ModelConfig.for_report().proxy == (proxy or None)


@pytest.mark.parametrize(
    "proxy",
    [
        "socks5://localhost:7890",
        "http://user:password@localhost:7890",
        "http://localhost:7890/path",
        "http://localhost:7890?secret=x",
        "http://localhost:7890#x",
        "http://localhost:not-a-port",
    ],
)
def test_model_proxy_rejects_unsafe_or_invalid_urls(monkeypatch, proxy):
    monkeypatch.setenv("SAGE_DAILY_MODEL_PROXY", proxy)
    with pytest.raises(ValueError, match="proxy"):
        ModelConfig.from_env("longcat")


@pytest.mark.parametrize("injected_transport", [False, True])
def test_owned_model_client_uses_explicit_proxy_and_keeps_offline_transport(
    monkeypatch, injected_transport
):
    from sage_vllm_daily.agents import harness

    monkeypatch.setenv("LONGCAT_API_KEY", "offline-key")
    monkeypatch.setenv("SAGE_DAILY_MODEL_PROXY", "http://proxy.example.invalid:7890")
    original = httpx.Client
    seen = []
    transport = httpx.MockTransport(lambda request: reply('{"answer":7}'))

    def create(**kwargs):
        seen.append(kwargs)
        # Replace the network only, while checking the real constructor contract.
        assert kwargs["trust_env"] is False
        assert kwargs["proxy"] == (
            None if injected_transport else "http://proxy.example.invalid:7890"
        )
        return original(transport=transport, trust_env=False)

    monkeypatch.setattr(harness.httpx, "Client", create)
    with LLMClient(
        ModelConfig.for_report("longcat"), transport=transport if injected_transport else None
    ) as client:
        result = AgentHarness(client, max_retries=0).run_structured(
            "research", "Extract", "source", Answer, Budget("test")
        )
    assert result.answer == 7 and len(seen) == 1
