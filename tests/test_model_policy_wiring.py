"""Exercise the report entry's model ownership and baseline escape hatch offline."""

import argparse
from contextlib import ExitStack

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.daily_report.cli import add_command
from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.model_setup import report_generator


def test_assemble_command_exposes_explicit_flash_control():
    parser = argparse.ArgumentParser()
    add_command(parser.add_subparsers(dest="command"))
    required = ["assemble-report", "--input", "cards.jsonl", "--output", "out", "--model"]
    assert parser.parse_args(required).model_policy == "flash-kimi"
    assert parser.parse_args([*required, "--model-policy", "flash"]).model_policy == "flash"


def test_model_factory_shares_trace_and_bounds_kimi_without_changing_screening(monkeypatch):
    from sage_vllm_daily.daily_report import model_setup
    from sage_vllm_daily.daily_report.model_routing import HybridModelGenerator

    owned = []

    class Client:
        def __init__(self, config, **kwargs):
            self.config, self.trace = config, kwargs["trace"]
            self.closed = False
            owned.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.closed = True

    monkeypatch.setattr(model_setup, "LLMClient", Client)
    base = ModelConfig.for_report("opencode-go")
    with ExitStack() as stack:
        generator = report_generator(stack, base, api_key="offline-key")
        assert isinstance(generator, HybridModelGenerator)
        assert [c.config.model for c in owned] == ["deepseek-v4.1-flash", "kimi-k3.1-pro"]
        assert owned[0].trace is owned[1].trace
        assert owned[1].config.thinking is True
        assert owned[1].config.reasoning_effort == "high"
        assert owned[1].config.max_tokens == 16384
        assert owned[1].config.timeout_seconds == 240
        assert base.model == "deepseek-v4.1-flash" and base.thinking is False
    assert all(client.closed for client in owned)
    owned.clear()
    with ExitStack() as stack:
        generator = report_generator(stack, base, policy="flash", api_key="offline-key")
        assert type(generator) is ModelGenerator
        assert len(owned) == 1
