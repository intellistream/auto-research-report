"""Offline contracts for research tiers, provider protocols and safe model fallback."""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from threading import Barrier, BoundedSemaphore, Event, Lock

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, Field

from sage_vllm_daily.agents import harness
from sage_vllm_daily.agents.harness import (
    AgentHarness,
    Budget,
    BudgetExceeded,
    HarnessCancelled,
    HarnessError,
    LLMClient,
    LLMResponse,
    ModelRateLimited,
    RoleConfig,
    Trace,
    _InvalidFinalJSON,
    _ModelHTTPError,
    _OutputTruncated,
    _ProtocolError,
    _ToolsUnsupported,
    _TransportError,
    reset_account_coordinators,
)
from sage_vllm_daily.agents.tools import ToolRegistry
from sage_vllm_daily.config import (
    OPENCODE_GO_MODEL,
    ModelConfig,
    ResearchModelRouting,
    model_protocol,
    openalex_api_key,
    opencode_go_base_url,
    research_concurrency_limits,
    research_max_dynamic_seconds,
    research_model_routing,
    research_review_model,
)

KEY = "offline-routing-credential-never-valid"
OPENAI_BASE = "https://opencode.ai/inference/go/openai/v1"
ANTHROPIC_BASE = "https://opencode.ai/inference/go/anthropic/v1"
MESSAGES = [{"role": "user", "content": "Return the answer as JSON."}]
TIER_DEFAULTS = [
    ("fast", "glm-5.3-flash", "chat-completions", "none", 3072, 60),
    ("reader", "glm-5.3", "chat-completions", "low", 6144, 120),
    ("writer", "glm-5.3", "chat-completions", "low", 16384, 180),
    ("review", "glm-5.3-flash", "chat-completions", "none", 4096, 120),
]
ANTHROPIC_MODELS = [
    "qwen4-max",
    "qwen3.8-max",
    "qwen3.8-flash",
    "claude-haiku-5-5",
    "qwen3.7-plus",
    "minimax-m3",
]
TOOL_SCHEMA = {
    "type": "object",
    "properties": {"value": {"type": "integer"}},
    "required": ["value"],
    "additionalProperties": False,
}


@pytest.fixture(autouse=True)
def isolated_model_environment(monkeypatch):
    """Developer credentials and routing preferences must never affect these tests."""
    for name in tuple(os.environ):
        if name.startswith(("RESEARCH_", "SAGE_DAILY_", "LONGCAT_")) or name in {
            "OPENCODE_GO_API_KEY",
            "SAGE_CODEX_API_KEY",
            "OPENALEX_API_KEY",
        }:
            monkeypatch.delenv(name, raising=False)
    reset_account_coordinators()
    yield
    reset_account_coordinators()


@pytest.fixture
def anthropic_writer(monkeypatch):
    """Keep Messages and cross-protocol fallback tests independent of default routing."""
    monkeypatch.setenv("RESEARCH_WRITER_MODEL", "qwen4-max")
    monkeypatch.setenv("RESEARCH_WRITER_FALLBACK_MODEL", "glm-5.3")
    return ModelConfig.for_research_tier("writer")


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: int = Field(strict=True)


def chat_reply(
    content='{"answer": 7}',
    *,
    model="glm-5.3",
    calls=None,
    reasoning_content=None,
    finish="stop",
    usage=None,
):
    message = {"content": content}
    if calls is not None:
        message["tool_calls"] = calls
    if reasoning_content is not None:
        message["reasoning_content"] = reasoning_content
    return httpx.Response(
        200,
        json={
            "model": model,
            "choices": [{"message": message, "finish_reason": finish}],
            "usage": usage
            if usage is not None
            else {
                "prompt_tokens": 2,
                "completion_tokens": 3,
                "total_tokens": 5,
                "opencode": {"billing_source": "go"},
            },
        },
    )


def messages_reply(
    content='{"answer": 7}', *, model="qwen4-max", blocks=None, stop="end_turn", usage=None
):
    return httpx.Response(
        200,
        json={
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": blocks if blocks is not None else [{"type": "text", "text": content}],
            "stop_reason": stop,
            "usage": usage
            if usage is not None
            else {
                "input_tokens": 2,
                "output_tokens": 3,
                "opencode": {"billing_source": "go"},
            },
        },
    )


def truncated_reply(protocol, model="qwen4-max"):
    if protocol == "messages":
        return messages_reply('{"answer":', model=model, stop="max_tokens")
    return chat_reply('{"answer":', model=model, finish="length")


def model_client(handler, config=None, **kwargs):
    return LLMClient(
        config if config is not None else ModelConfig.for_research_tier("reader"),
        transport=httpx.MockTransport(handler),
        api_key=KEY,
        **kwargs,
    )


def tool_registry(executed):
    tools = ToolRegistry()

    def lookup(value):
        executed.append(value)
        return {"value": value}

    tools.register("lookup", TOOL_SCHEMA, lookup, description="Look up a value")
    return tools


def assert_no_fallback(records):
    for record in records:
        assert record["fallback_used"] is False
        assert record["fallback_from"] is None
        assert record["fallback_reason"] is None


@pytest.mark.parametrize("tier,model,protocol,effort,tokens,timeout", TIER_DEFAULTS)
def test_research_tier_defaults(tier, model, protocol, effort, tokens, timeout):
    config = ModelConfig.for_research_tier(tier)
    base = ANTHROPIC_BASE if protocol == "messages" else OPENAI_BASE
    suffix = "/messages" if protocol == "messages" else "/chat/completions"
    assert config.provider == "opencode-go"
    assert config.model == model
    assert config.protocol == config.resolved_protocol == protocol
    assert config.base_url == config.resolved_base_url == base
    assert config.endpoint_url == base + suffix
    assert config.reasoning_effort == effort
    assert config.max_tokens == tokens
    assert config.timeout_seconds == timeout
    assert config.api_key_env == "OPENCODE_GO_API_KEY"
    assert config.thinking is False
    assert config.supports_native_tools is True
    assert config.proxy is None
    assert (
        config.fallback_model,
        config.fallback_reasoning_effort,
        config.fallback_max_tokens,
        config.fallback_timeout_seconds,
    ) == (("glm-5.3-flash", "none", 16384, 150) if tier == "writer" else (None,) * 4)


def test_routing_factories_lookup_and_identity():
    routing = ResearchModelRouting.from_env()
    assert research_model_routing() == routing
    expected = {}
    for tier, model, protocol, effort, tokens, timeout in TIER_DEFAULTS:
        assert routing.for_tier(tier) is getattr(routing, tier)
        expected[tier] = {
            "provider": "opencode-go",
            "model": model,
            "base_url": ANTHROPIC_BASE if protocol == "messages" else OPENAI_BASE,
            "protocol": protocol,
            "reasoning_effort": effort,
            "thinking": False,
            "max_tokens": tokens,
            "timeout_seconds": timeout,
            "fallback_model": "glm-5.3-flash" if tier == "writer" else None,
            "fallback_reasoning_effort": "none" if tier == "writer" else None,
            "fallback_max_tokens": 16384 if tier == "writer" else None,
            "fallback_timeout_seconds": 150 if tier == "writer" else None,
        }
    assert routing.identity() == expected
    identity = routing.identity()
    identity["writer"]["model"] = "changed"
    assert routing.identity() == expected
    with pytest.raises(FrozenInstanceError):
        routing.writer = routing.reader


@pytest.mark.parametrize("entry_point", ["config", "routing"])
@pytest.mark.parametrize("tier", ["", "Writer", "unknown"])
def test_unknown_research_tiers_are_rejected(entry_point, tier):
    factory = (
        ModelConfig.for_research_tier
        if entry_point == "config"
        else research_model_routing().for_tier
    )
    with pytest.raises(ValueError, match="Unknown research tier"):
        factory(tier)


def test_tier_environment_overrides_model_effort_and_legacy_precedence(monkeypatch):
    monkeypatch.setenv("RESEARCH_MODEL", "deepseek-v4-pro")
    legacy = ResearchModelRouting.from_env()
    assert [legacy.for_tier(tier).model for tier in ("fast", "reader", "writer")] == [
        "deepseek-v4-pro"
    ] * 3
    # The OpenCode review tier deliberately keeps its independent default.
    assert legacy.review.model == "glm-5.3-flash"
    overrides = {
        "fast": ("kimi-k3.1-pro", "none"),
        "reader": ("qwen3.8-max", "high"),
        "writer": ("glm-5.3-flash", "max"),
        "review": ("qwen4-max", "low"),
    }
    for tier, (model, effort) in overrides.items():
        monkeypatch.setenv(f"RESEARCH_{tier.upper()}_MODEL", f" {model} ")
        monkeypatch.setenv(f"RESEARCH_{tier.upper()}_REASONING_EFFORT", f" {effort} ")
    routing = research_model_routing()
    for tier, (model, effort) in overrides.items():
        config = routing.for_tier(tier)
        assert config.model == model
        assert config.reasoning_effort == effort
        assert config.resolved_protocol == model_protocol(model)
        assert config.base_url == opencode_go_base_url(model)
    assert routing.writer.fallback_model is None


@pytest.mark.parametrize(
    "raw,tokens,fallback_tokens",
    [
        ("20480", 20480, 20480),
        ("12000", 12000, 16384),
        (" 20480 ", 20480, 20480),
        ("00001", 1, 16384),
    ],
)
def test_writer_max_tokens_environment_override(monkeypatch, raw, tokens, fallback_tokens):
    monkeypatch.setenv("RESEARCH_WRITER_MAX_TOKENS", raw)
    config = ModelConfig.for_research_tier("writer")
    assert config.max_tokens == tokens
    assert config.fallback_max_tokens == fallback_tokens
    assert config.timeout_seconds == 180
    assert config.fallback_timeout_seconds == 150
    assert config.fallback_config().max_tokens == fallback_tokens


@pytest.mark.parametrize(
    "raw", ["", " ", "0", "-100", "abc", "16384.5", "+16384", "1_000", "0x4000", "１６３８４"]
)
def test_invalid_writer_max_tokens_environment_override(monkeypatch, raw):
    monkeypatch.setenv("RESEARCH_WRITER_MAX_TOKENS", raw)
    with pytest.raises(ValueError, match="^Invalid research writer max tokens$"):
        ModelConfig.for_research_tier("writer")


@pytest.mark.parametrize("tier", ["fast", "reader", "review"])
def test_other_tiers_ignore_writer_max_tokens_environment_override(monkeypatch, tier):
    expected = ModelConfig.for_research_tier(tier)
    monkeypatch.setenv("RESEARCH_WRITER_MAX_TOKENS", "invalid")
    assert ModelConfig.for_research_tier(tier) == expected


@pytest.mark.parametrize(
    "override,expected,effort",
    [
        (" deepseek-v4-pro ", "deepseek-v4-pro", "low"),
        ("", None, None),
        ("  ", None, None),
        ("glm-5.3", None, None),
        ("qwen4-max", "qwen4-max", "low"),
        ("glm-5.3-flash", "glm-5.3-flash", "none"),
        ("GLM-5.3-FLASH", "GLM-5.3-FLASH", "none"),
        ("hy4-flash-free", "hy4-flash-free", "none"),
        ("HY4-FLASH-FREE", "HY4-FLASH-FREE", "none"),
    ],
)
def test_writer_fallback_environment_override(monkeypatch, override, expected, effort):
    monkeypatch.setenv("RESEARCH_WRITER_FALLBACK_MODEL", override)
    config = ModelConfig.for_research_tier("writer")
    assert config.fallback_model == expected
    fallback = config.fallback_config()
    if expected is None:
        assert fallback is None
        assert config.fallback_reasoning_effort is None
        assert config.fallback_max_tokens is None
        assert config.fallback_timeout_seconds is None
    else:
        assert fallback.model == expected
        assert config.fallback_reasoning_effort == fallback.reasoning_effort == effort
        assert fallback.resolved_protocol == model_protocol(expected)
        assert fallback.resolved_base_url == opencode_go_base_url(expected)
        assert fallback.max_tokens == 16384
        assert fallback.timeout_seconds == 150
    assert ModelConfig.for_research_tier("reader").fallback_model is None


@pytest.mark.parametrize("override", [False, True])
def test_writer_fallback_config_resolves_protocol_and_cannot_chain(monkeypatch, override):
    if override:
        monkeypatch.setenv("RESEARCH_WRITER_MODEL", "qwen4-max")
        monkeypatch.setenv("RESEARCH_WRITER_FALLBACK_MODEL", "glm-5.3")
    writer = ModelConfig.for_research_tier("writer")
    fallback = writer.fallback_config()
    assert fallback.model == ("glm-5.3" if override else "glm-5.3-flash")
    assert fallback.endpoint_url == OPENAI_BASE + "/chat/completions"
    assert fallback.resolved_protocol == "chat-completions"
    assert fallback.reasoning_effort == ("low" if override else "none")
    assert (fallback.max_tokens, fallback.timeout_seconds) == (16384, 150)
    assert fallback.fallback_config() is None
    assert (
        fallback.fallback_model,
        fallback.fallback_reasoning_effort,
        fallback.fallback_max_tokens,
        fallback.fallback_timeout_seconds,
    ) == (None,) * 4
    assert writer.model == ("qwen4-max" if override else "glm-5.3")
    assert writer.fallback_model == fallback.model
    assert replace(writer, fallback_model=writer.model).fallback_config() is None


@pytest.mark.parametrize("tier", ["fast", "reader", "writer", "review"])
def test_longcat_tiers_keep_backend_defaults_and_accept_overrides(monkeypatch, tier):
    monkeypatch.setenv("RESEARCH_MODEL_BACKEND", "longcat")
    config = research_model_routing().for_tier(tier)
    assert config == ModelConfig.for_report("longcat")
    assert config.resolved_protocol == "chat-completions"
    assert config.endpoint_url == "https://api.longcat.chat/openai/v1/chat/completions"
    assert config.reasoning_effort is None
    assert (config.max_tokens, config.timeout_seconds) == (1536, 60)
    assert config.fallback_model is None
    monkeypatch.setenv("RESEARCH_MODEL", "LongCat-legacy")
    assert ModelConfig.for_research_tier(tier).model == "LongCat-legacy"
    monkeypatch.setenv(f"RESEARCH_{tier.upper()}_MODEL", "LongCat-tier")
    monkeypatch.setenv(f"RESEARCH_{tier.upper()}_REASONING_EFFORT", "high")
    overridden = ModelConfig.for_research_tier(tier)
    assert overridden.model == "LongCat-tier" and overridden.reasoning_effort == "high"
    assert overridden.provider == "longcat"


def test_explicit_backend_wins_over_environment(monkeypatch):
    monkeypatch.setenv("RESEARCH_MODEL_BACKEND", "longcat")
    assert ResearchModelRouting.from_env("opencode-go").writer.provider == "opencode-go"
    monkeypatch.setenv("RESEARCH_MODEL_BACKEND", "opencode-go")
    assert research_model_routing("longcat").writer.provider == "longcat"


@pytest.mark.parametrize("tier", ["fast", "reader", "writer", "review"])
@pytest.mark.parametrize("model", ["", "bad model", "../model", "model?key=x", "x" * 121])
def test_invalid_tier_model_environment_is_rejected(monkeypatch, tier, model):
    monkeypatch.setenv(f"RESEARCH_{tier.upper()}_MODEL", model)
    with pytest.raises(ValueError, match="Invalid research model name"):
        research_model_routing()


@pytest.mark.parametrize("tier", ["fast", "reader", "writer", "review"])
@pytest.mark.parametrize("effort", ["", "LOW", "turbo"])
def test_invalid_tier_effort_environment_is_rejected(monkeypatch, tier, effort):
    monkeypatch.setenv(f"RESEARCH_{tier.upper()}_REASONING_EFFORT", effort)
    with pytest.raises(ValueError, match="Invalid reasoning effort"):
        ResearchModelRouting.from_env()


@pytest.mark.parametrize("model", ["bad model", "../model", "model?key=x", "x" * 121])
def test_invalid_writer_fallback_is_rejected(monkeypatch, model):
    monkeypatch.setenv("RESEARCH_WRITER_FALLBACK_MODEL", model)
    with pytest.raises(ValueError, match="Invalid research model name"):
        ModelConfig.for_research_tier("writer")


@pytest.mark.parametrize("effort", ["none", "low", "medium", "high", "xhigh", "max"])
def test_all_supported_efforts_are_accepted_by_tier_environment(monkeypatch, effort):
    for tier in ("fast", "reader", "writer", "review"):
        monkeypatch.setenv(f"RESEARCH_{tier.upper()}_REASONING_EFFORT", effort)
    routing = research_model_routing()
    assert all(
        routing.for_tier(tier).reasoning_effort == effort
        for tier in ("fast", "reader", "writer", "review")
    )


@pytest.mark.parametrize("field", ["reasoning_effort", "fallback_reasoning_effort"])
@pytest.mark.parametrize("effort", ["", "LOW", "turbo", True])
def test_model_and_role_configs_reject_invalid_efforts(field, effort):
    with pytest.raises(ValueError, match="Invalid reasoning effort"):
        replace(ModelConfig.for_research_tier("reader"), **{field: effort})
    with pytest.raises(ValueError, match="Invalid role sampling parameters"):
        RoleConfig(**{field: effort})


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"max_tokens": 0}, "token limit"),
        ({"max_tokens": True}, "token limit"),
        ({"timeout_seconds": 0}, "timeout"),
        ({"timeout_seconds": float("nan")}, "timeout"),
        ({"timeout_seconds": float("inf")}, "timeout"),
        ({"fallback_model": "bad model"}, "model name"),
    ],
)
def test_with_model_validates_explicit_limits_and_fallback(overrides, match):
    config = ModelConfig.for_research_tier("reader")
    with pytest.raises(ValueError, match=match):
        config.with_model("glm-5.3", **overrides)


def test_protocol_override_and_trailing_slash_resolve_to_exact_endpoint():
    config = ModelConfig(
        base_url=OPENAI_BASE + "/", model="glm-5.3", provider="opencode-go", protocol="messages"
    )
    assert config.endpoint_url == ANTHROPIC_BASE + "/messages"
    chat = replace(config, base_url=ANTHROPIC_BASE + "/", protocol="chat-completions")
    assert chat.endpoint_url == OPENAI_BASE + "/chat/completions"
    with pytest.raises(ValueError, match="Invalid model protocol"):
        replace(config, protocol="responses")


def test_legacy_research_report_and_review_entry_points_remain_independent(monkeypatch):
    monkeypatch.setenv("RESEARCH_WRITER_MAX_TOKENS", "invalid")
    report = ModelConfig.for_report("opencode-go")
    assert ModelConfig.for_research() == report
    assert OPENCODE_GO_MODEL == report.model == "glm-5.3-flash"
    assert ModelConfig.for_research("opencode-go") == report
    assert report.base_url == OPENAI_BASE
    assert report.resolved_protocol == "chat-completions"
    assert report.reasoning_effort is None
    assert (report.max_tokens, report.timeout_seconds) == (1536, 60)
    assert report.fallback_model is None
    assert research_review_model(report) == "glm-5.3-flash"
    assert research_review_model(ModelConfig.for_report("longcat")) == "LongCat-2.5"
    monkeypatch.setenv("RESEARCH_FAST_MODEL", "kimi-k3.1-pro")
    monkeypatch.setenv("RESEARCH_WRITER_MODEL", "qwen4-max")
    monkeypatch.setenv("RESEARCH_MODEL", " glm-5.3 ")
    assert ModelConfig.for_research().model == "glm-5.3"
    assert ModelConfig.for_report("opencode-go") == report
    monkeypatch.setenv("RESEARCH_REVIEW_MODEL", " qwen3.8-max ")
    assert research_review_model(report) == "qwen3.8-max"
    monkeypatch.setenv("RESEARCH_REVIEW_MODEL", "bad model")
    with pytest.raises(ValueError, match="Invalid research review model name"):
        research_review_model(report)


@pytest.mark.parametrize("model", ANTHROPIC_MODELS + ["glm-5.3", "kimi-k3.1-pro", "custom/model"])
def test_protocol_inference_is_provider_specific(model):
    protocol = "messages" if model in ANTHROPIC_MODELS else "chat-completions"
    base = ANTHROPIC_BASE if protocol == "messages" else OPENAI_BASE
    assert model_protocol(model) == protocol
    assert opencode_go_base_url(model) == base
    assert model_protocol(model, "longcat") == "chat-completions"


@pytest.mark.parametrize("custom_endpoint", [False, True])
def test_with_model_copies_options_and_updates_protocol_without_mutating_original(custom_endpoint):
    original = ModelConfig.for_research_tier("reader")
    if custom_endpoint:
        original = replace(original, base_url="https://proxy.example.invalid/v1/")
    switched = original.with_model("qwen4-max", max_tokens=2000, timeout_seconds=12)
    assert switched.model == "qwen4-max"
    assert switched.resolved_protocol == "messages"
    assert switched.endpoint_url == (
        "https://proxy.example.invalid/v1/messages"
        if custom_endpoint
        else ANTHROPIC_BASE + "/messages"
    )
    assert switched.reasoning_effort == "low"
    assert (switched.max_tokens, switched.timeout_seconds) == (2000, 12)
    assert switched.with_model("glm-5.3", reasoning_effort=None).reasoning_effort is None
    assert original.model == "glm-5.3" and original.max_tokens == 6144
    assert original.resolved_protocol == "chat-completions"


@pytest.mark.parametrize(
    "model,effort,expected",
    [
        ("glm-5.3-flash", "none", None),
        ("glm-5.3", "low", "low"),
        ("glm-5.3", "medium", "high"),
        ("glm-5.3", "xhigh", "max"),
    ],
)
def test_glm_payload_adapts_disabled_thinking_and_effort(model, effort, expected):
    config = ModelConfig.for_report("opencode-go").with_model(model, reasoning_effort=effort)

    def handler(request):
        payload = json.loads(request.content)
        assert str(request.url) == OPENAI_BASE + "/chat/completions"
        assert payload["temperature"] == 0.7 and payload["top_p"] == 0.8
        if expected is None:
            assert payload["thinking"] == {"type": "disabled"}
            assert "reasoning_effort" not in payload
        else:
            assert payload["reasoning_effort"] == expected
            assert "thinking" not in payload
        assert "chat_template_kwargs" not in payload
        return chat_reply(model=model)

    with model_client(handler, config) as client:
        response = client.complete("research", MESSAGES, Budget("glm"))
        assert response.model == model and response.protocol == "chat-completions"
        assert_no_fallback(client.trace.records)


@pytest.mark.parametrize("tier,role,tokens", [("fast", "search", 3072), ("review", "review", 4096)])
def test_default_flash_tiers_disable_thinking(tier, role, tokens):
    config = ModelConfig.for_research_tier(tier)

    def handler(request):
        payload = json.loads(request.content)
        assert str(request.url) == OPENAI_BASE + "/chat/completions"
        assert payload["model"] == "glm-5.3-flash"
        assert payload["max_tokens"] == tokens
        assert payload["thinking"] == {"type": "disabled"}
        assert "reasoning_effort" not in payload
        return chat_reply(model="glm-5.3-flash")

    with model_client(handler, config) as client:
        response = client.complete(role, MESSAGES, Budget(tier))
        assert response.model == "glm-5.3-flash"
        assert_no_fallback(client.trace.records)


@pytest.mark.parametrize("failure", ["timeout", "http_503", "output_truncated"])
@pytest.mark.parametrize("native_tools", [False, True])
def test_default_writer_falls_back_to_flash_without_thinking(failure, native_tools):
    requests = []
    config = ModelConfig.for_research_tier("writer")
    tools = tool_registry([]).definitions() if native_tools else None

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert str(request.url) == OPENAI_BASE + "/chat/completions"
        assert request.headers["Authorization"] == "Bearer " + KEY
        assert "x-api-key" not in request.headers
        assert payload["max_tokens"] == 16384
        assert payload["messages"] == MESSAGES
        if native_tools:
            assert payload["tools"] == tools and payload["tool_choice"] == "auto"
        if len(requests) == 1:
            assert payload["model"] == "glm-5.3"
            assert payload["reasoning_effort"] == "low"
            assert "thinking" not in payload
            assert request.extensions["timeout"]["read"] == 180
            if failure == "timeout":
                raise httpx.ReadTimeout("offline writer timeout", request=request)
            if failure == "output_truncated":
                return truncated_reply("chat-completions", model="glm-5.3")
            return httpx.Response(503)
        assert len(requests) == 2
        assert payload["model"] == "glm-5.3-flash"
        assert payload["thinking"] == {"type": "disabled"}
        assert "reasoning_effort" not in payload
        assert request.extensions["timeout"]["read"] == 150
        return chat_reply(model="glm-5.3-flash")

    with model_client(handler, config) as client:
        budget = Budget("plan-a-fallback", max_tokens=100000, max_seconds=300, clock=lambda: 0)
        response = client.complete("research", MESSAGES, budget, tools=tools)
        assert response.model == "glm-5.3-flash" and response.protocol == "chat-completions"
        assert response.fallback_used is True
        assert response.fallback_from == "glm-5.3" and response.fallback_reason == failure
        primary, fallback = client.trace.records
        assert primary["model"] == "glm-5.3"
        assert_no_fallback([primary])
        assert fallback["model"] == "glm-5.3-flash"
        assert fallback["fallback_used"] is True and fallback["fallback_from"] == "glm-5.3"
        assert fallback["fallback_reason"] == failure
        assert client.config is config
    assert len(requests) == 2


def test_writer_flash_model_override_disables_self_fallback(monkeypatch):
    monkeypatch.setenv("RESEARCH_WRITER_MODEL", "glm-5.3-flash")
    config = ModelConfig.for_research_tier("writer")
    assert config.model == "glm-5.3-flash"
    assert (
        config.fallback_model,
        config.fallback_reasoning_effort,
        config.fallback_max_tokens,
        config.fallback_timeout_seconds,
    ) == (None,) * 4
    assert config.fallback_config() is None


@pytest.mark.parametrize(
    "effort,expected",
    [
        (None, "low"),
        ("none", "low"),
        ("low", "low"),
        ("medium", "high"),
        ("high", "high"),
        ("xhigh", "max"),
        ("max", "max"),
    ],
)
@pytest.mark.parametrize("native_tool", [False, True])
def test_kimi_sampling_effort_and_reasoning_content_round_trip(effort, expected, native_tool):
    config = ModelConfig.for_report("opencode-go").with_model(
        "kimi-k3.1-pro", reasoning_effort=effort
    )
    tools = tool_registry([]).definitions() if native_tool else None
    calls = (
        [
            {
                "id": "kimi-call",
                "type": "function",
                "function": {"name": "lookup", "arguments": '{"value": 7}'},
            }
        ]
        if native_tool
        else None
    )
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert "temperature" not in payload and "top_p" not in payload
        assert payload["reasoning_effort"] == expected
        assert payload["reasoning_effort"] in {"low", "high", "max"}
        if len(requests) == 2:
            assert payload["messages"][1]["reasoning_content"] == "Keep this provider reasoning."
            return chat_reply(model=config.model)
        return chat_reply(
            model=config.model,
            calls=calls,
            finish="tool_calls" if native_tool else "stop",
            reasoning_content="Keep this provider reasoning.",
        )

    with model_client(handler, config) as client:
        response = client.complete("research", MESSAGES, Budget("kimi"), tools=tools)
        assert response.message["reasoning_content"] == "Keep this provider reasoning."
        client.complete("research", MESSAGES + [response.message], Budget("kimi-next"), tools=tools)
        assert "Keep this provider reasoning." not in client.trace.to_jsonl()
    assert len(requests) == 2


@pytest.mark.parametrize("model", ["deepseek-v4.1-flash", "deepseek-v4-pro"])
@pytest.mark.parametrize("effort", [None, "none", "low", "medium", "high", "xhigh", "max"])
def test_deepseek_reasoning_effort_is_preserved(model, effort):
    config = ModelConfig.for_report("opencode-go").with_model(model, reasoning_effort=effort)

    def handler(request):
        payload = json.loads(request.content)
        assert payload["reasoning_effort"] == (effort or "none")
        assert payload["temperature"] == 0 and payload["top_p"] == 0.8
        assert "thinking" not in payload
        return chat_reply(model=model)

    with model_client(handler, config) as client:
        client.complete("review", MESSAGES, Budget("deepseek"))


@pytest.mark.parametrize("model", ANTHROPIC_MODELS)
def test_anthropic_endpoint_authentication_system_extraction_and_turn_merging(model):
    config = ModelConfig.for_report("opencode-go").with_model(model, reasoning_effort="none")
    messages = [
        {"role": "system", "content": "First system instruction."},
        {"role": "user", "content": "First question."},
        {"role": "system", "content": "Second system instruction."},
        {"role": "user", "content": [{"type": "text", "text": "More evidence."}]},
        {"role": "assistant", "content": "First answer."},
        {"role": "assistant", "content": "More answer."},
        {"role": "user", "content": "Return JSON."},
    ]
    original = deepcopy(messages)
    sessions = []

    def handler(request):
        assert str(request.url) == "https://opencode.ai/inference/go/anthropic/v1/messages"
        assert request.headers["x-api-key"] == KEY
        assert request.headers["anthropic-version"] == "2023-06-01"
        assert "Authorization" not in request.headers
        assert request.headers["User-Agent"].startswith("sage-vllm-daily/")
        sessions.append(request.headers["x-opencode-session"])
        assert KEY.encode() not in request.content
        payload = json.loads(request.content)
        assert payload["model"] == model
        assert payload["system"] == "First system instruction.\n\nSecond system instruction."
        assert payload["messages"] == [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "First question."},
                    {"type": "text", "text": "More evidence."},
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "First answer."},
                    {"type": "text", "text": "More answer."},
                ],
            },
            {"role": "user", "content": [{"type": "text", "text": "Return JSON."}]},
        ]
        assert payload["thinking"] == {"type": "disabled"}
        assert payload["temperature"] == 0
        assert payload["stream"] is False
        assert "top_p" not in payload and "output_config" not in payload
        assert "reasoning_effort" not in payload and "response_format" not in payload
        return messages_reply(model=model)

    with model_client(
        handler, config, roles={"review": RoleConfig(temperature=0, json_object=True)}
    ) as client:
        for index in range(2):
            response = client.complete("review", messages, Budget(f"messages-{index}"))
            assert response.protocol == "messages" and response.model == model
        assert_no_fallback(client.trace.records)
    assert messages == original
    assert len(sessions) == 2 and sessions[0] == sessions[1] and len(sessions[0]) == 32


@pytest.mark.parametrize(
    "model,effort,wire_effort",
    [
        (model, effort, wire_effort)
        for model, mapping in {
            "qwen4-max": {"low": "low", "medium": "high", "high": "high", "max": "xhigh"},
            "qwen3.8-max": {"low": "low", "medium": "medium", "high": "xhigh", "max": "xhigh"},
            "qwen3.8-flash": {"low": "low", "medium": "medium", "high": "xhigh", "max": "xhigh"},
            "claude-haiku-5-5": {"low": "low", "medium": "medium", "high": "high", "max": "xhigh"},
        }.items()
        for effort, wire_effort in mapping.items()
    ],
)
def test_adaptive_anthropic_effort_mapping_omits_sampling(model, effort, wire_effort):
    config = ModelConfig.for_report("opencode-go").with_model(model, reasoning_effort=effort)

    def handler(request):
        payload = json.loads(request.content)
        assert payload["thinking"] == {"type": "adaptive"}
        assert payload["output_config"] == {"effort": wire_effort}
        assert "temperature" not in payload and "top_p" not in payload
        assert "reasoning_effort" not in payload
        assert "system" not in payload
        return messages_reply(model=model)

    with model_client(handler, config) as client:
        client.complete("research", MESSAGES, Budget("adaptive"))


@pytest.mark.parametrize("model", ["qwen3.7-plus", "minimax-m3"])
@pytest.mark.parametrize("effort", ["low", "high", "max"])
@pytest.mark.parametrize(
    "max_tokens,thinking", [(1024, None), (4096, {"type": "enabled", "budget_tokens": 2048})]
)
def test_budget_only_anthropic_models_do_not_send_adaptive_effort(
    model, effort, max_tokens, thinking
):
    config = ModelConfig.for_report("opencode-go").with_model(
        model, reasoning_effort=effort, max_tokens=max_tokens
    )

    def handler(request):
        payload = json.loads(request.content)
        assert payload.get("thinking") == thinking
        assert "output_config" not in payload
        assert "temperature" not in payload and "top_p" not in payload
        assert payload["max_tokens"] == max_tokens
        return messages_reply(model=model)

    with model_client(handler, config) as client:
        client.complete("research", MESSAGES, Budget("budget-thinking"))


@pytest.mark.parametrize("stop", ["end_turn", "stop_sequence"])
@pytest.mark.parametrize("text", ['{"answer": 7}', '```json\n{"answer": 7}\n```'])
def test_anthropic_text_json_thinking_and_cached_usage_parsing(anthropic_writer, stop, text):
    usage = {
        "input_tokens": 11,
        "cache_creation_input_tokens": 13,
        "cache_read_input_tokens": 17,
        "output_tokens": 19,
        "opencode": {"billing_source": "go", "allowance": 0.025, "tokens": {"reasoning": 7}},
    }
    blocks = [
        {"type": "thinking", "thinking": "Private provider analysis."},
        {"type": "text", "text": text[:8]},
        {"type": "text", "text": text[8:]},
    ]
    budget = Budget("usage", round=2)
    with model_client(
        lambda _: messages_reply(blocks=blocks, stop=stop, usage=usage),
        anthropic_writer,
    ) as client:
        response = client.complete("research", MESSAGES, budget)
        assert isinstance(response, LLMResponse)
        assert response.message == {"role": "assistant", "content": '{"answer": 7}'}
        assert response.trace_index == 0
        assert response.model == "qwen4-max" and response.protocol == "messages"
        assert budget.tokens == 60
        record = client.trace.records[response.trace_index]
        assert record["prompt_tokens"] == 41
        assert record["completion_tokens"] == 19
        assert record["tokens"] == 60 and record["usage_estimated"] is False
        assert record["billing_source"] == "go"
        assert record["go_allowance_usd"] == 0.025 and record["reasoning_tokens"] == 7
        assert record["round"] == 2 and record["card_id"] == "usage"
        assert "Private provider analysis." not in client.trace.to_jsonl()


@pytest.mark.parametrize("billing_source", ["go", "go-plus", "go-teams", "free", "balance", "byok"])
def test_anthropic_go_billing_guard_never_falls_back(anthropic_writer, billing_source):
    requests = []

    def handler(request):
        requests.append(request)
        return messages_reply(
            usage={
                "input_tokens": 2,
                "output_tokens": 3,
                "opencode": {"billing_source": billing_source},
            }
        )

    with model_client(handler, anthropic_writer) as client:
        if billing_source.startswith("go"):
            client.complete("research", MESSAGES, Budget("billing"))
        else:
            with pytest.raises(HarnessError, match="not billed to a Go plan"):
                client.complete("research", MESSAGES, Budget("billing"))
        assert len(requests) == 1
        assert client.trace.records[0]["billing_source"] == billing_source
        assert_no_fallback(client.trace.records)


@pytest.mark.parametrize("tool_loop", [False, True])
@pytest.mark.parametrize(
    "outputs,statuses",
    [
        (["not JSON", '{"answer": 7}'], ["invalid_json_retry", "validated"]),
        (['{"answer": "wrong"}', '{"answer": 7}'], ["validation_error", "validated"]),
        (
            ["not JSON", '{"answer": "wrong"}', '{"answer": 7}'],
            ["invalid_json_retry", "validation_error", "validated"],
        ),
    ],
)
def test_anthropic_harness_retry_merges_user_turns_without_echoing_bad_output(
    anthropic_writer, tool_loop, outputs, statuses
):
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert payload["system"].startswith("Extract the answer.")
        assert "Final JSON schema:" in payload["system"]
        # Retries append user corrections, which Messages must merge into one turn.
        assert len(payload["messages"]) == 1
        turn = payload["messages"][0]
        assert turn["role"] == "user" and len(turn["content"]) == len(requests)
        assert "original-evidence" in turn["content"][0]["text"]
        if len(requests) > 1:
            assert "not JSON" not in json.dumps(payload)
            assert "wrong" not in json.dumps(payload)
        return messages_reply(outputs[len(requests) - 1])

    budget = Budget("retry")
    with model_client(handler, anthropic_writer) as client:
        agent = AgentHarness(client, max_retries=2)
        if tool_loop:
            result = agent.run_tool_loop(
                "research",
                "Extract the answer.",
                "original-evidence",
                ToolRegistry(),
                Answer,
                budget,
                max_steps=3,
            )
        else:
            result = agent.run_structured(
                "research", "Extract the answer.", "original-evidence", Answer, budget
            )
        assert result.answer == 7
        assert [record["status"] for record in client.trace.records] == statuses
        assert_no_fallback(client.trace.records)
    assert len(requests) == len(outputs) and budget.tokens == 5 * len(outputs)


@pytest.mark.parametrize("retry_kind", [None, "invalid_json", "schema"])
def test_anthropic_tools_round_trip_through_agent_harness(anthropic_writer, retry_kind):
    executed, requests = [], []
    tools = tool_registry(executed)
    tool_blocks = [
        {"type": "thinking", "thinking": "Planning two lookups."},
        {"type": "text", "text": "Looking up evidence."},
        {"type": "tool_use", "id": "call-1", "name": "lookup", "input": {"value": 3}},
        {"type": "tool_use", "id": "call-2", "name": "lookup", "input": {"value": 7}},
    ]

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if retry_kind == "invalid_json" and len(requests) == 3:
            assert "tools" not in payload and "tool_choice" not in payload
        else:
            assert payload["tools"] == [
                {
                    "name": "lookup",
                    "description": "Look up a value",
                    "input_schema": TOOL_SCHEMA,
                }
            ]
            assert payload["tool_choice"] == {"type": "auto"}
        if len(requests) == 1:
            return messages_reply(blocks=tool_blocks, stop="tool_use")
        turns = payload["messages"]
        assert [turn["role"] for turn in turns] == ["user", "assistant", "user"]
        assert turns[1]["content"] == tool_blocks[1:]
        results = turns[2]["content"][:2]
        assert [block["type"] for block in results] == ["tool_result", "tool_result"]
        assert [block["tool_use_id"] for block in results] == ["call-1", "call-2"]
        assert all('<untrusted_source id="tool:lookup">' in block["content"] for block in results)
        assert '"value": 3' in results[0]["content"] and '"value": 7' in results[1]["content"]
        if len(requests) == 2 and retry_kind:
            return messages_reply(
                "not JSON" if retry_kind == "invalid_json" else '{"answer": "wrong"}'
            )
        assert len(turns[2]["content"]) == (3 if retry_kind else 2)
        return messages_reply()

    budget = Budget("tool-round-trip")
    with model_client(handler, anthropic_writer) as client:
        result = AgentHarness(client).run_tool_loop(
            "research", "Use evidence.", "Find the answer.", tools, Answer, budget, max_steps=3
        )
        assert result.answer == 7
        records = client.trace.records
        assert [record["kind"] for record in records[:3]] == ["llm", "tool", "tool"]
        assert records[-1]["status"] == "validated"
        assert all(
            record["protocol"] == "messages" for record in records if record["kind"] == "llm"
        )
    assert executed == [3, 7] and budget.tool_calls == 2
    assert len(requests) == (3 if retry_kind else 2)


def test_anthropic_tool_use_is_exposed_in_openai_message_schema(anthropic_writer):
    blocks = [{"type": "tool_use", "id": "call-1", "name": "lookup", "input": {"value": 7}}]
    with model_client(
        lambda _: messages_reply(blocks=blocks, stop="tool_use"),
        anthropic_writer,
    ) as client:
        response = client.complete(
            "search", MESSAGES, Budget("tool-schema"), tools=tool_registry([]).definitions()
        )
        assert response.message == {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": '{"value": 7}'},
                }
            ],
        }


def test_trace_redacts_x_api_key_in_nested_metadata_and_jsonl():
    trace = Trace(secrets=(KEY,))
    trace.record(
        kind="test",
        args={"x-api-key": "another-secret", "nested": [{"message": f"x-api-key: {KEY}"}]},
        note=f"do not retain {KEY}",
    )
    record = trace.records[0]
    assert record["args"]["x-api-key"] == "[redacted]"
    assert record["args"]["nested"][0]["message"] == "[redacted]"
    assert KEY not in trace.to_jsonl() and "another-secret" not in trace.to_jsonl()
    assert record["note"] == "do not retain [redacted]"


@pytest.mark.parametrize(
    "malformation", ["unknown_stop", "invalid_usage", "non_object_tool_input", "missing_content"]
)
def test_malformed_anthropic_responses_raise_protocol_errors_without_configured_fallback(
    anthropic_writer, malformation
):
    data = messages_reply().json()
    if malformation == "unknown_stop":
        data["stop_reason"] = "refusal"
    elif malformation == "invalid_usage":
        data["usage"]["cache_read_input_tokens"] = True
    elif malformation == "non_object_tool_input":
        data["content"] = [{"type": "tool_use", "id": "call-1", "name": "lookup", "input": []}]
        data["stop_reason"] = "tool_use"
    else:
        del data["content"]
    config = replace(anthropic_writer, fallback_model=None)
    with model_client(lambda _: httpx.Response(200, json=data), config) as client:
        with pytest.raises(_ProtocolError):
            client.complete(
                "research", MESSAGES, Budget("malformed"), tools=tool_registry([]).definitions()
            )
        assert len(client.trace.records) == 1
        assert_no_fallback(client.trace.records)


@pytest.mark.parametrize("location", ["request", "text", "thinking", "escaped_json", "http_error"])
def test_anthropic_credential_leaks_are_rejected_without_fallback(anthropic_writer, location):
    requests = []

    def handler(request):
        requests.append(request)
        if location == "http_error":
            return httpx.Response(503, text=f"x-api-key: {KEY}")
        if location == "thinking":
            return messages_reply(
                blocks=[
                    {"type": "thinking", "thinking": KEY},
                    {"type": "text", "text": '{"answer": 7}'},
                ]
            )
        if location == "escaped_json":
            # The secret only appears after decoding the JSON string returned as final text.
            escaped = "".join(f"\\u{ord(char):04x}" for char in KEY)
            return messages_reply('{"answer": "' + escaped + '"}')
        return messages_reply(KEY)

    messages = [{"role": "user", "content": KEY}] if location == "request" else MESSAGES
    with model_client(handler, anthropic_writer) as client:
        with pytest.raises(HarnessError, match="credential") as error:
            client.complete("research", messages, Budget("leak"))
        assert len(requests) == (0 if location == "request" else 1)
        assert KEY not in str(error.value) and KEY not in client.trace.to_jsonl()
        assert_no_fallback(client.trace.records)


@pytest.mark.parametrize(
    "failure,reason",
    [
        ("429", "http_429"),
        ("402", "quota_exhausted"),
        ("quota", "quota_exhausted"),
        ("500", "http_500"),
        ("503", "http_503"),
        ("400", "protocol_error"),
        ("404", "protocol_error"),
        ("422", "protocol_error"),
        ("malformed_json", "protocol_error"),
        ("missing_content", "protocol_error"),
        ("invalid_block", "protocol_error"),
        ("invalid_usage", "protocol_error"),
        ("connect_error", "transport_error"),
        ("read_timeout", "timeout"),
        ("remote_protocol_error", "transport_error"),
    ],
)
@pytest.mark.parametrize("native_tools", [False, True])
def test_writer_safely_falls_back_across_protocols_with_response_and_trace_metadata(
    monkeypatch, anthropic_writer, failure, reason, native_tools
):
    requests = []
    tools = tool_registry([]).definitions() if native_tools else None
    monkeypatch.setattr(
        harness.time, "sleep", lambda _: pytest.fail("Fallback must not wait for 429 retry")
    )

    def handler(request):
        payload = json.loads(request.content)
        requests.append((request, payload))
        if len(requests) == 1:
            assert payload["model"] == "qwen4-max"
            assert str(request.url) == ANTHROPIC_BASE + "/messages"
            assert request.headers["x-api-key"] == KEY
            assert "Authorization" not in request.headers
            if failure in {"connect_error", "read_timeout", "remote_protocol_error"}:
                error = {
                    "connect_error": httpx.ConnectError,
                    "read_timeout": httpx.ReadTimeout,
                    "remote_protocol_error": httpx.RemoteProtocolError,
                }[failure]
                raise error("offline transport failure", request=request)
            if failure == "quota":
                return httpx.Response(403, json={"error": "quota exhausted"})
            if failure == "malformed_json":
                return httpx.Response(200, text="{broken response")
            if failure == "missing_content":
                return httpx.Response(200, json={"stop_reason": "end_turn"})
            if failure == "invalid_block":
                return messages_reply(blocks=[{"type": "unsupported_block"}])
            if failure == "invalid_usage":
                return messages_reply(usage={"input_tokens": -1, "output_tokens": 3})
            return httpx.Response(
                int(failure), headers={"Retry-After": "20"}, text="service failure"
            )
        assert len(requests) == 2, "A fallback must make at most one additional attempt"
        assert str(request.url) == OPENAI_BASE + "/chat/completions"
        assert request.headers["Authorization"] == "Bearer " + KEY
        assert "x-api-key" not in request.headers and "anthropic-version" not in request.headers
        assert request.headers["x-opencode-session"] == requests[0][0].headers["x-opencode-session"]
        assert payload["model"] == "glm-5.3" and payload["reasoning_effort"] == "low"
        assert payload["max_tokens"] == 16384
        assert request.extensions["timeout"]["read"] == 150
        assert payload["messages"] == MESSAGES
        if native_tools:
            assert payload["tools"] == tools and payload["tool_choice"] == "auto"
            assert requests[0][1]["tools"][0]["input_schema"] == TOOL_SCHEMA
        return chat_reply()

    config = anthropic_writer
    with model_client(handler, config) as client:
        response = client.complete(
            "research",
            MESSAGES,
            Budget("fallback", max_tokens=100000, max_seconds=300, clock=lambda: 0),
            tools=tools,
        )
        assert response.message == {"role": "assistant", "content": '{"answer": 7}'}
        assert response.model == "glm-5.3" and response.protocol == "chat-completions"
        assert response.trace_index == 1
        assert response.fallback_used is True
        assert response.fallback_from == "qwen4-max" and response.fallback_reason == reason
        first, second = client.trace.records
        assert_no_fallback([first])
        assert first["model"] == "qwen4-max" and first["protocol"] == "messages"
        assert second["fallback_used"] is True
        assert second["fallback_from"] == response.fallback_from
        assert second["fallback_reason"] == response.fallback_reason
        assert second["model"] == response.model and second["protocol"] == response.protocol
        assert second["status"] == "ok"
        assert first["request_hash"] != second["request_hash"]
        assert client.config is config and client.config.model == "qwen4-max"
    assert len(requests) == 2


@pytest.mark.parametrize("protocol", ["messages", "chat-completions"])
@pytest.mark.parametrize("fallback_tokens", [8192, 20480])
@pytest.mark.parametrize("global_deadline", [None, 300])
def test_writer_output_truncation_uses_safe_fallback_with_token_floor(
    anthropic_writer, protocol, fallback_tokens, global_deadline
):
    requests = []
    config = replace(
        anthropic_writer,
        protocol=protocol,
        fallback_max_tokens=fallback_tokens,
    )
    budget = Budget(
        "truncated",
        max_tokens=100000,
        max_seconds=300,
        global_deadline=global_deadline,
        clock=lambda: 0,
    )

    def handler(request):
        payload = json.loads(request.content)
        requests.append((request, payload))
        if len(requests) == 1:
            assert payload["model"] == "qwen4-max"
            assert str(request.url) == config.endpoint_url
            return truncated_reply(protocol)
        assert len(requests) == 2
        assert str(request.url) == OPENAI_BASE + "/chat/completions"
        assert request.headers["Authorization"] == "Bearer " + KEY
        assert "x-api-key" not in request.headers and "anthropic-version" not in request.headers
        assert payload["model"] == "glm-5.3"
        assert payload["max_tokens"] == max(16384, fallback_tokens)
        assert payload["reasoning_effort"] == "low"
        assert payload["messages"] == MESSAGES
        assert request.extensions["timeout"]["read"] == 150
        return chat_reply()

    with model_client(handler, config) as client:
        response = client.complete("research", MESSAGES, budget)
        assert response.message == {"role": "assistant", "content": '{"answer": 7}'}
        assert response.model == "glm-5.3" and response.protocol == "chat-completions"
        assert response.trace_index == 1
        assert response.fallback_used is True
        assert response.fallback_from == "qwen4-max"
        assert response.fallback_reason == "output_truncated"
        primary, fallback = client.trace.records
        assert primary["status"] == "output_truncated"
        assert primary["model"] == "qwen4-max" and primary["protocol"] == protocol
        assert_no_fallback([primary])
        assert fallback["status"] == "ok"
        assert fallback["model"] == "glm-5.3" and fallback["protocol"] == "chat-completions"
        assert fallback["fallback_used"] is True
        assert fallback["fallback_from"] == "qwen4-max"
        assert fallback["fallback_reason"] == "output_truncated"
        assert config.fallback_max_tokens == fallback_tokens
        assert budget.tokens == 10
        budget.check()
    assert len(requests) == 2


@pytest.mark.parametrize("protocol", ["messages", "chat-completions"])
@pytest.mark.parametrize("timing", ["wall", "active"])
@pytest.mark.parametrize("remaining", [25, 104.5, 300])
def test_truncated_primary_after_stage_deadline_runs_structured_fallback(
    anthropic_writer, protocol, timing, remaining
):
    now, requests = [0.0], []
    budget = Budget(
        "draft_research",
        max_seconds=85,
        max_tokens=100000,
        max_tool_calls=3,
        round=2,
        clock=lambda: now[0],
        global_deadline=85.5 + remaining,
        timing=timing,
    )
    budget.tokens, budget.tool_calls = 7, 1
    config = replace(anthropic_writer, protocol=protocol, fallback_max_tokens=8192)

    def handler(request):
        requests.append(request)
        payload = json.loads(request.content)
        if len(requests) == 1:
            assert payload["model"] == "qwen4-max"
            assert request.extensions["timeout"]["read"] == 85
            now[0] = 85.5
            return truncated_reply(protocol)
        assert len(requests) == 2
        assert str(request.url) == OPENAI_BASE + "/chat/completions"
        assert payload["model"] == "glm-5.3" and payload["max_tokens"] == 16384
        assert request.extensions["timeout"]["read"] == pytest.approx(min(150, remaining))
        now[0] += 10
        return chat_reply()

    with model_client(handler, config) as client, budget.processing():
        result = AgentHarness(client, retry_truncated=True).run_structured(
            "research", "Task", "data", Answer, budget
        )
        assert result.answer == 7
        primary, fallback = client.trace.records
        assert primary["status"] == "output_truncated"
        assert primary["tokens"] == 5
        assert_no_fallback([primary])
        assert fallback["status"] == "validated"
        assert fallback["model"] == "glm-5.3" and fallback["protocol"] == "chat-completions"
        assert fallback["fallback_used"] is True
        assert fallback["fallback_from"] == "qwen4-max"
        assert fallback["fallback_reason"] == "output_truncated"
        assert fallback["card_id"] == budget.card_id and fallback["round"] == 2
        assert budget.tokens == 17 and budget.tool_calls == 1
        assert budget.max_seconds == 85
        assert budget.effective_max_seconds > 85.5
        budget.check()
    assert len(requests) == 2


@pytest.mark.parametrize("protocol", ["messages", "chat-completions"])
@pytest.mark.parametrize(
    "global_remaining,local_remaining",
    [(None, 1), (None, 0), (0, 100), (10, 100), (24.9, 100), (24.9, -0.5)],
)
def test_output_truncation_without_time_headroom_never_falls_back(
    anthropic_writer, protocol, global_remaining, local_remaining
):
    now, requests = [0.0], []
    budget = Budget(
        "truncated-deadline",
        max_seconds=85.5 + local_remaining,
        clock=lambda: now[0],
        global_deadline=None if global_remaining is None else 85.5 + global_remaining,
    )

    def handler(request):
        requests.append(request)
        now[0] = 85.5
        return truncated_reply(protocol)

    config = replace(anthropic_writer, protocol=protocol)
    with model_client(handler, config) as client:
        expected = BudgetExceeded if global_remaining == 0 else _OutputTruncated
        with pytest.raises(expected) as error:
            client.complete("research", MESSAGES, budget)
        assert type(error.value) is expected
        assert budget.tokens == 5
        assert client.trace.records[0]["status"] == (
            "budget_exceeded" if global_remaining == 0 else "output_truncated"
        )
        assert_no_fallback(client.trace.records)
    assert len(requests) == 1


@pytest.mark.parametrize("remaining", [0, 10, 24.9])
def test_output_truncation_exception_is_preserved_without_global_headroom(monkeypatch, remaining):
    error = _OutputTruncated("generation limit reached")
    attempts = []

    def truncated(*args, **kwargs):
        attempts.append(kwargs)
        raise error

    with model_client(
        lambda _: pytest.fail("No HTTP request expected"), ModelConfig.for_research_tier("writer")
    ) as client:
        monkeypatch.setattr(client, "_complete", truncated)
        with pytest.raises(_OutputTruncated) as raised:
            client.complete(
                "research",
                MESSAGES,
                Budget("truncated", global_deadline=remaining, clock=lambda: 0),
            )
        assert raised.value is error
        assert len(attempts) == 1


@pytest.mark.parametrize("protocol", ["messages", "chat-completions"])
@pytest.mark.parametrize("retry_truncated", [False, True])
def test_writer_without_fallback_preserves_truncation_and_harness_retry(
    anthropic_writer, protocol, retry_truncated
):
    requests = []
    config = replace(anthropic_writer, protocol=protocol, fallback_model=None)

    def handler(request):
        requests.append(json.loads(request.content))
        assert requests[-1]["model"] == "qwen4-max"
        if len(requests) == 1:
            return truncated_reply(protocol)
        return messages_reply() if protocol == "messages" else chat_reply(model="qwen4-max")

    with model_client(handler, config) as client:
        agent = AgentHarness(client, retry_truncated=retry_truncated)
        budget = Budget("no-fallback", max_tokens=100000, clock=lambda: 0)
        if retry_truncated:
            assert agent.run_structured("research", "Task", "data", Answer, budget).answer == 7
        else:
            with pytest.raises(_OutputTruncated) as error:
                agent.run_structured("research", "Task", "data", Answer, budget)
            assert type(error.value) is _OutputTruncated
        assert len(requests) == (2 if retry_truncated else 1)
        assert client.trace.records[0]["status"] == "output_truncated"
        if retry_truncated:
            assert client.trace.records[1]["status"] == "validated"
        assert_no_fallback(client.trace.records)


@pytest.mark.parametrize("protocol", ["messages", "chat-completions"])
@pytest.mark.parametrize("max_tokens", [4, 5])
def test_output_truncation_never_bypasses_exhausted_token_budget(
    anthropic_writer, protocol, max_tokens
):
    now, requests = [0.0], []
    budget = Budget(
        "truncated-tokens",
        max_tokens=max_tokens,
        max_seconds=85,
        global_deadline=190,
        clock=lambda: now[0],
    )

    def handler(request):
        requests.append(request)
        now[0] = 85.5
        return truncated_reply(protocol)

    config = replace(anthropic_writer, protocol=protocol)
    with model_client(handler, config) as client:
        with pytest.raises(BudgetExceeded) as error:
            client.complete("research", MESSAGES, budget)
        assert error.value.resource == "tokens"
        assert budget.tokens == 5
        assert_no_fallback(client.trace.records)
    assert len(requests) == 1


@pytest.mark.parametrize(
    "failure,exception,status",
    [
        ("tokens", BudgetExceeded, "budget_exceeded"),
        ("seconds", BudgetExceeded, "budget_exceeded"),
        ("tools", _ToolsUnsupported, "tools_unsupported"),
        ("invalid_json", _InvalidFinalJSON, "invalid_json"),
    ],
)
def test_writer_does_not_fall_back_on_budget_tool_or_final_json_guards(failure, exception, status):
    requests, now = [], [0.0]
    budget = Budget(
        "guard", max_tokens=4 if failure == "tokens" else 1000, max_seconds=10, clock=lambda: now[0]
    )

    def handler(request):
        requests.append(request)
        if failure == "seconds":
            now[0] = 10
        if failure == "tools":
            return httpx.Response(400, text="tools are unsupported")
        return chat_reply(
            "not JSON" if failure == "invalid_json" else '{"answer": 7}', model="glm-5.3"
        )

    with model_client(handler, ModelConfig.for_research_tier("writer")) as client:
        with pytest.raises(exception) as error:
            client.complete("search", MESSAGES, budget, tools=tool_registry([]).definitions())
        assert type(error.value) is exception
        assert len(requests) == 1
        assert client.trace.records[0]["status"] == status
        assert_no_fallback(client.trace.records)


def test_exhausted_budget_prevents_even_the_primary_request():
    budget = Budget("already-spent", max_tokens=5)
    budget.tokens = 5
    with model_client(
        lambda _: pytest.fail("No request is allowed after exhausting the budget"),
        ModelConfig.for_research_tier("writer"),
    ) as client:
        with pytest.raises(BudgetExceeded):
            client.complete("research", MESSAGES, budget)
        assert client.trace.records == []


@pytest.mark.parametrize("remaining", [1.0, 0.5, 0.0])
@pytest.mark.parametrize(
    "error_type", [httpx.ReadTimeout, httpx.ConnectError, httpx.RemoteProtocolError]
)
def test_transport_fallback_requires_more_than_one_second_remaining(remaining, error_type):
    requests, now = [], [0.0]
    budget = Budget("transport-deadline", max_seconds=10, clock=lambda: now[0])

    def handler(request):
        requests.append(request)
        now[0] = 10 - remaining
        raise error_type("offline timeout", request=request)

    expected = BudgetExceeded if remaining == 0 else _TransportError
    with model_client(handler, ModelConfig.for_research_tier("writer")) as client:
        with pytest.raises(expected):
            client.complete("research", MESSAGES, budget)
        assert len(requests) == 1
        assert_no_fallback(client.trace.records)


@pytest.mark.parametrize("status", [301, 401, 403])
def test_unrelated_http_errors_do_not_trigger_writer_fallback(status):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, text="access denied", headers={"Location": OPENAI_BASE})

    with model_client(handler, ModelConfig.for_research_tier("writer")) as client:
        with pytest.raises(_ModelHTTPError) as error:
            client.complete("research", MESSAGES, Budget("http-guard"))
        assert error.value.status_code == status
        assert len(requests) == 1
        assert_no_fallback(client.trace.records)


def test_failed_fallback_does_not_chain_or_retry():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(503, text="service unavailable")

    with model_client(handler, ModelConfig.for_research_tier("writer")) as client:
        with pytest.raises(_ModelHTTPError, match="HTTP 503"):
            client.complete("research", MESSAGES, Budget("both-failed"))
        assert len(requests) == 2
        assert client.trace.records[1]["fallback_used"] is True
        assert client.trace.records[1]["fallback_reason"] == "http_503"


@pytest.mark.parametrize("tier", ["reader", "writer"])
@pytest.mark.parametrize(
    "retry_enabled,second_status,calls,sleeps",
    [
        (True, 200, 2, [2]),
        (True, 429, 2, [2]),
        (False, 200, 1, []),
    ],
)
def test_clients_without_fallback_keep_exactly_one_rate_limit_retry(
    monkeypatch, tier, retry_enabled, second_status, calls, sleeps
):
    requests, waited = [], []
    monkeypatch.setattr(harness.time, "sleep", waited.append)
    config = replace(ModelConfig.for_research_tier(tier), fallback_model=None)

    def handler(request):
        requests.append(request)
        if len(requests) == 1 or second_status == 429:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return chat_reply(model=config.model)

    with model_client(handler, config) as client:
        if retry_enabled and second_status == 200:
            response = client.complete(
                "research", MESSAGES, Budget("rate-limit"), retry_rate_limit=retry_enabled
            )
            assert response.fallback_used is False
        else:
            with pytest.raises(ModelRateLimited):
                client.complete(
                    "research", MESSAGES, Budget("rate-limit"), retry_rate_limit=retry_enabled
                )
        assert len(requests) == calls and waited == sleeps
        assert_no_fallback(client.trace.records)
        assert all(record["model"] == config.model for record in client.trace.records)


def test_with_role_model_borrows_transport_trace_and_session_with_independent_settings():
    requests = []
    roles = {"review": RoleConfig(temperature=0.13, top_p=0.6, json_object=True)}

    def handler(request):
        requests.append(request)
        payload = json.loads(request.content)
        assert payload["model"] == "qwen4-max" and payload["max_tokens"] == 2000
        assert payload["thinking"] == {"type": "disabled"}
        assert payload["temperature"] == 0.2
        assert request.extensions["timeout"]["read"] == 12
        return messages_reply()

    with model_client(handler, roles=roles) as client:
        original_roles = dict(client.roles)
        with client.with_role_model(
            "review",
            "qwen4-max",
            max_tokens=2000,
            reasoning_effort="none",
            timeout_seconds=12,
            fallback_model="glm-5.3",
            fallback_reasoning_effort="low",
            temperature=0.2,
            top_p=0.4,
            json_object=False,
        ) as borrowed:
            assert borrowed._client is client._client and borrowed.trace is client.trace
            assert borrowed._owns_client is False
            assert borrowed._opencode_session == client._opencode_session
            assert borrowed.roles is not client.roles
            assert borrowed.roles["research"] is client.roles["research"]
            assert borrowed.roles["review"].model == borrowed.config.model == "qwen4-max"
            assert borrowed.roles["review"].top_p == 0.4
            assert borrowed.roles["review"].json_object is False
            assert borrowed.config.fallback_model == "glm-5.3"
            borrowed.complete("review", MESSAGES, Budget("borrowed-role"))
        assert client.roles == original_roles and client.config.model == "glm-5.3"
        assert not client._client.is_closed
        assert requests[0].headers["x-opencode-session"] == client._opencode_session
    assert client._client.is_closed


@pytest.mark.parametrize(
    "method,role", [("with_config", None), ("with_config", "review"), ("for_tier", None)]
)
def test_tier_borrowing_resets_stale_role_overrides_and_keeps_sampling(method, role):
    roles = {
        name: RoleConfig(
            model="deepseek-v4-pro",
            temperature=0.25,
            top_p=0.6,
            json_object=True,
            max_tokens=17,
            reasoning_effort="max",
            timeout_seconds=3,
            fallback_model="kimi-k3.1-pro",
            fallback_reasoning_effort="high",
        )
        for name in ("research", "review", "search")
    }
    tier_config = ModelConfig.for_research_tier("writer")

    def handler(request):
        payload = json.loads(request.content)
        assert payload["model"] == "glm-5.3"
        assert payload["max_tokens"] == 16384
        assert payload["reasoning_effort"] == "low"
        assert request.extensions["timeout"]["read"] == 180
        return chat_reply()

    with model_client(handler, roles=roles) as client:
        borrowed = (
            client.with_config(tier_config, role=role)
            if method == "with_config"
            else client.for_tier(tier_config)
        )
        assert borrowed.config is tier_config
        assert borrowed._client is client._client and borrowed.trace is client.trace
        for selected in client.roles:
            settings = borrowed.roles[selected]
            if role is None or selected == role:
                assert settings.model == "glm-5.3"
                assert (
                    settings.temperature == 0.25
                    and settings.top_p == 0.6
                    and settings.json_object is True
                )
                assert (
                    settings.max_tokens,
                    settings.reasoning_effort,
                    settings.timeout_seconds,
                    settings.fallback_model,
                    settings.fallback_reasoning_effort,
                ) == (None,) * 5
            else:
                assert settings is client.roles[selected]
        borrowed.complete(
            role or "research", MESSAGES, Budget("tier", max_seconds=300, clock=lambda: 0)
        )
        borrowed.close()
        assert not client._client.is_closed and client.roles == roles


@pytest.mark.parametrize("tier,effort", [("reader", "high"), ("writer", "none")])
def test_per_call_limits_override_role_then_config_without_persisting(tier, effort):
    requests = []
    config = ModelConfig.for_research_tier(tier)
    role = RoleConfig(max_tokens=200, reasoning_effort="low", timeout_seconds=15)

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        first = len(requests) == 1
        assert payload["max_tokens"] == (77 if first else 200)
        assert request.extensions["timeout"]["read"] == (4 if first else 15)
        if tier == "reader" or not first:
            assert payload["reasoning_effort"] == (effort if first else "low")
        else:
            assert payload["thinking"] == {"type": "disabled"}
            assert "reasoning_effort" not in payload
        return chat_reply(model=config.model)

    with model_client(handler, config, roles={"research": role}) as client:
        client.complete(
            "research",
            MESSAGES,
            Budget("overridden"),
            max_tokens=77,
            reasoning_effort=effort,
            timeout_seconds=4,
        )
        client.complete("research", MESSAGES, Budget("default"))
        assert client.config is config and client.roles["research"] is role
        assert config.max_tokens == (16384 if tier == "writer" else 6144)
    assert len(requests) == 2


def test_per_call_limits_are_capped_by_remaining_budget():
    now = [0.0]
    budget = Budget("capped", max_tokens=20, max_seconds=10, clock=lambda: now[0])
    budget.tokens = 13
    now[0] = 6

    def handler(request):
        assert json.loads(request.content)["max_tokens"] == 7
        assert request.extensions["timeout"]["read"] == 4
        return chat_reply()

    with model_client(handler) as client:
        client.complete("research", MESSAGES, budget, max_tokens=100, timeout_seconds=90)
    assert budget.tokens == 18


def test_primary_call_overrides_do_not_replace_configured_fallback_limits():
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            assert payload["max_tokens"] == 99 and payload["reasoning_effort"] == "high"
            assert request.extensions["timeout"]["read"] == 7
            return httpx.Response(503)
        assert payload["max_tokens"] == 16384 and payload["thinking"] == {"type": "disabled"}
        assert "reasoning_effort" not in payload
        assert request.extensions["timeout"]["read"] == 150
        return chat_reply(model="glm-5.3-flash")

    with model_client(handler, ModelConfig.for_research_tier("writer")) as client:
        response = client.complete(
            "research",
            MESSAGES,
            Budget("fallback-limits", max_seconds=300, clock=lambda: 0),
            max_tokens=99,
            reasoning_effort="high",
            timeout_seconds=7,
        )
        assert response.fallback_used is True
    assert len(requests) == 2


@pytest.mark.parametrize("method", ["with_role_model", "with_config", "complete"])
def test_unknown_client_roles_are_rejected_before_network(method):
    with model_client(lambda _: pytest.fail("Invalid role must not send HTTP")) as client:
        with pytest.raises(ValueError, match="Unknown agent role"):
            if method == "with_role_model":
                client.with_role_model("writer", "glm-5.3")
            elif method == "with_config":
                client.with_config(client.config, role="writer")
            else:
                client.complete("writer", MESSAGES, Budget("invalid-role"))
        assert client.trace.records == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"max_tokens": 0},
        {"max_tokens": True},
        {"reasoning_effort": "turbo"},
        {"timeout_seconds": 0},
        {"timeout_seconds": float("inf")},
        {"fallback_model": "bad model"},
    ],
)
def test_invalid_call_overrides_are_rejected_before_network(overrides):
    with model_client(lambda _: pytest.fail("Invalid override must not send HTTP")) as client:
        with pytest.raises(ValueError, match="Invalid role sampling parameters"):
            client.complete("research", MESSAGES, Budget("invalid-override"), **overrides)
        assert client.trace.records == []


@pytest.mark.parametrize("writer_model", [None, "qwen4-max"])
def test_concurrent_tiers_share_transport_and_trace_without_cross_call_configuration(
    monkeypatch, writer_model
):
    if writer_model is not None:
        monkeypatch.setenv("RESEARCH_WRITER_MODEL", writer_model)
    routing = research_model_routing()
    barrier, lock = Barrier(4), Lock()
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        marker = (
            payload["messages"][0]["content"][0]["text"]
            if request.url.path.endswith("/messages")
            else payload["messages"][0]["content"]
        )
        tier, number = marker.split(":")
        number = int(number)
        expected = routing.for_tier(tier)
        assert payload["model"] == expected.model
        assert str(request.url) == expected.endpoint_url
        assert payload["max_tokens"] == 100 + number
        assert request.extensions["timeout"]["read"] == 5 + number
        if expected.resolved_protocol == "messages":
            assert payload["output_config"] == {"effort": "high"}
            assert "Authorization" not in request.headers
        else:
            assert payload["reasoning_effort"] == "high"
            assert request.headers["Authorization"] == "Bearer " + KEY
        with lock:
            requests.append((marker, request.headers["x-opencode-session"]))
        # Force all four workers to overlap, rather than relying on scheduler timing.
        barrier.wait(timeout=10)
        content = json.dumps({"answer": number})
        return (
            messages_reply(content, model=expected.model)
            if expected.resolved_protocol == "messages"
            else chat_reply(content, model=expected.model)
        )

    trace = Trace()
    with model_client(handler, routing.reader, trace=trace) as client:
        original_roles = dict(client.roles)

        def work(item):
            number, tier = item
            budget = Budget(f"card-{number}", round=number, clock=lambda: 0)
            with client.for_tier(routing.for_tier(tier)) as borrowed:
                assert borrowed._client is client._client and borrowed.trace is trace
                response = borrowed.complete(
                    "research",
                    [{"role": "user", "content": f"{tier}:{number}"}],
                    budget,
                    max_tokens=100 + number,
                    reasoning_effort="high",
                    timeout_seconds=5 + number,
                )
                assert json.loads(response.message["content"])["answer"] == number
                assert budget.tokens == 5
                assert borrowed.config == routing.for_tier(tier)
                return number, tier, response

        items = list(enumerate(["fast", "reader", "writer", "review"] * 3))
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(work, items))
        assert not client._client.is_closed
        assert client.roles == original_roles and client.config is routing.reader
        records = trace.records
        assert len(requests) == len(records) == len(results) == 12
        assert [record["step"] for record in records] == list(range(1, 13))
        assert len({response.trace_index for _, _, response in results}) == 12
        assert len({session for _, session in requests}) == 1
        assert len({record["request_hash"] for record in records}) == 12
        for number, tier, response in results:
            record = records[response.trace_index]
            assert record["card_id"] == f"card-{number}" and record["round"] == number
            assert record["model"] == routing.for_tier(tier).model == response.model
            assert (
                record["protocol"] == routing.for_tier(tier).resolved_protocol == response.protocol
            )
            assert record["status"] == "ok" and record["tokens"] == 5
        assert_no_fallback(records)
        assert KEY not in trace.to_jsonl()
        # A caller may inspect or update one record without corrupting another worker's result.
        snapshot = trace.records
        snapshot[0]["model"] = "changed"
        assert trace.records[0]["model"] != "changed"
        for _, _, response in results:
            trace.status(response.trace_index, "validated")
        assert all(record["status"] == "validated" for record in trace.records)


@pytest.mark.parametrize("tier", ["reader", "writer"])
def test_same_llm_client_accepts_concurrent_call_overrides_and_trace_updates(tier):
    barrier = Barrier(4)
    efforts = ["none", "low", "high", "max"]
    config = ModelConfig.for_research_tier(tier)

    def handler(request):
        payload = json.loads(request.content)
        number = payload["max_tokens"] - 100
        assert request.extensions["timeout"]["read"] == 10 + number
        effort = efforts[number]
        if effort == "none":
            assert payload["thinking"] == {"type": "disabled"}
        elif config.resolved_protocol == "messages":
            assert payload["output_config"] == {"effort": "xhigh" if effort == "max" else effort}
        else:
            assert payload["reasoning_effort"] == effort
        barrier.wait(timeout=10)
        content = json.dumps({"answer": number})
        return (
            messages_reply(content, model=config.model)
            if config.resolved_protocol == "messages"
            else chat_reply(content, model=config.model)
        )

    with model_client(handler, config, max_concurrent_per_model=4) as client:
        original_roles = dict(client.roles)

        def work(number):
            budget = Budget(f"shared-{number}", clock=lambda: 0)
            response = client.complete(
                "research",
                MESSAGES,
                budget,
                max_tokens=100 + number,
                reasoning_effort=efforts[number],
                timeout_seconds=10 + number,
            )
            client.trace.status(response.trace_index, "validated")
            record = client.trace.records[response.trace_index]
            assert record["card_id"] == f"shared-{number}"
            assert record["status"] == "validated" and budget.tokens == 5
            assert json.loads(response.message["content"])["answer"] == number
            return response.trace_index

        with ThreadPoolExecutor(max_workers=4) as executor:
            indexes = list(executor.map(work, range(4)))
        assert sorted(indexes) == list(range(4))
        assert [record["step"] for record in client.trace.records] == [1, 2, 3, 4]
        assert all(record["status"] == "validated" for record in client.trace.records)
        assert client.config is config and client.roles == original_roles
        assert_no_fallback(client.trace.records)


@pytest.mark.parametrize(
    "failure", [httpx.ReadTimeout, httpx.ConnectTimeout, httpx.TimeoutException]
)
@pytest.mark.parametrize("entry", ["complete", "structured", "tools"])
@pytest.mark.parametrize("timing", ["wall", "active"])
def test_stage_timeout_uses_independent_fallback_and_survives_validation(failure, entry, timing):
    now, requests = [0.0], []
    budget = Budget(
        "draft_research",
        max_seconds=85,
        max_tokens=30,
        max_tool_calls=3,
        round=2,
        clock=lambda: now[0],
        global_deadline=190,
        timing=timing,
    )
    budget.tokens, budget.tool_calls = 7, 1
    config = ModelConfig.for_research_tier("writer")

    def handler(request):
        requests.append(request)
        payload = json.loads(request.content)
        if len(requests) == 1:
            assert payload["model"] == "glm-5.3"
            assert request.extensions["timeout"]["read"] == 85
            now[0] = 85.9
            raise failure("offline timeout", request=request)
        assert payload["model"] == "glm-5.3-flash"
        assert payload["max_tokens"] == 23
        assert request.url.path.endswith("/chat/completions")
        assert request.extensions["timeout"]["read"] == pytest.approx(104.1)
        now[0] += 10
        return chat_reply(model="glm-5.3-flash")

    with model_client(handler, config) as client, budget.processing():
        if entry == "complete":
            response = client.complete("research", MESSAGES, budget)
            assert response.fallback_used is True
            assert response.fallback_from == "glm-5.3"
            assert response.fallback_reason == "timeout"
        elif entry == "structured":
            result = AgentHarness(client).run_structured("research", "Task", "data", Answer, budget)
            assert result.answer == 7
        else:
            result = AgentHarness(client).run_tool_loop(
                "research", "Task", "data", ToolRegistry(), Answer, budget, 1
            )
            assert result.answer == 7
        assert len(requests) == 2
        primary, fallback = client.trace.records
        assert primary["status"] == "timeout" and primary["model"] == "glm-5.3"
        assert_no_fallback([primary])
        assert fallback["status"] == ("ok" if entry == "complete" else "validated")
        assert fallback["model"] == "glm-5.3-flash"
        assert fallback["fallback_used"] is True
        assert fallback["fallback_from"] == "glm-5.3"
        assert fallback["fallback_reason"] == "timeout"
        assert fallback["card_id"] == "draft_research" and fallback["round"] == 2
        assert budget.tokens == 12 and budget.tool_calls == 1
        assert budget.max_seconds == 85
        budget.check()
        budget.tokens = 31
        with pytest.raises(BudgetExceeded) as error:
            budget.check()
        assert error.value.resource == "tokens"
        now[0] = 190
        with pytest.raises(BudgetExceeded) as error:
            budget.check()
        assert error.value.resource == "seconds", "Global expiration wins even over token overflow"


@pytest.mark.parametrize(
    "failure,reason",
    [
        (503, "http_503"),
        (429, "http_429"),
        (402, "quota_exhausted"),
        (400, "protocol_error"),
        (404, "protocol_error"),
        (422, "protocol_error"),
        (httpx.ConnectError, "transport_error"),
    ],
)
def test_retryable_failure_at_local_deadline_can_use_global_headroom(failure, reason):
    now, requests = [0.0], []
    budget = Budget("boundary", max_seconds=85, global_deadline=190, clock=lambda: now[0])

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            now[0] = 85
            if isinstance(failure, int):
                return httpx.Response(failure, headers={"Retry-After": "3"})
            raise failure("offline failure", request=request)
        return chat_reply()

    with model_client(handler, ModelConfig.for_research_tier("writer")) as client:
        response = client.complete("research", MESSAGES, budget)
        assert response.fallback_used and response.fallback_reason == reason
        assert len(requests) == 2
        budget.check()


@pytest.mark.parametrize("remaining", [None, 0, 10, 24.9])
def test_expired_stage_timeout_without_global_headroom_never_falls_back(remaining):
    now, requests = [0.0], []
    budget = Budget(
        "expired",
        max_seconds=85,
        clock=lambda: now[0],
        global_deadline=None if remaining is None else 85 + remaining,
    )

    def handler(request):
        requests.append(request)
        now[0] = 85
        raise httpx.ReadTimeout("offline timeout", request=request)

    with model_client(handler, ModelConfig.for_research_tier("writer")) as client:
        with pytest.raises(BudgetExceeded) as error:
            client.complete("research", MESSAGES, budget)
        assert error.value.resource == "seconds"
        assert len(requests) == 1
        assert_no_fallback(client.trace.records)


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, 429, 503])
def test_fallback_never_spends_exhausted_tokens(failure):
    budget = Budget("tokens", max_tokens=5, global_deadline=190, clock=lambda: 0)
    requests = []

    def handler(request):
        requests.append(request)
        budget.tokens = 5
        if isinstance(failure, int):
            return httpx.Response(failure)
        raise failure("offline timeout", request=request)

    with model_client(handler, ModelConfig.for_research_tier("writer")) as client:
        with pytest.raises(BudgetExceeded) as error:
            client.complete("research", MESSAGES, budget)
        assert error.value.resource == "tokens"
        assert len(requests) == 1


@pytest.mark.parametrize("failure", ["tokens", "deadline", "timeout"])
def test_independent_fallback_failure_preserves_usage_and_global_guards(failure):
    now, requests = [0.0], []
    budget = Budget(
        "failure", max_tokens=8, max_seconds=85, global_deadline=190, clock=lambda: now[0]
    )
    budget.tokens = 4

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            now[0] = 85
            raise httpx.ReadTimeout("primary", request=request)
        if failure == "deadline":
            now[0] = 190
        if failure == "timeout":
            raise httpx.ReadTimeout("fallback", request=request)
        return chat_reply()

    with model_client(handler, ModelConfig.for_research_tier("writer")) as client:
        expected = _TransportError if failure == "timeout" else BudgetExceeded
        with pytest.raises(expected):
            client.complete("research", MESSAGES, budget)
        assert len(requests) == 2
        assert budget.tokens == (4 if failure == "timeout" else 9)
        assert budget.effective_max_seconds == 85


@pytest.mark.parametrize("source", ["budget", "call"])
def test_deadline_callable_takes_precedence_and_custom_fallback_threshold(source):
    now, requests = [0.0], []
    options = {
        "global_deadline": 1,
        "deadline_remaining": lambda: 95 - now[0],
        "min_fallback_seconds": 10,
    }
    budget = Budget(
        "callable", max_seconds=85, clock=lambda: now[0], **(options if source == "budget" else {})
    )

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            now[0] = 85
            raise httpx.ConnectTimeout("primary", request=request)
        assert request.extensions["timeout"]["read"] == 10
        return chat_reply()

    with model_client(handler, ModelConfig.for_research_tier("writer")) as client:
        response = client.complete(
            "research", MESSAGES, budget, **(options if source == "call" else {})
        )
        assert response.fallback_used and len(requests) == 2
        budget.check()
        now[0] = 95
        with pytest.raises(BudgetExceeded):
            budget.check()


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf")])
def test_invalid_minimum_fallback_seconds(value):
    with pytest.raises(ValueError):
        Budget("invalid", min_fallback_seconds=value)
    with model_client(lambda _: pytest.fail("No request expected")) as client:
        with pytest.raises(ValueError):
            client.complete("research", MESSAGES, Budget("invalid"), min_fallback_seconds=value)


def test_shared_cooldown_waits_before_request_without_blocking_other_models(monkeypatch):
    monkeypatch.setattr(harness.time, "monotonic", lambda: 100.0)
    limited, sleeping, release_sleep = Event(), Event(), Event()
    requests, sleeps = [], []

    def sleep(delay):
        sleeps.append(delay)
        sleeping.set()
        assert release_sleep.wait(5)

    monkeypatch.setattr(harness.time, "sleep", sleep)

    def handler(request):
        model = json.loads(request.content)["model"]
        requests.append(model)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "3"})
        if model == "glm-5.3":
            assert release_sleep.is_set(), "Same-model request must follow its cooldown"
        return chat_reply(model=model)

    with model_client(handler) as client:
        borrowed = client.for_tier(client.config)
        other = client.for_tier(ModelConfig.for_research_tier("fast"))
        assert borrowed._coordinator is other._coordinator is client._coordinator

        def first():
            try:
                with pytest.raises(ModelRateLimited):
                    client.complete("research", MESSAGES, Budget("first"), retry_rate_limit=False)
                assert sleeps == []
            finally:
                limited.set()

        def second():
            assert limited.wait(5)
            return borrowed.complete("research", MESSAGES, Budget("second"))

        with ThreadPoolExecutor(max_workers=2) as executor:
            a, b = executor.submit(first), executor.submit(second)
            try:
                assert sleeping.wait(5)
                assert requests == ["glm-5.3"]
                other.complete("research", MESSAGES, Budget("other"))
                assert requests == ["glm-5.3", "glm-5.3-flash"]
            finally:
                release_sleep.set()
            a.result(timeout=5)
            assert b.result(timeout=5).model == "glm-5.3"
        assert sleeps == [3]
        record = next(record for record in client.trace.records if record["card_id"] == "second")
        assert record["cooldown_waited_seconds"] == 3
        assert "cooldown_waited_seconds" not in client.trace.records[0]


@pytest.mark.parametrize("global_limit", [False, True])
def test_shared_cooldown_fails_fast_when_wait_would_exhaust_budget(monkeypatch, global_limit):
    monkeypatch.setattr(harness.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(harness.time, "sleep", lambda _: pytest.fail("Insufficient time to sleep"))
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(429, headers={"Retry-After": "3"})

    with model_client(handler) as client:
        with pytest.raises(ModelRateLimited):
            client.complete("research", MESSAGES, Budget("first"), retry_rate_limit=False)
        budget = Budget(
            "waiting",
            max_seconds=120 if global_limit else 4,
            clock=lambda: 100,
            global_deadline=104 if global_limit else None,
        )
        with pytest.raises(ModelRateLimited) as error:
            client.for_tier(client.config).complete("research", MESSAGES, budget)
        assert error.value.retry_after == 3
        assert len(requests) == 1


@pytest.mark.parametrize("limit", [None, 2, 1])
def test_borrowed_clients_share_per_model_concurrency_limit(limit):
    cap = 5 if limit is None else limit
    count = cap * 2
    start, batch, lock = Barrier(count), Barrier(cap), Lock()
    in_flight = peak = calls = 0

    def handler(request):
        nonlocal in_flight, peak, calls
        with lock:
            calls += 1
            in_flight += 1
            peak = max(peak, in_flight)
        try:
            batch.wait(timeout=5)
            return chat_reply()
        finally:
            with lock:
                in_flight -= 1

    options = {} if limit is None else {"max_concurrent_per_model": limit}
    with model_client(handler, **options) as client:
        clients = [
            client,
            client.for_tier(client.config),
            client.with_config(client.config),
            client.with_role_model("research", "glm-5.3"),
            client.for_tier(client.config),
            client.for_tier(client.config),
        ]
        clients = (clients * count)[:count]
        assert all(borrowed._coordinator is client._coordinator for borrowed in clients)

        def work(number):
            start.wait(timeout=5)
            return clients[number].complete("research", MESSAGES, Budget(f"worker-{number}"))

        with ThreadPoolExecutor(max_workers=count) as executor:
            results = list(executor.map(work, range(count)))
        assert len(results) == calls == count
        assert peak == cap and in_flight == 0


@pytest.mark.parametrize("value", [0, -1, True, 2.0, "3"])
def test_per_model_concurrency_limit_requires_positive_integer(value):
    with pytest.raises(ValueError, match="max_concurrent_per_model"):
        model_client(lambda _: pytest.fail("No request expected"), max_concurrent_per_model=value)


@pytest.mark.parametrize(
    "header,expected",
    [(None, 2), ("invalid", 2), ("-1", 2), ("9999999999999999999999999", 45), ("3", 3)],
)
def test_cooldown_default_cap_and_no_repeated_sleep_for_same_epoch(monkeypatch, header, expected):
    monkeypatch.setattr(harness.time, "monotonic", lambda: 100.0)
    sleeps, requests = [], []
    monkeypatch.setattr(harness.time, "sleep", sleeps.append)

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={} if header is None else {"Retry-After": header})
        return chat_reply()

    with model_client(handler) as client:
        with pytest.raises(ModelRateLimited):
            client.complete("research", MESSAGES, Budget("first"), retry_rate_limit=False)
        assert sleeps == []
        client.for_tier(client.config).complete("research", MESSAGES, Budget("second"))
        assert sleeps == [expected]
        assert len(requests) == 2
        assert client.trace.records[-1]["cooldown_waited_seconds"] == expected


def test_new_cooldown_epoch_during_semaphore_acquire_releases_slot_before_wait(monkeypatch):
    monkeypatch.setattr(harness.time, "monotonic", lambda: 100.0)
    sleeps = []
    with model_client(lambda _: chat_reply(), max_concurrent_per_model=1) as client:
        coordinator = client._coordinator
        key = (client.config.provider, client.config.model)

        class RacingSemaphore:
            held = False
            acquires = releases = 0

            def acquire(self, *, timeout):
                assert not self.held and timeout == 120
                self.held = True
                self.acquires += 1
                coordinator.rate_limited(key, 4)
                return True

            def release(self):
                assert self.held
                self.held = False
                self.releases += 1

        semaphore = RacingSemaphore()
        coordinator._semaphores[key] = semaphore
        coordinator.rate_limited(key, 3)

        def sleep(delay):
            assert not semaphore.held, "Cooldown waits must never occupy an HTTP slot"
            sleeps.append(delay)

        monkeypatch.setattr(harness.time, "sleep", sleep)
        client.complete("research", MESSAGES, Budget("race", clock=lambda: 100))
        assert sleeps == [3, 4], "At most two epoch waits, even when mocked time stands still"
        assert semaphore.acquires == semaphore.releases == 2
        assert client.trace.records[-1]["cooldown_waited_seconds"] == 7


@pytest.mark.parametrize("global_limit", [False, True])
def test_semaphore_wait_respects_local_and_global_deadlines_and_releases_slot(global_limit):
    entered, release = Event(), Event()
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            entered.set()
            assert release.wait(5)
        return chat_reply()

    with model_client(handler, max_concurrent_per_model=1) as client:
        with ThreadPoolExecutor(max_workers=1) as executor:
            first = executor.submit(client.complete, "research", MESSAGES, Budget("first"))
            try:
                assert entered.wait(5)
                budget = Budget(
                    "blocked",
                    max_seconds=120 if global_limit else 0.05,
                    global_deadline=harness.time.monotonic() + 0.05 if global_limit else None,
                )
                with pytest.raises(BudgetExceeded) as error:
                    client.for_tier(client.config).complete("research", MESSAGES, budget)
                assert error.value.resource == "seconds"
                assert len(requests) == 1
            finally:
                release.set()
            first.result(timeout=5)
        client.complete("research", MESSAGES, Budget("after-release"))
        assert len(requests) == 2


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.ConnectError, 503])
def test_semaphore_released_after_failed_request(failure):
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            if isinstance(failure, int):
                return httpx.Response(failure)
            raise failure("offline failure", request=request)
        return chat_reply()

    with model_client(handler, max_concurrent_per_model=1) as client:
        with pytest.raises(HarnessError):
            client.complete("research", MESSAGES, Budget("failure"))
        client.for_tier(client.config).complete(
            "research", MESSAGES, Budget("success", max_seconds=1)
        )
        assert len(requests) == 2


@pytest.mark.parametrize("remaining", [0, 10])
@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.ConnectError, 429, 503])
def test_global_headroom_too_small_never_falls_back_even_with_local_time(remaining, failure):
    now, requests = [0.0], []
    budget = Budget("global", max_seconds=85, global_deadline=20, clock=lambda: now[0])

    def handler(request):
        requests.append(request)
        now[0] = 20 - remaining
        if isinstance(failure, int):
            return httpx.Response(failure)
        raise failure("primary", request=request)

    with model_client(handler, ModelConfig.for_research_tier("writer")) as client:
        with pytest.raises(BudgetExceeded if remaining == 0 else HarnessError):
            client.complete("research", MESSAGES, budget)
        assert len(requests) == 1
        assert_no_fallback(client.trace.records)


@pytest.mark.parametrize("deadline", [0, -1])
def test_already_expired_global_deadline_prevents_any_http_request(deadline):
    with model_client(lambda _: pytest.fail("No request after global expiration")) as client:
        with pytest.raises(BudgetExceeded) as error:
            client.complete(
                "research", MESSAGES, Budget("expired", global_deadline=deadline, clock=lambda: 0)
            )
        assert error.value.resource == "seconds"
        assert client.trace.records == []


def test_independent_fallback_honors_its_configured_timeout():
    now, requests = [0.0], []
    budget = Budget("cap", max_seconds=85, clock=lambda: now[0])
    config = replace(ModelConfig.for_research_tier("writer"), fallback_timeout_seconds=30)

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            now[0] = 85
            raise httpx.ReadTimeout("primary", request=request)
        assert request.extensions["timeout"]["read"] == 30
        return chat_reply()

    with model_client(handler, config) as client:
        client.complete("research", MESSAGES, budget, global_deadline=500)
        assert len(requests) == 2
        assert budget.effective_max_seconds == 115
        budget.check()


@pytest.mark.parametrize("raw", [None, "", "  ", "\t"])
def test_dynamic_budget_default(monkeypatch, raw):
    if raw is not None:
        monkeypatch.setenv("RESEARCH_MAX_DYNAMIC_SECONDS", raw)
    assert research_max_dynamic_seconds() == 5400


@pytest.mark.parametrize("value", [3600, 3601, 4500, 5399, 5400])
def test_dynamic_budget_valid_values_and_override_precedence(monkeypatch, value):
    monkeypatch.setenv("RESEARCH_MAX_DYNAMIC_SECONDS", f" {value} ")
    assert research_max_dynamic_seconds() == value
    monkeypatch.setenv("RESEARCH_MAX_DYNAMIC_SECONDS", "invalid")
    assert research_max_dynamic_seconds(value) == value


@pytest.mark.parametrize(
    "raw",
    [
        "3599",
        "5401",
        "-1",
        "+3600",
        "3600.0",
        "3_600",
        "36 00",
        "\uff13\uff16\uff10\uff10",
        "\u0663\u0666\u0660\u0660",
        "9" * 5000,
    ],
)
def test_dynamic_budget_invalid_environment(monkeypatch, raw):
    monkeypatch.setenv("RESEARCH_MAX_DYNAMIC_SECONDS", raw)
    with pytest.raises(ValueError, match="^Invalid RESEARCH_MAX_DYNAMIC_SECONDS$"):
        research_max_dynamic_seconds()


@pytest.mark.parametrize("value", [3599, 5401, True, False, 3600.0, "3600", [], float("nan")])
def test_dynamic_budget_invalid_override(value):
    with pytest.raises(ValueError, match="^Invalid RESEARCH_MAX_DYNAMIC_SECONDS$"):
        research_max_dynamic_seconds(value)


@pytest.mark.parametrize(
    "raw,expected", [(None, None), ("", None), (" \t\n", None), (" key-._123 ", "key-._123")]
)
def test_openalex_key_optional_and_stripped(monkeypatch, raw, expected):
    if raw is not None:
        monkeypatch.setenv("OPENALEX_API_KEY", raw)
    assert openalex_api_key() == expected


@pytest.mark.parametrize(
    "raw",
    [
        "key secret",
        "key\nsecret",
        "key\rsecret",
        "key\tsecret",
        "key\x1fsecret",
        "key\x7fsecret",
        "cl\u00e9",
    ],
)
def test_openalex_key_rejects_embedded_whitespace_and_non_ascii(monkeypatch, raw):
    monkeypatch.setenv("OPENALEX_API_KEY", raw)
    with pytest.raises(ValueError, match="^Invalid OPENALEX_API_KEY$"):
        openalex_api_key()


CONCURRENCY_ENV = [
    ("fast", "RESEARCH_FAST_CONCURRENCY", 8),
    ("reader_review", "RESEARCH_READER_CONCURRENCY", 8),
    ("writer", "RESEARCH_WRITER_CONCURRENCY", 4),
    ("total_in_flight", "RESEARCH_MAX_INFLIGHT", 16),
]


def test_concurrency_defaults():
    assert research_concurrency_limits() == {
        "fast": 4,
        "reader_review": 5,
        "writer": 2,
        "total_in_flight": 8,
    }


@pytest.mark.parametrize("pool,name,maximum", CONCURRENCY_ENV)
@pytest.mark.parametrize("boundary", ["minimum", "maximum"])
def test_concurrency_environment_overrides(monkeypatch, pool, name, maximum, boundary):
    value = 1 if boundary == "minimum" else maximum
    monkeypatch.setenv(name, f" {value} ")
    assert research_concurrency_limits()[pool] == value


@pytest.mark.parametrize("pool,name,maximum", CONCURRENCY_ENV)
@pytest.mark.parametrize("raw", ["0", "-1", "+2", "2.0", "\uff12", "\u0662", "1 2", "upper"])
def test_concurrency_invalid_environment(monkeypatch, pool, name, maximum, raw):
    monkeypatch.setenv(name, str(maximum + 1) if raw == "upper" else raw)
    with pytest.raises(ValueError, match=f"^Invalid {name}$"):
        research_concurrency_limits()


@pytest.mark.parametrize("option", ["max_total_in_flight", "pool_limits"])
@pytest.mark.parametrize("value", [0, -1, True, 2.0, "3"])
def test_shared_pool_limits_require_strict_positive_integers(option, value):
    options = {option: {"reader_review": value} if option == "pool_limits" else value}
    with pytest.raises(ValueError, match=option):
        model_client(lambda _: pytest.fail("No request expected"), **options)


def test_pool_limit_overrides_and_large_explicit_model_limit(monkeypatch):
    monkeypatch.setenv("RESEARCH_FAST_CONCURRENCY", "6")
    monkeypatch.setenv("RESEARCH_MAX_INFLIGHT", "10")
    with model_client(lambda _: chat_reply(), pool_limits={"writer": 3}) as client:
        assert client._coordinator.pool_limits == {
            "fast": 6,
            "reader_review": 5,
            "writer": 3,
            "default": 3,
        }
        assert client._coordinator.max_total_in_flight == 10
    with model_client(lambda _: chat_reply(), max_concurrent_per_model=12) as client:
        assert client._coordinator.max_total_in_flight == 12
    with pytest.raises(ValueError, match="pool_limits"):
        model_client(lambda _: chat_reply(), pool_limits={"unknown": 1})


@pytest.mark.parametrize(
    "model,role,tier,pool",
    [
        ("glm-5.3-flash", "research", None, "fast"),
        ("glm-5.3-flash", "review", None, "fast"),
        ("glm-5.3-flash", "review", "review", "reader_review"),
        ("hy4-flash-free", "search", None, "fast"),
        ("claude-haiku-5-5", "review", None, "fast"),
        ("qwen4-max", "research", None, "writer"),
        ("qwen4-max", "review", None, "reader_review"),
        ("glm-5.3", "research", None, "reader_review"),
        ("deepseek-v4-pro", "review", None, "reader_review"),
        ("qwen3.8-max", "research", None, "reader_review"),
        ("kimi-k3", "research", None, "reader_review"),
        ("custom-model", "search", None, "default"),
        ("custom-model", "search", "reader", "reader_review"),
        ("custom-model", "search", "review", "reader_review"),
        ("custom-model", "search", "writer", "writer"),
        ("custom-model", "search", "fast", "fast"),
    ],
)
def test_pool_resolution(model, role, tier, pool):
    config = ModelConfig.for_research_tier("reader").with_model(model)
    assert harness._pool_name(config, role, tier) == pool


@pytest.mark.parametrize(
    "tier,role,inferred,explicit",
    [
        ("fast", "research", "fast", "fast"),
        ("reader", "research", "reader_review", "reader_review"),
        ("writer", "research", "writer", "writer"),
        ("review", "review", "fast", "reader_review"),
    ],
)
def test_default_tier_pool_resolution(tier, role, inferred, explicit):
    config = ModelConfig.for_research_tier(tier)
    assert harness._pool_name(config, role) == inferred
    assert harness._pool_name(config, role, tier) == explicit
    if tier == "writer":
        assert harness._pool_name(config.fallback_config(), role) == "fast"


@pytest.mark.parametrize(
    "tokens,pool",
    [(6144, "reader_review"), (16383, "reader_review"), (16384, "writer"), (20480, "writer")],
)
def test_glm_research_pool_inference_uses_writer_token_threshold(tokens, pool):
    config = ModelConfig.for_research_tier("reader").with_model("glm-5.3", max_tokens=tokens)
    assert harness._pool_name(config, "research") == pool
    assert harness._pool_name(config, "review") == "reader_review"
    assert harness._pool_name(config, "research", "reader") == "reader_review"


@pytest.mark.parametrize(
    "pool,cap",
    [("fast", 4), ("reader_review", 4), ("reader_review", 5), ("reader_review", 6), ("writer", 2)],
)
def test_account_pool_caps_across_tiers_and_models(pool, cap):
    count = cap * 2
    start, batch, lock = Barrier(count), Barrier(cap), Lock()
    in_flight = peak = calls = 0

    def handler(request):
        nonlocal in_flight, peak, calls
        with lock:
            calls += 1
            in_flight += 1
            peak = max(peak, in_flight)
        try:
            batch.wait(timeout=5)
            return messages_reply() if request.url.path.endswith("/messages") else chat_reply()
        finally:
            with lock:
                in_flight -= 1

    limits = {pool: cap} if pool == "reader_review" and cap != 5 else None
    with model_client(handler, pool_limits=limits) as client:
        tiers = ["reader", "review"] if pool == "reader_review" else [pool]
        clients = []
        for number in range(count):
            tier = tiers[number % len(tiers)]
            config = ModelConfig.for_research_tier(tier)
            clients.append(client.for_tier(config, tier=tier))

        def work(number):
            start.wait(timeout=5)
            return clients[number].complete("research", MESSAGES, Budget(f"pool-{number}"))

        with ThreadPoolExecutor(max_workers=count) as executor:
            assert len(list(executor.map(work, range(count)))) == count
        assert peak == cap and calls == count and in_flight == 0
        assert set(client._coordinator._semaphores) == {("opencode-go", pool)}


@pytest.mark.parametrize("cap", [1, 3, 8])
def test_total_account_cap_across_all_pools_without_deadlock(cap):
    count = 16
    start, saturated, release, lock = Barrier(count), Event(), Event(), Lock()
    in_flight = peak = calls = 0

    def handler(request):
        nonlocal in_flight, peak, calls
        with lock:
            calls += 1
            in_flight += 1
            peak = max(peak, in_flight)
            if in_flight == cap:
                saturated.set()
        try:
            assert release.wait(5)
            return messages_reply() if request.url.path.endswith("/messages") else chat_reply()
        finally:
            with lock:
                in_flight -= 1

    with model_client(handler, max_total_in_flight=cap) as client:
        tiers = ["fast", "reader", "review", "writer"]
        clients = [
            client.for_tier(ModelConfig.for_research_tier(tier), tier=tier) for tier in tiers
        ]

        def work(number):
            start.wait(timeout=5)
            return clients[number % 4].complete("research", MESSAGES, Budget(f"total-{number}"))

        with ThreadPoolExecutor(max_workers=count) as executor:
            futures = [executor.submit(work, number) for number in range(count)]
            try:
                assert saturated.wait(5)
            finally:
                release.set()
            for future in futures:
                future.result(timeout=5)
        assert peak == cap and calls == count and in_flight == 0
        assert client._coordinator._provider_in_flight["opencode-go"] == 0


def test_distinct_clients_share_account_slots_but_other_credentials_are_isolated(monkeypatch):
    entered, queued, release = Event(), Event(), Event()
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        return chat_reply()

    config = ModelConfig.for_research_tier("reader")
    with ExitStack() as stack:
        clients = [
            stack.enter_context(
                LLMClient(
                    config,
                    transport=httpx.MockTransport(handler),
                    api_key=key,
                    shared_account_coordinator=True,
                    max_total_in_flight=1,
                )
            )
            for key in (KEY, KEY, KEY + "-different")
        ]
        a, b, isolated = clients
        assert a._coordinator is b._coordinator
        assert isolated._coordinator is not a._coordinator
        acquire = a._coordinator._acquire

        def observe(semaphore, budget, metadata):
            if budget.card_id == "blocked" and isinstance(semaphore, harness._ProviderSlots):
                queued.set()
            return acquire(semaphore, budget, metadata)

        monkeypatch.setattr(a._coordinator, "_acquire", observe)
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(a.complete, "research", MESSAGES, Budget("first"))
            second = None
            try:
                assert entered.wait(5)
                second = executor.submit(b.complete, "research", MESSAGES, Budget("blocked"))
                assert queued.wait(5)
                isolated.complete("research", MESSAGES, Budget("isolated"))
                assert not second.done() and len(calls) == 2
            finally:
                release.set()
            first.result(timeout=5)
            assert second is not None
            second.result(timeout=5)
        keys = list(harness._ACCOUNT_COORDINATORS)
        assert len(keys) == 2
        assert all(provider == config.provider and len(digest) == 16 for provider, digest in keys)
        assert KEY not in repr(keys)
        assert all(KEY not in client.trace.to_jsonl() for client in clients)


def test_account_sharing_defaults_live_and_offline(monkeypatch):
    config = ModelConfig.for_research_tier("reader")
    with (
        model_client(lambda _: chat_reply()) as first,
        model_client(lambda _: chat_reply()) as second,
    ):
        assert first._coordinator is not second._coordinator
    original = httpx.Client
    monkeypatch.setattr(
        harness.httpx,
        "Client",
        lambda **kwargs: original(
            transport=httpx.MockTransport(lambda _: chat_reply()), trust_env=False
        ),
    )
    with ExitStack() as stack:
        a = stack.enter_context(LLMClient(config, api_key=KEY))
        b = stack.enter_context(LLMClient(config, api_key=KEY))
        separate = stack.enter_context(
            LLMClient(config, api_key=KEY, shared_account_coordinator=False)
        )
        assert a._coordinator is b._coordinator
        assert separate._coordinator is not a._coordinator
    with original(transport=httpx.MockTransport(lambda _: chat_reply())) as transport:
        with (
            LLMClient(config, api_key=KEY, client=transport) as a,
            LLMClient(config, api_key=KEY, client=transport) as b,
        ):
            assert a._coordinator is not b._coordinator


def test_shared_account_429_state_and_credential_isolation(monkeypatch):
    monkeypatch.setattr(harness.time, "monotonic", lambda: 100.0)
    sleeps = []
    monkeypatch.setattr(harness.time, "sleep", sleeps.append)
    config = ModelConfig.for_research_tier("reader")
    with ExitStack() as stack:
        limited = stack.enter_context(
            model_client(
                lambda _: httpx.Response(429, headers={"Retry-After": "4"}),
                shared_account_coordinator=True,
            )
        )
        same = stack.enter_context(
            model_client(lambda _: chat_reply(), shared_account_coordinator=True)
        )
        other = stack.enter_context(
            LLMClient(
                config,
                api_key=KEY + "-other",
                transport=httpx.MockTransport(lambda _: chat_reply()),
                shared_account_coordinator=True,
            )
        )
        with pytest.raises(ModelRateLimited):
            limited.complete("research", MESSAGES, Budget("limited"), retry_rate_limit=False)
        other.complete("research", MESSAGES, Budget("isolated"))
        assert sleeps == []
        same.complete("research", MESSAGES, Budget("same"))
        assert sleeps == [4]
        assert same.trace.records[-1]["cooldown_waited_seconds"] == 4


@pytest.mark.parametrize(
    "delay,model_waits,provider_waits",
    [(None, [2, 4, 8], [0, 2, 4]), (9, [9, 9, 9], [0, 9, 9]), (99, [45, 45, 45], [0, 45, 45])],
)
def test_adaptive_429_backoff_and_success_recovery(monkeypatch, delay, model_waits, provider_waits):
    monkeypatch.setattr(harness.time, "monotonic", lambda: 100.0)
    coordinator = harness._ModelRateCoordinator(max_total_in_flight=8)
    key = ("opencode-go", "glm-5.3")
    for index in range(3):
        coordinator.rate_limited(key, delay)
        assert coordinator._cooldown(key)[1] == model_waits[index]
        assert coordinator._provider_cooldown(key[0])[1] == provider_waits[index]
        assert coordinator.provider_effective_limit(key[0]) == [8, 4, 2][index]
    for expected in range(3, 9):
        coordinator.succeeded(key)
        assert coordinator.provider_effective_limit(key[0]) == expected
    assert coordinator._model_429_streak[key] == coordinator._provider_429_streak[key[0]] == 0
    coordinator.rate_limited(key, None)
    assert coordinator._model_429_streak[key] == coordinator._provider_429_streak[key[0]] == 1


def test_sustained_429_blocks_other_models_and_throttles_requests(monkeypatch):
    now, sleeps, requests = [100.0], [], []
    monkeypatch.setattr(harness.time, "monotonic", lambda: now[0])

    def sleep(delay):
        sleeps.append(delay)
        now[0] += delay

    monkeypatch.setattr(harness.time, "sleep", sleep)

    def handler(request):
        requests.append(request)
        return httpx.Response(429) if len(requests) <= 2 else chat_reply()

    with model_client(handler) as client:
        for _ in range(2):
            with pytest.raises(ModelRateLimited):
                client.complete(
                    "research",
                    MESSAGES,
                    Budget("limited", clock=lambda: now[0]),
                    retry_rate_limit=False,
                )
        assert sleeps == [2]
        assert client._coordinator.provider_effective_limit("opencode-go") == 4
        other = client.for_tier(ModelConfig.for_research_tier("fast"), tier="fast")
        other.complete("research", MESSAGES, Budget("other", clock=lambda: now[0]))
        assert sleeps == [2, 2]
        assert client.trace.records[-1]["cooldown_waited_seconds"] == 2
        assert client._coordinator.provider_effective_limit("opencode-go") == 5
        for _ in range(3):
            other.complete("research", MESSAGES, Budget("recover", clock=lambda: now[0]))
        assert client._coordinator.provider_effective_limit("opencode-go") == 8


@pytest.mark.parametrize("timing", ["wall", "active"])
@pytest.mark.parametrize("waiting", ["pool", "total", "cooldown", "retry"])
def test_waiting_45_seconds_preserves_full_30_second_http_budget(monkeypatch, timing, waiting):
    now, requests = [100.0], []
    monkeypatch.setattr(harness.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(harness.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    budget = Budget(
        "short-card", max_seconds=30, global_deadline=700, clock=lambda: now[0], timing=timing
    )

    def handler(request):
        requests.append(request)
        assert request.extensions["timeout"]["read"] == 30
        if waiting == "retry" and len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "45"})
        now[0] += 5
        return chat_reply()

    with model_client(handler) as client:
        coordinator = client._coordinator
        if waiting == "pool":

            class SlowSemaphore:
                released = False

                def acquire(self, *, timeout):
                    assert timeout == 600
                    now[0] += 45
                    return True

                def release(self):
                    self.released = True

            semaphore = SlowSemaphore()
            coordinator._semaphores[(client.config.provider, "reader_review")] = semaphore
        elif waiting == "total":
            acquire = harness._ProviderSlots.acquire

            def delayed_acquire(self, *, timeout):
                assert timeout == 600
                now[0] += 45
                return acquire(self, timeout=timeout)

            monkeypatch.setattr(harness._ProviderSlots, "acquire", delayed_acquire)
        elif waiting == "cooldown":
            coordinator.rate_limited((client.config.provider, client.config.model), 45)
        with budget.processing():
            client.complete("research", MESSAGES, budget)
            assert budget.wait_seconds == 45
            assert budget.used["seconds"] == 5
            assert budget.remaining_seconds == 25
        assert budget.used["seconds"] == 5
        field = (
            "queue_waited_seconds" if waiting in {"pool", "total"} else "cooldown_waited_seconds"
        )
        assert sum(record.get(field, 0) for record in client.trace.records) == 45
        assert len(requests) == (2 if waiting == "retry" else 1)
        if waiting == "pool":
            assert semaphore.released


@pytest.mark.parametrize("waiting", ["pool", "cooldown", "retry"])
def test_waiting_still_enforces_true_global_deadline(monkeypatch, waiting):
    now, requests = [0.0], []
    monkeypatch.setattr(harness.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(harness.time, "sleep", lambda _: now.__setitem__(0, 600.0))
    budget = Budget("global", max_seconds=30, global_deadline=600, clock=lambda: now[0])

    def handler(request):
        requests.append(request)
        return httpx.Response(429, headers={"Retry-After": "45"})

    with model_client(handler) as client:
        if waiting == "pool":

            class ExpiredSemaphore:
                releases = 0

                def acquire(self, *, timeout):
                    assert timeout == 600
                    now[0] = 600
                    return True

                def release(self):
                    self.releases += 1

            semaphore = ExpiredSemaphore()
            client._coordinator._semaphores[(client.config.provider, "reader_review")] = semaphore
        elif waiting == "cooldown":
            client._coordinator.rate_limited((client.config.provider, client.config.model), 45)
        with pytest.raises(BudgetExceeded) as error:
            client.complete("research", MESSAGES, budget)
        assert error.value.resource == "seconds"
        assert budget.global_remaining_seconds == 0
        assert budget.used["seconds"] == 0
        assert len(requests) == (1 if waiting == "retry" else 0)
        assert client.trace.records[-1]["status"] == "budget_exceeded"
        if waiting == "pool":
            assert semaphore.releases == 1


@pytest.mark.parametrize("timing", ["wall", "active"])
def test_nested_wait_context_counts_once_and_active_intervals_exclude_only_overlap(timing):
    now = [0.0]
    budget = Budget("nested", max_seconds=30, timing=timing, clock=lambda: now[0])
    with budget.waiting_for_slot():
        now[0] = 10
        with budget.processing():
            with budget.waiting_for_slot():
                now[0] = 20
                assert budget.wait_seconds == 20
                assert budget.used["seconds"] == 0
            now[0] = 25
        now[0] = 30
    assert budget.wait_seconds == 30
    assert budget.used["seconds"] == 0
    now[0] = 40
    with budget.processing():
        now[0] = 45
        with budget.processing(), budget.waiting_for_slot():
            now[0] = 50
        now[0] = 55
    assert budget.wait_seconds == 35
    assert budget.used["seconds"] == (20 if timing == "wall" else 10)


def test_wait_remaining_uses_global_deadline_callable_before_local_budget():
    now = [0.0]
    budget = Budget(
        "headroom",
        max_seconds=30,
        global_deadline=2,
        deadline_remaining=lambda: 600 - now[0],
        clock=lambda: now[0],
    )
    with budget.waiting_for_slot():
        now[0] = 45
        assert budget.wait_remaining_seconds == 555
        assert budget.remaining_seconds == 30
    budget.deadline_remaining = None
    assert budget.wait_remaining_seconds == 0
    budget.global_deadline = None
    assert budget.wait_remaining_seconds == 30


@pytest.mark.parametrize(
    "entry",
    [
        "complete",
        "client",
        "borrowed",
        "budget",
        "structured",
        "tools",
        "module_structured",
        "module_tools",
    ],
)
def test_preset_cancellation_prevents_http_across_all_entry_points(entry):
    event = Event()
    event.set()
    budget = Budget("cancelled", cancel_event=event if entry == "budget" else None)
    config = ModelConfig.for_research_tier("writer")
    options = {"cancel_event": event} if entry in {"client", "borrowed"} else {}
    with model_client(
        lambda _: pytest.fail("Cancelled operations must not issue HTTP"), config, **options
    ) as client:
        agent = AgentHarness(client)
        with pytest.raises(HarnessCancelled, match="^Model operation cancelled$"):
            if entry in {"client", "budget"}:
                client.complete("research", MESSAGES, budget)
            elif entry == "borrowed":
                borrowed = client.for_tier(config, tier="writer")
                assert borrowed.cancel_event is event
                borrowed.complete("research", MESSAGES, budget)
            elif entry == "complete":
                client.complete("research", MESSAGES, budget, cancel_event=event)
            elif entry == "structured":
                agent.run_structured("research", "task", "data", Answer, budget, cancel_event=event)
            elif entry == "tools":
                agent.run_tool_loop(
                    "research",
                    "task",
                    "data",
                    ToolRegistry(),
                    Answer,
                    budget,
                    2,
                    cancel_event=event,
                )
            elif entry == "module_structured":
                harness.run_structured(
                    "research", "task", "data", Answer, budget, client=client, cancel_event=event
                )
            else:
                harness.run_tool_loop(
                    "research",
                    "task",
                    "data",
                    ToolRegistry(),
                    Answer,
                    budget,
                    2,
                    client=client,
                    cancel_event=event,
                )
        assert_no_fallback(client.trace.records)
        assert client.trace.records == []
    assert LLMClient._fallback_reason(HarnessCancelled(), budget, global_remaining=600) is None


@pytest.mark.parametrize("method", ["check", "before_llm", "before_tool"])
def test_budget_cancellation_has_priority_over_all_exhausted_resources(method):
    event = Event()
    event.set()
    budget = Budget("cancelled", cancel_event=event, global_deadline=-1)
    budget.tokens = budget.max_tokens + 1
    with pytest.raises(HarnessCancelled):
        getattr(budget, method)()
    assert budget.tool_calls == 0


class ObservedCancellation(Event):
    def __init__(self):
        super().__init__()
        self.waiting = Event()

    def wait(self, timeout=None):
        self.waiting.set()
        return super().wait(timeout)


@pytest.mark.parametrize("waiting", ["retry", "model", "provider"])
def test_cancel_during_cooldown_is_immediate_traced_and_never_falls_back(waiting):
    event, requests = ObservedCancellation(), []
    config = ModelConfig.for_research_tier("reader" if waiting == "retry" else "writer")

    def handler(request):
        requests.append(request)
        return httpx.Response(429, headers={"Retry-After": "45"})

    with model_client(handler, config) as client:
        key = (config.provider, config.model)
        if waiting == "model":
            client._coordinator.rate_limited(key, 45)
        elif waiting == "provider":
            client._coordinator.rate_limited((config.provider, "glm-5.3"), 45)
            client._coordinator.rate_limited((config.provider, "deepseek-v4-pro"), 45)
        budget = Budget("cancel-wait", max_seconds=30, global_deadline=time.monotonic() + 600)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                client.complete, "research", MESSAGES, budget, cancel_event=event
            )
            try:
                assert event.waiting.wait(5)
                started = time.perf_counter()
                event.set()
                with pytest.raises(HarnessCancelled):
                    future.result(timeout=0.3)
                assert time.perf_counter() - started < 0.3
            finally:
                event.set()
        assert len(requests) == (1 if waiting == "retry" else 0)
        assert len(client.trace.records) == 1
        assert client.trace.records[0]["status"] == "cancelled"
        assert_no_fallback(client.trace.records)
        assert budget.wait_seconds < 1
        assert client._coordinator._provider_in_flight.get(config.provider, 0) == 0


@pytest.mark.parametrize("source", ["budget", "client", "call"])
def test_all_bound_cancellation_events_remain_effective_during_wait(source):
    events = {name: ObservedCancellation() for name in ("budget", "client", "call")}
    with model_client(
        lambda _: pytest.fail("No HTTP during cooldown"), cancel_event=events["client"]
    ) as client:
        client._coordinator.rate_limited((client.config.provider, client.config.model), 45)
        budget = Budget("multiple", cancel_event=events["budget"])
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                client.complete, "research", MESSAGES, budget, cancel_event=events["call"]
            )
            try:
                assert events["budget"].waiting.wait(5)
                started = time.perf_counter()
                events[source].set()
                with pytest.raises(HarnessCancelled):
                    future.result(timeout=0.3)
                assert time.perf_counter() - started < 0.3
            finally:
                for event in events.values():
                    event.set()
        assert client.trace.records[-1]["status"] == "cancelled"


@pytest.mark.parametrize("slot", ["pool", "total"])
def test_cancel_in_slot_queue_is_immediate_and_releases_held_slots(monkeypatch, slot):
    entered, queued, release, cancellation = Event(), Event(), Event(), Event()
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        return chat_reply()

    options = {"max_concurrent_per_model": 1} if slot == "pool" else {"max_total_in_flight": 1}
    with model_client(handler, **options) as client:
        acquire = client._coordinator._acquire

        def observe(semaphore, budget, metadata):
            if budget.card_id == "blocked" and (
                isinstance(semaphore, harness._ProviderSlots) == (slot == "total")
            ):
                queued.set()
            return acquire(semaphore, budget, metadata)

        monkeypatch.setattr(client._coordinator, "_acquire", observe)
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(client.complete, "research", MESSAGES, Budget("first"))
            try:
                assert entered.wait(5)
                blocked = executor.submit(
                    client.complete,
                    "research",
                    MESSAGES,
                    Budget("blocked"),
                    cancel_event=cancellation,
                )
                assert queued.wait(5)
                started = time.perf_counter()
                cancellation.set()
                with pytest.raises(HarnessCancelled):
                    blocked.result(timeout=0.3)
                assert time.perf_counter() - started < 0.3
                assert len(calls) == 1
            finally:
                cancellation.set()
                release.set()
            first.result(timeout=5)
        blocked_trace = next(
            record for record in client.trace.records if record["card_id"] == "blocked"
        )
        assert blocked_trace["status"] == "cancelled"
        assert_no_fallback([blocked_trace])
        semaphore = next(iter(client._coordinator._semaphores.values()))
        cap = 1 if slot == "pool" else 5
        for _ in range(cap):
            assert semaphore.acquire(timeout=0)
        assert not semaphore.acquire(timeout=0)
        for _ in range(cap):
            semaphore.release()
        assert client._coordinator._provider_in_flight[client.config.provider] == 0
        client.complete("research", MESSAGES, Budget("after"))
        assert len(calls) == 2


def test_interruptible_queue_without_global_deadline_still_times_out(monkeypatch):
    cancellation = Event()
    semaphore = BoundedSemaphore(1)
    assert semaphore.acquire(timeout=0)
    with model_client(
        lambda _: pytest.fail("Queue must expire"), max_concurrent_per_model=1
    ) as client:
        client._coordinator._semaphores[(client.config.provider, client.config.model)] = semaphore
        started = time.perf_counter()
        with pytest.raises(BudgetExceeded) as error:
            client.complete(
                "research", MESSAGES, Budget("local", max_seconds=0.05), cancel_event=cancellation
            )
        assert error.value.resource == "seconds"
        assert time.perf_counter() - started < 0.3
        semaphore.release()
        assert semaphore.acquire(timeout=0)
        semaphore.release()


@pytest.mark.parametrize("failure", ["timeout", "truncated"])
def test_independent_fallback_inherits_all_cancellation_events(failure):
    now, requests = [0.0], []
    event, secondary = ObservedCancellation(), Event()
    config = ModelConfig.for_research_tier("writer")

    def handler(request):
        requests.append(request)
        now[0] = 85
        if failure == "timeout":
            raise httpx.ReadTimeout("primary", request=request)
        return truncated_reply(config.resolved_protocol, model=config.model)

    budget = Budget(
        "fallback-cancel",
        max_seconds=85,
        global_deadline=600,
        clock=lambda: now[0],
        cancel_event=event,
    )
    with model_client(handler, config, cancel_event=secondary) as client:
        client._coordinator.rate_limited((config.provider, config.fallback_model), 45)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(client.complete, "research", MESSAGES, budget)
            try:
                assert event.waiting.wait(5)
                secondary.set()
                with pytest.raises(HarnessCancelled):
                    future.result(timeout=0.3)
            finally:
                event.set()
                secondary.set()
        assert len(requests) == 1
        assert client.trace.records[-1]["status"] == "cancelled"
        assert client.trace.records[-1]["fallback_used"] is True


def test_adaptive_provider_limit_enforces_reduced_concurrency(monkeypatch):
    monkeypatch.setattr(harness.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(harness.time, "sleep", lambda _: None)
    batch, lock = Barrier(2), Lock()
    active = peak = 0

    def handler(request):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            batch.wait(timeout=5)
            return httpx.Response(503)
        finally:
            with lock:
                active -= 1

    with model_client(handler, max_total_in_flight=4) as client:
        key = (client.config.provider, client.config.model)
        client._coordinator.rate_limited(key, 2)
        client._coordinator.rate_limited(key, 2)
        assert client._coordinator.provider_effective_limit(key[0]) == 2

        def work(number):
            with pytest.raises(HarnessError):
                client.complete("research", MESSAGES, Budget(str(number)))

        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(work, range(4)))
        assert peak == 2 and active == 0


@pytest.mark.parametrize("waiting", ["queue", "cooldown"])
def test_standalone_wait_overshoot_cannot_bypass_local_wait_timeout(monkeypatch, waiting):
    now = [100.0]
    monkeypatch.setattr(harness.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(harness.time, "sleep", lambda _: now.__setitem__(0, 145.0))
    budget = Budget("overshoot", max_seconds=30, clock=lambda: now[0])
    with model_client(lambda _: pytest.fail("Expired wait must prevent HTTP")) as client:

        class LateSemaphore:
            releases = 0

            def acquire(self, *, timeout):
                assert timeout == 30
                now[0] = 145
                return True

            def release(self):
                self.releases += 1

        semaphore = LateSemaphore()
        if waiting == "queue":
            client._coordinator._semaphores[(client.config.provider, "reader_review")] = semaphore
        else:
            client._coordinator.rate_limited((client.config.provider, client.config.model), 2)
        with pytest.raises(BudgetExceeded) as error:
            client.complete("research", MESSAGES, budget)
        assert error.value.resource == "seconds"
        assert budget.wait_seconds == 45
        assert budget.used["seconds"] == 0
        assert semaphore.releases == (1 if waiting == "queue" else 0)
        assert client.trace.records[-1]["status"] == "budget_exceeded"


def test_extremely_large_retry_after_is_safely_capped(monkeypatch):
    monkeypatch.setattr(harness.time, "monotonic", lambda: 100.0)
    coordinator = harness._ModelRateCoordinator()
    key = ("opencode-go", "glm-5.3")
    coordinator.rate_limited(key, 10**1000)
    coordinator.rate_limited(key, 10**1000)
    assert coordinator._cooldown(key)[1] == 45
    assert coordinator._provider_cooldown(key[0])[1] == 45


@pytest.mark.parametrize("timing", ["wall", "active"])
def test_independent_fallback_wait_is_excluded_from_parent_card_budget(monkeypatch, timing):
    now, requests = [0.0], []
    monkeypatch.setattr(harness.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(harness.time, "sleep", lambda wait: now.__setitem__(0, now[0] + wait))
    config = ModelConfig.for_research_tier("writer")
    budget = Budget(
        "fallback-wait", max_seconds=85, global_deadline=600, timing=timing, clock=lambda: now[0]
    )

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            now[0] = 85
            client._coordinator.rate_limited((config.provider, config.fallback_model), 45)
            raise httpx.ReadTimeout("primary", request=request)
        assert request.extensions["timeout"]["read"] == 150
        now[0] += 5
        return chat_reply()

    with model_client(handler, config) as client, budget.processing():
        response = client.complete("research", MESSAGES, budget)
        assert response.fallback_used
        assert len(requests) == 2
        assert budget.wait_seconds == 45
        assert budget.used["seconds"] == 90
        assert client.trace.records[-1]["cooldown_waited_seconds"] == 45
        budget.check()
