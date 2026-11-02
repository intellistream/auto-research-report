import importlib.util
import json
from pathlib import Path


def exporter():
    spec = importlib.util.spec_from_file_location(
        "ablation_export", Path(__file__).parents[1] / "scripts/export_prompt_ablation.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_missing_and_node_errors_remain_in_denominator(tmp_path):
    original = {"analysis": {"problem": "original"}}
    source = tmp_path / "input.json"
    source.write_text(json.dumps(original), encoding="utf-8")
    manifest = {
        "treatments": {"new": "unused"},
        "repeats": 3,
        "cases": [{"id": "case", "input": str(source)}],
        "initial_attempts": 3,
        "initial_failures": 2,
    }
    row = {
        "error": None,
        "final_card": {**original, "review_status": "auto_passed"},
        "review_log": [{"guard": "node_error"}],
        "usage": {"tokens": 8},
    }
    (tmp_path / "case-0-new.json").write_text(json.dumps(row), encoding="utf-8")
    summary = exporter().summarize(manifest, tmp_path)
    assert summary["arms"]["new"] == dict(
        expected=3,
        completed=1,
        missing=2,
        execution_error=1,
        passed=0,
        changed_analysis=0,
        tokens=8,
    )
    assert summary["human_edit_seconds"] is None


def test_blind_packet_does_not_expose_treatment_names(tmp_path):
    original = {
        "event": {"title": "Example", "body": "Evidence"},
        "analysis": {"problem": "Original"},
    }
    source = tmp_path / "input.json"
    source.write_text(json.dumps(original), encoding="utf-8")
    manifest = {"repeats": 1, "cases": [{"id": "case", "input": str(source)}]}
    row = {"final_card": original}
    for arm in ("old", "new"):
        (tmp_path / f"case-0-{arm}.json").write_text(json.dumps(row), encoding="utf-8")
    rows, key = exporter().packet(manifest, tmp_path)
    assert len(rows) == len(key) == 2
    assert all(set(row) == {"id", "source", "title", "left", "right"} for row in rows)
    assert all(
        {value["left"], value["right"]} in ({"old", "new"}, {"no_loop", "new"})
        for value in key.values()
    )
