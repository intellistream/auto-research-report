from sage_vllm_daily.agents.research import ResearchAgent
from sage_vllm_daily.review.fakes import demo_agents
from sage_vllm_daily.review.loop import (
    _revise_round,
)
from sage_vllm_daily.runtime.card import _AgentNode, _finish_round


class ResearchAgentNode(_AgentNode):
    def make_agent(self, message):
        if self.demo:
            # Build the script from the original pre-search card, as in the reference.
            original = type(message.card).model_validate(
                message.review_log[0]["before"] if message.review_log else message.record["before"]
            )
            return demo_agents(original, message.budget)[2]
        return ResearchAgent(
            self.config, budget=message.budget, trace=message.context.batch["trace"]
        )

    def step(self, message):
        original = message.card
        verdict = message.verdict
        if self.targeted_rework:
            verdict = verdict.model_copy(
                update={"issues": [issue for issue in verdict.issues if issue.severity != "minor"]}
            )
        message.card = _revise_round(message.card, verdict, self.agent(message), message.budget)
        message.budget.check()
        if (
            self.targeted_rework
            and not message.record["added_evidence"]
            and original.model_dump(exclude={"revision_notes"})
            == message.card.model_dump(exclude={"revision_notes"})
        ):
            return _finish_round(message, "no_progress: targeted repair did not change the card")
        _finish_round(message)
        message.round += 1
        return message
