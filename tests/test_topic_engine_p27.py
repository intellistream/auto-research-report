"""Offline R3 defect replays. Every provider request uses MockTransport."""

import json
import re
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import test_topic_engine_p26_fix2 as fix2
import test_topic_research_synthesis as fixture
from pypdf import PdfReader
from test_topic_query_plan import atom
from test_topic_research_quality import research_report

from sage_vllm_daily.agents import harness
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import query, query_plan, reports
from sage_vllm_daily.topics import research_synthesis as synthesis
from sage_vllm_daily.topics.model_budget import CountedModel
from sage_vllm_daily.topics.pdf import render_pdf
from sage_vllm_daily.topics.quality import evaluate_research_quality
from sage_vllm_daily.topics.verification import CitationError, Deadline

GOLD = json.loads(
    (Path(__file__).parent / "fixtures/topic_engine_p27_r3.json").read_text(encoding="utf-8")
)
NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)
BAD_MARKDOWN = re.compile(r"#{2,6}\s|`{3,}|~{3,}|\|\s*:?-{3,}|\|")


def assert_intact(text):
    assert not re.search(r"[，,；;]{2}|[，,；;][。.]|[（(][，；;]|llama\.待", text)
    for left, right in (("(", ")"), ("（", "）"), ("[", "]")):
        assert text.count(left) == text.count(right)
    assert text.count("待人工复核") <= 1


# These are explicitly reconstructed from literal R3 prose and its recorded
# rejected claims, rather than alleged copies of unavailable model drafts.
R3_RECONSTRUCTIONS = [
    (
        "动态 chunk 针对的是另一瓶颈：固定 max_num_scheduled_tokens 可能使 PP 各阶段执行时间不均。"
        "方案在启动时 profile prefill 延迟、拟合二次模型，运行时由 predict_chunk_size() 求解 chunk 大小，"
        "再以默认 0.8 的 smooth_factor 做指数平滑，并对齐到 max(page_size, 64)；"
        "这些数值是方案参数，不是性能结果。其有效性取决于 profiling 模型能否代表实际 PP 执行。",
        ["再以默认 0.8 的 smooth_factor 做指数平滑", "64)"],
        ["max(page_size,", "0.8"],
    ),
    (
        "LoRazor 提供相邻的 GPU kernel 证据。摘要报告在两个 backbone、四个任务上，"
        "相对 vLLM multi-LoRA 最高达到 3.02×请求吞吐和 2.53×输出 token 吞吐，"
        "同时平均相对任务准确率下降 2.89%。由于仅读摘要，且对象是 GPU multi-LoRA，"
        "这些结果不能证明混合 prefill/decode 等待或 Ascend 开销得到改善。",
        [
            "相对 vLLM multi-LoRA 最高达到 3.02×请求吞吐和 2.53×输出 token 吞吐",
            "同时平均相对任务准确率下降 2.89%",
        ],
        ["两个 backbone、四个任务上", "3.02", "2.89"],
    ),
    (
        "作者测试了三个 1B–14B 模型、四种不同 SDK 和架构的 NPU、batch size 1–32 及四个真实数据集，"
        "报告平均误差 2.15%、中位数 1.69%，89.9% 的案例误差低于 5%。其他平台仍需单独核查。",
        [
            "作者测试了三个 1B–14B 模型、四种不同 SDK 和架构的 NPU、batch size 1–32 及四个真实数据集",
            "报告平均误差 2.15%、中位数 1.69%",
            "89.9% 的案例误差低于 5%",
        ],
        ["1B–14B", "2.15", "89.9"],
    ),
    (
        "在 balanced 平台上，作者报告相对 iGPU、NPU 和 llama.cpp 基线最高分别为 1.73×、1.78×、2.05× 加速，"
        "并最高降低 45.3% 能耗。它既不涉及 vLLM-Ascend、CANN 或 ACL Graph，"
        "也不支持任何 ACL Graph 具体机制结论。",
        ["cpp 基线最高分别为 1.73×、1.78×、2.05× 加速", "并最高降低 45.3% 能耗"],
        ["相对 iGPU", "llama.", "1.73", "45.3"],
    ),
]


@pytest.mark.parametrize("text,claims,removed", R3_RECONSTRUCTIONS)
def test_r3_reconstructed_claim_isolation_keeps_complete_clauses(text, claims, removed):
    warnings = [
        {
            "path": "abstract",
            "claim": claim,
            "context": text,
            "sourceIds": ["p"],
            "reasonCode": "numeric_binding_unverified",
        }
        for claim in claims
    ]
    retained = synthesis._retain_draft({"abstract": text}, warnings)
    result = retained["abstract"]
    assert_intact(result)
    assert not any(part in result for part in removed)
    numeric_warnings = [
        row for row in retained["needsReview"] if row["reasonCode"] == "numeric_binding_unverified"
    ]
    assert "待人工复核" in result and len(numeric_warnings) == len(claims)
    boundary = text.split("。")[-2].replace("这些结果", "现有摘录")
    assert boundary in result or "其他平台仍需单独核查。" in result


@pytest.mark.parametrize(
    "row", GOLD["brokenParagraphs"], ids=lambda row: row["report"] + row["path"]
)
def test_exact_r3_damaged_paragraphs_are_quarantined_without_guessing_missing_text(row):
    warnings = [{**warning, "path": "abstract"} for warning in row["warnings"]]
    retained = synthesis._retain_draft({"abstract": row["text"]}, warnings)
    assert_intact(retained["abstract"])
    assert "max(page_size," not in retained["abstract"]
    assert "llama." not in retained["abstract"]
    assert "两个 backbone、四个任务上" not in retained["abstract"]
    assert retained["needsReview"] and "待人工复核" in retained["abstract"]


@pytest.mark.parametrize(
    "text",
    [
        "动态 chunk 并对齐到 max(page_size, chunk_size)，这些是架构变量。",
        "动态 chunk 并对齐到 max(page_size, 64)，这些数值是方案参数。",
        "使用 max(page_size, min(chunk_size, available_size)) 选择变量。",
        "状态由 llama.cpp 与 predict_chunk_size() 管理。",
        "公式为（max(page_size, chunk_size)），状态由 `llama.cpp` 管理。",
    ],
)
def test_real_architecture_expressions_keep_atomic_boundaries_and_exact_evidence(text):
    draft, _, _ = fix2.document()
    paper = {"id": fixture.PAPER_ID, "summary": text}
    reading = fixture.reading(paper)
    path = "sections.0.paragraphs.0"
    synthesis._set_text(draft, path, text)
    # Other fields in this fixture use a different source; replace them with
    # neutral prose so only the expression's binding is under test.
    draft["abstract"] = "仅讨论结构。"
    for section in draft["sections"]:
        section["paragraphs"] = [text]
        section["sourceIds"] = [paper["id"]]
    draft["gaps"] = []
    assert synthesis.validate_research_bindings(draft, [reading], [paper])
    assert all("llama." != part for part, _ in synthesis._claims(text))
    assert (
        any("max(page_size," in part for part, _ in synthesis._claims(text))
        if "max(" in text
        else True
    )


@pytest.mark.parametrize(
    "text",
    [
        "并对齐到 max(page_size, 64)，实测吞吐为 999 tokens/s。",
        "使用 llama.cpp，吞吐提升 99%。",
        "max(page_size, throughput-999) achieves 999 tokens/s.",
        "实测吞吐为 max(page_size, 999) tokens/s。",
        "Validation plan: throughput is 999 tokens/s.",
        "Validation plan: max(batch_size, 64), throughput is 999 tokens/s.",
        "吞吐（在 H100 上）提升 99%。",
    ],
)
def test_expressions_and_identifiers_never_exempt_fabricated_performance(text):
    draft, readings, papers = fix2.document()
    path = "sections.0.paragraphs.0"
    synthesis._set_text(draft, path, text)
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(draft, readings, papers)
    body, warnings = synthesis._research_bindings(draft, readings, papers)
    retained = synthesis._retain_draft(body, warnings)
    assert synthesis.validate_research_bindings(retained, readings, papers)
    assert_intact(synthesis._get_text(retained, path))
    assert "999" not in synthesis._get_text(retained, path)
    assert warnings and retained["needsReview"]


def test_architecture_parameters_require_the_exact_selected_expression():
    draft, _, _ = fix2.document()
    paper = {"id": fixture.PAPER_ID, "summary": "并对齐到 max(page_size, 64)。"}
    reading = fixture.reading(paper)
    draft["abstract"] = "并对齐到 max(page_size, 999)。"
    for section in draft["sections"]:
        section["sourceIds"] = [paper["id"]]
        section["paragraphs"] = ["仅讨论结构。"]
    draft["gaps"] = []
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(draft, [reading], [paper])


@pytest.mark.parametrize("flattened", [False, True])
@pytest.mark.parametrize("source", GOLD["pullRequests"], ids=lambda row: str(row["number"]))
def test_r3_pr_fallback_query_html_pdf_have_no_raw_markdown(
    source, flattened, tmp_path, monkeypatch
):
    import reportlab.platypus

    pr = deepcopy(source)
    payload = '<img src=x onerror=alert(1)> <script>alert("offline")</script>'
    # Keep the malicious literal at the beginning so clipping cannot hide a
    # failed escape assertion. Its original HTML must survive as escaped text.
    pr["summary"] = payload + "\n" + pr["summary"] + "\n[origin](https://example.org/source)"
    if flattened:
        pr["summary"] = " ".join(pr["summary"].split())
    progress = query._pr_progress(
        [pr],
        None,
        [{"sourceId": pr["id"], "relevance": "direct", "reason": "Frozen R3 author material."}],
    )
    assert progress[0]["status"] == "metadata_only"
    assert progress[0]["optimization"].startswith("作者说明摘录：")
    assert not BAD_MARKDOWN.search(progress[0]["optimization"])
    report = research_report()
    report["pullRequests"], report["prProgress"] = [pr], progress
    report["papers"][0]["publishedAt"] = "2026-11-21T00:00:00Z"
    report["queryPlan"]["questions"][0]["text"] = report["researchQuestions"][0]
    html = reports.html_report(report)
    assert not BAD_MARKDOWN.search(html)
    assert "<img" not in html and "<script>" not in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html
    assert "&lt;script&gt;" in html and pr["url"] in html
    assert "未独立核验" in html
    paragraphs = []
    original = reportlab.platypus.Paragraph

    def checked(text, *args, **kwargs):
        assert "<img" not in text and "<script>" not in text
        paragraphs.append(text)
        return original(text, *args, **kwargs)

    monkeypatch.setattr(reportlab.platypus, "Paragraph", checked)
    pdf = render_pdf(report, tmp_path / "fallback.pdf")
    assert any("&lt;img src=x onerror=alert(1)&gt;" in text for text in paragraphs)
    extracted = "\n".join(page.extract_text() for page in PdfReader(pdf).pages)
    # The page footer uses a typographic separator, unrelated to PR tables.
    extracted = extracted.replace("研究调研报告 |", "研究调研报告")
    assert not BAD_MARKDOWN.search(extracted)
    assert "未独立核验" in extracted and "onerror=alert(1)" in extracted
    urls = [
        str(annotation.get_object().get("/A", {}).get("/URI", ""))
        for page in PdfReader(pdf).pages
        for annotation in page.get("/Annots", [])
    ]
    assert pr["url"] in urls


@pytest.mark.parametrize(
    "text",
    [
        "作者说明摘录 ### Motivation **Buffers** ## Purpose [source](https://example.org/pr)",
        "## Purpose\n| Before | After |\n| :--- | ---: |\n| `old` | **new** |",
        "## Purpose\nBefore | After\n:--- | ---:\n`old` | **new**",
        "## Purpose Before | After :--- | ---: old | new",
        "作者说明摘录 ```mermaid flowchart TD A[Capture] --> B[Replay] ``` ## Tests pending",
        "### Method\n~~~~mermaid\nflowchart TD\nA --> B\n~~~~",
    ],
)
def test_flattened_or_multiline_markdown_conversion_is_readable_and_idempotent(text):
    result = reports.reader_markdown_text(text)
    assert result.strip() and not BAD_MARKDOWN.search(result)
    assert reports.reader_markdown_text(result) == result
    assert "**" not in result and "`" not in result
    if "source" in text:
        assert "https://example.org/pr" in result


@pytest.mark.parametrize("source", GOLD["pullRequests"], ids=lambda row: str(row["number"]))
@pytest.mark.parametrize("flattened", [False, True])
def test_entire_r3_pr_excerpt_is_plain_text_even_with_truncated_mermaid_fence(source, flattened):
    text = " ".join(source["summary"].split()) if flattened else source["summary"]
    converted = reports.reader_markdown_text(text)
    assert not BAD_MARKDOWN.search(converted) and "**" not in converted
    if source["number"] == 25161:
        assert "架构图" in converted and "未独立核验" in converted
        assert "flowchart TD" not in converted


def test_fallback_transcription_is_not_parsed_again_as_markdown():
    pr = {**GOLD["pullRequests"][0], "summary": "### Method\nUse `Model.__init__` and `llama.cpp`."}
    progress = query._pr_progress([pr], None)[0]
    assert progress["textFormat"] == "plain"
    assert "Model.__init__" in reports.reader_pr_text(progress, "optimization")
    assert "llama.cpp" in reports.reader_pr_text(progress, "optimization")


@pytest.mark.parametrize("paper", GOLD["domainPapers"], ids=lambda row: row["id"])
def test_r3_training_rejected_and_nine_real_inference_subjects_retained(paper):
    plan = query_plan.QueryPlanV1.model_validate(GOLD["plan"])
    # One broad inference topic covers all nine true subjects; a paper need
    # not concern Ascend to be valid portable inference evidence.
    broad = query_plan.build_query_plan("vLLM Ascend ACL Graph prefill decode KV cache")
    selected = max(query._paper_relevance(paper, plan), query._paper_relevance(paper, broad))
    assert bool(selected) is ("TrainBridge" not in paper["title"])


@pytest.mark.parametrize(
    "title,abstract,expected",
    [
        (
            "NPU Training Optimization against vLLM baselines",
            "We improve pretraining; inference is a baseline.",
            False,
        ),
        (
            "NPU Training Optimization Guided by GPU Inference Evidence",
            "We study how to improve training efficiency on Ascend NPUs.",
            False,
        ),
        (
            "Efficient LLM Fine-tuning Compiler",
            "Training uses GPU compiler evidence and KV cache.",
            False,
        ),
        (
            "Post-training Quantization for LLM Inference",
            "LLM inference uses a tensor compiler and KV cache.",
            True,
        ),
        ("Training-Free LLM Decoding", "LLM inference with KV cache and vLLM.", True),
    ],
)
def test_training_subject_is_not_changed_by_baselines_and_training_free_is_protected(
    title, abstract, expected
):
    paper = {"title": title, "abstract": abstract, "categories": ["cs.LG"]}
    assert (
        bool(
            query._paper_relevance(
                paper, query_plan.build_query_plan("vLLM Ascend KV cache decoding")
            )
        )
        is expected
    )


TRAINING_PROFILING_ABSTRACT = (
    "We optimize pretraining and training efficiency using KV cache and vLLM GPU inference "
    "profiling and kernel optimization for large language models."
)
TRAINING_PROFILING_QUERY = "vLLM GPU kernel inference optimization"


@pytest.mark.parametrize(
    "title",
    [
        "Pretraining Kernel Optimization with GPU Inference Profiling",
        "Pretraining Kernel Optimization using GPU Inference Profiling",
        "Pretraining Kernel Optimization via GPU Inference Profiling",
        "Pretraining Kernel Optimization by GPU Inference Profiling",
        "Pretraining Kernel Optimization from GPU Inference Profiling",
        "Fine-tuning Compiler Optimization using GPU Inference Telemetry",
        "Post-training Kernel Optimization via GPU Inference Evidence",
        "NPU Training Kernel Optimization with GPU Serving Telemetry",
        "Pretraining Kernel Optimization for GPU Inference Profiling",
        "GPU Inference Profiling for Pretraining Kernel Optimization",
        "LLM Compiler Optimization via GPU Inference Profiling",
        "Pretraining and Inference Profiling for GPU Kernel Optimization",
        "Training and Serving Telemetry for GPU Kernel Optimization",
    ],
)
def test_fix2_training_optimization_goal_cannot_be_overridden_by_profiling(title):
    paper = {"title": title, "abstract": TRAINING_PROFILING_ABSTRACT, "categories": ["cs.LG"]}
    assert query._paper_relevance(paper, query_plan.build_query_plan(TRAINING_PROFILING_QUERY)) == 0


@pytest.mark.parametrize(
    "title",
    [
        "Training-Free GPU Kernel Optimization for LLM Inference",
        "Training–Free GPU Kernel Optimization for LLM Inference",
        "Post-training Quantization for Efficient LLM Inference",
        "Post-training Weight-only Quantization for LLM Inference",
        "Post-training Model Quantization for LLM Inference",
        "Post–training  Quantization for LLM Inference",
        "Joint LLM Training and Inference Serving",
        "LLM Inference and Fine-tuning Co-serving",
        "Unified LLM Training–Inference Co-serving",
        "Joint LLM Training and GPU Inference Co-serving",
        "Joint Serving of Training Workloads and Online LLM Inference",
        "LLM Inference Workloads and Training Jobs Co-serving",
    ],
)
def test_fix2_joint_training_and_inference_training_free_and_ptq_remain_in_scope(title):
    paper = {
        "title": title,
        "abstract": "We optimize GPU kernel execution and KV cache management for vLLM inference serving.",
        "categories": ["cs.LG"],
    }
    assert query._paper_relevance(paper, query_plan.build_query_plan(TRAINING_PROFILING_QUERY)) > 0


def test_fix2_training_profiling_papers_do_not_enter_the_ranked_reading_candidates():
    training = {
        "id": "training-profiling-audit-counterexample",
        "title": "Pretraining Kernel Optimization with GPU Inference Profiling",
        "abstract": TRAINING_PROFILING_ABSTRACT,
        "categories": ["cs.LG"],
        "publishedAt": "2026-12-10T00:00:00Z",
    }
    inference = {
        **training,
        "id": "inference-kernel-control",
        "title": "LLM Inference GPU Kernel Optimization",
        "abstract": "GPU kernel execution for vLLM inference and KV cache management.",
    }
    rows = query._rank_papers(
        [training, inference], query_plan.build_query_plan(TRAINING_PROFILING_QUERY)
    )
    assert [row["id"] for row in rows] == [inference["id"]]


@pytest.mark.parametrize("head", ["Pretraining and Inference", "Training and Serving"])
@pytest.mark.parametrize(
    "measurement",
    [
        "Profiling",
        "Profile",
        "Profiles",
        "Telemetry",
        "Evidence",
        "Trace",
        "Traces",
        "Benchmark",
        "Benchmarks",
        "Benchmarking",
        "Evaluation",
        "Evaluations",
        "Metric",
        "Metrics",
        "Log",
        "Logs",
        "Measurement",
        "Measurements",
    ],
)
def test_fix3_auxiliary_measurements_do_not_establish_a_joint_inference_goal(head, measurement):
    paper = {
        "title": f"{head} {measurement} for GPU Kernel Optimization",
        "abstract": TRAINING_PROFILING_ABSTRACT,
        "categories": ["cs.LG"],
    }
    assert query._paper_relevance(paper, query_plan.build_query_plan(TRAINING_PROFILING_QUERY)) == 0


@pytest.mark.parametrize("measurement", ["Benchmarks", "Evaluations", "Metrics", "Logs"])
def test_fix3_compound_inference_serving_measurements_remain_auxiliary(measurement):
    paper = {
        "title": f"Pretraining and Inference Serving {measurement} for GPU Kernel Optimization",
        "abstract": TRAINING_PROFILING_ABSTRACT,
        "categories": ["cs.LG"],
    }
    assert query._paper_relevance(paper, query_plan.build_query_plan(TRAINING_PROFILING_QUERY)) == 0


@pytest.mark.parametrize(
    "title",
    [
        "Joint LLM Training and Inference Serving",
        "Joint LLM Training and Inference Serving with GPU Benchmarks",
        "Joint LLM Training and Inference Serving using Runtime Evaluations",
        "Training-Free GPU Kernel Optimization for LLM Inference with Benchmarks",
        "Post-training Quantization for Efficient LLM Inference with Runtime Metrics",
    ],
)
def test_fix3_measurement_words_do_not_exclude_real_inference_optimization_goals(title):
    paper = {
        "title": title,
        "abstract": "We optimize GPU kernel execution and KV cache management for vLLM inference serving.",
        "categories": ["cs.LG"],
    }
    assert query._paper_relevance(paper, query_plan.build_query_plan(TRAINING_PROFILING_QUERY)) > 0


@pytest.mark.parametrize("generated", [False, True])
def test_q1_first_academic_search_includes_hardware_independent_core_mechanisms(
    generated, monkeypatch
):
    query_text = "在连续批处理的混合 prefill/decode 场景中，有哪些方法能降低 decode 等待或混合批次执行开销？哪些已有 vLLM 实现并适用于 Ascend？"
    monkeypatch.setattr(
        query_plan,
        "run_structured",
        lambda *args, **kwargs: query_plan.QueryPlanV1.model_validate(GOLD["plan"]),
    )
    plan = query_plan.build_query_plan(query_text, object() if generated else None)
    assert plan.originalQuery == query_text
    assert len(plan.recentPaperQueries) <= 2 and len(plan.backgroundPaperQueries) <= 2
    for specs in (plan.recentPaperQueries, plan.backgroundPaperQueries):
        first = specs[0]
        expression = query_plan.compile_arxiv_query(first)
        assert "Ascend" not in expression and "vLLM" not in expression
        assert "continuous batching" in expression and "chunked prefill" in expression
        assert "cat:cs.*" in expression and "cat:stat.ML" in expression
        assert len(first.groups) <= 2
    # An offline upstream returns portable evidence only when the request is
    # broad enough. This verifies the compiler -> search path, not just strings.
    seen = []

    def upstream(request):
        expression = request.url.params["search_query"]
        seen.append(expression)
        entries = [
            (
                "2612.00001",
                "LLM serving with chunked prefill",
                "Continuous batching controls prefill decode interference.",
                "2026-12-08T00:00:00Z",
            )
        ]
        return atom(entries if "Ascend" not in expression else [])

    with httpx.Client(transport=httpx.MockTransport(upstream)) as client:
        rows, coverage = query._search_papers(
            client, plan.recentPaperQueries[0], NOW - timedelta(days=90), NOW, query_plan=plan
        )
    assert len(rows) == 1 and seen and coverage["queries"][0]["selected"] == 1
    assert "Ascend" not in rows[0]["abstract"]


def workflow(client, *, seconds=60):
    flow = query._ResearchWorkflow(
        "vLLM KV cache",
        client,
        None,
        start=NOW - timedelta(days=90),
        end=NOW,
        repositories=query_plan.REPOSITORIES,
        token=None,
        deadline=Deadline(seconds),
        progress=None,
    )
    flow.plan = query_plan.build_query_plan("vLLM KV cache")
    return flow


@pytest.mark.parametrize(
    "error_type", [httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError]
)
@pytest.mark.parametrize("recovers", [False, True])
def test_transport_retry_is_once_counted_and_usage_unknown_survives_report(
    error_type, recovers, monkeypatch
):
    calls, sleeps = [], []
    monkeypatch.setattr("sage_vllm_daily.topics.model_budget.time.sleep", sleeps.append)

    def upstream(request):
        calls.append(request)
        if len(calls) == 1 or not recovers:
            raise error_type(
                "private endpoint https://secret.invalid Authorization: Bearer private-key",
                request=request,
            )
        return fixture.response({"answer": "recovered"})

    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="private-key",
        transport=httpx.MockTransport(upstream),
    ) as client:
        flow = workflow(client)
        budget = harness.Budget("topic-research-synthesis", max_tokens=96000)
        safe = error_type is httpx.ConnectError
        if recovers and safe:
            assert (
                flow.model.complete("research", [], budget).message["content"]
                == '{"answer": "recovered"}'
            )
        else:
            with pytest.raises(harness.HarnessError) as error:
                flow.model.complete("research", [], budget)
            assert "private" not in str(error.value)
        code = (
            "remote_protocol_error"
            if error_type is httpx.RemoteProtocolError
            else "transport_error"
        )
        assert len(calls) == len(flow.model.attempts) == (2 if safe else 1)
        assert sleeps == ([0.25] if safe else [])
        assert flow.model.attempts[0]["status"] == code
        process = flow.receipts()["researchProcess"]
        failed = [row for row in process["modelCalls"] if row["status"] == code]
        assert len(failed) == (1 if recovers and safe else 2 if safe else 1)
        assert all(row["usage_unknown"] is True and row["tokens"] is None for row in failed)
        assert all(row["status"] != "budget_exceeded" for row in process["modelCalls"])
        assert (
            "private" not in json.dumps(process) and "secret.invalid" not in client.trace.to_jsonl()
        )


@pytest.mark.parametrize("limit", ["tokens", "seconds", "attempts", "request_deadline"])
def test_transport_retry_obeys_remaining_tokens_time_attempts_and_request_deadline(
    limit, monkeypatch
):
    calls, sleeps = [], []
    monkeypatch.setattr("sage_vllm_daily.topics.model_budget.time.sleep", sleeps.append)

    def upstream(request):
        calls.append(request)
        raise httpx.RemoteProtocolError("private disconnect", request=request)

    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(upstream),
    ) as client:
        flow = workflow(client, seconds=1 if limit == "seconds" else 60)
        if limit == "attempts":
            flow.model.max_attempts = 1
        budget = harness.Budget(
            "topic-research-synthesis", max_tokens=1 if limit == "tokens" else 96000
        )
        kwargs = {"deadline": harness.time.monotonic() + 0.5} if limit == "request_deadline" else {}
        with pytest.raises(harness.HarnessError):
            flow.model.complete("research", [], budget, **kwargs)
        assert len(calls) == 1 and not sleeps
        assert client.trace.records[0]["status"] == "remote_protocol_error"
        assert client.trace.records[0]["usage_unknown"] is True


def test_disconnect_at_card_deadline_is_transport_not_budget_exceeded():
    now = [0.0]

    def upstream(request):
        now[0] = 3.0
        raise httpx.RemoteProtocolError("private disconnect", request=request)

    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(upstream),
    ) as client:
        with pytest.raises(harness.HarnessError):
            client.complete(
                "research",
                [],
                harness.Budget("topic-research-synthesis", max_seconds=2, clock=lambda: now[0]),
            )
        call = client.trace.records[0]
        assert call["status"] == "remote_protocol_error" and call["usage_unknown"] is True
        assert call["tokens"] is None and call["prompt_tokens"] is None


def test_nested_job_and_query_counters_share_one_transport_retry(monkeypatch):
    calls, sleeps = [], []
    monkeypatch.setattr("sage_vllm_daily.topics.model_budget.time.sleep", sleeps.append)

    def upstream(request):
        calls.append(request)
        raise httpx.ConnectError("private failure before send", request=request)

    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(upstream),
    ) as client:
        inner = CountedModel(client, Deadline(60))
        outer = CountedModel(inner, Deadline(60))
        with pytest.raises(harness.HarnessError):
            outer.complete("research", [], harness.Budget("topic-research-synthesis"))
        assert len(calls) == len(outer.attempts) == len(inner.attempts) == 2
        assert sleeps == [0.25]


@pytest.mark.parametrize("code", ["remote_protocol_error", "transport_error"])
def test_new_transport_statuses_remain_visible_to_delivery_quality(code):
    report = research_report()
    report["researchProcess"]["modelCalls"] = [
        {"status": code, "tokens": None, "usage_unknown": True}
    ]
    assert "model_unavailable" in evaluate_research_quality(report)["reasonCodes"]


@pytest.mark.parametrize("error_type", [httpx.RemoteProtocolError, httpx.ReadTimeout])
def test_daily_counter_contract_is_preserved_on_transport_failure(error_type):
    def upstream(request):
        raise error_type("private disconnect", request=request)

    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(upstream),
    ) as client:
        with pytest.raises(harness.HarnessError) as error:
            client.complete("research", [], harness.Budget("daily-card"))
        assert type(error.value) is harness.HarnessError
        call = client.trace.records[0]
        assert call["status"] == "error"
        assert type(call["tokens"]) is int and call["usage_unknown"] is True


def test_max_length_unmatched_warning_cannot_overflow_a_retained_field():
    text = "结构说明" * (synthesis.MAX_TEXT_LENGTH // 4)
    body = {"abstract": text}
    warnings = [
        {
            "path": "abstract",
            "claim": "旧稿已撤回片段",
            "context": text,
            "sourceIds": ["p"],
            "reasonCode": "numeric_binding_unverified",
        }
    ]
    retained = synthesis._retain_draft(body, warnings)
    assert len(retained["abstract"]) <= synthesis.MAX_TEXT_LENGTH
    assert retained["needsReview"]
