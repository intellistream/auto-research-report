"""Select a bounded author excerpt for relevance and evidence checks."""

import re
from collections.abc import Callable, Iterable
from textwrap import wrap

PR_EXCERPT_LIMIT = 2600
_NON_PROSE = re.compile(
    r"^\s*```(?:diff|patch|bash|sh|shell|console|powershell)\b[^\n]*\n.*?(?:^\s*```[^\n]*$|\Z)",
    re.M | re.S | re.I,
)
_TEST_HEADING = re.compile(
    r"^\s*(?:#{1,6}\s+|\*\*)(?:\d+\.\s*)?.*?"
    r"(?:test(?:ed|ing|s)?|benchmark|validat(?:ion|ed)|coverage|e2e|"
    r"reproduction|end[- ]to[- ]end|测试|验证|基准)",
    re.I,
)
_HEADING = re.compile(r"^\s*#{1,6}\s+")
_SCOPED_HEADING = re.compile(r"^\s*(?:#{1,6}\s+|\*\*[^*]+\*\*)")
_RESULT = re.compile(
    r"\b(?:passed|failed|pending|not run|no benchmark|correctness|parity|throughput|latency|TTFT|TPOT|ITL|tok/s|ms|skipped)\b"
    r"|[+-]?\d+(?:\.\d+)?%|复测|未测|通过|待验证",
    re.I,
)
_BOUNDARY = re.compile(
    r"single[- ]pair|pre[- ]rebase|run order|dummy weights|same[- ]config|"
    r"ratios? are|ratios? compare|>\s*1\s*(?:is|=)|"
    r"not run|pending|skipped|limit|未测|待验证",
    re.I,
)


def _table_line(line: str) -> bool:
    return line.startswith("|") and line.count("|") >= 2


def _render(lines: list[str], selected: set[int]) -> str:
    result = []
    previous = -1
    for index in sorted(selected):
        if index > previous + 1:
            result.append("[…]")
        result.append(lines[index])
        previous = index
    if previous < len(lines) - 1:
        result.append("[…]")
    return "\n".join(result)


def _table_contexts(lines: list[str]) -> dict[int, set[int]]:
    """Bind each table row to its own header, setup and adjacent qualifications."""
    code = set()
    fenced = False
    for index, line in enumerate(lines):
        if line.startswith("```"):
            fenced = not fenced
            code.add(index)
        elif fenced:
            code.add(index)

    tables = []
    for index, line in enumerate(lines):
        if index in code or not _table_line(line):
            continue
        if not tables or index != tables[-1][-1] + 1:
            tables.append([])
        tables[-1].append(index)

    contexts = {}
    setup_by_section = {}
    for rows in tables:
        start, end = rows[0], rows[-1]
        heading = next(
            (
                index
                for index in range(start - 1, -1, -1)
                if index not in code and _SCOPED_HEADING.match(lines[index])
            ),
            None,
        )
        section_start = heading + 1 if heading is not None else 0
        earlier_table = next(
            (
                index
                for index in range(start - 1, section_start - 1, -1)
                if _table_line(lines[index])
            ),
            section_start - 1,
        )
        prefix = [
            index
            for index in range(earlier_table + 1, start)
            if index not in code and not lines[index].startswith(("<details", "</details"))
        ][-3:]
        if heading not in setup_by_section:
            setup_by_section[heading] = set(prefix)
        context = setup_by_section[heading] | set(prefix)
        if heading is not None:
            context.add(heading)
        # A qualification may span multiple lines (for example a single-pair,
        # pre-rebase caveat). Keep it with the measurement, not as spare prose.
        following = []
        for index in range(end + 1, min(len(lines), end + 4)):
            if _table_line(lines[index]) or _SCOPED_HEADING.match(lines[index]):
                break
            following.append(index)
        if any(_BOUNDARY.search(lines[index]) for index in following):
            context.update(following)
        header = set(rows[:2] if len(rows) > 1 else rows)
        for index in rows:
            contexts[index] = context | header
    return contexts


def _validation_lines(lines: list[str], matches: Callable[[str], bool]) -> list[int]:
    section = []
    in_tests = False
    for index, line in enumerate(lines):
        if _TEST_HEADING.search(line):
            in_tests = True
        elif _HEADING.match(line) and not line.startswith("####"):
            in_tests = False
        if in_tests and line:
            section.append(index)
    return sorted(
        section,
        key=lambda index: (
            not matches(lines[index]),
            not bool(_RESULT.search(lines[index])),
            index,
        ),
    )


def pr_excerpt(body: str, matches: Callable[[str], bool], limit: int = PR_EXCERPT_LIMIT) -> str:
    """Retain opening context, matching passages, and reported tests in source order."""
    prose = _NON_PROSE.sub("\n", body)
    lines = [line.strip() for line in prose.splitlines() if line.strip()]
    lines = [line for line in lines if not line.startswith(("- [", "<img", "<!--"))]
    joined = "\n".join(lines)
    if len(joined) <= limit:
        return joined

    # A numeric cell without its columns can reverse a comparison. Never wrap
    # or truncate table rows, and account for their context before selecting one.
    expanded = []
    paragraph_contexts = {}
    for line in lines:
        parts = [line] if _table_line(line) else wrap(line, width=580, break_on_hyphens=False)
        indices = set(range(len(expanded), len(expanded) + len(parts)))
        for index in indices:
            # Preserve an ordinary mechanism paragraph as one evidence block.
            # An exceptionally long paragraph still needs a bounded local window
            # so a late relevant sentence can be found without its boilerplate.
            paragraph_contexts[index] = (
                indices
                if len(line) <= limit
                else {value for value in (index - 1, index) if value in indices}
            )
        expanded.extend(parts)
    lines = expanded
    table_contexts = _table_contexts(lines)
    selected: set[int] = set()

    def select(indices: Iterable[int], ceiling: int = limit) -> None:
        for index in indices:
            if index in selected:
                continue
            candidate = selected | {index} | table_contexts.get(index, set())
            candidate |= set().union(*(paragraph_contexts[value] for value in candidate))
            if len(_render(lines, candidate)) <= ceiling:
                selected.update(candidate)

    # The opening explains the change even when its implementation uses a
    # different name from the query. Select complete mechanism paragraphs before
    # broad keyword matches can retain only their trailing cache mention.
    select(range(min(2, len(lines))))
    first_test = next(
        (index for index, line in enumerate(lines) if _TEST_HEADING.search(line)), len(lines)
    )
    select(range(first_test), limit // 2)
    # A measurement whose own header/setup cannot fit is omitted altogether.
    select(table_contexts, limit - min(240, limit // 5))
    focus = [index for index, line in enumerate(lines) if matches(line)]
    select(focus)
    select(
        index
        for index in _validation_lines(lines, matches)
        if _BOUNDARY.search(lines[index]) and index not in table_contexts
    )
    select(_validation_lines(lines, matches))
    select(range(len(lines)))
    return _render(lines, selected)
