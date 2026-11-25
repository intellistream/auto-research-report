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


class GuardAction(MapFunction):
    def __init__(self, controller, audit, max_steps):
        super().__init__()
        self.controller, self.audit, self.max_steps = controller, audit, max_steps

    def execute(self, envelope):
        self.audit.visit(type(self).__name__)
        original = _require_action(envelope.action, self.audit.known_actions)
        action = _require_action(self.controller.guard(original), self.audit.known_actions)
        if action != original:
            self.audit.transition(self.controller, original, action, type(self).__name__)
        if action != COMPLETE and self.audit.steps >= self.max_steps:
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
        self.audit.steps += 1
        next_action = _require_action(self.controller.step(self.action), self.audit.known_actions)
        self.audit.transition(self.controller, self.action, next_action, type(self).__name__)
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


def run_research_graph(controller, terms):
    """Run one controller in SAGE; ``step`` must perform exactly one action.

    The controller already owns its terms and state. ``guard(action)`` may
    redirect an expired phase to a finish action. ``result`` is read only by
    the terminal sink. Exceptions propagate with ``sage_runtime_receipt``.
    """
    results, audit = [], GraphAudit()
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
            "maxSteps": MAX_GRAPH_STEPS,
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
            .map(GuardAction, controller, audit, MAX_GRAPH_STEPS)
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
