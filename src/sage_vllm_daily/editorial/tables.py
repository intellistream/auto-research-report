"""Compile Markdown/HTML tables without model-written numbers or inferred pairings.

Adapters retain physical source positions, raw cells and spans. Unsupported or
ragged layouts remain archived with issues; numeric observations are emitted only
for layouts whose dimension columns are explicit in the small declared vocabulary.
"""

import hashlib
import re
from dataclasses import dataclass, field
from decimal import Decimal
from html.parser import HTMLParser

from markdown_it import MarkdownIt

from sage_vllm_daily.contracts.editorial import EditorialIssue, SourceCatalog, SourceRef
from sage_vllm_daily.contracts.tables import (
    NumericAtom,
    TableCell,
    TableCompilation,
    TableDocument,
    TableObservation,
    TableRow,
)
from sage_vllm_daily.schemas import EvidenceItem

_MD = MarkdownIt("commonmark").enable("table")
_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_UNIT = r"(?:tokens/s|token/s|tok/s|req/s|GiB|MiB|KiB|GB|MB|KB|ms|us|µs|μs|ns|s|%|×|x)"
_ATOM = re.compile(rf"\s*(?P<number>{_NUMBER})\s*(?P<unit>{_UNIT})?\s*")
_HEADER_UNIT = re.compile(rf"(?<![\w])({_UNIT})(?![\w])")
_DIMENSIONS = {
    "case",
    "model",
    "workload",
    "metric",
    "benchmark",
    "test",
    "configuration",
    "config",
    "images per call",
    "batch",
    "batch size",
    "batch_size",
    "concurrency",
    "input length",
    "output length",
    "scenario",
    "模型",
    "指标",
    "场景",
    "负载",
}
_EXTRA_DIMENSIONS = {"requests", "num requests", "num_requests", "请求数"}
_IMPORT_TIME_HEADER = re.compile(
    r"-x importtime,\s*cpu,\s*(?P<unit>ns|us|µs|μs|ms|s)\s+\((?P<runs>[1-9]\d?) runs?\)"
)


@dataclass
class _Cell:
    raw: str
    text: str
    start: int
    end: int
    header: bool = False
    rowspan: int = 1
    colspan: int = 1


@dataclass
class _Row:
    start: int
    end: int
    cells: list[_Cell] = field(default_factory=list)


@dataclass
class _Table:
    start: int
    end: int
    format: str
    rows: list[_Row] = field(default_factory=list)
    headings: list[str] = field(default_factory=list)
    captions: list[tuple[int, int]] = field(default_factory=list)
    notes: list[tuple[int, int]] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)


def _plain(raw: str) -> str:
    children = _MD.parseInline(raw)[0].children or []
    if any(c.type in {"html_inline", "image"} for c in children):
        return raw.strip()
    return "".join(
        "\n" if c.type in {"softbreak", "hardbreak"} else c.content
        for c in children
        if c.type in {"text", "code_inline", "softbreak", "hardbreak"}
    ).strip()


def _split_row(line: str) -> list[str]:
    """Retain original escapes while auditing GFM's unescaped-pipe cell count."""
    cells, start, escapes = [], 0, 0
    for index, char in enumerate(line):
        if char == "|" and escapes % 2 == 0:
            cells.append(line[start:index].strip())
            start = index + 1
        escapes = escapes + 1 if char == "\\" else 0
    cells.append(line[start:].strip())
    if line.lstrip().startswith("|"):
        cells.pop(0)
    if line.rstrip().endswith("|") and not cells[-1]:
        cells.pop()
    return cells


def _markdown_tables(text: str):
    tokens, lines = _MD.parse(text), text.splitlines()
    result, paragraphs, sections, heading_events = [], [], [], []
    current = None
    level = None
    html_lines = set()
    for token in tokens:
        if token.type == "html_block" and token.map:
            html_lines.update(range(token.map[0], token.map[1]))
        if token.type == "heading_open":
            level = int(token.tag[1:])
        elif token.type == "table_open":
            current = _Table(
                token.map[0] + 1,
                token.map[1],
                "markdown",
                headings=[value for _, value in sections],
            )
        elif token.type == "tr_open" and current is not None:
            start, end = token.map[0] + 1, token.map[1]
            raw_cells = _split_row(lines[start - 1])
            for raw in raw_cells:
                children = _MD.parseInline(raw)[0].children or []
                if any(c.type in {"html_inline", "image"} for c in children):
                    current.errors.append(
                        (
                            "table_unsupported_inline",
                            f"Line {start} contains unsupported inline HTML/image structure; raw content retained",
                        )
                    )
            current.rows.append(
                _Row(
                    start,
                    end,
                    [
                        _Cell(
                            raw,
                            _plain(raw.replace(r"\|", "|")),
                            start,
                            end,
                            header=not current.rows,
                        )
                        for raw in raw_cells
                    ],
                )
            )
        elif token.type == "table_close":
            result.append(current)
            current = None
        elif token.type == "inline" and current is None:
            if level is not None:
                sections = [(lev, value) for lev, value in sections if lev < level]
                sections.append((level, _plain(token.content)))
                heading_events.append((token.map[0] + 1, [value for _, value in sections]))
                level = None
            elif token.map:
                paragraphs.append((token.map[0] + 1, token.map[1]))
    html = _HTMLTables(text)
    html.feed("\n".join(line if index in html_lines else "" for index, line in enumerate(lines)))
    html.close()
    for table in html.tables:
        ancestors = [path for line, path in heading_events if line < table.start]
        table.headings = ancestors[-1] if ancestors else []
    result.extend(html.tables)
    for table in result:
        before = [p for p in paragraphs if p[1] < table.start]
        after = [p for p in paragraphs if p[0] > table.end]
        # Only adjacent prose, never a paragraph across another table/heading.
        if before and all(not line.strip() for line in lines[before[-1][1] : table.start - 1]):
            table.captions.insert(0, before[-1])
        if after and all(not line.strip() for line in lines[table.end : after[0][0] - 1]):
            table.notes.append(after[0])
    return sorted(result, key=lambda t: t.start)


class _HTMLTables(HTMLParser):
    """A deliberately narrow table adapter: spans yes, nested/implicit repair no."""

    def __init__(self, original: str):
        super().__init__(convert_charrefs=True)
        self.original = original
        self.lines = original.splitlines(keepends=True)
        self.offsets = [0]
        for line in self.lines:
            self.offsets.append(self.offsets[-1] + len(line))
        self.tables: list[_Table] = []
        self.current: _Table | None = None
        self.row: _Row | None = None
        self.cell: _Cell | None = None
        self.cell_offset = 0
        self.depth = 0
        self.caption_start = None

    def _error(self, message):
        self.current.errors.append(("table_unsupported_html", message))

    def _position(self):
        line, column = self.getpos()
        return self.offsets[line - 1] + column

    def handle_starttag(self, tag, attrs):
        line = self.getpos()[0]
        if tag == "table":
            self.depth += 1
            if self.current is not None:
                self._error("Nested HTML table requires an explicit adapter; values not inferred")
            else:
                self.current = _Table(line, line, "html")
            return
        if self.current is None or self.depth != 1:
            return
        if tag == "tr":
            if self.row is not None:
                self._error("Unclosed HTML row")
            self.row = _Row(line, line)
            self.current.rows.append(self.row)
        elif tag in {"td", "th"}:
            if self.row is None or self.cell is not None:
                self._error("Cell outside a row or unclosed cell")
                return
            attr = dict(attrs)
            spans = []
            for name in ("rowspan", "colspan"):
                value = attr.get(name, "1")
                if not value or not value.isdigit() or not 1 <= int(value) <= 1000:
                    self._error("Unsupported HTML span (must be an integer in 1..1000)")
                    value = "1"
                spans.append(int(value))
            self.cell = _Cell("", "", line, line, tag == "th", *spans)
            self.cell_offset = self._position() + len(self.get_starttag_text())
            self.row.cells.append(self.cell)
        elif tag == "caption":
            self.caption_start = line
        elif tag in {"br", "p"} and self.cell is not None:
            self.cell.text += " "
        elif tag not in {
            "thead",
            "tbody",
            "tfoot",
            "span",
            "b",
            "strong",
            "i",
            "em",
            "code",
            "a",
            "p",
            "br",
        }:
            self._error(f"Unsupported HTML element <{tag}> inside table")

    def handle_endtag(self, tag):
        if self.current is None:
            return
        line = self.getpos()[0]
        if tag == "table":
            self.depth -= 1
            if self.depth == 0:
                if self.row is not None or self.cell is not None:
                    self._error("Unclosed HTML row or cell")
                self.current.end = line
                self.tables.append(self.current)
                self.current = self.row = self.cell = None
            return
        if self.depth != 1:
            return
        if tag in {"td", "th"} and self.cell is not None:
            self.cell.raw = self.original[self.cell_offset : self._position()].strip()
            self.cell.text = self.cell.text.strip()
            self.cell.end = line
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.cell is not None:
                self._error("Unclosed HTML cell")
            self.row.end = line
            self.row = None
        elif tag == "caption" and self.caption_start is not None:
            self.current.captions.append((self.caption_start, line))
            self.caption_start = None
        elif tag == "p" and self.cell is not None:
            self.cell.text += " "

    def handle_data(self, data):
        if self.cell is not None and self.depth == 1:
            self.cell.text += data

    def close(self):
        super().close()
        if self.current is not None:
            self._error("Truncated HTML table")
            self.current.end = max(self.current.start, len(self.lines))
            self.tables.append(self.current)
            self.current = None


def _unique_refs(refs):
    return list({ref.source_id: ref for ref in refs}.values())


def _header_unit(text):
    values = {_canonical_unit(value) for value in _HEADER_UNIT.findall(text)}
    return next(iter(values)) if len(values) == 1 else None


def _import_time_layout(column_paths):
    if len(column_paths) == 3 and [
        [part.casefold() for part in path] for path in column_paths[1:]
    ] == [["main"], ["this pr"]]:
        return _IMPORT_TIME_HEADER.fullmatch(" ".join(column_paths[0]).casefold())
    return None


def _canonical_unit(unit):
    return "×" if unit in {"x", "×"} else unit


def _atoms(text):
    """Parse atoms separated by slash, protecting the slash inside a known unit."""
    values, offset = [], 0
    while offset < len(text):
        match = _ATOM.match(text, offset)
        if match is None:
            return None
        value = Decimal(match["number"])
        if not value.is_finite():
            return None
        values.append(
            NumericAtom(value=value, unit=_canonical_unit(match["unit"]), raw=match[0].strip())
        )
        offset = match.end()
        if offset == len(text):
            return values
        if text[offset] != "/":
            return None
        offset += 1
        if not text[offset:].strip():
            return None
    return None


def _syntax(text):
    if not text.strip():
        return "empty", [], [], []
    parts = re.split(r"\s*(?:→|->)\s*", text)
    if len(parts) == 2:
        left, right = _atoms(parts[0]), _atoms(parts[1])
        if left and right:
            return "comparison", left, right, []
    atoms = _atoms(text)
    if atoms:
        kind = "sequence" if len(atoms) > 1 else "ratio" if atoms[0].unit == "×" else "single"
        return kind, [], [], atoms
    interval = re.fullmatch(
        rf"\s*({_NUMBER}\s*(?:{_UNIT})?)\s*(?:[-–—]|\.\.|to)\s*({_NUMBER}\s*(?:{_UNIT})?)\s*", text
    )
    if interval:
        left, right = _atoms(interval[1]), _atoms(interval[2])
        if left and right:
            return "interval", [], [], left + right
    return "unparsed", [], [], []


def _units(left, right, values, inherited):
    atoms = left + right + values
    explicit = {a.unit for a in atoms if a.unit is not None}
    # A common explicit cell suffix applies to the whole value expression.
    chosen = next(iter(explicit)) if len(explicit) == 1 else inherited
    for atom in atoms:
        if atom.unit is None:
            atom.unit = chosen or inherited
    units = {a.unit for a in atoms if a.unit is not None}
    conflict = len(units) > 1 or bool(
        inherited and explicit and explicit != {inherited} and explicit != {"×"}
    )
    return (next(iter(units)) if len(units) == 1 else inherited if not atoms else None), conflict


def compile_tables(items: list[EvidenceItem], catalog: SourceCatalog) -> TableCompilation:
    """Compile captured text with evidence taken exclusively from the given catalog."""
    result = TableCompilation()
    seen = set()
    for item in items:
        version = hashlib.sha256(item.text.encode("utf-8")).hexdigest()
        key = (item.item_id, item.locator, version)
        if key in seen:
            continue
        seen.add(key)
        lines = item.text.splitlines()
        blocks = {
            b.line_start: b
            for b in catalog.blocks
            if b.item_id == item.item_id
            and b.locator == item.locator
            and b.line_start == b.line_end
            and b.line_start <= len(lines)
            and b.text == lines[b.line_start - 1]
        }

        def refs(start, end):
            return [
                SourceRef(source_id=blocks[i].source_id, quote=blocks[i].text)
                for i in range(start, end + 1)
                if i in blocks
            ]

        for table_index, raw in enumerate(_markdown_tables(item.text), 1):
            identity = hashlib.sha256(
                (item.item_id + "\0" + item.locator + "\0" + version).encode()
            ).hexdigest()[:16]
            table_id = f"{identity}:T{raw.start}:{table_index}"

            def issue(code, message, cell_id=None):
                result.issues.append(
                    EditorialIssue(
                        issue_id=f"{cell_id or table_id}:{code}:{len(result.issues) + 1}",
                        target_field="performance",
                        code=code,
                        message=f"{table_id}: {message}",
                    )
                )

            table_refs = refs(raw.start, raw.end)
            document = TableDocument(
                table_id=table_id,
                item_id=item.item_id,
                locator=item.locator,
                format=raw.format,
                document_version=version,
                group_ids=list(
                    dict.fromkeys(
                        blocks[i].group_id for i in range(raw.start, raw.end + 1) if i in blocks
                    )
                ),
                source_ids=[r.source_id for r in table_refs],
                line_start=raw.start,
                line_end=raw.end,
                heading_path=raw.headings,
                column_paths=[],
                header_cells=[],
                rows=[],
                caption=_unique_refs([r for start, end in raw.captions for r in refs(start, end)]),
                notes=_unique_refs([r for start, end in raw.notes for r in refs(start, end)]),
                evidence=table_refs,
            )
            result.tables.append(document)
            if item.truncated:
                issue(
                    "table_truncated_source",
                    "Captured source is truncated; completeness is unknown",
                )
            if any(lines[i - 1].strip() and i not in blocks for i in range(raw.start, raw.end + 1)):
                issue(
                    "table_source_missing",
                    "Physical table lines are absent or mismatched in SourceCatalog",
                )
                document.supported = False
            for code, message in raw.errors:
                issue(code, message)
                document.supported = False
            if not raw.rows:
                issue("table_unknown_layout", "Table has no explicit rows")
                document.supported = False
                continue
            header_count = 0
            for row in raw.rows:
                if row.cells and all(c.header for c in row.cells):
                    header_count += 1
                else:
                    break
            if not header_count:
                issue("table_unknown_layout", "Table requires explicit column headers")
                document.supported = False
            grid, width = {}, 0
            for row_index, row in enumerate(raw.rows):
                column = 0
                cells = []
                for cell in row.cells:
                    while (row_index, column) in grid:
                        column += 1
                    out = TableCell(
                        cell_id=f"{table_id}:r{row_index - header_count + 1 if row_index >= header_count else 'h' + str(row_index + 1)}:c{column + 1}",
                        row=max(0, row_index - header_count + 1),
                        column=column + 1,
                        rowspan=cell.rowspan,
                        colspan=cell.colspan,
                        is_header=cell.header,
                        line_start=cell.start,
                        line_end=cell.end,
                        raw_cell=cell.raw,
                        text=cell.text,
                        evidence=refs(cell.start, cell.end),
                    )
                    cells.append(out)
                    for ri in range(row_index, row_index + cell.rowspan):
                        for ci in range(column, column + cell.colspan):
                            if (ri, ci) in grid or ri >= len(raw.rows):
                                issue("table_unsupported_html", "Overlapping or out-of-bounds span")
                                document.supported = False
                            grid[(ri, ci)] = out
                    column += cell.colspan
                if row_index < header_count:
                    document.header_cells.extend(cells)
                    width = max(width, column)
                else:
                    document.rows.append(
                        TableRow(
                            row=row_index - header_count + 1,
                            line_start=row.start,
                            line_end=row.end,
                            cells=cells,
                        )
                    )
            for ri in range(len(raw.rows)):
                actual = {ci for row_i, ci in grid if row_i == ri}
                if actual != set(range(width)):
                    issue(
                        "table_irregular_row",
                        f"Row {ri + 1} has {len(actual)} cells; header has {width}",
                    )
                    document.supported = False
            for column in range(width):
                header_cells = list(
                    {
                        grid[(ri, column)].cell_id: grid[(ri, column)]
                        for ri in range(header_count)
                        if (ri, column) in grid
                    }.values()
                )
                document.column_paths.append([c.text for c in header_cells if c.text])
            for row in document.rows:
                for cell in row.cells:
                    cell.header_path = (
                        document.column_paths[cell.column - 1] if cell.column <= width else []
                    )
            first_header = (
                " ".join(document.column_paths[0]).casefold() if document.column_paths else ""
            )
            import_timing = _import_time_layout(document.column_paths)
            if first_header not in _DIMENSIONS and import_timing is None:
                issue(
                    "table_unknown_layout",
                    "First column is not a declared row dimension; layout needs binding",
                )
                document.supported = False
            dimensions = [0] + [
                i
                for i, path in enumerate(document.column_paths)
                if i and " ".join(path).casefold() in _DIMENSIONS | _EXTRA_DIMENSIONS
            ]
            dimension_names = [" ".join(document.column_paths[i]).casefold() for i in dimensions]
            if len(set(dimension_names)) != len(dimension_names):
                issue(
                    "table_unknown_layout",
                    "Duplicate dimension headers cannot identify conditions uniquely",
                )
                document.supported = False
            for ri, raw_row in enumerate(raw.rows[:header_count]):
                if any(ri + c.rowspan > header_count for c in raw_row.cells):
                    issue("table_unsupported_html", "Header span crosses into data rows")
                    document.supported = False
            for row in document.rows:
                for cell in row.cells:
                    if cell.colspan != 1 or (
                        cell.rowspan != 1 and cell.column - 1 not in dimensions
                    ):
                        issue(
                            "table_unsupported_html",
                            "Numeric or column span covers multiple conditions/metrics",
                            cell.cell_id,
                        )
                        document.supported = False
            if not document.supported:
                continue
            metric_columns = [i for i in range(width) if i not in dimensions]
            arm_names = [
                re.sub(rf"\s*(?:\({_UNIT}\)|{_UNIT})$", "", " ".join(document.column_paths[i]))
                .strip()
                .casefold()
                for i in metric_columns
            ]
            explicit_pair = arm_names == ["before", "after"]
            for row in document.rows:
                grid_index = header_count + row.row - 1
                row.row_dimensions = {
                    " ".join(document.column_paths[i]): grid[(grid_index, i)].text
                    for i in dimensions
                }
                dim_refs = [r for i in dimensions for r in grid[(grid_index, i)].evidence]
                for column in metric_columns:
                    cell = grid[(grid_index, column)]
                    if explicit_pair and column == metric_columns[1]:
                        continue
                    label = " ".join(document.column_paths[column])
                    related = [cell.cell_id]
                    raw_cell, text = cell.raw_cell, cell.text
                    evidence = cell.evidence + dim_refs
                    inherited = _header_unit(label) or (
                        import_timing["unit"] if import_timing else None
                    )
                    kind, left, right, values = _syntax(text)
                    pair_conflict = False
                    if explicit_pair:
                        after = grid[(grid_index, metric_columns[1])]
                        left, right = _atoms(cell.text), _atoms(after.text)
                        kind = "comparison" if left and right else "unparsed"
                        left, right, values = left or [], right or [], []
                        if kind == "unparsed":
                            left, right = [], []
                        related.append(after.cell_id)
                        label = grid[(grid_index, 0)].text
                        inherited = _header_unit(label)
                        _, left_conflict = _units(
                            [],
                            [],
                            left,
                            _header_unit(" ".join(document.column_paths[column])) or inherited,
                        )
                        _, right_conflict = _units(
                            [],
                            [],
                            right,
                            _header_unit(" ".join(document.column_paths[metric_columns[1]]))
                            or inherited,
                        )
                        pair_conflict = left_conflict or right_conflict
                        text, raw_cell = (
                            f"{cell.text} → {after.text}",
                            f"{cell.raw_cell} → {after.raw_cell}",
                        )
                        evidence += after.evidence
                    evidence += [r for c in document.header_cells for r in c.evidence]
                    unit, conflict = _units(left, right, values, inherited)
                    conflicting_header = len(set(_HEADER_UNIT.findall(label))) > 1 and unit != "×"
                    if conflict or conflicting_header or pair_conflict:
                        issue(
                            "table_unit_conflict",
                            f"Explicit and inherited units conflict in {text!r}",
                            cell.cell_id,
                        )
                    if kind == "unparsed":
                        issue(
                            "table_unparsed_value",
                            f"Unsupported value syntax {text!r}; raw text preserved",
                            cell.cell_id,
                        )
                    if import_timing and (
                        len(values) != int(import_timing["runs"])
                        or int(import_timing["runs"]) > 64
                        or unit != import_timing["unit"]
                    ):
                        issue(
                            "table_repetition_mismatch",
                            "Timing cell does not match the declared unit and number of runs",
                            cell.cell_id,
                        )
                    result.observations.append(
                        TableObservation(
                            cell_id=cell.cell_id,
                            related_cell_ids=related,
                            table_id=table_id,
                            item_id=item.item_id,
                            row=row.row,
                            column=cell.column,
                            label=label or "unlabelled",
                            header_path=cell.header_path,
                            row_dimensions=row.row_dimensions,
                            raw_cell=raw_cell,
                            text=text,
                            kind=kind,
                            left=left,
                            right=right,
                            values=values,
                            unit=unit,
                            evidence=_unique_refs(evidence),
                        )
                    )
    return result


def repeated_import_results(compilation):
    """Bind the explicitly labeled CPU import-time rows, preserving both arm orders."""
    from sage_vllm_daily.editorial.protected_results import (
        ReadingSeries,
        RepeatedComparison,
        ResultUnit,
    )

    tables = {}
    cells = {(o.table_id, o.row, o.column): o for o in compilation.observations}
    for table in compilation.tables:
        layout = _import_time_layout(table.column_paths)
        if layout is None or int(layout["runs"]) < 2:
            continue
        results = []
        for row in table.rows:
            baseline, candidate = (cells[table.table_id, row.row, n] for n in (2, 3))
            row_label = row.cells[0].text
            subject, separator, qualifier = row_label.rpartition(" ")
            metric = {"cumulative": "累计导入耗时", "total": "总导入耗时"}.get(qualifier)
            unit_id = f"{table.table_id}:runs:{row.row}"
            results.append(
                ResultUnit(
                    kind="repeated_comparison",
                    unit_id=unit_id,
                    context_id=f"unit:{unit_id}",
                    subject=subject if separator and metric else row_label,
                    metric=metric or "导入耗时",
                    conditions=[f"CPU 上用 `-X importtime` 重复测量（{layout['runs']} 次）"],
                    source_refs=[
                        SourceRef(source_id=table.item_id, quote=quote)
                        for quote in dict.fromkeys(
                            ref.quote for ref in baseline.evidence + candidate.evidence
                        )
                    ],
                    repeated=RepeatedComparison(
                        unit=layout["unit"],
                        baseline=ReadingSeries(
                            label=baseline.label, values=[a.value for a in baseline.values]
                        ),
                        candidate=ReadingSeries(
                            label=candidate.label, values=[a.value for a in candidate.values]
                        ),
                    ),
                )
            )
        if results:
            tables[table.table_id] = results
    return tables
