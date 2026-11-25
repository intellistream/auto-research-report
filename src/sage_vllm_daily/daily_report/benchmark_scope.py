"""Bind a pair of displayed benchmark percentages to its cited table condition."""

import re
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from itertools import combinations

from sage_vllm_daily.agents.research import _canonical_chinese_quantity, _numbers
from sage_vllm_daily.operators.search.screen_input import measurement_comparisons
from sage_vllm_daily.review.rules import _rounded, extract_numbers

_PERCENT = re.compile(r"(?<![\d.])([+−-]?\d{1,9}(?:\.\d{1,9})?)\s*[%％]")
_CLAUSE = re.compile(r"[^；;。！？\r\n]+")
_GROUP = re.compile(r"method|model|mode|algorithm|device|backend|platform|arch|hardware|variant")
_DELTA = re.compile(r"(?:\w+\s+)?(?:delta|gain|improvement|change)(?:\s*\(%\))?")
_BEFORE = re.compile(r"main|base|baseline|before|unpatched|control")
_AFTER = re.compile(r"pr|this pr|after|candidate|patched|optimized")
_OTHER_TRIAL = re.compile(r"另一|另一次|另外|单独|其余|则|改用|切换|不同|而在|另在")
_FOLLOWING = re.compile(r"^(?:这|该|上述|前述)(?:一|两)?组(?:结果|数据|读数|对照|测量|测试)")
_CAP_HEADER = re.compile(r"(?im)^\|\s*(?:parameter|setting)\s*\|\s*value\s*\|\s*$")
_CAP_ROW = re.compile(r"(?im)^\|\s*max(?:imum)?(?: request)? concurrency\s*\|\s*(\d+)\s*\|\s*$")
_STEADY_CONCURRENCY = re.compile(
    r"\b(?:constant|fixed|steady|sustained) concurrency\b"
    r"|\b(?:concurrency|in[- ]flight requests)\b[^.\r\n]{0,25}\b(?:held|maintained|kept|fixed|constant)\b",
    re.I,
)
_CHINESE_DIGITS = "零一二两三四五六七八九十"
_CHINESE_INTEGER = rf"[{_CHINESE_DIGITS}]+"
_FIXED_CONCURRENCY = re.compile(
    rf"(?:(?:固定|恒定)(?:的)?并发(?:度|数)?|并发(?:度|数)?(?:始终|固定|恒定))(?:为|在|=)?\s*"
    rf"(?P<value>\d+|{_CHINESE_INTEGER})(?![\d.{_CHINESE_DIGITS}点百千万])"
)
_CHINESE_DECIMAL = re.compile(rf"{_CHINESE_INTEGER}点[零一二三四五六七八九]+")
_TRIAL_REFERENCE = re.compile(r"^(?:这组|该组|该|上述|前述)(?:结果|数据|读数|对照|实测|实验|测试)")
_DISPLAY_METRIC = re.compile(r"吞吐|时延|延迟|等待|耗时|\b(?:TTFT|TPOT|ITL)\b", re.I)
_METRIC_HEADER = re.compile(r"\b(?:throughput|latency|TTFT|TPOT|ITL|QPS)\b", re.I)
_COMPARISON_ARM = re.compile(
    r"\b(?:baseline|candidate|enabled|disabled|before|after|control|patched|main)\b", re.I
)
_SETUP_SPLIT = re.compile(
    r"(?im)^#{1,6}\s*(?:another|separate|accuracy|gsm8k|evaluation|offline)\b"
)
_ELAPSED_COLUMN = re.compile(
    r"(?:e2e |end to end |request |total )?(?:latency|elapsed time|total time)(?: \((s|ms|us)\))?"
)
_GENERATED_COLUMN = re.compile(r"output (?:len|length|tokens)|generated (?:len|length|tokens)")
_ARM_COLUMN = re.compile(r"code|implementation|variant")
_ELAPSED_SETUP_COLUMN = re.compile(
    r"tp|tensor parallel(?: size)?|mm encoder|model|device|backend|configuration|workload|"
    r"(?:batch|input|request)(?: size| length| len| tokens)?|concurrency"
)
_ELAPSED_RESULT = re.compile(r"延迟|时延|耗时|用时|\blatency\b", re.I)
_OUTPUT_CHANGE = re.compile(
    r"(?:输出|生成)(?:的)?(?:长度|词元(?:数)?|令牌(?:数)?|\s*tokens?)?\s*(?:从|由)\s*"
    r"(?P<before>\d[\d,]*)\s*(?:个?(?:词元|令牌)|tokens?)?\s*"
    r"(?:降|缩短|缩|增|升|变|减|变更)?(?:到|至|为|成|→)\s*(?P<after>\d[\d,]*)",
    re.I,
)
_DURATION_SCALE = {"s": Decimal(1000), "ms": Decimal(1), "us": Decimal("0.001")}
_KERNEL_PROFILE = re.compile(
    r"\b(?:kernel profile|per[- ]kernel (?:profile|timing)|profile of individual kernels)\b", re.I
)
_PROFILE_PER_FORWARD = re.compile(r"\bGPU\s+([uµμ]s|ms|s)\s+per (?:forward|step)\b", re.I)
_PROFILE_TOTAL = re.compile(r"(?:total|overall|all kernels|full forward)(?:[ \t].*)?", re.I)
_PROFILE_BEFORE = re.compile(r"(?:^|,\s*)(?:main|baseline|before)$", re.I)
_PROFILE_AFTER = re.compile(r"(?:this PR|after|candidate)", re.I)
_PROFILE_VALUE = re.compile(r"\d{1,9}(?:\.\d{1,6})?")
_DISPLAY_WHOLE_TRIAL = re.compile(
    r"服务端|整机|端到端|单次请求|(?:每(?:次)?|单次|整个|完整)(?:模型)?\s*(?:前向|forward)",
    re.I,
)
_DISPLAY_LOCAL_TRIAL = re.compile(
    r"内核|算子|分项|局部(?:时间|耗时|计时|测量)|输入准备(?:耗时|时间)"
)
_LOCAL_PER_FORWARD = re.compile(
    r"(?:内核|算子)(?:的)?(?:在|按)?(?:每(?:次)?|单次)前向(?:中|内)?[^，。]{0,12}$"
)
_DISPLAY_TIME_DELTA = re.compile(
    r"(?:省(?:下|去)?|节省|减少|缩短|降低|少)\s*(?:了\s*)?(?:约\s*)?"
    r"(?P<first>\d{1,5}(?:\.\d{1,6})?)\s*"
    r"(?:(?:[–—~～-]|至|到)\s*(?P<last>\d{1,5}(?:\.\d{1,6})?)\s*)?"
    r"(?P<unit>微秒|毫秒|秒|[uµμ]s|ms|s)(?![A-Za-z])",
    re.I,
)
_TIME_UNITS = {"微秒": "us", "毫秒": "ms", "秒": "s", "µs": "us", "μs": "us"}


@dataclass(frozen=True)
class _Axis:
    header: str
    label: str
    names: str
    shorthand: str = ""


_AXES = (
    _Axis(
        r"(?:p\s+)?max num batched tokens|batch token (?:cap|limit)",
        "批处理词元上限",
        r"批处理(?:词元)?上限|每批词元上限|max_num_batched_tokens",
        "上限",
    ),
    _Axis(r"batch(?: size)?", "批大小", r"批大小|批次大小|批量|batch size"),
    _Axis(
        r"concurrency|concurrent requests|requests in flight",
        "并发数",
        r"并发(?:请求数|数|度)?|在途请求数|concurrency",
    ),
    _Axis(
        r"context(?: length| len)?|sequence length|seq len",
        "上下文长度",
        r"上下文(?:长度|词元数)?|序列长度|context length",
    ),
    _Axis(r"input(?: length| len| tokens)?", "输入长度", r"输入(?:长度|词元数)|input length"),
    _Axis(r"output(?: length| len| tokens)?", "输出长度", r"输出(?:长度|词元数)|output length"),
    _Axis(r"tp|tensor parallel(?: size)?", "张量并行度", r"张量并行度?|\bTP\b"),
)


@dataclass(frozen=True)
class TableScopeIssue:
    note: str
    citation: dict
    display_clause: str
    condition: str
    value: str
    qualified_display: str | None


@dataclass(frozen=True)
class ConcurrencyCapIssue:
    display_quote: str
    qualified_display: str
    citations: tuple[dict, dict]

    @property
    def note(self):
        return f"「{self.display_quote}」所指实测的设置是并发上限。按原表写并发上限，保留这组实测的其他条件。"


def _cell(text):
    return re.sub(r"[`*]", "", text).strip()


def _tables(citation, *, min_rows=4):
    for comparison in measurement_comparisons(citation["quote"], citation["start"]):
        if comparison["kind"] != "table":
            continue
        quote = comparison["text"].rstrip("\r\n")
        rows = [
            [_cell(cell) for cell in line.strip().strip("|").split("|")]
            for line in quote.splitlines()
        ]
        if len(rows) >= min_rows + 2 and all(len(row) == len(rows[0]) for row in rows):
            yield (
                rows[0],
                rows[2:],
                {
                    "source_id": citation["source_id"],
                    "start": comparison["start"],
                    "end": comparison["start"] + len(quote),
                    "quote": quote,
                },
            )


def _profile_deltas(catalog):
    passages = list(catalog.values())
    for setup, result in zip(passages, passages[1:]):
        if setup["source_id"] != result["source_id"] or not _KERNEL_PROFILE.search(setup["quote"]):
            continue
        unit = _PROFILE_PER_FORWARD.search(setup["quote"])
        if not unit:
            continue
        scale = _DURATION_SCALE[_TIME_UNITS.get(unit[1].lower(), unit[1].lower())]
        for columns, rows, table in _tables(result, min_rows=1):
            if columns[0].casefold() not in {"kernel", "operator"}:
                continue
            pairs = [
                i
                for i in range(1, len(columns) - 1)
                if _PROFILE_BEFORE.search(columns[i]) and _PROFILE_AFTER.fullmatch(columns[i + 1])
            ]
            for row in rows:
                deltas = [
                    (Decimal(row[i]) - Decimal(row[i + 1])) * scale
                    for i in pairs
                    if _PROFILE_VALUE.fullmatch(row[i])
                    and _PROFILE_VALUE.fullmatch(row[i + 1])
                    and Decimal(row[i]) > Decimal(row[i + 1])
                ]
                if deltas and 0 < len(row[0]) <= 140:
                    yield row[0], deltas, setup, table


def profiled_component_conflict(display, catalog):
    """Keep a named row of profiled kernels separate from total forward or serving time."""
    if not (_DISPLAY_WHOLE_TRIAL.search(display) and _DISPLAY_TIME_DELTA.search(display)):
        return None
    profiles = list(_profile_deltas(catalog))
    for match in _CLAUSE.finditer(display):
        clause = match[0]
        for delta in _DISPLAY_TIME_DELTA.finditer(clause):
            context = clause[: delta.start()]
            broad = list(_DISPLAY_WHOLE_TRIAL.finditer(context))
            if (
                not broad
                or _DISPLAY_LOCAL_TRIAL.search(context[broad[-1].end() :])
                or _LOCAL_PER_FORWARD.search(context)
            ):
                continue
            unit = delta["unit"].lower()
            scale = _DURATION_SCALE[_TIME_UNITS.get(unit, unit)]
            amounts = [
                extract_numbers(value)[0] for value in (delta["first"], delta["last"]) if value
            ]
            if len(amounts) == 2 and amounts[0].value >= amounts[1].value:
                continue
            rows = [
                (name, setup, table)
                for name, times, setup, table in profiles
                if all(any(_rounded(time / scale, amount) for time in times) for amount in amounts)
            ]
            if len(rows) != 1 or _PROFILE_TOTAL.fullmatch(rows[0][0]):
                continue
            name, setup, table = rows[0]
            return (
                f"这组读数是每次前向中 {name} 的累计内核耗时。"
                "请让具体内核作为这组数字的测量对象，仅注明设备上做了内核剖析仍会把读数写成整个前向。"
                "也可删去这组辅助读数，保留有明确范围的主要结果。",
                [setup, table],
            )
    return None


def _metric_pairs(locator):
    for header, rows, citation in _tables(locator, min_rows=1):
        if (
            len(header) < 3
            or header[0].casefold() != "metric"
            or not all(_COMPARISON_ARM.search(arm) for arm in header[1:3])
        ):
            continue
        pairs = []
        for row in rows:
            if _METRIC_HEADER.search(row[0]) and all(
                re.fullmatch(r"\d[\d,]*(?:\.\d+)?", cell) for cell in row[1:3]
            ):
                values = {Decimal(cell.replace(",", "")) for cell in row[1:3]}
                if len(values) == 2:
                    pairs.append(values)
        if pairs:
            yield pairs, citation


def _configured_trial_pairs(catalog):
    setup = None
    steady_sources = {
        row["source_id"] for row in catalog.values() if _STEADY_CONCURRENCY.search(row["quote"])
    }
    for index, locator in enumerate(catalog.values()):
        quote = locator["quote"]
        if setup and (
            setup[0] != locator["source_id"] or index - setup[1] > 5 or _SETUP_SPLIT.search(quote)
        ):
            setup = None
        if locator["source_id"] in steady_sources:
            continue
        if _CAP_HEADER.search(quote):
            caps = _CAP_ROW.findall(quote)
            setup = (locator["source_id"], index, int(caps[0]), locator) if len(caps) == 1 else None
        if not setup:
            continue
        for pairs, citation in _metric_pairs(locator):
            yield setup[2], pairs, setup[3], citation


def configured_concurrency_conflict(display, catalog):
    """Keep a benchmark's configured request cap distinct from its observed load."""
    if not (claim := _FIXED_CONCURRENCY.search(display)):
        return None
    spans = list(re.finditer(r"[^。！？\n]+[。！？]?", display))
    index = next(
        i for i, sentence in enumerate(spans) if sentence.start() <= claim.start() < sentence.end()
    )
    measurement = spans[index][0].strip()
    if index and _TRIAL_REFERENCE.search(measurement):
        measurement = spans[index - 1][0]
    if not _DISPLAY_METRIC.search(measurement) or not re.search(r"由|从|→", measurement):
        return None
    quantities = _numbers(measurement) | {
        _canonical_chinese_quantity("", match[0])
        for match in _CHINESE_DECIMAL.finditer(measurement)
    }
    values = {Decimal(number) for number in quantities if re.fullmatch(r"\d+(?:\.\d+)?", number)}
    cap = int(
        claim["value"]
        if claim["value"].isdecimal()
        else _canonical_chinese_quantity("", claim["value"])
    )
    matched = [
        (setup, result)
        for value, pairs, setup, result in _configured_trial_pairs(catalog)
        if cap == value and any(pair <= values for pair in pairs)
    ]
    if len(matched) != 1 or len(list(_FIXED_CONCURRENCY.finditer(display))) != 1:
        return None
    return ConcurrencyCapIssue(
        claim[0],
        display[: claim.start()] + f"并发上限为{claim['value']}" + display[claim.end() :],
        matched[0],
    )


def _columns(header):
    normalized = [re.sub(r"[\s_-]+", " ", value.casefold()) for value in header]
    axes = [
        (index, axis)
        for index, value in enumerate(normalized)
        for axis in _AXES
        if re.fullmatch(axis.header, value)
    ]
    groups = [index for index, value in enumerate(normalized) if _GROUP.fullmatch(value)]
    deltas = [index for index, value in enumerate(normalized) if _DELTA.fullmatch(value)]
    if (
        len(axes) == len(groups) == len(deltas) == 1
        and any(_BEFORE.fullmatch(value) for value in normalized)
        and any(_AFTER.fullmatch(value) for value in normalized)
    ):
        return axes[0], groups[0], deltas[0]
    return None


def _elapsed_output_pairs(citations):
    for locator in citations:
        for header, rows, citation in _tables(locator, min_rows=2):
            columns = [re.sub(r"[\s_-]+", " ", cell.casefold()) for cell in header]
            arms = [i for i, column in enumerate(columns) if _ARM_COLUMN.fullmatch(column)]
            lengths = [i for i, column in enumerate(columns) if _GENERATED_COLUMN.fullmatch(column)]
            elapsed = [
                (i, match[1])
                for i, column in enumerate(columns)
                if (match := _ELAPSED_COLUMN.fullmatch(column))
            ]
            setup = [
                i for i, column in enumerate(columns) if _ELAPSED_SETUP_COLUMN.fullmatch(column)
            ]
            if len(arms) != 1 or len(lengths) != 1 or len(elapsed) != 1 or not setup:
                continue
            before_after = defaultdict(list)
            for row in rows:
                arm = row[arms[0]].casefold()
                length = row[lengths[0]].replace(",", "")
                if not (_BEFORE.fullmatch(arm) or _AFTER.fullmatch(arm)) or not length.isdecimal():
                    continue
                time_column, unit = elapsed[0]
                readings = extract_numbers(row[time_column])
                if len(readings) != 1 or readings[0].raw != row[time_column]:
                    continue
                measurement = readings[0]
                if scale := _DURATION_SCALE.get(measurement.unit or unit):
                    before_after[tuple(row[i] for i in setup)].append(
                        (
                            bool(_BEFORE.fullmatch(arm)),
                            measurement.value * scale,
                            int(length),
                        )
                    )
            for matched in before_after.values():
                if len(matched) != 2 or matched[0][0] == matched[1][0]:
                    continue
                (_, before, before_length), (_, after, after_length) = sorted(matched, reverse=True)
                if before != after and before_length != after_length:
                    yield (before, after), (before_length, after_length), citation


def missing_elapsed_output_scope(display, citations):
    """Retain a changed generated workload when reporting paired elapsed times."""
    if not _ELAPSED_RESULT.search(display):
        return None
    pairs = list(_elapsed_output_pairs(citations))
    if not pairs:
        return None
    clauses = [part[0].strip() for part in _CLAUSE.finditer(display)]
    for index, clause in enumerate(clauses):
        if not _ELAPSED_RESULT.search(clause):
            continue
        times = tuple(
            value.value * _DURATION_SCALE[value.unit]
            for value in extract_numbers(clause)
            if value.unit in _DURATION_SCALE
        )
        matches = {
            (lengths, cite["source_id"], cite["start"]): cite
            for times_pair, lengths, cite in pairs
            if times == times_pair
        }
        if len(matches) != 1:
            continue
        (lengths, _, _), citation = next(iter(matches.items()))
        context = clause
        if index + 1 < len(clauses) and _TRIAL_REFERENCE.match(clauses[index + 1]):
            context += "。" + clauses[index + 1]
        if any(
            tuple(int(value.replace(",", "")) for value in match.groups()) == lengths
            for match in _OUTPUT_CHANGE.finditer(context)
        ):
            continue
        return (
            f"这组前后时延的输出长度从 {lengths[0]:,} 变为 {lengths[1]:,}。"
            "保留时延就同时写明输出长度的变化，或只保留可独立归因的结果。",
            citation,
        )
    return None


def _table_pairs(citations):
    for citation in citations:
        for header, rows, table_citation in _tables(citation):
            if not (columns := _columns(header)):
                continue
            (scope_column, axis), group_column, percent_column = columns
            by_setting = defaultdict(dict)
            repeated_row = False
            for row in rows:
                if len(row) != len(header):
                    continue
                scope, group = row[scope_column], row[group_column].casefold()
                percent = _PERCENT.fullmatch(row[percent_column])
                if not re.fullmatch(r"\d{1,9}", scope) or not group or not percent:
                    continue
                scope = str(int(scope))
                if group in by_setting[scope]:
                    repeated_row = True
                    break
                by_setting[scope][group] = abs(Decimal(percent[1].replace("−", "-")))
            if repeated_row:
                continue
            for scope, group_values in by_setting.items():
                for left, right in combinations(group_values, 2):
                    readings = frozenset((group_values[left], group_values[right]))
                    if len(readings) != 2 or not all(readings):
                        continue
                    if any(
                        other != scope and {left, right} <= values.keys()
                        for other, values in by_setting.items()
                    ):
                        yield readings, axis, scope, table_citation, (left, right)


def _scope_values(clause, names):
    return {
        str(int(value))
        for value in re.findall(
            rf"(?:{names})\s*(?:为|是|等于|[：:=])?\s*(\d{{1,9}})(?![\d.kmb]|\s*[%％])",
            clause,
            re.I,
        )
    }


def _readings(clause):
    return {abs(Decimal(value.replace("−", "-"))) for value in _PERCENT.findall(clause)}


def _fact_names_scope(clause, axis, value):
    if scopes := _scope_values(clause, axis.names):
        return scopes == {value}
    if any(_scope_values(clause, other.names) for other in _AXES if other != axis):
        return False
    # The table identifies the axis when the fact says, for example, “在 512 时”.
    return bool(re.search(rf"(?<![\d.]){value}\s*(?:时|下|的配置)", clause))


def _display_names_scope(clauses, index, axis, value):
    clause = clauses[index]
    if scopes := _scope_values(clause, axis.names):
        return scopes == {value}
    if index > 0:
        previous = clauses[index - 1]
        previous_scopes = _scope_values(previous, axis.names)
        if previous_scopes and axis.shorthand:
            if shorthand := _scope_values(clause, rf"^{axis.shorthand}"):
                return shorthand == {value}
        reference_names = f"{axis.names}|{axis.shorthand}" if axis.shorthand else axis.names
        if previous_scopes == {value} and (
            re.search(rf"(?:相同|同一|该|上述|前述)(?:的)?(?:{reference_names})", clause, re.I)
            or (
                re.fullmatch(
                    rf"(?:在)?(?:{axis.names})\s*(?:为|是|等于|[：:=])?\s*\d+\s*(?:时|下|的条件下)",
                    previous,
                    re.I,
                )
                and not _OTHER_TRIAL.search(clause)
            )
        ):
            return True
    if index + 1 < len(clauses):
        following = clauses[index + 1]
        if _FOLLOWING.match(following) and not _readings(following):
            return _scope_values(following, axis.names) == {value}
    return False


def _names_same_groups(clauses, index, names):
    def names_both(clause):
        return all(
            re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", clause, re.I | re.ASCII)
            for name in names
        )

    clause = clauses[index]
    return names_both(clause) or (index > 0 and "分别" in clause and names_both(clauses[index - 1]))


def _qualify_clause(display, clause, axis, value):
    if display.count(clause) != 1 or _scope_values(clause, axis.names):
        return None
    if axis.shorthand and _scope_values(clause, rf"^{axis.shorthand}"):
        return None
    return display.replace(clause, f"{axis.label}为 {value} 时，{clause}", 1)


def unbound_table_scope(fact, display, citations):
    """Return a uniquely identified setting lost from the displayed result clause."""
    fact_clauses = [part.group().strip() for part in _CLAUSE.finditer(fact)]
    displayed_clauses = [part.group().strip() for part in _CLAUSE.finditer(display)]
    displayed_pairs = {
        index: values
        for index, clause in enumerate(displayed_clauses)
        if len(values := _readings(clause)) == 2
    }
    if not displayed_pairs:
        return None
    fact_readings = [(clause, _readings(clause)) for clause in fact_clauses]
    pairs = defaultdict(dict)
    for readings, axis, value, citation, groups in _table_pairs(citations):
        pairs[readings].setdefault((axis, value), []).append((citation, groups))
    for readings, scopes in pairs.items():
        if len(scopes) != 1:
            continue
        (axis, value), candidates = next(iter(scopes.items()))
        stated_in_fact = any(
            readings == values and _fact_names_scope(clause, axis, value)
            for clause, values in fact_readings
        )
        for index, values in displayed_pairs.items():
            if readings != values or _display_names_scope(displayed_clauses, index, axis, value):
                continue
            citation = next(
                (
                    ref
                    for ref, names in candidates
                    if stated_in_fact
                    or (not fact and _names_same_groups(displayed_clauses, index, names))
                ),
                None,
            )
            if citation:
                clause = displayed_clauses[index]
                return TableScopeIssue(
                    f"这两项百分比来自{axis.label}为 {value} 的同一组表格对照。请将该条件明确归给这组读数。",
                    citation,
                    clause,
                    axis.label,
                    value,
                    _qualify_clause(display, clause, axis, value),
                )
    return None
