"""Replay identical upstream-reviewed cards; never promote status or overwrite runs.

run performs bounded online writing only. score checks source/output digests and
summarizes separately supplied human/assistant fact judgments, not LLM pass flags.
"""

import argparse
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

from sage_vllm_daily.config import BACKENDS, DEFAULT_BACKEND, ModelConfig
from sage_vllm_daily.editorial.card_output import assemble_report_card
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
    args.backend = args.backend or os.getenv("SAGE_DAILY_BACKEND", DEFAULT_BACKEND)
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
        ["git", "archive", args.baseline_ref, "src"], cwd=ROOT, check=True, capture_output=True
    ).stdout
    baseline_root = implementation / "baseline"
    with tarfile.open(fileobj=io.BytesIO(baseline_bytes)) as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            target = (baseline_root / member.name).resolve()
            if not target.is_relative_to((baseline_root / "src").resolve()):
                raise ValueError("archive path outside source tree")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.extractfile(member).read())
    # Capture the complete current source dependency tree by content, not just git HEAD.
    hashes = {}
    for path in (ROOT / "src").rglob("*"):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
            continue
        relative = path.relative_to(ROOT)
        target = implementation / "candidate" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        content = path.read_bytes()
        target.write_bytes(content)
        hashes[relative.as_posix()] = hashlib.sha256(content).hexdigest()
    manifest = {
        "baseline_ref": args.baseline_ref,
        "dependency_isolation": "full_source_subprocess",
        "current_source_hashes": hashes,
        "input_sha256": hashlib.sha256(raw).hexdigest(),
        "scope": "identical archived upstream-reviewed Cards, no discovery or upstream rerun",
        "variants": {},
        "daily_success_rate": None,
        "human_edit_seconds": None,
    }
    save(out / "manifest.json", manifest)
    for name in ("baseline", "candidate"):
        source_root = (implementation / name / "src").resolve()
        env = dict(os.environ, PYTHONPATH=str(source_root), PYTHONIOENCODING="utf-8")
        subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "_worker",
                "--cards",
                str(out / "original-cards.jsonl"),
                "--output",
                str(out / name),
                "--source-root",
                str(source_root),
                "--backend",
                args.backend,
            ],
            env=env,
            cwd=out,
            check=True,
        )
        manifest["variants"][name] = json.loads(
            (out / name / "results.json").read_text(encoding="utf-8")
        )
        save(out / "manifest.json", manifest)


def worker(args):
    module = write_content
    directory = args.output
    directory.mkdir(exist_ok=False)
    cards = [
        EvidenceCard.model_validate_json(line)
        for line in args.cards.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    loaded = {
        key: str(Path(m.__file__).resolve())
        for key, m in sys.modules.items()
        if key.startswith("sage_vllm_daily") and getattr(m, "__file__", None)
    }
    if any(not Path(path).is_relative_to(args.source_root.resolve()) for path in loaded.values()):
        raise ValueError("baseline dependencies escaped snapshot")
    save(directory / "loaded-modules.json", loaded)
    trace = GraphTrace()
    node = module.WriteReportCards(config=ModelConfig.from_env(args.backend))
    try:
        batch = node.execute({"cards": [c.model_copy(deep=True) for c in cards], "trace": trace})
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
    results = [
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
    save(directory / "results.json", results)
    print(
        directory.name, [(r["card_id"], r["status"], r["error_code"]) for r in results], flush=True
    )


def score(args):
    from sage_vllm_daily.editorial.fidelity_eval import FidelityAssessment, summarize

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
    online.add_argument("--baseline-ref", default="7a3d3cf")
    online.add_argument("--backend", choices=tuple(BACKENDS), default=None)
    scoring = sub.add_parser("score")
    scoring.add_argument("--run", type=Path, required=True)
    scoring.add_argument("--assessments", type=Path, required=True)
    scoring.add_argument("--output", type=Path, required=True)
    internal = sub.add_parser("_worker")
    internal.add_argument("--cards", type=Path, required=True)
    internal.add_argument("--output", type=Path, required=True)
    internal.add_argument("--source-root", type=Path, required=True)
    internal.add_argument("--backend", choices=tuple(BACKENDS), default=None)
    args = parser.parse_args()
    {"run": run, "score": score, "_worker": worker}[args.command](args)


if __name__ == "__main__":
    main()
