"""Regression checks for fail-closed screening and retryable model output."""

from types import SimpleNamespace

from test_screen_wiring import FakeLLM, answer, row_for

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.search import planning


def test_incomplete_material_cannot_exclude():
    row = row_for()
    segment = row["segments"][0]
    verdict = answer(
        verdict="irrelevant",
        citations=[{"segment": segment["id"], "quote": segment["text"][:24]}],
    )
    states = (
        "absent",
        "template_only",
        "budget_truncated",
        "source_truncated",
        "source_unknown",
    )
    for state in states:
        row["material_state"] = state
        (result,) = planning.validate_screen([row], [verdict])
        assert result["citations"]
        assert result["verdict"] == "uncertain"
        assert result["outcome"] == "judged", "missing source material is not a model error"
        assert result["gap"] == "material_incomplete_for_exclusion"


def _forged_verdict():
    return {
        "record_id": "p1",
        "verdict": "irrelevant",
        "reason": "Only docs changed",
        "object": "",
        "action": "",
        "consequence": "",
        "gap": "",
        "citations": [{"segment": "s999", "quote": "nonexistent text"}],
    }


class InvalidCitationHarness:
    calls = 0

    def __init__(self, *args, **kwargs):
        pass

    def run_structured(self, role, prompt, user, schema, budget):
        InvalidCitationHarness.calls += 1
        value = SimpleNamespace(record_id="p1", model_dump=_forged_verdict)
        return SimpleNamespace(verdicts=[value])


def test_invalid_evidence_is_retryable(tmp_path, monkeypatch):
    InvalidCitationHarness.calls = 0
    monkeypatch.setattr(planning, "LLMClient", FakeLLM)
    monkeypatch.setattr(planning, "AgentHarness", InvalidCitationHarness)
    model = ModelConfig("https://offline.invalid/v1", "fixture")
    screen = planning.ModelScreen(model, tmp_path)
    row = row_for()

    first = screen([row])
    second = screen([row])
    assert InvalidCitationHarness.calls == 2
    assert first == second
    assert first[0]["verdict"] == "uncertain"
    assert first[0]["outcome"] == "failed"
    assert list(tmp_path.glob("screen-*.failed.json"))
    for path in tmp_path.glob("screen-*.json"):
        assert path.name.endswith(".failed.json")


class IncompleteSourceHarness:
    calls = 0

    def __init__(self, *args, **kwargs):
        pass

    def run_structured(self, role, prompt, user, schema, budget):
        import json

        IncompleteSourceHarness.calls += 1
        (row,) = json.loads(user)
        segment = row["segments"][0]
        value = _forged_verdict()
        value["citations"] = [
            {"segment": segment["id"], "quote": segment["text"][:24]}
        ]
        result = SimpleNamespace(record_id="p1", model_dump=lambda: value)
        return SimpleNamespace(verdicts=[result])


def test_missing_source_caches_uncertain_without_repeated_model_calls(tmp_path, monkeypatch):
    IncompleteSourceHarness.calls = 0
    monkeypatch.setattr(planning, "LLMClient", FakeLLM)
    monkeypatch.setattr(planning, "AgentHarness", IncompleteSourceHarness)
    model = ModelConfig("https://offline.invalid/v1", "fixture")
    screen = planning.ModelScreen(model, tmp_path)
    row = row_for()
    row["material_state"] = "source_unknown"
    first = screen([row])
    second = screen([row])
    assert first == second
    assert first[0]["verdict"] == "uncertain"
    assert first[0]["outcome"] == "judged"
    assert first[0]["gap"] == "material_incomplete_for_exclusion"
    assert IncompleteSourceHarness.calls == 1
    assert list(tmp_path.glob("screen-*.json"))
