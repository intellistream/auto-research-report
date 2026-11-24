"""Controls for the paired classifier evaluator; no model quality assertions."""

import importlib.util
from pathlib import Path

import pytest


@pytest.fixture
def evaluator(monkeypatch):
    scripts = Path(__file__).parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location(
        "feedback_eval", scripts / "evaluate_section_feedback.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pacer_shares_start_times_and_closes_database(evaluator, tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(evaluator.time, "time", lambda: clock[0])
    monkeypatch.setattr(
        evaluator.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    path = tmp_path / "pace.sqlite3"
    evaluator.SharedPacer(path)(None)
    evaluator.SharedPacer(path)(None)
    assert clock[0] == 106
    path.unlink()  # Windows rejects this if either connection still owns its handle.


def test_scorer_keeps_nested_github_identities_and_uncertain_reference(evaluator, tmp_path):
    identities = ["github:pull:vllm-project/vllm:1", "github:pull:vllm-project/vllm:2"]
    evaluator.write_json(tmp_path / "scorer-labels.json", dict(zip(identities, ["decode", None])))
    for identity in identities:
        for variant in ("old", "new"):
            card = {
                "analysis": {"text": "10 ms at batch=1"},
                "report_section": {"section_id": "decode"},
            }
            evaluator.write_json(
                tmp_path / "cases" / identity.replace(":", "_") / variant / "result.json",
                dict(
                    case_id=identity,
                    cohort="heldout",
                    initial=card,
                    final=card,
                    initial_usage=dict(tokens=1, seconds=2),
                    usage=dict(tokens=4, seconds=5),
                    model_responses=1,
                    valid_section_verification=True,
                    preservation=evaluator.repair.preservation(card, card),
                ),
            )
            trace = tmp_path / "cases" / identity.replace(":", "_") / variant / "trace.jsonl"
            trace.write_text('{"kind":"llm","tokens":3}\n', encoding="utf-8")
    evaluator.write_json(
        tmp_path / "manifest.json",
        dict(
            status="completed",
            artifacts_sha256={},
            cases=[dict(case_id=identity) for identity in identities],
        ),
    )
    score = evaluator.score(tmp_path)["heldout"]["new"]
    assert score["planned_all"] == 2 and score["planned"] == 1
    assert score["correct"] == 1 and score["ambiguous_false_confirmation"] == 1
    assert score["incremental_tokens"] == 6
    assert score["non_section_preserved_all"] == 2
    assert score["returned_outputs"] == 2
    assert score["model_attempts"] == 2


def test_scorer_rejects_a_missing_pair_instead_of_shrinking_the_denominator(evaluator, tmp_path):
    evaluator.write_json(
        tmp_path / "manifest.json",
        dict(
            status="completed",
            artifacts_sha256={},
            cases=[dict(case_id="missing")],
        ),
    )
    evaluator.write_json(tmp_path / "scorer-labels.json", dict(missing="decode"))
    with pytest.raises(AssertionError):
        evaluator.score(tmp_path)


def test_scorer_rejects_duplicate_identities_even_when_the_set_matches(evaluator, tmp_path):
    evaluator.write_json(
        tmp_path / "manifest.json",
        dict(status="completed", artifacts_sha256={}, cases=[dict(case_id="same")]),
    )
    evaluator.write_json(tmp_path / "scorer-labels.json", dict(same="decode"))
    for folder in ("first", "duplicate"):
        evaluator.write_json(tmp_path / "cases" / folder / "old/result.json", dict(case_id="same"))
    with pytest.raises(AssertionError):
        evaluator.score(tmp_path)
