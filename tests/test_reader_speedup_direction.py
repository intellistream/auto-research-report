from sage_vllm_daily.daily_report.observed_comparisons import repair_speedup_direction
from sage_vllm_daily.daily_report.reader import paragraph, reader_field_issue

_ENCODER = (
    "- **Faster than current main** (which includes #65084): 1.07x–1.13x geomean encoder latency "
    "on 6 models with real weights, 1.10x–1.21x on batches above 2560 tokens."
)
_ENCODER_DISPLAY = (
    "在六款真实权重模型上，编码器延迟相对包含共享捕获缓冲的当前主线提升约 1.07 至 1.13 倍，"
    "超过 2560 令牌的批次提升约 1.10 至 1.21 倍；默认上限下恰好 32 张图比精确匹配的图慢约 9%。"
)


def test_bound_encoder_range_is_speed_not_increased_duration():
    assert reader_field_issue("effects_and_limits", _ENCODER_DISPLAY, (_ENCODER,))
    fixed = paragraph(_ENCODER_DISPLAY, (_ENCODER,))
    assert "编码速度约为包含共享捕获缓冲的当前主线的 1.07 至 1.13 倍" in fixed
    assert "在超过 2560 令牌的批次中，加速比约为 1.10 至 1.21 倍" in fixed
    assert fixed.endswith("默认上限下恰好 32 张图比精确匹配的图慢约 9%。")
    assert reader_field_issue("effects_and_limits", fixed, (_ENCODER,))
    assert not reader_field_issue(
        "effects_and_limits",
        fixed,
        (
            _ENCODER,
            "Under the default cap, exactly 32 graphs are about 9% slower than an exact match.",
        ),
    )
    assert paragraph(fixed, (_ENCODER,)) == fixed


def test_ratio_repair_abstains_without_matched_direction_action_and_bound():
    for source in (
        _ENCODER.replace("Faster than", "Slower than"),
        _ENCODER.replace("encoder latency", "encoder throughput"),
        _ENCODER.replace("2560 tokens", "4096 tokens"),
        _ENCODER.replace("1.13x", "1.30x"),
    ):
        assert repair_speedup_direction(_ENCODER_DISPLAY, (source,)) == _ENCODER_DISPLAY

    different_bound = _ENCODER_DISPLAY.replace("超过", "不超过")
    assert repair_speedup_direction(different_bound, (_ENCODER,)) == different_bound
    different_action = _ENCODER_DISPLAY.replace("编码器延迟", "解码步延迟")
    assert repair_speedup_direction(different_action, (_ENCODER,)) == different_action


def test_exact_elapsed_drop_changes_only_its_direction_not_adjacent_throughput():
    sources = (
        "### Results\n"
        "Before the optimization, build_attn_metadata() took an average of 21.2 ms. "
        "At 4 concurrent requests, the average output token throughput was 75 tok/s.\n\n"
        "After the optimization, build_attn_metadata() takes an average of 9.8 ms, "
        "a performance improvement of about 53.8%. At 4 concurrent requests, "
        "the average output token throughput is 83.8 tok/s, an improvement of about 11.7%.",
    )
    effect = (
        "元数据构建平均耗时从 21.2 毫秒降到 9.8 毫秒，约提升 53.8%；"
        "输出吞吐从 75 词元/秒升到 83.8 词元/秒，约提升 11.7%。"
    )
    assert reader_field_issue("effects_and_limits", effect, sources)
    fixed = paragraph(effect, sources)
    assert fixed == effect.replace("约提升 53.8%", "降幅约 53.8%")
    assert not reader_field_issue("effects_and_limits", fixed, sources)

    wrong_percent = effect.replace("53.8%", "50.0%")
    assert repair_speedup_direction(wrong_percent, sources) == wrong_percent
    cross_measure = (
        sources[0].replace(
            "After the optimization, build_attn_metadata()",
            "After the optimization, another_step()",
        ),
    )
    assert repair_speedup_direction(effect, cross_measure) == effect


def test_real_regression_and_valid_ratios_are_not_reworded():
    cases = (
        (
            "解码每步比默认切分快 1.91–2.67 倍；端到端吞吐提升 7.8%，但首词元等待从 5.82 秒升至 9.69 秒。",
            "Decode attention: 1.91–2.67x faster. TPS/GPU increased by 7.8%; p90 TTFT rose from 5.82 s to 9.69 s.",
        ),
        (
            "单独计时中大批次快 3.1 倍和 2.5 倍，但少量长片段时反而变慢，端到端吞吐不变。",
            "The tower is faster on batches of many clips (3.1× and 2.5×), but slower on 4 long clips.",
        ),
        (
            "首字延迟降至原先的 0.86 倍，输出吞吐提升约 1.14 倍。",
            "The new path has 0.86x TTFT and 1.14x throughput.",
        ),
    )
    for text, raw in cases:
        assert paragraph(text, (raw,)) == text
        assert not reader_field_issue("effects_and_limits", text, (raw,))
