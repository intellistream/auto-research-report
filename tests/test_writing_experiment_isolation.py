import json
import subprocess
import sys
from pathlib import Path


def test_both_variants_load_complete_isolated_source_trees(tmp_path):
    root = Path(__file__).resolve().parents[1]
    cards = tmp_path / "cards.jsonl"
    cards.write_text("", encoding="utf-8")
    out = tmp_path / "paired"
    subprocess.run(
        [
            sys.executable,
            str(root / "scripts/evaluate_writing_fidelity.py"),
            "run",
            "--cards",
            str(cards),
            "--output",
            str(out),
            "--baseline-ref",
            "HEAD",
            "--backend",
            "a6000",
        ],
        cwd=root,
        check=True,
        capture_output=True,
    )
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest.get("dependency_isolation") == "full_source_subprocess"
    for name in ("baseline", "candidate"):
        assert (
            out / "implementation" / name / "src/sage_vllm_daily/daily_report/master.svg"
        ).is_file()
        loaded = json.loads((out / name / "loaded-modules.json").read_text(encoding="utf-8"))
        assert loaded
        assert all(
            Path(path).is_relative_to(out / "implementation" / name / "src")
            for path in loaded.values()
        )
