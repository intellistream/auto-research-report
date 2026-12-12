"""Review3 regressions at the raw input, checkpoint and deployment boundaries."""

import json
import subprocess
import sys
from datetime import timedelta
from types import SimpleNamespace

import pytest
import test_reader_publication as fixtures
from test_arxiv_announcements import DAY as ANNOUNCED
from test_arxiv_announcements import NOW, item
from test_coverage_arxiv_announcements import collect_mixed_archive
from test_daily_report_deployment import scheduler
from test_paper_failure_resume import Reader, initial_card
from test_pr1_fix1_scheduler import ROOT, digest, gate, read, write
from test_pr1_fix1_scheduler import native_run as native_run_fixture
from test_production_daily_report import DAY
from test_reader_projection_nonblocking import seal

from sage_vllm_daily.contracts.paper_failures import legacy_paper_failure_scope
from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.contracts.stages import AnalysisFailure
from sage_vllm_daily.daily_report.checkpoint_assembly import assemble_from_checkpoint
from sage_vllm_daily.daily_report.reader_delivery import (
    ReaderReviewProtocol,
    _display_numbers_anchored,
    _validate_display_evidence,
)
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report
from sage_vllm_daily.retrieval.contracts import ArxivSource, RetrievalRequest, Window
from sage_vllm_daily.retrieval.projection import project_events
from sage_vllm_daily.retrieval.storage import replay_collection
from sage_vllm_daily.review.rules import extract_numbers
from sage_vllm_daily.schemas import EvidenceItem, PaperSubject

card, pipeline, native_run = fixtures.card, fixtures.pipeline, native_run_fixture


@pytest.mark.parametrize(
    "unit",
    [
        "卡",
        "张卡",
        "块卡",
        "块显卡",
        "张显卡",
        "块GPU",
        "颗 NPU",
        "GPU",
        "GPUs",
        "NPU",
        "NPUs",
        "card",
        "cards",
        "devices",
        "台设备",
    ],
)
def test_device_counts_never_share_a_dimension_with_durations_or_percentages(unit):
    source = f"8 {unit}"
    for extract in (extract_numbers, gate["_quantity_extract_numbers"]):
        assert extract(source)[0].unit == "device_count"
    for check in (_display_numbers_anchored, gate["_claim_display_numbers_anchored"]):
        assert check("八张卡", source)
        assert check(source, "eight local GPUs")
        for other in ("8 ms", "8%", "8 个百分点", "8 倍", "8 秒", "8 分钟", "8 小时"):
            assert not check(other, source)
            assert not check(source, other)
        assert not check(source, "8 steps")
        assert not check("八分钟", "8 layers")
        assert check("8 层", "8 layers")


@pytest.mark.parametrize(
    ("source", "supported", "rejected"),
    [
        ("single GPU", "一张卡", "一秒"),
        ("8-GPU server", "八张卡", "8%"),
        ("two local GPUs", "两块显卡", "2 倍"),
        ("TP=4\nvllm serve org/model --tensor-parallel-size 4", "4 张卡", "4 秒"),
        ("TP=4\nvllm serve org/model --tensor-parallel-size 8", "4", "4 卡"),
        ("+FETCH_TIMEOUT_MS = 1500", "1.5 秒", "1500 张卡"),
        ("Latency (ms): 200", "零点二秒", "200 张卡"),
        ("Output token throughput (tok/s): 8", "8 词元/秒", "八张卡"),
        ("threefold and tenfold reductions", "三倍和十倍", "三秒"),
        ("3 times as high as baseline", "三倍", "三张卡"),
        ("3 times", "3 次", "三倍"),
    ],
)
def test_declared_units_keep_their_dimension(source, supported, rejected):
    for check in (_display_numbers_anchored, gate["_claim_display_numbers_anchored"]):
        assert check(supported, source)
        assert not check(rejected, source)


@pytest.mark.parametrize("text", ["零点二秒", "0.2 秒"])
def test_only_duration_evidence_can_support_seconds(text):
    for source in ("200 ms and 0.2%", "0.2% and 200 ms", "0.2%"):
        refs = [dict(source_id="s", start=0, end=len(source), quote=source)]
        for validate in (_validate_display_evidence, gate["_claim_validate_display_evidence"]):
            if "ms" in source:
                validate(text, refs, {"s": source})
            else:
                with pytest.raises((ReaderReviewProtocol, ValueError), match="number_mismatch"):
                    validate(text, refs, {"s": source})


@pytest.mark.parametrize(
    "fault",
    [
        "empty_ledger",
        "missing_event",
        "duplicate",
        "good_first",
        "bad_first",
        "conflicting_version",
    ],
)
def test_original_unscreened_inputs_are_checked_before_reduction(native_run, tmp_path, fault):
    run = native_run(20, mixed=True, legacy_failure=True)
    assert run.failure is None
    event_path = run.source.with_name("events.jsonl")
    good = read(event_path)
    bad = {**good, "title": "Conflicting paper title"}
    rows = {
        "duplicate": [good, good],
        "good_first": [good, bad],
        "bad_first": [bad, good],
        "conflicting_version": [good, {**good, "version": "v2", "url": good["url"][:-2] + "v2"}],
        "empty_ledger": [good],
        "missing_event": [],
    }[fault]
    for folder in (run.source.parent, run.folder):
        (folder / "events.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf8"
        )
        if fault == "empty_ledger":
            inventory = read(folder / "pr-inventory.json")
            inventory["analysis_failures"] = []
            write(folder / "pr-inventory.json", inventory)
            write(folder / "analysis-failures.json", [])
    reason = (
        "legacy_paper_missing_decision_or_failure"
        if fault == "empty_ledger"
        else "legacy_paper_failure_event_missing_or_duplicate"
    )
    with pytest.raises(DailyReportFailed, match="input") as error:
        run_daily_report(
            run.source,
            tmp_path / "rejected",
            run.writer(),
            day=DAY,
            source_collection_path=run.archive,
            direct_reader_writing=True,
        )
    assert str(error.value.__context__) == reason
    assert not (tmp_path / "rejected/report.json").exists()
    seal(run.folder, read(run.folder / "manifest.json"))
    with pytest.raises(ValueError, match=reason):
        assemble_from_checkpoint(run.folder, tmp_path / "rejected-replay", day=DAY)
    with pytest.raises(ValueError, match="Legacy paper failure attribution"):
        gate["validate_coverage_files"](run.folder, run.root, run.archive, allow_internal=True)


def test_submission_failures_still_require_same_day_atom_and_abstract(native_run):
    run = native_run(20, mixed=True, legacy_failure=True)
    assert run.failure is None
    records = read(run.archive / "collection.json")["records"]
    cards = [json.loads(line) for line in (run.folder / "cards.jsonl").read_bytes().splitlines()]
    event = read(run.folder / "events.jsonl")
    failures = read(run.folder / "analysis-failures.json")
    metadata = records[-1]["metadata"]
    for check in (legacy_paper_failure_scope, gate["legacy_paper_failure_scope"]):

        def validate(rows, evidence):
            return check(
                rows,
                cards,
                [evidence],
                failures,
                date_basis="first_submission",
                day=DAY.isoformat(),
            )

        assert validate(records, event)["unscreened_failed_item_ids"] == [failures[0]["event_id"]]
        for atom in (
            None,
            "None",
            metadata["atom_id"][:-2] + "v2",
            "https://example.com/abs/2610.00002v1",
        ):
            wrong = {**records[-1], "metadata": {**metadata, "atom_id": atom}}
            with pytest.raises(ValueError):
                validate([*records[:-1], wrong], event)
        for change in (
            {"occurred_at": "2026-01-01T00:00:00+08:00"},
            {"abstract": ""},
            {"abstract": "Different abstract."},
            {"event_type": "publication"},
        ):
            with pytest.raises(ValueError):
                validate(records, {**event, **change})


@pytest.fixture
def announcement(tmp_path):
    day = ANNOUNCED.isoformat()
    root = tmp_path / "days" / day
    archive = root / "collections" / day / "complete"
    request = RetrievalRequest(
        window=Window.for_day(ANNOUNCED),
        sources=[ArxivSource(date_basis="announcement", categories=["cs.DC"], queries=["all:LLM"])],
    )
    collect_mixed_archive(
        tmp_path,
        request,
        [item(), item("2611.00002", title="LLM serving with a second cache")],
        archive,
    )
    bundle = replay_collection(archive)
    assert bundle.status == "complete"
    assert all(record.metadata.atom_id is None for record in bundle.records)
    event, missing = project_events(bundle).events
    assert event.event_type == missing.event_type == "publication"
    subject = PaperSubject(
        subject_id=f"arxiv:{event.arxiv_id}@{event.version}",
        arxiv_id=event.arxiv_id,
        version=event.version,
        title=event.title,
        url=event.url,
        observed_at=event.observed_at,
        provenance="arxiv",
        activity_events=[event],
    )
    abstract = EvidenceItem(
        item_id="abstract",
        source_type="arxiv_abstract",
        locator=str(subject.url),
        text=event.abstract,
        retrieved_at=event.observed_at,
        retrieved_round=0,
    )
    paper = initial_card(
        subject, SimpleNamespace(evidence_index=lambda: {subject.event_id: [abstract]})
    )
    paper.final_status, paper.review_status = "passed", "auto_passed"
    paper.report_section = ReportSectionAssignment(
        section_id="papers", reason="论文来源", evidence_item_ids=["abstract"], status="confirmed"
    )
    failure = AnalysisFailure(
        event_id=f"arxiv:{missing.arxiv_id}@{missing.version}",
        error_type="TimeoutError",
        retryable=True,
    )
    src = tmp_path / "cards.jsonl"
    src.write_text(paper.model_dump_json() + "\n", encoding="utf8")
    src.with_name("events.jsonl").write_text(
        "".join(row.model_dump_json() + "\n" for row in (event, missing)), encoding="utf8"
    )
    write(
        src.with_name("pr-inventory.json"),
        dict(
            day=day,
            cards_sha256=digest(src.read_bytes()),
            candidates=[],
            collection_complete=True,
            analysis_failures=[failure.model_dump(mode="json")],
            collection_manifest_sha256=digest((archive / "manifest.json").read_bytes()),
        ),
    )
    write(root / "plan/high-value-shortlist.json", {"decisions": {}})
    return SimpleNamespace(root=root, src=src, archive=archive, day=day, missing=failure.event_id)


def _generate(a):
    return run_daily_report(
        a.src,
        a.root / "generate" / a.day / "live-case/daily-report",
        Reader(),
        day=ANNOUNCED,
        source_collection_path=a.archive,
        direct_reader_writing=True,
    )


def test_announcement_pending_survives_two_assemblies_isolated_gate_and_reconcile(
    announcement, tmp_path
):
    a = announcement
    outputs = [_generate(a)]
    for label in ("assemble", "again"):
        outputs.append(
            assemble_from_checkpoint(
                outputs[-1], a.root / label / a.day / "live-case/daily-report", day=ANNOUNCED
            )
        )
    for folder in outputs:
        manifest = read(folder / "manifest.json")
        assert manifest["status"] == "internal_partial" and manifest["publication_ready"] is False
        assert (
            manifest["screen_coverage"]["decided"] == 1
            and manifest["screen_coverage"]["total"] == 2
        )
        assert manifest["automation_readiness"]["unscreened_failed_item_ids"] == [a.missing]
        assert manifest["written_cards"] == manifest["expected_cards"] == 1
        scope = read(folder / "legacy-paper-failure-scope.json")
        assert scope["date_basis"] == "announcement"
        assert all(row["metadata"]["atom_id"] is None for row in scope["records"])
        assert not (folder / "paper-selection.json").exists()
        output = folder.parents[2]
        with pytest.raises(scheduler.GateError):
            scheduler.check_program_output(output, a.day, a.root, require_arxiv=True)
        proof = scheduler.check_program_output(
            output, a.day, a.root, require_arxiv=True, allow_internal=True
        )
        assert proof["entries"] == 1 and proof["delivery_state"] == "partial_draft"
        assert proof["candidate_coverage_proof"]["paper_counts"]["pending"] == 1
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-S",
            "-X",
            "utf8",
            "-c",
            """
import runpy, sys
from pathlib import Path
assert not any(m.startswith('sage_vllm_daily') for m in sys.modules)
gate = runpy.run_path(sys.argv[1])
root, archive, *reports = map(Path, sys.argv[2:])
for report in reports:
    validate = gate['validate_coverage_files']
    assert validate(report, root, archive, allow_internal=True)['paper_counts']['pending'] == 1
    try:
        validate(report, root, archive)
    except ValueError:
        pass
    else:
        raise AssertionError('Public import accepted an internal draft')
assert not any(m.startswith('sage_vllm_daily') for m in sys.modules)
""",
            ROOT / "deploy/daily-report/coverage_gate.py",
            a.root,
            a.archive,
            *outputs,
        ],
        check=True,
    )
    controller = scheduler.Scheduler(
        scheduler.Config(
            tmp_path,
            ROOT,
            tmp_path / "font",
            tmp_path / "env",
            (sys.executable, "entrypoint.py"),
            start_date=ANNOUNCED,
        )
    )
    attempt = a.root / "attempts/attempt-0001"
    record = dict(
        status="running",
        job_id="announcement",
        command=["python", "run", "--arxiv-inference"],
        output_root=str(outputs[0].parents[2]),
        attempt_dir=str(attempt),
        started_at=scheduler.stamp(NOW - timedelta(hours=1)),
        attempts=[{}],
        resume={},
    )
    write(
        attempt / "result.json",
        dict(job_id=record["job_id"], day=a.day, returncode=0, finished_at=scheduler.stamp(NOW)),
    )
    controller.reconcile(record, a.day, NOW)
    assert record["status"] == "review_blocked" and "retry_after" not in record
    assert record["candidate"]["delivery_state"] == "partial_draft"


@pytest.mark.parametrize("fault", ["date", "version", "abstract", "atom", "basis"])
def test_wrong_announcement_failure_evidence_is_rejected(announcement, tmp_path, fault):
    a = announcement
    records = read(a.archive / "collection.json")["records"]
    cards = [read(a.src)]
    events = [
        json.loads(line) for line in a.src.with_name("events.jsonl").read_bytes().splitlines()
    ]
    ledger = read(a.src.with_name("pr-inventory.json"))["analysis_failures"]
    records[1]["metadata"].pop("atom_id")
    for check in (legacy_paper_failure_scope, gate["legacy_paper_failure_scope"]):
        assert check(records, cards, events, ledger, day=a.day, date_basis="announcement")[
            "unscreened_failed_item_ids"
        ] == [a.missing]
    folder = _generate(a)
    proof = read(folder / "legacy-paper-failure-scope.json")
    basis = "announcement"
    if fault == "date":
        records[1]["metadata"]["announcement_date"] = "2026-11-29"
    elif fault == "version":
        records[1]["metadata"]["version"] = "v2"
    elif fault == "abstract":
        records[1]["content"] = ""
        proof["records"][1].pop("abstract_sha256")
    elif fault == "atom":
        records[1]["metadata"]["atom_id"] = events[0]["url"]
    else:
        basis = proof["date_basis"] = "first_submission"
    for check in (legacy_paper_failure_scope, gate["legacy_paper_failure_scope"]):
        with pytest.raises(ValueError):
            check(records, cards, events, ledger, day=a.day, date_basis=basis)
    proof["records"][1]["metadata"].update(records[1]["metadata"])
    write(folder / "legacy-paper-failure-scope.json", proof)
    seal(folder, read(folder / "manifest.json"))
    with pytest.raises(ValueError, match="legacy_paper_"):
        assemble_from_checkpoint(folder, tmp_path / "rejected", day=ANNOUNCED)
    with pytest.raises(ValueError):
        gate["validate_coverage_files"](folder, a.root, a.archive, allow_internal=True)


@pytest.mark.parametrize("kind", ["list", "abstract"])
def test_unscreened_announcement_needs_both_original_html_responses(announcement, kind):
    a = announcement
    folder = _generate(a)
    collection = read(a.archive / "collection.json")
    suffix = "/catchup/" if kind == "list" else "/abs/2611.00002v1"
    response = next(r for r in collection["raw_responses"] if suffix in r["url"])
    (a.archive / "raw/sha256" / (response["body_sha256"] + ".bin")).unlink()
    with pytest.raises(DailyReportFailed, match="input"):
        run_daily_report(
            a.src,
            a.root / "invalid",
            Reader(),
            day=ANNOUNCED,
            source_collection_path=a.archive,
            direct_reader_writing=True,
        )
    with pytest.raises(ValueError):
        gate["validate_coverage_files"](folder, a.root, a.archive, allow_internal=True)
