"""Live development audit of independent paper relationship review, never GPU results."""

import argparse
import json
from pathlib import Path

from sage_vllm_daily.agents import LLMClient
from sage_vllm_daily.config import BACKENDS, ModelConfig
from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.relation_audit import RelationAuditError


def main():
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--backend", choices=tuple(BACKENDS), default=None)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    cases = json.loads(Path("tests/fixtures/arxiv/relation-errors.json").read_text("utf-8"))
    variants = [
        ("Next tile's matrix multiplication overlaps the current tile's softmax.", None),
        (
            "Early rejection avoids wasted computation.",
            "This early-rejection policy processes 75% more requests than vLLM.",
        ),
        (None, "DistServe and vLLM differ in SLO attainment by less than two percentage points."),
    ]
    plan = []
    for i, case in enumerate(cases):
        for variant in ("correct", "wrong", "paraphrase"):
            method = case["correct_method" if variant == "correct" else "wrong_method"]
            effect = case["correct_effect" if variant == "correct" else "wrong_effect"]
            if variant == "paraphrase":
                method, effect = variants[i][0] or method, variants[i][1] or effect
            dimension = ("sequence", "attribution", "comparison")[i]
            plan.append(
                {
                    "id": case["id"] + ":" + variant,
                    "target_dimension": dimension,
                    "expected_target": "supported" if variant == "correct" else "contradicted",
                    "source_url": case["url"],
                    "sources": {"paper": case["source"]},
                    "fields": {
                        "title_zh": "论文方法与结果",
                        "problem": "原有处理存在开销。",
                        "optimization": method,
                        "effects_and_limits": effect,
                    },
                }
            )
    (args.output / "plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    rows = []
    with LLMClient(ModelConfig.from_env(args.backend)) as client:
        generator = ModelGenerator(client)
        for case in plan:
            row = {key: case[key] for key in ("id", "target_dimension", "expected_target")}
            try:
                row["receipt"] = generator.audit_paper_relations(
                    case["id"], case["fields"], case["sources"]
                )
                row["actual"] = row["receipt"]["status"]
                target = case["target_dimension"]
                row["actual_target"] = row["receipt"]["checks"][target]["verdict"]
                override = row["receipt"].get("rule_overrides", {}).get(target)
                row["model_target"] = (
                    override["model_verdict"] if override else row["actual_target"]
                )
                row["target_matched"] = row["actual_target"] == case["expected_target"]
            except Exception as error:
                row["error"] = type(error).__name__
                if isinstance(error, RelationAuditError):
                    row["error_code"] = str(error)
            rows.append(row)
            (args.output / "results.json").write_text(
                json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            print(row["id"], row.get("actual", row.get("error")), flush=True)
    summary = {
        "scope": "fixed development excerpts; target relation only, not full-paper delivery",
        "cases": len(rows),
        "target_matches": sum(row.get("target_matched", False) for row in rows),
        "model_target_matches": sum(
            row.get("model_target") == row["expected_target"] for row in rows
        ),
        "errors": sum("error" in row for row in rows),
        "rule_overrides": sum(bool(row.get("receipt", {}).get("rule_overrides")) for row in rows),
    }
    (args.output / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(summary)


if __name__ == "__main__":
    main()
