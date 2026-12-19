"""Bind descriptive inputs to selected excerpts, never to performance results.

Unlike a measurement, a setup description can span several read excerpts of
ONE source. Every numeric input still needs its own typed role and literal
value; a bag of numbers from unrelated citations is not evidence.
"""

import re
from decimal import Decimal, InvalidOperation

from .quantities import extract_numbers, normalize_quantities

PR_REFERENCE = re.compile(r"(?:\bPR\s*#?\s*|(?<!\w)#)(\d+)\b", re.I)
EMPIRICAL = re.compile(
    r"实测|测得|已(?:实现|达到|提升|降低)|结果表明|"
    r"\b(?:measured|achieved|observed|results?\s+show)\b",
    re.I,
)
EXECUTED = re.compile(
    r"已(?:经)?(?:执行|实测|完成(?:了)?(?:实验|测试|验证))|"
    r"(?:实验|测试|验证)(?:已经|已)(?:执行|完成)|实测结果|"
    r"\b(?:executed|completed\s+(?:experiment|test|validation)|"
    r"(?:experiment|test|validation)\s+(?:is\s+|was\s+)?completed)\b",
    re.I,
)
UNEXECUTED = re.compile(
    r"^\s*(?:本计划尚未执行|尚未执行|待执行(?:验证|实验)?计划|待验证实验计划|"
    r"(?:validation plan|proposed experiment|experimental design)\b)",
    re.I | re.M,
)

_ZH_NUMBER = "零〇一二两三四五六七八九十百千万亿"
_COUNT_WORD = _ZH_NUMBER + "正负数几多半余点"
_SCALAR = r"[+−-]?\s*\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][+-]?\d+)?[kK]?"
_VALUE = rf"(?:{_SCALAR}|[+−-]?\s*[{_COUNT_WORD}](?:\s*[{_COUNT_WORD}])*)"
_NUMBER_LEFT = rf"(?<![A-Za-z0-9_.,+−–—\-{_COUNT_WORD}])"
_COUNT = rf"{_NUMBER_LEFT}(?P<count>one|both|{_VALUE})"
# Preserve whole identities: 910B4 is never the scalar 910, nor 9.2.1 a ratio.
_IDENTITY = re.compile(
    r"(?<![A-Za-z0-9_.])(?:"
    r"(?:Ascend\s*)?910[ABC]?\d*|(?:TP|DP|EP)\d+|"
    r"(?:CANN|PyTorch|torch[-_]npu|vLLM)\s+v?\d+(?:\.\d+)+|"
    r"Kimi-K\d+|w\d+a\d+"
    r")(?![A-Za-z0-9_]|\.\d)",
    re.I,
)


def has_parameter_identity(text):
    return bool(_IDENTITY.search(text))


def parameter_identities_supported(claim, source):
    return {_identity(m[0]) for m in _IDENTITY.finditer(claim)} <= {
        _identity(m[0]) for m in _IDENTITY.finditer(source)
    }


def _identity(text):
    return re.sub(r"\s+|(?<=torch)_", "", text.casefold()).replace("ascend", "")


def executed_statement(text):
    # Negative status labels are not evidence that an experiment happened.
    text = re.sub(
        r"(?:不是|并非|没有|未取得|尚无|非)\s*实测(?:结果)?|"
        r"\b(?:not|never)\s+(?:yet\s+)?executed\b",
        " ",
        text,
        flags=re.I,
    )
    return bool(EXECUTED.search(text))


def _number(written):
    """Consume one complete numeric lexeme; unsupported forms fail closed."""
    written = written.casefold().replace("−", "-").replace(",", "")
    written = "".join(written.split())
    if written in {"one", "both"}:
        return Decimal(1 if written == "one" else 2)
    if written[:1] in {"正", "负", "+", "-"} and any(c in _ZH_NUMBER for c in written[1:]):
        if written[1:2] in {"正", "负", "+", "-"}:
            return None
        number = _number(written[1:])
        return (
            None
            if number is None
            else number.copy_negate()
            if written[0] in {"负", "-"}
            else number
        )
    digits = dict(
        zip("零〇一二两三四五六七八九", (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9), strict=True)
    )
    if all(c in digits for c in written):
        return Decimal("".join(str(digits[c]) for c in written))
    if all(c in _ZH_NUMBER for c in written):
        total = section = number = 0
        small, large, previous_digit = 10000, 10**12, None
        for char in written:
            if char in digits:
                if previous_digit not in {None, 0}:
                    return None
                number = digits[char]
                previous_digit = number
            else:
                unit = {"十": 10, "百": 100, "千": 1000, "万": 10000, "亿": 10**8}[char]
                if unit < 10000:
                    if unit >= small:
                        return None
                    section += (number or 1) * unit
                    small = unit
                else:
                    if unit >= large or section + number == 0:
                        return None
                    total += (section + number) * unit
                    section, small, large = 0, 10000, unit
                number, previous_digit = 0, None
        return Decimal(total + section + number)
    try:
        number = Decimal(written.rstrip("k"))
        if written.endswith("k"):
            sign, digits, exponent = number.as_tuple()
            return Decimal((sign, digits, exponent + 3))
        return number  # Parsing must never round a near-2 value into 2.
    except (InvalidOperation, ValueError, OverflowError):
        return None


def parameter_facts(text):
    """Return typed numeric inputs and the surface left after removing them.

    The remainder must contain no number for a descriptive exemption. Unknown
    quantities and measured rates/ratios deliberately stay on the strict gate.
    """
    text = normalize_quantities(text)
    facts = set()

    def count(match, role):
        number = _number(match["count"])
        facts.add((role, number) if number is not None else ("invalid_count", match["count"]))
        return " " * len(match[0])

    text = re.sub(
        _COUNT + r"\s*(?:张|块|台)?\s*(?:Ascend\s*)?(?P<chip>910[ABC]?\d*)(?![A-Za-z0-9])",
        lambda m: count(m, "hardware_count:" + m["chip"].casefold()),
        text,
        flags=re.I,
    )
    text = re.sub(
        _COUNT + r"\s*(?:项物理\s*|physical\s+)NZ\s+writeback\s*(?:检查|checks?)",
        lambda m: count(m, "nz_writeback_checks"),
        text,
        flags=re.I,
    )
    text = re.sub(
        rf"{_COUNT}\s*(?:个)?引擎",
        lambda m: count(m, "engines"),
        text,
    )

    def take(role, pattern):
        nonlocal text

        def replace(match):
            number = _number(match["value"])
            facts.add((role, number) if number is not None else ("invalid_count", match["value"]))
            return " " * len(match[0])

        text = re.sub(pattern, replace, text, flags=re.I)

    # All paths share the same scalar boundary, including Chinese counts.
    value = rf"{_NUMBER_LEFT}(?P<value>{_VALUE})"
    take("token_budget", rf"max[-_]num[-_]batched[-_]tokens\s*[= ]\s*{value}")
    take("token_budget", rf"(?:chunk\s*预算|token\s*预算)\s*{value}")
    take(
        "validation_combinations",
        rf"{value}\s*(?:种\s*)?eager/PIECEWISE\s*(?:validation\s+combinations|组合)",
    )
    take("engines", rf"{value}\s*(?:个\s*引擎|engines?\b)")
    take(
        "background_decode",
        rf"{value}\s*(?:background\s+decode\s+sequences|个\s*(?:持续)?(?:长输出后台|后台长输出|持续长输出|长输出)?\s*decode\s*序列)",
    )
    # Only injection spacing is an input; a latency of 1.5 seconds is a result.
    take("injection_interval", rf"(?:spaced|间隔|按)\s*{value}\s*(?:s\b|秒)(?:\s*apart)?")
    if re.search(r"注入|inject", text, re.I):
        take("injection_interval", rf"{value}\s*秒间隔")

    # Each token count keeps its own role even when 63 deferred tokens and a
    # 64-token tile occur together in the same English clause.
    def token(match):
        before, after = text[: match.start()], text[match.end() :]
        role = None
        if re.match(r"\s*(?:tile|请求|requests?)", after, re.I):
            role = "tile_tokens" if re.match(r"\s*tile", after, re.I) else "request_tokens"
        elif re.search(
            r"(?:defers?\s+at\s+most|推迟|延至)[^,，;；]{0,20}$", before, re.I
        ) or re.match(r"\s*(?:推迟|延至)", after):
            role = "deferred_tokens"
        elif re.search(r"对齐|取整|partial\s*$", before, re.I) or re.match(
            r"\s*(?:中间块)?对齐", after
        ):
            role = "tile_tokens"
        elif re.search(r"prompts?|提示", before, re.I):
            role = "prompt_tokens"
        if role is None:
            return match[0]
        number = _number(match["value"])
        facts.add((role, number) if number is not None else ("invalid_count", match["value"]))
        return " " * len(match[0])

    text = re.sub(
        rf"{value}\s*(?:[- ]\s*)?(?:个\s*)?(?:tokens?|令牌|词元)(?![A-Za-z0-9_]|\s*/)",
        token,
        text,
        flags=re.I,
    )
    if re.search(r"short\s+budgets?|短预算", text, re.I):
        take("short_budget_tokens", rf"(?:<=|≤|不超过)\s*{value}(?![A-Za-z0-9_.])")
    if re.search(r"chunk|块", text, re.I):
        take("tile_tokens", rf"{value}\s*(?:的倍数|对齐)")
    return facts, text


def _platforms(text):
    families = set()
    if re.search(r"Ascend|昇腾|\bNPU\b|\bCANN\b|(?<![A-Za-z0-9])910[ABC]?\d*", text, re.I):
        families.add("ascend")
    if re.search(r"\b(?:CUDA|NVIDIA|A100|H100|H200|A800|RTX)\b", text, re.I):
        families.add("cuda")
    models = {
        m[0].casefold()
        for m in re.finditer(
            r"(?<![A-Za-z0-9])(?:A100|H100|H200|A800|910[ABC]?\d*)(?![A-Za-z0-9])", text, re.I
        )
    }
    return families, models


def _cache_modes(text):
    text = re.sub(r"不关闭|未关闭|没有关闭", "开启", text)
    text = re.sub(r"不开启|未开启|未启用|不启用|没有开启|没有启用", "关闭", text)
    text = re.sub(r"\bnot\s+(?:off|disabled)\b", "enabled", text, flags=re.I)
    text = re.sub(r"\bnot\s+(?:on|enabled)\b", "disabled", text, flags=re.I)
    modes = set()
    for mode, pattern in (
        (
            "off",
            r"prefix\s+caching\s+(?:(?:is|was)\s+)?(?:off|disabled)|关闭\s*prefix\s+caching|prefix\s+caching\s*(?:关闭|禁用)",
        ),
        (
            "on",
            r"prefix\s+caching\s+(?:(?:is|was)\s+)?(?:on|enabled)|开启\s*prefix\s+caching|prefix\s+caching\s*(?:开启|启用)",
        ),
    ):
        if re.search(pattern, text, re.I):
            modes.add(mode)
    return modes


def parameter_claim(claim):
    """Whether all quantities belong to this descriptive binding contract."""
    references = PR_REFERENCE.findall(claim)
    identities = has_parameter_identity(claim)
    facts, remaining = parameter_facts(PR_REFERENCE.sub(" ", claim))
    return bool(references or identities or facts) and not extract_numbers(
        _IDENTITY.sub(" ", remaining)
    )


def descriptive_supported(claim, context, excerpts, *, metrics, gain, fidelity):
    """A narrowly typed input path; the caller retains the measurement gate."""
    if gain or metrics or EMPIRICAL.search(claim):
        return False
    references = PR_REFERENCE.findall(claim)
    identities = {_identity(m[0]) for m in _IDENTITY.finditer(claim)}
    facts, remaining = parameter_facts(PR_REFERENCE.sub(" ", claim))
    remaining = _IDENTITY.sub(" ", remaining)
    if (
        extract_numbers(remaining)
        or any(role == "invalid_count" for role, _ in facts)
        or not (references or identities or facts)
    ):
        return False
    by_source = {}
    for excerpt in excerpts:
        by_source.setdefault(excerpt["sourceId"], []).append(excerpt)
    for selected in by_source.values():
        numbers = {str(s.get("sourceNumber", "")) for s in selected}
        if references and not set(references) <= numbers:
            continue
        # PR identity also scopes following clauses in this same sentence.
        context_refs = PR_REFERENCE.findall(context)
        if len(set(context_refs)) == 1 and not set(context_refs) <= numbers:
            continue
        source_text = "\n".join(s["text"] for s in selected)
        source_ids = {_identity(m[0]) for m in _IDENTITY.finditer(source_text)}
        if not identities <= source_ids:
            continue
        claim_platforms, claim_models = _platforms(context)
        source_platforms, source_models = _platforms(source_text)
        if not claim_platforms <= source_platforms or not claim_models <= source_models:
            continue
        if _cache_modes(context) and not _cache_modes(context) <= _cache_modes(source_text):
            continue
        if re.search(r"所有模型|全部模型|任意模型|\ball\s+models\b", context, re.I) and re.search(
            r"hybrid|prefix\s+caching|only|仅", source_text, re.I
        ):
            continue
        # Each anchor retains the conditions of its own read location. A later
        # CUDA paragraph cannot lend a platform to an earlier Ascend check.
        needed = facts | {("identity", identity) for identity in identities}
        supported = set()
        active_platforms, active_models, active_field = set(), set(), None
        for excerpt in sorted(
            selected, key=lambda s: (s.get("sourceField", ""), int(s.get("sourcePosition", "0")))
        ):
            field = excerpt.get("sourceField", "")
            if field != active_field:
                active_platforms, active_models, active_field = set(), set(), field
            local_platforms, local_models = _platforms(excerpt["context"])
            if local_platforms:
                active_platforms, active_models = local_platforms, local_models
            local_platforms = local_platforms or active_platforms or source_platforms
            local_models = local_models or active_models or source_models
            if not claim_platforms <= local_platforms or not claim_models <= local_models:
                continue
            for part in re.split(r"[,，;；\n](?!\d{3}(?:\D|$))", excerpt["text"]):
                parsed, _ = parameter_facts(part)
                anchors = parsed | {("identity", _identity(m[0])) for m in _IDENTITY.finditer(part)}
                supported.update(
                    anchor
                    for anchor in needed & anchors
                    if fidelity(claim, context, part, excerpt["readContext"], anchor[0])
                )
        if needed <= supported and fidelity(claim, context, source_text, source_text, "assertion"):
            return True
    return False
