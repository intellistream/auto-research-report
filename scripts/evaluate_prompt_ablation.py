"""Manual, fixed-evidence Qwen experiment; never invoked by CI.

Each worker imports one immutable source checkout in its own process. Raw model
outputs stay in the chosen local output directory; commit only reviewed summaries.
No-loop is the frozen initial card, NOT an automatically approved report.
"""

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace


def digest(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def worker(args):
    # Do not import installed project code before selecting the treatment.
    sys.path.insert(0, str(args.source.resolve() / "src"))
    from sage_vllm_daily.agents import Budget, LLMClient
    from sage_vllm_daily.agents.harness import Trace
    from sage_vllm_daily.agents.research import ResearchAgent
    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.review.fakes import FixtureSearcher
    from sage_vllm_daily.review.llm_reviewer import LLMReviewer
    from sage_vllm_daily.review.loop import CompositeReviewer, run_review_loop
    from sage_vllm_daily.schemas import EvidenceCard, LoopGuardConfig, RawEvent

    raw = json.loads(args.input.read_text(encoding="utf-8"))
    config = ModelConfig.from_env("a100")
    guard = LoopGuardConfig(
        max_rounds=3,
        max_tokens_per_card=65536,
        max_tool_calls_per_card=4,
        max_seconds_per_card=120,
    )
    identity = raw["event_id"] if args.phase == "initial" else raw["event"]["event_id"]
    budget = Budget.from_config(identity, guard)
    trace = Trace()
    record = {
        "input_sha256": digest(raw),
        "guard": guard.model_dump(),
        "model": config.model,
        "config": vars(config),
        "phase": args.phase,
        "error": None,
        "search": "frozen evidence; no network retrieval",
    }
    log = []
    final = None
    try:
        if args.phase == "initial":
            final = ResearchAgent(config, budget=budget, trace=trace).analyze(
                RawEvent.model_validate(raw), []
            )
        else:
            card = EvidenceCard.model_validate(raw)
            final = card.model_copy(deep=True)
            with LLMClient(config, trace=trace) as client:
                reviewer = LLMReviewer(client)

                def review(current, round):
                    budget.round = round
                    return reviewer.review(current, budget=budget)

                final = run_review_loop(
                    card,
                    CompositeReviewer(SimpleNamespace(review=review)),
                    FixtureSearcher(budget=budget),
                    ResearchAgent(config, budget=budget, trace=trace),
                    guard,
                    budget,
                    review_log=log,
                )
    except Exception as exc:
        record["error"] = type(exc).__name__
        if log:
            final = EvidenceCard.model_validate(log[-1]["after"])
    record.update(
        final_card=final.model_dump(mode="json") if final else None,
        review_log=log,
        usage=budget.used,
        trace=trace.records,
    )
    # Trace registers the personal key during the first client construction.
    write(args.output, trace.clean(record))
    print(
        json.dumps(
            {
                "output": args.output.name,
                "error": record["error"],
                "status": final.final_status if final else None,
                "tokens": budget.tokens,
            }
        ),
        flush=True,
    )
    return 0 if record["error"] is None else 2


def schedule(args):
    """Serial, alternating arms: avoid concurrent requests competing for service."""
    manifest = json.loads(args.input.read_text(encoding="utf-8"))
    treatments = list(manifest["treatments"])
    for case in manifest["cases"]:
        expected = case.get("input_sha256")
        if expected and hashlib.sha256(Path(case["input"]).read_bytes()).hexdigest() != expected:
            raise ValueError("Frozen input changed; create a new experiment manifest")
    for repeat in range(manifest["repeats"]):
        for case in manifest["cases"]:
            for arm in (
                treatments[repeat % len(treatments) :] + treatments[: repeat % len(treatments)]
            ):
                dest = args.output / f"{case['id']}-{repeat}-{arm}.json"
                if dest.exists():
                    raise ValueError("Output already exists; use a fresh experiment directory")
                command = [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "worker",
                    "--phase",
                    "loop",
                    "--source",
                    manifest["treatments"][arm],
                    "--input",
                    case["input"],
                    "--output",
                    str(dest),
                ]
                try:
                    result = subprocess.run(command, timeout=150, check=False)
                    if not dest.exists():
                        write(dest, {"error": "WorkerExit", "returncode": result.returncode})
                except subprocess.TimeoutExpired:
                    write(dest, {"error": "WorkerTimeout"})
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["worker", "schedule"])
    parser.add_argument("--source", type=Path)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--phase", choices=["initial", "loop"], default="loop")
    args = parser.parse_args()
    if args.action == "worker" and args.source is None:
        parser.error("worker requires --source")
    if args.action == "worker" and args.output.exists():
        parser.error("output exists; refusing to overwrite results")
    return worker(args) if args.action == "worker" else schedule(args)


if __name__ == "__main__":
    raise SystemExit(main())
