"""Review2 regressions through native writing, sealed replay and real deployment."""

import copy
import json
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
import test_reader_publication as fixtures
from test_pr1_fix1_scheduler import ROOT, gate, read, write
from test_pr1_fix1_scheduler import native_run as native_run_fixture
from test_production_daily_report import DAY
from test_reader_projection_nonblocking import seal

from sage_vllm_daily.contracts.daily_report import DailyReportInput
from sage_vllm_daily.contracts.paper_failures import legacy_paper_failure_scope
from sage_vllm_daily.contracts.reader_receipts import reader_content_issue
from sage_vllm_daily.daily_report.checkpoint_assembly import assemble_from_checkpoint
from sage_vllm_daily.daily_report.draft_delivery import (
    require_written_drafts,
    retain_written_drafts,
)
from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader import reader_field_assessment
from sage_vllm_daily.daily_report.reader_delivery import _display_numbers_anchored
from sage_vllm_daily.orchestration.daily_report import run_daily_report

card, pipeline = fixtures.card, fixtures.pipeline
native_run = native_run_fixture

UNSOURCED = (
    "启用外部缓存的八张卡测试可以复用已有缓存块。",
    "启用外部缓存的 8 张卡测试可以复用已有缓存块。",
    "接收端在三分钟内复用已有缓存块。",
    "接收端在 3 分钟内复用已有缓存块。",
)
DIAGNOSTICS = (
    "处理 core/worker/sample.py文件的导入。",
    "出现ImportError: missing symbol。",
    "出现 ImportError：missing symbol。",
    "处理core/worker/sample.py中的导入。",
    "出现RuntimeError：cache failed。",
)
CHINESE_DETAILS = (
    "出现RuntimeError：缓存加载失败。",
    "出现ImportError:无法导入模块。",
    "出现ValueError：输入不能为空。",
    "出现RuntimeError:缓存初始化失败。",
    "出现FileNotFoundError：找不到指定文件。",
)


def assert_exports_omit(output, texts):
    with ZipFile(output / "report.docx") as archive:
        word = "".join(ET.fromstring(archive.read("word/document.xml")).itertext())
    for body in (
        (output / "report.md").read_text("utf-8"),
        json.dumps(read(output / "report.json"), ensure_ascii=False),
        word,
    ):
        assert all(text not in body for text in texts)


@pytest.mark.parametrize(
    "text,source,valid",
    [
        *((text, fixtures.SOURCES["body"], False) for text in UNSOURCED),
        ("八块显卡复用缓存。", fixtures.SOURCES["body"], False),
        ("两小时后复用缓存。", fixtures.SOURCES["body"], False),
        ("五秒后复用缓存。", fixtures.SOURCES["body"], False),
        ("零点二秒后复用缓存。", fixtures.SOURCES["body"], False),
        ("八张卡复用缓存。", "On 8 GPUs, cache is reused.", True),
        ("八块显卡复用缓存。", "On 8 GPUs, cache is reused.", True),
        ("三分钟后复用缓存。", "Cache reuse takes 3 minutes.", True),
        ("两小时后复用缓存。", "Cache reuse takes 2 hours.", True),
        ("五秒后复用缓存。", "Cache reuse takes 5 seconds.", True),
        ("零点二秒后复用缓存。", "Cache reuse takes 200 ms.", True),
        ("接收端约三分钟完成。", "Measured time is 181 seconds.", True),
        ("第三步复用缓存。", fixtures.SOURCES["body"], True),
        ("模拟结果与实测相差不到2个百分点。", "The error is less than 2%.", True),
    ],
)
def test_natural_quantities_match_native_and_standalone(text, source, valid):
    assert _display_numbers_anchored(text, source) is valid
    assert gate["_claim_display_numbers_anchored"](text, source) is valid
    assert (
        bool(reader_field_assessment("effects_and_limits", text, [source])["fact_risks"])
        is not valid
    )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("text", ["接收端耗时 0.2 秒。", "接收端耗时零点二秒。"])
def test_scan_all_source_quantities_before_rejecting_conversion(reverse, text):
    sentences = ["Latency was 200 ms.", "Throughput increased by 0.2%."]
    source = " ".join(reversed(sentences) if reverse else sentences)
    for validator in (_display_numbers_anchored, gate["_claim_display_numbers_anchored"]):
        assert validator(text, source)
        assert not validator(text, "Throughput increased by 0.2%.")
        assert not validator("接收端耗时 200 秒。", "Latency was 200 ms.")
    assert not reader_field_assessment("effects_and_limits", text, [source])["fact_risks"]
    assert (
        fixtures.native_review(
            {**fixtures.FIELDS_VALUE, "effects_and_limits": text}, {"body": source}
        )["status"]
        == "verified"
    )


def _reader_runs(run):
    def destination(mode):
        return run.root / mode / DAY.isoformat() / "live-case/daily-report"

    resumed = run_daily_report(
        run.source,
        destination("resume"),
        run.writer(),
        day=DAY,
        source_collection_path=run.archive,
        direct_reader_writing=True,
        reader_checkpoint=run.folder,
    )
    assembled = assemble_from_checkpoint(run.folder, destination("assembled"), day=DAY)
    return run.folder, resumed, assembled


def _check_written(folder, run, written):
    from test_daily_report_deployment import scheduler

    args = (folder.parents[2], DAY.isoformat(), run.root)
    if written == 20:
        assert scheduler.check_program_output(*args, generator_src=ROOT / "src")["entries"] == 20
    else:
        with pytest.raises(scheduler.GateError):
            scheduler.check_program_output(*args, generator_src=ROOT / "src")
    result = scheduler.check_program_output(*args, generator_src=ROOT / "src", allow_internal=True)
    assert result["entries"] == written
    assert result["delivery_state"] == ("reviewable" if written == 20 else "partial_draft")


@pytest.mark.parametrize(
    "suffix,unit,written",
    [
        ("", "张卡", 16),
        ("", "块显卡", 16),
        (" On 8 GPUs, reuse takes 3 minutes.", "张卡", 20),
        (" On 3 GPUs, reuse takes 8 ms.", "张卡", 16),
    ],
)
def test_twenty_quantities_in_generate_resume_assemble_and_real_scheduler(
    native_run, monkeypatch, suffix, unit, written
):
    monkeypatch.setitem(fixtures.SOURCES, "body", fixtures.SOURCES["body"] + suffix)
    texts = tuple(text.replace("张卡", unit) for text in UNSOURCED)
    run = native_run(
        20,
        field_overrides={16 + i: {"effects_and_limits": text} for i, text in enumerate(texts)},
    )
    assert run.failure is None
    for folder in _reader_runs(run):
        manifest = read(folder / "manifest.json")
        assert manifest["written_coverage"]["decided"] == written
        assert manifest["written_coverage"]["total"] == 20
        assert manifest["delivery_result"]["state"] == (
            "reviewable" if written == 20 else "partial_draft"
        )
        assert len(read(folder / "report.json")["numbers"]) == written
        assert manifest["publication_ready"] is False
        if written == 16:
            assert manifest["status"] == "internal_partial"
            assert_exports_omit(folder, texts)
            assert set(run.ids[16:]) <= {row["card_id"] for row in manifest["review_checklist"]}
        proof = gate["validate_coverage_files"](
            folder, run.root, run.archive, generator_src=ROOT / "src", allow_internal=True
        )
        assert proof
        _check_written(folder, run, written)


@pytest.mark.parametrize(
    "text", (*DIAGNOSTICS, *CHINESE_DETAILS, "出现RuntimeError：[缓存]加载失败。")
)
def test_mixed_script_diagnostics_are_hard_in_both_writers(text):
    assert reader_content_issue(text)
    assert gate["reader_content_issue"](text)
    fields = {**fixtures.FIELDS_VALUE, "optimization": text}
    sources = {"body": fixtures.SOURCES["body"] + " " + text}

    class Offline(ModelGenerator):
        def __init__(self):
            self.fallbacks = []

        def _generate(self, *args, **kwargs):
            return json.dumps(fields)

        def _fact_check(self, identity, claims, *args, **kwargs):
            return set(claims)

    for method in ("draft_reader_entry", "write_reader_entry"):
        assert "optimization" not in getattr(Offline(), method)("subject", sources)


@pytest.mark.parametrize(
    "text",
    [
        "Hopper、Humming、MXFP8、Marlin、Blackwell、Azure 可以复用缓存。",
        "来源为 https://example.com/core/worker/sample.py 。",
        "ImportErrors 和 SomeImportErrorDetails 是示例名称。",
        "发生缓存加载失败时，系统会跳过该条记录。",
        "链接 https://example.org/docs/RuntimeError:details 可以阅读。",
    ],
)
def test_legitimate_names_urls_and_compound_words_are_not_raw_diagnostics(text):
    assert reader_content_issue(text) is None
    assert gate["reader_content_issue"](text) is None


@pytest.mark.parametrize("texts", [DIAGNOSTICS, CHINESE_DETAILS])
def test_twenty_diagnostics_in_native_and_legacy_no_assessment_checkpoint(
    native_run, monkeypatch, texts
):
    monkeypatch.setitem(fixtures.SOURCES, "body", fixtures.SOURCES["body"] + " ".join(texts))
    run = native_run(
        20, field_overrides={15 + i: {"optimization": text} for i, text in enumerate(texts)}
    )
    assert run.failure is None
    folders = _reader_runs(run)
    for folder in folders:
        _check_written(folder, run, 15)
    entries, deliveries = (
        read(run.folder / "reader-entries.json"),
        read(run.folder / "reader-delivery.json"),
    )
    # A complete legal draft without a receipt must remain among the 15.
    legal = run.ids[0]
    entries[legal].pop("assessment", None)
    deliveries[legal].pop("assessment", None)
    deliveries[legal]["receipt"] = None
    for i, text in enumerate(texts):
        identity = run.ids[15 + i]
        entries[identity]["fields"] = {**fixtures.FIELDS_VALUE, "optimization": text}
        entries[identity].pop("assessment", None)
        deliveries.setdefault(identity, {})["final"] = dict(entries[identity]["fields"])
        deliveries[identity].pop("assessment", None)
        deliveries[identity]["receipt"] = None
    for name, value in (("reader-entries.json", entries), ("reader-delivery.json", deliveries)):
        write(run.folder / name, value)
    seal(run.folder, read(run.folder / "manifest.json"))
    assembled = assemble_from_checkpoint(
        run.folder, run.root / "legacy" / DAY.isoformat() / "live-case/daily-report", day=DAY
    )
    _check_written(assembled, run, 15)
    for folder in (*folders, assembled):
        manifest = read(folder / "manifest.json")
        assert manifest["written_coverage"]["decided"] == 15
        assert manifest["written_coverage"]["total"] == 20
        assert manifest["status"] == "internal_partial"
        assert_exports_omit(folder, texts)
        assert read(folder / "review-checklist.json") == manifest["review_checklist"]
        checklist = {row["card_id"]: row for row in manifest["review_checklist"]}
        assert all("hard_content" in checklist[identity]["categories"] for identity in run.ids[15:])
        assert legal in read(folder / "report.json")["numbers"]


def test_legacy_unscreened_failure_never_promotes_to_keep_in_native_or_assembly(
    native_run, tmp_path
):
    run = native_run(20, mixed=True, legacy_failure=True)
    assert run.failure is None
    assembled = assemble_from_checkpoint(run.folder, tmp_path / "assembled", day=DAY)
    twice = assemble_from_checkpoint(assembled, tmp_path / "twice", day=DAY)
    missing = "arxiv:2610.00002@v1"
    for folder in (run.folder, assembled, twice):
        manifest = read(folder / "manifest.json")
        table = manifest["disposition_table"]
        counts = table["counts"]
        assert counts["candidates"] == 2 and counts["kept"] == 1
        assert counts["screen_pending"] == 1 and counts["unselected_failed"] == 1
        assert counts["expected"] == counts["engineering_expected"] + counts["paper_expected"] == 20
        assert counts["total"] == counts["engineering"] + counts["papers"] == 20
        assert (
            counts["writing_pending"]
            == counts["engineering_pending"] + counts["paper_writing_pending"]
            == 0
        )
        assert (
            manifest["screen_coverage"]["decided"] == 1
            and manifest["screen_coverage"]["total"] == 2
        )
        assert (
            manifest["written_coverage"]["decided"] == manifest["written_coverage"]["total"] == 20
        )
        assert manifest["status"] == "internal_partial"
        assert missing not in read(folder / "report.json")["numbers"]
        publication = read(folder / "publication-decisions.json")
        assert missing not in {
            row["item_id"] for key in ("ready_items", "blocked_items") for row in publication[key]
        }
        assert missing in {row["card_id"] for row in manifest["review_checklist"]}
        assert manifest["review_checklist"][0]["card_id"] == missing
        assert "paper_screen" in manifest["review_checklist"][0]["categories"]
        assert manifest["paper_screen_pending"] == 1
        assert manifest["automation_readiness"]["unscreened_failed_item_ids"] == [missing]
        notice = read(folder / "report.json")["coverage_notice"]
        assert "候选 2 篇 = 保留 1 + 排除 0 + 待筛 1" in notice
        assert "工程应写 19 条、待写 0 条" in notice
        assert gate["validate_coverage_files"](
            folder, run.root, run.archive, generator_src=ROOT / "src", allow_internal=True
        )
        with pytest.raises(ValueError):
            gate["validate_coverage_files"](
                folder, run.root, run.archive, generator_src=ROOT / "src"
            )


@pytest.mark.parametrize("rewritten", [False, True])
def test_selected_paper_failure_stays_expected_and_rewrite_counts_once(native_run, rewritten):
    run = native_run(20, mixed=True)
    identity = run.ids[0]
    failures = [
        dict(event_id=identity, stage="analysis", error_type="TimeoutError", retryable=True)
    ]
    native = [json.loads(line) for line in (run.folder / "cards.jsonl").read_bytes().splitlines()]
    scope = legacy_paper_failure_scope(
        read(run.archive / "collection.json")["records"], native, [], failures
    )
    assert scope["selected_failed_item_ids"] == [identity]
    assert not scope["unscreened_failed_item_ids"]
    entries = read(run.folder / "reader-entries.json")
    deliveries = read(run.folder / "reader-delivery.json")
    if not rewritten:
        entries.pop(identity, None)
        deliveries.pop(identity, None)
    batch = DailyReportInput.model_validate(read(run.folder / "projection-input.json"))
    readiness = retain_written_drafts(batch, entries, deliveries, failures=failures)
    manifest = {}
    require_written_drafts(manifest, readiness)
    counts = manifest["disposition_table"]["counts"]
    assert counts["expected"] == 20 and counts["paper_expected"] == 1
    assert counts["total"] == 19 + rewritten
    assert counts["paper_writing_pending"] == (not rewritten)
    assert sum(row["item_id"] == identity for row in manifest["disposition_table"]["items"]) == 1


@pytest.mark.parametrize(
    "fault",
    [
        "unknown",
        "no_event",
        "no_failure",
        "version",
        "duplicate",
        "overlap",
        "duplicate_event",
        "title",
    ],
)
def test_legacy_failure_requires_exact_archive_event_and_failure_evidence(native_run, fault):
    run = native_run(16, mixed=True, legacy_failure=True)
    collection = read(run.archive / "collection.json")
    cards = [json.loads(line) for line in (run.folder / "cards.jsonl").read_bytes().splitlines()]
    events = [json.loads(line) for line in (run.folder / "events.jsonl").read_bytes().splitlines()]
    failures = read(run.folder / "analysis-failures.json")
    if fault == "unknown":
        failures[0]["event_id"] = "arxiv:2610.99999@v1"
    elif fault == "no_event":
        events = []
    elif fault == "no_failure":
        failures = []
    elif fault == "version":
        events[0]["version"] = "v2"
    elif fault == "duplicate":
        failures.append(copy.deepcopy(failures[0]))
    elif fault == "duplicate_event":
        events.append(copy.deepcopy(events[0]))
    elif fault == "title":
        events[0]["title"] = "Unrelated archived paper"
    else:
        extra = copy.deepcopy(cards[-1])
        extra["event"]["subject_id"] = "arxiv:2610.00002@v1"
        cards.append(extra)
    for validator in (legacy_paper_failure_scope, gate["legacy_paper_failure_scope"]):
        with pytest.raises(ValueError):
            validator(collection["records"], cards, events, failures)
    # Exercise the real sealed-file gate too, including bound failure inventory.
    inventory = read(run.folder / "pr-inventory.json")
    inventory["analysis_failures"] = failures
    write(run.folder / "pr-inventory.json", inventory)
    write(run.folder / "analysis-failures.json", failures)
    (run.folder / "events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in events), encoding="utf8"
    )
    (run.folder / "cards.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in cards), encoding="utf8"
    )
    seal(run.folder, read(run.folder / "manifest.json"))
    with pytest.raises(ValueError):
        gate["validate_coverage_files"](
            run.folder, run.root, run.archive, generator_src=ROOT / "src", allow_internal=True
        )
