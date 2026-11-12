"""Preserve the cache workload of an identified benchmark, not nearby experiments."""

import re
from dataclasses import dataclass, replace
from decimal import Decimal

from sage_vllm_daily.daily_report.benchmark_scope import _tables
from sage_vllm_daily.daily_report.comparison_metrics import (
    _ABSOLUTE_NUMBER,
    _ABSOLUTE_PAIR,
    _PERCENT_SERIES,
    _number,
    _pair,
)
from sage_vllm_daily.review.rules import _canonical, _rounded

_COUNT = r"\d[\d,]*"
_PARTIAL = re.compile(
    rf"\b(?:each|every) request (?:has|had|contains?|contained)\s+\**(?P<hit>{_COUNT})"
    rf"\s+cached (?:input )?tokens?\s+and\s+\**(?P<new>{_COUNT})"
    r"\s+(?:newly computed|uncached) (?:input )?tokens?\b",
    re.I,
)
_SHARED_WORKLOAD = re.compile(
    r"\bboth (?:arms|variants|versions|runs) (?:use[ds]?|have|had|share[ds]?)\b"
    r"[^.\r\n]{0,130}\b(?:same|identical|equal)\b[^.\r\n]{0,75}\bcach(?:e|ed|ing)",
    re.I,
)
_CACHE_IN_RATE = re.compile(
    r"\b(?P<kind>input|total)(?: token)? throughput\s+"
    r"(?:includes? cached (?:input )?tokens?|counts? [^.\n]{0,60}\bincluding cache hits)\b",
    re.I,
)
_METRIC_TABLE = re.compile(r"metric", re.I)
_BEFORE = re.compile(r"baseline|main|before|unpatched|control", re.I)
_AFTER = re.compile(r"pr|this pr|after|candidate|patched|optimized", re.I)
_SCOPE_BOUNDARY = re.compile(r"(?m)^\s*(?:#{1,6}\s|<details>|</details>|<summary>|```)")
_SOURCE_METRIC = re.compile(
    r"\b(?:TTFT|time to first token|first.token latency|request latency)\b", re.I
)
_SOURCE_RATE = re.compile(
    r"\b(?P<kind>input|total|output)(?: token)? (?:throughput|tok(?:en)?s?/s)\b", re.I
)
_SOURCE_UNIT = re.compile(r"\((?:[^)]*?)(ms|us|s)\)$", re.I)
_DISPLAY_TIME = re.compile(
    r"\bTTFT\b|首(?:字|个?词元?|令牌)(?:等待|时延|延迟|耗时)|请求(?:总)?(?:延迟|时延|耗时)", re.I
)
_DISPLAY_RATE = re.compile(r"吞吐|\bthroughput\b", re.I)
_DISPLAY_RATE_KIND = {
    "input": re.compile(r"输入(?:词元|令牌)?吞吐"),
    "total": re.compile(r"总(?:词元|令牌)?吞吐|(?:输入与输出|输入和输出)(?:合计|总)?吞吐"),
}
_DISPLAY_CACHE_IN_RATE = re.compile(
    r"(?:含|计入|包括|纳入)[^。；]{0,12}(?:缓存|命中)|(?:缓存|命中)[^。；]{0,12}计入"
)
_DISPLAY_CACHE_EXCLUDED = re.compile(
    r"(?:(?:不|未|没有)\s*(?:包括|包含|计入|纳入)|排除|扣除)[^。；，]{0,8}(?:缓存|命中)"
    r"|(?:缓存|命中)[^。；，]{0,8}(?:不|未|没有)\s*计入"
)
_DISPLAY_NEW = r"(?:新算|新(?:增)?计算|未命中(?:缓存)?)"
_DISPLAY_HIT = r"(?:已缓存|命中(?:前缀)?缓存|缓存命中)"
_DISPLAY_TOTAL = r"(?:总(?:共)?输入|输入(?:词元|令牌)?(?:总数|数)?)"
_DIRECT_PAIR = re.compile(
    rf"(?<![\d.])(?P<before>{_ABSOLUTE_NUMBER})\s*"
    rf"(?:→|(?:升|降|增加|减少|缩短|延长)(?:到|至|为))\s*(?:约\s*)?(?P<after>{_ABSOLUTE_NUMBER})"
)
_SHORT_RATE_CHANGE = re.compile(
    r"(?P<direction>增|减)\s*(?:约\s*)?(?P<values>\d+(?:\.\d+)?\s*[%％])"
)
_CLAUSE = re.compile(r"[^。；;！？\r\n]+")
_FRAGMENT = re.compile(r"，|(?<!\d),|,(?!\d{3}(?!\d))")
_SAME_COMPARISON = re.compile(
    r"^(?:该|这|上述|前述|同一)(?:一)?组(?:对照|结果|实测|测试|吞吐|数字)"
)


@dataclass(frozen=True)
class CachedBenchmarkScopeIssue:
    display_quote: str
    note: str
    citations: tuple[dict, ...]


@dataclass(frozen=True)
class _Reading:
    kind: str
    pair: tuple[str, Decimal, Decimal]
    delta: Decimal | None
    table: dict
    partition: tuple[int, int] | None
    setup: dict | None
    rate_note: dict | None


def _adjacent(left, right):
    return (
        left["source_id"] == right["source_id"]
        and 0 <= right["start"] - left["end"] <= 24
        and not _SCOPE_BOUNDARY.search(left["quote"])
        and not _SCOPE_BOUNDARY.search(right["quote"])
    )


def _counts(setup):
    if not setup or not _SHARED_WORKLOAD.search(setup["quote"]):
        return None
    matches = list(_PARTIAL.finditer(setup["quote"]))
    if len(matches) == 1:
        hit, new = (int(matches[0][key].replace(",", "")) for key in ("hit", "new"))
        if hit > 0 and new > 0:
            return hit, new
    return None


def _readings(catalog):
    locators = sorted(catalog.values(), key=lambda x: (x["source_id"], x["start"]))
    for index, locator in enumerate(locators):
        previous = (
            locators[index - 1] if index and _adjacent(locators[index - 1], locator) else None
        )
        following = (
            locators[index + 1]
            if index + 1 < len(locators) and _adjacent(locator, locators[index + 1])
            else None
        )
        for header, rows, table in _tables(locator, min_rows=1):
            if (
                len(header) not in (3, 4)
                or not _METRIC_TABLE.fullmatch(header[0])
                or not _BEFORE.fullmatch(header[1])
                or not _AFTER.fullmatch(header[2])
            ):
                continue
            setup = previous if previous and table["start"] - previous["end"] <= 24 else None
            rate_notes = [
                anchor
                for anchor in (
                    setup,
                    following if following and following["start"] - table["end"] <= 24 else None,
                )
                if anchor and _CACHE_IN_RATE.search(anchor["quote"])
            ]
            note = rate_notes[0] if len(rate_notes) == 1 else None
            declared = _CACHE_IN_RATE.search(note["quote"]) if note else None
            for row in rows:
                rate = _SOURCE_RATE.search(row[0])
                kind = (
                    rate["kind"].lower()
                    if rate
                    else "time"
                    if _SOURCE_METRIC.search(row[0])
                    else ""
                )
                if not kind:
                    continue
                unit = _SOURCE_UNIT.search(row[0])
                pair = _pair(row[1], row[2], "tok/s" if rate else unit[1].lower() if unit else "")
                if pair is None or pair[0] != ("tok/s" if rate else "time") or pair[1] == pair[2]:
                    continue
                delta = (
                    _number(row[3])
                    if len(header) == 4 and header[3].lower() in {"change", "delta"}
                    else None
                )
                partition = _counts(setup) if kind != "output" else None
                yield _Reading(
                    kind,
                    pair,
                    delta.value if delta and delta.unit == "%" else None,
                    table,
                    partition,
                    setup,
                    note if declared and declared["kind"].lower() == kind else None,
                )


def _matches_pair(pair, before, after):
    values = [_number(before), _number(after)]
    if None in values or not (unit := values[1].unit or values[0].unit):
        return False
    for expected, measured in zip(pair[1:], values, strict=True):
        measured = replace(measured, unit=measured.unit or unit)
        dim, scale = _canonical(replace(measured, value=Decimal(1)))
        if dim != pair[0] or not _rounded(expected / scale, measured):
            return False
    return True


def _matches_clause(row, clause, *, rate):
    if rate != (row.kind != "time"):
        return False
    if any(
        _matches_pair(row.pair, m["before"], m["after"])
        for pattern in (_ABSOLUTE_PAIR, _DIRECT_PAIR)
        for m in pattern.finditer(clause)
    ):
        return True
    if not rate or row.delta is None:
        return False
    for pattern in (_PERCENT_SERIES, _SHORT_RATE_CHANGE):
        for m in pattern.finditer(clause):
            value = _number(m["values"])
            if value and value.unit == "%" and value.value == abs(row.delta):
                return bool(re.search(r"提升|提高|增|上升|升", m["direction"])) == (row.delta > 0)
    return False


def _names_count(clause, value, name):
    count = rf"(?<![\d,])(?:{value}|{value:,})(?![\d,.])"
    unit = r"\s*(?:个)?\s*(?:词元|令牌|tokens?)?\s*"
    return bool(
        re.search(
            rf"{count}{unit}(?:需|需要|为|是|被)?\s*{name}|{name}(?:的)?\s*(?:为|有|仅有|只有|仅|只需)?\s*{count}",
            clause,
            re.I,
        )
    )


def cached_benchmark_scope(display, catalog):
    """Check a uniquely matched result against adjacent cache workload evidence."""
    if not (_DISPLAY_TIME.search(display) or _DISPLAY_RATE.search(display)):
        return None
    readings = list(_readings(catalog))
    if not any(row.partition or row.rate_note for row in readings):
        return None
    clauses = [m[0].strip() for m in _CLAUSE.finditer(display)]
    for i, clause in enumerate(clauses):
        context = clause
        if i + 1 < len(clauses) and _SAME_COMPARISON.match(clauses[i + 1]):
            context += "。" + clauses[i + 1]
        notes, citations = [], []
        for rate, pattern in ((False, _DISPLAY_TIME), (True, _DISPLAY_RATE)):
            if not pattern.search(clause):
                continue
            measured = [part for part in _FRAGMENT.split(clause) if pattern.search(part)]
            matched = [
                row
                for row in readings
                if any(_matches_clause(row, part, rate=rate) for part in measured)
            ]
            if len(matched) != 1:
                continue
            row = matched[0]
            if row.partition:
                hit, new = row.partition
                has_partition = _names_count(context, new, _DISPLAY_NEW) or (
                    _names_count(context, hit, _DISPLAY_HIT)
                    and (
                        _names_count(context, hit + new, _DISPLAY_TOTAL)
                        or re.search(r"其余|剩余|另有", context)
                    )
                )
                if not has_partition:
                    notes.append(
                        f"同一对照每条输入 {hit + new:,} 个词元，其中 {hit:,} 个命中缓存，{new:,} 个新计算。"
                        "保留该结果时，请写明部分缓存条件。"
                    )
                    citations += [row.setup, row.table]
            if row.rate_note and not (
                _DISPLAY_RATE_KIND[row.kind].search(context)
                and _DISPLAY_CACHE_IN_RATE.search(context)
                and not _DISPLAY_CACHE_EXCLUDED.search(context)
            ):
                label = "输入吞吐" if row.kind == "input" else "总吞吐"
                notes.append(f"这组{label}含缓存命中的输入词元。保留读数时请写清统计口径。")
                citations += [row.table, row.rate_note]
        if notes:
            return CachedBenchmarkScopeIssue(
                clause,
                " ".join(dict.fromkeys(notes)),
                tuple(
                    {
                        (ref["source_id"], ref["start"], ref["end"]): ref for ref in citations
                    }.values()
                ),
            )
    return None
