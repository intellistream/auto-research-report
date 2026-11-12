"""Bind a displayed comparison to the metric label of its source readings."""

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal

from sage_vllm_daily.agents.research import _canonical_chinese_quantity
from sage_vllm_daily.daily_report.benchmark_scope import _tables
from sage_vllm_daily.review.rules import _canonical, extract_numbers

_BEFORE = r"(?:main|stock|baseline|before|old|unpatched|control)"
_AFTER = r"(?:this\s+PR|PR|after|new|candidate|patched|optimized)"
_BEFORE_ARM = re.compile(rf"^{_BEFORE}(?:\s+\([^)]*\))?$", re.I)
_AFTER_ARM = re.compile(rf"^{_AFTER}(?:\s+\([^)]*\))?$", re.I)
_ARM_ARROW = re.compile(rf"\b{_BEFORE}\s*(?:→|->|to)\s*{_AFTER}\b", re.I)
_REPEAT_COUNT = re.compile(r"\bn\s*=\s*(\d+)\b", re.I)
_ARROW = re.compile(r"\s*(?:→|->)\s*")
_SENTENCE = re.compile(r"[^。！？；;\r\n]+")
_REDUCTION = r"减少|下降|降低|缩短|降了?"
_INCREASE = r"增加|上升|提高|提升|增长|升了?"
_PERCENT = r"\d+(?:\.\d+)?\s*[%％]"
_PERCENT_SERIES = re.compile(
    rf"(?P<direction>{_REDUCTION}|{_INCREASE})\s*了?\s*(?:约|近|大约)?\s*"
    rf"(?P<values>{_PERCENT}(?:\s*(?:、|和|与|及|/|，)\s*(?:约\s*)?{_PERCENT})*)"
)
_ABSOLUTE_NUMBER = (
    r"\d[\d,.]*\s*(?:(?:词元|令牌|请求)\s*/\s*秒|[A-Za-z/]+|毫秒|微秒|纳秒|秒|词元|令牌)?"
)
_ABSOLUTE_PAIR = re.compile(
    rf"(?:从|由)\s*(?:约\s*)?(?P<before>{_ABSOLUTE_NUMBER})"
    rf"\s*(?:升|降|变|增|减|提|提高|降低|缩短|延长)?\s*(?:到|至|为|→)\s*(?:约\s*)?"
    rf"(?P<after>{_ABSOLUTE_NUMBER})"
)
_TOKEN_SUFFIX = re.compile(r"\s*(?:tokens?|toks?|词元|令牌)\s*$", re.I)
_PAREN_DELTA = re.compile(r"\s*\([+-]\s*\d+(?:\.\d+)?\s*%\)\s*$")
_LABEL_UNIT = re.compile(r"\b(?:tok(?:en)?s?/s|req(?:uest)?s?/s)\b|\((ns|us|ms|s|[kmg]i?b)\)", re.I)
_CACHE = r"(?:KV\s*缓存|键值缓存)"
_CACHE_NOUN = re.compile(rf"{_CACHE}(?:容量)?", re.I)
_COUNT_GAP = re.compile(
    r"\b(?:the )?(\d+(?:\.\d+)?)[- ]point (?:gap|difference) (?:is|equals) (\d+) questions?\b", re.I
)
_SCORE_WITH_RATE = re.compile(
    r"(?:准确率|正确率|得分)(?P<rate>\s*(?:与|和|及|以及|、)\s*(?:输出|生成|总)?吞吐(?:量|率)?)"
    r"[^，。；]{0,18}(?:差异|差距|相差)[^，。；]{0,10}"
    r"(?P<count>\d+|[一二两三四五六七八九十百]+)\s*(?:个\s*)?(?:问题|题)"
)


@dataclass(frozen=True)
class _Metric:
    family: str
    label: str
    source: str
    display: str
    dimension: str


_METRICS = (
    _Metric(
        "cache",
        "KV 缓存显存容量",
        r"\b(?:KV|key.value) cache (?:memory|bytes|size)\b",
        rf"{_CACHE}(?:的)?(?:可用)?(?:显存|内存|字节)(?:容量|用量|占用)?",
        "bytes",
    ),
    _Metric(
        "cache",
        "KV 缓存可容纳的词元数",
        r"\b(?:KV|key.value) cache (?:tokens?|token capacity|size)\b",
        rf"{_CACHE}(?:可(?:存|容纳)|的|可用|能存|所能容纳)?\s*(?:词元|令牌)(?:数|容量)?",
        "tokens",
    ),
    _Metric(
        "latency",
        "首词元等待",
        r"\b(?:TTFT|time to first token|first.token latency)\b",
        r"\bTTFT\b|首(?:字|个词元|词元)(?:等待|时延|延迟|耗时)",
        "time",
    ),
    _Metric(
        "latency",
        "每个输出词元耗时",
        r"\b(?:TPOT|time per output token)\b",
        r"\bTPOT\b|(?:每|单个)(?:输出)?(?:词元|令牌)(?:的)?(?:耗时|时延|延迟)",
        "time",
    ),
    _Metric(
        "latency",
        "整次请求耗时",
        r"\b(?:(?:request|e2e|end.to.end) latency|elapsed time)\b",
        r"(?:端到端|整次请求|单次请求|完整请求)(?:的)?(?:耗时|时延|延迟)",
        "time",
    ),
    _Metric(
        "startup",
        "显存分析阶段捕获耗时",
        r"\bmemory.profiling capture\b",
        r"显存(?:分析|测量|剖析)(?:阶段|时)?(?:图)?捕获(?:耗时|用时|时间)?",
        "time",
    ),
    _Metric(
        "startup",
        "引擎初始化耗时",
        r"\bengine (?:init|initialization)\b",
        r"引擎(?:启动|初始化)(?:耗时|用时|时间)?",
        "time",
    ),
    _Metric(
        "throughput",
        "输出词元吞吐",
        r"\b(?:output|generation|generated)(?: token)? (?:throughput|tok(?:en)?s?/s)\b",
        r"(?:生成|输出)(?:词元|令牌)?吞吐",
        "tok/s",
    ),
    _Metric(
        "throughput",
        "输入与输出合计吞吐",
        r"\btotal(?: token)? (?:throughput|tok(?:en)?s?/s)\b",
        r"总(?:词元|令牌)?吞吐|(?:输入与输出|输入和输出)(?:合计|总)?吞吐",
        "tok/s",
    ),
    _Metric(
        "throughput",
        "单卡吞吐",
        r"\b(?:per.GPU (?:throughput|tok(?:en)?s?/s)|tok(?:en)?s?/s/GPU)\b",
        r"(?:单卡|每卡|每张卡)(?:词元|令牌)?吞吐",
        "tok/s",
    ),
    _Metric(
        "throughput",
        "请求吞吐",
        r"\brequest throughput\b",
        r"请求(?:处理)?吞吐|每秒(?:处理)?请求(?:数|量)",
        "req/s",
    ),
    _Metric("quality", "准确率", r"^accuracy$", r"准确率|正确率", "%"),
)


@dataclass(frozen=True)
class MetricScopeIssue:
    display_quote: str
    note: str
    citations: tuple[dict, ...]
    qualified_display: str | None = None
    normalized_fact: str | None = None


def _number(cell):
    cell = _PAREN_DELTA.sub("", cell).strip()
    token_suffix = _TOKEN_SUFFIX.search(cell)
    value = cell[: token_suffix.start()].strip() if token_suffix else cell
    numbers = extract_numbers(value)
    if len(numbers) != 1 or numbers[0].raw != value:
        return None
    return replace(numbers[0], unit="tokens") if token_suffix else numbers[0]


def _pair(first, second, default_unit=""):
    before, after = _number(first), _number(second)
    if before is None or after is None or before.value <= 0 or after.value < 0:
        return None
    before = replace(before, unit=after.unit or default_unit) if not before.unit else before
    after = replace(after, unit=before.unit or default_unit) if not after.unit else after
    before_dimension, a = _canonical(before)
    after_dimension, b = _canonical(after)
    if before_dimension != after_dimension:
        return None
    return before_dimension, a, b


def _typed_pairs(cells):
    series = defaultdict(list)
    for label, before, after in cells:
        match = _LABEL_UNIT.search(label)
        unit = extract_numbers("1 " + (match[1] or match[0]))[0].unit if match else ""
        if not (pair := _pair(before, after, unit)):
            continue
        dimension, a, b = pair
        for metric in _METRICS:
            if re.search(metric.source, label, re.I) and (
                dimension == metric.dimension or (not dimension and metric.dimension != "bytes")
            ):
                series[metric].append(
                    (a, b, dimension or ("tokens" if metric.dimension == "tokens" else ""))
                )
    return series


def _reported_delta_rows(rows):
    """Accept arbitrary named comparison arms only when their displayed delta confirms direction."""
    for label, before, after, change in rows:
        delta = _number(change)
        pair = _pair(before, after)
        if delta is None or delta.unit != "%" or pair is None:
            continue
        _, a, b = pair
        if (
            (delta.value > 0 and b > a)
            or (delta.value < 0 and b < a)
            or (delta.value == 0 and a == b)
        ):
            yield label, before, after


def _labeled_arm_cells(header, baseline, candidate):
    count = _REPEAT_COUNT.search(candidate[0])
    for label, before, after in zip(header[1:], baseline[1:], candidate[1:], strict=True):
        values = re.split(r",\s+", after)
        if len(values) == 1 or (count and len(values) == int(count[1])):
            yield from ((label, before, value) for value in values)


def _source_series(catalog):
    for locator in catalog.values():
        for header, rows, citation in _tables(locator, min_rows=1):
            arrows = [i for i, column in enumerate(header) if _ARM_ARROW.search(column)]
            if arrows:
                cells = [
                    (header[i], *pair)
                    for i in arrows
                    for row in rows
                    if len(pair := _ARROW.split(row[i])) == 2
                ]
            elif (
                len(header) == 3
                and _BEFORE_ARM.fullmatch(header[1])
                and _AFTER_ARM.fullmatch(header[2])
            ):
                cells = rows
            elif (
                len(header) == 4
                and header[0].casefold() == "metric"
                and header[3].casefold() in {"change", "delta"}
            ):
                cells = _reported_delta_rows(rows)
            elif (
                len(rows) == 2
                and _BEFORE_ARM.fullmatch(rows[0][0])
                and _AFTER_ARM.fullmatch(rows[1][0])
            ):
                cells = _labeled_arm_cells(header, *rows)
            else:
                continue
            series = _typed_pairs(cells)
            for family in dict.fromkeys(metric.family for metric in series):
                siblings = {
                    metric: values for metric, values in series.items() if metric.family == family
                }
                yield family, siblings, citation


def _matches(changes, absolutes, pairs):
    if any((a, b, dimension) in absolutes for a, b, dimension in pairs):
        return True
    percentages = [(b - a) / a * 100 for a, b, _ in pairs]
    return any(
        len(values) > 1
        and any(
            all(
                delta.quantize(Decimal(1).scaleb(value.as_tuple().exponent), rounding=ROUND_HALF_UP)
                == value
                for value, delta in zip(values, percentages[i : i + len(values)], strict=True)
            )
            for i in range(len(percentages) - len(values) + 1)
        )
        for values in changes
    )


def comparison_metric_scope(display, catalog):
    """Resolve a measure only when exact pairs or a rounded series identify one labeled metric."""
    if gap := _SCORE_WITH_RATE.search(display):
        if issue := _question_gap_scope(display, gap, catalog):
            return issue
    single_claim = (
        sum(1 for _ in _PERCENT_SERIES.finditer(display))
        + sum(1 for _ in _ABSOLUTE_PAIR.finditer(display))
        == 1
    )
    series = list(_source_series(catalog)) if re.search(r"[%％]|从|由", display) else []
    if not any(len(siblings) > 1 for _, siblings, _ in series):
        return None
    for text, start, end, declared in _display_metric_clauses(display):
        families = {metric.family for metric in declared}
        if _CACHE_NOUN.search(text):
            families.add("cache")
        if len(families) != 1 or len(declared) > 1:
            continue
        changes = [
            tuple(
                item.value * (-1 if re.fullmatch(_REDUCTION, match["direction"]) else 1)
                for item in extract_numbers(match["values"])
                if item.unit == "%"
            )
            for match in _PERCENT_SERIES.finditer(text)
        ]
        absolutes = {
            (pair[1], pair[2], pair[0])
            for match in _ABSOLUTE_PAIR.finditer(text)
            if (pair := _pair(match["before"], match["after"]))
        }
        if not (absolutes or any(len(values) > 1 for values in changes)):
            continue
        matches = defaultdict(list)
        for family, siblings, citation in series:
            if family not in families:
                continue
            for metric, pairs in siblings.items():
                if _matches(changes, absolutes, pairs) and citation not in matches[metric]:
                    matches[metric].append(citation)
        if len(matches) != 1 or declared == matches.keys():
            continue
        (measured,) = matches
        if not any(
            measured in siblings and len(siblings) > 1 and citation in matches[measured]
            for _, siblings, citation in series
        ):
            continue
        if (
            not declared
            and measured.family == "cache"
            and any(
                (a, b, measured.dimension) in absolutes
                for _, siblings, _ in series
                for a, b, _ in siblings.get(measured, ())
            )
        ):
            continue
        qualified = None
        normalized = None
        if (
            not declared
            and measured.family == "cache"
            and len(list(_CACHE_NOUN.finditer(text))) == 1
        ):
            corrected = _CACHE_NOUN.sub(measured.label, text, count=1)
            qualified = display[:start] + corrected + display[end:]
            normalized = qualified if single_claim else None
        elif declared and single_claim:
            (named,) = declared
            if len(list(re.finditer(named.display, text, re.I))) == 1:
                corrected = re.sub(named.display, measured.label, text, count=1, flags=re.I)
                normalized = display[:start] + corrected + display[end:]
        return MetricScopeIssue(
            text.strip(),
            f"「{text.strip()}」里的读数对应原表的{measured.label}。"
            "写清测量对象及单位，其他指标按各自的列和同一条件核对。",
            tuple(matches[measured]),
            qualified,
            normalized,
        )
    return None


def _display_metric_clauses(display):
    for sentence in _SENTENCE.finditer(display):
        text = sentence[0]
        declared = {metric for metric in _METRICS if re.search(metric.display, text, re.I)}
        if len(declared) <= 1:
            yield text, sentence.start(), sentence.end(), declared
        else:
            for clause in re.finditer(r"[^，]+", text):
                labels = {
                    metric for metric in declared if re.search(metric.display, clause[0], re.I)
                }
                if len(labels) == 1:
                    yield (
                        clause[0],
                        sentence.start() + clause.start(),
                        sentence.start() + clause.end(),
                        labels,
                    )


def _question_gap_scope(display, gap, catalog):
    """Only a quality point gap in the adjacent trial can be converted to a question count."""
    stated = gap["count"]
    count = int(stated if stated.isdecimal() else _canonical_chinese_quantity("", stated))
    for family, siblings, table in _source_series(catalog):
        if family != "quality":
            continue
        points = {
            abs(a - b) * (100 if not dimension and max(a, b) <= 1 else 1)
            for pairs in siblings.values()
            for a, b, dimension in pairs
        }
        for row in catalog.values():
            if row["source_id"] != table["source_id"] or not 0 <= row["start"] - table["end"] <= 8:
                continue
            source_gap = _COUNT_GAP.match(row["quote"])
            if source_gap and int(source_gap[2]) == count and Decimal(source_gap[1]) in points:
                normalized = None
                if not (_PERCENT_SERIES.search(display) or _ABSOLUTE_PAIR.search(display)):
                    normalized = display[: gap.start("rate")] + display[gap.end("rate") :]
                return MetricScopeIssue(
                    gap[0],
                    f"「{gap[0]}」里的题数差只对应原表的准确率。吞吐量若保留，按输出词元每秒单独归因。",
                    (table, row),
                    normalized_fact=normalized,
                )
    return None
