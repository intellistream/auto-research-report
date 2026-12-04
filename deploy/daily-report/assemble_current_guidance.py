"""Attach source guidance to the active release; keep its clients, cache and gates.

Usage: python -I assemble_current_guidance.py SEED_JSON <entrypoint arguments>
Seed: entrypoint, generator_src, placement_guidance (exact task ID -> text),
optional request_guidance (exact reader task ID -> text), and summary_context
(for the two bound-summary writing task IDs).
"""

from __future__ import annotations

import json
import runpy
import sys
from functools import wraps
from pathlib import Path
from typing import Any

SUMMARY_TASKS = frozenset({"daily-summary:bound", "daily-summary:bound:reselect"})


class GuidedClient:
    """Add exact-task context, then delegate every call to its original client."""

    def __init__(self, original, placements: dict[str, str], summary_context: str):
        self.original = original
        self.placements = placements
        self.summary_context = summary_context

    def __getattr__(self, name):
        return getattr(self.original, name)

    def complete(self, *args, **kwargs):
        budget = args[2] if len(args) > 2 else kwargs.get("budget")
        task_id = getattr(budget, "card_id", None)
        notes = [self.placements[task_id]] if task_id in self.placements else []
        if task_id in SUMMARY_TASKS and self.summary_context:
            notes.append(self.summary_context)
        if notes:
            messages = args[1] if len(args) > 1 else kwargs.get("messages")
            if (
                not isinstance(messages, (list, tuple))
                or not messages
                or not isinstance(messages[0], dict)
                or messages[0].get("role") != "system"
                or not isinstance(messages[0].get("content"), str)
            ):
                raise ValueError("A guided task requires the release's text system message")
            # Preserve all caller data and options; never mutate a cached input.
            revised = list(messages)
            revised[0] = {
                **messages[0],
                "content": messages[0]["content"]
                + "\n\n来源核对指导（仍须按原证据独立验证）：\n"
                + "\n\n".join(notes),
            }
            if len(args) > 1:
                args = (args[0], revised, *args[2:])
            else:
                kwargs = {**kwargs, "messages": revised}
        return self.original.complete(*args, **kwargs)


def install_guidance(
    report_cli,
    placements: dict[str, str],
    summary_context: str = "",
    *,
    request_guidance: dict[str, str] | None = None,
    overview_checkpoint: dict | None = None,
    run_output_root: Path | None = None,
):
    requests = request_guidance or {}
    if set(requests) & (set(placements) | SUMMARY_TASKS):
        raise ValueError("Request guidance must not duplicate placement or summary tasks")
    original_factory = report_cli.report_generator
    if run_output_root is not None:
        if not isinstance(overview_checkpoint, dict) or "current_report_dir" in overview_checkpoint:
            raise ValueError("Initial recovery requires an overview with a runtime-bound output")
        run_output_root = Path(run_output_root).resolve()
        from sage_vllm_daily.daily_report import model_setup

        if model_setup.report_generator is not original_factory:
            raise ValueError("Initial recovery report factory differs from the active release")

    @wraps(original_factory)
    def factory(*args, **kwargs):
        generator = original_factory(*args, **kwargs)
        # SectionClassifier uses generator.client directly, bypassing the
        # model request facade. Keep this original Flash connection and add
        # only placement guidance here; no summary/cache behavior is changed.
        generator.client = GuidedClient(generator.client, placements, "")
        original_request_client = generator._request_client

        @wraps(original_request_client)
        def request_client(*request_args, **request_kwargs):
            original = original_request_client(*request_args, **request_kwargs)
            # Reader/summary text is added before Hybrid computes its cache key.
            # Placement is handled by the Flash connection above, exactly once.
            return GuidedClient(original, requests, summary_context)

        generator._request_client = request_client
        if overview_checkpoint is not None:
            helper = runpy.run_path(str(Path(__file__).with_name("reuse_kimi_overview.py")))
            if run_output_root is None:
                helper["install_overview_checkpoint"](generator, overview_checkpoint)
            else:
                bound = False
                original_validated = generator._validated

                @wraps(original_validated)
                def require_output(*validated_args, **validated_kwargs):
                    if not bound:
                        raise ValueError("Overview recovery output has not been bound")
                    return original_validated(*validated_args, **validated_kwargs)

                generator._validated = require_output

                def bind_output(output):
                    nonlocal bound
                    output = Path(output).resolve()
                    if bound or not output.is_relative_to(run_output_root):
                        raise ValueError("Overview recovery output is outside its planned run")
                    relative = output.relative_to(run_output_root)
                    if (
                        len(relative.parts) != 3
                        or relative.parts[0] != overview_checkpoint.get("day")
                        or not relative.parts[1].startswith("live-")
                        or relative.parts[2] != "daily-report"
                    ):
                        raise ValueError("Overview recovery output is not the native dated report")
                    config = {**overview_checkpoint, "current_report_dir": str(output)}
                    helper["install_overview_checkpoint"](generator, config)
                    bound = True

                generator._bind_overview_output = bind_output
        return generator

    report_cli.report_generator = factory
    if run_output_root is not None:
        # run_pipeline imports this original factory at its report handoff.
        # Both paths retain the same clients, daily state, cache and limits.
        model_setup.report_generator = factory


def load_seed(path: Path) -> tuple[dict[str, Any], Path, Path]:
    seed = json.loads(path.read_text(encoding="utf-8-sig"))
    allowed = {
        "entrypoint",
        "generator_src",
        "placement_guidance",
        "summary_context",
        "request_guidance",
        "overview_checkpoint",
    }
    if not isinstance(seed, dict) or set(seed) - allowed:
        raise ValueError("Unknown guidance seed setting")
    for key in ("entrypoint", "generator_src"):
        if not isinstance(seed.get(key), str) or not Path(seed[key]).is_absolute():
            raise ValueError(f"{key} must be an absolute active-release path")
    entrypoint, source = Path(seed["entrypoint"]).resolve(), Path(seed["generator_src"]).resolve()
    if (
        not entrypoint.is_file()
        or source != entrypoint.parent / "generator" / "src"
        or not source.is_dir()
    ):
        raise ValueError("Entrypoint and generator/src must belong to the same release")
    for setting in ("placement_guidance", "request_guidance"):
        guidance = seed.get(setting, {})
        if not isinstance(guidance, dict) or any(
            not isinstance(key, str) or not key or not isinstance(value, str) or not value.strip()
            for key, value in guidance.items()
        ):
            raise ValueError(f"{setting} must map exact task IDs to source-cited text")
    if not isinstance(seed.get("summary_context", ""), str):
        raise ValueError("summary_context must be text")
    if "overview_checkpoint" in seed and not isinstance(seed["overview_checkpoint"], dict):
        raise ValueError("overview_checkpoint must describe a real prior Kimi artifact")
    if "overview_checkpoint" in seed and seed.get("summary_context"):
        raise ValueError("Writer checkpoint reuse cannot add newly written overview text")
    return seed, entrypoint, source


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) < 2:
        raise ValueError("Usage: assemble_current_guidance.py SEED <entrypoint arguments>")
    seed, entrypoint, source = load_seed(Path(arguments[0]))
    # The active entrypoint verifies every released source file before any
    # generator import. Its main verifies them again and injects the shared
    # per-date model-state directory exactly as it does without this adapter.
    release = runpy.run_path(str(entrypoint), run_name="_guidance_release_check")
    release["verify_release"]()
    sys.argv = [str(entrypoint), *arguments[1:]]
    if arguments[1:] != ["--release-info"]:
        sys.path.insert(0, str(source))
        from sage_vllm_daily.daily_report import cli as report_cli

        if not Path(report_cli.__file__).resolve().is_relative_to(source):
            raise ValueError("A different generator version was already imported")
        install_guidance(
            report_cli,
            seed.get("placement_guidance", {}),
            seed.get("summary_context", ""),
            request_guidance=seed.get("request_guidance", {}),
            overview_checkpoint=seed.get("overview_checkpoint"),
        )
    runpy.run_path(str(entrypoint), run_name="__main__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
