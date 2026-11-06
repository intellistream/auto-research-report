import pytest
import test_card_report_content as fixtures

from sage_vllm_daily.contracts.stages import AnalysisCheckpoint, PreparedInput
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
from sage_vllm_daily.schemas import LoopGuardConfig

card = fixtures.card


def checkpoint_for(snapshot, card, path):
    other = next(e for e in snapshot.events if e != card.event)
    prepared = PreparedInput(snapshot=snapshot, events=[card.event, other])
    checkpoint = AnalysisCheckpoint(
        **prepared.model_dump(),
        cards=[card],
        failures=[{"event_id": other.event_id, "error_type": "HarnessError"}],
    )
    path.write_text(checkpoint.model_dump_json(), encoding="utf-8")
    return prepared, other


def test_reuses_successful_initial_cards_and_only_retries_failed_events(snapshot, card, tmp_path):
    path = tmp_path / "analysis.json"
    prepared, other = checkpoint_for(snapshot, card, path)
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

    result = AnalyzeEvents(
        None,
        None,
        LoopGuardConfig(
            max_tokens_per_card=20000, max_tool_calls_per_card=16, max_seconds_per_card=900
        ),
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
    prepared, _ = checkpoint_for(snapshot, card, path)
    changed = prepared.model_copy(deep=True)
    changed.body_semantics = "flattened_summary"
    operator = AnalyzeEvents(
        None,
        object(),
        LoopGuardConfig(
            max_tokens_per_card=20000, max_tool_calls_per_card=16, max_seconds_per_card=900
        ),
        reuse_checkpoint=path,
    )
    with pytest.raises(ValueError, match="checkpoint input differs"):
        operator.execute(changed.apply_to({}))
    card.final_status = "passed"
    checkpoint_for(snapshot, card, path)
    with pytest.raises(ValueError, match="initial pending"):
        AnalyzeEvents(
            None,
            object(),
            LoopGuardConfig(
                max_tokens_per_card=20000, max_tool_calls_per_card=16, max_seconds_per_card=900
            ),
            reuse_checkpoint=path,
        )
