"""A real SAGE LocalEnvironment graph, including a bounded batch and output sink."""

import hashlib
import json
from collections import Counter
from datetime import date, datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

from sage.foundation import BatchFunction, MapFunction, SinkFunction
from sage.runtime import LocalEnvironment, StopSignal

from sage_vllm_daily.agents import Budget, LLMClient, Trace
from sage_vllm_daily.agents.research import ResearchAgent
from sage_vllm_daily.agents.search import SearchAgent
from sage_vllm_daily.collectors.snapshot import (
    REPORT_TZ,
    daily_window,
    read_snapshot,
    select_events,
)
from sage_vllm_daily.config import ModelConfig, personal_api_key
from sage_vllm_daily.reporting import ReportProfile, compose_report, render_structured_report
from sage_vllm_daily.review.fakes import demo_agents
from sage_vllm_daily.review.llm_reviewer import LLMReviewer
from sage_vllm_daily.review.loop import CompositeReviewer, run_review_loop
from sage_vllm_daily.review.report_loop import (
    ReportComposer,
    ReportReviewer,
    run_report_review_loop,
)
from sage_vllm_daily.schemas import Analysis, EvidenceCard, EvidenceItem, LoopGuardConfig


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
    def __init__(
        self, annotations: dict | None, config: ModelConfig | None, guard: LoopGuardConfig
    ):
        super().__init__()
        self.annotations = annotations
        self.config = config
        self.guard = guard

    def execute(self, batch):
        cards = []
        batch["trace"] = Trace()
        batch["budgets"] = {}
        for event in batch["events"]:
            if self.annotations is not None:
                analysis = Analysis.model_validate(self.annotations[event.event_id])
                cards.append(
                    EvidenceCard(event=event, analysis=analysis, analysis_source="fixture")
                )
            else:
                budget = Budget.from_config(event.event_id, self.guard)
                batch["budgets"][event.event_id] = budget
                cards.append(
                    ResearchAgent(self.config, budget=budget, trace=batch["trace"]).analyze(event)
                )
        batch["cards"] = cards
        return batch


class _BudgetReviewer:
    """Adapt T7's keyword budget API to T6's review(card, round) protocol."""

    def __init__(self, reviewer: LLMReviewer, budget: Budget):
        self.reviewer, self.budget = reviewer, budget

    def review(self, card, round):
        self.budget.round = round
        return self.reviewer.review(card, budget=self.budget)


class ReviewLoopOperator(MapFunction):
    def __init__(
        self,
        guard: LoopGuardConfig,
        demo: bool = False,
        no_review: bool = False,
        config: ModelConfig | None = None,
        as_of: datetime | None = None,
    ):
        super().__init__()
        self.guard, self.demo, self.no_review = guard, demo, no_review
        self.config, self.as_of = config, as_of

    def execute(self, batch):
        batch["review_log"] = []
        trace = batch.setdefault("trace", Trace())
        if self.no_review:
            return batch
        for index, card in enumerate(batch["cards"]):
            if not card.analysis.relevant:
                continue
            # Make the existing original body visible to T2; do not invent evidence.
            card = card.model_copy(deep=True)
            if not card.evidence_items:
                card.evidence_items.append(
                    EvidenceItem(
                        item_id=f"{card.card_id}:body",
                        source_type="pr_body",
                        locator=str(card.event.url) + "#body",
                        text=card.event.body,
                        retrieved_at=card.event.observed_at,
                        retrieved_round=0,
                    )
                )
            budget = batch.get("budgets", {}).get(card.card_id)
            if budget is None:
                budget = Budget.from_config(card.card_id, self.guard)
            if self.demo:
                card, searcher, researcher = demo_agents(card, budget)
                batch["cards"][index] = run_review_loop(
                    card,
                    CompositeReviewer(),
                    searcher,
                    researcher,
                    self.guard,
                    budget,
                    review_log=batch["review_log"],
                )
            else:
                if self.config is None:
                    raise ValueError("Live review requires model configuration")
                with (
                    LLMClient(self.config, trace=trace) as connection,
                    SearchAgent(
                        self.config, budget=budget, trace=trace, as_of=self.as_of
                    ) as searcher,
                ):
                    reviewer = CompositeReviewer(_BudgetReviewer(LLMReviewer(connection), budget))
                    researcher = ResearchAgent(self.config, budget=budget, trace=trace)
                    batch["cards"][index] = run_review_loop(
                        card,
                        reviewer,
                        searcher,
                        researcher,
                        self.guard,
                        budget,
                        review_log=batch["review_log"],
                    )
        return batch


class RenderDraft(MapFunction):
    def __init__(self, day: date, synthetic: bool, profile: ReportProfile | None = None):
        super().__init__()
        self.day = day
        self.synthetic = synthetic
        self.profile = profile or ReportProfile()

    def execute(self, batch):
        batch["report_structured"] = compose_report(
            self.day,
            batch["cards"],
            synthetic=self.synthetic,
            collection_complete=batch["snapshot"].collection_complete,
            collection_notes=batch["snapshot"].collection_notes,
            profile=self.profile,
        )
        batch["report"] = render_structured_report(batch["report_structured"])
        return batch


class ReportReviewLoopOperator(MapFunction):
    def __init__(
        self,
        guard: LoopGuardConfig,
        reviewer: ReportReviewer | None = None,
        composer: ReportComposer | None = None,
        profile: ReportProfile | None = None,
    ):
        super().__init__()
        self.guard, self.reviewer, self.composer = guard, reviewer, composer
        self.profile = profile or ReportProfile()

    def execute(self, batch):
        draft = batch["report_structured"]
        reference = compose_report(
            draft.day,
            batch["cards"],
            synthetic=draft.synthetic,
            collection_complete=batch["snapshot"].collection_complete,
            collection_notes=batch["snapshot"].collection_notes,
            profile=self.profile,
        )
        result = run_report_review_loop(
            draft,
            batch["cards"],
            self.guard,
            reviewer=self.reviewer,
            composer=self.composer,
            profile=self.profile,
            reference=reference,
        )
        verdict = result.history[-1]
        batch["report_structured"] = result.report
        batch["report_review"] = result.status
        batch["report_review_issues"] = [issue.model_dump(mode="json") for issue in verdict.issues]
        batch["report_review_reason"] = verdict.escalate_reason
        batch["report_review_log"] = result.review_log
        batch["report"] = render_structured_report(
            result.report,
            escalated=result.status == "escalated",
            issues=verdict.issues,
            escalate_reason=verdict.escalate_reason,
        )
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
        review_log = batch.get("review_log", [])
        (staging / "review_log.jsonl").write_text(
            "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in review_log),
            encoding="utf-8",
        )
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
            "status": "draft_ready",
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
    max_review_rounds: int = 8,
    max_tokens_per_card: int = 16384,
    max_tool_calls_per_card: int = 16,
    max_seconds_per_card: int = 120,
    no_review: bool = False,
    report_reviewer: ReportReviewer | None = None,
    report_composer: ReportComposer | None = None,
    report_profile: ReportProfile | None = None,
) -> Path:
    if max_events < 1:
        raise ValueError("--max-events must be positive")
    guard = LoopGuardConfig(
        max_rounds=max_review_rounds,
        max_tokens_per_card=max_tokens_per_card,
        max_tool_calls_per_card=max_tool_calls_per_card,
        max_seconds_per_card=max_seconds_per_card,
    )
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
        "review_enabled": not no_review,
        "review_mode": "disabled"
        if no_review
        else "rule_only"
        if annotations is not None
        else "rule_and_llm",
        "review_guard": guard.model_dump(),
        "report_review_mode": "rule_and_llm" if report_reviewer is not None else "rule_only",
    }
    env = LocalEnvironment(f"sage-vllm-daily-{run_id}")
    (
        env.from_batch(SnapshotSource, snapshot)
        .map(SelectDailyEvents, day, max_events)
        .map(AnalyzeEvents, annotations, config, guard)
        .map(
            ReviewLoopOperator,
            guard,
            annotations is not None,
            no_review,
            config,
            end - timedelta(microseconds=1),
        )
        .map(RenderDraft, day, synthetic, report_profile)
        .map(ReportReviewLoopOperator, guard, report_reviewer, report_composer, report_profile)
        .sink(SaveRun, destination, metadata)
    )
    try:
        env.submit(autostop=True)
    finally:
        env.close()
    if not (destination / "manifest.json").is_file():
        raise RuntimeError("SAGE finished without a complete output manifest")
    return destination
