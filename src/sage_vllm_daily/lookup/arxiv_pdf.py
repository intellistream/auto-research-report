"""Replay whole pages from archived arXiv PDF bytes; no acquisition or models."""

from __future__ import annotations

import io
import re


def read_pages(body: bytes, fragments: list[str]):
    if not body.startswith(b"%PDF-"):
        raise ValueError("Source PDF has no PDF header")
    if (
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
