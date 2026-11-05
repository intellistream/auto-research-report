"""Run each evaluation card through the real T6 loop; live mode is opt-in."""

import json
import os
from contextlib import ExitStack
from pathlib import Path
from typing import Callable, Literal

from sage_vllm_daily.agents.harness import Budget, LLMClient, Trace
from sage_vllm_daily.config import ModelConfig, personal_api_key
from sage_vllm_daily.eval.metrics import calculate_metrics, compare_results, render_report
from sage_vllm_daily.eval.seeds import (
    SEED_VERSION,
    EvalCase,
    analysis,
    assess_repair,
    digest,
    generate_cases,
    load_gold,
)
from sage_vllm_daily.review.fakes import FixtureSearcher, ScriptedResearcher
from sage_vllm_daily.review.loop import CompositeReviewer, run_review_loop
from sage_vllm_daily.schemas import LoopGuardConfig

DEFAULT_GUARD = LoopGuardConfig(
    max_tokens_per_card=16384,
    max_tool_calls_per_card=16,
    max_seconds_per_card=120,
)


class _LLMAdapter:
    """T7 uses review(card, *, budget); T6 uses review(card, round)."""

    def __init__(self, reviewer, budget):
        self.reviewer, self.budget = reviewer, budget

    def review(self, card, round):
        self.budget.round = round
        return self.reviewer.review(card, budget=self.budget)


class _RecordingReviewer(CompositeReviewer):
    def __init__(self, reviewer):
        self.delegate = (
            reviewer if isinstance(reviewer, CompositeReviewer) else CompositeReviewer(reviewer)
        )
        self.verdicts = []
        self.profile = self.delegate.profile

    def review(self, card, round):
        verdict = self.delegate.review(card, round)
        self.verdicts.append(verdict)
        return verdict


def fixture_agents(case: EvalCase, budget: Budget, stack: ExitStack) -> tuple:
    """Real rules; fake empty lookup and one scripted restoration, no label-based reviewer."""
    return (
        CompositeReviewer(),
        FixtureSearcher(budget=budget),
        ScriptedResearcher([analysis(case.gold)], reanalysis=analysis(case.gold)),
    )


def _live_agents(case, budget, stack, config, trace):
    # Lazy imports and explicit mode keep CI independent of keys and network.
    from sage_vllm_daily.agents.research import ResearchAgent
    from sage_vllm_daily.agents.search import SearchAgent
    from sage_vllm_daily.review.llm_reviewer import LLMReviewer

    client = stack.enter_context(LLMClient(config, trace=trace))
    searcher = stack.enter_context(
        SearchAgent(
            config,
            budget=budget,
            trace=trace,
            as_of=case.card.observed_at,
        )
    )
    return (
        _LLMAdapter(LLMReviewer(client), budget),
        searcher,
        ResearchAgent(config, budget=budget, trace=trace),
    )


def evaluate_case(
    case: EvalCase,
    *,
    mode: str,
    guard: LoopGuardConfig,
    agent_factory: Callable,
    trace: Trace | None = None,
) -> dict:
    """Evaluate one case, retaining failures without treating them as passes."""
    budget = Budget.from_config(
        case.card.card_id, guard, **({"clock": lambda: 0.0} if mode == "fixture" else {})
    )
    log, error, recorder = [], None, None
    final = case.card.model_copy(deep=True)
    try:
        with ExitStack() as stack:
            reviewer, searcher, researcher = agent_factory(case, budget, stack)
            recorder = _RecordingReviewer(reviewer)
            final = run_review_loop(
                case.card, recorder, searcher, researcher, guard, budget, review_log=log
            )
    except Exception as exc:
        # Never serialize exception messages (HTTP bodies/credentials may be present).
        # Keep the last completed round for audit, but never count it as a pass.
        error = type(exc).__name__
        if log:
            final = type(case.card).model_validate(log[-1]["after"])
    verdicts = recorder.verdicts if recorder else []
    first = verdicts[0] if verdicts else None
    expected = case.expected()
    detected = bool(
        expected
        and first
        and any(
            issue.issue_type == expected["issue_type"] and issue.field == expected["field"]
            for issue in first.issues
        )
    )
    result = {
        "record_type": "case",
        "case_id": case.case_id,
        "gold_id": case.gold.card_id,
        "expected": expected,
        "detected": detected,
        "initial_decision": first.decision if first else None,
        "initial_issues": [i.model_dump(mode="json") for i in first.issues] if first else [],
        "auto_passed": error is None and final.review_status == "auto_passed",
        "final_status": "error" if error else final.final_status,
        "oracle": assess_repair(case, final),
        "rounds": budget.round,
        "usage": budget.used,
        "guards": [r["guard"] for r in log if r["guard"]],
        "error": error,
        "input_card": case.card.model_dump(mode="json"),
        "final_card": final.model_dump(mode="json"),
        "review_log": log,
    }
    return trace.clean(result) if trace else result


def _previous(path: Path) -> dict | None:
    if not path.exists():
        return None
    with path.open(encoding="utf-8") as stream:
        summary = json.loads(next(stream))
    if summary.get("record_type") != "summary" or summary.get("format_version") != 1:
        raise ValueError("Unsupported previous evaluation format")
    return summary


def run_suite(
    suite: Path,
    *,
    mode: Literal["fixture", "llm"] = "fixture",
    output: Path | None = None,
    previous: Path | None = None,
    guard: LoopGuardConfig | None = None,
    config: ModelConfig | None = None,
    agent_factory: Callable | None = None,
) -> dict:
    """Write eval_report.md and eval_results.jsonl; return summary plus comparison.

    The first JSONL record is the summary; subsequent records are independent
    cases. Previous defaults to the existing output file, read before replacement.
    agent_factory is an explicit test hook, included in the comparison signature.
    """
    if mode not in {"fixture", "llm"}:
        raise ValueError("Unknown evaluation mode")
    suite = Path(suite)
    guard = guard or DEFAULT_GUARD.model_copy(deep=True)
    gold = load_gold(suite)
    cases = generate_cases(gold)
    output = Path(output) if output is not None else Path("outputs/eval") / mode
    destination = output / "eval_results.jsonl"
    if previous is not None and not Path(previous).is_file():
        raise ValueError("Explicit previous results file does not exist")
    old = _previous(Path(previous) if previous is not None else destination)
    trace = Trace()
    if mode == "llm":
        config = config or ModelConfig.from_env()
        if agent_factory is None:
            trace.add_secret(personal_api_key(config))  # Fail before starting any cards.
            trace.add_secret(os.getenv("GITHUB_TOKEN", ""))
    factory = agent_factory or (
        fixture_agents
        if mode == "fixture"
        else lambda case, budget, stack: _live_agents(case, budget, stack, config, trace)
    )
    signature = {
        "seed_version": SEED_VERSION,
        "mode": mode,
        "suite_sha256": digest([c.model_dump(mode="json") for c in gold]),
        "guard": guard.model_dump(mode="json"),
        "custom_agents": agent_factory is not None,
        "model": config.model if mode == "llm" else None,
        "model_config_sha256": digest(vars(config)) if mode == "llm" else None,
    }
    results = [
        evaluate_case(case, mode=mode, guard=guard, agent_factory=factory, trace=trace)
        for case in cases
    ]
    summary = {
        "record_type": "summary",
        "format_version": 1,
        "mode": mode,
        "signature": signature,
        "metrics": calculate_metrics(results),
    }
    comparison = compare_results(summary, old)
    report = render_report(summary, comparison, results)
    output.mkdir(parents=True, exist_ok=True)
    # Stage both artifacts before replacing the last completed run.
    pending_results = output / "eval_results.jsonl.pending"
    pending_report = output / "eval_report.md.pending"
    with pending_results.open("w", encoding="utf-8", newline="\n") as stream:
        for record in [summary, *results]:
            stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    pending_report.write_text(report, encoding="utf-8", newline="\n")
    if destination.exists():
        (output / "eval_results.previous.jsonl").write_bytes(destination.read_bytes())
    pending_results.replace(destination)
    pending_report.replace(output / "eval_report.md")
    return {**summary, "comparison": comparison, "output": str(output)}


def add_eval_command(commands) -> None:
    parser = commands.add_parser(
        "eval", help="Evaluate review with seeded errors (offline by default)"
    )
    parser.add_argument("--suite", type=Path, default=Path("examples/eval"))
    parser.add_argument("--mode", choices=["fixture", "llm"], default="fixture")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--backend", choices=["longcat", "a100", "a6000"])
    parser.add_argument("--max-review-rounds", type=int, default=8)
    parser.add_argument("--max-tokens-per-card", type=int, default=16384)
    parser.add_argument("--max-tool-calls-per-card", type=int, default=16)
    parser.add_argument("--max-seconds-per-card", type=float, default=120)


def run_eval_command(args) -> int:
    try:
        guard = LoopGuardConfig(
            max_rounds=args.max_review_rounds,
            max_tokens_per_card=args.max_tokens_per_card,
            max_tool_calls_per_card=args.max_tool_calls_per_card,
            max_seconds_per_card=args.max_seconds_per_card,
        )
        result = run_suite(
            args.suite,
            mode=args.mode,
            output=args.output,
            previous=args.previous,
            guard=guard,
            config=ModelConfig.from_env(args.backend) if args.mode == "llm" else None,
        )
    except Exception as exc:
        import sys

        print(
            f"Evaluation failed ({type(exc).__name__}); inspect local suite/configuration.",
            file=sys.stderr,
        )
        return 2
    print(f"Evaluation report: {Path(result['output']) / 'eval_report.md'}")
    regressions = result["comparison"]["regressions"]
    if regressions:
        print("REGRESSION: " + ", ".join(regressions))
    if result["metrics"]["execution_error_rate"]["count"]:
        print("Evaluation contains execution errors; see eval_results.jsonl.")
        return 2
    return 1 if regressions else 0
