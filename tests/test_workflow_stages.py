import importlib
import json
from datetime import date

import pytest

from sage_vllm_daily.agents import Budget


def test_operator_implementations_are_owned_by_stages():
    from sage_vllm_daily import pipeline

    assert pipeline.AnalyzeEvents.__module__ == "sage_vllm_daily.operators.analysis.analyze"
    assert pipeline.run_pipeline.__module__ == "sage_vllm_daily.orchestration.daily"


def test_active_budget_excludes_other_cards_and_keeps_usage():
    now = [0.0]
    budget = Budget("first", clock=lambda: now[0], timing="active")
    with budget.processing():
        now[0] += 45
        budget.add_tokens(10)
        budget.before_tool()
    now[0] += 90
    budget.check()
    assert budget.used == {"seconds": 45, "tokens": 10, "tool_calls": 1}
    with budget.processing():
        now[0] += 10
    assert budget.used["seconds"] == 55


def test_stage_contract_rejects_incomplete_and_duplicates(snapshot):
    assert importlib.util.find_spec("sage_vllm_daily.contracts") is not None
    from sage_vllm_daily.contracts.stages import PreparedInput

    with pytest.raises(ValueError, match="incomplete"):
        PreparedInput(
            snapshot=snapshot.model_copy(update={"collection_complete": False}), events=[]
        )
    with pytest.raises(ValueError, match="Duplicate"):
        PreparedInput(snapshot=snapshot, events=[snapshot.events[0]] * 2)


def test_analysis_failure_preserves_successes(snapshot, examples, tmp_path):
    from sage_vllm_daily.pipeline import AnalyzeEvents
    from sage_vllm_daily.schemas import LoopGuardConfig

    annotations = json.loads((examples / "annotations.json").read_text(encoding="utf-8"))
    events = [e for e in snapshot.events if e.event_id in annotations][:2]
    annotations.pop(events[-1].event_id)
    path = tmp_path / "failure.json"
    assert "checkpoint_path" in __import__("inspect").signature(AnalyzeEvents).parameters
    node = AnalyzeEvents(
        annotations,
        None,
        LoopGuardConfig(
            max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
        ),
        checkpoint_path=path,
    )
    with pytest.raises(RuntimeError):
        node.execute({"snapshot": snapshot, "events": events})
    checkpoint = json.loads(path.read_text(encoding="utf-8"))
    assert len(checkpoint["cards"]) == 1
    assert checkpoint["failures"][0]["event_id"] == events[-1].event_id
    assert checkpoint["status"] == "failed"


def test_independent_stages_use_production_builders(examples, tmp_path):
    assert importlib.util.find_spec("sage_vllm_daily.devtools.debug") is not None
    from sage_vllm_daily.devtools.debug import run_stage

    source = examples / "events.json"
    for stage in ["search", "analysis", "review", "report"]:
        output = tmp_path / f"{stage}.json"
        run_stage(
            stage,
            source,
            output,
            date(2026, 10, 24),
            annotations_path=examples / "annotations.json" if stage == "analysis" else None,
        )
        source = output
    result = json.loads(source.read_text(encoding="utf-8"))
    assert len(result["cards"]) == 3
    assert result["report_review"] == "auto_passed"
    assert "report" in result


def test_debug_cli_runs_selected_stage(examples, tmp_path, monkeypatch):
    from sage_vllm_daily.cli import main

    output = tmp_path / "prepared.json"
    monkeypatch.setattr(
        "sys.argv",
        [
            "sage-vllm-daily",
            "debug",
            "--stage",
            "search",
            "--input",
            str(examples / "events.json"),
            "--output",
            str(output),
            "--date",
            "2026-10-24",
        ],
    )
    assert main() == 0
    assert output.is_file()


def test_checkpoint_rejects_unaccounted_or_duplicate_results(snapshot):
    from sage_vllm_daily.contracts.stages import AnalysisCheckpoint

    with pytest.raises(ValueError):
        AnalysisCheckpoint(snapshot=snapshot, events=[snapshot.events[0]], cards=[], failures=[])


def test_graph_analysis_three_cards_charge_only_active_time(snapshot, examples):
    from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
    from sage_vllm_daily.schemas import Analysis, EvidenceCard, LoopGuardConfig

    annotations = json.loads((examples / "annotations.json").read_text(encoding="utf-8"))
    events = [e for e in snapshot.events if e.event_id in annotations]
    clock = [0.0]

    class Agent:
        def __init__(self, config, budget, trace):
            self.budget = budget

        def analyze(self, event, evidence=(), *, body_fallback=True):
            clock[0] += 45
            self.budget.add_tokens(5)
            return EvidenceCard(
                event=event,
                analysis=Analysis.model_validate(annotations[event.event_id]),
                analysis_source="fixture",
            )

    def budget_factory(card_id, guard, **kwargs):
        return Budget.from_config(card_id, guard, clock=lambda: clock[0], **kwargs)

    guard = LoopGuardConfig(
        max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
    )
    result = AnalyzeEvents(
        None, None, guard, agent_factory=Agent, budget_factory=budget_factory
    ).execute({"snapshot": snapshot, "events": events})
    assert clock[0] == 135
    for budget in result["budgets"].values():
        budget.check()
        assert budget.used["seconds"] == 45
        assert budget.tokens == 5


def test_debug_empty_handoffs_and_node(examples, snapshot, tmp_path, monkeypatch):
    from sage_vllm_daily.cli import main
    from sage_vllm_daily.devtools.debug import run_stage

    source = tmp_path / "empty.json"
    source.write_text(
        snapshot.model_copy(update={"events": []}).model_dump_json(), encoding="utf-8"
    )
    for stage in ["search", "analysis", "review", "report"]:
        output = tmp_path / f"empty-{stage}.json"
        run_stage(
            stage,
            source,
            output,
            date(2026, 10, 24),
            annotations_path=examples / "annotations.json" if stage == "analysis" else None,
        )
        source = output
    assert json.loads(source.read_text(encoding="utf-8"))["cards"] == []
    monkeypatch.setattr("sys.argv", ["sage-vllm-daily", "debug", "--node", "AnalyzeEvents"])
    assert main() == 0


def test_whole_graph_failure_checkpoint_has_no_report(examples, tmp_path):
    from sage_vllm_daily.pipeline import run_pipeline

    annotations = json.loads((examples / "annotations.json").read_text(encoding="utf-8"))
    annotations.pop(next(iter(annotations)))
    source = tmp_path / "annotations.json"
    source.write_text(json.dumps(annotations), encoding="utf-8")
    with pytest.raises(RuntimeError):
        run_pipeline(
            examples / "events.json",
            date(2026, 10, 24),
            tmp_path / "runs",
            annotations_path=source,
            synthetic=True,
        )
    manifests = list((tmp_path / "runs").rglob("manifest.json"))
    assert len(manifests) == 1
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest["status"] == "failed"
    assert manifest["successful_events"] == 2
    assert manifest["analysis_accounting"] == {
        "complete": True,
        "inputs": 3,
        "succeeded": 2,
        "reused": 0,
        "failed": 1,
        "untracked": 0,
    }
    assert not list((tmp_path / "runs").rglob("report.md"))


def test_debug_rejects_live_provenance_and_wrong_day(snapshot, tmp_path):
    from sage_vllm_daily.collectors.snapshot import select_events
    from sage_vllm_daily.contracts.stages import PreparedInput
    from sage_vllm_daily.devtools.debug import run_stage

    day = date(2026, 10, 24)
    data = snapshot.model_dump(mode="json")
    for event in data["events"]:
        event["provenance"] = "github"
        event["url"] = f"https://github.com/{event['repository']}/pull/{event['pr_number']}"
    source = tmp_path / "live.json"
    source.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="provenance"):
        run_stage("search", source, tmp_path / "out.json", day)
    prepared = PreparedInput(snapshot=snapshot, events=select_events(snapshot.events, day))
    source.write_text(prepared.model_dump_json(), encoding="utf-8")
    with pytest.raises(ValueError, match="date"):
        run_stage("analysis", source, tmp_path / "out.json", date(2026, 10, 25))


def test_composed_builders_accept_source_and_analysis_dependencies(snapshot, examples, tmp_path):
    from sage.runtime import LocalEnvironment

    from sage_vllm_daily.contracts.stages import AnalyzedBatch
    from sage_vllm_daily.devtools.debug import HandoffSink
    from sage_vllm_daily.operators.search.input import SnapshotSource
    from sage_vllm_daily.orchestration.analysis import build_analysis_stage
    from sage_vllm_daily.orchestration.search import build_search_stage
    from sage_vllm_daily.schemas import Analysis, EvidenceCard, LoopGuardConfig

    annotations = json.loads((examples / "annotations.json").read_text(encoding="utf-8"))
    calls = []

    class Source(SnapshotSource):
        def execute(self):
            calls.append("source")
            return super().execute()

    class Agent:
        def __init__(self, config, budget, trace):
            pass

        def analyze(self, event, evidence=(), *, body_fallback=True):
            calls.append(event.event_id)
            return EvidenceCard(
                event=event,
                analysis=Analysis.model_validate(annotations[event.event_id]),
                analysis_source="fixture",
            )

    guard = LoopGuardConfig(
        max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
    )
    env = LocalEnvironment("dependency-test")
    output = tmp_path / "analyzed.json"
    try:
        prepared = build_search_stage(env, snapshot, date(2026, 10, 24), source=Source)
        build_analysis_stage(prepared, None, None, guard, agent_factory=Agent).sink(
            HandoffSink, output, AnalyzedBatch
        )
        env.submit(autostop=True)
    finally:
        env.close()
    result = AnalyzedBatch.model_validate_json(output.read_text(encoding="utf-8"))
    assert len(result.cards) == 3
    assert calls.count("source") == 2
    assert [call for call in calls if call != "source"] == [
        event.event_id for event in result.events
    ]


def test_report_rejects_pending_before_composition(snapshot, examples, monkeypatch):
    from sage_vllm_daily.collectors.snapshot import select_events
    from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
    from sage_vllm_daily.operators.report.render import RenderDraft
    from sage_vllm_daily.schemas import LoopGuardConfig

    annotations = json.loads((examples / "annotations.json").read_text(encoding="utf-8"))
    guard = LoopGuardConfig(
        max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
    )
    batch = AnalyzeEvents(annotations, None, guard).execute(
        {"snapshot": snapshot, "events": select_events(snapshot.events, date(2026, 10, 24))}
    )
    monkeypatch.setattr(
        "sage_vllm_daily.operators.report.render.compose_report",
        lambda *a, **kw: pytest.fail("Composition invoked before input validation"),
    )
    with pytest.raises(ValueError, match="terminal"):
        RenderDraft(date(2026, 10, 24), True).execute(batch)


def test_node_json_input_and_incompatible_flags(examples, tmp_path, monkeypatch):
    from sage_vllm_daily.cli import main

    output = tmp_path / "node-prepared.json"
    monkeypatch.setattr(
        "sys.argv",
        [
            "sage-daily",
            "debug",
            "--node",
            "SelectDailyEvents",
            "--input",
            str(examples / "events.json"),
            "--date",
            "2026-10-24",
            "--output",
            str(output),
        ],
    )
    assert main() == 0
    assert output.is_file()
    analyzed = tmp_path / "node-analyzed.json"
    monkeypatch.setattr(
        "sys.argv",
        [
            "sage-daily",
            "debug",
            "--node",
            "AnalyzeEvents",
            "--input",
            str(output),
            "--date",
            "2026-10-24",
            "--annotations",
            str(examples / "annotations.json"),
            "--output",
            str(analyzed),
        ],
    )
    assert main() == 0
    assert len(json.loads(analyzed.read_text(encoding="utf-8"))["cards"]) == 3
    monkeypatch.setattr(
        "sys.argv",
        [
            "sage-daily",
            "debug",
            "--node",
            "ReviewAgentNode",
            "--output",
            str(tmp_path / "ignored.json"),
        ],
    )
    assert main() == 2


def test_debug_failure_isolated_and_retry_rejected(examples, tmp_path):
    from sage_vllm_daily.devtools.debug import run_stage

    parent_manifest = tmp_path / "manifest.json"
    parent_manifest.write_text("unrelated", encoding="utf-8")
    prepared = tmp_path / "prepared.json"
    day = date(2026, 10, 24)
    run_stage("search", examples / "events.json", prepared, day)
    annotations = tmp_path / "annotations.json"
    annotations.write_text("{}", encoding="utf-8")
    output = tmp_path / "analyzed.json"
    with pytest.raises(RuntimeError):
        run_stage("analysis", prepared, output, day, annotations_path=annotations)
    assert parent_manifest.read_text(encoding="utf-8") == "unrelated"
    checkpoint = output.with_name(output.name + ".failed") / "analysis.json"
    assert checkpoint.is_file()
    assert checkpoint.with_name("manifest.json").is_file()
    with pytest.raises(ValueError, match="already exists"):
        run_stage("analysis", prepared, output, day, annotations_path=annotations)


def test_render_node_supplied_input(examples, tmp_path):
    from sage_vllm_daily.contracts.stages import RenderedBatch
    from sage_vllm_daily.devtools.debug import run_node, run_stage

    source = examples / "events.json"
    day = date(2026, 10, 24)
    for stage in ["search", "analysis", "review"]:
        target = tmp_path / f"{stage}.json"
        run_stage(
            stage,
            source,
            target,
            day,
            annotations_path=examples / "annotations.json" if stage == "analysis" else None,
        )
        source = target
    output = tmp_path / "rendered.json"
    run_node("RenderDraft", source, output, day)
    rendered = RenderedBatch.model_validate_json(output.read_text(encoding="utf-8"))
    assert rendered.report_structured.day == day
    assert rendered.report


@pytest.mark.parametrize(
    "stage,annotations,no_review", [("search", True, False), ("report", False, True)]
)
def test_stage_rejects_unused_flags(examples, tmp_path, stage, annotations, no_review):
    from sage_vllm_daily.devtools.debug import run_stage

    with pytest.raises(ValueError):
        run_stage(
            stage,
            examples / "events.json",
            tmp_path / "out.json",
            date(2026, 10, 24),
            annotations_path=examples / "annotations.json" if annotations else None,
            no_review=no_review,
        )


def test_review_ingress_rejects_mismatched_cards_without_mutation(snapshot, examples):
    from sage_vllm_daily.collectors.snapshot import select_events
    from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
    from sage_vllm_daily.operators.analysis.explode import ExplodeCards
    from sage_vllm_daily.schemas import LoopGuardConfig

    guard = LoopGuardConfig(
        max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
    )
    annotations = json.loads((examples / "annotations.json").read_text(encoding="utf-8"))
    batch = AnalyzeEvents(annotations, None, guard).execute(
        {"snapshot": snapshot, "events": select_events(snapshot.events, date(2026, 10, 24))}
    )
    batch["cards"] = batch["cards"][:-1]
    batch.pop("trace")
    batch.pop("budgets")
    before = dict(batch)
    with pytest.raises(ValueError, match="Card IDs"):
        ExplodeCards("bad-input", guard, demo=True).execute(batch)
    assert batch == before
    assert "trace" not in batch and "review_log" not in batch


@pytest.mark.parametrize("invalid", ["missing", "overlap", "foreign", "reordered", "identity"])
def test_partial_analysis_partition_rejects_invalid_results(snapshot, examples, invalid):
    from sage_vllm_daily.contracts.stages import AnalysisFailure, AnalyzedBatch
    from sage_vllm_daily.pipeline import AnalyzeEvents
    from sage_vllm_daily.schemas import LoopGuardConfig

    annotations = json.loads((examples / "annotations.json").read_text(encoding="utf-8"))
    events = [e for e in snapshot.events if e.event_id in annotations][:2]
    batch = AnalyzeEvents(
        annotations,
        None,
        LoopGuardConfig(
            max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
        ),
    ).execute({"snapshot": snapshot, "events": events})
    if invalid == "missing":
        batch["cards"].pop()
    elif invalid == "overlap":
        batch["analysis_failures"] = [
            AnalysisFailure(event_id=events[0].event_id, error_type="ValueError")
        ]
    elif invalid == "foreign":
        batch["cards"].pop()
        batch["analysis_failures"] = [AnalysisFailure(event_id="foreign", error_type="ValueError")]
    elif invalid == "reordered":
        batch["cards"].reverse()
    else:
        batch["cards"][0] = batch["cards"][0].model_copy(deep=True)
        batch["cards"][0].event.title += " changed"
    with pytest.raises(ValueError):
        AnalyzedBatch.from_batch(batch)
