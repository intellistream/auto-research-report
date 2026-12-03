from sage_vllm_daily.agents import LLMClient
from sage_vllm_daily.review.evidence_completeness import completeness
from sage_vllm_daily.review.llm_reviewer import LLMReviewer
from sage_vllm_daily.review.loop import (
    CompositeReviewer,
    _guard_reason,
)
from sage_vllm_daily.runtime.card import _AgentNode, _begin_round, _BudgetReviewer, _finish_round
from sage_vllm_daily.schemas import (
    EvidenceCard,
    EvidenceCardV2,
    PullRequestSubject,
    ReviewIssue,
    ReviewVerdict,
    card_content_hash,
    card_paper,
)


class ReviewAgentNode(_AgentNode):
    def __init__(
        self,
        *args,
        section_agent=None,
        defer_reader_rework=False,
        before_first_review_hook=None,
        rule_applicability=None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.section_agent = section_agent
        self.defer_reader_rework = defer_reader_rework
        self.before_first_review_hook = before_first_review_hook
        self.rule_applicability = rule_applicability

    def make_agent(self, message):
        if self.demo:
            return CompositeReviewer(profile=self.profile)
        if self.config is None:
            raise ValueError("Live review requires model configuration")
        if message.run_id not in self.connections:
            self.connections[message.run_id] = LLMClient(
                self.config, trace=message.context.batch["trace"]
            )
        options = {"profile": self.profile}
        if self.rule_applicability is not None:
            options["rule_applicability"] = self.rule_applicability
        return CompositeReviewer(
            _BudgetReviewer(
                LLMReviewer(
                    self.connections[message.run_id],
                    profile=self.profile,
                    check_positive_relevance=self.targeted_rework,
                    compact_legacy_groups=self.targeted_rework,
                ),
                message.budget,
            ),
            **options,
        )

    def step(self, message):
        _begin_round(message)
        if message.round == 1 and self.before_first_review_hook is not None:
            self.before_first_review_hook(message)
        message.budget.check()
        from sage_vllm_daily.agents.section import SectionClassifier
        from sage_vllm_daily.contracts.report_sections import valid_section_verification

        if (
            isinstance(message.card, (EvidenceCard, EvidenceCardV2))
            and not self.demo
            and (self.section_agent is not None or self.config is not None)
            and not valid_section_verification(message.card)
        ):
            classifier = self.section_agent or SectionClassifier(
                self.config, budget=message.budget, trace=message.context.batch["trace"]
            )
            message.card = classifier.verify(message.card)
            message.record["section_review"] = message.card.report_section.model_dump(mode="json")
            message.budget.check()
        reviewer = self.agent(message)
        applicability = self.rule_applicability
        if applicability is None and isinstance(reviewer, CompositeReviewer):
            applicability = getattr(reviewer, "rule_applicability", None)
        options = {"profile": self.profile}
        if applicability is not None:
            options["rule_applicability"] = applicability
        if not isinstance(reviewer, CompositeReviewer):
            reviewer = CompositeReviewer(reviewer, **options)
        elif self.profile is not None or applicability is not None:
            options["profile"] = self.profile or reviewer.profile
            reviewer = CompositeReviewer(reviewer.llm, **options)
        verdict = reviewer.review(message.card, message.round)
        if self.targeted_rework:
            verdict = _request_paper_body(message.card, verdict)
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
        blocked, note = completeness(message.context.batch, message.card)
        if note is not None:
            message.record["evidence_completeness"] = note
        # A card whose event received no admissible evidence is not grounded, so it
        # may not pass automatically; anything that cannot pass lands in human review.
        if reason is None and blocked is not None and message.verdict.decision == "pass":
            reason = blocked
        if self.targeted_rework and reason is None and message.verdict.decision == "revise":
            reason = _targeted_rework_reason(message)
            if reason is None and self.defer_reader_rework and _can_defer_reader_rework(message):
                reason = (
                    "source_bound_reader_rework: "
                    "defer archived prose repair to independent reader verification"
                )
        if reason is not None or message.verdict.decision in {"pass", "escalate"}:
            return _finish_round(message, reason)
        message.seen_content.add(content)
        return message


def _request_paper_body(card, verdict):
    """A relevant abstract starts analysis; the report can use measured results."""
    if (
        verdict.decision == "escalate"
        or not isinstance(card, EvidenceCard)
        or card_paper(card) is None
        or not card.analysis.relevant
        or any(item.source_type in {"arxiv_section", "arxiv_table"} for item in card.evidence_items)
    ):
        return verdict
    if any(issue.target == "search" and issue.needs_evidence for issue in verdict.issues):
        # The planned evidence search already reads experiment tables and text.
        return verdict
    issue = ReviewIssue(
        issue_id="paper-primary-experiment",
        card_id=card.card_id,
        field="performance",
        claim="摘要无法单独核对论文主结果、对照和实验条件；补查原文。",
        issue_type="evidence_gap",
        severity="major",
        target="search",
        source="rule",
        search_hint="paper_tables paper_sections 论文主实验、效果图正文及实验设置",
    )
    return verdict.model_copy(update={"decision": "revise", "issues": [*verdict.issues, issue]})


def _targeted_rework_reason(message):
    if message.round >= 2:
        return "max_rounds: one targeted repair was already attempted"
    blockers = [issue for issue in message.verdict.issues if issue.severity != "minor"]
    if any(issue.field == "relevance" for issue in blockers):
        return "relevance_disputed: source eligibility requires review"
    available = {item.item_id for item in message.card.evidence_items}
    anchored = {
        (check.field, check.claim)
        for check in message.verdict.claim_checks
        if available.intersection(check.evidence_item_ids)
    }
    searchable = {(issue.field, issue.claim) for issue in blockers if issue.needs_evidence}
    section = message.card.report_section
    if not blockers or any(
        not (
            issue.needs_evidence
            or (
                issue.target == "research"
                and (
                    (issue.field, issue.claim) in anchored | searchable
                    or _legacy_rule_anchor(message.card, issue, anchored)
                    or (
                        issue.field == "report_section"
                        and section is not None
                        and available.intersection(section.evidence_item_ids)
                    )
                )
            )
        )
        for issue in blockers
    ):
        return "unanchored_repair: a blocking issue has no actionable source anchor"
    return None


def _can_defer_reader_rework(message):
    """The first review ran. Only defer rephrasing with full bound body and diff."""
    from sage_vllm_daily.contracts.report_sections import valid_section_verification

    card = message.card
    if not isinstance(card, EvidenceCard) or not card.analysis.relevant:
        return False
    event = card.event
    if (
        not isinstance(event, PullRequestSubject)
        or event.provenance != "github"
        or event.status != "merged"
    ):
        return False
    patch = event.version.patch
    if patch is None or not patch.files_with_patch or patch.unavailable:
        return False
    if not valid_section_verification(card):
        return False
    before = message.record["before"].get("report_section") or {}
    if before.get("section_id") != card.report_section.section_id:
        return False
    batch = message.context.batch
    blocked, _ = completeness(batch, card)
    if blocked is not None:
        return False
    attachments = {
        (attachment.item.source_type, attachment.material_id)
        for attachment in batch.get("evidence", ())
        if attachment.event_id == card.card_id
        and attachment.record_id == event.subject_id
        and attachment.response_id
        and not attachment.truncated
        and attachment.source_excerpt is None
    }
    if ("diff", patch.material_id) not in attachments or not any(
        source_type == "pr_body" for source_type, _ in attachments
    ):
        return False
    blockers = [issue for issue in message.verdict.issues if issue.severity != "minor"]
    return bool(blockers) and all(
        issue.target == "research"
        and issue.field in {"performance", "conditions", "limitations"}
        and issue.issue_type in {"condition_missing", "number_mismatch", "overclaim"}
        for issue in blockers
    )


def _legacy_rule_anchor(card, issue, anchored):
    """Relate a rule diagnostic to the reviewed legacy performance assertion."""
    if not isinstance(card, EvidenceCard) or issue.source != "rule":
        return False
    claim = card.analysis.performance_summary
    if not claim or ("performance", claim) not in anchored:
        return False
    if issue.field == "conditions" and issue.issue_type == "condition_missing":
        # RuleReview writes the exact claim followed by the missing condition.
        return issue.claim.startswith(claim + "：")
    if issue.field != "performance":
        return False
    if issue.issue_type == "number_mismatch":
        prefix, separator, assertion = issue.claim.partition("：")
        return bool(
            separator
            and prefix.startswith(("数字或单位无证据支持 [", "收益方向与基线/新值相反"))
            and assertion.strip()
            and assertion in claim
        )
    return (
        issue.issue_type == "condition_missing"
        and issue.claim.startswith("指标名称不完整：")
        and issue.claim.endswith("：" + claim)
    )
