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
    r"(?:test(?:ed|ing|s)?|benchmark|validat(?:ion|ed)|coverage|测试|验证|基准)",
    re.I,
)
_HEADING = re.compile(r"^\s*#{1,6}\s+")
_RESULT = re.compile(
    r"\b(?:passed|failed|pending|not run|no benchmark|correctness|parity|throughput|latency|TTFT|TPOT|ITL|tok/s|ms|skipped)\b"
    r"|[+-]?\d+(?:\.\d+)?%|复测|未测|通过|待验证",
    re.I,
)


def pr_markdown_blocks(value: str) -> str:
    """Recover block boundaries even in previously flattened author excerpts.

    This is text conversion only. Raw HTML stays literal; the HTML and PDF
    renderers must still escape the resulting text independently.
    """
    text = re.sub(r"(?<!\S)(#{1,6})[ \t]+", r"\n\1 ", str(value))
    text = re.sub(r"(`{3,}|~{3,})([\w-]*)[ \t]*", r"\n\1\2\n", text)
    # Tables may have lost their row boundaries upstream. Retain cells in
    # source order while dropping alignment rules and visible pipe syntax.
    text = re.sub(r"(?<=\|)[ \t]*:?-{3,}:?[ \t]*(?=\|)", "", text)
    lines = []
    for line in text.splitlines():
        if "|" in line:
            line = re.sub(r"(?<!\w):?-{3,}:?(?!\w)", "", line)
            line = " · ".join(cell.strip() for cell in line.split("|") if cell.strip())
        lines.append(line)
    return "\n".join(lines)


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

    lines = [part for line in lines for part in wrap(line, width=580, break_on_hyphens=False)]
    selected: dict[int, str] = {}

    def select(indices: Iterable[int], budget: int) -> None:
        for index in indices:
            if index in selected:
                continue
            if budget < 32:
                break
            line = lines[index]
            room = budget - 5
            piece = line if len(line) <= room else line[: room - 2].rstrip() + " …"
            selected[index] = piece
            budget -= len(piece) + 5

    # Keep some space for evidence far below the introduction and for its test context.
    focus = [index for index, line in enumerate(lines) if matches(line)]
    select(focus, limit * 2 // 5)
    select(_validation_lines(lines, matches), limit * 2 // 5)
    select(range(len(lines)), limit - sum(len(line) + 5 for line in selected.values()))

    excerpt = []
    previous = -1
    for index, line in sorted(selected.items()):
        if index > previous + 1:
            excerpt.append("[…]")
        excerpt.append(line)
        previous = index
    if previous < len(lines) - 1:
        excerpt.append("[…]")
    return "\n".join(excerpt)
