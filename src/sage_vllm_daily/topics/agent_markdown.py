"""Deterministic, offline Agent Markdown projection of saved topic reports.

Markdown is a readable projection; the canonical JSON preserves every field.
No quality adjudication, source fetching, title generation or clock is used here.
"""

import json
import re
import string
import unicodedata
from collections import defaultdict
from collections.abc import Mapping
from copy import deepcopy
from ipaddress import ip_address
from typing import Any
from urllib.parse import quote, urlsplit

from .reports import COMPARISON_HEADERS, reader_comparison_tables

AGENT_CONTRACT_VERSION = 1

_STATUSES = {"sufficient", "limited", "insufficient", "unavailable"}
_SOURCE_LISTS = {"sourceIds", "abstractSourceIds", "evidenceIds", "addedSourceIds"}
_INLINE_SOURCE = re.compile(r"\[source:([^\]\r\n]+)\]")


def _json(value: Any, *, indent: int | None = None) -> str:
    # ASCII escapes also preserve lone surrogates in UTF-8 JSON. Reject
    # non-JSON values/NaN rather than silently stringify them.
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True, indent=indent)


def _yaml(value: Any) -> str:
    # JSON flow collections/quoted scalars are a YAML 1.2 subset, except that
    # JSON's UTF-16 surrogate pairs do NOT combine into one YAML code point.
    # Leave ordinary Unicode literal, escape controls using YAML's \u / \U.
    return "".join(
        (f"\\u{ord(char):04x}" if ord(char) <= 0xFFFF else f"\\U{ord(char):08x}")
        if unicodedata.category(char).startswith("C") or char in "\u2028\u2029"
        else char
        for char in json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)
    )


def _json_tree(value: Any) -> None:
    """Reject Python-only shapes that json.dumps would silently coerce."""
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("Report JSON object keys must be strings")
            _json_tree(item)
    elif isinstance(value, list):
        for item in value:
            _json_tree(item)
    elif type(value) not in {str, int, float, bool, type(None)}:
        raise TypeError("Report values must use native JSON types")


def build_agent_report_json(
    report: Mapping[str, Any],
    *,
    job_id: str,
    source_commit: str,
    agent_contract_version: int = AGENT_CONTRACT_VERSION,
) -> dict[str, Any]:
    """Copy all JSON-compatible fields and attach authoritative Agent metadata.

    Normally the result is the report plus three top-level metadata fields. If
    any existing metadata value conflicts, the entire original is stored under
    ``report`` instead; even a pre-existing ``report`` field stays intact there.
    Non-JSON data raises TypeError/ValueError, never a lossy coercion.
    """
    original = deepcopy(dict(report))
    metadata = {
        "agentContractVersion": agent_contract_version,
        "jobId": job_id,
        "sourceCommit": source_commit,
    }
    result = (
        {"report": original, **metadata}
        if any(
            key in original and (type(original[key]) is not type(value) or original[key] != value)
            for key, value in metadata.items()
        )
        else {**original, **metadata}
    )
    _json(result)  # Also detects circular structures before walking the tree.
    _json_tree(result)
    return result


def _controls(text: str) -> str:
    return "".join(
        {"\n": r"\n", "\r": r"\r", "\t": r"\t"}.get(
            char, f"\\u{ord(char):04x}" if ord(char) <= 0xFFFF else f"\\U{ord(char):08x}"
        )
        if unicodedata.category(char).startswith("C") or char in "\u2028\u2029"
        else char
        for char in text
    )


def _text(value: Any) -> str:
    # Treat saved prose as text, not executable Markdown/HTML. In particular,
    # newlines, thematic breaks, list/heading markers and fences cannot escape.
    return "".join(
        {"&": "&amp;", "<": "&lt;", ">": "&gt;"}.get(char, "\\" + char)
        if char in string.punctuation
        else char
        for char in _controls(str(value))
    )


def _ticks(text: str, minimum: int = 3) -> str:
    return "`" * max(minimum, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))


def _code(text: str) -> str:
    text = _controls(text)
    fence = _ticks(text, 1)
    return f"{fence} {text} {fence}"


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _rows(value: Any) -> list:
    return value if isinstance(value, list) else []


def _safe_url(value: Any) -> str | None:
    """Validate syntax locally; never resolve hosts or repair missing URLs."""
    if (
        not isinstance(value, str)
        or not value
        or any(
            char.isspace() or unicodedata.category(char).startswith("C") or char == "\\"
            for char in value
        )
    ):
        return None
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        if (
            parsed.scheme not in {"http", "https"}
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port == 0
        ):
            return None
        try:
            ip_address(host)
        except ValueError:
            labels = host.encode("idna").decode("ascii").rstrip(".").split(".")
            if len(host) > 253 or any(
                not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                for label in labels
            ):
                return None
    except (ValueError, UnicodeError):
        return None
    # Angle-delimited destinations prevent parentheses from ending a link;
    # percent-encode delimiter/HTML characters without decoding the saved URL.
    return quote(value, safe=":/?#[]@!$&+,;=%-._~")


def render_agent_markdown(
    report: Mapping[str, Any],
    *,
    job_id: str,
    source_commit: str,
    report_json_url: str | None = None,
    embed_canonical_json: bool = False,
) -> str:
    """Render fixed sections from saved fields, preserving quality/read depth.

    ``generated_at`` is generation.capturedAt, falling back to legacy asOf only
    when capturedAt is absent; missing time stays null. Citation resolution
    requires one exact reference ID and a valid HTTP(S) reference URL. Source
    metadata supplements that entry but can never repair an invalid reference.
    Untrusted Markdown is escaped; original bytes remain in canonical JSON.
    """
    canonical = build_agent_report_json(report, job_id=job_id, source_commit=source_commit)
    title = report.get("title")
    if not isinstance(title, str) or not title.strip():
        title = "主题研究"
    saved_quality = _mapping(report.get("quality"))
    status = saved_quality.get("status")
    if not isinstance(status, str) or status not in _STATUSES:
        status = "unknown"
    quality = {
        **saved_quality,
        "status": status,
        "bodyProduced": saved_quality.get("bodyProduced"),
        "missingRequirements": saved_quality.get("missingRequirements", []),
        "reasonCodes": saved_quality.get("reasonCodes", []),
        "nextActions": saved_quality.get("nextActions", []),
    }
    limitations = report.get("limitations", [])
    frontmatter = {
        "agent_contract_version": AGENT_CONTRACT_VERSION,
        "job_id": job_id,
        "source_commit": source_commit,
        "title": title,
        "generated_at": _mapping(report.get("generation")).get("capturedAt", report.get("asOf")),
    }
    lines = ["---", *(f"{key}: {_yaml(value)}" for key, value in frontmatter.items()), "quality:"]
    for key in ("status", "bodyProduced", "missingRequirements", "reasonCodes", "nextActions"):
        lines.append(f"  {key}: {_yaml(quality[key])}")
    lines.append(f"limitations: {_yaml(limitations)}")
    if report_json_url is not None:
        # Metadata only, not an active Markdown link (relative API paths allowed).
        lines.append(f"report_json: {_yaml(report_json_url)}")
    lines.extend(["---", "", f"# {_text(title)}", "", "> **质量与证据边界**"])
    lines.append(f"> quality.status: **{status}**")
    notices = {
        "sufficient": "证据充分仅限原报告的检索与阅读范围。",
        "limited": "研究质量受限，不能视为完整综述。",
        "insufficient": "研究证据不足，不能视为完整综述。",
        "unavailable": "研究综合不可用，尚未形成可核查结论。",
        "unknown": "研究质量未知，原报告未记录可识别的质量状态。",
    }
    lines.append("> " + notices[status])
    for key in ("bodyProduced", "missingRequirements", "reasonCodes", "nextActions"):
        lines.append(f"> {key}: {_code(_json(quality[key]))}")
    lines.append("> limitations: " + _code(_json(limitations)))
    for limitation in _rows(limitations):
        lines.append("> - " + _text(limitation))
    # Do not infer papersRead or directSources from a source's presence.
    lines.append("> evidence: " + _code(_json(saved_quality.get("evidence"))))

    references = defaultdict(list)
    originals = defaultdict(list)
    readings = defaultdict(list)
    for row in _rows(report.get("references")):
        if isinstance(row, Mapping) and isinstance(row.get("id"), str):
            references[row["id"]].append(row)
    for group, kind in (("papers", "paper"), ("pullRequests", "pr")):
        for row in _rows(report.get(group)):
            if isinstance(row, Mapping) and isinstance(row.get("id"), str):
                originals[row["id"]].append({"kind": kind, **row})
    for row in _rows(report.get("evidenceReadings")):
        if isinstance(row, Mapping) and isinstance(row.get("sourceId"), str):
            readings[row["sourceId"]].append(row)
    used_ids = set()

    def resolved_url(source_id):
        matches = references.get(source_id, [])
        return _safe_url(matches[0].get("url")) if len(matches) == 1 else None

    def citations(ids):
        markers = []
        for source_id in _rows(ids):
            if not isinstance(source_id, str):
                continue
            used_ids.add(source_id)
            markers.append(_code(f"[source:{source_id}]"))
            if resolved_url(source_id) is None:
                markers.append(_code(f"[unresolved source:{source_id}]"))
        return " ".join(markers)

    def prose(value):
        text = str(value)
        parts, start = [], 0
        for match in _INLINE_SOURCE.finditer(text):
            parts.extend([_text(text[start : match.start()]), citations([match[1]])])
            start = match.end()
        parts.append(_text(text[start:]))
        return "".join(parts)

    def details(value, indent=0):
        """Keep entire structured receipts, including future nested fields."""
        prefix = " " * indent + "- "
        if isinstance(value, Mapping):
            if not value:
                return [prefix + "{}"]
            output = []
            for key, item in sorted(value.items()):
                label = prefix + _code(str(key)) + ":"
                if key in _SOURCE_LISTS and isinstance(item, list):
                    output.append(label + " " + (citations(item) or "[]"))
                elif key == "sourceId" and isinstance(item, str):
                    output.append(label + " " + citations([item]))
                elif isinstance(item, (Mapping, list)) and item:
                    output.extend([label, *details(item, indent + 4)])
                else:
                    scalar = prose(item) if isinstance(item, str) else _code(_json(item))
                    output.append(label + " " + scalar)
            return output
        if isinstance(value, list):
            if not value:
                return [prefix + "[]"]
            output = []
            for item in value:
                if isinstance(item, (Mapping, list)):
                    # A bare '-' can become a Setext heading underline on the
                    # preceding receipt label. Keep every list marker nonempty.
                    output.extend([prefix + "item:", *details(item, indent + 4)])
                else:
                    output.append(
                        prefix + (prose(item) if isinstance(item, str) else _code(_json(item)))
                    )
            return output
        return [prefix + (prose(value) if isinstance(value, str) else _code(_json(value)))]

    def section(heading, value):
        lines.extend(["", "## " + heading, "", *details(value)])

    lines.extend(["", "## Abstract", "", prose(report.get("abstract", "")) or "未提供摘要。"])
    if report.get("abstractSourceIds"):
        lines.extend(["", citations(report["abstractSourceIds"])])
    section("Research Questions", report.get("researchQuestions", []))
    if "questionCoverage" in saved_quality:
        planned = _rows(_mapping(report.get("queryPlan")).get("questions"))
        question_texts = (
            {
                row["id"]: row["text"]
                for row in planned
                if isinstance(row, Mapping) and isinstance(row.get("id"), str) and "text" in row
            }
            if planned
            else {
                f"q{index}": text
                for index, text in enumerate(_rows(report.get("researchQuestions")), 1)
            }
        )
        lines.extend(["", "### quality.questionCoverage", ""])
        for row in _rows(saved_quality["questionCoverage"]):
            question_id = _mapping(row).get("questionId")
            item = {"coverage": row}
            if isinstance(question_id, str) and question_id in question_texts:
                item["questionText"] = question_texts[question_id]
            lines.extend(details(item))
    lines.extend(["", "## Core Findings & Sections", ""])
    sections = _rows(report.get("sections"))
    if not sections:
        lines.append("未提供研究正文；参见原报告质量状态。")
    for row in sections:
        row = _mapping(row)
        lines.extend(["### " + _text(row.get("title", "研究正文")), ""])
        for paragraph in _rows(row.get("paragraphs")):
            lines.extend([prose(paragraph), ""])
        lines.extend(
            details(
                {key: value for key, value in row.items() if key not in {"title", "paragraphs"}}
            )
        )
        lines.append("")
    section("Taxonomy", report.get("taxonomy", []))
    if report.get("withdrawnClaims"):
        section("Withdrawn Claims (revision history)", report["withdrawnClaims"])
    for heading, rows in reader_comparison_tables(report):
        lines.extend(
            [
                "",
                "### " + _text(heading),
                "",
                "| " + " | ".join(COMPARISON_HEADERS) + " |",
                "| " + " | ".join(["---"] * len(COMPARISON_HEADERS)) + " |",
            ]
        )
        for cells, ids in rows:
            lines.append("| " + " | ".join(_text(cell) for cell in [*cells, ", ".join(ids)]) + " |")
    section(
        "Gaps & Review",
        {key: report.get(key, [] if key == "gaps" else {}) for key in ("gaps", "review")},
    )
    synthesis = _mapping(report.get("researchSynthesis"))
    if synthesis:
        lines.extend(["", "### researchSynthesis", "", *details(synthesis)])
    section(
        "Methodology & Coverage",
        {
            key: report.get(key, {})
            for key in ("methodology", "coverage", "researchProcess", "paperReview", "prCoverage")
        },
    )
    lines.extend(
        [
            "",
            "## Evidence Reading & References",
            "",
            "阅读深度仅转录保存的 readDepth；缺失值为 unknown，不推断已阅读全文。",
        ]
    )

    def source_entry(source_id):
        entry = ["", "### " + citations([source_id]), ""]
        source_rows = originals.get(source_id, [])
        ref_rows = references.get(source_id, [])
        source = {**(source_rows[0] if source_rows else {}), **(ref_rows[0] if ref_rows else {})}
        entry.extend(
            [
                "- id: " + _code(source_id),
                "- kind: " + _text(source.get("kind", "unknown")),
                "- title: " + _text(source.get("title", "未提供标题")),
            ]
        )
        url = resolved_url(source_id)
        if url is None:
            entry.append("- URL: unresolved（引用表缺失、ID 重复或 URL 非法；未补造链接）。")
        else:
            entry.append(f"- URL: [source URL](<{url}>)")
        for key in ("abstract", "summary"):
            if key in source:
                entry.append(f"- {key}: " + prose(source[key]))
        records = readings.get(source_id) or [
            row for row in source_rows or ref_rows if "readDepth" in row
        ]
        if not records:
            entry.append("- readDepth: " + _code("unknown"))
        for record in records:
            entry.append("- readDepth: " + _code(str(record.get("readDepth", "unknown"))))
            entry.extend(details(record, 4))
        return entry

    # Render known evidence first: its excerpts may themselves mention source
    # IDs. Then emit one sorted index including all such unresolved citations.
    entries = {
        source_id: source_entry(source_id)
        for source_id in sorted(set(references) | set(originals) | set(readings))
    }
    if not entries and not used_ids:
        lines.extend(["", "无来源记录。"])
    for source_id in sorted(set(entries) | used_ids):
        lines.extend(entries[source_id] if source_id in entries else source_entry(source_id))
    if embed_canonical_json:
        payload = _json(canonical, indent=2)
        # Longer than every run in both saved JSON and rendered prose.
        fence = _ticks("\n".join(lines) + "\n" + payload)
        lines.extend(["", "## Canonical Report JSON", "", fence + "json", payload, fence])
    return "\n".join(lines).rstrip() + "\n"
