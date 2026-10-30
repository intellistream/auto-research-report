"""Offline business-handoff replay through production SAGE builders.

Each invocation starts fresh runtime budgets: JSON replay is not live recovery.
Only explicitly synthetic inputs and fixture analysis are allowed.
"""

import json
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from sage.foundation import BatchFunction, SinkFunction
from sage.runtime import LocalEnvironment, StopSignal

from sage_vllm_daily.collectors.snapshot import daily_window, read_snapshot, select_events
from sage_vllm_daily.contracts.stages import (
    AnalyzedBatch,
    PreparedInput,
    ReportBatch,
    ReviewedBatch,
)
from sage_vllm_daily.orchestration.analysis import build_analysis_stage
from sage_vllm_daily.orchestration.daily import run_pipeline
from sage_vllm_daily.orchestration.report import build_report_stage
from sage_vllm_daily.orchestration.review import build_card_review_graph
from sage_vllm_daily.orchestration.search import build_search_stage
from sage_vllm_daily.runtime.card import CardGraphResources
from sage_vllm_daily.schemas import LoopGuardConfig


class HandoffSource(BatchFunction):
    def __init__(self, handoff):
        super().__init__()
        self.handoff = handoff
        self.done = False

    def execute(self):
        if self.done:
            return StopSignal("handoff-complete")
        self.done = True
        return self.handoff.apply_to()


class HandoffSink(SinkFunction):
    def __init__(self, output, contract):
        super().__init__()
        self.output, self.contract = output, contract

    def execute(self, batch):
        handoff = self.contract.from_batch(batch)
        self.output.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.output.with_suffix(self.output.suffix + ".pending")
        temporary.write_text(handoff.model_dump_json(indent=2) + "\n", encoding="utf-8")
        temporary.replace(self.output)


def run_stage(stage, input_path, output, day, *, annotations_path=None, no_review=False):
    input_path, output = Path(input_path), Path(output)
    if annotations_path is not None and stage not in {"all", "analysis"}:
        raise ValueError("Annotations are only accepted by analysis and all")
    if no_review and stage not in {"all", "review"}:
        raise ValueError("--no-review is only accepted by review and all")
    if stage == "all":
        if annotations_path is None:
            raise ValueError("Offline full graph requires fixture annotations")
        return run_pipeline(
            input_path,
            day,
            output,
            annotations_path=Path(annotations_path),
            synthetic=True,
            no_review=no_review,
        )
    contracts = {
        "search": PreparedInput,
        "analysis": AnalyzedBatch,
        "review": ReviewedBatch,
        "report": ReportBatch,
    }
    if stage not in contracts:
        raise ValueError("Unknown stage")
    if output.exists() or output.with_name(output.name + ".failed").exists():
        raise ValueError("Debug output already exists")
    if stage == "search":
        snapshot = read_snapshot(input_path)
        handoff = PreparedInput(snapshot=snapshot, events=select_events(snapshot.events, day))
    else:
        incoming = {"analysis": PreparedInput, "review": AnalyzedBatch, "report": ReviewedBatch}[
            stage
        ]
        handoff = incoming.model_validate_json(input_path.read_text(encoding="utf-8"))
    if any(event.provenance != "synthetic" for event in handoff.snapshot.events):
        raise ValueError("Offline debugging requires synthetic provenance")
    if handoff.events != select_events(handoff.snapshot.events, day):
        raise ValueError("Stage events do not match selected date")
    annotations = None
    if stage == "analysis":
        if annotations_path is None:
            raise ValueError("Offline analysis requires fixture annotations")
        annotations = json.loads(Path(annotations_path).read_text(encoding="utf-8"))
    guard = LoopGuardConfig(
        max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
    )
    run_id = uuid4().hex
    env, resources = LocalEnvironment("debug-" + run_id), CardGraphResources()
    try:
        stream = (
            build_search_stage(env, handoff.snapshot, day)
            if stage == "search"
            else env.from_batch(HandoffSource, handoff)
        )
        if stage == "analysis":
            stream = build_analysis_stage(
                stream,
                annotations,
                None,
                guard,
                checkpoint_path=output.with_name(output.name + ".failed") / "analysis.json",
            )
        elif stage == "review":
            stream = build_card_review_graph(
                env,
                stream,
                run_id,
                guard,
                demo=True,
                no_review=no_review,
                as_of=daily_window(day)[1] - timedelta(microseconds=1),
                resources=resources,
            )
        elif stage == "report":
            stream = build_report_stage(stream, day, True, guard)
        stream.sink(HandoffSink, output, contracts[stage])
        env.submit(autostop=True)
    finally:
        try:
            resources.close()
        finally:
            env.close()
    if not output.is_file():
        raise RuntimeError("Debug stage finished without a validated handoff")
    return output


def run_node(node, input_path, output, day, *, annotations_path=None):
    """Execute a business-data node directly; feedback runtime messages use fixture cases."""
    from sage_vllm_daily.contracts.stages import RenderedBatch
    from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
    from sage_vllm_daily.operators.report.render import RenderDraft
    from sage_vllm_daily.operators.search.input import SelectDailyEvents

    if node not in {"SelectDailyEvents", "AnalyzeEvents", "RenderDraft"}:
        raise ValueError("This node supports checkout fixture cases only")
    if annotations_path is not None and node != "AnalyzeEvents":
        raise ValueError("Only AnalyzeEvents accepts annotations")
    input_path, output = Path(input_path), Path(output)
    if output.exists() or output.with_name(output.name + ".failed").exists():
        raise ValueError("Debug output already exists")
    if node == "SelectDailyEvents":
        snapshot = read_snapshot(input_path)
        incoming = PreparedInput(snapshot=snapshot, events=select_events(snapshot.events, day))
    else:
        contract = PreparedInput if node == "AnalyzeEvents" else ReviewedBatch
        incoming = contract.model_validate_json(input_path.read_text(encoding="utf-8"))
    if any(event.provenance != "synthetic" for event in incoming.snapshot.events):
        raise ValueError("Offline debugging requires synthetic provenance")
    if incoming.events != select_events(incoming.snapshot.events, day):
        raise ValueError("Node events do not match selected date")
    batch = incoming.apply_to()
    if node == "SelectDailyEvents":
        result = SelectDailyEvents(day, 20).execute(batch)
        output_contract = PreparedInput
    elif node == "AnalyzeEvents":
        if annotations_path is None:
            raise ValueError("Offline analysis requires fixture annotations")
        annotations = json.loads(Path(annotations_path).read_text(encoding="utf-8"))
        guard = LoopGuardConfig(
            max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
        )
        result = AnalyzeEvents(
            annotations,
            None,
            guard,
            checkpoint_path=output.with_name(output.name + ".failed") / "analysis.json",
        ).execute(batch)
        output_contract = AnalyzedBatch
    else:
        result = RenderDraft(day, True).execute(batch)
        output_contract = RenderedBatch
    HandoffSink(output, output_contract).execute(result)
    return output
