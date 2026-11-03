from sage.foundation import FilterFunction, MapFunction

from sage_vllm_daily.runtime.card import _begin_round, _finish_round, is_terminal


class TerminalCards(FilterFunction):
    def execute(self, message):
        return is_terminal(message)


class ReworkCards(FilterFunction):
    def execute(self, message):
        return not is_terminal(message)


class MergeRework(MapFunction):
    def __init__(self, guard):
        super().__init__()
        self.guard = guard

    def execute(self, message):
        if message.round > self.guard.max_rounds + 1 and not is_terminal(message):
            _begin_round(message)
            _finish_round(message, "guard_bug: feedback exceeded max_rounds + 1")
            message.context.batch["trace"].record(
                node="MergeRework",
                card_id=message.card.card_id,
                round=message.round,
                status="guard_bug",
            )
        return message
