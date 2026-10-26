import json
from datetime import date

import pytest

from sage_vllm_daily.pipeline import run_pipeline

DAY = date(2026, 10, 24)


def test_real_sage_offline_pipeline_and_safe_rerun(examples, tmp_path, monkeypatch):
    monkeypatch.delenv("SAGE_CODEX_API_KEY", raising=False)
    runs = [
        run_pipeline(
            examples / "events.json",
            DAY,
            tmp_path,
            annotations_path=examples / "annotations.json",
            synthetic=True,
        )
        for _ in range(2)
    ]
    assert runs[0] != runs[1]
    for destination in runs:
        manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
        report = (destination / "report.md").read_text(encoding="utf-8")
        assert manifest["selected_events"] == 3
        assert manifest["relevant_cards"] == 2
        assert manifest["review_status"] == "needs_review"
        assert manifest["sage_version"] == "0.3.2.4"
        assert "合成样例" in report
        assert "次日事件" not in report
        assert "前日事件" not in report
        assert "修正文档拼写" not in report
        assert len((destination / "cards.jsonl").read_text(encoding="utf-8").splitlines()) == 3
    assert (runs[0] / "report.md").read_bytes() == (runs[1] / "report.md").read_bytes()


def test_incomplete_collection_cannot_look_like_no_updates(snapshot, tmp_path):
    data = snapshot.model_dump(mode="json")
    data.update(collection_complete=False, events=[])
    source = tmp_path / "incomplete.json"
    source.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="incomplete"):
        run_pipeline(source, DAY, tmp_path / "outputs", synthetic=True)
    assert not list(tmp_path.rglob("manifest.json"))


def test_synthetic_input_is_rejected_by_real_run(examples, tmp_path):
    with pytest.raises(ValueError, match="provenance"):
        run_pipeline(examples / "events.json", DAY, tmp_path)


def test_budget_failure_leaves_no_success_manifest(examples, tmp_path):
    with pytest.raises(ValueError, match="budget"):
        run_pipeline(
            examples / "events.json",
            DAY,
            tmp_path,
            annotations_path=examples / "annotations.json",
            synthetic=True,
            max_events=2,
        )
    assert not list(tmp_path.rglob("manifest.json"))
