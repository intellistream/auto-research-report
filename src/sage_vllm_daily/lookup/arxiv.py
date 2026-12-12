"""Bounded, version-pinned reads of one arXiv paper (not daily collection).

All returned source text is untrusted data. Legacy ArxivClient reads no PDF;
fetch_fixed_version_sources explicitly adds a bounded, same-version PDF fallback.
No embedded links or scripts are fetched.
Use one ArxivClient per card to share request/byte/time budgets across rounds;
module-level helpers have per-call budgets and share process-wide request pacing.
Only paper_meta may resolve an unversioned ID. Pass its resolved version to all
subsequent reads. A client also remembers that resolution for later meta calls.

Unavailable HTML is a nonempty EvidenceItem with an ``arxiv_unavailable:`` ID;
callers MUST use is_unavailable() before treating results as supporting evidence.
T1 has no availability/status field, so this marker is an explicit compatibility
convention, not an excerpt from the paper. Empty lists mean no matching content.
Table locators use #T<n>; text also records the real HTML anchor (e.g. #S4.T2).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable
from urllib.parse import quote, unquote, urlsplit

import httpx

from sage_vllm_daily.http_deadline import stream_before
from sage_vllm_daily.schemas import EvidenceItem

ALLOWED_DOMAINS = ("export.arxiv.org", "arxiv.org")
DEFAULT_WANT = ("method", "experiment", "evaluation", "limitation")
_NONBODY_HEADINGS = {
    "abstract",
    "acknowledgment",
    "acknowledgments",
    "acknowledgement",
    "acknowledgements",
    "references",
    "bibliography",
}
_NONBODY_MARKERS = {
    "ltx_abstract",
    "ltx_bibliography",
    "ltx_acknowledgment",
    "ltx_acknowledgments",
    "ltx_acknowledgement",
    "ltx_acknowledgements",
    "doc-abstract",
    "doc-bibliography",
    "doc-biblioentry",
    "doc-acknowledgment",
    "doc-acknowledgments",
    "doc-acknowledgement",
    "doc-acknowledgements",
}
_ID = re.compile(r"(?P<base>(?:\d{4}\.\d{4,5}|[a-z][a-z.-]*/\d{7}))(?P<v>v[1-9]\d*)?\Z")
_ATOM = "{http://www.w3.org/2005/Atom}"
_ALIASES = {
    "method": r"\b(method\w*|approach\w*|algorithm\w*|design|architecture|formulation)\b",
    "experiment": r"\b(experiment\w*|empirical|benchmark\w*)\b",
    "evaluation": r"\b(evaluat\w*|validation|results|performance|ablation\w*|end[ -]to[ -]end)\b",
    "limitation": r"\blimitation\w*\b",
}


class ArxivError(RuntimeError):
    """HTTP, parsing or version failure; never interpreted as an empty search."""


class ArxivBudgetExceeded(ArxivError):
    """The client's cumulative request, elapsed-time or decoded-byte cap was hit."""


class ArxivSourceIntegrityError(ValueError):
    """A response cannot be bound to the requested paper; never an availability failure."""


FIXED_HTML_PARSER = "lookup.arxiv._HTML/_sections/_tables/1"
SCREEN_IDENTITY_PARSER = "paper-screen-layout/1"
SCREEN_EXTRACTION_PARSER = "paper-screen-body-inventory/1"


def bounded_pdf_pages(
    body, *, deadline, max_bytes=8_000_000, max_pages=200, include_title_lines=False
):
    """Use the existing PDF reader in a killed-and-reaped, offline subprocess."""
    remaining = min(20.0, deadline - time.monotonic())
    if remaining <= 0 or len(body) > max_bytes:
        raise ArxivBudgetExceeded("pdf_budget")
    with tempfile.TemporaryDirectory(prefix="paper-screen-pdf-") as temporary:
        root = Path(temporary)
        source, result = root / "source.pdf", root / "pages.json"
        source.write_bytes(body)
        try:
            subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(Path(__file__).with_name("arxiv_pdf.py")),
                    str(source),
                    str(result),
                    str(max_pages),
                    *(["--title-lines"] if include_title_lines else []),
                ],
                check=True,
                timeout=remaining,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={"PYTHONDONTWRITEBYTECODE": "1"},
                **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
            )
        except subprocess.TimeoutExpired:
            # subprocess.run kills and waits for its child before raising.
            raise ArxivBudgetExceeded("parser_timeout") from None
        except subprocess.CalledProcessError:
            raise ArxivError("pdf_parser_failed") from None
        if not result.is_file() or result.stat().st_size > 32_000_000:
            raise ArxivBudgetExceeded("pdf_output_budget")
        saved = json.loads(result.read_bytes())
        if "error" in saved:
            raise ArxivError("pdf_parser_failed:" + saved["error"])
        return saved["result"]


def _topic_pdf_title_matches(lines, title, normalize, base, suffix):
    """Match a bounded whole title block, separating authors from continuations."""
    expected = normalize(title)
    headings = []
    for line in lines:
        line = re.sub(
            r"arXiv:\s*"
            + re.escape(base + suffix)
            + r"(?:\s*\[[^\]]*\])?(?:\s+\d{1,2}\s+[A-Za-z]+\s+\d{4})?",
            "",
            line,
            flags=re.I,
        ).strip()
        if not line:
            continue
        if not headings and re.match(r"^preprint\b", line, re.I) and normalize(line) != expected:
            continue
        # An explicit section marker can follow a one-line title. A paper
        # actually named "Abstract: ..." is not its own abstract section.
        boundary = re.search(r"\babstract(?:\s*[:.]|\s*$)|^摘要\s*[:：]?", line, re.I)
        if boundary and normalize(line) != expected:
            if prefix := line[: boundary.start()].strip():
                headings.append(prefix)
            break
        headings.append(line)
    for count in range(1, min(len(headings), 4) + 1):
        if normalize(" ".join(headings[:count])) != expected:
            continue
        next_line = headings[count] if count < len(headings) else ""
        if (next_line and re.search(r"[:：\-–—]$", headings[count - 1])) or re.match(
            r"^[:：\-–—]|^(?:for|with|via|in|on|under|of|and|or|to|from|by|at|using|towards|toward|beyond|without)\s",
            next_line,
        ):
            return False
        return True
    return False


def _html_abstract_identity(root, abstract):
    """Bind a titleless document using one long, unique archived abstract."""

    def normalize(text):
        return " ".join(text.casefold().split())

    expected = normalize(abstract or "")
    words = re.findall(r"\w+", expected)
    if len(expected) < 160 or len(words) < 24 or len(set(words)) < 16:
        return False
    abstracts = [
        _text(node)
        for node in root.walk()
        if "ltx_abstract" in (node.attrs.get("class") or "").split()
        or node.attrs.get("role") == "doc-abstract"
    ]
    visible = normalize(_text(root))
    if visible.count(expected) == 1:
        return True
    if abstracts:
        raise ArxivSourceIntegrityError("paper_screen_fulltext_abstract_mismatch")
    return False


def parse_fixed_version_source(
    body,
    *,
    arxiv_id,
    version,
    title,
    format,
    deadline,
    title_normalizer=None,
    abstract=None,
    screening_identity=False,
):
    """Replay all readable sections/tables or physical pages, never the network."""
    base, suffix = _identity(arxiv_id, version)
    if not suffix or format not in {"html", "pdf"}:
        raise ArxivSourceIntegrityError("paper_screen_source_version")
    url = f"https://arxiv.org/{format}/{base}{suffix}"
    if len(body) > 8_000_000 or time.monotonic() >= deadline:
        raise ArxivBudgetExceeded("source_parse_budget")
    if title_normalizer is not None and not title_normalizer(title).strip():
        raise ArxivSourceIntegrityError("paper_screen_fulltext_title_mismatch")
    if format == "html":
        try:
            root = _HTML(body.decode("utf-8")).root
            visible = _text(root)
            units = [
                ("arxiv_section", loc, text)
                for loc, text in _sections(
                    root,
                    url,
                    (),
                    include_abstract=not screening_identity,
                    exclude_nonbody=screening_identity,
                )
            ]
            units += [
                ("arxiv_table", loc, text)
                for loc, text in _tables(root, url, exclude_nonbody=screening_identity)
            ]
        except (UnicodeError, RecursionError):
            raise ArxivError("invalid_html") from None
        parser = {"parser": FIXED_HTML_PARSER, "parser_version": "1"}
        headings = [_text(node) for node in root.walk() if node.tag == "h1"]
        title_candidates = _document_titles(root)
        if (
            screening_identity
            and title_normalizer is None
            and len(title.split()) >= 3
            and len(re.sub(r"\W", "", title)) >= 24
            and not title_candidates
        ):
            title_candidates = _document_titles(root, include_header=True)
        # Head metadata can be copied onto an unrelated page. A body document
        # heading is required, including for the topic typography policy.
        declared = re.findall(r"arXiv:\s*(" + re.escape(base) + r"v[1-9]\d*)", visible)
        if declared and set(declared) != {base + suffix}:
            raise ArxivSourceIntegrityError("paper_screen_source_version")
        if not screening_identity and not any(text.strip() for _, _, text in units):
            return [], parser
        if screening_identity:
            first_section = next((node for node in root.walk() if node.tag == "section"), None)
            first_text = _text(first_section) if first_section is not None else ""
            header = visible.split(first_text, 1)[0] if first_text else visible
            identities = re.findall(
                r"arXiv:\s*((?:\d{4}\.\d{4,5}|[a-z][a-z.-]*/\d{7})v[1-9]\d*)", header
            )
            if identities and set(identities) != {base + suffix}:
                raise ArxivSourceIntegrityError("paper_screen_source_version")
    else:
        if title_normalizer is None:
            visible, pages, parser = bounded_pdf_pages(body, deadline=deadline)
        else:
            visible, pages, parser = bounded_pdf_pages(
                body, deadline=deadline, include_title_lines=True
            )
        units = [("arxiv_section", url + "#" + fragment, text) for fragment, text in pages.items()]
    stamps = re.findall(r"arXiv:\s*(" + re.escape(base) + r"v[1-9]\d*)", visible)
    abstract_identity = (
        format == "html"
        and screening_identity
        and title_normalizer is None
        and not title_candidates
        and _html_abstract_identity(root, abstract)
    )
    if stamps and set(stamps) != {base + suffix}:
        raise ArxivSourceIntegrityError("paper_screen_source_version")
    if (
        format == "html"
        and screening_identity
        and title_normalizer is None
        and not title_candidates
        and not abstract_identity
    ):
        raise ArxivError("html_title_unavailable")
    if not stamps and not abstract_identity:
        raise ArxivSourceIntegrityError("paper_screen_source_version")
    # The title's rendered spacing is an identity check, never citation normalization.
    from sage_vllm_daily.orchestration.source_review import _fulltext_title, _fulltext_title_matches

    metadata_title = parser.get("metadata_title", "").strip()
    if title_normalizer is None and not screening_identity:
        # Keep the frozen shared-reader behavior; screening explicitly opts in.
        mismatch = (
            format == "html"
            and not any(_fulltext_title(title) == _fulltext_title(heading) for heading in headings)
        ) or (
            format == "pdf"
            and (
                _fulltext_title(title) not in _fulltext_title(visible)
                or (metadata_title and _fulltext_title(metadata_title) != _fulltext_title(title))
            )
        )
    elif title_normalizer is None:
        mismatch = (
            format == "html"
            and not abstract_identity
            and not any(_fulltext_title_matches(title, heading) for _, heading in title_candidates)
        ) or (
            format == "pdf"
            and (
                not _fulltext_title_matches(title, visible, contained=True)
                or (metadata_title and not _fulltext_title_matches(title, metadata_title))
            )
        )
    else:
        normalize, expected_title = title_normalizer, title_normalizer(title)
        if format == "html":
            title_diagnostics = [
                {
                    "candidateType": kind,
                    "normalizedSha256": hashlib.sha256(normalize(heading).encode()).hexdigest(),
                    "difference": "match"
                    if expected_title == normalize(heading)
                    else "words_differ",
                }
                for kind, heading in title_candidates
            ]
            if not title_diagnostics:
                title_diagnostics = [
                    {"candidateType": "none", "difference": "missing_document_title"}
                ]
            parser["titleDiagnostics"] = title_diagnostics
            mismatch = not any(row["difference"] == "match" for row in title_diagnostics)
        else:
            first = next(iter(pages.values()), "")
            title_present = (
                (normalize(first) + " ").startswith(expected_title + " ")
                if metadata_title
                else _topic_pdf_title_matches(
                    parser.get("first_page_lines", first.splitlines()),
                    title,
                    normalize,
                    base,
                    suffix,
                )
            )
            mismatch = not title_present or (
                metadata_title and normalize(metadata_title) != expected_title
            )
    if mismatch:
        error = ArxivSourceIntegrityError("paper_screen_fulltext_title_mismatch")
        error.title_diagnostics = parser.get("titleDiagnostics", [])
        raise error
    if time.monotonic() >= deadline:
        raise ArxivBudgetExceeded("source_parse_budget")
    return [_item(kind, loc, text, 1) for kind, loc, text in units if text.strip()], parser


def fetch_fixed_version_sources(
    arxiv_id,
    version,
    title,
    *,
    deadline,
    max_requests=6,
    client=None,
    pacer=None,
    title_normalizer=None,
    abstract=None,
    screening_identity=False,
):
    """Acquire exact-version HTML, then PDF, retaining real receipts for every send."""
    base, suffix = _identity(arxiv_id, version)
    if not suffix:
        raise ValueError("An explicit source version is required")
    if type(max_requests) is not int or not 1 <= max_requests <= 6:
        raise ValueError("max_source_requests must be between 1 and 6")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return {"items": [], "documents": [], "receipts": [], "http_requests": 0}
    receipts, documents, items = [], [], []
    with ArxivClient(
        config=ArxivConfig(max_requests=max_requests, max_seconds=remaining),
        client=client,
        pacer=pacer,
    ) as reader:
        # Pacing and network timeouts share the operator's absolute deadline.
        reader._deadline = min(reader._deadline, deadline)
        for format in ("html", "pdf"):
            url = f"https://arxiv.org/{format}/{base}{suffix}"
            for attempt in range(3):
                if reader.requests_used >= max_requests:
                    break
                try:
                    reader._remaining()
                    reader.pacer.wait(
                        reader.config.request_interval, reader._deadline, reader.pacer.clock()
                    )
                except ArxivBudgetExceeded:
                    break
                receipt = {
                    "requested_url": url,
                    "final_url": None,
                    "http_status": None,
                    "redirects": [],
                    "error": None,
                    "versioned_id": base + suffix,
                    "source_version": suffix,
                    "body_sha256": hashlib.sha256(b"").hexdigest(),
                    "body_bytes": 0,
                    "received_bytes": 0,
                    "body_complete": False,
                    "started_at_utc": datetime.now(timezone.utc).isoformat(),
                    "parser_version": None,
                }
                chunks, body, integrity_failure = [], b"", False
                reader.requests_used += 1
                try:
                    request = httpx.Request(
                        "GET",
                        url,
                        headers={
                            "User-Agent": "auto-research-report/0.1 (fixed-version source)",
                            "Accept": "text/html" if format == "html" else "application/pdf",
                        },
                        extensions={
                            "timeout": httpx.Timeout(min(20, reader._remaining())).as_dict()
                        },
                    )
                    with stream_before(reader._client, request, deadline) as (
                        response,
                        response_chunks,
                    ):
                        receipt.update(
                            final_url=str(response.url), http_status=response.status_code
                        )
                        if (
                            str(response.url) != url
                            or 300 <= response.status_code < 400
                            or response.history
                        ):
                            receipt["error"] = "source_redirect"
                            integrity_failure = True
                        for chunk in response_chunks:
                            receipt["received_bytes"] += len(chunk)
                            reader._remaining()
                            reader.bytes_used += len(chunk)
                            if reader.bytes_used > reader.config.max_bytes:
                                raise ArxivBudgetExceeded("byte_budget")
                            chunks.append(chunk)
                        body = b"".join(chunks)
                        receipt["body_complete"] = True
                        if response.status_code != 200 and receipt["error"] is None:
                            receipt["error"] = "http_" + str(response.status_code)
                except httpx.HTTPError:
                    receipt["error"] = "transport_error"
                except ArxivBudgetExceeded as error:
                    receipt["error"] = source_error_code(error)
                except Exception:
                    receipt["error"] = "source_acquisition_failed"
                finally:
                    body = b"".join(chunks)
                    receipt.update(
                        body_sha256=hashlib.sha256(body).hexdigest(),
                        body_bytes=len(body),
                        finished_at_utc=datetime.now(timezone.utc).isoformat(),
                    )
                    receipts.append(receipt)
                    documents.append({"format": format, "body": body, "acquisition": receipt})
                if integrity_failure:
                    receipt["error"] = "source_redirect"
                    error = ArxivSourceIntegrityError("paper_screen_source_redirect")
                    error.acquired = {
                        "items": [],
                        "documents": documents,
                        "receipts": receipts,
                        "http_requests": reader.requests_used,
                    }
                    raise error
                if receipt["error"] is None:
                    try:
                        items, parser = parse_fixed_version_source(
                            body,
                            arxiv_id=base,
                            version=suffix,
                            title=title,
                            format=format,
                            deadline=deadline,
                            **({"abstract": abstract} if abstract is not None else {}),
                            **({"screening_identity": True} if screening_identity else {}),
                            **(
                                {"title_normalizer": title_normalizer}
                                if title_normalizer is not None
                                else {}
                            ),
                        )
                        receipt["parser_version"] = parser["parser_version"]
                        documents[-1]["parser"] = parser
                        if items:
                            return {
                                "items": items,
                                "documents": documents,
                                "receipts": receipts,
                                "http_requests": reader.requests_used,
                            }
                        receipt["error"] = "no_usable_body"
                    except ArxivSourceIntegrityError as error:
                        receipt["error"] = source_error_code(error)
                        if getattr(error, "title_diagnostics", None) is not None:
                            receipt["titleDiagnostics"] = error.title_diagnostics
                        error.acquired = {
                            "items": [],
                            "documents": documents,
                            "receipts": receipts,
                            "http_requests": reader.requests_used,
                        }
                        raise
                    except ArxivError as error:
                        receipt["error"] = source_error_code(error)
                    except Exception:
                        receipt["error"] = "source_parse_failed"
                        error = ArxivError("source_parse_failed")
                        error.acquired = {
                            "items": [],
                            "documents": documents,
                            "receipts": receipts,
                            "http_requests": reader.requests_used,
                        }
                        raise error from None
                    break
                if receipt["error"] not in {
                    "transport_error",
                    "http_429",
                    "http_500",
                    "http_502",
                    "http_503",
                    "http_504",
                }:
                    break
    return {
        "items": [],
        "documents": documents,
        "receipts": receipts,
        "http_requests": len(receipts),
    }


def source_error_code(error):
    """Only controlled diagnostic codes may cross the acquisition boundary."""
    code = str(error)
    if code in {
        "paper_screen_source_version",
        "paper_screen_source_redirect",
        "paper_screen_fulltext_title_mismatch",
        "paper_screen_fulltext_abstract_mismatch",
        "html_title_unavailable",
        "invalid_html",
        "no_usable_body",
        "source_parse_failed",
        "pdf_parser_failed",
        "pdf_budget",
        "pdf_output_budget",
        "parser_timeout",
        "source_parse_budget",
        "byte_budget",
        "elapsed_budget",
        "retry_wait_budget",
        "transport_error",
    } or re.fullmatch(r"http_[1-5]\d{2}", code):
        return code
    if code.startswith("pdf_parser_failed:"):
        return "pdf_parser_failed"
    if code.startswith("paper_screen_source_drift:"):
        return "paper_screen_source_drift"
    return "source_acquisition_failed"


@dataclass(frozen=True)
class ArxivConfig:
    request_interval: float = 3.0
    timeout_seconds: float = 20.0
    max_attempts: int = 3
    max_requests: int = 12
    max_seconds: float = 120.0
    max_bytes: int = 8_000_000

    def __post_init__(self):
        for name in ("request_interval", "timeout_seconds", "max_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive")
        if self.request_interval < 3:
            raise ValueError("arXiv request_interval must be at least 3 seconds")
        for name in ("max_attempts", "max_requests", "max_bytes"):
            if type(getattr(self, name)) is not int or getattr(self, name) <= 0:
                raise ValueError(f"{name} must be a positive integer")


class RequestPacer:
    """Shared serial request-start gate; injectable clock/sleep for offline tests.

    Multiple processes must arrange their own shared limiter. Production clients
    in this process all use _PACER unless an explicit pacer is supplied.
    """

    def __init__(self, *, clock=time.monotonic, sleep=time.sleep):
        self.clock, self.sleep = clock, sleep
        self._last: float | None = None
        self._interval = 3.0
        self._lock = threading.Lock()

    def wait(self, interval: float, deadline: float, retry_at: float):
        remaining = deadline - self.clock()
        if remaining <= 0 or not self._lock.acquire(timeout=remaining):
            raise ArxivBudgetExceeded("elapsed_budget")
        try:
            target = retry_at
            if self._last is not None:
                target = max(target, self._last + max(interval, self._interval))
            while target > self.clock():
                if target >= deadline:
                    raise ArxivBudgetExceeded("retry_wait_budget")
                self.sleep(target - self.clock())
            if self.clock() >= deadline:
                raise ArxivBudgetExceeded("elapsed_budget")
            self._last, self._interval = self.clock(), interval
        finally:
            self._lock.release()


_PACER = RequestPacer()


def _identity(arxiv_id: str, version: int | str | None = None) -> tuple[str, str | None]:
    match = _ID.fullmatch(arxiv_id) if isinstance(arxiv_id, str) else None
    if not match:
        raise ValueError("Expected a bare arXiv ID, optionally ending in v<n>")
    suffix = match["v"]
    if version is not None:
        if isinstance(version, bool) or not re.fullmatch(r"v?[1-9]\d*", str(version)):
            raise ValueError("version must be a positive integer or v<n>")
        selected = "v" + str(version).removeprefix("v")
        if suffix and selected != suffix:
            raise ValueError("Conflicting arXiv versions")
        suffix = selected
    return match["base"], suffix


def _checked_url(url: str):
    value = httpx.URL(url)
    if (
        value.scheme != "https"
        or value.host not in ALLOWED_DOMAINS
        or value.port not in (None, 443)
        or value.username
        or value.password
        or value.fragment
    ):
        raise ArxivError("unsafe_url")


def _item(kind: str, locator: str, text: str, round_: int, *, unavailable=False) -> EvidenceItem:
    digest = hashlib.sha256(f"{kind}\0{locator}\0{text}".encode()).hexdigest()
    return EvidenceItem(
        item_id=("arxiv_unavailable:" if unavailable else "arxiv:") + digest,
        source_type=kind,
        locator=locator,
        text=text,
        retrieved_at=datetime.now(timezone.utc),
        retrieved_round=round_,
    )


def is_unavailable(item: EvidenceItem) -> bool:
    return item.item_id.startswith("arxiv_unavailable:")


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str]
    parent: _Node | None = field(default=None, repr=False)
    children: list[_Node | str] = field(default_factory=list)

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, _Node):
                yield from child.walk()

    def ancestors(self):
        node = self.parent
        while node is not None:
            yield node
            node = node.parent


class _HTML(HTMLParser):
    def __init__(self, text: str):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root", {})
        self.current = self.root
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, dict(attrs), self.current)
        self.current.children.append(node)
        if tag not in {
            "area",
            "base",
            "br",
            "col",
            "embed",
            "hr",
            "img",
            "input",
            "link",
            "meta",
            "param",
            "source",
            "track",
            "wbr",
        }:
            self.current = node

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for node in (self.current, *self.current.ancestors()):
            if node.tag == tag and node.parent is not None:
                self.current = node.parent
                break

    def handle_data(self, data):
        self.current.children.append(data)


def _document_titles(root, *, include_header=False):
    """Body identity candidates; screening may opt into bounded opening blocks.

    Keep both literal inline rendering and word boundaries: LaTeX uses inline
    nodes both inside a word/math expression and between separate title words.
    Notes are removed only by explicit semantic markup, never fuzzy substrings.
    """

    def render(node, spaced, *, header=False):
        classes = set((node.attrs.get("class") or "").split())
        if (
            node.tag in {"script", "style", "annotation"}
            or (header and node.tag in {"head", "nav", "noscript"})
            or classes
            & {"ltx_note", "ltx_note_mark", "ltx_note_outer", "ltx_note_content", "ltx_thanks"}
            or node.attrs.get("role") in {"doc-footnote", "doc-noteref"}
        ):
            return ""
        if node.tag in {"br", "wbr"}:
            return " "
        parts = [
            child
            if isinstance(child, str)
            else render(child, spaced and node.tag != "math", header=header)
            for child in node.children
        ]
        if node.tag == "math":
            return "".join(parts)
        return (" " if spaced else "").join(part for part in parts if part)

    nodes = []
    for node in root.walk():
        ancestors = list(node.ancestors())
        if any(ancestor.tag in {"head", "nav"} for ancestor in ancestors):
            continue
        classes = set((node.attrs.get("class") or "").split())
        document = (
            bool(classes & {"ltx_title_document", "document-title"})
            or node.attrs.get("role") == "doc-title"
        )
        if node.tag == "h1" or document:
            primary = document and any(ancestor.tag == "article" for ancestor in ancestors)
            kind = (
                "article_document_title" if primary else "document_title" if document else "body_h1"
            )
            nodes.append((0 if primary else 1 if document else 2, kind, node))
    candidates = []
    if nodes:
        priority = min(row[0] for row in nodes)
        for rank, kind, node in nodes:
            if rank == priority:
                for spaced in (False, True):
                    candidate = (
                        kind + ("_spaced" if spaced else "_literal"),
                        " ".join(render(node, spaced).split()),
                    )
                    if candidate not in candidates:
                        candidates.append(candidate)
    if include_header:
        scope = next((node for node in root.walk() if node.tag == "body"), root)
        stack = [(scope, False)]
        visited = 0
        article_seen = False
        pending = None
        blocks = []
        while stack:
            node, closing = stack.pop()
            if closing:
                if node is not pending:
                    continue
                # Render only fully visited blocks: inline descendants share
                # the same node budget and cannot conceal a stopping boundary.
                text = " ".join(render(node, False, header=True).split())
                if re.match(r"^(?:abstract\b|摘要)", text, re.I):
                    break
                pending = None
                if not text or re.fullmatch(r"arXiv:\s*\S+", text):
                    continue
                blocks.append(node)
                if (
                    len(blocks) > 4
                    or sum(len(render(part, False, header=True)) for part in blocks) > 2048
                ):
                    break
                # Only prefixes of adjacent opening blocks, never arbitrary windows.
                for spaced in (False, True):
                    candidates.append(
                        (
                            "opening_blocks",
                            " ".join(
                                " ".join(render(part, spaced, header=True).split())
                                for part in blocks
                            ),
                        )
                    )
                continue
            if visited >= 256:
                break
            visited += 1
            if node.tag in {"head", "nav", "script", "style", "noscript"}:
                continue
            classes = set((node.attrs.get("class") or "").split())
            markers = classes | set((node.attrs.get("role") or "").split())
            # One stopping rule applies before and inside every container.
            if (
                node.tag in {"section", "table", "figure", "footer"}
                or re.fullmatch(r"h[2-6]", node.tag)
                or _nonbody_node(node)
                or {marker.casefold() for marker in markers}
                & {
                    "contentinfo",
                    "ltx_page_footer",
                    "ltx_footer",
                    "doc-pagefooter",
                    "doc-footer",
                    "page-footer",
                    "document-footer",
                    "ltx_section",
                    "ltx_subsection",
                    "ltx_subsubsection",
                    "ltx_table",
                    "ltx_tabular",
                    "ltx_figure",
                    "heading",
                    "table",
                    "figure",
                }
            ):
                break
            if node.tag == "article":
                parent = node.parent
                # Ancestors already passed the unified stopping rule during
                # this scan; only div/main layout wrappers may connect to scope.
                while parent is not None and parent is not scope and parent.tag in {"div", "main"}:
                    parent = parent.parent
                if article_seen or parent is not scope:
                    break
                article_seen = True
            stack.append((node, True))
            stack.extend(
                (child, False) for child in reversed(node.children) if isinstance(child, _Node)
            )
            document = (
                bool(classes & {"ltx_title_document", "document-title"})
                or node.attrs.get("role") == "doc-title"
            )
            if pending is None and (node.tag in {"p", "h1"} or document):
                pending = node
    return candidates


def _text(node: _Node, *, skip_sections=False, skip_tables=False, skip_nonbody=False) -> str:
    if skip_nonbody and _nonbody_node(node):
        return ""
    parts = []
    for child in node.children:
        if isinstance(child, str):
            parts.append(child)
        elif child.tag not in {"script", "style", "nav", "noscript", "annotation"} and not (
            skip_sections
            and child.tag == "section"
            or skip_tables
            and (_table_grid(child) or "ltx_table" in (child.attrs.get("class") or "").split())
        ):
            value = _text(
                child,
                skip_sections=skip_sections,
                skip_tables=skip_tables,
                skip_nonbody=skip_nonbody,
            )
            if "ltx_tag" in (child.attrs.get("class") or "").split():
                value += " "
            # Inline tags must not introduce spaces inside words or math symbols.
            if child.tag in {
                "p",
                "div",
                "section",
                "br",
                "li",
                "tr",
                "h1",
                "h2",
                "h3",
                "h4",
                "h5",
                "h6",
            }:
                value = f" {value} "
            parts.append(value)
    return " ".join("".join(parts).split())


def _heading(section: _Node) -> str:
    return " ".join(
        _text(n)
        for n in section.walk()
        if re.fullmatch(r"h[1-6]", n.tag)
        and next((a for a in n.ancestors() if a.tag == "section"), None) is section
    )


def _nonbody_node(node):
    """Recognize explicit back matter, without keyword-matching ordinary prose."""
    markers = set(
        ((node.attrs.get("class") or "") + " " + (node.attrs.get("role") or "")).casefold().split()
    )
    if markers & _NONBODY_MARKERS:
        return True
    if node.tag != "section":
        return False
    title = next(
        (
            part
            for part in node.walk()
            if re.fullmatch(r"h[1-6]", part.tag)
            and next((parent for parent in part.ancestors() if parent.tag == "section"), None)
            is node
        ),
        None,
    )
    heading = " ".join(_text(title).casefold().split()) if title is not None else ""
    heading = re.sub(r"^(?:\d+(?:\.\d+)*|[ivxlcdm]+|[a-z])(?:[.)]\s*|\s+)", "", heading)
    return heading.strip(" .:") in _NONBODY_HEADINGS


def _in_nonbody(node):
    return any(_nonbody_node(part) for part in (node, *node.ancestors()))


def _sections(
    root: _Node,
    url: str,
    want: tuple[str, ...],
    *,
    include_abstract=True,
    exclude_nonbody=False,
    skip_tables=True,
):
    for node in root.walk():
        if node.tag != "section" or not _heading(node):
            continue
        if exclude_nonbody and _in_nonbody(node):
            continue
        if not include_abstract and (
            _heading(node).casefold() == "abstract"
            or any(
                "ltx_abstract" in (part.attrs.get("class") or "").split()
                or part.attrs.get("role") == "doc-abstract"
                for part in (node, *node.ancestors())
            )
        ):
            continue
        headings = [_heading(n) for n in (node, *node.ancestors()) if n.tag == "section"]
        if want and not any(
            re.search(_ALIASES.get(term.casefold(), re.escape(term)), title, re.I)
            for term in want
            for title in headings
        ):
            continue
        content = _text(
            node, skip_sections=True, skip_tables=skip_tables, skip_nonbody=exclude_nonbody
        )
        if content:
            anchor = node.attrs.get("id")
            # Without a real id, cite the fixed document plus its heading in text.
            yield url + ("#" + quote(anchor, safe=".") if anchor else ""), content


def _table_grid(node: _Node) -> bool:
    return node.tag == "table" or (
        node.tag == "span" and "ltx_tabular" in (node.attrs.get("class") or "").split()
    )


def _tables(root: _Node, url: str, *, exclude_nonbody=False):
    seen = {}
    containers = set()
    for node in root.walk():
        if not _table_grid(node) or any(_table_grid(a) for a in node.ancestors()):
            continue
        if exclude_nonbody and _in_nonbody(node):
            continue
        container = next(
            (a for a in node.ancestors() if "ltx_table" in (a.attrs.get("class") or "").split()),
            node,
        )
        # LaTeXML's span grid is evidence only inside an explicitly labelled
        # table container. Ordinary spans and equation/layout grids stay out.
        if node.tag == "span" and container is node:
            continue
        if id(container) in containers:
            continue
        containers.add(id(container))
        captions = [n for n in container.walk() if n.tag in {"caption", "figcaption"}]
        caption = " ".join(_text(n, skip_nonbody=exclude_nonbody) for n in captions)
        anchor = container.attrs.get("id") or node.attrs.get("id") or ""
        number = re.search(r"\bTable\s+([A-Z](?:\.)?\d+|\d+)\b", caption, re.I) or re.search(
            r"(?:^|\.)T(\d+)$", anchor
        )
        if not number:
            # LaTeXML also uses <table> for equations and layout: not evidence tables.
            continue
        label = number[1].upper()
        table_id = "T" + label
        # Appendix/author HTML can repeat display numbers. Keep every table
        # with a deterministic unique locator and its actual HTML anchor.
        seen[table_id] = seen.get(table_id, 0) + 1
        if seen[table_id] > 1:
            table_id += f"-{seen[table_id]}"
        lines = [f"Table {label}", caption]
        if anchor:
            lines.append("HTML anchor: " + url + "#" + quote(anchor, safe="."))
        for row in container.walk():
            if row.tag != "tr" and not (
                row.tag == "span" and "ltx_tr" in (row.attrs.get("class") or "").split()
            ):
                continue
            grid = next((a for a in row.ancestors() if _table_grid(a)), None)
            if grid is None or any(_table_grid(a) for a in grid.ancestors()):
                continue  # Nested grids cannot contribute rows to the outer table.
            cells = []
            for cell in row.children:
                if not isinstance(cell, _Node) or not (
                    cell.tag in {"td", "th"}
                    or cell.tag == "span"
                    and {"ltx_td", "ltx_th"} & set((cell.attrs.get("class") or "").split())
                ):
                    continue
                value = _text(cell, skip_nonbody=exclude_nonbody)
                spans = [
                    f"{k}={cell.attrs[k]}"
                    for k in ("rowspan", "colspan")
                    if cell.attrs.get(k, "1") != "1"
                ]
                cells.append(value + (" [" + ", ".join(spans) + "]" if spans else ""))
            if cells:
                lines.append(" | ".join(cells))
        yield url + "#" + table_id, "\n".join(line for line in lines if line)


def _table_context_locators(root: _Node, url: str, table_numbers) -> set[str]:
    """Locate the containing sections of explicitly requested evidence tables."""
    by_id = {node.attrs["id"]: node for node in root.walk() if node.attrs.get("id")}
    selected = set(table_numbers)
    locators = set()
    for locator, text in _tables(root, url):
        label = locator.rsplit("#T", 1)[1].split("-", 1)[0]
        if not label.isdecimal() or int(label) not in selected:
            continue
        match = re.search(r"^HTML anchor: (\S+)$", text, re.M)
        node = by_id.get(unquote(urlsplit(match[1]).fragment)) if match else None
        if node is None:
            continue
        section = next((parent for parent in node.ancestors() if parent.tag == "section"), None)
        if section is not None and section.attrs.get("id"):
            locators.add(url + "#" + quote(section.attrs["id"], safe="."))
    return locators


class ArxivClient:
    """A bounded card/session reader. Close owned HTTP clients via ``with``.

    Injected httpx clients and pacers are trusted dependencies. The reader still
    overrides redirects and auth; production defaults disable environment proxies.
    Do not share a card client concurrently; pacing is shared across card clients.
    """

    def __init__(
        self,
        *,
        config: ArxivConfig | None = None,
        client: httpx.Client | None = None,
        pacer: RequestPacer | None = None,
    ):
        self.config = config or ArxivConfig()
        self.pacer = pacer or _PACER
        self._owns_client = client is None
        self._client = client or httpx.Client(trust_env=False, follow_redirects=False)
        self._deadline = self.pacer.clock() + self.config.max_seconds
        self.requests_used = 0
        self.bytes_used = 0
        self._pins: dict[str, str] = {}
        self._html_cache: dict[str, _Node | None] = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self._owns_client:
            self._client.close()

    def _remaining(self):
        value = self._deadline - self.pacer.clock()
        if value <= 0:
            raise ArxivBudgetExceeded("elapsed_budget")
        return value

    def _get(self, url: str, *, params=None, html=False) -> bytes | None:
        _checked_url(url)
        retry_at = self.pacer.clock()
        for attempt in range(self.config.max_attempts):
            self._remaining()
            if self.requests_used >= self.config.max_requests:
                raise ArxivBudgetExceeded("request_budget")
            self.pacer.wait(self.config.request_interval, self._deadline, retry_at)
            self.requests_used += 1
            retry_after = None
            try:
                # Build a fresh Request so an injected client's auth/cookies/base URL
                # cannot leak into this public-data request.
                request = httpx.Request(
                    "GET",
                    url,
                    params=params,
                    headers={
                        "User-Agent": "auto-research-report/0.1 (sage-vllm-daily arxiv evidence)",
                        "Accept": "text/html" if html else "application/atom+xml",
                    },
                    extensions={
                        "timeout": httpx.Timeout(
                            min(self.config.timeout_seconds, self._remaining())
                        ).as_dict()
                    },
                )
                response = self._client.send(
                    request, stream=True, follow_redirects=False, auth=None
                )
                try:
                    self._remaining()
                    status = response.status_code
                    if html and status in {404, 410}:
                        return None
                    if status == 200:
                        chunks = []
                        for chunk in response.iter_bytes():
                            self.bytes_used += len(chunk)
                            if self.bytes_used > self.config.max_bytes:
                                raise ArxivBudgetExceeded("byte_budget")
                            self._remaining()
                            chunks.append(chunk)
                        return b"".join(chunks)
                    if status not in {429, 500, 502, 503, 504}:
                        raise ArxivError(f"http_{status}; redirects are not followed")
                    retry_after = response.headers.get("retry-after")
                    failure = f"http_{status}"
                finally:
                    response.close()
            except httpx.HTTPError:
                failure = "transport_error"
            if attempt + 1 == self.config.max_attempts:
                raise ArxivError(failure + "; attempts exhausted")
            delay = max(self.config.request_interval, 2.0**attempt)
            if retry_after:
                try:
                    wait = float(retry_after)
                except ValueError:
                    try:
                        wait = (
                            parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)
                        ).total_seconds()
                    except (ValueError, TypeError, OverflowError):
                        wait = delay
                if not math.isfinite(wait):
                    raise ArxivError("invalid_retry_after")
                delay = max(delay, wait)
            retry_at = self.pacer.clock() + delay
        raise AssertionError("unreachable")

    def paper_meta(self, arxiv_id: str, *, retrieved_round: int = 0) -> list[EvidenceItem]:
        base, version = _identity(arxiv_id)
        version = version or self._pins.get(base)
        body = self._get(
            "https://export.arxiv.org/api/query",
            params={"id_list": base + (version or ""), "max_results": 1},
        )
        try:
            document = body.decode("utf-8")
            if "<!DOCTYPE" in document.upper() or "<!ENTITY" in document.upper():
                raise ArxivError("unsafe_atom")
            root = ET.fromstring(document)
            entries = root.findall(_ATOM + "entry")
            if len(entries) != 1:
                raise ArxivError("expected_one_atom_entry")
            entry = entries[0]
            values = {
                key: (entry.findtext(_ATOM + key) or "").strip()
                for key in ("id", "title", "summary", "published", "updated")
            }
            target = urlsplit(values["id"])
            if (
                target.scheme not in {"http", "https"}
                or target.netloc != "arxiv.org"
                or not target.path.startswith("/abs/")
                or target.query
                or target.fragment
            ):
                raise ArxivError("invalid_atom_identity")
            actual_base, actual_version = _identity(target.path.removeprefix("/abs/"))
            if actual_base != base or not actual_version or (version and actual_version != version):
                raise ArxivError("version_mismatch")
            if not all(values.values()):
                raise ArxivError("incomplete_atom_metadata")
            for key in ("published", "updated"):
                if datetime.fromisoformat(values[key].replace("Z", "+00:00")).tzinfo is None:
                    raise ArxivError("naive_atom_timestamp")
        except (ET.ParseError, ValueError):
            raise ArxivError("invalid_atom_metadata") from None
        self._pins.setdefault(base, actual_version)
        text = f"Title: {values['title']}\nVersion: {actual_version}\nSubmitted: {values['published']}\nUpdated: {values['updated']}\nAbstract: {values['summary']}"
        return [
            _item(
                "arxiv_abstract",
                f"https://arxiv.org/abs/{base}{actual_version}",
                text,
                retrieved_round,
            )
        ]

    def _html(self, arxiv_id: str, version: int | str) -> tuple[str, _Node | None]:
        base, suffix = _identity(arxiv_id, version)
        if not suffix:
            raise ValueError("An explicit version is required for HTML")
        url = f"https://arxiv.org/html/{base}{suffix}"
        self._remaining()
        if url not in self._html_cache:
            body = self._get(url, html=True)
            if body is None:
                self._html_cache[url] = None
            else:
                try:
                    root = _HTML(body.decode("utf-8")).root
                except (UnicodeError, RecursionError):
                    raise ArxivError("invalid_html") from None
                nodes = list(root.walk())
                if not any(n.tag == "section" for n in nodes):
                    if re.search(r"HTML (?:is |version is )?not available", _text(root), re.I):
                        self._html_cache[url] = None
                        return url, None
                    raise ArxivError("unrecognized_html; no paper sections")
                # arXiv's visible identifier guards against an incorrectly served version.
                declared = re.findall(r"arXiv:\s*(" + re.escape(base) + r"v[1-9]\d*)", _text(root))
                if any(value != base + suffix for value in declared):
                    raise ArxivError("version_mismatch")
                self._html_cache[url] = root
        return url, self._html_cache[url]

    @staticmethod
    def _unavailable(url: str, kind: str, round_: int):
        return [
            _item(
                kind,
                url,
                "[arxiv_unavailable:html_not_available] HTML unavailable for this fixed version; PDF parsing is not implemented. This is a tool status, not paper evidence.",
                round_,
                unavailable=True,
            )
        ]

    def paper_sections(
        self,
        arxiv_id: str,
        version: int | str,
        *,
        want=DEFAULT_WANT,
        table_numbers=None,
        retrieved_round: int = 0,
        legacy_extraction=False,
    ) -> list[EvidenceItem]:
        if isinstance(want, str) or any(
            not isinstance(term, str) or not term.strip() for term in want
        ):
            raise ValueError("want must be a sequence of nonempty heading keywords; () selects all")
        if table_numbers is not None and (
            not table_numbers or any(type(n) is not int or n < 1 for n in table_numbers)
        ):
            raise ValueError("table_numbers must contain positive integers")
        url, root = self._html(arxiv_id, version)
        if root is None:
            return self._unavailable(url, "arxiv_section", retrieved_round)
        sections = list(_sections(root, url, tuple(want), skip_tables=not legacy_extraction))
        if tuple(want) == DEFAULT_WANT:
            # Unversioned lookup-source snapshots freeze the 754a19a1 output:
            # embedded tables/equations and no default-heading fallback.
            if not sections and not legacy_extraction:
                sections = list(
                    _sections(root, url, (), include_abstract=False, exclude_nonbody=True)
                )
            # A long algorithm section must not use the caller's evidence budget
            # before we reach the measured results and their testing conditions.
            measured = {
                loc
                for loc, _ in _sections(
                    root,
                    url,
                    ("experiment", "evaluation", "limitation"),
                    skip_tables=not legacy_extraction,
                )
            }
            sections.sort(key=lambda item: item[0] not in measured)
        if table_numbers:
            targets = _table_context_locators(root, url, table_numbers)
            # Keep the target's explanation before unrelated early sections can
            # consume the caller's context budget. Include it even when its
            # heading does not use our generic method/evaluation vocabulary.
            context = [
                (loc, text)
                for loc, text in _sections(root, url, (), skip_tables=not legacy_extraction)
                if loc in targets
            ]
            sections = context + [(loc, text) for loc, text in sections if loc not in targets]
        return [_item("arxiv_section", loc, text, retrieved_round) for loc, text in sections]

    def paper_tables(
        self, arxiv_id: str, version: int | str, *, table_numbers=None, retrieved_round: int = 0
    ) -> list[EvidenceItem]:
        if table_numbers is not None and (
            not table_numbers or any(type(n) is not int or n < 1 for n in table_numbers)
        ):
            raise ValueError("table_numbers must contain positive integers")
        url, root = self._html(arxiv_id, version)
        if root is None:
            return self._unavailable(url, "arxiv_table", retrieved_round)
        items = [
            _item("arxiv_table", loc, text, retrieved_round)
            for loc, text in _tables(root, url)
            if table_numbers is None
            or (
                (label := loc.rsplit("#T", 1)[1].split("-", 1)[0]).isdecimal()
                and int(label) in table_numbers
            )
        ]
        if table_numbers is not None:
            found = {int(item.locator.rsplit("#T", 1)[1].split("-", 1)[0]) for item in items}
            for number in table_numbers:
                if number not in found:
                    items.append(
                        _item(
                            "arxiv_table",
                            url + f"#T{number}",
                            f"[arxiv_unavailable:table_not_found] Table {number} not found in this version.",
                            retrieved_round,
                            unavailable=True,
                        )
                    )
        return items

    def search_in_paper(
        self, arxiv_id: str, version: int | str, query: str, *, retrieved_round: int = 0
    ) -> list[EvidenceItem]:
        """Case-insensitive literal search; first hit plus context per section/table.

        Searches ALL sections, not just DEFAULT_WANT. Each excerpt is a contiguous
        substring of the extracted source, retaining the same versioned locator.
        """
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be nonempty")
        sections = self.paper_sections(arxiv_id, version, want=(), retrieved_round=retrieved_round)
        if sections and is_unavailable(sections[0]):
            return sections
        items = sections + self.paper_tables(arxiv_id, version, retrieved_round=retrieved_round)
        results = []
        for item in items:
            match = re.search(re.escape(query), item.text, re.I)
            if match:
                snippet = item.text[max(0, match.start() - 160) : match.end() + 160]
                results.append(_item(item.source_type, item.locator, snippet, retrieved_round))
        return results


def _call(name: str, client: ArxivClient | None, *args, **kwargs):
    if client is not None:
        return getattr(client, name)(*args, **kwargs)
    with ArxivClient() as reader:
        return getattr(reader, name)(*args, **kwargs)


def paper_meta(
    arxiv_id: str, *, client: ArxivClient | None = None, retrieved_round: int = 0
) -> list[EvidenceItem]:
    return _call("paper_meta", client, arxiv_id, retrieved_round=retrieved_round)


def paper_sections(
    arxiv_id: str,
    version: int | str,
    *,
    want=DEFAULT_WANT,
    table_numbers=None,
    client: ArxivClient | None = None,
    retrieved_round: int = 0,
) -> list[EvidenceItem]:
    return _call(
        "paper_sections",
        client,
        arxiv_id,
        version,
        want=want,
        table_numbers=table_numbers,
        retrieved_round=retrieved_round,
    )


def paper_tables(
    arxiv_id: str,
    version: int | str,
    *,
    table_numbers=None,
    client: ArxivClient | None = None,
    retrieved_round: int = 0,
) -> list[EvidenceItem]:
    return _call(
        "paper_tables",
        client,
        arxiv_id,
        version,
        table_numbers=table_numbers,
        retrieved_round=retrieved_round,
    )


def search_in_paper(
    arxiv_id: str,
    version: int | str,
    query: str,
    *,
    client: ArxivClient | None = None,
    retrieved_round: int = 0,
) -> list[EvidenceItem]:
    return _call(
        "search_in_paper", client, arxiv_id, version, query, retrieved_round=retrieved_round
    )


def _spec(function: Callable, description: str, extra: dict | None = None):
    properties = {
        "arxiv_id": {"type": "string", "description": "Bare arXiv ID, optionally v<n>; no URL"}
    }
    required = ["arxiv_id"]
    if function is not paper_meta:
        properties["version"] = {
            "type": "integer",
            "minimum": 1,
            "description": "Fixed version resolved by paper_meta",
        }
        required.append("version")
    properties.update(extra or {})
    if function is search_in_paper:
        required.append("query")
    return {
        "name": function.__name__,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
        "allowed_domains": list(ALLOWED_DOMAINS),
    }


# Framework-neutral specs; bind the named ArxivClient methods per card in T9.
# client/config/retrieved_round are trusted caller context, not model arguments.
TOOL_SPECS = [
    _spec(paper_meta, "Read one paper's Atom metadata and resolve a fixed version."),
    _spec(
        paper_sections,
        "Read fixed-version HTML sections; explicit unavailable marker if missing.",
        {
            "want": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "default": list(DEFAULT_WANT),
            },
            "table_numbers": {
                "type": "array",
                "minItems": 1,
                "items": {"type": "integer", "minimum": 1},
                "description": "Prioritize the sections explaining these tables.",
            },
        },
    ),
    _spec(
        paper_tables,
        "Read numbered HTML tables with captions, headers and original anchors.",
        {
            "table_numbers": {
                "type": "array",
                "minItems": 1,
                "items": {"type": "integer", "minimum": 1},
            }
        },
    ),
    _spec(
        search_in_paper,
        "Find literal query snippets in all fixed-version sections/tables.",
        {"query": {"type": "string", "minLength": 1}},
    ),
]
