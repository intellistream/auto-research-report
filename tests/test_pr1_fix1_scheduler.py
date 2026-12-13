"""Real scheduler and sealed-native-evidence regressions; every source is offline."""

import copy
import hashlib
import json
import runpy
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import test_reader_publication as fixtures
from pydantic import HttpUrl
from test_daily_report_deployment import scheduler
from test_paper_evidence_refresh import paper_with_search_evidence
from test_production_daily_report import DAY
from test_reader_projection_nonblocking import IMPORTER, seal

from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.daily_report.reader_delivery import review_passages
from sage_vllm_daily.daily_report.relation_audit import bind_relation_audit
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report
from sage_vllm_daily.retrieval.contracts import ArxivSource, SourceRecord

card, pipeline = fixtures.card, fixtures.pipeline
ROOT = Path(__file__).resolve().parents[1]
gate = runpy.run_path(str(ROOT / "deploy/daily-report/coverage_gate.py"))


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def read(path):
    return json.loads(path.read_bytes())


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def native_run(pipeline, tmp_path):
    """Use the real writer/projection/exporter and a complete sealed candidate ledger."""

    def make(written=17, *, mixed=False, label="case", legacy_failure=False, field_overrides=None):
        scope = tmp_path / label
        source, replay_archive, originals, generator = pipeline(19 if mixed else 20)
        inventory = read(source.with_name("pr-inventory.json"))
        from sage_vllm_daily.retrieval.storage import replay_collection

        for source_spec in replay_collection(replay_archive).request.sources:
            source_spec.screening_receipts = []
        start = DAY.isoformat() + "T00:00:00+08:00"
        ids, rows, receipts, plan = [], [], [], {}
        for current, candidate in zip(originals, inventory["candidates"]):
            event = current.event
            event.provenance = "github"
            event.url = HttpUrl(f"https://github.com/{event.repository}/pull/{event.pr_number}")
            event.event_id = f"github:pull:{event.repository}:{event.pr_number}"
            identity = current.card_id
            candidate.update(
                event_id=identity, screening="relevant", exclusion_reason=None, source_issue=None
            )
            ids.append(identity)
            rows.append(
                dict(
                    record_id=identity,
                    repository=event.repository,
                    number=event.pr_number,
                    date_state="confirmed_in",
                    disposition="retained",
                    detail_merged_at=start,
                )
            )
            plan[identity] = dict(status="selected")
            receipts.append(
                dict(
                    record_id=identity,
                    outcome="judged",
                    verdict="relevant",
                    shortlist=plan[identity],
                )
            )
        requested = [
            dict(source_type="github", selected_records=list(ids), screening_receipts=receipts)
        ]
        records = [dict(record_id=identity, source_type="github") for identity in ids]
        outcomes = []
        if mixed:
            paper, _ = paper_with_search_evidence()
            paper.event.provenance = "arxiv"
            paper.event.url = HttpUrl("https://arxiv.org/abs/2610.00001v1")
            paper.final_status, paper.review_status = "passed", "auto_passed"
            paper.review_history = []
            paper.report_section = ReportSectionAssignment(
                section_id="papers",
                reason="offline source",
                evidence_item_ids=["abstract"],
                status="confirmed",
            )
            evidence = paper.evidence_items[0].model_copy(deep=True)
            evidence.item_id, evidence.source_type = "archive-abstract", "arxiv_abstract"
            evidence.locator, evidence.text = str(paper.event.url), fixtures.SOURCES["body"]
            paper.evidence_items.insert(0, evidence)
            originals.append(paper)
            ids.insert(0, paper.card_id)
            requested.append(dict(source_type="arxiv", date_basis="first_submission"))
            records.append(
                dict(
                    record_id="arxiv:2610.00001",
                    source_type="arxiv",
                    title=paper.event.title,
                    content=evidence.text,
                    content_temporality="versioned_record",
                    canonical_url="https://arxiv.org/abs/2610.00001",
                    observed_at=start,
                    material_ids=[],
                    metadata=dict(
                        identifier="2610.00001",
                        version="v1",
                        kind="arxiv_paper",
                        atom_id=str(paper.event.url),
                        published=start,
                        updated=start,
                        authors=["Offline author"],
                        categories=["cs.DC"],
                        pdf_url=None,
                    ),
                )
            )
            outcomes.append(
                dict(
                    source_type="arxiv",
                    status="complete",
                    planned_scopes=1,
                    completed_scopes=1,
                    useful_records=1,
                )
            )
            replay = replay_collection(replay_archive)
            replay.request.sources.append(ArxivSource(queries=["all:cache"]))
            replay.records.append(SourceRecord.model_validate(records[-1]))
        if legacy_failure:
            assert mixed
            missing = copy.deepcopy(records[-1])
            missing.update(record_id="arxiv:2610.00002", title="Processing a different cache")
            missing["canonical_url"] = "https://arxiv.org/abs/2610.00002"
            missing["metadata"].update(
                identifier="2610.00002", atom_id="https://arxiv.org/abs/2610.00002v1"
            )
            records.append(missing)
            outcomes[-1]["useful_records"] += 1
            replay.records.append(SourceRecord.model_validate(missing))
            write(
                source.with_name("events.jsonl"),
                dict(
                    source_type="arxiv",
                    event_id="arxiv:2610.00002@v1",
                    arxiv_id="2610.00002",
                    version="v1",
                    title=missing["title"],
                    url=missing["metadata"]["atom_id"],
                    event_type="first_submission",
                    observed_at=start,
                    occurred_at=start,
                    abstract=missing["content"],
                    provenance="arxiv",
                ),
            )
            inventory["analysis_failures"] = [
                dict(
                    event_id="arxiv:2610.00002@v1",
                    error_type="TimeoutError",
                    stage="analysis",
                    retryable=True,
                    report_section=None,
                )
            ]
        source.write_text(
            "".join(current.model_dump_json() + "\n" for current in originals), encoding="utf-8"
        )
        archive = scope / "collections" / DAY.isoformat() / "complete"
        archive.mkdir(parents=True)
        request = dict(
            window=dict(
                timezone="Asia/Shanghai",
                start=start,
                end_exclusive=(DAY + timedelta(days=1)).isoformat() + "T00:00:00+08:00",
            ),
            sources=requested,
        )
        collection = dict(
            request=request,
            status="complete",
            failures=[],
            raw_responses=[],
            records=records,
            source_outcomes=outcomes,
        )
        values = {
            "collection.json": collection,
            "candidate-ledger.json": dict(discovery_complete=True, entries=rows),
            "request.json": request,
        }
        for name, value in values.items():
            write(archive / name, value)
        (archive / "records.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
        )
        (archive / "failures.jsonl").write_bytes(b"")
        write(
            archive / "manifest.json",
            dict(
                status="complete", files={p.name: digest(p.read_bytes()) for p in archive.iterdir()}
            ),
        )
        write(scope / "plan/high-value-shortlist.json", dict(decisions=plan))
        inventory.update(
            cards_sha256=digest(source.read_bytes()),
            collection_manifest_sha256=digest((archive / "manifest.json").read_bytes()),
        )
        write(source.with_name("pr-inventory.json"), inventory)
        # Collection replay supplies only reader material; deployment independently
        # reopens and validates all sealed native files above, without mocks.
        original_by_id = {current.card_id: current for current in originals}

        class Writer(generator):
            def write_reader_entry(self, card_id, sources):
                if card_id not in ids[:written]:
                    return {}
                return {
                    **fixtures.FIELDS_VALUE,
                    **(field_overrides or {}).get(ids.index(card_id), {}),
                }

            def audit_reader_entry(self, card_id, fields, sources):
                receipt = fixtures.native_review(fields, sources)
                receipt["upstream_resolutions"] = fixtures.resolutions(original_by_id[card_id])
                receipt["upstream_history_hash"] = fixtures.upstream_history_hash(
                    original_by_id[card_id]
                )
                if card_id.startswith("arxiv:"):
                    _, catalog = review_passages(sources)
                    reply = {
                        key: dict(
                            verdict="not_applicable" if key == "sequence" else "supported",
                            display_field=field,
                            source_quote=next(iter(sources.values())),
                            citations=list(catalog),
                            reason="原文与稿件均无顺序主张。结论=not_applicable"
                            if key == "sequence"
                            else "稿件与原文一致。结论=supported",
                        )
                        for key, field in {
                            "sequence": "optimization",
                            "attribution": "effects_and_limits",
                            "comparison": "effects_and_limits",
                        }.items()
                    }
                    receipt["paper_relations"] = bind_relation_audit(
                        reply, fields, sources, catalog
                    )
                return fields, receipt

        output_root = scope / "generate"
        folder = output_root / DAY.isoformat() / "live-case/daily-report"
        failure = None
        try:
            run_daily_report(
                source,
                folder,
                Writer(),
                day=DAY,
                source_collection_path=archive,
                direct_reader_writing=True,
            )
        except DailyReportFailed as error:
            failure = error
        return SimpleNamespace(
            root=scope,
            archive=archive,
            output=output_root,
            folder=folder,
            ids=ids,
            failure=failure,
            source=source,
            writer=Writer,
            originals=originals,
        )

    return make


@pytest.mark.parametrize("mixed", [False, True], ids=["engineering", "mixed"])
@pytest.mark.parametrize("written", [0, 16, 17, 20])
def test_real_check_program_output_uses_written_subset(native_run, mixed, written):
    run = native_run(written, mixed=mixed)
    if written < 17:
        with pytest.raises(scheduler.GateError):
            scheduler.check_program_output(
                run.output, DAY.isoformat(), run.root, generator_src=ROOT / "src"
            )
        assert bool(run.failure) == (written == 0)
        return
    assert run.failure is None
    result = scheduler.check_program_output(
        run.output, DAY.isoformat(), run.root, generator_src=ROOT / "src"
    )
    assert result["entries"] == written and result["delivery_state"] == "reviewable"
    manifest = read(run.folder / "manifest.json")
    assert manifest["written_coverage"]["total"] == 20
    assert manifest["written_coverage"]["decided"] == written


@pytest.mark.parametrize("fault", ["duplicate", "unknown", "unexplained", "missing_expected"])
def test_real_scheduler_rejects_corrupted_scope_and_missing_explanations(native_run, fault):
    run = native_run()
    manifest = read(run.folder / "manifest.json")
    if fault == "duplicate":
        report = read(run.folder / "report.json")
        group = next(
            group
            for chapter in report["chapters"]
            for group in chapter["groups"]
            if group["entries"]
        )
        group["entries"].append(copy.deepcopy(group["entries"][0]))
        write(run.folder / "report.json", report)
    elif fault == "unknown":
        table = manifest["disposition_table"]
        table["items"][-1]["item_id"] = "github:pull:vllm-project/vllm:999999"
    elif fault == "unexplained":
        missing = set(run.ids[17:])
        manifest["review_checklist"] = [
            row for row in manifest["review_checklist"] if row["card_id"] not in missing
        ]
        write(run.folder / "review-checklist.json", manifest["review_checklist"])
    else:
        from sage_vllm_daily.contracts.paper_screening import delivery_result, disposition_table

        table = disposition_table(run.ids[:19], {}, run.ids[:17])
        manifest["disposition_table"] = table
        manifest["delivery_result"] = delivery_result(table)
        readiness = manifest["automation_readiness"]
        readiness.update(
            manifest["delivery_result"]["written_coverage"], expected_item_ids=run.ids[:19]
        )
    seal(run.folder, manifest)
    with pytest.raises(scheduler.GateError):
        scheduler.check_program_output(
            run.output, DAY.isoformat(), run.root, generator_src=ROOT / "src"
        )


EXPORT_FAILURES = [
    (action, name)
    for name in ("report.json", "report.md", "report.docx", "flow.svg", "flow.png", "numbers.json")
    for action in ("missing", "empty", "wrong-sha")
] + [
    ("interrupted", None),
    ("corrupt", "report.docx"),
    ("resealed", "report.docx"),
    ("empty-resealed", "report.docx"),
    ("missing-xml", "report.docx"),
    ("broken-xml", "report.docx"),
    ("no-body", "report.docx"),
    ("no-text", "report.docx"),
    ("resealed", "numbers.json"),
    ("resealed", "report.json"),
]


def damage_export(folder, scenario):
    import shutil

    fault, name = scenario
    if fault == "interrupted":
        shutil.rmtree(folder.parents[2])
        return
    path = folder / name
    if fault == "missing":
        path.unlink()
        return
    if fault.startswith("empty"):
        path.write_bytes(b"")
    if fault in {"corrupt", "resealed"}:
        path.write_bytes(b"corrupt")
    if fault in {"empty", "corrupt"}:
        return
    if fault in {"missing-xml", "broken-xml", "no-body", "no-text"}:
        with ZipFile(path) as package:
            parts = {n: package.read(n) for n in package.namelist() if n != "word/document.xml"}
        with ZipFile(path, "w") as package:
            for part, content in parts.items():
                package.writestr(part, content)
            if fault != "missing-xml":
                namespace = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                body = "<w:body><w:p/></w:body>" if fault == "no-text" else ""
                package.writestr(
                    "word/document.xml",
                    "<"
                    if fault == "broken-xml"
                    else f'<w:document xmlns:w="{namespace}">{body}</w:document>',
                )
    manifest = read(folder / "manifest.json")
    manifest["artifacts"][name] = "0" * 64 if fault == "wrong-sha" else digest(path.read_bytes())
    write(folder / "manifest.json", manifest)


@pytest.mark.parametrize("receipt", [False, True])
@pytest.mark.parametrize("scenario", [None, *EXPORT_FAILURES])
@pytest.mark.parametrize("legacy_mixed", [False, True])
def test_real_reconcile_and_next_schedule_never_rerun_valid_internal_draft(
    native_run, tmp_path, monkeypatch, scenario, legacy_mixed, receipt
):
    run = native_run(16, mixed=legacy_mixed, legacy_failure=legacy_mixed)
    assert run.failure is None
    assert gate["validate_coverage_files"](
        run.folder, run.root, run.archive, generator_src=ROOT / "src", allow_internal=True
    )
    assert (
        scheduler.check_program_output(
            run.output, DAY.isoformat(), run.root, generator_src=ROOT / "src", allow_internal=True
        )["entries"]
        == 16
    )
    with pytest.raises(scheduler.GateError):
        scheduler.check_program_output(
            run.output, DAY.isoformat(), run.root, generator_src=ROOT / "src"
        )
    data = run.root.parent / "scheduler"
    day_root = data / "days" / DAY.isoformat()
    # Keep real directory relationships and every artifact; no output gate is mocked.
    import shutil

    shutil.move(str(run.root), str(day_root))
    relative_output = run.output.relative_to(run.root)
    output = day_root / relative_output
    folder = output / DAY.isoformat() / "live-case/daily-report"
    attempt = day_root / "attempts/attempt-0001"
    attempt.mkdir(parents=True)
    if scenario:
        damage_export(folder, scenario)
    font = tmp_path / "font.ttf"
    font.write_bytes(b"offline")
    config = scheduler.Config(
        data, ROOT, font, tmp_path / "env", (sys.executable, "entrypoint.py"), start_date=DAY
    )
    controller = scheduler.Scheduler(config)
    now = datetime(2026, 10, 25, 8, tzinfo=timezone.utc)
    record = dict(
        status="running",
        job_id="local-fixture",
        command=["python", "run"],
        output_root=str(output),
        attempt_dir=str(attempt),
        started_at=scheduler.stamp(now - timedelta(hours=2)),
        attempts=[{}],
        automatic_attempts=1,
        source_qa="pending",
        resume={},
    )
    if receipt:
        write(
            attempt / "result.json",
            dict(
                job_id=record["job_id"],
                day=DAY.isoformat(),
                returncode=0,
                finished_at=scheduler.stamp(now),
            ),
        )
    monkeypatch.setattr(scheduler, "process_alive", lambda *args: False)
    monkeypatch.setattr(scheduler, "private_environment", lambda path: {})
    launches = []
    monkeypatch.setattr(
        scheduler.subprocess,
        "Popen",
        lambda *args, **kwargs: launches.append(args) or SimpleNamespace(pid=0, wait=lambda: 0),
    )
    controller.reconcile(record, DAY.isoformat(), now)
    valid = scenario is None
    assert record["status"] == ("review_blocked" if valid else "failed")
    if valid:
        assert record["candidate"]["delivery_state"] == "partial_draft"
        assert record["source_qa"] == "pending" and "retry_after" not in record
    else:
        assert "candidate" not in record and record["retry_after"]
    if receipt:
        assert record["last_exit_code"] == record["attempts"][-1]["returncode"] == 0
    else:
        assert record["last_exit_code"] is None
        assert "returncode" not in record["attempts"][-1]
        assert record["attempts"][-1]["exit_receipt"] == "missing"
        assert "exit receipt is missing" in record["last_error"]
    controller.save(
        dict(
            schema_version=1,
            generator_commit=scheduler.FROZEN_COMMIT,
            days={DAY.isoformat(): record},
        )
    )
    if not valid:
        capped = scheduler.Scheduler(replace(config, max_automatic_attempts=1))
        assert capped.run_once(now=now + timedelta(seconds=901))["status"] == "not_due"
        assert not launches
    result = controller.run_once(now=now + timedelta(seconds=901))
    assert len(launches) == (0 if valid else 1)
    assert result["status"] == ("not_due" if valid else "failed")


@pytest.mark.skipif(
    not IMPORTER.is_file(),
    reason="Set SAGE_DAILY_WEBSITE_IMPORTER to the readonly legacy website checkout",
)
def test_old_website_read_run_rejects_actual_internal_partial(native_run):
    run = native_run(16)
    assert IMPORTER.is_file(), "Readonly legacy importer must be available for this acceptance test"
    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-B",
            "-c",
            "import runpy,sys; from pathlib import Path; sys.path.insert(0,str(Path(sys.argv[1]).parent)); runpy.run_path(sys.argv[1])['read_run'](Path(sys.argv[2]))",
            str(IMPORTER),
            str(run.folder),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode != 0 and "运行尚未交付可预览日报" in result.stderr


@pytest.mark.parametrize("command", ["run", "assemble-report", "assemble-from-checkpoint"])
def test_actual_cli_summaries_label_internal_partial_and_gaps(
    native_run, tmp_path, monkeypatch, capsys, command
):
    from sage_vllm_daily import cli
    from sage_vllm_daily.daily_report import cli as report_cli

    run = native_run(16)
    if command == "run":
        monkeypatch.setattr(cli, "run_pipeline", lambda *args, **kwargs: run.folder.parent)
        args = [
            "run",
            "--input",
            str(tmp_path / "input.json"),
            "--daily-report",
            "--date",
            DAY.isoformat(),
            "--output",
            str(tmp_path / "out"),
        ]
    elif command == "assemble-report":
        monkeypatch.setattr(report_cli, "run_daily_report", lambda *args, **kwargs: run.folder)
        args = [
            "assemble-report",
            "--input",
            str(tmp_path / "cards.jsonl"),
            "--responses",
            str(run.folder / "responses.json"),
            "--output",
            str(tmp_path / "out"),
        ]
    else:
        args = [
            "assemble-from-checkpoint",
            "--checkpoint",
            str(run.folder),
            "--date",
            DAY.isoformat(),
            "--output",
            str(tmp_path / "assembled"),
        ]
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["sage-vllm-daily", *args])
    assert cli.main() == 0
    output = capsys.readouterr().out
    assert "仅限内部审阅的部分稿（禁止公开导入）" in output
    assert (
        "16/20" in output
        and "written_coverage_below_minimum" in output
        and "review-checklist.json" in output
    )
    assert "Draft ready for review" not in output and "Program checks completed" not in output
