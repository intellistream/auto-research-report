from sage.foundation import MapFunction

from sage_vllm_daily.contracts.stages import ReviewedBatch
from sage_vllm_daily.runtime.card import EmptyBatch, is_terminal


class CollectCards(MapFunction):
    def __init__(self):
        super().__init__()
        self.pending = {}
        self.completed = set()

    def execute(self, message):
        context = message.context
        if context.run_id in self.completed:
            raise ValueError("Duplicate terminal message for completed run")
        if not is_terminal(message):
            raise ValueError("CollectCards requires terminal messages")
        state, received = self.pending.setdefault(context.run_id, (context, {}))
        if state is not context:
            raise ValueError("Conflicting run context")
        if isinstance(message, EmptyBatch):
            if context.expected_ids:
                raise ValueError("Nonempty batch received empty marker")
        else:
            key = message.card.card_id
            if key not in context.expected_ids or key in received:
                raise ValueError("Unknown or duplicate terminal card_id")
            received[key] = message
        if len(received) != len(context.expected_ids):
            return None
        batch = context.batch
        batch["cards"] = [received[key].card for key in context.expected_ids]
        batch["review_log"] = [
            record for key in context.expected_ids for record in received[key].review_log
        ]
        self.completed.add(context.run_id)
        del self.pending[context.run_id]
        if "snapshot" in batch:
            ReviewedBatch.from_batch(batch).apply_to(batch)
        return batch
