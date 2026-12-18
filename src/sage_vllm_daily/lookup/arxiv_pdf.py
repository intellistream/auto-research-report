"""Replay whole pages from archived arXiv PDF bytes; no acquisition or models."""

from __future__ import annotations

import io
import re


def read_pages(body: bytes, fragments: list[str] | None, *, max_pages: int | None = None):
    if not body.startswith(b"%PDF-"):
        raise ValueError("Source PDF has no PDF header")
    if fragments is not None and (
        not isinstance(fragments, list)
        or not fragments
        or any(
            not isinstance(fragment, str) or not re.fullmatch(r"page=[1-9]\d*", fragment)
            for fragment in fragments
        )
        or len(fragments) != len(set(fragments))
    ):
        raise ValueError("PDF source selections must be unique whole physical pages")
    try:
        import pypdf
    except ImportError as error:
        raise ValueError("PDF source replay requires the pinned report dependencies") from error

    reader = pypdf.PdfReader(io.BytesIO(body))
    if reader.is_encrypted or not reader.pages:
        raise ValueError("PDF source is encrypted or has no pages")
    if max_pages is not None and len(reader.pages) > max_pages:
        raise ValueError("PDF physical page budget exceeded")
    if fragments is None:
        fragments = [f"page={number}" for number in range(1, len(reader.pages) + 1)]
    numbers = [int(fragment.removeprefix("page=")) for fragment in fragments]
    if any(number > len(reader.pages) for number in numbers):
        raise ValueError("Selected physical PDF page is missing")

    def page_text(number):
        # Plain extraction retains the rotated arXiv version watermark. Layout
        # mode can omit it, and selected pages must not be clipped or rewritten.
        text = reader.pages[number - 1].extract_text((0, 90, 180, 270))
        return " ".join((text or "").split())

    first = page_text(1)
    metadata_title = reader.metadata.title if reader.metadata else None
    return (
        first,
        {fragment: page_text(number) for fragment, number in zip(fragments, numbers, strict=True)},
        {
            "parser": "pypdf.PdfReader/plain-all-orientations",
            "parser_version": pypdf.__version__,
            "physical_page_count": len(reader.pages),
            "selected_physical_pages": numbers,
            "metadata_title": metadata_title or "",
        },
    )


def _topic_title_lines(body):
    """Extra identity data only; never change the default page receipts."""
    import pypdf

    raw = pypdf.PdfReader(io.BytesIO(body)).pages[0].extract_text((0, 90, 180, 270)) or ""
    return [line.strip() for line in raw.splitlines() if line.strip()][:40]


def _worker():
    """Private bounded subprocess entry point; the parent enforces wall time."""
    import json
    import os
    import sys
    from pathlib import Path

    if os.name != "nt":
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (20, 20))
        # macOS rejects RLIMIT_AS; the parent still bounds bytes, pages and time.
        if sys.platform != "darwin":
            resource.setrlimit(resource.RLIMIT_AS, (768 * 1024**2, 768 * 1024**2))
    try:
        result = {
            "result": read_pages(Path(sys.argv[1]).read_bytes(), None, max_pages=int(sys.argv[3]))
        }
        if "--title-lines" in sys.argv[4:] and not result["result"][2]["metadata_title"]:
            result["result"][2]["first_page_lines"] = _topic_title_lines(
                Path(sys.argv[1]).read_bytes()
            )
    except Exception as error:
        result = {"error": type(error).__name__}
    Path(sys.argv[2]).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    _worker()
