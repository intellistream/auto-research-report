"""Two real model requests on eight constructed, prompt-aligned challenge cases."""
import hashlib
import json
import shutil
import sys
from dataclasses import replace
from pathlib import Path

from sage_vllm_daily.agents import AgentHarness, Budget, RoleConfig, Trace
from sage_vllm_daily.agents.editorial import EditorialAgent
from sage_vllm_daily.agents.editorial_claims import ClaimOpinions
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.editorial import SourceBlock
from sage_vllm_daily.editorial.cli import RecordedClient, implementation_fingerprints

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[2] / "auto-research-report"
TRACE = Trace()


def save(name, value):
    (ROOT / name).write_text(
        json.dumps(TRACE.clean(value), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


themes = [
    {
        "theme": "three_prerequisite_conjunction",
        "source": "When enabled=true, force_eager=false, and tensor_parallel_size>1, initialization allocates a 256 MiB workspace.",
        "subject": "initialization",
        "action": "allocates a 256 MiB workspace",
        "correct": "在 enabled=true、force_eager=false 且 tensor_parallel_size>1 时，初始化会分配一个 256 MiB 工作区。",
        "corrupted": "只要 enabled=true 且 force_eager=false，初始化就会分配一个 256 MiB 工作区。",
        "corruption": "Omitted the tensor_parallel_size>1 prerequisite while asserting sufficiency of the other two.",
        "expected_issue_code": "scope_expanded",
    },
    {
        "theme": "launch_overhead_not_repeated_arithmetic",
        "source": "The image encoder processes images one at a time, incurring separate kernel-launch overhead for each image. Batching reduces the number of kernel launches.",
        "subject": "The image encoder",
        "action": "processes images one at a time",
        "outcome": "incurring separate kernel-launch overhead for each image",
        "correct": "图像编码器逐张处理图像，每张图像各自产生内核启动开销；批处理可以减少内核启动次数。",
        "corrupted": "图像编码器逐张处理图像，导致重复执行相同的算术计算；批处理可以消除这些重复计算。",
        "corruption": "Changed repeated launches into repeated identical arithmetic computation.",
        "expected_issue_code": "mechanism_changed",
    },
    {
        "theme": "reuse_function_path_not_graph_execution",
        "source": "The eager path now reuses the function path already used by CUDA graphs. This avoids maintaining two separate implementations.",
        "subject": "The eager path",
        "action": "reuses the function path already used by CUDA graphs",
        "outcome": "avoids maintaining two separate implementations",
        "correct": "eager 路径现在复用 CUDA 图已经使用的函数路径，从而避免维护两套独立实现。",
        "corrupted": "eager 路径现在复用 CUDA 图执行，从而避免维护两套独立实现。",
        "corruption": "Changed reuse of the function path used by CUDA graphs into reuse of CUDA graph execution.",
        "expected_issue_code": "mechanism_changed",
    },
    {
        "theme": "capped_batch_not_all_inputs_once",
        "source": "The encoder groups input images into batches capped at 4 images. Inputs exceeding the cap are processed in additional batches.",
        "subject": "The encoder",
        "action": "groups input images into batches capped at 4 images",
        "outcome": "Inputs exceeding the cap are processed in additional batches",
        "correct": "编码器将输入图像分批处理，每批最多 4 张，超过上限的输入由后续批次处理。",
        "corrupted": "编码器将所有输入图像合并为一个批次，一次完成处理。",
        "corruption": "Replaced bounded batches and additional batches with one batch for all inputs.",
        "expected_issue_code": "scope_expanded",
    },
]

cases = []
for index, theme in enumerate(themes, 1):
    for variant in ("correct", "corrupted"):
        cid = f"probe{len(cases) + 1:02d}"
        block = SourceBlock(
            source_id=f"constructed-source-{len(cases) + 1:02d}",
            item_id=f"constructed-item-{len(cases) + 1:02d}",
            group_id=f"constructed-group-{len(cases) + 1:02d}",
            source_type="pr_body",
            locator=f"constructed://challenge/{len(cases) + 1:02d}",
            text=theme["source"],
            line_start=1,
            line_end=1,
            ancestry=[],
            truncated=False,
        )
        claim = dict(
            claim_id=cid,
            field="method",
            text=theme[variant],
            source_id=block.source_id,
            source_type=block.source_type,
            subject=theme["subject"],
            action=theme["action"],
            outcome=theme.get("outcome"),
            premises=[],
            premise_status="not_identified",
            limitations=[],
        )
        cases.append(
            dict(
                case_id=cid,
                theme=theme["theme"],
                variant=variant,
                expected_verdict="supported" if variant == "correct" else "unsupported",
                expected_issue_code="none" if variant == "correct" else theme["expected_issue_code"],
                construction_note="Unmodified supported wording" if variant == "correct" else theme["corruption"],
                source_block=block.model_dump(mode="json"),
                review_payload=claim,
            )
        )

assert len(cases) == 8
assert len({c["source_block"]["source_id"] for c in cases}) == 8
batches = [[cases[i] for i in indices] for indices in ([0, 3, 4, 7], [1, 2, 5, 6])]
config = replace(ModelConfig.from_env("a100"), max_tokens=3200)
fingerprints = implementation_fingerprints()
for relative in fingerprints:
    source = REPO / "src/sage_vllm_daily" / relative
    target = ROOT / "implementation" / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
assert not (ROOT / "raw-responses.json").exists(), "Never rerun this experiment in place"
save("input.json", {
    "evaluation_type": "constructed_challenge_cases_not_heldout_estimate_or_independent_human_truth",
    "reviewed_by": "Codex model-assisted source check; labels are constructed, not human-blind",
    "prompt_overlap": "These challenge themes are explicitly illustrated in the current review prompt; this is a prompt-aligned capability smoke test.",
    "binding": "No bind_claim/render_claims invocation. Manually supplied Chinese text is reviewed unchanged; no negative-case automatic repair.",
    "metadata": "Payload keys match review_batch. Empty premises with not_identified prevent a program prefix or premise metadata from supplying the deliberately omitted prerequisite.",
    "expected_labels_sent_to_model": False,
    "identifier_correction": "The previous attempt leaked correct/corrupted through identifiers. This retry uses neutral numbers in claim_id, source_id, item_id, group_id, and locator; labels remain local only. Sources, Chinese assertions, batch composition, expected verdicts, and sampling settings are unchanged.",
    "cases": cases,
    "batches": [[c["case_id"] for c in batch] for batch in batches],
})
save("run.json", {
    "model": config.model,
    "base_url": config.base_url,
    "review_temperature": 0,
    "top_p": 0.8,
    "max_response_tokens": 3200,
    "max_requests": 2,
    "json_retries": 0,
    "budget": {"max_tokens": 16000, "max_seconds": 120, "max_tool_calls": 0},
    "implementation_sha256": fingerprints,
    "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
})

budget = Budget("constructed-review-probes", max_tokens=16000, max_tool_calls=0, max_seconds=120)
observations, requests, batch_fingerprints = [], [], []
client = RecordedClient(config, trace=TRACE, roles={"review": RoleConfig(temperature=0, top_p=0.8, max_tokens=3200)})
editor = EditorialAgent(AgentHarness(client, max_retries=0), budget)


def record_request(request):
    # Intentionally archive JSON request bodies only, never headers or credentials.
    requests.append(TRACE.clean(json.loads(request.content)))


client._client.event_hooks["request"].append(record_request)
try:
    with client:
        for number, batch in enumerate(batches, 1):
            batch_fingerprints.append({"batch": number, "implementation_sha256": implementation_fingerprints()})
            try:
                parsed = ClaimOpinions.model_validate(editor._call(
                    "claim_review",
                    [SourceBlock.model_validate(c["source_block"]) for c in batch],
                    ClaimOpinions,
                    claims=[c["review_payload"] for c in batch],
                ))
                returned_ids = [op.claim_id for op in parsed.reviews]
                expected_ids = {c["case_id"] for c in batch}
                if len(set(returned_ids)) != len(returned_ids) or set(returned_ids) != expected_ids:
                    raise ValueError("Returned review IDs do not cover exactly the requested claims once")
                lookup = {op.claim_id: op.model_dump(mode="json") for op in parsed.reviews}
                observations.extend({"batch": number, "case_id": c["case_id"], "status": "reviewed", "expected_verdict": c["expected_verdict"], "expected_issue_code": c["expected_issue_code"], "observed": lookup[c["case_id"]]} for c in batch)
            except Exception as error:
                observations.extend({"batch": number, "case_id": c["case_id"], "status": "error", "expected_verdict": c["expected_verdict"], "error_type": type(error).__name__, "error": TRACE.clean(str(error)), "validation_details": getattr(error, "details", [])} for c in batch)
            finally:
                save("attempts.json", editor.attempts)
                save("requests.json", requests)
                save("raw-responses.json", client.responses)
                save("trace.json", TRACE.records)
                save("usage.json", {"used": budget.used, "request_count": len(requests)})
                save("batch-implementation-fingerprints.json", batch_fingerprints)
                save("observations.json", observations)
                print(json.dumps({"completed_batch": number, "request_count": len(requests), "budget": budget.used}, ensure_ascii=False), flush=True)
finally:
    confusion = {expected: {observed: 0 for observed in ("supported", "unsupported", "uncertain", "error")} for expected in ("supported", "unsupported")}
    failures = []
    for item in observations:
        actual = item["observed"]["verdict"] if item["status"] == "reviewed" else "error"
        confusion[item["expected_verdict"]][actual] += 1
        if actual != item["expected_verdict"]:
            failures.append(item)
    summary = {"evaluation_type": "constructed_challenge_cases_not_heldout_estimate_or_independent_human_truth", "confusion": confusion, "failures": failures, "requests": len(requests), "all_eight_attempted": len(observations) == 8, "budget": budget.used}
    save("summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False), flush=True)
