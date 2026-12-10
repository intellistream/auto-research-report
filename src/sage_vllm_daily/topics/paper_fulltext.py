"""Bounded same-version arXiv core sections for topic evidence reading."""

import re
import time
import unicodedata

from sage_vllm_daily.lookup.arxiv import (
    ArxivError,
    ArxivSourceIntegrityError,
    fetch_fixed_version_sources,
)

FULLTEXT_SECONDS = 90
PAPER_SECONDS = 10
FULLTEXT_CHARS = 24000
CORE_SECTION = re.compile(
    r"method|design|architect|approach|implement|experiment|evaluat|result|limitation|discussion",
    re.I,
)


def normalize_paper_title(value):
    """Normalize typography only; ordered words and every number stay binding."""
    value = unicodedata.normalize("NFKC", value).casefold()
    value = re.sub(
        r"^\s*\[?(?:arxiv:\s*)?\d{4}\.\d{4,5}(?:v\d+)?\]?\s*"
        r"(?:\[[a-z.\-]+\]\s*)?(?:\d{1,2}\s+[a-z]{3}\s+\d{4}\s*)?[:\-]?\s*",
        "",
        value,
    )
    value = re.sub(r"\\(?:textsc|textbf|textrm|mathrm|mathcal)\{([^{}]+)\}", r"\1", value)
    value = re.sub(r"\$\^\{?([a-z0-9]+)\}?\$", r"\1", value)
    value = re.sub(r"\^\{?([a-z0-9]+)\}?", r"\1", value)
    # A numeric decimal/version separator is not interchangeable with a
    # numeric range. Non-numeric GPU--CPU typography still separates words.
    value = re.sub(r"(?<=\d)[\-\u2010-\u2015\u2212]+(?=\d)", "-", value)
    return " ".join(re.findall(r"[^\W_]+|(?<=\d)[.\-](?=\d)|[+#*=<>]", value))


def acquire_paper_fulltext(papers, client, deadline, *, progress=None):
    """Read at most ten candidate papers; one failure cannot discard its peers.

    The existing fixed-version reader supplies HTML with PDF fallback, identity
    checks, byte caps and a killed/reaped PDF parser subprocess. Acquisition has
    its own 20-request cap and leaves time for synthesis/review. Four reserve
    papers allow acquisition or reading downgrades to be replaced offline.
    """
    expires = min(time.monotonic() + FULLTEXT_SECONDS, deadline.expires - 30)
    requests_left = 20
    candidates = [paper for paper in papers if not paper.get("repository")]
    for paper in candidates[:10]:
        if paper.get("repository"):
            continue
        if progress:
            progress()
        if paper.get("fullText"):
            continue
        receipt = {"status": "abstract_only", "reasonCode": "fulltext_unavailable", "requests": []}
        paper["fullTextAcquisition"] = receipt
        identity = re.fullmatch(r"https://arxiv\.org/abs/(.+?)(v[1-9]\d*)", paper.get("url", ""))
        if not identity:
            receipt["reasonCode"] = "fulltext_version_unavailable"
            continue
        if time.monotonic() >= expires or requests_left <= 0:
            receipt["reasonCode"] = "fulltext_budget_exhausted"
            continue
        acquired = {}
        try:
            acquired = fetch_fixed_version_sources(
                identity[1],
                identity[2],
                paper["title"],
                deadline=min(expires, time.monotonic() + PAPER_SECONDS),
                max_requests=min(2, requests_left),
                client=client,
                title_normalizer=normalize_paper_title,
            )
        except ArxivSourceIntegrityError as error:
            acquired = getattr(error, "acquired", {})
            receipt["reasonCode"] = str(error)
        except (ArxivError, ValueError) as error:
            receipt["reasonCode"] = type(error).__name__
        receipt["requests"] = acquired.get("receipts", [])
        requests_left -= acquired.get("http_requests", len(receipt["requests"]))
        items = acquired.get("items", [])
        # Keep the order of core sections, followed by other context. Whole
        # section/page locators remain available even when text is capped.
        ranked = sorted(
            items, key=lambda item: bool(CORE_SECTION.search(item.text[:300])), reverse=True
        )
        pieces, sections, remaining = [], [], FULLTEXT_CHARS
        for item in ranked:
            if remaining <= 0:
                break
            text = item.text[: min(6000, remaining)]
            if text.strip():
                start = sum(len(piece) + 2 for piece in pieces)
                pieces.append(text)
                sections.append(
                    {
                        "url": item.locator,
                        "characters": len(text),
                        "start": start,
                        "end": start + len(text),
                        "kind": item.source_type,
                    }
                )
                remaining -= len(text) + 2
        if pieces:
            paper.update(
                fullText="\n\n".join(pieces),
                fullTextSections=sections,
                evidenceLevel="arXiv 预印本全文核心章节（有界提取，未复现）",
            )
            receipt.update(status="available", reasonCode="fulltext_sections_acquired")
        elif receipt["reasonCode"] == "fulltext_unavailable" and receipt["requests"]:
            last = receipt["requests"][-1]
            receipt["reasonCode"] = last.get("error") or "no_usable_fulltext"
