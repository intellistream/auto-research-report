"""Native SAGE feedback dispatch for single-step research operations.

Every action is a separate map instance. Only SAGE routes a returned action to
the next node; this module never drives a business loop in Python.
"""

import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from importlib.metadata import version
from time import monotonic
from uuid import uuid4

from sage.foundation import BatchFunction, FilterFunction, MapFunction, SinkFunction
from sage.runtime import LocalEnvironment, StopSignal

from .verification import (
    MAX_DYNAMIC_GRAPH_STEPS as MAX_DYNAMIC_GRAPH_STEPS,
)
from .verification import (
    ProgressReporter as ProgressReporter,
)
from .verification import (
    compute_dynamic_graph_steps as compute_dynamic_graph_steps,
)

GRAPH_VERSION = "sage-research-report-v2.5-venue-feedback-v5"
MAX_GRAPH_STEPS = 160
COMPLETE = "complete"


class UnknownResearchAction(ValueError):
    """The controller returned an action with no configured SAGE branch."""


class ResearchGraphStepLimit(RuntimeError):
    """The graph exhausted its dispatch budget without completing."""


@dataclass(frozen=True, slots=True)
class ActionEnvelope:
    action: str
    terms: tuple[str, ...]


@dataclass
class GraphAudit:
    nodes: list[str] = field(default_factory=list)
    transitions: list[dict] = field(default_factory=list)
    filter_visits: Counter = field(default_factory=Counter)
    steps: int = 0
    known_actions: frozenset[str] = field(default_factory=lambda: KNOWN_ACTIONS)
    reporter: ProgressReporter | None = None
    explicit_max_steps: int | None = None
    cancelled_finishes: set[str] = field(default_factory=set)
    _step_limit: int | None = None
    _observed_max_steps: int | None = None

    def step_limit(self, controller):
        configured = getattr(controller, "max_graph_steps", None)
        if self._step_limit is None:
            self._step_limit = _max_steps(controller, self.explicit_max_steps)
        elif configured is not None and (
            self._observed_max_steps is None or configured > self._observed_max_steps
        ):
            self._step_limit = max(self._step_limit, _max_steps(controller))
        self._observed_max_steps = configured
        return self._step_limit

    def progress(self, controller, stage):
        if self.reporter is not None:
            self.reporter.emit(
                stage=stage,
                graphSteps=self.steps,
                maxGraphSteps=self.step_limit(controller),
                waitingFor=getattr(controller, "waiting_for", "model")
                if stage == "wait_model"
                else None,
            )

    def visit(self, node):
        self.nodes.append(node)

    def transition(self, controller, source, target, node):
        record = {"from": source, "to": target, "node": node}
        snapshot = getattr(controller, "snapshot", None)
        if callable(snapshot):
            state = snapshot()
            if isinstance(state, dict):
                record["state"] = {
                    key: state[key]
                    for key in (
                        "phase",
                        "stage",
                        "supplementRounds",
                        "prRevisionRounds",
                        "readerAttempt",
                        "readSourceIds",
                        "paperSupplementRounds",
                        "paperReadChunks",
                        "deliveryGatePassed",
                        "routeCount",
                    )
                    if key in state
                }
        self.transitions.append(record)


def _require_action(action, known_actions=None):
    if not isinstance(action, str) or action not in (known_actions or KNOWN_ACTIONS):
        raise UnknownResearchAction("Research controller returned an unknown graph action")
    return action


class QueryTermsSource(BatchFunction):
    def __init__(self, terms, audit, initial_action="collect_evidence"):
        super().__init__()
        self.envelope = ActionEnvelope(
            _require_action(initial_action, audit.known_actions), tuple(terms)
        )
        self.audit = audit
        self.emitted = False

    def execute(self):
        if self.emitted:
            return StopSignal("Research request dispatched")
        self.emitted = True
        self.audit.visit(type(self).__name__)
        return self.envelope


def _max_steps(controller, explicit=None):
    limit = explicit if explicit is not None else getattr(controller, "max_graph_steps", None)
    limit = MAX_GRAPH_STEPS if limit is None else limit
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("Research graph step limit must be a positive integer")
    return min(MAX_DYNAMIC_GRAPH_STEPS, limit)


def _cancel_finish(controller, action):
    if action.startswith("finish_"):
        return action
    if "paper" in action:
        return "finish_papers"
    if action in {
        "collect_evidence",
        "assess_evidence",
        "plan_supplement",
        "fetch_supplement",
        "draft_pr",
        "review_pr",
        "repair_pr_fields",
        "route_pr",
        "prepare_pr_revision",
        "revise_pr",
    }:
        return "finish_pr"
    if action == "wait_model":
        resume = getattr(controller, "resume_action", None)
        if resume and resume != action:
            return _cancel_finish(controller, resume)
    return "finish_research"


class GuardAction(MapFunction):
    def __init__(self, controller, audit, max_steps=None, cancel_event=None):
        super().__init__()
        self.controller, self.audit = controller, audit
        if audit._step_limit is None:
            audit.explicit_max_steps = max_steps
            audit.step_limit(controller)
        self.cancel_event = cancel_event

    @property
    def max_steps(self):
        return self.audit.step_limit(self.controller)

    def execute(self, envelope):
        self.audit.visit(type(self).__name__)
        original = _require_action(envelope.action, self.audit.known_actions)
        event = self.cancel_event
        if event is None:
            event = getattr(self.controller, "cancel_event", None)
        cancelled = event is not None and event.is_set()
        if cancelled and original != COMPLETE:
            action = _cancel_finish(self.controller, original)
            if action in self.audit.cancelled_finishes:
                action = COMPLETE
            else:
                self.audit.cancelled_finishes.add(action)
                abort = getattr(self.controller, "abort", None)
                if not callable(abort):
                    owner = getattr(
                        self.controller,
                        {
                            "finish_papers": "paper",
                            "finish_pr": "pr",
                            "finish_research": "reader",
                        }[action],
                        None,
                    ) or getattr(self.controller, "session", None)
                    abort = getattr(owner, "abort", None)
                if callable(abort):
                    abort("cancelled")
        else:
            action = _require_action(self.controller.guard(original), self.audit.known_actions)
        if action != original:
            self.audit.transition(self.controller, original, action, type(self).__name__)
        if action != COMPLETE and not cancelled and self.audit.steps >= self.max_steps:
            raise ResearchGraphStepLimit("Research graph exceeded its action dispatch limit")
        return replace(envelope, action=action)


class SelectAction(FilterFunction):
    def __init__(self, action, audit):
        super().__init__()
        self.action, self.audit = action, audit

    def execute(self, envelope):
        self.audit.filter_visits["Select_" + self.action] += 1
        # A sibling map may mutate the controller before other filters run;
        # the immutable packet must never match a second action as a result.
        return envelope.action == self.action


class ResearchAction(MapFunction):
    action = None

    def __init__(self, controller, audit):
        super().__init__()
        self.controller, self.audit = controller, audit

    def execute(self, envelope):
        self.audit.visit(type(self).__name__)
        self.audit.progress(self.controller, self.action)
        self.audit.steps += 1
        next_action = self.action
        try:
            next_action = _require_action(
                self.controller.step(self.action), self.audit.known_actions
            )
            self.audit.transition(self.controller, self.action, next_action, type(self).__name__)
        finally:
            self.audit.progress(self.controller, next_action)
        return replace(envelope, action=next_action)


class CollectEvidence(ResearchAction):
    action = "collect_evidence"


class AssessEvidence(ResearchAction):
    action = "assess_evidence"


class PlanSupplement(ResearchAction):
    action = "plan_supplement"


class FetchSupplement(ResearchAction):
    action = "fetch_supplement"


class DraftPR(ResearchAction):
    action = "draft_pr"


class ReviewPR(ResearchAction):
    action = "review_pr"


class RepairPRFields(ResearchAction):
    action = "repair_pr_fields"


class RoutePR(ResearchAction):
    action = "route_pr"


class PreparePRRevision(ResearchAction):
    action = "prepare_pr_revision"


class RevisePR(ResearchAction):
    action = "revise_pr"


class FinishPR(ResearchAction):
    action = "finish_pr"


class PrepareResearch(ResearchAction):
    action = "prepare_research"


class DraftResearch(ResearchAction):
    action = "draft_research"


class PolishResearch(ResearchAction):
    action = "polish_research"


class ReviewResearch(ResearchAction):
    action = "review_research"


class RouteResearch(ResearchAction):
    action = "route_research"


class ReviseResearch(ResearchAction):
    action = "revise_research"


class FinishResearch(ResearchAction):
    action = "finish_research"


class WaitModel(ResearchAction):
    action = "wait_model"


class PlanPaperSearch(ResearchAction):
    action = "plan_paper_search"


class SearchRecentPapers(ResearchAction):
    action = "search_recent_papers"


class SearchAcceptedVenuePapers(ResearchAction):
    action = "search_accepted_venue_papers"


class SearchBackgroundPapers(ResearchAction):
    action = "search_background_papers"


class TriagePapers(ResearchAction):
    action = "triage_papers"


class AssessPaperCoverage(ResearchAction):
    action = "assess_paper_coverage"


class PlanPaperSupplement(ResearchAction):
    action = "plan_paper_supplement"


class FetchPaperSupplement(ResearchAction):
    action = "fetch_paper_supplement"


class SelectPaperFullTexts(ResearchAction):
    action = "select_paper_full_texts"


class FetchPaperFullText(ResearchAction):
    action = "fetch_paper_full_text"


class AssemblePaperCard(ResearchAction):
    action = "assemble_paper_card"


class ReviewPaperCard(ResearchAction):
    action = "review_paper_card"


class RoutePaperCard(ResearchAction):
    action = "route_paper_card"


class RevisePaperCard(ResearchAction):
    action = "revise_paper_card"


class FinishPapers(ResearchAction):
    action = "finish_papers"


ACTION_NODES = (
    CollectEvidence,
    AssessEvidence,
    PlanSupplement,
    FetchSupplement,
    DraftPR,
    RepairPRFields,
    ReviewPR,
    RoutePR,
    PreparePRRevision,
    RevisePR,
    FinishPR,
    PrepareResearch,
    DraftResearch,
    PolishResearch,
    ReviewResearch,
    RouteResearch,
    ReviseResearch,
    FinishResearch,
    WaitModel,
    PlanPaperSearch,
    SearchRecentPapers,
    SearchAcceptedVenuePapers,
    SearchBackgroundPapers,
    TriagePapers,
    AssessPaperCoverage,
    PlanPaperSupplement,
    FetchPaperSupplement,
    SelectPaperFullTexts,
    FetchPaperFullText,
    AssemblePaperCard,
    ReviewPaperCard,
    RoutePaperCard,
    RevisePaperCard,
    FinishPapers,
)
KNOWN_ACTIONS = frozenset(node.action for node in ACTION_NODES) | {COMPLETE}


def _action_nodes(controller):
    """Opt-in compatibility branches are local to this run, never global state."""
    nodes = list(ACTION_NODES)
    seen = {node.action for node in nodes} | {COMPLETE}
    extras = getattr(controller, "extra_actions", ()) or ()
    if isinstance(extras, (str, bytes)):
        raise UnknownResearchAction("Compatibility actions must be a collection of nodes or names")
    if isinstance(extras, Mapping):
        entries = extras.items()
    else:
        entries = (
            (item if isinstance(item, str) else getattr(item, "action", None), item)
            for item in extras
        )
    for action, node in entries:
        if (
            not isinstance(action, str)
            or not re.fullmatch(r"[a-z][a-z0-9_]*", action)
            or action in seen
        ):
            raise UnknownResearchAction("Invalid or duplicate compatibility action")
        if isinstance(node, str) and node == action:
            node = type(
                "Compat" + "".join(part.title() for part in action.split("_")),
                (ResearchAction,),
                {"action": action},
            )
        if (
            not isinstance(node, type)
            or not issubclass(node, ResearchAction)
            or node.action != action
        ):
            raise UnknownResearchAction("Compatibility action must bind a ResearchAction node")
        if any(existing.__name__ == node.__name__ for existing in nodes):
            raise UnknownResearchAction("Duplicate compatibility node name")
        seen.add(action)
        nodes.append(node)
    return tuple(nodes)


class FeedbackTransition(MapFunction):
    def __init__(self, audit):
        super().__init__()
        self.audit = audit

    def execute(self, envelope):
        self.audit.visit(type(self).__name__)
        return envelope


class CaptureResearch(SinkFunction):
    def __init__(self, controller, results, audit):
        super().__init__()
        self.controller, self.results, self.audit = controller, results, audit

    def execute(self, envelope):
        self.audit.visit(type(self).__name__)
        self.results.append(self.controller.result)


def _topology(env, future, feedback):
    """Inspect configured transformations after SAGE resolves its future edge."""
    return {
        "nodes": [
            {
                "id": node.basename,
                "operator": type(node).__name__,
                "function": node.function_class.__name__,
                **(
                    {"action": node.function_class.action}
                    if issubclass(node.function_class, ResearchAction)
                    else {}
                ),
            }
            for node in env.pipeline
        ],
        "edges": [
            {"from": upstream.basename, "to": node.basename}
            for node in env.pipeline
            for upstream in node.upstreams
        ],
        "futureBinding": {
            "future": future.transformation.future_name,
            "from": feedback.transformation.basename,
            "to": "GuardAction",
        },
    }


def run_research_graph(
    controller,
    terms,
    *,
    max_steps=None,
    progress=None,
    on_progress=None,
    cancel_event=None,
):
    """Run one controller in SAGE; ``step`` must perform exactly one action.

    The controller already owns its terms and state. ``guard(action)`` may
    redirect an expired phase to a finish action. ``result`` is read only by
    the terminal sink. Exceptions propagate with ``sage_runtime_receipt``.
    """
    results, audit = [], GraphAudit()
    audit.explicit_max_steps = max_steps
    audit.step_limit(controller)
    reporter = getattr(controller, "progress_reporter", None)
    if reporter is None:
        reporter = ProgressReporter()
    reporter.attach(
        progress=progress,
        on_progress=on_progress,
        max_graph_steps=_max_steps(controller, max_steps),
        budget_seconds=getattr(getattr(controller, "deadline", None), "seconds", None),
        hard_limit_seconds=getattr(
            getattr(controller, "deadline", None), "hard_limit_seconds", None
        ),
    )
    audit.reporter = reporter
    started = monotonic()
    env = LocalEnvironment(f"topic-research-{uuid4().hex[:12]}")
    topology = {}

    def receipt(status):
        return {
            "engine": "sage-local",
            "version": version("isage"),
            "status": status,
            "graphVersion": GRAPH_VERSION,
            "nativeFeedback": True,
            "topology": topology,
            "nodes": list(audit.nodes),
            "visits": dict(Counter(audit.nodes)),
            "filterVisits": dict(audit.filter_visits),
            "transitions": list(audit.transitions),
            "steps": audit.steps,
            "maxSteps": audit.step_limit(controller),
            "elapsedSeconds": round(monotonic() - started, 3),
        }

    try:
        action_nodes = _action_nodes(controller)
        audit.known_actions = frozenset(node.action for node in action_nodes) | {COMPLETE}
        future = env.from_future("research_feedback")
        dispatch = (
            env.from_batch(
                QueryTermsSource,
                terms,
                audit,
                getattr(controller, "initial_action", "collect_evidence"),
            )
            .connect(future)
            .map(GuardAction, controller, audit, max_steps, cancel_event)
        )
        dispatch.filter(SelectAction, COMPLETE, audit, name="Select_complete").sink(
            CaptureResearch, controller, results, audit
        )
        branches = [
            dispatch.filter(SelectAction, node.action, audit, name="Select_" + node.action).map(
                node, controller, audit
            )
            for node in action_nodes
        ]
        merged = branches[0]
        for branch in branches[1:]:
            merged = merged.connect(branch)
        feedback = merged.map(FeedbackTransition, audit)
        feedback.fill_future(future)
        topology = _topology(env, future, feedback)
        env.submit(autostop=True)
        if len(results) != 1:
            raise RuntimeError("SAGE research graph did not complete exactly one request")
        return results[0], receipt("completed")
    except Exception as error:
        error.sage_runtime_receipt = receipt("failed")
        raise
    finally:
        env.close()
