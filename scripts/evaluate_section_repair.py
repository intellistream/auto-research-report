"""Immutable, serial old/new SectionClassifier evaluation. Labels are scorer-only.

run ARCHIVE OUTPUT freezes the implementation, then independently verifies the
selected initial cards against archived old outcomes. production INPUT OUTPUT
runs the nine 2026-11-01 prepared PRs through AnalyzeEvents and production nodes.
score RUN LABELS ADJUDICATIONS prints two label views without changing the run.
Only run/production (and their internal worker) access the model.
"""

import argparse
import json
import math
import os
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from evaluate_report_pair import HTTPArchive, digest, object_digest, read_json, write_json

ROOT = Path(__file__).resolve().parents[1]


def confined(root, relative):
    path = (root / relative).resolve()
    if Path(relative).is_absolute() or not path.is_relative_to(root.resolve()):
        raise ValueError("Artifact path escaped root")
    return path


class Pacer:
    """Cross-worker serial start-to-start pacing; waiting is charged to card time."""

    def __init__(self, state, interval=6, clock=time.time, sleep=time.sleep):
        if interval < 6:
            raise ValueError("Pacing must be at least six seconds")
        self.state, self.interval, self.clock, self.sleep = state, interval, clock, sleep

    def __call__(self, request):
        previous = float(self.state.read_text()) if self.state.exists() else 0
        self.sleep(max(0, previous + self.interval - self.clock()))
        self.state.write_text(str(self.clock()), encoding="utf-8")


def paced_client_class(original, pacer):
    """Keep Client a type while installing request pacing before lazy imports."""

    class PacedClient(original):
        def __init__(self, *args, **kwargs):
            hooks = {key: list(value) for key, value in kwargs.pop("event_hooks", {}).items()}
            hooks.setdefault("request", []).append(pacer)
            super().__init__(*args, event_hooks=hooks, **kwargs)

    return PacedClient


def select_initials(archive):
    effective = read_json(archive / "effective-assessment.json")
    selection = {r["case_id"]: r["effective"] for r in effective["attempt_selection"]}
    cases = read_json(archive / "production/inputs/manifest.json")["cases"]
    manifests = {
        name: read_json(archive / name / "manifest.json") for name in ("production", "recovery")
    }
    rows = []
    for case in cases:
        attempt = selection.get(case["id"], "production")
        if attempt not in {"production", "recovery"}:
            raise ValueError("Unexpected effective attempt")
        relative = "cases/" + case["id"] + "/result.json"
        path = confined(archive / attempt, relative)
        if digest(path.read_bytes()) != manifests[attempt]["artifacts_sha256"][relative]:
            raise ValueError("Historical result hash changed")
        result = read_json(path)
        if result.get("initial") is not None:
            if not result.get("initial_usage"):
                raise ValueError("Missing initial budget usage")
            rows.append(
                dict(
                    case_id=case["id"],
                    day=case["day"],
                    attempt=attempt,
                    initial=result["initial"],
                    initial_usage=result["initial_usage"],
                    source_result_sha256=digest(path.read_bytes()),
                    archived_old=result,
                )
            )
    if len(rows) != 28:
        raise ValueError(f"Expected exactly 28 selected initial cards, got {len(rows)}")
    return rows


def freeze(source, target):
    files = sorted(p for p in (source / "src").rglob("*") if p.suffix in {".py", ".md"})
    if not files:
        raise ValueError("Implementation has no source files")
    hashes = {}
    for path in files:
        relative = path.relative_to(source)
        raw = path.read_bytes()
        dest = target / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
        hashes[relative.as_posix()] = digest(raw)
    return hashes


def preservation(before, after):
    groups = {
        "non_section": lambda c: {k: v for k, v in c.items() if k != "report_section"},
        "prose": lambda c: {k: c.get(k) for k in ("analysis", "report_content")},
        "evidence": lambda c: c.get("evidence_items"),
    }
    result = {}
    for name, getter in groups.items():
        a = object_digest(getter(before))
        b = object_digest(getter(after)) if after is not None else None
        result[name] = {
            "before_sha256": a,
            "after_sha256": b,
            "preserved": a == b if b is not None else None,
        }
    return result


def restore_budget(card_id, usage):
    from sage_vllm_daily.agents import Budget

    if any(type(usage[k]) is not int or usage[k] < 0 for k in ("tokens", "tool_calls")):
        raise ValueError("Invalid historical token/tool usage")
    if (
        not isinstance(usage["seconds"], (int, float))
        or not math.isfinite(usage["seconds"])
        or usage["seconds"] < 0
    ):
        raise ValueError("Invalid historical elapsed time")
    # Already exhausted budgets remain exhausted; never cap or reset old usage.
    budget = Budget(card_id, max_tokens=16384, max_tool_calls=16, max_seconds=120)
    budget.tokens = usage["tokens"]
    budget.tool_calls = usage["tool_calls"]
    budget._started -= usage["seconds"]
    return budget


def receipt_valid(raw):
    try:
        from sage_vllm_daily.contracts.report_sections import valid_section_verification
    except ImportError:
        return False  # Legacy confirmation is reported separately, never a modern receipt.
    from sage_vllm_daily.schemas import EvidenceCard, EvidenceCardV2

    if raw is None:
        return False
    for schema in (EvidenceCard, EvidenceCardV2):
        try:
            return valid_section_verification(schema.model_validate(raw))
        except ValueError:
            pass
    return False


def worker(root, output, variant, backend):
    # Must precede ALL sage imports: each worker uses only its frozen package.
    sys.path.insert(0, str(root / "implementation" / variant / "src"))
    from sage_vllm_daily.agents import Trace
    from sage_vllm_daily.agents.section import SectionClassifier
    from sage_vllm_daily.config import ModelConfig, personal_api_key
    from sage_vllm_daily.schemas import EvidenceCard, EvidenceCardV2

    config = ModelConfig.from_env(backend)
    key = personal_api_key(config) if hasattr(config, "provider") else personal_api_key()
    row = read_json(output / "input.json")
    raw = row["initial"]
    card = (EvidenceCardV2 if "origin" in raw else EvidenceCard).model_validate(raw)
    trace = Trace(secrets=(key,))
    archive = HTTPArchive(output / variant / "model-http", trace)
    archive.phase = "section_verify"
    budget = restore_budget(card.card_id, row["initial_usage"])
    result = dict(
        case_id=row["case_id"],
        initial=raw,
        final=None,
        error=None,
        initial_usage=row["initial_usage"],
        valid_section_verification=False,
    )
    try:
        with httpx.Client(
            trust_env=False,
            follow_redirects=False,
            event_hooks={"request": [Pacer(root / "pacing.txt")], "response": [archive]},
        ) as http:
            final = SectionClassifier(
                config, budget=budget, trace=trace, client=http, api_key=key
            ).verify(card)
            result["final"] = final.model_dump(mode="json")
            result["valid_section_verification"] = receipt_valid(result["final"])
    except Exception as error:
        result["error"] = {"type": type(error).__name__}
    result.update(
        usage=budget.used,
        model_responses=archive.count,
        preservation=preservation(raw, result["final"]),
    )
    write_json(output / variant / "result.json", trace.clean(result))
    trace.write_jsonl(output / variant / "trace.jsonl")


def start(output, mode, backend, old=None):
    from sage_vllm_daily.config import ModelConfig

    output.mkdir(parents=True, exist_ok=False)
    implementations = {"new": freeze(ROOT, output / "implementation/new")}
    if old is not None:
        implementations["old"] = freeze(old, output / "implementation/old")
    drivers = {}
    for name in (
        "evaluate_section_repair.py",
        "evaluate_report_sections.py",
        "evaluate_report_pair.py",
    ):
        raw = (ROOT / "scripts" / name).read_bytes()
        dest = output / "driver" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
        drivers[name] = digest(raw)
    manifest = dict(
        status="running",
        mode=mode,
        implementation_sha256=implementations,
        driver_sha256=drivers,
        config=asdict(ModelConfig.from_env(backend)),
        pacing={
            "request_hook": True,
            "minimum_start_interval_seconds": 6,
            "serial": True,
            "pacing_wait_charged_to_budget": True,
        },
        budget={"tokens": 16384, "tool_calls": 16, "seconds": 120},
        budget_semantics="Frozen initial tokens/tool_calls/seconds restored; reconstructed wall timer starts at worker verification. Historical queue/downtime excluded; new request pacing and verification charged.",
        retries="No evaluator retry of failed HTTP200 answers; production classifier may independently audit a reclassification.",
        scope="Section placement only; pending whole cards do not imply report readiness.",
    )
    write_json(output / "manifest.json", manifest)
    return manifest


def finish(output, manifest):
    manifest["status"] = "completed"
    manifest["artifacts_sha256"] = {
        p.relative_to(output).as_posix(): digest(p.read_bytes())
        for p in sorted(output.rglob("*"))
        if p.is_file() and p != output / "manifest.json"
    }
    write_json(output / "manifest.json", manifest)


def run(archive, output, backend=None):
    from sage_vllm_daily.config import DEFAULT_BACKEND

    backend = backend or os.getenv("SAGE_DAILY_BACKEND", DEFAULT_BACKEND)
    rows = select_initials(archive)
    manifest = start(output, "paired", backend, archive / "production/implementation")
    manifest["selection_sha256"] = digest((archive / "effective-assessment.json").read_bytes())
    manifest["comparison"] = (
        "Archived actual old final versus new verification of same frozen initial; no old model rerun."
    )
    manifest["cases"] = [
        {k: v for k, v in r.items() if k not in {"initial", "initial_usage", "archived_old"}}
        for r in rows
    ]
    write_json(output / "manifest.json", manifest)
    for row in rows:
        case = output / "cases" / row["case_id"]
        archived = row.pop("archived_old")
        write_json(case / "old/result.json", archived)
        write_json(case / "input.json", row)
        subprocess.run(
            [
                sys.executable,
                str(output / "driver/evaluate_section_repair.py"),
                "worker",
                str(output),
                str(case),
                "new",
                "--backend",
                backend,
            ],
            check=True,
        )
        print(row["case_id"], "new", flush=True)
    finish(output, manifest)


def production(inputs, output, backend=None):
    """Separate cohort; executes existing production run_case with paced HTTP clients."""
    from sage_vllm_daily.config import DEFAULT_BACKEND

    backend = backend or os.getenv("SAGE_DAILY_BACKEND", DEFAULT_BACKEND)
    manifest = start(output, "production", backend)
    source_raw = (inputs / "manifest.json").read_bytes()
    source = json.loads(source_raw)
    manifest["cases"] = [r for r in source["cases"] if r["day"] == "2026-11-01"]
    manifest["input_manifest_sha256"] = digest(source_raw)
    (output / "inputs").mkdir()
    (output / "inputs/manifest.json").write_bytes(source_raw)
    write_json(output / "manifest.json", manifest)
    subprocess.run(
        [
            sys.executable,
            str(output / "driver/evaluate_section_repair.py"),
            "production-worker",
            str(inputs),
            str(output),
            "--backend",
            backend,
        ],
        check=True,
    )
    finish(output, manifest)


def production_worker(inputs, output, backend):
    sys.path.insert(0, str(output / "implementation/new/src"))
    import evaluate_report_sections as evaluator

    from sage_vllm_daily.config import ModelConfig, personal_api_key
    from sage_vllm_daily.contracts.stages import PreparedInput
    from sage_vllm_daily.schemas import LoopGuardConfig

    source = read_json(inputs / "manifest.json")
    cases = [r for r in source["cases"] if r["day"] == "2026-11-01"]
    if len(cases) != 9:
        raise ValueError("Expected nine production cases")
    key = personal_api_key(ModelConfig.from_env(backend))
    token = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True)
    github_key = token.stdout.strip() if token.returncode == 0 else ""
    original = httpx.Client
    pacer = Pacer(output / "pacing.txt")

    httpx.Client = paced_client_class(original, pacer)
    try:
        for case in cases:
            relative = Path(case["prepared"])
            path = (inputs / relative).resolve()
            if not path.is_relative_to(inputs.resolve()):
                raise ValueError("Prepared path escaped inputs")
            raw = path.read_bytes()
            if digest(raw) != source["files"][relative.as_posix()]:
                raise ValueError("Prepared input changed")
            dest = output / "inputs" / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
            result = evaluator.run_case(
                PreparedInput.model_validate_json(raw),
                case["id"],
                case["day"],
                output / "cases" / case["id"],
                ModelConfig.from_env(backend),
                LoopGuardConfig(
                    max_rounds=8,
                    max_tokens_per_card=16384,
                    max_tool_calls_per_card=16,
                    max_seconds_per_card=120,
                ),
                key,
                github_key,
            )
            result["valid_section_verification"] = receipt_valid(result["final"])
            result["preservation"] = (
                preservation(result["initial"], result["final"]) if result["initial"] else None
            )
            write_json(output / "cases" / case["id"] / "result.json", result)
            print(case["id"], result["error"], flush=True)
    finally:
        httpx.Client = original


def metrics(rows, labels):
    result = dict(
        planned=len(rows),
        correct=0,
        confirmed_correct=0,
        wrong_to_correct=0,
        correct_to_wrong=0,
        correct_to_null=0,
        null_to_correct=0,
        null=0,
        failures=0,
        pending_whole_cards=0,
        initial_correct=0,
        initial_wrong_nonnull=0,
        confirmed_total=0,
        confirmed_wrong=0,
        legacy_confirmed_status=0,
        missing_outputs=0,
        non_section_preserved=0,
        prose_preserved=0,
        evidence_preserved=0,
    )
    for row in rows:
        expected = labels[row["case_id"]]
        old = ((row.get("initial") or {}).get("report_section") or {}).get("section_id")
        new = ((row.get("final") or {}).get("report_section") or {}).get("section_id")
        correct = new is not None and new == expected
        result["initial_correct"] += old is not None and old == expected
        result["initial_wrong_nonnull"] += old is not None and old != expected
        result["confirmed_total"] += bool(row.get("valid_section_verification"))
        result["confirmed_wrong"] += bool(row.get("valid_section_verification")) and not correct
        result["legacy_confirmed_status"] += (
            (row.get("final") or {}).get("report_section") or {}
        ).get("status") == "confirmed"
        result["missing_outputs"] += row.get("final") is None
        if row.get("initial") is not None:
            preservation_result = preservation(row["initial"], row.get("final"))
            for key in ("non_section", "prose", "evidence"):
                result[key + "_preserved"] += preservation_result[key]["preserved"] is True
        result["correct"] += correct
        result["confirmed_correct"] += correct and row.get("valid_section_verification", False)
        result["wrong_to_correct"] += old is not None and old != expected and correct
        result["correct_to_wrong"] += old == expected and new is not None and not correct
        result["correct_to_null"] += old == expected and new is None
        result["null_to_correct"] += old is None and correct
        result["null"] += new is None
        result["failures"] += row.get("error") is not None
        final = row.get("final")
        result["pending_whole_cards"] += final is not None and (
            final.get("final_status") == "pending" or final.get("review_status") != "auto_passed"
        )
    result["accuracy"] = result["correct"] / len(rows) if rows else None
    result["initial_accuracy"] = result["initial_correct"] / len(rows) if rows else None
    result["correction_rate"] = (
        result["wrong_to_correct"] / result["initial_wrong_nonnull"]
        if result["initial_wrong_nonnull"]
        else None
    )
    result["damage_rate"] = (
        result["correct_to_wrong"] / result["initial_correct"]
        if result["initial_correct"]
        else None
    )
    return result


def score(output, labels_path, adjudications):
    manifest = read_json(output / "manifest.json")
    if manifest["status"] != "completed":
        raise ValueError("Incomplete run")
    for relative, expected in manifest["artifacts_sha256"].items():
        if digest(confined(output, relative).read_bytes()) != expected:
            raise ValueError("Run artifact changed: " + relative)
    labels = {r["id"]: r["expected_section"] for r in read_json(labels_path)["cases"]}
    revised = dict(labels)
    revised.update({r["case_id"]: r["section"] for r in read_json(adjudications)["cases"]})
    variants = ("old", "new") if manifest["mode"] == "paired" else ("production",)
    scores = {}
    collected = {}
    for variant in variants:
        pattern = f"*/{variant}/result.json" if variant != "production" else "*/result.json"
        rows = [read_json(p) for p in sorted((output / "cases").glob(pattern))]
        validation = subprocess.run(
            [
                sys.executable,
                str(output / "driver/evaluate_section_repair.py"),
                "receipts",
                str(output),
                variant,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        receipts = json.loads(validation.stdout)
        for row in rows:
            row["valid_section_verification"] = receipts[row["case_id"]]
        collected[variant] = rows
        scores[variant] = {
            "original_labels": metrics(rows, labels),
            "adjudicated_labels": metrics(rows, revised),
        }
    if manifest["mode"] == "paired":
        previous = {r["case_id"]: r for r in collected["old"]}
        paired = [dict(r, initial=previous[r["case_id"]]["final"]) for r in collected["new"]]
        scores["old_final_to_new_final"] = {
            "original_labels": metrics(paired, labels),
            "adjudicated_labels": metrics(paired, revised),
        }
    return {
        "scores": scores,
        "labels_sha256": digest(labels_path.read_bytes()),
        "adjudications_sha256": digest(adjudications.read_bytes()),
        "receipt_validation": "Scorer recomputes valid_section_verification in subprocesses using each frozen implementation.",
        "scope": manifest["scope"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "production", "worker", "production-worker"):
        p = sub.add_parser(name)
        p.add_argument("input", type=Path)
        p.add_argument("output", type=Path)
        # The worker validates via its frozen ModelConfig after selecting its
        # isolated source tree; importing backend choices here would break that.
        p.add_argument("--backend", default=None, help="Backend validated by ModelConfig")
        if name == "worker":
            p.add_argument("variant", choices=("old", "new"))
    p = sub.add_parser("score")
    p.add_argument("output", type=Path)
    p.add_argument("labels", type=Path)
    p.add_argument("adjudications", type=Path)
    p = sub.add_parser("receipts")
    p.add_argument("output", type=Path)
    p.add_argument("variant", choices=("old", "new", "production"))
    args = parser.parse_args()
    if args.command == "run":
        run(args.input.resolve(), args.output.resolve(), args.backend)
    elif args.command == "worker":
        worker(args.input, args.output, args.variant, args.backend)
    elif args.command == "production":
        production(args.input.resolve(), args.output.resolve(), args.backend)
    elif args.command == "production-worker":
        production_worker(args.input, args.output, args.backend)
    elif args.command == "receipts":
        variant = "new" if args.variant == "production" else args.variant
        sys.path.insert(0, str(args.output / "implementation" / variant / "src"))
        pattern = (
            f"*/{args.variant}/result.json" if args.variant != "production" else "*/result.json"
        )
        rows = [read_json(p) for p in (args.output / "cases").glob(pattern)]
        print(json.dumps({r["case_id"]: receipt_valid(r.get("final")) for r in rows}))
    else:
        print(
            json.dumps(
                score(args.output, args.labels, args.adjudications), ensure_ascii=False, indent=2
            )
        )


if __name__ == "__main__":
    main()
