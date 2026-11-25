"""Protect comparisons whose complete experimental context can be read verbatim."""

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from sage_vllm_daily.contracts.editorial import SourceRef

_VALUE = r"\d+(?:\.\d+)?\s*(?:ms|s)"
_BURST = re.compile(
    rf"A single uncapped burst of (?P<loads>[\d,]+) loads takes (?P<main>{_VALUE}) on main, "
    rf"(?P<prior>{_VALUE}) with #(?P<pr>\d+) and (?P<current>{_VALUE}) with this PR\.",
    re.I,
)
_PROFILE = re.compile(
    r"Exact launch-count reduction \(profile window, N=(?P<first>\d+) and N=(?P<second>\d+) identical\):"
    r"[^\r\n]*?\(the (?P<format>[A-Z][A-Z0-9]+) activation quant\)"
    r"\s*\*{0,2}(?P<before>\d+)\s*(?:->|→)\s*(?P<after>\d+) per decode step\b",
)
_NOISE = re.compile(
    r"Only N=(?P<first>\d+) \(-[\d.]+%\) and N=(?P<second>\d+) \(-[\d.]+%\) are outside the noise band;"
    r" the rest is within it[^\r\n]*?I therefore do not claim a specific end-to-end gain for this PR;",
)
_TTFT_TABLE = re.compile(
    r"^\| Tensor Parallelism (?=[^\r\n]*\| Mean TTFT \(ms\) \|)\|[^\r\n]+\r?\n"
    r"\|[ :|\-]+\r?\n(?:\|[^\r\n]+(?:\r?\n|$))+",
    re.M,
)
_WORKLOAD = re.compile(
    r"(?P<pixels>\d+\s*[×x]\s*\d+) images, (?P<input>\d+) input tokens, (?P<output>\d+) output tokens"
)
_WAKE_HITS = re.compile(
    r"^\| replay after wake-up \| default \| `clear_connector_cache=false` \|\s*\n"
    r"\|[|:\- ]+\n\| external prefix-cache hits \| \*\*([\d,]+)\*\* / ([\d,]+) "
    r"\| \*\*([\d,]+)\*\* / \2 \|",
    re.M,
)
_WAKE_SCOPE = re.compile(r"(?:\d+x )?(GB\d+)[^\r\n]*on the nightly image")
_WAKE_LOAD = re.compile(r"(\d+) concurrent completions")
_WAKE_LIMIT = re.compile(
    r"latency column is indicative only[^.]*two arms run in sequence[^.]*share prompts", re.S
)
_ALIGNMENT_HITS = re.compile(
    r"With PMU (?P<pmu>\d+), a (?P<input>\d+)-token prompt split at [^.]+\. "
    r"A warm repeat hit (?P<before>\d+) tokens,[^.]+\. The fix restores the (?P<after>\d+)-token hit "
    r"for the (?P=input)-token prompt\."
)
_TRANSFER_FAILURE = re.compile(
    r"At (\d+) input tokens, both builds hit the same P-side (\w+) transfer-mapping IndexError\. "
    r"That case is not fixed by this PR\."
)
_RELOAD_JOINT = re.compile(
    r"This PR's head \(`[^`]+`\) with (?P<prior>#\d+) \(`[^`]+`\) applied, (?P<model>[\w.-]+)\*\* "
    r"\((?P<hardware>GB\d+), TP(?P<parallel>\d+), `VLLM_RELOAD_MODE=direct`, \d+ questions, "
    r"(?P<updates>\d+) updates;[^\r\n]*?\)\. Differing expert parameters are (?P<count>\d+) "
    r"on every rank after every update\."
)


@dataclass(frozen=True)
class Benchmark:
    metric: str
    condition: str
    readings: tuple[tuple[str, str], ...]
    sources: tuple[SourceRef, ...]
    limit: str = ""
    conditioned_readings: bool = False

    def render(self):
        if self.conditioned_readings:
            values = "，".join(f"在 {label}时{reading}" for label, reading in self.readings)
        else:
            values = "为" + "、".join(
                f"{label} {reading}".strip() for label, reading in self.readings
            )
        return f"{self.condition}，{self.metric}{values}。{self.limit}"


def _time(value):
    reading, unit = re.fullmatch(r"([\d.]+)\s*(ms|s)", value, re.I).groups()
    return reading + (" 毫秒" if unit.casefold() == "ms" else " 秒")


def _parallel_ttft(source_id, source):
    table = _TTFT_TABLE.search(source)
    if table is None:
        return None
    header = source[: table.start()].rsplit("\n## ", 1)[-1]
    hardware = re.search(r"\*\*Hardware:\*\* (TPU [\w.-]+)", header)
    model = re.search(r"\*\*Model:\*\* `(?:[^`/]+/)?([A-Za-z]+-\d+(?:\.\d+)?)[-`]", header)
    workload = _WORKLOAD.search(header)
    if not (hardware and model and workload):
        return None
    lines = table[0].splitlines()
    index = lines[0].split("|").index(" Mean TTFT (ms) ")
    readings = []
    for line in lines[2:]:
        cells = line.split("|")
        parallel = re.fullmatch(r"\s*\*{0,2}TP=(\d+)\*{0,2}\s*", cells[1])
        duration = (
            re.fullmatch(r"\s*\*{0,2}([\d,]+(?:\.\d+)?) ms\*{0,2}\s*", cells[index])
            if len(cells) > index
            else None
        )
        if not (parallel and duration):
            return None
        seconds = Decimal(duration[1].replace(",", "")) / 1000
        reading = (
            f"约 {seconds.quantize(Decimal('1'), rounding=ROUND_HALF_UP)} 秒"
            if seconds >= 10
            else _time(duration[1].replace(",", "") + " ms")
        )
        readings.append((f"{parallel[1]} 路张量并行", reading, line))
    if len(readings) < 2:
        return None
    return Benchmark(
        metric="平均首词元等待",
        condition=(
            f"在 {hardware[1]} 上用 {model[1][0].upper() + model[1][1:]} 测试 {workload['pixels']} 图像、"
            f"{workload['input']} 个输入词元和 {workload['output']} 个输出词元时"
        ),
        readings=tuple((label, value) for label, value, _ in (readings[0], readings[-1])),
        sources=tuple(
            SourceRef(source_id=source_id, quote=quote)
            for quote in (
                hardware[0],
                model[0],
                workload[0],
                lines[0],
                readings[0][2],
                readings[-1][2],
            )
        ),
        limit="结果限于所测硬件、模型和图文负载。",
        conditioned_readings=True,
    )


def protected_benchmark(sources):
    """Only recognize formats with explicit metrics, conditions and all comparison arms."""
    for source_id, source in sources.items():
        if burst := _BURST.search(source):
            return Benchmark(
                metric="单次调度耗时",
                condition=f"在 {burst['loads']} 个加载的单次不限额突发中",
                readings=(
                    ("主线", _time(burst["main"])),
                    (f"上一版 #{burst['pr']}", _time(burst["prior"])),
                    ("本次", _time(burst["current"])),
                ),
                sources=(SourceRef(source_id=source_id, quote=burst[0]),),
                limit="这组读数衡量调度开销。",
            )
        if profile := _PROFILE.search(source):
            refs = [SourceRef(source_id=source_id, quote=profile[0])]
            limit = ""
            if noise := _NOISE.search(source):
                refs.append(SourceRef(source_id=source_id, quote=noise[0]))
                limit = (
                    f"服务测试中仅请求数为 {noise['first']} 和 {noise['second']} 的批次改善超出波动范围，"
                    "未能确认普遍的端到端提速。"
                )
            return Benchmark(
                metric=f"每个解码步的 {profile['format']} 量化内核启动次数",
                condition=f"在请求数为 {profile['first']} 和 {profile['second']} 的两个实测批次中",
                readings=(
                    ("改动前", profile["before"] + " 次"),
                    ("改动后", profile["after"] + " 次"),
                ),
                sources=tuple(refs),
                limit=limit,
            )
        if table := _parallel_ttft(source_id, source):
            return table
        if (
            (wake := _WAKE_HITS.search(source))
            and (scope := _WAKE_SCOPE.search(source))
            and (load := _WAKE_LOAD.search(source))
            and (limit := _WAKE_LIMIT.search(source))
        ):
            return Benchmark(
                metric="外部前缀缓存命中词元数",
                condition=f"在 {scope[1]} 上重放休眠唤醒前的 {load[1]} 路请求时",
                readings=(
                    ("默认清空后", f"{wake[1]}/{wake[2]}"),
                    ("选择保留后", f"{wake[3]}/{wake[2]}"),
                ),
                sources=tuple(
                    SourceRef(source_id=source_id, quote=m[0]) for m in (wake, scope, load, limit)
                ),
                limit="两组顺序执行并共享提示，延迟读数仅供参考。",
            )
        if (hits := _ALIGNMENT_HITS.search(source)) and (
            failure := _TRANSFER_FAILURE.search(source)
        ):
            return Benchmark(
                metric="前缀缓存命中词元数",
                condition=f"在 PMU 为 {hits['pmu']}、输入 {hits['input']} 个词元的重放测试中",
                readings=(("改动前", hits["before"]), ("改动后", hits["after"])),
                sources=tuple(SourceRef(source_id=source_id, quote=m[0]) for m in (hits, failure)),
                limit=f"输入 {failure[1]} 个词元时仍触发相同的 {failure[2]} 传输映射错误。",
            )
        if reload := _RELOAD_JOINT.search(source):
            return Benchmark(
                metric="各进程每次更新后与冷启动不一致的专家参数数量",
                condition=(
                    f"在 {reload['hardware']} 上以 {reload['parallel']} 路张量并行测试 {reload['model']} 时，"
                    f"本改动与 {reload['prior']} 联合验证了 {reload['updates']} 次直接重载"
                ),
                readings=(("", reload["count"]),),
                sources=(SourceRef(source_id=source_id, quote=reload[0]),),
            )
    return None
