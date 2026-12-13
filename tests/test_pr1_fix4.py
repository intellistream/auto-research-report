"""Review4 regression tests at the original input and deployment boundaries."""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import test_reader_publication as fixtures
from test_daily_report_deployment import scheduler
from test_pr1_fix1_scheduler import EXPORT_FAILURES, ROOT, damage_export, digest, gate, read, write
from test_pr1_fix1_scheduler import native_run as native_run_fixture
from test_pr1_fix2 import _check_written, _reader_runs, assert_exports_omit
from test_production_daily_report import DAY
from test_reader_projection_nonblocking import seal

from sage_vllm_daily.daily_report.checkpoint_assembly import assemble_from_checkpoint
from sage_vllm_daily.daily_report.reader_delivery import _display_numbers_anchored
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report

card, pipeline, native_run = fixtures.card, fixtures.pipeline, native_run_fixture

PLAIN = (
    "接收端在八张卡上复用已有缓存块。",
    "接收端在 8 张卡上复用已有缓存块。",
    "复用缓存块耗时三分钟。",
    "复用缓存块耗时 3 分钟。",
)
GRAPHICS = tuple(text.replace("张卡", "块显卡") for text in PLAIN)
HARDWARE = tuple(
    f"接收端在{n}张 H100 {unit}上复用已有缓存块。" for unit in ("显卡", "卡") for n in ("八", " 8 ")
)
RATIOS = (
    "缓存复用吞吐量为基线的三倍。",
    "缓存复用吞吐量为基线的 3 倍。",
    "接收端的吞吐量是基线的三倍。",
    "接收端的吞吐量是基线的 3 倍。",
)
HIGHER = (
    "缓存复用吞吐量上升至基线的三倍。",
    "缓存复用吞吐量上升至基线的 3 倍。",
    "接收端的吞吐量增加到基线的三倍。",
    "接收端的吞吐量增加到基线的 3 倍。",
)
CONDITIONS = tuple(
    f"接收端{action}{count}卡时，复用已有缓存块。"
    for action in ("使用", "采用")
    for count in ("八", " 8 ")
)
NVIDIA_SOURCE = "On 8 NVIDIA H100 GPUs, reuse takes 5 ms."
LATENCY = tuple(t.replace("吞吐量", "时延") for t in HIGHER)
MEMORY = tuple(t.replace("吞吐量", "内存占用") for t in HIGHER)


@pytest.mark.parametrize(
    "source,texts,expected",
    [
        ("", PLAIN, 16),
        ("", GRAPHICS, 16),
        ("On 8 GPUs, reuse takes 3 minutes.", PLAIN, 20),
        ("On 8 GPUs, reuse takes 3 minutes.", CONDITIONS, 20),
        ("Throughput with 8 GPUs is 3x baseline.", RATIOS, 20),
        ("Throughput with 8 GPUs is three times as high as baseline.", RATIOS, 20),
        ("Throughput with caching rose three-fold.", HIGHER, 20),
        ("Throughput increased three-fold without any accuracy loss.", HIGHER, 20),
        (NVIDIA_SOURCE, HARDWARE, 20),
        (NVIDIA_SOURCE, tuple(t.replace("H100", "HuaweiH100") for t in HARDWARE), 16),
        (NVIDIA_SOURCE, tuple(t.replace("H100", "AMDH100") for t in HARDWARE), 16),
        ("Latency: baseline 30 ms -> 10 ms. Memory usage increased 2x.", LATENCY, 16),
        ("Memory usage: baseline 30 GB -> 10 GB. Throughput increased 2x.", MEMORY, 16),
        ("Latency: baseline 10 ms -> 30 ms. Memory usage increased 2x.", LATENCY, 20),
        ("Memory usage: baseline 10 GB -> 30 GB. Throughput increased 2x.", MEMORY, 20),
    ],
    ids=[
        "absent",
        "graphics",
        "plain",
        "card-condition",
        "with-3x",
        "with-times",
        "rose",
        "without-loss",
        "model",
        "wrong-huawei",
        "wrong-amd",
        "reversed-latency",
        "reversed-memory",
        "increased-latency",
        "increased-memory",
    ],
)
def test_review4_quantity_exports(native_run, monkeypatch, source, texts, expected):
    import xml.etree.ElementTree as ET

    monkeypatch.setitem(fixtures.SOURCES, "body", fixtures.SOURCES["body"] + " " + source)
    run = native_run(
        20, field_overrides={16 + i: {"effects_and_limits": text} for i, text in enumerate(texts)}
    )
    assert run.failure is None
    for folder in _reader_runs(run):
        _check_written(folder, run, expected)
        manifest = read(folder / "manifest.json")
        assert manifest["written_cards"] == expected and manifest["expected_cards"] == 20
        assert manifest["publication_ready"] is False
        assert len(read(folder / "report.json")["numbers"]) == expected
        if expected == 16:
            assert manifest["status"] == "internal_partial"
            assert_exports_omit(folder, texts)
            assert set(run.ids[16:]) <= {row["card_id"] for row in manifest["review_checklist"]}
        else:
            assert manifest["delivery_result"]["state"] == "reviewable"
            with ZipFile(folder / "report.docx") as docx:
                word = "".join(ET.fromstring(docx.read("word/document.xml")).itertext())
            for body in (
                word,
                (folder / "report.json").read_text("utf8"),
                (folder / "report.md").read_text("utf8"),
            ):
                assert all(text in body for text in texts)


def test_explicit_increase_does_not_invert_latency_or_memory():
    for check in (_display_numbers_anchored, gate["_claim_display_numbers_anchored"]):
        latency = "Latency: 30 ms -> 10 ms. Memory usage increased 2x."
        memory = "Memory usage: 30 GB -> 10 GB. Throughput increased 2x."
        assert not check(LATENCY[0], latency)
        assert not check(MEMORY[0], memory)
        assert check("时延缩短三倍。", latency)
        assert check("内存占用减少三倍。", memory)


@pytest.mark.parametrize("receipt", [False, True])
@pytest.mark.parametrize("scenario", [None, *EXPORT_FAILURES])
def test_frozen_partial_does_not_schedule_another_generation(
    tmp_path, monkeypatch, receipt, scenario
):
    # Real b85df967 offline run. Only the local input path in diagnostics and the
    # two corresponding diagnostic digests were redacted when packing this archive.
    archive = ROOT / "tests/fixtures/daily-report/b85df967-internal-partial.zip"
    day = DAY.isoformat()
    root = tmp_path / "days" / day
    with ZipFile(archive) as data:
        data.extractall(root)
    output = root / "generate"
    folder = output / day / "live-case/daily-report"
    old_scope = folder / "legacy-paper-failure-scope.json"
    assert (
        digest(old_scope.read_bytes())
        == "2cb4ac8666288acb9caa672979fd2cab47673defcfacc246150bb6b1b96eb372"
    )
    assert "date_basis" not in read(old_scope)
    assert read(folder / "manifest.json")["written_cards"] == 16
    before = {file.name: digest(file.read_bytes()) for file in folder.iterdir()}
    with pytest.raises(ValueError, match="legacy_paper_failure_scope_binding"):
        assemble_from_checkpoint(folder, tmp_path / "replay", day=DAY)
    with pytest.raises(scheduler.GateError):
        scheduler.check_program_output(output, day, root, require_arxiv=True)
    with pytest.raises(scheduler.GateError, match="Legacy paper failure scope differs"):
        scheduler.check_program_output(output, day, root, require_arxiv=True, allow_internal=True)
    if scenario:
        damage_export(folder, scenario)

    font = tmp_path / "font.ttf"
    font.write_bytes(b"offline")
    controller = scheduler.Scheduler(
        scheduler.Config(
            tmp_path,
            ROOT,
            font,
            tmp_path / "env",
            (sys.executable, "entrypoint.py"),
            start_date=DAY,
            arxiv_inference=True,
        )
    )
    now = datetime(2026, 10, 25, 8, tzinfo=timezone.utc)
    attempt = root / "attempts/attempt-0001"
    attempt.mkdir(parents=True)
    record = dict(
        status="running",
        job_id="frozen-run",
        command=["python", "run", "--arxiv-inference"],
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
            dict(job_id=record["job_id"], day=day, returncode=0, finished_at=scheduler.stamp(now)),
        )
    monkeypatch.setattr(scheduler, "process_alive", lambda *args: False)
    monkeypatch.setattr(scheduler, "private_environment", lambda path: {})
    calls = []
    monkeypatch.setattr(
        scheduler.subprocess,
        "Popen",
        lambda *args, **kwargs: calls.append(args) or SimpleNamespace(pid=0, wait=lambda: 0),
    )
    controller.reconcile(record, day, now)
    if scenario:
        assert record["status"] == "failed" and record["retry_after"]
        assert "candidate" not in record
    else:
        assert record["status"] == "review_blocked" and "retry_after" not in record
        assert (
            record["source_qa"] == "pending"
            and "Legacy paper failure scope differs" in record["last_error"]
        )
        assert Path(record["candidate"]["report_dir"]) == folder
        assert "candidate_coverage_proof" not in record["candidate"]
    if receipt:
        assert record["last_exit_code"] == record["attempts"][-1]["returncode"] == 0
    else:
        assert record["last_exit_code"] is None and "returncode" not in record["attempts"][-1]
        assert record["attempts"][-1]["exit_receipt"] == "missing"
        assert "exit receipt is missing" in record["last_error"]
    controller.save(
        dict(schema_version=1, generator_commit=scheduler.FROZEN_COMMIT, days={day: record})
    )
    result = controller.run_once(now=now + timedelta(seconds=901))
    if scenario:
        assert result["status"] == "failed" and len(calls) == 1
        return
    assert result["status"] == "not_due"
    assert not calls and controller.load()["days"][day] == record
    assert record["automatic_attempts"] == 1 and len(record["attempts"]) == 1
    assert before == {file.name: digest(file.read_bytes()) for file in folder.iterdir()}


@pytest.mark.parametrize(
    "case",
    [
        "historical",
        "native",
        "utc",
        "other_paper",
        "wrong_version",
        "wrong_paper",
        "wrong_time",
        "v2_first",
        "v2_last",
        "v2_wrong_metadata",
    ],
)
def test_submission_event_identity_in_all_three_entry_points(native_run, tmp_path, case):
    run = native_run(20, mixed=True, legacy_failure=True)
    assert run.failure is None
    original = read(run.source.with_name("events.jsonl"))
    same = dict(original, event_id="arxiv:2610.00002:first_submission:2026-10-24T00:00:00+08:00")
    other = dict(
        original,
        event_id="arxiv:2610.00001@v1",
        arxiv_id="2610.00001",
        url="https://arxiv.org/abs/2610.00001v1",
        title="Synthetic KV serving study",
    )
    v2 = dict(
        original,
        event_id="arxiv:2610.00002@v2",
        version="v2",
        url="https://arxiv.org/abs/2610.00002v2",
    )
    rows = {
        "historical": [original],
        "native": [same],
        "utc": [dict(same, event_id="arxiv:2610.00002:first_submission:2026-10-23T16:00:00Z")],
        "other_paper": [other, original],
        "wrong_version": [dict(original, event_id=v2["event_id"])],
        "wrong_paper": [dict(original, event_id=other["event_id"])],
        "wrong_time": [
            dict(same, event_id="arxiv:2610.00002:first_submission:2026-10-24T00:00:01+08:00")
        ],
        "v2_first": [v2, original],
        "v2_last": [original, v2],
        "v2_wrong_metadata": [original, dict(other, event_id=v2["event_id"])],
    }[case]
    for folder in (run.source.parent, run.folder):
        (folder / "events.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf8"
        )
    seal(run.folder, read(run.folder / "manifest.json"))

    def generate():
        return run_daily_report(
            run.source,
            tmp_path / "generated",
            run.writer(),
            day=DAY,
            source_collection_path=run.archive,
            direct_reader_writing=True,
        )

    def assemble():
        return assemble_from_checkpoint(run.folder, tmp_path / "assembled", day=DAY)

    def verify(folder):
        return gate["validate_coverage_files"](folder, run.root, run.archive, allow_internal=True)

    if case in {"historical", "native", "utc", "other_paper"}:
        for output in (run.folder, generate(), assemble()):
            assert verify(output)["paper_counts"]["pending"] == 1
            manifest = read(output / "manifest.json")
            assert manifest["status"] == "internal_partial"
            assert manifest["written_cards"] == manifest["expected_cards"] == 20
            assert manifest["screen_coverage"]["total"] == 2
    else:
        reason = (
            "legacy_paper_failure_event_missing_or_duplicate"
            if case.startswith("v2_")
            else "legacy_paper_failure_date_or_identity"
        )
        with pytest.raises(DailyReportFailed, match="input") as error:
            generate()
        assert str(error.value.__context__) == reason
        assert not (tmp_path / "generated/report.json").exists()
        with pytest.raises(ValueError, match=reason):
            assemble()
        with pytest.raises(ValueError, match="Legacy paper failure attribution"):
            verify(run.folder)
