"""Single-step business state for a SAGE-owned research feedback graph."""

from .paper_session import PAPER_ACTIONS
from .pr_session import PRSession
from .reader_session import ReaderSession
from .verification import (
    Deadline,
    ResearchDeadline,
    citation_receipt,
    failure_diagnostic,
    validate_citations,
)

PR_ACTIONS = frozenset(
    {
        "collect_evidence",
        "assess_evidence",
        "plan_supplement",
        "fetch_supplement",
        "draft_pr",
        "repair_pr_fields",
        "review_pr",
        "route_pr",
        "prepare_pr_revision",
        "revise_pr",
        "finish_pr",
    }
)
READER_ACTIONS = frozenset(
    {
        "prepare_reader_attempt",
        "draft_research",
        "read_evidence",
        "validate_research",
        "review_research",
        "route_research",
        "revise_research",
        "finish_research",
        "wait_model",
    }
)


def make_reader_session(query, coverage, sources, model, deadline, *, progress=None):
    """Keep the reader construction seam injectable without changing graph execution."""
    return ReaderSession(query, coverage, sources, model, deadline, progress=progress)


class ResearchController:
    """Each invocation performs one action; only SAGE schedules its successor."""

    def __init__(
        self,
        workflow,
        terms,
        deadline,
        *,
        reader_factory=make_reader_session,
        include_research=True,
        paper_factory=None,
    ):
        self.workflow = workflow
        self.terms = list(terms)
        self.deadline = deadline
        self.reader_factory = reader_factory
        self.include_research = include_research
        self.pr = PRSession(workflow)
        self.reader = None
        self.result = None
        self.research_receipt = {"status": "unavailable"}
        self.last_action = None
        self.next_action = "collect_evidence"
        self.initial_action = "collect_evidence"
        self.paper = paper_factory(workflow, deadline) if paper_factory else None
        if self.paper is not None:
            self.initial_action = self.next_action = "plan_paper_search"
            workflow.pr_only = True

    def guard(self, action):
        if action == "complete":
            return action
        if action in PAPER_ACTIONS and action not in {"route_paper_card", "finish_papers"}:
            if not self.deadline.remaining or not self.paper.deadline.remaining:
                self.paper.abort("deadline")
                return "finish_papers"
        if action in PR_ACTIONS and action != "finish_pr":
            if not self.deadline.remaining or not self.workflow.deadline.remaining:
                self.pr.abort("deadline")
                return "finish_pr"
        if action in READER_ACTIONS and action not in {"route_research", "finish_research"}:
            if not self.deadline.remaining:
                self.reader.abort("deadline")
                return "finish_research"
        return action

    def step(self, action):
        self.last_action = action
        if action in PAPER_ACTIONS:
            next_action = self.paper.step(action)
            if action == "finish_papers":
                # Leave a minute for the final cross-source reader instead of
                # letting PR processing spend the entire remaining workflow.
                self.workflow.deadline = Deadline(
                    max(0.001, min(216, self.deadline.remaining - 60))
                )
                self.workflow.deadline.expires = min(
                    self.workflow.deadline.expires, self.deadline.expires
                )
        elif action == "collect_evidence":
            try:
                self.workflow.collect(self.terms)
                next_action = "assess_evidence"
            except ResearchDeadline:
                self.pr.abort("deadline")
                next_action = "finish_pr"
        elif action in PR_ACTIONS:
            next_action = self.pr.step(action)
            if action == "finish_pr" and not self.include_research:
                self.result = self.pr.result
                next_action = "complete"
        elif action == "prepare_research":
            next_action = self._prepare_research()
        elif action in READER_ACTIONS:
            next_action = self.reader.step(action)
            if action == "finish_research":
                self.research_receipt = self.reader.receipt
                self.result = self._combine(self.pr.result, self.reader.result)
                next_action = "complete"
        else:
            raise ValueError("Unknown research feedback action")
        self.next_action = next_action
        return next_action

    def _prepare_research(self):
        signed = {row["sourceId"] for row in (self.pr.result or {}).get("prProgress", [])}
        sources = [
            source
            for source in self.workflow.evidence
            if not source.get("repository") or source["id"] in signed
        ]
        if self.paper is not None:
            approved = [
                paper
                for paper in self.workflow.papers
                if paper.get("readingCard", {}).get("status") == "approved"
            ]
            sources = list({source["id"]: source for source in [*sources, *approved]}.values())
        try:
            self.reader = self.reader_factory(
                self.workflow.query,
                self.workflow.coverage,
                sources,
                self.workflow.model,
                self.deadline,
                progress=self.workflow.progress,
            )
        except ValueError as error:
            self.research_receipt = {
                "status": "unavailable",
                "diagnostics": [failure_diagnostic(error, "prepare_research")],
            }
            self.result = self.pr.result
            return "complete"
        if not self.deadline.remaining:
            self.reader.abort("deadline")
            return "finish_research"
        return "prepare_reader_attempt"

    def _combine(self, candidate, overview):
        if not overview:
            return candidate
        # Imported after query initialization; its public entry point constructs
        # this controller lazily, avoiding a module-import cycle.
        from .query import Synthesis, _evidence_excerpts

        result = dict(candidate) if candidate is not None else Synthesis().model_dump()
        result.update(overview)
        bindings = {row["id"]: row for row in result.get("references", [])}
        used_ids = set(self.research_receipt.get("readSourceIds", []))
        for source in self.workflow.evidence:
            if source["id"] in used_ids:
                bindings[source["id"]] = {
                    key: source[key] for key in ("id", "title", "url", "evidenceLevel")
                }
        result["references"] = list(bindings.values())
        validate_citations(result, _evidence_excerpts(self.workflow.evidence))
        self.workflow.publication_check = citation_receipt(result)
        return result

    def snapshot(self):
        receipt = self.reader.receipt if self.reader is not None else {}
        return {
            "phase": self.last_action,
            "nextAction": self.next_action,
            "stage": self.workflow.stage,
            "supplementRounds": len(self.workflow.rounds),
            "prRevisionRounds": self.workflow.revision_rounds,
            "readerAttempt": len(receipt.get("attempts", [])),
            "readSourceIds": list(receipt.get("readSourceIds", [])),
            "paperSupplementRounds": len(self.paper.coverage["supplementRounds"])
            if self.paper
            else 0,
            "paperReadChunks": len(self.paper.review_receipt["readChunks"]) if self.paper else 0,
        }


class ReaderController:
    """Run the reader-only compatibility entry point on the same SAGE graph."""

    initial_action = "prepare_reader_attempt"

    def __init__(self, session, deadline):
        self.session = session
        self.deadline = deadline
        self.result = {}
        self.last_action = None

    def guard(self, action):
        if (
            action not in {"complete", "route_research", "finish_research"}
            and not self.deadline.remaining
        ):
            self.session.abort("deadline")
            return "finish_research"
        return action

    def step(self, action):
        self.last_action = action
        next_action = self.session.step(action)
        if action == "finish_research":
            self.result = self.session.result
            return "complete"
        return next_action

    def snapshot(self):
        return {
            "phase": self.last_action,
            "readerAttempt": len(self.session.receipt.get("attempts", [])),
            "readSourceIds": list(self.session.receipt.get("readSourceIds", [])),
        }
