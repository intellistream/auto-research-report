"""Actual CLI run with unchanged captured evidence; freeze the code for every attempt."""
import shutil
import sys
from pathlib import Path

from sage_vllm_daily.cli import main
from sage_vllm_daily.editorial.cli import implementation_fingerprints

root = Path(__file__).resolve().parent
repo = root.parents[1] / "auto-research-report"
case, version = sys.argv[1:3]
assert case in {"a7", "transfer"} and version.isdigit()
snapshot = root / f"{case}-implementation{version}"
snapshot.mkdir(exist_ok=False)
for relative in implementation_fingerprints():
    target = snapshot / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(repo / "src/sage_vllm_daily" / relative, target)
shutil.copyfile(repo / "pyproject.toml", snapshot / "pyproject.toml")
source = repo / "docs/quality-cases/editorial-facts-tables-20261102" / f"{case}-input.json"
sys.argv = ["sage-daily", "write-entry", "--input", str(source), "--output", str(root / f"{case}-run{version}"), "--backend", "a100"]
raise SystemExit(main())
