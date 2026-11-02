"""Initial analysis with cumulative active budgets and durable failure results."""

import json
from pathlib import Path

from sage.foundation import MapFunction

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.agents.research import ResearchAgent
from sage_vllm_daily.contracts.stages import (
    AnalysisCheckpoint,
    AnalysisFailure,
    AnalyzedBatch,
    PreparedInput,
)
from sage_vllm_daily.runtime.card import GraphTrace
from sage_vllm_daily.schemas import Analysis, AnalysisUnit, EvidenceCard, PaperEvent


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
    ):
        super().__init__()
        if annotations is None and config is None and agent_factory is None:
            raise ValueError("Initial analysis requires model configuration or fixture annotations")
        if annotations is not None and not isinstance(annotations, dict):
            raise ValueError("Fixture annotations must be an object")
        self.annotations, self.config, self.guard = annotations, config, guard
        self.checkpoint_path = checkpoint_path
        if checkpoint_path is not None:
            path = Path(checkpoint_path)
            if path.exists() or path.with_name("manifest.json").exists():
                raise ValueError("Failure checkpoint destination already exists")
        self.agent_factory = agent_factory or ResearchAgent
        self.budget_factory = budget_factory or Budget.from_config

    def execute(self, batch):
        prepared = PreparedInput.from_batch(batch) if "snapshot" in batch else None
        # Internal index only: the handoff stays a flat, serializable list.
        evidence = prepared.evidence_index() if prepared else {}
        # A handoff that flattened several materials into event.body must not have
        # that digest re-labelled as the original PR body.
        body_fallback = prepared is None or prepared.body_semantics == "single_material"
        units = prepared.units if prepared else []
        by_id = {event.event_id: event for event in batch["events"]}
        targets = list(units) if units else list(batch["events"])
        cards, failures = [], []
        batch["trace"], batch["budgets"] = GraphTrace(), {}
        for target in targets:
            unit = target if isinstance(target, AnalysisUnit) else None
            identity = unit.unit_id if unit else target.event_id
            try:
                if unit is not None:
                    card = self._unit_card(batch, unit, by_id, evidence)
                else:
                    card = self._event_card(batch, target, evidence, body_fallback)
                if card.card_id != identity:
                    raise ValueError("Analysis result belongs to another analysis identity")
                cards.append(card)
            except Exception as error:
                failures.append(AnalysisFailure(event_id=identity, error_type=type(error).__name__))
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
            raise InitialAnalysisFailed(checkpoint)
        if prepared:
            AnalyzedBatch.from_batch(batch).apply_to(batch)
        return batch

    def _event_card(self, batch, event, evidence, body_fallback):
        """One analysis for one event: the legacy mapping, unchanged."""
        if isinstance(event, PaperEvent):
            # A paper has no PR body or status, so it is never an event-scoped card.
            # Say so instead of failing later inside the PR prompt.
            raise ValueError("A paper requires an analysis unit, not a single-event card")
        initial_items = evidence.get(event.event_id, ())
        if self.annotations is not None:
            card = EvidenceCard(
                event=event,
                analysis=Analysis.model_validate(self.annotations[event.event_id]),
                analysis_source="fixture",
                evidence_items=[item.model_copy(deep=True) for item in initial_items],
            )
        else:
            budget = self.budget_factory(event.event_id, self.guard, timing="active")
            batch["budgets"][event.event_id] = budget
            with budget.processing():
                agent = self.agent_factory(self.config, budget=budget, trace=batch["trace"])
                try:
                    card = agent.analyze(
                        event,
                        [item.model_copy(deep=True) for item in initial_items],
                        body_fallback=body_fallback,
                    )
                    budget.check()
                finally:
                    close = getattr(agent, "close", None)
                    if close:
                        close()
        card = EvidenceCard.model_validate(card.model_dump())
        if card.event != event or card.card_id != event.event_id:
            raise ValueError("Analysis result belongs to another event")
        if initial_items or not body_fallback:
            if card.evidence_items != list(initial_items):
                raise ValueError("Analysis changed the handed-off initial evidence")
        return card

    def _unit_card(self, batch, unit, events, evidence):
        """One analysis for one source version, carrying every event that selected it."""
        selected = [events[event_id] for event_id in unit.event_ids]
        # The same material can back several events of one pull request; a card holds
        # one copy per material identity, not one per event.
        items = {}
        for event_id in unit.event_ids:
            for item in evidence.get(event_id, ()):
                items.setdefault(item.item_id, item)
        handed = [item.model_copy(deep=True) for item in items.values()]
        if self.annotations is not None:
            analysis, source, model = (
                Analysis.model_validate(self.annotations[unit.unit_id]),
                "fixture",
                None,
            )
        else:
            budget = self.budget_factory(unit.unit_id, self.guard, timing="active")
            batch["budgets"][unit.unit_id] = budget
            with budget.processing():
                agent = self.agent_factory(self.config, budget=budget, trace=batch["trace"])
                try:
                    analysis = agent.analyze_unit(unit, selected, handed)
                    budget.check()
                    source, model = "llm", self.config.model
                finally:
                    close = getattr(agent, "close", None)
                    if close:
                        close()
        card = EvidenceCard(
            unit=unit,
            events=selected,
            analysis=analysis,
            analysis_source=source,
            model=model,
            evidence_items=handed,
        )
        if card.evidence_items != handed:
            raise ValueError("Analysis changed the handed-off initial evidence")
        return card
