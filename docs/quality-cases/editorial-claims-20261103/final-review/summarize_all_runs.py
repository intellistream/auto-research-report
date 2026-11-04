"""Summarize archived service usage and request outcomes; make no model calls."""
import hashlib
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RUNS = ROOT.parent


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def entry(folder, group):
    traces = [r for r in read(folder / "trace.json") if r.get("kind") == "llm"]
    responses = read(folder / "raw-responses.json")
    usage_records = [r["body"]["usage"] for r in responses if isinstance(r.get("body"), dict) and isinstance(r["body"].get("usage"), dict)]
    row = {
        "name": folder.name,
        "group": group,
        "folder": str(folder),
        "attempted_llm_calls": len(traces),
        "http_status_counts": dict(Counter(str(r["status_code"]) for r in responses)),
        "http_200_calls": sum(r["status_code"] == 200 for r in responses),
        "http_non200_calls": sum(r["status_code"] != 200 for r in responses),
        "calls_without_archived_http_response": len(traces) - len(responses),
        "trace_status_counts": dict(Counter(r["status"] for r in traces)),
        "server_usage_response_count": len(usage_records),
        "calls_without_server_usage": len(traces) - len(usage_records),
        "server_reported_prompt_tokens": sum(r.get("prompt_tokens", 0) for r in usage_records),
        "server_reported_completion_tokens": sum(r.get("completion_tokens", 0) for r in usage_records),
        "server_reported_total_tokens": sum(r.get("total_tokens", 0) for r in usage_records),
        "trace_accounted_total_tokens": sum(r.get("tokens", 0) for r in traces),
        "usage_estimated_in_trace": any(r.get("usage_estimated", False) for r in traces),
        "missing_usage_interpretation": "Actual service cost is unknown for calls without server usage; local zero is not proof of zero cost.",
        "sha256": {name: hashlib.sha256((folder / name).read_bytes()).hexdigest() for name in ("run.json", "trace.json", "usage.json", "raw-responses.json")},
    }
    result_path = folder / "result.json"
    if result_path.exists():
        result = read(result_path)
        raw_verdicts = [op["verdict"] for attempt in result["attempts"] if attempt["task"] == "claim_review" and attempt.get("response") for op in attempt["response"].get("reviews", [])]
        row.update({
            "structural_pass": result["structural_pass"],
            "accepted_claim_count": len(result["claims"]),
            "review_calls": sum(a["task"] == "claim_review" for a in result["attempts"]),
            "claim_patch_calls": sum(a["task"] == "claim_patch" for a in result["attempts"]),
            "raw_review_verdict_counts": dict(Counter(raw_verdicts)),
            "claim_status_counts": dict(Counter(r["status"] for r in result["claim_reviews"])),
            "issues": result["issues"],
        })
    return row


def totals(rows):
    numeric_keys = ("attempted_llm_calls", "http_200_calls", "http_non200_calls", "calls_without_archived_http_response", "server_usage_response_count", "calls_without_server_usage", "server_reported_prompt_tokens", "server_reported_completion_tokens", "server_reported_total_tokens", "trace_accounted_total_tokens")
    combined = {key: sum(r[key] for r in rows) for key in numeric_keys}
    counts = Counter()
    for row in rows:
        counts.update(row["http_status_counts"])
    combined["http_status_counts"] = dict(counts)
    combined["failed_calls"] = combined["http_non200_calls"] + combined["calls_without_archived_http_response"]
    return combined


live = [entry(RUNS / f"{case}-run{version}", "editorial_live") for version in range(1, 6) for case in ("a7", "transfer")]
probes = [entry(RUNS / name, "constructed_probes") for name in ("review-probes", "review-probes-retry")]
output = {
    "scope": "Only archived a7/transfer run1 through run5 and the two archived probe attempts; excludes any unarchived calls.",
    "grading_model_calls": 0,
    "successful_call_definition": "HTTP 200 response received; this is not semantic correctness, complete draft generation, or final pipeline acceptance.",
    "failed_call_definition": "HTTP non-200 or no HTTP response archived for a traced LLM call.",
    "raw_opinion_vs_acceptance": "A schema-validated response may still fail source-excerpt or coverage checks; preserve raw opinions separately.",
    "live_runs": live,
    "probes": probes,
    "totals": {"live_runs": totals(live), "probes": totals(probes), "all_archived": totals(live + probes)},
    "final_online_validation": {"a7-run5": "Failed during two extraction calls; zero generated claims; latest reviewer was not exercised.", "transfer-run5": "Failed during opening call; deterministic measurement/scope/validation only; zero generated claims; latest reviewer was not exercised."},
}
(ROOT / "all-runs-summary.json").write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps(output["totals"], ensure_ascii=False, indent=2))
