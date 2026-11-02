"""Offline retention of model responses before the runtime can reject them."""

import json

import httpx
import pytest

from sage_vllm_daily.agents import Budget, BudgetExceeded, HarnessError, LLMClient, Trace
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.editorial.cli import RecordedClient

CONFIG = ModelConfig(base_url="https://model.example.invalid/v1", model="test-model")
KEY = "offline-recording-credential"
MESSAGES = [{"role": "user", "content": "Return JSON."}]


def envelope(content='{"answer": 7}', finish="stop"):
    return {
        "id": "response-1",
        "model": "served-model",
        "choices": [
            {"message": {"role": "assistant", "content": content}, "finish_reason": finish}
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    }


def transport(body):
    # A streaming response catches hooks that forget to read the body first.
    return httpx.MockTransport(
        lambda _: httpx.Response(200, stream=httpx.ByteStream(json.dumps(body).encode()))
    )


@pytest.mark.parametrize(
    ("body", "max_tokens", "error", "message"),
    [
        (envelope("not JSON"), 100, HarnessError, "JSON or protocol"),
        (envelope('{"answer":', "length"), 100, HarnessError, "did not finish normally"),
        (envelope(), 4, BudgetExceeded, "budget exceeded"),
    ],
    ids=["invalid-json-content", "length", "budget-exceeded"],
)
def test_rejected_response_is_retained_with_usage_and_finish_reason(
    body, max_tokens, error, message
):
    with RecordedClient(CONFIG, api_key=KEY, transport=transport(body)) as client:
        with pytest.raises(error, match=message):
            client.complete("research", MESSAGES, Budget("card", max_tokens=max_tokens))
        assert client.responses == [{"status_code": 200, "body": body}]


def test_success_records_original_envelope_once_without_changing_returned_message():
    body = envelope('```json\n{"answer": 7}\n```')
    with RecordedClient(CONFIG, api_key=KEY, transport=transport(body)) as client:
        response = client.complete("research", MESSAGES, Budget("card"))
        assert response.message == {"role": "assistant", "content": '{"answer": 7}'}
        assert client.responses == [{"status_code": 200, "body": body}]
        assert client.trace.records[-1]["status"] == "ok"


@pytest.mark.parametrize(
    "encoded",
    [
        KEY,
        "".join(f"\\u{ord(char):04x}" for char in KEY),
        "".join(f"&#{ord(char)};" for char in KEY),
    ],
    ids=["plain", "json-unicode", "html-entities"],
)
def test_rejected_secret_is_redacted_even_when_encoded_in_model_content(encoded):
    body = envelope('{"answer": "' + encoded + '"}')
    with RecordedClient(CONFIG, api_key=KEY, transport=transport(body)) as client:
        with pytest.raises(HarnessError, match="credential"):
            client.complete("research", MESSAGES, Budget("card"))
        assert len(client.responses) == 1
        record = client.responses[0]
        dumped = json.dumps(record)
        assert KEY not in dumped
        assert encoded not in dumped
        assert encoded not in record["body"]["choices"][0]["message"]["content"]
        assert "[redacted]" in dumped
        assert record["body"]["usage"] == body["usage"]
        assert record["body"]["choices"][0]["finish_reason"] == "stop"


@pytest.mark.parametrize("fenced", [False, True], ids=["truncated-json", "fenced-json"])
def test_encoded_secret_is_redacted_when_content_is_not_directly_parseable_json(fenced):
    encoded = "".join(f"\\u{ord(char):04x}" for char in KEY)
    content = '{"answer": "' + encoded + '"}'
    content = "```json\n" + content + "\n```" if fenced else content[:-1]
    body = envelope(content)
    with RecordedClient(CONFIG, api_key=KEY, transport=transport(body)) as client:
        with pytest.raises(HarnessError):
            client.complete("research", MESSAGES, Budget("card"))
        saved = client.responses[0]["body"]["choices"][0]["message"]["content"]
        assert encoded not in saved
        assert "[redacted]" in saved


def test_recording_redacts_registered_secrets_and_sensitive_fields_recursively():
    body = envelope('{"password": "private-password", "answer": 7}')
    body["debug"] = {"api_key": "another-api-key", "detail": "tool-owned-credential"}
    trace = Trace(secrets=("tool-owned-credential",))
    with RecordedClient(CONFIG, api_key=KEY, trace=trace, transport=transport(body)) as client:
        with pytest.raises(HarnessError, match="credential"):
            client.complete("research", MESSAGES, Budget("card"))
        assert len(client.responses) == 1
        dumped = json.dumps(client.responses)
        for secret in ("private-password", "another-api-key", "tool-owned-credential"):
            assert secret not in dumped
        assert "[redacted]" in dumped


@pytest.mark.parametrize("status", [200, 503])
def test_non_json_http_body_is_recorded_without_request_headers(status):
    wire = "upstream unavailable; Authorization: Bearer " + KEY
    mocked = httpx.MockTransport(lambda _: httpx.Response(status, text=wire))
    with RecordedClient(CONFIG, api_key=KEY, transport=mocked) as client:
        with pytest.raises(HarnessError):
            client.complete("research", MESSAGES, Budget("card"))
        assert client.responses == [
            {"status_code": status, "body": "upstream unavailable; [redacted]"}
        ]


def test_injected_client_keeps_existing_hooks_and_does_not_record_unrelated_calls():
    body = envelope()
    observed = []
    with httpx.Client(
        transport=transport(body), event_hooks={"response": [observed.append]}
    ) as http:
        with RecordedClient(CONFIG, api_key=KEY, client=http) as client:
            client.complete("research", MESSAGES, Budget("recorded"))
            assert len(client.responses) == 1
        assert not http.is_closed
        with LLMClient(CONFIG, api_key=KEY, client=http) as ordinary:
            ordinary.complete("research", MESSAGES, Budget("ordinary"))
        assert len(observed) == 2
        assert len(client.responses) == 1
        assert http.event_hooks["response"] == [observed.append]


def test_transport_failure_has_no_invented_response():
    def fail(request):
        raise httpx.ConnectError("offline", request=request)

    with RecordedClient(CONFIG, api_key=KEY, transport=httpx.MockTransport(fail)) as client:
        with pytest.raises(HarnessError, match="transport failed"):
            client.complete("research", MESSAGES, Budget("card"))
        assert client.responses == []
