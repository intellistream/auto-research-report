"""A real SAGE LocalEnvironment graph, including a bounded batch and output sink."""

import hashlib
import json
from datetime import date, datetime
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

from sage.foundation import BatchFunction, MapFunction, SinkFunction
from sage.runtime import LocalEnvironment, StopSignal

from sage_vllm_daily.analyzers.llm import analyze_event
from sage_vllm_daily.collectors.snapshot import (
    REPORT_TZ,
    daily_window,
    read_snapshot,
    select_events,
)
from sage_vllm_daily.config import ModelConfig, personal_api_key
from sage_vllm_daily.reporting import render_report
from sage_vllm_daily.schemas import Analysis, EvidenceCard


class SnapshotSource(BatchFunction):
    def __init__(self, snapshot):
        super().__init__()
        self.snapshot = snapshot
        self.done = False

    def execute(self):
        if self.done:
            return StopSignal("snapshot-complete")
        self.done = True
        return {"snapshot": self.snapshot}


class SelectDailyEvents(MapFunction):
    def __init__(self, day: date, max_events: int):
        super().__init__()
        self.day = day
        self.max_events = max_events

    def execute(self, batch):
        batch["events"] = select_events(batch["snapshot"].events, self.day)
        if len(batch["events"]) > self.max_events:
            raise ValueError("Event budget exceeded; narrow the snapshot or increase --max-events")
        return batch


class AnalyzeEvents(MapFunction):
    def __init__(self, annotations: dict | None, config: ModelConfig | None):
        super().__init__()
        self.annotations = annotations
        self.config = config

    def execute(self, batch):
        cards = []
        for event in batch["events"]:
            if self.annotations is not None:
                analysis = Analysis.model_validate(self.annotations[event.event_id])
                cards.append(
                    EvidenceCard(event=event, analysis=analysis, analysis_source="fixture")
                )
            else:
                cards.append(analyze_event(event, self.config))
        batch["cards"] = cards
        return batch


class RenderDraft(MapFunction):
    def __init__(self, day: date, synthetic: bool):
        super().__init__()
        self.day = day
        self.synthetic = synthetic

    def execute(self, batch):
        batch["report"] = render_report(self.day, batch["cards"], synthetic=self.synthetic)
        return batch


class SaveRun(SinkFunction):
    def __init__(self, destination: Path, metadata: dict):
        super().__init__()
        self.destination = destination
        self.metadata = metadata

    def execute(self, batch):
        # A unique staging directory prevents a failed run from looking complete.
        staging = self.destination.with_name(self.destination.name + ".pending")
        staging.mkdir(parents=True, exist_ok=False)
        (staging / "events.jsonl").write_text(
            "".join(event.model_dump_json() + "\n" for event in batch["events"]), encoding="utf-8"
        )
        (staging / "cards.jsonl").write_text(
            "".join(card.model_dump_json() + "\n" for card in batch["cards"]), encoding="utf-8"
        )
        (staging / "report.md").write_text(batch["report"], encoding="utf-8")
        manifest = {
            **self.metadata,
            "status": "draft_ready",
            "review_status": "needs_review",
            "events_in_snapshot": len(batch["snapshot"].events),
            "selected_events": len(batch["events"]),
            "relevant_cards": sum(card.analysis.relevant for card in batch["cards"]),
            "collection_notes": batch["snapshot"].collection_notes,
        }
        (staging / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        staging.rename(self.destination)


def run_pipeline(
    snapshot_path: Path,
    day: date,
    output_root: Path,
    *,
    annotations_path: Path | None = None,
    synthetic: bool = False,
    backend: str | None = None,
    max_events: int = 20,
) -> Path:
    if max_events < 1:
        raise ValueError("--max-events must be positive")
    snapshot = read_snapshot(snapshot_path)
    if not snapshot.collection_complete:
        raise ValueError("Snapshot collection is incomplete; no normal draft will be generated")
    expected = "synthetic" if synthetic else "github"
    if any(event.provenance != expected for event in snapshot.events):
        raise ValueError("Snapshot provenance does not match demo/run mode")
    if annotations_path and not synthetic:
        raise ValueError("Fixture annotations are permitted only for synthetic demos")
    annotations = (
        json.loads(annotations_path.read_text(encoding="utf-8")) if annotations_path else None
    )
    config = None
    if annotations is None:
        personal_api_key()  # Fail before submitting the graph; never persist the key.
        config = ModelConfig.from_env(backend)
    start, end = daily_window(day)
    run_id = uuid4().hex[:12]
    mode = "fixture_demo" if annotations is not None else ("llm_demo" if synthetic else "live")
    destination = output_root.resolve() / day.isoformat() / f"{mode}-{run_id}"
    metadata = {
        "run_id": run_id,
        "created_at": datetime.now(REPORT_TZ).isoformat(),
        "report_date": day.isoformat(),
        "timezone": "Asia/Shanghai",
        "window_start": start.isoformat(),
        "window_end_exclusive": end.isoformat(),
        "mode": mode,
        "source_sha256": hashlib.sha256(snapshot_path.read_bytes()).hexdigest(),
        "sage_version": version("isage"),
        "model": config.model if config else None,
        "base_url": config.base_url if config else None,
    }
    env = LocalEnvironment(f"sage-vllm-daily-{run_id}")
    (
        env.from_batch(SnapshotSource, snapshot)
        .map(SelectDailyEvents, day, max_events)
        .map(AnalyzeEvents, annotations, config)
        .map(RenderDraft, day, synthetic)
        .sink(SaveRun, destination, metadata)
    )
    try:
        env.submit(autostop=True)
    finally:
        env.close()
    if not (destination / "manifest.json").is_file():
        raise RuntimeError("SAGE finished without a complete output manifest")
    return destination
