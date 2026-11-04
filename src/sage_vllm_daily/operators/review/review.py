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
    ReviewVerdict,
    card_content_hash,
)


class ReviewAgentNode(_AgentNode):
    def __init__(self, *args, section_agent=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.section_agent = section_agent

    def make_agent(self, message):
        if self.demo:
            return CompositeReviewer(profile=self.profile)
        if self.config is None:
            raise ValueError("Live review requires model configuration")
        if message.run_id not in self.connections:
            self.connections[message.run_id] = LLMClient(
                self.config, trace=message.context.batch["trace"]
            )
        return CompositeReviewer(
            _BudgetReviewer(
                LLMReviewer(self.connections[message.run_id], profile=self.profile),
                message.budget,
            ),
            profile=self.profile,
        )

    def step(self, message):
        _begin_round(message)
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
        if not isinstance(reviewer, CompositeReviewer):
            reviewer = CompositeReviewer(reviewer, profile=self.profile)
        elif self.profile is not None:
            reviewer = CompositeReviewer(reviewer.llm, profile=self.profile)
        verdict = reviewer.review(message.card, message.round)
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
        if reason is not None or message.verdict.decision in {"pass", "escalate"}:
            return _finish_round(message, reason)
        message.seen_content.add(content)
        return message
