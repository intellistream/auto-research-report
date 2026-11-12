"""Stage a private v2.0 handoff for the website's review and import."""

import argparse
import hashlib
import json
import shutil
import tempfile
from datetime import date
from pathlib import Path

ARTIFACTS = ("report.json", "flow.png")
REVIEWABLE_STATUSES = {
    "completed_program_checks",
    "complete_with_pending",
    "partial_draft",
    "no_cards",
}


def stage_bundle(run_root: Path, day: date, output: Path) -> None:
    reports = sorted(
        path
        for path in (run_root / day.isoformat()).glob("live-*/daily-report")
        if not path.parent.name.endswith(".failed") and (path / "manifest.json").is_file()
    )
    if len(reports) != 1:
        raise ValueError(f"expected one delivered daily report for {day}, found {len(reports)}")
    report_dir = reports[0]
    manifest_path = report_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    if (
        manifest["schema_version"] != "daily-report-run/0.1"
        or manifest["synthetic"] is not False
        or manifest["status"] not in REVIEWABLE_STATUSES
    ):
        raise ValueError("only a real, delivered report can be staged for review")
    if output.exists() or output.is_symlink():
        raise ValueError("bundle output already exists")

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="daily-web-", dir=output.parent) as temporary:
        stage = Path(temporary) / "bundle"
        stage.mkdir()
        shutil.copyfile(manifest_path, stage / "manifest.json")
        for name in ARTIFACTS:
            source = report_dir / name
            data = source.read_bytes()
            if hashlib.sha256(data).hexdigest() != manifest["artifacts"][name]:
                raise ValueError(f"{name} does not match the run manifest")
            (stage / name).write_bytes(data)
        report = json.loads((stage / "report.json").read_bytes())
        if (
            report["schema_version"] != "daily-report/0.4"
            or report["synthetic"] is not False
            or report["day"] != day.isoformat()
        ):
            raise ValueError("report schema, provenance or date does not match the requested day")
        stage.rename(output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        stage_bundle(args.run_root, args.date, args.output)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Could not stage daily report: {error}\n")
    print(f"Staged {args.date} for website review at {args.output}")


if __name__ == "__main__":
    main()
