"""Failure and incomplete-evidence regressions for Issue #38 screening."""

from types import SimpleNamespace

import pytest
from test_screen_wiring import FakeLLM, answer, row_for

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.search import planning


@pytest.mark.parametrize(
    "state",
    [
        "absent",
        "template_only",
        "budget_truncated",
        "source_truncated",
        "source_unknown",
    ],
)
def test_incomplete_material_cannot_exclude(state):
    """A located quote cannot prove there are no changes beyond the material."""
    row = row_for()
    row["material_state"] = state
    segment = row["segments"][0]
    quote = segment["text"][:24]
    result = planning.validate_screen(
        [row],
        [
            answer(
                verdict="irrelevant",
                citations=[{"segment": segment["id"], "quote": quote}],
            )
        ],
    )
    (verdict,) = result
    assert verdict["citations"]
    assert verdict["verdict"] == "uncertain"
    assert verdict["outcome"] == "failed"
    assert verdict["gap"] == "material_incomplete_for_exclusion"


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


def test_invalid_evidence_does_not_cache_success(tmp_path, monkeypatch):
    """An invalid model answer must be retried, not cached as a judgment."""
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
    success = [
        p for p in tmp_path.glob("screen-*.json") if not p.name.endswith(".failed.json")
    ]
    assert not success
