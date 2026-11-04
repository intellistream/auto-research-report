"""Offline handoff through production operators, using explicitly synthetic approval."""

import argparse
import json
from datetime import date
from pathlib import Path

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.collectors.snapshot import read_snapshot
from sage_vllm_daily.editorial.card_output import assemble_report_card
from sage_vllm_daily.editorial.protected_results import UnitPacket
from sage_vllm_daily.operators.report.collect import CollectCards
from sage_vllm_daily.operators.report.render import RenderDraft
from sage_vllm_daily.operators.report.review import ReportReviewLoopOperator
from sage_vllm_daily.operators.report.save import SaveRun
from sage_vllm_daily.runtime.card import CardBatch, CardMessage
from sage_vllm_daily.schemas import Analysis, EvidenceCard, EvidenceItem, LoopGuardConfig


def run(output: Path, layout="legacy"):
    if output.exists() or output.with_name(output.name + ".pending").exists():
        raise FileExistsError("Choose a new output directory")
    examples = Path(__file__).resolve().parents[1]
    snapshot = read_snapshot(examples / "events.json")
    event = next(e for e in snapshot.events if e.event_id == "synthetic-kernel-1")
    annotation = json.loads((examples / "annotations.json").read_text("utf-8"))[event.event_id]
    card = EvidenceCard(
        event=event,
        analysis=Analysis.model_validate(annotation),
        analysis_source="fixture",
        final_status="passed",
        review_status="auto_passed",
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
    packet = UnitPacket.model_validate(
        {
            "sources": {"body": event.body},
            "contexts": [
                {
                    "context_id": "micro",
                    "conditions": ["合成孤立微基准"],
                    "version_boundary": "没有端到端吞吐、真实模型或Ascend结果。",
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
                        "label": "复用缓冲区后",
                        "value": {"value": "80", "unit": "us", "origin": "observed"},
                    },
                    "source_refs": [
                        {"source_id": "body", "quote": "latency changed from 100 us to 80 us"}
                    ],
                }
            ],
        }
    )
    card = assemble_report_card(
        card, intro="【合成联调】GPU内核存在重复拷贝，本方案复用已有缓冲区。", packet=packet
    )
    from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
    from sage_vllm_daily.reporting import ReportProfile

    profile = ReportProfile.inference() if layout == "inference-v1" else ReportProfile()
    if layout == "inference-v1":
        card.report_section = ReportSectionAssignment(
            section_id="decode",
            reason="合成联调约定：常规生成内核",
            evidence_item_ids=["body"],
            status="confirmed",
        )
    context = CardBatch(
        "card-report-demo", {"snapshot": snapshot, "events": [event]}, (card.card_id,)
    )
    batch = CollectCards().execute(
        CardMessage(context.run_id, card, Budget(card.card_id), context, status="passed")
    )
    batch = RenderDraft(date(2026, 10, 24), synthetic=True, profile=profile).execute(batch)
    guard = LoopGuardConfig(
        max_tokens_per_card=1000, max_tool_calls_per_card=4, max_seconds_per_card=60
    )
    batch = ReportReviewLoopOperator(guard, profile=profile).execute(batch)
    SaveRun(output, {"synthetic": True, "mode": "card-report-handoff-demo"}).execute(batch)
    print(output.resolve())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--report-layout", choices=["legacy", "inference-v1"], default="legacy")
    args = parser.parse_args()
    run(args.output, args.report_layout)
