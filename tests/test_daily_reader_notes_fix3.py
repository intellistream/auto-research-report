"""Format controls cannot hide review queues; valid source text remains exact."""

import json
import sys
import unicodedata

import pytest
import test_daily_reader_notes_fix2 as previous
from pydantic import ValidationError
from pydantic_core import PydanticSerializationError
from test_production_daily_report import Generator

from sage_vllm_daily.contracts.daily_report import DailyReport, DailyReportInput, public_reader_text
from sage_vllm_daily.daily_report.checkpoint_assembly import (
    _legacy_reader_projection,
    assemble_from_checkpoint,
)
from sage_vllm_daily.daily_report.render import escape, markdown, word, word_blocks
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report

card = previous.card
pipeline = previous.pipeline
december_checkpoint = previous.december_checkpoint
no_models = previous.no_models
CONTROLS = [chr(code) for code in (*range(0x200B, 0x2010), 0xFEFF, 0x2060, 0x00AD)]
CONTROL_IDS = [f"U+{ord(char):04X}" for char in CONTROLS]
QUEUES = [
    "待人工{control}审稿：secret",
    "待核{control}条目：secret（checkpoint_receipt_missing_or_unconfirmed）",
    "review_{control}checklist: card_id=secret reasons=draft_missing",
    "needs_{control}revision",
]


@pytest.mark.parametrize("control", CONTROLS, ids=CONTROL_IDS)
@pytest.mark.parametrize("template", QUEUES)
def test_format_controls_cannot_bypass_any_public_contract_or_legacy_projection(control, template):
    detail = template.format(control=control)
    with pytest.raises(ValueError):
        public_reader_text(detail)
    source = {"coverage_notice": detail}
    assert _legacy_reader_projection(source)["coverage_notice"] != detail
    assert source["coverage_notice"] == detail
    for model in (DailyReportInput, DailyReport):
        valid = previous.report_value(model)
        for field in ("coverage_notice", "reader_notes"):
            value = [detail] if field == "reader_notes" else detail
            data = {**valid.model_dump(), field: value}
            with pytest.raises(ValidationError):
                model.model_validate(data)
            for invalid in (model.model_construct(**data), valid.model_copy(update={field: value})):
                for mode in ("python", "json"):
                    with pytest.raises(PydanticSerializationError):
                        invalid.model_dump(mode=mode)
                with pytest.raises(PydanticSerializationError):
                    invalid.model_dump_json()


def test_every_unicode_cf_character_is_removed_from_the_detection_copy():
    controls = [
        chr(code) for code in range(sys.maxunicode + 1) if unicodedata.category(chr(code)) == "Cf"
    ]
    assert set(CONTROLS) <= set(controls)
    for control in controls:
        for template in QUEUES:
            with pytest.raises(ValueError):
                public_reader_text(template.format(control=control))
        with pytest.raises(ValueError):
            public_reader_text(" " + control + " ")


@pytest.mark.parametrize("control", CONTROLS, ids=CONTROL_IDS)
def test_m2_positive_cases_and_historical_scope_keep_the_original_format_characters(control):
    notices = [notice[:1] + control + notice[1:] for notice in previous.SAFE_NOTICES]
    notices.extend(
        [
            f"来源 ht{control}tps://example.org/needs_revision-guide",
            f"论文《needs_{control}revision》已采集。",
        ]
    )
    for notice in notices:
        assert public_reader_text(notice) == notice
        assert _legacy_reader_projection({"coverage_notice": notice})["coverage_notice"] == notice
        for model in (DailyReportInput, DailyReport):
            valid = previous.report_value(model)
            for field in ("coverage_notice", "reader_notes"):
                value = [notice] if field == "reader_notes" else notice
                parsed = model.model_validate({**valid.model_dump(), field: value})
                assert parsed.model_dump(mode="json")[field] == value
                assert json.loads(parsed.model_dump_json())[field] == value
    for row in previous.HISTORY["notices"]:
        notice = row["coverage_notice"][:1] + control + row["coverage_notice"][1:]
        assert public_reader_text(notice) == notice
        for model in (DailyReportInput, DailyReport):
            data = previous.report_value(model).model_dump()
            data["coverage_notice"] = notice
            assert model.model_validate(data).model_dump(mode="json")["coverage_notice"] == notice


@pytest.mark.parametrize("control", CONTROLS, ids=CONTROL_IDS)
@pytest.mark.parametrize("field", ["coverage_notice", "reader_notes"])
def test_invalid_format_control_input_never_writes_public_export_files(tmp_path, control, field):
    detail = QUEUES[0].format(control=control)
    source = tmp_path / "input.json"
    value = [detail] if field == "reader_notes" else detail
    previous.write_json(source, previous.original.empty_input(**{field: value}))
    output = tmp_path / "output"
    with pytest.raises(DailyReportFailed):
        run_daily_report(source, output, Generator())
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["error_type"] == "ValidationError"
    assert all(not (output / name).exists() for name in ("report.json", "report.md", "report.docx"))


@pytest.mark.parametrize("control", CONTROLS, ids=CONTROL_IDS)
@pytest.mark.parametrize("field", ["coverage_notice", "reader_notes"])
def test_unvalidated_report_cannot_render_format_control_queues(tmp_path, control, field):
    valid = previous.report_value(DailyReport)
    detail = QUEUES[0].format(control=control)
    value = [detail] if field == "reader_notes" else detail
    data = {**valid.model_dump(), field: value}
    for report in (DailyReport.model_construct(**data), valid.model_copy(update={field: value})):
        with pytest.raises(ValidationError):
            markdown(report)
        with pytest.raises(ValidationError):
            list(word_blocks(report))
        with pytest.raises(ValidationError):
            word(report, tmp_path / "unsafe.docx", tmp_path / "never-read.png")
    assert not (tmp_path / "unsafe.docx").exists()


@pytest.mark.parametrize("control", CONTROLS, ids=CONTROL_IDS)
def test_legacy_checkpoint_exports_clean_documents_and_preserves_private_reason(
    december_checkpoint, tmp_path, control
):
    checkpoint, day, _, _, _ = december_checkpoint
    source = assemble_from_checkpoint(checkpoint, tmp_path / "prepared", day=day)
    detail = QUEUES[0].format(control=control)
    for name in ("input.json", "report.json"):
        data = json.loads((source / name).read_bytes())
        data.update(coverage_notice=detail, reader_notes=[])
        previous.write_json(source / name, data)
    manifest = json.loads((source / "manifest.json").read_bytes())
    manifest["review_checklist"].append(
        {"card_id": "format-review", "stage": "reader", "status": "needs_review", "reason": detail}
    )
    previous.original.checkpoint_fixtures.seal(source, manifest)
    before = {path.name: path.read_bytes() for path in source.iterdir() if path.is_file()}
    output = assemble_from_checkpoint(source, tmp_path / "resumed", day=day)
    report, md, visible, xml = previous.exported_text(output)
    public = json.dumps({key: report[key] for key in ("coverage_notice", "reader_notes")})
    assert all("secret" not in text for text in (public, md, visible, xml))
    saved = json.loads((output / "manifest.json").read_bytes())
    checklist = json.loads((output / "review-checklist.json").read_bytes())
    assert saved["review_checklist"] == checklist and saved["publication_ready"] is False
    assert saved["review_status"] == "needs_review" and saved["model_calls"] == 0
    assert detail in next(row for row in checklist if row["card_id"] == "format-review")["reasons"]
    for old in manifest["review_checklist"]:
        current = next(row for row in checklist if row["card_id"] == old["card_id"])
        assert set(old.get("reasons", [old["reason"]])) <= set(current["reasons"])
    assert before == {path.name: path.read_bytes() for path in source.iterdir() if path.is_file()}
    for name in ("reader-entries.json", "reader-delivery.json"):
        assert (output / name).read_bytes() == before[name]


def test_legitimate_historical_scope_preserves_format_controls_in_all_three_exports(tmp_path):
    notice = previous.HISTORY["notices"][0]["coverage_notice"]
    notice = notice[:2] + "".join(CONTROLS) + notice[2:]
    source = tmp_path / "input.json"
    previous.write_json(source, previous.original.empty_input(coverage_notice=notice))
    output = run_daily_report(source, tmp_path / "output", Generator())
    report, md, visible, _ = previous.exported_text(output)
    assert report["coverage_notice"] == notice and escape(notice) in md and notice in visible
