"""Pure sequential reference for the graph's per-card review state machine.

Agents must share the supplied Budget and charge real token/tool usage themselves.
The loop checks that budget and the guard limits before and after every operation.
Without an LLM, CompositeReviewer provides explicitly rule-only claim checks;
these are not semantic verification or approval for publication.
"""

from collections.abc import Iterable
from typing import Protocol

from sage_vllm_daily.agents.harness import Budget, BudgetExceeded
from sage_vllm_daily.contracts.report_sections import classification_claim
from sage_vllm_daily.evidence_upgrade import UPGRADE, merge_same_locator
from sage_vllm_daily.review.profile import ReportProfile
from sage_vllm_daily.review.rules import rule_review
from sage_vllm_daily.schemas import (
    ClaimCheck,
    EvidenceCard,
    EvidenceCardV2,
    EvidenceItem,
    LoopGuardConfig,
    ReviewIssue,
    ReviewVerdict,
    SearchOutcome,
    card_content_hash,
)

Card = EvidenceCard | EvidenceCardV2


class Reviewer(Protocol):
    def review(self, card: Card, round: int) -> ReviewVerdict: ...


class Searcher(Protocol):
    def search(
        self, card: Card, issues: list[ReviewIssue], round: int
    ) -> tuple[list[EvidenceItem], list[SearchOutcome]]: ...


class Researcher(Protocol):
    def revise(
        self, card: Card, issues: list[ReviewIssue], evidence: list[EvidenceItem]
    ) -> Card: ...


def _claims(card: Card) -> list[tuple[str, str, list[str]]]:
    relevant = card.analysis.relevant if isinstance(card, EvidenceCard) else card.relevant
    if not relevant:
        # Irrelevant cards assert only a relevance decision, not performance claims.
        # LLMReviewer enforces coverage of its single relevance unit separately.
        return []
    if isinstance(card, EvidenceCard):
        ids = [
            item.item_id
            for item in card.evidence_items
            if any(quote in item.text for quote in card.analysis.evidence_quotes)
        ]
        claims = [
            (field, text, ids)
            for field, text in (
                ("problem", card.analysis.problem),
                ("mechanism", card.analysis.mechanism),
                ("performance", card.analysis.performance_summary),
            )
            if text and text.strip()
        ]
        if card.report_section is not None:
            claims.append(
                (
                    "report_section",
                    classification_claim(card.report_section),
                    card.report_section.evidence_item_ids,
                )
            )
        return claims
    claims = [("problem", card.problem.text, card.problem.evidence_ids)] + [
        (field, claim.text, claim.evidence_ids)
        for field, claims in (("mechanism", card.mechanism), ("performance", card.effects))
        for claim in claims
    ]
    if card.report_section is not None:
        claims.append(
            (
                "report_section",
                classification_claim(card.report_section),
                card.report_section.evidence_item_ids,
            )
        )
    return claims


def _clean_review_input(card: Card) -> Card:
    view = card.model_copy(deep=True)
    view.review_history = []
    view.revision_notes = {}
    view.final_status, view.review_status = "pending", "needs_review"
    return view


def _merge_issues(issues: Iterable[ReviewIssue]) -> list[ReviewIssue]:
    # Preserve both layers, even when their fingerprints are identical. Namespaced
    # IDs avoid a model accidentally reusing a rule ID and suppressing that rule.
    merged = {}
    for issue in issues:
        key = (issue.source, issue.fingerprint)
        previous = merged.get(key)
        rank = {"minor": 0, "major": 1, "blocker": 2}
        if previous is None or rank[issue.severity] > rank[previous.severity]:
            merged[key] = issue.model_copy(
                update={"issue_id": f"{issue.source}-{issue.fingerprint}"}, deep=True
            )
    return list(merged.values())


def _gate(card: Card, verdict: ReviewVerdict, rules: list[ReviewIssue]) -> ReviewVerdict:
    """Fail closed on rule failures, omitted claims, unknown IDs and partial scope."""
    from sage_vllm_daily.contracts.report_sections import valid_section_verification

    if valid_section_verification(card):
        section_check = ClaimCheck(
            field="report_section",
            claim=classification_claim(card.report_section),
            verdict="supported",
            evidence_item_ids=card.report_section.evidence_item_ids,
        )
        verdict = verdict.model_copy(
            update={
                "claim_checks": [c for c in verdict.claim_checks if c.field != "report_section"]
                + [section_check],
            }
        )
    issues = list(rules) + list(verdict.issues)
    available = {item.item_id for item in card.evidence_items}
    limitations = card.analysis.limitations if isinstance(card, EvidenceCard) else card.limitations
    checks = {(check.field, check.claim): check for check in verdict.claim_checks}
    for field, claim, _ in _claims(card):
        check = checks.get((field, claim))
        valid = check is not None and check.verdict != "unsupported"
        if valid:
            valid = bool(check.evidence_item_ids) and set(check.evidence_item_ids) <= available
        if valid and check.verdict == "partial":
            # T1 has no limitation reference on ClaimCheck. Require an explicit
            # claim-linked limitation rather than accepting any generic caveat.
            valid = any(claim in text and text.strip() != claim.strip() for text in limitations)
        if field == "report_section":
            valid = valid and check.verdict == "supported"
        if not valid:
            issues.append(
                ReviewIssue(
                    issue_id="claim-coverage",
                    card_id=card.card_id,
                    field=field,
                    claim=claim,
                    issue_type="unsupported",
                    severity="major",
                    target="research",
                    source="rule",
                )
            )
    issues = _merge_issues(issues)
    # Minor rule issues (an undisclosed condition the card records) stay visible but
    # do not block; any blocker/major from either layer does.
    blocked = any(i.severity in {"blocker", "major"} for i in [*rules, *issues])
    blocked |= any(check.verdict == "unsupported" for check in verdict.claim_checks)
    decision = verdict.decision
    if decision == "pass" and blocked:
        decision = "revise"
    return ReviewVerdict(
        card_id=card.card_id,
        round=verdict.round,
        decision=decision,
        issues=issues,
        claim_checks=verdict.claim_checks,
        escalate_reason=verdict.escalate_reason if decision == "escalate" else None,
    )


class CompositeReviewer:
    def __init__(
        self,
        llm: Reviewer | None = None,
        *,
        profile: ReportProfile | None = None,
        rule_applicability=None,
    ):
        self.llm = llm
        self.profile = profile or ReportProfile()
        self.rule_applicability = rule_applicability

    def review(self, card: Card, round: int) -> ReviewVerdict:
        # Rules are code and may read the card's own review history (e.g. whether a
        # condition was already searched for). The LLM gets a clean, independent view.
        view = _clean_review_input(card)
        rules = rule_review(card, profile=self.profile)
        if self.llm is not None:
            verdict = (
                self.llm.review(view, round)
                if self.rule_applicability is None
                else self.rule_applicability.call_native(view, round, native_reviewer=self.llm)
            )
            if verdict.card_id != card.card_id or verdict.round != round:
                raise ValueError("Reviewer returned a different card or round")
        else:
            checks = [
                ClaimCheck(
                    field=field,
                    claim=claim,
                    verdict="supported"
                    if ids and not any(i.field == field for i in rules)
                    else "unsupported",
                    evidence_item_ids=ids,
                )
                for field, claim, ids in _claims(card)
                if field != "report_section"
            ]
            verdict = ReviewVerdict(
                card_id=card.card_id,
                round=round,
                decision="revise"
                if any(i.severity in {"blocker", "major"} for i in rules)
                or any(c.verdict == "unsupported" for c in checks)
                else "pass",
                issues=[],
                claim_checks=checks,
            )
        if self.rule_applicability is None:
            return _gate(card, verdict, rules)
        rules = self.rule_applicability.resolve(card, verdict, rules, native_reviewer=self.llm)
        result = _gate(card, verdict, rules)
        self.rule_applicability.record_result(card, result)
        return result


def _append_evidence(card: Card, items: list[EvidenceItem]) -> list[str]:
    by_locator = {item.locator: item for item in card.evidence_items}
    by_id = {item.item_id: item for item in card.evidence_items}
    added = []
    for item in items:
        item = EvidenceItem.model_validate(item.model_dump())
        current = by_locator.get(item.locator)
        if current is not None:
            action, merged, _ = merge_same_locator(current, item)
            if action != UPGRADE:
                continue  # Keep the first observed contents, ID and retrieval time.
            merged = merged.model_copy(update={"retrieved_round": card.round}, deep=True)
            card.evidence_items[card.evidence_items.index(current)] = merged
            if isinstance(card, EvidenceCard):
                card.report_content = None
            if card.report_section is not None:
                card.report_section.status = (
                    "proposed" if card.report_section.section_id else "needs_review"
                )
            by_locator[item.locator] = by_id[merged.item_id] = merged
            added.append(merged.item_id)
            continue
        if item.item_id in by_id:
            raise ValueError("Evidence ID reused for a different locator")
        item = item.model_copy(update={"retrieved_round": card.round}, deep=True)
        card.evidence_items.append(item)
        if isinstance(card, EvidenceCard):
            card.report_content = None
        if card.report_section is not None:
            card.report_section.status = (
                "proposed" if card.report_section.section_id else "needs_review"
            )
        by_locator[item.locator] = by_id[item.item_id] = item
        added.append(item.item_id)
    return added


def _guard_reason(guard, budget, verdict, unchanged, content, seen_content, round, empty_searches):
    """Shared priority and pass semantics for reference and graph execution."""
    budget.check()
    if verdict.decision in {"pass", "escalate"}:
        return None
    if unchanged >= guard.no_progress_rounds:
        return "no_progress: consecutive issue fingerprint sets are unchanged"
    if content in seen_content:
        return "oscillation: analysis content repeats a previous round"
    if round >= guard.max_rounds:
        return "max_rounds: review safety ceiling reached"
    return _exhaustion_reason(empty_searches)


def _exhaustion_reason(empty_searches):
    exhausted = [key for key, count in empty_searches.items() if count >= 2]
    if exhausted:
        return "search_exhausted: two searches returned no new evidence for " + exhausted[-1]
    return None


def _search_round(card, search_issues, searcher, budget, round, empty_searches, record):
    budget.check()
    items, outcomes = searcher.search(
        card.model_copy(deep=True),
        [i.model_copy(deep=True) for i in search_issues],
        round,
    )
    added = _append_evidence(card, items)
    record["added_evidence"] = [
        i.model_dump(mode="json") for i in card.evidence_items if i.item_id in added
    ]
    outcome_map = {outcome.issue_id: outcome for outcome in outcomes}
    if len(outcome_map) != len(outcomes) or set(outcome_map) != {i.issue_id for i in search_issues}:
        raise ValueError("Search must return exactly one outcome per issue")
    for issue in search_issues:
        outcome = outcome_map[issue.issue_id]
        # Count actual new locators, never the searcher's found flag.
        new_ids = [key for key in outcome.new_item_ids if key in added]
        record["search_outcomes"].append(
            outcome.model_copy(update={"new_item_ids": new_ids, "found": bool(new_ids)}).model_dump(
                mode="json"
            )
        )
        if issue.needs_evidence:
            empty_searches[issue.fingerprint] = (
                0 if new_ids else empty_searches.get(issue.fingerprint, 0) + 1
            )
    budget.check()
    return _exhaustion_reason(empty_searches)


def _revise_round(card, verdict, researcher, budget):
    budget.check()
    revision_input = card.model_copy(deep=True)
    if isinstance(revision_input, EvidenceCard):
        # The revision agent must not carry stale prose through an analysis edit.
        revision_input.report_content = None
    revised = researcher.revise(
        revision_input,
        [i.model_copy(deep=True) for i in verdict.issues],
        [i.model_copy(deep=True) for i in card.evidence_items],
    )
    if type(revised) is not type(card) or revised.card_id != card.card_id:
        raise ValueError("Researcher changed the card identity/type")
    if isinstance(card, EvidenceCard) and revised.event != card.event:
        raise ValueError("Researcher changed the original event")
    revised = revised.model_copy(deep=True)
    if isinstance(card, EvidenceCard):
        revised.report_content = card.report_content if revised.analysis == card.analysis else None
        if revised.analysis != card.analysis and revised.report_section is not None:
            revised.report_section.status = (
                "proposed" if revised.report_section.section_id else "needs_review"
            )
    elif revised.report_section is not None:
        semantic_fields = {
            "problem",
            "mechanism",
            "effects",
            "measurements",
            "no_measurement_reason",
            "limitations",
            "unknowns",
            "relevant",
            "relevance_reason",
            "category",
        }
        if revised.model_dump(include=semantic_fields) != card.model_dump(include=semantic_fields):
            revised.report_section.status = (
                "proposed" if revised.report_section.section_id else "needs_review"
            )
    if revised.report_section != card.report_section and revised.report_section is not None:
        revised.report_section.status = (
            "proposed" if revised.report_section.section_id else "needs_review"
        )
    # Loop state and evidence are owned by the loop, not the agent.
    for name in (
        "round",
        "review_history",
        "evidence_items",
        "final_status",
        "review_status",
    ):
        setattr(revised, name, getattr(card, name))
    card = type(card).model_validate(revised.model_dump())
    return card


def _error_reason(error, node):
    # Exception messages can contain credentials, source text or model responses.
    if isinstance(error, BudgetExceeded):
        return f"budget: {error.resource} limit reached"
    return f"node_error: {node} ({type(error).__name__})"


def _finalize_round(card, verdict, round, budget, record, reason=None):
    """Commit one validated replay record atomically in either executor."""
    card = card.model_copy(deep=True)
    if verdict is None:
        verdict = ReviewVerdict(
            card_id=card.card_id,
            round=round,
            decision="revise",
            issues=card.review_history[-1].issues if card.review_history else [],
            claim_checks=[],
        )
    if reason is not None:
        record["guard"] = reason.split(":", 1)[0]
        verdict = verdict.model_copy(update={"decision": "escalate", "escalate_reason": reason})
    if verdict.decision == "pass":
        card.final_status, card.review_status = "passed", "auto_passed"
        if card.report_section is not None:
            checked = next(
                (
                    c
                    for c in verdict.claim_checks
                    if c.field == "report_section"
                    and c.claim == classification_claim(card.report_section)
                    and c.verdict == "supported"
                ),
                None,
            )
            if checked and card.report_section.section_id is not None:
                card.report_section.evidence_item_ids = list(
                    dict.fromkeys(checked.evidence_item_ids)
                )
                card.report_section.status = "confirmed"
    elif verdict.decision == "escalate":
        card.final_status, card.review_status = "escalated", "escalated"
    card.review_history.append(verdict)
    card = type(card).model_validate(card.model_dump())
    record.update(
        verdict=verdict.model_dump(mode="json"),
        after=card.model_dump(mode="json"),
        usage=budget.used,
    )
    return card


def run_review_loop(
    card: Card,
    reviewer: Reviewer,
    searcher: Searcher,
    researcher: Researcher,
    guard: LoopGuardConfig,
    budget: Budget,
    *,
    review_log: list[dict] | None = None,
    section_classifier=None,
) -> Card:
    """Return a finalized copy; optionally append one replay record per round.

    Fresh pending cards only: restart/resume needs persisted guard state, which T1
    does not yet model. no_progress_rounds counts identical consecutive verdicts.
    Guard priority is budget, no_progress, oscillation, max_rounds; exhaustion is
    evaluated immediately after search. Passing review precedes content guards.
    """
    card = type(card).model_validate(card.model_dump())
    if card.final_status != "pending" or card.review_history or card.round:
        raise ValueError("Review loop requires a fresh pending card")
    if budget.card_id != card.card_id:
        raise ValueError("Budget belongs to another card")
    # Apply the tighter limits to the shared harness budget so tools/LLM calls
    # enforce them inside an agent, not only when that agent returns.
    budget.max_tokens = min(budget.max_tokens, guard.max_tokens_per_card)
    budget.max_tool_calls = min(budget.max_tool_calls, guard.max_tool_calls_per_card)
    budget.max_seconds = min(budget.max_seconds, guard.max_seconds_per_card)
    unique = {}
    for item in card.evidence_items:
        unique.setdefault(item.locator, item)
    card.evidence_items = list(unique.values())
    composite = reviewer if isinstance(reviewer, CompositeReviewer) else CompositeReviewer(reviewer)
    if (
        section_classifier is None
        and hasattr(researcher, "section_classifier")
        and (
            card.report_section is not None
            or getattr(getattr(composite, "profile", None), "required_report_taxonomy", None)
            is not None
        )
    ):
        section_classifier = researcher.section_classifier(card.card_id)
        # Direct callers may construct a ResearchAgent without a budget. The
        # reference loop must still charge its existing cumulative card budget.
        section_classifier.budget = budget
    previous_fingerprints = None
    unchanged = 0
    seen_content = set()
    empty_searches: dict[str, int] = {}

    for round in range(1, guard.max_rounds + 1):
        card.round = budget.round = round
        before = _clean_review_input(card).model_dump(mode="json")
        verdict = None
        record = {
            "card_id": card.card_id,
            "round": round,
            "before": before,
            "search_outcomes": [],
            "added_evidence": [],
            "guard": None,
        }
        reason = None
        node = "ReviewAgentNode"
        try:
            budget.check()
            if section_classifier is not None:
                from sage_vllm_daily.contracts.report_sections import valid_section_verification

                if not valid_section_verification(card):
                    card = section_classifier.verify(card)
                    record["section_review"] = card.report_section.model_dump(mode="json")
                    budget.check()
            verdict = composite.review(card, round)
            verdict = ReviewVerdict.model_validate(verdict.model_dump())
            record["review_verdict"] = verdict.model_dump(mode="json")
            budget.check()
            fingerprints = frozenset(i.fingerprint for i in verdict.issues)
            unchanged = unchanged + 1 if fingerprints == previous_fingerprints else 1
            previous_fingerprints = fingerprints
            content = card_content_hash(card)
            if verdict.decision == "pass":
                card.final_status, card.review_status = "passed", "auto_passed"
            elif verdict.decision != "escalate":
                reason = _guard_reason(
                    guard, budget, verdict, unchanged, content, seen_content, round, empty_searches
                )
                if reason is None:
                    seen_content.add(content)
                    search_issues = [i for i in verdict.issues if i.target == "search"]
                    if search_issues:
                        node = "SearchAgentNode"
                        reason = _search_round(
                            card, search_issues, searcher, budget, round, empty_searches, record
                        )
                    if reason is None:
                        node = "ResearchAgentNode"
                        card = _revise_round(card, verdict, researcher, budget)
                        budget.check()
        except Exception as error:
            reason = _error_reason(error, node)
        try:
            card = _finalize_round(card, verdict, round, budget, record, reason)
        except (ValueError, TypeError, AttributeError) as error:
            # Invalid review references cannot prevent a terminal escalation.
            card = _finalize_round(card, None, round, budget, record, _error_reason(error, node))
        if review_log is not None:
            review_log.append(record)
        if card.final_status != "pending":
            return card
    raise AssertionError("max_rounds guard failed to finalize the card")
