import hashlib
import sys

import pytest
import test_card_report_content as fixtures

from sage_vllm_daily.contracts.stages import AnalysisCheckpoint, PreparedInput
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents, analysis_policy_fingerprint
from sage_vllm_daily.retrieval.contracts import ScreeningReceipt
from sage_vllm_daily.schemas import LoopGuardConfig, PullRequestSubject

card = fixtures.card


def checkpoint_for(snapshot, card, path, fingerprint=None):
    other = next(e for e in snapshot.events if e != card.event)
    prepared = PreparedInput(snapshot=snapshot, events=[card.event, other])
    checkpoint = AnalysisCheckpoint(
        **prepared.model_dump(),
        cards=[card],
        failures=[{"event_id": other.event_id, "error_type": "HarnessError"}],
        analysis_fingerprint=fingerprint,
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


def test_interrupted_analysis_reuses_only_matching_inputs_when_selection_changes(
    snapshot, card, tmp_path
):
    path = tmp_path / "run.analysis" / "analysis.json"
    other = next(event for event in snapshot.events if event != card.event)
    original = PreparedInput(snapshot=snapshot, events=[card.event, other])
    calls = []
    stop_after_first = True

    class Agent:
        def __init__(self, *args, **kwargs):
            pass

        def analyze(self, event, *args, **kwargs):
            calls.append(event.event_id)
            if event == other and stop_after_first:
                raise KeyboardInterrupt
            return card.model_copy(deep=True, update={"event": event})

    guard = LoopGuardConfig(
        max_tokens_per_card=20000, max_tool_calls_per_card=16, max_seconds_per_card=900
    )
    with pytest.raises(KeyboardInterrupt):
        AnalyzeEvents(
            None,
            None,
            guard,
            agent_factory=Agent,
            progress_path=path,
        ).execute(original.apply_to({}))
    saved = AnalysisCheckpoint.model_validate_json(path.read_bytes())
    assert saved.status == "running"
    assert [receipt.event_id for receipt in saved.analysis_receipts] == [card.card_id]
    assert [event.event_id for event in saved.events] == [card.card_id, other.event_id]

    stop_after_first = False
    calls.clear()
    selected = PreparedInput(snapshot=snapshot, events=[card.event])
    completed = tmp_path / "resumed.analysis" / "analysis.json"
    result = AnalyzeEvents(
        None,
        None,
        guard,
        agent_factory=Agent,
        reuse_checkpoint=path,
        progress_path=completed,
    ).execute(selected.apply_to({}))
    assert calls == []
    assert result["analysis_receipts"][0].status == "reused"
    assert AnalysisCheckpoint.model_validate_json(completed.read_bytes()).status == "complete"

    changed = PreparedInput(
        snapshot=snapshot,
        events=[card.event],
        screening=[
            ScreeningReceipt(
                record_id=card.card_id,
                verdict="uncertain",
                reason="另行核对当前证据。",
                input_sha256="b" * 64,
                policy_version="model-screen-v1",
            )
        ],
    )
    result = AnalyzeEvents(
        None,
        None,
        guard,
        agent_factory=Agent,
        reuse_checkpoint=path,
    ).execute(changed.apply_to({}))
    assert calls == [card.card_id]
    assert result["analysis_receipts"][0].status == "succeeded"


def test_initial_analysis_rebinds_activity_response_ids_in_the_current_archive(
    snapshot, card, tmp_path
):
    event = card.event
    subject = PullRequestSubject(
        subject_id=f"github:pull:{event.repository}:{event.pr_number}",
        repository=event.repository,
        pr_number=event.pr_number,
        title=event.title,
        url=f"https://github.com/{event.repository}/pull/{event.pr_number}",
        status="merged",
        observed_at=event.observed_at,
        body=event.body,
        provenance=event.provenance,
        version={
            "base_sha": "base",
            "head_sha": "head",
            "selection": "observed_record_without_patch",
        },
        activity_events=[
            {
                "event_id": event.event_id,
                "event_type": event.event_type,
                "occurred_at": event.occurred_at,
                "response_id": "archive:1",
                "locator": str(event.url),
                "time_basis": "event_time",
            }
        ],
    )
    (item,) = card.evidence_items
    prepared = PreparedInput(
        snapshot=snapshot,
        events=[event],
        subjects=[subject],
        evidence=[
            {
                "event_id": subject.subject_id,
                "record_id": subject.subject_id,
                "material_id": item.item_id,
                "response_id": "archive:1",
                "sha256": hashlib.sha256(item.text.encode()).hexdigest(),
                "item": item,
            }
        ],
    )
    path = tmp_path / "initial.analysis" / "analysis.json"
    calls = []

    class Agent:
        def __init__(self, *args, **kwargs):
            pass

        def analyze(self, current, evidence, **kwargs):
            calls.append(current)
            return card.model_copy(deep=True, update={"event": current, "evidence_items": evidence})

    guard = LoopGuardConfig(
        max_tokens_per_card=20_000, max_tool_calls_per_card=16, max_seconds_per_card=900
    )
    first = AnalyzeEvents(None, None, guard, agent_factory=Agent, progress_path=path).execute(
        prepared.apply_to({})
    )
    calls.clear()
    resumed = prepared.model_copy(deep=True)
    resumed.subjects[0].activity_events[0].response_id = "archive:27"
    resumed.evidence[0].response_id = "archive:28"
    operator = AnalyzeEvents(None, None, guard, agent_factory=Agent, reuse_checkpoint=path)
    result = operator.execute(resumed.apply_to({}))
    assert calls == []
    assert result["cards"][0].event == resumed.subjects[0]
    assert result["analysis_receipts"][0].status == "reused"
    assert result["analysis_receipts"][0].input_sha256 != first["analysis_receipts"][0].input_sha256

    resumed.subjects[0].activity_events[0].time_basis = "later_observation"
    result = operator.execute(resumed.apply_to({}))
    assert calls == resumed.subjects
    assert result["analysis_receipts"][0].status == "succeeded"


@pytest.mark.parametrize("backend", [None, "opencode-go"])
def test_daily_cli_passes_the_initial_analysis_checkpoint(tmp_path, monkeypatch, backend):
    from sage_vllm_daily import cli

    checkpoint = tmp_path / "analysis.json"
    report = tmp_path / "daily-report"
    report.mkdir()
    (report / "manifest.json").write_text('{"status":"complete"}', encoding="utf-8")
    calls = []

    def run(*args, **kwargs):
        calls.append((kwargs["analysis_checkpoint"], kwargs["backend"]))
        return tmp_path

    monkeypatch.setattr(cli, "run_pipeline", run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "sage-vllm-daily",
            "run",
            "--input",
            str(tmp_path / "snapshot.json"),
            "--date",
            "2026-11-04",
            "--daily-report",
            "--analysis-checkpoint",
            str(checkpoint),
        ]
        + (["--backend", backend] if backend else []),
    )
    assert cli.main() == 0
    assert calls == [(checkpoint, backend)]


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
