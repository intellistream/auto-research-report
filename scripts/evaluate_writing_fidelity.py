"""Replay identical upstream-reviewed cards; never promote status or overwrite runs.

run performs bounded online writing only. score checks source/output digests and
summarizes separately supplied human/assistant fact judgments, not LLM pass flags.
"""

import argparse
import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.editorial.card_output import assemble_report_card
from sage_vllm_daily.editorial.fidelity_eval import FidelityAssessment, summarize
from sage_vllm_daily.editorial.protected_results import UnitPacket
from sage_vllm_daily.operators.report import write_content
from sage_vllm_daily.runtime.card import GraphTrace
from sage_vllm_daily.schemas import EvidenceCard

ROOT = Path(__file__).resolve().parents[1]


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def digest(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def unpublished(module, card, receipt):
    if receipt.get("candidates"):
        return receipt["candidates"][-1]
    if card.report_content:
        return card.report_content.model_dump(mode="json")
    # Reconstruct an old rejected candidate only if its extraction and intro were
    # actually validated; never repair or reinterpret the old model response.
    try:
        attempts = {
            a["stage"]: a["response"] for a in receipt["attempts"] if a["status"] == "validated"
        }
        extraction = module.Extraction.model_validate(attempts["Extraction"])
        intro = module.Introduction.model_validate(attempts["Introduction"])
        sources, _ = module.primary_material(
            card, module.WritingLimits.model_validate(receipt["limits"])
        )
        reverse = {f"s{i}": key for i, key in enumerate(sources, 1)}
        packet = extraction.packet_data()
        for unit in packet["units"]:
            for ref in unit["source_refs"]:
                ref["source_id"] = reverse[ref["source_id"]]
        return assemble_report_card(
            card, intro=intro.text, packet=UnitPacket(sources=sources, **packet)
        ).report_content.model_dump(mode="json")
    except (KeyError, ValueError):
        return None


def run(args):
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    raw = args.cards.read_bytes()
    (out / "original-cards.jsonl").write_bytes(raw)
    cards = [
        EvidenceCard.model_validate_json(line)
        for line in raw.decode("utf-8").splitlines()
        if line.strip()
    ]
    if len({c.card_id for c in cards}) != len(cards):
        raise ValueError("duplicate card")
    implementation = out / "implementation"
    implementation.mkdir()
    baseline_bytes = subprocess.run(
        [
            "git",
            "show",
            f"{args.baseline_ref}:src/sage_vllm_daily/operators/report/write_content.py",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout
    baseline_path = implementation / "baseline_writer.py"
    baseline_path.write_bytes(baseline_bytes)
    spec = importlib.util.spec_from_file_location("fidelity_baseline_writer", baseline_path)
    baseline = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = baseline
    spec.loader.exec_module(baseline)
    # Capture the complete current source dependency tree by content, not just git HEAD.
    hashes = {}
    for path in (ROOT / "src").rglob("*"):
        if path.suffix not in {".py", ".md"}:
            continue
        relative = path.relative_to(ROOT)
        target = implementation / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
        hashes[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest = {
        "baseline_ref": args.baseline_ref,
        "current_source_hashes": hashes,
        "input_sha256": hashlib.sha256(raw).hexdigest(),
        "scope": "identical archived upstream-reviewed Cards, no discovery or upstream rerun",
        "variants": {},
        "daily_success_rate": None,
        "human_edit_seconds": None,
    }
    save(out / "manifest.json", manifest)
    for name, module in (("baseline", baseline), ("candidate", write_content)):
        directory = out / name
        directory.mkdir()
        trace = GraphTrace()
        node = module.WriteReportCards(config=ModelConfig.from_env(args.backend))
        try:
            batch = node.execute(
                {"cards": [c.model_copy(deep=True) for c in cards], "trace": trace}
            )
        finally:
            node.close()
        for old, new in zip(cards, batch["cards"], strict=True):
            assert old.model_dump(exclude={"report_content"}) == new.model_dump(
                exclude={"report_content"}
            )
        (directory / "cards.jsonl").write_text(
            "".join(c.model_dump_json() + "\n" for c in batch["cards"]), encoding="utf-8"
        )
        save(directory / "writing-audit.json", batch["writing_audit"])
        trace.write_jsonl(directory / "trace.jsonl")
        candidates = {
            c.card_id: unpublished(module, c, r)
            for c, r in zip(batch["cards"], batch["writing_audit"], strict=True)
        }
        save(directory / "unpublished-candidates.json", candidates)
        manifest["variants"][name] = [
            {
                "card_id": r["card_id"],
                "input_digest": r["input_digest"],
                "status": r["status"],
                "calls": r["calls"],
                "usage": r["usage"],
                "error_code": r["error_code"],
                "candidate_digest": digest(candidates[r["card_id"]])
                if candidates[r["card_id"]]
                else None,
            }
            for r in batch["writing_audit"]
        ]
        save(out / "manifest.json", manifest)
        print(
            name,
            [(r["card_id"], r["status"], r["error_code"]) for r in batch["writing_audit"]],
            flush=True,
        )


def score(args):
    manifest = json.loads((args.run / "manifest.json").read_text(encoding="utf-8"))
    if (
        hashlib.sha256((args.run / "original-cards.jsonl").read_bytes()).hexdigest()
        != manifest["input_sha256"]
    ):
        raise ValueError("frozen input changed")
    sheets = [
        FidelityAssessment.model_validate(row)
        for row in json.loads(args.assessments.read_text(encoding="utf-8"))
    ]
    variants = {
        name: {row["card_id"]: row for row in rows} for name, rows in manifest["variants"].items()
    }
    for name, rows in variants.items():
        bodies = json.loads(
            (args.run / name / "unpublished-candidates.json").read_text(encoding="utf-8")
        )
        for key, row in rows.items():
            actual = digest(bodies[key]) if bodies[key] is not None else None
            if actual != row["candidate_digest"]:
                raise ValueError("frozen output changed")
    for sheet in sheets:
        for name, expected in (
            ("baseline", sheet.baseline_digest),
            ("candidate", sheet.candidate_digest),
        ):
            row = variants[name][sheet.case_id]
            if row["input_digest"] != sheet.input_digest or row["candidate_digest"] != expected:
                raise ValueError("assessment input/output binding mismatch")
    result = summarize(sheets)
    result["publication_counts"] = {
        name: sum(r["status"] == "written" for r in rows)
        for name, rows in manifest["variants"].items()
    }
    save(args.output, result)
    print(json.dumps(result, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    online = sub.add_parser("run")
    online.add_argument("--cards", type=Path, required=True)
    online.add_argument("--output", type=Path, required=True)
    online.add_argument("--baseline-ref", default="5768acf")
    online.add_argument("--backend", choices=["a6000", "a100"], default="a6000")
    scoring = sub.add_parser("score")
    scoring.add_argument("--run", type=Path, required=True)
    scoring.add_argument("--assessments", type=Path, required=True)
    scoring.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    (run if args.command == "run" else score)(args)


if __name__ == "__main__":
    main()
