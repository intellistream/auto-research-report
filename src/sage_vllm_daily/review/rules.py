"""Conservative lexical/arithmetic checks; no model, I/O, or card mutation.

v2 evidence_id must equal the corresponding loop EvidenceItem.item_id (T1).
v1 has no per-claim IDs: its verbatim quotes select the available items. Neither
source snapshots nor event.body silently substitute for missing loop evidence.
Arithmetic uses only explicit ordered pairs in ONE cited item, never arbitrary
combinations of numbers or the card's own unverified measurements. Unsupported
table layouts therefore require research to supply a clearer evidence excerpt.
"""

import re
from dataclasses import dataclass, replace
from decimal import Decimal

from sage_vllm_daily.review.profile import ReportProfile
from sage_vllm_daily.schemas import EvidenceCard, EvidenceCardV2, ReviewIssue

_VALUE = r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?"
_UNIT = (
    r"tokens?\s*/\s*s|toks?\s*/\s*s|requests?\s*/\s*s|req\s*/\s*s|"
    r"[kmgt]i?b\s*/\s*s|[numμµ]?s|毫秒|微秒|纳秒|秒|"
    r"[kmgt]i?b|bytes?|%|％|倍|[x×]|qps|rps"
)
_NUMBER = re.compile(
    rf"(?<![a-zA-Z0-9_.])(?P<value>{_VALUE})\s*(?P<unit>{_UNIT})(?![a-zA-Z0-9_])"
    rf"|(?<![a-zA-Z0-9_.])(?P<bare>{_VALUE})(?![a-zA-Z0-9_.])",
    re.I,
)
_ALIASES = {
    "μs": "us",
    "µs": "us",
    "微秒": "us",
    "毫秒": "ms",
    "纳秒": "ns",
    "秒": "s",
    "％": "%",
    "倍": "x",
    "×": "x",
    "token/s": "tok/s",
    "tokens/s": "tok/s",
    "toks/s": "tok/s",
    "request/s": "req/s",
    "requests/s": "req/s",
    "qps": "req/s",
    "rps": "req/s",
    "byte": "b",
    "bytes": "b",
}
_SCALES = {
    "ns": ("time", Decimal("1e-9")),
    "us": ("time", Decimal("1e-6")),
    "ms": ("time", Decimal("1e-3")),
    "s": ("time", Decimal(1)),
}
for _index, _prefix in enumerate(("", "k", "m", "g", "t")):
    _SCALES[_prefix + "b"] = ("bytes", Decimal(1000) ** _index)
    if _prefix:
        _SCALES[_prefix + "ib"] = ("bytes", Decimal(1024) ** _index)
for _unit, (_dimension, _scale) in list(_SCALES.items()):
    if _dimension == "bytes":
        _SCALES[_unit + "/s"] = ("bandwidth", _scale)


@dataclass(frozen=True)
class ExtractedNumber:
    """A number with canonical unit and offsets in the original input string.

    Values retain their written scale (1 ms remains Decimal('1'), unit='ms').
    Precision is used only for derived ratios/percentages, not absolute values.
    ASCII identifiers (A100, FP16, Qwen3) are not numeric assertions.
    """

    value: Decimal
    unit: str
    raw: str
    start: int
    end: int
    decimal_places: int


def _unit_name(unit: str) -> str:
    unit = re.sub(r"\s+", "", unit).lower()
    return _ALIASES.get(unit, unit)


def extract_numbers(text: str) -> list[ExtractedNumber]:
    """Extract decimal/scientific numbers, %, x, time, rates and byte units."""
    result = []
    for match in _NUMBER.finditer(text):
        literal = (match.group("value") or match.group("bare")).replace(",", "")
        value = Decimal(literal)
        result.append(
            ExtractedNumber(
                value,
                _unit_name(match.group("unit") or ""),
                match.group().strip(),
                match.start(),
                match.end(),
                max(0, -value.as_tuple().exponent),
            )
        )
    return result


def _canonical(number: ExtractedNumber) -> tuple[str, Decimal]:
    dimension, scale = _SCALES.get(number.unit, (number.unit, Decimal(1)))
    return dimension, number.value * scale


def _equal(a: ExtractedNumber, b: ExtractedNumber) -> bool:
    return _canonical(a) == _canonical(b)


def _rounded(actual: Decimal, written: ExtractedNumber) -> bool:
    return abs(actual - written.value) <= Decimal("0.5") * Decimal(10) ** -written.decimal_places


def _sentences(text: str) -> list[str]:
    return [
        s.strip()
        for s in re.split(r"[;；。!?！\n]|\.(?!\d)|\bbut\b|但是|但", text, flags=re.I)
        if s.strip()
    ]


def _negated(text: str) -> bool:
    return bool(
        re.search(
            r"未(?:提供|测量|测试|验证|报告|证实|证明|知)|尚无|无(?:数据|实验|测量|收益)|"
            r"不(?:能|代表|意味着|保证|支持)|没有|待验证|待核实|未披露|未说明|"
            r"\b(?:not|never|without|unknown|unmeasured|unverified)\b|\bno\s+(?:data|measurement|evidence|benchmark|speedup)",
            text,
            re.I,
        )
    )


def _assertions(text: str, profile: ReportProfile) -> list[str]:
    """Keep ordered pairs intact, but separate negated or different-metric clauses."""
    result = []
    for sentence in _sentences(text):
        clauses = re.split(r",(?!\d)|，", sentence)
        metrics = {_metric(part, profile) for part in clauses} - {None}
        if _negated(sentence) or len(metrics) > 1:
            result.extend(part.strip() for part in clauses if part.strip())
        else:
            result.append(sentence)
    return result


def _metric(text: str, profile: ReportProfile) -> str | None:
    hits = []
    for kind in ("latency", "throughput", "memory", "ttft", "tpot"):
        for alias in profile.glossary.get(kind, ()):
            for match in re.finditer(re.escape(alias), text, re.I):
                hits.append((match.start(), kind))
    return max(hits)[1] if hits else None


def _metric_at(text: str, number: ExtractedNumber, profile: ReportProfile) -> str | None:
    return _metric(text[: number.start], profile) or _metric(text[number.end :], profile)


def _direction(text: str, metric: str | None) -> int:
    if re.search(r"降|减少|缩短|reduc|decreas|lower|less|drop", text, re.I):
        return -1
    if re.search(r"增加|增大|升高|上升|higher|increas|grow|rise", text, re.I):
        return 1
    if re.search(r"提升|提高|加速|改善|improv|speed.?up|faster|gain|boost", text, re.I):
        return -1 if metric in {"latency", "ttft", "tpot", "memory"} else 1
    return 0


def _gain(text: str, profile: ReportProfile) -> bool:
    if _negated(text):
        return False
    metric = _metric(text, profile)
    direction = _direction(text, metric)
    return bool(
        re.search(
            r"收益|加速|性能.{0,8}(?:提升|提高|改善)|speed.?up|faster|improv|boost|gain", text, re.I
        )
        or metric in {"latency", "ttft", "tpot", "memory"}
        and direction < 0
        or metric == "throughput"
        and direction > 0
    )


@dataclass(frozen=True)
class _Pair:
    before: ExtractedNumber
    after: ExtractedNumber
    metric: str | None


def _pairs(text: str, profile: ReportProfile) -> list[_Pair]:
    pairs = []
    for sentence in _assertions(text, profile):
        if _negated(sentence):
            continue
        numbers = extract_numbers(sentence)
        for before, after in zip(numbers, numbers[1:]):
            prefix = sentence[max(0, before.start - 70) : before.start]
            bridge = sentence[before.end : after.start]
            # Do not pair batch sizes, repetitions, percentages, or unrelated rows.
            labelled = re.search(r"baseline|before|old|基线|原始|旧|从|由|\bfrom\b", prefix, re.I)
            changed = re.search(
                r"optimized|candidate|after|new|优化后|新值|降至|升至|到|至|\bto\b|[→]|->",
                bridge,
                re.I,
            )
            arrow = re.fullmatch(r"\s*(?:→|->|到|至|to)\s*", bridge, re.I)
            if not ((labelled and changed) or arrow):
                continue
            if not _compatible(
                _metric_at(sentence, before, profile), _metric_at(sentence, after, profile)
            ):
                continue
            if not before.unit and after.unit:
                before = replace(before, unit=after.unit)
            if not after.unit and before.unit:
                after = replace(after, unit=before.unit)
            if _canonical(before)[0] != _canonical(after)[0] or before.unit in {"%", "x"}:
                continue
            pairs.append(
                _Pair(before, after, _metric(prefix, profile) or _metric(sentence, profile))
            )
    return pairs


def _context_numbers(text: str, profile: ReportProfile) -> list[ExtractedNumber]:
    """Inherit a shared unit only in an explicit range such as 从100到80ms."""
    inferred = {
        number.start: number.unit
        for pair in _pairs(text, profile)
        for number in (pair.before, pair.after)
    }
    return [
        replace(number, unit=inferred.get(number.start, "")) if not number.unit else number
        for number in extract_numbers(text)
    ]


def _compatible(left: str | None, right: str | None) -> bool:
    return left is None or right is None or left == right


def _number_supported(
    number: ExtractedNumber, sentence: str, texts: list[str], profile: ReportProfile
) -> bool:
    metric = _metric_at(sentence, number, profile)
    direction = _direction(sentence, metric)
    for text in texts:
        for source_sentence in _assertions(text, profile):
            if _negated(source_sentence):
                continue
            source_direction = _direction(source_sentence, metric)
            if (
                number.unit in {"%", "x"}
                and direction
                and source_direction
                and direction != source_direction
            ):
                continue
            if any(
                _equal(number, found)
                and _compatible(metric, _metric_at(source_sentence, found, profile))
                for found in _context_numbers(source_sentence, profile)
            ):
                return True
        if number.unit not in {"%", "x"}:
            continue
        for pair in _pairs(text, profile):
            if not _compatible(metric, pair.metric):
                continue
            before, after = _canonical(pair.before)[1], _canonical(pair.after)[1]
            if not before:
                continue
            change = (after - before) / before * 100
            if number.unit == "%":
                expected = -change if direction < 0 else change if direction > 0 else abs(change)
            elif metric in {"latency", "ttft", "tpot", "memory"} or direction < 0:
                if not after:
                    continue
                expected = before / after
            else:
                expected = after / before
            if _rounded(expected, number):
                return True
    return False


_LOW_LEVEL = re.compile(
    r"microbenchmark|micro-benchmark|kernel|operator.level|算子|内核|微基准", re.I
)
_HIGH_LEVEL = re.compile(
    r"end.to.end|端到端|服务吞吐|serv(?:ing|ice) throughput|(?<![a-z])(?:ttft|tpot)(?![a-z])|首字时延",
    re.I,
)
_ASCEND = re.compile(r"ascend|(?<![a-z])npu(?![a-z])|昇腾|升腾|(?<!\d)910[abc]?(?!\d)", re.I)
_CONDITIONS = {
    "hardware": r"hardware|硬件|gpu|npu|ascend|昇腾|accelerator|a100|h100|h200|b200|910|v100|a6000",
    "model": r"\bmodel\b|模型|llama|qwen|deepseek|mistral|opt-",
    "workload": r"workload|负载|batch|并发|concurrency|sequence|prompt|input.length|output.length|elements|tokens|shape|bs\s*=",
    "baseline": r"baseline|基线|before|旧版本|原始|对照|相比|compared (?:with|to)",
}


def _has_condition(text: str, name: str) -> bool:
    # Restrict negation to the condition clause (not an unrelated limitation).
    return any(
        re.search(_CONDITIONS[name], clause, re.I) and not _negated(clause)
        for sentence in _sentences(text)
        for clause in re.split(r",(?!\d)|，", sentence)
    )


def _has_data(text: str, profile: ReportProfile, metric: str | None = None) -> bool:
    return any(
        not _negated(s)
        and any(
            n.unit and _compatible(metric, _metric_at(s, n, profile)) for n in extract_numbers(s)
        )
        for s in _assertions(text, profile)
    ) or any(_compatible(metric, pair.metric) for pair in _pairs(text, profile))


def _unit_matches(metric: str | None, unit: str) -> bool:
    if unit in {"", "%", "x"}:
        return True
    dimension = _SCALES.get(unit, (unit, None))[0]
    expected = {"latency": "time", "ttft": "time", "tpot": "time", "memory": "bytes"}.get(metric)
    if expected is not None:
        return dimension == expected
    return metric != "throughput" or dimension in {"tok/s", "req/s", "bandwidth"}


def _ascend_experiment(text: str, profile: ReportProfile) -> bool:
    if not _has_data(text, profile):
        return False
    for sentence in _sentences(text):
        if not _ASCEND.search(sentence) or _negated(sentence):
            continue
        if re.search(r"planned|future|propos|计划|未来|拟支持|待测试", sentence, re.I):
            continue
        if re.search(
            r"hardware|硬件|设备|benchmark|measur|tested|实验|测试|\bon\b|\busing\b|使用|在",
            sentence,
            re.I,
        ):
            return True
        if _has_data(sentence, profile) or re.fullmatch(
            r"\s*(?:Ascend\s*)?(?:NPU|910[ABC]?)\s*", sentence, re.I
        ):
            return True
    return False


def _present(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple)):
        return any(_present(item) for item in value)
    if isinstance(value, dict) and "text" in value:
        return _present(value["text"])
    if hasattr(value, "text"):
        return _present(value.text)
    return bool(value)


def rule_review(
    card: EvidenceCard | EvidenceCardV2, *, profile: ReportProfile
) -> list[ReviewIssue]:
    """Return stable, deduplicated T1 issues for eight offline review rules.

    Direction/unit failures use number_mismatch/blocker (T1 has no separate type).
    True regressions are permitted; 'latency increased' is not automatically an
    error. Claims contradicting a measured direction or metric units are errors.
    This rule layer is a lexical guard, not a semantic replacement for T7.
    """
    if not isinstance(card, (EvidenceCard, EvidenceCardV2)):
        raise TypeError("rule_review requires a T1 EvidenceCard or EvidenceCardV2")
    issues: dict[str, ReviewIssue] = {}

    def add(field, claim, issue_type, severity="blocker", target="research", search_hint=None):
        fingerprint = ReviewIssue.make_fingerprint(field, issue_type, claim)
        issues.setdefault(
            fingerprint,
            ReviewIssue(
                issue_id=f"rule-{fingerprint}",
                card_id=card.card_id,
                field=field,
                claim=claim,
                issue_type=issue_type,
                severity=severity,
                target=target,
                search_hint=search_hint,
                source="rule",
            ),
        )

    items = {item.item_id: item.text for item in card.evidence_items}
    legacy = isinstance(card, EvidenceCard)
    if legacy:
        analysis = card.analysis
        selected = [
            key
            for key, text in items.items()
            if any(q and q in text for q in analysis.evidence_quotes)
        ]
        quotes = [(quote, selected) for quote in analysis.evidence_quotes]
        claims = [
            ("problem", analysis.problem, selected),
            ("mechanism", analysis.mechanism, selected),
            ("performance", analysis.performance_summary or "", selected),
        ]
        measurements = []
        fields = {
            **analysis.model_dump(),
            "evidence": analysis.evidence_quotes,
            "performance": analysis.performance_summary
            or (
                analysis.limitations
                if analysis.evidence_level in {"none", "proposal", "correctness_only"}
                else None
            ),
        }
        level = analysis.evidence_level
        category = analysis.category
    else:
        quotes = [(span.quote, [span.evidence_id]) for span in card.evidence]
        claims = [("problem", card.problem.text, card.problem.evidence_ids)]
        claims += [("mechanism", claim.text, claim.evidence_ids) for claim in card.mechanism]
        claims += [("performance", claim.text, claim.evidence_ids) for claim in card.effects]
        measurements = card.measurements
        fields = {
            **card.model_dump(),
            "performance": card.effects or card.measurements or card.no_measurement_reason,
        }
        level = None
        category = card.category

    for name in profile.required_fields:
        if not _present(fields.get(name)):
            add("format", f"必填字段为空：{name}", "format", "major")
    if category not in profile.allowed_categories:
        add("format", f"不允许的分类：{category}", "format", "major")

    for quote, ids in quotes:
        if not quote.strip() or not any(quote in items.get(key, "") for key in ids):
            add(
                "format",
                f"引用未逐字存在于所引 EvidenceItem.text：{quote or '(empty)'}",
                "unsupported",
            )

    def texts_for(ids):
        return [items[key] for key in ids if key in items]

    def check_conditions(label, texts, conditions=None, written=""):
        for name in _CONDITIONS:
            value = getattr(conditions, "baseline_revision" if name == "baseline" else name, None)
            present = _present(value) and not _negated(str(value))
            if not present and _has_condition(written, name):
                present = True
            if present:
                continue
            in_evidence = any(_has_condition(text, name) for text in texts)
            add(
                "conditions",
                f"{label}：缺少实验条件 {name}",
                "condition_missing",
                "major",
                "research" if in_evidence else "search",
                None
                if in_evidence
                else f"PR diff 中 benchmark 脚本参数或论文实验设置：补查 {name}",
            )

    for field, text, ids in claims:
        if not text.strip():
            continue
        texts = texts_for(ids)
        if not ids or any(key not in items for key in ids):
            add(field, f"结论缺少可定位的 EvidenceItem：{text}", "unsupported")
        related = [m for m in measurements if set(m.evidence_ids) & set(ids)]
        low_level = (
            level == "microbenchmark"
            or (bool(related) and all(m.level == "microbenchmark" for m in related))
            or any(_LOW_LEVEL.search(s) for t in texts for s in _sentences(t) if not _negated(s))
        )
        for sentence in _assertions(text, profile):
            if _negated(sentence):
                continue
            numbers = _context_numbers(sentence, profile)
            if field == "performance":
                for number in numbers:
                    if not _unit_matches(
                        _metric_at(sentence, number, profile), number.unit
                    ) or not _number_supported(number, sentence, texts, profile):
                        add(
                            field,
                            f"数字或单位无证据支持 [{number.raw}]：{sentence}",
                            "number_mismatch",
                        )
            high_evidence = any(
                _HIGH_LEVEL.search(s)
                and not _negated(s)
                and _compatible(_metric(sentence, profile), _metric(s, profile))
                and _has_data(s, profile)
                for t in texts
                for s in _assertions(t, profile)
            )
            if low_level and not high_evidence and _HIGH_LEVEL.search(sentence):
                add(field, f"算子/微基准证据不能支持服务级结论：{sentence}", "overclaim", "major")
            if _gain(sentence, profile):
                if _ASCEND.search(sentence) and not any(
                    _ascend_experiment(t, profile) for t in texts
                ):
                    add(field, f"缺少 Ascend/NPU 实验支持：{sentence}", "overclaim")
                has_data = any(_has_data(t, profile, _metric(sentence, profile)) for t in texts)
                if not has_data:
                    add(field, f"无性能数据却声称收益：{sentence}", "unsupported")
            metric = _metric(sentence, profile)
            direction = _direction(sentence, metric)
            source_pairs = [
                p for t in texts for p in _pairs(t, profile) if _compatible(metric, p.metric)
            ]
            if (
                field == "performance"
                and direction
                and source_pairs
                and all(
                    (_canonical(p.after)[1] - _canonical(p.before)[1]) * direction < 0
                    for p in source_pairs
                )
            ):
                add(field, f"收益方向与基线/新值相反：{sentence}", "number_mismatch")
        if field == "performance" and extract_numbers(text) and not related:
            written = " ".join(t for _, t, _ in claims)
            if legacy:
                written += " " + " ".join(card.analysis.limitations)
            check_conditions(text, texts, written=written)

    for measurement in measurements:
        texts = texts_for(measurement.evidence_ids)
        label = f"measurement {measurement.measurement_id} ({measurement.metric})"
        if not measurement.evidence_ids or any(
            key not in items for key in measurement.evidence_ids
        ):
            add("performance", f"{label}：缺少可定位的 EvidenceItem", "unsupported")
        metric = _metric(measurement.metric, profile)
        expected_direction = (
            "lower" if metric in {"latency", "ttft", "tpot", "memory"} else "higher"
        )
        unit = _unit_name(measurement.unit)
        wrong_unit = not _unit_matches(metric, unit)
        if unit in {"x", "%"} and measurement.comparison != "reported_ratio":
            wrong_unit = True
        if metric and (measurement.direction != expected_direction or wrong_unit):
            add(
                "performance",
                f"{label}：方向/单位与指标不一致 ({measurement.direction}, {unit})",
                "number_mismatch",
            )
        for name in ("baseline", "optimized", "ratio_min", "ratio_max"):
            value = getattr(measurement, name)
            if value is None:
                continue
            literal = f"{value} {'x' if name.startswith('ratio') else measurement.unit}"
            sentence = f"{measurement.metric} {literal}"
            number = extract_numbers(sentence)[-1]
            supported = _number_supported(number, sentence, texts, profile)
            pairs = [p for t in texts for p in _pairs(t, profile) if _compatible(metric, p.metric)]
            if pairs and name in {"baseline", "optimized"}:
                supported = any(
                    _equal(number, p.before if name == "baseline" else p.after) for p in pairs
                )
            if not supported:
                add("performance", f"{label}.{name} 无证据支持：{literal}", "number_mismatch")
        if any(
            getattr(measurement, name) is not None
            for name in ("baseline", "optimized", "ratio_min", "ratio_max")
        ):
            written = " ".join(
                text for _, text, ids in claims if set(ids) & set(measurement.evidence_ids)
            )
            check_conditions(label, texts, measurement.conditions, written)
            if _ASCEND.search(measurement.conditions.hardware or "") and not any(
                _ascend_experiment(text, profile) for text in texts
            ):
                add("performance", f"{label}：Ascend/NPU 硬件收益缺少实验支持", "overclaim")
        if (
            measurement.level == "end_to_end"
            and any(_LOW_LEVEL.search(t) for t in texts)
            and not any(
                _HIGH_LEVEL.search(s) and not _negated(s) and _has_data(s, profile, metric)
                for t in texts
                for s in _assertions(t, profile)
            )
        ):
            add("performance", f"{label}：微基准测量被标为端到端", "overclaim", "major")
    return list(issues.values())
