"""Single-step business state for a SAGE-owned research feedback graph."""

import inspect
from copy import deepcopy
from importlib import import_module

from .pr_session import PRSession
from .reader_session import (
    ReaderSession,
    _delivery_gate_statistics,
    adapt_reader_inputs,
    missing_v2_delivery_gate,
)
from .report_schema import (
    ResearchReportV2,
    RetrievalCoverageSummary,
    apply_v2_to_legacy_report,
    evaluate_delivery_gate,
    serialize_report_v2,
)
from .verification import (
    Deadline,
    ResearchDeadline,
    citation_receipt,
    failure_diagnostic,
    validate_citations,
)

try:
    paper_session = import_module(".paper_session", __package__)
except ModuleNotFoundError as error:
    if error.name != __package__ + ".paper_session":
        raise
    # The paper worker can replace this module during a parallel deployment.
    paper_session = None

PAPER_ACTIONS = frozenset(getattr(paper_session, "PAPER_ACTIONS", ())) | frozenset(
    {
        "plan_paper_search",
        "search_recent_papers",
        "search_accepted_venue_papers",
        "search_background_papers",
        "triage_papers",
        "assess_paper_coverage",
        "plan_paper_supplement",
        "fetch_paper_supplement",
        "select_paper_full_texts",
        "fetch_paper_full_text",
        "assemble_paper_card",
        "review_paper_card",
        "route_paper_card",
        "revise_paper_card",
        "finish_papers",
    }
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
        "prepare_research",
        "draft_research",
        "polish_research",
        "review_research",
        "route_research",
        "revise_research",
        "finish_research",
        "wait_model",
    }
)


def make_reader_session(query, coverage, sources, model, deadline, *, progress=None, **kwargs):
    """Keep the reader construction seam injectable without changing graph execution."""
    return ReaderSession(query, coverage, sources, model, deadline, progress=progress, **kwargs)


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
        if action in READER_ACTIONS and action not in {
            "prepare_research",
            "route_research",
            "finish_research",
        }:
            if not self.deadline.remaining:
                self.reader.abort("deadline")
                return "finish_research"
        return action

    def step(self, action):
        self.last_action = action
        if action in PAPER_ACTIONS:
            next_action = self.paper.step(action)
            if action == "finish_papers":
                # Protect the complete writer/polish/review/revision sequence.
                reserve = min(220.0, self.deadline.seconds * 0.35)
                self.workflow.deadline = Deadline(
                    max(0.001, min(216, self.deadline.remaining - reserve))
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
        def supplied(owners, *names):
            for owner in owners:
                for name in names:
                    value = getattr(owner, name, None)
                    if value is not None:
                        return value
            return None

        candidate = self.pr.result or {}
        signed = {row["sourceId"] for row in candidate.get("prProgress", [])}
        evidence = [
            *getattr(self.workflow, "evidence", []),
            *getattr(self.workflow, "pull_requests", []),
            *getattr(self.workflow, "pullRequests", []),
            *candidate.get("pullRequests", []),
        ]
        papers = [*getattr(self.workflow, "papers", []), *candidate.get("papers", [])]
        sources = [
            source for source in evidence if not source.get("repository") or source["id"] in signed
        ]
        sources = list({source["id"]: source for source in [*sources, *papers]}.values())
        owners = (self.workflow, self.paper, self.pr)
        paper_owners = (self.paper, self.workflow, self.pr)
        paper_cards = supplied(paper_owners, "paper_cards")
        unread = supplied(paper_owners, "unread_paper_index", "unread_papers")
        pr_cards = supplied((self.pr, self.workflow, self.paper), "pr_cards")
        if pr_cards is None:
            pr_cards = candidate.get("prCards")
        if pr_cards is None:
            raw_prs = {
                row["id"]: row
                for row in [*getattr(self.workflow, "pull_requests", []), *evidence]
                if row.get("repository")
                or row.get("workId")
                or str(row.get("id", "")).startswith("pr-")
            }
            pr_cards = [
                {**raw_prs.get(row["sourceId"], {}), **row, "id": row["sourceId"]}
                for row in candidate.get("prProgress", [])
            ]
            if not pr_cards:
                pr_cards = list(raw_prs.values())
        query_plan = supplied(owners, "query_plan")
        retrieval = {}
        for owner in (self.workflow, self.paper, self.pr):
            for name in ("retrieval_coverage_summary", "retrieval_coverage"):
                value = getattr(owner, name, None)
                if value is None:
                    continue
                values = value.model_dump() if hasattr(value, "model_dump") else value
                for field, spec in RetrievalCoverageSummary.model_fields.items():
                    item = values.get(field, values.get(spec.alias))
                    if item is None:
                        continue
                    if field == "notes":
                        retrieval[field] = list(dict.fromkeys([*retrieval.get(field, []), *item]))
                    else:
                        # Summaries can overlap; max preserves the most complete
                        # receipt without double-counting an upstream total.
                        retrieval[field] = max(retrieval.get(field, 0), item)
        try:
            kwargs = adapt_reader_inputs(
                self.workflow.query,
                sources,
                query_plan=query_plan,
                paper_cards=paper_cards,
                pr_cards=pr_cards,
                unread_paper_index=unread,
                retrieval_coverage_summary=retrieval,
            )
            card_ids = {card.pr_id for card in kwargs["pr_cards"]} | {
                card.paper_id for card in kwargs["paper_cards"]
            }
            sources = list(
                {
                    source["id"]: source
                    for source in [*sources, *(row for row in evidence if row["id"] in card_ids)]
                }.values()
            )
            kwargs.update(
                progress=getattr(self.workflow, "progress", None),
                routing=supplied(owners, "model_routing"),
                polish_mode=supplied(owners, "polish_mode") or "auto",
            )
            signature = inspect.signature(self.reader_factory)
            if not any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in signature.parameters.values()
            ):
                kwargs = {
                    key: value
                    for key, value in kwargs.items()
                    if key in signature.parameters
                    and signature.parameters[key].kind != inspect.Parameter.POSITIONAL_ONLY
                }
            self.reader = self.reader_factory(
                self.workflow.query,
                self.workflow.coverage,
                sources,
                self.workflow.model,
                self.deadline,
                **kwargs,
            )
        except ValueError as error:
            self.research_receipt = {
                "status": "unavailable",
                "diagnostics": [failure_diagnostic(error, "prepare_research")],
            }
            self.result = self._combine(self.pr.result, {})
            return "complete"
        if not self.deadline.remaining:
            self.reader.abort("deadline")
            return "finish_research"
        return getattr(self.reader, "next_action", "draft_research")

    def _combine(self, candidate, overview):
        overview = overview or {}
        v2 = getattr(self.reader, "v2_report", None) or overview.get("reportV2")
        if v2 is not None:
            v2 = ResearchReportV2.model_validate(v2).model_copy(deep=True)

        def supplied(name):
            for owner in (self.reader, self.workflow):
                value = getattr(owner, name, None)
                if value is not None:
                    return value
            return []

        retrieval = {}
        for owner in (self.workflow, self.reader, v2.appendices if v2 is not None else None):
            value = getattr(owner, "retrieval_coverage_summary", None)
            if value is None:
                continue
            values = value.model_dump() if hasattr(value, "model_dump") else value
            for name in ("direct_pr_total", "dropped_shell_pr_count"):
                alias = RetrievalCoverageSummary.model_fields[name].alias
                count = values.get(name, values.get(alias))
                if count is not None:
                    retrieval[name] = max(retrieval.get(name, 0), count)
        statistics = _delivery_gate_statistics(
            v2.paper_cards if v2 is not None else supplied("paper_cards"),
            v2.pr_cards if v2 is not None else supplied("pr_cards"),
            retrieval,
            candidate,
        )
        if v2 is not None:
            counts = v2.appendices.retrieval_coverage_summary
            if (
                counts.direct_pr_total is not None
                or counts.dropped_shell_pr_count is not None
                or statistics["direct_pr_total"] > len(v2.pr_cards)
                or statistics["dropped_shell_pr_count"]
            ):
                counts.direct_pr_total = statistics["direct_pr_total"]
                counts.dropped_shell_pr_count = statistics["dropped_shell_pr_count"]
            v2.delivery_gate = evaluate_delivery_gate(v2)
            gate = v2.delivery_gate.model_dump(by_alias=True)
        else:
            gate = missing_v2_delivery_gate(
                shell_pr_ratio=statistics["shell_pr_ratio"],
                fulltext_paper_count=statistics["fulltext_paper_count"],
            ).model_dump(by_alias=True)

        if v2 is not None:
            result = dict(candidate or {})
            result.update(overview)
            result = apply_v2_to_legacy_report(result, v2)
            result["reportV2"] = serialize_report_v2(v2)
            receipt = (
                getattr(self.reader, "receipt", None)
                or overview.get("researchSynthesis")
                or self.research_receipt
            )
            result["researchSynthesis"] = deepcopy(receipt)
            approved = receipt.get("status") == "approved" and receipt.get("review", {}).get(
                "approved", False
            )
            result["synthesisStatus"] = (
                "generated" if approved and v2.delivery_gate.passed else "needs_review"
            )
            result["deliveryGate"] = deepcopy(gate)
            result["researchSynthesis"]["deliveryGate"] = deepcopy(gate)
            if result["synthesisStatus"] == "needs_review":
                result["researchSynthesis"]["status"] = "needs_review"
            bindings = {
                row["id"]: row
                for row in [
                    *(candidate or {}).get("references", []),
                    *result.get("references", []),
                ]
            }
            for card in [*v2.paper_cards, *v2.pr_cards, *v2.appendices.unread_paper_index]:
                source_id = getattr(card, "paper_id", getattr(card, "pr_id", None))
                bindings[source_id] = {
                    "id": source_id,
                    "title": card.title,
                    "url": card.url,
                    "evidenceLevel": getattr(
                        card, "read_depth", getattr(card, "evidence_level", "unread")
                    ),
                }
            for ref in v2.appendices.evidence_catalog:
                if ref.ref_id not in bindings:
                    bindings[ref.ref_id] = {
                        "id": ref.ref_id,
                        "sourceId": ref.source_id,
                        "title": ref.section,
                        "url": ref.source_url or bindings.get(ref.source_id, {}).get("url"),
                        "evidenceLevel": "evidence_excerpt",
                    }
            result["references"] = list(bindings.values())
            self.workflow.publication_check = citation_receipt(result)
            return result
        # Imported after query initialization; its public entry point constructs
        # this controller lazily, avoiding a module-import cycle.
        from .query import Synthesis, _evidence_excerpts

        result = dict(candidate) if candidate is not None else Synthesis().model_dump()
        result.update(overview)
        bindings = {row["id"]: row for row in result.get("references", [])}
        receipt = (
            getattr(self.reader, "receipt", None)
            or overview.get("researchSynthesis")
            or self.research_receipt
        )
        used_ids = set(receipt.get("readSourceIds", []))
        for source in getattr(self.workflow, "evidence", []):
            if source["id"] in used_ids:
                bindings[source["id"]] = {
                    key: source[key] for key in ("id", "title", "url", "evidenceLevel")
                }
        result["references"] = list(bindings.values())
        if overview:
            validate_citations(result, _evidence_excerpts(self.workflow.evidence))
        result["deliveryGate"] = deepcopy(gate)
        result["synthesisStatus"] = "unavailable"
        result["researchSynthesis"] = deepcopy(receipt)
        result["researchSynthesis"].update(status="unavailable", deliveryGate=deepcopy(gate))
        self.research_receipt = deepcopy(result["researchSynthesis"])
        self.workflow.publication_check = citation_receipt(result)
        return result

    def snapshot(self):
        receipt = self.reader.receipt if self.reader is not None else {}
        return {
            "phase": self.last_action,
            "nextAction": self.next_action,
            "stage": getattr(self.workflow, "stage", None),
            "supplementRounds": len(getattr(self.workflow, "rounds", [])),
            "prRevisionRounds": getattr(self.workflow, "revision_rounds", 0),
            "readerAttempt": len(receipt.get("attempts", [])),
            "readSourceIds": list(receipt.get("readSourceIds", [])),
            "paperSupplementRounds": len(self.paper.coverage.get("supplementRounds", []))
            if self.paper
            else 0,
            "paperReadChunks": len(self.paper.review_receipt.get("readChunks", []))
            if self.paper
            else 0,
            "deliveryGatePassed": receipt.get("deliveryGate", {}).get("passed", False),
            "routeCount": receipt.get("deliveryGate", {}).get("routeCount", 0),
        }


class ReaderController:
    """Run the reader-only compatibility entry point on the same SAGE graph."""

    initial_action = "draft_research"

    def __init__(self, session, deadline):
        self.session = session
        self.initial_action = session.next_action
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
            "deliveryGatePassed": self.session.receipt.get("deliveryGate", {}).get("passed", False),
            "routeCount": self.session.receipt.get("deliveryGate", {}).get("routeCount", 0),
        }
