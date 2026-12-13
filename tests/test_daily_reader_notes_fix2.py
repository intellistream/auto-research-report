"""Audit1 regressions: preserve scope, recognize queues, validate every export."""

import hashlib
import json
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
import test_daily_reader_notes as original
from pydantic import ValidationError
from pydantic_core import PydanticSerializationError
from test_production_daily_report import Generator

from sage_vllm_daily.contracts.daily_report import DailyReport, DailyReportInput
from sage_vllm_daily.daily_report.assembly import assemble
from sage_vllm_daily.daily_report.checkpoint_assembly import (
    _legacy_reader_projection,
    assemble_from_checkpoint,
)
from sage_vllm_daily.daily_report.reader_notes import (
    CHECKPOINT_NOTE,
    PENDING_NOTE,
    pending_reader_notes,
    reader_messages,
)
from sage_vllm_daily.daily_report.render import escape
from sage_vllm_daily.orchestration.daily_report import run_daily_report

card = original.card
pipeline = original.pipeline
december_checkpoint = original.december_checkpoint
no_models = original.no_models
HISTORY = json.loads(
    (Path(__file__).parent / "fixtures/daily-reader-notes/history-20261207-08.json").read_text(
        encoding="utf-8"
    )
)
SAFE_NOTICES = [
    "来源 https://example.org/needs_revision-guide",
    "来源 https://example.org/claim_not_supported?q=reader_receipt_missing#needs_revision",
    "本期仅覆盖 team/needs_revision-guide 仓库的已采集更新。",
    "仅覆盖 needs_revision 仓库本次已采集资料。",
    "论文《needs_revision: A Guide to Revision》仅收录公开摘要。",
    "论文标题 “claim_not_supported: A Technical Guide” 已采集。",
    "本期技术词 `upstream_alert_unresolved` 按原论文标题保留。",
    "收录项目名称 'reader_receipt_missing' 的公开材料。",
    "仅包含 max_num_seqs 与 kv_cache 参数说明，采集完整性未确认。",
    "needs_revision-guide 与 upstream_alert_unresolved-tools 为本期来源名称。",
    "待核条目： 3 项，采集不完整。",
    "待核条目：３项。详细范围见 review-checklist.json（共7项）。",
]
QUEUES = [
    "review_checklist: card_id=foo reasons=draft_missing",
    "待核条目：foo（checkpoint_receipt_missing_or_unconfirmed）",
    '来源正常。\n{"review_checklist": [{"card_id": "foo", "reasons": ["draft_missing"]}]}',
    "REVIEW_CHECKLIST = card_id=foo reasons=unknown_new_reason",
    "review-checklist: foo（其他内部原因）",
    "card_id=foo",
    '"card_id": "foo"',
    "reasons = unknown_new_reason",
    "checkpoint_receipt_missing",
    "checkpoint_receipt_missing_or_unconfirmed",
    "待 核 条 目 :\nfoo（其他内部原因）",
    "待核条目：3项逐条明细（draft_missing）",
    "来源 https://example.org/needs_revision-guide；待核条目：foo（其他内部原因）",
    "参数 card_id=foo reasons=draft_missing",
    "《review_checklist: card_id=foo reasons=draft_missing》",
    "论文《待核条目：foo（checkpoint_receipt_missing_or_unconfirmed）》",
    "标题 “card_id=foo reasons=unknown_new_reason”",
    "《review_checklist: []》",
    "arxiv:2612.09139@v1论文",
]


def report_value(model):
    batch = DailyReportInput.model_validate(original.empty_input())
    return batch if model is DailyReportInput else assemble(batch, Generator())


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def exported_text(output):
    with ZipFile(output / "report.docx") as archive:
        xml = archive.read("word/document.xml").decode("utf-8")
    return (
        json.loads((output / "report.json").read_bytes()),
        (output / "report.md").read_text("utf-8"),
        "".join(ET.fromstring(xml).itertext()),
        xml,
    )


def test_historical_notice_provenance_and_exact_lengths():
    assert HISTORY["source_commit"] == "c4a4677cdf30066376573ad0ad58a667595b6468"
    for row, length, digest in zip(
        HISTORY["notices"],
        (204, 205),
        (
            "0492135c12239fd209d84b9ba1e9e4934b5882cd51d9e93c4b2e9f1467ef4d68",
            "7cefac2ebf39fa6f901481c8b0206bf04f3776e435888d4ee529cad12fa14e40",
        ),
        strict=True,
    ):
        assert len(row["coverage_notice"]) == row["length"] == length
        assert (
            hashlib.sha256(row["coverage_notice"].encode()).hexdigest() == row["sha256"] == digest
        )


@pytest.mark.parametrize("row", HISTORY["notices"], ids=lambda row: row["day"])
def test_historical_scope_is_complete_in_pending_json_markdown_and_word(tmp_path, row):
    notice = row["coverage_notice"]
    source = tmp_path / "input.json"
    write_json(source, original.empty_input(day=row["day"], coverage_notice=notice))
    generator = Generator()
    generator.fallbacks = [{"stage": "summary", "reason": "offline_pending_review"}]
    output = run_daily_report(source, tmp_path / "report", generator)
    report, md, word, _ = exported_text(output)
    assert report["coverage_notice"] == notice
    assert report["reader_notes"] == [PENDING_NOTE]
    assert escape(notice) in md and notice in word
    assert "仅覆盖已采集材料" not in md and "仅覆盖已采集材料" not in word
    original.assert_clean_exports(output)


@pytest.mark.parametrize("row", HISTORY["notices"], ids=lambda row: row["day"])
def test_checkpoint_preserves_full_historical_scope_and_internal_review(
    december_checkpoint, tmp_path, row
):
    checkpoint, day, _, _, _ = december_checkpoint
    source = assemble_from_checkpoint(checkpoint, tmp_path / "prepared", day=day)
    projection = json.loads((source / "input.json").read_bytes())
    projection.update(coverage_notice=row["coverage_notice"], reader_notes=[])
    write_json(source / "input.json", projection)
    original.checkpoint_fixtures.seal(source, json.loads((source / "manifest.json").read_bytes()))
    before = {path.name: path.read_bytes() for path in source.iterdir() if path.is_file()}
    output = assemble_from_checkpoint(source, tmp_path / "resumed", day=day)
    report, md, word, _ = exported_text(output)
    notice = row["coverage_notice"]
    assert all(notice not in text for text in (report["coverage_notice"], md, word))
    assert report["coverage_notice"].count("本期已写") == 1
    assert report["coverage_notice"].startswith("本期已写 85 条")
    assert report["reader_notes"] == [CHECKPOINT_NOTE + PENDING_NOTE]
    assert all(len(note) <= 160 for note in report["reader_notes"])
    assert before == {path.name: path.read_bytes() for path in source.iterdir() if path.is_file()}
    saved = json.loads((output / "manifest.json").read_bytes())
    assert {"day": day.isoformat(), "text": notice} in saved["historical_coverage_notices"]
    checklist = json.loads((output / "review-checklist.json").read_bytes())
    assert saved["model_calls"] == 0 and saved["publication_ready"] is False
    assert saved["review_status"] == "needs_review" and saved["review_checklist"] == checklist
    indexed = {item["card_id"]: item for item in checklist}
    for old in json.loads(before["review-checklist.json"]):
        assert set(old["reasons"]) <= set(indexed[old["card_id"]]["reasons"])
    for name in ("reader-entries.json", "reader-delivery.json"):
        assert (output / name).read_bytes() == before[name]
    original.assert_clean_exports(output)
    again = assemble_from_checkpoint(output, tmp_path / "resumed-again", day=day)
    second, second_md, second_word, _ = exported_text(again)
    assert second["coverage_notice"] == report["coverage_notice"]
    assert second["summary"] == report["summary"]
    for text in (second_md, second_word):
        assert notice not in text and text.count("本期已写") == 1


def test_existing_short_notes_and_scope_are_never_replaced_or_duplicated():
    scope = HISTORY["notices"][0]["coverage_notice"]
    notes = ["保留原有读者说明。" * 10, "保留第二条读者说明。" * 10]
    batch = DailyReportInput.model_validate(
        original.empty_input(coverage_notice=scope, reader_notes=notes)
    )
    assert pending_reader_notes(batch, checkpoint=True) == notes
    assert reader_messages(batch) == [scope, *notes]
    batch.reader_notes = ["相同的范围说明。"]
    batch.coverage_notice = batch.reader_notes[0]
    assert reader_messages(batch) == batch.reader_notes


@pytest.mark.parametrize("notice", SAFE_NOTICES)
@pytest.mark.parametrize("model", [DailyReportInput, DailyReport])
@pytest.mark.parametrize("field", ["coverage_notice", "reader_notes"])
def test_urls_titles_and_technical_names_survive_validation_and_serialization(notice, model, field):
    value = report_value(model).model_dump()
    value[field] = [notice] if field == "reader_notes" else notice
    result = model.model_validate(value)
    for mode in ("python", "json"):
        assert result.model_dump(mode=mode)[field] == value[field]
    assert _legacy_reader_projection({"coverage_notice": notice})["coverage_notice"] == notice


@pytest.mark.parametrize("notice", SAFE_NOTICES[:2] + SAFE_NOTICES[4:6])
def test_legitimate_code_spellings_in_urls_and_titles_export_without_rejection(tmp_path, notice):
    source = tmp_path / "input.json"
    write_json(source, original.empty_input(coverage_notice=notice))
    output = run_daily_report(source, tmp_path / "report", Generator())
    report, md, word, _ = exported_text(output)
    assert report["coverage_notice"] == notice and escape(notice) in md and notice in word


@pytest.mark.parametrize("detail", QUEUES)
@pytest.mark.parametrize("model", [DailyReportInput, DailyReport])
@pytest.mark.parametrize("field", ["coverage_notice", "reader_notes"])
def test_structured_review_queue_is_rejected_at_input_and_serialization(detail, model, field):
    valid = report_value(model)
    value = [detail] if field == "reader_notes" else detail
    with pytest.raises(ValidationError):
        model.model_validate({**valid.model_dump(), field: value})
    for mode in ("python", "json"):
        with pytest.raises(PydanticSerializationError):
            valid.model_copy(update={field: value}).model_dump(mode=mode)


@pytest.mark.parametrize("detail", QUEUES)
def test_legacy_projection_isolates_structured_queue_and_preserves_other_fields(detail):
    value = original.empty_input(coverage_notice=detail)
    cleaned = _legacy_reader_projection(value)
    assert value["coverage_notice"] == detail
    assert cleaned["coverage_notice"] == "本期仅覆盖检查点中保留的材料。"
    assert {key: val for key, val in cleaned.items() if key != "coverage_notice"} == {
        key: val for key, val in value.items() if key != "coverage_notice"
    }
    DailyReportInput.model_validate(cleaned)


@pytest.mark.parametrize("detail", QUEUES[:2])
def test_structured_legacy_checkpoint_exports_clean_text_and_preserves_private_queue(
    december_checkpoint, tmp_path, detail
):
    checkpoint, day, _, _, _ = december_checkpoint
    source = assemble_from_checkpoint(checkpoint, tmp_path / "prepared", day=day)
    projection = json.loads((source / "input.json").read_bytes())
    projection.update(coverage_notice=detail, reader_notes=[])
    write_json(source / "projection-input.json", projection)
    prior = json.loads((source / "report.json").read_bytes())
    prior.update(coverage_notice=detail, reader_notes=[])
    write_json(source / "report.json", prior)
    manifest = json.loads((source / "manifest.json").read_bytes())
    manifest["review_checklist"].append(
        {"card_id": "foo", "stage": "reader", "status": "needs_review", "reason": detail}
    )
    original.checkpoint_fixtures.seal(source, manifest)
    before = {path.name: path.read_bytes() for path in source.iterdir() if path.is_file()}
    output = assemble_from_checkpoint(source, tmp_path / "resumed", day=day)
    report, md, word, xml = exported_text(output)
    public = json.dumps({key: report[key] for key in ("coverage_notice", "reader_notes")})
    for text in (public, md, word, xml):
        assert all(
            token not in text
            for token in (
                "review_checklist",
                "card_id=",
                "reasons=",
                "checkpoint_receipt_missing",
                "待核条目",
            )
        )
    saved = json.loads((output / "manifest.json").read_bytes())
    checklist = json.loads((output / "review-checklist.json").read_bytes())
    assert saved["review_checklist"] == checklist and saved["publication_ready"] is False
    assert saved["review_status"] == "needs_review" and saved["model_calls"] == 0
    assert detail in next(item for item in checklist if item["card_id"] == "foo")["reasons"]
    assert before == {path.name: path.read_bytes() for path in source.iterdir() if path.is_file()}


@pytest.mark.parametrize("model", [DailyReportInput, DailyReport])
@pytest.mark.parametrize("construction", ["model_construct", "model_copy"])
@pytest.mark.parametrize("mode", ["python", "json", "json_text"])
@pytest.mark.parametrize(
    "notes",
    [
        ["合法说明" * 60],
        ["第一段。\n第二段。"],
        ["第一段。\r第二段。"],
        ["说明。\n"],
        ["说明。\r"],
        ["说明。"] * 3,
        [""],
        ["  "],
        None,
        "",
        [123],
    ],
)
def test_unvalidated_reader_notes_must_meet_the_entire_export_contract(
    model, construction, mode, notes
):
    valid = report_value(model)
    data = {**valid.model_dump(), "reader_notes": notes}
    invalid = (
        model.model_construct(**data)
        if construction == "model_construct"
        else valid.model_copy(update={"reader_notes": notes})
    )
    with pytest.raises(PydanticSerializationError):
        invalid.model_dump_json() if mode == "json_text" else invalid.model_dump(mode=mode)


@pytest.mark.parametrize("model", [DailyReportInput, DailyReport])
def test_serialization_preserves_exact_boundary_notes(model):
    notes = ["甲" * 160, "乙" * 160]
    valid = report_value(model).model_copy(update={"reader_notes": notes})
    assert valid.model_dump(mode="json")["reader_notes"] == notes
    assert json.loads(valid.model_dump_json())["reader_notes"] == notes
