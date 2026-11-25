"""Match a PR's measurements without inventing units for unlabelled numbers.

The shared review parser already handles units, comparison arms and Markdown
tables. Its private helpers are kept behind this small adapter because the
public ``extract_numbers`` API intentionally returns only literal units. Topic
excerpts additionally need metric-labelled rows whose table header was cut off.
"""

import re
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache

from sage_vllm_daily.review import rules
from sage_vllm_daily.review.profile import ReportProfile

_PROFILE = ReportProfile()
_THROUGHPUT_UNITS = {"tok/s", "req/s"}
_CODE = re.compile(r"```(?:diff|patch)\b.*?(?:```|\Z)", re.I | re.S)
_CONNECTOR = re.compile(
    r"\s*(?:降至|升至|增加到|减少到|到|至|和|及|对|to|→|->|[–—~～/、]|(?<!\s)-(?!\s))\s*", re.I
)
_COUNT_FRACTION = re.compile(r"(?<![A-Za-z0-9_.])\d+/\d+(?![A-Za-z0-9_.%])")
_CONTRAST = re.compile(r"\b(?:while|whereas|though|although)\b|而", re.I)
_CLAUSE_BREAK = re.compile(r",(?!\d)|[，;；。!?！？]|" + _CONTRAST.pattern + r"|同时", re.I)
_TIMING_METRICS = {"tpot", "ttft", "latency"}
_PERFORMANCE_METRICS = {*_TIMING_METRICS, "throughput", "acceptance"}
_QUANTILE = re.compile(
    r"\b(?:p\d+(?:\.\d+)?|mean|median|avg|average|max|min)\b|均值|平均|中位数|最大|最小", re.I
)
_ACCEPTANCE_MODIFIER = re.compile(
    r"(?:[+＋]|含|带|加入|启用|结合|采用|使用|基于|\bwith\s+)\s*"
    r"(?:运行时|在线|动态|位置级|runtime\s+)?"
    r"(?:接受率|接受长度|acceptance\s+(?:rate|length))",
    re.I,
)
_CONFIDENCE_LABEL = (
    r"CI\b|confidence(?:\s+interval|\s+level)?\b|"
    r"(?:paired(?:[- ]restart)?\s+)?bootstrap(?:\s+intervals?)?\b|"
    r"(?:配对\s*)?(?:重启\s*)?(?:自举|自助法)(?:置信)?区间|"
    r"(?:配对\s*)?置信区间|置信水平|置信度"
)
_PERCENT_INTERVAL = re.compile(rf"\[\s*{rules._VALUE}\s*,\s*{rules._VALUE}\s*\]\s*[%％]")
_TIME_PER_TOKEN = re.compile(
    rf"(?<![A-Za-z0-9_.]){rules._VALUE}\s*"
    r"(?P<unit>ns|us|μs|µs|ms|s|纳秒|微秒|毫秒|秒)\s*/\s*(?:tokens?|tok)(?![A-Za-z0-9_])",
    re.I,
)
_MULTIPLIER_RANGE_CELL = re.compile(
    rf"(?P<low>{rules._VALUE})\s*[–—-]\s*(?P<high>{rules._VALUE})\s*(?P<unit>[x×])"
    rf"(?:\s*[,，]\s*geomean\s*(?P<mean>{rules._VALUE})\s*[x×])?",
    re.I,
)
_COMPARISON_COLUMN = re.compile(
    r"(?:.*\b(?:on|off)\b|main|base|baseline|before|after|old|new|this pr|optimized|"
    r"median|mean|p\d+(?:\.\d+)?|with both options|基线|优化前|优化后)",
    re.I,
)
_RELATIVE_COLUMN = re.compile(
    r"(?:(?P<prefix>.+?)\s+)?(?:gain|speed.?up|ratio|improvement|change|delta|diff|difference|差异|变化)"
    r"(?:\s*\([^)]*\))?",
    re.I,
)
_CAPTION_RELATIVE_COLUMN = re.compile(
    r"%(?:\s+of)?\s+base(?:line)?|vs\s+base(?:line)?|change|delta|diff|变化|占比", re.I
)
_NON_METRIC_COLUMN = re.compile(
    r"\b(?:input|prompts?|output\s+len|length|tokens?|conc|concurrency|batch|seq|requests?|"
    r"steps?|layers?|heads?|rank|gpu|npu|tp|pp|dp|ep|seeds?|runs?|samples?|size|count|id|"
    r"windows?|intervals?|budgets?|strides?|thresholds?|warmups?|"
    r"name|model|dataset|task|filter|workload|scenario|config|configuration|strategy|"
    r"preset|method|version|key|value|slot|compression|gsm8k|niah|mmlu|gpqa|score)\b",
    re.I,
)
_OPERATION_TIME = re.compile(r"\bper\s+(?:call|layer|(?:decode\s+)?step)\b|每次调用|每层", re.I)
_INLINE_TABLE_SEPARATOR = re.compile(
    r"(?:^|(?<=\s)|(?<=\|)):?-{2,}:?(?:\s*\|\s*:?-{2,}:?){2,}\s*\|?"
)
_MEMORY_SIZE = re.compile(
    r"\b(?:size\s*\d*|saved|total|peak|host|footprint|weight\s+savings?)\b|总计|节省|峰值|占用",
    re.I,
)
_CAPTURE_DURATION = re.compile(
    r"\s+(?:capture|profiling|window|duration|warmup)\b|\s*(?:捕获|采集|窗口|时长)", re.I
)
_EXTRA_METRICS = {
    **rules._METRIC_ALIASES,
    "throughput": (
        *rules._METRIC_ALIASES["throughput"],
        "qps",
        "rps",
        "serving capacity",
        "capacity",
        "goodput",
        "request rate",
        "load",
        "吞吐率",
        "吞吐量",
        "服务容量",
        "容量",
        "请求速率",
    ),
    "latency": (
        *rules._METRIC_ALIASES["latency"],
        "e2e",
        "end-to-end",
        "end to end",
        "wall time",
        "wall",
        "wall-clock",
        "wall clock",
        "wall-clock time",
        "墙钟",
        "墙钟时间",
        "gpu time",
        "gpu 时间",
        "host-time",
        "host time",
        "load time",
        "loading time",
    ),
    "memory": (
        *rules._METRIC_ALIASES["memory"],
        "memory capacity",
        "kv capacity",
        "kv cache capacity",
        "显存容量",
        "内存容量",
        "缓存容量",
    ),
    "acceptance": (
        "acceptance rate",
        "acceptance length",
        "mean acceptance",
        "acceptance comparison",
        "acceptance",
        "接受率",
        "接收率",
        "接受长度",
        "平均接受长度",
    ),
    "accuracy": ("accuracy", "准确率", "正确率"),
    "cache_hit": (
        "prefix-cache hit",
        "prefix cache hit",
        "prefix hit",
        "cache hit",
        "缓存命中率",
        "缓存命中",
        "前缀缓存命中率",
        "前缀缓存命中",
        "前缀命中率",
        "前缀命中",
    ),
}
_IMPROVEMENT = re.compile(r"\b(?:improv[a-z]*|speed.?ups?)\b|改善|负点估计", re.I)
_DECREASE = re.compile(
    r"降低|减少|缩短|下降|降至|降到|降为|降幅|\b(?:reduc[a-z]*|decreas[a-z]*|lower|less|drop(?:s|ped|ping)?)\b",
    re.I,
)
_REGRESSION = re.compile(r"退化|恶化|\b(?:regress[a-z]*|worsen[a-z]*|slower)\b", re.I)
_POST_METRIC_MODIFIER = re.compile(
    r"\s*(?:(?:lower|less|fewer|more|greater|higher|mean|median|average|avg|"
    r"of|the|in|on|per|conv(?:olution)?(?:'s)?|[a-z]+['’]s)\b\s*|的|卷积|平均)*",
    re.I,
)
_METRIC_BRIDGE = re.compile(r"[:：]|\d|\b(?:with|and|for|in|on|at)\b|以及|并|而|与", re.I)
_DIRECTION_BRIDGE = re.compile(r"[:：]|\b(?:with|and|for)\b|以及|并|而|与", re.I)
_POST_COMPARATIVE = re.compile(r"\s*(?P<word>more|greater|higher|less|lower|fewer)\b", re.I)
_APPROXIMATION = re.compile(r"^[~≈约]\s*")
_MEASUREMENT_DENIAL = re.compile(
    r"\b(?:not|never)\s+(?:\w+\s+){0,3}(?:measured|benchmarked|tested|run|supplied|reported|provided)\b|"
    r"\b(?:no|without)\s+(?:\w+\s+){0,2}(?:measurements?|measuring|benchmarks?|speedup|"
    r"measurable|improvement|benefit|(?:performance|test)\s+(?:data|results))\b|"
    r"(?:未|没有|尚无)(?:提供|给出|进行|实际|报告)?(?:测量|测得|测试数据|性能数据|基准结果)|"
    r"未(?:运行|执行|测试|验证)|\b(?:failed|unrun)\b",
    re.I,
)
_BARE_PARAMETER = re.compile(
    r"(?:\b(?:bs|batch(?:\s+size)?|concurrency|prompts?|tokens?|requests?|layers?|heads?|"
    r"tp|pp|dp|ep|pcp|dcp|k|n|c|seed|temp|temperature|top[-_]p|top[-_]k|"
    r"len(?:gth)?|max_\w*|threshold|budget|window|warmup|utilization|version|llama)\b|"
    r"批大小|批次规模|并发数?|长度|阈值|预算|利用率|区间|范围|提示|请求|轮|步|层|头|"
    r"卡|张|根|组|项|第|点|版本|温度|种子|窗口|预热)"
    r"\s*(?:[:：=]|为|是|取|大于|小于|等于|至少|最多)?\s*$",
    re.I,
)
_BARE_METADATA = re.compile(r"#\d+|\b\d{4}-\d{1,2}-\d{1,2}\b|\bv?\d+(?:\.\d+){2,}\b", re.I)
_BARE_VALUE_LEAD = re.compile(
    r"\s*[)）]?\s*(?:[（(][^()（）\d]*[)）]\s*)?"
    r"(?:(?:[:：=]|为|是|从|由|达到|达|升至|降至|提升至|降低至|"
    r"\b(?:is|was|were|of|from|to|at|equals?|increased|decreased|changed|rose|fell|improved|reduced)\b)\s*)+",
    re.I,
)
_BARE_PAIR = re.compile(
    r"\s*(?:→|->|对|to|到|至|升至|升到|降至|降到|降为|提升至|提升到|增加到|减少到)\s*", re.I
)
_BARE_CONDITION = re.compile(
    r"\s*[)）]?\s*(?:[（(][^()（）\d]*[)）]\s*)?"
    r"(?:(?:在\s*)?(?:并发数?|batch(?:\s+size)?|bs|concurrency)\s*\d+"
    r"|在\s*(?:(?:TP|PP|DP|EP)\s*\d+|\d+[KM]\s*长度)"
    r"|(?:at|for|under)\s+(?:concurrency|batch(?:\s+size)?|bs)\s*\d+)"
    r"\s*(?:下|时)?\s*",
    re.I,
)
_BARE_LIST_SEPARATOR = re.compile(r"\s*(?:、|,|，|与|\band\b)\s*", re.I)
_BARE_ANNOTATION = re.compile(r"\s*(?:\([^()]*\)|（[^（）]*）)\s*")
_BOUND_BEFORE = re.compile(
    r"(?P<op><=|>=|[<>≤≥]|不超过|不高于|不低于|不少于|低于|小于|不足|高于|大于|超过|"
    r"\b(?:at\s+most|at\s+least|less\s+than|greater\s+than|below|under|above|over))\s*$",
    re.I,
)
_BOUND_AFTER = re.compile(r"\s*(?P<op>以下|以上)")


@dataclass(frozen=True)
class _Fact:
    number: rules.ExtractedNumber
    metric: str | None
    direction: int = 0
    interval: bool = False


_METRIC_PATTERNS = tuple(
    (
        kind,
        rules._compile_metric_pattern(
            (*_PROFILE.glossary.get(kind, ()), *_EXTRA_METRICS.get(kind, ()))
        ),
    )
    for kind in (
        "latency",
        "throughput",
        "memory",
        "ttft",
        "tpot",
        "acceptance",
        "accuracy",
        "cache_hit",
    )
)


def _metric_hits(text):
    hits = []
    modifiers = [match.span() for match in _ACCEPTANCE_MODIFIER.finditer(text)]
    for kind, pattern in _METRIC_PATTERNS:
        for start, end in rules._metric_pattern_spans(pattern, text):
            if kind == "acceptance" and any(a <= start and end <= b for a, b in modifiers):
                continue
            hits.append((start, end, kind))
    return [
        h
        for h in hits
        if not any(a <= h[0] and h[1] <= b and b - a > h[1] - h[0] for a, b, _ in hits)
    ]


def _metric(text):
    hits = _metric_hits(text)
    return max(hits)[2] if hits else None


def _local_clause_bounds(text, number):
    # Table facts pass a heading rather than the cell containing the number.
    # Its offsets do not apply to that heading; retain the whole descriptor.
    if text[number.start : number.end].strip() != number.raw:
        return 0, len(text)
    start, end = 0, len(text)
    for match in _CLAUSE_BREAK.finditer(text):
        if match.end() <= number.start:
            start = match.end()
        elif match.start() >= number.end:
            end = match.start()
            break
    return start, end


def _is_capture_duration(text, number):
    return (
        number.unit in {"s", "ms", "us", "ns"}
        and text[number.start : number.end].strip() == number.raw
        and _CAPTURE_DURATION.match(text[number.end :]) is not None
    )


def _is_confidence_level(text, number):
    """Confidence coverage is metadata, not a performance delta or CI endpoint."""
    if number.unit != "%":
        return False
    prefix, suffix = text[: number.start], text[number.end :]
    if re.match(rf"\s*(?:{_CONFIDENCE_LABEL})", suffix, re.I):
        return True
    if re.search(rf"(?:{_CONFIDENCE_LABEL})\s*[:：]?\s*$", prefix, re.I):
        return True
    start, end = _local_clause_bounds(text, number)
    return bool(
        re.match(r"\s*(?:interval\b|区间)", suffix, re.I)
        and re.search(
            r"paired|bootstrap|confidence|配对|置信|自助法|自举|重启", text[start:end], re.I
        )
    )


def _contrast_metric(text, number):
    """Inherit only an elliptical contrast or an explicitly qualified timing arm."""
    timing = number.unit in {"ns", "us", "ms", "s"}
    if number.unit != "%" and not timing:
        return None
    # Commas inside GPU configuration parentheses do not end a contrast arm.
    breaks, depth = [], 0
    for match in re.finditer(r"[()（）]|\.(?!\d)|\n|" + _CLAUSE_BREAK.pattern, text, re.I):
        token = match.group()
        if token in {"(", "（"}:
            depth += 1
        elif token in {")", "）"}:
            depth = max(0, depth - 1)
        elif not depth:
            breaks.append(match)
    preceding = [match for match in breaks if match.end() <= number.start]
    if not preceding:
        return None
    conjunction = preceding.pop()
    end = next((m.start() for m in breaks if m.start() >= number.end), len(text))
    trailing = text[conjunction.end() : end]
    if _metric(trailing) is not None:
        return None
    if not _CONTRAST.fullmatch(conjunction.group()) and not (
        timing and conjunction.group() in {",", "，"} and _QUANTILE.search(trailing)
    ):
        return None
    # A comma immediately before "whereas" belongs to the conjunction.
    previous_end = conjunction.start()
    if preceding and not text[preceding[-1].end() : previous_end].strip():
        separator = preceding[-1]
        if separator.group() not in {",", "，"}:
            return None
        previous_end = preceding.pop().start()
    start = preceding[-1].end() if preceding else 0
    metric = _metric(text[start:previous_end])
    return metric if not timing or metric in _TIMING_METRICS else None


def _immediate_post_metric(suffix):
    """A short modifier phrase can label the value directly before it."""
    for start, _, metric in sorted(_metric_hits(suffix)):
        if start <= 64 and _POST_METRIC_MODIFIER.fullmatch(suffix[:start]):
            return metric
    return None


def _post_metric_suffix(text, number, end):
    suffix = text[number.end : end]
    if _immediate_post_metric(suffix):
        return suffix
    # A shared-unit range has one direct label after its final endpoint.
    following = rules.extract_numbers(suffix)
    if (
        following
        and number.unit
        and following[0].unit == number.unit
        and _CONNECTOR.fullmatch(suffix[: following[0].start])
    ):
        return suffix[following[0].end :]
    return suffix


def _metric_at(text, number):
    if number.unit in _THROUGHPUT_UNITS:
        return "throughput"
    if _is_capture_duration(text, number):
        return None
    # An unrelated later comma clause (e.g. GSM8K accuracy) cannot label an
    # earlier concurrency multiplier. Keep a following label such as "15 s
    # wall" only within the number's own clause.
    start, end = _local_clause_bounds(text, number)
    if text[number.start : number.end].strip() != number.raw:
        metric = _metric(text)
    else:
        prefix = text[start : number.start]
        suffix = text[number.end : end]
        metric = _metric(prefix) or _metric(suffix)
        post_metric = _immediate_post_metric(_post_metric_suffix(text, number, end))
        preceding = _metric_hits(prefix)
        if post_metric and (
            not preceding
            or (
                (last := max(preceding))[2] != post_metric
                and _METRIC_BRIDGE.search(prefix[last[1] :])
            )
        ):
            metric = post_metric
        if metric is None:
            metric = _parenthetical_metric(text, number)
        if metric is None:
            metric = _contrast_metric(text, number)
        if metric is None and "负点估计" in text[start:end]:
            previous = _CLAUSE_BREAK.split(text[:start].rstrip("，, "))[-1]
            if "改善点估计" in previous:
                metric = _metric(previous)
    if metric is None and number.unit in {"ns", "us", "ms", "s"}:
        if _OPERATION_TIME.search(text[start:end]):
            metric = "latency"
    return metric


def _parenthetical_metric(text, number):
    """An enclosing example can retain its lead-in metric across commas."""
    stack = []
    for index, char in enumerate(text):
        if char in "(（":
            stack.append((index, char))
        elif char in ")）" and stack:
            opening, opener = stack.pop()
            if (opener, char) not in {("(", ")"), ("（", "）")}:
                continue
            if opening < number.start and number.end <= index:
                prefix = _CLAUSE_BREAK.split(text[:opening])[-1]
                metric = _metric(prefix)
                contents = text[opening + 1 : index]
                kinds = {kind for _, _, kind in _metric_hits(contents)}
                if metric and not kinds - {metric}:
                    return metric
    return None


def _numbers(text):
    numbers = _per_token_units(rules._context_numbers(text, _PROFILE), text)
    intervals = [match.span() for match in _PERCENT_INTERVAL.finditer(text)]
    numbers = [
        replace(number, unit="%")
        if not number.unit and any(a <= number.start and number.end <= b for a, b in intervals)
        else number
        for number in numbers
        if not _is_confidence_level(text, number)
    ]
    count_spans = [match.span() for match in _COUNT_FRACTION.finditer(text)]
    counts = {
        index
        for index, number in enumerate(numbers)
        if not rules.extract_numbers(number.raw)[0].unit
        and (
            any(start <= number.start and number.end <= end for start, end in count_spans)
            or rules._COUNT_NOUN.match(text[number.end :])
        )
    }
    numbers = [
        replace(number, unit="") if index in counts else number
        for index, number in enumerate(numbers)
    ]
    # Inherit a shared unit only across a literal comparison/list connector.
    # A batch size next to an unrelated latency therefore remains untyped.
    for index in range(len(numbers) - 1, 0, -1):
        before, after = numbers[index - 1 : index + 1]
        if (
            index - 1 not in counts
            and index not in counts
            and not before.unit
            and after.unit
            and (
                _CONNECTOR.fullmatch(text[before.end : after.start])
                or (
                    before.value < 0
                    and after.value < 0
                    and after.unit == "%"
                    and before.end == after.start
                    and after.raw.startswith("-")
                )
            )
        ):
            numbers[index - 1] = replace(before, unit=after.unit)
    for index in range(1, len(numbers)):
        before, after = numbers[index - 1 : index + 1]
        if (
            index - 1 not in counts
            and index not in counts
            and before.unit
            and not after.unit
            and _CONNECTOR.fullmatch(text[before.end : after.start])
        ):
            numbers[index] = replace(after, unit=before.unit)
    return numbers


def _per_token_units(numbers, text):
    """Keep a literal time/token denominator instead of treating it as time."""
    by_start = {match.start(): match for match in _TIME_PER_TOKEN.finditer(text)}
    return [
        replace(
            number,
            unit=rules._unit_name(match["unit"]) + "/token",
            raw=match.group(),
            end=match.end(),
        )
        if (match := by_start.get(number.start)) and number.end <= match.end()
        else number
        for number in numbers
    ]


def _ordered_pair_direction(number, text, start, end):
    """Infer direction from adjacent, explicitly ordered measurements, including bare ones."""
    if text[number.start : number.end].strip() != number.raw:
        return 0
    numbers = [n for n in _numbers(text) if start <= n.start and n.end <= end]
    for before, after in zip(numbers, numbers[1:]):
        if (
            number.start not in {before.start, after.start}
            or before.unit != after.unit
            or any(rules._COUNT_NOUN.match(text[n.end :]) for n in (before, after))
            or _metric_at(text, before) != _metric_at(text, after)
        ):
            continue
        bridge = text[before.end : after.start].strip(" *`_")
        prefix = text[start : before.start]
        ordered = re.fullmatch(r"→|->", bridge) or (
            re.search(r"\bfrom\b|从|由", prefix, re.I)
            and re.fullmatch(r"to|降至|升至|提升至|增加到|减少到|到|至", bridge, re.I)
        )
        if ordered:
            return (after.value > before.value) - (after.value < before.value)
    return 0


def _fact(number, text, metric=None):
    if number.unit in _THROUGHPUT_UNITS:
        metric = "throughput"
    elif _is_capture_duration(text, number):
        metric = None
    else:
        metric = metric or _metric_at(text, number)
    if any(
        match.start() <= number.start and number.end <= match.end()
        for match in _PERCENT_INTERVAL.finditer(text)
    ):
        return _Fact(number, metric, interval=True)
    if metric == "tpot" and number.unit in rules._SCALES:
        if rules._SCALES[number.unit][0] == "time":
            number = replace(number, unit=number.unit + "/token")
    start, end = _local_clause_bounds(text, number)
    clause = text[start:end]
    if (
        text[number.start : number.end].strip() == number.raw
        and len({kind for _, _, kind in _metric_hits(clause)}) > 1
    ):
        # Foreign metric labels bound the directional phrase. Conjunctions
        # before the next metric also exclude its leading comparative words.
        local_start = start
        for a, b, kind in sorted(_metric_hits(clause)):
            if kind == metric:
                continue
            a, b = start + a, start + b
            if b <= number.start:
                bridges = list(_DIRECTION_BRIDGE.finditer(text[b : number.start]))
                local_start = b + bridges[-1].end() if bridges else b
            elif a >= number.end:
                bridge = _DIRECTION_BRIDGE.search(text[number.end : a])
                end = number.end + bridge.start() if bridge else a
                break
        start = local_start
        clause = text[start:end]
    direction = rules._direction(clause, metric)
    if (
        number.unit in {"%", "pp"}
        and _immediate_post_metric(_post_metric_suffix(text, number, end)) == metric
        and (comparative := _POST_COMPARATIVE.match(_post_metric_suffix(text, number, end)))
        and not re.search(r"\bno\s*$", text[start : number.start], re.I)
    ):
        word = comparative["word"].lower()
        if word in {"less", "lower", "fewer"}:
            direction = -1
        elif metric in {"throughput", "acceptance"}:
            direction = 1
    if not direction and re.search(r"升至|升到", clause):
        direction = 1
    if not direction:
        direction = _ordered_pair_direction(number, text, start, end)
    if number.unit in {"%", "pp"} and number.raw.startswith(("-", "−", "+")):
        direction = -1 if number.value < 0 else 1
        lower_is_better = metric in {"latency", "ttft", "tpot", "memory"}
        # Explicit decreases name a magnitude; regression names a bad outcome.
        # Only improvement-scale rates invert a negative sign for timing/memory.
        if _DECREASE.search(clause):
            direction = -1
        elif _REGRESSION.search(clause):
            direction = 1 if lower_is_better else -1
        elif _IMPROVEMENT.search(clause) and lower_is_better:
            direction *= -1
    return _Fact(number, metric, direction)


def _canonical(number):
    if number.unit.endswith("/token"):
        dimension, value = rules._canonical(replace(number, unit=number.unit[:-6]))
        return dimension + "/output_token", value
    return rules._canonical(number)


def _units(text):
    return {rules._unit_name(match.group()) for match in rules._UNIT_LABEL.finditer(text)}


def _cell_numbers(cell):
    # Distribution counts are annotations, not speedups: 89.1% (16 x 7,296).
    # Failed or unrun results must never become an apparently measured zero.
    if _MEASUREMENT_DENIAL.search(cell):
        return
    cell = re.sub(r"\([^()]*\)|（[^（）]*）", "", rules._clean_cell(cell)).strip()
    if _PERCENT_INTERVAL.fullmatch(cell):
        yield from _numbers(cell)
        return
    transition = re.split(r"\s*(?:→|->)\s*", cell)
    if len(transition) == 2:
        transition = [_APPROXIMATION.sub("", part) for part in transition]
        parsed = [_per_token_units(rules.extract_numbers(part), part) for part in transition]
        if all(
            len(numbers) == 1 and numbers[0].raw == part
            for numbers, part in zip(parsed, transition)
        ):
            before, after = (numbers[0] for numbers in parsed)
            if not before.unit:
                before = replace(before, unit=after.unit)
            if not after.unit:
                after = replace(after, unit=before.unit)
            if before.unit == after.unit:
                yield before
                yield after
        return
    # Only this explicit, whole-cell grammar supplies the lower endpoint's
    # shared multiplier. Shape counts and bare parenthetical means stay bare.
    multiplier_range = _MULTIPLIER_RANGE_CELL.fullmatch(cell)
    if multiplier_range:
        for name in ("low", "high", "mean"):
            value = multiplier_range[name]
            if value is not None:
                yield rules.extract_numbers(value + multiplier_range["unit"])[0]
        return
    # Split numeric lists without splitting the slash inside tok/s or GB/s.
    values = re.split(r"(?<![A-Za-z])/(?![A-Za-z])", cell)
    group = []

    def flush():
        units = {number.unit for number in group if number.unit}
        # A unit on one list element can qualify adjacent numeric elements,
        # but 18.40x / 0.9591 (concurrency / accuracy) is not a shared unit list.
        shared = next(iter(units)) if len(units) == 1 else None
        if shared in {"%", "pp", "x"}:
            shared = None
        return [
            replace(number, unit=shared) if shared and not number.unit else number
            for number in group
        ]

    for value in values:
        value = rules._clean_cell(value)
        parsed = _per_token_units(rules.extract_numbers(value), value)
        if len(parsed) == 1 and parsed[0].raw == value:
            group.append(parsed[0])
        else:
            yield from flush()
            group = []
    yield from flush()


def _inline_cell_facts(cell):
    """Use explicit metric labels inside a mixed result cell, not its neighbours."""
    if _MEASUREMENT_DENIAL.search(cell):
        return
    prose = re.sub(r"\([^()]*\)|（[^（）]*）", "", rules._clean_cell(cell))
    for clause in re.split(r"[,，](?!\d)|[;；]|\s+/\s+", prose):
        if _metric(clause):
            for number in _numbers(clause):
                if number.unit:
                    yield _fact(number, clause)


def _caption_tuple(line):
    """Require an explicit, positional format; never guess from a workload name."""
    candidates = re.findall(r"`([^`]+)`", line)
    declaration = re.search(
        r"(?:\b(?:each\s+)?(?:result\s+)?cell\s+is\s+|\bformat\s*[:：]|格式\s*[:：]?)"
        r"([^;；]+)",
        line,
        re.I,
    )
    if declaration:
        candidates.append(declaration[1].strip(" `.*"))
    for candidate in candidates:
        parts = re.split(r"\s+/\s+", candidate)
        if len(parts) < 2:
            continue
        descriptors = []
        for part in parts:
            metric, units = _metric(part), _units(part)
            if not units and _IMPROVEMENT.search(part):
                units = {"%"}
            if metric is None or len(units) != 1:
                break
            descriptors.append((metric, next(iter(units)), part))
        if len(descriptors) == len(parts):
            return descriptors
    return None


def _tuple_cell_facts(cell, descriptors):
    if _MEASUREMENT_DENIAL.search(cell):
        return
    parts = re.split(r"(?<![A-Za-z])/(?![A-Za-z])", rules._clean_cell(cell))
    if len(parts) != len(descriptors):
        return
    facts = []
    for part, (metric, unit, label) in zip(parts, descriptors):
        part = rules._clean_cell(part)
        numbers = _per_token_units(rules.extract_numbers(part), part)
        if len(numbers) != 1 or numbers[0].raw != part:
            return
        number = numbers[0]
        if not number.unit:
            # Improvement tuples must contain explicit percentages, not counts.
            if unit in {"%", "pp"}:
                return
            number = replace(number, unit=unit)
        elif number.unit != unit and not (metric == "tpot" and number.unit == unit + "/token"):
            return
        facts.append(_fact(number, label, metric))
    yield from facts


def _expand_flattened_table_lines(body):
    """Recover only lines containing a header, >=3 separator cells and rows."""
    expanded = []
    for line in body.splitlines(keepends=True):
        separator = _INLINE_TABLE_SEPARATOR.search(line)
        if separator is None:
            expanded.append(line)
            continue
        width = len(re.findall(r":?-{2,}:?", separator.group()))
        headers = [cell.strip() for cell in line[: separator.start()].strip().strip("|").split("|")]
        cells = [cell.strip() for cell in line[separator.end() :].strip().strip("|").split("|")]
        if len(headers) != width or not all(headers) or not cells or len(cells) % width:
            expanded.append(line)
            continue
        headers[0] = re.split(r"[:：]", headers[0])[-1].strip()
        if not headers[0] or not any(cell and not re.fullmatch(r":?-+:?", cell) for cell in cells):
            expanded.append(line)
            continue
        rows = [headers, ["--"] * width]
        rows.extend(cells[index : index + width] for index in range(0, len(cells), width))
        ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
        expanded.append("\n".join("| " + " | ".join(row) + " |" for row in rows) + ending)
    return "".join(expanded)


def _excerpt_table_facts(body):
    """Read explicit metric rows and a unit caption immediately before a table."""
    yield from _expanded_excerpt_table_facts(_expand_flattened_table_lines(body))


def _expanded_excerpt_table_facts(body):
    caption = None
    tuple_caption = None
    header = None
    caption_heading = False
    ratio_columns = set()
    lines = body.replace("\r", "").splitlines()
    for index, line in enumerate(lines):
        if "|" not in line:
            if header is not None:
                caption = tuple_caption = None
                caption_heading = False
            header = None
            if line.strip():
                caption_heading = bool(re.match(r"\s*#{1,6}\s+", line))
                metric, units = _metric(line), _units(line)
                tuple_caption = _caption_tuple(line)
                caption = (
                    (metric, next(iter(units)))
                    if not tuple_caption and metric and len(units) == 1
                    else None
                )
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if all(re.fullmatch(r":?-+:?", cell) for cell in cells):
            continue
        label = cells[0]
        row_metric, row_units = _metric(label), _units(label)
        if row_metric is None and _MEMORY_SIZE.search(label) and len(row_units) == 1:
            row_unit = next(iter(row_units))
            if row_unit in rules._SCALES and rules._SCALES[row_unit][0] == "bytes":
                row_metric = "memory"
        has_values = any(
            list(_cell_numbers(cell)) or list(_inline_cell_facts(cell)) for cell in cells[1:]
        )
        if not has_values:
            header = cells
            ratio_columns = rules._ratio_gain_columns(header, lines[index + 1 :], _PROFILE)
            continue
        for column, cell in enumerate(cells[1:], 1):
            if tuple_caption:
                yield from _tuple_cell_facts(cell, tuple_caption)
                continue
            metric, unit = row_metric, None
            heading = header[column] if header and column < len(header) else ""
            if row_metric and len(row_units) == 1:
                unit = next(iter(row_units))
            elif not row_metric and caption and header and column < len(header):
                # Do not apply a TTFT caption to the input-length or other
                # independently labelled columns of the same table.
                own_metric, own_units = _metric(heading), _units(heading)
                role = heading.strip(" `*")
                comparison_table = caption_heading or any(
                    _COMPARISON_COLUMN.fullmatch(h.strip(" `*")) for h in header[1:]
                )
                if _CAPTION_RELATIVE_COLUMN.fullmatch(role):
                    metric = caption[0]
                elif (
                    (
                        _COMPARISON_COLUMN.fullmatch(role)
                        or own_metric == caption[0]
                        or (
                            comparison_table
                            and not _NON_METRIC_COLUMN.search(role)
                            and not _RELATIVE_COLUMN.fullmatch(role)
                        )
                    )
                    and own_metric in {None, caption[0]}
                    and own_units in (set(), {caption[1]})
                ):
                    metric, unit = caption
            if not row_metric and header and column < len(header):
                descriptor = rules._comparison_heading(header, column, _PROFILE)
                metric = _metric(descriptor) or metric
                header_units = _units(heading) or _units(descriptor)
                if len(header_units) == 1:
                    unit = next(iter(header_units))
                    if (
                        metric is None
                        and unit in {"ns", "us", "ms", "s"}
                        and not _NON_METRIC_COLUMN.search(heading)
                        and not _CAPTURE_DURATION.search(" " + heading)
                    ):
                        metric = "latency"
                elif header_units:
                    unit = None
            if (
                metric is None
                and header
                and (relative := _RELATIVE_COLUMN.fullmatch(heading.strip(" `*")))
            ):
                prefix = relative["prefix"]
                # Prefer the matching group even when another metric intervenes.
                if prefix:
                    metric = next(
                        (
                            found
                            for previous in reversed(header[:column])
                            if previous.strip(" `*").casefold().startswith(prefix.casefold() + " ")
                            and (found := _metric(previous))
                        ),
                        None,
                    )
                metric = metric or _metric(header[column - 1])
            numbers = list(_cell_numbers(cell))
            for number in numbers:
                if number.unit.endswith("/token") and metric != "tpot":
                    continue
                if not number.unit:
                    if not unit:
                        continue
                    number = replace(number, unit=unit)
                elif (
                    unit
                    and number.unit not in {"%", "pp"}
                    and number.unit != unit
                    and not (metric == "tpot" and number.unit == unit + "/token")
                ):
                    continue
                cell_metric = metric
                if (
                    cell_metric is None
                    and number.unit in rules._SCALES
                    and rules._SCALES[number.unit][0] == "bytes"
                    and _MEMORY_SIZE.search(f"{label} {heading}")
                ):
                    cell_metric = "memory"
                descriptor = label if row_metric else heading
                if column in ratio_columns and number.unit == "x":
                    descriptor = rules._ratio_gain_heading(descriptor, number)
                fact = _fact(number, descriptor, cell_metric)
                if _PERCENT_INTERVAL.fullmatch(rules._clean_cell(cell)):
                    fact = _Fact(number, cell_metric, interval=True)
                if re.search(r"→|->", cell) and len(numbers) == 2:
                    before, after = map(_canonical, numbers)
                    if before[0] == after[0] and before[1] != after[1]:
                        fact = replace(
                            fact, direction=(after[1] > before[1]) - (after[1] < before[1])
                        )
                yield fact
            # Only an explicitly signed percentage/point annotation is a delta.
            # Distribution/shape counts and peak-batch parentheses stay inert.
            delta = rules._CELL_DELTA.search(rules._clean_cell(cell))
            if delta and numbers:
                number = rules.extract_numbers(re.sub(r"\s+", "", delta["delta"]))[0]
                yield _fact(number, "", metric)
            yield from _inline_cell_facts(cell)


def _source_facts(body):
    body = _expand_flattened_table_lines(body)
    prose = "\n".join(line for line in body.splitlines() if "|" not in line)
    yield from _source_facts_from_parts(
        body,
        _measurement_table_rows(body, captioned_only=True),
        rules._sentences(prose),
    )


def _source_facts_from_parts(body, captioned_rows, sentences):
    for row in rules._table_cells(body, _PROFILE):
        for heading, number, metric in row:
            if not _is_confidence_level(heading, number):
                yield _fact(number, heading, metric)
    yield from _expanded_excerpt_table_facts(body)
    # Some exported tables place their measurement descriptor after the rows.
    for _, columns in captioned_rows:
        for heading, _, metric, numbers in columns:
            for number in numbers:
                if number.unit and metric:
                    yield _fact(number, heading, metric)
    # Table cells need their own metric/unit binding, so never also flatten
    # a table row into ordinary prose and lose those boundaries.
    for sentence in sentences:
        # "without spec decode" is a test condition, not a denial that the
        # reported KV-block saving was measured. Check before the shared
        # parser splits comma clauses so a denial still governs its estimate.
        if _MEASUREMENT_DENIAL.search(sentence):
            continue
        for clause in rules._assertions(sentence, _PROFILE):
            for number in _numbers(clause):
                if number.unit:
                    yield _fact(number, clause)


def _matches(claim, source):
    if claim.interval != source.interval:
        return False
    if claim.metric and source.metric and claim.metric != source.metric:
        return False
    # A generic percentage or unnamed timing does not establish a named
    # throughput, TTFT or TPOT result.
    if (
        claim.metric
        and not source.metric
        and (claim.number.unit in {"%", "pp", "x"} or claim.metric in {"latency", "ttft", "tpot"})
    ):
        return False
    if _canonical(claim.number) == _canonical(source.number):
        return not (claim.direction and source.direction and claim.direction != source.direction)
    if (
        claim.metric
        and claim.metric == source.metric
        and _rounded_literal_matches(claim.number, source.number)
    ):
        return not (claim.direction and source.direction and claim.direction != source.direction)
    if claim.number.unit == source.number.unit and claim.number.unit in {"%", "pp"}:
        return abs(claim.number.value) == abs(source.number.value) and (
            (claim.direction != 0 and claim.direction == source.direction)
            or (claim.number.unit == "pp" and claim.direction == 0)
        )
    return False


def _rounded_literal_matches(claim, source):
    """Allow a coarser decimal rendering, never an arbitrary numeric tolerance."""
    if claim.decimal_places < 1 or not claim.value:
        return False
    dimension, value = _canonical(source)
    claim_dimension, scale = _canonical(replace(claim, value=Decimal(1)))
    if dimension != claim_dimension:
        return False
    source_scale = _canonical(replace(source, value=Decimal(1)))[1]
    quantum = Decimal(1).scaleb(-claim.decimal_places)
    source_quantum = source_scale * Decimal(1).scaleb(-source.decimal_places)
    if quantum * scale <= source_quantum:
        return False
    return (value / scale).quantize(quantum, rounding=ROUND_HALF_UP) == claim.value


@dataclass(frozen=True)
class _VerifiedPair:
    before: Decimal
    after: Decimal
    dimension: str
    metric: str


@dataclass(frozen=True)
class _SourceIndex:
    body: str
    facts: tuple[_Fact, ...]
    source_pairs: tuple[_VerifiedPair, ...]
    dimensionless: tuple[_Fact, ...]
    batch_metrics: frozenset[str]
    graph_pair_numbers: frozenset[tuple[str, Decimal]]


def _verified_pair(before, after, metric):
    dimension, b = _canonical(before)
    other_dimension, a = _canonical(after)
    if (
        metric
        and dimension == other_dimension
        and dimension not in {"%", "pp", "x"}
        and b > 0
        and a >= 0
        and a != b
    ):
        return _VerifiedPair(b, a, dimension, metric)
    return None


def _ordered_prose_pairs(text):
    """Require adjacent values joined by an explicit, local ordered comparison."""
    yield from _ordered_sentence_pairs(rules._sentences(text.replace("**", "").replace("`", "")))


def _ordered_sentence_pairs(sentences):
    for sentence in sentences:
        if _MEASUREMENT_DENIAL.search(sentence):
            continue
        numbers = _numbers(sentence)
        for before, after in zip(numbers, numbers[1:]):
            bridge = sentence[before.end : after.start].strip()
            start, end = _local_clause_bounds(sentence, before)
            if after.end > end:
                continue
            ordered = re.fullmatch(r"→|->|降至|降到|降为|升至|升到", bridge) or (
                re.search(r"\bfrom\b|从|由", sentence[start : before.start], re.I)
                and re.fullmatch(r"to|到|至|提升至|提升到|增加到|减少到", bridge, re.I)
            )
            if not ordered or any(
                rules._COUNT_NOUN.match(sentence[n.end :]) for n in (before, after)
            ):
                continue
            metric = _metric_at(sentence, before)
            if not metric or metric != _metric_at(sentence, after):
                continue
            if not before.unit and not after.unit:
                units = _units(sentence[start : before.start])
                if len(units) == 1:
                    unit = next(iter(units))
                    before, after = replace(before, unit=unit), replace(after, unit=unit)
            pair = _verified_pair(
                _fact(before, sentence).number, _fact(after, sentence).number, metric
            )
            if pair:
                yield pair


def _measurement_tables(body):
    """Keep post-table notes local; a matching BS table may continue the same series."""
    yield from _expanded_measurement_tables(_expand_flattened_table_lines(body))


def _expanded_measurement_tables(body):
    lines = body.splitlines()
    index, caption, previous = 0, "", None
    while index < len(lines):
        if "|" not in lines[index]:
            if lines[index].strip():
                caption = lines[index]
            index += 1
            continue
        block = []
        while index < len(lines) and "|" in lines[index]:
            block.append([rules._clean_cell(c) for c in lines[index].strip().strip("|").split("|")])
            index += 1
        header, rows, seen_separator = None, [], False
        for offset, cells in enumerate(block):
            if all(re.fullmatch(r":?-+:?", c) for c in cells):
                seen_separator = True
                continue
            following = block[offset + 1] if offset + 1 < len(block) else []
            if len(following) == len(cells) and (
                all(re.fullmatch(r":?-+:?", c) for c in following)
                or (
                    seen_separator
                    and all(c and not list(_cell_numbers(c)) for c in cells[1:])
                    and all(list(_cell_numbers(c)) for c in following[1:])
                )
            ):
                # HTML exports can put hardware/model rows above the actual header.
                header, rows = cells, []
            elif header and len(cells) == len(header):
                rows.append(cells)
        note = next((line for line in lines[index:] if line.strip()), "")
        captioned = bool(
            re.match(
                r"\s*(?:Above\s+measures|(?:The\s+)?table\s+above\s+(?:measures|reports))\b",
                note,
                re.I,
            )
            and _metric(note) in _PERFORMANCE_METRICS
            and len(_units(note)) == 1
            and not _MEASUREMENT_DENIAL.search(note)
        )
        if captioned:
            caption = note
        elif (
            previous
            and header
            and len(header) >= 3
            and header[1:3] == previous[0][1:3]
            and _metric(caption) in {None, _metric(previous[1])}
            and (not _units(caption) or _units(caption) == _units(previous[1]))
            and rows
            and all(re.fullmatch(r"BS\s+\d+", row[0], re.I) for row in rows)
        ):
            # Same measurement columns and batch-row grammar, e.g. a second dataset.
            caption, captioned = previous[1], True
        previous = (header, caption) if captioned and header else None
        if header:
            yield caption, header, rows, captioned
        caption = ""


def _measurement_table_rows(body, *, captioned_only=False):
    """Measurement cells, excluding workload/config columns and unlabelled tables."""
    for caption, header, rows, captioned in _measurement_tables(body):
        if captioned_only and not captioned:
            continue
        for cells in rows:
            yield from _measurement_row(caption, header, cells, captioned)


def _measurement_row(caption, header, cells, captioned):
    if _MEASUREMENT_DENIAL.search(caption) or _MEASUREMENT_DENIAL.search(cells[0]):
        return
    row_metric, caption_metric = _metric(cells[0]), _metric(caption)
    columns = []
    for heading, cell in zip(header[1:], cells[1:]):
        own_metric = _metric(heading)
        comparison = _COMPARISON_COLUMN.fullmatch(heading) or re.search(
            r"\b(?:baseline|before|optimized|after|this PR)\b", heading, re.I
        )
        parameter = not own_metric and not comparison and _NON_METRIC_COLUMN.search(heading)
        metric = own_metric or (None if parameter else row_metric)
        if metric is None and (
            comparison or (captioned and not parameter and not _RELATIVE_COLUMN.fullmatch(heading))
        ):
            metric = caption_metric
        units = _units(heading)
        if not units and row_metric == metric and row_metric:
            units = _units(cells[0])
        if not units and caption_metric == metric and caption_metric:
            units = _units(caption)
        numbers = list(_cell_numbers(cell))
        if len(units) == 1:
            unit = next(iter(units))
            numbers = [replace(n, unit=unit) if not n.unit else n for n in numbers]
        numbers = [_fact(n, heading, metric).number for n in numbers]
        columns.append((heading, cell, metric, numbers))
    yield cells[0], columns


def _source_pairs(body):
    yield from _table_source_pairs(_measurement_table_rows(body))
    prose = "\n".join(line for line in body.splitlines() if "|" not in line)
    yield from _ordered_prose_pairs(prose)


def _table_source_pairs(table_rows):
    for _, columns in table_rows:
        arms = {}
        for heading, cell, metric, numbers in columns:
            if re.search(r"→|->", cell) and len(numbers) == 2:
                if pair := _verified_pair(*numbers, metric):
                    yield pair
            # Match the complete remaining descriptor, not just "throughput":
            # input/output rates and different statistics are distinct pairs.
            arm = re.search(r"\b(baseline|before|optimized|after|this PR)\b", heading, re.I)
            if arm and len(numbers) == 1 and metric:
                descriptor = (heading[: arm.start()] + heading[arm.end() :]).strip().casefold()
                key = (metric, _canonical(numbers[0])[0], descriptor)
                side = "before" if arm[0].lower() in {"baseline", "before"} else "after"
                arms.setdefault(key, {}).setdefault(side, []).append(numbers[0])
        for (metric, _, _), sides in arms.items():
            before, after = sides.get("before", []), sides.get("after", [])
            if len(before) == len(after) == 1:
                if pair := _verified_pair(before[0], after[0], metric):
                    yield pair


def _derived_percentage_matches(claim, sentence, source_pairs):
    if claim.interval or claim.number.unit != "%" or not claim.direction or not claim.metric:
        return False
    start, end = _local_clause_bounds(sentence, claim.number)
    local = sentence[start:end]
    cited = [pair for pair in _ordered_prose_pairs(local) if pair.metric == claim.metric]
    approximate = re.search(
        r"约|近似|推算|计算|\b(?:about|approximately|derived|computed)\b", local, re.I
    )
    if not cited:
        # An invalid or unparseable cited pair must not fall through to the
        # approximation-only path and borrow a different pair from the source.
        if not approximate or any(
            n.unit not in {"%", "pp", "x"}
            and _metric_at(local, n) == claim.metric
            and not rules._COUNT_NOUN.match(local[n.end :])
            for n in _numbers(local)
        ):
            return False
    for pair in source_pairs:
        if pair.metric != claim.metric or (cited and pair not in cited):
            continue
        if claim.direction != (1 if pair.after > pair.before else -1):
            continue
        actual = abs((pair.after - pair.before) / pair.before * 100)
        magnitude = abs(claim.number.value)
        if claim.number.decimal_places == 0:
            if abs(magnitude - actual) <= Decimal("1.0"):
                return True
        elif (
            actual.quantize(Decimal(1).scaleb(-claim.number.decimal_places), rounding=ROUND_HALF_UP)
            == magnitude
        ):
            return True
    return False


def _bounded_point_estimates_match(claim, sentence, body):
    """Check a scoped ± bound against every table point estimate in that scope."""
    number = claim.number
    if (
        number.unit != "%"
        or not claim.metric
        or number.value < 0
        or sentence[max(0, number.start - 1) : number.start] != "±"
        or not re.match(r"\s*(?:内|以内)", sentence[number.end :])
        or "点估计" not in sentence[: number.start]
    ):
        return None
    scope = re.search(r"(\d+(?:\.\d+)?)\s*([KM])\s*以下", sentence[: number.start], re.I)
    if not scope:
        return False
    scale = {"k": Decimal(1000), "m": Decimal(1000000)}
    ceiling = Decimal(scope[1]) * scale[scope[2].lower()]
    values, contexts = [], set()
    for label, columns in _measurement_table_rows(body):
        context = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KM])(?:\s*\([^)]*\))?", label, re.I)
        if not context:
            continue
        length = Decimal(context[1]) * scale[context[2].lower()]
        if length > ceiling:
            continue
        for heading, _, metric, numbers in columns:
            if (
                metric == claim.metric
                and len(numbers) == 1
                and numbers[0].unit == "%"
                and re.search(r"\b(?:improvement|change|delta|diff)\b|改善|变化", heading, re.I)
                and not re.search(r"\b(?:CI|confidence|interval)\b|置信", heading, re.I)
            ):
                contexts.add(length)
                values.append(abs(numbers[0].value))
    return ceiling in contexts and len(contexts) > 1 and all(v <= number.value for v in values)


def _comparison_bound_matches(claim, sentence, facts):
    """Only the natural 1x parity boundary may be proved by a measured ratio."""
    number = claim.number
    if number.unit != "x" or number.value != Decimal(1):
        return None
    start, end = _local_clause_bounds(sentence, number)
    before = sentence[start : number.start]
    match = _BOUND_BEFORE.search(before) or _BOUND_AFTER.match(sentence[number.end : end])
    if not match:
        return None
    op = " ".join(match["op"].lower().split())
    upper = op in {
        "<",
        "<=",
        "≤",
        "低于",
        "小于",
        "不足",
        "以下",
        "不超过",
        "不高于",
        "below",
        "under",
        "less than",
        "at most",
    }
    inclusive = op in {
        "<=",
        ">=",
        "≤",
        "≥",
        "不超过",
        "不高于",
        "不低于",
        "不少于",
        "at most",
        "at least",
    }
    return any(
        not fact.interval
        and fact.number.unit == "x"
        and (not claim.metric or fact.metric == claim.metric)
        and (
            (inclusive and fact.number.value == Decimal(1))
            or (fact.number.value < Decimal(1) if upper else fact.number.value > Decimal(1))
        )
        for fact in facts
    )


def _claim_supported(claim, sentence, facts, source_pairs, body):
    comparison = _comparison_bound_matches(claim, sentence, facts)
    if comparison is not None:
        return comparison
    bounded = _bounded_point_estimates_match(claim, sentence, body)
    if bounded is not None:
        return bounded
    return any(_matches(claim, fact) for fact in facts) or _derived_percentage_matches(
        claim, sentence, source_pairs
    )


def _bare_metadata(text, number):
    if rules._COUNT_NOUN.match(text[number.end :]) or re.match(
        r"\s*(?:对(?!\s*[+-]?\d)|轮|张|根|台|项)", text[number.end :]
    ):
        return True
    if any(
        a.start() <= number.start and number.end <= a.end() for a in _BARE_METADATA.finditer(text)
    ):
        return True
    prefix = text[: number.start]
    qps_parameter = re.search(r"\bQPS\s*=\s*$", prefix, re.I)
    if qps_parameter:
        start, _ = _local_clause_bounds(text, number)
        if _metric(prefix[start : qps_parameter.start()]) not in {None, "throughput"}:
            return True
    parameter = _BARE_PARAMETER.search(prefix)
    hits = _metric_hits(prefix)
    # 接受长度 is a metric; a separate 长度/预算/BS label is a parameter.
    return bool(parameter and not any(a <= parameter.start() < b for a, b, _ in hits))


def _bare_metric_at(text, number):
    """Require a metric/value grammar, not just a metric somewhere in the sentence."""
    if number.unit or _bare_metadata(text, number):
        return None
    start, end = _local_clause_bounds(text, number)
    metric = _metric_at(text, number)
    hits = [
        (a, b, kind) for a, b, kind in _metric_hits(text[start : number.start]) if kind == metric
    ]
    if hits:
        _, label_end, _ = max(hits)
        label_end = max(
            [label_end]
            + [
                unit.end()
                for unit in rules._UNIT_LABEL.finditer(text[start : number.start])
                if unit.start() < label_end <= unit.end()
            ]
        )
        gap = text[start + label_end : number.start]
        if _BARE_VALUE_LEAD.fullmatch(gap):
            return metric
        condition = _BARE_CONDITION.match(gap)
        if condition and _BARE_VALUE_LEAD.fullmatch(gap[condition.end() :]):
            return metric
        # A lone label/value is a measurement. An unqualified slash list may
        # instead be a workload/config tuple; it needs the table binding below.
        if not gap.strip() and not re.match(r"\s*/", text[number.end : end]):
            return metric
    previous = rules.extract_numbers(text[: number.start])
    if previous:
        before = previous[-1]
        if (
            before.start >= start
            and _BARE_PAIR.fullmatch(text[before.end : number.start])
            and (previous_metric := _bare_metric_at(text, before))
            and metric in {None, previous_metric}
        ):
            return previous_metric
        for before in reversed(previous):
            gap = text[before.end : number.start]
            annotation = _BARE_ANNOTATION.match(gap)
            if annotation:
                gap = gap[annotation.end() :]
            separator = _BARE_LIST_SEPARATOR.match(gap)
            if not separator:
                continue
            gap = gap[separator.end() :]
            condition = _BARE_CONDITION.match(gap)
            if condition:
                gap = gap[condition.end() :]
            if (
                _BARE_VALUE_LEAD.fullmatch(gap)
                and (previous_metric := _bare_metric_at(text, before))
                and metric in {None, previous_metric}
                and not any(
                    kind != previous_metric
                    for _, _, kind in _metric_hits(text[before.end : number.start])
                )
            ):
                return previous_metric
    return None


def _comparison_list_metric(sentence, number, batch_metrics):
    """Bind a measured slash list by its label, or a BS row by its source schema."""
    if number.unit or _bare_metadata(sentence, number):
        return None
    start, end = _local_clause_bounds(sentence, number)
    clause = sentence[start:end]
    batch = re.search(r"\bBS\s+\d+\s*(?:时|[:：])\s*", clause, re.I)
    if batch and len(batch_metrics) == 1:
        metric, values_start = next(iter(batch_metrics)), batch.end()
    else:
        hits = _metric_hits(clause[: number.start - start])
        if not hits:
            return None
        _, label_end, metric = max(hits)
        lead = _BARE_VALUE_LEAD.match(clause, label_end)
        if not lead:
            return None
        values_start = lead.end()
    if number.start < start + values_start or "/" not in clause[values_start:]:
        return None
    if _metric(clause) not in {None, metric}:
        return None
    # Every arm must be a value optionally preceded by a method name. This
    # deliberately excludes lists of parameter settings or explanatory prose.
    arms = clause[values_start:].strip(" ()（） ").split("/")
    for arm in arms:
        values = rules.extract_numbers(arm)
        if len(values) != 1 or values[0].unit or arm[values[0].end :].strip():
            return None
        if _bare_metadata(arm, values[0]):
            return None
        label = _ACCEPTANCE_MODIFIER.sub("", arm[: values[0].start]).strip()
        if label and not re.fullmatch(r"基线|[A-Za-z][A-Za-z0-9_ +.-]*", label):
            return None
    return metric


def _source_dimensionless_metric_facts(body):
    """Index bare measurements without supplying an invented unit."""
    prose = "\n".join(line for line in body.splitlines() if "|" not in line)
    yield from _dimensionless_facts_from_parts(
        _measurement_table_rows(body), rules._sentences(prose)
    )


def _dimensionless_facts_from_parts(table_rows, sentences):
    for _, columns in table_rows:
        for heading, cell, metric, numbers in columns:
            if metric:
                for number in numbers:
                    if not number.unit:
                        direction = rules._direction(heading, metric)
                        if re.search(r"→|->", cell) and len(numbers) == 2:
                            direction = (numbers[1].value > numbers[0].value) - (
                                numbers[1].value < numbers[0].value
                            )
                        yield _Fact(number, metric, direction)
    for sentence in sentences:
        if _MEASUREMENT_DENIAL.search(sentence):
            continue
        for number in _numbers(sentence):
            if metric := _bare_metric_at(sentence, number) or _comparison_list_metric(
                sentence, number, set()
            ):
                yield _fact(number, sentence, metric)


@lru_cache(maxsize=256)
def _index_source(raw_body: str) -> _SourceIndex:
    cleaned = _CODE.sub("", raw_body)
    expanded = _expand_flattened_table_lines(cleaned)
    tables = tuple(_expanded_measurement_tables(expanded))
    table_rows, captioned_rows = [], []
    for caption, header, rows, captioned in tables:
        for cells in rows:
            parsed = tuple(_measurement_row(caption, header, cells, captioned))
            table_rows.extend(parsed)
            if captioned:
                captioned_rows.extend(parsed)
    prose = "\n".join(line for line in cleaned.splitlines() if "|" not in line)
    sentences = tuple(rules._sentences(prose))
    pair_prose = prose.replace("**", "").replace("`", "")
    pair_sentences = sentences if pair_prose == prose else rules._sentences(pair_prose)
    return _SourceIndex(
        body=cleaned,
        facts=tuple(_source_facts_from_parts(expanded, captioned_rows, sentences)),
        source_pairs=(*_table_source_pairs(table_rows), *_ordered_sentence_pairs(pair_sentences)),
        dimensionless=tuple(_dimensionless_facts_from_parts(table_rows, sentences)),
        batch_metrics=frozenset(
            metric
            for label, columns in table_rows
            if re.fullmatch(r"BS\s+\d+", label, re.I)
            for _, _, metric, numbers in columns
            if metric in _PERFORMANCE_METRICS and numbers
        ),
        graph_pair_numbers=frozenset(
            _canonical(number)
            for line in cleaned.replace("**", "").splitlines()
            if re.search(r"\bbase\s+graph\b.{0,30}\bMTP\s+graph\b", line, re.I)
            for number in _numbers(line)
            if number.unit
        ),
    )


def _bare_claim_facts(sentence, dimensionless, facts, batch_metrics):
    acceptance_values = {
        fact.number.value
        for fact in (*dimensionless, *facts)
        if fact.metric == "acceptance" and fact.number.unit in {"", "%"} and not fact.interval
    }
    for number in _numbers(sentence):
        if number.unit or _bare_metadata(sentence, number):
            continue
        metric = _bare_metric_at(sentence, number) or _comparison_list_metric(
            sentence, number, batch_metrics
        )
        # Preserve the acceptance-decimal relabelling guard, including memory,
        # without treating ordinary bare memory utilization as a measurement.
        contextual = _metric_at(sentence, number)
        acceptance_decimal = number.decimal_places >= 1 and (
            contextual == "acceptance" or (contextual and number.value in acceptance_values)
        )
        if metric in _PERFORMANCE_METRICS or acceptance_decimal:
            yield _fact(number, sentence, metric or contextual)


def _bare_claim_supported(claim, sentence, facts):
    start, _ = _local_clause_bounds(sentence, claim.number)
    units = _units(sentence[start : claim.number.start])
    for fact in facts:
        if fact.interval or claim.metric != fact.metric:
            continue
        if claim.direction and fact.direction and claim.direction != fact.direction:
            continue
        if claim.number.value == fact.number.value:
            return True
        if len(units) == 1:
            explicit = _fact(replace(claim.number, unit=next(iter(units))), sentence, claim.metric)
            if _canonical(explicit.number) == _canonical(fact.number):
                return True
    return False


def unbound_claim_facts(text, body):
    """Return every unsupported (fact, sentence), including bare values and missing arms.

    The field verdict is defined by this list, so a rejection always has concrete
    numeric details. Source text is read only and diff/patch code is excluded.
    """
    index = _index_source(body)
    facts, source_pairs, dimensionless = index.facts, index.source_pairs, index.dimensionless
    claims = []
    for sentence in rules._assertions(text, _PROFILE):
        claims.extend(
            (_fact(number, sentence), sentence) for number in _numbers(sentence) if number.unit
        )
        claims.extend(
            (claim, sentence)
            for claim in _bare_claim_facts(sentence, dimensionless, facts, index.batch_metrics)
        )
    has_arms = re.search(
        r"(?<![A-Za-z])MTP(?![A-Za-z])|多.?token预测|投机解码", text, re.I
    ) and re.search(
        r"(?<![A-Za-z])base(?![A-Za-z])|无\s*MTP|无投机|非投机|不启用|未启用|关闭",
        text,
        re.I,
    )
    unsupported = []
    for claim, sentence in claims:
        omitted_arms = not has_arms and _canonical(claim.number) in index.graph_pair_numbers
        supported = (
            _claim_supported(claim, sentence, facts, source_pairs, index.body)
            if claim.number.unit
            else _bare_claim_supported(claim, sentence, (*facts, *dimensionless))
        )
        if omitted_arms or not supported:
            unsupported.append((claim, sentence))
    return unsupported


def unsupported_fields(progress, source, fields):
    return [
        field for field in fields if unbound_claim_facts(progress[field], source.get("summary", ""))
    ]
