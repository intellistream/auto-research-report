"""December 8 checkpoint shape, zero model/network calls and real export/import checks."""

import hashlib
import json
import os
import runpy
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
import test_reader_publication as publication_fixtures
from pydantic import HttpUrl
from test_paper_evidence_refresh import paper_with_search_evidence
from test_production_daily_report import DAY
from test_reader_publication import FIELDS_VALUE, SOURCES, native_review

from sage_vllm_daily.daily_report.checkpoint_assembly import assemble_from_checkpoint
from sage_vllm_daily.daily_report.reader import reader_source_hash
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report

card = publication_fixtures.card
pipeline = publication_fixtures.pipeline
ROOT = Path(__file__).resolve().parents[1]
IMPORTER = Path(
    os.environ.get(
        "SAGE_DAILY_WEBSITE_IMPORTER",
        str(ROOT.parent / "auto-research-report-website/scripts/import-pipeline-report.py"),
    )
)
OUTPUTS = (
    "report.md",
    "flow.png",
    "report.docx",
    "report.json",
    "manifest.json",
    "review-checklist.json",
)


def seal(directory, manifest):
    manifest["artifacts"] = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in directory.iterdir()
        if path.is_file() and path.name != "manifest.json"
    }
    (directory / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf8"
    )


@pytest.fixture
def december_checkpoint(pipeline, tmp_path):
    source, _, prs, _ = pipeline(45)
    for pr in prs:
        pr.event.provenance = "github"
        pr.event.url = HttpUrl(
            f"https://github.com/{pr.event.repository}/pull/{pr.event.pr_number}"
        )
    day = date(2026, 12, 8)
    papers = []
    for index in range(40):
        paper, _ = paper_with_search_evidence()
        paper.event.subject_id = f"arxiv:2612.{index:05}@v1"
        paper.event.arxiv_id = f"2612.{index:05}"
        paper.event.url = HttpUrl(f"https://arxiv.org/abs/2612.{index:05}v1")
        paper.event.provenance = "arxiv"
        for activity in paper.event.activity_events:
            activity.provenance = "arxiv"
            activity.arxiv_id = paper.event.arxiv_id
            activity.url = paper.event.url
        paper.final_status, paper.review_status = "passed", "auto_passed"
        for review in paper.review_history:
            review.card_id = paper.card_id
        from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment

        paper.report_section = ReportSectionAssignment(
            section_id="papers",
            reason="离线论文",
            evidence_item_ids=["abstract"],
            status="confirmed",
        )
        papers.append(paper)
    directory = tmp_path / "attempt-0003/generate/2026-12-08/live-bb5fce853f00/daily-report"
    directory.mkdir(parents=True)

    def save(name, value):
        (directory / name).write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")

    native = prs[:-1] + papers  # 84/87 initial analyses; one failed PR still has a reader draft.
    (directory / "cards.jsonl").write_text(
        "".join(row.model_dump_json() + "\n" for row in native), encoding="utf8"
    )
    inventory = json.loads(source.with_name("pr-inventory.json").read_bytes())
    inventory["day"] = day.isoformat()
    failed_papers = [f"arxiv:2612.{index:05}@v1" for index in (40, 41)]
    failures = [
        {"event_id": cid, "error_type": "BudgetExceeded", "retryable": True}
        for cid in [prs[-1].card_id, *failed_papers]
    ]
    inventory["analysis_failures"] = failures
    inventory["cards_sha256"] = hashlib.sha256((directory / "cards.jsonl").read_bytes()).hexdigest()
    save("pr-inventory.json", inventory)
    save("analysis-failures.json", failures)
    selected = [paper.card_id for paper in papers] + failed_papers
    pending = [f"arxiv:2612.{index:05}@v1" for index in range(42, 46)]
    excluded = [f"arxiv:2612.{index:05}@v1" for index in range(46, 108)]
    save(
        "paper-selection.json",
        {
            "mode": "normal",
            "eligible_card_ids": selected + pending + excluded,
            "selected_card_ids": selected,
            "pending_card_ids": pending,
            "excluded_card_ids": excluded,
            "decisions": [
                {
                    "card_id": cid,
                    "status": "pending",
                    "title": "待核论文标题",
                    "reason": "仅摘要待核",
                    "boundary": "缺少原文证据",
                }
                for cid in pending
            ],
        },
    )
    all_ids = [row.card_id for row in prs + papers]
    verified = set(all_ids[:37] + all_ids[45:61])  # 53.
    warnings = set(all_ids[37:45])  # Eight PRs.
    paper_warnings = set(all_ids[61:65])
    entries = {
        cid: {"source_sha256": reader_source_hash(SOURCES), "fields": dict(FIELDS_VALUE)}
        for cid in all_ids
    }
    deliveries = {}
    publication = {
        "ready_items": [],
        "expert_required_items": [],
        "retryable_items": [],
        "blocked_items": [],
    }
    for cid in all_ids + failed_papers:
        if cid in verified | warnings | paper_warnings:
            receipt = native_review()
            receipt["status"] = (
                "verified"
                if cid in verified
                else "needs_revision"
                if cid in paper_warnings
                else "unverified"
            )
            deliveries[cid] = {"final": dict(FIELDS_VALUE), "receipt": receipt}
        elif cid in failed_papers:
            deliveries[cid] = {
                "final": {},
                "receipt": {"status": "unverified", "reason": "runtime_budget"},
            }
        status = "ready" if cid in verified else "expert_required" if cid in warnings else "blocked"
        publication[
            {
                "ready": "ready_items",
                "expert_required": "expert_required_items",
                "blocked": "blocked_items",
            }[status]
        ].append(
            {
                "item_id": cid,
                "status": status,
                "categories": [] if status == "ready" else ["evidence_gap"],
                "reasons": [] if status == "ready" else ["condition_missing"],
                "unresolved_alert_ids": [],
            }
        )
    save("reader-entries.json", entries)
    save("reader-delivery.json", deliveries)
    save("publication-decisions.json", publication)
    manifest = {
        "schema_version": "daily-report-run/0.1",
        "status": "failed",
        "stage": "reader_projection",
        "error_type": "ReportCheckFailed",
        "error_code": "direct_reader_verification_incomplete",
        "synthetic": False,
        "handoff_mode": "source_bound_reader",
        "paper_screen_pending": 4,
        "paper_selection": {
            "mode": "normal",
            "eligible": 108,
            "selected": 42,
            "excluded": 62,
            "pending": 4,
        },
        "publication_decision": publication,
    }
    seal(directory, manifest)
    assert len(entries) == 85 and len(deliveries) == 67 and len(verified) == 53
    return directory, day, set(all_ids), set(pending), set(failed_papers)


def test_december_checkpoint_exports_all_drafts_and_real_website_inspects(
    december_checkpoint, tmp_path
):
    checkpoint, day, written, pending, failed = december_checkpoint
    before = {path.name: path.read_bytes() for path in checkpoint.iterdir()}
    output = assemble_from_checkpoint(checkpoint.parent, tmp_path / "resumed", day=day)
    manifest = json.loads((output / "manifest.json").read_bytes())
    report = json.loads((output / "report.json").read_bytes())
    assert all((output / name).is_file() for name in OUTPUTS)
    assert manifest["status"] == "complete_with_pending" and manifest["stage"] == "export_checks"
    assert manifest["review_status"] == "needs_review" and manifest["publication_ready"] is False
    assert manifest["model_calls"] == 0 and manifest["completion_ratio"] == 85 / 87
    assert set(report["numbers"]) == written
    assert (
        sum(
            entry["card"]["source_type"] == "paper"
            for chapter in report["chapters"]
            for group in chapter["groups"]
            for entry in group["entries"]
        )
        == 40
    )
    assert (output / "reader-entries.json").read_bytes() == before["reader-entries.json"]
    assert (output / "reader-delivery.json").read_bytes() == before["reader-delivery.json"]
    checklist = json.loads((output / "review-checklist.json").read_bytes())
    ids = [row["card_id"] for row in checklist]
    assert len(ids) == len(set(ids)) and pending | failed <= set(ids)
    assert all(
        row["title"] and row["reason"] and row["hint"] and row["categories"] for row in checklist
    )
    gate = runpy.run_path(str(ROOT / "deploy/daily-report/coverage_gate.py"))
    assert gate["reviewable_draft"](manifest)
    assert {path.name: path.read_bytes() for path in checkpoint.iterdir()} == before
    if not IMPORTER.is_file():
        pytest.skip("Set SAGE_DAILY_WEBSITE_IMPORTER to the website's real import script")
    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-B",
            "-c",
            "import json,runpy,sys; from pathlib import Path; "
            "sys.path.insert(0,str(Path(sys.argv[1]).parent)); "
            "report,figure=runpy.run_path(sys.argv[1])['read_run'](Path(sys.argv[2])); "
            "print(json.dumps({'status':report['pipelineStatus'],'day':report['day'],'counts':report['counts']}))",
            str(IMPORTER),
            str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf8",
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "complete_with_pending"
    assert json.loads(result.stdout)["day"] == day.isoformat()
    assert json.loads(result.stdout)["counts"]["papers"] == 40


@pytest.mark.parametrize("count", [0, 43])
def test_checkpoint_below_draft_threshold_is_blocked(december_checkpoint, tmp_path, count):
    checkpoint, day, _, _, _ = december_checkpoint
    manifest = json.loads((checkpoint / "manifest.json").read_bytes())
    entries = json.loads((checkpoint / "reader-entries.json").read_bytes())
    keys = list(entries)[:count]
    (checkpoint / "reader-entries.json").write_text(
        json.dumps({key: entries[key] for key in keys}), encoding="utf8"
    )
    (checkpoint / "reader-delivery.json").write_text("{}", encoding="utf8")
    seal(checkpoint, manifest)
    if not count:
        with pytest.raises(DailyReportFailed):
            assemble_from_checkpoint(checkpoint, tmp_path / "below", day=day)
    else:
        assemble_from_checkpoint(checkpoint, tmp_path / "below", day=day)
    saved = json.loads((tmp_path / "below/manifest.json").read_bytes())
    if not count:
        assert saved["error_code"] == "report_completion_below_minimum"
        assert not (tmp_path / "below/report.docx").exists()
    else:
        assert saved["status"] == "internal_partial" and saved["publication_ready"] is False
        assert (tmp_path / "below/report.docx").is_file()


def test_checkpoint_rejects_overwrite_tampering_and_wrong_date(december_checkpoint, tmp_path):
    checkpoint, day, _, _, _ = december_checkpoint
    with pytest.raises(ValueError, match="new directory"):
        assemble_from_checkpoint(checkpoint, checkpoint, day=day)
    with pytest.raises(ValueError, match="date"):
        assemble_from_checkpoint(checkpoint, tmp_path / "wrong-date", day=DAY)
    with (checkpoint / "reader-entries.json").open("ab") as handle:
        handle.write(b" ")
    with pytest.raises(ValueError, match="checksum mismatch"):
        assemble_from_checkpoint(checkpoint, tmp_path / "tampered", day=day)


def test_checkpoint_cli_returns_zero_without_constructing_model_clients(
    december_checkpoint, tmp_path, monkeypatch
):
    from sage_vllm_daily import cli
    from sage_vllm_daily.agents.harness import LLMClient

    checkpoint, day, _, _, _ = december_checkpoint

    def forbidden(*args, **kwargs):
        pytest.fail("Checkpoint assembly must never construct a model client")

    monkeypatch.setattr(LLMClient, "__init__", forbidden)
    output = tmp_path / "from-cli"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "sage-daily",
            "assemble-from-checkpoint",
            "--checkpoint",
            str(checkpoint),
            "--date",
            day.isoformat(),
            "--output",
            str(output),
        ],
    )
    assert cli.main() == 0
    assert json.loads((output / "manifest.json").read_bytes())["model_calls"] == 0
    assert all((output / name).is_file() for name in OUTPUTS)


def test_checkpoint_respects_configured_completion_minimum(
    december_checkpoint, tmp_path, monkeypatch
):
    checkpoint, day, _, _, _ = december_checkpoint
    monkeypatch.setenv("SAGE_DAILY_MIN_COMPLETION_RATIO", "0.98")
    assemble_from_checkpoint(checkpoint, tmp_path / "higher-minimum", day=day)
    manifest = json.loads((tmp_path / "higher-minimum/manifest.json").read_bytes())
    assert manifest["min_completion_ratio"] == 0.98
    assert manifest["status"] == "internal_partial" and manifest["publication_ready"] is False


@pytest.mark.parametrize("reference_kind", ["absolute", "parent_escape"])
def test_checkpoint_never_probes_or_reads_out_of_bundle_inputs(
    december_checkpoint, tmp_path, monkeypatch, reference_kind
):
    checkpoint, day, _, pending, _ = december_checkpoint
    outside = checkpoint.parent / "external-inputs.json"
    raw = json.dumps(
        {"candidates": {cid: {"title": "EXTERNAL MUST NOT BE READ"} for cid in pending}}
    ).encode()
    outside.write_bytes(raw)
    selection = json.loads((checkpoint / "paper-selection.json").read_bytes())
    selection["inputs_ref"] = {
        "path": str(outside) if reference_kind == "absolute" else "../external-inputs.json",
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    (checkpoint / "paper-selection.json").write_text(json.dumps(selection), encoding="utf8")
    seal(checkpoint, json.loads((checkpoint / "manifest.json").read_bytes()))

    def guarded(method):
        def checked(path, *args, **kwargs):
            assert Path(os.path.abspath(path)) != outside, (
                "Assembler touched an external inputs_ref"
            )
            return method(path, *args, **kwargs)

        return checked

    with monkeypatch.context() as patch:
        for name in ("open", "stat", "resolve"):
            patch.setattr(Path, name, guarded(getattr(Path, name)))
        output = assemble_from_checkpoint(checkpoint, tmp_path / "external-skipped", day=day)
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["checkpoint_inputs_ref"]["reason"] == "skipped_out_of_bundle_inputs_ref"
    assert manifest["checkpoint_inputs_ref"]["status"] == "skipped"
    assert manifest["status"] == "complete_with_pending" and manifest["completion_ratio"] == 85 / 87
    assert "EXTERNAL MUST NOT BE READ" not in (output / "review-checklist.json").read_text(
        encoding="utf8"
    )
    assert outside.read_bytes() == raw


@pytest.mark.parametrize("reference_kind", ["relative", "absolute_in_bundle"])
def test_checkpoint_can_load_sealed_in_bundle_title_inputs(
    december_checkpoint, tmp_path, reference_kind
):
    checkpoint, day, _, pending, _ = december_checkpoint
    raw = json.dumps(
        {"candidates": {cid: {"title": "封存包内论文标题"} for cid in pending}}
    ).encode()
    inputs = checkpoint / "title-inputs.json"
    inputs.write_bytes(raw)
    selection = json.loads((checkpoint / "paper-selection.json").read_bytes())
    selection["inputs_ref"] = {
        "path": inputs.name if reference_kind == "relative" else str(inputs),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    (checkpoint / "paper-selection.json").write_text(json.dumps(selection), encoding="utf8")
    seal(checkpoint, json.loads((checkpoint / "manifest.json").read_bytes()))
    output = assemble_from_checkpoint(checkpoint, tmp_path / "internal-loaded", day=day)
    metadata = json.loads((output / "manifest.json").read_bytes())["checkpoint_inputs_ref"]
    assert metadata == {
        "status": "loaded",
        "path": inputs.name,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    rows = json.loads((output / "review-checklist.json").read_bytes())
    assert all(row["title"] == "封存包内论文标题" for row in rows if row["card_id"] in pending)


def test_checkpoint_records_missing_in_bundle_title_inputs(december_checkpoint, tmp_path):
    checkpoint, day, _, _, _ = december_checkpoint
    selection = json.loads((checkpoint / "paper-selection.json").read_bytes())
    selection["inputs_ref"] = {"path": "missing-inputs.json", "sha256": "a" * 64}
    (checkpoint / "paper-selection.json").write_text(json.dumps(selection), encoding="utf8")
    seal(checkpoint, json.loads((checkpoint / "manifest.json").read_bytes()))
    output = assemble_from_checkpoint(checkpoint, tmp_path / "missing-skipped", day=day)
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["checkpoint_inputs_ref"]["reason"] == "skipped_missing_inputs_ref"
    assert manifest["status"] == "complete_with_pending"


def test_checkpoint_does_not_follow_an_in_bundle_symlink(
    december_checkpoint, tmp_path, monkeypatch
):
    checkpoint, day, _, _, _ = december_checkpoint
    outside = tmp_path / "outside-directory"
    outside.mkdir()
    raw = b'{"candidates": {}}'
    (outside / "inputs.json").write_bytes(raw)
    link = checkpoint / "alias"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks are unavailable on this platform")
    selection = json.loads((checkpoint / "paper-selection.json").read_bytes())
    selection["inputs_ref"] = {
        "path": "alias/inputs.json",
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    (checkpoint / "paper-selection.json").write_text(json.dumps(selection), encoding="utf8")
    seal(checkpoint, json.loads((checkpoint / "manifest.json").read_bytes()))
    original = Path.open

    def guarded(path, *args, **kwargs):
        assert path != outside / "inputs.json", "Assembler read the symlink target"
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", guarded)
        output = assemble_from_checkpoint(checkpoint, tmp_path / "symlink-skipped", day=day)
    assert (
        json.loads((output / "manifest.json").read_bytes())["checkpoint_inputs_ref"]["reason"]
        == "skipped_symlink_inputs_ref"
    )


def test_checkpoint_keeps_review_markers_for_a_ready_item_with_other_findings(
    december_checkpoint, tmp_path
):
    checkpoint, day, _, _, _ = december_checkpoint
    manifest = json.loads((checkpoint / "manifest.json").read_bytes())
    cid = manifest["publication_decision"]["ready_items"][0]["item_id"]
    manifest["review_checklist"] = [
        {
            "card_id": cid,
            "stage": "analysis",
            "status": "needs_review",
            "reason": "历史分析告警仍需人工签字",
        }
    ]
    seal(checkpoint, manifest)
    output = assemble_from_checkpoint(checkpoint, tmp_path / "other-findings", day=day)
    report = json.loads((output / "report.json").read_bytes())
    shown = {
        entry["card"]["card_id"]: entry["card"]
        for chapter in report["chapters"]
        for group in chapter["groups"]
        for entry in group["entries"]
    }
    assert shown[cid]["needs_review"] is True
    saved = json.loads((output / "manifest.json").read_bytes())
    assert cid in {row["item_id"] for row in saved["publication_decision"]["ready_items"]}


def test_native_reader_warnings_are_nonblocking_even_without_isolation(pipeline, tmp_path):
    source, archive, cards, generator = pipeline(2)

    class Pending(generator):
        def audit_reader_entry(self, card_id, fields, sources):
            if card_id == cards[-1].card_id:
                return fields, {"status": "needs_revision", "reason": "需要人工核查原文条件"}
            return super().audit_reader_entry(card_id, fields, sources)

    output = run_daily_report(
        source,
        tmp_path / "native",
        Pending(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
    )
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["status"] == "complete_with_pending" and manifest["completion_ratio"] == 1
    assert set(json.loads((output / "report.json").read_bytes())["numbers"]) == {
        row.card_id for row in cards
    }
    assert all((output / name).is_file() for name in OUTPUTS)
    assert "需要人工核查。" in (output / "report.md").read_text(encoding="utf8")


@pytest.mark.parametrize(
    "receipt", [{}, {"status": "blocked"}, {"status": "expert_required"}, None]
)
def test_missing_or_nonverified_receipts_do_not_block_written_drafts(pipeline, tmp_path, receipt):
    source, archive, _, generator = pipeline()

    class Missing(generator):
        def audit_reader_entry(self, card_id, fields, sources):
            return fields, receipt

    output = run_daily_report(
        source,
        tmp_path / "missing-receipt",
        Missing(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
    )
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["status"] == "complete_with_pending" and manifest["completion_ratio"] == 1
    assert not manifest["publication_decision"]["ready_items"]


@pytest.mark.parametrize("written", [0, 1])
def test_native_low_draft_completion_still_blocks(pipeline, tmp_path, written):
    source, archive, cards, generator = pipeline(2)

    class Partial(generator):
        def write_reader_entry(self, card_id, sources):
            return dict(FIELDS_VALUE) if written and card_id == cards[0].card_id else {}

    def run():
        return run_daily_report(
            source,
            tmp_path / "partial",
            Partial(),
            day=DAY,
            source_collection_path=archive,
            direct_reader_writing=True,
        )

    if written:
        run()
    else:
        with pytest.raises(DailyReportFailed):
            run()
    manifest = json.loads((tmp_path / "partial/manifest.json").read_bytes())
    if written:
        assert manifest["status"] == "internal_partial" and manifest["publication_ready"] is False
    else:
        assert manifest["error_code"] == "report_completion_below_minimum"
    assert manifest["completion_ratio"] == written / 2
    assert (tmp_path / "partial/review-checklist.json").is_file()


def test_assemble_checkpoint_can_reuse_an_existing_input_projection(pipeline, tmp_path):
    source, archive, cards, generator = pipeline(2)
    # A native-shaped offline archive permits the real website/preview contract.
    for current in cards:
        current.event.provenance = "github"
        current.event.url = HttpUrl(
            f"https://github.com/{current.event.repository}/pull/{current.event.pr_number}"
        )
    source.write_text("".join(row.model_dump_json() + "\n" for row in cards), encoding="utf8")
    inventory = json.loads(source.with_name("pr-inventory.json").read_bytes())
    inventory["cards_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    source.with_name("pr-inventory.json").write_text(json.dumps(inventory), encoding="utf8")
    previous = run_daily_report(
        source,
        tmp_path / "before-assemble",
        generator(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
    )
    (previous / "projection-input.json").unlink()
    manifest = json.loads((previous / "manifest.json").read_bytes())
    manifest.update(status="failed", stage="assemble")
    seal(previous, manifest)
    output = assemble_from_checkpoint(previous, tmp_path / "after-assemble", day=DAY)
    report = json.loads((output / "report.json").read_bytes())
    assert set(report["numbers"]) == {row.card_id for row in cards}
    assert "续装 2 条草稿" in report["summary"]
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["model_calls"] == 0 and manifest["checkpoint_synthesis"] == "reused"
    assert manifest["historical_summary"] == {
        "day": DAY.isoformat(),
        "text": json.loads((previous / "report.json").read_bytes())["summary"],
    }


def test_scheduler_accepts_pending_and_missing_receipts_with_exact_draft_prose(
    pipeline, tmp_path, monkeypatch
):
    from test_daily_report_deployment import scheduler

    source, archive, cards, generator = pipeline(2)
    for current in cards:
        current.event.provenance = "github"
        current.event.url = HttpUrl(
            f"https://github.com/{current.event.repository}/pull/{current.event.pr_number}"
        )
    source.write_text(
        "".join(current.model_dump_json() + "\n" for current in cards), encoding="utf8"
    )
    inventory = json.loads(source.with_name("pr-inventory.json").read_bytes())
    inventory["cards_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    source.with_name("pr-inventory.json").write_text(json.dumps(inventory), encoding="utf8")

    class Pending(generator):
        def audit_reader_entry(self, card_id, fields, sources):
            if card_id == cards[-1].card_id:
                from sage_vllm_daily.daily_report.reader_delivery import ReaderReviewProtocol

                raise ReaderReviewProtocol("reader_review_disjoint_display_spans")
            return super().audit_reader_entry(card_id, fields, sources)

    root = tmp_path / "generate"
    output = root / DAY.isoformat() / "live-pending/daily-report"
    run_daily_report(
        source,
        output,
        Pending(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
    )
    for name, value in {
        "records.jsonl": "\n".join(json.dumps({"record_id": row.card_id}) for row in cards),
        "request.json": '{"sources": [{"source_type": "arxiv"}]}',
        "failures.jsonl": "",
    }.items():
        (archive / name).write_text(value, encoding="utf8")
    monkeypatch.setattr(scheduler, "verified_collection", lambda *a: archive)
    original = scheduler.runpy.run_path

    def coverage(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        # Isolate the scheduler's program gate from collection/source evidence QA.
        if Path(path).name == "coverage_gate.py":
            result["validate_coverage_files"] = lambda *a, **k: {"offline_fixture": True}
        return result

    monkeypatch.setattr(scheduler.runpy, "run_path", coverage)
    assert scheduler.check_program_output(root, DAY.isoformat(), tmp_path)["entries"] == 2
    from datetime import datetime, timezone
    from types import SimpleNamespace

    instance = scheduler.Scheduler(SimpleNamespace(data_dir=tmp_path, source_dir=ROOT))
    attempt = tmp_path / "job"
    attempt.mkdir()
    result = {
        "job_id": "offline-checkpoint",
        "day": DAY.isoformat(),
        "returncode": 0,
        "finished_at": "2026-10-24T12:00:00+00:00",
    }
    (attempt / "result.json").write_text(json.dumps(result), encoding="utf8")
    record = {
        "status": "running",
        "job_id": result["job_id"],
        "attempt_dir": str(attempt),
        "output_root": str(root),
        "attempts": [{}],
        "command": [],
    }
    instance.reconcile(record, DAY.isoformat(), datetime.now(timezone.utc))
    assert record["status"] == "review_ready" and record["source_qa"] == "pending"
    assert record["last_exit_code"] == 0
    report = json.loads((output / "report.json").read_bytes())
    entry = next(
        row
        for chapter in report["chapters"]
        for group in chapter["groups"]
        for row in group["entries"]
        if row["card"]["card_id"] == cards[-1].card_id
    )
    entry["card"]["content"]["optimization"] += "被修改"
    (output / "report.json").write_text(json.dumps(report), encoding="utf8")
    manifest = json.loads((output / "manifest.json").read_bytes())
    seal(output, manifest)
    with pytest.raises(scheduler.GateError, match="text differs"):
        scheduler.check_program_output(root, DAY.isoformat(), tmp_path)


def test_real_paper_coverage_keeps_an_unverified_draft_without_promoting_it(tmp_path):
    from test_coverage_arxiv_announcements import gate, paper_fixture

    _, collection, cards, report, deliveries = paper_fixture(tmp_path)
    cid = next(iter(report))
    report[cid]["needs_review"] = True
    deliveries[cid]["receipt"]["status"] = "unverified"
    manifest = {
        "publication_ready": False,
        "review_status": "needs_review",
        "pending_papers": 1,
        "automation_readiness": {
            "basis": "written_drafts",
            "decided": 1,
            "total": 1,
            "written_item_ids": [cid],
            "expected_item_ids": [cid],
        },
        "publication_decision": {"blocked_items": [{"item_id": cid}]},
        "review_checklist": [{"card_id": cid, "status": "needs_review", "reason": "unverified"}],
    }
    proof = gate._paper_coverage(collection, report, cards, deliveries, manifest)
    assert proof["paper_counts"] == {"total": 1, "included": 0, "excluded": 0, "pending": 1}
    assert deliveries[cid]["receipt"]["status"] == "unverified"
    report[cid]["content"]["optimization"] += "changed"
    with pytest.raises(gate.CoverageError, match="draft changed"):
        gate._paper_coverage(collection, report, cards, deliveries, manifest)
