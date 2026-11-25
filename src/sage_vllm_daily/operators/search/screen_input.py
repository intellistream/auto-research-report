"""Deterministic screen-input preparation from an archived pull-request body.

Why this module exists
----------------------
Screening in ``operators/search/planning.py`` currently sends ``body[:1800]`` to the
model. On the 2026-11-03 capture, 41 of 306 vLLM bodies carry the contributor checklist
inside ``<details>``, and that block consumes on average 579 characters of the 1800-char
window (32%); four vLLM-Ascend bodies contain the template line
``- [ ] **Performance impact**: …benchmark results…``. A prefix cut is therefore both
noisy and unable to reach a mechanism described later in the body.

This module turns one body into a *selection*: verbatim excerpts with stable IDs, offsets
into the original text, and their own digests. It does not summarise, rewrite, or judge.
Nothing here calls the network, a model, or a clock, and there is no randomness — the same
``(body, repository, budget, rule)`` always yields the same result, which is what replay
needs.

Invariants
----------
1. **Verbatim.** Every ``Segment.text`` equals ``body[segment.start:segment.end]``.
2. **Tiling.** Kept ranges and omitted ranges are disjoint, ordered, and together cover
   ``[0, len(body))`` exactly. ``partition_ok`` re-checks this from the outside.
3. **No silent loss.** Anything not selected is an ``OmittedRange`` with a closed-set
   reason, so a reviewer can reconstruct what the model did not see.
4. **Source completeness is an input, not a guess.** ``source_complete`` is supplied by
   the caller: this module cannot tell a body that GitHub truncated from a short body.
   ``truncated`` in the result means *this stage* dropped material, never that the
   upstream archive was capped — and ``material_state`` never reports ``complete`` for a
   body the caller declared incomplete.

Omission reasons (closed set)
-----------------------------
``html_comment``      ``<!-- … -->`` blocks, including multi-line ones.
``template_wrapper``  ``<details>``/``</details>`` and bare ``<p>``/``<ul>``/``<li>`` style
                      markup lines, which carry no sentence of their own.
``template_prompt``   A checklist item whose text is the template's own wording. A checkbox
                      line with author text after the bold label is *kept*.
``separator``         ``---`` / ``***`` horizontal rules and ``cc @`` ping lines.
``blank``             Collapsed runs of blank lines.
``over_budget``       Kept by classification but dropped to fit ``budget``.

Template handling is deliberately line-scoped: an unknown HTML fragment inside
``<details>`` is kept, not deleted, and is reported as ``template_residual``. Only lines
that match a known signature are dropped.

Material states (most severe first)
-----------------------------------
``absent``            nothing to screen: empty or whitespace-only body.
``template_only``     the selection is entirely template residue; no statement survived.
``budget_truncated``  core material was dropped to fit ``budget`` (``truncated`` is true).
``source_truncated``  the caller knows the body is incomplete; nothing was dropped here.
``source_unknown``    the caller could not certify completeness either way. Distinct from
                      ``source_truncated``: unknown is not evidence of a cut, and a receipt
                      that needs to claim full material must not read this as one.
``unstructured``      only prose under unrecognised headings survived — real text, no
                      recognised section, so the caller should read it rather than screen it.
``complete``          the caller certified a full body, and nothing was dropped.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Literal, NamedTuple

RULE_VERSION = "screen-input-v2"

#: Characters of selected text, not characters of body. Callers may raise it; the value
#: is a starting point to be re-measured in P2, not a claim that 1800 was wrong.
DEFAULT_BUDGET = 3000

Kind = Literal[
    "change",
    "mechanism",
    "limitation",
    "motivation",
    "verification",
    "template_residual",
    "other",
    "code",
]

OmitReason = Literal[
    "html_comment",
    "template_wrapper",
    "template_prompt",
    "separator",
    "blank",
    "over_budget",
]

#: What the selection actually contains, most severe first. ``source_truncated`` exists
#: because a body the archive capped at 1200 characters is not a complete body, and calling
#: it ``complete`` would let a downstream receipt claim evidence it never had.
MaterialState = Literal[
    "absent",
    "template_only",
    "budget_truncated",
    "source_truncated",
    "source_unknown",
    "unstructured",
    "complete",
]

#: Lower number wins the budget. A limitation outranks motivation on purpose: the product
#: rule is that a stated limit or rollback must survive a tight budget.
#: Kinds that represent an actual statement about the change. ``template_residual`` and
#: ``other`` are kept for the model but never count as substance on their own.
CORE_KINDS = frozenset({"change", "mechanism", "limitation", "motivation", "verification"})

KIND_PRIORITY: dict[str, int] = {
    "change": 0,
    "mechanism": 1,
    "limitation": 2,
    "motivation": 3,
    "verification": 4,
    "template_residual": 5,
    "other": 6,
    "code": 7,
}

# Checked in order; the first hit decides. "How was this patch tested?" must resolve to
# verification before "how" would make it a mechanism.
_HEADING_LEXICON: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "verification",
        ("test", "benchmark", "perf", "result", "measur", "valid", "验证", "测试", "性能"),
    ),
    (
        "limitation",
        (
            "limitation",
            "trade-off",
            "tradeoff",
            "caveat",
            "risk",
            "not covered",
            "限制",
            "风险",
            "边界",
        ),
    ),
    (
        "change",
        (
            "what this pr does",
            "change",
            "summary",
            "description",
            "overview",
            "claims",
            "purpose",
            "改动",
            "变更",
            "概述",
            "目的",
        ),
    ),
    (
        "motivation",
        ("motivation", "background", "rationale", "why we need", "problem", "动机", "背景", "问题"),
    ),
    (
        "mechanism",
        (
            "implementation",
            "design",
            "approach",
            "how",
            "detail",
            "mechanism",
            "方案",
            "实现",
            "做法",
            "原理",
        ),
    ),
)

_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+\S")
_SUMMARY = re.compile(r"^\s*<summary>(?P<inner>.*?)</summary>\s*$", re.I | re.S)
_WRAPPER = re.compile(
    r"^\s*</?(?:details|summary|p|ul|ol|li|h[1-6]|br|div|table|tr|td|th|code|b|i)\b[^>]*>\s*$",
    re.I,
)
_CHECKBOX = re.compile(r"^\s*[-*]\s*\[(?P<state>[ xX])\]\s*(?P<label>\*\*[^*]+\*\*)?(?P<rest>.*)$")
#: The checklist labels both repositories actually ship, counted from the 2026-11-03
#: capture. Only these are dropped; a label outside this list belongs to the author.
_TEMPLATE_LABELS = (
    "boundary / edge-case coverage",
    "regression test",
    "error / failure path coverage",
    "meaningful & reliable tests",
    "performance impact",
    "design fit",
    "testing and validation",
    "code quality and style",
    "pull request contents",
)
#: Unbolded template lines that carry no label of their own.
_TEMPLATE_LINES = (
    "i used vllm",
    "/pr-checklist",
    "ai assistance was used",
    "thank you for your contribution",
    "only specific types of prs",
    "does this pr introduce",
)
#: The base-commit footer both repositories append after the checklist.
_TEMPLATE_FOOTER = re.compile(r"^\s*-\s*vllm main:\s*https://github\.com/", re.I)
#: Headings/labels above that announce the checklist container itself.
_TEMPLATE_TITLES = ("pr checklist", "pull request checklist", "checklist", "贡献指南")

_SEPARATOR = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
#: Markup that only ever wraps the contributor checklist. Unknown tags are left alone.
_TEMPLATE_HTML = re.compile(r"\s*</?(?:p|ul|ol|li|h[1-6])[ >/]", re.I)
_PING = re.compile(r"^\s*(?:cc|/cc)\s+@", re.I)
_SENTENCE_END = re.compile(r"[。！？!?]+|\.(?=\s|$)")
_PARAGRAPH_BREAK = re.compile(r"\r?\n[ \t]*\r?\n")
_LIST_ITEM = re.compile(r"(?m)^[ \t]*(?:[-+*]|\d+[.)])[ \t]+")
_TABLE_SEPARATOR = re.compile(r"\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?")
MEASURED_VALUE = re.compile(
    r"(?<![A-Za-z0-9_.])(?P<number>[-+−]?\d[\d,]*(?:\.\d+)?)[ \t]*"
    r"(?P<unit>[%％]|[×x](?![ \t]*[A-Za-z0-9])|(?:ns|[uµμ]s|ms|s|sec|seconds?|"
    r"MiB|GiB|KiB|MB|GB|KB|tok/s|tokens/s|QPS|倍|毫秒|秒|个百分点)(?![A-Za-z]))",
    re.I,
)
_COMPARISON = re.compile(r"\b(?:with|versus|vs\.?|against|baseline|from)\b|→|对照|基线", re.I)
_NAMED_COMPARATIVE = re.compile(
    r"[ \t]+(?:faster|slower|higher|lower|shorter|longer)[ \t]+than[ \t]+(?:`[^`\s]|[A-Za-z])",
    re.I,
)
_PROJECTED_RESULT = re.compile(
    r"\b(?:would|could|expected|estimated|projected|estimate|expect|assuming)\b|预计|估算|推算",
    re.I,
)
_FENCE = re.compile(r"^[ \t]*(?P<marker>~~+~|```+)")


@dataclass(frozen=True)
class Segment:
    """One verbatim excerpt. ``text`` is always ``body[start:end]``."""

    segment_id: str
    kind: str
    text: str
    start: int
    end: int
    sha256: str


@dataclass(frozen=True)
class OmittedRange:
    """A range the model will not see, with the reason it was dropped."""

    start: int
    end: int
    reason: str


@dataclass(frozen=True)
class ScreenInput:
    repository: str
    rule_version: str
    body_sha256: str
    body_chars: int
    budget: int
    source_complete: bool | None
    segments: tuple[Segment, ...] = ()
    omitted: tuple[OmittedRange, ...] = ()
    material_state: MaterialState = "complete"

    @property
    def truncated(self) -> bool:
        """True only when this stage dropped material to fit the budget."""
        return any(item.reason == "over_budget" for item in self.omitted)

    @property
    def selected_chars(self) -> int:
        return sum(len(segment.text) for segment in self.segments)

    def segment(self, segment_id: str) -> Segment | None:
        return next((s for s in self.segments if s.segment_id == segment_id), None)


class ResolvedCitation(NamedTuple):
    """A quote the model returned, located in the body by this module, not by the model."""

    segment_id: str
    quote: str
    start: int
    end: int
    sha256: str
    occurrences: int


@dataclass(frozen=True)
class CitationFailure:
    segment_id: str
    reason: Literal["segment_not_found", "quote_not_found", "empty_quote"]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _kind_of_heading(text: str) -> str:
    """Map a heading to a section kind. Unknown headings are ``other``, never dropped."""
    low = text.casefold()
    for kind, needles in _HEADING_LEXICON:
        if any(needle in low for needle in needles):
            return kind
    return "other"


def _is_template_prompt(label: str | None, rest: str) -> bool:
    """True only for a checklist line the template ships word for word.

    The tick state is deliberately ignored: on vLLM's newer checklist every author ticks
    "Design Fit", so a tick says nothing about authorship. What distinguishes template from
    author text here is the label being one of the nine known ones — an unknown label is
    kept, and an unknown line inside ``<details>`` becomes ``template_residual``.
    """
    haystack = f"{label or ''} {rest}".casefold().strip("* :：")
    if any(sig in haystack for sig in _TEMPLATE_LABELS):
        return True
    return not (label or "").strip() and any(sig in haystack for sig in _TEMPLATE_LINES)


@dataclass
class _Block:
    start: int
    end: int
    kind: str | None  # None => omitted
    reason: str | None = None


def _blocks(body: str) -> list[_Block]:
    """Split the body into tiling blocks, each kept (with a kind) or omitted (with a reason)."""
    blocks: list[_Block] = []
    # A body that opens with prose before any heading is the description itself; vLLM
    # pull requests mostly have no headings at all, so this cannot be `other`.
    section = "change"
    in_details = False
    template_block = False
    prompt_continuation = False
    previous_blank = False
    fence = None

    def add(start: int, end: int, kind: str | None, reason: str | None = None) -> None:
        if end <= start:
            return
        if blocks and blocks[-1].kind == kind and blocks[-1].reason == reason:
            blocks[-1].end = end
            return
        blocks.append(_Block(start, end, kind, reason))

    comment_spans = [(m.start(), m.end()) for m in _HTML_COMMENT.finditer(body)]
    comment_at = 0

    for match in re.finditer(r"[^\n]*\n|[^\n]+$", body):
        line, start = match.group(0), match.start()
        end = match.end()
        stripped = line.strip()

        marker = _FENCE.match(line)
        if fence is not None or marker:
            add(start, end, "code")
            if fence is None:
                fence = marker["marker"]
            elif stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = None
            previous_blank = False
            continue

        # Comments are found by scanning the body once; advance the cursor instead of
        # testing every span against every line.
        while comment_at < len(comment_spans) and comment_spans[comment_at][1] <= start:
            comment_at += 1
        if comment_at < len(comment_spans) and comment_spans[comment_at][0] < end:
            add(start, end, None, "html_comment")
            prompt_continuation = False
            continue

        if not stripped:
            # Keep one blank line after kept text so paragraph breaks survive a merge.
            # A blank that only separates two dropped regions is dropped with them, and
            # extra blanks in a run are dropped rather than fragmenting the selection.
            keep_blank = not previous_blank and bool(blocks) and blocks[-1].kind is not None
            if keep_blank:
                add(start, end, section)
            else:
                add(start, end, None, "blank")
            previous_blank = True
            prompt_continuation = False
            continue
        previous_blank = False

        summary = _SUMMARY.match(stripped)
        if summary:
            inner = re.sub(r"<[^>]+>", "", summary.group("inner")).strip()
            label = inner.casefold()
            if any(word in label for word in _TEMPLATE_TITLES):
                add(start, end, None, "template_prompt")
                template_block = True
            else:
                section = _kind_of_heading(label)
                add(start, end, section)
            prompt_continuation = False
            continue

        if _WRAPPER.match(stripped):
            if stripped.lower().startswith("<details"):
                in_details = True
            elif stripped.lower().startswith("</details"):
                in_details = False
                template_block = False
            add(start, end, None, "template_wrapper")
            prompt_continuation = False
            continue

        if _SEPARATOR.match(stripped) or _PING.match(stripped):
            add(start, end, None, "separator")
            prompt_continuation = False
            continue

        if _HEADING.match(stripped):
            text_only = re.sub(r"^\s*#{1,6}\s+", "", stripped).strip()
            if any(title in text_only.casefold() for title in _TEMPLATE_TITLES):
                add(start, end, None, "template_prompt")
            else:
                section = _kind_of_heading(stripped)
                add(start, end, section)
            prompt_continuation = False
            continue

        checkbox = _CHECKBOX.match(line.rstrip("\r\n"))
        if checkbox:
            label, rest = checkbox.group("label"), checkbox.group("rest")
            if _is_template_prompt(label, rest):
                add(start, end, None, "template_prompt")
                prompt_continuation = True
                continue
            add(start, end, "other" if in_details else section)
            prompt_continuation = False
            continue

        if prompt_continuation and line[:1].isspace() and not stripped.startswith(("-", "*", "#")):
            add(start, end, None, "template_prompt")
            continue

        prompt_continuation = False
        if _TEMPLATE_FOOTER.match(stripped):
            add(start, end, None, "template_prompt")
            continue
        if template_block and _TEMPLATE_HTML.match(stripped):
            # The checklist's own prose, inside the block its summary announced.
            add(start, end, None, "template_prompt")
            continue
        # Inside <details> the kind comes from the block's own <summary>; only an
        # unlabelled fold falls back to template_residual so it stays visible.
        add(start, end, section if not in_details or section != "other" else "template_residual")

    return blocks


def _sentences(text: str) -> list[tuple[int, int]]:
    edges = [0, *(m.end() for m in _SENTENCE_END.finditer(text)), len(text)]
    return [(a, b) for a, b in zip(edges, edges[1:], strict=False) if text[a:b].strip()]


def _paragraphs(text: str) -> list[tuple[int, int]]:
    spans, cursor = [], 0
    for match in _PARAGRAPH_BREAK.finditer(text):
        if cursor < match.start():
            spans.append((cursor, match.start()))
        cursor = match.end()
    if cursor < len(text):
        spans.append((cursor, len(text)))
    return spans or [(0, len(text))]


def _table_prefix(text: str, room: int) -> int | None:
    """Return the end of a complete table prefix, including the header and data."""
    lines = text.splitlines(keepends=True)
    if len(lines) < 2 or not _TABLE_SEPARATOR.fullmatch(lines[1].strip()):
        return None
    size = sum(map(len, lines[:2]))
    end = 0
    for line in lines[2:]:
        if "|" not in line or size + len(line) > room:
            break
        size += len(line)
        end = size
    return end


def measurement_comparisons(text: str, start: int, *, include_relative: bool = False) -> list[dict]:
    """Bind measured values to verbatim comparative sentences or headed tables."""
    comparisons = []
    for begin, end in _paragraphs(text):
        paragraph = text[begin:end]
        table_end = _table_prefix(paragraph, len(paragraph))
        if table_end and re.search(r"\d", paragraph[:table_end]):
            comparisons.append(
                {
                    "kind": "table",
                    "start": start + begin,
                    "end": start + begin + table_end,
                    "text": paragraph[:table_end],
                }
            )
        elif table_end is None:
            for a, b in _sentences(paragraph):
                sentence = paragraph[a:b]
                values = list(MEASURED_VALUE.finditer(sentence))
                paired = len(values) >= 2 and _COMPARISON.search(sentence)
                relative = (
                    include_relative
                    and not _PROJECTED_RESULT.search(sentence)
                    and any(_NAMED_COMPARATIVE.match(sentence, value.end()) for value in values)
                )
                if not (paired or relative):
                    continue
                offset = start + begin + a
                comparisons.append(
                    {
                        "kind": "sentence" if paired else "relative_delta",
                        "start": offset,
                        "end": start + begin + b,
                        "text": sentence,
                        "values": [
                            {**m.groupdict(), "start": offset + m.start(), "end": offset + m.end()}
                            for m in values
                        ],
                    }
                )
    return comparisons


def _units(text: str, room: int) -> list[tuple[int, int]]:
    """Prefer whole paragraphs, list items, and tables with their headings."""
    units: list[tuple[int, int]] = []
    for begin, end in _paragraphs(text):
        if end - begin <= room:
            units.append((begin, end))
            continue
        paragraph = text[begin:end]
        table_end = _table_prefix(paragraph, room)
        if table_end is not None:
            if table_end:
                units.append((begin, begin + table_end))
            continue
        items = [m.start() for m in _LIST_ITEM.finditer(paragraph)]
        if items:
            edges = sorted({0, *items, len(paragraph)})
            units.extend((begin + a, begin + b) for a, b in zip(edges, edges[1:], strict=False))
            continue
        if paragraph.lstrip().startswith("|"):
            continue
        units.extend((begin + a, begin + b) for a, b in _sentences(paragraph))
    return units


def _fit(text: str, room: int) -> list[tuple[int, int]]:
    """Unit ranges of ``text`` that fit in ``room``.

    Keep the section's opening statements. Omit a unit that crosses the boundary.

    A caveat that does not fit is *not* substituted for the opening statement: a limit
    quoted without the mechanism it limits reads as a different claim. It is dropped like any
    other over-budget text and shows up in ``omitted``.
    """
    if room <= 0:
        return []
    if len(text) <= room:
        return [(0, len(text))]
    spans = _units(text, room)
    chosen: list[tuple[int, int]] = []
    used = 0
    for begin, end in spans:
        size = end - begin
        if used + size <= room:
            chosen.append((begin, end))
            used += size
            continue
        break
    return sorted(chosen)


def prepare(
    body: str | None,
    repository: str,
    *,
    budget: int = DEFAULT_BUDGET,
    source_complete: bool | None = True,
) -> ScreenInput:
    """Select excerpts of ``body`` for screening. Pure, deterministic, replayable.

    ``source_complete`` is the caller's knowledge about the *source*, not about this
    selection: ``True`` when the archive can prove the body is whole, ``False`` when it
    proves it is not, ``None`` when it can prove neither. A production caller that has not
    compared the body against a detail response should pass ``None`` rather than assume
    completeness.
    """
    if budget < 0:
        raise ValueError("budget must not be negative")
    text = body or ""
    digest = _digest(text)
    if not text.strip():
        # Nothing to screen. A whitespace-only body still has length, so the whole range is
        # recorded as omitted rather than left unexplained.
        return ScreenInput(
            repository=repository,
            rule_version=RULE_VERSION,
            body_sha256=digest,
            body_chars=len(text),
            budget=budget,
            source_complete=source_complete,
            omitted=(OmittedRange(0, len(text), "blank"),) if text else (),
            material_state="absent",
        )

    blocks = _blocks(text)
    by_kind: dict[str, list[_Block]] = {}
    for block in blocks:
        if block.kind is not None:
            by_kind.setdefault(block.kind, []).append(block)
    present = sorted(by_kind, key=lambda kind: KIND_PRIORITY[kind])

    # Allocate each kind an allowance before selecting anything. A single greedy pass would
    # let a long summary consume the whole budget and drop the mechanism that follows it, so
    # every present kind first gets at most 1/n, then the unspent remainder is handed out in
    # priority order. Allowances are final before any fitting, which keeps every block
    # selected at most once and therefore keeps the tiling exact.
    sizes = {kind: sum(b.end - b.start for b in by_kind[kind]) for kind in present}
    share = budget // len(present) if present else 0
    allowance = {kind: min(sizes[kind], share) for kind in present}
    leftover = budget - sum(allowance.values())
    for kind in present:
        extra = min(sizes[kind] - allowance[kind], leftover)
        allowance[kind] += extra
        leftover -= extra

    selected: list[tuple[int, int, str]] = []
    for kind in present:
        room = allowance[kind]
        for block in by_kind[kind]:
            if room <= 0:
                break
            size = block.end - block.start
            if size <= room:
                selected.append((block.start, block.end, kind))
                room -= size
                continue
            if kind == "code":
                continue
            chunk = text[block.start : block.end]
            for begin, end in _fit(chunk, room):
                selected.append((block.start + begin, block.start + end, kind))
                room -= end - begin
            break

    selected.sort()
    segments: list[Segment] = []
    omitted: list[OmittedRange] = []

    def keep(start: int, end: int, kind: str) -> None:
        if segments and segments[-1].kind == kind and segments[-1].end == start:
            last = segments[-1]
            segments[-1] = Segment(
                segment_id=last.segment_id,
                kind=kind,
                text=text[last.start : end],
                start=last.start,
                end=end,
                sha256=_digest(text[last.start : end]),
            )
            return
        segments.append(
            Segment(
                segment_id=f"s{len(segments) + 1:02d}",
                kind=kind,
                text=text[start:end],
                start=start,
                end=end,
                sha256=_digest(text[start:end]),
            )
        )

    def drop(start: int, end: int, reason: str) -> None:
        if omitted and omitted[-1].reason == reason and omitted[-1].end == start:
            omitted[-1] = OmittedRange(omitted[-1].start, end, reason)
            return
        omitted.append(OmittedRange(start, end, reason))

    # Materialise per block, not per gap: a gap labelled with whichever block happens to
    # start it would collapse a whole template tail into one misleading reason.
    cursor = 0
    index = 0
    for block in blocks:
        pos = block.start
        while index < len(selected) and selected[index][1] <= block.start:
            index += 1
        scan = index
        while scan < len(selected) and selected[scan][0] < block.end:
            start, end, kind = selected[scan]
            start, end = max(start, block.start), min(end, block.end)
            if start > pos:
                drop(pos, start, block.reason or "over_budget")
            keep(start, end, kind)
            pos = end
            scan += 1
        if pos < block.end:
            drop(pos, block.end, block.reason or "over_budget")
        cursor = block.end
    if cursor < len(text):  # defensive: blocks tile the body, so this cannot happen
        drop(cursor, len(text), "over_budget")

    state: MaterialState = "complete"
    if any(item.reason == "over_budget" for item in omitted):
        state = "budget_truncated"
    elif not any(segment.kind in CORE_KINDS for segment in segments):
        # Prose under an unrecognised heading is still prose. Only a selection made purely
        # of template residue has nothing to screen.
        state = "unstructured" if any(s.kind == "other" for s in segments) else "template_only"
    elif source_complete is False:
        state = "source_truncated"
    elif source_complete is None:
        state = "source_unknown"
    return ScreenInput(
        repository=repository,
        rule_version=RULE_VERSION,
        body_sha256=digest,
        body_chars=len(text),
        budget=budget,
        source_complete=source_complete,
        segments=tuple(segments),
        omitted=tuple(omitted),
        material_state=state,
    )


def resolve_citation(
    screen: ScreenInput, segment_id: str, quote: str
) -> ResolvedCitation | CitationFailure:
    """Locate a model-supplied quote inside a named segment.

    The model returns an ID and a verbatim string; offsets and the digest are produced
    here, so a fabricated coordinate can never enter a receipt.
    """
    if not quote:
        return CitationFailure(segment_id, "empty_quote")
    segment = screen.segment(segment_id)
    if segment is None:
        return CitationFailure(segment_id, "segment_not_found")
    index = segment.text.find(quote)
    if index < 0:
        return CitationFailure(segment_id, "quote_not_found")
    start = segment.start + index
    return ResolvedCitation(
        segment_id=segment_id,
        quote=quote,
        start=start,
        end=start + len(quote),
        sha256=_digest(quote),
        occurrences=segment.text.count(quote),
    )


def partition_ok(body: str, screen: ScreenInput) -> bool:
    """Re-derive the tiling from the outside: kept union omitted must equal the body."""
    spans: list[tuple[int, int, Segment | None]] = [
        *[(s.start, s.end, s) for s in screen.segments],
        *[(o.start, o.end, None) for o in screen.omitted],
    ]
    spans.sort(key=lambda item: item[0])
    cursor = 0
    for start, end, segment in spans:
        if start != cursor or end <= start:
            return False
        if segment is not None and body[start:end] != segment.text:
            return False
        cursor = end
    return cursor == len(body)


def from_segments(segments: object) -> ScreenInput:
    """Rebuild a selection from its serialised segments.

    Screening receipts are validated in a different process from the one that prepared the
    input, so citation lookup cannot rely on the original object. Only the segments matter
    for that: they carry the absolute offsets the citation resolver needs.
    """
    built = tuple(
        Segment(
            segment_id=entry["id"],
            kind=entry["kind"],
            text=entry["text"],
            start=entry["start"],
            end=entry["end"],
            sha256=entry["sha256"],
        )
        for entry in segments or ()
    )
    return ScreenInput(
        repository="",
        rule_version=RULE_VERSION,
        body_sha256="0" * 64,
        body_chars=built[-1].end if built else 0,
        budget=sum(len(segment.text) for segment in built),
        source_complete=True,
        segments=built,
        material_state="complete",
    )
