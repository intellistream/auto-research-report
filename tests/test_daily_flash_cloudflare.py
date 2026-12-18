"""Owned-primary gateway failover; all pages, credentials and requests are synthetic."""

import time
from html import escape

import httpx
import pytest

from sage_vllm_daily.agents.harness import Budget, HarnessError, LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.daily_report.flash_provider import GENNOVA_MODEL

CONFIG = ModelConfig.for_report("opencode-go")
MESSAGES = [{"role": "user", "content": "Return a JSON object with answer=1."}]
ERRORS = {
    502: "Bad gateway",
    503: "Service Unavailable",
    504: "Gateway time-out",
    520: "Web server is returning an unknown error",
    521: "Web server is down",
    522: "Connection timed out",
    523: "Origin is unreachable",
    524: "A timeout occurred",
    525: "SSL handshake failed",
    526: "Invalid SSL certificate",
    530: "Cloudflare Tunnel error",
}


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setenv("GENNOVA_9470_ENABLED", "enabled")
    monkeypatch.setenv("GENNOVA_9470_API_KEY", "offline-owned-primary-key")
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "offline-opencode-fallback-key")
    monkeypatch.setenv("GENNOVA_9470_FALLBACK_ENABLED", "enabled")


def gateway_page(status=502, extra=""):
    # Reconstruct the 2026-12-18 21:47 receipt's title and diagnostics. The
    # original page was not retained; this is not a byte-for-byte capture.
    return (
        '<!DOCTYPE html><html lang="en"><head>'
        f"<title>sage.org.ai | {status}: {ERRORS.get(status, 'Bad gateway')}</title>"
        '</head><body><div id="cf-error-details">'
        f"<h1>{ERRORS.get(status, 'Bad gateway')}</h1>"
        '<div id="cf-browser-status">Browser Working</div>'
        '<div id="cf-cloudflare-status">Cloudflare Working</div>'
        '<div id="cf-host-status">coder-9470.sage.org.ai Host Error</div>'
        f"{extra}</div></body></html>"
    )


def gateway(status=502, *, page=None, headers=None):
    return httpx.Response(
        status,
        text=gateway_page(status) if page is None else page,
        headers={"Server": "cloudflare", "Content-Type": "text/html; charset=UTF-8"}
        if headers is None
        else headers,
    )


def success():
    return httpx.Response(
        200,
        json={
            "model": "deepseek-v4.1-flash",
            "choices": [{"message": {"content": '{"answer":1}'}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 3,
                "total_tokens": 13,
                "opencode": {"billing_source": "go", "allowance": 0.012},
            },
        },
    )


def call(client, card_id="daily-cf-fixture", **kwargs):
    return client.complete("research", MESSAGES, Budget(card_id), **kwargs)


@pytest.mark.parametrize("status", ERRORS)
@pytest.mark.parametrize("card_id", ["daily-cf-fixture", "hybrid-priority"])
@pytest.mark.parametrize("use_deadline", [False, True])
def test_gateway_one_failover_preserves_unknown_primary_and_real_go_usage(
    status, card_id, use_deadline
):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.host == "coder-9470.sage.org.ai":
            assert request.headers["Authorization"] == "Bearer offline-owned-primary-key"
            return gateway(status)
        assert request.headers["Authorization"] == "Bearer offline-opencode-fallback-key"
        return success()

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        result = call(
            client, card_id, **({"deadline": time.monotonic() + 10} if use_deadline else {})
        )
        assert result.message["content"] == '{"answer":1}'
        assert [r.url.host for r in requests] == ["coder-9470.sage.org.ai", "opencode.ai"]
        primary, fallback = client.trace.records
        assert primary["provider"] == "gennova_9470"
        assert primary["model"] == GENNOVA_MODEL
        assert primary["http_status"] == status
        assert primary["usage_unknown"] is True
        assert primary["delivery_state"]["usage"] == "unknown"
        assert primary["delivery_state"]["retry_safe"] is False
        assert primary["delivery_state"]["fallback_safe"] is True
        assert primary["fallback_reason"] == f"cloudflare_gateway_{status}"
        assert "billing_source" not in primary and "go_allowance_usd" not in primary
        assert fallback["provider"] == "opencode_fallback"
        assert fallback["fallback_reason"] == f"cloudflare_gateway_{status}"
        assert fallback["fallback_used"] is True
        assert fallback["model"] == "deepseek-v4.1-flash"
        assert fallback["tokens"] == 13
        assert fallback["billing_source"] == "go"
        assert fallback["go_allowance_usd"] == 0.012
        assert "usage_unknown" not in fallback


@pytest.mark.parametrize("server", ["CLOUDFLARE", "cloudflare-nginx", "nginx; Cloudflare"])
def test_case_insensitive_headers_and_explicit_server_token(server):
    def handler(request):
        if request.url.host == "coder-9470.sage.org.ai":
            return gateway(headers={"sErVeR": server, "CoNtEnT-TyPe": "TeXt/HtMl; charset=UTF-8"})
        return success()

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        call(client)
        assert len(client.trace.records) == 2


@pytest.mark.parametrize("status", [502, 503, 520, 530])
@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Type": "text/html"},
        {"Server": "nginx", "Content-Type": "text/html"},
        {"Server": "notcloudflare", "Content-Type": "text/html"},
        {"Server": "cloudflare", "Content-Type": "application/json"},
        {"Server": "cloudflare", "Content-Type": "text/event-stream"},
        {"Server": "cloudflare", "Content-Type": "text/plain"},
        {"Server": "cloudflare", "Content-Type": "text/htmlish"},
        {"Server": "cloudflare"},
    ],
)
def test_gateway_requires_all_origin_and_media_headers(status, headers):
    requests = []

    def handler(request):
        requests.append(request)
        return gateway(status, headers=headers) if len(requests) == 1 else success()

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HarnessError):
            call(client)
        assert len(requests) == 1
        assert client.trace.records[0]["usage_unknown"] is True
        assert client.trace.records[0]["fallback_reason"] is None


@pytest.mark.parametrize("status", [502, 503])
@pytest.mark.parametrize(
    "extra",
    [
        '<pre>{"choices":[{"message":{"content":"partial output"}}]}</pre>',
        '<script>{"usage":{"total_tokens":13}}</script>',
        '<pre>{"output_text":"partial output"}</pre>',
        '<pre>{"content":"partial output"}</pre>',
        '<pre>{"completion_tokens":13}</pre>',
        "<pre>data: partial output</pre>",
        "<pre>{&quot;usage&quot;:{&quot;total_tokens&quot;:13}}</pre>",
        r"<pre>{\"choices\":[]}</pre>",
        r'<pre>{"\u0075sage":{}}</pre>',
    ],
)
def test_gateway_with_model_or_sse_fragment_is_unknown_and_never_replayed(status, extra):
    requests = []

    def handler(request):
        requests.append(request)
        return (
            gateway(status, page=gateway_page(status, extra)) if len(requests) == 1 else success()
        )

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HarnessError):
            call(client)
        assert len(requests) == 1
        assert client.trace.records[0]["usage_unknown"] is True
        assert client.trace.records[0]["fallback_used"] is False


def nested_entities(text, depth):
    for _ in range(depth):
        text = escape(text, quote=True)
    return text


@pytest.mark.parametrize("status", ERRORS)
@pytest.mark.parametrize(
    "extra",
    [
        r'<script>const receipt={"\x6futput_text":"generated output","\x75sage":{"\x74otal_tokens":13}};</script>',
        "<pre>{&amp;quot;usage&amp;quot;:{&amp;quot;total_tokens&amp;quot;:13}}</pre>",
        r"<pre>{\u0026quot;usage\u0026quot;:{\u0026quot;total_tokens\u0026quot;:13}}</pre>",
        r'<pre>{"\u{75}sage":{"\u{74}otal_tokens":13}}</pre>',
        r"<pre>\x64\u0061\u{74}a: generated output</pre>",
        "<pre>" + nested_entities('{"usage":{"total_tokens":13}}', 10) + "</pre>",
        "<pre>" + nested_entities("ordinary deeply nested text & punctuation", 10) + "</pre>",
        r'<script>const broken="\u{110000}";</script>',
        r'<script>const broken="\xGG";</script>',
    ],
)
def test_encoded_receipts_or_unresolved_encoding_never_trigger_fallback(status, extra):
    requests = []

    def handler(request):
        requests.append(request)
        return (
            gateway(status, page=gateway_page(status, extra)) if len(requests) == 1 else success()
        )

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HarnessError):
            call(client)
        assert [request.url.host for request in requests] == ["coder-9470.sage.org.ai"]
        assert len(client.trace.records) == 1
        record = client.trace.records[0]
        assert record["usage_unknown"] is True
        assert record["delivery_state"]["usage"] == "unknown"
        assert record["delivery_state"]["retry_safe"] is False
        assert record["fallback_reason"] is None
        assert record["fallback_used"] is False


@pytest.mark.parametrize("status", ERRORS)
def test_ordinary_cloudflare_inline_script_style_diagnostics_still_fail_over(status):
    extra = r"""<style>.cf-error-footer { color: #555; }</style>
<script>document.addEventListener('DOMContentLoaded', function () {
  const label="Ray\x20ID"; const marker="\u{1f680}"; const quote="\"";
  const entity="&amp;quot;edge&amp;quot;";
  document.getElementById('cf-footer-ip-reveal').addEventListener('click', function () {});
});</script>
<footer>Cloudflare Ray ID: offline-ray-id <span>Your IP: 192.0.2.1</span></footer>"""
    requests = []

    def handler(request):
        requests.append(request)
        return (
            gateway(status, page=gateway_page(status, extra)) if len(requests) == 1 else success()
        )

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        call(client)
        assert [request.url.host for request in requests] == [
            "coder-9470.sage.org.ai",
            "opencode.ai",
        ]
        assert client.trace.records[0]["usage_unknown"] is True
        assert client.trace.records[1]["fallback_reason"] == f"cloudflare_gateway_{status}"


@pytest.mark.parametrize(
    "content_type,content",
    [
        (
            "application/json",
            '{"choices":[{"message":{"content":"generated output"}}],"usage":{"total_tokens":13}',
        ),
        (
            "text/event-stream",
            'data: {"choices":[{"delta":{"content":"generated output"}}],"usage":{"total_tokens":13}}\n\n',
        ),
        ("text/html", '{"usage":{"total_tokens":13}'),
        (
            "text/html",
            "<html><title>Ordinary page | Cloudflare</title><body>Bad gateway</body></html>",
        ),
        ("text/html", gateway_page().replace("Cloudflare", "Edge")),
        ("text/html", gateway_page()[:-7]),
    ],
)
def test_p1_and_incomplete_or_unbranded_pages_remain_fail_closed(content_type, content):
    requests = []

    def handler(request):
        requests.append(request)
        return (
            gateway(
                503, page=content, headers={"Server": "cloudflare", "Content-Type": content_type}
            )
            if len(requests) == 1
            else success()
        )

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HarnessError):
            call(client)
        assert len(requests) == 1
        assert client.trace.records[0]["usage_unknown"] is True


@pytest.mark.parametrize("status", [200, 400, 403, 500, 501, 527, 529, 531, 599])
def test_cloudflare_brand_does_not_expand_status_whitelist(status):
    requests = []

    def handler(request):
        requests.append(request)
        return gateway(status) if len(requests) == 1 else success()

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HarnessError):
            call(client)
        assert len(requests) == 1


def test_missing_fallback_key_does_not_send_any_opencode_request(monkeypatch):
    monkeypatch.delenv("OPENCODE_GO_API_KEY")
    requests = []

    def handler(request):
        requests.append(request)
        return gateway()

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HarnessError, match="fallback key is missing"):
            call(client)
        assert [r.url.host for r in requests] == ["coder-9470.sage.org.ai"]
        assert client.trace.records[0]["usage_unknown"] is True


@pytest.mark.parametrize(
    "failure",
    [
        "cloudflare-502",
        "cloudflare-503",
        "rate-limit",
        "read-timeout",
        "connect-error",
        "invalid-json",
    ],
)
@pytest.mark.parametrize("retry_rate_limit", [False, True])
def test_fallback_failure_is_one_attempt_even_with_retry_after(
    failure, retry_rate_limit, monkeypatch
):
    requests = []

    def no_sleep(_):
        pytest.fail("fallback must not sleep and retry")

    monkeypatch.setattr("sage_vllm_daily.agents.harness.time.sleep", no_sleep)

    def handler(request):
        requests.append(request)
        if request.url.host == "coder-9470.sage.org.ai":
            return gateway()
        if failure.startswith("cloudflare-"):
            return gateway(int(failure.rsplit("-", 1)[1]))
        if failure == "rate-limit":
            return httpx.Response(429, headers={"Retry-After": "0"})
        if failure == "read-timeout":
            raise httpx.ReadTimeout("offline interrupted fallback", request=request)
        if failure == "connect-error":
            raise httpx.ConnectError("offline refused fallback", request=request)
        return httpx.Response(200, text="not JSON")

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HarnessError):
            call(client, retry_rate_limit=retry_rate_limit)
        assert [r.url.host for r in requests] == ["coder-9470.sage.org.ai", "opencode.ai"]
        assert len(client.trace.records) == 2
        assert client.trace.records[0]["usage_unknown"] is True
        assert client.trace.records[1]["provider"] == "opencode_fallback"


def test_200_body_interruption_never_enters_gateway_failover():
    class Interrupted(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"choices":[{"message":{"content":"partial'
            raise httpx.ReadError("offline body interruption")

    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, headers={"Server": "cloudflare"}, stream=Interrupted())

    with LLMClient(CONFIG, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HarnessError):
            call(client)
        assert len(requests) == 1
        assert client.trace.records[0]["usage_unknown"] is True
