from sage_vllm_daily.agents.search import SearchAgent
from sage_vllm_daily.review.fakes import demo_agents
from sage_vllm_daily.review.loop import (
    _search_round,
)
from sage_vllm_daily.runtime.card import _AgentNode, _finish_round
from sage_vllm_daily.schemas import card_paper


class SearchAgentNode(_AgentNode):
    def make_agent(self, message):
        if self.demo:
            return demo_agents(message.card, message.budget)[1]
        handoff_cutoff = message.context.batch.get("evidence_as_of")
        cutoffs = [cutoff for cutoff in (self.as_of, handoff_cutoff) if cutoff is not None]
        return SearchAgent(
            self.config,
            budget=message.budget,
            trace=message.context.batch["trace"],
            as_of=min(cutoffs) if cutoffs else None,
        )

    def step(self, message):
        issues = [issue for issue in message.verdict.issues if issue.target == "search"]
        if self.targeted_rework:
            issues = [
                issue for issue in issues if issue.needs_evidence and issue.severity != "minor"
            ]
        if issues:
            reason = _search_round(
                message.card,
                issues,
                self.agent(message),
                message.budget,
                message.round,
                message.empty_searches,
                message.record,
            )
            new_paper_text = card_paper(message.card) is not None and any(
                row["source_type"] in {"arxiv_table", "arxiv_section"}
                for row in message.record["added_evidence"]
            )
            # One new experiment passage can answer several issues. Only the
            # re-analysis and the subsequent independent review can establish
            # whether a missing setup or comparison is supported.
            if (
                self.targeted_rework
                and not new_paper_text
                and any(not row["found"] for row in message.record["search_outcomes"])
            ):
                reason = "no_new_evidence: targeted search did not resolve every blocking gap"
            if reason is not None:
                return _finish_round(message, reason)
        return message
