"""Offline regressions for the immutable analysis parent and downstream receipt."""

import copy
import json
from pathlib import Path

import pytest
from test_coverage_arxiv_announcements import gate
from test_paper_failure_resume import DAY, Reader, fixture_run, validate

from sage_vllm_daily.contracts.paper_screening import (
    analysis_failure_coverage,
    sha,
    validate_analysis_failure_coverage,
)
from sage_vllm_daily.orchestration.daily import _record_daily_report_result
from sage_vllm_daily.orchestration.daily_report import run_daily_report


@pytest.mark.parametrize("count", [3, 20])
def test_export_and_final_delivery_leave_every_upstream_binding_intact(
    tmp_path, monkeypatch, count
):
    from sage_vllm_daily.retrieval import storage

    original_save = storage.save_collection

    def save_empty_shortlist(bundle, *args, **kwargs):
        # Seal the empty synthetic GitHub shortlist in production's final shape
        # before any collection/selection/input digest is created.
        for source in bundle.request.sources:
            if source.source_type == "github":
                source.selected_records = []
                source.screening_receipts = []
        return original_save(bundle, *args, **kwargs)

    monkeypatch.setattr(storage, "save_collection", save_empty_shortlist)
    run = fixture_run(tmp_path, monkeypatch, count=count)
    monkeypatch.delenv("SAGE_DAILY_MIN_COMPLETION_RATIO")
    before = (run.root / "manifest.json").read_bytes()
    output = run_daily_report(
        run.path,
        run.root / "daily-report",
        Reader(),
        day=DAY,
        source_collection_path=run.archive,
        direct_reader_writing=True,
        paper_selection_checkpoint=run.selection,
        paper_selection_sha256=sha(run.selection.read_bytes()),
    )
    _record_daily_report_result(run.root)
    assert (run.root / "manifest.json").read_bytes() == before
    proof = json.loads((output / "paper-failure-coverage.json").read_bytes())
    assert all(
        sha(Path(ref["path"]).read_bytes()) == ref["sha256"] for ref in proof["files"].values()
    )
    failed = validate_analysis_failure_coverage(
        proof, run.path, day=DAY, collection_path=run.archive
    )
    assert failed == run.failed_ids
    assert validate(run, proof) == run.audit  # Run the later selection validator too.
    day_root = tmp_path / "days" / str(DAY)
    (day_root / "plan").mkdir(exist_ok=True)
    (day_root / "plan" / "high-value-shortlist.json").write_text(
        json.dumps({"decisions": {}}), encoding="utf-8"
    )
    gate.validate_coverage_files(
        output,
        day_root,
        run.archive,
        generator_src=Path(__file__).resolve().parents[1] / "src",
        allow_internal=True,
    )
    report = json.loads((output / "report.json").read_bytes())
    displayed = {
        entry["card"]["card_id"]: entry["card"]
        for chapter in report["chapters"]
        for group in chapter["groups"]
        for entry in group["entries"]
    }
    gate._paper_coverage(
        json.loads((run.archive / "collection.json").read_bytes()),
        displayed,
        [card.model_dump(mode="json") for card in run.cards],
        json.loads((output / "reader-delivery.json").read_bytes()),
        json.loads((output / "manifest.json").read_bytes()),
        run.audit,
        json.loads((output / "publication-decisions.json").read_bytes()),
        failed,
        json.loads((output / "reader-entries.json").read_bytes()),
        allow_internal=True,
    )
    result = json.loads((run.root / "daily-report-result.json").read_bytes())
    assert result["parent_manifest"]["sha256"] == sha(before)
    assert result["report_manifest"]["sha256"] == sha((output / "manifest.json").read_bytes())
    assert result["publication_ready"] is False
    manifest = json.loads((output / "manifest.json").read_bytes())
    delivery = manifest["delivery_result"]
    assert delivery["written_coverage"]["minimum_ratio"] == 0.85
    if count == 3:
        assert manifest["status"] == "internal_partial"
        assert delivery["state"] == "partial_draft"
        assert delivery["written_coverage"]["can_continue"] is False
        with pytest.raises(gate.CoverageError):
            gate.validate_coverage_files(
                output,
                day_root,
                run.archive,
                generator_src=Path(__file__).resolve().parents[1] / "src",
            )
        with pytest.raises(gate.CoverageError):
            gate._paper_coverage(
                json.loads((run.archive / "collection.json").read_bytes()),
                displayed,
                [card.model_dump(mode="json") for card in run.cards],
                json.loads((output / "reader-delivery.json").read_bytes()),
                manifest,
                run.audit,
                json.loads((output / "publication-decisions.json").read_bytes()),
                failed,
                json.loads((output / "reader-entries.json").read_bytes()),
            )
    else:
        assert delivery["written_coverage"]["can_continue"] is True
        gate.validate_coverage_files(
            output,
            day_root,
            run.archive,
            generator_src=Path(__file__).resolve().parents[1] / "src",
        )


@pytest.mark.parametrize(
    "fault",
    [
        "parent",
        "parent_resealed",
        "source",
        "reference",
        "selection",
        "selection_resealed",
        "legacy_finalize",
    ],
)
def test_parent_content_source_reference_and_legacy_mismatch_stay_rejected(
    tmp_path, monkeypatch, fault
):
    run = fixture_run(tmp_path, monkeypatch, paper_only=True)
    proof = analysis_failure_coverage(run.path, run.selection, day=DAY, collection_path=run.archive)
    original_proof = copy.deepcopy(proof)
    if fault in {"parent", "parent_resealed", "legacy_finalize"}:
        path = run.root / "manifest.json"
        parent = json.loads(path.read_bytes())
        if fault in {"parent", "parent_resealed"}:
            parent["analysis_fingerprint"] = "0" * 64
        else:
            # Old released finalizers appended these after the proof was sealed.
            parent.update(
                daily_report_path="daily-report",
                daily_report_status="internal_partial",
                daily_report_delivery_result={"state": "partial_draft"},
                publication_ready=False,
            )
        path.write_text(json.dumps(parent), encoding="utf-8")
        if fault == "parent_resealed":
            proof["files"]["manifest.json"]["sha256"] = sha(path.read_bytes())
    elif fault == "source":
        path = run.archive / "manifest.json"
        path.write_bytes(path.read_bytes() + b" ")
    elif fault == "reference":
        foreign = tmp_path / "foreign.json"
        foreign.write_bytes((run.root / "manifest.json").read_bytes())
        proof["files"]["manifest.json"]["path"] = str(foreign)
    else:
        selection = json.loads(run.selection.read_bytes())
        selection["selected_card_ids"] = []
        run.selection.write_text(json.dumps(selection), encoding="utf-8")
        if fault == "selection_resealed":
            proof["files"]["selection"]["sha256"] = sha(run.selection.read_bytes())
    with pytest.raises(ValueError):
        validate(run, proof)
    if fault not in {"reference", "parent_resealed", "selection_resealed"}:
        assert proof == original_proof  # No implicit digest repair or legacy normalization.
