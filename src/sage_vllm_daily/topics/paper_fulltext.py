"""Bounded retrieval of version-pinned arXiv text, without model inference.

``available`` means the entire bounded textual document was extracted, not
that an agent has read it. Figures and layout are never visually interpreted.
"""

import base64
import hashlib
import io
import ipaddress
import json
import math
import re
import subprocess
import sys
import time
import unicodedata
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path
from threading import BoundedSemaphore, Lock
from urllib.parse import urljoin, urlsplit
from weakref import WeakKeyDictionary

import httpx

MAX_BYTES = 12 * 1024 * 1024
MAX_PAGES = 48
MAX_TEXT_CHARS = 180000
MAX_BLOCK_CHARS = 4000
MAX_BLOCKS = 96
MAX_FETCH_SECONDS = 45
ARXIV_FULLTEXT_INTERVAL_SECONDS = 3.0
MAX_REDIRECTS = 2
MIN_TEXT_CHARS = 300
PDF_MEMORY_BYTES = 512 * 1024 * 1024
IDENTITY = re.compile(
    r"(?P<base>(?:\d{4}\.\d{4,5}|[A-Za-z][A-Za-z0-9.-]*/\d{7}))(?P<version>v[1-9]\d*)?\Z"
)
VISUAL_LIMITATIONS = [
    "仅提取正文及图表、公式中可提取的文字和说明；未对图像、图表或页面版式进行视觉解读。"
]


class _Problem(Exception):
    def __init__(self, code, *, fatal=False, coverage="none", **details):
        super().__init__(code)
        self.code, self.fatal, self.coverage, self.details = code, fatal, coverage, details


class _Budget:
    def __init__(self, deadline, *, cancel_event=None, on_progress=None):
        self.deadline = deadline
        self.cancel_event = (
            cancel_event if cancel_event is not None else getattr(deadline, "cancel_event", None)
        )
        self.on_progress = (
            on_progress if on_progress is not None else getattr(deadline, "on_progress", None)
        )
        self.expires = time.monotonic() + min(MAX_FETCH_SECONDS, max(0, deadline.remaining))
        self.downloaded = 0

    @property
    def remaining(self):
        return max(0, min(self.expires - time.monotonic(), self.deadline.remaining))

    def check(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise _Problem("cancelled", fatal=True)
        if self.remaining <= 0:
            raise _Problem("time_limit", fatal=True)


def _limits():
    return {
        "bytes": MAX_BYTES,
        "pages": MAX_PAGES,
        "textCharacters": MAX_TEXT_CHARS,
        "blockCharacters": MAX_BLOCK_CHARS,
        "blocks": MAX_BLOCKS,
        "seconds": MAX_FETCH_SECONDS,
        "redirectsPerFormat": MAX_REDIRECTS,
    }


def _identity(paper):
    value = paper.get("arxivId") or paper.get("baseId")
    match = IDENTITY.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise _Problem("invalid_arxiv_identity", fatal=True)
    base, embedded = match["base"], match["version"]
    supplied = paper.get("version")
    if type(supplied) is int and supplied > 0:
        supplied = f"v{supplied}"
    if supplied is not None and (
        not isinstance(supplied, str) or not re.fullmatch(r"v[1-9]\d*", supplied)
    ):
        raise _Problem("invalid_arxiv_version", fatal=True)
    if supplied and embedded and supplied != embedded:
        raise _Problem("conflicting_arxiv_version", fatal=True)
    version = supplied or embedded
    if not version:
        raise _Problem("version_required", fatal=True)
    if paper.get("baseId") and paper["baseId"] != base:
        raise _Problem("conflicting_arxiv_identity", fatal=True)
    return base, version


def _document_id(value):
    value = value.strip()
    if value.startswith("https://arxiv.org/"):
        parsed = urlsplit(value)
        value = re.sub(r"^/(?:abs|html|pdf)/", "", parsed.path).removesuffix(".pdf").rstrip("/")
    value = re.sub(r"^arxiv:\s*", "", value, flags=re.I)
    return value if IDENTITY.fullmatch(value) else None


def _title(value):
    value = re.sub(r"^\s*title\s*:\s*", "", value, flags=re.I)
    # arXiv metadata uses ASCII x where MathML renders the multiplication
    # operator. Normalize only that operator, without fuzzy title matching.
    value = re.sub(r"\\times\b", "x", value).replace("×", "x")
    return "".join(
        character
        for character in unicodedata.normalize("NFKC", value).casefold()
        if character.isalnum()
    )


def _verified(expected_title, actual_titles, document_ids, pinned):
    titles = [value for value in actual_titles if value.strip()]
    if titles and (
        not expected_title or any(_title(value) != _title(expected_title) for value in titles)
    ):
        raise _Problem("title_mismatch", fatal=True, documentTitles=titles)
    expected = IDENTITY.fullmatch(pinned) if pinned else None
    base = expected["base"] if expected else None
    for value in document_ids:
        match = IDENTITY.fullmatch(value)
        if (
            match
            and expected
            and (
                match["base"] != base
                or (expected["version"] and match["version"] and value != pinned)
            )
        ):
            raise _Problem("document_identity_mismatch", fatal=True)
    if titles:
        return {"method": "title", "documentTitle": titles[0], "documentIds": document_ids}
    if pinned in document_ids:
        return {
            "method": "arxiv_id_and_version",
            "documentTitle": None,
            "documentIds": document_ids,
        }
    if (
        expected
        and not expected["version"]
        and any(
            IDENTITY.fullmatch(value) and IDENTITY.fullmatch(value)["base"] == base
            for value in document_ids
        )
    ):
        return {"method": "arxiv_base_id", "documentTitle": None, "documentIds": document_ids}
    raise _Problem("identity_unverified")


def _blocks(segments, pinned, format_name, limits):
    blocks = []
    for section, page, text in segments:
        text = " ".join(text.split())
        if not text:
            continue
        # Preserve every character of a long paragraph while keeping model
        # input chunks bounded. Adjacent paragraphs retain their section/page.
        for offset in range(0, len(text), limits["blockCharacters"]):
            part = text[offset : offset + limits["blockCharacters"]]
            if (
                blocks
                and blocks[-1]["section"] == section
                and blocks[-1]["page"] == page
                and len(blocks[-1]["text"]) + len(part) + 2 <= limits["blockCharacters"]
            ):
                blocks[-1]["text"] += "\n\n" + part
            else:
                if len(blocks) >= limits["blocks"]:
                    raise _Problem("block_limit", coverage="partial", blocks=blocks)
                blocks.append(
                    {
                        "id": f"arxiv:{pinned}:{format_name}:b{len(blocks) + 1:03}",
                        "section": section[:200],
                        "page": page,
                        "text": part,
                    }
                )
    text = "\n\n".join(block["text"] for block in blocks)
    if len(text) > limits["textCharacters"]:
        raise _Problem("text_limit", coverage="partial", blocks=[])
    return blocks


class _ArticleParser(HTMLParser):
    _void = {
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
    }
    # MathML annotation is an alternative encoding of the presentation tree,
    # not another copy of the formula to concatenate into the title/body.
    _ignore = {
        "script",
        "style",
        "nav",
        "noscript",
        "svg",
        "canvas",
        "form",
        "button",
        "annotation",
        "annotation-xml",
    }
    _boundary = {
        "p",
        "li",
        "tr",
        "figcaption",
        "caption",
        "blockquote",
        "pre",
        "dt",
        "dd",
        "section",
    }

    def __init__(self, budget):
        super().__init__(convert_charrefs=True)
        self.budget = budget
        self.stack, self.segments, self.buffer = [], [], []
        self.root_depth = None
        self.closed_article = False
        self.ignored = 0
        self.section = "Title"
        self.heading, self.heading_text = None, []
        self.heading_document = False
        self.titles, self.meta_titles, self.document_ids = [], [], []
        self.front_titles, self.front_title_text = [], []
        self.front_title_depth = None
        self.center_depths = set()
        self.seen_section = False
        self.math_frames = []
        self.head_title, self.in_head_title = [], False
        self.characters = 0
        self.body_characters = 0

    def _flush(self):
        text = " ".join("".join(self.buffer).split())
        self.buffer = []
        if text:
            self.characters += len(text) + 2
            if self.characters > MAX_TEXT_CHARS or len(self.segments) >= MAX_BLOCKS * 16:
                raise _Problem("text_limit", coverage="partial")
            self.segments.append((self.section, None, text))
            label = re.sub(r"^[\d.\s]+", "", self.section).casefold()
            if label not in {
                "title",
                "abstract",
                "references",
                "acknowledgments",
                "acknowledgements",
            }:
                self.body_characters += len(text)

    def handle_starttag(self, tag, attrs):
        self.budget.check()
        attrs = dict(attrs)
        name, content = (
            (attrs.get("name") or attrs.get("property") or "").casefold(),
            attrs.get("content", ""),
        )
        if tag == "meta":
            if name in {"citation_title", "dc.title", "dcterms.title"}:
                self.meta_titles.append(content)
            if name in {"citation_arxiv_id", "citation_pdf_url", "og:url"}:
                if identity := _document_id(content):
                    self.document_ids.append(identity)
        if tag == "link" and "canonical" in attrs.get("rel", "").split():
            if identity := _document_id(attrs.get("href", "")):
                self.document_ids.append(identity)
        if tag == "title" and self.root_depth is None:
            self.in_head_title = True
        own_ignore = tag in self._ignore
        if tag not in self._void:
            self.stack.append((tag, own_ignore))
            self.ignored += own_ignore
            if (
                self.root_depth is None
                and not self.ignored
                and (tag in {"article", "main"} or "ltx_document" in attrs.get("class", "").split())
            ):
                self.root_depth = len(self.stack)
                self.closed_article = False
        if self.root_depth is None or self.ignored:
            return
        classes = attrs.get("class", "").split()
        if tag not in self._void and "ltx_align_center" in classes:
            self.center_depths.add(len(self.stack))
        if (
            tag == "span"
            and "ltx_font_smallcaps" in classes
            and not self.seen_section
            and self.front_title_depth is None
            and any(depth >= self.root_depth for depth in self.center_depths)
        ):
            # Some LaTeXML papers put the document title in a centered
            # small-caps front-matter paragraph instead of h1. Do not search
            # arbitrary later section text for the expected metadata title.
            self.front_title_depth, self.front_title_text = len(self.stack), []
        if tag == "math":
            self.math_frames.append(
                {
                    "depth": len(self.stack),
                    "visible": False,
                    "alt": attrs.get("alttext") or attrs.get("aria-label") or "",
                }
            )
        section_heading = any(
            value in classes
            for value in {"ltx_title_section", "ltx_title_subsection", "ltx_title_paragraph"}
        )
        document_heading = "ltx_title_document" in classes or (tag == "h1" and not section_heading)
        if (
            re.fullmatch(r"h[1-5]", tag)
            and not document_heading
            and "ltx_title_abstract" not in classes
        ):
            self.seen_section = True
        if tag in self._boundary or re.fullmatch(r"h[1-6]", tag):
            self._flush()
        if re.fullmatch(r"h[1-6]", tag):
            self.heading, self.heading_text = tag, []
            self.heading_document = document_heading
        elif tag in {"td", "th"}:
            self.buffer.append(" | ")
        elif tag in {"br", "img"}:
            self.buffer.append(" " if tag == "br" else " " + attrs.get("alt", "") + " ")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_head_title = False
        matching = next(
            (index for index in range(len(self.stack) - 1, -1, -1) if self.stack[index][0] == tag),
            None,
        )
        if matching is None:
            return
        if not self.ignored:
            frame = next(
                (frame for frame in self.math_frames if frame["depth"] == matching + 1), None
            )
            if frame and not frame["visible"] and frame["alt"]:
                self._visible(" " + frame["alt"] + " ")
            if self.front_title_depth == matching + 1:
                self.front_titles.append(" ".join("".join(self.front_title_text).split()))
                self.front_title_depth = None
                self.front_title_text = []
        if self.root_depth is not None and not self.ignored:
            if tag == self.heading:
                text = " ".join("".join(self.heading_text).split())
                if self.heading_document:
                    self.titles.append(text)
                if text:
                    self.section = "Title" if self.heading_document else text
                    self.buffer.append(text)
                    self._flush()
                self.heading, self.heading_text = None, []
            elif tag in self._boundary:
                self._flush()
        closes_root = self.root_depth is not None and matching + 1 <= self.root_depth
        for _, ignored in self.stack[matching:]:
            self.ignored -= ignored
        self.center_depths = {depth for depth in self.center_depths if depth < matching + 1}
        self.math_frames = [frame for frame in self.math_frames if frame["depth"] < matching + 1]
        del self.stack[matching:]
        if closes_root:
            self._flush()
            self.closed_article = matching + 1 == self.root_depth
            self.root_depth = None

    def handle_data(self, data):
        self.budget.check()
        if self.in_head_title and self.root_depth is None:
            self.head_title.append(data)
        if self.root_depth is not None and not self.ignored:
            self._visible(data)
            if data.strip():
                for frame in self.math_frames:
                    frame["visible"] = True

    def _visible(self, data):
        (self.heading_text if self.heading else self.buffer).append(data)
        if self.front_title_depth is not None:
            self.front_title_text.append(data)


def _parse_html(raw, paper, pinned, budget):
    parser = _ArticleParser(budget)
    try:
        parser.feed(raw.decode("utf-8-sig", errors="strict"))
        parser.close()
        parser._flush()
    except (UnicodeDecodeError, ValueError):
        raise _Problem("html_parse_error") from None
    blocks = _blocks(parser.segments, pinned, "html", _limits())
    titles = [*parser.meta_titles, *parser.titles] or parser.front_titles
    if not titles and parser.head_title:
        head = "".join(parser.head_title)
        if not re.fullmatch(
            r"\s*(?:\d+(?:\.\d+)*\s*)?(?:Introduction|Background|Motivation|Methods?|Results|Conclusions?|References|Abstract)\s*",
            head,
            re.I,
        ):
            titles = [head]
    identity = _verified(paper.get("title", ""), titles, parser.document_ids, pinned)
    if not parser.closed_article:
        raise _Problem(
            "html_missing_or_truncated_article",
            coverage="partial" if blocks else "none",
            blocks=blocks,
            identity=identity,
            identityVerified=True,
        )
    if parser.body_characters < MIN_TEXT_CHARS:
        raise _Problem(
            "html_abstract_only_or_incomplete",
            coverage="partial",
            blocks=blocks,
            identity=identity,
            identityVerified=True,
        )
    return {"blocks": blocks, "identity": identity, "identityVerified": True}


def _pdf_document(raw, paper, pinned, limits):
    from pypdf import PdfReader

    if not raw.startswith(b"%PDF-") or b"%%EOF" not in raw[-4096:]:
        raise _Problem("pdf_invalid_or_truncated", coverage="partial")
    reader = PdfReader(io.BytesIO(raw), strict=True)
    if reader.is_encrypted:
        raise _Problem("pdf_encrypted")
    page_count = len(reader.pages)
    if not page_count or page_count > limits["pages"]:
        raise _Problem(
            "pdf_page_limit" if page_count else "pdf_empty",
            coverage="partial",
            pageCount=page_count,
        )
    segments, first_page, typography = [], "", []
    characters, blank_pages = 0, []
    for index, page in enumerate(reader.pages, 1):

        def capture(text, _cm, _tm, _font, size):
            if index == 1 and text.strip():
                typography.append((float(size), text.strip()))

        text = page.extract_text(visitor_text=capture) or ""
        if index == 1:
            first_page = text
        characters += len(text)
        if characters > limits["textCharacters"]:
            raise _Problem("text_limit", coverage="partial", pageCount=page_count)
        if sum(character.isalpha() for character in text) < 40:
            blank_pages.append(index)
        segments.append((f"Page {index}", index, text))
    if not any(text.strip() for _, _, text in segments):
        raise _Problem("pdf_no_extractable_text", pageCount=page_count)
    titles = []
    metadata = reader.metadata
    metadata_title = str(metadata.title or "").strip() if metadata else ""
    if metadata_title and metadata_title.casefold() not in {
        "untitled",
        "main",
        "main.pdf",
        "main.dvi",
        "none",
    }:
        titles.append(metadata_title)
    if typography:
        largest = max(size for size, _ in typography)
        title_parts, started = [], False
        for size, text in typography:
            if size >= largest * 0.90:
                title_parts.append(text)
                started = True
            elif started:
                break
        if title_parts and 11 <= largest <= 60:
            titles.append(" ".join(title_parts))
    ids = re.findall(
        r"arxiv\s*:\s*((?:\d{4}\.\d{4,5}|[A-Za-z][A-Za-z0-9.-]*/\d{7})(?:v[1-9]\d*)?)",
        first_page[:3000],
        re.I,
    )
    identity = _verified(paper.get("title", ""), titles, ids, pinned)
    blocks = _blocks(segments, pinned, "pdf", limits)
    if blank_pages or characters < MIN_TEXT_CHARS:
        raise _Problem(
            "pdf_partly_scanned_or_incomplete",
            coverage="partial",
            blocks=blocks,
            pageCount=page_count,
            blankPages=blank_pages,
        )
    return {
        "blocks": blocks,
        "identity": identity,
        "identityVerified": True,
        "pageCount": page_count,
    }


def _pdf_worker(connection, raw, paper, pinned, limits):
    try:
        try:
            import resource

            resource.setrlimit(resource.RLIMIT_AS, (PDF_MEMORY_BYTES, PDF_MEMORY_BYTES))
            resource.setrlimit(
                resource.RLIMIT_CPU,
                (math.ceil(MAX_FETCH_SECONDS), math.ceil(MAX_FETCH_SECONDS) + 1),
            )
        except ImportError:
            pass
        try:
            result = {"ok": True, "value": _pdf_document(raw, paper, pinned, limits)}
        except _Problem as problem:
            result = {
                "ok": False,
                "code": problem.code,
                "fatal": problem.fatal,
                "coverage": problem.coverage,
                "details": problem.details,
            }
        except Exception as error:
            result = {
                "ok": False,
                "code": "pdf_parse_error",
                "details": {"errorType": type(error).__name__},
            }
        connection.send(result)
    finally:
        connection.close()


def _parse_pdf(raw, paper, pinned, budget):
    # Anonymous stdio works in restricted Windows services where named Pipe()
    # is denied. Parsing remains isolated, resource-bounded and forcibly timed out.
    payload = json.dumps(
        {
            "raw": base64.b64encode(raw).decode("ascii"),
            "paper": {"title": paper.get("title", "")},
            "pinned": pinned,
            "limits": _limits(),
        }
    ).encode("utf-8")
    try:
        budget.check()
        process = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "from sage_vllm_daily.topics.paper_fulltext import _pdf_stdio_worker; _pdf_stdio_worker()",
                str(Path(__file__).resolve().parents[2]),
            ],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=budget.remaining,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        budget.check()
        if process.returncode or len(process.stdout) > MAX_TEXT_CHARS * 12 + 1000000:
            raise _Problem("pdf_parser_unavailable")
        result = json.loads(process.stdout)
        if not result["ok"]:
            raise _Problem(
                result["code"],
                fatal=result.get("fatal", False),
                coverage=result.get("coverage", "none"),
                **result.get("details", {}),
            )
        return result["value"]
    except subprocess.TimeoutExpired:
        raise _Problem("pdf_parse_time_limit", fatal=True, coverage="partial") from None
    except (OSError, RuntimeError, ValueError, KeyError):
        raise _Problem("pdf_parser_unavailable") from None


def _pdf_stdio_worker():
    class Output:
        def send(self, value):
            sys.stdout.buffer.write(json.dumps(value, ensure_ascii=True).encode("ascii"))
            sys.stdout.buffer.flush()

        def close(self):
            pass

    data = json.loads(sys.stdin.buffer.read())
    _pdf_worker(
        Output(),
        base64.b64decode(data["raw"], validate=True),
        data["paper"],
        data["pinned"],
        data["limits"],
    )


def _safe_url(url, kind, pinned):
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    allowed = {f"/{kind}/{pinned}", f"/{kind}/{pinned}/"}
    if kind == "pdf":
        allowed.add(f"/pdf/{pinned}.pdf")
    return (
        parsed.scheme == "https"
        and parsed.hostname == "arxiv.org"
        and port in (None, 443)
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
        and parsed.path in allowed
    )


_HOST_LOCK = Lock()
_HOSTS = {}
_MOCK_HOSTS = WeakKeyDictionary()


def _host_state(client, url):
    hostname = urlsplit(url).hostname or ""
    arxiv = hostname == "arxiv.org" or hostname.endswith(".arxiv.org")
    with _HOST_LOCK:
        hosts = (
            _MOCK_HOSTS.setdefault(client, {})
            if isinstance(getattr(client, "_transport", None), httpx.MockTransport)
            else _HOSTS
        )
        return hosts.setdefault(
            hostname,
            {
                "semaphore": BoundedSemaphore(1 if arxiv else 2),
                "lock": Lock(),
                "last": None,
                "retry_at": 0.0,
                "arxiv": arxiv,
            },
        )


def _fetch_wait(seconds, budget, waiting_for):
    from .paper_search import _wait_with_heartbeat
    from .verification import ResearchDeadline

    try:
        _wait_with_heartbeat(
            seconds,
            budget,
            cancel_event=budget.cancel_event,
            on_progress=budget.on_progress,
            waiting_for=waiting_for,
        )
    except ResearchDeadline:
        budget.check()
        raise _Problem("time_limit", fatal=True) from None


@contextmanager
def _host_slot(client, url, budget):
    host = _host_state(client, url)
    last_heartbeat = time.monotonic()
    while True:
        budget.check()
        if host["semaphore"].acquire(timeout=min(0.25, budget.remaining)):
            break
        if budget.on_progress is not None and time.monotonic() - last_heartbeat >= 10:
            budget.on_progress({"stage": "fetching_fulltext", "waitingFor": "host_slot"})
            last_heartbeat = time.monotonic()
    try:
        mock = isinstance(getattr(client, "_transport", None), httpx.MockTransport)
        interval = ARXIV_FULLTEXT_INTERVAL_SECONDS if host["arxiv"] and not mock else 0.0
        while True:
            with host["lock"]:
                pacing = (host["last"] + interval) if host["last"] is not None else 0.0
                wait_until = max(pacing, host["retry_at"])
            delay = wait_until - time.monotonic()
            if delay > 0:
                _fetch_wait(delay, budget, "fulltext_host")
            with host["lock"]:
                if host["retry_at"] <= wait_until:
                    break
        budget.check()
        with host["lock"]:
            host["last"] = time.monotonic()
        yield
    finally:
        host["semaphore"].release()


def _download(client, canonical, kind, pinned, budget, *, url_validator=None):
    for attempt in range(2):
        try:
            return _download_once(
                client, canonical, kind, pinned, budget, url_validator=url_validator
            )
        except _Problem as problem:
            if problem.code != "http_429" or attempt:
                raise
            delay = problem.details["retryAfter"]
            if budget.remaining <= delay + 2.0 or (
                budget.cancel_event is not None and budget.cancel_event.is_set()
            ):
                raise
            _fetch_wait(delay, budget, "fulltext_rate_limit")
            # Clear only the cooldown paid by this attempt, never a later 429.
            host = problem.retry_host
            with host["lock"]:
                if host["retry_at"] <= problem.retry_at:
                    host["retry_at"] = 0.0


def _download_once(client, canonical, kind, pinned, budget, *, url_validator=None):
    safe = url_validator or (lambda url: _safe_url(url, kind, pinned))
    current = canonical
    for _ in range(MAX_REDIRECTS + 1):
        budget.check()
        if not safe(current):
            raise _Problem("unsafe_redirect", fatal=True)
        with _host_slot(client, current, budget):
            seconds = min(12.0, budget.remaining)
            request = httpx.Request(
                "GET",
                current,
                headers={
                    "Accept": "text/html,application/xhtml+xml"
                    if kind == "html"
                    else "application/pdf",
                    "Accept-Encoding": "identity",
                    "User-Agent": "auto-research-report/2.0 (paper full-text)",
                },
                extensions={
                    "timeout": {
                        "connect": seconds,
                        "read": seconds,
                        "write": seconds,
                        "pool": seconds,
                    }
                },
            )
            try:
                response = client.send(request, stream=True, follow_redirects=False, auth=None)
            except httpx.InvalidURL:
                # httpx validates a redirect's next request even when automatic
                # following is disabled; malformed Location values remain fatal.
                raise _Problem("unsafe_redirect", fatal=True) from None
            except httpx.RemoteProtocolError as error:
                if "location" in str(error).casefold():
                    raise _Problem("unsafe_redirect", fatal=True) from None
                raise
            try:
                if response.status_code in {301, 302, 303, 307, 308}:
                    current = urljoin(current, response.headers.get("location", ""))
                    if not safe(current):
                        raise _Problem("unsafe_redirect", fatal=True)
                    continue
                if response.status_code == 429:
                    from .paper_search import _retry_after_seconds

                    delay = _retry_after_seconds(response.headers.get("Retry-After"), 2.0)
                    host = _host_state(client, current)
                    with host["lock"]:
                        host["retry_at"] = max(host["retry_at"], time.monotonic() + delay)
                        retry_at = host["retry_at"]
                    problem = _Problem("http_429", fatal=True, retryAfter=delay)
                    problem.retry_host, problem.retry_at = host, retry_at
                    raise problem
                if response.status_code != 200:
                    raise _Problem(
                        f"http_{response.status_code}",
                        fatal=response.status_code in {401, 403, 429},
                    )
                length = response.headers.get("content-length")
                if length and length.isdigit() and int(length) > MAX_BYTES - budget.downloaded:
                    raise _Problem("byte_limit", coverage="partial", rawBytes=0, rawComplete=False)
                parts, total = [], 0
                for part in response.iter_bytes(chunk_size=65536):
                    budget.check()
                    total += len(part)
                    budget.downloaded += len(part)
                    if budget.downloaded > MAX_BYTES:
                        raise _Problem(
                            "byte_limit", coverage="partial", rawBytes=total, rawComplete=False
                        )
                    parts.append(part)
                raw = b"".join(parts)
                if not raw:
                    raise _Problem("empty_response")
                if (
                    length
                    and length.isdigit()
                    and not response.headers.get("content-encoding")
                    and int(length) != total
                ):
                    raise _Problem(
                        "truncated_response", coverage="partial", rawBytes=total, rawComplete=False
                    )
                budget.check()
                return raw, current
            finally:
                response.close()
    raise _Problem("redirect_limit", fatal=True)


def fetch_full_text(client, paper, deadline, *, cancel_event=None, on_progress=None):
    """Fetch one canonical version; return bounded, auditable extraction data."""
    budget = _Budget(deadline, cancel_event=cancel_event, on_progress=on_progress)
    result = {
        "status": "unavailable",
        "coverage": "none",
        "identityVerified": False,
        "blocks": [],
        "rawSha256": None,
        "sha256": None,
        "rawBytes": 0,
        "rawComplete": False,
        "textSha256": None,
        "format": None,
        "canonicalUrl": None,
        "url": None,
        "resolvedUrl": None,
        "visualLimitations": list(VISUAL_LIMITATIONS),
        "limits": _limits(),
        "attempts": [],
        "failureReason": None,
        "readStatus": "not_read",
        "textComplete": False,
    }
    try:
        base, version = _identity(paper)
    except _Problem as problem:
        result["failureReason"] = problem.code
        return result
    pinned = base + version
    result.update(arxivId=pinned, baseId=base, version=version)
    best = None

    def score(value):
        return (
            value.get("coverage") == "partial",
            sum(len(block["text"]) for block in value.get("blocks", [])),
            value.get("rawComplete", False),
        )

    for kind in ("html", "pdf"):
        canonical = f"https://arxiv.org/{kind}/{pinned}"
        attempt = {"format": kind, "url": canonical, "status": "unavailable"}
        result["attempts"].append(attempt)
        captured = {"format": kind, "canonicalUrl": canonical, "url": canonical}
        try:
            raw, resolved = _download(client, canonical, kind, pinned, budget)
            checksum = hashlib.sha256(raw).hexdigest()
            captured.update(
                rawSha256=checksum,
                sha256=checksum,
                rawBytes=len(raw),
                rawComplete=True,
                resolvedUrl=resolved,
            )
            parsed = (
                _parse_html(raw, paper, pinned, budget)
                if kind == "html"
                else _parse_pdf(raw, paper, pinned, budget)
            )
            budget.check()
            captured.update(parsed)
            text = "\n\n".join(block["text"] for block in parsed["blocks"])
            captured.update(
                status="available",
                coverage="complete",
                textSha256=hashlib.sha256(text.encode()).hexdigest(),
                characters=len(text),
                failureReason=None,
                textComplete=True,
            )
            attempt.update(status="available", rawSha256=checksum, rawBytes=len(raw))
            result.update(captured)
            return result
        except _Problem as problem:
            captured.update(problem.details, coverage=problem.coverage, failureReason=problem.code)
            if captured.get("blocks"):
                text = "\n\n".join(block["text"] for block in captured["blocks"])
                captured.update(
                    textSha256=hashlib.sha256(text.encode()).hexdigest(), characters=len(text)
                )
            attempt.update(
                reason=problem.code,
                **{
                    key: captured[key]
                    for key in ("rawSha256", "rawBytes", "rawComplete")
                    if key in captured
                },
            )
            if best is None or score(captured) >= score(best):
                best = captured
            if problem.fatal:
                best = captured
                break
        except (httpx.HTTPError, ValueError) as error:
            attempt.update(
                reason="network_error"
                if isinstance(error, httpx.HTTPError)
                else "invalid_response",
                errorType=type(error).__name__,
            )
            failed = {**captured, "failureReason": attempt["reason"]}
            if best is None or score(failed) >= score(best):
                best = failed
    if best:
        result.update(best)
    result["status"] = "unavailable"
    return result


def _unavailable_v2(reason):
    return {
        "status": "unavailable",
        "coverage": "none",
        "identityVerified": False,
        "blocks": [],
        "rawSha256": None,
        "sha256": None,
        "rawBytes": 0,
        "rawComplete": False,
        "textSha256": None,
        "format": None,
        "canonicalUrl": None,
        "url": None,
        "resolvedUrl": None,
        "visualLimitations": list(VISUAL_LIMITATIONS),
        "limits": _limits(),
        "attempts": [],
        "failureReason": reason,
        "readStatus": "not_read",
        "textComplete": False,
    }


def _safe_unversioned_url(url, kind, base):
    try:
        parsed = urlsplit(url)
        path = parsed.path.rstrip("/")
        if kind == "pdf":
            path = path.removesuffix(".pdf")
        prefix = f"/{kind}/"
        identity = IDENTITY.fullmatch(path[len(prefix) :]) if path.startswith(prefix) else None
        return bool(
            parsed.scheme == "https"
            and parsed.hostname == "arxiv.org"
            and parsed.port in (None, 443)
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and identity
            and identity["base"] == base
        )
    except (TypeError, ValueError):
        return False


def _safe_public_pdf_url(url):
    """Reject local destinations and credentials before every external redirect."""
    if not isinstance(url, str) or re.search(r"[\x00-\x20\x7f\\]", url):
        return False
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").rstrip(".").casefold()
        if (
            parsed.scheme != "https"
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or parsed.fragment
            or "%" in host
        ):
            return False
        if host in {"localhost", "local", "invalid"} or host.endswith(
            (".localhost", ".local", ".invalid", ".internal", ".lan", ".home")
        ):
            return False
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            # Reject integer/octal/hex IPv4 spellings and single-label hosts.
            if "." not in host or re.fullmatch(
                r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*", host
            ):
                return False
            ascii_host = host.encode("idna").decode("ascii")
            return all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in ascii_host.split(".")
            )
        return address.is_global and not (address.is_reserved or address.is_multicast)
    except (ValueError, UnicodeError):
        return False


def fetch_paper_full_text_v2(
    client: httpx.Client, paper: dict, deadline, *, cancel_event=None, on_progress=None
) -> dict:
    """Read pinned arXiv first; allow unpinned identity or title-verified public OA."""
    budget = _Budget(deadline, cancel_event=cancel_event, on_progress=on_progress)
    result = _unavailable_v2("no_fulltext_location")
    value = paper.get("arxivId")
    match = IDENTITY.fullmatch(value) if isinstance(value, str) else None
    if value and match is None:
        return _unavailable_v2("invalid_arxiv_identity")
    base = match["base"] if match else None
    pinned = None
    if match and (paper.get("version") is not None or match["version"]):
        # Keep the legacy first request, strict version checks, and fatal failures.
        result = fetch_full_text(client, paper, budget)
        if result["status"] == "available":
            return result
        if result.get("failureReason") in {
            "invalid_arxiv_identity",
            "invalid_arxiv_version",
            "conflicting_arxiv_version",
            "conflicting_arxiv_identity",
            "title_mismatch",
            "document_identity_mismatch",
            "unsafe_redirect",
            "redirect_limit",
            "byte_limit",
            "http_401",
            "http_403",
            "http_429",
            "cancelled",
            "time_limit",
        }:
            return result
        pinned = base + (match["version"] or str(paper.get("version")))
        if type(paper.get("version")) is int:
            pinned = base + f"v{paper['version']}"
        budget.downloaded = sum(a.get("rawBytes", 0) for a in result.get("attempts", []))
    elif paper.get("baseId") and paper["baseId"] != base:
        return _unavailable_v2("conflicting_arxiv_identity")

    attempts = []
    if match and not pinned:
        result.update(arxivId=base, baseId=base, version=None)
        for kind in ("html", "pdf"):
            canonical = f"https://arxiv.org/{kind}/{base}" + (".pdf" if kind == "pdf" else "")
            attempts.append((kind, canonical, False))
    for url in dict.fromkeys(
        paper.get(key)
        for key in ("pdfUrl", "oaUrl")
        if isinstance(paper.get(key), str) and paper[key]
    ):
        # Untrusted arXiv URLs cannot bypass canonical identity/redirect validation.
        if _safe_public_pdf_url(url) and urlsplit(url).hostname != "arxiv.org":
            attempts.append(("pdf", url, True))

    best = result
    records = list(result["attempts"])
    for kind, canonical, external in attempts:
        record = {"format": kind, "url": canonical, "status": "unavailable"}
        records.append(record)
        captured = _unavailable_v2(None)
        captured.update(
            format=kind, url=canonical, canonicalUrl=canonical, baseId=base, arxivId=pinned or base
        )
        captured["version"] = IDENTITY.fullmatch(pinned)["version"] if pinned else None
        try:
            validator = (
                _safe_public_pdf_url
                if external
                else lambda url: _safe_unversioned_url(url, kind, base)
            )
            raw, resolved = _download(
                client, canonical, kind, pinned or base, budget, url_validator=validator
            )
            checksum = hashlib.sha256(raw).hexdigest()
            captured.update(
                rawSha256=checksum,
                sha256=checksum,
                rawBytes=len(raw),
                rawComplete=True,
                resolvedUrl=resolved,
            )
            record.update(rawBytes=len(raw), rawSha256=checksum)
            parsed = (
                _parse_html(raw, paper, base, budget)
                if kind == "html"
                else _parse_pdf(raw, paper, pinned or base, budget)
            )
            if external and parsed.get("identity", {}).get("method") != "title":
                raise _Problem("identity_unverified", fatal=True)
            if external:
                for index, block in enumerate(parsed["blocks"], 1):
                    block["id"] = f"{paper.get('id', 'paper')}:oa:pdf:b{index:03}"
            budget.check()
            text = "\n\n".join(block["text"] for block in parsed["blocks"])
            captured.update(
                parsed,
                status="available",
                coverage="complete",
                textComplete=True,
                characters=len(text),
                textSha256=hashlib.sha256(text.encode()).hexdigest(),
            )
            record["status"] = "available"
            captured["attempts"] = records
            return captured
        except _Problem as problem:
            captured.update(problem.details, coverage=problem.coverage, failureReason=problem.code)
            record["reason"] = problem.code
            if captured.get("blocks"):
                text = "\n\n".join(block["text"] for block in captured["blocks"])
                captured.update(
                    textSha256=hashlib.sha256(text.encode()).hexdigest(), characters=len(text)
                )
            if problem.fatal:
                best = captured
                break
        except (httpx.HTTPError, ValueError) as error:
            captured["failureReason"] = (
                "network_error" if isinstance(error, httpx.HTTPError) else "invalid_response"
            )
            record.update(reason=captured["failureReason"], errorType=type(error).__name__)
        if best.get("coverage") != "partial" or captured.get("coverage") == "partial":
            best = captured
    best.update(status="unavailable", textComplete=False, readStatus="not_read", attempts=records)
    return best


def fetch_full_texts_parallel(
    client: httpx.Client,
    selected_papers: Sequence[dict],
    deadline,
    *,
    reserve_papers: Sequence[dict] = (),
    target_count: int | None = None,
    max_count: int | None = None,
    max_workers: int = 4,
    cancel_event=None,
    on_progress=None,
) -> dict[str, dict]:
    """Fetch all selections by default; explicit limits retain legacy backfill."""
    results = {}
    uncapped = target_count is None and max_count is None
    cap = None if uncapped else max(0, min(8, 8 if max_count is None else max_count))
    selected = list({p["id"]: p for p in selected_papers}.values())[:cap]
    reserve = list(
        {p["id"]: p for p in reserve_papers if p["id"] not in {s["id"] for s in selected}}.values()
    )
    target = (
        len(selected)
        if uncapped
        else max(
            0, min(6 if target_count is None else target_count, cap, len(selected) + len(reserve))
        )
    )
    attempt_limit = len(selected) if uncapped else cap * 2
    workers = max(1, min(8, max_workers))
    fetched = failed = 0

    def stopped():
        return deadline.remaining <= 0 or (cancel_event is not None and cancel_event.is_set())

    def attach(paper, result):
        nonlocal fetched, failed
        results[paper["id"]] = result
        paper["fullText"] = result
        success = (
            result.get("status") == "available"
            and result.get("coverage") == "complete"
            and bool(result.get("identityVerified"))
        )
        fetched += int(success)
        failed += int(not success)
        if on_progress is not None:
            on_progress(
                {
                    "stage": "fetching_fulltext",
                    "papersFulltextFetched": fetched,
                    "papersFulltextFailed": failed,
                }
            )

    def fetch_batch(batch):
        pool = ThreadPoolExecutor(max_workers=workers)
        pending, remaining = {}, iter(batch)
        heartbeat = time.monotonic()
        try:
            while not stopped():
                while len(pending) < 2 * workers and not stopped():
                    paper = next(remaining, None)
                    if paper is None:
                        break
                    kwargs = {}
                    if cancel_event is not None:
                        kwargs["cancel_event"] = cancel_event
                    if on_progress is not None:
                        kwargs["on_progress"] = on_progress
                    pending[
                        pool.submit(fetch_paper_full_text_v2, client, paper, deadline, **kwargs)
                    ] = paper
                if not pending:
                    break
                try:
                    future = next(as_completed(pending, timeout=min(0.25, deadline.remaining)))
                except TimeoutError:
                    if on_progress is not None and time.monotonic() - heartbeat >= 10:
                        on_progress(
                            {
                                "stage": "fetching_fulltext",
                                "papersFulltextFetched": fetched,
                                "papersFulltextFailed": failed,
                                "waitingFor": "fulltext_workers",
                            }
                        )
                        heartbeat = time.monotonic()
                    continue
                paper = pending.pop(future)
                try:
                    result = future.result()
                except Exception as error:
                    result = _unavailable_v2("fetch_failed")
                    result["errorType"] = type(error).__name__
                attach(paper, result)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        for paper in batch:
            if paper["id"] not in results:
                attach(
                    paper,
                    _unavailable_v2(
                        "cancelled"
                        if cancel_event is not None and cancel_event.is_set()
                        else "time_limit"
                    ),
                )

    fetch_batch(selected)
    while (
        not uncapped
        and reserve
        and len(results) < attempt_limit
        and deadline.remaining > 15
        and not stopped()
    ):
        shortfall = min(target - fetched, attempt_limit - len(results))
        if shortfall <= 0:
            break
        batch, reserve = reserve[:shortfall], reserve[shortfall:]
        fetch_batch(batch)
    return results
