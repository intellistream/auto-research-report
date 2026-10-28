"""Local SAGE card feedback graph; all loop state travels with the card.

The run context intentionally uses in-process references. Parallel/distributed
execution and persisted recovery are not supported by this graph yet.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from sage.foundation import FilterFunction, FlatMapFunction, MapFunction

from sage_vllm_daily.agents import Budget, LLMClient, Trace
from sage_vllm_daily.agents.research import ResearchAgent
from sage_vllm_daily.agents.search import SearchAgent
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.review.fakes import demo_agents
from sage_vllm_daily.review.llm_reviewer import LLMReviewer
from sage_vllm_daily.review.loop import (
    Card,
    CompositeReviewer,
    _clean_review_input,
    _error_reason,
    _finalize_round,
    _guard_reason,
    _revise_round,
    _search_round,
)
from sage_vllm_daily.schemas import (
    EvidenceCard,
    EvidenceItem,
    LoopGuardConfig,
    ReviewVerdict,
    card_content_hash,
)


class GraphTrace(Trace):
    """One run trace, including node attribution on nested harness/tool steps."""

    node = "AnalyzeEvents"

    def record(self, **metadata):
        metadata.setdefault("node", self.node)
        return super().record(**metadata)


@dataclass
class CardBatch:
    run_id: str
    batch: dict
    expected_ids: tuple[str, ...]


@dataclass
class EmptyBatch:
    context: CardBatch


@dataclass
class CardMessage:
    run_id: str
    card: Card
    budget: Budget
    context: CardBatch
    round: int = 1
    fingerprint_history: list[frozenset[str]] = field(default_factory=list)
    unchanged: int = 0
    seen_content: set[str] = field(default_factory=set)
    empty_searches: dict[str, int] = field(default_factory=dict)
    verdict: ReviewVerdict | None = None
    status: Literal["in_loop", "passed", "escalated", "not_relevant"] = "in_loop"
    record: dict | None = None
    review_log: list[dict] = field(default_factory=list)
    review_disabled: bool = False


def is_terminal(message):
    return isinstance(message, EmptyBatch) or message.review_disabled or message.status != "in_loop"


class TerminalCards(FilterFunction):
    def execute(self, message):
        return is_terminal(message)


class ReworkCards(FilterFunction):
    def execute(self, message):
        return not is_terminal(message)


def _begin_round(message):
    message.card.round = message.budget.round = message.round
    message.verdict = None
    message.record = {
        "card_id": message.card.card_id,
        "round": message.round,
        "before": _clean_review_input(message.card).model_dump(mode="json"),
        "search_outcomes": [],
        "added_evidence": [],
        "guard": None,
    }


def _finish_round(message, reason=None):
    card = _finalize_round(
        message.card,
        message.verdict,
        message.round,
        message.budget,
        message.record,
        reason,
    )
    message.review_log.append(message.record)
    message.record = None
    message.card, message.verdict = card, card.review_history[-1]
    message.status = "in_loop" if card.final_status == "pending" else card.final_status
    return message


def _fail(message, error, node):
    # Never persist exception text: it may contain model output or credentials.
    reason = _error_reason(error, node)
    if message.record is None:
        _begin_round(message)
    # An invalid reviewer result must not poison the escalation audit itself.
    try:
        return _finish_round(message, reason)
    except (ValueError, TypeError, AttributeError):
        message.verdict = None
        return _finish_round(message, reason)


class ExplodeCards(FlatMapFunction):
    def __init__(self, run_id, guard, demo=False, no_review=False):
        super().__init__()
        self.run_id, self.guard, self.demo, self.no_review = run_id, guard, demo, no_review

    def execute(self, batch):
        batch.setdefault("trace", GraphTrace())
        batch.setdefault("budgets", {})
        batch["review_log"] = []
        ids = tuple(card.card_id for card in batch["cards"])
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate input card_id")
        context = CardBatch(self.run_id, batch, ids)
        if not ids:
            return [EmptyBatch(context)]
        messages = []
        for original in batch["cards"]:
            card = original.model_copy(deep=True)
            relevant = card.analysis.relevant if isinstance(card, EvidenceCard) else card.relevant
            budget = batch["budgets"].get(card.card_id)
            if budget is None:
                budget = Budget.from_config(card.card_id, self.guard)
            message = CardMessage(
                self.run_id, card, budget, context, review_disabled=self.no_review
            )
            messages.append(message)
            if not relevant:
                message.status = "not_relevant"
                continue
            if self.no_review:
                continue
            try:
                if card.final_status != "pending" or card.round or card.review_history:
                    raise ValueError("Review graph requires a fresh pending card")
                if budget.card_id != card.card_id:
                    raise ValueError("Budget belongs to another card")
                budget.max_tokens = min(budget.max_tokens, self.guard.max_tokens_per_card)
                budget.max_tool_calls = min(
                    budget.max_tool_calls, self.guard.max_tool_calls_per_card
                )
                budget.max_seconds = min(budget.max_seconds, self.guard.max_seconds_per_card)
                if isinstance(card, EvidenceCard) and not card.evidence_items:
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
                unique = {}
                for item in card.evidence_items:
                    unique.setdefault(item.locator, item)
                card.evidence_items = list(unique.values())
                if self.demo and isinstance(card, EvidenceCard):
                    message.card = demo_agents(card, budget)[0]
            except Exception as error:
                # Preserve existing history if a caller violates the fresh-card contract.
                message.round = max(card.round, *(v.round for v in card.review_history), 0) + 1
                _fail(message, error, "ExplodeCards")
        return messages


class MergeRework(MapFunction):
    def __init__(self, guard):
        super().__init__()
        self.guard = guard

    def execute(self, message):
        if message.round > self.guard.max_rounds + 1 and not is_terminal(message):
            _begin_round(message)
            _finish_round(message, "guard_bug: feedback exceeded max_rounds + 1")
            message.context.batch["trace"].record(
                node="MergeRework",
                card_id=message.card.card_id,
                round=message.round,
                status="guard_bug",
            )
        return message


class CardGraphResources:
    """SAGE 0.3.2.4 only auto-closes sinks; the caller closes these nodes."""

    def __init__(self):
        self.nodes = []

    def close(self):
        errors = []
        for node in self.nodes:
            try:
                node.close()
            except Exception as error:
                errors.append(error)
        self.nodes.clear()
        if errors:
            raise RuntimeError("Card agent cleanup failed") from errors[0]


class _AgentNode(MapFunction):
    def __init__(self, guard, demo=False, config=None, as_of=None, resources=None, agent=None):
        super().__init__()
        self.guard, self.demo, self.config, self.as_of = guard, demo, config, as_of
        self.injected_agent = agent
        self.agents = {}
        self.connections = {}
        if resources is not None:
            resources.nodes.append(self)

    def close(self):
        owned = [*self.agents.values(), *self.connections.values()]
        self.agents.clear()
        self.connections.clear()
        errors = []
        for item in owned:
            try:
                close = getattr(item, "close", None)
                if close is not None:
                    close()
            except Exception as error:
                errors.append(error)
        if errors:
            raise RuntimeError("Agent resource cleanup failed") from errors[0]

    def execute(self, message):
        if is_terminal(message):
            return message
        trace = message.context.batch["trace"]
        node = type(self).__name__
        previous = getattr(trace, "node", None)
        trace.node = node
        before = message.card.model_copy(deep=True)
        try:
            return self.step(message)
        except Exception as error:
            try:
                type(message.card).model_validate(message.card.model_dump())
            except (ValueError, TypeError, AttributeError):
                message.card = before
                message.card.round = message.round
                if message.record is not None:
                    message.record["added_evidence"] = []
                    message.record["search_outcomes"] = []
            return _fail(message, error, node)
        finally:
            metadata = dict(
                card_id=message.card.card_id,
                round=message.card.round,
                kind="graph_node",
                status=message.status,
            )
            if not isinstance(trace, GraphTrace):
                metadata["node"] = node
            trace.record(**metadata)
            trace.node = previous

    def agent(self, message):
        key = (message.run_id, message.card.card_id)
        if key not in self.agents:
            self.agents[key] = self.injected_agent or self.make_agent(message)
        return self.agents[key]


class _BudgetReviewer:
    def __init__(self, reviewer, budget):
        self.reviewer, self.budget = reviewer, budget

    def review(self, card, round):
        self.budget.round = round
        return self.reviewer.review(card, budget=self.budget)


class ReviewAgentNode(_AgentNode):
    def make_agent(self, message):
        if self.demo:
            return CompositeReviewer()
        if self.config is None:
            raise ValueError("Live review requires model configuration")
        if message.run_id not in self.connections:
            self.connections[message.run_id] = LLMClient(
                self.config, trace=message.context.batch["trace"]
            )
        return CompositeReviewer(
            _BudgetReviewer(
                LLMReviewer(self.connections[message.run_id]),
                message.budget,
            )
        )

    def step(self, message):
        _begin_round(message)
        message.budget.check()
        reviewer = self.agent(message)
        if not isinstance(reviewer, CompositeReviewer):
            reviewer = CompositeReviewer(reviewer)
        verdict = reviewer.review(_clean_review_input(message.card), message.round)
        message.verdict = ReviewVerdict.model_validate(verdict.model_dump())
        message.record["review_verdict"] = message.verdict.model_dump(mode="json")
        message.budget.check()
        fingerprints = frozenset(i.fingerprint for i in message.verdict.issues)
        message.unchanged = (
            message.unchanged + 1
            if message.fingerprint_history and fingerprints == message.fingerprint_history[-1]
            else 1
        )
        message.fingerprint_history.append(fingerprints)
        content = card_content_hash(message.card)
        reason = _guard_reason(
            self.guard,
            message.budget,
            message.verdict,
            message.unchanged,
            content,
            message.seen_content,
            message.round,
            message.empty_searches,
        )
        if reason is not None or message.verdict.decision in {"pass", "escalate"}:
            return _finish_round(message, reason)
        message.seen_content.add(content)
        return message


class SearchAgentNode(_AgentNode):
    def make_agent(self, message):
        if self.demo:
            return demo_agents(message.card, message.budget)[1]
        return SearchAgent(
            self.config,
            budget=message.budget,
            trace=message.context.batch["trace"],
            as_of=self.as_of,
        )

    def step(self, message):
        issues = [issue for issue in message.verdict.issues if issue.target == "search"]
        if issues:
            reason = _search_round(
                message.card,
                issues,
                self.agent(message),
                message.budget,
                message.round,
                message.empty_searches,
                message.record,
            )
            if reason is not None:
                return _finish_round(message, reason)
        return message


class ResearchAgentNode(_AgentNode):
    def make_agent(self, message):
        if self.demo:
            # Build the script from the original pre-search card, as in the reference.
            original = type(message.card).model_validate(
                message.review_log[0]["before"] if message.review_log else message.record["before"]
            )
            return demo_agents(original, message.budget)[2]
        return ResearchAgent(
            self.config, budget=message.budget, trace=message.context.batch["trace"]
        )

    def step(self, message):
        message.card = _revise_round(
            message.card, message.verdict, self.agent(message), message.budget
        )
        message.budget.check()
        _finish_round(message)
        message.round += 1
        return message


class CollectCards(MapFunction):
    def __init__(self):
        super().__init__()
        self.pending = {}
        self.completed = set()

    def execute(self, message):
        context = message.context
        if context.run_id in self.completed:
            raise ValueError("Duplicate terminal message for completed run")
        if not is_terminal(message):
            raise ValueError("CollectCards requires terminal messages")
        state, received = self.pending.setdefault(context.run_id, (context, {}))
        if state is not context:
            raise ValueError("Conflicting run context")
        if isinstance(message, EmptyBatch):
            if context.expected_ids:
                raise ValueError("Nonempty batch received empty marker")
        else:
            key = message.card.card_id
            if key not in context.expected_ids or key in received:
                raise ValueError("Unknown or duplicate terminal card_id")
            received[key] = message
        if len(received) != len(context.expected_ids):
            return None
        batch = context.batch
        batch["cards"] = [received[key].card for key in context.expected_ids]
        batch["review_log"] = [
            record for key in context.expected_ids for record in received[key].review_log
        ]
        self.completed.add(context.run_id)
        del self.pending[context.run_id]
        return batch


def build_card_review_graph(
    env,
    batches,
    run_id: str,
    guard: LoopGuardConfig,
    *,
    demo=False,
    no_review=False,
    config: ModelConfig | None = None,
    as_of: datetime | None = None,
    resources: CardGraphResources,
):
    """Return a batch stream with the same contract consumed by RenderDraft."""
    future = env.from_future("card_rework")
    cards = batches.flatmap(ExplodeCards, run_id, guard, demo, no_review)
    merged = cards.filter(ReworkCards).connect(future).map(MergeRework, guard)
    reviewed = merged.map(ReviewAgentNode, guard, demo, config, as_of, resources)
    terminal = reviewed.filter(TerminalCards)
    (
        reviewed.filter(ReworkCards)
        .map(SearchAgentNode, guard, demo, config, as_of, resources)
        .map(ResearchAgentNode, guard, demo, config, as_of, resources)
        .fill_future(future)
    )
    return terminal.connect(cards.filter(TerminalCards)).map(CollectCards)
