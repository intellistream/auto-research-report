"""Three existing assembled-card preservation probes; no accuracy denominator."""
import json
import subprocess
import sys
from pathlib import Path

repo = Path(__file__).resolve().parents[2] / "auto-research-report"
sys.path.insert(0, str(repo / "scripts"))
from evaluate_section_repair import finish, start, write_json

output = Path(__file__).resolve().parent / "preservation-r2"
manifest = start(output, "preservation", "a6000")
manifest["scope"] = "Three existing assembled Cards; only exact prose/evidence preservation and receipt validity. No classification accuracy or full-loop readiness claim."
manifest["budget_semantics"] = "Separate fresh 16384-token/120-second probe budgets; original generation usage unavailable. Not a same-budget production comparison."
source = repo / "examples/card-report/live/cards.jsonl"
(output / "source-cards.jsonl").write_bytes(source.read_bytes())
cards = [json.loads(line) for line in source.read_text("utf-8").splitlines() if line.strip()]
manifest["cases"] = []
for index, raw in enumerate(cards, 1):
    assert raw["report_content"] is not None
    case_id = raw["event"]["event_id"]
    manifest["cases"].append(case_id)
    case = output / "cases" / f"card-{index}"
    write_json(case / "input.json", dict(case_id=case_id, initial=raw,
               initial_usage=dict(tokens=0, tool_calls=0, seconds=0)))
    subprocess.run([sys.executable, str(output / "driver/evaluate_section_repair.py"),
                    "worker", str(output), str(case), "new", "--backend", "a6000"], check=True)
    print(case_id, flush=True)
finish(output, manifest)
