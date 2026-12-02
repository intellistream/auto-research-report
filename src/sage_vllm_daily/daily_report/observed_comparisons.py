"""Guard explicit measured comparisons whose scope changes the reader's conclusion."""

import re
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from typing import NamedTuple

from sage_vllm_daily.operators.search.screen_input import measurement_comparisons
from sage_vllm_daily.review.rules import extract_numbers

_SENTENCE = re.compile(r"[^。！？；\r\n]+")
_COUNT = r"(?:\d{1,3}(?:,\d{3})+|\d+)"
_RATIO = re.compile(rf"(?<![\d,/])({_COUNT})\s*/\s*({_COUNT})(?![\d,/])")
_AWAKE_CONTROL = re.compile(
    r"\b(?:awake|non[- ]sleep(?:ing)?|never[- ]slept) control(?: run)?\b", re.I
)
_OUTPUTS = re.compile(
    r"\b(?:outputs?|tokens?)\b[^.\r\n]{0,65}\b(?:identical|match(?:es|ed)?)\b", re.I
)
_DISPLAY_OUTPUT_MATCH = re.compile(r"输出|结果|词元")
_DISPLAY_AWAKE_CONTROL = re.compile(
    r"(?:持续|始终|保持)?(?:唤醒|清醒|常醒|未休眠|未睡眠|不休眠)(?:的|组|态|状态)?[^。！？；]{0,8}对照"
    r"|对照[^。！？；]{0,12}(?:保持唤醒|未休眠|不休眠|清醒)"
)
_DISPLAY_WITHIN_SLEEP = re.compile(r"(?:同一次|本次)?(?:睡眠|休眠|唤醒)前后")
_QUALITY_NAME = (
    r"(?<![A-Za-z\d])(?:GSM8K|MMLU(?:-Pro)?|GPQA|HumanEval|AIME(?:\s*\d{4})?)(?![A-Za-z\d])"
)
_QUALITY = re.compile(_QUALITY_NAME, re.I)
_SCORES_BY_VARIANT = re.compile(
    rf"(?P<metric>{_QUALITY_NAME})"
    r"[^()\r\n]{0,80}\(\s*(?P<baseline>\d+(?:\.\d+)?)\s*%\s+before\s*[;,]"
    r"(?P<arms>[^()\r\n]{1,130})\s+after\s*\)",
    re.I,
)
_PERCENT_ARM = re.compile(r"(\d+(?:\.\d+)?)\s*%\s+([A-Za-z][A-Za-z\d-]*)")
_UNCHANGED = re.compile(r"不变|一致|持平|没有(?:变化|下降)|未(?:变|下降)")
_UNCERTAIN = re.compile(r"(?:不足以|无法|不能|不可)[^，。；]{0,24}(?:不变|一致|持平)")
_COLD_REQUEST = re.compile(r"\bfirst cold\b[^.!?\r\n]{0,55}\b(?:prompt|request)\b", re.I)
_STARTUP_ZH = re.compile(
    r"启动(?:耗时|时间|时延)|(?:冷启动|引擎启动|服务启动)[^，。；]{0,8}(?:由|从)"
)
_DURATION_SCALE = {"s": Decimal(1000), "ms": Decimal(1), "us": Decimal("0.001")}
_FACTOR = r"\d{1,4}(?:\.\d{1,6})?"
_BETWEEN = r"(?:至|到|[–—~～-])"
_SPEED_ACTIONS = (
    ("encoder", r"编码器(?:执行)?|编码", "编码速度"),
    ("decoder", r"解码(?:器|步)?(?:执行)?", "解码速度"),
    ("kernel", r"内核(?:执行)?", "内核执行速度"),
    ("prefill", r"预填充", "预填充速度"),
)
_ELAPSED_FACTOR = re.compile(
    rf"(?P<action>{'|'.join(pattern for _, pattern, _ in _SPEED_ACTIONS)})?"
    r"(?:延迟|时延|耗时|用时|等待时间)"
    r"(?:(?:相较于|相对于|相比|较|相对|比)\s*(?P<baseline>[^，。；！？\r\n]{1,45}?))?"
    rf"\s*(?:提升|提高)\s*(?P<approx>大约|约)?\s*(?P<value>(?P<low>{_FACTOR})"
    rf"(?:\s*{_BETWEEN}\s*(?P<high>{_FACTOR}))?)\s*倍"
)
_CARRIED_FACTOR = re.compile(
    rf"^，\s*(?P<scope>(?P<relation>超过|大于|不超过|不少于|至少|至多)"
    rf"\s*(?P<tokens>\d[\d,]*)\s*个?(?:词元|令牌)的批次)"
    rf"\s*(?:提升|提高)\s*(?P<approx>大约|约)?\s*(?P<value>(?P<low>{_FACTOR})"
    rf"(?:\s*{_BETWEEN}\s*(?P<high>{_FACTOR}))?)\s*倍"
)
_SOURCE_FACTOR = rf"(?P<low>{_FACTOR})(?:\s*[x×]?\s*[-–—]\s*(?P<high>{_FACTOR}))?\s*[x×]"
_FASTER_LATENCY = re.compile(
    rf"\b(?:faster than [^:\r\n]{{1,100}}|speedup)\s*:\s*{_SOURCE_FACTOR}\s+"
    r"(?:(?:geomean|geometric mean)\s+)?(?P<action>encoder|decoder|decode|kernel|prefill)"
    r"(?:[ -]step)?\s+(?:latency|time|duration)\b",
    re.I,
)
_FASTER_BATCH = re.compile(
    rf"^[^,.;\r\n]{{0,90}},\s*{_SOURCE_FACTOR}\s+on batches above (?P<tokens>\d[\d,]*) tokens\b",
    re.I,
)
_ELAPSED_DROP = re.compile(
    r"(?:延迟|时延|耗时|用时|等待时间)\s*(?:从|由)\s*(?:约\s*)?"
    rf"(?P<before>{_FACTOR})\s*(?P<before_unit>毫秒|微秒|秒)\s*"
    r"(?:降到|降至|降低到|降低至|缩短到|缩短至)\s*(?:约\s*)?"
    rf"(?P<after>{_FACTOR})\s*(?P<after_unit>毫秒|微秒|秒)，\s*"
    rf"(?P<change>(?P<approx>大约|约)?\s*(?:提升|提高)\s*(?P<post_approx>大约|约)?\s*"
    rf"(?P<percent>{_FACTOR})\s*[%％])"
)
_PAIRED_DURATION = re.compile(
    r"\bBefore (?:the )?(?:optimization|change|fix),\s+"
    r"(?P<object>[A-Za-z][A-Za-z\d_(). -]{0,60}?)\s+"
    rf"(?:took|takes|averaged|was)\s+(?:an average of\s+)?(?P<before>{_FACTOR})\s*"
    r"(?P<before_unit>ms|[uµμ]s|s)\b"
    r"[\s\S]{0,600}?\bAfter (?:the )?(?:optimization|change|fix),\s+(?P=object)\s+"
    rf"(?:took|takes|averaged|was)\s+(?:an average of\s+)?(?P<after>{_FACTOR})\s*"
    r"(?P<after_unit>ms|[uµμ]s|s)\b",
    re.I,
)
_DISPLAY_DURATION_UNITS = {"秒": "s", "毫秒": "ms", "微秒": "us"}
_POSITIVE_MULTIPLIER = re.compile(
    rf"(?<![\w.])\+\s*(?P<low>{_FACTOR})(?:\s*[x×]?\s*{_BETWEEN}\s*\+?\s*"
    rf"(?P<high>{_FACTOR}))?\s*[x×](?![A-Za-z])",
    re.I,
)
_DISPLAY_MULTIPLIER = re.compile(
    rf"(?:达到|达到了|为|是|提升|提高|增加|增长|增至|快)[^，。；！？\r\n\d]{{0,24}}"
    rf"(?P<low>{_FACTOR})(?:\s*{_BETWEEN}\s*(?P<high>{_FACTOR}))?\s*倍"
)
_MULTIPLIER_METRIC = re.compile(
    r"(?P<tpot>\b(?:TPOT|time per output token)\b(?:\s+latency)?|每(?:个)?(?:输出)?词元(?:的)?耗时)"
    r"|(?P<ttft>\b(?:TTFT|time to first token)\b|首(?:字|词元)(?:等待|延迟|时延)(?:时间)?)"
    r"|(?P<throughput>\b(?:throughput|QPS)\b|吞吐(?:量|率)?)"
    r"|(?P<latency>\blatency\b|延迟|时延)",
    re.I,
)
_MULTIPLIER_UNCERTAIN = re.compile(
    r"口径(?:不明|待核|有歧义)|含义(?:不明|待核)|无法确定|不能确定|未作换算"
)
_MULTIPLIER_BEFORE = re.compile(r"\b(?:baseline|before|main|stock|old|control)\b", re.I)
_MULTIPLIER_AFTER = re.compile(r"\b(?:after|new|this PR|optimized|candidate|patched)\b", re.I)


def _multiplier_metric(text, start, end):
    left = max((text.rfind(mark, 0, start) for mark in "\n。；;!?"), default=-1) + 1
    right = min(
        (position for mark in "\n。；;!?" if (position := text.find(mark, end)) >= 0),
        default=len(text),
    )
    matches = list(_MULTIPLIER_METRIC.finditer(text, max(left, start - 80), min(right, end + 80)))
    if not matches:
        return None
    nearest = min(matches, key=lambda match: max(start - match.end(), match.start() - end, 0))
    if nearest.lastgroup == "throughput":
        prefix = text[max(left, nearest.start() - 30) : nearest.start()]
        for scope, pattern in (
            ("e2e", r"(?:\be2e|end.to.end|端到端)[ -]*(?:token |词元)?$"),
            ("output", r"(?:\boutput|\bgeneration|\bgenerated|输出|生成)[ -]*(?:token |词元)?$"),
            ("total", r"(?:\btotal|总|合计)[ -]*(?:token |词元)?$"),
            ("request", r"(?:\brequest|请求)[ -]*(?:处理)?$"),
            ("gpu", r"(?:per.GPU|单卡|每卡|每张卡)[ -]*(?:token |词元)?$"),
        ):
            if re.search(pattern, prefix, re.I):
                return scope + "_throughput"
        if nearest[0].casefold() == "qps":
            return "request_throughput"
    return nearest.lastgroup


def _same_multiplier_metric(first, second):
    return first == second or (
        first is not None
        and second is not None
        and "throughput" in {first, second}
        and first.endswith("throughput")
        and second.endswith("throughput")
    )


def _raw_multiplier_pair(first, second):
    before, after = extract_numbers(first.strip()), extract_numbers(second.strip())
    if len(before) != 1 or len(after) != 1:
        return None
    a, b = before[0], after[0]
    if a.unit != b.unit or a.unit in {"%", "x", "倍"} or a.value <= 0 or b.value <= 0:
        return None
    return b.value / a.value


def _paired_multiplier_factors(sources, metric):
    for source in sources:
        for comparison in measurement_comparisons(source, 0):
            text = comparison["text"].replace("*", "").replace("`", "")
            if comparison["kind"] == "table":
                rows = [
                    [cell.strip() for cell in line.strip().strip("|").split("|")]
                    for line in text.splitlines()
                ]
                header, data = rows[0], rows[2:]
                before = [i for i, cell in enumerate(header) if _MULTIPLIER_BEFORE.search(cell)]
                after = [i for i, cell in enumerate(header) if _MULTIPLIER_AFTER.search(cell)]
                if len(before) == len(after) == 1:
                    for row in data:
                        if len(row) == len(header) and _same_multiplier_metric(
                            metric, _multiplier_metric(row[0], 0, len(row[0]))
                        ):
                            if factor := _raw_multiplier_pair(row[before[0]], row[after[0]]):
                                yield factor
                elif (
                    len(data) == 2
                    and _MULTIPLIER_BEFORE.search(data[0][0])
                    and _MULTIPLIER_AFTER.search(data[1][0])
                ):
                    for i, label in enumerate(header[1:], 1):
                        if len(data[0]) == len(data[1]) == len(header) and _same_multiplier_metric(
                            metric, _multiplier_metric(label, 0, len(label))
                        ):
                            if factor := _raw_multiplier_pair(data[0][i], data[1][i]):
                                yield factor
            else:
                # Absolute readings, attached to this metric, are distinct from x/% summaries.
                readings = [
                    value
                    for value in comparison["values"]
                    if value["unit"].casefold() not in {"x", "×", "%", "％", "倍"}
                    and _same_multiplier_metric(
                        metric, _multiplier_metric(source, value["start"], value["end"])
                    )
                ]
                if len(readings) == 2 and re.search(
                    r"\bfrom\b|\bbaseline\b|\bbefore\b", text, re.I
                ):
                    if factor := _raw_multiplier_pair(
                        readings[0]["number"] + readings[0]["unit"],
                        readings[1]["number"] + readings[1]["unit"],
                    ):
                        yield factor


def _ambiguous_positive_multipliers(display, catalog):
    sources = tuple(row["quote"] for row in catalog.values())
    for claim in _DISPLAY_MULTIPLIER.finditer(display):
        left = (
            max((display.rfind(mark, 0, claim.start()) for mark in "。；;！？\n"), default=-1) + 1
        )
        right = min(
            (
                position
                for mark in "。；;！？\n"
                if (position := display.find(mark, claim.end())) >= 0
            ),
            default=len(display),
        )
        clause = display[left:right]
        if _MULTIPLIER_UNCERTAIN.search(clause):
            continue
        metric = _multiplier_metric(display, claim.start(), claim.end())
        if metric is None:
            continue
        low, high = _factor_range(claim)
        ambiguous = []
        ambiguous_metrics = set()
        for row in catalog.values():
            source = row["quote"].replace("*", "")
            for match in _POSITIVE_MULTIPLIER.finditer(source):
                source_low, source_high = _factor_range(match)
                source_metric = _multiplier_metric(source, match.start(), match.end())
                if _same_multiplier_metric(metric, source_metric) and any(
                    source_low + offset <= low <= high <= source_high + offset for offset in (0, 1)
                ):
                    ambiguous.append(row)
                    ambiguous_metrics.add(
                        metric if source_metric == "throughput" else source_metric
                    )
                    break
        if not ambiguous:
            continue
        if all(
            all(
                any(
                    value.quantize(
                        Decimal(1).scaleb(target.as_tuple().exponent), rounding=ROUND_HALF_UP
                    )
                    == target
                    for value in _paired_multiplier_factors(sources, paired_metric)
                )
                for target in {low, high}
            )
            for paired_metric in ambiguous_metrics
        ):
            continue
        yield ObservationIssue(
            "原文的正号倍数（+…x）未说明是增幅还是相对原值，且没有同一指标的成对原始读数支持。"
            "不要确定换算成原来的几倍；保留无歧义的实测指标，或明确标出口径待核。",
            ambiguous,
        )


def ambiguous_positive_multiplier(display, sources):
    """Return a targeted repair note without choosing an interpretation of +Nx."""
    catalog = {str(i): {"quote": source} for i, source in enumerate(sources)}
    issue = next(_ambiguous_positive_multipliers(display, catalog), None)
    return issue.note if issue else None


class ObservationIssue(NamedTuple):
    note: str
    citations: list[dict]


def ambiguous_speedup_direction(display):
    """Identify a time quantity described with a positive performance verb."""
    return bool(_ELAPSED_FACTOR.search(display) or _ELAPSED_DROP.search(display))


def _factor_range(match):
    return Decimal(match["low"]), Decimal(match["high"] or match["low"])


def _source_speedups(sources):
    for source in sources:
        text = source.replace("*", "")
        for result in _FASTER_LATENCY.finditer(text):
            action = result["action"].casefold()
            batch = _FASTER_BATCH.match(text[result.end() :])
            yield (
                "decoder" if action == "decode" else action,
                _factor_range(result),
                ((int(batch["tokens"].replace(",", "")), _factor_range(batch)) if batch else None),
            )


def _factor_edit(display, match, source_speedups):
    action = next(
        (
            (kind, label)
            for kind, pattern, label in _SPEED_ACTIONS
            if re.fullmatch(pattern, match["action"] or "")
        ),
        None,
    )
    if action is None:
        return None
    kind, label = action
    factor = _factor_range(match)
    if not Decimal(1) < factor[0] <= factor[1]:
        return None
    readings = {scope for name, value, scope in source_speedups if name == kind and value == factor}
    if not readings:
        return None
    end = match.end()
    baseline = (match["baseline"] or "原先").strip().removesuffix("的")
    comparison = "约为" if match["approx"] else "为"
    text = f"{label}{comparison}{baseline}的 {match['value']} 倍"
    if carry := _CARRIED_FACTOR.match(display[end:]):
        scope = int(carry["tokens"].replace(",", "")), _factor_range(carry)
        if (
            carry["relation"] not in {"超过", "大于"}
            or readings != {scope}
            or not Decimal(1) < scope[1][0] <= scope[1][1]
        ):
            return None
        comparison = "约为" if carry["approx"] else "为"
        text += f"，在{carry['scope']}中，加速比{comparison} {carry['value']} 倍"
        end += carry.end()
    return match.start(), end, text


def _paired_duration(match):
    def to_milliseconds(key):
        unit = match[key + "_unit"].casefold().replace("µ", "u").replace("μ", "u")
        unit = _DISPLAY_DURATION_UNITS.get(unit, unit)
        return Decimal(match[key]) * _DURATION_SCALE[unit]

    return to_milliseconds("before"), to_milliseconds("after")


def repair_speedup_direction(display, sources):
    """Reword only source-proven speed ratios and paired reductions."""
    factors = list(_ELAPSED_FACTOR.finditer(display))
    drops = list(_ELAPSED_DROP.finditer(display))
    if not factors and not drops:
        return display
    sources = tuple(sources)
    source_speedups = tuple(_source_speedups(sources)) if factors else ()
    edits = [edit for match in factors if (edit := _factor_edit(display, match, source_speedups))]
    if drops:
        pairs = {
            _paired_duration(pair)
            for source in sources
            for pair in _PAIRED_DURATION.finditer(source)
        }
        for match in drops:
            before, after = _paired_duration(match)
            reported = Decimal(match["percent"])
            if not before > after >= 0 or (before, after) not in pairs:
                continue
            reduction = 100 * (before - after) / before
            if (
                reduction.quantize(
                    Decimal(1).scaleb(reported.as_tuple().exponent), rounding=ROUND_HALF_UP
                )
                == reported
            ):
                approximate = "约" if match["approx"] or match["post_approx"] else ""
                edits.append((*match.span("change"), f"降幅{approximate} {match['percent']}%"))
    for start, end, text in sorted(edits, reverse=True):
        display = display[:start] + text + display[end:]
    return display


def _ratios(text):
    return {
        tuple(int(value.replace(",", "")) for value in match.groups())
        for match in _RATIO.finditer(text)
    }


def _durations(text):
    return {
        number.value * _DURATION_SCALE[number.unit]
        for number in extract_numbers(text)
        if number.unit in _DURATION_SCALE
    }


def _awake_comparisons(display, catalog):
    # A count alone never identifies a run. Consider only exact output-count
    # statements and leave competing comparator explanations to the reviewer.
    clauses = [
        match[0]
        for match in _SENTENCE.finditer(display)
        if _DISPLAY_OUTPUT_MATCH.search(match[0])
        and _UNCHANGED.search(match[0])
        and _ratios(match[0])
    ]
    if not clauses:
        return
    awake, other = defaultdict(list), set()
    for row in catalog.values():
        for line in row["quote"].splitlines():
            if not _OUTPUTS.search(line):
                continue
            for count in _ratios(line):
                if _AWAKE_CONTROL.search(line):
                    awake[count].append(row)
                else:
                    other.add(count)
    for clause in clauses:
        for count in sorted(_ratios(clause) - other):
            if not awake[count] or (
                _DISPLAY_AWAKE_CONTROL.search(clause) and not _DISPLAY_WITHIN_SLEEP.search(clause)
            ):
                continue
            numerator, denominator = count
            yield ObservationIssue(
                f"原文的 {numerator}/{denominator} 是休眠组与保持唤醒的独立对照的输出比较。"
                "在这组计数所在句写明对照对象，保留各次复测自己的计数。",
                awake[count],
            )


def _paired_score_scope(display, catalog):
    clauses = []
    for sentence in _SENTENCE.finditer(display):
        previous = ""
        for clause in re.split(r"[，,]", sentence[0]):
            if (
                _QUALITY.search(clause)
                and _UNCHANGED.search(clause)
                and not _UNCERTAIN.search(clause)
            ):
                setting = previous if previous.strip().endswith(("下", "时")) else ""
                clauses.append((clause, setting, _durations(sentence[0])))
            previous = clause
    if not clauses:
        return
    for row in catalog.values():
        raw = row["quote"]
        for match in _SCORES_BY_VARIANT.finditer(raw):
            arms = [
                (Decimal(score), variant) for score, variant in _PERCENT_ARM.findall(match["arms"])
            ]
            if len(arms) < 2 or len({variant.casefold() for _, variant in arms}) != len(arms):
                continue
            baseline = Decimal(match["baseline"])
            changed = {variant for score, variant in arms if score != baseline}
            unchanged = {variant for score, variant in arms if score == baseline}
            if not changed or not unchanged:
                continue
            paired_durations = _durations(raw)
            for clause, setting, display_times in clauses:
                if match["metric"].casefold() not in {
                    m[0].casefold() for m in _QUALITY.finditer(clause)
                }:
                    continue
                # The paired readings tie the displayed claim to this same test.
                if len(paired_durations) < 2 or not paired_durations <= display_times:
                    continue
                names = {
                    variant
                    for _, variant in arms
                    if re.search(
                        rf"(?<![A-Za-z\d_-]){re.escape(variant)}(?![A-Za-z\d_-])",
                        setting + clause,
                        re.I,
                    )
                }
                if names and names <= unchanged:
                    continue
                yield ObservationIssue(
                    f"{match['metric']} 的原文按设置分别给分。"
                    "持平只对应与基线相同的设置。把有变化的设置及其读数单独交代，或收窄到有证据的结论。",
                    [row],
                )


def _request_timing_scope(display, catalog):
    timings = [
        _durations(match[0])
        for match in _SENTENCE.finditer(display)
        if _STARTUP_ZH.search(match[0])
    ]
    if not timings:
        return
    requests, other = [], set()
    for row in catalog.values():
        # Keep the paired numbers and the endpoint in one original sentence.
        for text in re.split(r"(?<=[.!?])\s+(?=[A-Z])|\r?\n", row["quote"]):
            pair = _durations(text)
            if len(pair) != 2:
                continue
            if _COLD_REQUEST.search(text):
                requests.append((pair, row))
            else:
                other.add(frozenset(pair))
    for readings in timings:
        for pair, row in requests:
            if pair <= readings and frozenset(pair) not in other:
                yield ObservationIssue(
                    "这组耗时测的是首个冷请求。保留实际输入长度，并将指标写成请求耗时。",
                    [row],
                )


def observed_comparison_issues(display, catalog):
    """Collect grounded objections even if the editor cites a nearby source passage."""
    return [
        *_awake_comparisons(display, catalog),
        *_paired_score_scope(display, catalog),
        *_request_timing_scope(display, catalog),
        *_ambiguous_positive_multipliers(display, catalog),
    ]
