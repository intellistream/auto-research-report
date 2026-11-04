"""Collect existing run artifacts without executing application or model code."""
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RUNS = ROOT.parent
version = int(sys.argv[1])
output = {"version": version, "assessment": "Codex model-assisted archived-source review; not human-blind", "grading_model_requests": 0, "cases": {}}


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


for case in ("a7", "transfer"):
    folder = RUNS / f"{case}-run{version}"
    data = read(folder / "result.json")
    raw_opinions, failed_attempts = [], []
    for number, attempt in enumerate(data["attempts"], 1):
        if attempt["task"] != "claim_review":
            continue
        payloads = {c["claim_id"]: c for c in attempt["input"]["claims"]}
        response = attempt.get("response")
        if not response:
            failed_attempts.append({"attempt": number, "error": attempt.get("error"), "claim_ids": list(payloads)})
            continue
        for opinion in response.get("reviews", []):
            claim = payloads.get(opinion["claim_id"])
            row = {"attempt": number, "opinion": opinion, "input_claim": claim}
            if claim:
                row["source"] = attempt["input"]["sources"][claim["source_id"]]
                comparison = opinion.get("comparison")
                if isinstance(comparison, dict):
                    row["source_excerpt_exact"] = comparison["source_object"] in row["source"]
                    row["text_excerpt_exact"] = comparison["text_object"] in claim.get("proposed_text", claim["text"])
            raw_opinions.append(row)
    baselines = {}
    for previous in (1, 2, 4):
        prior_folder = RUNS / f"{case}-run{previous}"
        if previous == version or not prior_folder.exists():
            continue
        prior = read(prior_folder / "result.json")
        baselines[str(previous)] = {
            "input_json_equal": read(folder / "input.json") == read(prior_folder / "input.json"),
            "deterministic_fields_equal": {name: data["document"]["fields"].get(name) == prior["document"]["fields"].get(name) for name in ("measurement", "interpretation", "scope", "validation")},
        }
    trace = read(folder / "trace.json")
    usage_by_role = {}
    for role in ("research", "review"):
        rows = [r for r in trace if r.get("role") == role]
        usage_by_role[role] = {
            "requests": len(rows),
            "prompt_tokens": sum(r.get("prompt_tokens", 0) for r in rows),
            "completion_tokens": sum(r.get("completion_tokens", 0) for r in rows),
            "total_tokens": sum(r.get("tokens", 0) for r in rows),
            "usage_estimated": any(r.get("usage_estimated", False) for r in rows),
        }
    names = ["input.json", "result.json", "draft.md", "trace.json", "usage.json", "run.json", "raw-responses.json"]
    output["cases"][case] = {
        "folder": str(folder),
        "sha256": {name: hashlib.sha256((folder / name).read_bytes()).hexdigest() for name in names if (folder / name).exists()},
        "missing_artifacts": [name for name in names if not (folder / name).exists()],
        "baselines": baselines,
        "issues": data["issues"],
        "structural_pass": data["structural_pass"],
        "claims": data["claims"],
        "claim_reviews": data["claim_reviews"],
        "raw_opinions": raw_opinions,
        "failed_review_attempts": failed_attempts,
        "raw_verdict_counts": dict(Counter(r["opinion"]["verdict"] for r in raw_opinions)),
        "review_status_counts": dict(Counter(r["status"] for r in data["claim_reviews"])),
        "attempt_task_counts": dict(Counter(a["task"] for a in data["attempts"])),
        "usage": read(folder / "usage.json"),
        "usage_by_role": usage_by_role,
    }
target = ROOT / f"run{version}-evidence.json"
target.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps({case: {key: value for key, value in item.items() if key in ("structural_pass", "baselines", "raw_verdict_counts", "review_status_counts", "attempt_task_counts", "usage", "usage_by_role")} for case, item in output["cases"].items()}, ensure_ascii=False, indent=2))
