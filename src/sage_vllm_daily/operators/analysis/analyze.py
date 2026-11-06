"""Initial analysis with cumulative active budgets and durable failure results."""

import json
from pathlib import Path

from sage.foundation import MapFunction

from sage_vllm_daily.agents import Budget, BudgetExceeded, HarnessError
from sage_vllm_daily.agents.research import ResearchAgent
from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.contracts.stages import (
    AnalysisCheckpoint,
    AnalysisFailure,
    AnalyzedBatch,
    PreparedInput,
)
from sage_vllm_daily.runtime.card import GraphTrace
from sage_vllm_daily.schemas import Analysis, EvidenceCard, EvidenceItem


class InitialAnalysisFailed(RuntimeError):
    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        super().__init__(
            "Initial analysis failed; completed results retained in analysis checkpoint"
        )


class AnalyzeEvents(MapFunction):
    def __init__(
        self,
        annotations,
        config,
        guard,
        *,
        checkpoint_path=None,
        agent_factory=None,
        budget_factory=None,
        continue_analysis_failures=False,
        reuse_checkpoint=None,
    ):
        super().__init__()
        if annotations is None and config is None and agent_factory is None:
            raise ValueError("Initial analysis requires model configuration or fixture annotations")
        if annotations is not None and not isinstance(annotations, dict):
            raise ValueError("Fixture annotations must be an object")
        self.annotations, self.config, self.guard = annotations, config, guard
        self.continue_analysis_failures = continue_analysis_failures
        self.checkpoint_path = checkpoint_path
        self.reuse_checkpoint = None
        if reuse_checkpoint is not None:
            self.reuse_checkpoint = AnalysisCheckpoint.model_validate_json(
                Path(reuse_checkpoint).read_text(encoding="utf-8")
            )
            if any(
                card.final_status != "pending"
                or card.round
                or card.review_history
                or card.report_content is not None
                for card in self.reuse_checkpoint.cards
            ):
                raise ValueError("Only initial pending cards may be reused; not review-loop state")
        if checkpoint_path is not None:
            path = Path(checkpoint_path)
            if path.exists() or path.with_name("manifest.json").exists():
                raise ValueError("Failure checkpoint destination already exists")
        self.agent_factory = agent_factory or ResearchAgent
        self.budget_factory = budget_factory or Budget.from_config

    def execute(self, batch):
        prepared = PreparedInput.from_batch(batch) if "snapshot" in batch else None
        reused = {}
        if self.reuse_checkpoint is not None:
            retained = PreparedInput.model_validate(
                self.reuse_checkpoint.model_dump(include=set(PreparedInput.model_fields))
            )
            if prepared != retained:
                raise ValueError(
                    "Analysis checkpoint input differs from current prepared materials"
                )
            reused = {card.card_id: card for card in self.reuse_checkpoint.cards}
        # Internal index only: the handoff stays a flat, serializable list.
        evidence = prepared.evidence_index() if prepared else {}
        # A handoff that flattened several materials into event.body must not have
        # that digest re-labelled as the original PR body.
        body_fallback = prepared is None or prepared.body_semantics == "single_material"
        cards, failures = [], []
        batch["trace"], batch["budgets"] = GraphTrace(), {}
        inputs = prepared.analysis_inputs() if prepared else batch["events"]
        for event in inputs:
            assignment = None
            try:
                initial_items = evidence.get(event.event_id, ())
                if event.event_id in reused:
                    card = reused[event.event_id].model_copy(deep=True)
                    batch["trace"].record(kind="analysis", status="reused", card_id=card.card_id)
                elif self.annotations is not None:
                    annotation = dict(self.annotations[event.event_id])
                    assignment = annotation.pop("report_section", None)
                    analysis = Analysis.model_validate(annotation)
                    card = EvidenceCard(
                        event=event,
                        analysis=analysis,
                        analysis_source="fixture",
                        evidence_items=[item.model_copy(deep=True) for item in initial_items],
                        report_section=assignment,
                    )
                else:
                    budget = self.budget_factory(event.event_id, self.guard, timing="active")
                    batch["budgets"][event.event_id] = budget
                    with budget.processing():
                        agent = self.agent_factory(self.config, budget=budget, trace=batch["trace"])
                        try:
                            if hasattr(agent, "section_classifier"):
                                try:
                                    section_items = list(initial_items)
                                    if not section_items and body_fallback and event.body.strip():
                                        section_items = [
                                            EvidenceItem(
                                                item_id=event.event_id + ":body",
                                                source_type="pr_body",
                                                locator=str(event.url),
                                                text=event.body,
                                                retrieved_at=event.observed_at,
                                                retrieved_round=0,
                                            )
                                        ]
                                    assignment = agent.section_classifier().propose(
                                        event, section_items, round=0
                                    )
                                except (BudgetExceeded, HarnessError, ValueError):
                                    assignment = ReportSectionAssignment(
                                        section_id=None,
                                        status="needs_review",
                                        reason="独立栏目提取未完成，保留待定向复核。",
                                    )
                                    batch["trace"].record(
                                        kind="section",
                                        status="proposal_failed",
                                        card_id=event.event_id,
                                        round=0,
                                    )
                            card = agent.analyze(
                                event,
                                [item.model_copy(deep=True) for item in initial_items],
                                body_fallback=body_fallback,
                            )
                            if assignment is not None:
                                card.report_section = assignment
                            budget.check()
                        finally:
                            close = getattr(agent, "close", None)
                            if close:
                                close()
                card = EvidenceCard.model_validate(card.model_dump())
                if card.event != event or card.card_id != event.event_id:
                    raise ValueError("Analysis result belongs to another event")
                if prepared and (initial_items or not body_fallback):
                    if card.evidence_items != list(initial_items):
                        raise ValueError("Analysis changed the handed-off initial evidence")
                cards.append(card)
            except Exception as error:
                batch["trace"].record(
                    kind="analysis",
                    status="failed",
                    card_id=event.event_id,
                    error_type=type(error).__name__,
                )
                failures.append(
                    AnalysisFailure(
                        event_id=event.event_id,
                        error_type=type(error).__name__,
                        report_section=assignment,
                    )
                )
        batch["cards"] = cards
        if failures:
            checkpoint = (
                AnalysisCheckpoint(**prepared.model_dump(), cards=cards, failures=failures)
                if prepared
                else {"cards": cards, "failures": failures}
            )
            if self.checkpoint_path is not None and prepared:
                path = Path(self.checkpoint_path)
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_suffix(path.suffix + ".pending")
                temporary.write_text(checkpoint.model_dump_json(indent=2) + "\n", encoding="utf-8")
                temporary.replace(path)
                manifest = {
                    "status": "failed",
                    "failed_stage": "analysis",
                    "selected_events": len(batch["events"]),
                    "successful_events": len(cards),
                    "failures": [failure.model_dump(mode="json") for failure in failures],
                    "checkpoint": path.name,
                }
                path.with_name("manifest.json").write_text(
                    json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
                )
                batch["trace"].write_jsonl(path.with_suffix(".trace.jsonl"))
            if not self.continue_analysis_failures:
                raise InitialAnalysisFailed(checkpoint)
        batch["analysis_failures"] = failures
        if prepared:
            AnalyzedBatch.from_batch(batch).apply_to(batch)
        return batch
