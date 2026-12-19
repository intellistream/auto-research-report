"""Compact, offline excerpts from the frozen 2026-12-19 blind evaluation.

No archived report, remote models or acquisition is needed. PR excerpts remain
author descriptions, never proof of merged code or reproduced performance.
"""

from copy import deepcopy

import pytest

from sage_vllm_daily.topics import research_synthesis as synthesis
from sage_vllm_daily.topics.evidence_reading import validate_excerpt_bindings
from sage_vllm_daily.topics.verification import CitationError

EXCERPTS = {
    "pr-vllm-72969": [
        " When prefix caching is disabled (`has_mamba_layers=True`, `need_mamba_block_aligned_split=False`), mixed decode and chunked-prefill steps leave arbitrary token budgets for prefill (for example, `2048 - 27 * 4 = 1940`).",
        "This applies to hybrid SSM/GDN/KDA models (`has_mamba_layers=True`) when prefix caching is off (`need_mamba_block_aligned_split=False`), with no new flags or env vars.",
        " Rounding an intermediate chunk down defers at most 63 tokens to the next chunked-prefill iteration (leaving that remainder available in `token_budget` for subsequent requests if any fit) while avoiding a partial 64-token tile across all SSM layers on the current step; final chunks and short budgets `<= 64`",
        "\nare never clipped, so requests do not starve and prompt completion is not delayed.",
    ],
    "pr-vllm-ascend-22533": [
        "This PR adds a Triton path that reads each request's live NZ pages and fuses paged addressing, NZ-to-ND conversion and the existing scale-only dequantization into direct writes to the dense K/V buffers consumed by FIA.",
        "One Ascend 910B4 with synthetic data, PyTorch 2.10.0 and torch-npu 2.10.0.",
        "** All 12 eager/PIECEWISE validation combinations and both physical NZ writeback checks passed bitwise comparisons.",
        " Coverage included prefix-cache hits, continuing chunked prefill, new plus cached prefills and mixed prefill/decode.",
    ],
    "pr-vllm-ascend-23691": [
        "Serving Kimi-K3 (`KimiLinearForCausalLM`) on Ascend with chunked prefill produces **NaN in intermediate hidden states** for any request whose prefill spans multiple chunks.",
        "attn_res_fwd` path (via `prepare_attn_residual`), whose `prev_valid_blocks` mechanism reads block-history slots from it → garbage in, NaN out, propagating through the residual stream into hidden states of later layers.",
        "\n### Verification (Ascend 910, TP16/DP4/EP64, CANN 9.2.1, Kimi-K3 w4a8)\n",
        "- **Bug path fixed:** with `--enable-chunked-prefill --max-num-batched-tokens 32768`, full 65,537-token requests complete end-to-end with clean intermediate hidden states on all 4 engines (chunk-1/2 probes clean, previously NaN from the second write region).\n",
    ],
    "arxiv-2608.23658": [
        " We run 40 background decode sequences generating long outputs to hold a steady decode load, then inject six long prompts of about 25K tokens each, spaced 1.5 s apart, and record the TTFT of each.",
        " We compare three modes: A with max_num_batched_tokens=8192, B with 32768, and the elastic controller (auto) at 32768 with the 3 GiB reserve lent to KV during decode.",
    ],
    "cuda-control": ["On A100, throughput increases by 19.9%."],
}


def evidence(ids):
    papers, prs, readings = [], [], []
    for source_id in ids:
        field = "summary" if source_id.startswith("pr-") else "fullText"
        source = {"id": source_id, field: "\n".join(EXCERPTS[source_id])}
        if field == "summary":
            source.update(
                repository="vllm-project/vllm-ascend"
                if "ascend" in source_id
                else "vllm-project/vllm",
                number=int(source_id.rsplit("-", 1)[1]),
            )
            prs.append(source)
        else:
            papers.append(source)
        excerpts, start = [], 0
        for text in EXCERPTS[source_id]:
            excerpts.append(dict(field=field, start=start, end=start + len(text), text=text))
            start += len(text) + 1
        readings.append(
            dict(
                sourceId=source_id,
                readDepth="metadata_excerpt" if field == "summary" else "full_text_sections",
                readStatus="read",
                relevance="direct",
                excerpts=excerpts,
                limitations=["仅已选原文，未核验源码或复现性能。"],
            )
        )
    return readings, papers, prs


def draft(text, ids, *, plan=False, title=None, method=None):
    body = {
        "abstract": "本文比较推理机制和证据边界。",
        "abstractSourceIds": ids,
        "researchQuestions": ["有哪些推理方法与实现边界？"],
        "sections": [{"title": "机制", "paragraphs": [text], "sourceIds": ids}],
        "taxonomy": [],
        "gaps": [],
    }
    if plan:
        body["sections"][0].update(
            title="待执行验证计划",
            paragraphs=["本计划尚未执行，以下均为待执行验证计划，不是实测结果。", text],
        )
    if title or method:
        depths = {
            "metadata_excerpt" if sid.startswith("pr-") else "full_text_sections" for sid in ids
        }
        row = dict.fromkeys(
            ["method", "mechanism", "implementation", "platform"], "证据边界待核查。"
        )
        row.update(
            sourceIds=ids,
            evidenceLevel=next(iter(depths)) if len(depths) == 1 else "mixed",
        )
        if method:
            row["method"] = method
        body["comparisonTables"] = [{"title": title or "方法与证据边界", "rows": [row]}]
    return body


def validate(body, ids):
    return synthesis.validate_research_bindings(body, *evidence(ids))


@pytest.mark.parametrize(
    "title",
    ["vLLM 与 Ascend 实现矩阵及证据等级", "vLLM / vLLM-Ascend 实现矩阵及证据等级"],
)
def test_structure_only_title_never_enters_withdrawal(title):
    ids = ["pr-vllm-ascend-22533"]
    body, warnings = synthesis._research_bindings(
        draft("机制概述。", ids, title=title), *evidence(ids)
    )
    assert not warnings
    assert synthesis._retain_draft(body, warnings)["comparisonTables"][0]["title"] == title


@pytest.mark.parametrize(
    "source_id,text",
    [
        ("pr-vllm-72969", "把中间 chunk 向下对齐到 64 token。"),
        ("pr-vllm-72969", "避免当前步所有 SSM 层出现部分 64-token tile。"),
        ("pr-vllm-72969", "最多把 63 个 token 推迟到下一轮。"),
        ("pr-vllm-72969", "最终块和不超过 64 的短预算不裁剪。"),
        ("pr-vllm-72969", "PR 72969 展示了特化的块对齐路径。"),
        ("pr-vllm-ascend-22533", "PR #22533 针对局部 KV 准备路径。"),
        ("pr-vllm-ascend-22533", "单 Ascend 910B4、PyTorch 2.10.0 与 torch-npu 2.10.0。"),
        (
            "pr-vllm-ascend-22533",
            "12 种 eager/PIECEWISE 组合和两项物理 NZ writeback 检查通过逐位比较。",
        ),
        (
            "pr-vllm-ascend-22533",
            "作者仅在一张 Ascend 910B4、合成数据、PyTorch 2.10.0 与 torch-npu 2.10.0 下报告 12 种 eager/PIECEWISE 组合和两项物理 NZ writeback 检查通过逐位比较。",
        ),
        (
            "pr-vllm-ascend-23691",
            "Ascend 910、TP16/DP4/EP64、CANN 9.2.1、Kimi-K3 w4a8、chunk 预算 32768。",
        ),
        ("pr-vllm-ascend-23691", "PR #23691 说明多 chunk prefill 的正确性边界。"),
        (
            "pr-vllm-ascend-23691",
            "以 --enable-chunked-prefill --max-num-batched-tokens 32768 验证 65,537-token 请求能在四个引擎完成且中间状态干净。",
        ),
        ("pr-vllm-ascend-23691", "65537-token 请求能在四引擎上完成且中间状态干净。"),
    ],
)
def test_exact_read_descriptive_numbers_bind_to_one_source(source_id, text):
    ids = [source_id]
    original = evidence(ids)
    saved = deepcopy(original)
    assert validate(draft(text, ids), ids)["sections"][0]["paragraphs"] == [text]
    assert original == saved


def test_numeric_method_name_stays_complete():
    ids = ["pr-vllm-72969"]
    method = "hybrid SSM 的 64-token 中间块对齐"
    result = validate(draft("机制概述。", ids, method=method), ids)
    assert result["comparisonTables"][0]["rows"][0]["method"] == method


PLAN = (
    "主对照设为 A=关闭 chunked prefill、B=开启且 max_num_batched_tokens=8192、C=开启且为 32768，"
    "其余完全相同。干扰负载可复用已读论文的可复现形状：40 个持续长输出 decode 序列，"
    "加六个约 25K token 提示按 1.5 秒间隔注入。"
    "这是计划在 Ascend 上重跑的负载，不是已有 Ascend 结果。"
)


def test_unexecuted_section_preserves_complete_controls_and_workload():
    ids = ["arxiv-2608.23658"]
    body = draft(PLAN, ids, plan=True)
    assert validate(body, ids)["sections"] == body["sections"]


@pytest.mark.parametrize(
    "text", ["拟定 chunk 预算 49152，记录 TTFT。", "设置 47 个持续长输出 decode 序列。"]
)
def test_new_future_inputs_need_no_pretend_historical_measurement(text):
    ids = ["arxiv-2608.23658"]
    assert validate(draft(text, ids, plan=True), ids)
    with pytest.raises(CitationError):
        validate(draft(text, ids), ids)


@pytest.mark.parametrize(
    "text",
    [
        "实测吞吐提升 3.8x。",
        "尚未执行验证计划，实测吞吐提升 3.8x。",
        "设置 max_num_batched_tokens=8192，吞吐提升 3.8x。",
        "观测到 latency 为 1.5 s。",
        "主对照设为 A=关闭 chunked prefill，B=吞吐提升 3.8x。",
    ],
)
def test_plan_label_never_exempts_measured_results(text):
    ids = ["arxiv-2608.23658"]
    with pytest.raises(CitationError):
        validate(draft(text, ids, plan=True), ids)


@pytest.mark.parametrize(
    "source_id,text",
    [
        ("pr-vllm-ascend-22533", "Ascend 吞吐提升 3.8x。"),
        ("pr-vllm-ascend-22533", "PR #23691 针对局部 KV 准备路径。"),
        ("pr-vllm-ascend-22533", "13 种 eager/PIECEWISE 组合通过逐位比较。"),
        ("pr-vllm-ascend-22533", "三项物理 NZ writeback 检查通过。"),
        ("pr-vllm-ascend-22533", "两张 Ascend 910B4、PyTorch 2.10.0。"),
        ("pr-vllm-ascend-22533", "Ascend 910B5、PyTorch 2.10.0。"),
        ("pr-vllm-ascend-22533", "PyTorch 2.11.0。"),
        ("pr-vllm-ascend-23691", "CANN 9.9.9。"),
        ("pr-vllm-ascend-23691", "TP32/DP4/EP64、chunk 预算 32768。"),
        ("pr-vllm-ascend-23691", "65,538-token 请求在四引擎完成。"),
        ("pr-vllm-ascend-23691", "65,537-token 请求在五引擎完成。"),
        ("pr-vllm-ascend-23691", "1e65537-token 请求在四引擎完成。"),
        ("pr-vllm-ascend-23691", "6.5e65537-token 请求在四引擎完成。"),
        ("pr-vllm-ascend-23691", "-65537-token 请求在四引擎完成。"),
        ("pr-vllm-ascend-23691", "−65537-token 请求在四引擎完成。"),
        ("pr-vllm-ascend-23691", "- 65537-token 请求在四引擎完成。"),
        ("pr-vllm-72969", "把中间 chunk 向下对齐到 63 token。"),
        ("pr-vllm-72969", "最多把 64 个 token 推迟到下一轮。"),
    ],
)
def test_forged_values_identities_and_token_roles_stay_blocked(source_id, text):
    ids = [source_id]
    with pytest.raises(CitationError):
        validate(draft(text, ids), ids)


@pytest.mark.parametrize("text", ["在 Ascend 上吞吐提升 19.9%。", "PR #22533 吞吐提升 19.9%。"])
def test_cuda_result_cannot_be_lent_to_an_ascend_citation(text):
    ids = ["cuda-control", "pr-vllm-ascend-22533"]
    with pytest.raises(CitationError):
        validate(draft(text, ids), ids)


def test_same_platform_false_source_cannot_lend_a_numeric_parameter():
    ids = ["pr-vllm-ascend-22533", "pr-vllm-ascend-23691"]
    with pytest.raises(CitationError):
        validate(draft("PR #22533 的 chunk 预算 32768。", ids), ids)


def test_pr_identity_scopes_performance_clauses_as_well_as_input_parameters():
    ids = ["cuda-control", "pr-vllm-ascend-22533"]
    with pytest.raises(CitationError):
        validate(draft("PR #22533 的作者报告，在 A100 上吞吐提升 19.9%。", ids), ids)


def test_one_source_cannot_mix_cuda_input_counts_into_ascend_description():
    ids = ["pr-vllm-ascend-22533"]
    readings, papers, prs = evidence(ids)
    cuda = "On CUDA, all 31 eager/PIECEWISE validation combinations passed."
    start = len(prs[0]["summary"]) + 1
    prs[0]["summary"] += "\n" + cuda
    readings[0]["excerpts"].append(
        dict(field="summary", start=start, end=start + len(cuda), text=cuda)
    )
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(
            draft("Ascend 的 31 种 eager/PIECEWISE 组合通过。", ids), readings, papers, prs
        )


def test_unread_summary_and_neighboring_context_cannot_lend_parameters():
    ids = ["pr-vllm-ascend-23691"]
    readings, papers, prs = evidence(ids)
    readings[0]["excerpts"] = readings[0]["excerpts"][:1]
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(
            draft("chunk 预算 32768。", ids), readings, papers, prs
        )


def test_negating_a_plan_label_does_not_exempt_an_unbound_configuration():
    ids = ["arxiv-2608.23658"]
    body = draft("chunk 预算 49152。", ids)
    body["sections"][0]["title"] = "已执行的实验而非待执行验证计划"
    body["sections"][0]["paragraphs"].insert(0, "这不是待执行验证计划。")
    with pytest.raises(CitationError):
        validate(body, ids)


def test_compact_representative_slices_are_exact_and_inputs_are_immutable():
    inputs = evidence(list(EXCERPTS))
    saved = deepcopy(inputs)
    validated = validate_excerpt_bindings(*inputs)
    sources = {s["id"]: s for s in inputs[1] + inputs[2]}
    assert sum(len(r["excerpts"]) for r in validated) == 15
    assert all(
        sources[r["sourceId"]][e["field"]][e["start"] : e["end"]] == e["text"]
        for r in validated
        for e in r["excerpts"]
    )
    assert inputs == saved


@pytest.mark.parametrize("separator", ["，", "。"])
@pytest.mark.parametrize(
    "text,claim,fragment",
    [
        ("分页 KV 减少碎片，是容量管理基础。", "分页 KV 减少碎片", "是容量管理基础"),
        (
            "PR 72969 吞吐提升 999%，其适用域是 has_mamba_layers=True。",
            "PR 72969 吞吐提升 999%",
            "其适用域是 has_mamba_layers=True",
        ),
        (
            "请求重排造成 999% 翻转，且没有特性超过 scheduling floor。",
            "请求重排造成 999% 翻转",
            "且没有特性超过 scheduling floor",
        ),
        ("设置 B=8192、C=32768，其余完全相同。", "设置 B=8192、C=32768", "其余完全相同"),
        (
            "BS 相对 REF 为 999 倍，被作者列入并不更快的候选。",
            "BS 相对 REF 为 999 倍",
            "被作者列入并不更快的候选",
        ),
    ],
)
def test_withdrawal_cannot_publish_subjectless_or_dangling_remainders(
    text, claim, fragment, separator
):
    text = text.replace("，", separator, 1)
    complete = "下一步需要独立复现实验。"
    warning = dict(
        path="abstract", claim=claim, sourceIds=[], reasonCode="numeric_binding_unverified"
    )
    retained = synthesis._retain_draft({"abstract": text + complete}, [warning])
    assert fragment not in retained["abstract"]
    assert complete in retained["abstract"]
    assert any(
        w.get("diagnosticCode") == "dangling_clause_isolated" for w in retained["needsReview"]
    )


def test_rejected_middle_clause_cannot_attach_a_tail_to_the_wrong_subject():
    text = "缓存机制保留状态，吞吐提升 999%，其余完全相同。独立对照仍需继续。"
    warning = dict(
        path="abstract",
        claim="吞吐提升 999%",
        sourceIds=[],
        reasonCode="numeric_binding_unverified",
    )
    retained = synthesis._retain_draft({"abstract": text}, [warning])
    assert "缓存机制保留状态。" in retained["abstract"]
    assert "独立对照仍需继续。" in retained["abstract"]
    assert "其余完全相同" not in retained["abstract"]


@pytest.mark.parametrize(
    "text",
    ["这不能证明端到端吞吐改善。", "已读摘要没有可评价的性能表，不能宣称吞吐改善。"],
)
def test_honest_evidence_boundaries_are_not_asserted_improvements(text):
    ids = ["pr-vllm-ascend-22533"]
    assert validate(draft(text, ids), ids)


# v2: independent review's 12 public-validator and 4 retention counterexamples.
# Keep every original test above intact so its 63-case prefix remains auditable.
@pytest.mark.parametrize(
    "source_id,text,plan",
    [
        (
            "pr-vllm-ascend-22533",
            "12 种 eager/PIECEWISE 组合和十二项物理 NZ writeback 检查通过。",
            False,
        ),
        ("pr-vllm-ascend-23691", "65,537-token 请求在十四个引擎完成且中间状态干净。", False),
        (
            "pr-vllm-ascend-22533",
            "12 种 eager/PIECEWISE 组合和-2项物理 NZ writeback 检查通过。",
            False,
        ),
        (
            "pr-vllm-ascend-22533",
            "12 种 eager/PIECEWISE 组合和1.2项物理 NZ writeback 检查通过。",
            False,
        ),
        (
            "pr-vllm-ascend-22533",
            "12 种 eager/PIECEWISE 组合和1e2项物理 NZ writeback 检查通过。",
            False,
        ),
        ("pr-vllm-ascend-22533", "12 种 eager/PIECEWISE 组合均未通过逐位比较。", False),
        ("pr-vllm-ascend-23691", "65,537-token 请求无法在四个引擎完成。", False),
        ("pr-vllm-72969", "至少把 63 个 token 推迟到下一轮。", False),
        ("pr-vllm-72969", "所有模型开启 prefix caching 时最多把 63 个 token 推迟到下一轮。", False),
        ("pr-vllm-ascend-22533", "在 A100 上通过 12 种 eager/PIECEWISE 组合。", False),
        ("pr-vllm-ascend-23691", "在 CUDA 上以 65,537-token 请求验证四个引擎。", False),
        ("arxiv-2608.23658", "实验已完成，chunk 预算 49152。", True),
    ],
)
def test_v2_independent_review_rejects_false_numeric_conditions(source_id, text, plan):
    ids = [source_id]
    with pytest.raises(CitationError):
        validate(draft(text, ids, plan=plan), ids)


@pytest.mark.parametrize(
    "tail",
    [
        "被测系统采用分页缓存。",
        "是否启用缓存需要单独验证。",
        "为避免混淆需要保留原文。",
        "覆盖率测试仍需继续。",
    ],
)
def test_v2_independent_review_keeps_complete_survivors(tail):
    warning = dict(
        path="abstract",
        claim="吞吐提升 999%",
        sourceIds=[],
        reasonCode="numeric_binding_unverified",
    )
    retained = synthesis._retain_draft({"abstract": "吞吐提升 999%，" + tail}, [warning])
    assert tail in retained["abstract"]


@pytest.mark.parametrize(
    "number", ["1,002", "一千零二", "一百零二", "十 二", "2026-12-2", "十十", "- 2", "−2"]
)
def test_v2_count_consumes_whole_number_instead_of_a_suffix(number):
    ids = ["pr-vllm-ascend-22533"]
    with pytest.raises(CitationError):
        validate(
            draft(f"12 种 eager/PIECEWISE 组合和{number}项物理 NZ writeback 检查通过。", ids), ids
        )


@pytest.mark.parametrize(
    "source_id,text",
    [
        ("pr-vllm-ascend-22533", "十一张 Ascend 910B4、PyTorch 2.10.0。"),
        ("pr-vllm-ascend-22533", "不使用 PyTorch 2.10.0。"),
        ("pr-vllm-ascend-22533", "H100 上采用 PyTorch 2.10.0。"),
    ],
)
def test_v2_existing_review_controls_cannot_bypass_parameter_fidelity(source_id, text):
    ids = [source_id]
    with pytest.raises(CitationError):
        validate(draft(text, ids), ids)


@pytest.mark.parametrize("status", ["实验已完成", "该实验已执行", "已经实测", "实测结果"])
@pytest.mark.parametrize("separate_paragraph", [False, True])
def test_v2_execution_supersedes_a_plan_label_in_same_or_later_paragraph(
    status, separate_paragraph
):
    ids = ["arxiv-2608.23658"]
    body = draft(f"{status}，chunk 预算 49152。", ids, plan=True)
    if separate_paragraph:
        body["sections"][0]["paragraphs"][1:] = [status + "。", "chunk 预算 49152。"]
    with pytest.raises(CitationError):
        validate(body, ids)


@pytest.mark.parametrize(
    "tail", ["覆盖检查保留全部原文。", "是非判断采用显式规则。", "是缓存还是算子路径需要验证。"]
)
def test_v2_full_independent_predicates_survive_without_prefix_deletion(tail):
    warning = dict(
        path="abstract",
        claim="吞吐提升 999%",
        sourceIds=[],
        reasonCode="numeric_binding_unverified",
    )
    result = synthesis._retain_draft({"abstract": "吞吐提升 999%，" + tail}, [warning])
    assert tail in result["abstract"]


def test_v2_same_source_cuda_paragraph_cannot_relabel_ascend_checks():
    ids = ["pr-vllm-ascend-22533"]
    readings, papers, prs = evidence(ids)
    cuda = "On CUDA, all 31 eager/PIECEWISE validation combinations passed."
    start = len(prs[0]["summary"]) + 1
    prs[0]["summary"] += "\n" + cuda
    readings[0]["excerpts"].append(
        dict(field="summary", start=start, end=start + len(cuda), text=cuda)
    )
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(
            draft("在 CUDA 上通过 12 种 eager/PIECEWISE 组合。", ids), readings, papers, prs
        )


def test_v2_positive_statement_cannot_bind_to_negative_validation_evidence():
    ids = ["pr-vllm-ascend-22533"]
    text = "All 12 eager/PIECEWISE validation combinations failed bitwise comparisons."
    pr = dict(id=ids[0], summary=text, repository="vllm-project/vllm-ascend", number=22533)
    reading = dict(
        sourceId=ids[0],
        readDepth="metadata_excerpt",
        readStatus="read",
        relevance="direct",
        limitations=["只读验证描述。"],
        excerpts=[dict(field="summary", start=0, end=len(text), text=text)],
    )
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(
            draft("12 种 eager/PIECEWISE 组合均通过逐位比较。", ids), [reading], [], [pr]
        )


@pytest.mark.parametrize("number", ["负二", "- 二", "数二"])
def test_v2_chinese_signed_or_unknown_counts_cannot_become_a_positive_suffix(number):
    ids = ["pr-vllm-ascend-22533"]
    with pytest.raises(CitationError):
        validate(
            draft(f"12 种 eager/PIECEWISE 组合和{number}项物理 NZ writeback 检查通过。", ids), ids
        )


@pytest.mark.parametrize("number,allowed", [("十二", True), ("两", False), ("一千零十二", False)])
def test_v2_chinese_combination_counts_use_the_same_atomic_parser(number, allowed):
    ids = ["pr-vllm-ascend-22533"]
    body = draft(f"{number}种 eager/PIECEWISE 组合通过逐位比较。", ids)
    if allowed:
        assert validate(body, ids)
    else:
        with pytest.raises(CitationError):
            validate(body, ids)


@pytest.mark.parametrize(
    "text",
    [
        "未关闭 prefix caching 时最多把 63 个 token 推迟到下一轮。",
        "prefix caching is not disabled，最多把 63 个 token 推迟到下一轮。",
    ],
)
def test_v2_negated_cache_condition_does_not_inherit_disabled_scope(text):
    ids = ["pr-vllm-72969"]
    with pytest.raises(CitationError):
        validate(draft(text, ids), ids)


def test_v2_literal_configurations_do_not_prove_validation_outcomes():
    ids = ["pr-vllm-ascend-22533"]
    text = "There are 12 eager/PIECEWISE validation combinations."
    pr = dict(id=ids[0], summary=text, repository="vllm-project/vllm-ascend", number=22533)
    reading = dict(
        sourceId=ids[0],
        readDepth="metadata_excerpt",
        readStatus="read",
        relevance="direct",
        limitations=["仅列配置，未执行测试。"],
        excerpts=[dict(field="summary", start=0, end=len(text), text=text)],
    )
    assert synthesis.validate_research_bindings(
        draft("12 种 eager/PIECEWISE 组合。", ids), [reading], [], [pr]
    )
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(
            draft("12 种 eager/PIECEWISE 组合通过逐位比较。", ids), [reading], [], [pr]
        )


@pytest.mark.parametrize("claim", ["PyTorch 2.10.0 通过全部验证。", "CUDA 上采用 PyTorch 2.10.0。"])
def test_v2_identity_cannot_fall_back_past_failed_outcome_or_platform_binding(claim):
    ids = ["pr-vllm-ascend-22533"]
    readings, papers, prs = evidence(ids)
    prs[0]["summary"] = "Ascend 910B4.\nPyTorch 2.10.0."
    texts = ["Ascend 910B4.", "PyTorch 2.10.0."]
    start = 0
    readings[0]["excerpts"] = []
    for text in texts:
        readings[0]["excerpts"].append(
            dict(field="summary", start=start, end=start + len(text), text=text)
        )
        start += len(text) + 1
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(draft(claim, ids), readings, papers, prs)


def test_v2_matching_negative_result_keeps_its_independently_bound_configuration():
    ids = ["pr-vllm-ascend-22533"]
    readings, papers, prs = evidence(ids)
    text = "One Ascend 910B4 with PyTorch 2.10.0. All 12 eager/PIECEWISE validation combinations failed bitwise comparisons."
    prs[0]["summary"] = text
    readings[0]["excerpts"] = [dict(field="summary", start=0, end=len(text), text=text)]
    claim = "Ascend 910B4 与 PyTorch 2.10.0 的 12 种 eager/PIECEWISE 组合均未通过逐位比较。"
    assert synthesis.validate_research_bindings(draft(claim, ids), readings, papers, prs)


@pytest.mark.parametrize(
    "number",
    [
        "1.999999999999999999999999999999999",
        "0.001999999999999999999999999999999999k",
        "负负二",
        "万二",
        "亿二",
    ],
)
def test_v2_count_parsing_never_rounds_or_reinterprets_a_different_value_as_two(number):
    ids = ["pr-vllm-ascend-22533"]
    with pytest.raises(CitationError):
        validate(
            draft(f"12 种 eager/PIECEWISE 组合和{number}项物理 NZ writeback 检查通过。", ids), ids
        )


# v3: append only. The original 120 cases above remain a byte-for-byte prefix.
# Compact selected text covers all 16 v2-review assertions without the report.
def v3_selected_pr(paragraphs):
    source_id = "pr-vllm-ascend-22533"
    text = "\n".join(paragraphs)
    pr = dict(id=source_id, summary=text, repository="vllm-project/vllm-ascend", number=22533)
    excerpts, start = [], 0
    for paragraph in paragraphs:
        excerpts.append(
            dict(field="summary", start=start, end=start + len(paragraph), text=paragraph)
        )
        start += len(paragraph) + 1
    reading = dict(
        sourceId=source_id,
        readDepth="metadata_excerpt",
        readStatus="read",
        relevance="direct",
        limitations=["仅选择的作者描述，不代表独立复现。"],
        excerpts=excerpts,
    )
    inputs = [reading], [], [pr]
    validate_excerpt_bindings(*inputs)
    return inputs


@pytest.mark.parametrize(
    "number",
    [".2", ".02", "1e 2", "1e+ 2", "1e-3", "2.5e4", "1,00,002", "1_002", "0x12", "2–2"],
)
def test_v3_numeric_surface_is_never_split_into_a_supported_count(number):
    ids = ["pr-vllm-ascend-22533"]
    with pytest.raises(CitationError):
        validate(
            draft(f"12 种 eager/PIECEWISE 组合和{number}项物理 NZ writeback 检查通过。", ids), ids
        )


@pytest.mark.parametrize("number", ["2.0", "+2", "2e0", "2,000,000e-6", "0.002k"])
def test_v3_whole_equivalent_scalar_keeps_exact_descriptive_evidence(number):
    ids = ["pr-vllm-ascend-22533"]
    assert validate(
        draft(f"12 种 eager/PIECEWISE 组合和{number}项物理 NZ writeback 检查通过。", ids), ids
    )


@pytest.mark.parametrize("number", [".2", "-.2", "1e-3", "2.5e4", "1,002"])
def test_v3_measurement_lexemes_keep_decimal_sign_exponent_and_grouping(number):
    ids = ["pr-vllm-ascend-22533"]
    text = f"吞吐提升 {number}%。"
    inputs = v3_selected_pr([text])
    assert synthesis.validate_research_bindings(draft(text, ids), *inputs)
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(draft("吞吐提升 2%。", ids), *inputs)


@pytest.mark.parametrize("number", ["1e 2", "1e+ 2", "1_002", "0x12"])
def test_v3_unknown_numeric_surface_without_another_number_still_requires_evidence(number):
    ids = ["pr-vllm-ascend-22533"]
    with pytest.raises(CitationError):
        validate(draft(f"{number}项物理 NZ writeback 检查通过。", ids), ids)


@pytest.mark.parametrize("negation", ["并非未", "没有未", "并非没有", "并不是没有"])
@pytest.mark.parametrize("passed", [False, True])
def test_v3_double_negation_preserves_the_actual_validation_outcome(negation, passed):
    ids = ["pr-vllm-ascend-22533"]
    claim = f"12 种 eager/PIECEWISE 组合{negation}通过逐位比较。"
    inputs = (
        evidence(ids)
        if passed
        else v3_selected_pr(
            ["All 12 eager/PIECEWISE validation combinations failed bitwise comparisons."]
        )
    )
    if passed:
        assert synthesis.validate_research_bindings(draft(claim, ids), *inputs)
    else:
        with pytest.raises(CitationError):
            synthesis.validate_research_bindings(draft(claim, ids), *inputs)


@pytest.mark.parametrize(
    "condition,allowed",
    [
        ("前缀缓存开启时", False),
        ("开启前缀缓存时", False),
        ("前缀缓存关闭时", True),
        ("关闭前缀缓存时", True),
        ("prefix caching is not not enabled，", False),
        ("prefix caching is not not disabled，", True),
        ("前缀缓存并非未关闭时", True),
        ("纯 Transformer 模型中", False),
        ("混合模型中", True),
    ],
)
def test_v3_condition_aliases_and_polarity_cannot_change_model_or_cache_scope(condition, allowed):
    ids = ["pr-vllm-72969"]
    body = draft(condition + "最多把 63 个 token 推迟到下一轮。", ids)
    if allowed:
        assert validate(body, ids)
    else:
        with pytest.raises(CitationError):
            validate(body, ids)


@pytest.mark.parametrize("split_excerpt", [False, True])
@pytest.mark.parametrize("first_passed", [False, True])
@pytest.mark.parametrize("boundary", [". ", "; ", ", "])
@pytest.mark.parametrize(
    "configuration,count,passed,allowed",
    [
        ("PyTorch 2.11.0", 12, True, False),
        ("PyTorch 2.10.0", 12, None, True),
        ("Ascend 910C", 12, True, False),
        ("PyTorch 2.11.0", 31, True, True),
    ],
)
def test_v3_configuration_and_outcome_must_belong_to_the_same_experimental_arm(
    split_excerpt, first_passed, boundary, configuration, count, passed, allowed
):
    ids = ["pr-vllm-ascend-22533"]
    first_result = "passed" if first_passed else "failed"
    paragraphs = [
        f"Ascend 910B4 with PyTorch 2.10.0: all 12 eager/PIECEWISE validation combinations {first_result}.",
        "Ascend 910C with PyTorch 2.11.0: all 31 eager/PIECEWISE validation combinations passed.",
    ]
    paragraphs[0] = paragraphs[0].rstrip(".") + boundary.rstrip()
    inputs = v3_selected_pr(paragraphs if split_excerpt else [" ".join(paragraphs)])
    outcome = "通过" if (first_passed if passed is None else passed) else "未通过"
    body = draft(f"{configuration} 的 {count} 种 eager/PIECEWISE 组合{outcome}。", ids)
    if allowed:
        assert synthesis.validate_research_bindings(body, *inputs)
    else:
        with pytest.raises(CitationError):
            synthesis.validate_research_bindings(body, *inputs)


@pytest.mark.parametrize(
    "status,executed",
    [
        ("实测完成", True),
        ("已测得结果", True),
        ("并非没有实测", True),
        ("本计划并非未执行", True),
        ("没有已执行的实验", False),
        ("并未实测", False),
        ("尚无实测结果", False),
        ("计划设置", False),
    ],
)
@pytest.mark.parametrize("separator", ["，", "。", ""])
def test_v3_execution_polarity_controls_inputs_despite_the_plan_label(status, executed, separator):
    ids = ["arxiv-2608.23658"]
    body = draft(status + separator + "chunk 预算 49152。", ids, plan=True)
    if executed:
        with pytest.raises(CitationError):
            validate(body, ids)
    else:
        assert validate(body, ids)


@pytest.mark.parametrize(
    "prefix", ["本文讨论待执行验证计划", "不是待执行验证计划", "尚未执行只是标签"]
)
def test_v3_mentions_of_a_plan_do_not_create_an_input_exemption(prefix):
    ids = ["arxiv-2608.23658"]
    with pytest.raises(CitationError):
        validate(draft(prefix + "，chunk 预算 49152。", ids), ids)


@pytest.mark.parametrize("separator", ["，", "。", "；"])
@pytest.mark.parametrize(
    "tail,preserve",
    [
        ("是缓存机制提供了容量管理基础。", True),
        ("是缓存机制提供了吞吐优化的前提。", True),
        ("是缓存机制提供容量管理基础。", True),
        ("是独立工程团队奠定系统运行的基础。", True),
        ("是容量管理基础，也是吞吐优化的前提。", False),
    ],
)
def test_v3_copula_noun_predicates_and_complete_emphatic_sentences_have_distinct_boundaries(
    separator, tail, preserve
):
    warning = dict(
        path="abstract",
        claim="吞吐提升 999%",
        sourceIds=[],
        reasonCode="numeric_binding_unverified",
    )
    retained = synthesis._retain_draft({"abstract": "吞吐提升 999%" + separator + tail}, [warning])
    assert (tail in retained["abstract"]) is preserve


@pytest.mark.parametrize("separator", [" ", "-", "_", "/"])
@pytest.mark.parametrize("version,allowed", [("2.10.0", True), ("2.11.0", False)])
def test_v3_framework_identity_separators_do_not_hide_or_invent_versions(
    separator, version, allowed
):
    ids = ["pr-vllm-ascend-22533"]
    body = draft(f"PyTorch{separator}{version} 的 12 种 eager/PIECEWISE 组合通过。", ids)
    if allowed:
        assert validate(body, ids)
    else:
        with pytest.raises(CitationError):
            validate(body, ids)


@pytest.mark.parametrize("separator", ["，", "；"])
@pytest.mark.parametrize("swap_counts", [False, True])
def test_v3_comparison_sentences_keep_each_claim_in_its_own_configuration(separator, swap_counts):
    ids = ["pr-vllm-ascend-22533"]
    inputs = v3_selected_pr(
        [
            "PyTorch 2.10.0: all 12 eager/PIECEWISE validation combinations passed.",
            "PyTorch 2.11.0: all 31 eager/PIECEWISE validation combinations passed.",
        ]
    )
    first, second = (31, 12) if swap_counts else (12, 31)
    body = draft(
        f"PyTorch 2.10.0 的 {first} 种 eager/PIECEWISE 组合通过"
        + separator
        + f"PyTorch 2.11.0 的 {second} 种 eager/PIECEWISE 组合通过。",
        ids,
    )
    if swap_counts:
        with pytest.raises(CitationError):
            synthesis.validate_research_bindings(body, *inputs)
    else:
        assert synthesis.validate_research_bindings(body, *inputs)


# v4: only append. Non-negating discourse compounds must not reverse evidence.
@pytest.mark.parametrize(
    "connector", ["不仅", "不但", "不只", "不单", "不止", "不光", "不管", "不论"]
)
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("source_passed", [False, True])
def test_v4_additive_compounds_keep_the_actual_validation_polarity(
    connector, negative, source_passed
):
    ids = ["pr-vllm-ascend-22533"]
    claim = f"12 种 eager/PIECEWISE 组合{connector}{'未' if negative else ''}通过了逐位比较。"
    inputs = (
        evidence(ids)
        if source_passed
        else v3_selected_pr(
            ["All 12 eager/PIECEWISE validation combinations failed bitwise comparisons."]
        )
    )
    if source_passed is not negative:
        assert synthesis.validate_research_bindings(draft(claim, ids), *inputs)
    else:
        with pytest.raises(CitationError):
            synthesis.validate_research_bindings(draft(claim, ids), *inputs)


@pytest.mark.parametrize("connector", ["not only", "not merely", "not just"])
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("source_passed", [False, True])
def test_v4_english_additive_compounds_preserve_following_real_negation(
    connector, negative, source_passed
):
    ids = ["pr-vllm-ascend-22533"]
    outcome = "did not pass" if negative else "passed"
    claim = (
        f"All 12 eager/PIECEWISE validation combinations {connector} {outcome} bitwise comparisons."
    )
    inputs = v3_selected_pr(
        [
            "All 12 eager/PIECEWISE validation combinations "
            + ("passed" if source_passed else "failed")
            + " bitwise comparisons."
        ]
    )
    if source_passed is not negative:
        assert synthesis.validate_research_bindings(draft(claim, ids), *inputs)
    else:
        with pytest.raises(CitationError):
            synthesis.validate_research_bindings(draft(claim, ids), *inputs)


@pytest.mark.parametrize(
    "prefix,negated",
    [
        ("不仅", False),
        ("不但", False),
        ("not only ", False),
        ("不仅未", True),
        ("不但没有", True),
        ("不仅不", True),
        ("not only did not ", True),
        ("并非不仅如此，而是并未", True),
        ("并未不仅通过而是未", True),
        ("不仅并非未", False),
    ],
)
def test_v4_real_negations_compose_only_within_the_current_predicate_scope(prefix, negated):
    from sage_vllm_daily.topics.claim_parameters import predicate_negated

    assert predicate_negated(prefix) is negated


@pytest.mark.parametrize(
    "status,executed",
    [
        ("实验不仅已经执行，而且结果已经归档", True),
        ("实验不仅已经执行", True),
        ("实验不仅尚未执行", False),
        ("不仅并非未执行", True),
        ("实验不但没有执行", False),
        ("实验不仅不执行", False),
        ("experiment not only executed", True),
        ("experiment not only not executed", False),
    ],
)
def test_v4_additive_execution_status_cannot_restore_the_plan_exemption(status, executed):
    from sage_vllm_daily.topics.claim_parameters import executed_statement

    assert executed_statement(status) is executed
    ids = ["arxiv-2608.23658"]
    body = draft(status + "，chunk 预算 49152。", ids, plan=True)
    if executed:
        with pytest.raises(CitationError):
            validate(body, ids)
    else:
        assert validate(body, ids)


def test_v4_a_neutral_compound_does_not_invent_a_double_negative_execution_status():
    from sage_vllm_daily.topics.claim_parameters import executed_statement

    assert not executed_statement("计划不仅执行对照测试")
