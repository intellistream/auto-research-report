"""Bind descriptive inputs to selected excerpts, never to performance results.

Unlike a measurement, a setup description can span several read excerpts of
ONE source. Every numeric input still needs its own typed role and literal
value; a bag of numbers from unrelated citations is not evidence.
"""

import re
from decimal import Decimal

from .quantities import extract_numbers, normalize_quantities

PR_REFERENCE = re.compile(r"(?:\bPR\s*#?\s*|(?<!\w)#)(\d+)\b", re.I)
EMPIRICAL = re.compile(
    r"实测|测得|已(?:实现|达到|提升|降低)|结果表明|"
    r"\b(?:measured|achieved|observed|results?\s+show)\b",
    re.I,
)
UNEXECUTED = re.compile(
    r"^\s*(?:本计划尚未执行|尚未执行|待执行(?:验证|实验)?计划|待验证实验计划|"
    r"(?:validation plan|proposed experiment|experimental design)\b)",
    re.I | re.M,
)

_VALUE = r"\d+(?:,\d{3})*(?:\.\d+)?[kK]?"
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


def parameter_facts(text):
    """Return typed numeric inputs and the surface left after removing them.

    The remainder must contain no number for a descriptive exemption. Unknown
    quantities and measured rates/ratios deliberately stay on the strict gate.
    """
    text = normalize_quantities(text)
    facts = set()
    counts = dict(zip("一二三四五六七八九十", range(1, 11), strict=True))
    counts.update({"两": 2, "one": 1, "both": 2})

    def count(match, role):
        written = match["count"].casefold()
        facts.add((role, Decimal(counts[written] if written in counts else written)))
        return " " * len(match[0])

    text = re.sub(
        r"(?<![A-Za-z0-9])(?P<count>one|both|一|两|二|三|四|五|六|七|八|九|十|\d+)"
        r"\s*(?:张|块|台)?\s*(?:Ascend\s*)?(?P<chip>910[ABC]?\d*)(?![A-Za-z0-9])",
        lambda m: count(m, "hardware_count:" + m["chip"].casefold()),
        text,
        flags=re.I,
    )
    text = re.sub(
        r"(?P<count>both|一|两|二|三|四|五|六|七|八|九|十|\d+)"
        r"\s*(?:项物理\s*|physical\s+)NZ\s+writeback\s*(?:检查|checks?)",
        lambda m: count(m, "nz_writeback_checks"),
        text,
        flags=re.I,
    )
    text = re.sub(
        r"(?P<count>一|两|二|三|四|五|六|七|八|九|十)\s*(?:个)?引擎",
        lambda m: count(m, "engines"),
        text,
    )

    def take(role, pattern):
        nonlocal text

        def replace(match):
            if re.search(r"[+−-]\s*$", text[: match.start("value")]):
                return match[0]  # Do not reinterpret a signed input as positive.
            value = match["value"].replace(",", "").casefold()
            number = Decimal(value.rstrip("k")) * (1000 if value.endswith("k") else 1)
            facts.add((role, number))
            return " " * len(match[0])

        text = re.sub(pattern, replace, text, flags=re.I)

    # A role must consume an entire scalar, never the exponent or suffix of
    # another number (e.g. the 65537 inside 1e65537-token requests).
    value = rf"(?<![A-Za-z0-9_.+−-])(?P<value>{_VALUE})"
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
        if re.search(r"[+−-]\s*$", text[: match.start("value")]):
            return match[0]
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
        number = match["value"].replace(",", "").casefold()
        facts.add((role, Decimal(number.rstrip("k")) * (1000 if number.endswith("k") else 1)))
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


def descriptive_supported(claim, context, excerpts, *, metrics, gain):
    """A narrowly typed input path; the caller retains the measurement gate."""
    if gain or metrics or EMPIRICAL.search(claim):
        return False
    references = PR_REFERENCE.findall(claim)
    identities = {_identity(m[0]) for m in _IDENTITY.finditer(claim)}
    facts, remaining = parameter_facts(PR_REFERENCE.sub(" ", claim))
    remaining = _IDENTITY.sub(" ", remaining)
    if extract_numbers(remaining) or not (references or identities or facts):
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
        # An Ascend claim cannot borrow a CUDA/NVIDIA configuration from a
        # second citation. These are descriptive inputs, not platform results.
        if re.search(r"Ascend|昇腾|\bNPU\b", context, re.I) and not re.search(
            r"Ascend|昇腾|\bNPU\b", source_text, re.I
        ):
            continue
        source_facts = set()
        for excerpt in selected:
            if re.search(r"Ascend|昇腾|\bNPU\b", context, re.I) and re.search(
                r"\b(?:CUDA|NVIDIA|A100|H100|H200)\b", excerpt["context"], re.I
            ):
                continue
            for part in re.split(r"[,，;；\n](?!\d{3}(?:\D|$))", excerpt["text"]):
                parsed, _ = parameter_facts(part)
                source_facts.update(parsed)
        if facts <= source_facts:
            return True
    return False
