"""Offline routing tests: no HTTP transport or credentials are needed."""

import copy
import json
from dataclasses import replace
from pathlib import Path

import pytest

from sage_vllm_daily.agents.harness import Budget, HarnessError, LLMResponse
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.model_routing import (
    HybridBudgetExhausted,
    HybridDeepFailed,
    HybridModelGenerator,
)
from sage_vllm_daily.evidence import EvidenceCardV2
from sage_vllm_daily.schemas import EvidenceCard

PR = "github:vllm-project/vllm:pr:123"
PAPER = "arxiv:2611.01234"
OTHER = "github:vllm-project/vllm:pr:1234"


class FakeClient:
    def __init__(self, *, deep=False, selected=None):
        self.config = ModelConfig(
            base_url="https://invalid.example/v1",
            provider="opencode-go",
            model="kimi-k3.1-pro" if deep else "deepseek-v4.1-flash",
            thinking=deep,
        )
        self.calls = []
        self.selected = selected or []
        self.error = None

    def complete(self, role, messages, budget, **kwargs):
        self.calls.append({"role": role, "messages": copy.deepcopy(messages), **kwargs})
        if self.error:
            raise self.error
        if "selection_limit" in messages[-1]["content"]:
            content = json.dumps({"selected": self.selected})
        else:
            content = '{"text":"offline draft"}'
        return LLMResponse({"role": "assistant", "content": content}, len(self.calls) - 1)


def cards():
    return [
        {
            "event": {
                "subject_id": sid,
                "subject_type": kind,
                "title": "Candidate",
                "body": "source " * 300,
            },
            "analysis": {"mechanism": "unverified claim", "unused_huge_field": "x" * 10000},
            "evidence_items": [{"body": "not sent to selector" * 1000}],
        }
        for sid, kind in [(PR, "pull_request"), (PAPER, "paper"), (OTHER, "pull_request")]
    ]


def setup(*, selected=None, **kwargs):
    selected = (
        selected if selected is not None else [{"subject_id": PR, "reason": "technical tradeoff"}]
    )
    flash = FakeClient(selected=selected)
    deep = FakeClient(deep=True)
    generator = HybridModelGenerator(flash, deep, **kwargs)
    generator.prepare(cards())
    return generator, flash, deep


def request(generator, prompt, sid=PR, *, payload=None, suffix="draft", role="research"):
    return generator._generate(
        prompt,
        payload if payload is not None else {"sources": {"s1": "actual source"}},
        f"reader-entry:{sid}:{suffix}",
        require_json=True,
        role=role,
    )


def test_prepare_is_once_bounded_and_keeps_paper_candidates():
    generator, flash, _ = setup(
        selected=[{"subject_id": PAPER, "reason": "inference scheduling study"}]
    )
    original = cards()
    assert generator.prepare(original) is generator.priority_plan
    assert len(flash.calls) == 1
    text = flash.calls[0]["messages"][-1]["content"]
    assert PAPER in text
    assert "unused_huge_field" not in text
    assert "not sent to selector" not in text
    assert len(text) < 5000
    assert generator.priority_plan["selected"][0]["subject_id"] == PAPER
    assert cards() == original
    json.dumps(generator.priority_plan)
    changed = cards()
    changed[0]["event"]["body"] += "new source"
    with pytest.raises(ValueError, match="different report inputs"):
        generator.prepare(changed)


@pytest.mark.parametrize(
    "selected",
    [
        [{"subject_id": "invented", "reason": "test"}],
        [{"subject_id": PR, "reason": "test"}] * 2,
        [{"subject_id": PR, "reason": ""}],
        [{"subject_id": PR, "reason": "test", "verified": True}],
        [{"subject_id": sid, "reason": "test"} for sid in (PR, PAPER, OTHER, "extra")],
    ],
)
def test_selector_rejects_invalid_plan_without_another_paid_attempt(selected):
    flash, deep = FakeClient(selected=selected), FakeClient(deep=True)
    generator = HybridModelGenerator(flash, deep)
    with pytest.raises(HarnessError, match="selection_failed"):
        generator.prepare(cards())
    with pytest.raises(HarnessError, match="selection_failed"):
        generator.prepare(cards())
    assert len(flash.calls) == 1
    assert generator.priority_plan["status"] == "selection_failed"
    assert not deep.calls


def test_only_priority_writing_and_global_summary_use_kimi():
    generator, flash, deep = setup()
    request(generator, "reader_entry")
    request(generator, "reader_entry", OTHER)
    request(generator, "reader_entry", PAPER)
    assert generator.routes[-1]["model"] == "deepseek-v4.1-flash"
    for prompt in (
        "reader_review",
        "reader_evidence",
        "fact_extract",
        "summary_bound_review",
        "grouping",
    ):
        # Route inspection avoids coupling these checks to unrelated template contracts.
        routed = generator._request_client(prompt, {}, f"review:{PR}", "research")
        assert routed.client is flash
    assert generator._request_client("reader_entry", {}, f"review:{PR}", "review").client is flash
    generator._generate(
        "summary_day", {"body": "day source"}, "daily-summary:bound", require_json=True
    )
    assert len(deep.calls) == 2
    assert all(call["retry_rate_limit"] is False for call in deep.calls)
    assert generator.routes[-1]["reason"] == "global_summary"
    assert generator.routes[-2]["model"] == "deepseek-v4.1-flash"
    assert len(flash.calls) == 3


def test_cache_reuses_exact_messages_but_changes_in_sources_or_correction_miss():
    generator, _, deep = setup()
    first = request(generator, "reader_entry")
    assert request(generator, "reader_entry") == first
    assert len(deep.calls) == 1
    assert generator.routes[-1]["cache_hit"] is True
    request(
        generator,
        "reader_edit",
        payload={"sources": {"s1": "changed source"}, "review_feedback": "missing condition"},
        suffix="edit",
    )
    assert len(deep.calls) == 2
    assert generator.routes[-1]["request_hash"] != generator.routes[-2]["request_hash"]
    # Correction is part of the actual system message and therefore the request hash.
    generator._generate("summary_day", {"body": "same"}, "summary", require_json=True)
    generator._generate(
        "summary_day",
        {"body": "same"},
        "summary",
        require_json=True,
        correction="Repair a missing scope.",
    )
    assert len(deep.calls) == 4


def test_reserves_two_summary_calls_and_limits_one_deep_repair_per_subject():
    selected = [
        {"subject_id": sid, "reason": "technical significance"} for sid in (PR, PAPER, OTHER)
    ]
    generator, flash, deep = setup(selected=selected)
    for sid in (PR, PAPER, OTHER):
        request(generator, "reader_entry", sid)
    revision = {"review_feedback": "missing source-supported condition", "sources": {"s1": "scope"}}
    request(generator, "reader_edit", PR, payload=revision, suffix="edit")
    request(generator, "reader_edit", PAPER, payload=revision, suffix="edit")
    assert generator.routes[-1]["reason"] == "routine_repair_after_deep"
    assert generator.routes[-1]["model"] == flash.config.model
    request(generator, "reader_single", PR, payload=revision, suffix="single")
    assert generator.routes[-1]["model"] == flash.config.model
    for i in range(2):
        generator._generate("summary_day", {"body": str(i)}, f"summary:{i}", require_json=True)
    assert len(deep.calls) == 6
    with pytest.raises(HybridBudgetExhausted, match="budget_exhausted"):
        generator._generate("summary_day", {"body": "third"}, "summary:third", require_json=True)
    assert len(deep.calls) == 6
    assert generator.routes[-1]["status"] == "budget_exhausted"


def test_early_repairs_cannot_spend_an_unwritten_priority_first_draft():
    selected = [
        {"subject_id": sid, "reason": "technical significance"} for sid in (PR, PAPER, OTHER)
    ]
    generator, flash, deep = setup(selected=selected)
    revision = {"review_feedback": "missing source-supported condition"}
    for sid in (PR, PAPER):
        request(generator, "reader_entry", sid)
        request(generator, "reader_edit", sid, payload=revision, suffix="edit")
    assert generator.routes[-1]["model"] == flash.config.model
    request(generator, "reader_entry", OTHER)
    for i in range(2):
        generator._generate("summary_day", {"body": str(i)}, f"summary:{i}", require_json=True)
    assert len(deep.calls) == 6
    assert sum(route["reason"] == "priority_draft" for route in generator.routes) == 3


def test_real_paper_evidence_card_shape_uses_writer_card_identity():
    path = Path(__file__).resolve().parents[1] / "examples/evidence/paper-cake.json"
    paper = EvidenceCardV2.model_validate_json(path.read_text(encoding="utf-8"))
    original = paper.model_dump(mode="json")
    flash = FakeClient(
        selected=[{"subject_id": paper.card_id, "reason": "source-backed paper analysis"}]
    )
    deep = FakeClient(deep=True)
    generator = HybridModelGenerator(flash, deep)
    generator.prepare([original])
    request(generator, "reader_entry", paper.card_id)
    assert len(deep.calls) == 1
    assert original == paper.model_dump(mode="json")
    assert generator.priority_plan["selected"][0]["subject_id"] == paper.card_id
    assert '"subject_type": "paper"' in flash.calls[0]["messages"][-1]["content"]


def test_required_first_draft_cannot_silently_fall_back_when_budget_is_reserved():
    generator, _, deep = setup(max_deep_calls=2)
    with pytest.raises(HybridBudgetExhausted):
        request(generator, "reader_entry")
    assert not deep.calls
    assert generator.routes[-1]["model"] == deep.config.model


def test_deep_failure_is_audited_and_not_hidden_by_flash_repair():
    generator, flash, deep = setup()
    deep.error = HarnessError("offline timeout")
    with pytest.raises(HybridDeepFailed, match="deep_model_failed") as caught:
        request(generator, "reader_entry")
    assert isinstance(caught.value.__cause__, HarnessError)
    assert generator.routes[-1]["status"] == "failed"
    with pytest.raises(HybridDeepFailed, match="deep_model_failed"):
        request(
            generator, "reader_edit", payload={"review_feedback": "missing facts"}, suffix="repair"
        )
    assert len(flash.calls) == 1
    assert len(deep.calls) == 1
    assert "actual source" not in json.dumps(generator.routes)


def test_real_reader_entry_stops_on_deep_failure_without_flash_repairs():
    generator, flash, deep = setup()
    deep.error = HarnessError("Model transport failed")
    with pytest.raises(HybridDeepFailed, match="deep_model_failed"):
        generator.write_reader_entry(
            PR,
            {
                "description": "The request scheduler used a shared queue. The change adds a separate queue for delayed requests."
            },
        )
    assert len(flash.calls) == 1  # Priority selection only; no evidence/repair calls.
    assert len(deep.calls) == 1
    assert generator.routes[-1]["status"] == "failed"
    assert generator.routes[-1]["error_type"] == "HarnessError"


def test_real_reader_entry_stops_on_required_budget_exhaustion():
    generator, flash, deep = setup(max_deep_calls=2)
    with pytest.raises(HybridBudgetExhausted, match="budget_exhausted"):
        generator.write_reader_entry(
            PR, {"description": "The scheduler now isolates delayed requests in a separate queue."}
        )
    assert len(flash.calls) == 1
    assert not deep.calls


def test_validated_summary_does_not_swallow_a_deep_failure():
    generator, flash, deep = setup()
    deep.error = HarnessError("Model transport failed")
    with pytest.raises(HybridDeepFailed, match="deep_model_failed"):
        generator._validated(
            "summary_day",
            {"body": "source"},
            "summary:required",
            lambda text: text,
            "fallback",
            require_json=True,
        )
    assert len(flash.calls) == 1
    assert len(deep.calls) == 1


def test_preflight_and_disabled_selection():
    flash, deep = FakeClient(), FakeClient(deep=True)
    with pytest.raises(ValueError, match="thinking enabled"):
        HybridModelGenerator(flash, flash)
    deep.config = replace(deep.config, thinking=False)
    with pytest.raises(ValueError, match="thinking enabled"):
        HybridModelGenerator(flash, deep)
    generator = HybridModelGenerator(flash, FakeClient(deep=True), priority_limit=0)
    assert generator.prepare(cards())["status"] == "disabled"
    assert not flash.calls
    generator = HybridModelGenerator(flash, FakeClient(deep=True))
    with pytest.raises(HarnessError, match="not_prepared"):
        request(generator, "reader_entry")


def test_base_generator_hook_keeps_existing_client():
    flash = FakeClient()
    generator = ModelGenerator(flash)
    assert generator._request_client("reader_entry", {}, "entry", "research") is flash
    # The small client proxy delegates the same method signature, including a real budget.
    hybrid, _, deep = setup()
    proxy = hybrid._request_client("reader_entry", {}, f"reader-entry:{PR}:draft", "research")
    response = proxy.complete(
        "research", [{"role": "user", "content": "source"}], Budget("test"), require_json=True
    )
    assert response.message["content"] == '{"text":"offline draft"}'
    assert len(deep.calls) == 1


def test_unprepared_generator_allows_flash_only_preparation_stages():
    flash, deep = FakeClient(), FakeClient(deep=True)
    generator = HybridModelGenerator(flash, deep)
    assert generator._request_client("grouping", {}, "group", "research").client is flash
    assert generator._request_client("fact_extract", {}, "extract", "review").client is flash
    assert generator._request_client("reader_entry", {}, "entry", "review").client is flash
    with pytest.raises(HarnessError, match="not_prepared"):
        generator._request_client("summary_day", {}, "summary", "research")


def test_real_legacy_event_id_card_uses_schema_card_identity():
    path = Path(__file__).resolve().parents[1] / "examples/card-report/live/vllm-65310.card.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    card = EvidenceCard.model_validate(raw)
    assert "subject_id" not in raw["event"]
    flash = FakeClient(selected=[{"subject_id": card.card_id, "reason": "important kernel change"}])
    deep = FakeClient(deep=True)
    generator = HybridModelGenerator(flash, deep)
    generator.prepare([raw])
    request(generator, "reader_entry", card.card_id)
    assert len(deep.calls) == 1


def test_persistent_plan_and_exact_deep_response_survive_a_new_instance(tmp_path):
    first, flash, deep = setup(state_dir=tmp_path)
    original_complete = deep.complete

    def response_with_private_thinking(*args, **kwargs):
        response = original_complete(*args, **kwargs)
        response.message["reasoning_content"] = "PRIVATE_REASONING_NEVER_PERSIST"
        return response

    deep.complete = response_with_private_thinking
    expected = request(first, "reader_entry")
    assert len(flash.calls) == len(deep.calls) == 1
    second_flash, second_deep = FakeClient(), FakeClient(deep=True)
    second = HybridModelGenerator(second_flash, second_deep, state_dir=tmp_path)
    assert second.prepare(cards()) == first.priority_plan
    assert request(second, "reader_entry") == expected
    assert not second_flash.calls and not second_deep.calls
    assert second.routes[-1]["cache_hit"] is True
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["deep_calls"] == 1
    stored = "\n".join(path.read_text(encoding="utf-8") for path in tmp_path.glob("*.json"))
    assert "PRIVATE_REASONING_NEVER_PERSIST" not in stored
    assert "reasoning_content" not in stored
    assert "actual source" not in stored
    assert (
        len(list(tmp_path.glob("response-*.json"))) == 1
    )  # Flash selection is not cached to disk.


def test_changed_sources_reselect_without_resetting_daily_charges(tmp_path):
    first, _, _ = setup(state_dir=tmp_path)
    request(first, "reader_entry")
    changed = cards()
    changed[0]["event"]["body"] = "Changed raw source"
    flash = FakeClient(selected=[{"subject_id": PR, "reason": "changed source needs reading"}])
    deep = FakeClient(deep=True)
    second = HybridModelGenerator(flash, deep, state_dir=tmp_path)
    second.prepare(changed)
    request(second, "reader_entry", payload={"sources": {"s1": "Changed raw source"}})
    assert len(flash.calls) == len(deep.calls) == 1
    assert second.routes[-1]["cache_hit"] is False
    assert json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["deep_calls"] == 2


def test_persistent_failures_allow_a_bounded_retry_but_stop_the_failed_attempt(tmp_path):
    first, _, first_deep = setup(state_dir=tmp_path)
    first_deep.error = HarnessError("offline transport failure")
    with pytest.raises(HybridDeepFailed):
        request(first, "reader_entry")
    with pytest.raises(HybridDeepFailed):
        request(first, "reader_entry")
    assert len(first_deep.calls) == 1
    flash, deep = FakeClient(), FakeClient(deep=True)
    second = HybridModelGenerator(flash, deep, state_dir=tmp_path)
    second.prepare(cards())
    request(second, "reader_entry")
    assert not flash.calls and len(deep.calls) == 1
    assert second.routes[-1]["reason"] == "priority_draft"
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["deep_calls"] == 2
    assert state["failures"][0]["error_type"] == "HarnessError"
    assert state["failures"][0]["stage"] == "priority_draft"


def test_pending_request_is_charged_before_dispatch_and_crash_does_not_reset_it(tmp_path):
    class SimulatedCrash(BaseException):
        pass

    first, _, deep = setup(state_dir=tmp_path)

    def crash(*args, **kwargs):
        state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
        assert state["deep_calls"] == 1
        assert state["pending"]["stage"] == "priority_draft"
        raise SimulatedCrash()

    deep.complete = crash
    with pytest.raises(SimulatedCrash):
        request(first, "reader_entry")
    flash, retried_deep = FakeClient(), FakeClient(deep=True)
    second = HybridModelGenerator(flash, retried_deep, state_dir=tmp_path)
    second.prepare(cards())
    request(second, "reader_entry")
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["deep_calls"] == 2
    assert state["failures"][0]["error_type"] == "interrupted_request"
    assert state["pending"] is None


def test_daily_six_call_cap_survives_repeated_instances(tmp_path):
    selected = [{"subject_id": sid, "reason": "important"} for sid in (PR, PAPER, OTHER)]
    for index in range(7):
        flash, deep = FakeClient(selected=selected), FakeClient(deep=True)
        generator = HybridModelGenerator(flash, deep, state_dir=tmp_path)
        generator.prepare(cards())
        if index < 3:
            request(generator, "reader_entry", (PR, PAPER, OTHER)[index])
        elif index == 3:
            request(
                generator,
                "reader_edit",
                payload={"review_feedback": "missing condition"},
                suffix="edit",
            )
        elif index < 6:
            generator._generate(
                "summary_day", {"body": str(index)}, f"summary:{index}", require_json=True
            )
        else:
            with pytest.raises(HybridBudgetExhausted):
                generator._generate(
                    "summary_day", {"body": "over budget"}, "summary:over", require_json=True
                )
            assert not deep.calls
    assert json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["deep_calls"] == 6


@pytest.mark.parametrize("contents", ["{}", "x" * (65536 + 1)], ids=["invalid-schema", "oversized"])
def test_invalid_or_oversized_persistent_state_is_rejected(tmp_path, contents):
    (tmp_path / "state.json").write_text(contents, encoding="utf-8")
    with pytest.raises(RuntimeError, match="hybrid_state"):
        HybridModelGenerator(FakeClient(), FakeClient(deep=True), state_dir=tmp_path)


def test_state_symlink_is_rejected(tmp_path):
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    try:
        (tmp_path / "state.json").symlink_to(target)
    except OSError:
        pytest.skip("Symlinks unavailable on this test host")
    with pytest.raises(RuntimeError, match="symlink_rejected"):
        HybridModelGenerator(FakeClient(), FakeClient(deep=True), state_dir=tmp_path)
