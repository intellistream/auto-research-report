"""Bounded source inventory, independent of writer/extractor completeness claims.

Recognizers select source lines by explicit role markers; they do not infer
correctness or resource direction. All displayed content retains exact quotes.
"""

import re
from html.parser import HTMLParser

from sage_vllm_daily.contracts.editorial import BoundText, SourceRef
from sage_vllm_daily.contracts.editorial_facts import FactInventory, SourceFact, TestEvidence

AUTHOR_TYPES = {"pr_body", "arxiv_section", "arxiv_abstract"}
CONFIG = re.compile(
    r"\brequires?\b|documented contract|disabled by default|\bscope\b.*(?:only|applies)|"
    r"known unsupported|\bdefault\s+(?:precision|configuration|config|parallelism|mode)\s*:|不支持|要求|默认(?:关闭|禁用)|适用范围",
    re.I,
)
LIMITATION = re.compile(
    r"not tested|not (?:measure|compare|evaluate)|didn't (?:measure|check|test)|"
    r"small sample|only run on|known unsupported|\brejected\b|no longer bit.identical|"
    r"depends on run order|未(?:测试|测量|比较|验证)|不支持|不适用",
    re.I,
)
PROTOCOL = re.compile(
    r"cold start|\bwarmups?\b|\d+\s+steady.state\b|steady.state\s+(?:runs|rounds|iterations)\b|\d+\s+(?:runs|rounds)\b|"
    r"alternating arm order|shuffled call order|one value per server run|median across calls|"
    r"冷启动|预热|稳态|交替.*顺序",
    re.I,
)


_TABLE_TAGS = {"table", "caption", "tr", "th", "td", "thead", "tbody", "tfoot", "col", "colgroup"}


class _HTMLProse(HTMLParser):
    """Exclude table spans; recover only closed, plain-text caption excerpts.

    Captions containing child markup/entities are intentionally unsupported.
    The full source remains in the catalog, without guessing visible content.
    """

    def __init__(self, blocks):
        super().__init__(convert_charrefs=False)
        self.blocks = {block.line_start: block for block in blocks}
        self.excluded_lines = set()
        self.starts = {}
        self.depth = 0
        self.caption = None
        self.pending = []
        self.captions = []
        self.safe = True

    def handle_starttag(self, tag, attrs):
        line = self.getpos()[0]
        if tag in _TABLE_TAGS:
            self.starts.setdefault(tag, []).append(line)
            self.excluded_lines.add(line)
        if self.caption is not None:
            self.caption["safe"] = False
        if tag == "table":
            self.depth += 1
            if self.depth == 1:
                self.safe, self.pending = True, []
            else:
                self.safe = False
        elif tag == "caption" and self.depth == 1:
            self.caption = {"safe": True, "refs": []}

    def handle_endtag(self, tag):
        line = self.getpos()[0]
        if self.starts.get(tag):
            start = self.starts[tag].pop()
            self.excluded_lines.update(range(start, line + 1))
        elif tag in _TABLE_TAGS:
            self.excluded_lines.add(line)
        if tag == "caption" and self.caption is not None:
            if self.caption["safe"] and self.caption["refs"]:
                self.pending.append(self.caption["refs"])
            self.caption = None
        elif tag == "table" and self.depth:
            self.depth -= 1
            if not self.depth:
                if self.safe:
                    self.captions.extend(self.pending)
                self.pending, self.caption = [], None

    def handle_data(self, data):
        if self.caption is None:
            return
        start = self.getpos()[0]
        for offset, part in enumerate(data.splitlines()):
            quote = part.strip()
            if not quote:
                continue
            block = self.blocks.get(start + offset)
            if block is None or quote not in block.text:
                self.caption["safe"] = False
            else:
                self.caption["refs"].append(SourceRef(source_id=block.source_id, quote=quote))

    def handle_entityref(self, name):
        if self.caption is not None:
            self.caption["safe"] = False

    handle_charref = handle_entityref
    handle_comment = handle_entityref
    handle_decl = handle_entityref

    def finish(self):
        end = max(self.blocks, default=0)
        lines = [
            self.blocks[line].text if line in self.blocks else "" for line in range(1, end + 1)
        ]
        self.feed("\n".join(lines))
        self.close()
        for starts in self.starts.values():
            for start in starts:
                self.excluded_lines.update(range(start, end + 1))
        return {
            self.blocks[line].source_id for line in self.excluded_lines if line in self.blocks
        }, self.captions


def _scan_prose(catalog, table_source_ids=None):
    accepted, excluded = [], []
    fences = {}
    for block in catalog.blocks:
        text = block.text.strip()
        marker = re.match(r"^(`{3,}|~{3,})", text)
        fence = fences.get(block.item_id)
        if marker:
            if fence is None:
                fences[block.item_id] = (marker[1][0], len(marker[1]))
            elif marker[1][0] == fence[0] and len(marker[1]) >= fence[1]:
                fences.pop(block.item_id)
        if (
            fence
            or marker
            or block.truncated
            or block.source_type not in AUTHOR_TYPES | {"review_comment"}
        ):
            excluded.append(block.source_id)
        else:
            accepted.append(block)
    by_item = {}
    for block in accepted:
        by_item.setdefault(block.item_id, []).append(block)
    html_ids, captions = set(), []
    for blocks in by_item.values():
        ids, fragments = _HTMLProse(blocks).finish()
        html_ids.update(ids)
        captions.extend(fragments)
    omitted = html_ids | set(table_source_ids or ())
    prose = []
    for block in accepted:
        if block.source_id in omitted or "|" in block.text:
            excluded.append(block.source_id)
        else:
            prose.append(block)
    return prose, list(dict.fromkeys(excluded)), captions


def prose_blocks(catalog, table_source_ids=None):
    """Return ordinary prose; table rows/cells are never prose facts."""
    blocks, excluded, _ = _scan_prose(catalog, table_source_ids)
    return blocks, excluded


def html_caption_refs(catalog):
    """Plain caption excerpts with exact physical-line evidence, without cells."""
    return _scan_prose(catalog)[2]


def _test_kind(text):
    if re.search(r"\bUT\s*:|\bunit.tests?\b", text, re.I):
        return "UT"
    if re.search(r"\bE2E\s*:|\bend.to.end\b", text, re.I):
        return "E2E"
    if re.search(r"\bCorrectness\s*:.*\b\d+\s+prompts\b", text, re.I):
        return "other"
    if re.search(r"\bAccuracy\b.*\breference\b|relative error.*reference", text, re.I):
        return "accuracy"
    if re.search(
        r"\btests?\b.*(?:compare|check|passed|can't run)|\b\d+ passed\b|all passed", text, re.I
    ):
        return "other"
    return None


def _sentences(text):
    # Keep every returned excerpt byte-for-byte within its source line.
    return [part.strip() for part in re.split(r"(?<=[.!?。])\s+", text) if part.strip()]


def build_inventory(catalog, table_source_ids=None):
    blocks, excluded, captions = _scan_prose(catalog, table_source_ids)
    by_id = catalog.by_id()
    excerpts = [(b, [SourceRef(source_id=b.source_id, quote=b.text)], b.source_id) for b in blocks]
    for index, refs in enumerate(captions):
        first = by_id[refs[0].source_id]
        block = first.model_copy(update={"text": "\n".join(ref.quote for ref in refs)})
        excerpts.append((block, refs, f"{first.source_id}:caption:{index}"))
    inventory = FactInventory(
        scanned_source_ids=list(
            dict.fromkeys(ref.source_id for _, refs, _ in excerpts for ref in refs)
        ),
        excluded_source_ids=excluded,
    )
    for block, evidence, identity in excerpts:
        text = block.text
        common = dict(
            raw_text=text,
            evidence=evidence,
            group_id=block.group_id,
            item_id=block.item_id,
            ancestry=block.ancestry,
            source_type=block.source_type,
            attribution="author" if block.source_type in AUTHOR_TYPES else "reviewer",
        )
        kind = _test_kind(text)
        if kind:
            sentences = _sentences(text)
            inventory.tests.append(
                TestEvidence(
                    fact_id=f"{identity}:test",
                    test_kind=kind,
                    scope=text,
                    reference=next(
                        (s for s in sentences if re.search(r"\breference\b", s, re.I)), None
                    ),
                    limitations=[
                        s for s in sentences if LIMITATION.search(s) or "can't run on" in s
                    ],
                    **common,
                )
            )
        roles = []
        if CONFIG.search(text):
            roles.append("configuration")
        if LIMITATION.search(text):
            roles.append("limitation")
        if not kind and block.source_type in AUTHOR_TYPES and PROTOCOL.search(text):
            roles.append("performance_protocol")
        for role in roles:
            inventory.facts.append(SourceFact(fact_id=f"{identity}:{role}", role=role, **common))
    inventory.category_status = {
        role: "reported"
        if any(f.role == role for f in inventory.facts + inventory.tests)
        else "not_identified"
        for role in ("configuration", "performance_protocol", "limitation", "test")
    }
    return inventory


def facts_for_field(inventory, field):
    if field == "scope":
        selected = [f for f in inventory.facts if f.role in {"configuration", "limitation"}]
    elif field == "validation":
        selected = [t for t in inventory.tests if t.attribution == "author"]
    else:
        return []
    # A line may have two roles. Display it once, retaining the full inventory.
    return list({(f.evidence[0].source_id, f.raw_text): f for f in selected}.values())


def material_source_ids(inventory):
    return {ref.source_id for fact in inventory.facts + inventory.tests for ref in fact.evidence}


def applicable_protocols(record, catalog, inventory):
    targets = [b for b in catalog.blocks if b.group_id == record.group_id]
    by_id = catalog.by_id()
    result = []
    for fact in inventory.facts:
        if fact.role != "performance_protocol" or fact.attribution != "author":
            continue
        if fact.group_id == record.group_id:
            result.append(fact)
            continue
        # Only an explicit heading ancestor proves scope. Similar text, nearby
        # groups and root prose do not establish cross-experiment applicability.
        if targets and all(
            any(
                sid in by_id
                and by_id[sid].group_id == fact.group_id
                and by_id[sid].item_id == fact.item_id
                for sid in b.ancestry
            )
            for b in targets
        ):
            result.append(fact)
    return result


def enrich_experiment(record, catalog, inventory):
    result = record.model_copy(deep=True)
    protocols = applicable_protocols(record, catalog, inventory)
    if protocols:
        # Reported protocol is source-owned even when the extractor returns a
        # nonempty but partial or wrong-role value.
        result.protocol = BoundText(
            value="\n".join(f.raw_text for f in protocols),
            evidence=[ref for f in protocols for ref in f.evidence],
        )
    return result
