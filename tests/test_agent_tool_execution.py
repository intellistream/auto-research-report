"""Actual HTTPX bytes + real stage/query code, with no live transport."""

import gzip
import json
import os
import time
import zlib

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


class ResponseChunks(httpx.SyncByteStream):
    def __init__(self, body, *, disconnect=False):
        self.body, self.disconnect = body, disconnect

    def __iter__(self):
        for offset in range(0, len(self.body), 7):
            yield self.body[offset : offset + 7]
        if self.disconnect:
            raise httpx.ReadError("synthetic compressed disconnect")


def model_response_body():
    return json.dumps(
        {
            "choices": [{"message": {"content": '{"text":"中文"}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
        ensure_ascii=False,
    ).encode("utf-8")


@pytest.mark.parametrize(
    "encoding", ["gzip", "deflate", "raw-deflate", "gzip-members", "gzip, deflate", "identity"]
)
def test_compressed_real_llm_responses_settle_and_allow_next_stage(environment, encoding):
    body = model_response_body()
    if encoding == "gzip":
        encoded = gzip.compress(body)
    elif encoding == "gzip-members":
        split = len(body) // 2
        encoded = gzip.compress(body[:split]) + gzip.compress(body[split:]) + b"\0\0"
    elif encoding == "gzip, deflate":
        encoded = zlib.compress(gzip.compress(body))
    elif encoding == "deflate":
        encoded = zlib.compress(body)
    elif encoding == "raw-deflate":
        encoded = zlib.compress(body, wbits=-zlib.MAX_WBITS)
    else:
        encoded = body
    header = {"raw-deflate": "deflate", "gzip-members": "gzip"}.get(encoding, encoding)
    models = []

    def responder(request):
        assert request.headers["Accept-Encoding"] == "gzip, deflate"
        models.append(json.loads(request.content)["model"])
        return httpx.Response(
            200,
            headers={
                "Content-Encoding": header,
                "Content-Length": str(len(encoded)),
                "Content-Type": "application/json",
            },
            stream=ResponseChunks(encoded),
        )

    def exercise(_query, *, model, **_):
        for stage in ("topic-query-plan", "topic-evidence-reading"):
            result = model.complete("research", [], Budget(stage))
            assert json.loads(result.message["content"]) == {"text": "中文"}
        return {"text": "中文"}

    result = run_agent_query(
        "offline compressed response",
        days=30,
        max_seconds=600,
        model_attempts_per_job=64,
        owner_key_id="team",
        job_id="encoded",
        query_runner=exercise,
        model_transport=httpx.MockTransport(responder),
    )
    assert result["report"] == {"text": "中文"} and result["model_attempts_used"] == 2
    assert models == ["deepseek-v4.1-flash", "kimi-k3.1-pro"]
    rows = make_wallet(environment).attempts("team", "encoded")
    assert len(rows) == 2 and all(row["state"] == "settled" for row in rows)
    assert sum(row["cost"] for row in rows) == 40_000
    assert sum(row["tokens"] for row in rows) == 30


@pytest.mark.parametrize("size", [2_097_151, 2_097_152, 2_097_153])
def test_gzip_decoded_response_boundaries_are_enforced_before_settlement(environment, size):
    wallet = make_wallet(environment)
    body = model_response_body()
    body += b" " * (size - len(body))
    encoded = gzip.compress(body)
    assert len(encoded) < agent_execution.MAX_RESPONSE_BYTES
    calls = []

    def responder(request):
        calls.append(1)
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip", "Content-Length": str(len(encoded))},
            stream=httpx.ByteStream(encoded),
        )

    guard = WalletTransport(
        wallet, "team", "decoded-size", transport=httpx.MockTransport(responder)
    )
    with httpx.Client(transport=guard) as client:
        payload = {
            "model": "deepseek-v4.1-flash",
            "max_tokens": 100,
            "stream": False,
            "messages": [],
        }
        if size <= agent_execution.MAX_RESPONSE_BYTES:
            result = client.post(ENDPOINT, json=payload)
            assert result.content == body
            assert (
                "Content-Encoding" not in result.headers and "Content-Length" not in result.headers
            )
        else:
            with pytest.raises(AgentSentUnknown):
                client.post(ENDPOINT, json=payload)
            with pytest.raises(AgentRequestRejected):
                client.post(ENDPOINT, json=payload)
    assert calls == [1]
    row = wallet.attempts("team", "decoded-size")[0]
    assert row["state"] == ("settled" if size <= agent_execution.MAX_RESPONSE_BYTES else "unknown")
    if row["state"] == "settled":
        assert row["cost"] == 20_000
    else:
        assert row["cost"] > 20_000


@pytest.mark.parametrize(
    "failure",
    [
        "header",
        "checksum",
        "truncated",
        "missing-trailer",
        "missing-usage",
        "wire-size",
        "disconnect",
    ],
)
def test_bad_compressed_real_llm_response_retains_unknown_and_never_resends(environment, failure):
    encoded = gzip.compress(model_response_body())
    if failure == "header":
        encoded = b"not gzip"
    elif failure == "checksum":
        encoded = encoded[:-8] + bytes([encoded[-8] ^ 1]) + encoded[-7:]
    elif failure == "truncated":
        encoded = encoded[:-3]
    elif failure == "missing-trailer":
        encoded = encoded[:-8]
    elif failure == "missing-usage":
        encoded = gzip.compress(b'{"choices":[]}')
    elif failure == "wire-size":
        encoded += b"x" * agent_execution.MAX_RESPONSE_BYTES
    calls, holds = [], []

    def responder(request):
        calls.append(request.url.host)
        holds.append(make_wallet(environment).attempts("team", "bad-encoded")[0])
        stream = (
            ResponseChunks(encoded, disconnect=True)
            if failure == "disconnect"
            else httpx.ByteStream(encoded)
        )
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=stream)

    def exercise(_query, *, model, **_):
        for _ in range(2):
            with pytest.raises(HarnessError):
                model.complete("research", [], Budget("topic-query-plan"))
        return {"quality": {"status": "limited"}}

    run_agent_query(
        "offline broken compressed response",
        days=30,
        max_seconds=600,
        model_attempts_per_job=64,
        owner_key_id="team",
        job_id="bad-encoded",
        query_runner=exercise,
        model_transport=httpx.MockTransport(responder),
    )
    wallet = make_wallet(environment)  # reopen the real persisted ledger
    rows = wallet.attempts("team", "bad-encoded")
    assert len(rows) == 1 and rows[0]["state"] == "unknown"
    assert rows[0]["cost"] > 20_000 and rows[0]["tokens"] > 15
    assert rows[0]["cost"] == holds[0]["cost"] and rows[0]["tokens"] == holds[0]["tokens"]
    with httpx.Client(
        transport=WalletTransport(
            wallet, "team", "bad-encoded", transport=httpx.MockTransport(responder)
        )
    ) as client:
        with pytest.raises(AgentRequestRejected):
            client.post(
                ENDPOINT,
                json={"model": "kimi-k3.1-pro", "max_tokens": 100, "stream": False, "messages": []},
            )
    assert calls == ["opencode.ai"]
    assert wallet.attempts("team", "bad-encoded") == rows
