"""Portable, deterministic paper reader selection; mirrored into the deploy gate."""

import re
from urllib.parse import unquote, urlsplit

PAPER_READER_SOURCE_CHARACTERS = 32000
PAPER_READER_SELECTION_VERSION = "paper-reader-blocks/1"


def select_paper_reader_blocks(items, arxiv_id, version, *, budget=PAPER_READER_SOURCE_CHARACTERS):
    """Validate every block, then select whole blocks in archive order."""
    if not isinstance(version, str) or not re.fullmatch(r"v[1-9]\d*", version):
        raise ValueError("reader_paper_version_required")
    sources, omitted, seen, total = {}, [], set(), 0
    expected = arxiv_id + version
    for item in items:
        if item["item_id"].startswith("arxiv_unavailable:") or not item["text"].strip():
            continue
        if item["source_type"] not in {"arxiv_abstract", "arxiv_section", "arxiv_table"}:
            raise ValueError("reader_paper_source_type_invalid")
        locator = urlsplit(item["locator"])
        kind, separator, identifier = unquote(locator.path).lstrip("/").partition("/")
        if (
            locator.scheme not in {"http", "https"}
            or locator.hostname not in {"arxiv.org", "www.arxiv.org"}
            or locator.username
            or locator.password
            or not separator
            or kind not in {"abs", "html", "pdf"}
            or identifier.removesuffix(".pdf") != expected
        ):
            raise ValueError("reader_paper_source_version_mismatch")
        identity = (item["source_type"], item["locator"], item["text"])
        if identity in seen:
            continue
        seen.add(identity)
        source_id = item["item_id"] + " | " + item["locator"]
        if source_id in sources or any(row["source_id"] == source_id for row in omitted):
            raise ValueError("reader_paper_source_id_duplicate")
        size = len(source_id) + len(item["text"])
        if total + size > budget:
            omitted.append(
                {
                    "source_id": source_id,
                    "characters": len(item["text"]),
                    "reason": "evidence_budget",
                }
            )
        else:
            sources[source_id] = item["text"]
            total += size
    return {
        "schema_version": PAPER_READER_SELECTION_VERSION,
        "sources": sources,
        "omitted_blocks": omitted,
    }
