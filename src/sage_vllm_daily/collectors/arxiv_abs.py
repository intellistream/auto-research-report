"""Parse a fixed official abstract page; never synthesize an Atom document."""

import re
import unicodedata
from datetime import datetime, timezone
from html.parser import HTMLParser

from sage_vllm_daily.collectors.arxiv_atom import ArxivPaper


def normalized(text):
    return " ".join(text.split())


_TEX_ACCENTS = {
    "'": "\u0301",
    "`": "\u0300",
    "^": "\u0302",
    '"': "\u0308",
    "~": "\u0303",
    "=": "\u0304",
    ".": "\u0307",
    "u": "\u0306",
    "v": "\u030c",
    "H": "\u030b",
    "c": "\u0327",
    "k": "\u0328",
    "r": "\u030a",
}
# Only a single Latin letter (possibly already accented), not arbitrary TeX.
# Control words need a boundary: e.g. \v{c} / \v c, never \vector.
_TEX_LETTER = r"(?:[A-Za-zıȷ]|\\[ij](?![A-Za-z]))[\u0300-\u036f]*"
_TEX_ACCENT = re.compile(
    r"(?P<group>\{)?\\(?P<accent>['`^\"~=.]|[uvHckr](?![A-Za-z]))\s*"
    rf"(?:\{{(?P<braced>{_TEX_LETTER})\}}|(?P<bare>{_TEX_LETTER}))"
    r"(?(group)\})"
)


def _accent_display(match):
    letter = match["braced"] or match["bare"]
    # TeX uses dotless i/j under an accent; the Unicode base is ordinary i/j.
    letter = letter.replace(r"\i", "i").replace(r"\j", "j").replace("ı", "i").replace("ȷ", "j")
    return letter + _TEX_ACCENTS[match["accent"]]


def _display_tex_span(text):
    text = re.sub(r"\\mu(?![A-Za-z])", "μ", text)
    text = re.sub(r"\{\\AA\}|\\AA(?![A-Za-z])", "Å", text)
    # Reduce inner accents first, so stacked accents also use combining marks.
    # Only braces belonging to a recognized accent/letter command are removed.
    while True:
        accented = _TEX_ACCENT.sub(_accent_display, text)
        if accented == text:
            break
        text = accented
    text = re.sub(
        r"\{\\([ij])\}|\\([ij])(?![A-Za-z])",
        lambda match: {"i": "ı", "j": "ȷ"}[match[1] or match[2]],
        text,
    )
    return text


def display_text(text):
    # The official page renders these author TeX spellings as Unicode, while
    # citation metadata keeps the TeX. Compare only these exact presentation
    # equivalents; retain every other character and the original metadata.
    parts = []
    start = 0
    # Consume literal control symbols left to right before expanding commands.
    # Neither their second backslash nor their braces can start/end a match.
    for literal in re.finditer(r"\\[\\{}]", text):
        parts.append(_display_tex_span(text[start : literal.start()]))
        parts.append(literal[0])
        start = literal.end()
    parts.append(_display_tex_span(text[start:]))
    return unicodedata.normalize("NFC", "".join(parts))


class AbstractPage(HTMLParser):
    def __init__(self, html_parser_version=1):
        super().__init__(convert_charrefs=True)
        self.html_parser_version = html_parser_version
        self.meta = {}
        self.links = []
        self.stack = []
        self.abstract_links = []
        self.text = {
            key: []
            for key in (
                "title",
                "heading",
                "abstract",
                "subjects",
                "primary",
                "history",
            )
        }

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if tag == "meta":
            name = attrs.get("name") or attrs.get("property")
            if name:
                self.meta.setdefault(name, []).append(attrs.get("content", ""))
        if tag == "a" and "href" in attrs:
            self.links.append(attrs["href"])
            if (
                "link-external" in classes
                and attrs["href"].startswith(("https://", "http://"))
                and any("abstract" in selected for _, selected in self.stack)
            ):
                self.abstract_links.append(
                    (len(self.stack), attrs["href"], len(self.text["abstract"]))
                )
        selected = set()
        if tag == "title":
            selected.add("title")
        if tag == "h1" and "title" in classes:
            selected.add("heading")
        if tag == "blockquote" and "abstract" in classes:
            selected.add("abstract")
        if tag == "td" and "subjects" in classes:
            selected.add("subjects")
        if tag == "span" and "primary-subject" in classes:
            selected.add("primary")
        if tag == "div" and "submission-history" in classes:
            selected.add("history")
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
            self.stack.append((tag, selected))
        elif tag == "br":
            self.handle_data(" ")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if self.stack and self.stack[-1][0] == tag:
            self.stack.pop()

    def handle_endtag(self, tag):
        if tag == "a" and self.abstract_links and self.abstract_links[-1][0] == len(self.stack) - 1:
            _, url, start = self.abstract_links.pop()
            # arXiv renders literal external URLs as a generated link caption.
            # Restore only those exact captions from their real href; scientific
            # text still has to equal the independent citation_abstract bytes.
            if normalized("".join(self.text["abstract"][start:])) in {
                "this http URL",
                "this https URL",
            }:
                replacement = url
                if self.html_parser_version >= 2:
                    # Bare domains such as llama.cpp are automatically linked
                    # with an added scheme. Restore the exact author text only
                    # when the independent metadata matches the whole prefix.
                    metadata = self.meta.get("citation_abstract", [])
                    prefix = "".join(self.text["abstract"][:start])
                    for candidate in (url, url.split("://", 1)[1]):
                        expected = normalized(prefix + candidate).removeprefix("Abstract:").strip()
                        if len(metadata) == 1 and normalized(metadata[0]).startswith(expected):
                            replacement = candidate
                            break
                self.text["abstract"][start:] = [replacement]
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break

    def handle_data(self, value):
        active = set().union(*(selected for _, selected in self.stack)) if self.stack else set()
        for key in active:
            self.text[key].append(value)

    def one_meta(self, name):
        values = self.meta.get(name, [])
        if len(values) != 1 or not values[0].strip():
            raise ValueError("Missing or conflicting official abstract metadata")
        return normalized(values[0])


HISTORY = re.compile(
    r"\[v(?P<number>[1-9]\d*)\]\s*"
    r"(?P<time>(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),\s+\d{1,2}\s+"
    r"[A-Z][a-z]{2}\s+\d{4}\s+\d{2}:\d{2}:\d{2}\s+UTC)"
)


def parse_arxiv_abs(body, identifier, version, *, html_parser_version=1):
    if re.fullmatch(r"(?:\d{4}\.\d{4,5}|[A-Za-z][A-Za-z0-9.-]*/\d{7})", identifier) is None:
        raise ValueError("Invalid requested abstract identifier")
    if re.fullmatch(r"v[1-9]\d*", version) is None:
        raise ValueError("Fixed abstract version required")
    parser = AbstractPage(html_parser_version)
    parser.feed(body.decode("utf-8"))
    parser.close()
    url = f"https://arxiv.org/abs/{identifier}{version}"
    if parser.one_meta("og:url") != url or parser.one_meta("citation_arxiv_id") != identifier:
        raise ValueError("Official abstract identity differs from requested version")
    if not normalized("".join(parser.text["title"])).startswith(f"[{identifier}{version}]"):
        raise ValueError("Official abstract page title does not name the requested version")
    title = parser.one_meta("citation_title")
    heading = normalized("".join(parser.text["heading"])).removeprefix("Title:").strip()
    abstract = parser.one_meta("citation_abstract")
    shown_abstract = normalized("".join(parser.text["abstract"])).removeprefix("Abstract:").strip()
    compare = display_text if html_parser_version >= 2 else normalized
    if compare(title) != compare(heading) or compare(abstract) != compare(shown_abstract):
        raise ValueError("Official abstract visible text and metadata disagree")
    authors = tuple(normalized(value) for value in parser.meta.get("citation_author", []))
    if not authors or any(not author for author in authors):
        raise ValueError("Official abstract has no complete author metadata")
    categories = tuple(
        dict.fromkeys(re.findall(r"\(([A-Za-z][A-Za-z0-9.-]*)\)", "".join(parser.text["subjects"])))
    )
    primary = re.findall(r"\(([A-Za-z][A-Za-z0-9.-]*)\)", "".join(parser.text["primary"]))
    if not categories or len(primary) != 1 or primary[0] not in categories:
        raise ValueError("Official abstract has incomplete category metadata")
    history = {}
    for match in HISTORY.finditer(normalized("".join(parser.text["history"]))):
        number = "v" + match["number"]
        if number in history:
            raise ValueError("Conflicting official submission-history timestamps")
        history[number] = datetime.strptime(
            normalized(match["time"]), "%a, %d %b %Y %H:%M:%S UTC"
        ).replace(tzinfo=timezone.utc)
    if "v1" not in history or version not in history or history[version] < history["v1"]:
        raise ValueError("Official abstract lacks exact version-history timestamps")
    pdf = f"https://arxiv.org/pdf/{identifier}{version}"
    if pdf not in parser.links and f"/pdf/{identifier}{version}" not in parser.links:
        raise ValueError("Official abstract lacks its pinned PDF link")
    return ArxivPaper(
        arxiv_id=identifier,
        version=version,
        title=title,
        authors=authors,
        abstract=abstract,
        categories=categories,
        primary_category=primary[0],
        abs_url=url,
        pdf_url=pdf,
        published=history["v1"],
        updated=history[version],
    )
