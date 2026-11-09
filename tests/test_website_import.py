"""Local import boundary tests; all bundles constructed here are test fixtures."""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "website_importer", ROOT / "scripts/site/import-report.py"
)
importer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(importer)


def bundle(tmp_path, *, pending=False):
    source = tmp_path / "source"
    source.mkdir()
    fixture = "pending" if pending else "normal"
    report = importer.read(ROOT / f"tests/fixtures/site/{fixture}/report.json")
    if pending:
        report["summary"] = ""
        for chapter in report["chapters"]:
            for group in chapter["groups"]:
                for entry in group["entries"]:
                    entry["card"]["needs_review"] = True
                    entry["card"]["content"]["diagram_nodes"] = []
                    entry["card"]["content"]["body_source"] = "analysis_projection"
        report["diagram_numbers"] = {k: [] for k in report["diagram_numbers"]}
    importer.write(source / "report.json", report)
    (source / "report.md").write_text("fixture-only markdown")
    importer.write(
        source / "manifest.json",
        {
            "schema_version": "daily-report-run/0.1",
            "status": "partial_draft" if pending else "completed_program_checks",
            "synthetic": report["synthetic"],
            "semantic_quality": "not_assessed",
            "input_sha256": "fixture-input",
            "artifacts": {n: importer.sha(source / n) for n in ["report.json", "report.md"]},
        },
    )
    return source


def test_import_is_idempotent_and_keeps_source_unchanged(tmp_path):
    source = bundle(tmp_path)
    before = importer.sha(source / "report.json")
    public = tmp_path / "public"
    first = importer.import_report(source, public)
    again = importer.import_report(source, public)
    assert first == again
    assert len(importer.read(public / "catalog.json")["items"]) == 1
    assert importer.sha(source / "report.json") == before
    assert importer.sha(public / first["id"] / "report.json") == before
    assert "word" not in first["assets"]


def test_bad_hash_keeps_previous_catalog_intact(tmp_path):
    source = bundle(tmp_path)
    public = tmp_path / "public"
    importer.import_report(source, public)
    before = (public / "catalog.json").read_bytes()
    (source / "report.json").write_text("{}")
    with pytest.raises(ValueError, match="hash_mismatch"):
        importer.import_report(source, public)
    assert (public / "catalog.json").read_bytes() == before


def test_reject_manifest_synthetic_mismatch(tmp_path):
    source = bundle(tmp_path)
    manifest = importer.read(source / "manifest.json")
    manifest["synthetic"] = False
    importer.write(source / "manifest.json", manifest)
    with pytest.raises(ValueError, match="source_kind"):
        importer.import_report(source, tmp_path / "public")


def test_does_not_silently_accept_old_pending_graph(tmp_path):
    source = bundle(tmp_path, pending=True)
    with pytest.raises(ValueError, match="diagram"):
        importer.import_report(source, tmp_path / "public")


def test_explicit_layout_refresh_preserves_content_and_review(tmp_path, monkeypatch):
    source = bundle(tmp_path, pending=True)
    monkeypatch.setattr(importer, "ROOT", tmp_path)
    original = importer.read(source / "report.json")
    source_hash = importer.sha(source / "report.json")
    item = importer.import_report(source, tmp_path / "public", refresh_layout=True)
    updated = importer.read(tmp_path / "public" / item["id"] / "report.json")
    for version in (original, updated):
        version.pop("diagram_numbers")
        for chapter in version["chapters"]:
            for group in chapter["groups"]:
                for entry in group["entries"]:
                    entry["card"]["content"].pop("diagram_nodes")
    assert original == updated
    assert importer.sha(source / "report.json") == source_hash
    assert importer.import_report(source, tmp_path / "public", refresh_layout=True) == item


def test_projection_excludes_unapproved_fields(tmp_path):
    source = bundle(tmp_path)
    report = importer.read(source / "report.json")
    identity = report["chapters"][0]["groups"][0]["entries"][0]["card"]["card_id"]
    (source / "cards.jsonl").write_text(
        json.dumps(
            {
                "card_id": identity,
                "private_debug": "test-private-value",
                "model_prompt": "test-model-prompt",
                "final_status": "escalated",
                "evidence_items": [
                    {
                        "item_id": "source:body",
                        "source_type": "pr_body",
                        "locator": "https://github.com/vllm-project/vllm/pull/1",
                        "text": "public archived fixture excerpt",
                    }
                ],
            }
        )
        + "\n"
    )
    manifest = importer.read(source / "manifest.json")
    manifest["artifacts"]["cards.jsonl"] = importer.sha(source / "cards.jsonl")
    importer.write(source / "manifest.json", manifest)
    item = importer.import_report(source, tmp_path / "public")
    files = list((tmp_path / "public" / item["id"]).iterdir())
    assert {p.name for p in files} == {"report.json", "report.md", "run.json"}
    run = (tmp_path / "public" / item["id"] / "run.json").read_text()
    assert "test-private-value" not in run and "test-model-prompt" not in run
    assert "public archived fixture excerpt" in run


def test_refuses_source_symlinks(tmp_path):
    source = bundle(tmp_path)
    real = source / "report.md"
    real.unlink()
    external = tmp_path / "outside.md"
    external.write_text("not an allowed source file")
    real.symlink_to(external)
    with pytest.raises(ValueError, match="outside_source"):
        importer.import_report(source, tmp_path / "public")
