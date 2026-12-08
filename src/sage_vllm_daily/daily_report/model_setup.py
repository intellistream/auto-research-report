"""Own the two bounded report clients without changing discovery or source checks."""

from dataclasses import replace

from sage_vllm_daily.agents.harness import LLMClient, RoleConfig, Trace
from sage_vllm_daily.daily_report.generation import ModelGenerator

MODEL_POLICIES = ("flash", "flash-kimi")


def report_generator(stack, config, *, policy="flash-kimi", api_key=None, state_dir=None):
    """Keep Flash for routine work; reserve Kimi for selected analysis and synthesis."""
    if policy not in MODEL_POLICIES:
        raise ValueError("Unknown report model policy")
    trace = Trace()
    flash = stack.enter_context(
        LLMClient(
            replace(config, max_tokens=8192),
            api_key=api_key,
            roles={"research": RoleConfig(temperature=0)},
            trace=trace,
        )
    )
    if config.provider != "opencode-go" or policy == "flash":
        return ModelGenerator(flash)

    from sage_vllm_daily.daily_report.model_routing import (
        MAX_DAILY_KIMI_CALLS,
        HybridModelGenerator,
    )

    deep = stack.enter_context(
        LLMClient(
            replace(
                config,
                model="kimi-k3.1-pro",
                thinking=True,
                reasoning_effort="high",
                max_tokens=16384,
                timeout_seconds=240,
            ),
            api_key=api_key,
            trace=trace,
        )
    )
    return HybridModelGenerator(
        flash,
        deep,
        priority_limit=3,
        max_deep_calls=MAX_DAILY_KIMI_CALLS,
        state_dir=state_dir,
    )
