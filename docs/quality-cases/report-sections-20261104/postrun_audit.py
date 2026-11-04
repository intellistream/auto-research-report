"""Offline audit of sealed attempts; never calls a model or changes run files."""
import hashlib
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1] / "auto-research-report"


def read(path):
    return json.loads(path.read_text("utf-8"))


labels = {r["id"]: r["expected_section"] for r in read(
    ROOT.parent / "2026-11-03-section-evaluation/production/inputs/evaluator_labels.json"
)["cases"]}
labels.update({r["case_id"]: r["section"] for r in read(
    REPO / "examples/eval/report-section-adjudications-20261104.json"
)["cases"]})


def audit(name, pattern):
    root = ROOT / name
    manifest = read(root / "manifest.json")
    assert manifest["status"] == "completed"
    for relative, expected in manifest["artifacts_sha256"].items():
        path = (root / relative).resolve()
        assert path.is_relative_to(root.resolve())
        assert hashlib.sha256(path.read_bytes()).hexdigest() == expected, relative
    rows, statuses, errors, http, traces = [], Counter(), Counter(), Counter(), Counter()
    for path in sorted((root / "cases").glob(pattern)):
        raw = read(path)
        initial, final = raw.get("initial"), raw.get("final")
        assignment = (final or {}).get("report_section") or {}
        checkpoint = path.parent / "analysis-failure.json"
        failure = read(checkpoint)["failures"][0] if checkpoint.exists() else None
        row = dict(case_id=raw["case_id"], expected=labels.get(raw["case_id"]),
                   initial_section=((initial or {}).get("report_section") or {}).get("section_id"),
                   final_section=assignment.get("section_id"), section_status=assignment.get("status"),
                   receipt_valid=raw.get("valid_section_verification", False),
                   final_status=(final or {}).get("final_status"),
                   review_status=(final or {}).get("review_status"),
                   error=raw.get("error"), analysis_failure=failure,
                   usage=raw.get("usage"), preservation=raw.get("preservation"))
        verdicts = (final or {}).get("review_history", [])
        row["escalate_reason"] = verdicts[-1].get("escalate_reason") if verdicts else None
        statuses[row["final_status"] or "no_card"] += 1
        if raw.get("error"):
            errors[raw["error"]["type"]] += 1
        for f in path.parent.glob("model-http/*.json"):
            http[str(read(f)["status_code"])] += 1
        for f in path.parent.glob("trace.jsonl"):
            for line in f.read_text("utf-8").splitlines():
                rec = json.loads(line)
                if rec.get("kind") == "section_verification":
                    traces[rec.get("reason", rec.get("status", "unknown"))] += 1
        rows.append(row)
    return dict(cases=rows, final_status_counts=dict(statuses), outer_errors=dict(errors),
                model_http_statuses=dict(http), section_trace_failures=dict(traces),
                sealed_artifacts_verified=len(manifest["artifacts_sha256"]))


result = {name: audit(name, pattern) for name, pattern in (
    ("paired", "*/new/result.json"), ("production-r2", "*/result.json"),
    ("preservation-r2", "*/new/result.json"),
)}
(ROOT / "postrun-audit.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
for name, data in result.items():
    print(name, {key: value for key, value in data.items() if key != "cases"})
