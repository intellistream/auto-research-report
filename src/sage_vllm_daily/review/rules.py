"""Conservative lexical/arithmetic checks; no model, I/O, or card mutation.

v2 evidence_id must equal the corresponding loop EvidenceItem.item_id (T1).
v1 has no per-claim IDs: its verbatim quotes select the available items. Neither
source snapshots nor event.body silently substitute for missing loop evidence.
Arithmetic uses only explicit ordered pairs in ONE cited item, never arbitrary
combinations of numbers or the card's own unverified measurements. Unsupported
table layouts therefore require research to supply a clearer evidence excerpt.
"""

import re
import unicodedata
from dataclasses import dataclass, replace
from decimal import Decimal
from urllib.parse import urldefrag

from sage_vllm_daily.review.profile import ReportProfile
from sage_vllm_daily.schemas import EvidenceCard, EvidenceCardV2, ReviewIssue, card_paper

_VALUE = r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?"
_LATEX_MULTIPLIER = r"(?:\$[ \t]*)?\\+times(?:[ \t]*\$)?"
_ACCELERATOR_MODEL = (
    r"(?:(?:GB|[ABHLV])\d{2,3}S?|MI\d{3}[A-Za-z]{0,2}|"
    r"RTX[ \t-]*(?:PRO[ \t-]+)?\d{4}[A-Za-z]*|910[BC])"
)
_ACCELERATOR_PREFIX = (
    r"(?:(?:NVIDIA|英伟达|Huawei|华为|AMD|Intel|英特尔)[ \t]*)?(?:(?:Ascend|昇腾)[ \t]*)?"
)
_NAMED_ACCELERATOR = rf"{_ACCELERATOR_PREFIX}{_ACCELERATOR_MODEL}"
_DEVICE_SUFFIX = r"(?:显卡|加速卡|卡|设备|GPUs?|NPUs?|TPUs?|devices?|(?:graphics\s+)?cards?)"
_DEVICE_COUNT_UNIT = (
    rf"(?:(?:[张块颗枚台个x×][ \t]*)?(?:local[ \t]+)?"
    rf"{_NAMED_ACCELERATOR}(?:[ \t]*{_DEVICE_SUFFIX})?"
    rf"|(?:[张块颗枚台个][ \t]*)?(?:local[ \t]+)?{_DEVICE_SUFFIX})"
)
# Read the entire compound before its device prefix can match a count.
_DEVICE_HOUR_UNIT = (
    rf"(?:{_DEVICE_COUNT_UNIT}(?:[ \t]*[-‐‑–][ \t]*|[ \t]+)(?:hours?|hrs?|h)(?![A-Za-z])"
    rf"|(?:{_NAMED_ACCELERATOR}[ \t]*)?卡(?:小时|时(?!延|间)))"
)
_UNIT = (
    r"tokens?\s*/\s*s|toks?\s*/\s*s|requests?\s*/\s*s|req\s*/\s*s|"
    r"(?:词元|令牌|请求)\s*/\s*秒|"
    r"[kmgt]i?b\s*/\s*s|milliseconds?|microseconds?|nanoseconds?|seconds?|secs?|[numμµ]?s|毫秒|微秒|纳秒|秒钟?|"
    r"minutes?|mins?|hours?|hrs?|h|分钟|小时|钟头|"
    rf"{_DEVICE_HOUR_UNIT}|{_DEVICE_COUNT_UNIT}|[kmgt]i?b|bytes?|%|％|倍|{_LATEX_MULTIPLIER}|[x×]|qps|rps"
)
_NUMBER = re.compile(
    rf"(?<![a-zA-Z0-9_.])(?P<model>{_NAMED_ACCELERATOR})(?![a-zA-Z0-9_])"
    rf"|(?<![a-zA-Z0-9_.])(?P<value>{_VALUE})[\s\u200b\u2060]*(?P<unit>{_UNIT})(?![a-zA-Z0-9_])"
    rf"|(?<![a-zA-Z0-9_.])(?P<bare>{_VALUE})(?![a-zA-Z0-9_.])",
    re.I,
)
_TIME_RUNS = re.compile(
    rf"(?<![\w./])(?:{_VALUE}[ \t]+/[ \t]+){{2,}}{_VALUE}"
    r"[ \t]*(?P<unit>ns|us|μs|µs|ms|s|纳秒|微秒|毫秒|秒)(?![a-zA-Z0-9_])",
    re.I,
)
_BYTE_COUNTER = re.compile(r"\bkv_offload_(?:load|store)_bytes_total\b", re.I)
_ALIASES = {
    "μs": "us",
    "µs": "us",
    "微秒": "us",
    "毫秒": "ms",
    "纳秒": "ns",
    "秒": "s",
    "秒钟": "s",
    "second": "s",
    "seconds": "s",
    "sec": "s",
    "secs": "s",
    "millisecond": "ms",
    "milliseconds": "ms",
    "microsecond": "us",
    "microseconds": "us",
    "nanosecond": "ns",
    "nanoseconds": "ns",
    "minute": "min",
    "minutes": "min",
    "mins": "min",
    "分钟": "min",
    "hour": "h",
    "hours": "h",
    "hr": "h",
    "hrs": "h",
    "小时": "h",
    "钟头": "h",
    "％": "%",
    "倍": "x",
    "×": "x",
    "token/s": "tok/s",
    "tokens/s": "tok/s",
    "toks/s": "tok/s",
    "词元/秒": "tok/s",
    "令牌/秒": "tok/s",
    "request/s": "req/s",
    "requests/s": "req/s",
    "请求/秒": "req/s",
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
    "min": ("time", Decimal(60)),
    "h": ("time", Decimal(3600)),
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
    if re.fullmatch(_DEVICE_HOUR_UNIT, unit, re.I):
        return "device_hours"
    if re.fullmatch(_DEVICE_COUNT_UNIT, unit, re.I):
        return "device_count"
    unit = re.sub(r"\s+", "", unit).lower()
    if re.fullmatch(_LATEX_MULTIPLIER, unit):
        return "x"
    return _ALIASES.get(unit, unit)


def extract_numbers(text: str) -> list[ExtractedNumber]:
    """Extract decimal/scientific numbers, %, x, time, devices, rates and byte units."""
    result = []
    # Unicode minus is a sign, not punctuation to discard. Same width keeps offsets.
    for match in _NUMBER.finditer(text.replace("−", "-")):
        if match["model"]:
            continue  # RTX 4090 and Ascend 910B are identifiers, not amounts.
        literal = (match.group("value") or match.group("bare")).replace(",", "")
        value = Decimal(literal)
        result.append(
            ExtractedNumber(
                value,
                _unit_name(match.group("unit") or ""),
                text[match.start() : match.end()].strip(),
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
    # "without / with causal mask" enumerates benchmark configurations; it
    # does not deny the measurement or the hardware described in that sentence.
    text = re.sub(r"\b(?:without\s*/\s*with|with\s*/\s*without)\b", "with", text, flags=re.I)
    return bool(
        re.search(
            r"未(?:提供|给出|测量|测得|测试|验证|报告|证实|证明|知)|尚无|无(?:数据|实验|测量|收益)|"
            r"不(?:能|代表|意味着|保证|支持)|没有|待验证|待核实|未披露|未说明|"
            r"\b(?:not|never|without|unknown|unmeasured|unverified)\b|\bno\s+(?:data|measurable|measurement|evidence|benchmark|speedup)",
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
        quality_and_runtime = any(_quality_metric(part) for part in clauses) and any(
            _PAPER_RUNTIME.search(part) and not _quality_metric(part) for part in clauses
        )
        if _negated(sentence) or len(metrics) > 1 or quality_and_runtime:
            result.extend(part.strip() for part in clauses if part.strip())
            continue
        if len(clauses) > 1:
            # A later latency label cannot qualify a cache counter or a size
            # in another clause. Keep same-unit comparisons together.
            dimensions = {
                frozenset(
                    _canonical(n)[0] for n in extract_numbers(part) if n.unit not in {"", "%", "x"}
                )
                for part in clauses
            } - {frozenset()}
            if len(dimensions) > 1:
                result.extend(part.strip() for part in clauses if part.strip())
                continue
        result.append(sentence)
    return result


def _metric(text: str, profile: ReportProfile) -> str | None:
    hits = [(match.start(), match[0].lower()) for match in _BYTE_COUNTER.finditer(text)]
    for kind in ("latency", "throughput", "memory", "ttft", "tpot"):
        for alias in profile.glossary.get(kind, ()):
            for match in re.finditer(re.escape(alias), text, re.I):
                hits.append((match.start(), kind))
    hits.extend(
        (match.start(), kind)
        for kind, label in _QUALITY_LABELS.items()
        for match in label.finditer(text)
    )
    return max(hits)[1] if hits else None


def _metric_at(text: str, number: ExtractedNumber, profile: ReportProfile) -> str | None:
    # A workload rate introduced by at/在 is a condition, even when the
    # measured TPOT/TTFT occurs later in the same sentence. A rate written
    # directly as the latency value still keeps that incompatible label.
    for interval in _RATE_RANGE.finditer(text):
        if interval.start() <= number.start < interval.end() and re.search(
            r"(?:\bat|在)\s*$", text[: interval.start()], re.I
        ):
            return "throughput"
    # Removal is a separate percentage, not the success rate reported after
    # applying that removal setting.
    if number.unit == "%" and re.match(
        r"\s*(?:token\s+)?(?:removal|pruning)\b|\s*(?:词元|token)?移除",
        text[number.end :],
        re.I,
    ):
        return "removal_ratio"
    # A capacity suffix (A100-80GB or H100 80GB) describes that device,
    # even if the same sentence later discusses latency or throughput.
    identifier = re.search(
        r"\b[A-Za-z][A-Za-z0-9_]*\d[A-Za-z0-9_]*(?:-|[ \t]+)$", text[: number.start]
    )
    if (
        _canonical(number)[0] == "bytes"
        and identifier
        and (identifier[0].endswith("-") or _has_condition(identifier[0], "hardware"))
    ):
        return "memory"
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


_TABLE_BASELINE = re.compile(r"main|base|baseline|before|old", re.I)
_TABLE_PATCH = re.compile(r"after|patched|this PR|optimized|new", re.I)
_TABLE_METRIC = re.compile(r"metric|measurement|指标|测量项", re.I)
_STATISTIC_LIST = re.compile(
    r"(?<![A-Za-z])(?:mean|avg|median|p\d{1,3})(?:\s*/\s*(?:mean|avg|median|p\d{1,3}))+(?![A-Za-z])",
    re.I,
)
_CELL_DELTA = re.compile(r"\s+\([+-]?\d+(?:\.\d+)?\s*[%％]\)\s*$")
_RATE_WITH_RATIO = re.compile(
    rf"(?P<rate>{_VALUE})\s+[×x]\s*\d+(?:\.\d+)?\s*%(?:\s*/\s*\d+(?:\.\d+)?\s*%)?",
    re.I,
)
_SCALED_RATE_HEADER = re.compile(r"(?<![\w.])[KMG]\s*(?:tokens?|toks?|requests?)\s*/\s*s\b", re.I)
_HEADER_SPAN = re.compile(r"\s*\[((?:rowspan|colspan)=\d+(?:,\s*(?:rowspan|colspan)=\d+)*)\]\s*$")
_MEAN_SD = re.compile(rf"(?P<mean>{_VALUE})\s*±\s*(?P<sd>{_VALUE})")
_MEAN_SD_LABEL = re.compile(r"\bmean\s*±\s*(?:sample\s+)?(?:SD|standard deviation)\b", re.I)
_SR_LABEL = re.compile(r"(?<![A-Za-z0-9_])(?:SR|success rate)(?![A-Za-z0-9_])|成功率", re.I)
_QUALITY_LABELS = {
    "success_rate": _SR_LABEL,
    "accuracy": re.compile(
        r"(?<![A-Za-z0-9_])(?:accuracy|acc\.?)(?![A-Za-z0-9_])|准确率|正确率", re.I
    ),
    "win_rate": re.compile(r"(?<![A-Za-z0-9_])win(?:[ -]rates?)?(?![A-Za-z0-9_])|胜率", re.I),
}
_MODEL_ID = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:Llama|Qwen|DeepSeek|Mistral|Mixtral|Gemma|Phi|GLM|GPT|OPT)"
    r"[A-Za-z0-9_]*(?:[.-][A-Za-z0-9_]+)+(?![A-Za-z0-9_-]|\.[A-Za-z0-9_])"
)
_CARDINALS = dict(
    zip(
        (
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
            "thirteen",
            "fourteen",
            "fifteen",
            "sixteen",
        ),
        range(1, 17),
        strict=True,
    )
)
_CARDINAL = re.compile(r"\b(?:" + "|".join(_CARDINALS) + r")\b", re.I)
_RATE_RANGE = re.compile(
    rf"(?<![A-Za-z0-9_.])(?P<low>{_VALUE})\s*[–—-]\s*(?P<high>{_VALUE})\s*"
    r"(?P<unit>(?:requests?|reqs?|tokens?|toks?)\s*/\s*s|(?:请求|词元|令牌)\s*/\s*秒)(?![A-Za-z])",
    re.I,
)


def _quality_metric(text):
    hits = [
        (match.start(), kind)
        for kind, label in _QUALITY_LABELS.items()
        for match in label.finditer(text)
    ]
    return max(hits)[1] if hits else None


def _table_split(line, arxiv=False):
    # Native arXiv table text has no Markdown border pipes. Its first empty
    # cell is real and must not shift the grouped result columns left.
    return [c.strip() for c in (line if arxiv else line.strip().strip("|")).split("|")]


def _spanned_header(lines: list[str], start: int, *, arxiv=False) -> tuple[list[str], int] | None:
    """Expand explicit arXiv HTML header spans without guessing data-cell units."""
    if not any(_HEADER_SPAN.search(cell) for cell in lines[start].split("|")):
        return None
    grid = {}
    depth, width, row = 1, 0, 0
    while row < depth:
        if start + row >= len(lines) or "|" not in lines[start + row]:
            return None
        cells = _table_split(lines[start + row], arxiv)
        column = 0
        for cell in cells:
            span = _HEADER_SPAN.search(cell)
            label = cell[: span.start()].strip() if span else cell
            numbers = extract_numbers(label)
            if len(numbers) == 1 and numbers[0].raw == label:
                return None  # A header span must not absorb numeric data rows.
            sizes = dict(re.findall(r"(rowspan|colspan)=(\d+)", span[1])) if span else {}
            height, length = int(sizes.get("rowspan", 1)), int(sizes.get("colspan", 1))
            if not (1 <= height <= 8 and 1 <= length <= 128):
                return None
            while (row, column) in grid:
                column += 1
            if row and (column + length > width or row + height > depth):
                return None
            depth = max(depth, row + height)
            for ri in range(row, row + height):
                for ci in range(column, column + length):
                    if (ri, ci) in grid:
                        return None
                    grid[ri, ci] = label
            column += length
        if not row:
            width = column
        if any((row, ci) not in grid for ci in range(width)):
            return None
        row += 1
    # A colspan-only group row can be followed by ordinary leaf headings even
    # when no explicit rowspan=2 marker was emitted for its empty first cell.
    if arxiv and any("colspan=" in cell for cell in lines[start].split("|")):
        next_row = start + depth
        if next_row < len(lines) and "|" in lines[next_row]:
            leaves = _table_split(lines[next_row], arxiv)
            if len(leaves) == width and all(
                not _HEADER_SPAN.search(label)
                and (
                    not extract_numbers(label)
                    or re.fullmatch(r"\d+", label)
                    and re.search(r"\bbatch\b|批", grid[0, ci], re.I)
                )
                for ci, label in enumerate(leaves)
            ):
                for ci, label in enumerate(leaves):
                    grid[depth, ci] = label
                depth += 1
    return [
        " ".join(dict.fromkeys(grid[ri, ci] for ri in range(depth) if grid[ri, ci]))
        for ci in range(width)
    ], depth


def _arxiv_body_row(cells, width, spans):
    """Align only explicitly shared label cells; never repeat a measurement."""
    row = {column: label for column, (label, _) in spans.items()}
    following = {
        column: (label, remaining - 1)
        for column, (label, remaining) in spans.items()
        if remaining > 1
    }
    column = 0
    for cell in cells:
        while column in row:
            column += 1
        marker = _HEADER_SPAN.search(cell)
        label = cell[: marker.start()].strip() if marker else cell
        sizes = dict(re.findall(r"(rowspan|colspan)=(\d+)", marker[1])) if marker else {}
        height, length = int(sizes.get("rowspan", 1)), int(sizes.get("colspan", 1))
        if not (height >= 1 and length >= 1 and column + length <= width):
            return None
        numbers = extract_numbers(label)
        if height > 1 and (not label or len(numbers) == 1 and numbers[0].raw == label):
            return None
        # A merged nonmeasurement annotation (e.g. an infeasible configuration)
        # must not discard the surrounding rowspans. Numeric merged cells cannot
        # become readings for several differently typed columns.
        if length > 1 and (
            not label or _MEAN_SD.fullmatch(label) or len(numbers) == 1 and numbers[0].raw == label
        ):
            return None
        for ci in range(column, column + length):
            if ci in row:
                return None
            row[ci] = label
        if height > 1:
            for ci in range(column, column + length):
                following[ci] = (label, height - 1)
        column += length
    if set(row) != set(range(width)):
        return None
    spans.clear()
    spans.update(following)
    return [row[i] for i in range(width)]


def _sr_caption_groups(caption, group_line):
    """SR(%) applies only to explicit caption-named result groups, not all cells."""
    declaration = re.search(r"\(\s*(?:SR|success rate)\s*[%％]\s*[,，↑↓ ]*\)", caption, re.I)
    if not declaration or {
        _unit_name(m.group())
        for m in _UNIT_LABEL.finditer(caption[: declaration.start()] + caption[declaration.end() :])
    } - {"%"}:
        return ()
    groups = []
    if "colspan=" in group_line:
        for cell in _table_split(group_line, True):
            marker = _HEADER_SPAN.search(cell)
            label = (cell[: marker.start()] if marker else cell).strip()
            if label and _table_label_in(label, caption[: declaration.start()]):
                groups.append(label)
    return tuple(groups)


def _table_label_in(label, text):
    return (
        re.search(r"(?<![A-Za-z0-9_])" + re.escape(label) + r"(?![A-Za-z0-9_])", text, re.I)
        is not None
    )


def _sr_literal_reading(sentence, heading, text, *, relative_context=None):
    if _relative_quality_change(sentence if relative_context is None else relative_context):
        return False
    lines = text.splitlines()
    index = next((i for i, line in enumerate(lines) if "|" in line), None)
    groups = _sr_caption_groups("\n".join(lines[:index]), lines[index]) if index is not None else ()
    if groups:
        return any(
            _table_label_in(group, heading) and _table_label_in(group, sentence) for group in groups
        )
    return bool(_SR_LABEL.search(sentence))


def _relative_quality_change(sentence):
    if re.search(r"\b(?:speedup|relative|by)\b|增幅|降幅", sentence, re.I):
        return True
    # An absolute endpoint has an explicit to/至/达到 marker. Bare increases
    # are relative changes, not another reading of the final accuracy/SR cell.
    return bool(
        re.search(
            r"(?:提升|提高|增加|降低|下降|减少)(?!至|到|达到)|\b(?:improv\w*|increas\w*|decreas\w*|gain\w*)\b(?!\s+to\b)",
            sentence,
            re.I,
        )
    )


def _number_clause(text, number):
    """Keep a numeric reading separate from another comma-delimited metric."""
    boundaries = [m for m in re.finditer(r",(?!\d)|，|、", text)]
    start = max((m.end() for m in boundaries if m.end() <= number.start), default=0)
    end = min((m.start() for m in boundaries if m.start() >= number.end), default=len(text))
    return text[start:end]


def _quality_literal_reading(kind, sentence, heading, text, number=None):
    local = _number_clause(sentence, number) if number is not None else sentence
    if kind == "success_rate":
        # A payload reduction elsewhere does not turn an absolute success
        # rate into a relative improvement. Group labels still use the full
        # claim, so the existing grouped SR-column binding remains strict.
        return _sr_literal_reading(sentence, heading, text, relative_context=local)
    return (
        kind in _QUALITY_LABELS
        and _quality_metric(sentence) == kind
        and not _relative_quality_change(local)
    )


def _row_measurement(header, cells, profile):
    label = next(
        (
            cells[i]
            for i, heading in enumerate(header)
            if i < len(cells) and _TABLE_METRIC.fullmatch(heading.strip("`* "))
        ),
        "",
    )
    units = {_unit_name(m.group()) for m in _UNIT_LABEL.finditer(label)}
    metric = _metric(label, profile)
    if metric is None and units in ({"tok/s"}, {"req/s"}):
        metric = "throughput"
    return metric, units, _STATISTIC_LIST.search(label)


def _wall_clock_result(header, column, caption):
    if column == 0 or not re.search(r"\bwall.clock\s+in\s+ms\b", caption, re.I):
        return False
    label = header[column]
    if re.search(
        r"\b(?:model|method|descriptor|description|config\w*|sequence|tokens?|count|size|batch|speedup|ratio|vs)\b",
        label,
        re.I,
    ):
        return False
    if re.fullmatch(r"before|after|baseline|patch(?:ed)?|measurement|result", label, re.I):
        return True
    # Named algorithm columns are readings only if the caption actually names
    # them; a miscellaneous descriptor cannot acquire time units from proximity.
    return any(
        re.search(r"(?<![A-Za-z])" + re.escape(word) + r"(?![A-Za-z])", caption, re.I)
        for word in re.findall(r"[A-Za-z]{3,}", label)
    )


def _table_cells(text: str, profile: ReportProfile):
    """Literal cells with units from their own column, never a neighbouring one.

    Retain the complete row/header context for downstream semantic review. Blank
    lines in archived CRLF text are harmless; other text ends the table. No unit
    is inferred from a card. Explicit metric rows can bind their unit to the
    baseline and patch cells, including a labelled list of latency statistics.
    """
    header = None
    caption = None
    throughput_unit = None
    lines = text.replace("\r", "").splitlines()
    arxiv = any(line.startswith("HTML anchor: ") for line in lines)
    body_spans = {}
    prefix = []
    sr_groups = ()
    mean_sd = False
    skip = 0
    for index, line in enumerate(lines):
        if skip:
            skip -= 1
            continue
        group = (
            _HEADER_SPAN.search(line) if arxiv and header is not None and "|" not in line else None
        )
        if (
            group
            and group[1] == f"colspan={len(header)}"
            and not extract_numbers(line[: group.start()])
        ):
            continue
        if header is not None and "|" not in line:
            throughput_unit = None
            if line.strip():
                header = None
                body_spans.clear()
        if line.lstrip().startswith("#"):
            caption = None
            throughput_unit = None
        # Bind only an explicit rate in a bold table label such as
        # "**Prefill-only throughput** (total tokens/s; mean of 3 reps)".
        # Never inherit this hint into a later table or other metric column.
        if re.match(r"\s*\*\*[^*]+\*\*", line) and "|" not in line:
            throughput = re.match(r"\s*\*\*[^*]*\bthroughput\b[^*]*\*\*\s*\(([^)]*)\)", line, re.I)
            rates = (
                {_unit_name(m.group()) for m in _UNIT_LABEL.finditer(throughput[1])}
                & {"tok/s", "req/s"}
                if throughput
                else set()
            )
            throughput_unit = next(iter(rates)) if len(rates) == 1 else None
        declaration = re.search(
            r"\b(TTFT|TPOT|latency)\s+in\s+(seconds|milliseconds|microseconds|ms|us|s)\b",
            line,
            re.I,
        )
        if declaration:
            caption = (
                declaration[1].lower(),
                {"seconds": "s", "milliseconds": "ms", "microseconds": "us"}.get(
                    declaration[2].lower(), declaration[2].lower()
                ),
            )
        if not line.strip():
            continue
        if "|" not in line:
            header = None
            if arxiv and re.match(r"Table\s+[\w.]+(?:\s*$|:)", line):
                prefix.clear()
            prefix.append(line)
            continue
        cells = _table_split(line, arxiv)
        if all(re.fullmatch(r":?-+:?", c) for c in cells):
            continue
        if header is None:
            expanded = _spanned_header(lines, index, arxiv=arxiv)
            if expanded:
                header, count = expanded
                skip = count - 1
            else:
                header = cells
            body_spans.clear()
            sr_groups = _sr_caption_groups("\n".join(prefix), line) if arxiv else ()
            mean_sd = bool(_MEAN_SD_LABEL.search("\n".join(prefix)))
            continue
        if arxiv:
            # Full-width nonnumeric group labels are separators, not new headers
            # or data rows whose caption unit may leak into neighbouring columns.
            group = _HEADER_SPAN.search(cells[0]) if len(cells) == 1 else None
            if (
                group
                and group[1] == f"colspan={len(header)}"
                and not extract_numbers(cells[0][: group.start()])
            ):
                continue
            cells = _arxiv_body_row(cells, len(header), body_spans)
            if cells is None:
                header = None
                body_spans.clear()
                continue
        if len(cells) != len(header):
            header = None
            throughput_unit = None
            continue
        row = []
        byte_counter = _BYTE_COUNTER.fullmatch(cells[0].strip("`* "))
        row_metric, row_units, statistics = _row_measurement(header, cells, profile)
        # An importtime table can declare its shared unit in the row-label
        # header. Only recognize its slash-separated lists of repeat runs.
        import_table = bool(
            re.search(r"\bimport(?:\s+|-)time\b|\bimporttime\b|导入时间", header[0], re.I)
        )
        for column, cell in enumerate(cells):
            cell = cell.strip("*")
            units = {_unit_name(m.group()) for m in _UNIT_LABEL.finditer(header[column])}
            cell_metric = _metric(header[column], profile)
            if units == {"%"} and (quality := _quality_metric(header[column])):
                cell_metric = quality
            if not units and _wall_clock_result(header, column, "\n".join(prefix)):
                units, cell_metric = {"ms"}, "latency"
            if (
                not units
                and cell_metric is None
                and not re.search(
                    r"\b(?:decode|count|size|time|memory|tokens?|requests?)\b", header[column], re.I
                )
                and any(_table_label_in(group, header[column]) for group in sr_groups)
            ):
                units, cell_metric = {"%"}, "success_rate"
            role = header[column].strip("`* ")
            comparison = bool(_TABLE_BASELINE.fullmatch(role) or _TABLE_PATCH.fullmatch(role))
            labelled_row = comparison and row_metric is not None and len(row_units) == 1
            if labelled_row:
                if units and units != row_units:
                    continue
                units = row_units
                cell_metric = row_metric
                cell = _CELL_DELTA.sub("", cell)
            if byte_counter and column:
                cell_metric = byte_counter[0].lower()
                if not units and cell.strip() == "0":
                    units = {"b"}
            if import_table and column and not units:
                units = {
                    unit
                    for match in _UNIT_LABEL.finditer(header[0])
                    if (unit := _unit_name(match.group())) in {"ns", "us", "ms", "s"}
                }
            if (
                not units
                and caption
                and re.fullmatch(r"median|p\d+(?:\.\d+)?", header[column], re.I)
            ):
                cell_metric, caption_unit = caption
                units = {caption_unit}
            if (
                not units
                and throughput_unit
                and re.fullmatch(r"main|this pr|before|after|baseline", header[column], re.I)
            ):
                cell_metric, units = "throughput", {throughput_unit}
            # Some original HTML result tables print a through­put reading and
            # its relative comparison in one cell. Only the former follows the
            # explicit rate unit in the header. A scaled header (K tokens/s)
            # cannot supply the unscaled rate unit to a bare data cell.
            rate_column = units in ({"tok/s"}, {"req/s"})
            if rate_column and _SCALED_RATE_HEADER.search(header[column]):
                units = set()
                rate_column = False
            if rate_column and (rate := _RATE_WITH_RATIO.fullmatch(cell)):
                cell = rate["rate"]
            if mean_sd and len(units) == 1 and (statistic := _MEAN_SD.fullmatch(cell)):
                if Decimal(statistic["sd"].replace(",", "")) < 0:
                    continue
                # The dispersion is not another mean/throughput/latency reading.
                cell = statistic["mean"]
            values = (
                [part.strip() for part in cell.split("/")]
                if (import_table and column)
                or (labelled_row and statistics)
                or (rate_column and re.fullmatch(rf"{_VALUE}(?:\s*/\s*{_VALUE})+", cell))
                else [cell.strip()]
            )
            if labelled_row and statistics and len(values) != statistics[0].count("/") + 1:
                continue
            parsed = [extract_numbers(value) for value in values]
            if any(
                len(numbers) != 1 or numbers[0].raw != value
                for numbers, value in zip(parsed, values)
            ):
                continue
            for (number,) in parsed:
                if not number.unit:
                    if len(units) != 1:
                        continue
                    number = replace(number, unit=next(iter(units)))
                elif units and units != {number.unit}:
                    continue
                row.append((header[column], number, cell_metric))
        yield row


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
            if _canonical(before)[0] != _canonical(after)[0] or before.unit in {
                "%",
                "x",
                "device_count",
                "device_hours",
            }:
                continue
            if not before.unit and _metric(prefix, profile) is None:
                continue
            pairs.append(
                _Pair(before, after, _metric(prefix, profile) or _metric(sentence, profile))
            )
    for row in _table_cells(text, profile):
        before = [
            (n, m)
            for h, n, m in row
            if _TABLE_BASELINE.fullmatch(h.strip("`* "))
            or re.search(r"\bbefore\b|\bbaseline\b", h, re.I)
        ]
        after = [
            (n, m)
            for h, n, m in row
            if _TABLE_PATCH.fullmatch(h.strip("`* "))
            or re.search(r"\bafter\b|\bpatched\b", h, re.I)
        ]
        if len(before) == len(after) == 1:
            b, bm = before[0]
            a, am = after[0]
            if (
                b.unit not in {"%", "x", "device_count"}
                and _canonical(b)[0] == _canonical(a)[0]
                and _compatible(bm, am)
            ):
                pairs.append(_Pair(b, a, bm or am))
    return pairs


def _context_numbers(text: str, profile: ReportProfile) -> list[ExtractedNumber]:
    """Inherit units from an explicit comparison or a list of timing repeats."""
    inferred = {
        number.start: number.unit
        for pair in _pairs(text, profile)
        for number in (pair.before, pair.after)
    }
    for runs in _TIME_RUNS.finditer(text):
        unit = _unit_name(runs["unit"])
        inferred.update(
            (runs.start() + number.start, unit) for number in extract_numbers(runs.group())
        )
    numbers = [
        replace(number, unit=inferred.get(number.start, "")) if not number.unit else number
        for number in extract_numbers(text)
    ]
    for interval in _RATE_RANGE.finditer(text):
        unit = _unit_name(interval["unit"])
        endpoints = []
        for name in ("low", "high"):
            number = extract_numbers(interval[name])[0]
            end = interval.end() if name == "high" else interval.end(name)
            endpoints.append(
                replace(
                    number,
                    unit=unit,
                    raw=text[interval.start(name) : end],
                    start=interval.start(name),
                    end=end,
                )
            )
        numbers = [
            n for n in numbers if n.end <= interval.start() or n.start >= interval.end()
        ] + endpoints
    return sorted(numbers, key=lambda n: n.start)


def _quantity_object(text, number):
    suffix = text[number.end :]
    if re.match(
        r"\s+(?:(?:visible|compute-enabled|computing|compute)\s+)*satellites?\b", suffix, re.I
    ) or re.match(r"\s*(?:颗|个)?(?:可见|计算|启用计算的)*卫星", suffix):
        return "satellite"
    return None


def _source_context_numbers(text, profile):
    masked = list(text)
    for identifier in _MODEL_ID.finditer(text):
        masked[identifier.start() : identifier.end()] = " " * (
            identifier.end() - identifier.start()
        )
    result = _context_numbers("".join(masked), profile)
    for word in _CARDINAL.finditer(text):
        number = ExtractedNumber(
            Decimal(_CARDINALS[word[0].lower()]), "", word[0], word.start(), word.end(), 0
        )
        if _quantity_object(text, number) is not None:
            result.append(number)
    return sorted(result, key=lambda n: n.start)


def _literal_quantity_equal(number, sentence, found, source):
    requested = _quantity_object(sentence, number)
    observed = _quantity_object(source, found)
    if requested is not None and requested != observed:
        return False
    if found.raw.lower() in _CARDINALS and (requested is None or requested != observed):
        return False
    return _equal(number, found)


def _compatible(left: str | None, right: str | None) -> bool:
    return left is None or right is None or left == right


def _pair_supports(number, metric, direction, pair):
    before, after = _canonical(pair.before)[1], _canonical(pair.after)[1]
    if not before:
        return False
    if number.unit == "%":
        change = (after - before) / before * 100
        expected = -change if direction < 0 else change if direction > 0 else abs(change)
    elif metric in {"latency", "ttft", "tpot", "memory"} or direction < 0:
        if not after:
            return False
        expected = before / after
    else:
        expected = after / before
    return _rounded(expected, number)


def _number_supported(
    number: ExtractedNumber, sentence: str, texts: list[str], profile: ReportProfile
) -> bool:
    identifier = next(
        (
            m[0]
            for m in _MODEL_ID.finditer(sentence)
            if m.start() <= number.start and number.end <= m.end()
        ),
        None,
    )
    if identifier is not None:
        return any(identifier == m[0] for text in texts for m in _MODEL_ID.finditer(text))
    metric = _metric_at(sentence, number, profile)
    direction = _direction(_number_clause(sentence, number), metric)
    for text in texts:
        if number.unit not in {"", "x"} and any(
            _equal(number, cell)
            and _compatible(metric, cell_metric)
            and (
                number.unit != "%"
                or _quality_literal_reading(cell_metric, sentence, heading, text, number)
            )
            for row in _table_cells(text, profile)
            for heading, cell, cell_metric in row
        ):
            return True
        for source_sentence in _assertions(text, profile):
            if _negated(source_sentence):
                continue
            for found in _source_context_numbers(source_sentence, profile):
                source_metric = _metric_at(source_sentence, found, profile)
                if not _literal_quantity_equal(number, sentence, found, source_sentence) or not (
                    _compatible(metric, source_metric)
                ):
                    continue
                if (
                    number.unit == "%"
                    and metric in _QUALITY_LABELS
                    and source_metric is None
                    and not _QUALITY_LABELS[metric].search(text)
                ):
                    continue
                if metric == "removal_ratio" and source_metric != metric:
                    continue
                source_direction = _direction(_number_clause(source_sentence, found), metric)
                if (
                    number.unit in {"%", "x"}
                    and direction
                    and source_direction
                    and direction != source_direction
                ):
                    continue
                if (
                    number.unit == "%"
                    and (metric in _QUALITY_LABELS or source_metric in _QUALITY_LABELS)
                    and not _quality_literal_reading(
                        source_metric or metric, sentence, "", source_sentence, number
                    )
                ):
                    continue
                return True
        if number.unit not in {"%", "x"}:
            continue
        for pair in _pairs(text, profile):
            if not _compatible(metric, pair.metric):
                continue
            if _pair_supports(number, metric, direction, pair):
                return True
    return False


_LOW_LEVEL = re.compile(
    r"microbenchmark|micro-benchmark|kernel|operator.level|算子|内核|微基准", re.I
)
_HIGH_LEVEL = re.compile(
    r"end.to.end|端到端|服务吞吐|(?:serv(?:ing|ice)|request) throughput|(?<![a-z])(?:ttft|tpot)(?![a-z])|首字时延",
    re.I,
)
_SERVICE_BENCHMARK = re.compile(
    r"\bvllm\s+bench\s+serve\b|\baiperf\s+profile\b|"
    r"\b(?:e2e|end.to.end|serving|service)\s+benchmark\b",
    re.I,
)
_MICRO_HEADING = re.compile(
    r"(?im)^\s*(?:#{1,6}\s+|\*\*)[^\r\n]*(?:micro.?benchmark|kernel.benchmark|算子|微基准)"
)
_COMPONENT_BENCHMARK = re.compile(
    r"\bmicro[- ]?benchmark\b|operator.level|微基准|算子级(?:测试|对照|测量)", re.I
)
_COMPONENT_INPUT = re.compile(
    r"\b(?:hidden(?:[ _-]size)?|(?:input|tensor|matrix) shape|matrix dimensions|"
    r"elements|vector length|head[ _-]dim(?:ension)?)\s*(?:[:=]|\d)|张量形状|隐藏维度|"
    r"\{[^{}\n]*(?:shape|seqlen|nheads|hdim|head_dim)[^{}\n]*\}\s*=\s*\{[^{}\n]*\d",
    re.I,
)
_MARKDOWN_TABLE = re.compile(r"(?:^[^\n]*\|[^\n]*\n?)+", re.M)
_ASCEND = re.compile(r"ascend|(?<![a-z])npu(?![a-z])|昇腾|升腾|(?<!\d)910[abc]?(?!\d)", re.I)
_CONDITIONS = {
    "hardware": r"hardware|硬件|cpu|gpu|npu|ascend|昇腾|accelerator|a100|h100|h200|b200|910|v100|a6000",
    # A disclosed model needs an identifier ("--model X", "model: X", org/name or a
    # known family), not just the word: "so model outputs are unaffected" names none.
    "model": (
        r"--model\b|\bmodel\s*(?:name)?\s*[:=：]|模型\s*(?:名称)?\s*[:=：为是]"
        r"|\b[\w.-]+/[\w.-]*(?:llama|qwen|deepseek|mistral|gemma|phi|glm|opt|gpt|mixtral|yi)[\w.-]*"
        r"|llama|qwen|deepseek|mistral|mixtral|gemma|\bglm-?\d|\bopt-\d|gpt-?oss"
        # A value in a condition list, e.g. "synthetic model; FP16".
        r"|\b(?!(?:the|a|an|this|that|so|our|its|each|every|no)\b)\w+\s+model\s*(?:[;；]|$)"
    ),
    "workload": r"workload|负载|batch|并发|concurrency|sequence|prompt|input.length|output.length|elements|tokens|shape|bs\s*=",
    "baseline": (
        r"baseline|基线|before|旧版本|原始|对照|相比|compared (?:with|to)"
        r"|默认[（(][^）)]+[）)]\s*(?:时|下)"
    ),
}
_PAPER_QUALITY = re.compile(
    r"准确率|正确率|困惑度|音质|重建质量|验证损失|accuracy|perplexity|validation loss|"
    r"\bfad(?:clap)?\b|\bvisqol\b|\bsi-sdr\b|胜率|(?<![A-Za-z])win(?:[ -]rates?)?(?![A-Za-z])",
    re.I,
)
_PAPER_RUNTIME = re.compile(
    r"吞吐|时延|延迟|加速|提速|速度|耗时|每秒|显存|运行时间|"
    r"latency|throughput|speed|runtime|memory|tokens/s",
    re.I,
)


def _paper_runtime_asserted(text, profile):
    for clause in _assertions(text, profile):
        if _negated(clause) or re.search(
            r"\bno\b[^.;]*(?:measur|claim)|\bnot\s+(?:measured|claimed)\b", clause, re.I
        ):
            continue
        physical_text = _MODEL_ID.sub(lambda match: " " * len(match[0]), clause)
        physical = any(
            _canonical(number)[0] in {"time", "bytes", "tok/s", "req/s", "bandwidth"}
            for number in extract_numbers(physical_text)
        ) or re.search(r"\b\d+(?:\.\d+)?\s*bytes?\s*/\s*s\b", physical_text, re.I)
        if physical:
            return True
        if re.search(
            r"未(?:披露|报告|提供|测量|测试)|\b(?:undisclosed|unreported|unmeasured)\b",
            clause,
            re.I,
        ):
            continue
        if _PAPER_RUNTIME.search(clause):
            return True
    return False


def _quality_direction_conflict(sentence, metric, profile):
    if metric not in _QUALITY_LABELS:
        return False
    direction = _direction(sentence, metric)
    numbers = extract_numbers(sentence)
    for before, after in zip(numbers, numbers[1:]):
        if before.unit not in {"", "%"} or after.unit != "%":
            continue
        bridge = sentence[before.end : after.start]
        if (
            re.search(r"至|到|→|\bto\b", bridge, re.I)
            and direction * (after.value - before.value) < 0
        ):
            return True
    return False


_PAPER_WORKLOAD = re.compile(
    r"数据集|评测集|评估集|评价集|基准测试集|词元|样本|推理步|\bdatasets?\b|\binference steps?\b",
    re.I,
)
_TESTED_ARCHITECTURES = re.compile(
    r"\b(?:untrained |pretrained )?models? with (?P<models>[A-Za-z][A-Za-z0-9+.-]*"
    r"(?:/[A-Za-z][A-Za-z0-9+.-]*)?) architecture",
    re.I,
)


def _has_condition(text: str, name: str) -> bool:
    if name == "hardware" and any(
        re.search(r"\b\d+\s*[x×]\s*[A-Za-z][\w.-]*\d[\w.-]*\b", s) and not _negated(s)
        for s in _sentences(text)
    ):
        return True
    if name == "baseline" and any(
        re.search(r"\b(?:vs\.?|versus)\s+(?:the\s+)?(?:faster\s+)?stock\b|\bbase\s*\|", s, re.I)
        and not _negated(s)
        for s in _sentences(text)
    ):
        return True
    if name == "model":
        # Generic checkpoint identifiers inside an explicit experimental/model
        # context. Do not grow a brand list or treat a source-code path as a model.
        for sentence in _sentences(text):
            if (
                re.search(r"\b(?:model-level|checkpoint)\b", sentence, re.I)
                and re.search(r"`[\w.-]+/[\w.-]+`", sentence)
                and not _negated(sentence)
            ):
                return True
    # Restrict negation to the condition clause (not an unrelated limitation).
    return any(
        re.search(_CONDITIONS[name], clause, re.I)
        and not _negated(clause)
        and not condition_is_undisclosed(clause, name)
        for sentence in _sentences(text)
        for clause in re.split(r",(?!\d)|，", sentence)
    )


_CONDITION_NAMES = {
    "hardware": r"\bhardware\b|硬件(?:型号)?|设备型号|加速器型号",
    "model": r"\bmodel\b|模型(?:名称)?",
    "workload": r"\bworkload\b|负载|批大小|批量大小|序列长度|并发数",
    "baseline": r"\bbaseline\b|基线|对照(?:版本)?",
}


def condition_names(text: str) -> set[str]:
    """Explicit condition names, without treating a model/device value as a name."""
    text = unicodedata.normalize("NFKC", text)
    return {name for name, pattern in _CONDITION_NAMES.items() if re.search(pattern, text, re.I)}


def condition_is_undisclosed(text: str, name: str) -> bool:
    """Recognize a condition-specific disclosure gap, not a generic caveat.

    Only adjacent name/absence predicates within one clause qualify. In
    particular 'model stated, hardware not stated' does not waive model.
    """
    if name not in _CONDITION_NAMES:
        return False
    text = unicodedata.normalize("NFKC", text)
    alias = _CONDITION_NAMES[name]
    absent = (
        r"(?:未|没有|未曾)(?:明确)?(?:说明|给出|提供|披露|报告|提及)|"
        r"(?:not\s+(?:stated|specified|provided|reported|disclosed|mentioned)|"
        r"unspecified|undisclosed|unreported)\b"
    )
    patterns = (
        rf"(?:{absent})\s*(?:该|其|具体|实验的|the\s+)?\s*(?:{alias})",
        rf"(?:{alias})\s*(?:条件|信息|型号|名称|configuration|details)?\s*[:：]?\s*"
        rf"(?:(?:is|was|were|are|has been)\s+)?(?:{absent})",
    )
    for clause in re.split(r"[,，;；。.!?\n]|\bbut\b|但是|但", text, flags=re.I):
        if re.search(
            r"并非|不是|并不|不能说|并未(?:说明|表示).*(?:未|没有)|\bnot\s+(?:true|that)\b",
            clause,
            re.I,
        ):
            continue
        if any(re.search(pattern, clause, re.I) for pattern in patterns):
            return True
    return False


def _has_complete_sources(card: EvidenceCard | EvidenceCardV2) -> bool:
    """Require verifiable coverage, never infer completeness from source_type.

    v1: an unabridged pr_body exactly equal to event.body at the event URL.
    v2: every non-metadata snapshot must be covered by a full_text snapshot
    at the same URL (fragment ignored), containing that snapshot verbatim.
    Bare arxiv_section/pr_body items have no completeness flag and do not
    qualify by themselves; a section may itself be a selected excerpt.
    """
    if isinstance(card, EvidenceCard):
        body = getattr(card.event, "body", None)
        if body is None:
            # An arXiv abstract or selected HTML section is not the complete paper.
            return False
        return any(
            item.source_type == "pr_body"
            and item.text == body
            and urldefrag(item.locator)[0] == urldefrag(str(card.event.url))[0]
            for item in card.evidence_items
        )
    sources = [s for s in card.sources if s.kind != "metadata"]
    complete = [s for s in sources if s.scope == "full_text"]
    return bool(sources) and all(
        any(
            urldefrag(str(source.url))[0] == urldefrag(str(full.url))[0]
            and source.content in full.content
            for full in complete
        )
        for source in sources
    )


def condition_absence_confirmed(card: EvidenceCard | EvidenceCardV2, name: str) -> bool:
    """All attached evidence is checked, plus complete snapshots as a safeguard."""
    if name not in _CONDITIONS or any(
        _has_condition(item.text, name) for item in card.evidence_items
    ):
        return False
    if isinstance(card, EvidenceCardV2) and any(
        _has_condition(source.content, name)
        for source in card.sources
        if source.scope == "full_text" and source.kind != "metadata"
    ):
        return False
    # An unsuccessful search (or a regex miss in a full body) cannot prove absence.
    # Only an explicit source statement supports this factual limitation.
    return any(
        not item.truncated and condition_is_undisclosed(item.text, name)
        for item in card.evidence_items
    )


def _has_data(text: str, profile: ReportProfile, metric: str | None = None) -> bool:
    return (
        any(
            not _negated(s)
            and any(
                n.unit and _compatible(metric, _metric_at(s, n, profile))
                for n in extract_numbers(s)
            )
            for s in _assertions(text, profile)
        )
        or any(_compatible(metric, pair.metric) for pair in _pairs(text, profile))
        or any(
            _compatible(metric, cell_metric)
            for row in _table_cells(text, profile)
            for _, _, cell_metric in row
        )
    )


def _service_table_has_data(text, profile, metric):
    for match in _MARKDOWN_TABLE.finditer(text):
        context = text[max(0, match.start() - 1600) : match.start()]
        bench = next(reversed(list(_SERVICE_BENCHMARK.finditer(context))), None)
        if not bench or _MICRO_HEADING.search(context[bench.end() :]):
            continue
        if any(
            label is not None and _compatible(metric, label)
            for row in _table_cells(match.group(), profile)
            for _, _, label in row
        ):
            return True
    return False


def _low_level_evidence(text: str, profile: ReportProfile) -> bool:
    """A kernel launch in a mechanism is not the scope of the experiment."""
    return any(
        not _negated(sentence)
        and _LOW_LEVEL.search(sentence)
        and (
            re.search(r"micro.?benchmark|operator.level|微基准|算子级", sentence, re.I)
            or _has_data(sentence, profile)
            or re.search(r"benchmark|测量", sentence, re.I)
        )
        for sentence in _assertions(text, profile)
    )


def _standalone_component_benchmark(claim, texts, profile):
    """A source with operator inputs can define a test without naming a model."""
    if not _COMPONENT_BENCHMARK.search(claim) or any(
        _HIGH_LEVEL.search(sentence) and not _negated(sentence)
        for sentence in _assertions(claim, profile)
    ):
        return False
    return any(
        (
            _COMPONENT_BENCHMARK.search(setup)
            or re.search(r"\b(?:benchmark(?:ing|s)?|measur\w*|runtime|ablat\w*)\b", setup, re.I)
            and _has_data(setup, profile)
        )
        and _COMPONENT_INPUT.search(setup)
        and not _SERVICE_BENCHMARK.search(setup)
        for text in texts
        for section in re.split(r"(?m)^#{1,6}[ \t]+", text)
        if not _has_condition(section, "model")
        for setup in re.split(r"\r?\n[ \t]*\r?\n", section)
    )


def _denies_scope(text: str, metric: str | None, profile: ReportProfile) -> bool:
    return any(
        _HIGH_LEVEL.search(sentence)
        and _negated(sentence)
        and re.search(
            r"\b(?:run|measured|measurement|tested|test|benchmark|evaluated)\b|测量|测试|验证|实验",
            sentence,
            re.I,
        )
        and _compatible(metric, _metric(sentence, profile))
        for sentence in _assertions(text, profile)
    )


_UNIT_LABEL = re.compile(rf"(?<![\w])({_UNIT})(?![\w])", re.I)


def _table_number_supported(number, metric, excerpts, profile) -> bool:
    """Match a literal cell; never derive ratios or borrow another source's unit.

    Selected excerpts can omit headers. In that case the measurement's declared
    unit is accepted for bare cells, subject to metric compatibility. Explicit
    units in the cell, its row/column header or metric context take precedence.
    This does not turn unlabelled table cells into ordered arithmetic pairs.
    """
    if number.unit in {"", "%", "x"} or not _unit_matches(metric, number.unit):
        return False
    # A quote of whole table rows ("| main | 1,703 / 1,698 |") is checked cell by
    # cell: each numeric-only cell is matched exactly like a single-cell quote,
    # with the same column-header unit rules. Label cells are never numbers.
    cells = []
    for quote, context in excerpts:
        cells.append((quote, context))
        if "|" in quote:
            cells.extend(
                (cell.strip(), context)
                for line in quote.splitlines()
                for cell in line.split("|")
                if cell.strip() and cell.strip() != quote.strip()
            )
    for quote, context in cells:
        # Only numeric excerpts qualify for declaration-based unit inheritance.
        if re.sub(_NUMBER, "", quote).strip(" \t\r\n|/,;→-()[]"):
            continue
        for found in extract_numbers(quote):
            if found.unit:
                continue
            units = set()
            incompatible_row = False
            for line in context.splitlines():
                # Inline units and headers elsewhere for a different metric do
                # not supply units to this cell (e.g. kernel us vs token/s).
                if quote in line or (metric and _metric(line, profile) == metric):
                    units.update(_unit_name(m.group()) for m in _UNIT_LABEL.finditer(line))
            lines = context.splitlines()
            for index, line in enumerate(lines):
                if quote not in line:
                    continue
                # Markdown tables: use this cell's column, not every header unit.
                if "|" in line:
                    column = next(
                        (
                            i
                            for i, cell in enumerate(line.split("|"))
                            if quote.strip() == cell.strip()
                        ),
                        None,
                    )
                    if column is not None:
                        units.clear()
                        for header in reversed(lines[:index]):
                            if "|" not in header:
                                break
                            cells = header.split("|")
                            if column < len(cells):
                                role = cells[column].strip("`* ")
                                labels = {
                                    _unit_name(m.group())
                                    for m in _UNIT_LABEL.finditer(cells[column])
                                }
                                if _TABLE_BASELINE.fullmatch(role) or _TABLE_PATCH.fullmatch(role):
                                    row_metric, row_units, _ = _row_measurement(
                                        cells, line.split("|"), profile
                                    )
                                    if row_metric is not None:
                                        incompatible_row |= not _compatible(metric, row_metric)
                                        labels.update(row_units)
                                if labels:
                                    units.update(labels)
                                    break
                if index and not units:
                    previous = lines[index - 1]
                    if not extract_numbers(previous) and _compatible(
                        metric, _metric(previous, profile)
                    ):
                        units.update(_unit_name(m.group()) for m in _UNIT_LABEL.finditer(previous))
            # Conflicting/ambiguous headers must not be resolved using the card.
            if incompatible_row or len(units) > 1:
                continue
            unit = next(iter(units), number.unit)
            if _equal(number, replace(found, unit=unit)):
                return True
    return False


def _unit_matches(metric: str | None, unit: str) -> bool:
    if unit in {"", "%", "x"}:
        return True
    dimension = _SCALES.get(unit, (unit, None))[0]
    expected = {"latency": "time", "ttft": "time", "tpot": "time", "memory": "bytes"}.get(metric)
    if metric and _BYTE_COUNTER.fullmatch(metric):
        expected = "bytes"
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


_PERF_METRIC = re.compile(
    r"\b(?:latency|throughput|ttft|tpot|tps|qps|rps|bandwidth|speedup|speed.up|"
    r"memory|vram|timed|timings?|runtime|duration)\b|吞吐|时延|延迟|显存|内存|带宽|加速|性能",
    re.I,
)
_NON_RUNTIME = re.compile(
    r"\b(?:ci|pytest|lint|coverage|accuracy|correctness|unit.tests?|build|workflow)\b|"
    r"正确性|准确率|覆盖率|单元测试|构建|流水线",
    re.I,
)
_PERF_CONCLUSION = re.compile(
    r"\bspeed.?up\b|\blatency\s+(?:reduced|decreased)\b|提升|降低|加速", re.I
)


def performance_signal(text: str) -> str | None:
    """Return a bounded source excerpt, never infer performance from 'perf' alone.

    Sentence-local signals and contiguous result tables prevent a CI timing or
    an unrelated PR/version number from qualifying a nearby performance heading.
    This intentionally leaves qualitative optimization claims to the LLM layer.
    """
    lines = text.splitlines()
    for line in lines:
        for sentence in re.split(r"[。!?；;]|(?<!\d)\.(?=\s)", line):
            if not _PERF_METRIC.search(sentence):
                continue
            if _NON_RUNTIME.search(sentence):
                continue
            numbers = extract_numbers(sentence.rstrip("."))
            if any(n.unit for n in numbers) or (numbers and _PERF_CONCLUSION.search(sentence)):
                return sentence.strip()[:240]
    # Markdown tables put the metric/unit in the header and numbers in rows.
    for match in _MARKDOWN_TABLE.finditer(text):
        table = match.group()
        rows = table.strip().splitlines()
        # Tables sometimes name only 'main' / 'This PR'; the immediately
        # preceding timing description then supplies their metric and units.
        prefix = re.split(r"\n\s*\n", text[: match.start()].strip())[-1][-600:]
        heading = prefix + " " + rows[0]
        benchmark = re.search(r"\bbenchmark\b|基准", heading, re.I) and re.search(
            rf"(?<!\w)(?:{_UNIT})(?!\w)", rows[0], re.I
        )
        if len(rows) < 2 or not (_PERF_METRIC.search(heading) or benchmark):
            continue
        if _NON_RUNTIME.search(heading + table):
            continue
        if any(extract_numbers(row) for row in rows[1:]):
            return (heading + " " + " ".join(rows[1:]))[:240]
    return None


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
    relevant = card.analysis.relevant if legacy else card.relevant
    if not items:
        add(
            "relevance",
            "缺少首轮证据，应先补查原始材料再分析相关性",
            "evidence_gap",
            target="search",
            search_hint="pr_body 正文：补查机制和实验；论文先核对元数据",
        )
    if not relevant:
        for text in items.values():
            signal = performance_signal(text)
            if signal:
                add("relevance", f"证据含性能测量：{signal}", "unsupported")
        # A failed full reanalysis cannot disappear if the next LLM changes its
        # mind. Keep the unresolved decision blocking until a real repair occurs.
        for verdict in card.review_history:
            for issue in verdict.issues:
                note = card.revision_notes.get(issue.issue_id)
                if issue.field == "relevance" and note and note.status == "cannot_fix":
                    add("relevance", issue.claim, "unsupported")
        return list(issues.values())
    assignment = card.report_section
    if assignment is None and profile.required_report_taxonomy is not None:
        add("report_section", "缺少固定一级栏目分类", "format")
    elif assignment is not None and (
        assignment.section_id is None or not assignment.evidence_item_ids
    ):
        add("report_section", "栏目未确定或缺少定位依据；先核对现有材料", "format")
    if (
        assignment is not None
        and profile.required_report_taxonomy is not None
        and assignment.taxonomy_version != profile.required_report_taxonomy
    ):
        add("report_section", "一级分类协议与审查要求不匹配", "format")
    spans = {} if legacy else {span.evidence_id: span for span in card.evidence}
    sources = {} if legacy else {source.source_id: source for source in card.sources}
    invalid_ids = set()
    if legacy:
        analysis = card.analysis
        selected = [
            key
            for key, text in items.items()
            if any(q and q in text for q in analysis.evidence_quotes)
        ]
        diff_ids = {item.item_id for item in card.evidence_items if item.source_type == "diff"}
        performance_ids = [item_id for item_id in selected if item_id not in diff_ids]
        if analysis.performance_summary and selected and not performance_ids:
            add(
                "performance",
                analysis.performance_summary,
                "overclaim",
                "major",
                "research",
            )
        quotes = [(quote, selected) for quote in analysis.evidence_quotes]
        claims = [
            ("problem", analysis.problem, selected),
            ("mechanism", analysis.mechanism, selected),
            ("performance", analysis.performance_summary or "", performance_ids),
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
            invalid_ids.update(ids)

    for key, span in spans.items():
        source = sources.get(span.source_id)
        if source is None or span.quote not in source.content:
            invalid_ids.add(key)
            add("format", f"引用不属于声明的 source {span.source_id}：{span.quote}", "unsupported")

    def texts_for(ids):
        texts = [items[key] for key in ids if key in items and key not in invalid_ids]
        if legacy:
            # HTML sections flatten embedded tables. Recover only the layout
            # whose COMPLETE header and data already occur in a cited section
            # from the same document. No uncited caption or value is imported.
            sections = [
                item
                for item in card.evidence_items
                if item.item_id in ids
                and item.item_id not in invalid_ids
                and item.source_type == "arxiv_section"
            ]
            for item in card.evidence_items:
                if item.source_type != "arxiv_table" or item.item_id in invalid_ids:
                    continue
                rows = [line for line in item.text.splitlines() if "|" in line]
                if len(rows) < 2:
                    continue
                flat = " ".join(
                    " ".join(
                        _HEADER_SPAN.sub("", cell).strip()
                        for cell in line.strip().strip("|").split("|")
                    )
                    for line in rows
                )
                flat = " ".join(flat.split())
                if flat and any(
                    urldefrag(section.locator)[0] == urldefrag(item.locator)[0]
                    and flat in " ".join(section.text.split())
                    for section in sections
                ):
                    texts.append("\n".join(rows))
        return texts

    def valid_citations(ids):
        if not ids or any(key not in items or key in invalid_ids for key in ids):
            return False
        if legacy:
            return True
        # Dates/status metadata cannot substantiate problem/mechanism/performance.
        # The source kind comes from the span, not the loop adapter's item type.
        return all(key in spans for key in ids) and any(
            sources[spans[key].source_id].kind != "metadata" for key in ids
        )

    def excerpts_for(ids):
        return [
            (spans[key].quote, sources[spans[key].source_id].content)
            for key in ids
            if key in spans
            and key in items
            and key not in invalid_ids
            and sources[spans[key].source_id].kind != "metadata"
        ]

    def check_conditions(
        label, texts, conditions=None, written="", measurement_level=None, limitations=()
    ):
        # A source-bound Python import timing executes an import, so it has a
        # command workload rather than an inference workload or model.
        import_time = (
            legacy
            and level == "microbenchmark"
            and re.search(r"导入时间|import(?:\s+|-)time|import latency|importtime", label, re.I)
            and not any(
                _HIGH_LEVEL.search(part) and not _negated(part)
                for part in _assertions(label, profile)
            )
        )
        import_commands = (
            [
                match[1]
                for text in texts
                for match in re.finditer(
                    r"""-X\s+importtime\s+-c\s+["']import\s+([\w.]+)["']""", text, re.I
                )
            ]
            if import_time
            else []
        )
        paper = card_paper(card) is not None
        quality_only = (
            paper and _PAPER_QUALITY.search(label) and not _paper_runtime_asserted(label, profile)
        )
        quality_models = {
            model
            for item in card.evidence_items
            if quality_only
            and item.source_type == "arxiv_table"
            and _PAPER_QUALITY.search(item.text)
            for line in item.text.splitlines()
            if "|" in line
            and (model := line.split("|", 1)[0].strip())
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]+", model)
            and model.casefold()
            not in {"model", "method", "name", "algorithm", "codec", "baseline"}
        }
        tested_architectures = (
            {
                model
                for source in items.values()
                for match in _TESTED_ARCHITECTURES.finditer(source)
                for model in match["models"].split("/")
            }
            if paper
            else set()
        )

        def has_condition(text, name):
            if (
                paper
                and name == "workload"
                and any(_PAPER_WORKLOAD.search(s) and not _negated(s) for s in _sentences(text))
            ):
                return True
            if name == "baseline" and len(quality_models) > 1:
                present_models = {
                    model
                    for model in quality_models
                    if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(model)}(?![A-Za-z0-9_-])", text)
                }
                if len(present_models) > 1 and any(
                    re.search(
                        rf"(?:优于|低于|高于|落后于)\s*[（(“「]?{re.escape(model)}(?![A-Za-z0-9_-])",
                        text,
                    )
                    for model in present_models
                ):
                    return True
            if name == "model" and any(
                re.search(rf"(?<![A-Za-z0-9_-]){re.escape(model)}(?![A-Za-z0-9_-])", text)
                for model in quality_models | tested_architectures
            ):
                return True
            return _has_condition(text, name)

        for name in _CONDITIONS:
            if name == "hardware" and quality_only:
                # Score comparisons need the same models/data and metric. A
                # missing GPU SKU does not invalidate an accuracy comparison.
                continue
            if import_commands and (
                name == "model"
                or (name == "workload" and any(command in written for command in import_commands))
                or (
                    name == "baseline"
                    and re.search(r"\bmain\b", label, re.I)
                    and re.search(r"(?:\bthis\s+PR\b|本\s*PR)", label, re.I)
                    and any(
                        re.search(r"\|\s*main\s*\|\s*this\s+PR\s*\|", text, re.I) for text in texts
                    )
                )
            ):
                continue
            if (
                name == "model"
                and (measurement_level or level) == "microbenchmark"
                and (
                    (
                        legacy
                        and _standalone_component_benchmark(
                            label + " " + " ".join(limitations), texts, profile
                        )
                    )
                    or any(
                        re.search(
                            r"\bno model evaluation\b|\bmodel.free\b|不涉及模型|无需模型",
                            text,
                            re.I,
                        )
                        for text in texts
                    )
                )
            ):
                continue
            value = getattr(conditions, "baseline_revision" if name == "baseline" else name, None)
            not_applicable = bool(re.search(r"不适用|\bn/?a\b|not applicable", str(value), re.I))
            if not_applicable:
                # Only an explicitly model-free microbenchmark may omit a model.
                # Hardware and workload remain meaningful even for CPU benchmarks.
                present = (
                    name == "model"
                    and measurement_level == "microbenchmark"
                    and bool(
                        re.search(
                            r"无模型|不涉及模型|无需模型|no model|model.free", str(value), re.I
                        )
                    )
                    and not any(
                        not _negated(sentence)
                        and re.search(
                            r"(?:\bmodel\b|模型)\s*[:=：]|llama|qwen|deepseek|mistral",
                            sentence,
                            re.I,
                        )
                        for text in items.values()
                        for sentence in _sentences(text)
                    )
                )
            else:
                # A known CPU family with an undisclosed SKU is still a disclosed
                # hardware condition. Negation is scoped to each clause.
                parts = re.split(r"[,，;；]", str(value)) if name == "hardware" else [str(value)]
                present = _present(value) and any(
                    part.strip() and not _negated(part) for part in parts
                )
            if not present and not not_applicable and has_condition(written, name):
                present = True
            if present:
                continue
            in_evidence = any(has_condition(text, name) for text in items.values())
            if condition_absence_confirmed(card, name):
                disclosed = any(condition_is_undisclosed(t, name) for t in limitations)
                add(
                    "conditions",
                    f"{label}：来源未说明 {name}"
                    if disclosed
                    else f"{label}：在 limitations 写明来源未说明 {name}",
                    "condition_missing",
                    "minor" if disclosed else "major",
                    "research",
                )
                continue
            add(
                "conditions",
                f"{label}：缺少实验条件 {name}",
                "condition_missing",
                "major",
                "research" if in_evidence else "search",
                None
                if in_evidence
                else (
                    f"paper_tables paper_sections 主实验 benchmark 结果与实验设置：补查 {name}"
                    if paper
                    else f"PR diff 中 benchmark 脚本参数或论文实验设置：补查 {name}"
                ),
            )

    for field, text, ids in claims:
        if not text.strip():
            continue
        texts = texts_for(ids)
        if not valid_citations(ids):
            add(field, f"结论缺少可定位的 EvidenceItem：{text}", "unsupported")
        related = [m for m in measurements if set(m.evidence_ids) & set(ids)]
        low_level = (
            level == "microbenchmark"
            or (bool(related) and all(m.level == "microbenchmark" for m in related))
            or any(_low_level_evidence(t, profile) for t in texts)
        )
        for sentence in _assertions(text, profile):
            if _negated(sentence):
                continue
            # A generic latency label is underspecified when the cited table
            # identifies one particular latency metric. Ask for that label,
            # rather than falsely telling Research to delete supported values.
            table_metrics = {
                m
                for t in texts
                for row in _table_cells(t, profile)
                for _, _, m in row
                if m in {"ttft", "tpot"}
            }
            if (
                field == "performance"
                and _metric(sentence, profile) == "latency"
                and len(table_metrics) == 1
            ):
                specific = next(iter(table_metrics))
                values = [n for n in extract_numbers(sentence) if _canonical(n)[0] == "time"]
                if values and all(
                    any(
                        _equal(n, cell) and m == specific
                        for t in texts
                        for row in _table_cells(t, profile)
                        for _, cell, m in row
                    )
                    for n in values
                ):
                    add(
                        "performance",
                        f"指标名称不完整：原表为 {specific.upper()}，请保留数值并明确指标：{sentence}",
                        "condition_missing",
                        "major",
                        "research",
                    )
                    sentence = re.sub(
                        r"latency|latencies|时延|延迟|耗时", specific, sentence, flags=re.I
                    )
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
            denied_scope = any(_denies_scope(t, _metric(sentence, profile), profile) for t in texts)
            if (low_level or denied_scope) and _HIGH_LEVEL.search(sentence):
                metric = _metric(sentence, profile)
                high_evidence = any(
                    _HIGH_LEVEL.search(s)
                    and not _negated(s)
                    and _compatible(metric, _metric(s, profile))
                    and _has_data(s, profile)
                    for t in texts
                    for s in _assertions(t, profile)
                ) or any(_service_table_has_data(t, profile, metric) for t in texts)
                if not high_evidence:
                    add(
                        field,
                        f"算子/微基准证据不能支持服务级结论：{sentence}",
                        "overclaim",
                        "major",
                    )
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
            if field == "performance" and _quality_direction_conflict(sentence, metric, profile):
                add(field, f"收益方向与基线/新值相反：{sentence}", "number_mismatch")
            source_pairs = [
                p
                for t in texts
                for p in _pairs(t, profile)
                if _compatible(metric, p.metric)
                and (metric not in _QUALITY_LABELS or p.metric is not None)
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
            check_conditions(
                text,
                texts,
                written=written,
                limitations=card.analysis.limitations if legacy else card.limitations,
            )

    for measurement in measurements:
        texts = texts_for(measurement.evidence_ids)
        excerpts = excerpts_for(measurement.evidence_ids)
        numeric_texts = [quote for quote, _ in excerpts]
        label = f"measurement {measurement.measurement_id} ({measurement.metric})"
        if not valid_citations(measurement.evidence_ids):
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
            supported = _number_supported(number, sentence, numeric_texts, profile)
            if not supported and name in {"baseline", "optimized"}:
                supported = _table_number_supported(number, metric, excerpts, profile)
            pairs = [
                p
                for t in numeric_texts
                for p in _pairs(t, profile)
                if _compatible(metric, p.metric)
            ]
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
            check_conditions(
                label,
                texts,
                measurement.conditions,
                written,
                measurement.level,
                [*card.limitations, *measurement.limitations],
            )
            if _ASCEND.search(measurement.conditions.hardware or "") and not any(
                _ascend_experiment(text, profile) for text in texts
            ):
                add("performance", f"{label}：Ascend/NPU 硬件收益缺少实验支持", "overclaim")
        if (
            measurement.level == "end_to_end"
            and any(
                _low_level_evidence(t, profile) or _denies_scope(t, metric, profile) for t in texts
            )
            and not any(
                _HIGH_LEVEL.search(s) and not _negated(s) and _has_data(s, profile, metric)
                for t in texts
                for s in _assertions(t, profile)
            )
        ):
            add("performance", f"{label}：微基准测量被标为端到端", "overclaim", "major")
    return list(issues.values())
