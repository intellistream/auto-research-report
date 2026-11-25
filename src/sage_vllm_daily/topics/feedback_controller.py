"""Single-step business state for a SAGE-owned research feedback graph."""

import inspect
from contextlib import nullcontext
from copy import deepcopy
from importlib import import_module
from time import monotonic

from sage_vllm_daily.agents.harness import HarnessCancelled

from .agent_runtime import MAX_GRAPH_STEPS
from .pr_session import PRSession
from .reader_session import (
    ReaderSession,
    _delivery_gate_statistics,
    adapt_reader_inputs,
    missing_v2_delivery_gate,
)
from .report_schema import (
    ReportAppendices,
    ResearchReportV2,
    RetrievalCoverageSummary,
    apply_v2_to_legacy_report,
    evaluate_delivery_gate,
    serialize_report_v2,
)
from .research_agent import _mount_merged_companions
from .verification import (
    MIN_DYNAMIC_SECONDS,
    Deadline,
    ProgressReporter,
    ResearchCancelled,
    ResearchDeadline,
    SourceEvidenceIndexCache,
    citation_receipt,
    compute_dynamic_budget_seconds,
    compute_dynamic_graph_steps,
    compute_stage_budgets,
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


def _merge_retrieval_coverage(*summaries):
    """Merge overlapping ledgers without mixing booleans, labels and counters."""
    merged = {}
    for summary in summaries:
        if summary is None:
            continue
        values = summary.model_dump() if hasattr(summary, "model_dump") else summary
        for field, spec in RetrievalCoverageSummary.model_fields.items():
            item = values.get(field, values.get(spec.alias))
            if item is None:
                continue
            previous = merged.get(field)
            if field == "notes":
                merged[field] = list(dict.fromkeys([*(previous or []), *item]))
            elif field == "verification_complete":
                merged[field] = item if previous is None else previous and item
            elif field in {"uncapped_mode", "pr_historical_backfill_used"}:
                merged[field] = bool(previous or item)
            elif field == "checking_mode":
                merged[field] = (
                    "tiered_full" if "tiered_full" in (previous, item) else previous or item
                )
            elif field == "stop_reason":
                priority = {"cancelled": 2, "hard_time_limit": 1}
                merged[field] = (
                    item if priority.get(item, 0) > priority.get(previous, 0) else previous or item
                )
            elif isinstance(item, (int, float)) and not isinstance(item, bool):
                merged[field] = max(previous or 0, item)
            else:
                merged[field] = previous if previous is not None else item
    return merged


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
        channel="human",
        on_progress=None,
        cancel_event=None,
        max_dynamic_seconds=None,
        max_graph_steps=None,
        progress_reporter=None,
    ):
        self.workflow = workflow
        self.terms = list(terms)
        self.deadline = deadline
        self.channel = channel
        self.cancel_event = (
            cancel_event if cancel_event is not None else getattr(deadline, "cancel_event", None)
        )
        self.deadline.cancel_event = self.cancel_event
        workflow.cancel_event = self.cancel_event
        self.max_graph_steps = max_graph_steps or MAX_GRAPH_STEPS
        self._stop_reason = None
        self._graph_steps = 0
        self._counts = {}
        self.index_cache = SourceEvidenceIndexCache()
        self.max_dynamic_seconds = compute_stage_budgets(
            0, 0, hard_limit_seconds=max_dynamic_seconds
        )["hard_limit_seconds"]
        # Expansion uses the caller's hard ceiling; a fixed legacy deadline,
        # including the old 720-second default, is never silently enlarged.
        self._explicit_max_seconds = min(
            getattr(deadline, "hard_limit_seconds", deadline.seconds), self.max_dynamic_seconds
        )
        self.progress_reporter = (
            progress_reporter
            or getattr(workflow, "_progress_reporter", None)
            or ProgressReporter(
                progress=getattr(workflow, "progress", None),
                on_progress=on_progress,
                budget_seconds=deadline.seconds,
                hard_limit_seconds=self._explicit_max_seconds,
                max_graph_steps=self.max_graph_steps,
            )
        )
        workflow._progress_reporter = self.progress_reporter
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
            self.paper.cancel_event = self.cancel_event
        if self.paper is not None:
            self.initial_action = self.next_action = "plan_paper_search"
            workflow.pr_only = True
        self._sync_dynamic_budgets_and_progress()

    def _collection(self, name):
        rows = {}
        for owner in (self.workflow, self.paper, self.pr, self.reader):
            names = (
                ("merged_items", "merged_papers", "merged_prs")
                if name == "merged_items"
                else (name,)
            )
            for item in (item for key in names for item in (getattr(owner, key, None) or [])):
                values = item.model_dump() if hasattr(item, "model_dump") else item
                identity = next(
                    (
                        values[key]
                        for key in (
                            "paper_id",
                            "paperId",
                            "pr_id",
                            "prId",
                            "source_id",
                            "sourceId",
                            "id",
                        )
                        if values.get(key)
                    ),
                    None,
                )
                if identity is not None:
                    rows[identity] = item
        return list(rows.values())

    def _retrieval(self):
        return _merge_retrieval_coverage(
            *(
                getattr(owner, name, None)
                for owner in (self.workflow, self.paper, self.pr, self.reader)
                for name in ("retrieval_coverage_summary", "retrieval_coverage")
            )
        )

    def _sync_dynamic_budgets_and_progress(self):
        coverage = self._retrieval()
        if coverage.get("stop_reason") in {"hard_time_limit", "cancelled"}:
            if self._stop_reason != "cancelled":
                self._stop_reason = coverage["stop_reason"]
        with getattr(self.progress_reporter, "_lock", None) or nullcontext():
            reporter_snapshot = dict(self.progress_reporter._event)
        workflow_progress_lock = getattr(self.workflow, "_progress_lock", None)
        with workflow_progress_lock or nullcontext():
            workflow_progress_state = getattr(self.workflow, "_progress_state", None)
            workflow_progress_snapshot = (
                dict(workflow_progress_state) if isinstance(workflow_progress_state, dict) else {}
            )
        counts = {}
        for prefix, singular, core_field, done_field in (
            ("papers", "paper", "core_papers_total", "core_papers_read"),
            ("prs", "pr", "core_prs_total", "core_prs_carded"),
        ):
            cards = self._collection(singular + "_cards")
            secondary = self._collection("secondary_" + prefix)
            excluded = self._collection("excluded_" + prefix)
            candidates = self._collection("papers" if singular == "paper" else "pull_requests")
            if singular == "pr":
                candidates = candidates or self._collection("pullRequests")
            decisions = (
                (getattr(self.paper, "coverage", {}) or {}).get("decisions", [])
                if singular == "paper"
                else getattr(self.workflow, "pr_decisions", [])
            )
            core_total = max(coverage.get(core_field) or 0, len(cards))
            core_done = max(coverage.get(done_field) or 0, len(cards))
            if singular == "paper":
                core_total = max(core_total, len(getattr(self.paper, "_selected", [])))
            else:
                core_done = max(
                    core_done,
                    sum(
                        row.get("relevance") == "direct"
                        and row.get("cardStatus") in {"ok", "deferred", "unreviewed"}
                        for row in decisions
                    ),
                    len(getattr(self.pr, "_v2_drafts", []) or []),
                )
                core_total = max(
                    core_total, sum(row.get("relevance") == "direct" for row in decisions)
                )
                if not decisions:
                    core_total = max(core_total, len(candidates) - len(secondary) - len(excluded))
            secondary_total = max(
                coverage.get("secondary_" + prefix + "_total") or 0, len(secondary)
            )
            if singular == "paper":
                secondary_total = max(
                    secondary_total, len(getattr(self.paper, "_secondary_targets", []))
                )
            counts.update(
                {
                    prefix + "Fetched": max(
                        coverage.get(singular + "_candidates_total") or 0, len(candidates)
                    ),
                    prefix + "Triaged": max(
                        len(decisions), core_total + secondary_total + len(excluded)
                    ),
                    prefix + "CoreTotal": core_total,
                    prefix + "CoreDone": core_done,
                    prefix + "SecondaryTotal": secondary_total,
                    prefix + "SecondaryDone": max(
                        coverage.get("secondary_" + prefix + "_verified") or 0,
                        sum(
                            (
                                row.check_status
                                if hasattr(row, "check_status")
                                else row.get("check_status", row.get("checkStatus"))
                            )
                            == "verified"
                            for row in secondary
                        ),
                    ),
                    prefix + "Excluded": max(
                        coverage.get("excluded_" + prefix + "_count") or 0, len(excluded)
                    ),
                }
            )
        self._counts = {
            key: max(
                (
                    count
                    for count in (
                        self._counts.get(key, 0),
                        reporter_snapshot.get(key, 0),
                        workflow_progress_snapshot.get(key, 0),
                        value,
                    )
                    if isinstance(count, int) and not isinstance(count, bool)
                ),
                default=0,
            )
            for key, value in counts.items()
        }
        for prefix in ("papers", "prs"):
            for tier in ("Core", "Secondary"):
                total_key = prefix + tier + "Total"
                self._counts[total_key] = max(
                    self._counts[total_key], self._counts[prefix + tier + "Done"]
                )
        # Keep heartbeat snapshots current without dispatching another progress event.
        with workflow_progress_lock or nullcontext():
            workflow_progress_state = getattr(self.workflow, "_progress_state", None)
            if isinstance(workflow_progress_state, dict):
                for key, value in self._counts.items():
                    if key in workflow_progress_state:
                        existing = workflow_progress_state[key]
                        workflow_progress_state[key] = (
                            max(existing, value)
                            if isinstance(existing, int) and not isinstance(existing, bool)
                            else value
                        )
        p, r, s = (
            self._counts["papersCoreTotal"],
            self._counts["prsCoreTotal"],
            self._counts["papersSecondaryTotal"] + self._counts["prsSecondaryTotal"],
        )
        target = compute_dynamic_budget_seconds(
            p,
            r,
            s,
            hard_limit_seconds=self.max_dynamic_seconds,
            explicit_max_seconds=self._explicit_max_seconds,
        )
        # An already exhausted/cancelled run must never be revived by a late count.
        if (
            self.deadline.remaining
            and not self._stop_reason
            and hasattr(self.deadline, "expand_to")
        ):
            if target > self.deadline.seconds:
                self.deadline.expand_to(target)
            if self.last_action in PR_ACTIONS and r > 0:
                pr_deadline = getattr(self.workflow, "deadline", None)
                if (
                    pr_deadline is not None
                    and pr_deadline is not self.deadline
                    and pr_deadline.remaining
                ):
                    stages = compute_stage_budgets(p, r, s)
                    reserve = min(
                        stages["writer_seconds"]
                        + stages["review_seconds"]
                        + stages["polish_seconds"],
                        self.deadline.seconds * 0.35,
                    )
                    pr_deadline.hard_limit_seconds = max(
                        pr_deadline.seconds, self.deadline.expires - pr_deadline.started - reserve
                    )
                    pr_deadline.expand_to(stages["pr_seconds"])
                    pr_deadline.expires = min(pr_deadline.expires, self.deadline.expires)
        self.max_graph_steps = min(
            2048, max(self.max_graph_steps, compute_dynamic_graph_steps(p, r, s))
        )
        self.progress_reporter.emit(
            stage=self.last_action or self.next_action,
            **self._counts,
            graphSteps=self._graph_steps,
            maxGraphSteps=self.max_graph_steps,
            budgetSeconds=self.deadline.seconds,
            hardLimitSeconds=self._explicit_max_seconds,
            waitingFor="model" if self.last_action == "wait_model" else None,
        )

    def abort(self, reason):
        if self._stop_reason != "cancelled":
            self._stop_reason = reason
        action = self.next_action
        if action in PAPER_ACTIONS and self.paper is not None:
            following = self.paper.abort(reason)
        elif action in PR_ACTIONS:
            following = self.pr.abort(reason)
        elif self.reader is not None:
            following = self.reader.abort(reason)
        else:
            following = "finish_research"
        values = self._retrieval()
        if reason in {"cancelled", "hard_time_limit"} or (
            reason == "deadline" and values.get("checking_mode") == "tiered_full"
        ):
            values.update(verification_complete=False, stop_reason=self._stop_reason)
            self.workflow.retrieval_coverage_summary = RetrievalCoverageSummary.model_validate(
                values
            )
        self.next_action = following
        return following

    def _timeout_stop_reason(self, deadline=None) -> str:
        target = self.deadline if deadline is None else deadline
        limits = [
            float(value)
            for value in (
                getattr(target, "seconds", None),
                getattr(target, "hard_limit_seconds", None),
                self._explicit_max_seconds,
            )
            if isinstance(value, (int, float))
        ]
        if (
            self._retrieval().get("checking_mode") == "tiered_full"
            and limits
            and min(limits) >= MIN_DYNAMIC_SECONDS
        ):
            return "hard_time_limit"
        return "deadline"

    def _mark_incomplete_timeout(self, reason: str):
        values = self._retrieval()
        if values.get("checking_mode") == "tiered_full":
            self.workflow.retrieval_coverage_summary = RetrievalCoverageSummary.model_validate(
                _merge_retrieval_coverage(
                    values, {"verification_complete": False, "stop_reason": reason}
                )
            )

    def guard(self, action):
        if action == "complete":
            return action
        if self.cancel_event is not None and self.cancel_event.is_set():
            return self.abort("cancelled")
        if not self.deadline.remaining and self._retrieval().get("checking_mode") == "tiered_full":
            return self.abort(self._timeout_stop_reason(self.deadline))
        if action in PAPER_ACTIONS and action not in {"route_paper_card", "finish_papers"}:
            if not self.deadline.remaining or not self.paper.deadline.remaining:
                expired = self.deadline if not self.deadline.remaining else self.paper.deadline
                reason = self._stop_reason or self._timeout_stop_reason(expired)
                self.paper.abort(reason)
                if expired is not self.deadline:
                    self._mark_incomplete_timeout(reason)
                return "finish_papers"
        if action in PR_ACTIONS and action != "finish_pr":
            if not self.deadline.remaining or not self.workflow.deadline.remaining:
                expired = self.deadline if not self.deadline.remaining else self.workflow.deadline
                reason = self._stop_reason or self._timeout_stop_reason(expired)
                self.pr.abort(reason)
                if expired is not self.deadline:
                    self._mark_incomplete_timeout(reason)
                return "finish_pr"
        if action in READER_ACTIONS and action not in {
            "prepare_research",
            "route_research",
            "finish_research",
        }:
            if not self.deadline.remaining:
                self.reader.abort(self._stop_reason or self._timeout_stop_reason(self.deadline))
                return "finish_research"
        return action

    def step(self, action):
        self.last_action = action
        self._graph_steps += 1
        if action in PAPER_ACTIONS:
            next_action = self.paper.step(action)
            if action == "finish_papers":
                self._sync_dynamic_budgets_and_progress()
                # Protect the complete writer/polish/review/revision sequence.
                stages = compute_stage_budgets(
                    self._counts["papersCoreTotal"],
                    self._counts["prsCoreTotal"],
                    self._counts["papersSecondaryTotal"] + self._counts["prsSecondaryTotal"],
                )
                reserve = min(
                    2 * (stages["writer_seconds"] + stages["review_seconds"])
                    + stages["polish_seconds"],
                    self.deadline.seconds * 0.35,
                )
                available = max(0.001, self.deadline.remaining - reserve)
                pr_seconds = min(stages["pr_seconds"], available)
                pr_hard = available
                retrieval = self._retrieval()
                uncapped = (
                    bool(retrieval.get("uncapped_mode"))
                    or retrieval.get("checking_mode") == "tiered_full"
                    or getattr(self.workflow, "uncapped", False)
                    or self._explicit_max_seconds >= MIN_DYNAMIC_SECONDS
                )
                if uncapped and self._counts.get("prsCoreTotal", 0) == 0:
                    pr_seconds = available
                    if (
                        hasattr(self.deadline, "expand_to")
                        and self._explicit_max_seconds > self.deadline.seconds
                    ):
                        pr_hard = max(
                            available,
                            self._explicit_max_seconds
                            - (monotonic() - self.deadline.started)
                            - reserve,
                        )
                self.workflow.deadline = Deadline(
                    pr_seconds,
                    hard_limit_seconds=pr_hard,
                    cancel_event=self.cancel_event,
                )
                self.workflow.deadline.expires = min(
                    self.workflow.deadline.expires, self.deadline.expires
                )
        elif action == "collect_evidence":
            try:
                self.workflow.collect(self.terms)
                next_action = "assess_evidence"
            except (HarnessCancelled, ResearchCancelled):
                self._stop_reason = "cancelled"
                self.pr.abort("cancelled")
                next_action = "finish_pr"
            except ResearchDeadline:
                global_expired = not self.deadline.remaining
                expired = self.deadline if global_expired else self.workflow.deadline
                reason = self._timeout_stop_reason(expired)
                if global_expired or reason == "hard_time_limit":
                    self._stop_reason = reason
                self._mark_incomplete_timeout(reason)
                self.pr.abort(reason)
                next_action = "finish_pr"
        elif action in PR_ACTIONS:
            next_action = self.pr.step(action)
            if action == "finish_pr" and not self.include_research:
                self.result = self.pr.result
                next_action = "complete"
        elif action == "prepare_research":
            next_action = self._prepare_research()
        elif action in READER_ACTIONS:
            if self.reader is None and action == "finish_research":
                self._prepare_research()
                if self.reader is not None:
                    self.reader.abort(self._stop_reason or "cancelled")
                else:
                    self.next_action = "complete"
                    return "complete"
            next_action = self.reader.step(action)
            if action == "finish_research":
                self.research_receipt = self.reader.receipt
                self.result = self._combine(self.pr.result, self.reader.result)
                next_action = "complete"
        else:
            raise ValueError("Unknown research feedback action")
        self.next_action = next_action
        self._sync_dynamic_budgets_and_progress()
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
        retrieval = self._retrieval()
        extras = {
            name: self._collection(name)
            for name in (
                "secondary_papers",
                "secondary_prs",
                "excluded_papers",
                "excluded_prs",
                "verification_issues",
            )
        }
        merged_items = self._collection("merged_items")
        if merged_items:
            extras["merged_items"] = merged_items
        if self._stop_reason in {"cancelled", "hard_time_limit"} or (
            self._stop_reason == "deadline" and retrieval.get("checking_mode") == "tiered_full"
        ):
            retrieval.update(verification_complete=False, stop_reason=self._stop_reason)
        try:
            kwargs = adapt_reader_inputs(
                self.workflow.query,
                sources,
                query_plan=query_plan,
                paper_cards=paper_cards,
                pr_cards=pr_cards,
                unread_paper_index=unread,
                retrieval_coverage_summary=retrieval,
                **extras,
            )
            card_ids = {card.pr_id for card in kwargs["pr_cards"]} | {
                card.paper_id for card in kwargs["paper_cards"]
            }
            card_ids.update(card.paper_id for card in kwargs["secondary_papers"])
            card_ids.update(card.pr_id for card in kwargs["secondary_prs"])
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
                channel=self.channel,
                audience=self.channel,
                progress_reporter=self.progress_reporter,
                cancel_event=self.cancel_event,
                index_cache=self.index_cache,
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
        if (
            self._stop_reason
            or not self.deadline.remaining
            or (self.cancel_event is not None and self.cancel_event.is_set())
        ):
            reason = self._stop_reason or (
                "cancelled"
                if self.cancel_event is not None and self.cancel_event.is_set()
                else self._timeout_stop_reason(self.deadline)
            )
            self.next_action = "finish_research"
            return self.abort(reason)
        return getattr(self.reader, "next_action", "draft_research")

    def _combine(self, candidate, overview):
        overview = overview or {}
        v2 = getattr(self.reader, "v2_report", None) or overview.get("reportV2")
        if v2 is not None:
            v2 = ResearchReportV2.model_validate(v2).model_copy(deep=True)
            extra = {}
            for name in (
                "secondary_papers",
                "secondary_prs",
                "excluded_papers",
                "excluded_prs",
                "verification_issues",
            ):
                rows = [*getattr(v2.appendices, name), *self._collection(name)]
                parsed = getattr(ReportAppendices.model_validate({name: rows}), name)
                extra[name] = list(
                    {
                        getattr(
                            row, "paper_id", getattr(row, "pr_id", getattr(row, "source_id", None))
                        ): row
                        for row in parsed
                    }.values()
                )
                setattr(v2.appendices, name, extra[name])
            _mount_merged_companions(
                v2.paper_cards, v2.pr_cards, v2.appendices, self._collection("merged_items")
            )
            for card in [*v2.appendices.secondary_papers, *v2.appendices.secondary_prs]:
                source_id = getattr(card, "paper_id", getattr(card, "pr_id", None))
                for ref in card.evidence_refs:
                    ref.source_id = ref.source_id or source_id
                    ref.source_url = ref.source_url or card.url
                    v2.appendices.evidence_catalog.append(ref)
            v2.appendices.evidence_catalog = list(
                {ref.model_dump_json(): ref for ref in v2.appendices.evidence_catalog}.values()
            )
            values = _merge_retrieval_coverage(
                self._retrieval(), v2.appendices.retrieval_coverage_summary
            )
            values.update(
                budget_seconds_allocated=self.deadline.seconds,
                budget_seconds_used=max(0, monotonic() - self.deadline.started),
                max_graph_steps_allocated=self.max_graph_steps,
                max_graph_steps_used=self._graph_steps,
            )
            if self._stop_reason:
                values["stop_reason"] = self._stop_reason
                if self._stop_reason in {"hard_time_limit", "cancelled"} or (
                    self._stop_reason == "deadline" and values.get("checking_mode") == "tiered_full"
                ):
                    values["verification_complete"] = False
            v2.appendices.retrieval_coverage_summary = RetrievalCoverageSummary.model_validate(
                values
            )
            counts = v2.appendices.retrieval_coverage_summary
            for source_type in ("paper", "pr"):
                count = sum(item.source_type == source_type for item in v2.appendices.merged_items)
                name = f"merged_{source_type}s_count"
                if getattr(counts, name) is None and count:
                    setattr(counts, name, count)
            v2.audience = self.channel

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
            merged_items=(
                v2.appendices.merged_items if v2 is not None else self._collection("merged_items")
            ),
        )
        if v2 is not None:
            counts = v2.appendices.retrieval_coverage_summary
            if (
                counts.direct_pr_total is not None
                or counts.dropped_shell_pr_count is not None
                or statistics["direct_pr_total"] > len(v2.pr_cards)
                or statistics["dropped_shell_pr_count"]
                or any(item.source_type == "pr" for item in v2.appendices.merged_items)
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
            for card in [
                *v2.paper_cards,
                *v2.pr_cards,
                *v2.appendices.unread_paper_index,
                *v2.appendices.secondary_papers,
                *v2.appendices.secondary_prs,
                *v2.appendices.excluded_papers,
                *v2.appendices.excluded_prs,
            ]:
                source_id = getattr(
                    card, "paper_id", getattr(card, "pr_id", getattr(card, "source_id", None))
                )
                bindings[source_id] = {
                    "id": source_id,
                    "title": card.title,
                    "url": card.url,
                    "evidenceLevel": getattr(
                        card, "read_depth", getattr(card, "evidence_level", "unread")
                    ),
                }
            for item in v2.appendices.merged_items:
                bindings[item.source_id] = {
                    "id": item.source_id,
                    "title": item.title,
                    "url": item.url,
                    "evidenceLevel": "merged_companion",
                }
            for issue in v2.appendices.verification_issues:
                binding = bindings.setdefault(
                    issue.source_id,
                    {
                        "id": issue.source_id,
                        "title": issue.source_id,
                        "url": None,
                        "evidenceLevel": "verification_issue",
                        "verificationIssue": issue.model_dump(by_alias=True),
                    },
                )
                binding["verificationIssue"] = issue.model_dump(by_alias=True)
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
            **self._counts,
            "budgetSeconds": self.deadline.seconds,
            "elapsedSeconds": max(0, monotonic() - self.deadline.started),
            "hardLimitSeconds": self._explicit_max_seconds,
            "maxGraphSteps": self.max_graph_steps,
            "graphSteps": self._graph_steps,
            "stopReason": self._stop_reason,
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
