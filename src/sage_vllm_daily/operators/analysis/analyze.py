"""Initial analysis with cumulative active budgets and durable failure results."""

import hashlib
import json
from dataclasses import asdict, is_dataclass
from pathlib import Path

from pydantic import ValidationError
from sage.foundation import MapFunction

from sage_vllm_daily.agents import Budget, BudgetExceeded, HarnessError
from sage_vllm_daily.agents import research as research_module
from sage_vllm_daily.agents.harness import safe_validation_details
from sage_vllm_daily.agents.research import ResearchAgent
from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.contracts.stages import (
    AnalysisCheckpoint,
    AnalysisFailure,
    AnalysisReceipt,
    AnalysisUsage,
    AnalyzedBatch,
    PreparedInput,
)
from sage_vllm_daily.runtime.card import GraphTrace
from sage_vllm_daily.schemas import Analysis, EvidenceCard, EvidenceItem, PullRequestSubject

ANALYSIS_POLICY_VERSION = "initial-analysis-v5"


def _digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _public_config(value):
    if value is None:
        return None
    if is_dataclass(value):
        return asdict(value)
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return {"type": f"{type(value).__module__}.{type(value).__qualname__}"}


def analysis_policy_fingerprint(annotations, config, guard, agent_factory) -> str:
    """Hash every declared input that can change an initial analysis result."""
    factory = agent_factory or ResearchAgent
    payload = {
        "policy_version": ANALYSIS_POLICY_VERSION,
        "mode": "fixture" if annotations is not None else "model",
        "annotations": annotations,
        "config": _public_config(config),
        "guard": _public_config(guard),
        "agent_factory": f"{factory.__module__}.{factory.__qualname__}",
        "research_prompt_sha256": _digest(research_module.SYSTEM_PROMPT),
        "paper_prompt_sha256": _digest(research_module.PAPER_PROMPT),
        "numeric_repair_prompt_sha256": _digest(
            getattr(research_module, "INITIAL_NUMERIC_REPAIR_PROMPT", None)
        ),
        "analysis_schema_sha256": _digest(Analysis.model_json_schema()),
    }
    return _digest(payload)


def analysis_input_digest(event, evidence, screening, *, body_fallback) -> str:
    """Hash the actual model-visible material and non-evidentiary routing context."""
    return _digest(
        {
            "event": event.model_dump(mode="json", exclude={"body", "abstract"}),
            "body_fallback": (
                getattr(event, "body", getattr(event, "abstract", None))
                if body_fallback and not evidence
                else None
            ),
            "evidence": [item.model_dump(mode="json") for item in evidence],
            "screening": screening.model_dump(mode="json") if screening is not None else None,
        }
    )


def _same_pr_with_rebound_responses(previous, current):
    """Collection-local response IDs may move while the full PR input stays the same."""
    if not isinstance(previous, PullRequestSubject) or not isinstance(current, PullRequestSubject):
        return False
    exclude = {"activity_events": {"__all__": {"response_id"}}}
    return previous.model_dump(exclude=exclude) == current.model_dump(exclude=exclude)


def _usage(budget) -> AnalysisUsage:
    return AnalysisUsage(**(budget.used if budget is not None else {}))


def _retryable(error) -> bool:
    return isinstance(error, (BudgetExceeded, HarnessError, TimeoutError))


def _write_checkpoint(path, checkpoint, *, indent=None):
    temporary = path.with_suffix(path.suffix + ".pending")
    temporary.write_text(checkpoint.model_dump_json(indent=indent) + "\n", encoding="utf-8")
    temporary.replace(path)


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
        progress_path=None,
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
        self.analysis_fingerprint = analysis_policy_fingerprint(
            annotations, config, guard, agent_factory
        )
        self.continue_analysis_failures = continue_analysis_failures
        self.checkpoint_path = checkpoint_path
        self.progress_path = Path(progress_path) if progress_path is not None else None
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
            if self.reuse_checkpoint.analysis_fingerprint is None:
                raise ValueError("Analysis checkpoint lacks a reusable policy fingerprint")
            if self.reuse_checkpoint.analysis_fingerprint != self.analysis_fingerprint:
                raise ValueError("Analysis checkpoint policy, model, prompt or parameters changed")
        if checkpoint_path is not None:
            path = Path(checkpoint_path)
            if path.exists() or path.with_name("manifest.json").exists():
                raise ValueError("Failure checkpoint destination already exists")
        self.agent_factory = agent_factory or ResearchAgent
        self.budget_factory = budget_factory or Budget.from_config

    def execute(self, batch):
        prepared = PreparedInput.from_batch(batch) if "snapshot" in batch else None
        reused = {}
        prior_receipts = {}
        if self.reuse_checkpoint is not None:
            retained = PreparedInput.model_validate(
                self.reuse_checkpoint.model_dump(include=set(PreparedInput.model_fields))
            )
            prior_receipts = {
                receipt.event_id: receipt for receipt in self.reuse_checkpoint.analysis_receipts
            }
            if prepared != retained and (
                prepared is None
                or not prior_receipts
                or prepared.body_semantics != retained.body_semantics
                or prepared.evidence_as_of != retained.evidence_as_of
            ):
                raise ValueError(
                    "Analysis checkpoint input differs from current prepared materials"
                )
            reused = {card.card_id: card for card in self.reuse_checkpoint.cards}
        # Internal index only: the handoff stays a flat, serializable list.
        evidence = prepared.evidence_index() if prepared else {}
        screening = prepared.screening_index() if prepared else {}
        # A handoff that flattened several materials into event.body must not have
        # that digest re-labelled as the original PR body.
        body_fallback = prepared is None or prepared.body_semantics == "single_material"
        cards, failures, receipts = [], [], []
        batch["trace"], batch["budgets"] = GraphTrace(), {}
        inputs = prepared.analysis_inputs() if prepared else batch["events"]
        progress = self.progress_path if prepared else None
        if progress is not None:
            progress.parent.mkdir(parents=True, exist_ok=False)
            prepared_fields = prepared.model_dump()

            def save_progress(status):
                _write_checkpoint(
                    progress,
                    AnalysisCheckpoint(
                        **prepared_fields,
                        status=status,
                        cards=cards,
                        failures=failures,
                        analysis_fingerprint=self.analysis_fingerprint,
                        analysis_receipts=receipts,
                    ),
                )

            save_progress("running")
        for event in inputs:
            assignment = None
            budget = None
            decision = screening.get(event.event_id)
            initial_items = evidence.get(event.event_id, ())
            input_sha256 = analysis_input_digest(
                event, initial_items, decision, body_fallback=body_fallback
            )
            previous = reused.get(event.event_id)
            prior = prior_receipts.get(event.event_id)
            can_reuse = False
            if previous is not None and (
                (not initial_items and body_fallback)
                or previous.evidence_items == list(initial_items)
            ):
                if previous.event == event:
                    can_reuse = prior is None or prior.input_sha256 == input_sha256
                elif prior is not None and _same_pr_with_rebound_responses(previous.event, event):
                    # Recreate the old digest with the current evidence and screening.
                    # A change beyond archive-local response IDs still requires fresh analysis.
                    can_reuse = prior.input_sha256 == analysis_input_digest(
                        previous.event, initial_items, decision, body_fallback=body_fallback
                    )
            try:
                if can_reuse:
                    card = previous.model_copy(
                        deep=True, update={"event": event.model_copy(deep=True)}
                    )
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
                                    fallback_text = getattr(
                                        event, "body", getattr(event, "abstract", "")
                                    )
                                    if (
                                        not section_items
                                        and body_fallback
                                        and fallback_text.strip()
                                    ):
                                        section_items = [
                                            EvidenceItem(
                                                item_id=event.event_id + ":body",
                                                source_type=(
                                                    "arxiv_abstract"
                                                    if hasattr(event, "arxiv_id")
                                                    else "pr_body"
                                                ),
                                                locator=str(event.url),
                                                text=fallback_text,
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
                            analyze_kwargs = {"body_fallback": body_fallback}
                            if decision is not None:
                                analyze_kwargs["screening"] = decision.model_dump(mode="json")
                            card = agent.analyze(
                                event,
                                [item.model_copy(deep=True) for item in initial_items],
                                **analyze_kwargs,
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
                receipts.append(
                    AnalysisReceipt(
                        event_id=event.event_id,
                        status="reused" if can_reuse else "succeeded",
                        input_sha256=input_sha256,
                        analysis_fingerprint=self.analysis_fingerprint,
                        usage=_usage(budget),
                    )
                )
            except Exception as error:
                diagnostic = {}
                if isinstance(error, ValidationError):
                    details = safe_validation_details(error)[:8]
                    for detail in details:
                        detail["loc"] = [
                            part[:80] if isinstance(part, str) else part
                            for part in detail["loc"][:8]
                        ]
                    diagnostic = {
                        "validation_model": error.title[:80],
                        "validation_details": details,
                    }
                batch["trace"].record(
                    kind="analysis",
                    status="failed",
                    card_id=event.event_id,
                    error_type=type(error).__name__,
                    **diagnostic,
                )
                failures.append(
                    AnalysisFailure(
                        event_id=event.event_id,
                        error_type=type(error).__name__,
                        retryable=_retryable(error),
                        report_section=assignment,
                    )
                )
                receipts.append(
                    AnalysisReceipt(
                        event_id=event.event_id,
                        status="failed",
                        input_sha256=input_sha256,
                        analysis_fingerprint=self.analysis_fingerprint,
                        usage=_usage(budget),
                        error_type=type(error).__name__,
                        retryable=_retryable(error),
                    )
                )
            if progress is not None and len(receipts) < len(inputs):
                save_progress("running")
        if progress is not None:
            save_progress("failed" if failures else "complete")
        batch["cards"] = cards
        batch["analysis_fingerprint"] = self.analysis_fingerprint
        batch["analysis_receipts"] = receipts
        if failures:
            checkpoint = (
                AnalysisCheckpoint(
                    **prepared.model_dump(),
                    cards=cards,
                    failures=failures,
                    analysis_fingerprint=self.analysis_fingerprint,
                    analysis_receipts=receipts,
                )
                if prepared
                else {"cards": cards, "failures": failures}
            )
            if self.checkpoint_path is not None and prepared:
                path = Path(self.checkpoint_path)
                path.parent.mkdir(parents=True, exist_ok=True)
                _write_checkpoint(path, checkpoint, indent=2)
                receipt_statuses = {
                    status: sum(receipt.status == status for receipt in receipts)
                    for status in ("succeeded", "reused", "failed")
                }
                manifest = {
                    "status": "failed",
                    "failed_stage": "analysis",
                    "selected_events": len(batch["events"]),
                    "successful_events": len(cards),
                    "failures": [failure.model_dump(mode="json") for failure in failures],
                    "analysis_fingerprint": self.analysis_fingerprint,
                    "analysis_receipts": [receipt.model_dump(mode="json") for receipt in receipts],
                    "analysis_accounting": {
                        "complete": len(receipts) == len(inputs),
                        "inputs": len(inputs),
                        **receipt_statuses,
                        "untracked": len(inputs) - len(receipts),
                    },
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
