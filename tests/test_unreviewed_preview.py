from datetime import date

import test_card_report_content as fixtures

from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.daily_report.adapter import adapt_cards
from sage_vllm_daily.daily_report.preview import preview_input

card = fixtures.card


def test_preview_keeps_pending_status_and_projects_actual_model_fields(card):
    card.report_section = ReportSectionAssignment(
        section_id="request_scheduling",
        status="proposed",
        reason="初步建议",
        evidence_item_ids=["body"],
    )
    before = card.model_dump(mode="json")
    batch, audit = preview_input([card], date(2026, 10, 24), selected_events=2, initial_failures=1)
    content = adapt_cards(batch)[0].content
    assert content.problem == card.analysis.problem
    assert content.optimization == card.analysis.mechanism
    assert content.effects_and_limits and content.body is None
    assert content.diagram_nodes == ["scheduling"]
    assert card.model_dump(mode="json") == before
    assert batch.cards[0]["final_status"] == "pending"
    assert batch.cards[0]["report_section"]["status"] == "proposed"
    assert "未审核预览" in batch.coverage_notice and "1 项分析失败" in batch.coverage_notice
    assert batch.synthetic and "合成测试" in batch.coverage_notice
    assert audit["displayed"] == 1


def test_unclassified_preview_does_not_guess_a_chapter(card):
    batch, audit = preview_input([card], date(2026, 10, 24), selected_events=1, initial_failures=0)
    assert batch.cards == [] and audit["unclassified"] == [card.card_id]
