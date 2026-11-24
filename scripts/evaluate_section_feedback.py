"""Pre-registered current-main/feedback classification pairs; labels stay scorer-only.

freeze extracts the 28 historical frozen drafts and every Card from one new day.
run makes one serial old/new attempt per input, without resampling failures.
score measures classification, confirmation, preservation, token and time outcomes.
"""

import argparse
import base64
import gzip
import io
import json
import sqlite3
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

import evaluate_section_repair as repair
from evaluate_report_pair import HTTPArchive, digest, read_json, write_json

ROOT = Path(__file__).resolve().parents[1]
BASELINE = "f152e56b4e88f5d705d4c2f00f291d57004ff649"


class SharedPacer:
    """One six-second start interval shared by bounded concurrent workers."""

    def __init__(self, path):
        self.path = path

    def __call__(self, request):
        with closing(sqlite3.connect(self.path, timeout=120)) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS pacing (id INTEGER PRIMARY KEY, started REAL)"
            )
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute("SELECT started FROM pacing WHERE id = 1").fetchone()
            if previous is not None:
                time.sleep(max(0, previous[0] + 6 - time.time()))
            connection.execute("INSERT OR REPLACE INTO pacing VALUES (1, ?)", (time.time(),))


def historical_rows():
    archive = ROOT / "docs/quality-cases/section-primary-role-20261104"
    packed = archive / "approval-artifacts.json.gz"
    files = json.loads(gzip.decompress(packed.read_bytes()))["files"]
    rows = []
    for relative, encoded in sorted(files.items()):
        if not relative.endswith("/input.json"):
            continue
        raw = base64.b64decode(encoded)
        row = json.loads(raw)
        assignment = row["initial"].get("report_section")
        if assignment is not None:
            assignment["taxonomy_version"] = "inference-v2"
            if assignment["section_id"] == "output_reclamation":
                # This draft is #65037's in-place Responses streaming append,
                # not resource release. Preserve the original in the source archive.
                assert row["case_id"] == "2026-11-02-vllm-65037"
                assignment["section_id"] = "output_return"
        rows.append({**row, "cohort": "historical", "source_input_sha256": digest(raw)})
    assert len(rows) == 28
    labels = {
        row["id"]: row["expected_section"]
        for row in read_json(archive / "evaluator-labels.json")["cases"]
    }
    labels.update(
        {
            row["case_id"]: row["section"]
            for row in read_json(archive / "adjudications.json")["cases"]
        }
    )
    revised = read_json(
        ROOT / "docs/quality-cases/section-feedback-20261124/historical-labels.json"
    )
    assert revised["source_sha256"] == digest(packed.read_bytes())
    labels.update({row["case_id"]: row["section"] for row in revised["cases"]})
    return (
        rows,
        labels,
        {
            "archive_sha256": digest(packed.read_bytes()),
            "historical_labels_sha256": digest(
                (
                    ROOT / "docs/quality-cases/section-feedback-20261124/historical-labels.json"
                ).read_bytes()
            ),
        },
    )


def freeze(output, heldout_cards, heldout_labels):
    output.mkdir(parents=True, exist_ok=False)
    rows, labels, provenance = historical_rows()
    heldout_raw = heldout_cards.read_bytes()
    declared = read_json(heldout_labels)
    assert declared["source_sha256"] == digest(heldout_raw)
    heldout = [json.loads(line) for line in heldout_raw.splitlines() if line.strip()]
    assert len(heldout) == 25
    for card in heldout:
        identity = card["event"].get("subject_id") or card["event"].get("event_id")
        rows.append(
            dict(
                case_id=identity,
                day=declared["day"],
                cohort="heldout",
                initial=card,
                initial_usage=dict(tokens=0, tool_calls=0, seconds=0),
                source_input_sha256=digest(
                    json.dumps(card, ensure_ascii=False, sort_keys=True).encode()
                ),
            )
        )
    labels.update({row["case_id"]: row["section"] for row in declared["cases"]})
    assert len(rows) == len({row["case_id"] for row in rows}) == 53
    assert set(labels) >= {row["case_id"] for row in rows}
    tar = subprocess.check_output(["git", "archive", BASELINE, "src"], cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(tar)) as archive:
        archive.extractall(output / "implementation/old", filter="data")
    baseline_root = output / "implementation/old"
    implementations = {
        "old": {
            path.relative_to(baseline_root).as_posix(): digest(path.read_bytes())
            for path in sorted((baseline_root / "src").rglob("*"))
            if path.suffix in {".py", ".md"}
        },
        "new": repair.freeze(ROOT, output / "implementation/new"),
    }
    # No labels enter the worker inputs or model payloads.
    for row in rows:
        write_json(output / "cases" / row["case_id"].replace(":", "_") / "input.json", row)
    write_json(output / "scorer-labels.json", labels)
    write_json(output / "heldout-labels.json", declared)
    for name in (
        "evaluate_section_feedback.py",
        "evaluate_section_repair.py",
        "evaluate_report_pair.py",
    ):
        destination = output / "driver" / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((ROOT / "scripts" / name).read_bytes())
    sys.path.insert(0, str(ROOT / "src"))
    from sage_vllm_daily.config import ModelConfig

    write_json(
        output / "manifest.json",
        dict(
            status="frozen_before_model_results",
            baseline=BASELINE,
            model_config=asdict(ModelConfig.for_report("opencode-go")),
            implementation_sha256=implementations,
            driver_sha256={
                path.name: digest(path.read_bytes())
                for path in sorted((output / "driver").glob("*.py"))
            },
            heldout_source_sha256=digest(heldout_raw),
            heldout_labels_sha256=digest(heldout_labels.read_bytes()),
            historical_provenance=provenance,
            adaptation="Historical taxonomy_version inference-v1 -> inference-v2; only #65037 output_reclamation -> output_return, source archive retained unchanged.",
            budget="Historical: restore each original draft's consumed 16384-token/120-second budget. Heldout: new classification-only 16384-token/120-second budget; not a whole-pipeline recovery claim.",
            protocol="One attempt per variant and case; classifier's existing bounded protocol and Retry-After handling only, no evaluator resampling or dropped failures; global six-second model request pacing charged to card budget.",
            concurrency=3,
            order="Case IDs sorted; within case old/new order alternates by sorted position.",
            cases=[
                {key: row[key] for key in ("case_id", "day", "cohort", "source_input_sha256")}
                for row in sorted(rows, key=lambda row: row["case_id"])
            ],
        ),
    )


def worker(root, case, variant):
    sys.path.insert(0, str(root / "implementation" / variant / "src"))
    import httpx

    from sage_vllm_daily.agents import Trace
    from sage_vllm_daily.agents.section import SectionClassifier
    from sage_vllm_daily.config import ModelConfig, personal_api_key
    from sage_vllm_daily.schemas import EvidenceCard

    config = ModelConfig.for_report("opencode-go")
    manifest = read_json(root / "manifest.json")
    assert asdict(config) == manifest["model_config"]
    row = read_json(case / "input.json")
    card = EvidenceCard.model_validate(row["initial"])
    key = personal_api_key(config)
    trace = Trace(secrets=(key,))
    archive = HTTPArchive(case / variant / "model-http", trace)
    archive.phase = "section_verify"
    budget = repair.restore_budget(card.card_id, row["initial_usage"])
    result = dict(
        case_id=row["case_id"],
        cohort=row["cohort"],
        initial=row["initial"],
        initial_usage=row["initial_usage"],
        final=None,
        error=None,
        valid_section_verification=False,
    )
    try:
        with httpx.Client(
            trust_env=False,
            follow_redirects=False,
            event_hooks={"request": [SharedPacer(root / "pacing.sqlite3")], "response": [archive]},
        ) as http:
            final = SectionClassifier(
                config, budget=budget, trace=trace, client=http, api_key=key
            ).verify(card)
        result["final"] = final.model_dump(mode="json")
        result["valid_section_verification"] = repair.receipt_valid(result["final"])
    except Exception as error:
        result["error"] = dict(type=type(error).__name__)
    result.update(
        usage=budget.used,
        model_responses=archive.count,
        preservation=repair.preservation(row["initial"], result["final"]),
    )
    write_json(case / variant / "result.json", trace.clean(result))
    trace.write_jsonl(case / variant / "trace.jsonl")


def run(root):
    manifest = read_json(root / "manifest.json")
    assert manifest["status"] == "frozen_before_model_results"
    manifest["status"] = "running"
    write_json(root / "manifest.json", manifest)
    started = time.monotonic()

    def paired_case(index, row):
        case = root / "cases" / row["case_id"].replace(":", "_")
        for variant in ("old", "new") if index % 2 == 0 else ("new", "old"):
            subprocess.run(
                [
                    sys.executable,
                    str(root / "driver/evaluate_section_feedback.py"),
                    "worker",
                    str(root),
                    str(case),
                    variant,
                ],
                check=True,
            )
            print(index + 1, row["case_id"], variant, flush=True)

    with ThreadPoolExecutor(max_workers=manifest["concurrency"]) as executor:
        tasks = [
            executor.submit(paired_case, index, row) for index, row in enumerate(manifest["cases"])
        ]
        for task in as_completed(tasks):
            task.result()
    manifest["elapsed_wall_seconds"] = time.monotonic() - started
    repair.finish(root, manifest)


def score(root):
    manifest = read_json(root / "manifest.json")
    assert manifest["status"] == "completed"
    for relative, expected in manifest["artifacts_sha256"].items():
        assert digest((root / relative).read_bytes()) == expected, relative
    labels = read_json(root / "scorer-labels.json")
    result = {}
    for cohort in ("historical", "heldout", "all"):
        result[cohort] = {}
        for variant in ("old", "new"):
            rows = [
                read_json(path) for path in sorted((root / "cases").rglob(f"{variant}/result.json"))
            ]
            assert len(rows) == len(manifest["cases"])
            assert {row["case_id"] for row in rows} == {row["case_id"] for row in manifest["cases"]}
            rows = [row for row in rows if cohort == "all" or row["cohort"] == cohort]
            definite = [row for row in rows if labels[row["case_id"]] is not None]
            ambiguous = [row for row in rows if labels[row["case_id"]] is None]
            metrics = repair.metrics(definite, labels)
            metrics.update(
                planned_all=len(rows),
                ambiguous_reference=len(ambiguous),
                ambiguous_unconfirmed=sum(
                    row["final"] is not None and not row["valid_section_verification"]
                    for row in ambiguous
                ),
                ambiguous_false_confirmation=sum(
                    row["valid_section_verification"] for row in ambiguous
                ),
                missing_outputs_all=sum(row["final"] is None for row in rows),
                non_section_preserved_all=sum(
                    row["preservation"]["non_section"]["preserved"] is True for row in rows
                ),
                incremental_tokens=sum(
                    row["usage"]["tokens"] - row["initial_usage"]["tokens"] for row in rows
                ),
                incremental_seconds=sum(
                    row["usage"]["seconds"] - row["initial_usage"]["seconds"] for row in rows
                ),
                model_responses=sum(row["model_responses"] for row in rows),
                model_attempts=sum(
                    sum(
                        json.loads(line)["kind"] == "llm"
                        for line in (
                            root
                            / "cases"
                            / row["case_id"].replace(":", "_")
                            / variant
                            / "trace.jsonl"
                        )
                        .read_text("utf-8")
                        .splitlines()
                    )
                    for row in rows
                ),
                returned_outputs=sum(row["final"] is not None for row in rows),
            )
            result[cohort][variant] = metrics
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("freeze")
    p.add_argument("output", type=Path)
    p.add_argument("heldout_cards", type=Path)
    p.add_argument("heldout_labels", type=Path)
    for command in ("run", "score"):
        sub.add_parser(command).add_argument("root", type=Path)
    p = sub.add_parser("worker")
    p.add_argument("root", type=Path)
    p.add_argument("case", type=Path)
    p.add_argument("variant", choices=("old", "new"))
    args = parser.parse_args()
    if args.command == "freeze":
        freeze(args.output, args.heldout_cards, args.heldout_labels)
    elif args.command == "worker":
        worker(args.root, args.case, args.variant)
    elif args.command == "run":
        run(args.root)
    else:
        print(json.dumps(score(args.root), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
