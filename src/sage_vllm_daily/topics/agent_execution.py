"""Opt-in Agent execution: pinned Go stages, bounded wire bytes, private wallet.

9470 is deliberately NOT enabled here. No fallback provider or hidden retry is
allowed. Existing shared context/quality policies are used without patching them.
"""

import json
import os
import time
import zlib
from dataclasses import replace
from decimal import Decimal

import httpx

from .agent_wallet import AgentWallet, WalletError, WalletSettings

MAX_REQUEST_BYTES = 1_048_576
MAX_RESPONSE_BYTES = 2 * MAX_REQUEST_BYTES
MODELS = frozenset({"deepseek-v4.1-flash", "kimi-k3.1-pro"})
MODEL_SIGNATURE = "agent-go-stages-wallet-v1/flash-kimi/64/python/1048576"
ENDPOINT = "https://opencode.ai/inference/go/openai/v1/chat/completions"


class AgentRequestRejected(httpx.LocalProtocolError):
    delivery_state = {"stage": "not_sent", "usage": "none", "retry_safe": False}

    def __init__(self):
        super().__init__("Agent model request rejected locally")


class AgentSentUnknown(httpx.ReadError):
    def __init__(self):
        super().__init__("Agent model delivery or usage is unknown")


def _inflate_response(body, *, wbits, concatenated=False):
    """Bound allocation during decompression, and require a complete checksum/trailer."""
    content = bytearray()
    while True:
        decoder = zlib.decompressobj(wbits)
        content.extend(decoder.decompress(body, MAX_RESPONSE_BYTES + 1 - len(content)))
        if len(content) > MAX_RESPONSE_BYTES or not decoder.eof:
            raise ValueError
        body = decoder.unused_data
        if concatenated:
            body = body.lstrip(b"\0")  # gzip permits padding between/after members
        if not body:
            return bytes(content)
        if not concatenated:
            raise ValueError


def _decode_response(body, encoding):
    # Decode in reverse application order. Each layer has the same hard bound.
    for coding in reversed(encoding.lower().split(",")):
        coding = coding.strip()
        if coding in {"", "identity"}:
            continue
        if coding == "gzip":
            body = _inflate_response(body, wbits=16 + zlib.MAX_WBITS, concatenated=True)
        elif coding == "deflate":
            try:
                body = _inflate_response(body, wbits=zlib.MAX_WBITS)
            except zlib.error:
                # HTTP clients also support legacy raw-DEFLATE responses.
                body = _inflate_response(body, wbits=-zlib.MAX_WBITS)
        else:
            raise ValueError
    return bytes(body)


class _MeteredStream(httpx.SyncByteStream):
    def __init__(self, response, guard, attempt):
        self.response, self.guard, self.attempt = response, guard, attempt
        self.finished = False

    def _unknown(self):
        self.guard.blocked = True
        self.guard.wallet.unknown(self.attempt)

    def __iter__(self):
        content = bytearray()
        try:
            for chunk in self.response.stream:
                if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise ValueError
                content.extend(chunk)
            content = _decode_response(content, self.response.headers.get("Content-Encoding", ""))
            data = json.loads(content, parse_float=Decimal)
            usage = data["usage"]
            prompt, completion = usage["prompt_tokens"], usage["completion_tokens"]
            if type(prompt) is not int or type(completion) is not int:
                raise ValueError
            if self.response.status_code != 200 or prompt < 0 or completion < 0:
                raise ValueError
            if prompt + completion == 0:
                raise ValueError
            if usage.get("total_tokens", prompt + completion) != prompt + completion:
                raise ValueError
            allowance = usage.get("opencode", {}).get("allowance")
            if allowance is not None:
                if type(allowance) not in (Decimal, int) or allowance < 0:
                    raise ValueError
                allowance = str(allowance)
            self.guard.wallet.settle(self.attempt, prompt, completion, billed_usd=allowance)
            self.finished = True
            yield content
        except Exception:
            self._unknown()
            raise AgentSentUnknown() from None

    def close(self):
        try:
            if not self.finished:
                self._unknown()
        finally:
            self.response.close()


class WalletTransport(httpx.BaseTransport):
    """One reservation for every physical send; uncertainty latches the job shut."""

    def __init__(self, wallet, owner, job, *, transport=None):
        self.wallet, self.owner, self.job = wallet, owner, job
        self.inner = transport if transport is not None else httpx.HTTPTransport(retries=0)
        self.blocked = False

    def handle_request(self, request):
        if self.blocked:
            raise AgentRequestRejected()
        if request.method != "POST" or str(request.url) != ENDPOINT:
            raise AgentRequestRejected()
        wire = request.read()  # actual HTTPX-serialized UTF-8 bytes, not string length
        if len(wire) > MAX_REQUEST_BYTES + 1:
            raise AgentRequestRejected()
        try:
            payload = json.loads(wire)
            model, output = payload["model"], payload["max_tokens"]
            if model not in MODELS or type(output) is not int or not 1 <= output <= 16384:
                raise ValueError
            if model == "deepseek-v4.1-flash" and output > 8192:
                raise ValueError
            if payload.get("stream") is not False or not isinstance(payload["messages"], list):
                raise ValueError
            # Conservative byte-per-input-token bound includes protocol controls.
            # Insignificant outer JSON whitespace affects wire admission and
            # wallet reservation, but is not part of a model's input context.
            controls = {
                k: v for k, v in payload.items() if k not in {"model", "max_tokens", "stream"}
            }
            prompt_bound = len(json.dumps(controls, ensure_ascii=False).encode("utf-8")) + 1024
            inputs = max(len(wire) + 1024, prompt_bound)
            attempt = self.wallet.reserve(
                self.owner, self.job, "opencode-go", model, inputs, output
            )
        except (ValueError, KeyError, TypeError, WalletError, RecursionError):
            raise AgentRequestRejected() from None
        window = self.wallet.settings.context_window("opencode-go", model)
        if len(wire) > MAX_REQUEST_BYTES or prompt_bound + output + 1024 > window:
            self.wallet.release_unsent(attempt)
            raise AgentRequestRejected()
        self.wallet.mark_sent(attempt)
        request.headers["Accept-Encoding"] = "gzip, deflate"
        try:
            response = self.inner.handle_request(request)
        except Exception:
            self.blocked = True
            self.wallet.unknown(attempt)
            raise AgentSentUnknown() from None
        # The metered stream returns decoded bytes. Do not let outer HTTPX
        # decode them a second time or retain the encoded Content-Length.
        headers = response.headers.copy()
        headers.pop("Content-Encoding", None)
        headers.pop("Content-Length", None)
        return httpx.Response(
            response.status_code,
            headers=headers,
            stream=_MeteredStream(response, self, attempt),
            extensions=response.extensions,
        )

    def close(self):
        self.inner.close()


def run_agent_query(
    query,
    *,
    days,
    max_seconds,
    model_attempts_per_job,
    owner_key_id,
    job_id,
    progress=None,
    model_transport=None,
    query_runner=None,
    retrieval_transport=None,
):
    """Only the budget-enabled child calls this. Injectable transports are offline seams."""
    from sage_vllm_daily.agents.harness import LLMClient
    from sage_vllm_daily.config import ModelConfig, ResearchStagePolicy

    from .model_budget import CountedModel
    from .query import run_query
    from .verification import Deadline

    if type(max_seconds) not in (int, float) or not 0 < max_seconds <= 720:
        raise ValueError("Invalid Agent execution limit")
    policy = ResearchStagePolicy(max_attempts=model_attempts_per_job)
    settings = WalletSettings.from_env()
    for model in MODELS:
        settings.cost("opencode-go", model, 1, 1)  # fail before any send on missing prices
    wallet = AgentWallet(os.environ["AGENT_RESEARCH_DATA_DIR"], settings)
    guard = WalletTransport(wallet, owner_key_id, job_id, transport=model_transport)
    client = LLMClient(
        replace(ModelConfig.for_report("opencode-go"), proxy=None),
        transport=guard,
        research_stage_policy=policy,
        user_agent="SAGE-AgentResearch/1.0",
    )
    used, stage = 0, "searching"
    expires = time.monotonic() + max_seconds

    def notify(value):
        nonlocal stage
        stage = value
        if progress is not None:
            progress(stage, used)

    # Keep a real LLMClient under CountedModel: shared context preflight requires
    # that exact type. The per-instance hook acknowledges each invocation before
    # dispatch without wrapping/replacing shared class methods or modules.
    complete = client.complete

    def counted_complete(*args, **kwargs):
        nonlocal used
        used += 1
        if progress is not None:
            progress(stage, used)
        kwargs["retry_rate_limit"] = False
        kwargs["deadline"] = min(kwargs.get("deadline", expires), expires)
        return complete(*args, **kwargs)

    client.complete = counted_complete
    try:
        model = CountedModel(client, Deadline(max_seconds), max_attempts=model_attempts_per_job)
        report = (query_runner or run_query)(
            query,
            days=days,
            model=model,
            max_seconds=max_seconds,
            progress=notify,
            deep_stage_backend="python",
            transport=retrieval_transport,
        )
        return {"status": "complete", "report": report, "model_attempts_used": used}
    finally:
        client.close()
