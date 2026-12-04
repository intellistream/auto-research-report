import json
from collections import Counter
from pathlib import Path

from sage.foundation import SinkFunction

from sage_vllm_daily.agents import Trace
from sage_vllm_daily.contracts.stages import ReportBatch
from sage_vllm_daily.reporting import (
    relevance_counts,
)


class SaveRun(SinkFunction):
    def __init__(self, destination: Path, metadata: dict):
        super().__init__()
        self.destination = destination
        self.metadata = metadata

    def execute(self, batch):
        validated = ReportBatch.from_batch(batch)
        # A unique staging directory prevents a failed run from looking complete.
        staging = self.destination.with_name(self.destination.name + ".pending")
        staging.mkdir(parents=True, exist_ok=False)
        writing_audit = batch.get("writing_audit", [])
        (staging / "writing-audit.json").write_text(
            json.dumps(writing_audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        writing_failed = any(r["status"] == "failed" for r in writing_audit)
        failures = [
            failure.model_dump(mode="json") for failure in batch.get("analysis_failures", [])
        ]
        analysis_receipts = [
            receipt.model_dump(mode="json") for receipt in batch.get("analysis_receipts", [])
        ]
        analysis_statuses = Counter(row["status"] for row in analysis_receipts)
        analysis_inputs = len(validated.analysis_ids())
        analysis_tracked = len(analysis_receipts)
        analysis_accounting = {
            "complete": analysis_tracked == analysis_inputs,
            "inputs": analysis_inputs,
            "succeeded": analysis_statuses["succeeded"],
            "reused": analysis_statuses["reused"],
            "failed": analysis_statuses["failed"],
            "untracked": analysis_inputs - analysis_tracked,
        }
        (staging / "analysis-failures.json").write_text(
            json.dumps(failures, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (staging / "analysis-receipts.json").write_text(
            json.dumps(analysis_receipts, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (staging / "search.json").write_text(
            json.dumps(batch.get("search", {}), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (staging / "snapshot.json").write_text(
            batch["snapshot"].model_dump_json(indent=2) + "\n", encoding="utf-8"
        )
        (staging / "events.jsonl").write_text(
            "".join(event.model_dump_json() + "\n" for event in batch["events"]), encoding="utf-8"
        )
        reuse = batch.get("_terminal_reuse")
        reused_ids = batch.get("_terminal_reused_ids", [])
        card_lines = []
        for card in batch["cards"]:
            if card.card_id in reused_ids:
                retained, line = reuse.cards[card.card_id]
                if card != retained:
                    raise ValueError("A reused terminal card changed before SaveRun")
                card_lines.append(line)
            else:
                card_lines.append((card.model_dump_json() + "\n").encode())
        (staging / "cards.jsonl").write_bytes(b"".join(card_lines))
        (staging / "report.md").write_text(batch["report"], encoding="utf-8")
        review_log = batch.get("review_log", [])
        log_lines, positions = [], Counter()
        for record in review_log:
            identity = record["card_id"]
            if identity in reused_ids:
                index = positions[identity]
                if record != reuse.logs[identity][index]:
                    raise ValueError("A reused review record changed before SaveRun")
                log_lines.append(reuse.log_lines[identity][index])
                positions[identity] += 1
            else:
                log_lines.append((json.dumps(record, ensure_ascii=False) + "\n").encode())
        if reuse is not None and any(positions[key] != len(reuse.logs[key]) for key in reused_ids):
            raise ValueError("SaveRun lost reused terminal review records")
        (staging / "review_log.jsonl").write_bytes(b"".join(log_lines))
        batch.get("trace", Trace()).write_jsonl(staging / "trace.jsonl")
        report_log = batch["report_review_log"]
        (staging / "report_review_log.jsonl").write_text(
            "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in report_log),
            encoding="utf-8",
        )
        (staging / "report.json").write_text(
            batch["report_structured"].model_dump_json(indent=2) + "\n", encoding="utf-8"
        )
        manifest = {
            **self.metadata,
            "status": "partial_draft" if failures or writing_failed else "draft_ready",
            "writing_audit_path": "writing-audit.json",
            "writing_failures": sum(r["status"] == "failed" for r in writing_audit),
            "analysis_failures": failures,
            "analysis_fingerprint": batch.get("analysis_fingerprint"),
            "analysis_receipts_path": "analysis-receipts.json",
            "analysis_accounting": analysis_accounting,
            "analysis_usage": {
                "tokens": sum(row["usage"]["tokens"] for row in analysis_receipts),
                "tool_calls": sum(row["usage"]["tool_calls"] for row in analysis_receipts),
                "seconds": sum(row["usage"]["seconds"] for row in analysis_receipts),
            },
            "review_status": "needs_review",
            "report_review": batch["report_review"],
            "report_review_issues": batch["report_review_issues"],
            "report_review_reason": batch["report_review_reason"],
            "report_review_rounds": len(report_log),
            "report_guard_triggers": dict(
                Counter(record["guard"] for record in report_log if record["guard"])
            ),
            "events_in_snapshot": len(batch["snapshot"].events),
            "selected_events": len(batch["events"]),
            "relevant_cards": sum(card.analysis.relevant for card in batch["cards"]),
            **relevance_counts(batch["cards"], review_log),
            "collection_notes": batch["snapshot"].collection_notes,
            "review_rounds": {card.card_id: len(card.review_history) for card in batch["cards"]},
            "auto_passed_cards": sum(
                card.review_status == "auto_passed" for card in batch["cards"]
            ),
            "escalated_cards": sum(card.review_status == "escalated" for card in batch["cards"]),
            "guard_triggers": dict(
                Counter(record["guard"] for record in review_log if record["guard"])
            ),
        }
        if "initial_analysis_reuse" in manifest:
            manifest["initial_analysis_reuse"] = {
                **manifest["initial_analysis_reuse"],
                "reused_cards": analysis_statuses["reused"],
            }
        if reuse is not None:
            manifest["initial_terminal_reuse"] = reuse.seal(staging, reused_ids, batch)
        (staging / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        staging.rename(self.destination)
