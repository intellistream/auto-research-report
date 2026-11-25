"""Offline display checks; no review verdicts or model/network calls."""

import json
from collections import Counter
from datetime import date
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
import test_card_report_content as fixtures
from test_production_daily_report import Generator

from sage_vllm_daily.contracts.daily_report import DailyReportInput
from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.daily_report.adapter import adapt_cards
from sage_vllm_daily.daily_report.assembly import assemble, validate_report
from sage_vllm_daily.daily_report.preview import preview_input
from sage_vllm_daily.daily_report.production import (
    SECTION_CHAPTER,
    pending_display_card,
    production_input,
)
from sage_vllm_daily.daily_report.render import blocks, markdown
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report

card = fixtures.card
DAY = date(2026, 10, 24)
ROOT = Path(__file__).resolve().parents[1]


def batch_with(*drafts):
    return DailyReportInput(
        schema_version="daily-report-input/0.2",
        day=DAY,
        synthetic=True,
        coverage_notice="合成展示测试。",
        cards=[],
        pending_cards=list(drafts),
    )


@pytest.mark.parametrize(
    "section,chapter", [(s, c) for s, c in SECTION_CHAPTER.items() if s != "papers"]
)
def test_proposed_classification_maps_without_becoming_approved(card, section, chapter):
    card.report_section = ReportSectionAssignment(
        section_id=section, status="proposed", reason="合成建议", evidence_item_ids=["body"]
    )
    before = card.model_dump(mode="json")
    batch, _ = production_input([card], DAY)
    report = assemble(batch, Generator())
    entry = next(e for ch in report.chapters for g in ch.groups for e in g.entries)
    assert entry.card.needs_review
    assert entry.card.content.diagram_nodes == [chapter]
    assert report.diagram_numbers[chapter] == [entry.number]
    assert card.model_dump(mode="json") == before
    assert batch.pending_cards[0].content.location_basis == "delivered_chapter"
    assert len([b for b in blocks(report) if b.kind == "field"]) == 3
    effects = next(b for b in blocks(report) if b.label == "效果与边界：")
    assert effects.visible_text.endswith("需要人工核查。")
    assert "环节定位：" not in markdown(report) and "定位环节：" not in markdown(report)


@pytest.mark.parametrize(
    "title,chapter,basis",
    [
        ("修复 Prefill 内核", "prefill", "title_hint"),
        ("修复流式输出", "output_return", "title_hint"),
        ("修复未知行为", "scheduling", "default_scheduling"),
    ],
)
def test_missing_assignment_keeps_item_and_exposes_provisional_location(
    card, title, chapter, basis
):
    card.event.title = title
    before = card.model_dump(mode="json")
    draft = pending_display_card(card=card)
    report = assemble(batch_with(draft), Generator())
    assert draft.content.location_basis == basis
    assert draft.content.chapter == chapter
    assert draft.content.diagram_nodes == [chapter]
    assert [n for values in report.diagram_numbers.values() for n in values] == ["V1"]
    assert "缺少可用的上游一级分类" in markdown(report)
    assert card.model_dump(mode="json") == before


def test_preview_places_proposed_engineering_without_mutating_card(card):
    card.report_section = ReportSectionAssignment(
        section_id="resource_reclaim",
        status="proposed",
        reason="合成建议",
        evidence_item_ids=["body"],
    )
    before = card.model_dump(mode="json")
    batch, _ = preview_input([card], DAY, selected_events=1, initial_failures=0)
    report = assemble(batch, Generator())
    assert report.diagram_numbers["resource_reclaim"] == ["V1"]
    assert batch.cards[0]["display_needs_review"] is True
    assert card.model_dump(mode="json") == before


def test_typed_mixed_entries_and_pending_paper_share_numbering(tmp_path):
    batch = DailyReportInput.model_validate_json(
        (ROOT / "examples/daily-report/input.json").read_text(encoding="utf-8")
    )
    # Make one engineering entry and the paper pending without rewriting their prose.
    for raw in (batch.cards[0], batch.cards[-1]):
        raw["display_needs_review"] = True
    report = assemble(batch, Generator())
    entries = [e for ch in report.chapters for g in ch.groups for e in g.entries]
    expected = {e.number: 1 for e in entries if e.card.source_type != "paper"}
    assert Counter(n for values in report.diagram_numbers.values() for n in values) == expected
    assert all(e.card.content.diagram_nodes == [] for e in entries if e.card.source_type == "paper")
    assert "环节定位：" not in markdown(report)
    # Corrupting the rendered figure must still fail the report consistency check.
    report.diagram_numbers["startup"].pop()
    with pytest.raises(ValueError, match="mapping mismatch"):
        validate_report(report, adapt_cards(batch))


@pytest.mark.parametrize("nodes", [[], ["decode"], ["startup", "decode"]])
def test_pending_engineering_cannot_omit_or_forge_position(card, nodes):
    draft = pending_display_card(card=card)
    draft.content.diagram_nodes = nodes
    with pytest.raises(ValueError, match="diagram location"):
        adapt_cards(batch_with(draft))


def test_display_removes_only_generated_location_row(card):
    draft = pending_display_card(card=card)
    draft.content.problem = "原有定位环节的日志未记录耗时；问题事实必须保留。"
    draft.content.optimization = "保留环节定位信息供日志核查。"
    report = assemble(batch_with(draft), Generator())
    text = markdown(report)
    assert draft.content.problem in text and draft.content.optimization in text
    assert not any(b.label in {"环节定位：", "定位环节："} for b in blocks(report))


def test_typed_input_missing_chapter_fails_observably(tmp_path):
    source = tmp_path / "missing.json"
    raw = json.loads((ROOT / "examples/daily-report/input.json").read_text(encoding="utf-8"))
    raw["cards"][0]["report_content"].pop("chapter")
    source.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(DailyReportFailed, match="input"):
        run_daily_report(source, tmp_path / "failed", Generator())
    manifest = json.loads((tmp_path / "failed/manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "failed"
    assert not (tmp_path / "failed/report.md").exists()


def test_typed_inventory_autocreates_missing_card_with_visible_location(tmp_path):
    raw = batch_with().model_dump(mode="json")
    raw["pr_outcomes"] = [
        {
            "candidate": {
                "repository": "vllm-project/vllm",
                "pr_number": 100,
                "title": "修复未知行为",
                "event_id": "missing",
            },
            "status": "pending",
            "reason": "合成首次分析失败",
        }
    ]
    source = tmp_path / "input.json"
    source.write_text(json.dumps(raw), encoding="utf-8")
    out = run_daily_report(source, tmp_path / "report", Generator())
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert report["diagram_numbers"]["scheduling"] == ["V1"]
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["provisional_locations"] == 1
    assert manifest["status"] == "complete_with_pending"
    diagnostics = json.loads((out / "diagnostics.json").read_text(encoding="utf-8"))
    assert diagnostics["diagram_locations"] == [
        {
            "card_id": "missing",
            "chapter": "scheduling",
            "basis": "default_scheduling",
            "needs_review": True,
        }
    ]
    with ZipFile(out / "report.docx") as archive:
        text = "".join(ET.fromstring(archive.read("word/document.xml")).itertext())
    assert "缺少可用的上游一级分类" in text
    assert "需要人工核查。" in text
    assert "环节定位：" not in text


def test_failure_assignment_is_used_without_issuing_a_receipt():
    from sage_vllm_daily.contracts.daily_report import PRCandidate
    from sage_vllm_daily.contracts.stages import AnalysisFailure

    failure = AnalysisFailure(
        event_id="failed",
        error_type="HarnessError",
        report_section=ReportSectionAssignment(
            section_id="resource_reclaim",
            status="proposed",
            reason="合成首次分类",
            evidence_item_ids=["body"],
        ),
    )
    before = failure.model_dump(mode="json")
    draft = pending_display_card(
        candidate=PRCandidate(
            repository="vllm-project/vllm", pr_number=123, event_id="failed", title="修复未知行为"
        ),
        failure=failure,
    )
    assert draft.content.diagram_nodes == ["resource_reclaim"]
    assert draft.content.location_basis == "delivered_chapter"
    assert failure.model_dump(mode="json") == before
    assert "首次分析未完成" in draft.content.problem


def test_pending_paper_projection_never_claims_engineering_location(examples):
    from sage_vllm_daily.schemas import EvidenceCardV2

    paper = EvidenceCardV2.model_validate_json(
        (examples / "review/correct.json").read_text(encoding="utf-8")
    )
    before = paper.model_dump(mode="json")
    batch, _ = production_input([paper], DAY, synthetic=True)
    report = assemble(batch, Generator())
    assert report.numbers == {paper.card_id: "P1"}
    assert all(not ids for ids in report.diagram_numbers.values())
    assert paper.model_dump(mode="json") == before


def test_provisional_position_cannot_silently_be_approved(card):
    draft = pending_display_card(card=card)
    raw = draft.model_dump(mode="json")
    raw.pop("needs_review")
    batch = batch_with()
    batch.cards = [
        {
            "event": {
                "event_id": raw["card_id"],
                "repository": "vllm-project/vllm",
                "pr_number": 123,
            },
            "display_content": raw["content"],
        }
    ]
    with pytest.raises(ValueError, match="provisional"):
        adapt_cards(batch)


def test_pending_paper_chapter_mismatch_is_rejected(card):
    draft = pending_display_card(card=card)
    draft.source_type = "paper"
    draft.content.diagram_nodes = []
    with pytest.raises(ValueError, match="paper identity"):
        adapt_cards(batch_with(draft))
