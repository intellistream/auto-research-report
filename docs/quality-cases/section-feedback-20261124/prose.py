"""All three archived nonempty reader-prose Cards; fidelity only, no class labels."""

import argparse
import base64
import gzip
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SIBLINGS = Path(__file__).resolve().parent
sys.path.insert(
    0, str(SIBLINGS if (SIBLINGS / "evaluate_section_feedback.py").is_file() else REPO / "scripts")
)
import evaluate_section_feedback as paired  # noqa: E402
import evaluate_section_repair as repair  # noqa: E402
from evaluate_report_pair import digest, read_json, write_json  # noqa: E402


def prepare(parent, output, mechanism):
    output.mkdir(parents=True, exist_ok=False)
    manifest = read_json(parent / "manifest.json")
    assert manifest["status"] == "completed"
    packed = (
        REPO / "docs/quality-cases/section-primary-role-20261104/preservation-artifacts.json.gz"
    )
    files = json.loads(gzip.decompress(packed.read_bytes()))["files"]
    rows = []
    for path, encoded in sorted(files.items()):
        if not path.endswith("/input.json"):
            continue
        raw = base64.b64decode(encoded)
        row = json.loads(raw)
        assert row["initial"]["report_content"] is not None
        assert row["initial_usage"] == dict(tokens=0, tool_calls=0, seconds=0)
        write_json(
            output / "cases" / row["case_id"].replace(":", "_") / "input.json",
            {**row, "cohort": "prose"},
        )
        rows.append(dict(case_id=row["case_id"], source_path=path, source_input_sha256=digest(raw)))
    assert len(rows) == 3
    implementation = repair.freeze(parent / "implementation/new", output / "implementation/new")
    assert implementation == manifest["implementation_sha256"]["new"]
    (output / "driver").mkdir()
    for name in (
        "evaluate_section_feedback.py",
        "evaluate_section_repair.py",
        "evaluate_report_pair.py",
    ):
        (output / "driver" / name).write_bytes((REPO / "scripts" / name).read_bytes())
    (output / "driver/prose.py").write_bytes(Path(__file__).read_bytes())
    write_json(
        output / "manifest.json",
        dict(
            status="frozen_before_model_results",
            mode="nonempty_prose_fidelity_only",
            selection="Every one of the three existing preservation archive inputs; no result/label selection.",
            source_archive_sha256=digest(packed.read_bytes()),
            parent_run_manifest_sha256=digest((parent / "manifest.json").read_bytes()),
            implementation_sha256={"new": implementation},
            model_config=manifest["model_config"],
            driver_sha256={
                path.name: digest(path.read_bytes()) for path in (output / "driver").glob("*.py")
            },
            shared_rate_limiter=str((mechanism / "pacing.sqlite3").resolve()),
            budget="Fresh classification-only 16384 tokens/16 tools/120 seconds per Card, as in the original three probes. Separate from accuracy and shared-rejection cohorts.",
            classification_labels=None,
            cases=rows,
        ),
    )


def worker(root, case):
    original = paired.SharedPacer
    shared = Path(read_json(root / "manifest.json")["shared_rate_limiter"])
    paired.SharedPacer = lambda ignored: original(shared)
    paired.worker(root, case, "new")


def run(root):
    manifest = read_json(root / "manifest.json")
    assert manifest["status"] == "frozen_before_model_results"
    manifest["status"] = "running"
    write_json(root / "manifest.json", manifest)
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=3) as executor:
        tasks = [
            executor.submit(
                subprocess.run,
                [
                    sys.executable,
                    str(root / "driver/prose.py"),
                    "worker",
                    str(root),
                    str(root / "cases" / row["case_id"].replace(":", "_")),
                ],
                check=True,
            )
            for row in manifest["cases"]
        ]
        for task in as_completed(tasks):
            task.result()
    manifest["elapsed_wall_seconds"] = time.monotonic() - started
    repair.finish(root, manifest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("parent", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("mechanism", type=Path)
    sub.add_parser("run").add_argument("root", type=Path)
    p = sub.add_parser("worker")
    p.add_argument("root", type=Path)
    p.add_argument("case", type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.parent, args.output, args.mechanism)
    elif args.command == "run":
        run(args.root)
    else:
        worker(args.root, args.case)
