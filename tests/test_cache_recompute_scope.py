from sage_vllm_daily.daily_report.cache_recompute_scope import partial_cache_recompute_conflict

_WAKE_SETUP = "Client: 16 concurrent completions (311,744 tokens queried in total), then wake-up."
_WAKE_TABLE = """| replay after wake-up | default | `clear_connector_cache=false` |
|---|---|---|
| external prefix-cache hits | **0** / 311,744 | **311,296** / 311,744 |
| p50 latency | 4.421 s | 0.490 s |
"""


def _locator(quote, start=0, source_id="body"):
    return {"source_id": source_id, "start": start, "end": start + len(quote), "quote": quote}


def test_wake_replay_limits_no_prefill_to_measured_cached_tokens():
    setup = _locator(_WAKE_SETUP, 1669)
    table = _locator(_WAKE_TABLE, 1943)
    catalog = {"p10": setup, "p11": table}
    fields = {
        "optimization": "休眠时可选择保留外部连接器缓存，唤醒后无需重新预填充。",
        "effects_and_limits": "外部前缀缓存命中词元数为默认清空后 0/311,744、选择保留后 311,296/311,744。",
    }
    issue = partial_cache_recompute_conflict(fields, catalog)
    assert issue.field == "optimization"
    assert "唤醒后无需重新预填充" in issue.display_quote
    assert (issue.hit_tokens, issue.total_tokens) == (311296, 311744)
    assert issue.citations == (setup, _locator(_WAKE_TABLE.rstrip(), 1943))
    assert "命中的部分可复用" in issue.note

    # Dropping the metric from a rewrite does not make the same named wake path complete.
    assert partial_cache_recompute_conflict({"optimization": fields["optimization"]}, catalog)

    for method in (
        "休眠时可保留外部缓存，唤醒后命中的词元无需重新预填充。",
        "保留外部缓存，唤醒后完整命中才无需重算。",
        "可保留外部缓存，唤醒后无需重算整段输入。",
        "唤醒后可复用命中的外部缓存，未命中的后缀仍需预填充。",
    ):
        assert not partial_cache_recompute_conflict({**fields, "optimization": method}, catalog)

    assert partial_cache_recompute_conflict(
        {
            **fields,
            "optimization": "保留外部缓存，唤醒后复用命中前缀，整个请求无需重新预填充。",
        },
        catalog,
    )


def test_paired_counts_and_explicit_newly_computed_tokens_are_distinct_sources():
    sources = {
        "p5": _locator(
            "Both arms recorded exactly 674,816 / 803,206 local prefix-cache hit tokens (84.02%).",
            500,
        ),
        "p9": _locator(
            "Each request has **117,504 cached input tokens and 13,568 newly computed tokens**.",
            600,
            "comment",
        ),
    }
    warm = {"effects_and_limits": "这组前缀缓存命中 674,816/803,206 个词元，因此不再预填充。"}
    cold = {"effects_and_limits": "每个请求缓存命中 117,504/131,072 个输入词元，因此不用重算。"}
    for fields, wanted, locator in ((warm, (674816, 803206), "p5"), (cold, (117504, 131072), "p9")):
        issue = partial_cache_recompute_conflict(fields, sources)
        assert issue.field == "effects_and_limits"
        assert (issue.hit_tokens, issue.total_tokens) == wanted
        assert issue.citations[0]["source_id"] == sources[locator]["source_id"]

    assert not partial_cache_recompute_conflict(
        {
            **warm,
            "optimization": "另一个未测路径不再预填充。",
            "effects_and_limits": "这组前缀缓存命中 674,816/803,206 个词元。",
        },
        sources,
    )


def test_abstains_for_complete_after_hit_unmeasured_suffix_and_other_metrics():
    fields = {
        "optimization": "保留外部缓存，唤醒后不再预填充。",
        "effects_and_limits": "本组缓存命中 311,296/311,744 个词元。",
    }
    setup = _locator(_WAKE_SETUP, 1669)
    for text in (
        _WAKE_TABLE.replace("**311,296**", "**311,744**"),
        _WAKE_TABLE.replace("external prefix-cache hits", "completed requests"),
        _WAKE_TABLE.replace("**311,296** / 311,744", "**311,296** tokens"),
        _WAKE_TABLE.replace("**311,296** / 311,744", "**311,296** / 319,744"),
        _WAKE_TABLE.replace("`clear_connector_cache=false`", "unrelated workload"),
    ):
        assert not partial_cache_recompute_conflict(
            fields, {"p1": setup, "p2": _locator(text, 1943)}
        )

    # Counts with an unknown total and a separately full cached prefix cannot disprove a suffix claim.
    no_total = {
        "p1": _locator(
            "| second request | before | after |\n|---|---|---|\n| CPU cache hit tokens | 0 | 576 |"
        )
    }
    assert not partial_cache_recompute_conflict(fields, no_total)
    assert not partial_cache_recompute_conflict(
        fields,
        {
            "p1": _locator("Both arms recorded exactly 576 / 576 local prefix-cache hit tokens."),
        },
    )
    assert not partial_cache_recompute_conflict(
        fields,
        {
            "p1": _locator(_WAKE_SETUP, 1669, "another_source"),
            "p2": _locator(_WAKE_TABLE, 1943),
        },
    )
    assert not partial_cache_recompute_conflict(
        {
            "optimization": "当前无法保留外部缓存，唤醒后无需重新预填充。",
        },
        {"p1": setup, "p2": _locator(_WAKE_TABLE, 1943)},
    )


def test_selects_the_named_current_arm_and_requires_same_displayed_trial():
    source = {
        "p3": _locator(
            "| workload | after | before |\n|---|---|---|\n"
            "| Prefix-cache hit tokens | 81 / 100 | 5 / 100 |",
            200,
        )
    }
    assert partial_cache_recompute_conflict(
        {
            "effects_and_limits": "前缀缓存实测命中 81/100，所有输入无需重算。",
        },
        source,
    )
    assert not partial_cache_recompute_conflict(
        {
            "effects_and_limits": "前缀缓存实测命中 5/100，无需重算。",
        },
        source,
    )
    assert not partial_cache_recompute_conflict(
        {
            "optimization": "图缓存可复用，切换计算内核后不用重算。",
            "effects_and_limits": "前缀缓存实测命中 81/100。",
        },
        source,
    )
