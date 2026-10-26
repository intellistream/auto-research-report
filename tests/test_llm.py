import json

import httpx
import pytest

from sage_vllm_daily.analyzers.llm import AnalysisError, analyze_event
from sage_vllm_daily.config import ModelConfig

TEST_KEY = "test-only-credential-not-a-real-key"
CONFIG = ModelConfig(base_url="https://model.example.invalid/v1", model="test-model")


def response_body(content, finish="stop"):
    return {"choices": [{"message": {"content": content}, "finish_reason": finish}]}


def test_live_adapter_preserves_source_identity(snapshot, annotation, monkeypatch):
    monkeypatch.setenv("SAGE_CODEX_API_KEY", TEST_KEY)
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer " + TEST_KEY
        assert TEST_KEY.encode() not in request.content
        payload = json.loads(request.content)
        assert payload["chat_template_kwargs"]["enable_thinking"] is False
        return httpx.Response(200, json=response_body(json.dumps(annotation)))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        card = analyze_event(snapshot.events[0], CONFIG, client=client)
    assert len(requests) == 1
    assert card.event.status == "open"
    assert card.event.url == snapshot.events[0].url
    assert card.review_status == "needs_review"
    assert card.analysis.evidence_level == "microbenchmark"


@pytest.mark.parametrize("status", [401, 403, 429, 500, 302])
def test_http_failure_is_not_a_successful_empty_report(status, snapshot, monkeypatch):
    monkeypatch.setenv("SAGE_CODEX_API_KEY", TEST_KEY)
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(status, text=TEST_KEY))
    ) as client:
        with pytest.raises(AnalysisError) as error:
            analyze_event(snapshot.events[0], CONFIG, client=client)
    assert str(status) in str(error.value)
    assert TEST_KEY not in str(error.value)


@pytest.mark.parametrize(
    "content,finish",
    [("{}", "length"), (None, "stop"), ("not-json", "stop"), (TEST_KEY, "stop")],
)
def test_truncation_missing_text_and_bad_output_fail(content, finish, snapshot, monkeypatch):
    monkeypatch.setenv("SAGE_CODEX_API_KEY", TEST_KEY)
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=response_body(content, finish))
        )
    ) as client:
        with pytest.raises(AnalysisError) as error:
            analyze_event(snapshot.events[0], CONFIG, client=client)
    assert TEST_KEY not in str(error.value)


def test_missing_key_fails_before_network(snapshot, monkeypatch):
    monkeypatch.delenv("SAGE_CODEX_API_KEY", raising=False)
    with pytest.raises(ValueError, match="missing"):
        analyze_event(snapshot.events[0], CONFIG)
