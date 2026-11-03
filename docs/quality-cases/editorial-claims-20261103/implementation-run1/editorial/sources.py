"""Deterministic physical-line catalog over existing captured EvidenceItems."""

import hashlib
import re

from sage_vllm_daily.contracts.editorial import SourceBlock, SourceCatalog
from sage_vllm_daily.schemas import EvidenceItem


def catalog_from_items(items: list[EvidenceItem]) -> SourceCatalog:
    blocks = []
    seen: dict[str, EvidenceItem] = {}
    for item in items:
        if item.item_id in seen:
            if item != seen[item.item_id]:
                raise ValueError("conflicting EvidenceItem identity")
            continue
        seen[item.item_id] = item
        identity = hashlib.sha256(
            (item.item_id + "\0" + item.locator + "\0" + item.text).encode("utf-8")
        ).hexdigest()[:20]
        group = f"{identity}:root"
        headings: list[tuple[int, str]] = []
        fence = None
        for number, line in enumerate(item.text.splitlines(), 1):
            stripped = line.strip()
            if not stripped:
                continue
            source_id = f"{identity}:L{number}"
            marker = re.match(r"^(`{3,}|~{3,})", stripped)
            in_code = fence is not None
            if marker:
                fence = None if fence == marker[1][0] else marker[1][0]
            md = re.match(r"^(#{1,6})\s+", stripped)
            lead = re.match(r"^\*\*[^*]+(?:[.:：]\*\*|\*\*(?:\s*[:：])?$)", stripped)
            colon = stripped.endswith((":", "：")) and not re.match(r"^[-*+>|`]", stripped)
            if not in_code and not marker and (md or lead or colon):
                level = len(md[1]) if md else 7
                while headings and headings[-1][0] >= level:
                    headings.pop()
                group = f"{identity}:G{number}"
                ancestry = [h[1] for h in headings]
                headings.append((level, source_id))
            else:
                ancestry = [h[1] for h in headings]
            blocks.append(
                SourceBlock(
                    source_id=source_id,
                    item_id=item.item_id,
                    group_id=group,
                    source_type=item.source_type,
                    locator=item.locator,
                    text=line,
                    line_start=number,
                    line_end=number,
                    ancestry=ancestry,
                    truncated=item.truncated,
                )
            )
    return SourceCatalog(blocks=blocks)
