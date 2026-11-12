from sage_vllm_daily.daily_report.benchmark_scope import missing_elapsed_output_scope
from sage_vllm_daily.daily_report.reader import reader_field_issue
from sage_vllm_daily.daily_report.runtime_settings import retained_cache_weight_scope


def test_fixture_only_loading_result_needs_its_weight_scope():
    from sage_vllm_daily.daily_report.reader_delivery import _runtime_scope_issues

    trial = {"quote": "| A two-layer model (dummy weights) | Startup error | loads and generates |"}
    source = {
        "quote": "With public checkpoints the separate production model loaded and generated."
    }
    result = "所测两层模型现在可加载并生成。"
    assert _runtime_scope_issues(result, [trial])
    assert not _runtime_scope_issues("使用替代权重时，" + result, [trial])
    assert not _runtime_scope_issues(result, [trial, source])
    assert not _runtime_scope_issues("加载时先检查层数。", [trial])


def test_elapsed_comparison_keeps_changed_generated_workload():
    source = (
        "| variant | model | output tokens | latency (ms) |\n"
        "| --- | --- | --- | --- |\n"
        "| before | A | 6095 | 6600 |\n"
        "| after | A | 1117 | 1700 |\n"
        "| before | B | 1117 | 3600 |\n"
        "| after | B | 1117 | 2000 |"
    )
    citations = [{"source_id": "table", "quote": source, "start": 20, "end": 20 + len(source)}]
    draft = "端到端延迟由6.6秒降至1.7秒。"
    note, citation = missing_elapsed_output_scope(draft, citations)
    assert "6,095" in note and "1,117" in note
    assert citation == citations[0]
    assert (
        missing_elapsed_output_scope(draft + "这组对照输出长度由6095词元缩至1117词元。", citations)
        is None
    )
    assert missing_elapsed_output_scope(
        draft + "这组对照输出长度由1117词元增至6095词元。", citations
    )
    assert missing_elapsed_output_scope("另一模型延迟由3.6秒降至2.0秒。", citations) is None
    assert (
        missing_elapsed_output_scope(
            draft, [{**citations[0], "quote": source.replace("latency (ms)", "TTFT (ms)")}]
        )
        is None
    )


def test_title_keeps_request_oom_distinct_from_startup_profiling():
    title = "预留编码器显存以修复启动显存溢出"
    source = (
        "Startup profiling used a small dummy. A long video then runs the encoder out of memory."
    )
    assert reader_field_issue("title_zh", title, (source,))
    assert reader_field_issue("title_zh", "预留编码器显存以避免处理长视频时溢出", (source,)) is None
    startup = "Startup profiling used a small dummy. Warmup failed with OOM during startup."
    assert reader_field_issue("title_zh", title, (startup,)) is None
    assert reader_field_issue("title_zh", title, (source, startup)) is None


def test_retained_cache_brief_carries_confirmed_weight_validity():
    fields = {
        "title_zh": "休眠时可选保留外部缓存",
        "problem": "默认清空后需要重算。",
        "optimization": "新增开关允许保留外部缓存。",
        "effects_and_limits": "唤醒后缓存命中恢复。",
    }
    source = "Block hashes do not cover the\nweights. Explicitly keep the external cache with the same weights on wake-up."
    scope = retained_cache_weight_scope(fields, {"body": source})
    assert scope.condition == "权重未更换时可显式选择保留缓存"
    assert scope.citation["quote"] == source[: scope.citation["end"]]
    assert not scope.is_stated(fields)
    assert scope.is_stated({**fields, "optimization": "模型权重不变时可主动保留该缓存。"})
    salted = {**fields, "optimization": "按权重版本隔离缓存后再主动保留。"}
    assert not scope.is_stated(salted)
    reload = "Non-parameter buffers remain allocated across sleep; updated weights are loaded on wake-up."
    assert retained_cache_weight_scope(fields, {"body": reload}) is None
    versioned = (
        "Block hashes do not cover the weights. If the weights may change before wake-up, "
        "keep the default, or give requests a `cache_salt` per weight version."
    )
    scope = retained_cache_weight_scope(fields, {"body": source, "docs": versioned})
    assert scope.citation["source_id"] == "docs"
    assert scope.is_stated(salted)
