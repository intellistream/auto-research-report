"""Verify an additive generator release and share one day's bounded model budget."""

import hashlib
import json
import os
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def option(arguments, name):
    for index, value in enumerate(arguments):
        if value == name:
            return arguments[index + 1] if index + 1 < len(arguments) else None
        if value.startswith(name + "="):
            return value.split("=", 1)[1]
    return None


def verify_release():
    receipt = json.loads((ROOT / "release-receipt.json").read_text(encoding="utf-8"))
    for name, expected in receipt["files_sha256"].items():
        path = ROOT / name
        if not path.resolve().is_relative_to(ROOT) or path.is_symlink() or not path.is_file():
            raise RuntimeError("Generator release path is invalid")
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise RuntimeError("Generator release checksum differs: " + name)
    return receipt


def main():
    receipt = verify_release()
    if sys.argv[1:] == ["--release-info"]:
        print(
            json.dumps(
                {
                    key: receipt[key]
                    for key in (
                        "release_id",
                        "base_commit",
                        "model_policy",
                        "flash_model",
                        "deep_model",
                        "daily_kimi_limit",
                        "arxiv_date_basis",
                    )
                }
            )
        )
        return 0
    arguments = list(sys.argv[1:])
    if (
        arguments
        and "--help" not in arguments
        and arguments[0] in {"run", "assemble-report"}
        and option(arguments, "--backend") == "opencode-go"
    ):
        day = option(arguments, "--date")
        if day is None:
            raise ValueError("A dated report is required for the shared model budget")
        day = date.fromisoformat(day).isoformat()
        if option(arguments, "--model-state-dir") is None:
            arguments.extend(
                [
                    "--model-state-dir",
                    str(Path("/root/daily-report/data/production/days") / day / "model-routing"),
                ]
            )
    os.environ["SAGE_DAILY_MODEL_RELEASE"] = receipt["release_id"]
    sys.path.insert(0, str(ROOT / "generator/src"))
    from sage_vllm_daily.cli import main as generate

    sys.argv = [sys.argv[0], *arguments]
    return generate()


if __name__ == "__main__":
    raise SystemExit(main())
