"""Online PR classification evaluation; evaluator labels never enter model requests.

Run production AnalyzeEvents and the card graph's nodes with one shared budget.
This evaluates archived selected PRs, not daily discovery or paper ingestion.
Only explicit `run` contacts the model/network. Each output directory is immutable.
"""

import argparse
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from evaluate_report_pair import HTTPArchive, clean_body, digest, object_digest, write_json

ROOT = Path(__file__).resolve().parents[1]


def fingerprints():
    paths = sorted(p for p in (ROOT / "src").rglob("*") if p.suffix in {".py", ".md"})
    paths += [Path(__file__).resolve(), ROOT / "scripts/evaluate_report_pair.py"]
    return {p.relative_to(ROOT).as_posix(): digest(p.read_bytes()) for p in paths}


def prose(card):
    if card is None:
        return None
    return {key: card.get(key) for key in ("analysis", "report_content")}


def run_case(prepared, case_id, day, output, config, guard, api_key, github_key):
    from sage_vllm_daily.agents import LLMClient, Trace
    from sage_vllm_daily.agents.research import ResearchAgent
    from sage_vllm_daily.agents.search import SearchAgent
    from sage_vllm_daily.collectors.snapshot import daily_window
    from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents, InitialAnalysisFailed
    from sage_vllm_daily.operators.analysis.explode import ExplodeCards
    from sage_vllm_daily.operators.report.collect import CollectCards
    from sage_vllm_daily.operators.review.research import ResearchAgentNode
    from sage_vllm_daily.operators.review.review import ReviewAgentNode
    from sage_vllm_daily.operators.review.routing import MergeRework
    from sage_vllm_daily.operators.review.search import SearchAgentNode
    from sage_vllm_daily.review.llm_reviewer import LLMReviewer
    from sage_vllm_daily.review.loop import CompositeReviewer
    from sage_vllm_daily.review.profile import ReportProfile
    from sage_vllm_daily.runtime.card import _BudgetReviewer, is_terminal

    output.mkdir(parents=True, exist_ok=False)
    event = next(e for e in prepared.events if e.event_id == case_id)
    one = prepared.model_copy(
        update={
            "events": [event],
            "evidence": [a for a in prepared.evidence if a.event_id == case_id],
            "evidence_gaps": [a for a in prepared.evidence_gaps if a.event_id == case_id],
            "omitted": [a for a in prepared.omitted if a.event_id == case_id],
        },
        deep=True,
    )
    batch = one.apply_to({})
    trace = Trace(secrets=tuple(k for k in (api_key, github_key) if k))
    archive = HTTPArchive(output / "model-http", trace)
    retrieval_archive = HTTPArchive(output / "github-http", trace)
    retrieval_archive.phase = "search"
    result = {
        "case_id": case_id,
        "day": day,
        "initial": None,
        "final": None,
        "error": None,
        "steps": [],
        "review_log": [],
        "initial_usage": None,
    }
    phase = "initial"
    try:
        with (
            httpx.Client(
                trust_env=False, follow_redirects=False, event_hooks={"response": [archive]}
            ) as http,
            httpx.Client(
                trust_env=False,
                follow_redirects=False,
                headers={"Authorization": "Bearer " + github_key} if github_key else {},
                event_hooks={"response": [retrieval_archive]},
            ) as github,
        ):

            def factory(configuration, *, budget, trace):
                for key in (api_key, github_key):
                    if key:
                        trace.add_secret(key)
                archive.trace = retrieval_archive.trace = trace
                return ResearchAgent(
                    configuration, client=http, api_key=api_key, budget=budget, trace=trace
                )

            AnalyzeEvents(None, config, guard, agent_factory=factory).execute(batch)
            card = batch["cards"][0]
            budget, trace = batch["budgets"][case_id], batch["trace"]
            result["initial"] = card.model_dump(mode="json")
            result["initial_usage"] = dict(budget.used)
            write_json(output / "initial-card.json", trace.clean(result["initial"]))
            phase = archive.phase = "loop"
            profile = ReportProfile(required_report_taxonomy="inference-v2")
            cutoff = daily_window(date.fromisoformat(day))[1] - timedelta(microseconds=1)
            with (
                SearchAgent(
                    config,
                    budget=budget,
                    trace=trace,
                    as_of=cutoff,
                    client=http,
                    api_key=api_key,
                    github_client=github,
                ) as searcher,
                LLMClient(config, client=http, api_key=api_key, trace=trace) as client,
            ):
                reviewer = CompositeReviewer(
                    _BudgetReviewer(LLMReviewer(client, profile=profile), budget), profile=profile
                )
                researcher = ResearchAgent(
                    config, client=http, api_key=api_key, budget=budget, trace=trace
                )
                nodes = (
                    MergeRework(guard),
                    ReviewAgentNode(
                        guard,
                        agent=reviewer,
                        profile=profile,
                        section_agent=researcher.section_classifier(),
                    ),
                    SearchAgentNode(guard, agent=searcher),
                    ResearchAgentNode(guard, agent=researcher),
                )
                message = ExplodeCards("section-eval-" + case_id, guard).execute(batch)[0]
                while not is_terminal(message):
                    for node in nodes:
                        if is_terminal(message):
                            break
                        before = message.card.model_dump(mode="json")
                        verdict = (
                            message.verdict.model_dump(mode="json") if message.verdict else None
                        )
                        message = node.execute(message)
                        after = message.card.model_dump(mode="json")
                        result["steps"].append(
                            {
                                "node": type(node).__name__,
                                "round": message.round,
                                "input_issues": (verdict or {}).get("issues", []),
                                "before_section": before.get("report_section"),
                                "after_section": after.get("report_section"),
                                "prose_changed": prose(before) != prose(after),
                                "before_prose_sha256": object_digest(prose(before)),
                                "after_prose_sha256": object_digest(prose(after)),
                                "evidence_changed": before["evidence_items"]
                                != after["evidence_items"],
                            }
                        )
                final_batch = CollectCards().execute(message)
                result["final"] = final_batch["cards"][0].model_dump(mode="json")
                result["review_log"] = final_batch["review_log"]
    except InitialAnalysisFailed as error:
        result["error"] = {"stage": phase, "type": type(error).__name__}
        write_json(
            output / "analysis-failure.json",
            archive.trace.clean(error.checkpoint.model_dump(mode="json")),
        )
    except Exception as error:
        result["error"] = {"stage": phase, "type": type(error).__name__}
    finally:
        trace = batch.get("trace", archive.trace)
        result["usage"] = (
            dict(batch["budgets"][case_id].used) if case_id in batch.get("budgets", {}) else None
        )
        result["model_responses"] = archive.count
        result["github_responses"] = retrieval_archive.count
        result["initial_sha256"] = object_digest(result["initial"])
        result["prose_changed"] = (
            (prose(result["initial"]) != prose(result["final"])) if result["final"] else None
        )
        write_json(output / "result.json", clean_body(result, trace))
        trace.write_jsonl(output / "trace.jsonl")
    return result


def measure(rows):
    """Keep all planned cases in denominators; absent output is never correct."""

    def count(key):
        return sum(bool(row[key]) for row in rows)

    n = len(rows)
    initial_correct = count("initial_correct")
    initial_wrong = sum(
        row["initial_section"] is not None and not row["initial_correct"] for row in rows
    )
    return {
        "planned": n,
        "initial_correct": initial_correct,
        "final_correct": count("final_correct"),
        "confirmed_correct": count("confirmed_correct"),
        "report_eligible_correct": count("eligible_correct"),
        "initial_failures": count("initial_failure"),
        "final_missing": count("final_missing"),
        "unconfirmed": count("unconfirmed"),
        "wrong_to_correct": count("corrected"),
        "initial_wrong_nonnull": initial_wrong,
        "correct_to_wrong": count("damaged"),
        "correct_to_missing": count("lost"),
        "prose_changed": count("prose_changed"),
        "initial_accuracy": initial_correct / n if n else None,
        "final_accuracy": count("final_correct") / n if n else None,
        "correction_rate": count("corrected") / initial_wrong if initial_wrong else None,
        "damage_rate": count("damaged") / initial_correct if initial_correct else None,
    }


def summarize(run_path, labels):
    manifest = json.loads((run_path / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("status") != "completed":
        raise ValueError("Only a completed, unchanged run may be scored")
    for relative, expected in manifest["artifacts_sha256"].items():
        path = (run_path / relative).resolve()
        if not path.is_relative_to(run_path.resolve()) or digest(path.read_bytes()) != expected:
            raise ValueError("Run artifact changed")
    frozen_manifest = run_path / "inputs/manifest.json"
    if digest(frozen_manifest.read_bytes()) != manifest["input_manifest_sha256"]:
        raise ValueError("Input manifest changed")
    inputs = json.loads(frozen_manifest.read_text(encoding="utf-8"))
    frozen_labels = run_path / "inputs/evaluator_labels.json"
    if digest(frozen_labels.read_bytes()) != inputs["files"]["evaluator_labels.json"]:
        raise ValueError("Frozen labels changed")
    if labels != json.loads(frozen_labels.read_text(encoding="utf-8")):
        raise ValueError("Evaluator labels differ from frozen labels")
    if "cases" in labels:
        labels = {row["id"]: row["expected_section"] for row in labels["cases"]}
    rows = []
    for case in manifest["cases"]:
        expected = labels[case["id"]]
        path = run_path / "cases" / case["id"] / "result.json"
        result = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        initial, final = result.get("initial"), result.get("final")
        first = (initial or {}).get("report_section") or {}
        last = (final or {}).get("report_section") or {}
        a, b = first.get("section_id"), last.get("section_id")
        confirmed = last.get("status") == "confirmed"
        rows.append(
            {
                "case_id": case["id"],
                "day": case["day"],
                "expected": expected,
                "initial_section": a,
                "final_section": b,
                "final_status": last.get("status"),
                "review_status": (final or {}).get("review_status"),
                "initial_correct": a == expected,
                "final_correct": b == expected,
                "confirmed_correct": b == expected and confirmed,
                "eligible_correct": b == expected
                and confirmed
                and (final or {}).get("analysis", {}).get("relevant", False)
                and (final or {}).get("review_status") == "auto_passed",
                "initial_failure": initial is None,
                "final_missing": final is None,
                "unconfirmed": not confirmed,
                "corrected": a is not None and a != expected and b == expected,
                "damaged": a == expected and b is not None and b != expected,
                "lost": a == expected and b is None,
                "prose_changed": result.get("prose_changed") is True,
                "error": result.get("error"),
                "usage": result.get("usage"),
                "github_responses": result.get("github_responses", 0),
            }
        )
    return {
        "overall": measure(rows),
        "by_day": {
            day: measure([r for r in rows if r["day"] == day])
            for day in sorted({r["day"] for r in rows})
        },
        "rows": rows,
    }


def run(input_path, output, config, guard, workers):
    from sage_vllm_daily.config import personal_api_key
    from sage_vllm_daily.contracts.stages import PreparedInput

    manifest = json.loads((input_path / "manifest.json").read_text(encoding="utf-8"))
    cases = manifest["cases"]
    # Labels are not loaded here: the execution side only knows identities/materials.
    api_key = personal_api_key(config)
    token = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True)
    github_key = token.stdout.strip() if token.returncode == 0 else ""
    output.mkdir(parents=True, exist_ok=False)
    code = fingerprints()
    for relative, expected in code.items():
        raw = (ROOT / relative).read_bytes()
        if digest(raw) != expected:
            raise ValueError("Implementation changed while freezing")
        target = output / "implementation" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    # Preserve the exact label hash binding, without reading labels into execution.
    target = output / "inputs/manifest.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes((input_path / "manifest.json").read_bytes())
    labels_path = input_path / "evaluator_labels.json"
    if labels_path.exists():
        raw = labels_path.read_bytes()
        if digest(raw) != manifest["files"]["evaluator_labels.json"]:
            raise ValueError("Frozen labels hash changed")
        (output / "inputs/evaluator_labels.json").write_bytes(raw)
    record = {
        "status": "running",
        "cases": cases,
        "config": asdict(config),
        "guard": guard.model_dump(mode="json"),
        "workers": workers,
        "budget_semantics": "shared active per-card budget across initial analysis and full loop",
        "search": "production SearchAgent, live GitHub, report cutoff; requests archived",
        "input_manifest_sha256": digest((input_path / "manifest.json").read_bytes()),
        "implementation_sha256": code,
        "completed": [],
    }
    write_json(output / "manifest.json", record)
    jobs = []
    for case in cases:
        if not case.get("prepared"):
            jobs.append((None, case))
            continue
        relative = Path(case["prepared"])
        source = (input_path / relative).resolve()
        if relative.is_absolute() or not source.is_relative_to(input_path.resolve()):
            raise ValueError("Input path escaped dataset")
        raw = source.read_bytes()
        expected = manifest["files"][relative.as_posix()]
        if digest(raw) != expected:
            raise ValueError("Prepared input changed")
        target = output / "inputs" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        jobs.append((PreparedInput.model_validate_json(raw), case))

    def execute(job):
        prepared, case = job
        if prepared is None:
            result = {
                "case_id": case["id"],
                "day": case["day"],
                "initial": None,
                "final": None,
                "error": {"stage": "source", "type": case.get("error", "SourceUnavailable")},
            }
            write_json(output / "cases" / case["id"] / "result.json", result)
            return result
        return run_case(
            prepared,
            case["id"],
            case["day"],
            output / "cases" / case["id"],
            config,
            guard,
            api_key,
            github_key,
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for result in pool.map(execute, jobs):
            record["completed"].append(result["case_id"])
            write_json(output / "manifest.json", record)
            print(
                json.dumps(
                    {
                        "case": result["case_id"],
                        "error": result["error"],
                        "initial": (result["initial"] or {}).get("report_section"),
                        "final": (result["final"] or {}).get("report_section"),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
    record["status"] = "completed" if code == fingerprints() else "invalid_implementation_changed"
    record["artifacts_sha256"] = {
        p.relative_to(output).as_posix(): digest(p.read_bytes())
        for p in sorted(output.rglob("*"))
        if p.is_file() and p.name != "manifest.json"
    }
    write_json(output / "manifest.json", record)


def main():
    from sage_vllm_daily.config import BACKENDS

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    execute = sub.add_parser("run")
    execute.add_argument("input", type=Path)
    execute.add_argument("output", type=Path)
    execute.add_argument("--backend", choices=tuple(BACKENDS), default=None)
    execute.add_argument("--workers", type=int, choices=[1, 2], default=2)
    score = sub.add_parser("score")
    score.add_argument("run", type=Path)
    score.add_argument("labels", type=Path)
    args = parser.parse_args()
    if args.command == "run":
        from sage_vllm_daily.config import ModelConfig
        from sage_vllm_daily.schemas import LoopGuardConfig

        run(
            args.input,
            args.output,
            ModelConfig.from_env(args.backend),
            LoopGuardConfig(
                max_rounds=8,
                max_tokens_per_card=16384,
                max_tool_calls_per_card=16,
                max_seconds_per_card=120,
            ),
            args.workers,
        )
    else:
        labels = json.loads(args.labels.read_text(encoding="utf-8"))
        result = summarize(args.run, labels)
        write_json(args.run / "assessment.json", result)
        print(json.dumps(result["overall"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
