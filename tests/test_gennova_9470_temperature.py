"""Offline coverage for greedy 9470 requests and unchanged fallback accounting."""

import json
import os
from dataclasses import asdict
from types import SimpleNamespace

import httpx
import pytest

from sage_vllm_daily.agents import Budget, HarnessError, LLMClient, RoleConfig
from sage_vllm_daily.agents.research import ResearchAgent
from sage_vllm_daily.agents.search import SearchAgent
from sage_vllm_daily.config import BACKENDS, ModelConfig
from sage_vllm_daily.daily_report.flash_provider import GENNOVA_BASE_URL, GENNOVA_MODEL
from sage_vllm_daily.schemas import Analysis, EvidenceCard, EvidenceItem, ReviewIssue

GO_CONFIG = ModelConfig(
    base_url=BACKENDS["opencode-go"], model="deepseek-v4.1-flash", provider="opencode-go"
)
PRIMARY_CONFIG = ModelConfig(
    base_url=GENNOVA_BASE_URL, model=GENNOVA_MODEL, provider="gennova_9470"
)
KEY = "offline-temperature-fixture"
MESSAGES = [{"role": "user", "content": "Return a JSON object with answer=1."}]
ERROR = {"error": {"code": "engine_request_failed", "type": "request_error"}}


@pytest.fixture(autouse=True)
def isolated_credentials(monkeypatch):
    for name in tuple(os.environ):
        if name.startswith("GENNOVA_9470_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GENNOVA_9470_ENABLED", "enabled")
    monkeypatch.setenv("GENNOVA_9470_API_KEY", KEY)
    monkeypatch.setenv("OPENCODE_GO_API_KEY", KEY)


def reply(content=None):
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {"content": json.dumps(content or {"answer": 1})},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 3,
                "total_tokens": 13,
                "opencode": {"billing_source": "go", "allowance": 0.012},
            },
        },
    )


@pytest.mark.parametrize("config", [PRIMARY_CONFIG, GO_CONFIG], ids=["direct", "routed"])
@pytest.mark.parametrize("role", ["research", "search"])
@pytest.mark.parametrize("temperature", [0.1, 0.7, None])
def test_primary_normalizes_outbound_temperature(config, role, temperature):
    requests = []
    # Exercise a nullable adapter setting at the transport boundary without
    # changing RoleConfig's existing validation of public configuration.
    settings = (
        SimpleNamespace(**(asdict(RoleConfig()) | {"temperature": None}))
        if temperature is None
        else RoleConfig(temperature=temperature)
    )

    def handler(request):
        requests.append(request)
        payload = json.loads(request.content)
        assert str(request.url) == GENNOVA_BASE_URL + "/chat/completions"
        assert payload["model"] == GENNOVA_MODEL
        assert payload["temperature"] == 0
        assert "top_p" not in payload
        return reply()

    with LLMClient(
        config,
        roles={role: settings},
        api_key=KEY,
        transport=httpx.MockTransport(handler),
    ) as client:
        client.complete(role, MESSAGES, Budget("daily-temperature"))
    assert len(requests) == 1
    assert settings.temperature == temperature


def test_none_is_still_rejected_by_public_role_configuration():
    with pytest.raises((TypeError, ValueError)):
        RoleConfig(temperature=None)


@pytest.mark.parametrize("fallback", [False, True], ids=["legacy", "fallback"])
@pytest.mark.parametrize("role", ["research", "search"])
@pytest.mark.parametrize("temperature", [0.1, 0.7])
def test_opencode_preserves_original_temperature(monkeypatch, fallback, role, temperature):
    if not fallback:
        monkeypatch.setenv("GENNOVA_9470_ENABLED", "disabled")
    requests = []

    def handler(request):
        requests.append(request)
        payload = json.loads(request.content)
        if request.url.host == "coder-9470.sage.org.ai":
            assert payload["temperature"] == 0
            return httpx.Response(429, json={"error": {"code": "concurrency_limit"}})
        assert request.url.host == "opencode.ai"
        assert payload["temperature"] == temperature
        return reply()

    with LLMClient(
        GO_CONFIG,
        roles={role: RoleConfig(temperature=temperature)},
        api_key=KEY,
        transport=httpx.MockTransport(handler),
    ) as client:
        result = client.complete(role, MESSAGES, Budget("daily-temperature"))
        assert client.roles[role].temperature == temperature
        if fallback:
            record = client.trace.records[result.trace_index]
            assert record["provider"] == "opencode_fallback"
            assert record["billing_source"] == "go"
    assert len(requests) == (2 if fallback else 1)


@pytest.mark.parametrize("role", ["research", "search"])
def test_general_400_remains_unknown_and_never_falls_back(role):
    requests = []

    def handler(request):
        requests.append(request)
        assert request.url.host == "coder-9470.sage.org.ai"
        assert json.loads(request.content)["temperature"] == 0
        return httpx.Response(400, json=ERROR)

    with LLMClient(
        GO_CONFIG,
        roles={role: RoleConfig(temperature=0.7)},
        api_key=KEY,
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(HarnessError) as failure:
            client.complete(role, MESSAGES, Budget("daily-temperature"))
        assert failure.value.delivery_state["retry_safe"] is False
        assert failure.value.delivery_state["usage"] == "unknown"
        assert len(client.trace.records) == 1
        record = client.trace.records[0]
        assert record["http_status"] == 400
        assert record["usage_unknown"] is True
        assert record["delivery_state"]["retry_safe"] is False
        assert record["provider"] == "gennova_9470"
        assert record["fallback_used"] is False
    assert len(requests) == 1


@pytest.mark.parametrize("operation", ["analyze", "revision", "search"])
def test_production_agent_paths_use_zero_temperature(monkeypatch, snapshot, annotation, operation):
    event = snapshot.events[0]
    evidence = EvidenceItem(
        item_id=event.event_id + ":body",
        source_type="pr_body",
        locator=str(event.url),
        text=event.body,
        retrieved_at=event.observed_at,
        retrieved_round=0,
    )
    card = EvidenceCard(
        event=event,
        analysis=Analysis.model_validate(annotation),
        analysis_source="fixture",
        evidence_items=[evidence],
    )
    issue = ReviewIssue(
        card_id=card.card_id,
        issue_id="temperature-gap",
        field="performance",
        claim="Missing experiment",
        issue_type="evidence_gap" if operation == "search" else "unsupported",
        target="search" if operation == "search" else "research",
        search_hint="pr_files" if operation == "search" else None,
        severity="major",
        source="llm",
    )
    requests = []

    def handler(request):
        requests.append(request)
        payload = json.loads(request.content)
        assert request.url.host == "coder-9470.sage.org.ai"
        assert payload["temperature"] == 0
        if operation == "analyze":
            assert "tools" not in payload
            return reply(annotation)
        if operation == "revision":
            return reply(
                {
                    "rewrites": [
                        {
                            "issue_id": issue.issue_id,
                            "action": "cannot_fix",
                            "new_text": None,
                            "citations": [],
                            "explanation": "The fixture keeps this claim pending.",
                        }
                    ]
                }
            )
        assert payload["tools"] and payload["tool_choice"] == "auto"
        return reply({"done": True})

    transport = httpx.MockTransport(handler)
    if operation == "search":
        with SearchAgent(
            GO_CONFIG, budget=Budget(card.card_id), api_key=KEY, transport=transport
        ) as agent:
            monkeypatch.setattr(agent, "_read", lambda *args, **kwargs: [])
            items, outcomes = agent.search(card, [issue], 1)
            assert items == [] and not outcomes[0].found
    else:
        agent = ResearchAgent(GO_CONFIG, api_key=KEY, transport=transport, max_retries=0)
        assert agent.role.temperature == 0.1
        if operation == "analyze":
            result = agent.analyze(event, [evidence])
            assert result.analysis == Analysis.model_validate(annotation)
        else:
            result = agent.revise(card, [issue], [evidence])
            assert result.revision_notes[issue.issue_id].status == "cannot_fix"
    assert len(requests) == 1
