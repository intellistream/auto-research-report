"""Per-query guard around the caller's client; never owns a transport or model."""

from sage_vllm_daily.agents.harness import BudgetExceeded, HarnessError


class ModelAttemptLimit(HarnessError):
    pass


class CountedModel:
    def __init__(self, client, deadline, progress=None, *, max_attempts=10):
        self.client = client
        self.deadline = deadline
        self.progress = progress
        self.max_attempts = min(max_attempts, 10)
        self.attempts = []
        self.blocked = False
        self.stop_reason = None
        self.trace_started = len(getattr(getattr(client, "trace", None), "records", []))

    def __getattr__(self, name):
        return getattr(self.client, name)

    def complete(self, role, messages, budget, **kwargs):
        if self.progress:
            self.progress()
        self.deadline.check()
        if self.blocked or len(self.attempts) >= self.max_attempts:
            self.blocked = True
            self.stop_reason = self.stop_reason or "model_call_limit"
            raise ModelAttemptLimit("Topic model attempt limit reached")
        # Role-specific prompts are independent; their model must stay approved.
        settings = self.client.roles[role]
        if settings.model not in (None, self.client.config.model):
            raise HarnessError("Topic roles must use the caller's configured model")
        budget.max_seconds = min(
            budget.max_seconds, budget.used["seconds"] + self.deadline.remaining
        )
        record = {"stage": budget.card_id, "role": role, "status": "failed"}
        self.attempts.append(record)
        try:
            # LLMClient's internal 429 retry would otherwise evade this counter.
            kwargs["retry_rate_limit"] = False
            result = self.client.complete(role, messages, budget, **kwargs)
            record["status"] = "complete"
            return result
        except BudgetExceeded as error:
            self.blocked = True
            self.stop_reason = "budget_exhausted"
            record.update(status="budget_exhausted", resource=error.resource)
            raise
        finally:
            if self.progress:
                self.progress()
            self.deadline.check()
