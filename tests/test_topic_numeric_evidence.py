"""Source-bound numeric regressions, including the two reported live PRs."""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from sage_vllm_daily.review import rules
from sage_vllm_daily.topics import numeric_evidence as numeric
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


# Frozen R5 measurement excerpts: the unit tests remain available without outputs/.
SOURCE_21624 = """| Target module | Size 1 (GiB/NPU) | Size 8 (GiB/NPU) | Saved (GiB/NPU) |
| --- | ---: | ---: | ---: |
| **Total** | 64.862 | 8.108 | 56.754 |

DP0 graph ITL is the mean interval between main-model graph replays in a separate 2 s capture at full concurrency.
| Configuration | Total concurrency | Concurrent requests per D NPU | Mean TPOT (ms/token) | Steady output (tokens/s) | DP0 graph ITL (ms) | MoE Combine P95 (µs) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| DP8 TP8 DCP8 | 512 | 8 | 41.83 | 11,262 | 111.38 | 67.7 |
"""
SOURCE_20311 = """Each cell is `TTFT improvement / TPOT improvement / output-throughput improvement`; lower TTFT/TPOT and higher throughput are positive, while a negative percentage indicates a regression.
| Strategy | 8K→3 | 16K→1K | 131K→1K |
|---|---:|---:|---:|
| SP only | +25.48% / +10.60% / +28.79% | +20.56% / +18.75% / +35.23% | +13.53% / +7.72% / +15.66% |
| PP only | -25.17% / -154.09% / -19.05% | +15.92% / -33.73% / -19.98% | +38.52% / -58.17% / +2.67% |
| PP + SP | -0.43% / -17.06% / -1.77% | +30.87% / -7.43% / +9.06% | +44.98% / -22.98% / +18.79% |
"""
SOURCE_20485 = """| Scenario | Configuration | Max Running Concurrency | Request Throughput | Throughput Gain | Average TTFT | TTFT Ratio | Prefill Throughput | Prefill Gain | Output Throughput | Output Gain | Average TPOT | TPOT Ratio |
| :------: | :-----------: | :---------------------: | :----------------: | :-------------: | :----------: | :--------: | :----------------: | :----------: | :---------------: | :---------: | :----------: | :--------: |
| 1K/1K | Baseline | 12 | 0.393 req/s | 1.00× | 136530 ms | 1.00× | 7.39 tokens/s | 1.00× | 393.11 tokens/s | 1.00× | 28.83 ms/token | 1.00× |
| 1K/1K | SSM | 61 | 0.837 req/s | 2.13× | 46080 ms | 0.34× | 21.91 tokens/s | 2.96× | 836.75 tokens/s | 2.13× | 59.87 ms/token | 2.08× |
| 20K/200 | Baseline | 9 | 0.556 req/s | 1.00× | 106420 ms | 1.00× | 188.03 tokens/s | 1.00× | 111.28 tokens/s | 1.00× | 69.87 ms/token | 1.00× |
| 20K/200 | SSM | 29 | 0.916 req/s | 1.65× | 59410 ms | 0.56× | 336.81 tokens/s | 1.79× | 183.21 tokens/s | 1.65× | 122.70 ms/token | 1.76× |
| 50K/400 | Baseline | 6 | 0.205 req/s | 1.00× | 286330 ms | 1.00× | 174.66 tokens/s | 1.00× | 82.12 tokens/s | 1.00× | 71.76 ms/token | 1.00× |
| 50K/400 | SSM | 19 | 0.310 req/s | 1.51× | 189360 ms | 0.66× | 264.10 tokens/s | 1.51× | 123.93 tokens/s | 1.51× | 101.44 ms/token | 1.41× |
"""
ROUND6_SOURCES = {
    "pr-vllm-ascend-21624": SOURCE_21624,
    "pr-vllm-ascend-20311": SOURCE_20311,
    "pr-vllm-ascend-20485": SOURCE_20485,
}
ROUND6_CLAIMS = [
    (source_id, claim, supported)
    for source_id, cases in {
        "pr-vllm-ascend-21624": [
            ("TPOT 41.83 ms，11,262 tokens/s", True),
            ("TPOT 41.83 ms,11,262 tokens/s", True),
            ("显存占用为 64.86 GiB、8.11 GiB、56.75 GiB。", True),
            ("显存占用为 64.9 GiB、8.1 GiB、56.8 GiB。", True),
            ("独立 2 秒捕获。", True),
            ("显存占用为 64.85 GiB。", False),
            ("显存占用为 65 GiB。", False),
            ("TPOT 为 2 秒。", False),
            ("TPOT 为 11,262 ms。", False),
            ("输出吞吐为 41.83 tokens/s。", False),
        ],
        "pr-vllm-ascend-20311": [
            ("TTFT 降低 +25.48%", True),
            ("TTFT 减少 +20.56%", True),
            ("TTFT 缩短 +13.53%", True),
            ("TTFT 下降 +25.48%", True),
            ("TTFT 降低 -25.48%", True),
            ("TTFT 改善 +25.48%", True),
            ("TTFT -25.48%", True),
            ("TPOT 退化 -22.98%", True),
            ("TPOT 恶化 -22.98%", True),
            ("TTFT 退化 -25.17%", True),
            ("TTFT 改善 -25.17%", True),
            ("吞吐降低 -19.05%", True),
            ("吞吐下降 -19.05%", True),
            ("吞吐退化 -19.05%", True),
            ("TTFT +25.48%", False),
            ("TTFT 上升 +25.48%", False),
            ("TTFT 增加 +25.48%", False),
            ("TPOT 降低 22.98%", False),
            ("吞吐提升 +19.05%", False),
        ],
        "pr-vllm-ascend-20485": [
            ("prefill 吞吐提升 2.96×", True),
            ("prefill 吞吐提升 1.79×", True),
            ("输出吞吐提升 2.13×", True),
            ("输出吞吐提升 1.65×", True),
            ("吞吐为基线的 1.51×", True),
            ("TTFT 为基线的 0.34×、0.56×、0.66×", True),
            ("TPOT 为基线的 2.08×、1.76×、1.41×", True),
            ("吞吐为基线的 0.56×", False),
            ("TTFT 为基线的 2.96×", False),
        ],
    }.items()
    for claim, supported in cases
]


@pytest.mark.parametrize("source_id,claim,supported", ROUND6_CLAIMS)
def test_round6_measurement_claims(source_id, claim, supported):
    assert unsupported(ROUND6_SOURCES[source_id], claim) == (
        [] if supported else ["effects_and_limits"]
    )


@pytest.mark.parametrize("separator", [",", "，"])
def test_adjacent_tpot_and_rate_bind_independently(separator):
    text = f"TPOT 41.83 ms{separator}11,262 tokens/s"
    facts = [numeric._fact(number, text) for number in numeric._numbers(text)]
    assert [(fact.number.value, fact.number.unit, fact.metric) for fact in facts] == [
        (Decimal("41.83"), "ms/token", "tpot"),
        (Decimal("11262"), "tok/s", "throughput"),
    ]


@pytest.mark.parametrize(
    "unit,normalized",
    [
        (unit, "tok/s")
        for unit in (
            "tokens/s",
            "token/s",
            "tok/s",
            "toks/s",
            "tokens/s/GPU",
            "tok/s/user",
            "词元/秒",
            "令牌/秒",
        )
    ]
    + [(unit, "req/s") for unit in ("requests/s", "req/s", "qps", "rps", "请求/秒")],
)
def test_rate_units_override_conflicting_timing_labels(unit, normalized):
    assert rules._unit_name(unit) == normalized
    text = f"TPOT 11,262 {unit}"
    (number,) = numeric._numbers(text)
    assert number.unit == normalized
    assert numeric._metric_at(text, number) == "throughput"
    for metric in (None, "tpot", "ttft", "latency"):
        assert numeric._fact(number, text, metric).metric == "throughput"


@pytest.mark.parametrize("metric", ["TTFT", "TPOT", "latency", "memory", "throughput"])
@pytest.mark.parametrize("unit", ["%", "pp"])
@pytest.mark.parametrize("sign", ["+", "-"])
def test_signed_magnitudes_distinguish_literal_change_improvement_and_regression(
    metric, unit, sign
):
    lower_is_better = metric != "throughput"
    for verb, direction in (
        ("", 1 if sign == "+" else -1),
        ("improvement", (-1 if lower_is_better else 1) * (1 if sign == "+" else -1)),
        ("降低", -1),
        ("减少", -1),
        ("缩短", -1),
        ("下降", -1),
        ("decreased", -1),
        ("reduced", -1),
        ("退化", 1 if lower_is_better else -1),
        ("恶化", 1 if lower_is_better else -1),
        ("regressed", 1 if lower_is_better else -1),
        ("worsened", 1 if lower_is_better else -1),
    ):
        text = f"{metric} {verb} {sign}25.48{unit}"
        (number,) = numeric._numbers(text)
        assert numeric._fact(number, text).direction == direction, text


@pytest.mark.parametrize(
    "word", ["capture", "profiling", "window", "duration", "warmup", "捕获", "采集", "窗口", "时长"]
)
@pytest.mark.parametrize("unit", ["s", "ms"])
def test_capture_duration_never_becomes_a_tpot_measurement(word, unit):
    text = f"DP0 graph ITL is measured in a separate 2 {unit} {word} at full concurrency"
    (number,) = numeric._numbers(text)
    assert numeric._metric_at(text, number) is None
    for metric in (None, "tpot"):
        fact = numeric._fact(number, text, metric)
        assert fact.metric is None and fact.number.unit == unit


@pytest.mark.parametrize("separator", [";", "。", ".", "\n"])
def test_round8_contrast_inheritance_never_crosses_a_sentence(separator):
    text = f"Throughput +9.9%{separator} whereas GPU shows -4.1%"
    assert numeric._metric_at(text, numeric._numbers(text)[-1]) is None


def test_memory_size_table_labels_all_total_values():
    facts = list(numeric._excerpt_table_facts(SOURCE_21624))
    assert [(f.number.value, f.metric) for f in facts if f.number.unit == "gib"] == [
        (Decimal("64.862"), "memory"),
        (Decimal("8.108"), "memory"),
        (Decimal("56.754"), "memory"),
    ]


@pytest.mark.parametrize(
    "label",
    [
        "Size 1",
        "Size8",
        "Saved",
        "Total",
        "Peak",
        "Host",
        "Footprint",
        "Weight savings",
        "总计",
        "节省",
        "峰值",
        "占用",
    ],
)
@pytest.mark.parametrize("layout", ["column", "row", "literal"])
def test_memory_size_markers_require_byte_units(label, layout):
    for unit in ("GiB", "GB", "MiB", "MB", "KiB", "KB", "TiB", "TB", "ms", "GB/s"):
        if layout == "column":
            source = f"| Module | {label} ({unit}) |\n|---|---|\n| test | 8.108 |"
        elif layout == "row":
            source = f"| Item | Value |\n|---|---|\n| {label} ({unit}) | 8.108 |"
        else:
            source = f"| Item | Value |\n|---|---|\n| {label} | 8.108 {unit} |"
        facts = list(numeric._excerpt_table_facts(source))
        if unit in {"ms", "GB/s"}:
            assert all(f.metric != "memory" for f in facts)
        else:
            assert len(facts) == 1 and facts[0].metric == "memory"


@pytest.mark.parametrize("prefix", ["Prefill", "Output", "Decode"])
@pytest.mark.parametrize("relative", ["Gain", "Speedup", "Ratio", "Improvement", "Change", "Delta"])
def test_relative_column_inherits_its_group_without_borrowing_units(prefix, relative):
    source = (
        f"| Workload | {prefix} Throughput | TTFT | {prefix} {relative} |\n"
        "|---|---|---|---|\n| test | 100 tokens/s | 5 ms | 2.96× |"
    )
    facts = list(numeric._excerpt_table_facts(source))
    ratio = next(f for f in facts if f.number.unit == "x")
    assert ratio.metric == "throughput"
    assert ratio.direction == (1 if relative in {"Gain", "Speedup", "Improvement"} else 0)
    assert unsupported(source, "吞吐为 2.96×") == []
    assert unsupported(source, "TTFT 为 2.96×") == ["effects_and_limits"]
    # A bare relative heading inherits only the immediately preceding metric.
    bare = source.replace(f"{prefix} {relative}", relative)
    assert unsupported(bare, "TTFT 为 2.96×") == []
    assert unsupported(bare, "吞吐为 2.96×") == ["effects_and_limits"]
    untyped = source.replace("2.96×", "2.96")
    assert unsupported(untyped, "吞吐为 2.96 tokens/s") == ["effects_and_limits"]


def test_real_prefill_and_output_gain_columns_keep_their_directions():
    facts = list(numeric._excerpt_table_facts(SOURCE_20485))
    gains = [f for f in facts if f.number.unit == "x" and f.direction == 1]
    assert {f.number.value for f in gains if f.metric == "throughput"} == {
        Decimal(value) for value in ("1.00", "2.96", "1.79", "1.51", "2.13", "1.65")
    }
    for metric, values in (("ttft", ("0.34", "0.56", "0.66")), ("tpot", ("2.08", "1.76", "1.41"))):
        assert {Decimal(v) for v in values} <= {
            f.number.value for f in facts if f.metric == metric and f.number.unit == "x"
        }


@pytest.mark.parametrize(
    "text,metric",
    [
        *(
            (f"{alias} 3.7×", "throughput")
            for alias in (
                "serving capacity",
                "capacity",
                "goodput",
                "request rate",
                "load",
                "服务容量",
                "容量",
                "请求速率",
            )
        ),
        *(
            (f"{word} 3.7×", None)
            for word in (
                "workload",
                "offload",
                "download",
                "loader",
                "payload",
                "preload",
                "overcapacity",
                "goodputter",
            )
        ),
        *(
            (f"{alias} 80 GB", "memory")
            for alias in (
                "memory capacity",
                "kv capacity",
                "kv cache capacity",
                "显存容量",
                "内存容量",
                "缓存容量",
            )
        ),
        ("load time 5 s", "latency"),
        ("loading time 5 s", "latency"),
    ],
)
def test_capacity_aliases_respect_word_boundaries_and_longer_metrics(text, metric):
    assert numeric._metric(text) == metric
    (number,) = numeric._numbers(text)
    assert numeric._fact(number, text).metric == metric


def test_sarathi_capacity_matches_load_without_becoming_latency():
    source = (
        "Sarathi-Serve can sustain up to 4.0× higher load compared to Orca and "
        "3.7× higher load than vLLM under strict SLO. Mistral-7B: 2.6× serving capacity."
    )
    claim = "严格尾延迟 SLO 下 Yi-34B（2×A100）容量为 vLLM 的 3.7×、Mistral-7B（单 A100）2.6×"
    assert unsupported(source, claim) == []
    assert unsupported(source, "严格尾延迟 SLO 下时延降低 3.7×") == ["effects_and_limits"]
    for word in ("workload", "offload", "download", "loader", "payload", "preload"):
        assert unsupported(f"{word} 3.7×", "服务容量为 3.7×") == ["effects_and_limits"]


@pytest.fixture(scope="module")
def r5_report():
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r5/report.json"
    if not path.is_file():
        pytest.skip("R5 offline report is not present in this checkout")
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("source_id,claim,supported", ROUND6_CLAIMS)
def test_round6_read_only_r5_pr_replay(r5_report, source_id, claim, supported):
    source = next(pr for pr in r5_report["pullRequests"] if pr["id"] == source_id)
    assert unsupported(source["summary"], claim) == ([] if supported else ["effects_and_limits"])


def test_round6_read_only_r5_sarathi_report_claims(r5_report):
    from sage_vllm_daily.topics.verification import (
        _prose_measurement_facts,
        _source_measurement_facts,
    )

    card = next(p for p in r5_report["paperCards"] if p["paperId"] == "arxiv-2403.02310")
    refs = {ref["refId"]: ref for ref in card["evidenceRefs"]}
    # Only the cited excerpts/explicit metrics are evidence, never the card's claims.
    source = "\n".join(
        [refs["P5-E3"]["quoteExcerpt"], refs["P5-E1"]["metrics"][0], refs["P5-E4"]["quoteExcerpt"]]
    )
    claims = [
        r5_report["executiveSummary"]["keyTakeaways"][0],
        r5_report["routeChapters"][0]["tradeoffSummary"],
        card["effectsAndLimits"]["performanceSummary"].split("；", 1)[0],
    ]
    # Exercise the report caller's metric refinement as well as the PR adapter.
    facts = list(_source_measurement_facts(source))
    for claim in claims:
        assert "3.7" in claim
        assert unsupported(source, claim) == [], claim
        measurements = list(_prose_measurement_facts(claim))
        assert measurements and all(
            any(numeric._matches(measurement, fact) for fact in facts)
            for measurement in measurements
        ), claim
        assert unsupported(source, claim.replace("3.7", "3.8")) == ["effects_and_limits"]
    for invalid in ("严格尾延迟 SLO 下时延降低 3.7×", claims[0].replace("3.7", "3.8")):
        assert unsupported(source, invalid) == ["effects_and_limits"]
        assert any(
            not any(numeric._matches(measurement, fact) for fact in facts)
            for measurement in _prose_measurement_facts(invalid)
        )


SOURCE_22045_GAIN = """Scenario | TTFT/ms | TTFT Gain | TPOT/ms | TPOT Gain | E2EL/ms | E2EL Gain
-- | -- | -- | -- | -- | -- | -- |
SSM | 60502.7 | 0.91× | 35 | 0.97× | 130505.9 | 0.94× |
SSM | 158128 | 2.38× | 41.4 | 1.15× | 240962 | 0.87× |
SSM | 158872 | 2.42× | 41.7 | 1.18× | 242279 | 0.89× |
"""
SOURCE_63397 = """The decode W_UV GEMM drops from 9.1 µs to 5.0 µs per layer.
| Step type | Before | After | Per call |
|---|---|---|---|
| Decode, 64 tokens | hipBLASLt | AITER Triton | 9.14 → 4.97 µs |
| Decode, 32 tokens | hipBLASLt | AITER Triton | 8.00 → 4.53 µs |
| Decode, 1 token | hipBLASLt | AITER Triton | 7.03 → 4.23 µs |
| Prefill + decode | hipBLASLt | AITER Triton | 9.64 → 4.06 µs |

| ISL/OSL, conc | Output tok/s | Mean TPOT (ms) | Mean E2EL (s) |
|---|---|---|---|
| 1k/1k, 16 | 1,597 → 1,622 (+1.5%) | 9.75 → 9.46 (−3.0%) | 10.26 → 10.10 (−1.5%) |
| 1k/1k, 64 | 4,124 → 4,275 (+3.6%) | 14.71 → 14.21 (−3.4%) | 15.88 → 15.32 (−3.5%) |
| 1k/1k, 64 | 4,256 → 4,234 (−0.5%) | 14.42 → 14.47 (+0.3%) | 15.40 → 15.47 (+0.5%) |
| 1k/1k, 128 | 6,372 → 6,507 (+2.1%) | 19.34 → 18.92 (−2.2%) | 20.56 → 20.14 (−2.1%) |
| 1k/8k, 64 | 4,032 → 4,128 (+2.4%) | 15.79 → 15.43 (−2.3%) | 130.0 → 127.0 (−2.3%) |

The GPQA difference (−3.5 points, 7 of 198 questions) is within one standard error.
"""
SOURCE_38479 = """#### Throughput (output tok/s)
| Scenario | Baseline | k8v4 | % base | t4nc | % base | k3v4nc | % base | t3nc | % base |
|---|---|---|---|---|---|---|---|---|---|
| short-decode | 8977 | 7113 | 79% | 6397 | 71% | 6206 | 69% | 6114 | 68% |
| mixed | 6618 | 5279 | 80% | 4829 | 73% | 4584 | 69% | 4491 | 68% |
| very-long-prefill | 233 | 234 | 100% | 224 | 96% | 220 | 94% | 216 | 93% |
| decode-heavy | 8304 | 6521 | 79% | 5887 | 71% | 5650 | 68% | 5430 | 65% |
#### TPOT (ms) — lower is better
| Scenario | baseline | k8v4 | t4nc | k3v4nc | t3nc |
|---|---|---|---|---|---|
| short-decode | 11.9 | 15.0 | 16.6 | 17.2 | 17.5 |
| long-prefill | 138.1 | 135.2 | 142.4 | 146.6 | 149.3 |
| mixed | 19.3 | 23.1 | 25.3 | 26.6 | 27.2 |
| very-long-prefill | 241.9 | 235.2 | 244.4 | 250.1 | 254.5 |
#### TTFT (ms) — lower is better
| Scenario | baseline | k8v4 | t4nc | k3v4nc | t3nc |
|---|---|---|---|---|---|
| short-decode | 305 | 389 | 430 | 461 | 407 |
"""


@pytest.mark.parametrize("flattened", [False, True])
def test_round7_no_leading_pipe_tables_and_ratio_gain_directions(flattened):
    tables = [SOURCE_22045, SOURCE_22045_GAIN]
    if flattened:
        tables = [
            "\n".join(" ".join(block.splitlines()) for block in source.split("\n\n"))
            for source in tables
        ]
    source = "\n\n".join(tables)
    for claim in (
        "请求吞吐从 0.556 提升至 0.916 req/s，输出吞吐提升 1.65×。",
        "TTFT 降至 0.65×，TPOT 上升 1.12×。",
        "TPOT 在部分场景上升（原文标注 1.12×–1.18×）。",
        "TTFT 上升 2.38×，TPOT 降至 0.97×。",
    ):
        assert unsupported(source, claim) == [], claim
    for claim in ("TPOT 降低 1.18×", "TTFT 降低 2.38×", "吞吐为 0.917 req/s"):
        assert unsupported(source, claim) == ["effects_and_limits"], claim


@pytest.mark.parametrize(
    "text",
    [
        SOURCE_22045,
        "prose -- | -- | --",
        "label | value\n-- | --\na | 10",
        "a | b | c -- | -- | -- 1 | 2",
    ],
)
def test_flattened_table_expansion_leaves_other_text_unchanged(text):
    assert numeric._expand_flattened_table_lines(text) == text


def test_flattened_table_expansion_requires_a_complete_inline_table():
    source = "Benchmark: Scenario | Request Throughput | Request Throughput Gain -- | -- | --| SSM | 0.916 req/s | 1.65×|"
    expanded = numeric._expand_flattened_table_lines(source)
    assert expanded.splitlines()[0] == "| Scenario | Request Throughput | Request Throughput Gain |"
    assert numeric._expand_flattened_table_lines(expanded) == expanded
    assert unsupported(source, "请求吞吐提升 1.65×，达到 0.916 req/s。") == []


@pytest.mark.parametrize("metric", ["TTFT", "TPOT", "E2EL", "Memory"])
def test_gain_ratio_detection_is_local_to_one_table_and_keeps_speedups(metric):
    source = f"Workload | {metric} Gain\n-- | --\na | 1.18×\nb | 0.97×"
    assert unsupported(source, f"{metric} 上升 1.18×") == []
    assert unsupported(source, f"{metric} 降低 1.18×") == ["effects_and_limits"]
    speedup = f"Workload | {metric} Gain\n-- | --\na | 1.18×"
    other_table = f"\n\nWorkload | {metric} Gain\n-- | --\nb | 0.97×"
    assert unsupported(speedup + other_table, f"{metric} 降低 1.18×") == []
    assert unsupported(speedup + other_table, f"{metric} 上升 1.18×") == ["effects_and_limits"]


@pytest.mark.parametrize("arrow", ["→", "->"])
def test_arrow_cells_preserve_shared_units_and_transition_direction(arrow):
    source = SOURCE_63397.replace("→", arrow)
    numbers = list(numeric._cell_numbers(f"9.14 {arrow} 4.97 µs"))
    assert [(n.value, n.unit) for n in numbers] == [
        (Decimal("9.14"), "us"),
        (Decimal("4.97"), "us"),
    ]
    assert unsupported(source, "每次调用耗时从 9.14 µs 降到 4.97 µs。") == []
    assert unsupported(source, "每次调用耗时从 4.97 µs 升至 9.14 µs。") == ["effects_and_limits"]
    assert unsupported(source, "TPOT 从 19.34 降至 18.92 ms，TPOT 降低 2.2%。") == []
    assert unsupported(source, "TPOT 从 14.42 升至 14.47 ms，TPOT 上升 0.3%。") == []
    assert unsupported(source, "TPOT 从 18.92 升至 19.34 ms。") == ["effects_and_limits"]
    assert unsupported(source, "TPOT 降低 0.3%。") == ["effects_and_limits"]
    deltas = {
        (f.number.value, f.direction)
        for f in numeric._excerpt_table_facts(source)
        if f.metric == "tpot" and f.number.unit == "%"
    }
    assert deltas == {
        (Decimal(value), direction)
        for value, direction in [("-3.0", -1), ("-3.4", -1), ("0.3", 1), ("-2.2", -1), ("-2.3", -1)]
    }


@pytest.mark.parametrize(
    "label", ["per call", "per layer", "per decode step", "per step", "每次调用", "每层"]
)
@pytest.mark.parametrize("unit", ["ns", "µs", "ms", "s"])
def test_operation_timing_requires_time_units_and_keeps_specific_metrics(label, unit):
    source = f"The W_UV GEMM drops from 9.1 {unit} to 5.0 {unit} {label}."
    assert unsupported(source, f"每层该算子耗时从 9.1 {unit} 降到 5.0 {unit}。") == []
    assert unsupported(source, f"TPOT 为 5.0 {unit}。") == ["effects_and_limits"]
    specific = f"TPOT {label} 5.0 {unit}"
    (number,) = numeric._numbers(specific)
    assert numeric._metric_at(specific, number) == "tpot"
    (count,) = numeric._numbers(f"{label} 5")
    assert numeric._metric_at(f"{label} 5", count) is None


def test_kernel_time_binding_does_not_promote_test_or_capture_durations():
    for source in ("5 passed in 18.36s", "2 s capture"):
        (number,) = [n for n in numeric._numbers(source) if n.unit]
        assert numeric._metric_at(source, number) is None
    assert unsupported("5 passed in 18.36s", "平均时延为18.36秒。") == ["effects_and_limits"]
    assert unsupported("2 s capture per step", "TPOT为2秒。") == ["effects_and_limits"]


def test_percentage_points_allow_neutral_difference_but_not_reversed_gain():
    assert unsupported(SOURCE_63397, "GPQA Diamond 差 3.5 个百分点。") == []
    assert unsupported(SOURCE_63397, "GPQA Diamond 提升 3.5 个百分点。") == ["effects_and_limits"]
    assert unsupported("GPQA difference −3.5%", "GPQA 差 3.5%。") == ["effects_and_limits"]


@pytest.mark.parametrize(
    "noun",
    [
        "token 步",
        "tokens",
        "step",
        "steps",
        "layer",
        "heads",
        "prompts",
        "questions",
        "requests",
        "ranks",
        "nodes",
        "batches",
        "seqs",
        "runs",
        "seeds",
        "probes",
        "bit",
        "步",
        "层",
        "头",
        "条提示",
        "题",
        "请求",
        "并发",
        "卡",
        "节点",
        "批",
        "探针",
        "比特",
        "个",
        "次",
        "项",
        "组",
        "种",
    ],
)
def test_count_nouns_never_inherit_adjacent_measurement_units(noun):
    for text in (f"4.53 µs、1 {noun} 7.03→4.23 µs", f"from 1 {noun} to 4.23 µs"):
        numbers = numeric._numbers(text)
        count = next(n for n in numbers if n.value == 1)
        assert count.unit == "", text
    claim = "32 token 步 8.00→4.53 µs、1 token 步 7.03→4.23 µs"
    assert unsupported(SOURCE_63397, claim) == []


@pytest.mark.parametrize(
    "text,values",
    [
        ("79-100%", ("79", "100")),
        ("71-96%", ("71", "96")),
        ("0.5-2.5%", ("0.5", "2.5")),
        ("-10-12%", ("-10", "-12")),
    ],
)
def test_tight_percentage_ranges_inherit_units_without_losing_sign(text, values):
    assert [(n.value, n.unit) for n in numeric._numbers(text)] == [
        (Decimal(value), "%") for value in values
    ]


@pytest.mark.parametrize(
    "claim",
    [
        "保持基线吞吐的 79%-100%。",
        "吞吐降至基线的 65%-93%。",
        "输出吞吐为 234 tok/s 和 5279 tok/s。",
        "吞吐为基线的 80%。",
        "TPOT 从 11.9ms 升至 15.0ms，混合场景 TPOT 为 23.1ms。",
        "长序列 TPOT 优于基线（4096→128 场景 135.2ms 对 138.1ms，8192→64 场景 235.2ms 对 241.9ms）",
        "长序列 TPOT 优于基线(4096→128 场景 135.2ms 对 138.1ms, 8192→64 场景 235.2ms 对 241.9ms)",
        "TTFT 为 389ms。",
    ],
)
def test_round7_experimental_columns_and_parenthetical_tpot_are_supported(claim):
    assert unsupported(SOURCE_38479, claim) == []


@pytest.mark.parametrize(
    "claim", ["吞吐为 5280 tok/s。", "TPOT 为 235.0ms。", "TTFT 为 235.2ms。", "TPOT 为 389ms。"]
)
def test_round7_experimental_columns_still_reject_fabrication(claim):
    assert unsupported(SOURCE_38479, claim) == ["effects_and_limits"]


@pytest.mark.parametrize(
    "heading",
    ["% base", "% of base", "% baseline", "vs base", "change", "delta", "diff", "变化", "占比"],
)
def test_caption_relative_columns_keep_percentage_units(heading):
    source = f"#### Throughput (tok/s)\nScenario | baseline | k8v4 | {heading}\n-- | -- | -- | --\na | 100 | 80 | 80%"
    (fact,) = [f for f in numeric._excerpt_table_facts(source) if f.number.unit == "%"]
    assert (fact.metric, fact.direction) == ("throughput", 0)


@pytest.mark.parametrize(
    "caption,baseline", [("TPOT (ms)", "baseline"), ("#### TPOT (ms)", "variant")]
)
def test_caption_excludes_parameter_columns_and_distinct_metrics(caption, baseline):
    source = f"{caption}\nScenario | {baseline} | k8v4 | Input (tokens) | GPQA | TTFT (ms) | Other (us)\n-- | -- | -- | -- | -- | -- | --\na | 12 | 10 | 512 | 0.8 | 20 | 30"
    assert unsupported(source, "TPOT 为 10 ms。") == []
    for claim in ("TPOT 为 512 ms。", "TPOT 为 0.8 ms。", "TPOT 为 20 ms。", "TPOT 为 30 us。"):
        assert unsupported(source, claim) == ["effects_and_limits"]


def test_parenthetical_metric_inheritance_rejects_conflicting_or_external_context():
    for text in (
        "TPOT 基线（TTFT 为 100ms，其他场景 235.2ms）",
        "TPOT 基线（135.2ms），其他场景 235.2ms",
        "TPOT 基线；对照（135.2ms，其他场景 235.2ms）",
    ):
        number = next(n for n in numeric._numbers(text) if n.value == Decimal("235.2"))
        assert numeric._metric_at(text, number) is None


@pytest.fixture(scope="module")
def r6_report():
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r6/report.json"
    if not path.is_file():
        pytest.skip("R6 offline report is not present in this checkout")
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("source_id", ["pr-vllm-ascend-22045", "pr-vllm-63397", "pr-vllm-38479"])
def test_round7_read_only_r6_rejected_draft_replay(r6_report, source_id):
    source = next(pr for pr in r6_report["pullRequests"] if pr["id"] == source_id)
    diagnostics = [
        d
        for d in r6_report["review"]["diagnostics"]
        if d.get("sourceId") == source_id and d.get("rejectedDraft")
    ]
    assert diagnostics
    for diagnostic in diagnostics:
        draft = diagnostic["rejectedDraft"]
        effects = draft["effectsAndLimits"]
        progress = {
            "problem": draft["problem"],
            "optimization": draft["optimization"],
            "effects_and_limits": "；".join(effects.values()),
        }
        assert unsupported_numeric_fields(progress, source) == [], (
            source_id,
            diagnostic.get("attempt"),
        )
        field, original, fabricated = {
            "pr-vllm-ascend-22045": ("effects_and_limits", "0.916", "0.917"),
            "pr-vllm-63397": ("optimization", "9.1", "9.2"),
            "pr-vllm-38479": ("effects_and_limits", "235.2", "235.0"),
        }[source_id]
        assert original in progress[field]
        perturbed = progress | {field: progress[field].replace(original, fabricated)}
        assert unsupported_numeric_fields(perturbed, source) == [field]
        adversarial = {
            "pr-vllm-ascend-22045": ("TPOT 降低 1.18×。", "请求吞吐为 0.917 req/s。"),
            "pr-vllm-63397": (
                "每次调用耗时从 4.97 µs 升至 9.14 µs。",
                "GPQA 提升 3.5 个百分点。",
                "TPOT 为 18.93 ms。",
            ),
            "pr-vllm-38479": ("吞吐为 5280 tok/s。", "TPOT 为 235.0 ms。"),
        }[source_id]
        for claim in adversarial:
            invalid = progress | {
                "effects_and_limits": progress["effects_and_limits"] + "；" + claim
            }
            assert unsupported_numeric_fields(invalid, source) == ["effects_and_limits"], claim


SOURCE_22181 = """| Round | Baseline mean client TTFT (s) | Baseline QPS | Optimized mean client TTFT (s) | Optimized QPS |
|---|---|---|---|---|
| Mean of three rounds | **6.658** | **1.7322** | **6.278** | **1.8392** |
"""
SOURCE_68821 = """| Prefill prefix source | CPU DRAM | Input tok/s | TTFT p50 | Prefix hit |
|---|---|---|---|---|
| GPU prefix cache only | 0 | 106.1K | 109.6 s | 65.2% |
| UMBPStoreConnector | 0.6 TB | 384.7K | 5.2 s | 95.3% |
| PeerL1Connector with decode lending | 0 | 373.6K | 7.2 s | 93.9% |
"""
SOURCE_54951 = """| Input context | Server TTFT, seconds (B → O) | TTFT reduction | Total tok/s (B → O) | Throughput increase |
|---|---|---|---|---|
| 128K | 4.782 → 4.605 | 3.69% | 20,269.73 → 20,835.80 | 2.79% |
The 2K TTFT point estimate is 2.84% slower; paired 95% interval crosses zero.
TPOT absolute percentage-change point estimates are <0.04%; every paired 95% interval includes zero.
| Context | TTFT improvement CI |
|---|---|
| 2K | [-8.18, +2.24]% |
"""
SOURCE_11273 = """| Scene | DBO off (toks/s) | DBO on (toks/s) | Diff |
|---|---|---|---|
| 1 req, 64 tok | 46.26 | 43.96 | -5.0% |
| 4 req, 64 tok | 84.95 | 88.90 | +4.6% |
| 16 req, 64 tok | 392.52 | 406.23 | +3.5% |
| 4 req, 256 tok | 65.82 | 72.33 | +9.9% |
| 16 req, 256 tok | 218.17 | 229.66 | +5.3% |
In single-card (TP=1, EP=1) NPU testing, DBO shows **+0.7% to +9.9%** throughput, whereas single-card GPU (RTX 4090, vLLM 0.18.0+cu128, eager, `all2all=deepep_low_latency`) shows **-1.1% to -4.1%**.
"""
SOURCE_54163 = """Acceptance comparison against upstream main, using the same models, seed, temperature=0, max_tokens=128, warmed prefix cache, and the V2 runner:
| Method | Prompts | Baseline rate / length | This PR rate / length |
|---|---:|---:|---:|
| DFlash | 32 | 0.14804 / 3.36859 | 0.15199 / 3.43189 |
| DSpark | 128 | 0.34399 / 3.40794 | 0.34512 / 3.41582 |
"""


@pytest.mark.parametrize("percentage", ["+6%", "约 +6%", "+6.2%", "+6.18%"])
def test_round8_verified_qps_pair_supports_controlled_percentage_rounding(percentage):
    assert (
        unsupported(
            SOURCE_22181,
            f"客户端平均首 token 延迟从 6.658 秒降至 6.278 秒，QPS 从 1.7322 提升至 1.8392（{percentage}）。",
        )
        == []
    )


@pytest.mark.parametrize("percentage", ["+8%", "+10%", "+6.5%", "+7.0%", "-6%"])
def test_round8_derived_percentage_rejects_wrong_magnitude_precision_and_direction(percentage):
    assert unsupported(SOURCE_22181, f"QPS 从 1.7322 提升至 1.8392（{percentage}）。") == [
        "effects_and_limits"
    ]


@pytest.mark.parametrize(
    "source,claim",
    [
        (
            "| Round | Baseline QPS | Optimized QPS |\n|---|---|---|\n| one | 1.7322 | 2.0 |\n| two | 1.0 | 1.8392 |",
            "QPS 从 1.7322 提升至 1.8392（约 +6%）。",
        ),
        (
            "| Round | Baseline QPS | Optimized TTFT (s) |\n|---|---|---|\n| one | 1.7322 | 1.8392 |",
            "QPS 从 1.7322 提升至 1.8392（约 +6%）。",
        ),
        (
            "| Round | Baseline input tok/s | Optimized output tok/s |\n|---|---|---|\n| one | 100 | 106 |",
            "吞吐从 100 到 106 tok/s（约 +6%）。",
        ),
        (SOURCE_22181, "QPS 从 1.0 提升至 1.06（约 +6%）。"),
        (SOURCE_22181, "QPS 从 0 提升至 1.8392（约 +6%）。"),
        (SOURCE_22181, "QPS 从 -1.7322 提升至 1.8392（约 +6%）。"),
        ("QPS 1.7322; QPS 1.8392.", "QPS 从 1.7322 提升至 1.8392（约 +6%）。"),
        ("Throughput from 0 to 100 tok/s.", "吞吐从 0 到 100 tok/s（约 +100%）。"),
        ("Throughput from -100 to 100 tok/s.", "吞吐从 -100 到 100 tok/s（约 +200%）。"),
    ],
)
def test_round8_derived_percentage_requires_genuine_same_row_same_metric_arms(source, claim):
    assert unsupported(source, claim) == ["effects_and_limits"]


@pytest.mark.parametrize(
    "source,claim",
    [
        ("Throughput from 100 to 106 tok/s.", "吞吐从 100 到 106 tok/s（+6%）。"),
        ("Throughput 100 → 106 tok/s.", "吞吐从 100 到 106 tok/s（+6%）。"),
        (
            "| Workload | TPOT (ms) |\n|---|---|\n| one | 19.34 → 18.92 |",
            "TPOT 从 19.34 降至 18.92 ms（-2.17%）。",
        ),
        (SOURCE_22181, "根据表格计算 QPS 约提升 6.18%。"),
    ],
)
def test_round8_derived_percentages_accept_arrow_cells_and_ordered_prose(source, claim):
    assert unsupported(source, claim) == []


def test_round8_prefix_hit_is_not_ttft_even_without_comma_clause_break():
    text = "TTFT p50 7.2 s、前缀命中 93.9%"
    percentage = next(n for n in numeric._numbers(text) if n.unit == "%")
    assert numeric._metric("Prefix hit") == "cache_hit"
    assert numeric._metric_at(text, percentage) == "cache_hit"
    assert unsupported(SOURCE_68821, "decode 借用使 prefill 达到 373.6K input tok/s、" + text) == []
    assert unsupported(SOURCE_68821, "TTFT 降低 93.9%。") == ["effects_and_limits"]


@pytest.mark.parametrize(
    "claim,expected",
    [
        ("其中并发 100 的 SSM 组 TPOT Gain 为 1.15×/1.18×", []),
        ("TPOT 上升至 1.18×", []),
        ("TPOT 降低 1.18×", ["effects_and_limits"]),
        ("TPOT 改善 1.18×", ["effects_and_limits"]),
        ("TPOT 提速 1.18×", ["effects_and_limits"]),
        ("TPOT Gain 改善 1.18×", ["effects_and_limits"]),
    ],
)
def test_round8_neutral_gain_labels_preserve_explicit_direction_checks(claim, expected):
    assert unsupported(SOURCE_22045_GAIN, claim) == expected


def test_round8_chinese_timing_labels_and_seconds_columns_bind_exact_metrics():
    assert numeric._units("Server TTFT, seconds (B → O)") == {"s"}
    assert numeric._units("second request") == set()
    assert (
        unsupported(
            SOURCE_22045,
            "首 token 延迟从 106420 ms 降至 69410 ms，每 token 输出延迟从 69.87 升至 78.70 ms/token。",
        )
        == []
    )
    text = "TTFT 改善随上下文长度增长：128K 时 4.782 秒降至 4.605 秒（-3.69%）"
    percentage = next(n for n in numeric._numbers(text) if n.unit == "%")
    assert numeric._fact(percentage, text).direction == -1
    assert unsupported(SOURCE_54951, text) == []
    assert unsupported(SOURCE_54951, text.replace("3.69", "3.79")) == ["effects_and_limits"]


@pytest.mark.parametrize(
    "coverage",
    [
        "95% CI",
        "95% confidence",
        "95% confidence interval",
        "95% confidence level",
        "95% 置信区间",
        "95% 配对置信区间",
        "配对 95% 区间",
        "paired 95% interval",
        "paired bootstrap 95%",
        "95% paired-restart bootstrap",
        "bootstrap 95%",
        "confidence level 95%",
        "置信水平 95%",
        "置信度 95%",
    ],
)
def test_round8_confidence_coverage_is_not_a_performance_percentage(coverage):
    sentence = f"TPOT 变化小于 0.04%，{coverage} 包含零"
    assert [n.value for n in numeric._numbers(sentence) if n.unit == "%"] == [Decimal("0.04")]
    assert unsupported(SOURCE_54951, sentence) == []
    assert unsupported(SOURCE_54951, sentence.replace("0.04", "0.14")) == ["effects_and_limits"]
    assert unsupported(f"TTFT {coverage} includes zero.", "TTFT 降低 95%。") == [
        "effects_and_limits"
    ]


def test_round8_confidence_bounds_and_performance_percentages_remain_strict():
    sentence = "TTFT 点估计慢 2.84%（配对 95% 区间 [-8.18, +2.24]% 跨零）"
    assert unsupported(SOURCE_54951, sentence) == []
    for old, new in [("2.84", "2.94"), ("-8.18", "-8.28"), ("+2.24", "+2.34")]:
        assert unsupported(SOURCE_54951, sentence.replace(old, new)) == ["effects_and_limits"]
    assert unsupported(SOURCE_54951, "TTFT 降低 2.84%。") == ["effects_and_limits"]
    assert unsupported(SOURCE_54951, "TTFT 变化 -8.18%。") == ["effects_and_limits"]


def test_round8_scoped_point_estimate_bounds_check_every_covered_row():
    source = """| Context | TTFT improvement |
|---|---|
| 1K | +0.43% |
| 2K | -2.84% |
| 64K | +1.51% |
| 128K | +3.69% |
"""
    claim = "64K 以下各长度 TTFT 改善点估计在 ±3% 内"
    assert unsupported(source, claim) == []
    assert unsupported(source, claim.replace("±3", "±2")) == ["effects_and_limits"]
    assert unsupported(source.replace("-2.84", "-3.84"), claim) == ["effects_and_limits"]
    assert unsupported(source.replace("+0.43", "+3.00").replace("-2.84", "-3.84"), claim) == [
        "effects_and_limits"
    ]
    assert unsupported(source, claim.replace("64K", "128K")) == ["effects_and_limits"]
    assert unsupported(source, "TTFT 降低 3%。") == ["effects_and_limits"]


@pytest.mark.parametrize("heading", ["Diff", "difference", "差异", "变化"])
def test_round8_dbo_relative_columns_and_negative_return_keep_throughput(heading):
    source = SOURCE_11273.replace("Diff", heading)
    facts = [f for f in numeric._excerpt_table_facts(source) if f.number.unit == "%"]
    assert len(facts) == 5
    assert all(f.metric == "throughput" for f in facts)
    assert unsupported(source, "低并发单请求场景有约 5% 的负收益。") == []
    assert unsupported(source, "吞吐有约 5% 的负增长。") == []
    assert unsupported(source, "吞吐提升 5%。") == ["effects_and_limits"]


@pytest.mark.parametrize("conjunction", ["whereas", "while", "而"])
def test_round8_elliptical_contrast_inherits_only_the_same_sentence_metric(conjunction):
    source = SOURCE_11273.replace("whereas", conjunction)
    percentages = [
        f
        for f in numeric._source_facts(source)
        if f.number.value in {Decimal("-1.1"), Decimal("-4.1")}
    ]
    assert len(percentages) == 2
    assert all(f.metric == "throughput" and f.direction == -1 for f in percentages)
    assert unsupported(source, "GPU 吞吐为 -1.1% 到 -4.1%。") == []
    assert unsupported(source, "GPU 时延降低 4.1%。") == ["effects_and_limits"]
    text = f"Throughput +9.9%; {conjunction} GPU shows -4.1%."
    number = numeric._numbers(text)[-1]
    assert numeric._metric_at(text, number) is None


def test_round8_identifiers_and_explicit_contrast_metrics_never_borrow_latency():
    assert numeric._metric("deepep_low_latency") is None
    assert numeric._metric("low_latency_mode") is None
    source = (
        "acceptance rate changed from 19.19% to 18.75%, "
        "while output token throughput increased by 2.05%."
    )
    facts = list(numeric._source_facts(source))
    assert [(f.metric, f.direction) for f in facts] == [
        ("acceptance", -1),
        ("acceptance", -1),
        ("throughput", 1),
    ]
    assert unsupported(source, "接受率从 19.19% 变为 18.75%，吞吐提升 2.05%。") == []
    assert unsupported(source, "接受率提升 19.19%。") == ["effects_and_limits"]


@pytest.mark.parametrize(
    "topology",
    [
        "张量2×流水线4×数据1",
        "张量2×流水线1×数据4",
        "张量2×流水线2×数据2",
        "TP2 x PP4 x DP1",
        "TP2×PP4×DP1",
        "TP 2 × PP 4 × DP 1",
    ],
)
def test_round8_parallelism_topologies_are_not_speedup_claims(topology):
    assert not [n for n in numeric._numbers(topology) if n.unit == "x"]
    assert unsupported("No benchmark supplied.", topology) == []
    assert unsupported("No benchmark supplied.", topology + "，2× 吞吐加速。") == [
        "effects_and_limits"
    ]


@pytest.mark.parametrize(
    "claim,expected",
    [
        ("吞吐率从 0.14804 升至 0.15199", ["effects_and_limits"]),
        ("接受率从 0.14804 升至 0.15199，接受长度从 3.36859 升至 3.43189", []),
        ("接受率从 0.14804 升至 0.25000", ["effects_and_limits"]),
        ("接受长度从 3.36859 升至 3.50000", ["effects_and_limits"]),
        ("GPU 显存利用率 0.9，GSM8K 0.8074/0.7619", []),
        ("TPOT 3.98 / 6.3 / 16.2 / 19.96 / 17.2", []),
        ("接受率使用 vLLM 0.26.0、v0.18.0 和 1.5 prompts 验证", []),
    ],
)
def test_round8_dimensionless_acceptance_is_grounded_and_cannot_be_relabelled(claim, expected):
    assert unsupported(SOURCE_54163, claim) == expected


@pytest.mark.parametrize("metric", ["吞吐率", "延迟", "TTFT", "TPOT", "显存"])
def test_round8_acceptance_decimal_relabelling_checks_real_alternative_evidence(metric):
    claim = f"{metric}为 0.14804"
    assert unsupported(SOURCE_54163, claim) == ["effects_and_limits"]
    assert unsupported(SOURCE_54163 + f"\n{metric}为 0.14804。", claim) == []


@pytest.mark.parametrize(
    "source",
    [
        "Acceptance rate is 0.14804.",
        "Acceptance rate is 0.14804%.",
        "| Metric | Before | After |\n|---|---|---|\n| Acceptance rate | 0.14804 | 0.15199 |",
        "| Method | Acceptance rate |\n|---|---|\n| DFlash | 0.14804 |",
    ],
)
def test_round8_acceptance_decimal_facts_support_explicit_prose_rows_and_columns(source):
    assert unsupported(source, "接受率为 0.14804。") == []
    assert unsupported(source, "接受率为 0.25000。") == ["effects_and_limits"]


def test_round8_acceptance_caption_cannot_leak_into_another_table_or_count_column():
    source = SOURCE_54163 + "\n\n| Metric | Value |\n|---|---|\n| Arbitrary | 0.25000 |"
    source = source.replace("| 32 |", "| 0.50000 |")
    for claim in ("接受率为 0.25000。", "接受率为 0.50000。"):
        assert unsupported(source, claim) == ["effects_and_limits"]
    denied = SOURCE_54163.replace(
        "Acceptance comparison against", "Acceptance not measured against"
    )
    assert unsupported(denied, "接受率为 0.14804。") == ["effects_and_limits"]


@pytest.fixture(scope="module")
def r7_report():
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r7/report.json"
    if not path.is_file():
        pytest.skip("R7 offline report is not present in this checkout")
    return json.loads(path.read_text(encoding="utf-8"))


def _r7_progress(card):
    return {
        "problem": card["problem"],
        "optimization": card["optimization"],
        "effects_and_limits": "；".join(card["effectsAndLimits"].values()),
    }


ROUND8_ADVERSARIAL = {
    "pr-vllm-ascend-22181": ("QPS 从 1.7322 提升至 1.8392（约 +8%）。", "TTFT 为 6.279 秒。"),
    "pr-vllm-68821": ("TTFT 降低 93.9%。", "前缀命中 93.8%。"),
    "pr-vllm-ascend-22045": ("TPOT 降低 1.18×。", "请求吞吐为 0.917 req/s。"),
    "pr-vllm-54951": ("TTFT 为 4.606 秒。", "TTFT 降低 95%。"),
    "pr-vllm-ascend-11273": ("GPU 时延降低 4.1%。", "吞吐下降 5.1%。"),
    "pr-vllm-ascend-21851": ("取得 2× 吞吐加速。", "TTFT 降低 5%。"),
}


@pytest.mark.parametrize("source_id", ROUND8_ADVERSARIAL)
def test_round8_read_only_r7_all_rejected_drafts_and_original_unbound_sentences(
    r7_report, source_id
):
    source = next(pr for pr in r7_report["pullRequests"] if pr["id"] == source_id)
    diagnostics = [
        d
        for d in r7_report["review"]["diagnostics"]
        if d.get("sourceId") == source_id and d.get("rejectedDraft")
    ]
    assert diagnostics
    for diagnostic in diagnostics:
        progress = _r7_progress(diagnostic["rejectedDraft"])
        assert unsupported_numeric_fields(progress, source) == [], (
            source_id,
            diagnostic["attempt"],
        )
        # Diagnostic drafts can be truncated; preserve the original failing
        # sentences as well so the replay cannot silently lose a repaired case.
        for detail in diagnostic.get("unboundDetails", []):
            assert unsupported(source["summary"], detail["sentence"]) == [], detail
        for claim in ROUND8_ADVERSARIAL[source_id]:
            invalid = progress | {
                "effects_and_limits": progress["effects_and_limits"] + "；" + claim
            }
            assert unsupported_numeric_fields(invalid, source) == ["effects_and_limits"], claim


def test_round8_read_only_r7_surviving_acceptance_card_now_rejects_throughput(r7_report):
    source = next(pr for pr in r7_report["pullRequests"] if pr["id"] == "pr-vllm-54163")
    card = next(card for card in r7_report["prCards"] if card["prId"] == source["id"])
    progress = _r7_progress(card)
    assert unsupported_numeric_fields(progress, source) == ["effects_and_limits"]
    corrected = progress | {
        "effects_and_limits": progress["effects_and_limits"].replace("吞吐率", "接受率")
    }
    assert unsupported_numeric_fields(corrected, source) == []
    fabricated = corrected | {
        "effects_and_limits": corrected["effects_and_limits"].replace("0.15199", "0.25000")
    }
    assert unsupported_numeric_fields(fabricated, source) == ["effects_and_limits"]


@pytest.mark.parametrize(
    "source_id",
    [
        "pr-vllm-ascend-21892",
        "pr-vllm-ascend-21688",
        "pr-vllm-54627",
        "pr-vllm-9291",
        "pr-vllm-12193",
    ],
)
def test_round8_read_only_r7_other_surviving_cards_remain_supported(r7_report, source_id):
    source = next(pr for pr in r7_report["pullRequests"] if pr["id"] == source_id)
    card = next(card for card in r7_report["prCards"] if card["prId"] == source_id)
    assert unsupported_numeric_fields(_r7_progress(card), source) == []


SOURCE_32374 = """### Offline profiled on MTBench and Tested on MTBench
1xH100 | | |
-- | -- | -- | --
llama 3.1 8b | | |
MTBench | Vanilla | EAGLE | Dynamic EAGLE
BS 1 | 6.3 | 3.98 | 3.98
BS 128 | 10.15 | 11.19 | 9.88
Above measures TPOT (ms). Lower is better.
### Offline profiled on MTBench and Tested on InstructCoder
| Profiled on MTB | | |
-- | -- | -- | -- | --
InstructCoder | Vanilla | EAGLE | Dynamic EAGLE | Dynamic EAGLE with runtime AL
BS 128 | 12.69 | 11.55 | 11.85 | 11.43
BS 256 | 21.19 | 21.5 | 21.07 | 21.07
"""
SOURCE_59209 = (
    "In 3P1D, mean ITL improved in all 3 replays, though one run's P95 rose from 43.37 to 53.62 ms."
)
SOURCE_12368 = """qwen3-8b+eagle3, test results(bs 128): Output throughput：534 -> 652 , ttft : 63637-> 44785 , tpot: 83.9 -> 80"""
CLAIM_12368 = (
    "作者报告在 Ascend 硬件上以 Qwen3-8B 配合 EAGLE3 草稿模型、批次规模 128 的实测结果："
    "输出吞吐从 534 提升至 652，首 token 延迟（ttft）从 63637 降至 44785，"
    "每 token 输出延迟（tpot）从 83.9 降至 80。"
)


@pytest.mark.parametrize("metric", ["吞吐量", "吞吐率"])
def test_bare_throughput_aliases_bind_to_source_measurements(metric):
    assert unsupported(SOURCE_12368, f"{metric}为 999999") == ["effects_and_limits"]
    assert unsupported(SOURCE_12368, f"{metric}为 534") == []


@pytest.mark.parametrize(
    "text,expected",
    [
        ("mean acceptance rate", {(0, 15, "acceptance"), (5, 20, "acceptance")}),
        ("end to end to end", {(0, 10, "latency")}),
        ("gpu kv capacity", {(0, 6, "memory"), (4, 15, "memory")}),
        ("耗时延迟", {(0, 2, "latency"), (1, 3, "latency"), (2, 4, "latency")}),
        ("TPOT with acceptance rate", {(0, 4, "tpot")}),
        ("inter-token latency", {(0, 19, "tpot")}),
    ],
)
def test_metric_patterns_preserve_overlapping_spans_and_modifiers(text, expected):
    assert set(numeric._metric_hits(text)) == expected


@pytest.mark.parametrize(
    "body",
    [
        SOURCE_12368,
        SOURCE_22045,
        SOURCE_66027.replace("\n", "\r\n"),
        "| Metric | Before | After |\n|---|---|---|\n| Acceptance rate | 0.1 | 0.2 |",
        "TTFT | Before | After | --- | --- | --- | BS 1 | 10 ms | 8 ms |",
        "**TTFT** from `10` to `8 ms`.\n```diff\n+ TTFT is 999 ms.\n```",
    ],
)
def test_source_index_preserves_fact_order_units_and_directions(body):
    index = numeric._index_source(body)
    cleaned = numeric._CODE.sub("", body)
    assert index.body == cleaned
    assert index.facts == tuple(numeric._source_facts(cleaned))
    assert index.source_pairs == tuple(numeric._source_pairs(cleaned))
    assert index.dimensionless == tuple(numeric._source_dimensionless_metric_facts(cleaned))


def test_source_index_reuses_parsing_across_fields_and_invalidates_changed_text(monkeypatch):
    expand = numeric._expand_flattened_table_lines
    calls = []

    def counted(body):
        calls.append(body)
        return expand(body)

    monkeypatch.setattr(numeric, "_expand_flattened_table_lines", counted)
    numeric._index_source.cache_clear()
    source = "Throughput is 534 tok/s."
    assert unsupported(source, "吞吐量为 534") == []
    assert unsupported(source, "吞吐率为 999999") == ["effects_and_limits"]
    assert calls == [source]
    changed = source.replace("534", "999999")
    assert unsupported(changed, "吞吐率为 999999") == []
    assert unsupported(changed, "吞吐量为 534") == ["effects_and_limits"]
    assert calls == [source, changed]


@pytest.mark.parametrize(
    "scheme",
    [
        "DSD+运行时接受率",
        "DSD＋在线接受长度",
        "含运行时接受率",
        "带动态接受率",
        "加入运行时接受率",
        "启用位置级接受率",
        "结合接受长度",
        "采用接受率",
        "使用接受率",
        "基于接受长度",
        "Dynamic EAGLE with runtime acceptance rate",
        "Dynamic EAGLE with runtime acceptance length",
        "DSD+acceptance rate",
    ],
)
def test_round9_scheme_acceptance_modifiers_are_not_metric_labels(scheme):
    assert numeric._metric(scheme + " 11.43") is None
    assert numeric._metric("TPOT 为 11.43，" + scheme) == "tpot"
    assert numeric._metric(scheme + "，实际接受率从 0.14804 升至 0.15199") == "acceptance"


@pytest.mark.parametrize(
    "claim",
    [
        "DFlash 32 提示的接受率从 0.14804 升至 0.15199",
        "平均接受长度 3.36859",
    ],
)
def test_round9_real_acceptance_assertions_remain_strict(claim):
    assert unsupported(SOURCE_54163, claim) == []
    invalid = claim.replace("0.15199", "0.99999").replace("3.36859", "9.99999")
    assert unsupported(SOURCE_54163, invalid) == ["effects_and_limits"]
    assert numeric.unbound_claim_facts(invalid, SOURCE_54163)
    assert unsupported(SOURCE_54163, "吞吐率从 0.14804 升至 0.15199") == ["effects_and_limits"]
    assert unsupported("接受率从 19.19% 降至 18.75%", "接受率从 19.19% 升至 18.75%") == [
        "effects_and_limits"
    ]


def test_round9_post_table_tpot_and_continuing_dataset_are_bound():
    facts = list(numeric._source_facts(SOURCE_32374))
    for value in ("6.3", "10.15", "12.69", "11.43", "21.19", "21.07"):
        assert any(
            f.number.value == Decimal(value) and f.number.unit == "ms/token" and f.metric == "tpot"
            for f in facts
        )
    claim = (
        "MTBench 测试 TPOT（ms）：BS 1：基线 6.3 / EAGLE 3.98 / DSD 3.98。"
        "在 MTBench 剖析、InstructCoder 测试的迁移实验中，"
        "BS 128 时基线 12.69 / EAGLE 11.55 / DSD 11.85 / DSD+运行时接受率 11.43，"
        "BS 256 时 21.19 / 21.5 / 21.07 / 21.07，说明加入运行时接受率带来小幅改善。"
    )
    assert unsupported(SOURCE_32374, claim) == []
    for old, new in [("11.43", "99.99"), ("12.69", "99.98"), ("21.19", "99.97")]:
        invalid = claim.replace(old, new)
        assert unsupported(SOURCE_32374, invalid) == ["effects_and_limits"]
        failures = numeric.unbound_claim_facts(invalid, SOURCE_32374)
        assert any(
            f.number.value == Decimal(new) and f.metric == "tpot" and sentence
            for f, sentence in failures
        )
    assert unsupported(SOURCE_32374, "TPOT 为 11.43 ms") == []
    assert unsupported(SOURCE_32374, "TTFT 为 11.43 ms") == ["effects_and_limits"]


def test_round9_explicit_metric_caption_binds_every_scheme_list_arm():
    claim = "TPOT（ms）：基线 12.69 / EAGLE 11.55 / DSD 11.85 / DSD+运行时接受率 11.43"
    assert unsupported(SOURCE_32374, claim) == []
    assert unsupported(SOURCE_32374, claim.replace("11.43", "99.99")) == ["effects_and_limits"]


def test_round9_post_table_caption_does_not_label_unrelated_tables_or_parameters():
    source = (
        SOURCE_32374 + "\n| Config | Batch | Tokens |\n|---|---|---|\n| BS 512 | 99.99 | 12345 |"
    )
    for claim in ("TPOT 为 99.99", "TPOT 为 12345", "TPOT 为 128"):
        assert unsupported(source, claim) == ["effects_and_limits"]
    source = "| Batch | Vanilla | EAGLE |\n|---|---|---|\n| BS 128 | 12.69 | 11.43 |\nAbove measures TPOT (ms). Lower is better."
    assert unsupported(source, "TPOT 为 11.43 ms") == []
    assert unsupported(
        source.replace("Above measures TPOT (ms).", "Unrelated notes."), "TPOT 为 11.43 ms"
    ) == ["effects_and_limits"]


@pytest.mark.parametrize(
    "label",
    [
        "配对自举置信区间",
        "配对重启自举区间",
        "配对重启自举置信区间",
        "自举置信区间",
        "自举区间",
        "自助法置信区间",
        "自助法区间",
        "置信水平",
        "置信度",
        "置信区间",
        "CI",
        "confidence interval",
        "confidence level",
        "paired bootstrap interval",
        "paired-restart bootstrap interval",
    ],
)
@pytest.mark.parametrize("before", [False, True])
def test_round9_bootstrap_coverage_is_metadata_on_either_side(label, before):
    coverage = f"{label} 95%" if before else f"95% {label}"
    sentence = f"报告了 1K–1M 共 11 个长度点的 TTFT/TPOT/总吞吐及 {coverage}"
    assert not [n for n in numeric._numbers(sentence) if n.unit == "%"]
    assert unsupported(SOURCE_54951, sentence) == []
    assert unsupported(SOURCE_54951, sentence + "；TTFT 降低 95%") == ["effects_and_limits"]
    assert unsupported(SOURCE_54951, sentence + "；TTFT 降低 2.84%") == ["effects_and_limits"]
    assert unsupported(SOURCE_54951, sentence + "；TTFT 区间 [-8.18, +2.24]%") == []
    assert unsupported(SOURCE_54951, sentence + "；TTFT 区间 [-8.19, +2.24]%") == [
        "effects_and_limits"
    ]


@pytest.mark.parametrize("modifier", ["自举", "重启", "配对重启自举"])
def test_round9_bootstrap_clause_qualifies_interval_coverage(modifier):
    assert unsupported(SOURCE_54951, f"TPOT 的{modifier} 95% 区间包含零") == []


@pytest.mark.parametrize("conjunction", ["though", "although", "while", "whereas", "而"])
@pytest.mark.parametrize("unit", ["ns", "us", "ms", "s"])
def test_round9_elliptical_percentile_timing_preserves_metric_and_direction(conjunction, unit):
    source = SOURCE_59209.replace("though", conjunction).replace(" ms", f" {unit}")
    facts = [
        f
        for f in numeric._source_facts(source)
        if f.number.value in {Decimal("43.37"), Decimal("53.62")}
    ]
    assert len(facts) == 2
    assert {(f.metric, f.number.unit, f.direction) for f in facts} == {("tpot", f"{unit}/token", 1)}
    assert unsupported(source, f"P95 ITL 从 43.37 {unit} 升至 53.62 {unit}") == []
    for claim in (
        f"P95 ITL 从 53.62 {unit} 降至 43.37 {unit}",
        f"P95 TTFT 从 43.37 {unit} 升至 53.62 {unit}",
        f"P95 ITL 从 43.38 {unit} 升至 53.62 {unit}",
    ):
        assert unsupported(source, claim) == ["effects_and_limits"]


@pytest.mark.parametrize("separator", [",", "，"])
@pytest.mark.parametrize(
    "qualifier",
    [
        "P50",
        "P95",
        "P99",
        "P99.9",
        "mean",
        "median",
        "avg",
        "average",
        "max",
        "min",
        "均值",
        "平均",
        "中位数",
        "最大",
        "最小",
    ],
)
def test_round9_comma_percentiles_inherit_timing_only(separator, qualifier):
    source = f"ITL p50 12.97 ms{separator} {qualifier} 43.37 / 53.62 ms"
    facts = list(numeric._source_facts(source))
    assert len(facts) == 3
    assert all(f.metric == "tpot" and f.number.unit == "ms/token" for f in facts)
    assert unsupported(source, "P95 ITL 为 43.37 ms 和 53.62 ms") == []
    assert unsupported(source, "P95 TTFT 为 43.37 ms") == ["effects_and_limits"]
    assert unsupported(SOURCE_67863, "TTFT为371秒") == ["effects_and_limits"]


@pytest.mark.parametrize(
    "source",
    [
        "ITL p50 12.97 ms, other run 43.37 / 53.62 ms",
        "ITL p50 12.97 ms; P95 43.37 / 53.62 ms",
        "ITL p50 12.97 ms. P95 43.37 / 53.62 ms",
        "Throughput improved, though P95 rose from 43.37 to 53.62 ms",
        "ITL p50 12.97 ms, TTFT P95 43.37 / 53.62 ms",
    ],
)
def test_round9_elliptical_timing_needs_local_timing_context(source):
    assert unsupported(source, "P95 ITL 为 53.62 ms") == ["effects_and_limits"]


@pytest.mark.parametrize("wrapper", ["{}", "```text\n{}\n```", "```\n{}\n```"])
def test_round9_bare_source_metrics_include_integers_and_ordered_directions(wrapper):
    source = wrapper.format(SOURCE_12368)
    facts = list(numeric._source_dimensionless_metric_facts(source))
    assert [(f.number.value, f.metric, f.direction) for f in facts] == [
        (Decimal("534"), "throughput", 1),
        (Decimal("652"), "throughput", 1),
        (Decimal("63637"), "ttft", -1),
        (Decimal("44785"), "ttft", -1),
        (Decimal("83.9"), "tpot", -1),
        (Decimal("80"), "tpot", -1),
    ]
    assert unsupported(source, CLAIM_12368) == []


@pytest.mark.parametrize(
    "original,fabricated", [("534", "999999"), ("83.9", "999.9"), ("44785", "12345")]
)
def test_round9_bare_claim_tampering_returns_the_actual_unbound_number(original, fabricated):
    invalid = CLAIM_12368.replace(original, fabricated)
    assert unsupported(SOURCE_12368, invalid) == ["effects_and_limits"]
    failures = numeric.unbound_claim_facts(invalid, SOURCE_12368)
    assert any(f.number.value == Decimal(fabricated) and sentence for f, sentence in failures)


@pytest.mark.parametrize(
    "claim",
    [
        "输出吞吐从 652 降至 534",
        "首 token 延迟（ttft）从 534 升至 652",
        "TPOT 从 80 升至 83.9",
        "接受率为 534",
    ],
)
def test_round9_bare_claims_cannot_reverse_or_relabel_source_measurements(claim):
    assert unsupported(SOURCE_12368, claim) == ["effects_and_limits"]
    assert numeric.unbound_claim_facts(claim, SOURCE_12368)


@pytest.mark.parametrize(
    "source,claim",
    [
        ("Throughput increased from 534 to 652.", "输出吞吐从 534 升至 652"),
        ("TTFT from 2502 to 1850 ms.", "TTFT 从 2502 到 1850"),
        ("TTFT from 2502 to 1850 ms.", "TTFT（s）从 2.502 到 1.850"),
        ("QPS: 1.7322 -> 1.8392", "QPS 从 1.7322 升至 1.8392"),
        ("TTFT 10 ms, QPS=1.7322 -> 1.8392", "QPS 从 1.7322 升至 1.8392"),
        ("| Scenario | TTFT |\n|---|---|\n| A | 2502 -> 1850 |", "TTFT 从 2502 到 1850"),
    ],
)
def test_round9_bare_measurements_match_same_metric_literal_or_explicit_scale(source, claim):
    assert unsupported(source, claim) == []
    assert unsupported(
        source,
        claim.replace("1850", "1851")
        .replace("1.850", "1.851")
        .replace("652", "653")
        .replace("1.8392", "1.8393"),
    ) == ["effects_and_limits"]


@pytest.mark.parametrize(
    "metadata",
    [
        "128 token",
        "65 对",
        "3 次",
        "16 个",
        "18 条",
        "32 提示",
        "3 个候选",
        "v0.26.0",
        "0.26.0",
        "9.2.1",
        "版本 3.1",
        "Llama 3.1 8B",
        "8B",
        "32B",
        "4B",
        "#12368",
        "2026-11-19",
        "BS 128",
        "bs 128",
        "batch 128",
        "批大小 128",
        "批次规模 128",
        "并发 128",
        "concurrency 128",
        "并发数 128",
        "TP=1",
        "PP=1",
        "DP=1",
        "EP=1",
        "PCP=2",
        "DCP=1",
        "K=3",
        "N=3",
        "C=1",
        "QPS=3",
        "seed 42",
        "temp 0",
        "temperature=0",
        "top-p 0.9",
        "top-k 3",
        "长度 128",
        "len 128",
        "max_model_len 32768",
        "阈值 128",
        "threshold 128",
        "预算 128",
        "budget 128",
        "利用率 0.9",
        "utilization 0.9",
        "区间 128",
        "范围 128",
        "提示 128",
        "请求 128",
        "轮 3",
        "步 3",
        "层 3",
        "头 3",
        "卡 3",
        "张 3",
        "根 3",
        "组 3",
        "项 3",
        "第 3",
        "点 3",
    ],
)
def test_round9_bare_workload_configuration_and_counts_are_not_measurements(metadata):
    text = f"TTFT {metadata}"
    assert numeric.unbound_claim_facts(text, "No measurements supplied.") == []
    assert list(numeric._source_dimensionless_metric_facts(text)) == []
    assert unsupported(text, "TTFT 为 999999") == ["effects_and_limits"]


@pytest.mark.parametrize("prompts", ["Prompt", "Prompts"])
@pytest.mark.parametrize("seeds", ["Seed", "Seeds"])
def test_round9_dimensionless_table_rows_do_not_promote_parameter_columns(prompts, seeds):
    source = (
        f"| Metric | Before | After | {prompts} | {seeds} |\n|---|---|---|---|---|\n"
        "| Acceptance rate | 0.1 | 0.2 | 32 | 42 |"
    )
    facts = list(numeric._source_dimensionless_metric_facts(source))
    assert [f.number.value for f in facts] == [Decimal("0.1"), Decimal("0.2")]
    assert unsupported(source, "接受率为 32") == ["effects_and_limits"]
    assert unsupported(source, "接受率为 42") == ["effects_and_limits"]


def test_round9_details_cover_all_failure_kinds_and_preserve_sentence_offsets():
    source = SOURCE_12368 + "\nAcceptance rate is 0.14804.\nTTFT is 10 ms."
    text = "输出吞吐为 999999；接受率为 0.99999；TTFT 为 11 ms"
    failures = numeric.unbound_claim_facts(text, source)
    assert {(f.number.value, f.metric) for f, _ in failures} == {
        (Decimal("999999"), "throughput"),
        (Decimal("0.99999"), "acceptance"),
        (Decimal("11"), "ttft"),
    }
    for fact, sentence in failures:
        assert sentence[fact.number.start : fact.number.end].strip() == fact.number.raw
    assert unsupported(source, text) == ["effects_and_limits"]
    graph_source = "Base graph → MTP graph: C1 37.924→82.598 tok/s."
    assert numeric.unbound_claim_facts("MTP 吞吐从 37.924 升至 82.598 tok/s", graph_source)
    assert numeric.unbound_claim_facts("GPU 显存利用率 0.9", "") == []


@pytest.fixture(scope="module")
def r8_report():
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r8/report.json"
    if not path.is_file():
        pytest.skip("R8 offline report is not present in this checkout")
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("source_id", ["pr-vllm-32374", "pr-vllm-54951", "pr-vllm-59209"])
def test_round9_read_only_r8_rejected_drafts_and_adversarial_claims(r8_report, source_id):
    source = next(p for p in r8_report["pullRequests"] if p["id"] == source_id)
    diagnostics = [
        d
        for d in r8_report["review"]["diagnostics"]
        if d.get("sourceId") == source_id and d.get("rejectedDraft")
    ]
    assert {d["attempt"] for d in diagnostics} == {1, 2}
    for diagnostic in diagnostics:
        progress = _r7_progress(diagnostic["rejectedDraft"])
        if source_id == "pr-vllm-59209" and diagnostic["attempt"] == 1:
            # Attempt 1 has other, genuinely ambiguous/wrong metric claims.
            # Its P95 sentence is the valid assertion repaired in this round.
            sentences = [
                d["sentence"]
                for d in diagnostic["unboundDetails"]
                if d["raw"] in {"43.37 ms", "53.62 ms"}
            ]
            assert sentences
            for sentence in sentences:
                assert unsupported(source["summary"], sentence) == []
        else:
            assert unsupported_numeric_fields(progress, source) == [], (
                source_id,
                diagnostic["attempt"],
            )
            for field, text in progress.items():
                assert numeric.unbound_claim_facts(text, source["summary"]) == [], field
        for claim in {
            "pr-vllm-32374": ["TPOT 为 99.99", "TTFT 为 11.43 ms"],
            "pr-vllm-54951": ["TTFT 降低 95%", "TTFT 降低 2.84%", "TTFT 区间 [-8.19, +2.24]%"],
            "pr-vllm-59209": [
                "P95 ITL 从 53.62 ms 降至 43.37 ms",
                "P95 TTFT 从 43.37 ms 升至 53.62 ms",
            ],
        }[source_id]:
            assert unsupported(source["summary"], claim) == ["effects_and_limits"]
            assert numeric.unbound_claim_facts(claim, source["summary"])
        if source_id == "pr-vllm-32374":
            assert "11.43" in progress["effects_and_limits"]
            invalid = progress | {
                "effects_and_limits": progress["effects_and_limits"].replace("11.43", "99.99")
            }
            assert unsupported_numeric_fields(invalid, source) == ["effects_and_limits"]
            assert numeric.unbound_claim_facts(invalid["effects_and_limits"], source["summary"])


def test_round9_read_only_r8_all_eight_surviving_cards(r8_report):
    sources = {p["id"]: p for p in r8_report["pullRequests"]}
    cards = r8_report["prCards"]
    assert {c["prId"] for c in cards} == {
        "pr-vllm-ascend-22045",
        "pr-vllm-54627",
        "pr-vllm-ascend-20485",
        "pr-vllm-29184",
        "pr-vllm-ascend-12368",
        "pr-vllm-ascend-21892",
        "pr-vllm-ascend-21688",
        "pr-vllm-ascend-15851",
    }
    for card in cards:
        progress, source = _r7_progress(card), sources[card["prId"]]
        assert unsupported_numeric_fields(progress, source) == [], card["prId"]
        assert all(
            not numeric.unbound_claim_facts(text, source["summary"]) for text in progress.values()
        )


@pytest.mark.parametrize(
    "original,fabricated", [("534", "999999"), ("83.9", "999.9"), ("44785", "12345")]
)
def test_round9_read_only_r8_surviving_bare_card_rejects_tampering(r8_report, original, fabricated):
    source = next(p for p in r8_report["pullRequests"] if p["id"] == "pr-vllm-ascend-12368")
    card = next(c for c in r8_report["prCards"] if c["prId"] == source["id"])
    progress = _r7_progress(card)
    assert original in progress["effects_and_limits"]
    invalid = progress | {
        "effects_and_limits": progress["effects_and_limits"].replace(original, fabricated)
    }
    assert unsupported_numeric_fields(invalid, source) == ["effects_and_limits"]
    failures = numeric.unbound_claim_facts(invalid["effects_and_limits"], source["summary"])
    assert any(f.number.value == Decimal(fabricated) for f, _ in failures)


def test_round10_percent_ranges_and_local_metric_direction():
    source = (
        "End to end on a device: 2.5 to 4.5 percent lower mean time to first token (TTFT) "
        "on 4K and 8K prompts at TP1 with up to 1.4 percent more throughput; "
        "mean TTFT within 1 percent at TP4. "
        "Steps lose up to 7 percent of the conv's GPU time. "
        "Repetitions differ by up to 2.6 percent in mean TTFT."
    )
    facts = list(numeric._source_facts(source))
    assert [(str(f.number.value), f.metric, f.direction) for f in facts] == [
        ("2.5", "ttft", -1),
        ("4.5", "ttft", -1),
        ("1.4", "throughput", 1),
        ("1", "ttft", 0),
        ("7", "latency", 0),
        ("2.6", "ttft", 0),
    ]
    assert [n.unit for n in numeric._numbers("2.5 to 4.5 percent")] == ["%", "%"]
    claim = (
        "TTFT 降低 2.5%–4.5%；吞吐提升 1.4%；平均 TTFT 差异在 1% 内；"
        "会损失最多约 7% 的卷积 GPU 时间；TTFT 相差最多 2.6%"
    )
    assert unsupported(source, claim) == []
    for invalid in ["TTFT 提升 1.4%", "吞吐降低 1.4%", "TTFT 升高 2.5%", "吞吐提升 2.5%"]:
        assert unsupported(source, invalid) == ["effects_and_limits"]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("TTFT lower by 2.5% with throughput higher by 1.4%", [("ttft", -1), ("throughput", 1)]),
        ("throughput higher by 1.4% with TTFT lower by 2.5%", [("throughput", 1), ("ttft", -1)]),
        ("TTFT improved by 2.5% and 1.4% more throughput", [("ttft", -1), ("throughput", 1)]),
        ("latency 3% lower; throughput no more than 2.6%", [("latency", -1), ("throughput", 0)]),
    ],
)
def test_round10_direction_stays_with_its_own_metric(text, expected):
    assert [(f.metric, f.direction) for f in numeric._source_facts(text)] == expected


@pytest.mark.parametrize(
    "suffix", [" lower mean TTFT", " more throughput", " of the conv's GPU time"]
)
def test_round10_immediate_post_metric_does_not_cross_numbers_or_clause_boundaries(suffix):
    assert numeric._immediate_post_metric(suffix)
    for prefix in [" 4 ", ": ", "; ", ", ", " arbitrary explanation "]:
        assert numeric._immediate_post_metric(prefix + suffix) is None


@pytest.mark.parametrize("marker", ["~", "≈", "约"])
def test_round10_approximate_transition_does_not_poison_following_table_units(marker):
    source = (
        "| Change | Workload | Result |\n|---|---|---|\n"
        f"| Early exit | case A | 479.8 → {marker}323 µs (~−33%) |\n"
        "| Fusion | case B | 137.4 → 125.1 µs (−9.0%) |\n"
        "| Reduction | case C | 0.181 → 0.145 ms (−19.9%) |\n"
        "The measurement was calibrated against msprof Task Duration within 0.06%."
    )
    assert (
        unsupported(
            source, "479.8→约 323 µs（−33%）；0.181→0.145 ms（−19.9%）；校准误差在 0.06% 内。"
        )
        == []
    )
    for invalid in ["479.8 µs 升至 323 µs", "326 µs", "0.181→0.945 ms", "校准误差为 0.96%"]:
        assert unsupported(source, invalid) == ["effects_and_limits"]
    assert [(n.value, n.unit) for n in numeric._cell_numbers(f"~479.8 → {marker}323 µs")] == [
        (Decimal("479.8"), "us"),
        (Decimal("323"), "us"),
    ]


@pytest.mark.parametrize(
    "word", ["regain", "dropout", "unimproved", "regression_test", "worsening_config"]
)
def test_round10_numeric_direction_patterns_do_not_match_partial_words(word):
    assert not any(
        p.search(word) for p in (numeric._IMPROVEMENT, numeric._DECREASE, numeric._REGRESSION)
    )


def test_round10_wall_clock_and_gpu_time_table_aliases():
    source = (
        "| Workload | stock ms | planar ms | speedup, wall-clock | speedup, GPU time |\n"
        "|---|---|---|---|---|\n| example | 2.148 | 1.027 | 2.09x | 2.10x |"
    )
    facts = list(numeric._source_facts(source))
    for value in ("2.09", "2.10"):
        assert any(
            f.number.value == Decimal(value) and f.metric == "latency" and f.direction == -1
            for f in facts
        )
    assert (
        unsupported(source, "墙钟加速 2.09x、GPU 时间加速 2.10x；墙钟从 2.148 ms 降至 1.027 ms")
        == []
    )
    assert unsupported(source, "吞吐提升 2.09x") == ["effects_and_limits"]
    for label in (
        "wall-clock",
        "wall clock",
        "wall-clock time",
        "墙钟",
        "墙钟时间",
        "gpu time",
        "gpu 时间",
    ):
        assert numeric._metric(label) == "latency"


@pytest.mark.parametrize(
    "op,values,expected",
    [
        ("<", ("0.51", "0.79"), True),
        ("<=", ("1.0",), True),
        ("≤", ("1.0",), True),
        ("低于", ("0.51",), True),
        ("小于", ("0.61",), True),
        ("不足", ("0.95",), True),
        ("below", ("0.79",), True),
        ("under", ("0.79",), True),
        ("less than", ("0.79",), True),
        ("不超过", ("1.0",), True),
        ("不高于", ("1.0",), True),
        ("at most", ("1.0",), True),
        ("<", ("1.0",), False),
        ("低于", ("1.5", "2.0"), False),
        (">", ("1.5",), True),
        (">=", ("1.0",), True),
        ("≥", ("1.0",), True),
        ("高于", ("1.5",), True),
        ("大于", ("1.5",), True),
        ("超过", ("1.5",), True),
        ("above", ("1.5",), True),
        ("over", ("1.5",), True),
        ("greater than", ("1.5",), True),
        ("不低于", ("1.0",), True),
        ("不少于", ("1.0",), True),
        ("at least", ("1.0",), True),
        (">", ("1.0",), False),
        ("高于", ("0.51", "0.79"), False),
        (">=", ("0.95",), False),
        ("<=", ("1.05",), False),
    ],
)
def test_round10_parity_comparison_bounds(op, values, expected):
    source = "；".join(f"wall-clock speedup {value}x" for value in values)
    claim = f"墙钟比值 {op} 1.0x"
    assert (unsupported(source, claim) == []) is expected


@pytest.mark.parametrize("suffix,value", [("以下", "0.79"), ("以上", "1.5")])
def test_round10_parity_comparison_postfix_bounds(suffix, value):
    source = f"wall-clock speedup {value}x"
    assert unsupported(source, f"墙钟比值 1.0x {suffix}") == []
    assert unsupported("wall-clock speedup 1.0x", f"墙钟比值 1.0x {suffix}") == [
        "effects_and_limits"
    ]


def test_round10_parity_bounds_do_not_borrow_metrics_intervals_or_arbitrary_thresholds():
    source = "wall-clock speedup 0.51x; wall-clock speedup 0.79x"
    for claim in ["低于 0.4x", "低于 2.0x", "吞吐低于 1.0x", "墙钟比值高于 1.0x"]:
        assert unsupported(source, claim) == ["effects_and_limits"]
    assert unsupported("speedup 0.51x", "墙钟低于 1.0x") == ["effects_and_limits"]
    sentence = "墙钟 < 1.0x"
    claim = numeric._fact(numeric._numbers(sentence)[0], sentence)
    interval = numeric._Fact(rules.extract_numbers("0.51x")[0], "latency", interval=True)
    assert numeric._comparison_bound_matches(claim, sentence, [interval]) is False
    for sentence in ["墙钟 1.0x", "墙钟低于 0.4x", "墙钟提升 1%"]:
        claim = numeric._fact(numeric._numbers(sentence)[0], sentence)
        assert numeric._comparison_bound_matches(claim, sentence, []) is None


@pytest.mark.parametrize(
    "condition",
    [
        "在并发 44 ",
        "并发 44 ",
        "在 batch 32 下",
        "在 BS 128 时",
        "在 TP4 下",
        "在 4K 长度下",
        "at concurrency 44 ",
        "at batch size 32 ",
        "at bs 128 ",
        "for batch 32 ",
        "under concurrency 48 ",
    ],
)
def test_round10_bare_metric_condition_requires_explicit_value_lead(condition):
    lead = "from " if condition.isascii() else "从 "
    source = f"p90 interactivity（tok/s/user）{condition}{lead}11.94 to 17.28"
    facts = list(numeric._source_dimensionless_metric_facts(source))
    assert [(f.number.value, f.metric) for f in facts] == [
        (Decimal("11.94"), "throughput"),
        (Decimal("17.28"), "throughput"),
    ]
    assert unsupported(source, source) == []
    assert unsupported(source, source.replace("11.94", "9.94")) == ["effects_and_limits"]
    unlabelled = f"interactivity {condition}11.94"
    assert list(numeric._source_dimensionless_metric_facts(unlabelled)) == []
    assert numeric.unbound_claim_facts(unlabelled, "") == []


@pytest.mark.parametrize("separator", ["、", " and ", "与", ",", "，"])
@pytest.mark.parametrize("annotation", ["", "（+44.7%）", " (+44.7%)"])
def test_round10_bare_metric_chained_conditions_bind_both_source_and_claim(separator, annotation):
    source = (
        "p90 interactivity（tok/s/user）在并发 44 从 11.94 升至 17.28"
        f"{annotation}{separator}并发 48 从 11.32 升至 16.33"
    )
    assert {
        (f.number.value, f.metric) for f in numeric._source_dimensionless_metric_facts(source)
    } == {(Decimal(v), "throughput") for v in ("11.94", "17.28", "11.32", "16.33")}
    assert unsupported(source, source) == []
    for old, new in [("11.94", "9.94"), ("17.28", "9.28"), ("11.32", "9.32"), ("16.33", "9.33")]:
        failures = numeric.unbound_claim_facts(source.replace(old, new), source)
        assert any(f.number.value == Decimal(new) and f.metric == "throughput" for f, _ in failures)
        assert not any(f.number.value in {Decimal(44), Decimal(48)} for f, _ in failures)


def test_round10_chained_bare_metrics_do_not_cross_conflicting_labels_or_unrelated_prose():
    for source in [
        "interactivity 从 11.94 升至 17.28、TTFT 并发 48 从 11.32 升至 16.33",
        "interactivity 从 11.94 升至 17.28、并发 48 11.32",
        "interactivity 测试设置调整之后从 11.94 升至 17.28",
    ]:
        facts = list(numeric._source_dimensionless_metric_facts(source))
        assert not any(
            f.number.value == Decimal("11.32") and f.metric == "throughput" for f in facts
        )
    metadata = "interactivity batch 128、并发 44、并发 48、间隔 25、窗口 64、利用率 0.9、v0.26.0"
    assert list(numeric._source_dimensionless_metric_facts(metadata)) == []
    assert numeric.unbound_claim_facts(metadata, "") == []


@pytest.fixture(scope="module")
def r9_report():
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r9/report.json"
    if not path.is_file():
        pytest.skip("R9 offline report is not present in this checkout")
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("source_id", ["pr-vllm-ascend-21394", "pr-vllm-66884"])
def test_round10_read_only_r9_both_rejected_attempts_and_adversarial_claims(r9_report, source_id):
    source = next(p for p in r9_report["pullRequests"] if p["id"] == source_id)
    diagnostics = [
        d
        for d in r9_report["review"]["diagnostics"]
        if d.get("sourceId") == source_id and d.get("rejectedDraft")
    ]
    assert {d["attempt"] for d in diagnostics} == {1, 2}
    for diagnostic in diagnostics:
        progress = _r7_progress(diagnostic["rejectedDraft"])
        assert numeric.unsupported_fields(progress, source, progress) == [], diagnostic["attempt"]
        assert all(not numeric.unbound_claim_facts(t, source["summary"]) for t in progress.values())
    invalid_claims = {
        "pr-vllm-ascend-21394": ["326 µs", "0.181 ms 升至 0.145 ms", "校准偏差为 0.96%"],
        "pr-vllm-66884": [
            "TTFT 提升 1.4%",
            "吞吐降低 1.4%",
            "TTFT 升高 2.5%",
            "吞吐提升 2.5%",
            "墙钟加速 9.09x",
            "墙钟比值低于 0.4x",
            "吞吐低于 1.0x",
        ],
    }
    for claim in invalid_claims[source_id]:
        assert numeric.unbound_claim_facts(claim, source["summary"]), claim


def test_round10_read_only_r9_all_eight_surviving_cards(r9_report):
    sources = {p["id"]: p for p in r9_report["pullRequests"]}
    assert len(r9_report["prCards"]) == 8
    for card in r9_report["prCards"]:
        progress, source = _r7_progress(card), sources[card["prId"]]
        assert numeric.unsupported_fields(progress, source, progress) == [], card["prId"]


@pytest.mark.parametrize(
    "source_id,original,fabricated,metric",
    [
        ("pr-vllm-54627", "11.94", "9.94", "throughput"),
        ("pr-vllm-54627", "17.28", "9.28", "throughput"),
        ("pr-vllm-54627", "11.32", "9.32", "throughput"),
        ("pr-vllm-54627", "16.33", "9.33", "throughput"),
        ("pr-vllm-54163", "0.14804", "9.14804", "acceptance"),
    ],
)
def test_round10_read_only_r9_tampering_reports_exact_fabricated_value(
    r9_report, source_id, original, fabricated, metric
):
    source = next(p for p in r9_report["pullRequests"] if p["id"] == source_id)
    card = next(c for c in r9_report["prCards"] if c["prId"] == source_id)
    progress = _r7_progress(card)
    assert original in progress["effects_and_limits"]
    progress["effects_and_limits"] = progress["effects_and_limits"].replace(original, fabricated)
    assert numeric.unsupported_fields(progress, source, progress) == ["effects_and_limits"]
    failures = numeric.unbound_claim_facts(progress["effects_and_limits"], source["summary"])
    assert any(f.number.value == Decimal(fabricated) and f.metric == metric for f, _ in failures)
    assert not any(f.number.value in {Decimal(44), Decimal(48), Decimal(128)} for f, _ in failures)


@pytest.mark.parametrize(
    "original,fabricated", [("534", "99999"), ("83.9", "99.9"), ("44785", "2345")]
)
def test_round10_read_only_r8_bare_tampering_remains_detected(r8_report, original, fabricated):
    source = next(p for p in r8_report["pullRequests"] if p["id"] == "pr-vllm-ascend-12368")
    card = next(c for c in r8_report["prCards"] if c["prId"] == source["id"])
    progress = _r7_progress(card)
    assert original in progress["effects_and_limits"]
    progress["effects_and_limits"] = progress["effects_and_limits"].replace(original, fabricated)
    assert numeric.unsupported_fields(progress, source, progress) == ["effects_and_limits"]
    failures = numeric.unbound_claim_facts(progress["effects_and_limits"], source["summary"])
    assert any(f.number.value == Decimal(fabricated) for f, _ in failures)
    assert not any(f.number.value == Decimal(128) for f, _ in failures)
