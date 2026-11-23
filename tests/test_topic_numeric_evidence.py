"""Source-bound numeric regressions, including the two reported live PRs."""

import pytest

from sage_vllm_daily.topics.verification import unsupported_numeric_fields


def unsupported(source, effect):
    return unsupported_numeric_fields(
        {
            "problem": "作者说明了适配需求。",
            "optimization": "调整对应路径。",
            "effects_and_limits": effect,
        },
        {"summary": source},
    )


# Verbatim measurement excerpts from job 670015fd-c5bc-4b36-9ee6-365171e60f23.
# The headers can be missing because pr_excerpt retains selected result rows.
SOURCE_66027 = """Prefill, TTFT (s) of a single needle-in-a-haystack request, median of 3 seeds:
| Input (tokens) | ShardQ on | ShardQ off | Change |
|---|---|---|---|
| 6.7k | 0.36 | 0.44 | −18% |
| 26.6k | 1.22 | 1.66 | −27% |
| 108k | 4.99 | 6.85 | −27% |
[…]
| Output tok/s | 373.4 | 340.6 |
| Mean TTFT (ms) | 1850 | 2502 |
| Mean TPOT (ms) | 17.8 | 18.6 |
"""
SOURCE_22115 = """| GPQA acceptance fraction | 43.7513% | 44.6818% |
[…]
| Performance acceptance fraction | 69.6814% | 68.1218% |
| Output throughput (tokens/s) | 167.2521 | 170.4117 |
| Mean TTFT (ms) | 8677.5 | 8446.2 |
| Mean TPOT (ms) | 13.9 | 14.1 |
| Mean request latency (ms) | 22921.1 | 22884.6 |
"""
SOURCE_68440 = """That is 22% fewer KV blocks per request at 2.5k tokens, 13% at 32k and 3.2% at 262k (MTP 3; 20% / 9% / 1.7% without spec decode)."""
SOURCE_67863 = """| | LBHNC (chosen by this PR) | LBNHC (forced) |
|---|---|---|
| TTFT p50, prompt 3.5k / 13k / 27k tokens (conc 1, 3 runs each) | 0.43 / 0.69 / 0.97 s | 0.51 / 0.98 s / **0 of 3 finished** |
| TTFT p50, prompt 53k / 105k / 211k tokens | 1.52 / 2.72 / 5.57 s | not run (sweep stops at the first failing length) |
"""
SOURCE_68836 = """| full attention | 8,192 tokens, 7,360-token prefix | 0% (16 x 0) | 89.1% (16 x 7,296) |
| full attention | 100,000 tokens, 90,112-token prefix | 0% (16 x 0) | 90.0% (16 x 90,048) |
| **this PR** | full attention | **89.1%** (16 x 7,296) | **90.0%** (16 x 90,048) |
"""
SOURCE_68837 = """| base | 6 (2 prefixes x 3 Mamba groups) | 10.4% (2 x 82,944, 14 x 0) | 62.2% (12 x 82,944) |"""


@pytest.mark.parametrize(
    "source,effect",
    [
        (
            SOURCE_66027,
            "作者报告吞吐从340.6升至373.4 tok/s，TTFT从2502降至1850 ms；TPOT从18.6降至17.8 ms。",
        ),
        (SOURCE_66027, "单请求TTFT从1.66秒降至1.22秒，降低27%；结论限于作者的测试。"),
        (SOURCE_66027, "TTFT由2.502秒降至1.850秒。"),
        (
            SOURCE_22115,
            "吞吐从167.2521升至170.4117 tok/s；TTFT从8677.5降至8446.2 ms，TPOT从13.9升至14.1 ms。",
        ),
        (SOURCE_22115, "平均请求时延从22.9211秒降至22.8846秒。"),
        (
            "| Workload | Latency (ms) | Memory (GB) |\n|---|---|---|\n| a | 10 | 2 |",
            "时延为0.01秒，显存为2000 MB。",
        ),
        (
            "| Metric | Before | After |\n|---|---|---|\n| TPOT (ms) | 34.91 | 32.66 |",
            "TPOT从34.91降至32.66 ms。",
        ),
        ("Latency from 12 to 10 ms.", "时延从12到10毫秒。"),
        ("Latency is 1,850 ms; throughput is 373.4 tok/s.", "时延为1,850毫秒；吞吐为373.4 tok/s。"),
        ("Memory: 1 GiB.", "显存为1024 MiB。"),
        (
            SOURCE_68440,
            "作者报告MTP 3下KV块数分别减少22%、13%和3.2%；无投机解码时分别减少20%、9%和1.7%。",
        ),
        (
            SOURCE_67863,
            "作者报告TTFT中位数为0.43秒、0.69秒和0.97秒，长请求为1.52秒、2.72秒和5.57秒。",
        ),
        (SOURCE_67863, "LBNHC完成的两个测点TTFT为0.51秒和0.98秒。"),
        (SOURCE_68836, "CPU命中比例为89.1%和90.0%，结论限于作者的CPU调度器级复现。"),
        (SOURCE_68837, "基线复现列出了10.4%和62.2%的命中比例；摘录未保留完整比较列名。"),
        ("Without prefix caching, measured TTFT was 10 ms.", "TTFT为10 ms。"),
    ],
)
def test_supported_measurements_keep_their_metric_and_explicit_unit(source, effect):
    assert unsupported(source, effect) == []


@pytest.mark.parametrize(
    "source,effect",
    [
        (SOURCE_66027, "TPOT为1850 ms。"),
        (SOURCE_22115, "TTFT为14.1 ms。"),
        (SOURCE_22115, "吞吐提升68.1218%。"),
        (SOURCE_66027, "TTFT增加27%。"),
        (SOURCE_66027, "TTFT为108秒。"),
        ("| Input (tokens) | ShardQ on |\n|---|---|\n| 512 | 10 |", "时延为512 ms。"),
        ("| Latency (ms) | Memory (GB) |\n|---|---|\n| 10 | 2 |", "时延为2 ms。"),
        ("Batch size 12; latency 10 ms.", "时延从12到10 ms。"),
        ("Benchmark not supplied. ```diff\n+ latency = 10 ms\n```", "时延为10 ms。"),
        ("Benchmark not supplied. ```patch + latency = 10 ms", "时延为10 ms。"),
        ("Latency 10 ms was not measured.", "时延为10 ms。"),
        ("PR #10, updated on 2026-11-22.", "时延为10 ms。"),
        ("Latency 10 ms.", "时延为20 ms。"),
        ("Latency 1 ms.", "时延为1秒。"),
        (SOURCE_67863, "未完成的LBNHC请求TTFT为0秒。"),
        (SOURCE_68836, "取得16倍加速。"),
        (SOURCE_68837, "取得12倍加速。"),
        (SOURCE_68836, "TTFT减少89.1%。"),
        (SOURCE_68837, "吞吐提升62.2%。"),
        ("| TTFT (s) |\n|---|\n| 0 (not measured) |", "TTFT为0秒。"),
        ("Without latency measurements, 10 ms is an estimate.", "时延为10 ms。"),
    ],
)
def test_unbound_or_wrong_metric_numbers_still_fail(source, effect):
    assert unsupported(source, effect) == ["effects_and_limits"]


def test_measurements_cannot_borrow_another_pr_or_its_title():
    first = {"summary": "No performance measurements.", "title": "Latency 10 ms"}
    second = {"summary": "Latency 10 ms."}
    prose = {
        "problem": "适配需求。",
        "optimization": "调整路径。",
        "effects_and_limits": "时延为10 ms。",
    }
    assert unsupported_numeric_fields(prose, first) == ["effects_and_limits"]
    assert unsupported_numeric_fields(prose, second) == []
