"""Source and release checks for the reader projection, independent of Card approval."""

import hashlib
import json
import re
from collections import Counter
from difflib import SequenceMatcher

from sage_vllm_daily.daily_report.prose import PROSE_FIELDS, source_terms_readable

FIELDS = ("title_zh", *PROSE_FIELDS)
LIMITS = dict(zip(FIELDS, (42, 130, 130, 235), strict=True))
PLACEHOLDER = re.compile(
    r"未通过自动核对|具体(?:情况|做法|结果|内容)见来源|尚未整理完成|首次分析未完成|"
    r"暂缺问题|仍待核对|尚不足以(?:概括|确认)|原始条目描述的改动为|"
    r"需要人工核查|中文标题暂未生成|没有已核实|归纳生成待核查|以原文为准|"
    r"暂无具体(?:说明|内容)|^\s*待核[实查]"
)


def reader_source_hash(sources):
    return hashlib.sha256(json.dumps(sources, ensure_ascii=False).encode()).hexdigest()


def paragraph(text):
    parts = [line.strip() for line in text.splitlines() if line.strip()]
    return "".join(
        part + ("。" if i < len(parts) - 1 and part[-1] not in "。！？；.!?" else "")
        for i, part in enumerate(parts)
    )


def reader_field(key, text, sources):
    if not isinstance(text, str) or not text.strip():
        return False
    chinese = len(re.findall(r"[\u3400-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    return (
        not PLACEHOLDER.search(text)
        and len(text) <= LIMITS[key]
        and "\n" not in text and "\r" not in text and "`" not in text
        and chinese >= (5 if key == "title_zh" else 8)
        and latin <= max(12, chinese)
        and source_terms_readable(text, sources)
        and (key != "title_zh" or not re.search(r"[。！？：；]", text))
    )


def repeated_method(fields):
    def normalized(key):
        return re.sub(r"\W", "", fields.get(key, "")).casefold()

    method = normalized("optimization")
    return bool(method) and (
        method == normalized("title_zh")
        or SequenceMatcher(None, normalized("problem"), method).ratio() >= 0.8
    )


def archived_reader_sources(collection, day, originals):
    """Use the same cutoff and matching version as SearchEvents, even without a Card."""
    from sage_vllm_daily.collectors.snapshot import daily_window
    from sage_vllm_daily.operators.search._initial_evidence import (
        _split_materials,
        diff_payload,
        latest_admissible_diff,
    )

    if collection is None:
        return {}
    if collection.request.window != type(collection.request.window).for_day(day):
        raise ValueError("Reader collection does not cover the report date")
    _, cutoff = daily_window(day)
    materials = {m.material_id: m for m in collection.materials}
    output = {}
    for record in collection.records:
        if not record.record_id.startswith("github:pull:"):
            continue
        eligible, _ = _split_materials(record, materials, cutoff)
        card = originals.get(record.record_id)
        version = getattr(getattr(card, "event", None), "version", None)
        if version is None:
            diff = latest_admissible_diff(collection, record, cutoff)
        else:
            diff = materials.get(version.patch.material_id) if version.patch else None
        sections = [(m.material_id, m.content[:18000 if m.kind == "pr_body" else 2500])
                    for m in eligible if m.kind != "code_diff"]
        if diff is not None and diff in eligible and (patch := diff_payload(diff)):
            files = sorted(
                (f for f in patch["files"] if isinstance(f, dict) and f.get("patch")),
                key=lambda f: str(f.get("filename", "")).startswith(("docs/", "tests/", ".github/")),
            )
            sections[1:1] = [(f"{diff.material_id}:{f.get('filename', i)}",
                              f"{f.get('filename', '')}\n{str(f['patch'])[:2400]}")
                             for i, f in enumerate(files[:4])]
        output[record.record_id] = dict(sections[:6])
    return output


def reader_sources(card, archived):
    sources = dict(archived)
    if card is not None:
        for item in card.evidence_items:
            if item.source_type != "diff" or not sources:
                sources.setdefault(item.item_id, item.text[:8000])
    return dict(list(sources.items())[:8])


def apply_reader_projection(batch, originals, archived, writer):
    """Keep the upstream status and placement while replacing display prose only."""
    blockers = {}

    def checked(content, card_id, record_id):
        card = originals.get(card_id)
        sources = reader_sources(card, archived.get(record_id, {}))
        fields = {key: getattr(content, key) for key in FIELDS}
        if all(reader_field(key, text, sources.values()) for key, text in fields.items()) and not repeated_method(fields):
            return None
        return recover(content, card_id, sources)

    def recover(content, card_id, sources):
        fields = writer(card_id, sources) if sources else {}
        missing = [key for key in FIELDS if not reader_field(key, fields.get(key), sources.values())]
        if not missing and repeated_method(fields):
            missing = ["optimization"]
        if missing:
            blockers[card_id] = {"fields": missing, "sources": list(sources)}
            return content
        return content.model_copy(update={
            **{key: fields[key] for key in FIELDS},
            "body": None,
            "reader_checked": True,
            "original_title": content.original_title or content.title_zh,
            "title_status": "generated",
            "title_error": None,
        })

    from sage_vllm_daily.contracts.daily_report import ReportContent

    for raw in batch.cards:
        content = ReportContent.model_validate(raw["display_content"])
        identity = raw["card_id"]
        updated = checked(content, identity, identity)
        if updated is not None:
            raw["display_content"] = updated.model_dump(mode="json")
    if batch.pending_in_body:
        for item in batch.pending_cards:
            record_id = item.work_id.replace("github:", "github:pull:", 1).replace("#", ":", 1)
            sources = reader_sources(originals.get(item.card_id), archived.get(record_id, {}))
            item.content = recover(item.content, item.card_id, sources)
    return blockers


def compact_overview_source(entries):
    """A fallback uses actual reader titles, without synthesizing unsupported effects."""
    counts = Counter(e["chapter"] for e in entries)
    paragraphs = []
    for chapter, _ in counts.most_common(2):
        titles = list(dict.fromkeys(e["title"].rstrip("。") for e in entries if e["chapter"] == chapter))
        label = chapter.split(" ", 1)[-1].replace("Prefill ", "").replace("Decode ", "")
        if titles:
            paragraphs.append(f"{label}方面，" + "、".join(titles[:3]) + "。")
    return "\n\n".join(paragraphs)
