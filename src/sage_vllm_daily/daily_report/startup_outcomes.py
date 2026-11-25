"""Keep directly compared deployment startup outcomes in reader prose."""

import re
from dataclasses import dataclass

from sage_vllm_daily.agents.research import _canonical_chinese_quantity
from sage_vllm_daily.editorial.measurement_provenance import OTHER_REVISION
from sage_vllm_daily.operators.search.screen_input import _table_prefix

_STARTUP = re.compile(
    r"(?:server |service |engine |application )?start[- ]?up(?: \([^|]+\))?", re.I
)
_BEFORE = re.compile(
    r"main|baseline|stock|unpatched|before(?: (?:the )?(?:fix|change|patch))?"
    r"|without (?:the |this )?(?:fix|change|patch)",
    re.I,
)
_AFTER = re.compile(
    r"this PR|patched|after(?: (?:the )?(?:fix|change|patch))?"
    r"|with (?:the |this )?(?:fix|change|patch)",
    re.I,
)
_FAILED = re.compile(
    r"\b(?:[a-z]*error|failed|fails|hangs?|crash(?:ed|es)?|oom|"
    r"illegal memory access|timed out)\b",
    re.I,
)
_READY = re.compile(
    r"^(?:OK|passes?|passed|serves|ready|starts|succeeds|application startup complete)\b", re.I
)
_NEGATED_FAILURE = re.compile(
    r"\b(?:no|without) (?:startup )?(?:errors?|failures?|crashes?)\b", re.I
)
_CONFIGURATION = re.compile(r"(?:config(?:uration)?|variant|setup)", re.I)
_AXES = {"PP": "流水(?:线)?并行", "TP": "张量并行", "PCP": "预填充上下文并行", "EP": "专家并行"}
_SOURCE_AXIS = r"(?:PCP|PP|TP|EP)\s*=?\s*\d+"
_PARALLEL_CONFIG = re.compile(rf"{_SOURCE_AXIS}(?:\s*[x×/]\s*{_SOURCE_AXIS})*", re.I)
_AXIS_VALUES = {
    name: re.compile(
        rf"(?<![A-Za-z])(?:{name}|{label}(?:度)?)\s*(?:为|=)?\s*"
        r"(\d+|[一二两三四五六七八九十]+)(?![\d.])",
        re.I,
    )
    for name, label in _AXES.items()
}
_DISPLAY_READY = re.compile(
    r"(?:正常|成功|顺利|恢复|完成|能够|可以|能|可)(?:地)?启动"
    r"|启动(?:成功|正常|通过|恢复(?:为|至|到)?(?:可用|正常))"
    r"|服务(?:恢复|成功|正常)?(?:就绪|可用)|(?:恢复|可|能)正常服务"
    r"|(?:启动失败|无法启动)(?:变为|转为|恢复到|恢复为|到|至)(?:可用|正常|通过|成功)"
    r"|启动(?:由|从)(?:失败|报错)(?:变为|转为|恢复到|恢复为|到|至)(?:可用|正常|通过|成功)"
)
_DISPLAY_NEGATION = re.compile(
    r"(?:未能|不能|无法|不可|尚未|没有|(?:未|没有)(?:验证|确认|证明))\s*$"
)
_EARLIER_TRIAL = re.compile(r"\b(?:first|early|earlier|prior)\s+(?:revision|version|build)\b", re.I)
_STARTUP_COMMAND = re.compile(
    r"(?im)^[ \t]*(?:\$[ \t]+)?(?:vllm[ \t]+serve|python(?:3)?[ \t]+-m[ \t]+vllm\.entrypoints\.openai\.api_server)\b"
)
_BOOT_FAILURE = re.compile(
    r"\b(?:fail(?:s|ed|ure)?|crash(?:es|ed)?|error)\b[^.\r\n]{0,100}\b(?:startup|initiali[sz]ation|warmup)\b"
    r"|\b(?:startup|initiali[sz]ation|warmup)\b[^.\r\n]{0,70}\b(?:fail(?:s|ed|ure)?|crash(?:es|ed)?|error)\b",
    re.I,
)
_OBSERVED_READY = re.compile(
    r"\bapplication startup complete\b|\bHTTP[/ \t0-9.]*[ \t]200\b"
    r"|\b(?:start(?:s|ed)?|launch(?:es|ed)?) (?:up )?(?:successfully|normally|without error)\b"
    r"|\bstart(?:s|ed)? and (?:serves?|served|answers?|answered|returns?|returned)\b"
    r"|\b(?:server|engine|service|application)\b[^.\r\n]{0,40}\b(?:is ready|was ready|came up|startup succeeded)\b"
    r"|\b(?:startup|initiali[sz]ation)\b\s*[:|]\s*\*{0,2}(?:OK|passed|succeeded|ready)\b",
    re.I,
)
_RECORDED_RUN = re.compile(
    r"\b(?:ran|reran|measured|recorded)\s+(?:on\b|(?:the\s+)?(?:validation|tests?|benchmarks?)\b)"
    r"|\b(?:tests?|requests?|runs?)\s+(?:all\s+)?(?:passed|completed|returned)\b"
    r"|\b(?:hardware|real[- ]weight|end[- ]to[- ]end)\b[^.\r\n]{0,85}\b(?:passed|completed|verified)\b",
    re.I,
)
_READINESS_QUESTION = re.compile(r"(?:是否|能否|能不能|可否)\s*$")


@dataclass(frozen=True)
class StartupRecovery:
    source_ref: str
    citation: dict
    configuration: str = ""
    axes: tuple[tuple[str, str], ...] = ()

    @property
    def note(self):
        scope = f"在 {self.configuration} 下" if self.configuration else "在原文所测配置下"
        return (
            f"原文同一配置的实测表显示{scope}从启动失败恢复到可用。效果栏保留这项结果与测试条件。"
        )

    def is_stated(self, effect):
        for clause in re.split(r"[。！？；;\n]+", effect):
            for ready in _DISPLAY_READY.finditer(clause):
                if _DISPLAY_NEGATION.search(clause[: ready.start()]):
                    continue
                if all(_displayed_value(clause, ready, name) == value for name, value in self.axes):
                    return True
        return False


def unconfirmed_startup_readiness(effect, catalog):
    """Distinguish a startup command and an old failure from a recorded result."""
    if not any(
        not (
            _DISPLAY_NEGATION.search(clause[: ready.start()])
            or _READINESS_QUESTION.search(clause[: ready.start()])
        )
        for clause in re.split(r"[。！？；;\n]+", effect)
        for ready in _DISPLAY_READY.finditer(clause)
    ):
        return ()
    body = [ref for ref in catalog.values() if ":body:" in ref["source_id"]]
    command = next((ref for ref in body if _STARTUP_COMMAND.search(ref["quote"])), None)
    failure = next((ref for ref in body if _BOOT_FAILURE.search(ref["quote"])), None)
    if (
        command is None
        or failure is None
        or not any(":files:" in ref["source_id"] for ref in catalog.values())
    ):
        return ()
    # A result can be reported as a service metric, a table of configurations, or a
    # log. Those sources still need semantic review. Only gate clear recipe-only cases here.
    for ref in catalog.values():
        if ":files:" in ref["source_id"]:
            continue
        quote = ref["quote"]
        if (
            _OBSERVED_READY.search(quote)
            or _RECORDED_RUN.search(quote)
            or (quote.startswith("|") and _table_prefix(quote, len(quote)))
        ):
            return ()
    return (failure, command) if failure != command else (failure,)


def _displayed_value(clause, ready, name):
    pattern = _AXIS_VALUES[name]
    matches = list(
        pattern.finditer(clause, max(0, ready.start() - 55), min(len(clause), ready.end() + 20))
    )
    if not matches:
        return None
    closest = min(
        matches,
        key=lambda match: min(abs(match.end() - ready.start()), abs(match.start() - ready.end())),
    )
    return _canonical_chinese_quantity("", closest[1])


def _failure_to_ready(before, after):
    return bool(
        _FAILED.search(before)
        and not _NEGATED_FAILURE.search(before)
        and not _READY.match(before)
        and _READY.match(after)
        and not _FAILED.search(after)
    )


def _row_recoveries(header, rows):
    outcome_columns = [index for index, label in enumerate(header) if _STARTUP.fullmatch(label)]
    if not _CONFIGURATION.fullmatch(header[0]) or len(outcome_columns) != 1:
        return
    outcome = outcome_columns[0]
    variants = {}
    for row in rows:
        config, separator, revision = row[0].rpartition(",")
        config, revision = config.strip(), revision.strip()
        if not separator or not _PARALLEL_CONFIG.fullmatch(config):
            continue
        axes = tuple(
            sorted(
                (name, match[1])
                for name, pattern in _AXIS_VALUES.items()
                for match in pattern.finditer(config)
            )
        )
        before, after = _BEFORE.fullmatch(revision), _AFTER.fullmatch(revision)
        if before or after:
            variants.setdefault(axes, []).append((bool(before), config, row[outcome]))
    for axes, matches in variants.items():
        if len(matches) != 2:
            continue
        before, after = sorted(matches, key=lambda item: not item[0])
        if before[0] and not after[0] and _failure_to_ready(before[2], after[2]):
            yield after[1], axes


def _column_recovery(header, rows):
    before = [index for index, value in enumerate(header[1:], 1) if _BEFORE.fullmatch(value)]
    after = [index for index, value in enumerate(header[1:], 1) if _AFTER.fullmatch(value)]
    startup = [row for row in rows if _STARTUP.fullmatch(row[0])]
    return len(before) == len(after) == len(startup) == 1 and _failure_to_ready(
        startup[0][before[0]],
        startup[0][after[0]],
    )


def measured_startup_recovery(catalog):
    """Find one observed fail-to-ready transition, excluding single-arm and timing tables."""
    found = []
    previous = []
    for ref, locator in catalog.items():
        quote = locator["quote"]
        source_id = locator["source_id"]
        nearby = [row["quote"] for row in previous[-2:] if row["source_id"] == source_id]
        previous = [*previous[-1:], locator]
        if (
            ":body:" not in source_id
            or not quote.startswith("|")
            or any(
                OTHER_REVISION.search(context) or _EARLIER_TRIAL.search(context)
                for context in nearby
            )
        ):
            continue
        if not (end := _table_prefix(quote, len(quote))):
            continue
        table = quote[:end].rstrip("\r\n")
        header, _, *rows = [
            [re.sub(r"[`*]", "", cell).strip() for cell in line.strip().strip("|").split("|")]
            for line in table.splitlines()
        ]
        if not rows or any(len(row) != len(header) for row in rows):
            continue
        citation = {**locator, "quote": table, "end": locator["start"] + len(table)}
        if _column_recovery(header, rows):
            found.append(StartupRecovery(ref, citation))
        found.extend(
            StartupRecovery(ref, citation, config, axes)
            for config, axes in _row_recoveries(header, rows)
        )
    return found[0] if len(found) == 1 else None
