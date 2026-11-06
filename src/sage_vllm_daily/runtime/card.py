from dataclasses import dataclass, field
from typing import Literal

from sage.foundation import MapFunction

from sage_vllm_daily.agents import Budget, Trace
from sage_vllm_daily.review.loop import (
    Card,
    _clean_review_input,
    _error_reason,
    _finalize_round,
)
from sage_vllm_daily.schemas import (
    ReviewVerdict,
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
    status: Literal["in_loop", "passed", "escalated"] = "in_loop"
    record: dict | None = None
    review_log: list[dict] = field(default_factory=list)
    review_disabled: bool = False


def is_terminal(message):
    return (
        isinstance(message, EmptyBatch)
        or message.review_disabled
        or message.status in {"passed", "escalated"}
    )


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
    def __init__(
        self,
        guard,
        demo=False,
        config=None,
        as_of=None,
        resources=None,
        agent=None,
        profile=None,
        *,
        targeted_rework=False,
    ):
        super().__init__()
        self.guard, self.demo, self.config, self.as_of = guard, demo, config, as_of
        self.injected_agent = agent
        self.profile = profile
        self.targeted_rework = targeted_rework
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
            with message.budget.processing():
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
