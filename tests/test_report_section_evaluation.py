"""Offline evaluation controls, not assertions about model classification quality."""

import importlib.util
import json
from pathlib import Path

import pytest


@pytest.fixture
def evaluator():
    spec = importlib.util.spec_from_file_location(
        "section_eval", Path(__file__).parents[1] / "scripts/evaluate_report_sections.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def seal(path, evaluator, cases, labels):
    evaluator.write_json(path / "inputs/evaluator_labels.json", labels)
    evaluator.write_json(
        path / "inputs/manifest.json",
        {
            "files": {
                "evaluator_labels.json": evaluator.digest(
                    (path / "inputs/evaluator_labels.json").read_bytes()
                )
            }
        },
    )
    evaluator.write_json(
        path / "manifest.json",
        {
            "cases": cases,
            "status": "completed",
            "input_manifest_sha256": evaluator.digest((path / "inputs/manifest.json").read_bytes()),
            "artifacts_sha256": {
                p.relative_to(path).as_posix(): evaluator.digest(p.read_bytes())
                for p in (path / "cases").rglob("*.json")
            },
        },
    )


def test_all_failures_remain_in_accuracy_denominator(tmp_path, evaluator):
    cases = [{"id": f"case-{i}", "day": "2026-11-02"} for i in range(4)]
    evaluator.write_json(tmp_path / "manifest.json", {"cases": cases})
    for i, (a, b) in enumerate(
        [(None, None), ("decode", "prefill"), ("prefill", "decode"), ("decode", None)]
    ):

        def card(section):
            return (
                {
                    "report_section": {"section_id": section, "status": "confirmed"},
                    "review_status": "auto_passed",
                }
                if section
                else None
            )

        evaluator.write_json(
            tmp_path / "cases" / f"case-{i}" / "result.json", {"initial": card(a), "final": card(b)}
        )
    labels = {"cases": [{"id": row["id"], "expected_section": "decode"} for row in cases]}
    seal(tmp_path, evaluator, cases, labels)
    score = evaluator.summarize(tmp_path, labels)["overall"]
    assert score["planned"] == 4
    assert score["initial_accuracy"] == 0.5
    assert score["final_accuracy"] == 0.25
    assert score["damage_rate"] == 0.5
    assert score["correct_to_missing"] == 1
    assert score["wrong_to_correct"] == 1
    assert score["unconfirmed"] == 2


def test_correct_proposal_is_not_confirmed_or_publishable(tmp_path, evaluator):
    evaluator.write_json(tmp_path / "manifest.json", {"cases": [{"id": "x", "day": "d"}]})
    card = {
        "report_section": {"section_id": "decode", "status": "proposed"},
        "review_status": "pending",
    }
    evaluator.write_json(tmp_path / "cases/x/result.json", {"initial": card, "final": card})
    seal(tmp_path, evaluator, [{"id": "x", "day": "d"}], {"x": "decode"})
    scores = evaluator.summarize(tmp_path, {"x": "decode"})["overall"]
    assert scores["final_correct"] == 1
    assert scores["confirmed_correct"] == scores["report_eligible_correct"] == 0
    assert scores["correction_rate"] is None


def test_source_failure_never_constructs_or_calls_model(tmp_path, evaluator, monkeypatch):
    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.schemas import LoopGuardConfig

    source = tmp_path / "prepared"
    evaluator.write_json(source / "evaluator_labels.json", {"missing": "decode"})
    evaluator.write_json(
        source / "manifest.json",
        {
            "cases": [{"id": "missing", "day": "2026-11-02", "prepared": None}],
            "files": {
                "evaluator_labels.json": evaluator.digest(
                    (source / "evaluator_labels.json").read_bytes()
                )
            },
        },
    )
    monkeypatch.setenv("SAGE_CODEX_API_KEY", "offline-example")
    monkeypatch.setattr(
        evaluator.subprocess,
        "run",
        lambda *a, **k: type("Response", (), {"stdout": "", "returncode": 1})(),
    )
    monkeypatch.setattr(evaluator, "run_case", lambda *a, **k: pytest.fail("model path used"))
    destination = tmp_path / "run"
    evaluator.run(
        source,
        destination,
        ModelConfig(base_url="https://unused.invalid", model="unused"),
        LoopGuardConfig(max_tokens_per_card=10, max_tool_calls_per_card=1, max_seconds_per_card=1),
        1,
    )
    result = json.loads((destination / "cases/missing/result.json").read_text(encoding="utf-8"))
    assert result["error"]["stage"] == "source"
    assert evaluator.summarize(destination, {"missing": "decode"})["overall"]["planned"] == 1
    with pytest.raises(FileExistsError):
        evaluator.run(
            source,
            destination,
            ModelConfig(base_url="https://unused.invalid", model="unused"),
            LoopGuardConfig(
                max_tokens_per_card=10, max_tool_calls_per_card=1, max_seconds_per_card=1
            ),
            1,
        )


@pytest.mark.parametrize("change", ["status", "result", "labels"])
def test_scoring_rejects_invalid_or_tampered_runs(tmp_path, evaluator, change):
    evaluator.write_json(tmp_path / "cases/x/result.json", {"initial": None, "final": None})
    seal(tmp_path, evaluator, [{"id": "x", "day": "d"}], {"x": "decode"})
    labels = {"x": "decode"}
    if change == "status":
        manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
        manifest["status"] = "invalid_implementation_changed"
        evaluator.write_json(tmp_path / "manifest.json", manifest)
    elif change == "result":
        evaluator.write_json(tmp_path / "cases/x/result.json", {"initial": {}, "final": {}})
    else:
        labels["x"] = "prefill"
    with pytest.raises(ValueError):
        evaluator.summarize(tmp_path, labels)
