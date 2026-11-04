from sage.foundation import FlatMapFunction

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.contracts.stages import AnalyzedBatch
from sage_vllm_daily.evidence_upgrade import CONFLICT, merge_same_locator
from sage_vllm_daily.review.fakes import demo_agents
from sage_vllm_daily.runtime.card import CardBatch, CardMessage, EmptyBatch, GraphTrace, _fail
from sage_vllm_daily.schemas import (
    EvidenceCard,
    EvidenceItem,
)


class ExplodeCards(FlatMapFunction):
    def __init__(self, run_id, guard, demo=False, no_review=False):
        super().__init__()
        self.run_id, self.guard, self.demo, self.no_review = run_id, guard, demo, no_review

    def execute(self, batch):
        if "snapshot" in batch:
            AnalyzedBatch.from_batch(batch)
        batch.setdefault("trace", GraphTrace())
        batch.setdefault("budgets", {})
        batch["review_log"] = []
        batch["review_disabled"] = self.no_review
        ids = tuple(card.card_id for card in batch["cards"])
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate input card_id")
        context = CardBatch(self.run_id, batch, ids)
        if not ids:
            return [EmptyBatch(context)]
        messages = []
        for original in batch["cards"]:
            card = original.model_copy(deep=True)
            budget = batch["budgets"].get(card.card_id)
            if budget is None:
                budget = Budget.from_config(card.card_id, self.guard, timing="active")
            message = CardMessage(
                self.run_id, card, budget, context, review_disabled=self.no_review
            )
            messages.append(message)
            if self.no_review:
                continue
            try:
                if card.final_status != "pending" or card.round or card.review_history:
                    raise ValueError("Review graph requires a fresh pending card")
                if budget.card_id != card.card_id:
                    raise ValueError("Budget belongs to another card")
                budget.max_tokens = min(budget.max_tokens, self.guard.max_tokens_per_card)
                budget.max_tool_calls = min(
                    budget.max_tool_calls, self.guard.max_tool_calls_per_card
                )
                budget.max_seconds = min(budget.max_seconds, self.guard.max_seconds_per_card)
                if (
                    isinstance(card, EvidenceCard)
                    # Only a single-event card has one verbatim body to fall back on.
                    # A unit card must quote archived evidence, never one event's text.
                    and card.event is not None
                    and not card.evidence_items
                    and batch.get("body_semantics", "single_material") == "single_material"
                ):
                    card.evidence_items.append(
                        EvidenceItem(
                            item_id=f"{card.card_id}:body",
                            source_type="pr_body",
                            locator=str(card.event.url) + "#body",
                            text=card.event.body,
                            retrieved_at=card.event.observed_at,
                            retrieved_round=0,
                        )
                    )
                unique = {}
                for item in card.evidence_items:
                    current = unique.get(item.locator)
                    if current is None:
                        unique[item.locator] = item
                        continue
                    action, merged, _ = merge_same_locator(current, item)
                    if action != CONFLICT:
                        unique[item.locator] = merged
                card.evidence_items = list(unique.values())
                if self.demo and isinstance(card, EvidenceCard):
                    message.card = demo_agents(card, budget)[0]
            except Exception as error:
                # Preserve existing history if a caller violates the fresh-card contract.
                message.round = max(card.round, *(v.round for v in card.review_history), 0) + 1
                _fail(message, error, "ExplodeCards")
        return messages
