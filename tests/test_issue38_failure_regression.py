"""Regression checks for fail-closed screening and retryable model output."""

import hashlib
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from test_screen_wiring import FakeLLM, answer, row_for

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.search import planning
from sage_vllm_daily.retrieval.contracts import ScreeningReceipt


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
        value["citations"] = [{"segment": segment["id"], "quote": segment["text"][:24]}]
        result = SimpleNamespace(record_id="p1", model_dump=lambda: value)
        return SimpleNamespace(verdicts=[result])


def test_missing_source_caches_uncertain(tmp_path, monkeypatch):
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


def test_receipt_cannot_relabel_incomplete_material_as_judged_irrelevant():
    quote = "Only docs"
    data = {
        "record_id": "github:pull:vllm-project/vllm:1",
        "verdict": "irrelevant",
        "reason": "Only documentation changed",
        "outcome": "judged",
        "input_sha256": "0" * 64,
        "policy_version": "model-screen-v2",
        "citations": [
            {
                "segment_id": "s1",
                "quote": quote,
                "start": 0,
                "end": len(quote),
                "sha256": hashlib.sha256(quote.encode()).hexdigest(),
            }
        ],
    }
    for state in (
        "absent",
        "template_only",
        "budget_truncated",
        "source_truncated",
        "source_unknown",
    ):
        with pytest.raises(ValidationError, match="incomplete source"):
            ScreeningReceipt.model_validate({**data, "material_state": state})
    valid = ScreeningReceipt.model_validate({**data, "material_state": "complete"})
    assert valid.excludes


def test_mixed_valid_and_fabricated_exclusion_citations_fail_closed():
    row = row_for()
    segment = row["segments"][0]
    good = {"segment": segment["id"], "quote": segment["text"][:24]}
    bad = {"segment": "s999", "quote": "not part of this PR"}
    (result,) = planning.validate_screen(
        [row], [answer(verdict="irrelevant", citations=[good, bad])]
    )
    assert result["citations"], "the first quote must locate correctly"
    assert result["rejected_citations"], "the forged quote must be visible"
    assert result["verdict"] == "uncertain"
    assert result["outcome"] == "failed"
    assert result["gap"].startswith("citation_invalid:")
