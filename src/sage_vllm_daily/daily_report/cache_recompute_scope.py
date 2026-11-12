"""Keep measured prefix-cache reuse distinct from skipping a whole prefill."""

import re
from collections.abc import Mapping
from dataclasses import dataclass

from sage_vllm_daily.operators.search.screen_input import measurement_comparisons

_INTEGER = r"(?:\d{1,3}(?:,\d{3})+|\d+)"
_RATIO = re.compile(rf"(?<![\d,./])(?P<hit>{_INTEGER})\s*/\s*(?P<total>{_INTEGER})(?![\d,./])")
_HIT_LABEL = re.compile(
    r"(?:(?:local|external|cpu|offloaded)\s+)?(?:prefix[- ]+cache|cache)[- ]+"
    r"(?:hits?(?:\s*\(tokens?\))?|hit[- ]+tokens?(?:\s+count)?)",
    re.I,
)
_TOKEN_DENOMINATOR = re.compile(rf"\b(?P<total>{_INTEGER})\s+tokens?\s+queried\b", re.I)
_BASELINE = re.compile(
    r"main|baseline|before|before (?:the )?fix|default|(?:cache )?retention (?:off|disabled)", re.I
)
_CURRENT = re.compile(
    r"after|after (?:the )?fix|this pr|with (?:the )?fix|"
    r"(?:cache )?retention (?:on|enabled)|(?:cache )?retain(?:ed)?|"
    r"(?:keep|retain|preserve)(?: (?:the )?cache)?|clear[\w_]*cache\s*=\s*false",
    re.I,
)
_WAKE_SOURCE = re.compile(r"\b(?:wake[- ]?up|resum(?:e|ption))\b", re.I)
_BOTH_ARMS = re.compile(
    rf"\bBoth (?:arms|variants) (?:recorded|reported|had)\s+(?:exactly\s+)?"
    rf"(?P<hit>{_INTEGER})\s*/\s*(?P<total>{_INTEGER})\s+"
    r"(?:(?:local|external)\s+)?prefix[- ]cache[- ]hit tokens?\b",
    re.I,
)
_CACHED_AND_COMPUTED = re.compile(
    rf"\bEach request (?:has|had)\s+\**(?P<hit>{_INTEGER}) cached input tokens? and "
    rf"(?P<remaining>{_INTEGER}) newly computed tokens?\b",
    re.I,
)
_SENTENCE = re.compile(r"[^。；;！？\r\n]+")
_NO_PREFILL = re.compile(
    r"(?:无[需须]|不(?:再(?:需要|必)?|需要|用|必))\s*(?:重新|再次|再|重复)?\s*"
    r"(?:进行|做)?\s*(?:预填充|重算|重新计算)"
    r"|(?:直接|完全)?跳过(?:了)?\s*(?:预填充|重算)"
)
_HIT_SUBJECT = re.compile(
    r"(?<!未)(?:缓存)?命中(?:的(?:所有|全部)?(?:部分|词元|令牌|前缀|缓存(?:段)?|区块|块)"
    r"|部分|词元|令牌)"
    r"|(?:已缓存|已复用|成功复用)(?:的)?(?:部分|词元|令牌|前缀|缓存段|区块|块)"
)
_MISS_SUBJECT = re.compile(r"未命中(?:的)?(?:部分|词元|令牌|前缀|缓存段|区块|块)")
_FULL_HIT_GATE = re.compile(r"(?:全(?:部|量)|完整|完全)(?:缓存)?命中(?:时|后|才|方可|，)")
_WHOLE_INPUT = re.compile(r"(?:整个|整条|每条|全部|所有|完整)(?:的)?(?:请求|输入|提示)")
_SCOPE_AFTER = re.compile(
    r"\s*(?:所有|全部|全量|整个|整段|命中(?:的)?(?:部分|词元|令牌|前缀|缓存段|区块|块))"
)
_CACHE = re.compile(r"缓存|\bKV\b", re.I)
_PREFIX_CACHE = re.compile(r"前缀缓存|KV\s*缓存", re.I)
_KEEP_CACHE = re.compile(
    r"(?P<negated>不再|无法|不能|未能|尚未|不|未)?"
    r"(?:保留|不清空|不清除)[^，,。；\r\n]{0,16}(?:缓存|KV)",
    re.I,
)
_WAKE_DISPLAY = re.compile(r"唤醒|休眠")
_OTHER_TRIAL = re.compile(r"另一(?:个|组|次|种)|不同(?:配置|试验)|其余(?:路径|场景)")


@dataclass(frozen=True)
class PartialCacheRecomputeIssue:
    field: str
    display_quote: str
    citations: tuple[dict, ...]
    hit_tokens: int
    total_tokens: int

    @property
    def note(self):
        return (
            f"同组缓存记录为 {self.hit_tokens:,}/{self.total_tokens:,} 个词元命中。"
            "说明命中的部分可复用，避免把整次请求写成无需预填充或重算。"
        )


@dataclass(frozen=True)
class _PartialHit:
    hit: int
    total: int
    citations: tuple[dict, ...]
    wake_replay: bool = False


def _count(text):
    return int(text.replace(",", ""))


def _ratio(text):
    match = _RATIO.fullmatch(text)
    return (_count(match["hit"]), _count(match["total"])) if match else None


def _displayed_ratios(text):
    return {(_count(m["hit"]), _count(m["total"])) for m in _RATIO.finditer(text)}


def _citation(locator, start, text):
    return {
        "source_id": locator["source_id"],
        "start": start,
        "end": start + len(text),
        "quote": text,
    }


def _strip_markup(text):
    return re.sub(r"[`*]", "", text)


def _cells(line):
    return [_strip_markup(cell).strip() for cell in line.strip().strip("|").split("|")]


def _token_context(locator, table_start, total, earlier):
    """A unitless 'hits' row needs its own same-source token denominator."""
    leading = locator["quote"][: table_start - locator["start"]]
    for match in _TOKEN_DENOMINATOR.finditer(leading):
        if len(leading) - match.end() <= 500 and _count(match["total"]) == total:
            return _citation(locator, locator["start"] + match.start(), match[0])
    for item in reversed(earlier):
        if item["source_id"] != locator["source_id"] or not 0 <= table_start - item["end"] <= 500:
            continue
        if any(_count(m["total"]) == total for m in _TOKEN_DENOMINATOR.finditer(item["quote"])):
            return item
    return None


def _table_hits(locator, earlier):
    for table in measurement_comparisons(locator["quote"], locator["start"]):
        if table["kind"] != "table":
            continue
        text = table["text"].rstrip("\r\n")
        rows = [_cells(line) for line in text.splitlines()]
        if not rows or len(rows[0]) != 3:
            continue
        heading = rows[0]
        baseline = [i for i in (1, 2) if _BASELINE.fullmatch(heading[i])]
        current = [i for i in (1, 2) if _CURRENT.fullmatch(heading[i])]
        if len(baseline) != 1 or len(current) != 1 or baseline == current:
            continue
        for row in rows[2:]:
            if len(row) != 3 or not _HIT_LABEL.fullmatch(row[0]):
                continue
            before, after = _ratio(row[baseline[0]]), _ratio(row[current[0]])
            if not before or not after or before[1] != after[1]:
                continue
            hit, total = after
            if not 0 < hit < total or before[0] > total:
                continue
            evidence = _citation(locator, table["start"], text)
            if "token" in row[0].casefold():
                yield _PartialHit(hit, total, (evidence,), bool(_WAKE_SOURCE.search(heading[0])))
            elif context := _token_context(locator, table["start"], total, earlier):
                yield _PartialHit(
                    hit, total, (context, evidence), bool(_WAKE_SOURCE.search(heading[0]))
                )


def _partial_hits(catalog):
    locators = list(catalog.values())
    for i, locator in enumerate(locators):
        yield from _table_hits(locator, locators[:i])
        text = locator["quote"]
        for pattern in (_BOTH_ARMS, _CACHED_AND_COMPUTED):
            for match in pattern.finditer(text):
                hit = _count(match["hit"])
                total = (
                    _count(match["total"])
                    if pattern is _BOTH_ARMS
                    else hit + _count(match["remaining"])
                )
                if 0 < hit < total:
                    yield _PartialHit(
                        hit,
                        total,
                        (_citation(locator, locator["start"] + match.start(), match[0]),),
                    )


def _unqualified_prefill(text):
    for sentence in _SENTENCE.finditer(text):
        statement = sentence[0].strip()
        for claim in _NO_PREFILL.finditer(statement):
            before = statement[: claim.start()]
            after = statement[claim.end() :]
            if _FULL_HIT_GATE.search(before) or (
                _SCOPE_AFTER.match(after) and "跳过" not in claim[0]
            ):
                continue
            scope = _HIT_SUBJECT.search(before)
            if (
                scope
                and not _MISS_SUBJECT.search(before)
                and not _WHOLE_INPUT.search(before, scope.end())
            ):
                continue
            if not _OTHER_TRIAL.search(statement):
                yield statement


def partial_cache_recompute_conflict(
    fields: Mapping[str, str], catalog
) -> PartialCacheRecomputeIssue | None:
    """Find a blanket no-prefill claim contradicted by the same cache replay."""
    claims = [
        (field, quote)
        for field in ("optimization", "effects_and_limits")
        for quote in _unqualified_prefill(fields.get(field) or "")
    ]
    if not claims or not catalog:
        return None
    rendered = "\n".join(value for value in fields.values() if isinstance(value, str))
    if not _CACHE.search(rendered):
        return None
    keeps_cache = any(not m["negated"] for m in _KEEP_CACHE.finditer(rendered))
    ratios = _displayed_ratios(rendered)
    for reading in _partial_hits(catalog):
        measured = reading.hit, reading.total
        for field, quote in claims:
            same_measurement = measured in ratios and (
                _PREFIX_CACHE.search(quote) or measured in _displayed_ratios(quote)
            )
            same_wake_path = reading.wake_replay and keeps_cache and _WAKE_DISPLAY.search(quote)
            if same_measurement or same_wake_path:
                return PartialCacheRecomputeIssue(
                    field, quote, reading.citations, reading.hit, reading.total
                )
    return None
