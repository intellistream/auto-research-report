"""Read the official date-specific announcement list, including explicit zeros."""

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urlsplit

# Official labels used by the daily preset. Other categories bind through the
# page's own catchup navigation and per-item subject codes instead of a guess.
CATEGORY_NAMES = {
    "cs.DC": "Distributed, Parallel, and Cluster Computing",
    "cs.LG": "Machine Learning",
    "cs.PF": "Performance",
}


def normalized(text):
    return " ".join(text.split())


@dataclass(frozen=True)
class AnnouncementHit:
    identifier: str
    section: str
    title: str
    abstract: str
    categories: tuple[str, ...]
    searchable: str
    position: int


@dataclass(frozen=True)
class AnnouncementPage:
    total: int
    hits: tuple[AnnouncementHit, ...]


class DailyList(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.heading, self.sections, self.text, self.items = [], [], [], []
        self.current = None
        self.catchup_categories = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        selected = set()
        if tag == "a":
            link = urlsplit(attrs.get("href", ""))
            match = re.fullmatch(r"/catchup/([A-Za-z0-9.-]+)/\d{4}-\d{2}-\d{2}", link.path)
            if match and (not link.netloc or link.netloc == "arxiv.org"):
                self.catchup_categories.add(match[1])
        if tag == "h1":
            selected.add("heading")
        if tag == "h3":
            self.sections.append([])
            selected.add("section")
        if tag == "dt":
            if self.current is not None or not self.sections:
                raise ValueError("Announcement item has no unique section")
            self.current = {
                "ids": [],
                "title": [],
                "abstract": [],
                "subjects": [],
                "all": [],
                "section": len(self.sections) - 1,
            }
        if self.current is not None:
            selected.add("all")
            if tag == "a" and attrs.get("title") == "Abstract":
                href = attrs.get("href", "")
                match = re.fullmatch(
                    r"(?:https://arxiv.org)?/abs/(\d{4}\.\d{4,5}|[A-Za-z][A-Za-z0-9.-]*/\d{7})",
                    href,
                )
                if match is None:
                    raise ValueError("Unexpected announcement abstract link")
                self.current["ids"].append(match[1])
            if "list-title" in classes:
                selected.add("title")
            if "list-subjects" in classes:
                selected.add("subjects")
            if tag == "p" and "mathjax" in classes:
                selected.add("abstract")
        if tag == "br":
            self.handle_data(" ")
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

    def handle_endtag(self, tag):
        if tag == "dd" and self.current is not None:
            self.items.append(self.current)
            self.current = None
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, text):
        self.text.append(text)
        active = set().union(*(selected for _, selected in self.stack)) if self.stack else set()
        if "heading" in active:
            self.heading.append(text)
        if "section" in active:
            self.sections[-1].append(text)
        if self.current is not None:
            for key in active.intersection({"title", "abstract", "subjects", "all"}):
                self.current[key].append(text)


def parse_daily_list(body, day, page_number, *, category):
    parser = DailyList()
    parser.feed(body.decode("utf-8"))
    parser.close()
    heading = normalized("".join(parser.heading))
    stamp = day.strftime("%a, %d %b %Y")
    # Official pages use both "02 Dec" and "2 Dec". Bind either spelling to
    # the same requested calendar date, then keep the remaining checks exact.
    if not heading.endswith(" on " + stamp):
        stamp = stamp.replace(", 0", ", ")
    if not heading.startswith("Catchup results for ") or not heading.endswith(" on " + stamp):
        raise ValueError("Announcement page does not name the exact requested date")
    if category in CATEGORY_NAMES:
        if heading != f"Catchup results for {CATEGORY_NAMES[category]} on {stamp}":
            raise ValueError("Announcement page names a different category")
    elif not parser.catchup_categories:
        raise ValueError("Announcement page has no verifiable category identity")
    if parser.catchup_categories and parser.catchup_categories != {category}:
        raise ValueError("Announcement navigation names a different category")
    totals = re.findall(
        r"Total of (\d+) entries for " + re.escape(stamp), normalized("".join(parser.text))
    )
    if not totals or len(set(totals)) != 1:
        raise ValueError("Announcement page lacks an unambiguous total")
    total = int(totals[0])
    expected = min(2000, max(0, total - (page_number - 1) * 2000))
    if parser.current is not None or len(parser.items) != expected:
        raise ValueError("Announcement page is truncated or has an inconsistent count")
    if total == 0 and (
        page_number != 1 or "No updates for " + stamp not in normalized("".join(parser.text))
    ):
        raise ValueError("Zero announcement page lacks an explicit no-updates statement")
    sections = []
    for raw_section in parser.sections:
        section = normalized("".join(raw_section))
        match = re.fullmatch(
            r"(New|Cross|Replacement) submissions \(showing (\d+) of (\d+) entries\)", section
        )
        if match is None:
            raise ValueError("Unknown announcement section")
        shown, section_total = int(match[2]), int(match[3])
        if not shown <= section_total <= total:
            raise ValueError("Announcement section total conflicts with the page total")
        sections.append((match[1].lower(), shown))
    hits = []
    for position, item in enumerate(parser.items, 1):
        if len(item["ids"]) != 1:
            raise ValueError("Announcement lacks one abstract identity")
        title = normalized("".join(item["title"])).removeprefix("Title:").strip()
        abstract = normalized("".join(item["abstract"]))
        categories = tuple(
            dict.fromkeys(re.findall(r"\(([A-Za-z][A-Za-z0-9.-]*)\)", "".join(item["subjects"])))
        )
        if not title or not abstract or not categories:
            raise ValueError("Announcement lacks requested title, abstract or categories")
        if sections[item["section"]][0] != "replacement" and category not in categories:
            raise ValueError("Announcement item is outside the requested category")
        hits.append(
            AnnouncementHit(
                item["ids"][0],
                sections[item["section"]][0],
                title,
                abstract,
                categories,
                normalized("".join(item["all"])),
                position,
            )
        )
    if len({hit.identifier for hit in hits}) != len(hits):
        raise ValueError("Duplicate identities on announcement page")
    for section_number, (_, shown) in enumerate(sections):
        if sum(item["section"] == section_number for item in parser.items) != shown:
            raise ValueError("Announcement section count differs from visible entries")
    return AnnouncementPage(total, tuple(hits))
