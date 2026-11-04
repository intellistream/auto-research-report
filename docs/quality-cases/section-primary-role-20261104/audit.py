"""Offline verification across frozen iterations; never changes online artifacts."""
import hashlib
import html
import json
import subprocess
import sys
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


def audit(root, variant="new"):
    m = read(root / "manifest.json")
    assert m["status"] == "completed"
    for rel, expected in m["artifacts_sha256"].items():
        path = (root / rel).resolve()
        assert path.is_relative_to(root.resolve())
        assert hashlib.sha256(path.read_bytes()).hexdigest() == expected
    command = [sys.executable, str(root / "driver/evaluate_section_repair.py"),
               "receipts", str(root), variant]
    valid = json.loads(subprocess.run(command, capture_output=True, text=True,
                                     encoding="utf-8", check=True).stdout)
    pattern = "*/result.json" if variant == "production" else "*/new/result.json"
    files = sorted((root / "cases").glob(pattern))
    roster = {r if isinstance(r, str) else r.get("case_id", r.get("id")) for r in m["cases"]}
    actual = [read(p)["case_id"] for p in files]
    assert set(actual) == roster and len(actual) == len(roster)
    rows, responses, traces, final_statuses = [], Counter(), Counter(), Counter()
    requests_checked = 0
    for p in files:
        r = read(p)
        before, after = r.get("initial"), r.get("final")
        section = (after or {}).get("report_section") or {}
        expected = labels.get(r["case_id"])
        preservation = None if not before or not after else {
            "analysis": before.get("analysis") == after.get("analysis"),
            "report_content": before.get("report_content") == after.get("report_content"),
            "evidence": before.get("evidence_items") == after.get("evidence_items"),
            "all_non_section": {k:v for k,v in before.items() if k != "report_section"}
            == {k:v for k,v in after.items() if k != "report_section"},
        }
        row = dict(case_id=r["case_id"], expected=expected,
                   initial_section=((before or {}).get("report_section") or {}).get("section_id"),
                   section=section.get("section_id"), section_status=section.get("status"),
                   valid_receipt=valid[r["case_id"]], error=r.get("error"),
                   preservation=preservation, usage=r.get("usage"),
                   final_status=(after or {}).get("final_status"),
                   review_status=(after or {}).get("review_status"))
        row["correct"] = expected is not None and row["section"] == expected
        final_statuses[row["final_status"] or "no_card"] += 1
        row["guard_reason"] = ((after or {}).get("review_history") or [{}])[-1].get("escalate_reason")
        failure_path = p.parent / "analysis-failure.json"
        if failure_path.exists():
            row["analysis_failure"] = read(failure_path)["failures"]
        if variant != "production":
            source = read(p.parent.parent / "input.json")
            assert source["initial"] == before
            for request_path in sorted((p.parent / "model-http").glob("*.json")):
                wire = read(request_path)
                payload = json.loads(wire["request_body"])
                text = payload["messages"][-1]["content"].split("\n", 1)[1].rsplit("\n", 1)[0]
                material = json.loads(html.unescape(text))
                assert not set(material) & {"expected_section", "adjudications", "evaluator_labels"}
                assert material["title"] == before["event"]["title"][:500]
                assert all(any(span["text"] in item["text"] for item in before["evidence_items"])
                           for span in material["source_spans"])
                requests_checked += 1
        for request_path in (p.parent / "model-http").glob("*.json"):
            responses[str(read(request_path)["status_code"])] += 1
        for line in (p.parent / "trace.jsonl").read_text("utf-8").splitlines():
            record = json.loads(line)
            if record.get("kind") == "section_verification":
                traces[record.get("reason", record.get("status", "unknown"))] += 1
        rows.append(row)
    return dict(cases=rows, planned=len(rows), labeled=sum(r["expected"] is not None for r in rows),
                valid_receipts=sum(r["valid_receipt"] for r in rows),
                correct=sum(r["correct"] for r in rows) if any(r["expected"] for r in rows) else None,
                confirmed_correct=sum(r["correct"] and r["valid_receipt"] for r in rows),
                confirmed_wrong=sum(not r["correct"] and r["valid_receipt"] for r in rows if r["expected"]),
                non_section_preserved=sum(bool(r["preservation"] and r["preservation"]["all_non_section"]) for r in rows),
                final_statuses=dict(final_statuses), model_http=dict(responses),
                trace_results=dict(traces), source_requests_checked=requests_checked,
                verified_artifacts=len(m["artifacts_sha256"]))


result = {}
for name, path, variant in (
    ("previous", ROOT.parent / "2026-11-04-section-repair/paired", "new"),
    ("selection", ROOT / "paired", "new"),
    ("approval", ROOT / "approval", "new"),
    ("production", ROOT / "production", "production"),
    ("preservation", ROOT / "preservation", "new"),
):
    result[name] = audit(path, variant)
    print(name, {k:v for k,v in result[name].items() if k != "cases"})
for name in ("paired", "approval"):
    for p in (ROOT / name / "cases").glob("*/input.json"):
        assert read(p)["initial"] == read(ROOT.parent / "2026-11-04-section-repair/paired/cases" / p.parent.name / "input.json")["initial"]
(ROOT / "audit.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
