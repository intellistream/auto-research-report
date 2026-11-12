import pytest

from sage_vllm_daily.daily_report.reader import paragraph, reader_field_issue


@pytest.mark.parametrize(
    ("field", "draft", "expected"),
    [
        ("title_zh", "为稀疏索引器预留解码日志工作区", "为稀疏索引器预留解码分数工作区"),
        ("problem", "解码阶段所需日志缓冲超过预留空间。", "解码阶段所需分数缓冲超过预留空间。"),
        (
            "problem",
            "解码阶段所需的日志缓冲区会超过预留容量。",
            "解码阶段所需的分数缓冲区会超过预留容量。",
        ),
        (
            "optimization",
            "预留浮点日志缓冲，预填充日志仍沿用原有上限预留路径。",
            "预留浮点分数缓冲，预填充分数仍沿用原有上限预留路径。",
        ),
        (
            "optimization",
            "按最坏情况解码行数向工作区管理器预留日志缓冲区。预填充日志上限仍沿用原有的临时分配方式。",
            "按最坏情况解码行数向工作区管理器预留分数缓冲区。预填充分数上限仍沿用原有的临时分配方式。",
        ),
    ],
)
def test_numeric_score_storage_cannot_be_rendered_as_logging(field, draft, expected):
    sources = (
        "Reserve the worst-case decode logits buffer and keep the prefill logits cap. "
        "The attention operation takes out_logits of shape (batch, rows) in float32.",
    )
    assert reader_field_issue(field, draft, sources)
    assert paragraph(draft, sources) == expected
    assert reader_field_issue(field, expected, sources) is None


def test_score_storage_repair_keeps_real_logs_and_requires_matching_evidence():
    sources = (
        "Persistent draft logits tensors are allocated for sampling. "
        "Memory freed is visible in server startup logs. "
        "The decoder stores decode logs in a separate buffer. "
        "The numerical decode logits workspace is allocated separately.",
    )
    original = "启动日志列出草稿分数缓存和解码日志缓冲的占用。"
    assert paragraph(original, sources) == original
    assert reader_field_issue("effects_and_limits", original, sources) is None
    assert paragraph("预填充日志工作区保持不变。", sources) == "预填充日志工作区保持不变。"


def test_scope_for_indirect_reservation_and_caps_requires_specific_evidence():
    source = "Reserve a decode logits buffer and a prefill logits tensor."
    method = "按解码行数预留日志缓冲区，并维持预填充日志上限。"
    assert paragraph(method, (source,)) == "按解码行数预留分数缓冲区，并维持预填充日志上限。"
    logging = "Keep a separate logging buffer for decode."
    assert paragraph(method, (source, logging)) == method
    debug = "Keep decode debug logs for failed requests."
    assert paragraph(method, (source, debug)) == method
    distinct_clause = "按解码行数分组，另为调试预留日志缓冲区。"
    assert paragraph(distinct_clause, (source,)) == distinct_clause


def test_logits_count_and_processor_repair_keeps_nearby_probability_and_logging_terms():
    sources = (
        "The sampler states include temperature, top-k/p, stop tokens, and logprob ids. "
        "LogitsProcessor.apply_staged_writes() now runs before forward only when requests enter. "
        "`prepare_inputs` copied `idx_mapping`, `cu_num_logits` and `query_start_loc` with `async_tensor_h2d`. "
        "Startup logs report allocation failures.",
    )
    draft = "复用输入索引、累积对数与查询起点的暂存区，自定义对数处理器改读上下文。启动日志保留对数概率的编号。"
    expected = "复用输入索引、累计分数数量与查询起点的暂存区，自定义词元分数处理器改读上下文。启动日志保留对数概率的编号。"
    assert reader_field_issue("optimization", draft, sources)
    assert paragraph(draft, sources) == expected
    assert reader_field_issue("optimization", expected, sources) is None


@pytest.mark.parametrize(
    "other_source",
    [
        "The model also uses a log probability processor.",
        "The values use torch.log(x) and natural logarithms.",
        "Keep the logging processor for startup logs.",
    ],
)
def test_score_term_repair_abstains_with_math_or_logging_processor_evidence(other_source):
    sources = ("A logits processor takes cu_num_logits.", other_source)
    draft = "保留自定义对数处理器与累计对数。"
    assert paragraph(draft, sources) == draft
    assert reader_field_issue("optimization", draft, sources) is None


def test_score_term_repair_requires_matching_object_and_leaves_logarithmic_quantity():
    source = "The sampling step has a logits processor and a separate logits buffer."
    draft = "保留累计对数和、累计对数概率及累计对数。"
    assert paragraph(draft, (source,)) == draft
    assert paragraph(draft, ("The sampling step takes cu_num_logits.",)) == (
        "保留累计对数和、累计对数概率及累计分数数量。"
    )
