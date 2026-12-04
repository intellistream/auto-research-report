"""Verify an additive generator release and share one day's bounded model budget."""

import hashlib
import json
import os
import runpy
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


def take_option(arguments, name):
    """Remove one entrypoint-only setting before the original CLI parses it."""
    found = []
    remaining = []
    index = 0
    while index < len(arguments):
        value = arguments[index]
        if value == name:
            index += 1
            if index >= len(arguments) or arguments[index].startswith("--"):
                raise ValueError(name + " requires a value")
            found.append(arguments[index])
        elif value.startswith(name + "="):
            found.append(value.split("=", 1)[1])
        else:
            remaining.append(value)
        index += 1
    if len(found) > 1 or (found and not found[0]):
        raise ValueError(name + " must have exactly one nonempty value")
    arguments[:] = remaining
    return found[0] if found else None


def install_seed(arguments):
    """Use the released JSON adapter only for an existing reader recovery."""
    path = take_option(arguments, "--guidance-seed")
    expected = take_option(arguments, "--guidance-seed-sha256")
    if path is None:
        if expected is not None:
            raise ValueError("A guidance checksum requires --guidance-seed")
        return
    checkpoint = option(arguments, "--reader-checkpoint")
    initial_recovery = (
        arguments
        and arguments[0] == "run"
        and "--daily-report" in arguments
        and option(arguments, "--analysis-checkpoint") is not None
        and option(arguments, "--collection") is not None
        and option(arguments, "--output") is not None
        and not any(
            setting in arguments
            for setting in ("--collect", "--resume-collection", "--synthetic", "--no-review")
        )
    )
    if (
        not arguments
        or (arguments[0] != "assemble-report" and not initial_recovery)
        or "--help" in arguments
        or (not initial_recovery and "--model" not in arguments)
        or "--direct-reader-writing" not in arguments
        or option(arguments, "--backend") != "opencode-go"
        or checkpoint is None
    ):
        raise ValueError("Guidance requires assemble-report with a real reader checkpoint")
    checkpoint = Path(checkpoint)
    if not checkpoint.is_dir() or any(
        (checkpoint / name).is_symlink() or not (checkpoint / name).is_file()
        for name in ("reader-entries.json", "reader-delivery.json")
    ):
        raise ValueError("Guidance requires a real reader checkpoint")
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("Guidance seed must be a regular JSON file")
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if expected is not None and actual != expected:
        raise ValueError("Guidance seed checksum differs from the scheduled attempt")
    helper = runpy.run_path(
        str(ROOT / "generator/deploy/daily-report/assemble_current_guidance.py")
    )
    seed, entrypoint, source = helper["load_seed"](path)
    if entrypoint != ROOT / "entrypoint.py" or source != ROOT / "generator/src":
        raise ValueError("Guidance seed does not belong to this active release")
    run_output_root = None
    if initial_recovery:
        initial = Path(option(arguments, "--analysis-checkpoint"))
        collection = Path(option(arguments, "--collection")) / "manifest.json"
        if any(path.is_symlink() or not path.is_file() for path in (initial, collection)):
            raise ValueError("Initial guidance requires archived INITIAL and complete sources")
        initial_value = json.loads(initial.read_text(encoding="utf-8-sig"))
        collection_value = json.loads(collection.read_text(encoding="utf-8-sig"))
        if (
            not isinstance(initial_value, dict)
            or not isinstance(collection_value, dict)
            or initial_value.get("status") != "failed"
            or not initial_value.get("failures")
            or collection_value.get("status") != "complete"
            or not isinstance(seed.get("overview_checkpoint"), dict)
            or "current_report_dir" in seed["overview_checkpoint"]
        ):
            raise ValueError("Initial guidance requires a failed INITIAL and bound overview")
        if seed["overview_checkpoint"].get("day") != option(arguments, "--date"):
            raise ValueError("Overview checkpoint differs from the initial recovery date")
        run_output_root = Path(option(arguments, "--output")).resolve()
    if hashlib.sha256(path.read_bytes()).hexdigest() != actual:
        raise ValueError("Guidance seed changed while loading")
    sys.path.insert(0, str(source))
    from sage_vllm_daily.daily_report import cli as report_cli

    if not Path(report_cli.__file__).resolve().is_relative_to(source):
        raise ValueError("A different generator version was already imported")
    helper["install_guidance"](
        report_cli,
        seed.get("placement_guidance", {}),
        seed.get("summary_context", ""),
        request_guidance=seed.get("request_guidance", {}),
        overview_checkpoint=seed.get("overview_checkpoint"),
        run_output_root=run_output_root,
    )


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
    install_seed(arguments)
    sys.path.insert(0, str(ROOT / "generator/src"))
    from sage_vllm_daily.cli import main as generate

    sys.argv = [sys.argv[0], *arguments]
    return generate()


if __name__ == "__main__":
    raise SystemExit(main())
