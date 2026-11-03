"""Replay captured successes/failures against their byte-frozen implementation.

Uses current unchanged package scaffolding plus the selected implementation
snapshot in a temporary directory. No model requests or source edits occur.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def worker(case):
    from sage_vllm_daily.agents import Budget
    from sage_vllm_daily.agents.editorial import EditorialAgent
    from sage_vllm_daily.agents.harness import HarnessError
    from sage_vllm_daily.editorial.cli import read_packet

    folder = ROOT / case
    original = json.loads((folder / "result.json").read_text(encoding="utf-8"))
    packet = read_packet(json.loads((folder / "input.json").read_text(encoding="utf-8")))

    class ReplayHarness:
        def __init__(self):
            self.index = 0

        def run_structured(self, role, system, user, schema, budget):
            attempt = original["attempts"][self.index]
            self.index += 1
            assert system == attempt["prompt"], "Prompt changed"
            assert json.loads(user) == attempt["input"], "Request changed"
            assert schema.model_json_schema() == attempt["schema"], "Contract changed"
            if attempt["error"]:
                assert attempt["error"] == "HarnessError", "Unsupported recorded failure"
                raise HarnessError("Recorded failure; no network request")
            return schema.model_validate(attempt["response"])

    harness = ReplayHarness()
    result = EditorialAgent(
        harness, Budget(packet.case_id, max_tokens=36000, max_tool_calls=0, max_seconds=150)
    ).write(packet.case_id, packet.title, packet.evidence_items)
    actual = {**result.model_dump(mode="json"), "structural_pass": result.structural_pass}
    assert actual == original, f"Result changed: {case}"
    assert harness.index == len(original["attempts"])
    print(f"{case}: identical result; {harness.index} captured calls; zero model calls")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append")
    parser.add_argument("--worker")
    args = parser.parse_args()
    if args.worker:
        worker(args.worker)
        return
    mapping = json.loads((ROOT / "snapshots.json").read_text(encoding="utf-8"))
    package = ROOT.parents[2] / "src/sage_vllm_daily"
    for case in args.case or mapping:
        snapshot = ROOT / mapping[case]
        run = json.loads((ROOT / case / "run.json").read_text(encoding="utf-8"))
        for name, digest in run["implementation_sha256"].items():
            assert hashlib.sha256((snapshot / name).read_bytes()).hexdigest() == digest
        with tempfile.TemporaryDirectory(prefix="editorial-claims-replay-") as temp:
            target = Path(temp) / "sage_vllm_daily"
            shutil.copytree(package, target, ignore=shutil.ignore_patterns("__pycache__"))
            for path in snapshot.rglob("*"):
                if path.is_file() and path.name != "pyproject.toml":
                    output = target / path.relative_to(snapshot)
                    output.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, output)
            env = dict(os.environ, PYTHONPATH=temp, PYTHONIOENCODING="utf-8")
            subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "--worker", case],
                env=env,
                check=True,
            )


if __name__ == "__main__":
    main()
