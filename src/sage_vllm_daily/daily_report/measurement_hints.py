"""Preserve a comparison table and the nearby conditions shown in the same source."""

import re
from decimal import ROUND_HALF_UP, Decimal

from sage_vllm_daily.editorial.measurement_provenance import BEFORE_FINAL_REWORK, OTHER_REVISION
from sage_vllm_daily.operators.search.screen_input import measurement_comparisons

_SECTION = re.compile(
    r"(?im)^[ \t]*(?:(?P<title>#{1,6}[ \t]+[^\r\n]+"
    r"|\*\*[^*\r\n]{2,180}\*\*[ \t]*:?[ \t]*(?=\r*\n|$)"
    r"|<summary>[^\r\n]+?</summary>)|</?details\b[^>\r\n]*>)"
)
_PARAGRAPH_BREAK = re.compile(r"(?:\r*\n[ \t]*){2,}")
_COMPARE = re.compile(
    r"\b(?:baseline|candidate|main|before|after|this PR|vs)\b|→|->|改动前|改动后", re.I
)
_METRIC = re.compile(
    r"\b(?:TTFT|ITL|TPOT|QPS|throughput|latency|duration|speedup|capacity|"
    r"memory|storage|device time|host time|KV cache size)\b"
    r"|\d\s*(?:[uµμ]s|ms|GiB|MiB|tok/s|tokens/s|req/s)\b|吞吐|时延|耗时|容量",
    re.I,
)
_EARLIER_HEADING = re.compile(
    r"\bearlier (?:measurements|benchmarks|results) on the parent\b", re.I
)
_MAX_TABLE_CHARS = 1_400
_MAX_CONTEXT_CHARS = 520
_FOLLOWUP_RESULTS = re.compile(
    r"\bresults below cover\s+`([\da-f]{7,40})`\s*;"
    r"[^.\r\n]{0,120}\bvalidation for these follow-ups remain(?:s)?\s+\**TODO\b",
    re.I,
)
_TESTED_CANDIDATE = re.compile(r"(?im)^\s*[-*]\s+Candidate:[^\r\n]*`([\da-f]{7,40})`")
_TABLE_NOT_RERUN = re.compile(
    r"\bthis table\b[^\r\n]{0,180}\b(?:it|this table) (?:was|has) not (?:been )?rerun "
    r"for this (?:commit|revision|refactor|change)\b",
    re.I,
)
_HEADING_DEPTH = re.compile(r"^(#{1,6})[ \t]+")
_MEASURED_REVISION = re.compile(
    r"\b(?:these rows|this table|these results|these measurements) (?:were|was) "
    r"(?:measured|recorded|collected|obtained|run) (?:at|on|with) (?:commit )?`([\da-f]{7,40})`",
    re.I,
)
_NEEDS_CURRENT_RUN = re.compile(
    r"\bre[- ]?(?:measure|run|test)\b[^.\r\n]{0,120}\b(?:current|latest|final) "
    r"(?:head|commit|revision|version)\b",
    re.I,
)
_ALL_RUNS_SETUP = re.compile(
    r"^all (?:[\w-]+ )?(?:runs|measurements|benchmarks|tests) used\b", re.I
)
_FEATURE_COMMIT = re.compile(
    r"(?im)^[-*] (?:feature|tested|candidate) commit:\s*`([\da-f]{7,40})`\s*$"
)
_LOCAL_BUILD = re.compile(
    r"\b(?:ran|reran|tested|measured|benchmarked)\b[^.\r\n]{0,50}\b"
    r"(?:current|latest|another|different|final) (?:commit|revision|head|build)\b",
    re.I,
)
_QUALITY_BENCHMARK = (
    r"(?<![A-Za-z0-9_-])(?:GSM8K|MMLU(?:-Pro)?|AIME(?:\d{2,4})?|GPQA|HumanEval)(?![A-Za-z0-9_-])"
)
_PERFORMANCE_METRIC = r"throughput|latency|TTFT|TPOT|ITL|吞吐|时延|延迟|耗时"
_REPEATS = r"(?:[1-9]\d*|one|two|three|four|five|six|seven|eight|nine|ten|single)"
_REPEAT_WORDS = dict(
    zip(
        "one two three four five six seven eight nine ten single".split(),
        (*range(1, 11), 1),
        strict=True,
    )
)
_QUALITY_REPEAT = re.compile(
    rf"\b(?P<count>{_REPEATS})(?:\s+[\w.=-]+){{0,4}}\s+runs?\s+(?:per|for each)\s+"
    r"(?:arm|configuration|setting|variant)\b",
    re.I,
)
_PERFORMANCE_REPEAT = re.compile(
    rf"\b(?P<count>{_REPEATS})[ -]run\s+(?:median|mean|average)\b[^\r\n]{{0,70}}(?:{_PERFORMANCE_METRIC})",
    re.I,
)
_QUALITY_RATIOS = re.compile(r"(?<![\d/])(\d+\s*/\s*\d+)(?![\d/])")
_TRIAL_PERCENT = re.compile(r"(?<![\d.])(\d{1,5}(?:\.\d{1,5})?)\s*[%％]")
_SAME_QUALITY_RUN = re.compile(
    rf"(?:同轮|同次|同一[次轮])\s*(?:服务)?(?:运行|实测|测试|实验|评估)?[，,中内的\s]{{0,4}}"
    rf"(?:{_QUALITY_BENCHMARK}|准确率|正确率|精度)",
    re.I,
)
_QUALITY_NAMES = re.compile(_QUALITY_BENCHMARK, re.I)
_PERFORMANCE_NAMES = re.compile(_PERFORMANCE_METRIC, re.I)


def _nearby_paragraphs(text, *, before):
    paragraphs = [value.strip() for value in _PARAGRAPH_BREAK.split(text) if value.strip()]
    if before:
        paragraphs.reverse()
    result = []
    total = 0
    for paragraph in paragraphs[:2]:
        if (
            paragraph.startswith(("#", "|", "```", "~~~"))
            or total + len(paragraph) > _MAX_CONTEXT_CHARS
        ):
            break
        result.append(paragraph)
        total += len(paragraph)
    return list(reversed(result)) if before else result


def table_measurement_hints(source_id, source, tables):
    """Return short original tables with their column names and nearby context."""
    sections = list(_SECTION.finditer(source))
    for item in tables:
        table = item["text"].strip()
        if len(table) > _MAX_TABLE_CHARS or not _METRIC.search(table):
            continue
        start, end = item["start"], item["end"]
        heading = next((match for match in reversed(sections) if match.end() <= start), None)
        following = next((match.start() for match in sections if match.start() >= end), len(source))
        setup = _nearby_paragraphs(source[heading.end() if heading else 0 : start], before=True)
        scope = _nearby_paragraphs(source[end:following], before=False)
        section = (heading["title"] or "") if heading else ""
        tested_revisions = {
            revision
            for paragraph in (section, *setup)
            if (revision := measured_before_current_run(paragraph))
        }
        if not tested_revisions and not _COMPARE.search(table):
            continue
        earlier = (
            tested_revisions
            or _EARLIER_HEADING.search(section)
            or any(OTHER_REVISION.search(paragraph) for paragraph in (section, *setup, *scope))
        )
        yield {
            "source_id": source_id,
            "heading": section[:180],
            "text": table,
            **({"setup": setup} if setup else {}),
            **({"scope": scope} if scope else {}),
            **({"version_note": "earlier_measurement"} if earlier else {}),
            **(
                {"tested_revision": next(iter(tested_revisions))}
                if len(tested_revisions) == 1
                else {}
            ),
        }


def measured_before_current_run(note):
    """A table-specific measured revision plus an explicit request to run the current one."""
    match = _MEASURED_REVISION.search(note)
    return match[1].casefold() if match and _NEEDS_CURRENT_RUN.search(note, match.end()) else None


def earlier_comparison_tables(catalog):
    """Bind an explicit version note to the exact table of readings it qualifies."""
    passages = list(catalog.items())
    depth = {}
    for index, (ref, note) in enumerate(passages):
        source_id = note["source_id"]
        if heading := _HEADING_DEPTH.match(note["quote"]):
            depth[source_id] = len(heading[1])
        candidates = passages[index + 1 : index + 10]
        tested_revision = _FOLLOWUP_RESULTS.search(note["quote"])
        measured = measured_before_current_run(note["quote"])
        before_rework = BEFORE_FINAL_REWORK.search(note["quote"])
        if not any(
            (tested_revision, measured, before_rework, _TABLE_NOT_RERUN.search(note["quote"]))
        ):
            continue
        revision = tested_revision[1].casefold() if tested_revision else measured or ""
        if measured:
            candidates = candidates[:1]
        elif not revision:
            candidates = candidates[: 3 if before_rework else 1]
        found_candidate = not tested_revision
        for result_ref, result in candidates:
            quote = result["quote"]
            if result["source_id"] != source_id:
                break
            if (heading := _HEADING_DEPTH.match(quote)) and (
                before_rework or len(heading[1]) <= depth.get(source_id, 1)
            ):
                break
            if tested := _TESTED_CANDIDATE.search(quote):
                found_candidate = tested[1].casefold().startswith(revision)
                if not found_candidate:
                    break
            if not quote.startswith("|"):
                continue
            if found_candidate and any(
                table["kind"] == "table" and _METRIC.search(table["text"])
                for table in measurement_comparisons(quote, 0)
            ):
                yield ref, result_ref, revision
            break


def inherited_table_revisions(catalog):
    """Use only an explicit all-runs build declaration within its source section."""
    previous = None
    sections = []
    tables = {}
    for ref, row in catalog.items():
        quote = row["quote"]
        if previous is None or previous["source_id"] != row["source_id"]:
            sections = []
        if heading := _HEADING_DEPTH.match(quote):
            depth = len(heading[1])
            while sections and sections[-1][0] >= depth:
                sections.pop()
            sections.append((depth, None))
        if sections and previous is not None and previous["source_id"] == row["source_id"]:
            commits = _FEATURE_COMMIT.findall(quote)
            if len(commits) == 1 and _ALL_RUNS_SETUP.match(previous["quote"]):
                sections[-1] = (sections[-1][0], (ref, commits[0].casefold()))
            elif not quote.startswith("|") and (
                commits or _MEASURED_REVISION.search(quote) or _LOCAL_BUILD.search(quote)
            ):
                # A nearer build declaration supersedes the inherited scope.
                sections[-1] = (sections[-1][0], (ref, None))
            if quote.startswith("|"):
                scope = next((scope for _, scope in reversed(sections) if scope is not None), None)
                if scope is not None and scope[1] is not None:
                    tables[ref] = scope
        previous = row
    return tables


def _repeat_count(match):
    value = match["count"].casefold()
    return int(value) if value.isdecimal() else _REPEAT_WORDS[value]


def _evaluation_ratios(text):
    return {re.sub(r"\s+", "", ratio) for ratio in _QUALITY_RATIOS.findall(text)}


def _matches_trial_percent(displayed, source):
    readings = [Decimal(value) for value in _TRIAL_PERCENT.findall(source)]
    return any(
        value
        == actual.quantize(Decimal(1).scaleb(value.as_tuple().exponent), rounding=ROUND_HALF_UP)
        for value in displayed
        for actual in readings
    )


def different_trial_repetitions(display, catalog):
    """Find a claimed shared execution whose cited accuracy and performance used different repeats."""
    claims = []
    for sentence in re.split(r"[。！？；\r\n]", display):
        if not (scope := _SAME_QUALITY_RUN.search(sentence)):
            continue
        performance_claim = sentence[: scope.start()]
        if not _PERFORMANCE_NAMES.search(performance_claim):
            continue
        percentages = [Decimal(value) for value in _TRIAL_PERCENT.findall(performance_claim)]
        ratios = _evaluation_ratios(sentence)
        if len(ratios) >= 2 and percentages:
            claims.append((ratios, percentages))
    if not claims:
        return None
    passages = list(catalog.values())
    for index, result in enumerate(passages):
        quote = result["quote"]
        if not _QUALITY_NAMES.search(quote) or not (quality := _QUALITY_REPEAT.search(quote)):
            continue
        ratios = _evaluation_ratios(quote)
        applicable = [
            percentages for reported, percentages in claims if len(reported & ratios) >= 2
        ]
        if not applicable:
            continue
        trials = [
            (_repeat_count(performance), ref)
            for ref in passages[max(0, index - 6) : index + 7]
            if ref["source_id"] == result["source_id"]
            and (performance := _PERFORMANCE_REPEAT.search(ref["quote"]))
        ]
        counts = {count for count, _ in trials}
        if len(counts) != 1 or _repeat_count(quality) in counts:
            continue
        for count, ref in trials:
            if any(_matches_trial_percent(percentages, ref["quote"]) for percentages in applicable):
                return _repeat_count(quality), count, [result, ref]
    return None
