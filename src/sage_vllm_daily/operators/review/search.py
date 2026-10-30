from sage_vllm_daily.agents.search import SearchAgent
from sage_vllm_daily.review.fakes import demo_agents
from sage_vllm_daily.review.loop import (
    _search_round,
)
from sage_vllm_daily.runtime.card import _AgentNode, _finish_round


class SearchAgentNode(_AgentNode):
    def make_agent(self, message):
        if self.demo:
            return demo_agents(message.card, message.budget)[1]
        return SearchAgent(
            self.config,
            budget=message.budget,
            trace=message.context.batch["trace"],
            as_of=self.as_of,
        )

    def step(self, message):
        issues = [issue for issue in message.verdict.issues if issue.target == "search"]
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
            if reason is not None:
                return _finish_round(message, reason)
        return message
