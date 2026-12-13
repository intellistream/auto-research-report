import pytest

from sage_vllm_daily.daily_report.reader import paragraph, reader_field_issue


def test_paper_table_labels_keep_source_metric_and_baseline_names():
    sources = (
        "Table 2\nTable 2: Audio quality\n | FADclap ↓ | ViSQOL ↑\n"
        "Musika | 0.103 | 3.80\nLatMusic | 0.050 | 3.95\nMusic2Latent | 0.036 | 3.84",
    )
    draft = (
        "音频分布距离 FADclap 越低越好，Music2Latent 为 0.036，Musika 为 0.103，LatMusic 为 0.050。"
    )
    assert reader_field_issue("effects_and_limits", draft, sources) is None
    assert reader_field_issue("effects_and_limits", draft.replace("FADclap", "FakeScore"), sources)


def test_paper_table_preserves_exact_accented_baseline_identifiers():
    sources = (
        "Table 2\nTable 2: Audio quality\n | FAD ↓\nMusic2Latent | 1.176\nMoûsai_v2 | 4.687",
    )
    draft = "在同压缩率下，Music2Latent 的音质指标 FAD 为 1.176，低于 Moûsai_v2 的 4.687。"
    assert reader_field_issue("effects_and_limits", draft, sources) is None
    assert reader_field_issue(
        "effects_and_limits", draft.replace("Moûsai_v2", "Moûsai_v9"), sources
    )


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


def test_serving_latency_terms_are_translated_without_changing_the_readings():
    draft = "TTFT 不超过 30 秒、TBT 不超过 0.1 秒/Token时满足 SLO。"
    assert paragraph(draft) == (
        "首词元等待时间不超过 30 秒、每个输出词元间隔不超过 0.1 秒/词元时满足时延目标。"
    )
    assert paragraph("SLOPE 和 TBTree 并非这两个时延术语。") == (
        "SLOPE 和 TBTree 并非这两个时延术语。"
    )
    assert paragraph("保留目录 cache/Token 和 Tokenizer 名称。") == (
        "保留目录 cache/Token 和 Tokenizer 名称。"
    )


@pytest.mark.parametrize("layout", ["3P1D", "3P+1D", "3P + 1D"])
def test_named_prefill_decode_counts_remain_two_instance_pools(layout):
    assert paragraph(f"Mooncake-[{layout}] 分别部署两个阶段。") == (
        "Mooncake（3 个预填充实例配 1 个解码实例） 分别部署两个阶段。"
    )
    assert paragraph(f"采用 {layout} 部署。") == "采用 3 个预填充实例配 1 个解码实例部署。"


def test_vllm_m_instance_label_requires_source_proof_of_instances_and_coupling():
    sources = (
        "We use 12 instances of vLLM, referred to as vLLM-[12M], to replay real request traces.",
        "vLLM's design couples the prefill and decoding stages of inference requests.",
    )
    draft = "Mooncake-[6P+6D] 与 vLLM-[12M] 比较。"
    expected = "Mooncake（6 个预填充实例配 6 个解码实例） 与 12 个未拆分的 vLLM 实例比较。"
    assert paragraph(draft, sources) == expected
    assert reader_field_issue("effects_and_limits", expected, sources)
    assert (
        reader_field_issue(
            "effects_and_limits",
            expected,
            sources + ("Mooncake uses 6 prefill instances and 6 decode instances.",),
        )
        is None
    )


@pytest.mark.parametrize(
    "sources",
    [
        (),
        ("The vLLM-[12M] label is a configuration identifier.",),
        ("We use 12 instances of vLLM, referred to as vLLM-[12M].",),
        ("vLLM's design couples the prefill and decoding stages.",),
        (
            "We use 12 instances of vLLM, referred to as vLLM-[12M].",
            "vLLM no longer couples the prefill and decoding stages.",
        ),
    ],
)
def test_vllm_layout_label_is_retained_when_its_meaning_is_not_established(sources):
    draft = "对照采用 vLLM-[12M] 配置。"
    assert paragraph(draft, sources) == draft


def test_instance_translation_does_not_reinterpret_other_m_units_or_model_names():
    source = (
        "We use 12 instances of vLLM, referred to as vLLM-[12M]. "
        "vLLM's design couples the prefill and decoding stages."
    )
    draft = "Other-[12M]、模型 Model-12M、12M 参数和 12MB 缓存保持不变。"
    assert paragraph(draft, (source,)) == draft
    assert paragraph("保留 Mooncake-[H100] 和 3P×1D 两个原始标签。", (source,)) == (
        "保留 Mooncake-[H100] 和 3P×1D 两个原始标签。"
    )


@pytest.mark.parametrize(
    "draft",
    [
        "Radeon 8060S",
        "8060S",
        "Radeon8060S",
        "Radeon 8060 S",
        "RTX 6000 Ada、MI350X 和 A100",
        "电导为 12 S。",
        "电导率为 12 S/m。",
    ],
)
def test_uppercase_s_in_models_and_si_symbols_is_not_seconds(draft):
    assert paragraph(draft) == draft


@pytest.mark.parametrize(
    ("draft", "expected"),
    [
        ("8060s", "8060秒"),
        ("8060 s", "8060秒"),
        ("8060\ts", "8060秒"),
        ("8,060s", "8,060秒"),
        ("1.25 s", "1.25秒"),
        ("8060ms", "8060毫秒"),
        ("8060 ms", "8060毫秒"),
        ("1 ns", "1纳秒"),
        ("2 us", "2微秒"),
        ("3 µs", "3微秒"),
        ("4 μs", "4微秒"),
        ("8060s/model", "8060s/model"),
        ("8060s-model", "8060s-model"),
        ("x8060s", "x8060s"),
        ("8060s2", "8060s2"),
    ],
)
def test_lowercase_time_readings_keep_existing_units_and_token_boundaries(draft, expected):
    assert paragraph(draft) == expected


def test_model_suffix_and_time_unit_remain_distinct_through_repeated_reader_formatting():
    sources = ("A Radeon 8060S is used; the measured latency is 1.25 ms.",)
    draft = "Radeon 8060S 的耗时为 1.25 ms，另一次耗时为 8060s。"
    expected = "Radeon 8060S 的耗时为 1.25毫秒，另一次耗时为 8060秒。"
    assert paragraph(draft, sources) == expected
    assert paragraph(expected, sources) == expected
