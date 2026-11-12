import pytest

from sage_vllm_daily.daily_report.cache_benchmark_scope import cached_benchmark_scope
from sage_vllm_daily.daily_report.reader_delivery import review_passages

_SETUP = (
    "Each request has **4,000 cached input tokens and 6,000 newly computed tokens**. "
    "Both arms used the same input tokens and cache-hit counts."
)
_TABLE = "\n".join(
    (
        "| Metric | Baseline | Candidate | Change |",
        "| --- | ---: | ---: | ---: |",
        "| Mean request latency (ms) | 432.21 | 300.01 | -30.58% |",
        "| Input token throughput | 1000 tokens/s | 1100 tokens/s | +10% |",
        "| Output token throughput | 20 tokens/s | 21 tokens/s | +5% |",
    )
)
_NOTE = "Input throughput counts all input tokens, including cache hits."
_LATENCY = "请求延迟由约 0.432 秒降至约 0.300 秒"
_RATE = "输入吞吐提升 10%"


def _catalog(source):
    return review_passages({"body": source})[1]


def test_preserves_shared_cache_partition_and_the_scope_of_input_throughput():
    source = "\n\n".join((_SETUP, _TABLE, _NOTE))
    catalog = _catalog(source)
    issue = cached_benchmark_scope(f"{_LATENCY}，{_RATE}。", catalog)
    assert issue and "6,000 个新计算" in issue.note and "输入吞吐含缓存" in issue.note
    assert len(issue.citations) == 3
    assert all(source[c["start"] : c["end"]] == c["quote"] for c in issue.citations)
    assert not cached_benchmark_scope(
        f"每条输入 10000 个词元，仅新算 6000 个，{_LATENCY}，{_RATE}，输入吞吐计入缓存命中的词元。",
        catalog,
    )


@pytest.mark.parametrize(
    "display",
    (
        "每条只需 6000 个未命中词元，输入吞吐提升 10%，含缓存命中的词元。",
        f"每条命中缓存 4000 个词元，其余重算，{_LATENCY}。",
        "输出吞吐提升 5%。",
        "首词元等待变化不大，通信延迟由 0.432 秒降至 0.300 秒。",
    ),
)
def test_allows_explicit_partial_cache_and_unrelated_measures(display):
    assert not cached_benchmark_scope(display, _catalog("\n\n".join((_SETUP, _TABLE, _NOTE))))


def test_requires_the_right_throughput_metric_and_positive_cache_inclusion():
    catalog = _catalog("\n\n".join((_SETUP, _TABLE, _NOTE)))
    for phrase in ("输出吞吐提升 10%", "输入吞吐提升 10%，未计入缓存词元"):
        issue = cached_benchmark_scope(f"每请求只有 6,000 个词元需新算，{phrase}。", catalog)
        assert issue and "输入吞吐含缓存" in issue.note and "6,000" not in issue.note


def test_binds_direct_pairs_and_accepts_total_and_hit_as_an_exact_partition():
    catalog = _catalog("\n\n".join((_SETUP, _TABLE, _NOTE)))
    measures = "请求延迟 432 毫秒降至 300 毫秒，输入吞吐增 10%"
    issue = cached_benchmark_scope(measures, catalog)
    assert issue and "6,000 个新计算" in issue.note and "输入吞吐含缓存" in issue.note
    assert not cached_benchmark_scope(
        f"每请求 10000 输入词元（4000 命中缓存）：{measures}（含命中词元）。",
        catalog,
    )


def test_separate_or_ambiguous_benchmarks_do_not_inherit_a_cache_setup():
    assert not cached_benchmark_scope(
        _LATENCY, _catalog(f"{_SETUP}\n\n### Separate benchmark\n\n{_TABLE}")
    )
    assert not cached_benchmark_scope(
        _LATENCY, _catalog(f"{_SETUP}\n\n{_TABLE}\n\n### Separate\n\n{_TABLE}")
    )
    varying = _SETUP.replace(
        "Both arms used the same input tokens and cache-hit counts.",
        "The baseline used different cache-hit counts.",
    )
    assert not cached_benchmark_scope(_LATENCY, _catalog(f"{varying}\n\n{_TABLE}"))
    same_gain = _TABLE.replace("21 tokens/s | +5%", "22 tokens/s | +10%")
    assert not cached_benchmark_scope(_RATE, _catalog(f"{_SETUP}\n\n{same_gain}\n\n{_NOTE}"))
