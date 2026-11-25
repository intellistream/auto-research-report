"""One PR workflow action per SAGE node, with explicit feedback transitions."""

import re
from collections import deque
from copy import deepcopy

from . import query
from .pr_evidence import prefilter_pr_candidates
from .report_schema import (
    ExcludedEvidenceItem,
    MergedCompanionItem,
    PREffectsAndLimits,
    PRProgressCard,
    RetrievalCoverageSummary,
    SecondaryPRItem,
    VerificationIssueItem,
)

PR_ACTIONS = frozenset(
    {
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


class PRSession:
    """Keep state while SAGE schedules each evidence/review/revision action.

    Initial retrieval belongs to the caller. ``abort`` records the exit cause;
    ``finish_pr`` alone publishes the final or partially signed material.
    """

    def __init__(self, workflow, *, max_cards: int | None = None):
        self.workflow = workflow
        self._max_cards = (
            max_cards if max_cards is not None else getattr(workflow, "max_pr_cards", None)
        )
        self._uncapped = getattr(workflow, "uncapped_mode", True) and self._max_cards is None
        if not self._uncapped and self._max_cards is None:
            self._max_cards = query.MAX_PR_CARDS_V2
        self.cancel_event = getattr(workflow, "cancel_event", None)
        self.on_progress = getattr(workflow, "on_progress", None)
        self.secondary_prs: list[SecondaryPRItem] = []
        self.excluded_prs: list[ExcludedEvidenceItem] = []
        self.verification_issues: list[VerificationIssueItem] = []
        self.stop_reason: str | None = None
        self._triage_decisions = {}
        self._direct_targets, self._secondary_targets = [], []
        self._merged_targets: list[dict] = []
        self.merged_prs: list[MergedCompanionItem] = []
        self._prefiltered_excluded: list[ExcludedEvidenceItem] = []
        workflow.secondary_prs = self.secondary_prs
        workflow.excluded_prs = self.excluded_prs
        if not hasattr(workflow, "verification_issues"):
            workflow.verification_issues = []
        self.next_action = "assess_evidence"
        self.result = None
        self.candidate = None
        self.review = None
        self.missing = []
        self.revision_issues = []
        self.revisions = 0
        self._revision_limit = 1
        self._field_repairs = deque()
        self._supplement_reasons = []
        self._supplement_proposed = []
        self._supplement_terms = []
        self._supplement_context = "initial"
        self._initial_supplement_stopped = False
        self._aborted = False
        self._abort_reason = None
        self._finished = False
        self.pr_cards: list[PRProgressCard] = []
        self._v2_drafts: list[PRProgressCard] = []
        self._v2_repair_ids = []
        self._v2_repair_issues: list[dict] = []
        if not isinstance(
            getattr(workflow, "retrieval_coverage_summary", None), RetrievalCoverageSummary
        ):
            workflow.retrieval_coverage_summary = RetrievalCoverageSummary()

    def _emit(self, event=None, **counts):
        event = {**(event or {}), **counts}
        emit = getattr(self.workflow, "_emit_progress", None)
        if emit:
            emit(**event)
        else:
            query._progress(self.on_progress, **event)

    def _options(self, function):
        return query._supported_kwargs(
            function,
            max_cards=self._max_cards,
            cancel_event=self.cancel_event,
            on_progress=self._emit,
        )

    def _issue(self, source_id, stage, reason):
        if not any(
            item.source_id == source_id and item.stage == stage for item in self.verification_issues
        ):
            self.verification_issues.append(
                VerificationIssueItem(
                    source_id=source_id,
                    source_type="pr",
                    stage=stage,
                    reason=reason,
                    retryable=True,
                )
            )

    def _card_sources(self):
        if self._uncapped and self._triage_decisions:
            return [
                row
                for row in self.workflow.pull_requests
                if self._triage_decisions.get(row["id"], {}).get("relevance") == "direct"
            ]
        return self.workflow.pull_requests

    def _stratify_supplement(self):
        """Newly retrieved sources pass the same relevance boundary before repair."""
        workflow = self.workflow
        self._prefilter_candidates()
        pending = [
            row
            for row in workflow.pull_requests
            if self._triage_decisions.get(row["id"], {}).get("relevance", "pending") == "pending"
        ]
        if not pending:
            return
        routing = getattr(workflow, "model_routing", None)
        result = query.triage_prs_v2(
            workflow.query,
            pending,
            workflow.model,
            workflow.deadline,
            routing=routing,
            **self._options(query.triage_prs_v2),
        )
        self._triage_decisions.update({row["sourceId"]: row for row in result["decisions"]})
        decisions = {row["sourceId"]: row for row in workflow.pr_decisions}
        decisions.update({row["sourceId"]: row for row in result["decisions"]})
        workflow.pr_decisions = list(decisions.values())
        workflow.diagnostics.extend(result["diagnostics"])
        self._direct_targets.extend(result["direct"])
        self._merged_targets.extend(result.get("merged", []))
        self._secondary_targets.extend(result["related"])
        self.excluded_prs.extend(
            ExcludedEvidenceItem(
                source_id=row["id"],
                source_type="pr",
                title=row["title"],
                url=row.get("url"),
                repository=row["repository"],
                number=row["number"],
                reason_code="triage_excluded",
                reason=query.strip_prose_artifacts(self._triage_decisions[row["id"]]["reason"]),
            )
            for row in result["excluded"]
        )
        query._check_work(workflow.deadline, self.cancel_event)
        enriched = query.enrich_pull_request_evidence(
            workflow.client,
            result["direct"],
            token=workflow.token,
            deadline=workflow.deadline,
            cancel_event=self.cancel_event,
            on_progress=self._emit,
        )
        by_id = {row["id"]: row for row in enriched}
        workflow.pull_requests = [by_id.get(row["id"], row) for row in workflow.pull_requests]
        items, issues, diagnostics = self._verify_secondary_targets(
            result["related"], routing=routing
        )
        self.secondary_prs.extend(items)
        self.verification_issues = [
            issue
            for issue in self.verification_issues
            if not (
                issue.stage == "pr_triage"
                and self._triage_decisions.get(issue.source_id, {}).get("relevance") != "pending"
            )
        ]
        self.verification_issues.extend(issues)
        workflow.diagnostics.extend(diagnostics)
        for row in result["pending"]:
            self._issue(row["id"], "pr_triage", "补充检索 PR 的初筛未完成。")
        self._emit(
            stage="pr_triage",
            prsFetched=len(workflow.pull_requests),
            prsTriaged=sum(
                row["relevance"] != "pending" for row in self._triage_decisions.values()
            ),
            prsCoreTotal=len(self._direct_targets),
            prsSecondaryTotal=len(self._secondary_targets),
            prsExcluded=len(self.excluded_prs),
        )

    @property
    def retrieval_coverage(self):
        return self.workflow.retrieval_coverage_summary

    @retrieval_coverage.setter
    def retrieval_coverage(self, value):
        self.workflow.retrieval_coverage_summary = value

    @property
    def retrieval_coverage_summary(self):
        return self.retrieval_coverage

    @retrieval_coverage_summary.setter
    def retrieval_coverage_summary(self, value):
        self.retrieval_coverage = value

    @property
    def _v2_mode(self):
        return (
            getattr(self.workflow, "v2_enabled", False)
            or getattr(self.workflow, "query_plan", None) is not None
        )

    def _accept_v2_cards(self, extracted):
        workflow = self.workflow
        self.pr_cards = extracted["prCards"]
        self._v2_drafts = extracted.get("_draftCards", [])
        self._v2_repair_ids = extracted.get("repairPRIds", [])
        self._v2_repair_issues = list(extracted.get("_repairIssues", []))
        decisions = {row["sourceId"]: row for row in (self.candidate or {}).get("prDecisions", [])}
        decisions.update({row["sourceId"]: row for row in extracted["prDecisions"]})
        if self._uncapped and self._triage_decisions:
            for source_id, triage in self._triage_decisions.items():
                decision = decisions.setdefault(source_id, dict(triage))
                if triage["relevance"] == "direct" and decision.get("relevance") != "direct":
                    decision.update(cardStatus="failed", cardReason="核心 PR 未生成可核验卡片。")
                decision.update(triage)
        workflow.pr_decisions = list(decisions.values())
        self.candidate = {
            **query.Synthesis().model_dump(),
            "prCards": [card.model_dump(mode="json", by_alias=True) for card in self.pr_cards],
            "prProgress": [card.to_legacy_pr_progress() for card in self.pr_cards],
            "prDecisions": workflow.pr_decisions,
            "references": [
                {key: row[key] for key in ("id", "title", "url", "evidenceLevel")}
                for row in workflow.pull_requests
                if row["id"] in {card.pr_id for card in self.pr_cards}
            ],
        }
        workflow.pr_batches.extend(extracted.get("_batchReceipts", []))
        # Retain nested numeric evidence and rejected drafts independently of repairs.
        workflow.diagnostics.extend(deepcopy(extracted.get("_batchDiagnostics", [])))

    def step(self, action):
        if action not in PR_ACTIONS or action != self.next_action or self._finished:
            raise ValueError("PR action must match the current session transition")
        try:
            if action != "finish_pr":
                query._check_work(self.workflow.deadline, self.cancel_event)
            self._emit(stage=action)
            next_action = getattr(self, "_" + action)()
        except query.HarnessCancelled:
            next_action = self.abort("cancelled")
        except query.MODEL_ERRORS as error:
            next_action = self._failed(action, error)
        self.next_action = next_action
        return next_action

    def abort(self, reason):
        if self._finished:
            return "prepare_research"
        workflow = self.workflow
        if self._v2_mode and self._uncapped and reason == "deadline":
            reason = query._work_stop_reason(workflow.deadline, self.cancel_event)
        if self.cancel_event is not None and self.cancel_event.is_set():
            reason = "cancelled"
        self.stop_reason = reason
        workflow.review_status = (
            "needs_review" if workflow.checks or reason == "citation_error" else "unavailable"
        )
        workflow.stop_reason = reason
        self._aborted = True
        self._abort_reason = reason
        self.next_action = "finish_pr"
        return self.next_action

    def _failed(self, action, error):
        workflow = self.workflow
        if action != "review_pr":
            stage = (
                "synthesizing"
                if action == "draft_pr"
                else "revising"
                if action == "revise_pr"
                else action
            )
            workflow.diagnostics.append(query.failure_diagnostic(error, stage))
        reason = (
            "deadline"
            if not workflow.deadline.remaining
            else (
                "model_unavailable"
                if action in {"assess_evidence", "draft_pr"}
                else "review_unavailable"
            )
        )
        citation_failure = isinstance(error, query.CitationError) or (
            isinstance(error, query.PRBatchFailure)
            and any(item["code"] == "citation_error" for item in error.diagnostics)
        )
        if action == "draft_pr" and citation_failure:
            reason = "citation_error"
            workflow.issues = [
                {
                    "kind": "citation_error",
                    "claim": "模型稿中的证据绑定",
                    "reason": "程序检测到未提供的、重复的或缺少的来源引用。",
                    "sourceIds": [],
                }
            ]
        return self.abort(reason)

    def _assess_evidence(self):
        workflow = self.workflow
        if workflow.model is None and not (self._v2_mode and self._uncapped):
            workflow.stop_reason = "model_unavailable"
            return "finish_pr"
        self.missing = query.assess_evidence(
            [] if workflow.pr_only else workflow.papers, workflow.pull_requests
        )
        if (
            self.missing
            and not self._initial_supplement_stopped
            and len(workflow.rounds) < query.MAX_SUPPLEMENT_ROUNDS
        ):
            self._supplement_context = "initial"
            self._supplement_reasons = list(self.missing)
            self._supplement_proposed = []
            return "plan_supplement"
        if not workflow.papers and not workflow.pull_requests:
            workflow.review_status = "insufficient_evidence"
            workflow.stop_reason = (
                "deadline" if not workflow.deadline.remaining else "insufficient_evidence"
            )
            return "finish_pr"
        return "draft_pr"

    def _after_supplement(self):
        return "assess_evidence" if self._supplement_context == "initial" else "prepare_pr_revision"

    def _supplement_failed(self, reason):
        self.workflow.stop_reason = reason
        if self._supplement_context == "initial":
            self._initial_supplement_stopped = True
        return self._after_supplement()

    def _plan_supplement(self):
        workflow = self.workflow
        if len(workflow.rounds) >= query.MAX_SUPPLEMENT_ROUNDS:
            return self._supplement_failed("supplement_limit")
        try:
            broaden = not workflow.pull_requests and (workflow.pr_only or not workflow.papers)
            terms = query._supplement_terms(
                self._supplement_proposed, workflow.coverage["searchTerms"], broaden=broaden
            )
            if not terms:
                proposed = query.plan_supplement(
                    workflow.query,
                    workflow.coverage,
                    self._supplement_reasons,
                    workflow.coverage["searchTerms"],
                    workflow.model,
                    workflow.deadline,
                )
                terms = query._supplement_terms(
                    proposed, workflow.coverage["searchTerms"], broaden=broaden
                )
            if not terms:
                return self._supplement_failed("no_new_queries")
            self._supplement_terms = terms[:2]
            return "fetch_supplement"
        except query.MODEL_ERRORS:
            return self._supplement_failed(
                "deadline" if not workflow.deadline.remaining else "model_unavailable"
            )

    def _fetch_supplement(self):
        workflow = self.workflow
        try:
            workflow._notify(f"supplementing_{len(workflow.rounds) + 1}")
            workflow._collect(self._supplement_terms, "；".join(self._supplement_reasons))
            return self._after_supplement()
        except query.MODEL_ERRORS:
            return self._supplement_failed(
                "deadline" if not workflow.deadline.remaining else "model_unavailable"
            )

    def _prefilter_candidates(self):
        workflow = self.workflow
        workflow.pull_requests, excluded = prefilter_pr_candidates(
            workflow.pull_requests,
            query=workflow.query,
            query_plan=getattr(workflow, "query_plan", None),
        )
        self._prefiltered_excluded = list(
            {
                item.source_id: item
                for item in [
                    *self._prefiltered_excluded,
                    *getattr(workflow, "prefiltered_excluded_prs", []),
                    *excluded,
                ]
            }.values()
        )
        survivors = {row["id"] for row in workflow.pull_requests}
        self._prefiltered_excluded = [
            item for item in self._prefiltered_excluded if item.source_id not in survivors
        ]
        self.excluded_prs = list(
            {
                item.source_id: item for item in [*self.excluded_prs, *self._prefiltered_excluded]
            }.values()
        )
        workflow.prefiltered_excluded_prs = self._prefiltered_excluded
        workflow.pr_prefiltered_count = len(self._prefiltered_excluded)

    def _verify_secondary_targets(self, rows, *, routing=None):
        workflow = self.workflow
        index = query.build_ascend_signal_index(workflow.pull_requests)
        items, remaining = [], []
        for row in rows:
            decision = self._triage_decisions.get(row["id"], row.get("triage", {}))
            row["triage"] = decision
            item = query.build_secondary_pr_from_triage(row, decision, ascend_index=index)
            if item is None:
                remaining.append(row)
            else:
                items.append(item)
        fallback, issues, diagnostics = (
            query.verify_secondary_prs_parallel(
                workflow.query,
                remaining,
                workflow.model,
                workflow.deadline,
                routing=routing,
                ascend_prs=index,
                **self._options(query.verify_secondary_prs_parallel),
            )
            if remaining
            else ([], [], [])
        )
        return [*items, *fallback], issues, diagnostics

    def _draft_pr(self):
        workflow = self.workflow
        if self._v2_mode and self._uncapped:
            self._prefilter_candidates()
        if self._v2_mode:
            workflow.pull_requests = query._prioritize_prs_v2(
                workflow.pull_requests, workflow.coverage["searchTerms"]
            )
        workflow.evidence = query._synthesis_sources(
            workflow.coverage,
            workflow.papers,
            workflow.pull_requests,
            **({"v2_enabled": True} if self._v2_mode else {}),
        )
        workflow._notify("synthesizing")
        if self._v2_mode:
            if self._uncapped:
                routing = getattr(workflow, "model_routing", None)
                triage = query.triage_prs_v2(
                    workflow.query,
                    workflow.pull_requests,
                    workflow.model,
                    workflow.deadline,
                    routing=routing,
                    **self._options(query.triage_prs_v2),
                )
                self._triage_decisions = {row["sourceId"]: row for row in triage["decisions"]}
                self._direct_targets, self._secondary_targets = triage["direct"], triage["related"]
                self._merged_targets = triage.get("merged", [])
                for row in workflow.pull_requests:
                    row["triage"] = self._triage_decisions.get(row["id"], row.get("triage", {}))
                workflow.pr_decisions = list(self._triage_decisions.values())
                workflow.diagnostics.extend(triage["diagnostics"])
                self.excluded_prs = [*self._prefiltered_excluded] + [
                    ExcludedEvidenceItem(
                        source_id=row["id"],
                        source_type="pr",
                        title=row["title"],
                        url=row.get("url"),
                        repository=row["repository"],
                        number=row["number"],
                        reason_code="triage_excluded",
                        reason=query.strip_prose_artifacts(
                            self._triage_decisions[row["id"]]["reason"]
                        ),
                    )
                    for row in triage["excluded"]
                ]
                if any(
                    d.get("reason") in {"HarnessCancelled", "ResearchCancelled", "ResearchDeadline"}
                    for d in triage["diagnostics"]
                ):
                    return self.abort(
                        "cancelled"
                        if any(
                            d.get("reason") in {"HarnessCancelled", "ResearchCancelled"}
                            for d in triage["diagnostics"]
                        )
                        else "deadline"
                    )
                for row in triage["pending"]:
                    self._issue(row["id"], "pr_triage", "PR 初筛未完成。")
                self._emit(
                    stage="pr_triage",
                    prsFetched=len(workflow.pull_requests),
                    prsTriaged=len(workflow.pull_requests) - len(triage["pending"]),
                    prsCoreTotal=len(self._direct_targets),
                    prsSecondaryTotal=len(self._secondary_targets),
                    prsExcluded=len(self.excluded_prs),
                )
                self._direct_targets = query.enrich_pull_request_evidence(
                    workflow.client,
                    self._direct_targets,
                    token=workflow.token,
                    deadline=workflow.deadline,
                    cancel_event=self.cancel_event,
                    on_progress=self._emit,
                )
                enriched = {row["id"]: row for row in self._direct_targets}
                workflow.pull_requests = [
                    enriched.get(row["id"], row) for row in workflow.pull_requests
                ]
                workflow.evidence = query._synthesis_sources(
                    workflow.coverage,
                    workflow.papers,
                    workflow.pull_requests,
                    v2_enabled=True,
                )
                self._accept_v2_cards(
                    query.extract_pr_cards_v2(
                        workflow.query,
                        self._direct_targets,
                        workflow.model,
                        workflow.deadline,
                        routing=routing,
                        **self._options(query.extract_pr_cards_v2),
                    )
                )
                stopped = next(
                    (
                        d.get("code")
                        for d in workflow.diagnostics
                        if d.get("code") in {"cancelled", "hard_time_limit", "deadline"}
                    ),
                    None,
                )
                if stopped:
                    return self.abort(stopped)
                self.secondary_prs, issues, diagnostics = self._verify_secondary_targets(
                    self._secondary_targets, routing=routing
                )
                self.verification_issues.extend(issues)
                workflow.diagnostics.extend(diagnostics)
                stopped = next(
                    (
                        item.reason
                        for item in issues
                        if item.reason in {"cancelled", "hard_time_limit", "deadline"}
                    ),
                    None,
                )
                if stopped:
                    return self.abort(stopped)
                workflow.secondary_prs, workflow.excluded_prs = (
                    self.secondary_prs,
                    self.excluded_prs,
                )
                workflow.verification_issues = [
                    item for item in workflow.verification_issues if item.source_type != "pr"
                ] + self.verification_issues
                self._revision_limit = query.MAX_PR_REVISIONS
                return self._queue_field_repairs()
            self._accept_v2_cards(
                query.extract_pr_cards_v2(
                    workflow.query,
                    workflow.pull_requests,
                    workflow.model,
                    workflow.deadline,
                    routing=getattr(workflow, "model_routing", None),
                    **self._options(query.extract_pr_cards_v2),
                )
            )
            self._revision_limit = query.MAX_PR_REVISIONS
            return self._queue_field_repairs()
        self.candidate = workflow._draft(repair_fields=False)
        self._revision_limit = query.MAX_PR_REVISIONS if self.candidate.get("prDecisions") else 1
        return self._queue_field_repairs()

    def _queue_field_repairs(self):
        if self._v2_mode:
            self._field_repairs = deque([self._v2_repair_ids] if self._v2_repair_ids else [])
            return "repair_pr_fields" if self._field_repairs else "review_pr"
        failed = [
            row["sourceId"]
            for row in self.candidate.get("prProgress", [])
            if query._unavailable_pr_fields(row)
        ]
        self._field_repairs = deque(
            (failed[offset : offset + query.PR_BATCH_SIZE], False)
            for offset in range(0, len(failed), query.PR_BATCH_SIZE)
        )
        return "repair_pr_fields" if self._field_repairs else "review_pr"

    def _repair_pr_fields(self):
        """Repair one batch once; SAGE owns any qualitative follow-up call."""
        workflow = self.workflow
        if self._v2_mode:
            source_ids = self._field_repairs.popleft()
            cards = list({card.pr_id: card for card in [*self._v2_drafts, *self.pr_cards]}.values())
            self._accept_v2_cards(
                query.repair_pr_cards_v2(
                    workflow.query,
                    cards,
                    self._card_sources(),
                    workflow.model,
                    workflow.deadline,
                    routing=getattr(workflow, "model_routing", None),
                    source_ids=source_ids,
                    issues=self._v2_repair_issues,
                    decisions=workflow.pr_decisions,
                    **self._options(query.repair_pr_cards_v2),
                )
            )
            return "review_pr"
        source_ids, qualitative_only = self._field_repairs.popleft()
        selected = set(source_ids)
        part = {
            "prProgress": deepcopy(
                [row for row in self.candidate["prProgress"] if row["sourceId"] in selected]
            ),
            "_localRepairs": [],
        }
        sources = [source for source in workflow.evidence if source["id"] in selected]
        if {source["id"] for source in sources} != selected:
            raise query.CitationError("Field repair must retain every selected PR source")
        budget = workflow.deadline.budget("topic-pr-field-repair", 35, 90000)
        query._repair_pr_fields(
            part,
            deepcopy(part["prProgress"]),
            sources,
            workflow.model,
            workflow.deadline,
            budget,
            qualitative_only=qualitative_only,
            retry_qualitative=False,
        )
        written = {row["sourceId"]: row for row in self.candidate["prProgress"]}
        for row in part["prProgress"]:
            written[row["sourceId"]].update(row)
        workflow.diagnostics.extend(
            {**record, "action": "repair_pr_fields", "qualitativeOnly": qualitative_only}
            for record in part["_localRepairs"]
        )
        query.validate_citations(self.candidate, query._evidence_excerpts(workflow.evidence))
        remaining = [
            row["sourceId"] for row in part["prProgress"] if query._unavailable_pr_fields(row)
        ]
        if remaining and not qualitative_only:
            self._field_repairs.appendleft((remaining, True))
        return "repair_pr_fields" if self._field_repairs else "review_pr"

    def _review_pr(self):
        candidate = (
            query._direct_pr_review_v2(
                self.candidate,
                self.workflow.pull_requests,
                self.workflow.coverage["searchTerms"],
                **self._options(query._direct_pr_review_v2),
            )
            if self._v2_mode
            else self.candidate
        )
        self.review = self.workflow._review(candidate)
        if self._v2_mode:
            self.workflow.pr_assessments = self.review.get("prAssessments", [])
            self.workflow.last_reviewed = self.candidate, self.review, list(self.workflow.evidence)
        return "route_pr"

    def _route_pr(self):
        if self.review["approved"] or self.revisions >= self._revision_limit:
            return "finish_pr"
        evidence_requests = [
            issue["reason"]
            for issue in self.review["issues"]
            if issue["kind"] == "missing_evidence"
        ]
        if evidence_requests:
            self._supplement_context = "revision"
            self._supplement_reasons = evidence_requests
            self._supplement_proposed = self.review["supplementQueries"]
            return "plan_supplement"
        return "prepare_pr_revision"

    def _prepare_pr_revision(self):
        workflow = self.workflow
        if self._v2_mode and self._uncapped:
            self._stratify_supplement()
        prior_evidence = workflow.evidence
        workflow.evidence = query._synthesis_sources(
            workflow.coverage,
            workflow.papers,
            workflow.pull_requests,
            workflow.rounds[-1]["addedSourceIds"] if workflow.rounds else (),
            **({"v2_enabled": True} if self._v2_mode else {}),
        )
        # Re-ranking must preserve evidence cited by unchanged statements.
        retained_ids = {
            source_id
            for group in ("sections", "taxonomy", "gaps")
            for row in self.candidate.get(group, [])
            for source_id in row["sourceIds"]
        }
        selected_ids = {source["id"] for source in workflow.evidence}
        workflow.evidence.extend(
            source
            for source in prior_evidence
            if source["id"] in retained_ids and source["id"] not in selected_ids
        )
        workflow.revision_used = True
        workflow.revision_rounds += 1
        self.revisions += 1
        workflow._notify("revising")
        self.revision_issues = list(self.review["issues"])
        self.revision_issues.extend(
            {
                "kind": "scope_mismatch",
                "claim": row["sourceId"],
                "reason": row["reason"],
                "sourceIds": [row["sourceId"]],
                "relevanceObjection": True,
            }
            for row in self.review.get("prAssessments", [])
            if row["relevanceSupported"] is False
        )
        self.revision_issues.extend(
            {
                "kind": "unsupported_claim",
                "claim": row["sourceId"],
                "reason": row["reason"],
                "sourceIds": [row["sourceId"]],
            }
            for row in self.review.get("prAssessments", [])
            if row["verdict"] != "supported" and row["relevanceSupported"] is not False
        )
        return "revise_pr"

    def _revise_pr(self):
        if self._v2_mode:
            workflow = self.workflow
            known = {row["sourceId"] for row in self.candidate["prDecisions"]}
            targets = {
                row["sourceId"]
                for row in self.review.get("prAssessments", [])
                if row["verdict"] != "supported" or row["relevanceSupported"] is not True
            }
            targets.update(row["id"] for row in self._card_sources() if row["id"] not in known)
            self._accept_v2_cards(
                query.repair_pr_cards_v2(
                    workflow.query,
                    self.pr_cards,
                    self._card_sources(),
                    workflow.model,
                    workflow.deadline,
                    routing=getattr(workflow, "model_routing", None),
                    issues=self.revision_issues,
                    source_ids=targets,
                    decisions=workflow.pr_decisions,
                    **self._options(query.repair_pr_cards_v2),
                )
            )
            return "review_pr"
        self.candidate = self.workflow._revise(
            self.candidate, self.review, self.revision_issues, repair_fields=False
        )
        return self._queue_field_repairs()

    def _finish_pr(self):
        workflow = self.workflow
        try:
            if self._aborted:
                if workflow.last_reviewed is not None:
                    self.result = workflow._publish_supported(*workflow.last_reviewed)
            elif self.candidate is not None and self.review is not None:
                self.result = workflow._publish_supported(self.candidate, self.review)
                if self.missing and len(workflow.rounds) >= query.MAX_SUPPLEMENT_ROUNDS:
                    workflow.stop_reason = "supplement_limit"
        except query.MODEL_ERRORS as error:
            workflow.diagnostics.append(query.failure_diagnostic(error, "publishing"))
            workflow.review_status = "needs_review" if workflow.checks else "unavailable"
            workflow.stop_reason = (
                "citation_error" if isinstance(error, query.CitationError) else "review_unavailable"
            )
            self.result = None
        if self._aborted:
            workflow.stop_reason = self._abort_reason
        self._sync_pr_cards()
        self._finished = True
        return "prepare_research"

    def _resolve_merged_prs(self, cards):
        self.merged_prs = []
        index = None
        for card in cards.values():
            card.merged_companions = []
        for row in {p["id"]: p for p in self._merged_targets}.values():
            if row["id"] in cards:
                continue
            decision = self._triage_decisions.get(row["id"], row.get("triage", {}))
            target = decision.get("mergedInto")
            if target in cards and target != row["id"]:
                note = query.strip_prose_artifacts(
                    decision.get("relationNote") or decision.get("reason") or ""
                )
                if len(re.sub(r"\s", "", note)) < 8 or not re.search(r"[\u4e00-\u9fff]", note):
                    note = "与主变更属于同一机制的配套工作，已合并保留来源。"
                item = MergedCompanionItem(
                    source_id=row["id"],
                    source_type="pr",
                    title=row["title"],
                    repository=row["repository"],
                    number=row["number"],
                    url=row.get("url"),
                    relation_note=note,
                    merged_into=target,
                )
                cards[target].merged_companions.append(item)
                self.merged_prs.append(item)
            else:
                if index is None:
                    index = query.build_ascend_signal_index(self.workflow.pull_requests)
                row["triage"] = {**decision, "triageDecision": "supplement", "relevance": "related"}
                self._triage_decisions[row["id"]] = row["triage"]
                for published_decision in self.workflow.pr_decisions:
                    if published_decision["sourceId"] == row["id"]:
                        published_decision.update(row["triage"])
                item = query.build_secondary_pr_from_triage(row, row["triage"], ascend_index=index)
                if item is None:
                    source = row["title"] + " " + str(row.get("body") or row.get("summary") or "")
                    item = query.build_secondary_pr_from_triage(
                        row,
                        {
                            **row["triage"],
                            "oneLineSummary": query._fallback_light_summary(
                                source, paper=False
                            ).split("。")[0]
                            + "。",
                            "quoteExcerpt": row["title"],
                            "routeId": "related-engineering",
                        },
                        ascend_index=index,
                    )
                if item is not None:
                    self.secondary_prs.append(item)
                self._secondary_targets.append(row)
        merged_ids = {item.source_id for item in self.merged_prs}
        self._secondary_targets = list(
            {
                p["id"]: p
                for p in self._secondary_targets
                if p["id"] not in set(cards) | merged_ids
            }.values()
        )
        self.workflow.merged_items = [
            item for item in getattr(self.workflow, "merged_items", []) if item.source_type != "pr"
        ] + self.merged_prs

    def _sync_pr_cards(self):
        """Only publish cards whose prose survived the existing review boundary."""
        workflow = self.workflow
        published = (self.result or {}).get("prProgress", [])
        signed = {row["sourceId"] for row in published}
        cards = []
        if self._v2_mode:
            for value in (self.result or {}).get("prCards", []):
                try:
                    card = PRProgressCard.model_validate(value)
                    if (
                        card.pr_id in signed
                        and not card.is_placeholder
                        and not query.is_placeholder_pr_text(
                            card.problem, card.optimization, card.effects_and_limits_text
                        )
                        and not query.validate_card_prose(card)
                    ):
                        cards.append(card)
                except ValueError:
                    continue
        else:
            sources = {row["id"]: row for row in workflow.pull_requests}
            ascend_index = query.build_ascend_signal_index(workflow.pull_requests)
            for row in published:
                source = sources.get(row["sourceId"])
                if source is None:
                    continue
                try:
                    signals = source.get("ascendSignals") or query.infer_ascend_signals(
                        source, ascend_index=ascend_index
                    )
                    card = PRProgressCard(
                        pr_id=source["id"],
                        repository=source["repository"],
                        number=source["number"],
                        title=source["title"],
                        url=source["url"],
                        state=source.get("state", "open"),
                        merged_at=source.get("mergedAt"),
                        evidence_level=source.get("evidenceLevel", "pr_description"),
                        problem=row["problem"],
                        optimization=row["optimization"],
                        effects_and_limits=PREffectsAndLimits(
                            result_summary=row["effects_and_limits"],
                            experimental_conditions="实验条件保留在上方已审阅的原摘要中；旧版未单独拆分条件字段。",
                            limitations="适用边界以已审阅摘要为限，旧版投影不增加性能或硬件结论。",
                        ),
                        route_id=row.get("routeId", "legacy-engineering"),
                        evidence_refs=query._pr_card_evidence(source),
                        **signals,
                    )
                    # Legacy summaries were reviewed before V2 separated prose from quotes.
                    if not card.is_placeholder:
                        cards.append(card)
                except (ValueError, KeyError, TypeError):
                    continue
        if self._v2_mode:
            surviving = {card.pr_id for card in cards}
            ranked = query._prioritize_prs_v2(
                [row for row in workflow.pull_requests if row["id"] in surviving],
                workflow.coverage["searchTerms"],
                target_pool=self._max_cards,
            )
            order = {row["id"]: index for index, row in enumerate(ranked)}
            cards = sorted(cards, key=lambda card: order.get(card.pr_id, len(order)))[
                : self._max_cards
            ]
            signed = {card.pr_id for card in cards}
            deferred = surviving - signed if self._max_cards is not None else set()
            for decision in workflow.pr_decisions:
                if decision["sourceId"] in signed:
                    decision["cardStatus"] = "ok"
                    decision.pop("cardReason", None)
                elif decision["sourceId"] in deferred:
                    decision.update(
                        cardStatus="deferred",
                        cardReason=f"已生成卡片，超出本轮 {query.MAX_PR_CARDS_V2} 条核心卡片预算。",
                    )
                elif decision.get("cardStatus") == "ok":
                    decision.update(cardStatus="unreviewed", cardReason="卡片尚未通过独立审阅。")
            if self.result is not None:
                self.result["prDecisions"] = workflow.pr_decisions
                self.result["prProgress"] = [card.to_legacy_pr_progress() for card in cards]
        direct_ids = {
            row["sourceId"]
            for row in getattr(workflow, "pr_decisions", [])
            if row.get("relevance") == "direct"
            and row.get("triageDecision") != "merge"
            and (self._uncapped or row.get("cardStatus") != "deferred")
        }
        if not direct_ids:
            direct_ids.update(card.pr_id for card in cards)
        if self._v2_mode or direct_ids:
            self.retrieval_coverage.direct_pr_total = len(direct_ids)
            self.retrieval_coverage.dropped_shell_pr_count = len(
                direct_ids - {card.pr_id for card in cards}
            )
        self.pr_cards = workflow.pr_cards = cards
        if self._v2_mode and self._uncapped:
            self._resolve_merged_prs({card.pr_id: card for card in cards})
            if self.cancel_event is not None and self.cancel_event.is_set():
                self.stop_reason = "cancelled"
                self._aborted = True
            elif workflow.deadline.remaining <= 0:
                if self.stop_reason not in {"cancelled", "hard_time_limit"}:
                    self.stop_reason = query._work_stop_reason(workflow.deadline, self.cancel_event)
                self._aborted = True
            signed = {card.pr_id for card in cards}
            for source_id in direct_ids - signed:
                self._issue(
                    source_id,
                    "pr_card_validation",
                    self.stop_reason or "核心 PR 卡片未通过独立审阅或证据校验。",
                )
            for row in workflow.pull_requests:
                if row["id"] not in self._triage_decisions and row["id"] not in direct_ids:
                    self._issue(row["id"], "pr_triage", self.stop_reason or "PR 初筛未完成。")
            merged_ids = {item.source_id for item in self.merged_prs}
            secondary_ids = {item.pr_id for item in self.secondary_prs}
            remaining = [row for row in self._secondary_targets if row["id"] not in secondary_ids]
            if remaining and self.stop_reason == "cancelled":
                self._aborted = True
                self.retrieval_coverage.verification_complete = False
                self.verification_issues.extend(
                    VerificationIssueItem(
                        source_id=row["id"],
                        source_type="pr",
                        stage="secondary_pr_verification",
                        reason="cancelled",
                        retryable=True,
                    )
                    for row in remaining
                )
            elif remaining:
                stopped = query.Event()
                stopped.set()
                items, issues, _ = query.verify_secondary_prs_parallel(
                    workflow.query,
                    remaining,
                    None,
                    workflow.deadline,
                    ascend_prs=query.build_ascend_signal_index(workflow.pull_requests),
                    cancel_event=stopped,
                )
                for issue in issues:
                    issue.reason = self.stop_reason or "相关 PR 核验未完成。"
                self.secondary_prs.extend(items)
                self.verification_issues.extend(issues)
            self.secondary_prs = list(
                {
                    item.pr_id: item
                    for item in self.secondary_prs
                    if item.pr_id not in signed | direct_ids | merged_ids
                }.values()
            )
            secondary_ids = {item.pr_id for item in self.secondary_prs}
            self.excluded_prs = list(
                {
                    item.source_id: item
                    for item in self.excluded_prs
                    if item.source_id not in signed | direct_ids | merged_ids | secondary_ids
                }.values()
            )
            coverage = self.retrieval_coverage
            coverage.checking_mode, coverage.uncapped_mode = "tiered_full", True
            prefiltered_ids = {item.source_id for item in self._prefiltered_excluded}
            coverage.pr_candidates_total = len(
                {row["id"] for row in workflow.pull_requests} | prefiltered_ids
            )
            coverage.pr_prefiltered_count = len(prefiltered_ids)
            coverage.pr_window_days = getattr(workflow, "pr_window_days", None)
            coverage.pr_historical_backfill_used = getattr(
                workflow, "pr_historical_backfill_used", None
            )
            coverage.merged_prs_count = len(self.merged_prs)
            coverage.core_prs_total, coverage.core_prs_carded = len(direct_ids), len(cards)
            coverage.secondary_prs_total = len(self._secondary_targets)
            coverage.secondary_prs_verified = sum(
                item.check_status == "verified" for item in self.secondary_prs
            )
            coverage.excluded_prs_count = len(self.excluded_prs)
            complete = (
                not self._aborted
                and self.stop_reason not in {"hard_time_limit", "deadline", "cancelled"}
                and coverage.secondary_prs_verified == len(self._secondary_targets)
                and len(self.secondary_prs) == len(self._secondary_targets)
                and all(
                    row.get("relevance") != "pending" for row in self._triage_decisions.values()
                )
                and len(self._triage_decisions) == len(workflow.pull_requests)
            )
            coverage.verification_complete = (
                coverage.verification_complete is not False and complete
            )
            coverage.stop_reason = self.stop_reason or coverage.stop_reason
            workflow.secondary_prs, workflow.excluded_prs = self.secondary_prs, self.excluded_prs
            workflow.verification_issues = [
                item for item in workflow.verification_issues if item.source_type != "pr"
            ] + self.verification_issues
            workflow.retrieval_coverage = coverage
            if self.stop_reason:
                workflow.stop_reason = self.stop_reason
            self._emit(
                stage="finish_pr",
                prsCoreDone=len(cards),
                prsSecondaryDone=coverage.secondary_prs_verified,
            )
        if self.result is not None:
            self.result["prCards"] = [card.model_dump(mode="json", by_alias=True) for card in cards]
