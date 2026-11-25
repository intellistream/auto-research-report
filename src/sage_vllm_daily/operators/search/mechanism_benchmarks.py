"""Bind a unique, explicitly local comparison to its original scope heading."""

import hashlib
import re

from sage_vllm_daily.editorial.tables import _MD, _markdown_tables

_LOCAL_SCOPE = re.compile(
    r"\b(?:micro[- ]?benchmark\w*|(?:operator|kernel|allocation|projection)[- ]only)\b",
    re.I,
)
_SERVICE_SCOPE = re.compile(
    r"\b(?:end.to.end|e2e|serv(?:e|ing|ice)|TTFT|TPOT|ITL|tok/s|req/s|throughput)\b",
    re.I,
)
_BASELINE = re.compile(r"^\s*(?:before|baseline|main)\b", re.I)
_CHANGED = re.compile(r"^\s*(?:after|patched|(?:this\s+)?PR)\b", re.I)
_TIME_UNIT = re.compile(r"\b(?:ms|us|µs|μs|ns|seconds?|secs?)\b", re.I)


def local_comparison(body, response_id, source_field):
    """Return the original heading and all rows, or nothing when the scope is ambiguous."""
    offsets = [0]
    for line in body.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    headings = {
        offsets[token.map[0]]: offsets[token.map[1]]
        for token in _MD.parse(body)
        if token.type == "heading_open" and token.map
    }
    excerpts = []
    for table in _markdown_tables(body):
        if table.format != "markdown" or table.errors or len(table.rows) < 2 or not table.headings:
            continue
        if not _LOCAL_SCOPE.search(table.headings[-1]) or any(
            _SERVICE_SCOPE.search(h) for h in table.headings
        ):
            continue
        headers = [cell.text for cell in table.rows[0].cells]
        if (
            not any(_BASELINE.search(label) for label in headers)
            or not any(_CHANGED.search(label) for label in headers)
            or not any(_TIME_UNIT.search(label) for label in headers)
            or any(_SERVICE_SCOPE.search(label) for label in headers)
            or any(len(row.cells) != len(headers) for row in table.rows[1:])
        ):
            continue
        start, end = offsets[table.start - 1], offsets[table.end]
        head = max((offset for offset in headings if offset < start), default=None)
        if (
            head is None
            or end - start > 1500
            or not _LOCAL_SCOPE.search(body[head : headings[head]])
        ):
            continue
        if excerpts:
            return []
        excerpts = [
            {
                "id": ident,
                "kind": kind,
                "text": body[a:b],
                "start": a,
                "end": b,
                "response_id": response_id,
                "source_field": source_field,
                "sha256": hashlib.sha256(body[a:b].encode()).hexdigest(),
            }
            for ident, kind, a, b in (
                ("local-scope", "isolated_benchmark_heading", head, headings[head]),
                ("local-table", "isolated_benchmark_table", start, end),
            )
        ]
    return excerpts
