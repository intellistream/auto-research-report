"""Actual HTTPX bytes + real stage/query code, with no live transport."""

import json
import os
import time

import httpx
import pytest
import test_topic_research_synthesis as replay
from test_agent_tool_wallet import wallet_env

from sage_vllm_daily.agents.harness import Budget, HarnessError
from sage_vllm_daily.topics import agent_execution, query
from sage_vllm_daily.topics.agent_execution import (
    ENDPOINT,
    AgentRequestRejected,
    AgentSentUnknown,
    WalletTransport,
    run_agent_query,
)
from sage_vllm_daily.topics.agent_wallet import AgentWallet, WalletSettings
from sage_vllm_daily.topics.model_budget import ModelAttemptLimit
from sage_vllm_daily.topics.verification import ResearchDeadline


@pytest.fixture
def environment(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("AGENT_RESEARCH_"):
            monkeypatch.delenv(key)
    env = wallet_env(tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("SAGE_RESEARCH_CONTEXT_MODE", "legacy")
    return env


def make_wallet(env):
    return AgentWallet(env["AGENT_RESEARCH_DATA_DIR"], WalletSettings.from_env(env))


@pytest.mark.parametrize("length,allowed", [(1048575, True), (1048576, True), (1048577, False)])
def test_exact_utf8_wire_byte_boundaries(environment, length, allowed):
    wallet = make_wallet(environment)
    payload = json.dumps(
        {
            "model": "deepseek-v4.1-flash",
            "messages": [{"role": "user", "content": "中文"}],
            "max_tokens": 1,
            "stream": False,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    # Valid outer JSON whitespace isolates wire bytes from input context size.
    wire = b" " * (length - len(payload)) + payload
    calls = []

    def responder(request):
        calls.append(len(request.content))
        return httpx.Response(200, json={"usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    transport = WalletTransport(
        wallet, "team", "boundary", transport=httpx.MockTransport(responder)
    )
    with httpx.Client(transport=transport) as client:
        if allowed:
            assert client.post(ENDPOINT, content=wire).status_code == 200
            assert calls == [length]
        else:
            with pytest.raises(AgentRequestRejected):
                client.post(ENDPOINT, content=wire)
            assert calls == []
    row = wallet.attempts("team", "boundary")[0]
    assert row["state"] == ("settled" if allowed else "not_sent")
    if not allowed:
        assert row["cost"] == row["tokens"] == 0


def test_context_window_is_independent_of_wire_envelope(environment):
    wallet = make_wallet(environment)
    with httpx.Client(
        transport=WalletTransport(
            wallet,
            "team",
            "context",
            transport=httpx.MockTransport(lambda _: pytest.fail("must refuse before network")),
        )
    ) as client:
        with pytest.raises(AgentRequestRejected):
            client.post(
                ENDPOINT,
                json={
                    "model": "kimi-k3.1-pro",
                    "messages": [{"role": "user", "content": "x" * 262144}],
                    "max_tokens": 16384,
                    "stream": False,
                },
            )
    assert wallet.attempts("team", "context")[0]["state"] == "not_sent"


def test_large_revision_payload_is_not_arbitrarily_relimited_to_128kib(environment):
    wallet = make_wallet(environment)
    calls = []

    def responder(request):
        calls.append(len(request.content))
        return httpx.Response(
            200, json={"usage": {"prompt_tokens": 12000, "completion_tokens": 100}}
        )

    with httpx.Client(
        transport=WalletTransport(
            wallet, "team", "large-revision", transport=httpx.MockTransport(responder)
        )
    ) as client:
        assert (
            client.post(
                ENDPOINT,
                json={
                    "model": "kimi-k3.1-pro",
                    "messages": [{"role": "user", "content": "evidence " * 17000}],
                    "max_tokens": 16384,
                    "stream": False,
                },
            ).status_code
            == 200
        )
    assert 150000 < calls[0] < 1_048_576


@pytest.mark.parametrize("failure", ["connect", "truncated", "no_usage", "http_503"])
def test_uncertainty_is_not_refunded_or_resent_after_restart(environment, failure):
    wallet = make_wallet(environment)
    calls = []

    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"usage":'
            raise httpx.ReadError("synthetic disconnect")

    def responder(request):
        calls.append(request.url.host)
        if failure == "connect":
            raise httpx.ConnectError("synthetic connect uncertainty")
        if failure == "truncated":
            return httpx.Response(200, stream=BrokenStream())
        if failure == "http_503":
            return httpx.Response(503, json={"error": "synthetic rejection"})
        return httpx.Response(200, json={"choices": []})

    for _ in range(2):
        with httpx.Client(
            transport=WalletTransport(
                wallet, "team", "uncertain", transport=httpx.MockTransport(responder)
            )
        ) as client:
            with pytest.raises((AgentRequestRejected, AgentSentUnknown)):
                client.post(
                    ENDPOINT,
                    json={
                        "model": "deepseek-v4.1-flash",
                        "messages": [],
                        "max_tokens": 4096,
                        "stream": False,
                    },
                )
    assert calls == ["opencode.ai"]
    row = wallet.attempts("team", "uncertain")[0]
    assert row["state"] == "unknown" and row["cost"] > 0 and row["tokens"] > 0


def test_real_query_consumes_new_policy_with_frozen_evidence(environment, monkeypatch):
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0)
    monkeypatch.setenv("GENNOVA_9470_ENABLED", "1")
    calls, wires = [], []
    respond = replay.model_responder(calls)

    def model_reply(request):
        payload = json.loads(request.content)
        wires.append(payload)
        # Only the fixture output generator expects a synthetic name. Assert the
        # real wire's stage models below; no production request is changed.
        return respond(httpx.Request("POST", ENDPOINT, json={**payload, "model": "fixture-model"}))

    def actual_query(*args, **kwargs):
        return query.run_query(
            *args, **kwargs, now=replay.NOW, github_token="", repositories=("vllm-project/vllm",)
        )

    result = run_agent_query(
        replay.PUBLIC_QUERY + " 机制与适用边界",
        days=30,
        max_seconds=600,
        model_attempts_per_job=64,
        owner_key_id="team",
        job_id="integration",
        query_runner=actual_query,
        model_transport=httpx.MockTransport(model_reply),
        retrieval_transport=httpx.MockTransport(replay.frozen_sources),
    )
    kinds = {kind for kind, _ in calls}
    assert {"plan", "read", "synthesis", "research_review"} <= kinds
    assert result["report"]["abstract"] and result["report"]["sections"]
    assert result["model_attempts_used"] == len(wires) <= 64
    assert wires[0]["model"] == "deepseek-v4.1-flash"
    assert any(w["model"] == "kimi-k3.1-pro" and w["max_tokens"] == 16384 for w in wires)
    assert {w["model"] for w in wires} <= agent_execution.MODELS
    assert all(
        row["state"] == "settled"
        for row in make_wallet(environment).attempts("team", "integration")
    )


def test_stage_reserves_count_limit_and_original_wallclock(environment):
    wires = []

    def responder(request):
        wires.append(json.loads(request.content))
        return replay.response({})

    def exercise(_query, *, model, deep_stage_backend, max_seconds, **_):
        assert deep_stage_backend == "python" and max_seconds == 600
        assert model.max_attempts == 64
        for _ in range(59):
            model.complete("research", [], Budget("topic-query-plan"))
        with pytest.raises(ModelAttemptLimit):
            model.complete("research", [], Budget("topic-query-plan"))
        for stage, role in [
            ("topic-evidence-reading", "research"),
            ("topic-research-synthesis", "research"),
            ("topic-research-revision", "research"),
            ("topic-research-review", "review"),
            ("topic-research-review", "review"),
        ]:
            model.complete(role, [], Budget(stage))
        with pytest.raises(ModelAttemptLimit):
            model.complete("research", [], Budget("topic-query-plan"))
        return {"quality": {"status": "limited"}}

    result = run_agent_query(
        "offline",
        days=30,
        max_seconds=600,
        model_attempts_per_job=64,
        owner_key_id="team",
        job_id="reserves",
        query_runner=exercise,
        model_transport=httpx.MockTransport(responder),
    )
    assert result["model_attempts_used"] == len(wires) == 64
    assert [w["model"] for w in wires[-5:]] == ["kimi-k3.1-pro"] * 5

    def expired(_query, *, model, **_):
        time.sleep(0.03)
        model.complete("research", [], Budget("topic-query-plan"))

    with pytest.raises(ResearchDeadline):
        run_agent_query(
            "offline",
            days=30,
            max_seconds=0.01,
            model_attempts_per_job=64,
            owner_key_id="team",
            job_id="deadline",
            query_runner=expired,
            model_transport=httpx.MockTransport(lambda _: pytest.fail("deadline exceeded")),
        )


def test_model_layer_cannot_retry_or_fallback_an_uncertain_send(environment):
    wires = []

    def responder(request):
        wires.append(request.url.host)
        raise httpx.ReadError("synthetic sent_unknown")

    def exercise(_query, *, model, **_):
        for _ in range(2):
            with pytest.raises(HarnessError):
                model.complete("research", [], Budget("topic-query-plan"))
        return {"quality": {"status": "limited"}}

    run_agent_query(
        "offline",
        days=30,
        max_seconds=600,
        model_attempts_per_job=64,
        owner_key_id="team",
        job_id="no-resend",
        query_runner=exercise,
        model_transport=httpx.MockTransport(responder),
    )
    assert wires == ["opencode.ai"]
