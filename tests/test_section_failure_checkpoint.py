"""Frozen nonempty prose survives a first-call timeout through the production review graph."""

import base64
import gzip
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.agents.section import SectionClassifier
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.report_sections import (
    ReportSectionAssignment,
    valid_section_verification,
)
from sage_vllm_daily.operators.report.render import RenderDraft
from sage_vllm_daily.operators.report.review import ReportReviewLoopOperator
from sage_vllm_daily.operators.report.save import SaveRun
from sage_vllm_daily.reporting import ReportProfile
from sage_vllm_daily.schemas import EvidenceCard, LoopGuardConfig, Snapshot

ARTIFACT = (
    Path(__file__).resolve().parents[1]
    / "docs/quality-cases/section-feedback-20261124/prose-artifacts.json.gz"
)
ARTIFACT_SHA256 = "95f24e28e39d9eff3f9d8593b790047556bc0bce296ffbe26777fe8976954fc8"
BOOKKEEPING = {"round", "final_status", "review_status", "review_history"}


def frozen_card(number):
    raw = ARTIFACT.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == ARTIFACT_SHA256
    files = json.loads(gzip.decompress(raw))["files"]
    (row,) = [
        json.loads(base64.b64decode(value))
        for name, value in files.items()
        if name.endswith("/input.json") and f"_{number}_opened_" in name
    ]
    assert row["initial_usage"] == {"tokens": 0, "tool_calls": 0, "seconds": 0}
    card = EvidenceCard.model_validate(row["initial"])
    assert card.report_content is not None and card.report_content.text.strip()
    assert card.report_section is None
    return card


class UnreachableReviewer:
    def __init__(self):
        self.calls = 0

    def review(self, card, round):
        self.calls += 1
        raise AssertionError("Composite card review must not run after the section timeout")


@pytest.mark.parametrize("number", [65310, 20726])
@pytest.mark.parametrize("has_candidate", [False, True])
def test_first_section_timeout_escalates_and_persists_original_prose(
    card_graph_runner, tmp_path, monkeypatch, number, has_candidate
):
    card = frozen_card(number)
    if has_candidate:
        # Additional boundary: an existing unverified placement also survives.
        card.report_section = ReportSectionAssignment(
            section_id="decode",
            reason="Existing candidate awaiting its independent audit",
            evidence_item_ids=[card.evidence_items[0].item_id],
        )
    before = card.model_dump(mode="json", exclude=BOOKKEEPING)
    guard = LoopGuardConfig(
        max_tokens_per_card=12000, max_tool_calls_per_card=16, max_seconds_per_card=120
    )
    budget = Budget.from_config(card.card_id, guard, clock=lambda: 0.0)
    requests = []

    def timeout(request):
        requests.append(request)
        raise httpx.ReadTimeout("private timeout diagnostic must not leak", request=request)

    run_model = SectionClassifier._run

    def offline(self, payload, **options):
        # Exercise the real LLMClient -> HarnessError -> verify -> Runtime path.
        self.transport = httpx.MockTransport(timeout)
        self.api_key = "offline-checkpoint-test-key"
        return run_model(self, payload, **options)

    monkeypatch.setattr(SectionClassifier, "_run", offline)
    reviewer = UnreachableReviewer()
    batch = card_graph_runner(
        {
            "cards": [card],
            "events": [card.event],
            "snapshot": Snapshot(collection_complete=True, events=[card.event]),
            "budgets": {card.card_id: budget},
        },
        guard,
        config=ModelConfig("https://offline.invalid/v1", "checkpoint-test"),
        reviewer=reviewer,
    )
    (result,) = batch["cards"]
    assert len(requests) == 1, "the first transport failure is not silently retried or swallowed"
    assert reviewer.calls == 0
    assert result.model_dump(mode="json", exclude=BOOKKEEPING) == before
    assert card.model_dump(mode="json", exclude=BOOKKEEPING) == before
    assert result.final_status == result.review_status == "escalated"
    assert not valid_section_verification(result)
    if has_candidate:
        assert result.report_section.status == "proposed"
        assert result.report_section.verification is None
    else:
        assert result.report_section is None
    (record,) = batch["review_log"]
    assert record["guard"] == "node_error"
    assert record["verdict"]["decision"] == "escalate"
    assert record["verdict"]["escalate_reason"] == "node_error: ReviewAgentNode (HarnessError)"
    assert "review_verdict" not in record and "section_review" not in record
    assert budget.used["tokens"] == budget.used["tool_calls"] == 0

    # Use the real persistence path. A review failure is an escalated draft card,
    # not an initial-analysis failure or a successful source-review receipt.
    profile = ReportProfile.inference()
    day = card.event.observed_at.date()
    batch = RenderDraft(day, synthetic=False, profile=profile).execute(batch)
    batch = ReportReviewLoopOperator(guard, profile=profile).execute(batch)
    checkpoint = tmp_path / "review-checkpoint"
    SaveRun(checkpoint, {"purpose": "offline section-timeout checkpoint regression"}).execute(batch)
    saved = EvidenceCard.model_validate_json((checkpoint / "cards.jsonl").read_text("utf-8"))
    assert saved.model_dump(mode="json", exclude=BOOKKEEPING) == before
    assert saved.report_content == card.report_content
    assert saved.analysis == card.analysis
    assert saved.evidence_items == card.evidence_items
    assert saved.final_status == saved.review_status == "escalated"
    manifest = json.loads((checkpoint / "manifest.json").read_text("utf-8"))
    assert manifest["review_status"] == "needs_review"
    assert manifest["auto_passed_cards"] == 0 and manifest["escalated_cards"] == 1
    assert manifest["guard_triggers"] == {"node_error": 1}
    persisted = (checkpoint / "review_log.jsonl").read_text("utf-8")
    trace = (checkpoint / "trace.jsonl").read_text("utf-8")
    assert "private timeout diagnostic must not leak" not in persisted + trace
    assert "offline-checkpoint-test-key" not in persisted + trace
    assert hashlib.sha256(ARTIFACT.read_bytes()).hexdigest() == ARTIFACT_SHA256
