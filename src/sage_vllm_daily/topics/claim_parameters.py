"""Bind descriptive inputs to selected excerpts, never to performance results.

Unlike a measurement, a setup description can span several read excerpts of
ONE source. Every numeric input still needs its own typed role and literal
value; a bag of numbers from unrelated citations is not evidence.
"""

import re
from dataclasses import replace
from decimal import Decimal, InvalidOperation

from .quantities import extract_numbers as _extract_numbers
from .quantities import normalize_quantities

PR_REFERENCE = re.compile(r"(?:\bPR\s*#?\s*|(?<!\w)#)(\d+)\b", re.I)
EMPIRICAL = re.compile(
    r"实测|测得|已(?:实现|达到|提升|降低)|结果表明|"
    r"\b(?:measured|achieved|observed|results?\s+show)\b",
    re.I,
)
EXECUTED = re.compile(
    r"已(?:经)?(?:执行|实测|测得|完成(?:了)?(?:实验|测试|验证))|"
    r"(?:实验|测试|验证)(?:已经|已)(?:执行|完成)|实测(?:完成|结果)|"
    r"\b(?:executed|completed\s+(?:experiment|test|validation)|"
    r"(?:experiment|test|validation)\s+(?:is\s+|was\s+)?completed)\b",
    re.I,
)
UNEXECUTED = re.compile(
    r"^\s*(?:(?:本计划尚未执行|尚未执行|待执行(?:验证|实验)?计划|待验证实验计划)"
    r"(?=\s*(?:[,，:：。.!！?？\n]|$))|"
    r"(?:validation plan|proposed experiment|experimental design)\b)",
    re.I | re.M,
)

_ZH_NUMBER = "零〇一二两三四五六七八九十百千万亿"
_COUNT_WORD = _ZH_NUMBER + "正负数几多半余点"
_SCALAR = r"[+−-]?\s*(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?[kK]?"
# Maximal numeric surfaces precede parsing AND prose splitting. Invalid groups
# and spaced/incomplete exponents remain one unverified token, never a tail 2.
_NUMERIC_SURFACE = (
    r"[+−-]?\s*(?:\d+(?:[,.]\d+)*|\.\d+)"
    r"(?:[eE]\s*[+−-]?\s*\d*)?[kK]?(?:_\d+|[xX][0-9A-Fa-f]+)?"
)
_NUMERIC_TOKEN = re.compile(rf"(?<![A-Za-z0-9_.]){_NUMERIC_SURFACE}")
_VALUE = rf"(?:{_NUMERIC_SURFACE}|[+−-]?\s*[{_COUNT_WORD}](?:\s*[{_COUNT_WORD}])*)"
_NUMBER_LEFT = rf"(?<![A-Za-z0-9_.,+−–—\-{_COUNT_WORD}])"
_COUNT = rf"{_NUMBER_LEFT}(?P<count>one|both|{_VALUE})"
# Preserve whole identities: 910B4 is never the scalar 910, nor 9.2.1 a ratio.
_IDENTITY = re.compile(
    r"(?<![A-Za-z0-9_.])(?:"
    r"(?:Ascend\s*)?910[ABC]?\d*|(?:TP|DP|EP)\d+|"
    r"(?:CANN|PyTorch|torch[-_]npu|vLLM)(?:\s+|[-_/])v?\d+(?:\.\d+)+|"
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
    text = re.sub(r"\s+", "", text.casefold()).replace("torch_npu", "torch-npu")
    return re.sub(r"^(cann|pytorch|vllm|torch-npu)[-_/]?v?(?=\d)", r"\1", text).replace(
        "ascend", ""
    )


def numeric_tokens(text):
    """Offsets of whole numeric surfaces, including unsupported spellings."""
    return list(_NUMERIC_TOKEN.finditer(normalize_quantities(text)))


def invalid_numeric_surface(text):
    text = _IDENTITY.sub(" ", PR_REFERENCE.sub(" ", normalize_quantities(text)))
    return any(not re.fullmatch(_SCALAR, m[0]) for m in numeric_tokens(text))


def extract_numbers(text):
    """Keep the established units while refusing partial numeric receipts."""
    text = normalize_quantities(text)
    tokens = numeric_tokens(text)
    result = []
    for token in tokens:
        if not re.fullmatch(_SCALAR, token[0]):
            continue
        start = token.start() + len(token[0]) - len(token[0].lstrip())
        surface = text[start : token.end()]
        # The shared daily extractor requires a digit before the decimal point.
        # Adapt only this research lexeme; archived source offsets stay intact.
        prefix = re.match(r"[+−-]?\s*", surface)[0]
        leading = surface[len(prefix) :].startswith(".")
        candidate = prefix + ("0" if leading else "") + text[start + len(prefix) :]
        numbers = _extract_numbers(candidate)
        if not numbers or numbers[0].start != 0:
            continue
        number = numbers[0]
        end = start + number.end - int(leading)
        if end < token.end():
            continue  # Neither a malformed exponent nor a K suffix is a scalar.
        result.append(replace(number, start=start, end=end, raw=text[start:end]))
    for index in range(len(result) - 1):
        left, right = result[index : index + 2]
        if text[left.end : right.start].strip() == "–" and not left.unit and right.unit:
            result[index] = replace(left, unit=right.unit)
    return result


_NEGATION = re.compile(
    r"\b(?:not|never|no|cannot|unable|unverified|unsupported|false)\b|"
    r"并非|并未|从未|尚无|未曾|没有|无法|不能|不是|不曾|未|不|无|非",
    re.I,
)
_NON_NEGATING = re.compile(
    r"不(?:仅(?:仅)?|但|只(?:是)?|单(?:单)?|止|光|管|论)|"
    r"\bnot\s+(?:only|merely|just)\b",
    re.I,
)


def _logical_negations(prefix):
    # Lexical compounds such as 不仅 / not only are discourse operators, not
    # negation. Mask the compound alone so a following 未 / not still counts.
    prefix = re.split(r"[,，;；。!?！？\n]|(?:时|时候)(?!间)|而是|\bbut\b", prefix, flags=re.I)[-1]
    prefix = _NON_NEGATING.sub(" ", prefix)
    prefix = re.sub(r"不超过|\b(?:not|no)\s+more\s+than\b", "≤", prefix, flags=re.I)
    return _NEGATION.findall(prefix)


def predicate_negated(prefix, *, negative=False):
    """Compose scoped negations rather than collapsing them to a boolean.

    Callers supply the prefix of ONE predicate in ONE clause. Completed time
    conditions do not negate a later assertion; paired negations cancel.
    """
    return (len(_logical_negations(prefix)) + int(negative)) % 2 == 1


def executed_statement(text):
    # Positive status must survive the same predicate-scoped negation rules as
    # validation outcomes and cache settings. A plan never overrides execution.
    for match in EXECUTED.finditer(text):
        if not predicate_negated(text[: match.start()]):
            return True
    for match in re.finditer(r"实测|执行|\bexecuted\b", text, re.I):
        prefix = re.split(r"[,，;；。!?！？\n]", text[: match.start()])[-1]
        if _logical_negations(prefix) and not predicate_negated(prefix):
            return True  # e.g. 并非没有实测, not a future experiment.
    return False


def _number(written):
    """Consume one complete numeric lexeme; unsupported forms fail closed."""
    if re.search(r"\d", written) and not re.fullmatch(_SCALAR, written):
        return None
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
        elif re.search(r"prompts?|提示", before, re.I) or re.match(
            r"\s*(?:提示|prompts?)", after, re.I
        ):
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
    text = re.sub(r"前缀缓存", "prefix caching", text, flags=re.I)
    modes = set()
    state = r"enabled|disabled|on\b|off\b|开启|启用|关闭|禁用"
    operators = rf"(?:(?:{_NEGATION.pattern})|\b(?:is|was|are|yet)\b|尚|\s)*"
    for pattern in (
        rf"prefix\s+caching\s*{operators}(?P<state>{state})",
        rf"{operators}(?P<state>{state})\s*prefix\s+caching",
    ):
        for match in re.finditer(pattern, text, re.I):
            negative = match["state"].casefold() in {"disabled", "off", "关闭", "禁用"}
            negated = predicate_negated(
                match[0][: match.start("state") - match.start()], negative=negative
            )
            modes.add("off" if negated else "on")
    return modes


def _settings(text):
    """Named configuration dimensions, not a bag of values from every arm."""
    settings = {}

    def add(key, values):
        if values:
            settings[key] = set(values)

    families, models = _platforms(text)
    add("platform", families)
    add("hardware", models)
    for match in _IDENTITY.finditer(text):
        identity = _identity(match[0])
        key = re.match(r"(?:torch[-_]npu|pytorch|cann|vllm|tp|dp|ep|kimi-k|w)", identity)
        if key:
            settings.setdefault(key[0], set()).add(identity)
    add("prefix_cache", _cache_modes(text))
    if re.search(r"纯\s*Transformer|\bpure\s+transformer\b", text, re.I):
        add("model_family", {"transformer"})
    elif re.search(r"hybrid|混合模型|has_mamba_layers\s*=\s*True|SSM/GDN/KDA", text, re.I):
        add("model_family", {"hybrid"})
    return settings


def _settings_match(wanted, provided, *, local=False):
    return all(
        values <= provided.get(key, set()) and (not local or len(provided[key]) == 1)
        for key, values in wanted.items()
    )


def _claim_settings(claim, context, split):
    # A comparison sentence can name several arms. Scope the claim by the
    # preceding clauses just as source anchors are scoped by their read order.
    stated = _settings(context)
    defaults = {key: values for key, values in stated.items() if len(values) == 1}
    active = {}
    for part, _ in split(context):
        active.update(_settings(part))
        if part == claim:
            return defaults | active
    return stated  # An unresolved scope cannot silently discard a condition.


def parameter_claim(claim):
    """Whether all quantities belong to this descriptive binding contract."""
    references = PR_REFERENCE.findall(claim)
    identities = has_parameter_identity(claim)
    facts, remaining = parameter_facts(PR_REFERENCE.sub(" ", claim))
    return bool(references or identities or facts) and not numeric_tokens(
        _IDENTITY.sub(" ", remaining)
    )


def descriptive_supported(claim, context, excerpts, *, metrics, gain, fidelity, split):
    """A narrowly typed input path; the caller retains the measurement gate."""
    if gain or metrics or EMPIRICAL.search(claim):
        return False
    references = PR_REFERENCE.findall(claim)
    identities = {_identity(m[0]) for m in _IDENTITY.finditer(claim)}
    facts, remaining = parameter_facts(PR_REFERENCE.sub(" ", claim))
    remaining = _IDENTITY.sub(" ", remaining)
    if (
        numeric_tokens(remaining)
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
        wanted_settings = _claim_settings(claim, context, split)
        source_settings = _settings(source_text)
        if not _settings_match(wanted_settings, source_settings):
            continue
        if re.search(r"所有模型|全部模型|任意模型|\ball\s+models\b", context, re.I) and re.search(
            r"hybrid|prefix\s+caching|only|仅", source_text, re.I
        ):
            continue
        # Each anchor retains the conditions of its own read location. A later
        # CUDA paragraph cannot lend a platform to an earlier Ascend check.
        needed = facts | {("identity", identity) for identity in identities}
        supported = set()
        compatible_contexts = []
        active_settings, active_field = {}, None
        # Only a uniquely stated dimension can be a source-wide default.
        defaults = {key: values for key, values in source_settings.items() if len(values) == 1}
        for excerpt in sorted(
            selected, key=lambda s: (s.get("sourceField", ""), int(s.get("sourcePosition", "0")))
        ):
            field = excerpt.get("sourceField", "")
            if field != active_field:
                active_settings, active_field = {}, field
            for part, sentence in split(excerpt["text"]):
                # The same lexer owns source/claim boundaries. A sentence with
                # two configurations is not one experimental group; advance
                # settings in clause order instead of unioning their values.
                sentence_settings = _settings(sentence)
                local = (
                    _settings(part)
                    if any(len(values) > 1 for values in sentence_settings.values())
                    else sentence_settings
                )
                active_settings.update(local)
                local_settings = defaults | active_settings
                if not _settings_match(wanted_settings, local_settings, local=True):
                    continue
                # Adjacent selected text can close a split predicate only if
                # its dimensions do not change to a different experimental arm.
                read_context = excerpt["readContext"]
                if any(len(values) > 1 for values in _settings(read_context).values()):
                    read_context = (
                        part
                        if any(len(values) > 1 for values in sentence_settings.values())
                        else sentence
                    )
                compatible_contexts.append(read_context)
                parsed, _ = parameter_facts(part)
                anchors = parsed | {("identity", _identity(m[0])) for m in _IDENTITY.finditer(part)}
                supported.update(
                    anchor
                    for anchor in needed & anchors
                    if fidelity(claim, context, part, read_context, anchor[0])
                )
        scoped_text = "\n".join(dict.fromkeys(compatible_contexts))
        if needed <= supported and fidelity(claim, context, scoped_text, scoped_text, "assertion"):
            return True
    return False
