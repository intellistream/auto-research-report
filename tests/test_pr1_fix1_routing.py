"""Selector failure decisions use real LLMClient receipts over offline MockTransport."""

import copy
import json
from dataclasses import replace

import httpx
import pytest
from test_daily_hybrid_routing import cards

from sage_vllm_daily.agents.harness import HarnessError, LLMClient, RoleConfig
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.daily_report.model_routing import HybridModelGenerator

KEY = "offline-selector-test-key"


def clients(handler, deep_calls):
    config = ModelConfig(
        base_url="https://offline.invalid/v1", provider="opencode-go", model="deepseek-v4.1-flash"
    )
    flash = LLMClient(config, api_key=KEY, transport=httpx.MockTransport(handler))

    def never(request):
        deep_calls.append(request)
        raise AssertionError(
            "Selector failure cannot change authorized models or spend deep budget"
        )

    deep = LLMClient(
        replace(config, model="kimi-k3.1-pro", thinking=True),
        api_key=KEY,
        transport=httpx.MockTransport(never),
    )
    return flash, deep


@pytest.mark.parametrize(
    "case,safe",
    [
        ("connect", True),
        ("connect_after_headers", False),
        ("read", False),
        ("write", False),
        ("429_known", True),
        ("503_known", True),
        ("500_known", True),
        ("429_unknown", False),
        ("503_unknown", False),
        ("401", False),
        ("403", False),
        ("credential", False),
        ("configuration", False),
    ],
)
def test_real_selector_sent_and_billing_matrix_survives_reload(tmp_path, case, safe):
    calls, deep_calls = [], []

    def handler(request):
        calls.append(request)
        if case.startswith("connect"):
            if case == "connect_after_headers":
                request.extensions["trace"]("http11.send_request_headers.started", {})
            raise httpx.ConnectTimeout("offline connection unavailable", request=request)
        if case in {"read", "write"}:
            request.extensions["trace"]("http11.send_request_body.started", {})
            raise (httpx.ReadTimeout if case == "read" else httpx.WriteTimeout)(
                "offline sent request", request=request
            )
        if case == "credential":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": json.dumps({"selected": [], "secret": KEY})},
                        }
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                },
            )
        code = int(case.split("_")[0])
        body = {"error": "explicit rejection"}
        if case.endswith("_known"):
            body["usage"] = {"opencode": {"billing_source": "go", "allowance": 0.0}}
        return httpx.Response(code, json=body, headers={"retry-after": "0"})

    flash, deep = clients(handler, deep_calls)
    if case == "configuration":
        flash.roles["research"] = RoleConfig(model="unauthorized-model")
    generator = HybridModelGenerator(flash, deep, max_deep_calls=6, state_dir=tmp_path)
    if safe:
        plan = generator.prepare(cards())
        assert plan["priority_selection_skipped"] is True and plan["selected"] == []
        assert plan["delivery_state"]["usage"] in {"none", "known"}
    else:
        with pytest.raises(HarnessError, match="hybrid_priority_selection_failed"):
            generator.prepare(cards())
        plan = copy.deepcopy(generator.priority_plan)
        assert "priority_selection_skipped" not in plan
    expected_calls = 0 if case == "configuration" else 1
    assert len(calls) == expected_calls and not deep_calls
    assert generator._deep_calls == 0 and generator.max_deep_calls == 6
    state = json.loads((tmp_path / "state.json").read_bytes())
    assert state["deep_calls"] == state["summary_calls"] == 0
    restored = HybridModelGenerator(flash, deep, max_deep_calls=6, state_dir=tmp_path)
    if safe:
        assert restored.prepare(cards()) == plan
        route = restored._request_client(
            "reader_entry",
            {},
            "reader-entry:" + cards()[0]["event"]["subject_id"] + ":draft",
            "research",
        )
        assert route.client is flash
    else:
        with pytest.raises(HarnessError, match="hybrid_priority_selection_failed"):
            restored.prepare(cards())
    assert len(calls) == expected_calls and not deep_calls
    if case in {"read", "write", "connect_after_headers"}:
        assert flash.trace.records[-1]["usage_unknown"] is True
        assert plan["delivery_state"]["retry_safe"] is False
    if case == "connect":
        assert not flash.trace.records[-1].get("usage_unknown", False)
        assert plan["delivery_state"] == {"stage": "not_sent", "usage": "none", "retry_safe": True}
    flash.close()
    deep.close()


def test_corrupt_budget_and_forged_skip_proof_hard_stop_before_transport(tmp_path):
    calls, deep_calls = [], []

    def reject(request):
        calls.append(request)
        raise httpx.ConnectTimeout("offline", request=request)

    flash, deep = clients(reject, deep_calls)
    generator = HybridModelGenerator(flash, deep, state_dir=tmp_path)
    generator.prepare(cards())
    path = tmp_path / "state.json"
    state = json.loads(path.read_bytes())
    for corrupt in ("budget", "unknown", "unsafe", "auth"):
        changed = copy.deepcopy(state)
        if corrupt == "budget":
            changed["deep_calls"] = -1
        else:
            changed["priority_plan"]["delivery_state"] = {
                "stage": "server_rejected",
                "usage": "unknown" if corrupt == "unknown" else "known",
                "retry_safe": corrupt != "unsafe",
                "http_status": 401 if corrupt == "auth" else 503,
                "billing_source": "go",
                "amount_usd": 0,
            }
        path.write_text(json.dumps(changed), encoding="utf-8")
        with pytest.raises(RuntimeError, match="hybrid_state"):
            HybridModelGenerator(flash, deep, state_dir=tmp_path)
        assert len(calls) == 1 and not deep_calls
    flash.close()
    deep.close()


def test_missing_authorization_and_invalid_client_configuration_never_send():
    calls = []
    config = ModelConfig(
        base_url="https://offline.invalid/v1", provider="opencode-go", model="deepseek-v4.1-flash"
    )
    transport = httpx.MockTransport(lambda request: calls.append(request))
    with pytest.raises(ValueError, match="API key is missing"):
        LLMClient(config, api_key="", transport=transport)
    with pytest.raises(ValueError, match="Unknown agent role"):
        LLMClient(config, api_key=KEY, transport=transport, roles={"unknown": RoleConfig()})
    assert calls == []
