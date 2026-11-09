import pytest
import test_card_report_content as fixtures

from sage_vllm_daily.contracts.stages import (
    AnalysisCheckpoint,
    AnalysisReceipt,
    AnalyzedBatch,
    PreparedInput,
)
from sage_vllm_daily.operators.analysis.analyze import (
    AnalyzeEvents,
    analysis_input_digest,
    analysis_policy_fingerprint,
)
from sage_vllm_daily.retrieval.contracts import ScreeningReceipt
from sage_vllm_daily.schemas import LoopGuardConfig

card = fixtures.card


def checkpoint_for(snapshot, card, path, fingerprint=None, *, with_receipts=True, retryable=True):
    other = next(e for e in snapshot.events if e != card.event)
    prepared = PreparedInput(snapshot=snapshot, events=[card.event, other])
    receipts = []
    if fingerprint is not None and with_receipts:
        receipts = [
            AnalysisReceipt(
                event_id=event.event_id,
                status="succeeded" if event == card.event else "failed",
                input_sha256=analysis_input_digest(event, (), None, body_fallback=True),
                analysis_fingerprint=fingerprint,
                error_type=None if event == card.event else "HarnessError",
                retryable=None if event == card.event else retryable,
            )
            for event in prepared.events
        ]
    checkpoint = AnalysisCheckpoint(
        **prepared.model_dump(),
        cards=[card],
        failures=[
            {
                "event_id": other.event_id,
                "error_type": "HarnessError",
                "retryable": retryable,
            }
        ],
        analysis_fingerprint=fingerprint,
        analysis_receipts=receipts,
    )
    path.write_text(checkpoint.model_dump_json(), encoding="utf-8")
    return prepared, other


def test_reuses_successful_initial_cards_and_only_retries_failed_events(snapshot, card, tmp_path):
    path = tmp_path / "analysis.json"
    calls = []

    class Agent:
        def __init__(self, *args, **kwargs):
            pass

        def analyze(self, event, *args, **kwargs):
            calls.append(event.event_id)
            result = card.model_copy(deep=True)
            result.event = event
            result.evidence_items = []
            result.analysis.evidence_quotes = [event.body[:20]]
            return result

    guard = LoopGuardConfig(
        max_tokens_per_card=20000, max_tool_calls_per_card=16, max_seconds_per_card=900
    )
    fingerprint = analysis_policy_fingerprint(None, None, guard, Agent)
    prepared, other = checkpoint_for(snapshot, card, path, fingerprint)

    result = AnalyzeEvents(
        None,
        None,
        guard,
        agent_factory=Agent,
        reuse_checkpoint=path,
    ).execute(prepared.apply_to({}))
    assert calls == [other.event_id]
    assert result["cards"][0] == card
    assert [c.card_id for c in result["cards"]] == [e.event_id for e in prepared.events]
    assert result["analysis_failures"] == []
    assert AnalysisCheckpoint.model_validate_json(path.read_text(encoding="utf-8")).cards == [card]


def test_rejects_changed_material_or_reviewed_cards(snapshot, card, tmp_path):
    path = tmp_path / "analysis.json"
    config = object()
    guard = LoopGuardConfig(
        max_tokens_per_card=20000, max_tool_calls_per_card=16, max_seconds_per_card=900
    )
    fingerprint = analysis_policy_fingerprint(None, config, guard, None)
    prepared, _ = checkpoint_for(snapshot, card, path, fingerprint)
    changed = prepared.model_copy(deep=True)
    changed.body_semantics = "flattened_summary"
    operator = AnalyzeEvents(
        None,
        config,
        guard,
        reuse_checkpoint=path,
    )
    with pytest.raises(ValueError, match="checkpoint input differs"):
        operator.execute(changed.apply_to({}))
    card.final_status = "passed"
    checkpoint_for(snapshot, card, path, fingerprint)
    with pytest.raises(ValueError, match="initial pending"):
        AnalyzeEvents(
            None,
            config,
            guard,
            reuse_checkpoint=path,
        )


def test_rejects_legacy_or_changed_analysis_policy(snapshot, card, tmp_path):
    path = tmp_path / "analysis.json"
    prepared, _ = checkpoint_for(snapshot, card, path)
    guard = LoopGuardConfig(
        max_tokens_per_card=20000, max_tool_calls_per_card=16, max_seconds_per_card=900
    )
    with pytest.raises(ValueError, match="lacks a reusable policy fingerprint"):
        AnalyzeEvents(None, object(), guard, reuse_checkpoint=path)

    fingerprint = analysis_policy_fingerprint(None, object(), guard, None)
    checkpoint_for(snapshot, card, path, fingerprint)
    changed_guard = guard.model_copy(update={"max_tokens_per_card": 20001})
    with pytest.raises(ValueError, match="policy, model, prompt or parameters changed"):
        AnalyzeEvents(None, object(), changed_guard, reuse_checkpoint=path)


def test_rejects_missing_or_tampered_per_input_receipts(snapshot, card, tmp_path):
    path = tmp_path / "analysis.json"
    guard = LoopGuardConfig(
        max_tokens_per_card=20000, max_tool_calls_per_card=16, max_seconds_per_card=900
    )
    fingerprint = analysis_policy_fingerprint(None, object(), guard, None)
    prepared, _ = checkpoint_for(snapshot, card, path, fingerprint, with_receipts=False)
    with pytest.raises(ValueError, match="lacks complete per-input receipts"):
        AnalyzeEvents(None, object(), guard, reuse_checkpoint=path)

    checkpoint_for(snapshot, card, path, fingerprint)
    raw = AnalysisCheckpoint.model_validate_json(path.read_text(encoding="utf-8"))
    raw.analysis_receipts[0].input_sha256 = "0" * 64
    path.write_text(raw.model_dump_json(), encoding="utf-8")
    operator = AnalyzeEvents(None, object(), guard, reuse_checkpoint=path)
    with pytest.raises(ValueError, match="per-input digest differs"):
        operator.execute(prepared.apply_to({}))


def test_rejects_ordinary_resume_of_non_retryable_failure(snapshot, card, tmp_path):
    path = tmp_path / "analysis.json"
    guard = LoopGuardConfig(
        max_tokens_per_card=20000, max_tool_calls_per_card=16, max_seconds_per_card=900
    )
    fingerprint = analysis_policy_fingerprint(None, object(), guard, None)
    checkpoint_for(snapshot, card, path, fingerprint, retryable=False)
    with pytest.raises(ValueError, match="non-retryable failure; start a new run"):
        AnalyzeEvents(None, object(), guard, reuse_checkpoint=path)


def test_failure_and_receipt_metadata_cannot_disagree(snapshot, card, tmp_path):
    path = tmp_path / "analysis.json"
    guard = LoopGuardConfig(
        max_tokens_per_card=20000, max_tool_calls_per_card=16, max_seconds_per_card=900
    )
    fingerprint = analysis_policy_fingerprint(None, object(), guard, None)
    checkpoint_for(snapshot, card, path, fingerprint)
    raw = AnalysisCheckpoint.model_validate_json(path.read_text(encoding="utf-8")).model_dump()
    raw["analysis_receipts"][1]["retryable"] = False
    with pytest.raises(ValueError, match="failure metadata must match"):
        AnalysisCheckpoint.model_validate(raw)


def test_screening_uncertainty_reaches_analysis_as_non_evidence_context(snapshot, card):
    event = card.event
    receipt = ScreeningReceipt(
        record_id=event.event_id,
        verdict="uncertain",
        reason="正文截断，需核对运行时改动。",
        input_sha256="a" * 64,
        policy_version="model-screen-v1",
    )
    prepared = PreparedInput(snapshot=snapshot, events=[event], screening=[receipt])
    seen = []

    class Agent:
        def __init__(self, *args, **kwargs):
            pass

        def analyze(self, event, evidence, *, body_fallback, screening):
            seen.append(screening)
            return card.model_copy(deep=True)

    result = AnalyzeEvents(
        None,
        None,
        LoopGuardConfig(
            max_tokens_per_card=20000, max_tool_calls_per_card=16, max_seconds_per_card=900
        ),
        agent_factory=Agent,
    ).execute(prepared.apply_to({}))
    assert seen == [receipt.model_dump(mode="json")]
    assert result["analysis_receipts"][0].status == "succeeded"
    assert result["analysis_receipts"][0].input_sha256
    assert result["analysis_fingerprint"] == result["analysis_receipts"][0].analysis_fingerprint


def test_failed_analysis_receipt_is_retryable_and_accounted(snapshot, card):
    from sage_vllm_daily.agents import HarnessError

    prepared = PreparedInput(snapshot=snapshot, events=[card.event])

    class Agent:
        def __init__(self, *args, **kwargs):
            pass

        def analyze(self, *args, **kwargs):
            raise HarnessError("offline failure")

    result = AnalyzeEvents(
        None,
        None,
        LoopGuardConfig(
            max_tokens_per_card=20000, max_tool_calls_per_card=16, max_seconds_per_card=900
        ),
        agent_factory=Agent,
        continue_analysis_failures=True,
    ).execute(prepared.apply_to({}))
    assert result["cards"] == []
    assert result["analysis_failures"][0].retryable is True
    failed = result["analysis_receipts"][0]
    assert (failed.status, failed.error_type, failed.retryable) == (
        "failed",
        "HarnessError",
        True,
    )
    raw = AnalyzedBatch.from_batch(result).model_dump()
    raw["analysis_receipts"][0]["error_type"] = "TimeoutError"
    with pytest.raises(ValueError, match="failure metadata must match"):
        AnalyzedBatch.model_validate(raw)
