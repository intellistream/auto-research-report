"""December 9 header regression: real JSON/Markdown/DOCX, no model or network."""

import hashlib
import json
from datetime import date
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
import test_reader_projection_nonblocking as checkpoint_fixtures
import test_reader_publication as publication_fixtures
from pydantic import HttpUrl, ValidationError
from pydantic_core import PydanticSerializationError
from test_production_daily_report import Generator
from test_reader_publication import FIELDS_VALUE, native_review, resolutions

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.contracts.daily_report import DailyReport, DailyReportInput
from sage_vllm_daily.daily_report.assembly import assemble
from sage_vllm_daily.daily_report.checkpoint_assembly import assemble_from_checkpoint
from sage_vllm_daily.daily_report.reader_notes import (
    PENDING_NOTE,
    pending_reader_notes,
    reader_messages,
)
from sage_vllm_daily.daily_report.render import blocks, markdown, word, word_blocks
from sage_vllm_daily.orchestration.daily_report import run_daily_report

card = publication_fixtures.card
pipeline = publication_fixtures.pipeline
december_checkpoint = checkpoint_fixtures.december_checkpoint
DAY = date(2026, 12, 9)
FORBIDDEN = (
    "待人工审稿签字",
    "待人工审稿：",
    "待人工审稿:",
    "upstream_alert_unresolved",
    "claim_not_supported",
    "reader_receipt_missing",
    "needs_revision",
)
GITHUB_ID = "github:pull:vllm-project/vllm:12345"
ARXIV_ID = "arxiv:2612.09139@v1"
MACHINE_REASONS = (
    "upstream_alert_unresolved:old-number",
    "claim_not_supported:field:effects_and_limits",
    "reader_receipt_missing",
    "needs_revision",
)
LEGACY_NOTICE = (
    "论文候选共57篇，保留15篇。\n\n"
    "待人工审稿签字（以下待核不代表已核实）："
    + (GITHUB_ID + "（" + ",".join(MACHINE_REASONS) + "）；") * 40
    + "\n\n待人工审稿："
    + (ARXIV_ID + "（" + ";".join(MACHINE_REASONS) + "）；") * 40
)


@pytest.fixture(autouse=True)
def no_models(monkeypatch):
    calls = []

    def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError("model_calls must remain zero")

    monkeypatch.setattr(LLMClient, "__init__", forbidden)
    monkeypatch.setattr(LLMClient, "complete", forbidden)
    yield
    assert calls == []


def empty_input(**changes):
    return {
        "schema_version": "daily-report-input/0.2",
        "day": DAY.isoformat(),
        "synthetic": False,
        "coverage_notice": "仅覆盖本次采集材料，采集完整性未确认。",
        "cards": [],
        **changes,
    }


def assert_clean_exports(output):
    report = json.loads((output / "report.json").read_bytes())
    public = json.dumps(
        {key: report.get(key) for key in ("coverage_notice", "reader_notes")},
        ensure_ascii=False,
    )
    with ZipFile(output / "report.docx") as archive:
        xml = archive.read("word/document.xml").decode("utf-8")
        visible = "".join(ET.fromstring(xml).itertext())
    for text in (public, (output / "report.md").read_text("utf-8"), xml, visible):
        assert all(token not in text for token in (*FORBIDDEN, "github:pull:", "arxiv:"))
    assert "review_checklist" not in report
    return report


@pytest.mark.parametrize("model", [DailyReportInput, DailyReport])
@pytest.mark.parametrize("field", ["reader_notes", "coverage_notice"])
@pytest.mark.parametrize(
    "detail",
    [
        *FORBIDDEN,
        GITHUB_ID,
        ARXIV_ID,
        "待 人工审稿 \n ：条目",
        "待人工审稿 签字",
        "ＧＩＴＨＵＢ：ＰＵＬＬ：123",
        "读者稿缺项：" + ARXIV_ID,
    ],
)
def test_public_contracts_reject_review_details(model, field, detail):
    value = empty_input()
    if model is DailyReport:
        value.pop("cards")
        value.update(
            schema_version="daily-report/0.4",
            summary="",
            chapters=[],
            numbers={},
            diagram_numbers={},
        )
    value[field] = [detail] if field == "reader_notes" else detail
    with pytest.raises(ValidationError):
        model.model_validate(value)


@pytest.mark.parametrize("model", [DailyReportInput, DailyReport])
@pytest.mark.parametrize("field", ["reader_notes", "coverage_notice"])
@pytest.mark.parametrize("mode", ["python", "json"])
def test_public_serialization_rejects_unvalidated_review_details(model, field, mode):
    batch = DailyReportInput.model_validate(empty_input())
    report = batch if model is DailyReportInput else assemble(batch, Generator())
    detail = ["claim_not_supported"] if field == "reader_notes" else LEGACY_NOTICE
    report = report.model_copy(update={field: detail})
    with pytest.raises(PydanticSerializationError):
        report.model_dump(mode=mode)


@pytest.mark.parametrize("notes", [["说明" * 81], ["说明。"] * 3, ["说明。\n换行。"], [""], ["  "]])
def test_reader_notes_are_bounded_plain_paragraphs(notes):
    with pytest.raises(ValidationError):
        DailyReportInput.model_validate(empty_input(reader_notes=notes))


def test_normal_scope_and_source_links_are_not_mistaken_for_review_details():
    notice = (
        "采集不完整。\n\n本次收录17项工程更新与10篇论文，部分条目仍待复核。"
        "来源范围：https://github.com/vllm-project/vllm/pull/12345 与 https://arxiv.org/abs/2612.09139v1。"
    )
    batch = DailyReportInput.model_validate(empty_input(coverage_notice=notice))
    assert batch.coverage_notice == notice and batch.reader_notes == []
    assert "reader_notes" not in batch.model_dump(mode="json")
    with pytest.raises(ValidationError):
        DailyReportInput.model_validate(empty_input(review_checklist=[]))


@pytest.mark.parametrize("structured", [False, True])
def test_empty_checklist_and_shared_renderer_scope_and_notes(tmp_path, structured):
    notes = ["本期仅覆盖已采集材料。"] if structured else []
    value = empty_input(reader_notes=notes)
    batch = DailyReportInput.model_validate(value)
    assembled = assemble(batch, Generator())
    assert assembled.reader_notes == notes and assembled.coverage_notice == value["coverage_notice"]
    expected = [value["coverage_notice"], *notes]
    assert [block.text for block in blocks(assembled)][3 : 3 + len(expected)] == expected
    assert list(word_blocks(assembled)) == blocks(assembled)
    source = tmp_path / "input.json"
    source.write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")
    output = run_daily_report(source, tmp_path / "report", Generator())
    report = assert_clean_exports(output)
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert (
        json.loads((output / "review-checklist.json").read_bytes())
        == manifest["review_checklist"]
        == []
    )
    assert (
        manifest["review_status"] == "awaiting_human_signoff"
        and manifest["publication_ready"] is False
    )
    assert PENDING_NOTE not in "".join(report.get("reader_notes", []))
    text = (output / "report.md").read_text("utf8")
    assert all(note in text for note in expected)
    assert value["coverage_notice"] in text


@pytest.mark.parametrize("field", ["coverage_notice", "reader_notes"])
@pytest.mark.parametrize("renderer", [blocks, markdown, word_blocks, word])
def test_renderers_recheck_unvalidated_mutations(field, renderer, tmp_path):
    report = assemble(DailyReportInput.model_validate(empty_input()), Generator())
    setattr(report, field, ["claim_not_supported"] if field == "reader_notes" else LEGACY_NOTICE)
    with pytest.raises(ValidationError):
        if renderer is word:
            renderer(report, tmp_path / "unsafe.docx", tmp_path / "unused.png")
        elif renderer is word_blocks:
            list(renderer(report))
        else:
            renderer(report)


def test_long_clean_scope_is_preserved_alongside_a_short_pending_note():
    batch = DailyReportInput.model_validate(
        empty_input(coverage_notice="本期仅覆盖输入材料。" * 80)
    )
    batch.reader_notes = pending_reader_notes(batch)
    assert batch.reader_notes == [PENDING_NOTE]
    assert reader_messages(batch) == [batch.coverage_notice, PENDING_NOTE]
    resumed_notes = pending_reader_notes(batch, checkpoint=True)
    assert PENDING_NOTE in resumed_notes
    assert any(note.startswith("本期由既有检查点续装") for note in resumed_notes)


def test_december_nine_pipeline_keeps_all_machine_reasons_private(pipeline, tmp_path, monkeypatch):
    monkeypatch.setattr(publication_fixtures, "DAY", DAY)
    source, archive, cards, generator = pipeline(10, escalating=True)
    for index, current in enumerate(cards):
        current.event.event_id = f"github:pull:vllm-project/vllm:{12345 + index}"
        current.event.provenance = "github"
        current.event.url = HttpUrl(
            f"https://github.com/{current.event.repository}/pull/{current.event.pr_number}"
        )
        for review in current.review_history:
            review.card_id = current.card_id
            for issue in review.issues:
                issue.card_id = current.card_id
    source.write_text(
        "".join(current.model_dump_json() + "\n" for current in cards), encoding="utf8"
    )
    inventory = json.loads(source.with_name("pr-inventory.json").read_bytes())
    inventory["cards_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    for row, current in zip(inventory["candidates"], cards, strict=True):
        row["event_id"] = current.card_id
    source.with_name("pr-inventory.json").write_text(json.dumps(inventory), encoding="utf8")
    by_id = {current.card_id: current for current in cards}

    class Pending(generator):
        def write_reader_entry(self, card_id, sources):
            return {} if card_id == cards[-1].card_id else dict(FIELDS_VALUE)

        def audit_reader_entry(self, card_id, fields, sources):
            if card_id == cards[2].card_id:
                return fields, None
            native = native_review(fields, sources)
            if card_id != cards[0].card_id:
                native["upstream_resolutions"] = resolutions(by_id[card_id])
            if card_id == cards[1].card_id:
                native["status"] = "needs_revision"
                native["fields"]["effects_and_limits"].update(
                    ok=False, diagnostic_code="evidence_gap", note="needs_revision"
                )
            return fields, native

    before = source.read_bytes()
    output = run_daily_report(
        source,
        tmp_path / "pending",
        Pending(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
        isolate_reader_failures=True,
    )
    report = assert_clean_exports(output)
    assert report["day"] == DAY.isoformat() and PENDING_NOTE in "".join(report["reader_notes"])
    assert set(report["numbers"]) == set(by_id) - {cards[-1].card_id}
    assert len(report["reader_notes"][0]) <= 160
    manifest = json.loads((output / "manifest.json").read_bytes())
    checklist = json.loads((output / "review-checklist.json").read_bytes())
    assert manifest["review_checklist"] == checklist
    assert manifest["review_status"] == "needs_review" and manifest["publication_ready"] is False
    assert manifest["status"] == "complete_with_pending" and manifest["completion_ratio"] == 0.9
    encoded = json.dumps(checklist)
    assert all(
        code in encoded
        for code in (
            "upstream_alert_unresolved",
            "claim_not_supported",
            "reader_receipt_missing",
            "needs_revision",
            "draft_missing",
        )
    )
    indexed = {row["card_id"]: row for row in checklist}
    assert (
        cards[-1].card_id in indexed and "draft_missing" in indexed[cards[-1].card_id]["categories"]
    )
    publication = json.loads((output / "publication-decisions.json").read_bytes())
    for lane in ("expert_required_items", "retryable_items", "blocked_items"):
        for row in publication[lane]:
            assert ",".join(row["reasons"]) in indexed[row["item_id"]]["reasons"]
    deliveries = json.loads((output / "reader-delivery.json").read_bytes())
    assert deliveries[cards[1].card_id]["receipt"]["status"] == "needs_revision"
    assert before == source.read_bytes() == (output / "cards.jsonl").read_bytes()


@pytest.mark.parametrize("projection", ["native", "input.json", "projection-input.json"])
def test_december_nine_checkpoint_isolates_legacy_queue_and_keeps_originals(
    december_checkpoint, tmp_path, projection
):
    source, _, _, _, failed = december_checkpoint
    manifest = json.loads((source / "manifest.json").read_bytes())
    manifest["day"] = DAY.isoformat()
    manifest["review_checklist"] = [
        {
            "card_id": cid,
            "stage": "reader",
            "status": "needs_review",
            "reason": ";".join(MACHINE_REASONS),
            "original_status": "needs_revision",
        }
        for cid in (GITHUB_ID, ARXIV_ID, *sorted(failed))
    ]
    inventory = json.loads((source / "pr-inventory.json").read_bytes())
    inventory["day"] = DAY.isoformat()
    (source / "pr-inventory.json").write_text(json.dumps(inventory), encoding="utf8")
    checkpoint_fixtures.seal(source, manifest)
    if projection != "native":
        source = assemble_from_checkpoint(source, tmp_path / "old-bundle", day=DAY)
        value = json.loads((source / "input.json").read_bytes())
        value.pop("reader_notes", None)  # Old envelopes predate structured reader notes.
        value["coverage_notice"] = LEGACY_NOTICE
        (source / projection).write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")
        prior = json.loads((source / "report.json").read_bytes())
        prior.pop("reader_notes", None)
        prior["coverage_notice"] = LEGACY_NOTICE
        (source / "report.json").write_text(json.dumps(prior, ensure_ascii=False), encoding="utf8")
        checkpoint_fixtures.seal(source, json.loads((source / "manifest.json").read_bytes()))
    before = {path.name: path.read_bytes() for path in source.iterdir() if path.is_file()}
    output = assemble_from_checkpoint(source, tmp_path / "resumed", day=DAY)
    report = assert_clean_exports(output)
    assert PENDING_NOTE in "".join(report["reader_notes"])
    assert "未新增模型审读" in "".join(report["reader_notes"])
    checklist = json.loads((output / "review-checklist.json").read_bytes())
    saved = json.loads((output / "manifest.json").read_bytes())
    assert saved["review_checklist"] == checklist and saved["model_calls"] == 0
    assert saved["review_status"] == "needs_review" and saved["publication_ready"] is False
    assert saved["status"] == "complete_with_pending"
    indexed = {row["card_id"]: row for row in checklist}
    for cid in (GITHUB_ID, ARXIV_ID, *failed):
        assert ";".join(MACHINE_REASONS) in indexed[cid]["reasons"]
        assert any(
            check.get("original_status") == "needs_revision" for check in indexed[cid]["checks"]
        )
    assert "draft_missing" in json.dumps([indexed[cid] for cid in failed])
    assert before == {path.name: path.read_bytes() for path in source.iterdir() if path.is_file()}
    for name in ("reader-entries.json", "reader-delivery.json"):
        assert (output / name).read_bytes() == before[name]
    assert saved["checkpoint_synthesis"] == (
        "inventory_only" if projection == "native" else "reused"
    )
