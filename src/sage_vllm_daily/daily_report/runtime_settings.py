"""Bind simple runtime durations and scoped limits to applied code."""

import re
from dataclasses import dataclass
from decimal import Decimal

from sage_vllm_daily.agents.research import _canonical_chinese_quantity

_UNITS = {
    "微秒": Decimal("0.000001"),
    "毫秒": Decimal("0.001"),
    "秒": Decimal(1),
    "分钟": Decimal(60),
}
_CODE_UNITS = {"US": _UNITS["微秒"], "MS": _UNITS["毫秒"], "S": _UNITS["秒"]}
_AMOUNT = r"(?P<amount>\d+(?:\.\d+)?|[一二两三四五六七八九十]+)"
_UNIT = r"(?P<unit>微秒|毫秒|秒|分钟)"
_POLL = re.compile(
    rf"(?:最多|至多)?每(?:隔)?\s*{_AMOUNT}?\s*{_UNIT}\s*(?:最多|至多)?(?:轮询|检查)一次"
)
_TIMEOUT = re.compile(rf"超时(?:时间)?(?:设为|设成|缩短为|改为|为|到)\s*{_AMOUNT}\s*{_UNIT}")
_DECLARATION = re.compile(
    r"(?m)^\+[ \t]*(?P<name>[A-Z][A-Z_0-9]*_(?P<unit>US|MS|S))"
    r"[ \t]*=[ \t]*(?P<amount>\d[\d_]*(?:\.\d+)?)[ \t]*(?:#[^\r\n]*)?(?=\r?$)"
)
_ADDED_COMPARISON = (
    r"(?m)^\+(?P<indent>[ \t]*)(?:if|elif) (?P<elapsed>[^\r\n#]+?)[ \t]*(?:>=|>)"
    r"[ \t]*{name}[ \t]*:(?=\r?$)"
)
_EXPERIMENT = re.compile(r"实测|实验|测试|基准")
_PRODUCTION_ROOTS = ("vllm/", "vllm_ascend/", "csrc/", "rust/")
_INTEGER_LIMIT = r"(?:MAX_[A-Z][A-Z0-9_]*|[A-Z][A-Z0-9_]*_(?:LIMIT|CAP))"
_LIMIT_DECLARATION = re.compile(
    rf"(?m)^[+ ](?P<name>{_INTEGER_LIMIT})(?:[ \t]*:[ \t]*int)?[ \t]*=[^\r\n]*"
)
_INTEGER_VALUE = re.compile(r"[ \t]*[1-9][\d_]*[ \t]*(?:#[^\r\n]*)?")
_LIMIT_CLAMP = (
    r"{target}[ \t]*=[ \t]*min\([ \t]*(?:[^\r\n#),]+,[ \t]*)*"
    r"{name}[ \t]*(?:,[^\r\n#)]*)?\)"
)
_LIMIT_USE = (
    r"(?m)^[+ ][ \t]*(?:"
    r"(?:if|elif)[ \t]+[^\r\n#:'\"]+(?:>=|>)[ \t]*{name}[ \t]*(?:(?:and|or)\b[^\r\n#:]+)?:|"
    + _LIMIT_CLAMP.replace("{target}", r"[a-zA-Z_]\w*")
    + ")"
)
_COUNT_LIMIT = re.compile(
    r"(?:不超过|不大于|至多|最多|上限(?:为|是)?)[ \t]*(?P<amount>\d+|[零一二两三四五六七八九十百千]+)"
    r"[ \t]*(?P<unit>行|词元|个请求)"
)
_COUNT_SUBJECTS = {
    "行": ("rows", r"(?:rows?|(?:launch )?width)"),
    "词元": ("tokens", r"tokens?"),
    "个请求": ("requests", r"requests?"),
}
_COUNT_OPERATIONS = (
    (
        r"(?:普通|常规|非投机|非推测)(?:自回归)?解码",
        r"\b(?:regular|ordinary|non[- ]speculative)[- ]decode\b",
    ),
    (
        r"(?<!非)(?:推测|投机|草稿)(?:解码|验证|校验)",
        r"(?<!non-)(?<!non )\b(?:speculative|spec|draft)[- ](?:decode|verif(?:y|ication))\b",
    ),
    (r"(?<![无非])预填充", r"\bprefill\b"),
)
_SOURCE_PARAGRAPH = re.compile(r"(?s)\S.*?(?=(?:\r*\n[ \t]*){2,}|\Z)")
_HISTORICAL_LIMIT = re.compile(r"实测|实验|测试|基准|早期|较早|旧版|此前|原先|改动前")
_SOURCE_HISTORICAL_LIMIT = re.compile(
    r"\b(?:older|earlier|previous|prior|measured|benchmark)\b", re.I
)
_LIMIT_RELATION = r"\b(?:wider than|up to|capped at|limited to|no greater than|no more than)\b"
_CACHE_KEYS_OMIT_WEIGHTS = r"\b(?:block\s+hashes|cache\s+keys)\s+(?:do\s+not|don't)\s+(?:cover|include)\s+(?:(?:the|model)\s+)?weights\b"
_CACHE_WEIGHT_SOURCE = re.compile(
    _CACHE_KEYS_OMIT_WEIGHTS
    + r"[\s\S]{0,300}\b(?:same|unchanged)\s+weights\s+(?:on|after)\s+(?:wake[- ]?up|resume|resumption)\b",
    re.I,
)
_CACHE_WEIGHT_VERSION_SOURCE = re.compile(
    _CACHE_KEYS_OMIT_WEIGHTS
    + r"[\s\S]{0,130}\b(?:if|when)\s+(?:the\s+)?weights\s+(?:may\s+)?change\b"
    r"[\s\S]{0,110}\bkeep\s+the\s+default\b[\s\S]{0,85}\bcache_salt`?\s+per\s+weight\s+version\b",
    re.I,
)
_RETAIN_CACHE = re.compile(r"(?:保留|不(?:清空|清除|重置))[^。；，\n]{0,14}(?:缓存|KV)", re.I)
_WEIGHT_INVARIANCE = re.compile(
    r"(?:权重(?:保持)?(?:不变|未(?:更换|替换|更新|变化)|没(?:有)?变)|未(?:更换|替换|更新)权重)"
    r"(?:时|后|才|即可|[，,]\s*(?:才|方可))"
    r"|(?:需|须|应|要求)(?:确认)?(?:模型)?权重(?:保持)?(?:不变|未(?:更换|替换|更新))"
    r"|(?:同一版|相同的?)权重[^。；，\n]{0,8}(?:可)?(?:保留|复用)"
    r"|权重(?:可能)?(?:变化|更换|替换|更新)(?:时|后)?[，, \t]*(?:应|需|须|必须|仍|继续)?(?:清空|清除|重置)"
)
_CACHE_VERSIONED_WEIGHT = re.compile(
    r"(?:按|根据|以|基于)权重版本[^。；\n]{0,12}(?:隔离缓存|区分缓存|缓存盐|cache_salt)"
    r"|(?:各|每(?:个|一))权重版本[^。；\n]{0,12}(?:缓存盐|cache_salt)",
    re.I,
)


@dataclass(frozen=True)
class RuntimeSetting:
    kind: str
    display_quote: str
    corrected_method: str | None
    citations: tuple[dict, ...]

    @property
    def note(self):
        return (
            f"「{self.display_quote}」的数值与同一运行路径的合入代码不同。"
            "方法使用代码中的定义和判断条件，实测继续按原始试验口径归因。"
        )


@dataclass(frozen=True)
class CacheWeightScope:
    condition: str
    citation: dict
    versioned_keys: bool

    def is_stated(self, fields):
        text = "\n".join(fields[key] for key in ("problem", "optimization", "effects_and_limits"))
        return bool(
            _WEIGHT_INVARIANCE.search(text)
            or (self.versioned_keys and _CACHE_VERSIONED_WEIGHT.search(text))
        )


def _exact_line(source_id, patch, match):
    return {
        "source_id": source_id,
        "start": match.start(),
        "end": match.end(),
        "quote": patch[match.start() : match.end()],
    }


def retained_integer_limit_hunk(patch, excerpt):
    """Recover one short declaration hunk for a limit already used in an excerpt."""
    declarations = {}
    for hunk in re.split(r"(?m)(?=^@@ )", patch):
        if not hunk.startswith("@@ "):
            continue
        for declaration in _LIMIT_DECLARATION.finditer(hunk):
            declarations.setdefault(declaration["name"], []).append((declaration[0], hunk))
    used = [
        rows
        for name, rows in declarations.items()
        if re.search(_LIMIT_USE.format(name=re.escape(name)), excerpt)
    ]
    if len(used) != 1 or len(used[0]) != 1:
        return ""
    declaration, hunk = used[0][0]
    if (
        declaration not in excerpt.splitlines()
        and len(hunk) <= 640
        and _INTEGER_VALUE.fullmatch(declaration.split("=", 1)[1])
    ):
        return hunk
    return ""


def _author_limit(sources, record_id, operation, subject, value):
    limit = re.compile(
        rf"\b{subject}[ \t]+(?:no greater than|no more than|at most|up to)[ \t]+{value}\b"
        rf"|\b(?:no more than|at most|up to|maximum(?: of)?)[ \t]+{value}[ \t]+{subject}\b",
        re.I,
    )
    for source_id, body in sources.items():
        if not source_id.startswith(record_id + ":body:"):
            continue
        for paragraph in _SOURCE_PARAGRAPH.finditer(body):
            for cap in limit.finditer(paragraph[0]):
                lead = paragraph[0][max(0, cap.start() - 200) : cap.start()]
                tail = re.split(r"[.\r\n]", paragraph[0][cap.end() : cap.end() + 100], maxsplit=1)[
                    0
                ]
                scopes = [
                    (match.start(), pattern)
                    for _, pattern in _COUNT_OPERATIONS
                    for match in re.finditer(pattern, lead, re.I)
                ]
                if (
                    scopes
                    and max(scopes)[1] == operation
                    and not _SOURCE_HISTORICAL_LIMIT.search(lead + tail)
                ):
                    return _exact_line(source_id, body, paragraph)
    return None


def _applied_count_limits(sources, operation, code_subject, source_subject):
    for source_id, patch in sources.items():
        path = source_id.rsplit(":", 1)[-1]
        if (
            ":files:" not in source_id
            or not path.startswith(_PRODUCTION_ROOTS)
            or not path.endswith(".py")
            or set(path.split("/")[:-1]).intersection(
                {"docs", "examples", "test", "tests", "benchmarks"}
            )
            or path.rsplit("/", 1)[-1].startswith(("test_", "bench_"))
        ):
            continue
        declarations = list(_LIMIT_DECLARATION.finditer(patch))
        for declaration in declarations:
            name = declaration["name"]
            if code_subject.upper() not in name.split("_"):
                continue
            number = declaration[0].split("=", 1)[1]
            if not _INTEGER_VALUE.fullmatch(number):
                continue
            if sum(other["name"] == name for other in declarations) != 1:
                continue
            name = re.escape(name)
            target = rf"(?:[a-zA-Z_]\w*_)?{code_subject}"
            clamp = re.compile(r"(?m)^[+ ][ \t]*" + _LIMIT_CLAMP.format(target=target, name=name))
            scope = re.compile(
                rf"(?im)^[+ ][^\r\n]*{operation}[^.\r\n]*{_LIMIT_RELATION}[^.\r\n]*"
                rf"(?:\r*\n[+ ][^\r\n]*){{0,2}}?\b{name}\b"
            )
            for use in clamp.finditer(patch):
                start = max(patch.rfind("\n@@ ", 0, use.start()) + 1, use.start() - 360, 0)
                if not (documentation := scope.search(patch, start, use.start())):
                    continue
                value = int(number.split("#", 1)[0].strip().replace("_", ""))
                record_id = source_id.split(":files:", 1)[0]
                if author := _author_limit(sources, record_id, operation, source_subject, value):
                    yield (
                        value,
                        (
                            *(
                                _exact_line(source_id, patch, loc)
                                for loc in (declaration, documentation, use)
                            ),
                            author,
                        ),
                    )


def runtime_integer_limit(method, sources):
    """Bind an explicit current limit only when the quantity and operating path agree."""
    phrases = list(_COUNT_LIMIT.finditer(method))
    if len(phrases) != 1:
        return None
    phrase = phrases[0]
    sentence = (
        re.split(r"[。！？]", method[: phrase.start()])[-1]
        + re.split(r"[。！？]", method[phrase.start() :])[0]
    )
    scopes = [source for display, source in _COUNT_OPERATIONS if re.search(display, sentence)]
    if len(scopes) != 1 or _HISTORICAL_LIMIT.search(sentence):
        return None
    value = phrase["amount"]
    if not value.isascii():
        value = _canonical_chinese_quantity("", value)
    if not value.isdecimal():
        return None
    proofs = list(_applied_count_limits(sources, scopes[0], *_COUNT_SUBJECTS[phrase["unit"]]))
    if len(proofs) != 1:
        return None
    actual, citations = proofs[0]
    corrected = None
    if int(value) != actual:
        before, after = method[: phrase.start("amount")], method[phrase.end("amount") :]
        corrected = before.rstrip(" \t") + f" {actual} " + after.lstrip(" \t")
    return RuntimeSetting("integer_limit", phrase[0], corrected, citations)


def retained_cache_weight_scope(fields, sources):
    """Locate documented cache validity independently of the original problem wording."""
    if not _RETAIN_CACHE.search(fields["title_zh"] + "。" + fields["optimization"]):
        return None
    for pattern, condition, versioned_keys in (
        (_CACHE_WEIGHT_VERSION_SOURCE, "权重可能变化时沿用默认清空，或按权重版本隔离缓存", True),
        (_CACHE_WEIGHT_SOURCE, "权重未更换时可显式选择保留缓存", False),
    ):
        for source_id, text in sources.items():
            if match := pattern.search(text):
                return CacheWeightScope(
                    condition, _exact_line(source_id, text, match), versioned_keys
                )
    return None


def _runtime_constant(sources, kind):
    declarations = []
    for source_id, patch in sources.items():
        path = source_id.rsplit(":", 1)[-1]
        if (
            ":files:" not in source_id
            or not path.startswith(_PRODUCTION_ROOTS)
            or not path.endswith(".py")
        ):
            continue
        for declaration in _DECLARATION.finditer(patch):
            name = declaration["name"]
            if not name.endswith(
                (f"_POLL_INTERVAL_{declaration['unit']}", f"_TIMEOUT_{declaration['unit']}")
            ):
                continue
            if ("_POLL_INTERVAL_" in name) != (kind == "poll"):
                continue
            declarations.append((source_id, patch, declaration))
    if len(declarations) != 1:
        return None
    source_id, patch, declaration = declarations[0]
    compare = re.search(_ADDED_COMPARISON.format(name=re.escape(declaration["name"])), patch)
    if compare is None:
        return None
    unit = declaration["unit"]
    if unit != "S" and not re.search(rf"\b\w+_{unit.lower()}\b", compare["elapsed"]):
        return None
    indent = re.escape(compare["indent"])
    block = patch[compare.end() :].split("\n@@", 1)[0]
    action = (
        r"[^\r\n#]*\.poll\("
        if kind == "poll"
        else r"(?:raise\b|return\b|[^\r\n#]*\.(?:abort|cancel)\()"
    )
    block_end = compare.end() + sum(map(len, block.splitlines(keepends=True)[:12]))
    action_line = re.compile(rf"(?m)^\+{indent}[ \t]+{action}[^\r\n]*").search(
        patch, compare.end(), block_end
    )
    if action_line is None:
        return None
    value = Decimal(declaration["amount"].replace("_", "")) * _CODE_UNITS[declaration["unit"]]
    if value <= 0:
        return None
    return value, tuple(
        _exact_line(source_id, patch, match) for match in (declaration, compare, action_line)
    )


def runtime_setting(method, sources):
    """Use a duration or a count limit corroborated by the same runtime path."""
    for kind, pattern in (("poll", _POLL), ("timeout", _TIMEOUT)):
        phrases = list(pattern.finditer(method))
        if len(phrases) != 1:
            continue
        phrase = phrases[0]
        lead = re.split(r"[。！？；;]", method[: phrase.start()])[-1]
        if _EXPERIMENT.search(lead) or not (constant := _runtime_constant(sources, kind)):
            continue
        seconds, citations = constant
        current = phrase["amount"] or "1"
        if not current.isascii():
            current = _canonical_chinese_quantity("", current)
        if not current.isascii():
            continue
        expected = seconds / _UNITS[phrase["unit"]]
        corrected = None
        if expected != Decimal(current):
            unit = phrase["unit"] if phrase["unit"] != "分钟" else "秒"
            number = format((seconds / _UNITS[unit]).normalize(), "f")
            if kind == "poll":
                display = f"最多每 {number} {unit}{'轮询' if '轮询' in phrase[0] else '检查'}一次"
            else:
                display = method[phrase.start() : phrase.start("amount")] + f"{number} {unit}"
            corrected = method[: phrase.start()] + display + method[phrase.end() :]
        return RuntimeSetting(kind, phrase[0], corrected, citations)
    return runtime_integer_limit(method, sources)
