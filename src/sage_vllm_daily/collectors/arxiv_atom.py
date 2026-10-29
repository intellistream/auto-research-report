"""Parse arXiv Atom responses without making network requests."""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

ATOM = "{http://www.w3.org/2005/Atom}"
OPEN = "{http://a9.com/-/spec/opensearch/1.1/}"
ARXIV = "{http://arxiv.org/schemas/atom}"

IDENTITY = re.compile(
    r"(?P<base>(?:\d{4}\.\d{4,5}|[A-Za-z][A-Za-z0-9.-]*/\d{7}))"
    r"(?P<version>v[1-9]\d*)?\Z"
)


@dataclass(frozen=True)
class ArxivPaper:
    arxiv_id: str
    version: str | None
    title: str
    authors: tuple[str, ...]
    abstract: str
    categories: tuple[str, ...]
    primary_category: str | None
    abs_url: str
    pdf_url: str | None
    published: datetime
    updated: datetime


@dataclass(frozen=True)
class ArxivFeed:
    total_results: int
    start_index: int
    items_per_page: int
    papers: tuple[ArxivPaper, ...]


def _text(element: ET.Element, tag: str) -> str:
    child = element.find(tag)
    if child is None:
        raise ValueError(f"Missing Atom field: {tag}")
    value = " ".join(" ".join(child.itertext()).split())
    if not value:
        raise ValueError(f"Empty Atom field: {tag}")
    return value


def _datetime(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Invalid arXiv timestamp") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("arXiv timestamp must have a timezone")
    return result


def _arxiv_identity(url: str) -> tuple[str, str | None]:
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname != "arxiv.org"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 80, 443)
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith("/abs/")
    ):
        raise ValueError("Invalid arXiv abstract URL")
    match = IDENTITY.fullmatch(parsed.path.removeprefix("/abs/"))
    if match is None:
        raise ValueError("Invalid arXiv identifier")
    return match["base"], match["version"]


def _paper(entry: ET.Element) -> ArxivPaper:
    abs_url = _text(entry, ATOM + "id")
    arxiv_id, version = _arxiv_identity(abs_url)

    authors = tuple(_text(author, ATOM + "name") for author in entry.findall(ATOM + "author"))
    if not authors:
        raise ValueError("arXiv entry has no authors")

    categories = tuple(
        dict.fromkeys(category.get("term", "") for category in entry.findall(ATOM + "category"))
    )
    if not categories or not all(categories):
        raise ValueError("arXiv entry has missing categories")

    primary = entry.find(ARXIV + "primary_category")
    primary_category = primary.get("term") if primary is not None else None

    pdf_url = None
    for link in entry.findall(ATOM + "link"):
        if link.get("title") == "pdf":
            pdf_url = link.get("href")
            break

    if pdf_url is not None:
        parsed = urlsplit(pdf_url)
        if parsed.scheme not in {"http", "https"} or parsed.hostname != "arxiv.org":
            raise ValueError("Invalid arXiv PDF URL")

    published = _datetime(_text(entry, ATOM + "published"))
    updated = _datetime(_text(entry, ATOM + "updated"))
    if updated < published:
        raise ValueError("arXiv updated timestamp precedes published")

    return ArxivPaper(
        arxiv_id=arxiv_id,
        version=version,
        title=_text(entry, ATOM + "title"),
        authors=authors,
        abstract=_text(entry, ATOM + "summary"),
        categories=categories,
        primary_category=primary_category,
        abs_url=abs_url,
        pdf_url=pdf_url,
        published=published,
        updated=updated,
    )


def parse_arxiv_feed(raw: bytes) -> ArxivFeed:
    """Parse one API page; reject malformed or unsafe XML."""
    upper = raw.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise ValueError("DTD and entities are not allowed")

    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError("Malformed arXiv Atom XML") from exc

    if root.tag != ATOM + "feed":
        raise ValueError("Expected Atom feed")

    try:
        total = int(_text(root, OPEN + "totalResults"))
        start = int(_text(root, OPEN + "startIndex"))
        page_size = int(_text(root, OPEN + "itemsPerPage"))
    except ValueError as exc:
        raise ValueError("Invalid Atom pagination metadata") from exc

    if min(total, start, page_size) < 0:
        raise ValueError("Negative Atom pagination metadata")

    papers = tuple(_paper(entry) for entry in root.findall(ATOM + "entry"))
    if len(papers) > page_size:
        raise ValueError("Too many entries in Atom page")

    return ArxivFeed(total, start, page_size, papers)
