"""Tie a weight setting to an identified measurement rather than a whole PR."""

import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import pairwise

from sage_vllm_daily.daily_report.benchmark_scope import _tables
from sage_vllm_daily.daily_report.comparison_metrics import (
    _ABSOLUTE_PAIR,
    _AFTER_ARM,
    _BEFORE_ARM,
    _pair,
)
from sage_vllm_daily.review.rules import _canonical, _rounded, extract_numbers

_SOURCE_WEIGHTS = re.compile(
    r"\b(?P<kind>dummy|synthetic|stub|real|actual|production)[ -]weights?\b", re.I
)
_NON_RUNTIME = re.compile(
    r"\b(?:not|no|without|instead of|recorded from|replay(?:ing|ed)?)\b",
    re.I,
)
_DISPLAY_WEIGHTS = {
    "dummy": re.compile(r"(?:替代|占位|测试|合成|模拟|虚拟|假)权重|\bdummy weights?\b", re.I),
    "real": re.compile(r"(?:真实|实际|正式|生产)权重|\breal weights?\b", re.I),
}
_DISPLAY_NEGATION = re.compile(r"(?:不|未|没有|无需)(?:再|曾)?(?:使用|采用|加载|用|验证)?\s*$")
_BOUNDARY = re.compile(r"[^。！？；;\r\n]+")
_SAME_TRIAL = re.compile(
    r"^(?:该|这|上述|前述|同一)(?:一)?(?:组|次|轮)?(?:实测|试验|测试|对照|基准)"
)
_RANGE_AXIS = re.compile(
    r"case|workload|model|batch(?: size)?|context(?: length)?|prompt(?: length)?", re.I
)
_WITH_SPREAD = re.compile(r"\s*\((?:±\s*)?\d+(?:\.\d+)?\s*%\)\s*$")
_PERCENT_RANGE = re.compile(
    r"(?P<change>下降|降低|减少|缩短|提高|提升|增长|快)\s*(?:了|约|近)?\s*"
    r"(?P<low>\d+(?:\.\d+)?)\s*[%％]?\s*[~～–—-]\s*(?P<high>\d+(?:\.\d+)?\s*[%％])"
)
_ABSOLUTE_DELTA = re.compile(
    r"(?P<change>增加|提升|多|减少|降低|少)\s*(?:了|出|约|近)*\s*"
    r"(?P<value>\d[\d,.]*\s*(?:[KMGT]i?B|bytes?))\b",
    re.I,
)


@dataclass(frozen=True)
class TrialWeightScopeIssue:
    display_quote: str
    note: str
    citations: tuple[dict, dict]


def _setup(locator, previous, start):
    offset = start - locator["start"]
    if not locator["quote"][:offset].strip():
        if (
            previous is None
            or previous["source_id"] != locator["source_id"]
            or start - previous["end"] > 12
        ):
            return None
        locator, offset = previous, len(previous["quote"])
    prefix = locator["quote"][:offset].rstrip()
    line = prefix.rsplit("\n", 1)[-1].strip()
    markers = list(_SOURCE_WEIGHTS.finditer(line))
    if len(markers) != 1 or _NON_RUNTIME.search(line):
        return None
    start = locator["start"] + prefix.rfind(line)
    kind = "dummy" if markers[0]["kind"].lower() in {"dummy", "synthetic", "stub"} else "real"
    return kind, {**locator, "quote": line, "start": start, "end": start + len(line)}


def _table_readings(header, rows):
    before = [i for i, label in enumerate(header) if _BEFORE_ARM.fullmatch(label)]
    after = [i for i, label in enumerate(header) if _AFTER_ARM.fullmatch(label)]
    if len(before) == len(after) == 1:
        return [
            pair
            for row in rows
            if (
                pair := _pair(
                    _WITH_SPREAD.sub("", row[before[0]]), _WITH_SPREAD.sub("", row[after[0]])
                )
            )
        ]
    return [
        pair
        for index in range(1, len(header))
        for first, second in pairwise(rows)
        if (pair := _pair(first[index], second[index])) and pair[0] == "bytes"
    ]


def _matches_clause(clause, readings, ranged):
    if any(_pair(m["before"], m["after"]) in readings for m in _ABSOLUTE_PAIR.finditer(clause)):
        return True
    for match in _PERCENT_RANGE.finditer(clause) if ranged else ():
        low = extract_numbers(match["low"] + "%")[0]
        high = extract_numbers(match["high"])[0]
        if low.value <= 0 or low.value >= high.value:
            continue
        changes = defaultdict(set)
        for dimension, before, after in readings:
            reduction = match["change"] in {"下降", "降低", "减少", "缩短"} or (
                match["change"] == "快" and dimension == "time"
            )
            if dimension in {"time", "tok/s", "req/s", "bytes", "bandwidth"}:
                changes[dimension].add(
                    (before - after if reduction else after - before) * 100 / before
                )
        if any(
            _rounded(a, low) and _rounded(b, high) and a < b
            for values in changes.values()
            for a in values
            for b in values
        ):
            return True
    for match in _ABSOLUTE_DELTA.finditer(clause):
        dimension, amount = _canonical(extract_numbers(match["value"])[0])
        signed = -amount if match["change"] in {"减少", "降低", "少"} else amount
        if any(unit == dimension and after - before == signed for unit, before, after in readings):
            return True
    return False


def _display_weight_kinds(clause):
    return {
        kind
        for kind, marker in _DISPLAY_WEIGHTS.items()
        if any(
            not _DISPLAY_NEGATION.search(clause[: match.start()])
            for match in marker.finditer(clause)
        )
    }


def trial_weight_scope(display, catalog):
    """Find a missing or reversed weight condition when one table identifies the trial."""
    locators = list(catalog.values())
    if not any(_SOURCE_WEIGHTS.search(item["quote"]) for item in locators):
        return None
    tables = [
        (
            _table_readings(header, rows),
            _RANGE_AXIS.fullmatch(header[0]),
            _setup(locator, locators[i - 1] if i else None, table["start"]),
            table,
        )
        for i, locator in enumerate(locators)
        for header, rows, table in _tables(locator, min_rows=1)
    ]
    clauses = [match[0].strip() for match in _BOUNDARY.finditer(display)]
    matches = [
        [
            (setup, table)
            for readings, ranged, setup, table in tables
            if _matches_clause(clause, readings, ranged)
        ]
        for clause in clauses
    ]
    for i, (clause, matched) in enumerate(zip(clauses, matches, strict=True)):
        if len(matched) != 1 or (setup := matched[0][0]) is None:
            continue
        kind, setup_quote = setup
        displayed = _display_weight_kinds(clause)
        if (
            not displayed
            and i + 1 < len(clauses)
            and not matches[i + 1]
            and _SAME_TRIAL.match(clauses[i + 1])
        ):
            displayed = _display_weight_kinds(clauses[i + 1])
        if not displayed and i and not matches[i - 1] and _SAME_TRIAL.match(clause):
            displayed = _display_weight_kinds(clauses[i - 1])
        if kind == "dummy" and displayed in (set(), {"real"}):
            note = "该实测使用替代权重。保留读数时请交代这组试验使用替代权重。"
        elif kind == "real" and displayed == {"dummy"}:
            note = "该实测使用真实权重。请删除这一组结果前的替代权重条件，保留原试验的实际范围。"
        else:
            continue
        return TrialWeightScopeIssue(clause, note, (setup_quote, matched[0][1]))
    return None
