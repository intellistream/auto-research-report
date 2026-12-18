"""Per-query attempts and opt-in stage routing on the caller's transport."""

import json
import time

from sage_vllm_daily.agents.harness import (
    BudgetExceeded,
    HarnessError,
    ModelRequestError,
    ModelTransportError,
)

READING_STAGE_TOKENS = 320000


def transport_retry_reserve(messages, max_output_tokens, *, attempts=1):
    """Estimate admission for the remaining sends, never report it as measured usage.

    Ordinary prose is estimated at four ASCII characters or one Unicode
    character per token, plus framing. A definitely unsent failure consumes no
    response reservation: admission needs one send, not two full payloads.
    """
    serialized = json.dumps(messages, ensure_ascii=False)
    ascii_chars = sum(character.isascii() for character in serialized)
    unicode_chars = len(serialized) - ascii_chars
    estimated_input = (ascii_chars + 3) // 4 + unicode_chars + 1024
    return attempts * (estimated_input + max_output_tokens)


class ModelAttemptLimit(HarnessError):
    pass


def research_stage(card_id):
    if card_id in {
        "topic-research-synthesis",
        "topic-research-revision",
        "topic-research-local-repair",
    }:
        return "synthesis"
    if card_id == "topic-research-review":
        return "review"
    if card_id.startswith("topic-evidence-reading"):
        return "reading"
    return "planning"


class CountedModel:
    def __init__(self, client, deadline, progress=None, *, max_attempts=None):
        self.client = client
        self.deadline = deadline
        self.progress = progress
        self.stage_policy = getattr(client, "research_stage_policy", None)
        if max_attempts is None:
            max_attempts = (
                client.max_attempts
                if isinstance(client, CountedModel)
                else self.stage_policy.max_attempts
                if self.stage_policy
                else 10
            )
        if type(max_attempts) is not int or not 1 <= max_attempts <= 64:
            raise ValueError("Topic model attempt limit must be between 1 and 64")
        self.max_attempts = max_attempts
        if (
            self.stage_policy
            and max_attempts
            < self.stage_policy.reading_reserve
            + self.stage_policy.synthesis_reserve
            + self.stage_policy.review_reserve
        ):
            raise ValueError("Topic attempt budget cannot cover final-stage reserves")
        self.attempts = []
        self.blocked = False
        self.stop_reason = None
        self.trace_started = len(getattr(getattr(client, "trace", None), "records", []))

    def __getattr__(self, name):
        return getattr(self.client, name)

    def complete(self, role, messages, budget, *, retry_transport=True, **kwargs):
        for attempt in range(2):
            try:
                return self._complete(role, messages, budget, **kwargs)
            except ModelTransportError as error:
                delay = 0.25
                output = (
                    self.stage_policy.route(research_stage(budget.card_id)).max_tokens
                    if self.stage_policy
                    else self.client.config.max_tokens
                )
                # Only failures known to be safe can reach a second send.
                reserve = transport_retry_reserve(messages, output)
                remaining = min(budget.remaining_seconds, self.deadline.remaining)
                if kwargs.get("deadline") is not None:
                    remaining = min(remaining, kwargs["deadline"] - time.monotonic())
                if (
                    attempt
                    or not error.retry_safe
                    or not retry_transport
                    or remaining <= delay + 1
                    or budget.max_tokens - budget.tokens < reserve
                    or len(self.attempts) >= self.max_attempts
                ):
                    raise
                time.sleep(delay)

    def _complete(self, role, messages, budget, **kwargs):
        if self.progress:
            self.progress()
        self.deadline.check()
        if self.blocked or len(self.attempts) >= self.max_attempts:
            self.blocked = True
            self.stop_reason = self.stop_reason or "model_call_limit"
            raise ModelAttemptLimit("Topic model attempt limit reached")
        stage = research_stage(budget.card_id)
        budget.preserve_completed = True
        if self.stage_policy:
            reserved = {
                "reading": self.stage_policy.reading_reserve,
                "synthesis": self.stage_policy.synthesis_reserve,
                "review": self.stage_policy.review_reserve,
            }
            remaining_reserve = sum(
                max(0, count - sum(row.get("researchStage") == name for row in self.attempts))
                for name, count in reserved.items()
                if name != stage
            )
            if len(self.attempts) >= self.max_attempts - remaining_reserve:
                raise ModelAttemptLimit("Topic calls reserved for final synthesis and review")
        # Role-specific prompts are independent; their model must stay approved.
        settings = self.client.roles[role]
        if settings.model not in (None, self.client.config.model):
            raise HarnessError("Topic roles must use the caller's configured model")
        if self.stage_policy:
            route = self.stage_policy.route(stage)
            # The opted-in policy supplies larger stage limits, still bounded by
            # the shared deadline. A partially used Budget keeps its consumption.
            child = getattr(budget, "stage", None) is not None
            budget.check()
            budget.max_seconds = (
                min(budget.max_seconds, route.timeout_seconds) if child else route.timeout_seconds
            )
            stage_tokens = (
                max(route.stage_tokens, READING_STAGE_TOKENS)
                if stage == "reading"
                else route.stage_tokens
            )
            budget.max_tokens = (
                min(budget.max_tokens, stage_tokens, budget.token_share) if child else stage_tokens
            )
            kwargs["research_stage"] = stage
        budget.max_seconds = min(
            budget.max_seconds, budget.used["seconds"] + self.deadline.remaining
        )
        parent = getattr(budget, "stage", None)
        if parent is not None:
            budget.max_seconds = min(
                budget.max_seconds, budget.used["seconds"] + parent.remaining_seconds
            )
            budget.max_tokens = min(
                budget.max_tokens, budget.tokens + max(0, parent.max_tokens - parent.tokens)
            )
        budget.before_llm()
        record = {"stage": budget.card_id, "role": role, "status": "failed", "researchStage": stage}
        self.attempts.append(record)
        try:
            # LLMClient's internal 429 retry would otherwise evade this counter.
            kwargs["retry_rate_limit"] = False
            request_deadline = min(
                self.deadline.expires, time.monotonic() + budget.remaining_seconds
            )
            if kwargs.get("deadline") is not None:
                request_deadline = min(request_deadline, kwargs["deadline"])
            kwargs["deadline"] = request_deadline
            if isinstance(self.client, CountedModel):
                # Job and query wrappers share one transport retry allowance.
                kwargs["retry_transport"] = False
            result = self.client.complete(role, messages, budget, **kwargs)
            record["status"] = "complete"
            return result
        except BudgetExceeded as error:
            # A card's tokens/timeout do not exhaust this query's attempts or
            # deadline. Retain the local failure and let later stages proceed.
            record.update(status="budget_exhausted", resource=error.resource)
            raise
        except ModelRequestError:
            record.update(status="request_rejected")
            raise
        except ModelTransportError as error:
            record.update(status=error.code, usage_unknown=True)
            raise
        finally:
            if self.progress:
                self.progress()
            self.deadline.check()
