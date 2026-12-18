"""Offline transport contracts for the optional daily-only 9470 primary."""

import importlib.util
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, replace
from pathlib import Path

import httpx
import pytest

from sage_vllm_daily.agents.harness import (
    Budget,
    BudgetExceeded,
    HarnessError,
    LLMClient,
    RoleConfig,
)
from sage_vllm_daily.config import BACKENDS, ModelConfig, ResearchStagePolicy
from sage_vllm_daily.daily_report.flash_provider import (
    GENNOVA_BASE_URL,
    GENNOVA_MODEL,
    Gennova9470Config,
)
from sage_vllm_daily.daily_report.model_setup import report_generator

PRIMARY_KEY = "offline-9470-only-credential"
GO_KEY = "offline-opencode-only-credential"
CONFIG = ModelConfig.for_report("opencode-go")
MESSAGES = [{"role": "user", "content": "Return a JSON object with answer=1."}]


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("GENNOVA_9470_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("OPENCODE_GO_API_KEY", GO_KEY)


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("GENNOVA_9470_ENABLED", "enabled")
    monkeypatch.setenv("GENNOVA_9470_API_KEY", PRIMARY_KEY)


def reply():
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": '{"answer":1}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
        },
    )


def complete(client, card_id="daily-fixture", **kwargs):
    return client.complete("research", MESSAGES, Budget(card_id), **kwargs)


@pytest.mark.parametrize("switch,key", [(False, False), (False, True), (True, False)])
def test_missing_opt_in_or_key_is_exact_legacy_opencode(monkeypatch, switch, key):
    if switch:
        monkeypatch.setenv("GENNOVA_9470_ENABLED", "enabled")
    if key:
        monkeypatch.setenv("GENNOVA_9470_API_KEY", PRIMARY_KEY)
    requests = []

    def handler(request):
        requests.append(request)
        assert str(request.url) == BACKENDS["opencode-go"] + "/chat/completions"
        assert request.headers["Authorization"] == "Bearer " + GO_KEY
        body = json.loads(request.content)
        assert body["model"] == "deepseek-v4.1-flash"
        assert body["response_format"] == {"type": "json_object"}
        assert body["reasoning_effort"] == "none"
        return reply()

    before = asdict(CONFIG)
    with LLMClient(
        CONFIG,
        transport=httpx.MockTransport(handler),
        roles={"research": RoleConfig(json_object=True)},
    ) as client:
        complete(client)
        assert len(requests) == 1
        assert "provider" not in client.trace.records[0]
        assert client.trace.records[0]["model"] == "deepseek-v4.1-flash"
        assert client._daily_flash is None
    assert asdict(CONFIG) == before


def test_primary_protocol_and_real_standard_usage(enabled, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:18080")
    requests = []

    def handler(request):
        requests.append(request)
        body = json.loads(request.content)
        assert str(request.url) == GENNOVA_BASE_URL + "/chat/completions"
        assert body["model"] == GENNOVA_MODEL
        assert body["max_tokens"] == 8192
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        assert "response_format" not in body
        assert "tool_choice" not in body
        assert "reasoning_effort" not in body
        assert "x-opencode-session" not in request.headers
        assert request.headers["User-Agent"] == "SAGE-VLLM-DailyReport/1.0"
        assert request.headers["Authorization"] == "Bearer " + PRIMARY_KEY
        return reply()

    with LLMClient(
        replace(CONFIG, max_tokens=16384, proxy="http://127.0.0.1:18080"),
        transport=httpx.MockTransport(handler),
        roles={"research": RoleConfig(json_object=True, max_tokens=32768)},
    ) as client:
        result = complete(client)
        assert result.message["content"] == '{"answer":1}'
        assert client._daily_flash.primary.config.proxy is None
        record = client.trace.records[result.trace_index]
        assert record["provider"] == "gennova_9470"
        assert record["model"] == GENNOVA_MODEL
        assert record["fallback_used"] is False
        assert record["fallback_reason"] is None
        assert record["tokens"] == 13
        assert record["prompt_tokens"] == 10
        assert record["completion_tokens"] == 3
        assert record["usage_estimated"] is False
        assert "usage_unknown" not in record
        assert "billing_source" not in record
        assert "go_allowance_usd" not in record
        assert PRIMARY_KEY not in client.trace.to_jsonl()
        assert GO_KEY not in client.trace.to_jsonl()
        assert len(requests) == 1


def test_primary_tools_are_auto_not_object_forced(enabled):
    tool = {"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}

    def handler(request):
        body = json.loads(request.content)
        assert body["tools"] == [tool]
        assert body["tool_choice"] == "auto"
        assert "response_format" not in body
        return reply()

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        complete(client, tools=[tool])


@pytest.mark.parametrize("top_p", [0.25, 0.8, 1.0])
@pytest.mark.parametrize("fallback", [False, True])
def test_primary_omits_top_p_and_fallback_keeps_original_value(enabled, top_p, fallback):
    requests = []

    def handler(request):
        requests.append(request)
        body = json.loads(request.content)
        if request.url.host == "coder-9470.sage.org.ai":
            assert "top_p" not in body
            if fallback:
                return httpx.Response(429, json={"error": {"code": "concurrency_limit"}})
        else:
            assert request.url.host == "opencode.ai"
            assert body["top_p"] == top_p
        return reply()

    with LLMClient(
        CONFIG,
        transport=httpx.MockTransport(handler),
        roles={"research": RoleConfig(top_p=top_p)},
    ) as client:
        complete(client)
        assert len(requests) == (2 if fallback else 1)


@pytest.mark.parametrize("top_p", [0.25, 0.8, 1.0])
@pytest.mark.parametrize("route", ["opencode", "kimi", "topic", "research-flash", "research-kimi"])
def test_other_routes_preserve_their_existing_top_p_contract(enabled, monkeypatch, top_p, route):
    if route == "opencode":
        monkeypatch.setenv("GENNOVA_9470_ENABLED", "disabled")
    config = replace(CONFIG, model="kimi-k3.1-pro", thinking=True) if route == "kimi" else CONFIG
    stage = {"research-flash": "planning", "research-kimi": "reading"}.get(route)
    requests = []

    def handler(request):
        requests.append(request)
        assert request.url.host == "opencode.ai"
        body = json.loads(request.content)
        if route in {"kimi", "research-kimi"}:
            assert body["model"] == "kimi-k3.1-pro"
            assert "top_p" not in body  # Existing Kimi reasoning contract.
        else:
            assert body["model"] == "deepseek-v4.1-flash"
            assert body["top_p"] == top_p
        return reply()

    with LLMClient(
        config,
        transport=httpx.MockTransport(handler),
        roles={"research": RoleConfig(top_p=top_p)},
        research_stage_policy=ResearchStagePolicy() if stage else None,
    ) as client:
        complete(
            client,
            "topic-fixture" if route == "topic" else "daily-fixture",
            **({"research_stage": stage} if stage else {}),
        )
        assert len(requests) == 1


@pytest.mark.parametrize("model,allowed", [(CONFIG.model, True), ("unapproved-model", False)])
def test_pinned_role_model_maps_to_primary_without_permitting_other_models(enabled, model, allowed):
    with LLMClient(
        CONFIG,
        transport=httpx.MockTransport(lambda _: reply()),
        roles={"research": RoleConfig(model=model)},
    ) as client:
        if allowed:
            complete(client)
            assert client.trace.records[0]["model"] == GENNOVA_MODEL
        else:
            with pytest.raises(ValueError, match="configured paid model"):
                complete(client)
            assert client.trace.records == []


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 502, 503, 504])
def test_whitelisted_rejection_falls_back_and_preserves_go_billing(enabled, status):
    requests = []

    def handler(request):
        requests.append(request)
        body = json.loads(request.content)
        if request.url.host == "coder-9470.sage.org.ai":
            assert request.headers["Authorization"] == "Bearer " + PRIMARY_KEY
            return httpx.Response(status, json={"error": {"code": "concurrency_limit"}})
        assert request.url.host == "opencode.ai"
        assert request.headers["Authorization"] == "Bearer " + GO_KEY
        assert body["model"] == "deepseek-v4.1-flash"
        assert body["response_format"] == {"type": "json_object"}
        response = reply().json()
        response["usage"]["opencode"] = {"billing_source": "go", "allowance": 0.012}
        return httpx.Response(200, json=response)

    with LLMClient(
        CONFIG,
        transport=httpx.MockTransport(handler),
        roles={"research": RoleConfig(json_object=True)},
    ) as client:
        result = complete(client)
        assert len(requests) == 2
        assert [r["provider"] for r in client.trace.records] == [
            "gennova_9470",
            "opencode_fallback",
        ]
        record = client.trace.records[result.trace_index]
        assert record["fallback_used"] is True
        assert record["fallback_reason"] == f"http_{status}"
        assert record["billing_source"] == "go"
        assert record["go_allowance_usd"] == 0.012
        assert record["tokens"] == 13


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 502, 503, 504])
@pytest.mark.parametrize(
    "content,content_type",
    [
        pytest.param(
            b'{"choices":[{"message":{"content":"generated output"}}],"usage":{"total_tokens":13}',
            "application/json",
            id="truncated-json-with-generation",
        ),
        pytest.param(b'{"error":{"code":"unavailable"}', "text/plain", id="mislabeled-broken-json"),
        pytest.param(
            b'data: {"choices":[{"delta":{"content":"generated output"}}],"usage":{"total_tokens":13}}\n\n',
            "text/event-stream; charset=utf-8",
            id="sse-with-generation-and-usage",
        ),
        pytest.param(
            b'{"error":{"code":"unavailable"}}', "text/event-stream", id="json-looking-sse"
        ),
        pytest.param(b"", "text/event-stream", id="empty-sse"),
        pytest.param(b'[{"error":{"code":"unavailable"}}]', "application/json", id="json-array"),
        pytest.param(b'"Service Unavailable"', "application/json", id="json-string"),
        pytest.param(b"null", "application/json", id="json-null"),
        pytest.param(b"true", "application/json", id="json-boolean"),
        pytest.param(b"[" * 2000 + b"]" * 2000, "application/json", id="json-parser-depth-limit"),
        pytest.param(
            b'{"message":"generated output"}', "application/json", id="not-an-error-object"
        ),
        pytest.param(
            b'{"error":{"code":"unavailable"},"usage":{"total_tokens":13},"usage":{}}',
            "application/json",
            id="duplicate-key-hides-usage",
        ),
        pytest.param(
            b'{"error":{"code":"unavailable"},"usage":NaN}',
            "application/json",
            id="nonstandard-json-constant",
        ),
        pytest.param(
            b'{"error":{"code":"unavailable"},"response":{"content":"generated output"}}',
            "application/json",
            id="unrecognized-result-field",
        ),
        pytest.param(b"generated output", "text/plain", id="unknown-prose"),
        pytest.param(b"503 Service Unavailable", "application/json", id="invalid-json-media-type"),
        pytest.param(
            b'<html><body>generated output {"usage":13}</body></html>',
            "text/html",
            id="not-a-gateway-template",
        ),
        pytest.param(b'{"error":"invalid \xff"}', "application/json", id="invalid-utf8"),
    ],
)
def test_ambiguous_rejection_bodies_never_fallback_or_claim_no_usage(
    enabled,
    status,
    content,
    content_type,
):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.host == "coder-9470.sage.org.ai":
            return httpx.Response(status, content=content, headers={"Content-Type": content_type})
        return reply()

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HarnessError) as failure:
            complete(client)
        assert [request.url.host for request in requests] == ["coder-9470.sage.org.ai"]
        assert failure.value.delivery_state["usage"] == "unknown"
        assert failure.value.delivery_state["retry_safe"] is False
        assert len(client.trace.records) == 1
        record = client.trace.records[0]
        assert record["provider"] == "gennova_9470"
        assert record["usage_unknown"] is True
        assert record["delivery_state"]["usage"] == "unknown"
        assert record["fallback_used"] is False
        assert record["fallback_reason"] is None
        assert "billing_source" not in record
        assert "go_allowance_usd" not in record


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 502, 503, 504])
@pytest.mark.parametrize("form", ["empty", "json-error", "plain-gateway", "html-gateway"])
def test_confirmed_rejection_bodies_still_allow_whitelisted_fallback(enabled, status, form):
    requests = []
    phrase = {
        401: "Unauthorized",
        403: "Forbidden",
        404: "Not Found",
        429: "Too Many Requests",
        500: "Internal Server Error",
        502: "Bad Gateway",
        503: "Service Unavailable",
        504: "Gateway Time-out",
    }[status]

    def handler(request):
        requests.append(request)
        if request.url.host == "opencode.ai":
            return reply()
        if form == "empty":
            return httpx.Response(status)
        if form == "json-error":
            return httpx.Response(
                status,
                json={
                    "error": {"message": "temporarily rejected", "type": "request_error"},
                    "choices": [],
                    "output": None,
                    "usage": {},
                },
            )
        if form == "plain-gateway":
            return httpx.Response(status, text=f"{status} {phrase}")
        return httpx.Response(
            status,
            headers={"Content-Type": "text/html"},
            text=(
                f"<html>\r\n<head><title>{status} {phrase}</title></head>\r\n"
                f"<body>\r\n<center><h1>{status} {phrase}</h1></center>\r\n"
                "<hr><center>nginx/1.27.0</center>\r\n</body>\r\n</html>\r\n"
            ),
        )

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        complete(client)
        assert [request.url.host for request in requests] == [
            "coder-9470.sage.org.ai",
            "opencode.ai",
        ]
        primary, fallback = client.trace.records
        assert primary["delivery_state"]["usage"] == "none"
        assert primary["delivery_state"]["retry_safe"] is True
        assert "usage_unknown" not in primary
        assert fallback["provider"] == "opencode_fallback"
        assert fallback["fallback_reason"] == f"http_{status}"
        assert fallback["fallback_used"] is True


@pytest.mark.parametrize("kind", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
def test_confirmed_not_sent_connection_failure_can_fallback(enabled, kind):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.host == "coder-9470.sage.org.ai":
            raise kind("private exception text must not be copied", request=request)
        return reply()

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        complete(client)
        assert len(requests) == 2
        assert client.trace.records[0]["delivery_state"]["stage"] == "not_sent"
        assert client.trace.records[1]["fallback_reason"] == "connection_not_sent"
        assert "private exception text" not in client.trace.to_jsonl()


@pytest.mark.parametrize(
    "kind", [httpx.ReadTimeout, httpx.ReadError, httpx.WriteTimeout, httpx.RemoteProtocolError]
)
def test_ambiguous_sent_failures_are_never_sent_to_fallback(enabled, kind):
    requests = []

    def handler(request):
        requests.append(request)
        raise kind("ambiguous processing", request=request)

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HarnessError):
            complete(client)
        assert len(requests) == 1
        assert client.trace.records[0]["usage_unknown"] is True
        assert client.trace.records[0]["delivery_state"]["stage"] == "sent_or_unknown"
        assert "billing_source" not in client.trace.records[0]


def test_connect_error_after_wire_started_is_not_safe(enabled):
    requests = []

    def handler(request):
        requests.append(request)
        request.extensions["trace"]("http11.send_request_headers.started", {})
        raise httpx.ConnectError("not really pre-send anymore", request=request)

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HarnessError):
            complete(client)
        assert len(requests) == 1
        assert client.trace.records[0]["delivery_state"]["retry_safe"] is False


@pytest.mark.parametrize("status", [400, 408, 422, 501, 302])
def test_non_whitelisted_status_never_falls_back(enabled, status):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, headers={"Location": "https://opencode.ai"}, text="error")

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HarnessError):
            complete(client)
        assert len(requests) == 1


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize(
    "body", [{"choices": [{"message": {"content": "partial"}}]}, {"usage": {"total_tokens": 2}}]
)
def test_rejection_with_output_or_usage_is_not_safe_to_double_send(enabled, status, body):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, json=body)

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HarnessError):
            complete(client)
        assert len(requests) == 1
        assert client.trace.records[0]["usage_unknown"] is True


def test_missing_fallback_key_fails_honestly_after_primary_rejection(enabled, monkeypatch):
    monkeypatch.delenv("OPENCODE_GO_API_KEY")
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(429, json={"error": {"code": "quota_exhausted"}})

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HarnessError, match="fallback key is missing"):
            complete(client)
        assert len(requests) == 1
        assert all("billing_source" not in record for record in client.trace.records)


def test_primary_can_succeed_without_an_opencode_key(enabled, monkeypatch):
    monkeypatch.delenv("OPENCODE_GO_API_KEY")
    with LLMClient(CONFIG, transport=httpx.MockTransport(lambda _: reply())) as client:
        complete(client)
        assert client.trace.records[0]["provider"] == "gennova_9470"
        assert client.trace.records[0]["tokens"] == 13


def test_primary_priority_rejection_cannot_claim_go_billing(enabled):
    body = {"usage": {"opencode": {"billing_source": "go", "allowance": 0.01}}}
    with LLMClient(
        CONFIG, transport=httpx.MockTransport(lambda _: httpx.Response(503, json=body))
    ) as client:
        with pytest.raises(HarnessError):
            complete(client, "hybrid-priority")
        assert len(client.trace.records) == 1
        assert "billing_source" not in client.trace.records[0]
        assert "go_allowance_usd" not in client.trace.records[0]
        assert client.trace.records[0]["usage_unknown"] is True


def test_primary_credential_echo_is_redacted_and_does_not_trigger_fallback(enabled):
    def handler(request):
        body = reply().json()
        body["choices"][0]["message"]["content"] = PRIMARY_KEY
        return httpx.Response(200, json=body)

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HarnessError, match="credential"):
            complete(client)
        assert len(client.trace.records) == 1
        assert PRIMARY_KEY not in client.trace.to_jsonl()


def test_bad_concurrency_value_is_not_echoed(enabled, monkeypatch):
    monkeypatch.setenv("GENNOVA_9470_MAX_CONCURRENCY", PRIMARY_KEY)
    with pytest.raises(ValueError, match="must be an integer") as failure:
        Gennova9470Config.from_env(CONFIG)
    assert PRIMARY_KEY not in str(failure.value)


def test_explicitly_disabled_fallback_sends_only_primary(enabled, monkeypatch):
    monkeypatch.setenv("GENNOVA_9470_FALLBACK_ENABLED", "disabled")
    with LLMClient(CONFIG, transport=httpx.MockTransport(lambda _: httpx.Response(503))) as client:
        with pytest.raises(HarnessError, match="503"):
            complete(client)
        assert len(client.trace.records) == 1


@pytest.mark.parametrize("content", ["not JSON", "{}"])
def test_successful_but_invalid_result_is_not_a_provider_failure(enabled, content):
    def handler(request):
        body = reply().json()
        body["choices"][0]["message"]["content"] = content
        return httpx.Response(200, json=body)

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        if content == "not JSON":
            with pytest.raises(HarnessError):
                complete(client)
        else:
            complete(client)
        assert len(client.trace.records) == 1
        assert client.trace.records[0]["provider"] == "gennova_9470"


def test_kimi_independent_model_key_url_and_call_path(enabled, monkeypatch):
    from sage_vllm_daily.daily_report import model_setup

    clients, requests = [], []

    def handler(request):
        requests.append(request)
        body = json.loads(request.content)
        if body["model"] == "kimi-k3.1-pro":
            assert str(request.url) == BACKENDS["opencode-go"] + "/chat/completions"
            assert request.headers["Authorization"] == "Bearer " + GO_KEY
            assert body["reasoning_effort"] == "high"
            assert body["max_tokens"] == 16384
            assert "chat_template_kwargs" not in body
            assert "x-opencode-session" in request.headers
        else:
            assert body["model"] == GENNOVA_MODEL
            assert request.headers["Authorization"] == "Bearer " + PRIMARY_KEY
        return reply()

    def factory(config, **kwargs):
        client = LLMClient(config, transport=httpx.MockTransport(handler), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(model_setup, "LLMClient", factory)
    with ExitStack() as stack:
        generator = report_generator(stack, CONFIG, api_key=GO_KEY)
        complete(generator.client)
        complete(generator.deep_client)
        assert generator.deep_client._daily_flash is None
        assert generator.deep_client.config.base_url == BACKENDS["opencode-go"]
        assert generator.deep_client.config.model == "kimi-k3.1-pro"
        assert generator.deep_client.config.thinking is True
        assert generator.deep_client.config.timeout_seconds == 240
        assert clients[0].trace is clients[1].trace
        assert len(requests) == 2


@pytest.mark.parametrize("policy", [False, True])
def test_topics_and_explicit_research_policy_bypass_daily_route(enabled, policy):
    def handler(request):
        assert request.url.host == "opencode.ai"
        assert json.loads(request.content)["model"] == "deepseek-v4.1-flash"
        assert request.headers["Authorization"] == "Bearer " + GO_KEY
        return reply()

    with LLMClient(
        CONFIG,
        transport=httpx.MockTransport(handler),
        research_stage_policy=ResearchStagePolicy() if policy else None,
    ) as client:
        kwargs = {"research_stage": "planning"} if policy else {}
        complete(client, "topic-fixture", **kwargs)
        assert "provider" not in client.trace.records[0]


@pytest.mark.parametrize("configured,expected", [("0", 1), ("1", 1), ("2", 2), ("99", 2)])
def test_concurrency_configuration_is_clamped(enabled, monkeypatch, configured, expected):
    monkeypatch.setenv("GENNOVA_9470_MAX_CONCURRENCY", configured)
    assert Gennova9470Config.from_env(CONFIG).max_concurrency == expected


def test_process_concurrency_guard_is_shared_across_clients(enabled):
    lock = threading.Lock()
    active = peak = 0

    def handler(request):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.03)
            return reply()
        finally:
            with lock:
                active -= 1

    with ExitStack() as stack:
        clients = [
            stack.enter_context(LLMClient(CONFIG, transport=httpx.MockTransport(handler)))
            for _ in range(6)
        ]
        with ThreadPoolExecutor(max_workers=6) as executor:
            results = list(executor.map(complete, clients))
        assert len(results) == 6
        assert peak == 2
        assert active == 0


def test_queue_timeout_releases_semaphores_without_sending(enabled):
    with LLMClient(CONFIG, transport=httpx.MockTransport(lambda _: reply())) as client:
        semaphore = client._daily_flash.slots
        semaphore.acquire()
        semaphore.acquire()
        try:
            with pytest.raises(BudgetExceeded):
                client.complete(
                    "research", MESSAGES, Budget("daily-fixture"), deadline=time.monotonic()
                )
        finally:
            semaphore.release()
            semaphore.release()
        complete(client)
        assert len(client.trace.records) == 1


@pytest.mark.parametrize(
    "url",
    [
        "https://opencode.ai/v1",
        "https://api.moonshot.ai/v1",
        "http://coder-9470.sage.org.ai/v1",
        GENNOVA_BASE_URL + "?key=x",
        "https://x:secret@coder-9470.sage.org.ai/v1",
    ],
)
def test_dedicated_key_destination_is_guarded(enabled, monkeypatch, url):
    monkeypatch.setenv("GENNOVA_9470_BASE_URL", url)
    with pytest.raises(ValueError, match="credential origin"):
        Gennova9470Config.from_env(CONFIG)


def test_configurable_endpoint_model_and_ua(enabled, monkeypatch):
    monkeypatch.setenv("GENNOVA_9470_BASE_URL", "https://coder-9470.sage.org.ai/alternate/v1")
    monkeypatch.setenv("GENNOVA_9470_MODEL", "another-deployed-flash")
    monkeypatch.setenv("GENNOVA_9470_USER_AGENT", "Offline-Report/2.0")

    def handler(request):
        assert request.url.path == "/alternate/v1/chat/completions"
        assert json.loads(request.content)["model"] == "another-deployed-flash"
        assert request.headers["User-Agent"] == "Offline-Report/2.0"
        return reply()

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        complete(client)


def test_real_primary_client_is_direct_even_with_environment_and_go_proxy(enabled, monkeypatch):
    from sage_vllm_daily.agents import harness

    original_client = httpx.Client
    constructed = []

    def capture(**kwargs):
        constructed.append(kwargs)
        return original_client(transport=httpx.MockTransport(lambda _: reply()))

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setattr(harness.httpx, "Client", capture)
    with LLMClient(replace(CONFIG, proxy="http://127.0.0.1:18080")) as client:
        complete(client)
    assert len(constructed) == 2
    assert constructed[0]["proxy"] == "http://127.0.0.1:18080"
    assert constructed[1]["proxy"] is None
    assert all(kwargs["trust_env"] is False for kwargs in constructed)


def test_injected_preconfigured_client_cannot_route_primary_via_hidden_proxy(enabled):
    with httpx.Client(transport=httpx.MockTransport(lambda _: reply())) as http:
        with pytest.raises(ValueError, match="transport injection"):
            LLMClient(CONFIG, client=http)


def test_scheduler_preserves_old_secret_contract_and_only_passes_opt_in_settings(
    tmp_path,
    monkeypatch,
):
    path = Path(__file__).resolve().parents[1] / "deploy/daily-report/scheduler.py"
    spec = importlib.util.spec_from_file_location("gennova_scheduler_fixture", path)
    scheduler = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, scheduler)
    spec.loader.exec_module(scheduler)
    credentials = {"GITHUB_TOKEN": "offline-github", "OPENCODE_GO_API_KEY": GO_KEY}
    secret_file = tmp_path / "env.json"
    secret_file.write_text(json.dumps(credentials))
    secret_file.chmod(0o600)
    assert scheduler.private_environment(secret_file) == credentials
    credentials["GENNOVA_9470_API_KEY"] = PRIMARY_KEY
    secret_file.write_text(json.dumps(credentials))
    assert scheduler.private_environment(secret_file) == credentials
    monkeypatch.setenv("GENNOVA_9470_ENABLED", "enabled")
    monkeypatch.setenv("GENNOVA_9470_API_KEY", "ambient-secret-must-not-be-inherited")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setenv("SAGE_DAILY_MODEL_PROXY", "http://127.0.0.1:18080")
    assert "GENNOVA_9470_API_KEY" not in scheduler.generator_environment({})
    result = scheduler.generator_environment(credentials)
    assert result["GENNOVA_9470_API_KEY"] == PRIMARY_KEY
    assert result["GENNOVA_9470_ENABLED"] == "enabled"
    assert "HTTP_PROXY" not in result
    assert "SAGE_DAILY_MODEL_PROXY" not in result
    credentials["UNRELATED_SECRET"] = "must-reject"
    secret_file.write_text(json.dumps(credentials))
    with pytest.raises(ValueError, match="optional"):
        scheduler.private_environment(secret_file)
