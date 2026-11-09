"""Fixed report layout consumes reviewed placement without changing card prose."""

from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from sage_vllm_daily.contracts.report_sections import SECTION_DEFINITIONS, ReportSectionAssignment
from sage_vllm_daily.editorial.card_output import assemble_report_card
from sage_vllm_daily.editorial.protected_results import UnitPacket
from sage_vllm_daily.reporting import ReportProfile, compose_report, render_structured_report
from sage_vllm_daily.review.report_loop import rule_review_report, run_report_review_loop
from sage_vllm_daily.schemas import (
    Analysis,
    EvidenceCard,
    EvidenceCardV2,
    EvidenceItem,
    LoopGuardConfig,
)


@pytest.fixture
def card(snapshot, annotation):
    event = next(e for e in snapshot.events if e.event_id == "synthetic-kernel-1")
    return EvidenceCard(
        event=event,
        analysis=Analysis.model_validate(annotation),
        analysis_source="fixture",
        evidence_items=[
            EvidenceItem(
                item_id="body",
                source_type="pr_body",
                locator=str(event.url),
                text=event.body,
                retrieved_at=event.observed_at,
                retrieved_round=0,
            )
        ],
        review_status="auto_passed",
        final_status="passed",
        report_section=ReportSectionAssignment(
            section_id="request_scheduling",
            reason="执行前元数据准备",
            evidence_item_ids=["body"],
            status="confirmed",
        ),
    )


def compose(cards):
    return compose_report(
        date(2026, 11, 3),
        cards,
        synthetic=True,
        collection_complete=True,
        profile=ReportProfile.inference(),
    )


def body(report):
    return [e for s in report.sections for e in s.entries]


def test_fixed_registry_empty_chapters_and_summary_interfaces(card):
    report = compose([card])
    assert [(s.key, s.title) for s in report.sections][2:] == list(SECTION_DEFINITIONS)
    assert report.sections[0].title == "一 本日归纳"
    assert report.sections[1].title == "二 推理流程与优化位置"
    assert report.sections[0].entries == report.sections[1].entries == []
    assert len(body(report)) == 1
    assert report.sections[3].entries[0].card_id == card.card_id
    assert not rule_review_report(report, [card], profile=ReportProfile.inference())
    markdown = render_structured_report(report)
    assert "## 十一 论文" in markdown and "## 待核实" not in markdown
    assert "本栏无条目。" in markdown


def test_policy_must_match_layout():
    with pytest.raises(ValidationError, match="review policy"):
        ReportProfile(layout="inference-v2")
    data = ReportProfile.inference().model_dump()
    data["sections"] = list(reversed(data["sections"]))
    with pytest.raises(ValidationError, match="registry"):
        ReportProfile.model_validate(data)


def test_stale_modern_receipt_blocks_report_even_when_status_is_confirmed(card):
    from sage_vllm_daily.contracts.report_sections import (
        SECTION_POLICY_REVISION,
        SectionVerification,
        section_input_digest,
    )
    from sage_vllm_daily.reporting import card_section

    card.report_section.verification = SectionVerification(
        policy_revision=SECTION_POLICY_REVISION,
        model="test",
        input_digest=section_input_digest(card, card.report_section),
    )
    assert len(body(compose([card]))) == 1
    card.evidence_items[0].text += " Source correction."
    with pytest.raises(ValueError, match="stale"):
        card_section(card, ReportProfile.inference())
    report = compose([card])
    assert body(report) == []
    assert "栏目复核记录与当前内容不一致。" in report.pending_entries[0].unresolved


@pytest.mark.parametrize("status", [None, "proposed", "needs_review"])
def test_unresolved_classification_is_audited_and_blocks_publication(card, status):
    card.report_section = (
        None if status is None else card.report_section.model_copy(update={"status": status})
    )
    report = compose([card])
    assert body(report) == []
    assert report.pending_entries[0].card_id == card.card_id
    assert report.pending_entries[0].unresolved
    assert "待处理卡片 1" in render_structured_report(report)
    result = run_report_review_loop(
        report,
        [card],
        LoopGuardConfig(
            max_tokens_per_card=100, max_tool_calls_per_card=4, max_seconds_per_card=60
        ),
        profile=ReportProfile.inference(),
    )
    assert result.status == "escalated"
    assert result.report.pending_entries == report.pending_entries


def test_deduplicates_latest_event_and_retains_chain_independent_of_input_order(card):
    later = card.model_copy(deep=True)
    later.event.event_id = "a-newer-event"
    later.event.occurred_at += timedelta(minutes=1)
    reports = [compose(items) for items in ([card, later], [later, card])]
    assert reports[0] == reports[1]
    assert [e.card_id for e in body(reports[0])] == [later.card_id]
    assert reports[0].event_chains[later.card_id] == [card.card_id, later.card_id]
    assert not rule_review_report(reports[0], [card, later], profile=ReportProfile.inference())


def test_cross_event_conflict_keeps_all_diagnostics_without_silent_selection(card):
    other = card.model_copy(deep=True)
    other.event.event_id = "other-event"
    other.report_section.section_id = "decode"
    report = compose([card, other])
    assert body(report) == []
    assert len(report.pending_entries) == 2
    assert all(any("冲突" in r for r in e.unresolved) for e in report.pending_entries)
    assert rule_review_report(report, [card, other], profile=ReportProfile.inference())


def test_reviewer_rejects_misplacement_duplicate_and_dropped_audit(card):
    report = compose([card])
    report.sections[6].entries.append(report.sections[3].entries.pop())
    issues = rule_review_report(report, [card], profile=ReportProfile.inference())
    assert any("栏目不一致" in i.claim for i in issues)
    report.sections[3].entries.extend(report.sections[6].entries)
    assert any(
        "重复" in i.claim
        for i in rule_review_report(report, [card], profile=ReportProfile.inference())
    )
    card.report_section = None
    report = compose([card])
    report.pending_entries.clear()
    assert any(
        "pending_entries" in i.claim
        for i in rule_review_report(report, [card], profile=ReportProfile.inference())
    )


def test_legacy_cards_still_use_legacy_layout(card):
    card.report_section = None
    report = compose_report(date(2026, 11, 3), [card], synthetic=True)
    assert len(report.sections) == 5
    assert report.layout == "legacy"
    assert not rule_review_report(report, [card])


def test_report_content_is_verbatim_after_classification_change(card):
    packet = UnitPacket.model_validate(
        {
            "sources": {"body": card.event.body},
            "contexts": [
                {
                    "context_id": "micro",
                    "conditions": ["microbenchmark"],
                    "version_boundary": "no end-to-end measurements",
                }
            ],
            "units": [
                {
                    "kind": "comparison",
                    "unit_id": "latency",
                    "context_id": "micro",
                    "subject": "kernel",
                    "metric": "latency",
                    "baseline": {
                        "label": "before",
                        "value": {"value": "100", "unit": "us", "origin": "observed"},
                    },
                    "candidate": {
                        "label": "after",
                        "value": {"value": "80", "unit": "us", "origin": "observed"},
                    },
                    "source_refs": [
                        {"source_id": "body", "quote": "latency changed from 100 us to 80 us"}
                    ],
                }
            ],
        }
    )
    card = assemble_report_card(card, intro="减少重复拷贝。", packet=packet)
    before = card.report_content.model_dump()
    card.report_section.section_id = "decode"
    report = compose([card])
    assert body(report)[0].body == card.report_content.text
    assert card.report_content.model_dump() == before


@pytest.mark.parametrize("repository", ["vllm-project/vllm", "vllm-project/vllm-ascend"])
@pytest.mark.parametrize("section_id", [key for key, _ in SECTION_DEFINITIONS if key != "papers"])
def test_repository_does_not_override_confirmed_stage(card, repository, section_id):
    card.event.repository = repository
    card.report_section.section_id = section_id
    report = compose([card])
    assert next(s.key for s in report.sections if s.entries) == section_id


def test_inference_report_cannot_silently_drop_confirmed_entry(card):
    report = compose([card])
    report.sections[3].entries.clear()
    assert rule_review_report(report, [card], profile=ReportProfile.inference())


def test_unreviewed_event_in_same_pr_keeps_entire_chain_pending(card):
    other = card.model_copy(deep=True)
    other.event.event_id = "unreviewed-event"
    other.review_status = "needs_review"
    other.final_status = "pending"
    report = compose([other, card])
    assert body(report) == []
    assert len(report.pending_entries) == 2


def test_paper_entity_uses_papers_section(examples):
    card = EvidenceCardV2.model_validate_json((examples / "review/correct.json").read_text("utf-8"))
    card.review_status, card.final_status = "auto_passed", "passed"
    card.report_section = ReportSectionAssignment(
        section_id="papers", reason="论文实体", evidence_item_ids=["excerpt"], status="confirmed"
    )
    report = compose([card])
    assert report.sections[-1].entries[0].card_id == card.card_id
    assert not rule_review_report(report, [card], profile=ReportProfile.inference())


def test_pr_referencing_paper_is_not_a_paper(card):
    card.event.title = "Implement the paper algorithm"
    card.report_section.section_id = "papers"
    with pytest.raises(ValidationError):
        compose([card])
