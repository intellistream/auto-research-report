"""Producer -> Card JSON -> production report operators, without model/network calls."""

import json
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.contracts.stages import ReviewedBatch
from sage_vllm_daily.editorial.card_output import assemble_report_card
from sage_vllm_daily.editorial.protected_results import UnitPacket
from sage_vllm_daily.reporting import ReportProfile, compose_report, entry_from_card
from sage_vllm_daily.review.loop import _append_evidence, _revise_round
from sage_vllm_daily.review.report_loop import rule_review_report
from sage_vllm_daily.schemas import (
    Analysis,
    EvidenceCard,
    EvidenceItem,
    LoopGuardConfig,
    ReviewVerdict,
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
    )


@pytest.fixture
def packet(card):
    return UnitPacket.model_validate(
        {
            "sources": {"body": card.event.body},
            "contexts": [
                {
                    "context_id": "micro",
                    "conditions": ["孤立微基准"],
                    "version_boundary": "没有端到端吞吐测量",
                }
            ],
            "units": [
                {
                    "kind": "comparison",
                    "unit_id": "latency",
                    "context_id": "micro",
                    "subject": "内核",
                    "metric": "耗时",
                    "baseline": {
                        "label": "原方案",
                        "value": {"value": "100", "unit": "us", "origin": "observed"},
                    },
                    "candidate": {
                        "label": "修改后",
                        "value": {"value": "80", "unit": "us", "origin": "observed"},
                    },
                    "source_refs": [
                        {"source_id": "body", "quote": "latency changed from 100 us to 80 us"}
                    ],
                }
            ],
        }
    )


def test_attach_roundtrip_keeps_identity_status_analysis_and_inputs(card, packet):
    original = card.model_dump_json()
    result = assemble_report_card(card, intro="减少重复拷贝。", packet=packet)
    assert card.model_dump_json() == original
    loaded = EvidenceCard.model_validate_json(result.model_dump_json())
    assert loaded == result
    assert loaded.analysis == card.analysis
    assert loaded.final_status == "pending" and loaded.review_status == "needs_review"
    assert loaded.report_content.card_id == card.card_id
    assert "100 us" in loaded.report_content.text
    assert loaded.report_content.packet == packet
    assert loaded.report_content.spans[0].source_refs[0].source_id == "body"


@pytest.mark.parametrize("change", ["body", "identity", "analysis", "event", "evidence"])
def test_wrong_identity_modified_text_and_stale_payload_rejected(card, packet, change):
    data = assemble_report_card(card, intro="介绍", packet=packet).model_dump(mode="json")
    if change == "body":
        data["report_content"]["text"] += "新增结论"
    elif change == "identity":
        data["report_content"]["card_id"] = "another-card"
    elif change == "analysis":
        data["analysis"]["mechanism"] += "新的机制"
    elif change == "event":
        data["event"]["title"] += "改动"
    else:
        data["evidence_items"][0]["locator"] += "#other"
    with pytest.raises(ValidationError):
        EvidenceCard.model_validate(data)


def test_packet_must_use_this_cards_exact_evidence(card, packet):
    data = packet.model_dump(mode="json")
    data["sources"]["body"] += "material not in card"
    with pytest.raises(ValidationError, match="source does not match"):
        assemble_report_card(card, intro="介绍", packet=UnitPacket.model_validate(data))


def test_search_and_research_invalidate_old_prose(card, packet):
    card = assemble_report_card(card, intro="介绍", packet=packet)
    revised = card.model_copy(deep=True)
    revised.round = 1
    extra = card.evidence_items[0].model_copy(update={"item_id": "extra", "locator": "other"})
    assert _append_evidence(revised, [extra]) == ["extra"]
    assert revised.report_content is None

    class Research:
        def revise(self, current, issues, evidence):
            assert current.report_content is None
            current.analysis.mechanism = "已修订的机制"
            return current

    verdict = ReviewVerdict(
        card_id=card.card_id, round=1, decision="revise", issues=[], claim_checks=[]
    )
    result = _revise_round(card, verdict, Research(), Budget(card.card_id))
    assert result.report_content is None
    assert card.report_content is not None


def test_pending_card_does_not_become_passed_by_attaching_prose(card, packet):
    result = assemble_report_card(card, intro="介绍", packet=packet)
    entry = entry_from_card(result, highlight=False, profile=ReportProfile())
    assert entry.body is None
    assert entry.status == "needs_review"


def test_production_collect_render_review_save_preserves_new_body(card, packet, snapshot, tmp_path):
    from sage_vllm_daily.operators.report.collect import CollectCards
    from sage_vllm_daily.operators.report.render import RenderDraft
    from sage_vllm_daily.operators.report.review import ReportReviewLoopOperator
    from sage_vllm_daily.operators.report.save import SaveRun
    from sage_vllm_daily.runtime.card import CardBatch, CardMessage

    # Synthetic accepted input to exercise the actual report boundary.
    card.final_status, card.review_status = "passed", "auto_passed"
    card = assemble_report_card(card, intro="新的完整正文。", packet=packet)
    batch = {"snapshot": snapshot, "events": [card.event]}
    context = CardBatch("handoff", batch, (card.card_id,))
    message = CardMessage("handoff", card, Budget(card.card_id), context, status="passed")
    batch = CollectCards().execute(message)
    wire = ReviewedBatch.from_batch(batch).model_dump_json()
    batch = ReviewedBatch.model_validate_json(wire).apply_to()
    batch = RenderDraft(date(2026, 10, 24), synthetic=True).execute(batch)
    entries = [e for s in batch["report_structured"].sections for e in s.entries]
    assert entries and all(e.body == card.report_content.text for e in entries)
    assert all("性能证据" not in e.facts for e in entries)
    assert "新的完整正文。" in batch["report"]
    guard = LoopGuardConfig(
        max_tokens_per_card=1000, max_tool_calls_per_card=4, max_seconds_per_card=60
    )
    batch = ReportReviewLoopOperator(guard).execute(batch)
    assert batch["report_review"] == "auto_passed"
    SaveRun(tmp_path / "run", {}).execute(batch)
    manifest = json.loads((tmp_path / "run/manifest.json").read_text("utf-8"))
    assert manifest["analysis_accounting"] == {
        "complete": False,
        "inputs": 1,
        "succeeded": 0,
        "reused": 0,
        "failed": 0,
        "untracked": 1,
    }
    saved = EvidenceCard.model_validate_json((tmp_path / "run/cards.jsonl").read_text("utf-8"))
    assert saved.report_content == card.report_content
    report = json.loads((tmp_path / "run/report.json").read_text("utf-8"))
    assert all(
        e["body"] == card.report_content.text for s in report["sections"] for e in s["entries"]
    )


def test_report_review_rejects_changes_to_body(card, packet):
    card.final_status, card.review_status = "passed", "auto_passed"
    card = assemble_report_card(card, intro="介绍", packet=packet)
    report = compose_report(date(2026, 10, 24), [card], synthetic=True)
    next(e for s in report.sections for e in s.entries).body += "不受支持的结论"
    issues = rule_review_report(report, [card])
    assert any("body" in issue.claim for issue in issues)


def test_old_cards_keep_the_old_report_path(card):
    raw = card.model_dump(mode="json")
    raw.pop("report_content")
    old = EvidenceCard.model_validate(raw)
    old.final_status, old.review_status = "passed", "auto_passed"
    entry = entry_from_card(old, highlight=False, profile=ReportProfile())
    assert old.report_content is None and entry.body is None
    assert entry.facts["机制"] == old.analysis.mechanism


def test_published_schemas_and_live_examples_match_current_contracts():
    from sage_vllm_daily.contracts.card_content import CardReportContent

    root = Path(__file__).resolve().parents[1]
    for name, model in (
        ("evidence-card-v1.schema.json", EvidenceCard),
        ("card-report-content-v1.schema.json", CardReportContent),
        ("reviewed-batch-v1.schema.json", ReviewedBatch),
    ):
        assert json.loads((root / "schemas" / name).read_text("utf-8")) == model.model_json_schema()
    lines = (root / "examples/card-report/live/cards.jsonl").read_text("utf-8").splitlines()
    assert len(lines) == 3
    cards = [EvidenceCard.model_validate_json(line) for line in lines]
    assert len({card.card_id for card in cards}) == 3
    assert all(card.report_content is not None and card.final_status == "pending" for card in cards)
