"""Backward-compatible one-request entry point for ResearchAgent analysis."""

import httpx

from sage_vllm_daily.agents import Budget, HarnessError
from sage_vllm_daily.agents.research import SYSTEM_PROMPT, ResearchAgent
from sage_vllm_daily.config import ModelConfig, personal_api_key
from sage_vllm_daily.schemas import EvidenceCard, RawEvent

__all__ = ["AnalysisError", "SYSTEM_PROMPT", "analyze_event"]


class AnalysisError(RuntimeError):
    pass


def analyze_event(
    event: RawEvent,
    config: ModelConfig,
    *,
    client: httpx.Client | None = None,
    temperature: float = 0.1,
) -> EvidenceCard:
    # Preserve the legacy one-request contract and configuration-error surface.
    agent = ResearchAgent(
        config,
        client=client,
        api_key=personal_api_key(config),
        temperature=temperature,
        max_retries=0,
        budget=Budget(
            event.event_id,
            max_tokens=2**63 - 1,
            max_tool_calls=0,
            max_seconds=config.timeout_seconds,
        ),
    )
    try:
        return agent.analyze(event, [])
    except HarnessError as error:
        raise AnalysisError(str(error)) from None
    except (KeyError, IndexError, TypeError, ValueError):
        raise AnalysisError("Model output failed JSON, schema or source-quote validation") from None
