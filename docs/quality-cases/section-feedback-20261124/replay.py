"""No-network replay of every recorded pair, mechanism call and prose failure."""

import argparse
import base64
import gzip
import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SIBLINGS = Path(__file__).resolve().parent
sys.path.insert(
    0, str(SIBLINGS if (SIBLINGS / "evaluate_section_repair.py").is_file() else REPO / "scripts")
)
import evaluate_section_repair as repair  # noqa: E402
from evaluate_report_pair import digest, read_json, write_json  # noqa: E402

DATASETS = {
    "paired": "issue29-feedback-paired-20261124-run02",
    "mechanism": "issue29-feedback-mechanism-20261124",
    "prose": "issue29-feedback-prose-20261124-run02",
}


def prepare(output):
    output.mkdir(parents=True, exist_ok=False)
    provenance = {}
    for name, directory in DATASETS.items():
        parent = REPO / "outputs" / directory
        manifest = read_json(parent / "manifest.json")
        assert manifest["status"] == "completed"
        for relative, expected in manifest["artifacts_sha256"].items():
            assert digest((parent / relative).read_bytes()) == expected
            if relative.startswith("cases/") or relative == "scorer-labels.json":
                destination = output / "transcripts" / name / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes((parent / relative).read_bytes())
        destination = output / "transcripts" / name / "manifest.json"
        destination.write_bytes((parent / "manifest.json").read_bytes())
        provenance[name] = digest(destination.read_bytes())
    parent = REPO / "outputs" / DATASETS["paired"]
    implementations = {
        "old": repair.freeze(parent / "implementation/old", output / "implementation/old"),
        "new": repair.freeze(parent / "implementation/new", output / "implementation/new"),
    }
    section = Path("src/sage_vllm_daily/agents/section.py")
    final_module = (REPO / section).read_bytes()
    (output / "implementation/new" / section).write_bytes(final_module)
    implementations["new"][section.as_posix()] = digest(final_module)
    prompt = Path("src/sage_vllm_daily/agents/prompts/section_classify.md")
    assert (output / "implementation/new" / prompt).read_bytes() == (REPO / prompt).read_bytes()
    (output / "driver").mkdir()
    for name in ("evaluate_section_repair.py", "evaluate_report_pair.py"):
        (output / "driver" / name).write_bytes((REPO / "scripts" / name).read_bytes())
    (output / "driver/replay.py").write_bytes(Path(__file__).read_bytes())
    write_json(
        output / "manifest.json",
        dict(
            status="frozen_before_offline_replay",
            mode="fixed_recorded_http_and_failures",
            original_manifests_sha256=provenance,
            implementation_sha256=implementations,
            driver_sha256={
                path.name: digest(path.read_bytes()) for path in (output / "driver").glob("*.py")
            },
            scope="All 106 original paired jobs, 32 shared-rejection jobs and 3 prose jobs. No live requests. Charge recorded token responses and recorded per-attempt elapsed time to a simulated clock; unrecorded local overhead excluded. The original live results remain unchanged.",
            source_control="Original paired dependency trees retained; only new/src/sage_vllm_daily/agents/section.py replaced by the final production module. Prompt is byte-identical to the recorded new arm.",
        ),
    )


def worker(root, variant):
    sys.path.insert(0, str(root / "implementation" / variant / "src"))
    import httpx

    from sage_vllm_daily.agents import Budget, Trace
    from sage_vllm_daily.agents.harness import _hash
    from sage_vllm_daily.agents.section import SectionClassifier, _Approval
    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.schemas import EvidenceCard

    rows = []
    for dataset in ("paired", "mechanism", "prose"):
        if dataset == "prose" and variant == "old":
            continue
        source = root / "transcripts" / dataset
        config = ModelConfig(**read_json(source / "manifest.json")["model_config"])
        for path in sorted((source / "cases").rglob(f"{variant}/result.json")):
            recorded = read_json(path)
            row = read_json(path.parent.parent / "input.json")
            card = EvidenceCard.model_validate(row["initial"])
            llm = [
                json.loads(line)
                for line in (path.parent / "trace.jsonl").read_text("utf-8").splitlines()
                if json.loads(line)["kind"] == "llm"
            ]
            http = [read_json(wire) for wire in sorted((path.parent / "model-http").glob("*.json"))]
            clock = [0.0]
            calls = [0, 0]
            trace = Trace()
            budget = Budget(card.card_id, clock=lambda: clock[0])
            budget.tokens = row["initial_usage"]["tokens"]
            budget.tool_calls = row["initial_usage"]["tool_calls"]
            budget._started -= row["initial_usage"]["seconds"]

            def respond(request):
                assert calls[0] < len(llm), "Replay attempted an extra model call"
                expected = llm[calls[0]]
                calls[0] += 1
                body = request.content.decode("utf-8")
                assert _hash(json.loads(body)) == expected["request_hash"], "Model input changed"
                clock[0] += expected["elapsed_seconds"]
                if (
                    calls[1] < len(http)
                    and _hash(json.loads(http[calls[1]]["request_body"]))
                    == expected["request_hash"]
                ):
                    response = http[calls[1]]
                    calls[1] += 1
                    assert body == response["request_body"], "Recorded request bytes changed"
                    return httpx.Response(
                        response["status_code"],
                        content=base64.b64decode(response["wire_base64"]),
                        headers={"Content-Type": "application/json"},
                    )
                raise httpx.ReadTimeout("Replayed recorded no-response failure", request=request)

            class FixedRejection(SectionClassifier):
                replayed = False

                def _run(self, payload, *, verify=False, **kwargs):
                    if dataset == "mechanism" and not self.replayed:
                        assert verify
                        self.replayed = True
                        return _Approval.model_validate(row["shared_rejection"])
                    return super()._run(payload, verify=verify, **kwargs)

            final, error = None, None
            with httpx.Client(
                transport=httpx.MockTransport(respond), trust_env=False
            ) as connection:
                try:
                    final = (
                        FixedRejection(
                            config,
                            budget=budget,
                            trace=trace,
                            client=connection,
                            api_key="offline-replay-key",
                        )
                        .verify(card)
                        .model_dump(mode="json")
                    )
                except Exception as failure:
                    error = dict(type=type(failure).__name__)
            assert calls == [len(llm), len(http)], (recorded["case_id"], calls, len(llm), len(http))
            assert budget.tokens == recorded["usage"]["tokens"]
            guard = any(
                record["kind"] == "section_verification"
                and record.get("reason") == "reproposal_without_supported_replacement"
                for record in trace.records
            )
            if variant == "old" or not guard:
                assert final == recorded["final"], (
                    dataset,
                    recorded["case_id"],
                    "unrelated final changed",
                )
                assert error == recorded["error"]
            else:
                assert (
                    recorded["final"] is not None
                    and recorded["final"]["report_section"]["section_id"] is None
                )
                assert card.report_section is not None and card.report_section.section_id
                assert final["report_section"]["section_id"] == card.report_section.section_id
                assert final["report_section"]["status"] == "proposed"
                assert final["report_section"]["verification"] is None
                assert repair.preservation(recorded["final"], final)["non_section"]["preserved"]
            rows.append(
                dict(
                    dataset=dataset,
                    variant=variant,
                    case_id=recorded["case_id"],
                    cohort=recorded["cohort"],
                    initial=recorded["initial"],
                    original_final=recorded["final"],
                    final=final,
                    original_error=recorded["error"],
                    error=error,
                    guard_fired=guard,
                    model_attempts_replayed=calls[0],
                    http_responses_replayed=calls[1],
                    recorded_usage=recorded["usage"],
                    preserved=repair.preservation(recorded["initial"], final),
                    valid_section_verification=repair.receipt_valid(final),
                )
            )
    write_json(root / f"{variant}-results.json", rows)


def run(root):
    manifest = read_json(root / "manifest.json")
    assert manifest["status"] == "frozen_before_offline_replay"
    for variant in ("old", "new"):
        subprocess.run(
            [sys.executable, str(root / "driver/replay.py"), "worker", str(root), variant],
            check=True,
        )
    old, new = read_json(root / "old-results.json"), read_json(root / "new-results.json")
    assert len(old) == 69 and len(new) == 72
    assert sum(row["model_attempts_replayed"] for row in old + new) == 189
    summary = dict(
        mode="offline recorded-response replay, not new live results",
        jobs=len(old) + len(new),
        variants={},
    )
    for variant, rows in (("old", old), ("new", new)):
        summary["variants"][variant] = {}
        for dataset in ("paired", "mechanism", "prose"):
            subset = [row for row in rows if row["dataset"] == dataset]
            if not subset:
                continue
            if dataset == "prose":
                metrics = dict(
                    planned=len(subset),
                    returned=sum(row["final"] is not None for row in subset),
                    non_section_preserved=sum(
                        row["preserved"]["non_section"]["preserved"] is True for row in subset
                    ),
                )
            else:
                labels = read_json(root / "transcripts" / dataset / "scorer-labels.json")
                definite = [row for row in subset if labels[row["case_id"]] is not None]
                metrics = repair.metrics(definite, labels)
                metrics["planned_all"] = len(subset)
            metrics["guard_fired"] = [row["case_id"] for row in subset if row["guard_fired"]]
            summary["variants"][variant][dataset] = metrics
    write_json(root / "assessment.json", summary)
    repair.finish(root, manifest)


def publish(root):
    target = Path(__file__).resolve().parent
    manifest = read_json(root / "manifest.json")
    assert manifest["status"] == "completed"
    files = {}
    for relative in ["manifest.json", *manifest["artifacts_sha256"]]:
        raw = (root / relative).read_bytes()
        if relative != "manifest.json":
            assert digest(raw) == manifest["artifacts_sha256"][relative]
        files[relative] = base64.b64encode(raw).decode("ascii")
    destination = target / "guard-replay-artifacts.json.gz"
    destination.write_bytes(
        gzip.compress(
            json.dumps(dict(format="file-bytes-base64-v1", files=files)).encode(), mtime=0
        )
    )
    shutil.copyfile(root / "assessment.json", target / "guard-replay-assessment.json")
    index = read_json(target / "sha256.json")
    index[destination.name] = dict(sha256=digest(destination.read_bytes()), files=len(files))
    write_json(target / "sha256.json", index)
    print(json.dumps(index[destination.name]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("prepare", "run", "publish"):
        sub.add_parser(command).add_argument("root", type=Path)
    p = sub.add_parser("worker")
    p.add_argument("root", type=Path)
    p.add_argument("variant", choices=("old", "new"))
    args = parser.parse_args()
    if args.command == "worker":
        worker(args.root, args.variant)
    else:
        globals()[args.command](args.root)
