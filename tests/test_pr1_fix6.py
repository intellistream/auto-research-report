"""Real scheduler closeout for sealed exports and unreadable Word packages."""

import shutil
import socket
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
import test_reader_publication as fixtures
from docx import Document
from test_daily_report_deployment import scheduler
from test_pr1_fix1_scheduler import ROOT, digest, read, write
from test_pr1_fix1_scheduler import native_run as native_run_fixture
from test_production_daily_report import DAY

card, pipeline, native_run = fixtures.card, fixtures.pipeline, native_run_fixture
DAY_KEY = DAY.isoformat()


def _break_package(folder, fault):
    path = folder / "report.docx"
    with ZipFile(path) as package:
        parts = {name: package.read(name) for name in package.namelist()}
    if fault == "no-main":
        parts["_rels/.rels"] = (
            b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'
        )
    elif fault == "no-image":
        del parts["word/media/image1.png"]
    elif fault == "no-styles":
        del parts["word/styles.xml"]
    elif fault == "bad-styles":
        parts["word/styles.xml"] = b"<"
    elif fault == "bad-rels":
        parts["word/_rels/document.xml.rels"] = b"<"
    elif fault in ("no-main-type", "template-main"):
        types = ET.fromstring(parts["[Content_Types].xml"])
        main = next(item for item in types if item.get("PartName") == "/word/document.xml")
        if fault == "no-main-type":
            types.remove(main)
        else:
            main.set(
                "ContentType",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml",
            )
        parts["[Content_Types].xml"] = ET.tostring(types)
    elif fault == "missing-properties":
        del parts["customXml/itemProps1.xml"]
    elif fault == "bad-property-rels":
        parts["customXml/_rels/item1.xml.rels"] = b"<"
    else:
        raise AssertionError(fault)
    with ZipFile(path, "w") as package:
        for part, content in parts.items():
            package.writestr(part, content)
    manifest = read(folder / "manifest.json")
    manifest["artifacts"]["report.docx"] = digest(path.read_bytes())
    write(folder / "manifest.json", manifest)
    expected = {
        "no-main-type": ValueError,
        "template-main": ValueError,
        "missing-properties": KeyError,
        "bad-property-rels": SyntaxError,
    }.get(fault, (KeyError, SyntaxError))
    with pytest.raises(expected):
        Document(path)


def check_closeout(data, monkeypatch, code, *, legacy, broken, written):
    root = data / "days" / DAY_KEY
    output = root / "generate"
    folder = output / DAY_KEY / "live-case/daily-report"
    args = output, DAY_KEY, root
    assert read(folder / "manifest.json")["written_cards"] == written
    for internal in (False, True):
        options = dict(require_arxiv=legacy, generator_src=ROOT / "src", allow_internal=internal)
        if broken or legacy or (written == 16 and not internal):
            with pytest.raises(scheduler.GateError):
                scheduler.check_program_output(*args, **options)
        else:
            checked = scheduler.check_program_output(*args, **options)
            assert checked["entries"] == written
            assert checked["candidate_coverage_proof"]
    assert (scheduler._retained_exports(output, DAY_KEY) is None) is broken
    attempt = root / "attempts/attempt-0001"
    attempt.mkdir(parents=True)
    font = data / "font.ttf"
    font.write_bytes(b"offline")
    config = scheduler.Config(
        data,
        ROOT,
        font,
        data / "env",
        (sys.executable, "entrypoint.py"),
        start_date=DAY,
        arxiv_inference=legacy,
    )
    controller = scheduler.Scheduler(config)
    now = datetime(2026, 10, 25, 8, tzinfo=timezone.utc)
    record = dict(
        status="running",
        job_id="sealed",
        command=["python", "run"]
        + (["--arxiv-inference", "--paper-high-value-screen"] if legacy else []),
        output_root=str(output),
        attempt_dir=str(attempt),
        started_at=scheduler.stamp(now - timedelta(hours=2)),
        attempts=[{}],
        automatic_attempts=1,
        source_qa="pending",
        resume={},
    )
    if code is not None:
        write(
            attempt / "result.json",
            dict(
                job_id="sealed",
                day=DAY_KEY,
                returncode=code,
                finished_at=scheduler.stamp(now),
                error_type="generation_timeout" if code == 124 else None,
            ),
        )
    launches = []
    monkeypatch.setattr(scheduler, "process_alive", lambda *args: False)
    monkeypatch.setattr(scheduler, "private_environment", lambda path: {})
    monkeypatch.setattr(
        scheduler.subprocess,
        "Popen",
        lambda *args, **kwargs: launches.append(args) or SimpleNamespace(pid=0, wait=lambda: 0),
    )
    controller.reconcile(record, DAY_KEY, now)
    assert record["last_exit_code"] == code
    if code is None:
        assert record["attempts"][0]["exit_receipt"] == "missing"
        assert "returncode" not in record["attempts"][0]
    else:
        assert record["attempts"][0]["returncode"] == code
    if broken:
        assert record["status"] == "failed" and "candidate" not in record and record["retry_after"]
    else:
        ready = written == 20 and not legacy and code in (0, None)
        assert record["status"] == ("review_ready" if ready else "review_blocked")
        assert record["source_qa"] == "pending" and "retry_after" not in record
        assert Path(record["candidate"]["report_dir"]) == folder
        if ready:
            assert record["candidate"]["candidate_coverage_proof"]
        else:
            assert "candidate_coverage_proof" not in record["candidate"]
            assert record["last_error"]
        if code:
            assert "nonzero exit code" in record["last_error"]
    controller.save(
        dict(schema_version=1, generator_commit=scheduler.FROZEN_COMMIT, days={DAY_KEY: record})
    )
    later = now + timedelta(seconds=901)
    capped = scheduler.Scheduler(replace(config, max_automatic_attempts=1))
    assert capped.run_once(now=later)["status"] == "not_due" and not launches
    result = controller.run_once(now=later)
    assert result["status"] == ("failed" if broken else "not_due")
    assert len(launches) == int(broken)
    if not broken:
        assert controller.load()["days"][DAY_KEY] == record


@pytest.mark.parametrize("kind", ["legacy", "partial", "reviewable"])
@pytest.mark.parametrize("code", [None, 0, 124, 1])
def test_sealed_word_relationships_and_worker_exit(native_run, tmp_path, monkeypatch, kind, code):
    source = tmp_path / "case"
    written = 20 if kind == "reviewable" else 16
    if kind == "legacy":
        with ZipFile(ROOT / "tests/fixtures/daily-report/b85df967-internal-partial.zip") as data:
            data.extractall(source)
    else:
        assert native_run(written).failure is None
    relative = Path("generate") / DAY_KEY / "live-case/daily-report"
    assert Document(source / relative / "report.docx").paragraphs
    for fault in (
        "complete",
        "no-main",
        "no-image",
        "bad-styles",
        "no-styles",
        "bad-rels",
        "no-main-type",
        "template-main",
        "missing-properties",
        "bad-property-rels",
    ):
        data = tmp_path / fault
        root = data / "days" / DAY_KEY
        shutil.copytree(source, root)
        if fault != "complete":
            _break_package(root / relative, fault)
        with monkeypatch.context() as patch:
            check_closeout(
                data,
                patch,
                code,
                legacy=kind == "legacy",
                broken=fault != "complete",
                written=written,
            )


def test_word_relationships_resolve_main_type_and_skip_external_targets(tmp_path, monkeypatch):
    def deny_network(*args, **kwargs):
        pytest.fail("External OPC links must not be fetched")

    monkeypatch.setattr(socket, "socket", deny_network)
    with ZipFile(ROOT / "tests/fixtures/daily-report/b85df967-internal-partial.zip") as archive:
        doc = archive.read(f"generate/{DAY_KEY}/live-case/daily-report/report.docx")
    with ZipFile(BytesIO(doc)) as package:
        parts = {name: package.read(name) for name in package.namelist()}
    roots = ET.fromstring(parts["_rels/.rels"])
    main = next(item for item in roots if item.get("Type").endswith("/officeDocument"))
    main.set("Target", "/word/renamed.xml")
    parts["_rels/.rels"] = ET.tostring(roots)
    parts["word/renamed.xml"] = parts.pop("word/document.xml")
    parts["word/_rels/renamed.xml.rels"] = parts.pop("word/_rels/document.xml.rels")
    nested = ET.fromstring(parts["customXml/_rels/item1.xml.rels"])
    rel = nested[0]
    ET.SubElement(
        nested,
        rel.tag,
        Id="ext",
        Type="hyperlink",
        TargetMode="External",
        Target="https://offline.invalid/link.xml",
    )
    ET.SubElement(nested, rel.tag, Id="cycle", Type="customXml", Target="../word/renamed.xml")
    parts["customXml/_rels/item1.xml.rels"] = ET.tostring(nested)
    types = ET.fromstring(parts["[Content_Types].xml"])
    override = next(item for item in types if item.get("PartName") == "/word/document.xml")
    default = next(item for item in types if item.get("Extension") == "xml")
    path = tmp_path / "report.docx"

    def check():
        parts["[Content_Types].xml"] = ET.tostring(types)
        with ZipFile(path, "w") as package:
            for name, content in parts.items():
                package.writestr(name, content)
        scheduler._check_docx(path)

    override.set("PartName", "/word/renamed.xml")
    check()
    default.set("ContentType", override.get("ContentType"))
    override.set("ContentType", "application/xml")
    with pytest.raises(scheduler.GateError, match="content type"):
        check()
    types.remove(override)
    check()
    parts["customXml/itemProps1.xml"] = b"<"
    with pytest.raises(scheduler.GateError):
        check()
