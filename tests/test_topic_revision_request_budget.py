"""Local request admission is neither a provider failure nor unknown billing."""

import json
from time import monotonic

import httpx
import pytest

from sage_vllm_daily.agents.harness import Budget, HarnessError, LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.http_deadline import stream_before
from sage_vllm_daily.topics.model_budget import CountedModel
from sage_vllm_daily.topics.query import _safe_model_metadata
from sage_vllm_daily.topics.verification import Deadline, failure_diagnostic


@pytest.mark.parametrize("stage", ["topic-research-revision", "topic-research-local-repair"])
def test_local_request_rejection_is_unsent_and_not_retried(stage):
    calls = []

    def reject(request):
        calls.append(request)
        error = httpx.LocalProtocolError(
            "private input must never reach diagnostics", request=request
        )
        error.delivery_state = {"stage": "not_sent", "usage": "none", "retry_safe": False}
        raise error

    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture-key",
        transport=httpx.MockTransport(reject),
    ) as client:
        model = CountedModel(client, Deadline(1800))
        with pytest.raises(HarnessError) as caught:
            model.complete("research", [], Budget(stage, max_tokens=96000))
        row = client.trace.records[-1]
        assert row["status"] == "request_rejected"
        assert row["tokens"] == row["prompt_tokens"] == row["completion_tokens"] == 0
        assert not row.get("usage_unknown")
        assert row["protocol_stage"] == "request_validation"
        assert row["error_context"]["send_started"] is False
        assert row["delivery_state"] == {"stage": "not_sent", "usage": "none", "retry_safe": False}
        assert _safe_model_metadata(row)["errorContext"]["phase"] == "request_validation"
        assert model.attempts[-1]["status"] == "request_rejected"
        assert failure_diagnostic(caught.value, "revising")["code"] == "model_request_rejected"
        assert "private input" not in json.dumps(row) + str(caught.value)
    assert len(calls) == 1


def test_unmarked_local_protocol_error_keeps_unknown_billing():
    def reject(request):
        raise httpx.LocalProtocolError("could be from a wrapped upstream", request=request)

    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture-key",
        transport=httpx.MockTransport(reject),
    ) as client:
        with pytest.raises(HarnessError):
            CountedModel(client, Deadline(1800)).complete(
                "research", [], Budget("topic-research-revision")
            )
        row = client.trace.records[-1]
        assert row["status"] == "transport_error" and row["usage_unknown"] is True
        assert row["tokens"] is None


@pytest.mark.parametrize("deadline", [0, -1, "past"])
def test_expired_http_deadline_never_enters_transport(deadline):
    if deadline == "past":
        deadline = monotonic() - 1
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("expired request sent"))
    ) as client:
        request = client.build_request("POST", "https://offline.invalid/v1")
        with pytest.raises(httpx.ReadTimeout, match="absolute_deadline"):
            with stream_before(client, request, deadline):
                pytest.fail("expired request yielded a response")
