"""One PR workflow action per SAGE node, with explicit feedback transitions."""

from collections import deque
from copy import deepcopy

from . import query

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

    def __init__(self, workflow):
        self.workflow = workflow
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

    def step(self, action):
        if action not in PR_ACTIONS or action != self.next_action or self._finished:
            raise ValueError("PR action must match the current session transition")
        try:
            if action != "finish_pr":
                self.workflow.deadline.check()
            next_action = getattr(self, "_" + action)()
        except query.MODEL_ERRORS as error:
            next_action = self._failed(action, error)
        self.next_action = next_action
        return next_action

    def abort(self, reason):
        if self._finished:
            return "prepare_research"
        workflow = self.workflow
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
        if workflow.model is None:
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

    def _draft_pr(self):
        workflow = self.workflow
        workflow.evidence = query._synthesis_sources(
            workflow.coverage, workflow.papers, workflow.pull_requests
        )
        workflow._notify("synthesizing")
        self.candidate = workflow._draft(repair_fields=False)
        self._revision_limit = query.MAX_PR_REVISIONS if self.candidate.get("prDecisions") else 1
        return self._queue_field_repairs()

    def _queue_field_repairs(self):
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
        self.review = self.workflow._review(self.candidate)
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
        prior_evidence = workflow.evidence
        workflow.evidence = query._synthesis_sources(
            workflow.coverage,
            workflow.papers,
            workflow.pull_requests,
            workflow.rounds[-1]["addedSourceIds"] if workflow.rounds else (),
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
        self._finished = True
        return "prepare_research"
