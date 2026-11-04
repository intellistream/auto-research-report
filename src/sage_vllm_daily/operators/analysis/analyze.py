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
from sage_vllm_daily.schemas import Analysis, EvidenceCard, EvidenceItem, RawEvent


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
        cards, failures = [], []
        batch["trace"], batch["budgets"] = GraphTrace(), {}
        inputs = prepared.analysis_inputs() if prepared else batch["events"]
        for event in inputs:
            identity = event.event_id
            # Filled by the card builder as soon as a section is proposed, so a
            # failure raised afterwards still records the classification it had.
            attempt = {"report_section": None}
            try:
                card = self._event_card(batch, event, evidence, body_fallback, attempt)
                if card.card_id != identity:
                    raise ValueError("Analysis result belongs to another analysis identity")
                cards.append(card)
            except Exception as error:
                failures.append(
                    AnalysisFailure(
                        event_id=identity,
                        error_type=type(error).__name__,
                        report_section=attempt["report_section"],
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
                    # Events and analyses are different counts once a pull request's
                    # activity is grouped into one subject; naming both keeps the
                    # manifest from reading "3 selected, 1 successful" as a silent loss.
                    "selected_events": len(batch["events"]),
                    "selected_analyses": len(inputs),
                    "successful_analyses": len(cards),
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

    def _event_card(self, batch, event, evidence, body_fallback, attempt):
        """One analysis for one event or aggregated source subject.

        `attempt` receives the section assignment as soon as it exists, so a failure
        raised later still records which section was being filled.
        """
        identity = event.event_id
        initial_items = evidence.get(identity, ())
        if self.annotations is not None:
            annotation = dict(self.annotations[identity])
            attempt["report_section"] = annotation.pop("report_section", None)
            card = EvidenceCard(
                event=event,
                analysis=Analysis.model_validate(annotation),
                analysis_source="fixture",
                evidence_items=[item.model_copy(deep=True) for item in initial_items],
                report_section=attempt["report_section"],
            )
        else:
            budget = self.budget_factory(identity, self.guard, timing="active")
            batch["budgets"][identity] = budget
            with budget.processing():
                agent = self.agent_factory(self.config, budget=budget, trace=batch["trace"])
                try:
                    if hasattr(agent, "section_classifier"):
                        try:
                            section_items = list(initial_items)
                            # Only a legacy raw event carries a body that may be
                            # re-used as a section span; subjects quote evidence only.
                            if (
                                not section_items
                                and body_fallback
                                and isinstance(event, RawEvent)
                                and event.body.strip()
                            ):
                                section_items = [
                                    EvidenceItem(
                                        item_id=identity + ":body",
                                        source_type="pr_body",
                                        locator=str(event.url),
                                        text=event.body,
                                        retrieved_at=event.observed_at,
                                        retrieved_round=0,
                                    )
                                ]
                            attempt["report_section"] = agent.section_classifier().propose(
                                event, section_items, round=0
                            )
                        except (BudgetExceeded, HarnessError, ValueError):
                            attempt["report_section"] = ReportSectionAssignment(
                                section_id=None,
                                status="needs_review",
                                reason="独立栏目提取未完成，保留待定向复核。",
                            )
                            batch["trace"].record(
                                kind="section",
                                status="proposal_failed",
                                card_id=identity,
                                round=0,
                            )
                    card = agent.analyze(
                        event,
                        [item.model_copy(deep=True) for item in initial_items],
                        body_fallback=body_fallback,
                    )
                    if attempt["report_section"] is not None:
                        card.report_section = attempt["report_section"]
                    budget.check()
                finally:
                    close = getattr(agent, "close", None)
                    if close:
                        close()
        card = EvidenceCard.model_validate(card.model_dump())
        if card.event != event or card.card_id != identity:
            raise ValueError("Analysis result belongs to another analysis identity")
        if initial_items or not body_fallback:
            if card.evidence_items != list(initial_items):
                raise ValueError("Analysis changed the handed-off initial evidence")
        return card
