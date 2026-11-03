"""Read-only comparison of already captured evidence and draft outputs; no model calls."""
import hashlib
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT.parents[2]
OLD = WORKSPACE / "auto-research-report/docs/quality-cases/editorial-facts-tables-20261102"
NEW = ROOT.parent


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


out = {
    "assessment_type": "Independent Codex model-assisted source check; not human-blind or independent human truth",
    "model_calls_for_draft_assessment": 0,
    "sources": "Archived captured input.json only; no live website refresh or benchmark rerun",
    "cases": {},
}
for case in ("a7", "transfer"):
    old_dir, new_dir = OLD / f"{case}-run3", NEW / f"{case}-run1"
    old, new = read(old_dir / "result.json"), read(new_dir / "result.json")
    selected = ["input.json", "result.json", "draft.md", "run.json", "trace.json", "usage.json"]
    case_out = {
        "old_dir": str(old_dir),
        "new_dir": str(new_dir),
        "input_json_equal": read(old_dir / "input.json") == read(new_dir / "input.json"),
        "sha256": {version: {name: digest(folder / name) for name in selected} for version, folder in (("old", old_dir), ("new", new_dir))},
        "old_structural_pass": old["structural_pass"],
        "new_structural_pass": new["structural_pass"],
        "old_issues": old["issues"],
        "new_issues": new["issues"],
        "old_fields": list(old["document"]["fields"]),
        "new_fields": list(new["document"]["fields"]),
        "unchanged_deterministic_fields": {name: old["document"]["fields"].get(name) == new["document"]["fields"].get(name) for name in ("measurement", "interpretation", "scope", "validation")},
        "claim_status_counts": dict(Counter(r["status"] for r in new["claim_reviews"])),
        "review_verdict_counts": dict(Counter(r["review"]["verdict"] for r in new["claim_reviews"] if "review" in r)),
        "attempt_task_counts": dict(Counter(a["task"] for a in new["attempts"])),
        "new_usage": read(new_dir / "usage.json"),
        "old_usage": read(old_dir / "usage.json"),
        "new_claim_reviews": new["claim_reviews"],
    }
    out["cases"][case] = case_out
(ROOT / "draft-comparison.json").write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps({name: {k:v for k,v in result.items() if k in {"input_json_equal", "old_structural_pass", "new_structural_pass", "unchanged_deterministic_fields", "claim_status_counts", "review_verdict_counts", "attempt_task_counts"}} for name,result in out["cases"].items()}, ensure_ascii=False, indent=2))
