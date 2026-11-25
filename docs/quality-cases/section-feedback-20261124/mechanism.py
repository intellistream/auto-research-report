"""Replay every source-checked baseline rejection, then compare one fresh proposal.

This conditional probe never draws a new auditor answer or claims a new date-wide rate.
"""

import argparse
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SIBLINGS = Path(__file__).resolve().parent
sys.path.insert(
    0, str(SIBLINGS if (SIBLINGS / "evaluate_section_feedback.py").is_file() else REPO / "scripts")
)
import evaluate_section_feedback as paired  # noqa: E402
import evaluate_section_repair as repair  # noqa: E402
from evaluate_report_pair import HTTPArchive, digest, read_json, write_json  # noqa: E402


def select(parent, output):
    """Only baseline inputs/first responses/traces and source references choose cases."""
    sys.path.insert(0, str(parent / "implementation/old/src"))
    from sage_vllm_daily.agents import Budget
    from sage_vllm_daily.agents.section import (
        SectionClassifier,
        _Approval,
        _Proposal,
        compact_section_input,
    )
    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.schemas import EvidenceCard

    manifest = read_json(parent / "manifest.json")
    assert manifest["status"] == "completed"
    paths = sorted((parent / "cases").rglob("old/result.json"))
    assert len(paths) == len(manifest["cases"]) == 53
    ledger = []

    def verified(path):
        raw = path.read_bytes()
        assert digest(raw) == manifest["artifacts_sha256"][path.relative_to(parent).as_posix()]
        return raw

    for path in paths:
        input_bytes = verified(path.parent.parent / "input.json")
        row = json.loads(input_bytes)
        entry = dict(
            case_id=row["case_id"],
            cohort=row["cohort"],
            eligible=False,
            baseline_input_sha256=digest(input_bytes),
        )
        candidate = (row["initial"].get("report_section") or {}).get("section_id")
        response = path.parent / "model-http/0001.json"
        reason = "initial_empty_placement"
        if candidate is not None:
            reason = "no_first_audit_response"
            if response.exists():
                response_bytes = verified(response)
                entry["first_response_sha256"] = digest(response_bytes)
                saved = json.loads(response_bytes)
                reason = "first_response_not_successful"
                if saved["status_code"] == 200:
                    reason = "first_response_not_valid_rejection"
                    try:
                        content = json.loads(saved["wire_text"])["choices"][0]["message"]["content"]
                        raw = _Approval.model_validate_json(content)
                        if raw.supported:
                            reason = "auditor_supported_candidate"
                        else:
                            card = EvidenceCard.model_validate(row["initial"])
                            _, owners = compact_section_input(card)
                            agent = SectionClassifier(
                                ModelConfig(**manifest["model_config"]), budget=Budget(card.card_id)
                            )
                            agent._assignment(
                                _Proposal(section_id=None, **raw.model_dump(exclude={"supported"})),
                                owners,
                            )
                            trace = [
                                json.loads(line)
                                for line in verified(path.parent / "trace.jsonl").splitlines()
                            ]
                            rejected = any(
                                record["kind"] == "section_verification"
                                and record.get("status") == "rejected"
                                for record in trace
                            )
                            if raw.primary_span_id is None or not raw.evidence_span_ids:
                                reason = "rejection_without_primary_source"
                            elif not rejected:
                                reason = "rejection_not_accepted_in_baseline_budget"
                            else:
                                first = next(record for record in trace if record["kind"] == "llm")
                                shared = dict(
                                    tokens=row["initial_usage"]["tokens"] + first["tokens"],
                                    seconds=row["initial_usage"]["seconds"]
                                    + first["elapsed_seconds"],
                                    tool_calls=row["initial_usage"]["tool_calls"],
                                )
                                entry.update(
                                    eligible=True, candidate=candidate, shared_usage=shared
                                )
                                selected = {
                                    **row,
                                    "initial_usage": shared,
                                    "original_initial_usage": row["initial_usage"],
                                    "shared_rejection": raw.model_dump(mode="json"),
                                    "baseline_first_response_sha256": entry[
                                        "first_response_sha256"
                                    ],
                                }
                                write_json(
                                    output
                                    / "cases"
                                    / row["case_id"].replace(":", "_")
                                    / "input.json",
                                    selected,
                                )
                                reason = "all_source_checked_baseline_rejections"
                    except (ValueError, KeyError, TypeError, StopIteration):
                        reason = "first_response_parse_or_source_coordinate_failure"
        entry["reason"] = reason
        ledger.append(entry)
    write_json(output / "selection-ledger.json", ledger)


def prepare(parent, output):
    output.mkdir(parents=True, exist_ok=False)
    manifest = read_json(parent / "manifest.json")
    assert manifest["status"] == "completed"
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "select", str(parent), str(output)],
        check=True,
    )
    ledger = read_json(output / "selection-ledger.json")
    selected = sorted((row for row in ledger if row["eligible"]), key=lambda row: row["case_id"])
    assert len({row["case_id"] for row in ledger}) == len(ledger) == 53
    assert {row["case_id"] for row in ledger} == {row["case_id"] for row in manifest["cases"]}
    assert selected
    implementations = {
        variant: repair.freeze(
            parent / "implementation" / variant, output / "implementation" / variant
        )
        for variant in ("old", "new")
    }
    assert implementations == manifest["implementation_sha256"]
    (output / "scorer-labels.json").write_bytes((parent / "scorer-labels.json").read_bytes())
    (output / "driver").mkdir()
    for name in (
        "evaluate_section_feedback.py",
        "evaluate_section_repair.py",
        "evaluate_report_pair.py",
    ):
        (output / "driver" / name).write_bytes((REPO / "scripts" / name).read_bytes())
    (output / "driver/mechanism.py").write_bytes(Path(__file__).read_bytes())
    plan = Path(__file__).with_name("mechanism-plan.json")
    (output / "mechanism-plan.json").write_bytes(plan.read_bytes())
    write_json(
        output / "manifest.json",
        dict(
            status="frozen_before_model_results",
            mode="shared_baseline_rejection_mechanism",
            parent_run_manifest_sha256=digest((parent / "manifest.json").read_bytes()),
            preregistration_sha256=digest(plan.read_bytes()),
            selection_ledger_sha256=digest((output / "selection-ledger.json").read_bytes()),
            implementation_sha256=implementations,
            model_config=manifest["model_config"],
            driver_sha256={
                path.name: digest(path.read_bytes()) for path in (output / "driver").glob("*.py")
            },
            concurrency=3,
            global_start_interval_seconds=6,
            budget_semantics="Shared spent tokens = original draft + actual first-audit charge; shared elapsed = original draft + recorded first-audit elapsed. Unrecorded local pre/post-call overhead excluded identically. First audit is replayed, never billed twice; only remaining production proposal is fresh.",
            cases=[dict(case_id=row["case_id"], cohort=row["cohort"]) for row in selected],
        ),
    )


def worker(root, case, variant):
    sys.path.insert(0, str(root / "implementation" / variant / "src"))
    import httpx

    from sage_vllm_daily.agents import Trace
    from sage_vllm_daily.agents.section import SectionClassifier, _Approval
    from sage_vllm_daily.config import ModelConfig, personal_api_key
    from sage_vllm_daily.schemas import EvidenceCard

    row = read_json(case / "input.json")
    config = ModelConfig(**read_json(root / "manifest.json")["model_config"])
    card = EvidenceCard.model_validate(row["initial"])
    budget = repair.restore_budget(card.card_id, row["initial_usage"])
    key = personal_api_key(config)
    trace = Trace(secrets=(key,))
    archive = HTTPArchive(case / variant / "model-http", trace)
    archive.phase = "remaining_reproposal_only"

    class SharedRejection(SectionClassifier):
        replayed = False
        fresh_proposals = 0

        def _run(self, payload, *, verify=False, **kwargs):
            if not self.replayed:
                assert (
                    verify and payload["candidate"]["section_id"] == card.report_section.section_id
                )
                self.replayed = True
                trace.record(
                    kind="shared_rejection_replay",
                    card_id=card.card_id,
                    baseline_response_sha256=row["baseline_first_response_sha256"],
                )
                return _Approval.model_validate(row["shared_rejection"])
            assert not verify
            self.fresh_proposals += 1
            assert self.fresh_proposals == 1
            return super()._run(payload, verify=verify, **kwargs)

    result = dict(
        case_id=row["case_id"],
        cohort=row["cohort"],
        initial=row["initial"],
        initial_usage=row["initial_usage"],
        final=None,
        error=None,
        valid_section_verification=False,
    )
    try:
        with httpx.Client(
            trust_env=False,
            follow_redirects=False,
            event_hooks={
                "request": [paired.SharedPacer(root / "pacing.sqlite3")],
                "response": [archive],
            },
        ) as http:
            final = SharedRejection(
                config, budget=budget, trace=trace, client=http, api_key=key
            ).verify(card)
        result["final"] = final.model_dump(mode="json")
        assert final.report_section.status != "confirmed"
    except Exception as error:
        result["error"] = dict(type=type(error).__name__)
    result.update(
        usage=budget.used,
        model_responses=archive.count,
        preservation=repair.preservation(row["initial"], result["final"]),
        reproposal_failed=any(
            record["kind"] == "section_verification" and record.get("status") == "unconfirmed"
            for record in trace.records
        ),
    )
    write_json(case / variant / "result.json", trace.clean(result))
    trace.write_jsonl(case / variant / "trace.jsonl")


def run(root):
    manifest = read_json(root / "manifest.json")
    assert manifest["status"] == "frozen_before_model_results"
    manifest["status"] = "running"
    write_json(root / "manifest.json", manifest)
    started = time.monotonic()

    def paired_case(index, row):
        case = root / "cases" / row["case_id"].replace(":", "_")
        for variant in ("old", "new") if index % 2 == 0 else ("new", "old"):
            subprocess.run(
                [
                    sys.executable,
                    str(root / "driver/mechanism.py"),
                    "worker",
                    str(root),
                    str(case),
                    variant,
                ],
                check=True,
            )
            print(row["case_id"], variant, flush=True)

    with ThreadPoolExecutor(max_workers=manifest["concurrency"]) as executor:
        for task in as_completed(
            [
                executor.submit(paired_case, index, row)
                for index, row in enumerate(manifest["cases"])
            ]
        ):
            task.result()
    manifest["elapsed_wall_seconds"] = time.monotonic() - started
    repair.finish(root, manifest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("select", "prepare"):
        p = sub.add_parser(command)
        p.add_argument("parent", type=Path)
        p.add_argument("output", type=Path)
    sub.add_parser("run").add_argument("root", type=Path)
    p = sub.add_parser("worker")
    p.add_argument("root", type=Path)
    p.add_argument("case", type=Path)
    p.add_argument("variant", choices=("old", "new"))
    args = parser.parse_args()
    if args.command in ("select", "prepare"):
        globals()[args.command](args.parent, args.output)
    elif args.command == "worker":
        worker(args.root, args.case, args.variant)
    else:
        run(args.root)
