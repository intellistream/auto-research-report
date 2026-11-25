"""Reconcile output-throughput percentages with explicitly paired serving logs."""

import hashlib
import re
from dataclasses import dataclass
from decimal import Decimal

from sage_vllm_daily.review.rules import _rounded, extract_numbers

_FENCE = re.compile(
    r"(?ms)^ {0,3}(?P<marker>`{3,}|~{3,})[^\r\n]*\r?\n(?P<body>.*?)^ {0,3}(?P=marker)[ \t]*(?=\r?$)"
)
_HEADER = re.compile(r"(?m)^\s*=+ Serving Benchmark Result =+[ \t]*\r?$")
_RATE = "output token throughput (tok/s)"
_LOAD = (
    "successful requests",
    "failed requests",
    "maximum request concurrency",
    "total input tokens",
    "total generated tokens",
)
_LOG_ROW = re.compile(
    rf"(?im)^[ \t]*({'|'.join(map(re.escape, (*_LOAD, _RATE)))}):[ \t]*(\d+(?:\.\d+)?)[ \t]*\r?$"
)
_COMMAND = re.compile(r"^vllm[ \t]+bench[ \t]+serve\b")
_BEFORE = re.compile(r"(?:main|baseline|before)\s*:?", re.I)
_AFTER = re.compile(r"(?:(?:this\s+)?pr|after|patched)\s*:?", re.I)
_SUMMARY_RATE = re.compile(
    r"(?P<percent>[+−-]?\d+(?:\.\d+)?)\s*%\s+output (?:tokens?/s|toks?/s|token throughput)"
    r"\s+(?:vs\.?|over)\s+(?:main|baseline)\b",
    re.I,
)
_OUTPUT_RATE = re.compile(r"输出(?:词元|令牌)?(?:的)?吞吐(?:量)?|\boutput token throughput\b", re.I)
_OTHER_RATE = re.compile(
    r"峰值|总(?:体|词元|令牌)?吞吐|请求吞吐|\b(?:peak|total|request)(?: (?:output|token)){0,2} throughput\b",
    re.I,
)
_CHANGE = re.compile(
    r"(?P<direction>提高|提升|增长|增加|上升|增幅|增|降低|减少|下降|下跌|降幅|降)"
    r"\s*(?:了\s*)?(?:约\s*|大约\s*|近\s*)?(?P<percent>\d+(?:\.\d+)?\s*[%％])"
)
_DECLINE = {"降低", "减少", "下降", "下跌", "降幅", "降"}
_CONCURRENCY = re.compile(
    r"单并发|并发(?:度|数)?\s*(?:为|=)?\s*(\d+)|\bconcurrency\s*[:=]?\s*(\d+)\b", re.I
)
_PARALLEL = re.compile(r"\b(?:TP|tensor parallel size)\s*[:=]?\s*(\d+)\b", re.I)
_DIRECT_BASELINE = re.compile(r"\s*(?:(?:较|比|相比)(?:主分支|主线|基线|改动前))?\s*")


@dataclass(frozen=True)
class _RunPair:
    source_id: str
    start: int
    end: int
    model: str
    concurrency: int
    tensor_parallel: int | None
    before: Decimal
    after: Decimal
    result_spans: tuple[tuple[int, int], tuple[int, int], tuple[int, int]]


@dataclass(frozen=True)
class ServingThroughputConflict:
    note: str
    citation: dict
    corrected_display: str | None


def _settings(command, name):
    return re.findall(rf"(?<!\S)--{name}(?:[ \t]+|=)[\"']?([\w./:-]+)", command)


def _log_values(body):
    if len(_HEADER.findall(body)) != 1:
        return {}
    rows = [(label.casefold(), Decimal(value)) for label, value in _LOG_ROW.findall(body)]
    return dict(rows) if len(rows) == len(_LOAD) + 1 == len(dict(rows)) else {}


def _log_pairs(source_id, source):
    blocks = list(_FENCE.finditer(source))
    for index, (setup, before, after) in enumerate(zip(blocks, blocks[1:], blocks[2:])):
        command = setup["body"].strip()
        if not (
            _COMMAND.match(command)
            and _BEFORE.fullmatch(source[setup.end() : before.start()].strip().strip("*"))
            and _AFTER.fullmatch(source[before.end() : after.start()].strip().strip("*"))
        ):
            continue
        models = _settings(command, "model")
        counts = _settings(command, "max-concurrency")
        requests = _settings(command, "num-prompts")
        if len(models) != 1 or len(counts) != 1 or not counts[0].isdecimal():
            continue
        baseline, current = _log_values(before["body"]), _log_values(after["body"])
        if not baseline or not current or any(baseline[key] != current[key] for key in _LOAD):
            continue
        concurrency = int(counts[0])
        if (
            baseline["failed requests"] != 0
            or min(baseline[key] for key in _LOAD if key != "failed requests") <= 0
            or baseline["maximum request concurrency"] != concurrency
            or (requests and requests != [str(baseline["successful requests"])])
            or min(baseline[_RATE], current[_RATE]) <= 0
        ):
            continue
        model = models[0].rsplit("/", 1)[-1]
        start, parallel = setup.start(), None
        if index:
            server = blocks[index - 1]
            if (
                not source[server.end() : setup.start()].strip()
                and re.match(r"^vllm[ \t]+serve\b", server["body"].lstrip())
                and _names_model(server["body"], model)
            ):
                sizes = _settings(server["body"], "tensor-parallel-size")
                if len(sizes) == 1 and sizes[0].isdecimal():
                    start = server.start()
                    parallel = int(sizes[0])
        yield _RunPair(
            source_id,
            start,
            after.end(),
            model,
            concurrency,
            parallel,
            baseline[_RATE],
            current[_RATE],
            (
                (start, setup.end()),
                (
                    setup.end(),
                    before.start("body")
                    + max(match.end() for match in _LOG_ROW.finditer(before["body"])),
                ),
                (
                    before.end(),
                    after.start("body")
                    + max(match.end() for match in _LOG_ROW.finditer(after["body"])),
                ),
            ),
        )


def single_serving_log_pair(source_id, source):
    """One labeled workload comparison, with no other result logs in the body."""
    if len(_HEADER.findall(source)) != 2:
        return None
    pairs = list(_log_pairs(source_id, source))
    return pairs[0] if len(pairs) == 1 else None


def _names_model(text, model):
    return bool(
        model
        and re.search(
            rf"(?<![A-Za-z0-9_.-]){re.escape(model)}(?![A-Za-z0-9_.-])",
            text,
            re.I,
        )
    )


def _complete_body(source_id, text):
    # Only a complete archived body can establish that there is one reported pair.
    record, marker, digest = source_id.rpartition(":body:")
    return bool(record and marker and hashlib.sha256(text.encode()).hexdigest() == digest)


def _matches_scope(text, pair):
    concurrency = {int(zh or en or 1) for zh, en in _CONCURRENCY.findall(text)}
    parallel = set(map(int, _PARALLEL.findall(text)))
    return (not concurrency or concurrency == {pair.concurrency}) and (
        not parallel or parallel == {pair.tensor_parallel}
    )


def _same_reported_delta(pair, source, percent):
    return any(
        _names_model(line, pair.model)
        and _matches_scope(line, pair)
        and re.search(r"\be2e\b|\bend[- ]to[- ]end\b", line, re.I)
        and Decimal(match["percent"].replace("−", "-")) == percent
        for line in source[: pair.start].splitlines()
        for match in _SUMMARY_RATE.finditer(line)
    )


def serving_throughput_conflict(display, sources):
    """Return repair evidence only when the claim can be tied to a particular log pair."""
    claims = []
    for sentence in re.split(r"[。！？；;\r\n]", display):
        metric = _OUTPUT_RATE.search(sentence)
        if metric is None or _OTHER_RATE.search(sentence):
            continue
        # The percentage must describe the rate in the same clause, not another metric.
        if change := _CHANGE.search(sentence, metric.end(), min(len(sentence), metric.end() + 38)):
            gap = sentence[metric.end() : change.start()]
            if re.search(r"吞吐|时延|延迟|耗时|准确率|显存|[；。]", gap):
                continue
            (number,) = extract_numbers(change["percent"])
            claims.append((sentence, metric.end(), change, number))
    if not claims:
        return None
    log_sources = {key: text for key, text in sources.items() if _HEADER.search(text)}
    pairs = [pair for key, text in log_sources.items() for pair in _log_pairs(key, text)]
    unique_logs = (
        len(pairs) == 1
        and sum(len(_HEADER.findall(text)) for text in log_sources.values()) == 2
        and _complete_body(pairs[0].source_id, log_sources[pairs[0].source_id])
    )
    for sentence, metric_end, change, number in claims:
        decline = change["direction"] in _DECLINE
        written = -number.value if decline else number.value
        measured = [item for item in extract_numbers(sentence) if item.unit == "tok/s"]
        compatible = [
            pair
            for pair in pairs
            if _matches_scope(sentence, pair) and _names_model(sentence, pair.model)
        ]
        matched = [
            pair
            for pair in compatible
            if (
                len(measured) == 2
                and [item.value for item in measured] == [pair.before, pair.after]
            )
            or (
                not measured
                and unique_logs
                and _same_reported_delta(pair, log_sources[pair.source_id], written)
            )
        ]
        if len(matched) != 1:
            continue
        pair = matched[0]
        actual = (pair.after - pair.before) / pair.before * 100
        if _rounded(abs(actual), number) and (actual < 0) == decline:
            continue
        direction = "降" if actual < 0 else "升" if actual > 0 else "变"
        corrected = None
        if (
            not measured
            and display.count(sentence) == 1
            and _DIRECT_BASELINE.fullmatch(sentence[metric_end : change.start()])
        ):
            replacement = f"由 {pair.before} {direction}至 {pair.after} 词元/秒"
            fixed = sentence[:metric_end] + replacement + sentence[change.end() :]
            corrected = display.replace(sentence, fixed, 1)
        delta = "持平" if actual == 0 else f"约{direction} {abs(actual):.1f}%"
        return ServingThroughputConflict(
            f"同一负载的服务日志中，输出吞吐从 {pair.before} 到 {pair.after} 词元/秒"
            f"（{delta}）。用原始对照替换稿中的增减比例，"
            "保留模型和负载条件。局部测量和其他吞吐指标仍按各自原文表述。",
            {
                "source_id": pair.source_id,
                "start": pair.start,
                "end": pair.end,
                "quote": log_sources[pair.source_id][pair.start : pair.end],
            },
            corrected,
        )
    return None
