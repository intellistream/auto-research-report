"""Offline receipt/source audit and byte-preserving publication of the paired run."""

import argparse
import base64
import gzip
import html
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SIBLINGS = Path(__file__).resolve().parent
sys.path.insert(
    0, str(SIBLINGS if (SIBLINGS / "evaluate_section_feedback.py").is_file() else REPO / "scripts")
)
from evaluate_report_pair import digest, read_json, write_json  # noqa: E402
from evaluate_section_feedback import score  # noqa: E402


def receipts(root, variant):
    sys.path.insert(0, str(root / "implementation" / variant / "src"))
    from sage_vllm_daily.contracts.report_sections import valid_section_verification
    from sage_vllm_daily.schemas import EvidenceCard

    result = {}
    for path in sorted((root / "cases").rglob(f"{variant}/result.json")):
        row = read_json(path)
        result[row["case_id"]] = (
            valid_section_verification(EvidenceCard.model_validate(row["final"]))
            if row["final"] is not None
            else False
        )
    return result


def publish(root):
    target = Path(__file__).resolve().parent
    manifest = read_json(root / "manifest.json")
    stem = {
        "shared_baseline_rejection_mechanism": "mechanism",
        "nonempty_prose_fidelity_only": "prose",
    }.get(manifest.get("mode"), "paired")
    assert manifest["status"] == "completed"
    for relative, expected in manifest["artifacts_sha256"].items():
        assert digest((root / relative).read_bytes()) == expected, relative
    assessment = {} if stem == "prose" else score(root)
    variants = ("new",) if stem == "prose" else ("old", "new")
    audit = dict(variants={}, source_requests_checked=0, estimated_usage_records=0)
    for variant in variants:
        checked = json.loads(
            subprocess.check_output(
                [sys.executable, str(Path(__file__).resolve()), "receipts", str(root), variant],
                text=True,
                encoding="utf-8",
            )
        )
        assert set(checked) == {row["case_id"] for row in manifest["cases"]}
        cases = []
        for path in sorted((root / "cases").rglob(f"{variant}/result.json")):
            row = read_json(path)
            assert row["valid_section_verification"] == checked[row["case_id"]]
            assert read_json(path.parent.parent / "input.json")["initial"] == row["initial"]
            trace = [
                json.loads(line)
                for line in (path.parent / "trace.jsonl").read_text("utf-8").splitlines()
            ]
            llm = [record for record in trace if record["kind"] == "llm"]
            assert (
                sum(record["tokens"] for record in llm)
                == row["usage"]["tokens"] - row["initial_usage"]["tokens"]
            )
            audit["estimated_usage_records"] += sum(
                record.get("usage_estimated", False) for record in llm
            )
            for response in sorted((path.parent / "model-http").glob("*.json")):
                saved = read_json(response)
                request = json.loads(saved["request_body"])
                envelope = request["messages"][-1]["content"]
                material = json.loads(html.unescape(envelope.split("\n", 1)[1].rsplit("\n", 1)[0]))
                assert not set(material) & {
                    "expected_section",
                    "evaluator_labels",
                    "adjudications",
                    "cohort",
                }
                assert material["title"] == row["initial"]["event"]["title"][:500]
                assert all(
                    any(span["text"] in item["text"] for item in row["initial"]["evidence_items"])
                    for span in material["source_spans"]
                )
                audit["source_requests_checked"] += 1
            final = row["final"] or {}
            cases.append(
                dict(
                    case_id=row["case_id"],
                    cohort=row["cohort"],
                    error=row["error"],
                    initial_section=(row["initial"].get("report_section") or {}).get("section_id"),
                    final_section=(final.get("report_section") or {}).get("section_id"),
                    section_status=(final.get("report_section") or {}).get("status"),
                    valid_receipt=checked[row["case_id"]],
                    preservation=row["preservation"],
                    usage=row["usage"],
                    initial_usage=row["initial_usage"],
                    reproposal_failed=row.get("reproposal_failed", False),
                    nonempty_report_content_before=row["initial"].get("report_content") is not None,
                )
            )
        audit["variants"][variant] = cases
    if stem == "mechanism":
        for cohort in ("historical", "heldout", "all"):
            for variant in variants:
                cases = [
                    row
                    for row in audit["variants"][variant]
                    if cohort == "all" or row["cohort"] == cohort
                ]
                assessment[cohort][variant]["reproposal_failures"] = sum(
                    row["reproposal_failed"] for row in cases
                )
    elif stem == "prose":
        cases = audit["variants"]["new"]
        assessment = dict(
            scope="Fidelity-only probes without class labels; confirmations are not classification correctness.",
            planned=len(cases),
            nonempty_report_content_inputs=sum(
                row["nonempty_report_content_before"] for row in cases
            ),
            returned=sum(
                row["preservation"]["non_section"]["preserved"] is not None for row in cases
            ),
            missing_outputs=sum(
                row["preservation"]["non_section"]["preserved"] is None for row in cases
            ),
            all_non_section_preserved=sum(
                row["preservation"]["non_section"]["preserved"] is True for row in cases
            ),
            prose_preserved=sum(row["preservation"]["prose"]["preserved"] is True for row in cases),
            evidence_preserved=sum(
                row["preservation"]["evidence"]["preserved"] is True for row in cases
            ),
            valid_receipts=sum(row["valid_receipt"] for row in cases),
            incremental_tokens=sum(
                row["usage"]["tokens"] - row["initial_usage"]["tokens"] for row in cases
            ),
            incremental_seconds=sum(
                row["usage"]["seconds"] - row["initial_usage"]["seconds"] for row in cases
            ),
        )
    extras = {
        "scorer/evaluate_section_feedback.py": (
            REPO / "scripts/evaluate_section_feedback.py"
        ).read_bytes(),
        "scorer/evaluate_section_repair.py": (
            REPO / "scripts/evaluate_section_repair.py"
        ).read_bytes(),
        "scorer/evaluate_report_pair.py": (REPO / "scripts/evaluate_report_pair.py").read_bytes(),
        "scorer/seal.py": Path(__file__).read_bytes(),
    }
    for name in (
        ()
        if stem == "prose"
        else (
            "historical-labels.json",
            "heldout-labels.json",
            "historical-output-split-review.json",
        )
    ):
        extras["annotation/" + name] = (target / name).read_bytes()
    if stem == "paired":
        assert digest(extras["annotation/heldout-labels.json"]) == manifest["heldout_labels_sha256"]
        assert (
            digest(extras["annotation/historical-labels.json"])
            == manifest["historical_provenance"]["historical_labels_sha256"]
        )
    else:
        assert (
            manifest["parent_run_manifest_sha256"]
            == read_json(target / "assessment.json")["run_manifest_sha256"]
        )
    assessment_path = target / (
        "assessment.json" if stem == "paired" else f"{stem}-assessment.json"
    )
    audit_path = target / ("audit.json" if stem == "paired" else f"{stem}-audit.json")
    write_json(
        assessment_path,
        dict(
            metrics=assessment,
            elapsed_wall_seconds=manifest["elapsed_wall_seconds"],
            run_manifest_sha256=digest((root / "manifest.json").read_bytes()),
            scorer_sha256={
                path: digest(raw) for path, raw in extras.items() if path.startswith("scorer/")
            },
            ambiguous_reference="Preregistered null references stay in all-member cost/failure/preservation totals and have separate confirmation outcomes; no class accuracy is assigned to the three prose probes.",
        ),
    )
    write_json(audit_path, audit)
    extras["assessment.json"] = assessment_path.read_bytes()
    extras["audit.json"] = audit_path.read_bytes()
    files = {
        relative: base64.b64encode((root / relative).read_bytes()).decode("ascii")
        for relative in ["manifest.json", *manifest["artifacts_sha256"]]
    }
    files.update({path: base64.b64encode(raw).decode("ascii") for path, raw in extras.items()})
    packed = target / f"{stem}-artifacts.json.gz"
    packed.write_bytes(
        gzip.compress(
            json.dumps(dict(format="file-bytes-base64-v1", files=files), ensure_ascii=False).encode(
                "utf-8"
            ),
            mtime=0,
        )
    )
    restored = json.loads(gzip.decompress(packed.read_bytes()))["files"]
    assert all(
        base64.b64decode(restored[path]) == base64.b64decode(raw) for path, raw in files.items()
    )
    index = read_json(target / "sha256.json") if (target / "sha256.json").is_file() else {}
    index[packed.name] = dict(sha256=digest(packed.read_bytes()), files=len(files))
    write_json(target / "sha256.json", index)
    print(json.dumps({"archive": str(packed), "files": len(files), "bytes": packed.stat().st_size}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("publish", "receipts"))
    parser.add_argument("root", type=Path)
    parser.add_argument("variant", nargs="?", choices=("old", "new"))
    args = parser.parse_args()
    if args.command == "receipts":
        print(json.dumps(receipts(args.root, args.variant)))
    else:
        publish(args.root)
