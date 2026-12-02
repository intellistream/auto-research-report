"""Only the authorized daily Kimi cap changes; no HTTP or model calls."""

import copy
import json
from contextlib import ExitStack

import pytest
from test_daily_hybrid_routing import OTHER, PAPER, PR, FakeClient, cards, request, setup

from sage_vllm_daily.agents.harness import HarnessError
from sage_vllm_daily.daily_report import model_setup
from sage_vllm_daily.daily_report.model_routing import (
    MAX_DAILY_KIMI_CALLS,
    HybridBudgetExhausted,
    HybridDeepFailed,
    HybridModelGenerator,
)


def state(directory):
    return json.loads((directory / "state.json").read_text(encoding="utf-8"))


def restored(directory, *, limit=12, selected=None):
    flash, deep = FakeClient(selected=selected), FakeClient(deep=True)
    return HybridModelGenerator(flash, deep, max_deep_calls=limit, state_dir=directory), flash, deep


def old_five_call_state(directory):
    selected = [{"subject_id": sid, "reason": "existing allocation"} for sid in (PR, PAPER, OTHER)]
    first, _, deep = setup(selected=selected, max_deep_calls=6, state_dir=directory)
    expected = request(first, "reader_entry")
    request(first, "reader_edit", payload={"review_feedback": "source condition"}, suffix="edit")
    first._generate("summary_day", {"body": "prior"}, "summary:prior", require_json=True)
    deep.error = HarnessError("retained prior failure")
    with pytest.raises(HybridDeepFailed):
        request(first, "reader_entry", OTHER)
    second, _, second_deep = restored(directory, limit=6)
    second.prepare(cards())
    second_deep.error = HarnessError("retained retry failure")
    with pytest.raises(HybridDeepFailed):
        request(second, "reader_entry", OTHER)
    # Starting another original attempt already clears only its ephemeral
    # failure latch, as before. Its charged failure history remains intact.
    third, _, _ = restored(directory, limit=6)
    third.prepare(cards())
    assert state(directory)["deep_calls"] == 5
    return expected


def test_production_factory_uses_twelve_with_original_models_and_three_priorities(
    tmp_path, monkeypatch
):
    instances = []

    class OfflineClient(FakeClient):
        def __init__(self, config, **kwargs):
            super().__init__(deep=config.model == "kimi-k3.1-pro")
            self.config, self.roles, self.trace = config, kwargs.get("roles", {}), kwargs["trace"]
            instances.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(model_setup, "LLMClient", OfflineClient)
    with ExitStack() as stack:
        generator = model_setup.report_generator(stack, FakeClient().config, state_dir=tmp_path)
        assert generator.max_deep_calls == MAX_DAILY_KIMI_CALLS == 12
        assert generator.priority_limit == 3 and generator._reserved_summary == 2
        assert generator.client.config.model == "deepseek-v4.1-flash"
        assert generator.deep_client.config.model == "kimi-k3.1-pro"
        assert generator.deep_client.config.max_tokens == 16384
        assert generator.deep_client.config.timeout_seconds == 240
        assert all(not client.calls for client in instances)


def test_six_to_twelve_reuses_plan_charges_failures_drafted_and_cache(tmp_path):
    expected = old_five_call_state(tmp_path)
    before = state(tmp_path)
    caches = {p.name: p.read_bytes() for p in tmp_path.glob("response-*.json")}
    generator, flash, deep = restored(tmp_path)
    plan = generator.prepare(cards())
    after = state(tmp_path)
    expected_state = copy.deepcopy(before)
    expected_state["priority_plan"]["max_deep_calls"] = 12
    assert after == expected_state
    assert plan["selected"] == before["priority_plan"]["selected"]
    assert not flash.calls and not deep.calls
    assert request(generator, "reader_entry") == expected
    assert not flash.calls and not deep.calls
    assert {p.name: p.read_bytes() for p in tmp_path.glob("response-*.json")} == caches
    assert state(tmp_path)["deep_calls"] == 5


def test_twelve_cap_and_two_summary_slots_survive_retries(tmp_path):
    # Failed deep attempts are still charged, including repeated subjects.
    for index in range(10):
        generator, _, deep = restored(
            tmp_path, selected=[{"subject_id": PR, "reason": "unchanged selected subject"}]
        )
        generator.prepare(cards())
        deep.error = HarnessError("offline charged failure")
        with pytest.raises(HybridDeepFailed):
            request(generator, "reader_entry", payload={"sources": {"s1": str(index)}})
    assert state(tmp_path)["deep_calls"] == 10
    assert len(state(tmp_path)["failures"]) == 10
    generator, _, deep = restored(tmp_path)
    generator.prepare(cards())
    with pytest.raises(HybridBudgetExhausted):
        request(generator, "reader_entry", payload={"sources": {"s1": "eleventh non-summary"}})
    assert not deep.calls
    for index in range(2):
        generator, _, deep = restored(tmp_path)
        generator.prepare(cards())
        generator._generate(
            "summary_day", {"body": str(index)}, f"summary:{index}", require_json=True
        )
        assert len(deep.calls) == 1
    generator, _, deep = restored(tmp_path)
    generator.prepare(cards())
    with pytest.raises(HybridBudgetExhausted):
        generator._generate("summary_day", {"body": "third"}, "summary:third", require_json=True)
    assert not deep.calls
    assert state(tmp_path)["deep_calls"] == 12 and state(tmp_path)["summary_calls"] == 2


@pytest.mark.parametrize("bad", [13, -1, True, 12.0])
def test_cap_rejects_out_of_range_and_noninteger_values(bad):
    with pytest.raises(ValueError, match="max_deep_calls"):
        HybridModelGenerator(FakeClient(), FakeClient(deep=True), max_deep_calls=bad)


def test_new_state_above_six_reloads_without_counter_reset(tmp_path):
    generator, _, _ = setup(max_deep_calls=12, state_dir=tmp_path)
    snapshot = state(tmp_path)
    snapshot.update(deep_calls=12, summary_calls=2)
    snapshot["completed_requests"] = [f"{i:064x}" for i in range(12)]
    snapshot["drafted"] = [f"subject:{i}" for i in range(12)]
    (tmp_path / "state.json").write_text(json.dumps(snapshot), encoding="utf-8")
    second, _, _ = restored(tmp_path)
    assert second._deep_calls == 12 and second._summary_calls == 2
    assert second._completed_requests == set(snapshot["completed_requests"])
    assert second._drafted == set(snapshot["drafted"])


def test_thirteen_charged_calls_in_state_remain_invalid(tmp_path):
    setup(max_deep_calls=12, state_dir=tmp_path)
    snapshot = state(tmp_path)
    snapshot["deep_calls"] = 13
    (tmp_path / "state.json").write_text(json.dumps(snapshot), encoding="utf-8")
    with pytest.raises(RuntimeError, match="hybrid_state_metadata_invalid"):
        restored(tmp_path)


def test_cap_increase_cannot_retry_failed_selection(tmp_path):
    first, flash, _ = setup(max_deep_calls=6, state_dir=tmp_path)
    saved = state(tmp_path)
    saved["priority_plan"]["status"] = "selection_failed"
    (tmp_path / "state.json").write_text(json.dumps(saved), encoding="utf-8")
    second, new_flash, _ = restored(tmp_path)
    with pytest.raises(HarnessError, match="selection_failed"):
        second.prepare(cards())
    assert not new_flash.calls and len(flash.calls) == 1
