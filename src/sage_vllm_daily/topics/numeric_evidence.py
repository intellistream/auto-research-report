"""Match a PR's measurements without inventing units for unlabelled numbers.

The shared review parser already handles units, comparison arms and Markdown
tables. Its private helpers are kept behind this small adapter because the
public ``extract_numbers`` API intentionally returns only literal units. Topic
excerpts additionally need metric-labelled rows whose table header was cut off.
"""

import re
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal

from sage_vllm_daily.review import rules
from sage_vllm_daily.review.profile import ReportProfile

_PROFILE = ReportProfile()
_CODE = re.compile(r"```(?:diff|patch)\b.*?(?:```|\Z)", re.I | re.S)
_CONNECTOR = re.compile(
    r"\s*(?:降至|升至|增加到|减少到|到|至|和|及|对|to|→|->|[–—~～/、])\s*", re.I
)
_COUNT_FRACTION = re.compile(r"(?<![A-Za-z0-9_.])\d+/\d+(?![A-Za-z0-9_.%])")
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
    r"median|mean|p\d+(?:\.\d+)?|基线|优化前|优化后)",
    re.I,
)
_EXTRA_METRICS = {
    "throughput": ("tokens/s", "tok/s", "toks/s", "requests/s", "req/s", "qps", "rps"),
    "latency": ("wall time", "wall"),
    "acceptance": ("acceptance", "接受率", "接收率"),
    "accuracy": ("accuracy", "准确率", "正确率"),
}
_MEASUREMENT_DENIAL = re.compile(
    r"\b(?:not|never)\s+(?:\w+\s+){0,3}(?:measured|benchmarked|tested|run|supplied|reported|provided)\b|"
    r"\b(?:no|without)\s+(?:\w+\s+){0,2}(?:measurements?|measuring|benchmarks?|speedup|"
    r"measurable|improvement|benefit|(?:performance|test)\s+(?:data|results))\b|"
    r"(?:未|没有|尚无)(?:提供|给出|进行|实际|报告)?(?:测量|测得|测试数据|性能数据|基准结果)|"
    r"未(?:运行|执行|测试|验证)",
    re.I,
)


@dataclass(frozen=True)
class _Fact:
    number: rules.ExtractedNumber
    metric: str | None
    direction: int = 0


def _metric(text):
    hits = []
    for kind in ("latency", "throughput", "memory", "ttft", "tpot", "acceptance", "accuracy"):
        for alias in (*_PROFILE.glossary.get(kind, ()), *_EXTRA_METRICS.get(kind, ())):
            pattern = re.escape(alias)
            if alias in {"qps", "rps"}:
                pattern = rf"(?<![A-Za-z]){pattern}(?![A-Za-z])"
            for match in re.finditer(pattern, text, re.I):
                hits.append((match.start(), kind))
    return max(hits)[1] if hits else None


def _metric_at(text, number):
    # An unrelated later comma clause (e.g. GSM8K accuracy) cannot label an
    # earlier concurrency multiplier. Keep a following label such as "15 s
    # wall" only within the number's own clause.
    prefix = re.split(r"[,，;；。!?！?]", text[: number.start])[-1]
    suffix = re.split(r"[,，;；。!?！?]", text[number.end :])[0]
    return _metric(prefix) or _metric(suffix)


def _numbers(text):
    numbers = _per_token_units(rules._context_numbers(text, _PROFILE), text)
    count_spans = [match.span() for match in _COUNT_FRACTION.finditer(text)]
    counts = {
        index
        for index, number in enumerate(numbers)
        if not rules.extract_numbers(number.raw)[0].unit
        and any(start <= number.start and number.end <= end for start, end in count_spans)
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
            and _CONNECTOR.fullmatch(text[before.end : after.start])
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


def _fact(number, text, metric=None):
    metric = metric or _metric_at(text, number)
    if metric == "tpot" and number.unit in rules._SCALES:
        if rules._SCALES[number.unit][0] == "time":
            number = replace(number, unit=number.unit + "/token")
    direction = rules._direction(text, metric)
    if number.unit == "%" and number.raw.startswith(("-", "−", "+")):
        direction = -1 if number.value < 0 else 1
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
    cell = re.sub(r"\([^()]*\)|（[^（）]*）", "", cell.replace("**", "")).strip(" `*")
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
        if shared in {"%", "x"}:
            shared = None
        return [
            replace(number, unit=shared) if shared and not number.unit else number
            for number in group
        ]

    for value in values:
        value = re.sub(r"(?:[¹²³⁴⁵⁶⁷⁸⁹⁰†‡]+|\[\^[^\]]+\])$", "", value.strip())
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
    prose = re.sub(r"\([^()]*\)|（[^（）]*）", "", cell.replace("**", ""))
    for clause in re.split(r"[,，](?!\d)|[;；]", prose):
        if _metric(clause):
            for number in _numbers(clause):
                if number.unit:
                    yield _fact(number, clause)


def _excerpt_table_facts(body):
    """Read explicit metric rows and a unit caption immediately before a table."""
    caption = None
    header = None
    for line in body.replace("\r", "").splitlines():
        if "|" not in line:
            header = None
            if line.strip():
                metric, units = _metric(line), _units(line)
                caption = (metric, next(iter(units))) if metric and len(units) == 1 else None
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if all(re.fullmatch(r":?-+:?", cell) for cell in cells):
            continue
        label = cells[0]
        row_metric, row_units = _metric(label), _units(label)
        has_values = any(
            list(_cell_numbers(cell)) or list(_inline_cell_facts(cell)) for cell in cells[1:]
        )
        if not has_values:
            header = cells
            continue
        for column, cell in enumerate(cells[1:], 1):
            metric, unit = row_metric, None
            if row_metric and len(row_units) == 1:
                unit = next(iter(row_units))
            elif not row_metric and caption and header and column < len(header):
                # Do not apply a TTFT caption to the input-length or other
                # independently labelled columns of the same table.
                if _COMPARISON_COLUMN.fullmatch(header[column].strip(" `*")):
                    metric, unit = caption
                elif re.fullmatch(r"change|delta|变化", header[column], re.I):
                    metric = caption[0]
            if not row_metric and header and column < len(header):
                metric = _metric(header[column]) or metric
            for number in _cell_numbers(cell):
                if number.unit.endswith("/token") and metric != "tpot":
                    continue
                if not number.unit:
                    if not unit:
                        continue
                    number = replace(number, unit=unit)
                elif (
                    unit
                    and number.unit != unit
                    and not (metric == "tpot" and number.unit == unit + "/token")
                ):
                    continue
                yield _fact(number, label, metric)
            yield from _inline_cell_facts(cell)


def _source_facts(body):
    for row in rules._table_cells(body, _PROFILE):
        for heading, number, metric in row:
            yield _fact(number, heading, metric)
    yield from _excerpt_table_facts(body)
    # Table cells need their own metric/unit binding, so never also flatten
    # a table row into ordinary prose and lose those boundaries.
    prose = "\n".join(line for line in body.splitlines() if "|" not in line)
    for sentence in rules._sentences(prose):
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
    if claim.metric and source.metric and claim.metric != source.metric:
        return False
    # A generic percentage or unnamed timing does not establish a named
    # throughput, TTFT or TPOT result.
    if (
        claim.metric
        and not source.metric
        and (claim.number.unit in {"%", "x"} or claim.metric in {"latency", "ttft", "tpot"})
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
    if claim.number.unit == source.number.unit == "%":
        return (
            abs(claim.number.value) == abs(source.number.value)
            and claim.direction != 0
            and claim.direction == source.direction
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


def unsupported_fields(progress, source, fields):
    body = _CODE.sub("", source.get("summary", ""))
    facts = list(_source_facts(body))
    graph_pair_numbers = {
        _canonical(number)
        for line in body.replace("**", "").splitlines()
        if re.search(r"\bbase\s+graph\b.{0,30}\bMTP\s+graph\b", line, re.I)
        for number in _numbers(line)
        if number.unit
    }
    unsupported = []
    for field in fields:
        claims = [
            _fact(number, sentence)
            for sentence in rules._assertions(progress[field], _PROFILE)
            for number in _numbers(sentence)
            if number.unit
        ]
        text = progress[field]
        graph_pair = any(_canonical(claim.number) in graph_pair_numbers for claim in claims)
        omitted_arms = graph_pair and not (
            re.search(r"(?<![A-Za-z])MTP(?![A-Za-z])|多.?token预测|投机解码", text, re.I)
            and re.search(
                r"(?<![A-Za-z])base(?![A-Za-z])|无\s*MTP|无投机|非投机|不启用|未启用|关闭",
                text,
                re.I,
            )
        )
        if omitted_arms or any(
            not any(_matches(claim, fact) for fact in facts) for claim in claims
        ):
            unsupported.append(field)
    return unsupported
