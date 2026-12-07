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


def test_graph_throughput_comparison_preserves_mtp_treatment_and_base_arm():
    source = "**Base graph → MTP graph**: C1 37.924→82.598 tok/s; C4 124.784→211.831 tok/s."
    assert unsupported(source, "MTP K=5配置下ACLGraph吞吐从37.924升至82.598 tok/s。") == [
        "effects_and_limits"
    ]
    assert (
        unsupported(
            source,
            "无MTP的Base graph对启用MTP graph，吞吐从37.924升至82.598 tok/s；不能单独归因于权重共享重构。",
        )
        == []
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
SOURCE_68440 = """That is 22% fewer KV blocks per request at 2.5k tokens, 13% at 32k and 3.2% at 262k (MTP 3; 20% / 9% / 1.7% without spec decode).
| | main | PR |
|---|---|---|
| DEP4: max concurrency at 262k / GSM8K | 18.08x / 0.9575 | 18.40x / 0.9591 |
| DEP4 + MTP 3: max concurrency / GSM8K | 14.75x¹ / 0.9659 | 15.22x / 0.9666 |
"""
SOURCE_67863 = """| | LBHNC (chosen by this PR) | LBNHC (forced) |
|---|---|---|
| TTFT p50, prompt 3.5k / 13k / 27k tokens (conc 1, 3 runs each) | 0.43 / 0.69 / 0.97 s | 0.51 / 0.98 s / **0 of 3 finished** |
| TTFT p50, prompt 53k / 105k / 211k tokens | 1.52 / 2.72 / 5.57 s | not run (sweep stops at the first failing length) |
| 32 requests of 27k tokens at conc 16 | 32/32, TTFT p50 7.2 s, 15 s wall | 5/32, TTFT p50 64 s, 371 s wall |
"""
SOURCE_68836 = """| full attention | 8,192 tokens, 7,360-token prefix | 0% (16 x 0) | 89.1% (16 x 7,296) |
| full attention | 100,000 tokens, 90,112-token prefix | 0% (16 x 0) | 90.0% (16 x 90,048) |
| **this PR** | full attention | **89.1%** (16 x 7,296) | **90.0%** (16 x 90,048) |
"""
SOURCE_68837 = """| base | 6 (2 prefixes x 3 Mamba groups) | 10.4% (2 x 82,944, 14 x 0) | 62.2% (12 x 82,944) |"""
SOURCE_69321 = """| inputs | PR / main | `num_warps=8` / main |
|---|---|---|
| bf16 with fp8 KV cache (28 shapes) | 1.30–6.92×, geomean 2.88× | 1.24–3.28×, geomean 1.96× |
"""
# Public author measurements, vllm-project/vllm-ascend#22045, fetched 2026-11-23.
SOURCE_22045 = """A3 Qwen/Qwen3.6-35B-A3B PD Disaggregation, Dflash, num_speculative_tokens=7:
Scenario | Configuration | Max Running Concurrency | Request Throughput | Throughput Gain | Average TTFT | TTFT Ratio | Output Throughput | Output Gain | Average TPOT | TPOT Ratio
-- | -- | -- | -- | -- | -- | -- | -- | -- | -- | -- |
20K/200 | Baseline | 9 | 0.556 req/s | 1.00× | 106420 ms | 1.00× | 111.28 tokens/s | 1.00× | 69.87 ms/token | 1.00× |
20K/200 | SSM | 29 | 0.916 req/s | 1.65× | 69410 ms | 0.65× | 183.21 tokens/s | 1.65× | 78.70 ms/token | 1.12× |

A5 950DT Qwen/Qwen3.6-35B-A3B 20K/200 PD Disaggregation, Dflash, num_speculative_tokens=7:
Configuration | max-num-seqs | Average TTFT | TTFT Ratio | Average TPOT | TPOT Ratio | Average E2E | E2E Ratio | Output Throughput | Output Gain |
-- | -- | -- | -- | -- | -- | -- | -- | -- | -- |
Baseline | 128 | 3.240 s | 1.00× | 53.5 ms/token | 1.00× | 13.893 s | 1.00× | 1185.37 tokens/s | 1.00× |
SSM | 128 | 3.748 s | 1.16× | 51.7 ms/token | 0.97× | 14.037 s | 1.01× | 1518.29 tokens/s | 1.28× |
"""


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
        ("Latency 18.36 s.", "平均时延为18.36秒。"),
        # Exact model strings captured by normalization-2-records.json.
        (
            SOURCE_68440,
            "2.5k/32k/262k令牌分别少22%/13%/3.2%；262k最大并发DEP4 18.08x→18.40x、MTP 3 14.75x→15.22x，GSM8K准确率基本不变。",
        ),
        (SOURCE_67863, "27k提示并发16时32/32完成、TTFT p50 7.2s对5/32和64s。"),
        (SOURCE_67863, "27k提示并发16时LBHNC完成32/32、TTFT p50 7.2s，LBNHC仅5/32、TTFT p50 64s。"),
        (SOURCE_67863, "LBHNC的TTFT为7.2秒，总耗时15秒；LBNHC完成请求的TTFT为64秒，总耗时371秒。"),
        (SOURCE_22115, "输出吞吐167.25对170.41 tokens/s，TPOT 13.9对14.1 ms。"),
        ("TTFT is 2502 ms.", "TTFT为2.50秒。"),
        (
            SOURCE_69321,
            "bf16配fp8 KV缓存时，本PR微基准为1.30–6.92倍，几何均值2.88倍；num_warps=8比较臂为1.24–3.28倍，几何均值1.96倍。",
        ),
        ("| workload | median TTFT |\n|---|---|\n| one | 1.14–1.16× |", "TTFT改善1.14–1.16倍。"),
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
        (SOURCE_67863, "TTFT为371秒。"),
        (SOURCE_68440, "并发倍率为0.9659倍。"),
        (SOURCE_22115, "输出吞吐为170.42 tokens/s。"),
        (SOURCE_22115, "输出吞吐为167.250 tokens/s。"),
        ("Throughput is 167.25 tokens/s.", "输出吞吐为167.2501 tokens/s。"),
        ("TTFT is 1.234 ms.", "TPOT为1.23 ms。"),
        ("TTFT is 0.0049 s.", "TTFT为0.00秒。"),
        ("TTFT is 0.2 s.", "TTFT为0秒。"),
        ("TTFT is 0.2 s.", "TTFT为0.0秒。"),
        ("5 passed in 18.36s", "平均时延为18.36秒。"),
        (SOURCE_69321, "本PR获得28倍加速。"),
        (SOURCE_69321, "本PR获得6.93倍加速。"),
        (SOURCE_69321, "输出吞吐提升1.24倍。"),
        (SOURCE_69321, "gfx1201为16GB显卡。"),
        (SOURCE_69321, "微基准工作集为256MiB。"),
        ("| inputs | PR |\n|---|---|\n| bf16 | 1.30–6.92, geomean 2.88 |", "加速为1.30倍。"),
        ("| inputs | PR |\n|---|---|\n| bf16 | 1.30–6.92×, geomean 2.88 |", "几何均值为2.88倍。"),
        ("Measured proportion is 10.123%.", "比例为10.12%。"),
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


@pytest.mark.parametrize(
    "effect",
    [
        "A3对照中平均TPOT由69.87 ms/token变为78.70 ms/token。",
        "A3对照中平均TPOT由69.87升至78.70毫秒。",
        "A5对照中平均TPOT为53.5对51.7 ms/token。",
        "A5对照中平均TPOT为0.0535对0.0517秒/token。",
    ],
)
def test_recoverssm_tpot_cells_preserve_the_per_output_token_unit(effect):
    assert unsupported(SOURCE_22045, effect) == []


@pytest.mark.parametrize(
    "effect",
    [
        "平均TTFT为69.87 ms。",
        "平均请求时延为78.70 ms。",
        "输出吞吐为69.87 tokens/s。",
        "平均TPOT为106420 ms/token。",
        "平均TPOT为111.28 ms/token。",
        "平均TPOT为13.893秒/token。",
    ],
)
def test_recoverssm_tpot_cannot_borrow_a_value_from_another_metric(effect):
    assert unsupported(SOURCE_22045, effect) == ["effects_and_limits"]


@pytest.mark.parametrize("label", ["TPOT", "Average TPOT", "TPOT (us/token)"])
def test_explicit_tpot_rows_and_columns_accept_microseconds_per_token(label):
    row = f"| Metric | Before | After |\n|---|---|---|\n| {label} | 70 us/token | 65 us/token |"
    column = f"| Workload | {label} | Latency (ms) |\n|---|---|---|\n| test | 70 us/token | 65 |"
    assert unsupported(row, "TPOT由0.07降至0.065毫秒/token。") == []
    assert unsupported(column, "TPOT为0.07毫秒/token。") == []
    assert unsupported(column, "TPOT为65毫秒/token。") == ["effects_and_limits"]


@pytest.mark.parametrize("label", ["Latency", "Throughput", "TTFT", "Unnamed"])
def test_time_per_token_without_an_explicit_tpot_label_cannot_support_tpot(label):
    source = f"| Metric | Value |\n|---|---|\n| {label} | 69.87 ms/token |"
    assert unsupported(source, "TPOT为69.87 ms/token。") == ["effects_and_limits"]
