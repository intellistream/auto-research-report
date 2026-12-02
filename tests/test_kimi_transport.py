"""Kimi transport checks use offline responses, including continued reasoning turns."""

import json
from dataclasses import replace

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, Field

from sage_vllm_daily.agents import (
    AgentHarness,
    Budget,
    HarnessError,
    LLMClient,
    RoleConfig,
    ToolRegistry,
)
from sage_vllm_daily.config import ModelConfig

KEY = "kimi-offline-credential"
REASONING = "private reasoning preserved only in model context"
KIMI = replace(
    ModelConfig.for_report("opencode-go"),
    model="kimi-k3.1-pro",
    thinking=True,
    reasoning_effort="max",
    max_tokens=16384,
    timeout_seconds=240,
)


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: int = Field(strict=True)


def reply(content='{"answer": 7}', *, reasoning=REASONING, calls=None, finish="stop"):
    message = {"role": "assistant", "content": content, "reasoning_content": reasoning}
    if calls is not None:
        message["tool_calls"] = calls
    return httpx.Response(
        200,
        json={
            "model": KIMI.model,
            "choices": [{"message": message, "finish_reason": finish}],
            "usage": {
                "prompt_tokens": 101,
                "completion_tokens": 72,
                "total_tokens": 173,
                "opencode": {
                    "billing_source": "go",
                    "allowance": 0.002,
                    "tokens": {"reasoning": 60},
                },
            },
        },
    )


def client_for(handler, config=KIMI, **kwargs):
    return LLMClient(config, transport=httpx.MockTransport(handler), api_key=KEY, **kwargs)


@pytest.mark.parametrize(
    "effort,thinking,expected",
    [
        ("max", True, "max"),
        ("high", True, "high"),
        (None, True, "high"),
        (None, False, "high"),
    ],
)
def test_kimi_sampling_and_actual_usage(effort, thinking, expected):
    def handler(request):
        payload = json.loads(request.content)
        assert payload["model"] == "kimi-k3.1-pro"
        assert payload["reasoning_effort"] == expected
        assert payload["max_tokens"] == 16384
        assert {"temperature", "top_p", "chat_template_kwargs", "thinking"}.isdisjoint(payload)
        assert request.headers["Authorization"] == "Bearer " + KEY
        assert request.headers["x-opencode-session"]
        assert request.extensions["timeout"]["read"] == 240
        return reply()

    config = replace(KIMI, reasoning_effort=effort, thinking=thinking)
    with client_for(handler, config) as client:
        budget = Budget("kimi", max_tokens=32768, max_seconds=300)
        result = AgentHarness(client).run_structured("review", "Check", "evidence", Answer, budget)
        assert result.answer == 7
        record = client.trace.records[0]
        assert record["reasoning_effort"] == expected
        assert (record["prompt_tokens"], record["completion_tokens"], record["tokens"]) == (
            101,
            72,
            173,
        )
        assert record["usage_estimated"] is False
        assert record["reasoning_tokens"] == 60
        assert record["billing_source"] == "go"
        assert record["go_allowance_usd"] == 0.002
        assert budget.tokens == 173
        assert REASONING not in client.trace.to_jsonl()
        assert KEY not in client.trace.to_jsonl()


@pytest.mark.parametrize("effort", ["none", "low", "medium", "xhigh", "", 1])
def test_kimi_rejects_other_reasoning_efforts(effort):
    with pytest.raises(ValueError, match="high or max"):
        client_for(
            lambda _: pytest.fail("Unexpected HTTP request"), replace(KIMI, reasoning_effort=effort)
        )


def test_go_roles_cannot_switch_to_another_model():
    with client_for(
        lambda _: pytest.fail("Unexpected HTTP request"),
        roles={"review": RoleConfig(model="claude-opus-5-5")},
    ) as client:
        with pytest.raises(ValueError, match="configured paid model"):
            client.complete("review", [], Budget("fixed"))
        assert client.trace.records == []


def test_kimi_keeps_reasoning_for_multiple_native_tool_turns():
    calls = []
    registry = ToolRegistry()
    registry.register(
        "lookup",
        {"type": "object", "properties": {}, "additionalProperties": False},
        lambda: "verified source evidence",
        (),
    )

    def handler(request):
        payload = json.loads(request.content)
        calls.append(payload)
        if len(calls) > 1:
            assistant_messages = [m for m in payload["messages"] if m["role"] == "assistant"]
            assert [m["reasoning_content"] for m in assistant_messages] == [
                REASONING + str(i) for i in range(1, len(calls))
            ]
            assert all(m["tool_calls"] for m in assistant_messages)
            assert payload["messages"][-1]["role"] == "tool"
        if len(calls) <= 2:
            tool = {
                "id": f"lookup-{len(calls)}",
                "type": "function",
                "function": {"name": "lookup", "arguments": "{}"},
            }
            return reply(
                None, reasoning=REASONING + str(len(calls)), calls=[tool], finish="tool_calls"
            )
        return reply()

    with client_for(handler) as client:
        budget = Budget("tools")
        result = AgentHarness(client).run_tool_loop(
            "research",
            "Research",
            "evidence",
            registry,
            Answer,
            budget,
            3,
        )
        assert result.answer == 7
        assert (len(calls), budget.tool_calls, budget.tokens) == (3, 2, 519)
        assert REASONING not in client.trace.to_jsonl()


@pytest.mark.parametrize("invalid", ["not JSON", '{"answer": "invalid"}'])
@pytest.mark.parametrize("tool_loop", [False, True])
def test_kimi_keeps_reasoning_for_json_and_schema_retries(invalid, tool_loop):
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            return reply(invalid)
        assistant = payload["messages"][-2]
        assert assistant == {
            "role": "assistant",
            "content": invalid,
            "reasoning_content": REASONING,
        }
        assert payload["messages"][-1]["role"] == "user"
        return reply()

    with client_for(handler) as client:
        harness = AgentHarness(client)
        budget = Budget("retry")
        if tool_loop:
            result = harness.run_tool_loop(
                "review",
                "Review",
                "evidence",
                ToolRegistry(),
                Answer,
                budget,
                2,
            )
        else:
            result = harness.run_structured("review", "Review", "evidence", Answer, budget)
        assert result.answer == 7
        assert len(requests) == 2
        assert budget.tokens == 346
        assert REASONING not in client.trace.to_jsonl()
        assert invalid not in client.trace.to_jsonl()


@pytest.mark.parametrize("tool_loop", [False, True])
def test_kimi_output_truncation_is_rejected_without_a_schema_retry(tool_loop):
    requests = []

    def handler(request):
        requests.append(request)
        return reply('{"answer": 7}', finish="length")

    with client_for(handler) as client:
        harness = AgentHarness(client, max_retries=3)
        budget = Budget("truncated")
        with pytest.raises(HarnessError, match="generation limit reached"):
            if tool_loop:
                harness.run_tool_loop(
                    "review", "Review", "source", ToolRegistry(), Answer, budget, 4
                )
            else:
                harness.run_structured("review", "Review", "source", Answer, budget)
        assert len(requests) == 1
        assert client.trace.records[0]["status"] == "output_truncated"
        assert budget.tokens == 173


def test_kimi_reasoning_cannot_leak_credentials():
    with client_for(lambda _: reply(reasoning="sensitive " + KEY)) as client:
        with pytest.raises(HarnessError, match="contains a credential"):
            client.complete("research", [], Budget("secret"))
        assert KEY not in client.trace.to_jsonl()
        assert "sensitive" not in client.trace.to_jsonl()


@pytest.mark.parametrize(
    "provider,model",
    [
        ("opencode-go", "deepseek-v4.1-flash"),
        ("longcat", "LongCat-2.5"),
        ("sage", "Qwen/Qwen3.5-35B-A3B"),
    ],
)
def test_other_providers_keep_sampling_and_do_not_replay_reasoning(provider, model):
    config = replace(KIMI, provider=provider, model=model, reasoning_effort=None, thinking=False)
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert payload["temperature"] == (0.7 if provider == "longcat" else 0)
        assert payload["top_p"] == 0.8
        if provider == "opencode-go":
            assert payload["reasoning_effort"] == "none"
        elif provider == "longcat":
            assert payload["thinking"] == {"type": "disabled"}
        else:
            assert payload["chat_template_kwargs"] == {"enable_thinking": False}
        assert all("reasoning_content" not in message for message in payload["messages"])
        return reply("not JSON" if len(requests) == 1 else '{"answer": 7}')

    with client_for(handler, config) as client:
        assert (
            AgentHarness(client)
            .run_structured("review", "Review", "source", Answer, Budget("other"))
            .answer
            == 7
        )
    assert len(requests) == 2


def test_report_default_remains_flash():
    config = ModelConfig.for_report("opencode-go")
    assert config.model == "deepseek-v4.1-flash"
    assert config.thinking is False
    assert config.reasoning_effort is None
