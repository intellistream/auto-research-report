"""Deterministic, uncapped agent Markdown; no delivery evaluation or export I/O."""

import json
import math
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from sage_vllm_daily.topics.report_schema import ResearchReportV2
from sage_vllm_daily.topics.reports import (
    _V2_ASCEND,
    _V2_COVERAGE,
    _V26_BUDGET,
    _compact_excerpt,
    _http_url,
    _is_v2_payload,
    _is_v26_report,
    _normalize_v2,
    _v2_check_scope_label,
    _v2_companion_label,
    _v2_companions_by_card,
    _v2_context,
    _v2_core_evidence,
    _v2_gate,
    _v2_gate_check_detail,
    _v2_gate_metrics,
    _v2_pr_state,
    _v2_url,
    _v26_budget_rows,
    _v26_coverage_rows,
    _v26_funnel_totals,
    is_v2_report,
    reader_analysis,
    sanitize_prose,
)


def _yaml_clean(value, warnings, path="frontmatter"):
    if isinstance(value, float) and not math.isfinite(value):
        warnings.append(f"Non-finite number at {path}; rendered as null.")
        return None
    if isinstance(value, Mapping):
        return {key: _yaml_clean(child, warnings, f"{path}.{key}") for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [
            _yaml_clean(child, warnings, f"{path}[{index}]") for index, child in enumerate(value)
        ]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise TypeError(f"Unsupported YAML value at {path}: {type(value).__name__}")


def _dump_yaml_frontmatter(data: Mapping[str, Any]) -> str:
    """Serialize the JSON-compatible YAML 1.2 subset without a YAML dependency."""
    warnings = []
    clean = _yaml_clean(data, warnings)
    if warnings:
        clean["render_warnings"] = list(
            dict.fromkeys([*(clean.get("render_warnings") or []), *warnings])
        )

    def scalar(value):
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if isinstance(value, float) and "e" in encoded:
            mantissa, exponent = encoded.split("e", 1)
            encoded = (mantissa if "." in mantissa else mantissa + ".0") + "e" + exponent
        # YAML treats these Unicode characters as breaks or forbidden controls,
        # even inside double quotes; escape them to retain exact JSON semantics.
        return re.sub(
            r"[<>\x7f-\x9f\ud800-\udfff\u2028\u2029\ufffe\uffff]",
            lambda match: f"\\u{ord(match[0]):04x}",
            encoded,
        )

    def lines(value, indent=0):
        prefix = " " * indent
        result = []
        entries = value.items() if isinstance(value, Mapping) else enumerate(value)
        for key, child in entries:
            if isinstance(value, Mapping):
                if not isinstance(key, str):
                    raise TypeError("YAML mapping keys must be strings")
                label = (
                    key
                    if re.fullmatch(r"[a-z_][a-z0-9_]*", key)
                    and key not in {"null", "true", "false", "yes", "no", "on", "off"}
                    else scalar(key)
                )
                lead = f"{prefix}{label}:"
            else:
                lead = prefix + "-"
            if isinstance(child, (Mapping, list, tuple)) and child:
                result.append(lead)
                result.extend(lines(child, indent + 2))
            else:
                result.append(lead + " " + scalar(child))
        return result

    return "---\n" + "\n".join(lines(clean) if clean else ["{}"]) + "\n---\n"


def _md_cell(value) -> str:
    """Escape literal content once, before assembling Markdown markup."""
    value = "" if value is None else str(value)
    value = re.sub(r"\s*[\r\n]+\s*", " ; ", value)
    value = re.sub(r"[\t\f\v ]+", " ", value).strip()
    value = value.replace("\\", "\\\\").replace("&", "&amp;")
    value = value.replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([|\[\]`*_])", r"\\\1", value)


def _md_prose(value) -> str:
    return _md_cell(sanitize_prose(value))


def _md_code(value) -> str:
    # Code spans do not process backslash escapes or entities. Use plain escaped
    # text for unusual identifiers so they cannot introduce raw markup or rows.
    value = "" if value is None else str(value)
    if re.search(r"[`<>|\r\n]", value):
        return _md_cell(value)
    return f"`{value}`" if value else "—"


def _md_link(label, url) -> str:
    label = _md_cell(label)
    try:
        valid = _http_url(url)
    except (ValueError, TypeError):
        return label
    if valid is False:
        return label
    # Preserve existing URL escapes but encode destination delimiters and spaces.
    destination = quote(url, safe=":/?#@!$&'*+,;=%~._-")
    return f"[{label}]({destination})"


def _source_url(item):
    try:
        return _v2_url(item)
    except (ValueError, TypeError):
        return None


def _table(headers, rows):
    if not rows:
        return ["No records.", ""]
    return [
        "| " + " | ".join(_md_cell(header) for header in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
        *("| " + " | ".join(row) + " |" for row in rows),
        "",
    ]


def _refs(item):
    return (
        ", ".join(
            _md_code(key)
            for key in dict.fromkeys(ref.get("ref_id") for ref in item.get("evidence_refs", []))
            if key
        )
        or "—"
    )


_MACHINE_FIELDS = {
    "source_id",
    "source_ids",
    "source_type",
    "paper_id",
    "pr_id",
    "arxiv_id",
    "route_id",
    "ref_id",
    "block_id",
    "url",
    "source_url",
    "reason_code",
    "stage",
    "repository",
    "state",
    "read_depth",
    "venue_tier",
    "publication_status",
    "vllm_status",
    "ascend_applicability",
    "check_scope",
    "check_status",
    "status",
    "relevance",
    "evidence_level",
    "merged_at",
    "authors",
    "period",
}


def _fields(value, prefix=""):
    """Flatten nested prose without dropping designs, authors or conditions."""
    result = []
    if isinstance(value, Mapping):
        for key, child in value.items():
            label = f"{prefix} / {key}" if prefix else key
            if isinstance(child, Mapping):
                result.extend(_fields(child, label))
            elif isinstance(child, (list, tuple)):
                if key in _MACHINE_FIELDS:
                    result.append(
                        f"- **{_md_cell(label)}:** " + "; ".join(_md_cell(item) for item in child)
                    )
                else:
                    for index, item in enumerate(child, 1):
                        result.extend(_fields(item, f"{label} {index}"))
            elif child is not None and child != "":
                render = _md_cell if key in _MACHINE_FIELDS else _md_prose
                result.append(f"- **{_md_cell(label)}:** {render(child)}")
    elif value is not None and value != "":
        result.append(f"- **{_md_cell(prefix or 'Details')}:** {_md_prose(value)}")
    return result


def _legacy_context(report):
    """Project historical prose while preserving verified degraded-report inventories."""
    normalized = _normalize_v2(report)
    nested = normalized.get("report_v2")
    nested_appendix = nested.get("appendices") if isinstance(nested, Mapping) else None
    nested = nested if isinstance(nested, Mapping) else {}
    if not isinstance(nested_appendix, Mapping):
        nested_appendix = {}
    appendix = normalized.get("appendices") or {}
    appendix = {
        **{key: value for key, value in nested_appendix.items() if key not in normalized},
        **(appendix if isinstance(appendix, Mapping) else {}),
    }
    warnings = []

    def deduplicate(items, id_key, collection):
        seen, result = set(), []
        for item in items:
            key = item.get(id_key)
            if key and key in seen:
                warnings.append(f"Duplicate source ID {key!r} in {collection}; kept first entry.")
                continue
            if key:
                seen.add(key)
            result.append(item)
        return result

    tiers = {
        key: deduplicate(appendix.get(key) or normalized.get(key) or [], id_key, key)
        for key, id_key in (
            ("secondary_papers", "paper_id"),
            ("secondary_prs", "pr_id"),
            ("excluded_papers", "source_id"),
            ("excluded_prs", "source_id"),
            ("merged_items", "source_id"),
        )
    }
    issues = list(
        appendix.get("verification_issues") or normalized.get("verification_issues") or []
    )
    coverage = {
        **(normalized.get("retrieval_coverage_summary") or {}),
        **{
            key: value
            for key, value in (appendix.get("retrieval_coverage_summary") or {}).items()
            if value is not None
        },
    }
    classified_paper_ids = {
        item.get("paper_id") or item.get("source_id")
        for item in [
            *tiers["secondary_papers"],
            *tiers["excluded_papers"],
            *(item for item in tiers["merged_items"] if item.get("source_type") == "paper"),
        ]
    } - {None, ""}
    classified_pr_ids = {
        item.get("pr_id") or item.get("source_id")
        for item in [
            *tiers["secondary_prs"],
            *tiers["excluded_prs"],
            *(item for item in tiers["merged_items"] if item.get("source_type") == "pr"),
            *(issue for issue in issues if issue.get("source_type") == "pr"),
        ]
    } - {None, ""}
    base = {"references": [], "papers": [], "pullRequests": [], **dict(report)}
    analysis = report.get("reader_analysis") or reader_analysis(base) or {}
    analysis = _normalize_v2(analysis)
    unread = [
        item
        for item in (
            appendix.get("unread_paper_index") or normalized.get("unread_paper_index") or []
        )
        if (item.get("paper_id") or item.get("id")) not in classified_paper_ids
    ]
    unread_ids = {item.get("paper_id") or item.get("id") for item in unread}
    papers = {}
    for index, item in enumerate(
        normalized.get("papers")
        or normalized.get("paper_cards")
        or nested.get("paper_cards")
        or [],
        1,
    ):
        key = item.get("paper_id") or item.get("id") or f"legacy-paper-{index}"
        if key not in unread_ids and key not in classified_paper_ids:
            papers.setdefault(key, {**item, **(item.get("reading_card_v2") or {}), "paper_id": key})
    progress = {
        item.get("source_id") or item.get("pr_id") or item.get("id"): item
        for item in normalized.get("pr_progress", [])
    }
    decisions = {
        item.get("source_id") or item.get("id"): item for item in normalized.get("pr_decisions", [])
    }
    candidates = list(
        normalized.get("pull_requests")
        or normalized.get("pr_cards")
        or nested.get("pr_cards")
        or []
    )
    known = {item.get("id") or item.get("pr_id") for item in candidates}
    candidates.extend(dict(item, id=key) for key, item in progress.items() if key not in known)
    candidates.extend(
        item
        for item in normalized.get("pending_pr_appendix", [])
        if (item.get("id") or item.get("source_id")) not in known
        and (item.get("id") or item.get("source_id")) not in progress
    )
    prs, archive = {}, []
    for index, item in enumerate(candidates, 1):
        key = item.get("pr_id") or item.get("id") or item.get("source_id") or f"legacy-pr-{index}"
        if key in classified_pr_ids:
            continue
        card = {**item, **decisions.get(key, {}), **progress.get(key, {}), "pr_id": key}
        if (
            card.get("relevance") in {"related", "deferred", "excluded", "pending"}
            or card.get("card_status") == "failed"
        ):
            archive.append(card)
        else:
            prs.setdefault(key, card)
    sources = {**papers, **prs}
    for item in [*tiers["secondary_papers"], *tiers["secondary_prs"]]:
        key = item.get("paper_id") or item.get("pr_id")
        if key:
            sources.setdefault(key, item)
    evidence, metric_keys = {}, {}

    def add_ref(ref, owner=None):
        ref_id = ref.get("ref_id")
        if not ref_id:
            return
        target = evidence.setdefault(ref_id, {})
        source_id = ref.get("source_id") or owner
        conflict = source_id and target.get("source_id") and source_id != target["source_id"]
        if conflict:
            warnings.append(
                f"Conflicting ref_id {ref_id!r}: source_id {target['source_id']!r} / {source_id!r}; kept first source."
            )
        for key, value in ref.items():
            if key == "metrics":
                seen = metric_keys.setdefault(ref_id, set())
                metrics = target.setdefault(key, [])
                for metric in value or []:
                    if metric not in seen:
                        seen.add(metric)
                        metrics.append(metric)
            elif not conflict and value and not target.get(key):
                target[key] = value
        if owner and not target.get("source_id"):
            target["source_id"] = owner

    catalog = appendix.get("evidence_catalog") or normalized.get("evidence_catalog") or []
    for ref in catalog:
        add_ref(ref)
    for source_id, card in {**papers, **prs}.items():
        for ref in card.get("evidence_refs", []):
            add_ref(ref, source_id)
    for item in [*tiers["secondary_papers"], *tiers["secondary_prs"]]:
        for ref in item.get("evidence_refs", []):
            add_ref(ref, item.get("paper_id") or item.get("pr_id"))
    routes = {}
    for index, section in enumerate(analysis.get("sections", []), 1):
        key = f"legacy-route-{index}"
        ids = section.get("source_ids", [])
        routes[key] = {
            "route_id": key,
            "title": section.get("title"),
            "comparative_narrative": "\n".join(section.get("paragraphs", [])),
            "paper_ids": [source_id for source_id in ids if source_id in papers],
            "pr_ids": [source_id for source_id in ids if source_id in prs],
        }
    data = {
        **normalized,
        "executive_summary": {
            "direct_answer": analysis.get("abstract") or normalized.get("abstract"),
            "key_takeaways": analysis.get("questions") or normalized.get("research_questions", []),
        },
        "background_and_taxonomy": {
            "problem_framing": normalized.get("query"),
            "taxonomy_overview": analysis.get("taxonomy") or normalized.get("taxonomy", []),
        },
        "engineering_roadmap": {"open_gaps": normalized.get("gaps", [])},
        "appendices": {
            **appendix,
            "evidence_catalog": catalog,
            "retrieval_coverage_summary": coverage,
            **tiers,
            "verification_issues": issues,
            "unread_paper_index": unread,
        },
        "route_chapters": list(routes.values()),
    }
    return {
        "data": data,
        "envelope": normalized,
        "is_v26": _is_v26_report(data),
        "papers": papers,
        "prs": prs,
        "routes": routes,
        "sources": sources,
        "archive": archive,
        "evidence": evidence,
        "core_evidence": _v2_core_evidence(data, papers, prs),
        "companions_by_card": _v2_companions_by_card(papers, prs, tiers["merged_items"]),
        **tiers,
        "verification_issues": issues,
        "legacy_unread": deduplicate(
            [dict(item, paper_id=item.get("paper_id") or item.get("id")) for item in unread],
            "paper_id",
            "unread_paper_index",
        ),
        "legacy_archive": deduplicate(archive, "pr_id", "archive"),
        "failed_pr_count": 0,
        "render_warnings": list(dict.fromkeys(warnings)),
    }


def _resolve_days(raw_report, envelope, data):
    """Resolve raw aliases before normalization can discard a valid fallback."""
    raw = raw_report if isinstance(raw_report, Mapping) else {}
    nested = raw.get("reportV2", raw.get("report_v2"))
    for key in ("reportV2", "report_v2"):
        if _is_v2_payload(raw.get(key)):
            nested = raw[key]
            break
    nested = nested if isinstance(nested, Mapping) else {}
    for key, sources in (
        ("days", (raw, nested, envelope, data)),
        ("requestedDays", (raw, nested)),
        ("requested_days", (raw, nested, envelope, data)),
    ):
        for source in sources:
            candidate = source.get(key)
            if type(candidate) is int:
                return candidate
    return None


def _frontmatter(context, legacy, *, raw_report=None):
    data, envelope = context["data"], context["envelope"]
    days = _resolve_days(raw_report, envelope, data)
    coverage = (data.get("appendices") or {}).get("retrieval_coverage_summary") or {}
    gate = data.get("delivery_gate") or {}
    color = _v2_gate(gate)[1]
    gate_status = {"green": "passed", "orange": "failed", "gray": "unevaluated"}[color]
    v26 = context["is_v26"]
    totals = _v26_funnel_totals(context)
    title = (
        envelope.get("title")
        or data.get("title")
        or envelope.get("query")
        or data.get("query")
        or "研究调研报告"
    )
    mode = coverage.get("checking_mode")
    metadata = {
        "format": "research-report-agent-markdown",
        "format_version": 1,
        "schema_version": "legacy" if legacy else data.get("schema_version"),
        "report_contract_revision": data.get("report_contract_revision")
        if type(data.get("report_contract_revision")) is int
        else None,
        "audience": "agent",
        "source_audience": envelope.get("audience", data.get("audience")),
        "job_id": envelope.get("job_id"),
        "title": str(title),
        "query": str(envelope.get("query") or data.get("query") or ""),
        "days": days,
        "as_of": envelope.get("as_of") or (data.get("coverage") or {}).get("end_date"),
        "generated_at": envelope.get("generated_at")
        or (data.get("generation") or {}).get("captured_at"),
        "report_version": envelope.get("version"),
        "legacy_mode": legacy,
        "checking_mode": mode
        if mode in {"tiered_full", "legacy"}
        else ("unknown" if v26 else "legacy"),
        "uncapped_mode": coverage.get("uncapped_mode")
        if isinstance(coverage.get("uncapped_mode"), bool)
        else None,
        "verification_complete": coverage.get("verification_complete")
        if isinstance(coverage.get("verification_complete"), bool)
        else None,
        "delivery_gate_status": gate_status,
        "delivery_gate_passed": None if gate_status == "unevaluated" else gate_status == "passed",
        "provenance_json_hint": "完整排除台账与原始引文目录已留存于同任务 report.json（Full exclusion ledger and raw evidence provenance catalog are stored in the sibling report.json）。",
        "counts": {
            "routes": len(context["routes"]),
            "core_papers": len(context["papers"]),
            "core_prs": len(context["prs"]),
            "evidence_refs": len(context["core_evidence"] if v26 else context["evidence"]),
            "secondary_papers_verified": sum(
                item.get("check_status") == "verified" for item in context["secondary_papers"]
            )
            if v26
            else None,
            "secondary_prs_verified": sum(
                item.get("check_status") == "verified" for item in context["secondary_prs"]
            )
            if v26
            else None,
            "excluded_papers": totals["excluded_papers"] if v26 else None,
            "excluded_prs": totals["excluded_prs"] if v26 else None,
            "paper_prefiltered": totals["paper_prefiltered"] if v26 else None,
            "pr_prefiltered": totals["pr_prefiltered"] if v26 else None,
            "merged_papers": totals["merged_papers"] if v26 else None,
            "merged_prs": totals["merged_prs"] if v26 else None,
            "verification_issues": len(context["verification_issues"]) if v26 else None,
            "legacy_unread_papers": len(context["legacy_unread"]),
            "legacy_archived_prs": len(context["legacy_archive"]),
        },
        "funnel": {
            "prefiltered": totals["prefiltered_total"],
            "include": len(context["papers"]) + len(context["prs"]),
            "merge": totals["merge_total"],
            "supplement": len(context["secondary_papers"]) + len(context["secondary_prs"]),
            "ledger": totals["ledger_total"],
            "pr_window_days": coverage.get("pr_window_days")
            if type(coverage.get("pr_window_days")) is int
            else None,
            "pr_historical_backfill_used": coverage.get("pr_historical_backfill_used")
            if isinstance(coverage.get("pr_historical_backfill_used"), bool)
            else None,
        }
        if v26
        else None,
        "budget": {key: coverage.get(key) for key, _ in _V26_BUDGET}
        if any(coverage.get(key) is not None for key, _ in _V26_BUDGET)
        else None,
        "render_warnings": list(context["render_warnings"]),
    }
    warnings = []
    metadata = _yaml_clean(metadata, warnings)
    metadata["render_warnings"] = list(dict.fromkeys([*metadata["render_warnings"], *warnings]))
    return metadata


def _core_card(card, paper, companions=()):
    identity = "paper_id" if paper else "pr_id"
    lines = [
        f"- **ID:** {_md_code(card.get(identity))}",
        f"- **Source:** {_md_link(card.get('title') or card.get(identity), _source_url(card))}",
    ]
    meta_keys = (
        (
            "arxiv_id",
            "authors",
            "venue_or_year",
            "venue_name",
            "venue_tier",
            "publication_status",
            "citation_count",
            "read_depth",
            "route_id",
            "vllm_relation",
            "ascend_relevance",
        )
        if paper
        else (
            "repository",
            "number",
            "state",
            "merged_at",
            "route_id",
            "evidence_level",
            "vllm_status",
            "ascend_applicability",
            "hardware_dependency",
        )
    )
    lines.extend(_fields({key: card[key] for key in meta_keys if key in card}))
    for label, value in (
        ("1. Research problem", card.get("problem")),
        ("2. Method and design", card.get("method") if paper else card.get("optimization")),
        ("3. Results, conditions and limitations", card.get("effects_and_limits")),
    ):
        lines.extend(["", f"**{label}**", ""])
        lines.extend(_fields(value) or ["Not recorded."])
    if not paper:
        lines.extend(_fields({"ascend_evidence": card.get("ascend_evidence")}))
    # Legacy papers can store their reading record outside the V2 three-part card.
    legacy_fields = {
        key: value
        for key, value in card.items()
        if key
        in {
            "abstract",
            "summary",
            "reading",
            "reading_card",
            "analysis",
            "problem_solved",
            "key_idea",
            "design_points",
            "experimental_conditions",
            "limitations",
            "engineering_applicability",
        }
    }
    lines.extend(_fields(legacy_fields))
    lines.extend([f"- **Evidence:** {_refs(card)}", ""])
    if companions:
        lines.extend(
            [
                "- **同类合并项：** "
                + "；".join(
                    _md_link(_v2_companion_label(item), _source_url(item)) for item in companions
                ),
                "",
            ]
        )
    return lines


def _secondary(items, paper):
    rows = []
    for item in items:
        title = _compact_excerpt(sanitize_prose(item.get("title")), 120)
        if paper:
            label = f"[{item.get('paper_id', '')}] {title}"
            state = " · ".join(
                str(value)
                for value in (
                    item.get("venue_or_year"),
                    item.get("route_id") or _v2_check_scope_label(item.get("check_scope")),
                )
                if value
            )
        else:
            label = f"{item.get('repository', '')}#{item.get('number', '')} {title}"
            state = _v2_pr_state(item)
            if value := item.get("ascend_applicability"):
                state += " · " + _V2_ASCEND.get(value, (value, "gray"))[0]
        url = _source_url(item)
        rows.append(
            [
                _md_cell(label),
                _md_prose(state),
                _md_cell(_compact_excerpt(sanitize_prose(item.get("light_summary")), 180)),
                _md_link("source" if paper else "PR", url) if url else "—",
            ]
        )
    return _table(["条目", "状态 / 出处", "一句话要点", "链接"], rows)


def render_agent_markdown(report: Mapping[str, Any] | ResearchReportV2) -> str:
    """Render a deterministic, high-information-density Markdown report with YAML frontmatter."""
    legacy = not is_v2_report(report)
    context = _legacy_context(report) if legacy else _v2_context(report, validate_urls=False)
    data = context["data"]
    metadata = _frontmatter(context, legacy, raw_report=report)
    summary = data.get("executive_summary") or {}
    background = data.get("background_and_taxonomy") or {}
    lines = [f"# {_md_prose(metadata['title'])}", ""]

    def heading(label):
        lines.extend([label, ""])

    def source_ids(ids):
        return ", ".join(_md_code(key) for key in ids) or "—"

    heading("## 1. Executive Summary & Route Overview Matrix")
    heading("### 1.1 Direct Answer")
    lines.extend([_md_prose(summary.get("direct_answer")) or "Not recorded.", ""])
    heading("### 1.2 Key Takeaways")
    lines.extend([*(f"- {_md_prose(item)}" for item in summary.get("key_takeaways", [])), ""])
    heading("### 1.3 Route Overview Matrix")
    matrix = summary.get("decision_matrix") or []
    if matrix:
        rows = [
            [
                _md_prose(item.get("route_name")),
                _md_code(item.get("route_id")),
                _md_prose(item.get("method_name")),
                _md_cell(item.get("source_type")),
                _md_cell(item.get("vllm_status")),
                _md_cell(item.get("ascend_applicability")),
                _md_prose(item.get("key_gain")),
                _md_prose(item.get("limitation")),
                source_ids(item.get("source_ids", [])),
            ]
            for item in matrix
        ]
        lines.extend(
            _table(
                [
                    "Route",
                    "Route ID",
                    "Method",
                    "Source type",
                    "vLLM",
                    "Ascend",
                    "Gain",
                    "Limitation",
                    "Sources",
                ],
                rows,
            )
        )
    else:
        lines.extend(
            _table(
                ["Route ID", "Route", "Bottleneck", "Tradeoff", "vLLM / Ascend", "Sources"],
                [
                    [
                        _md_code(key),
                        _md_prose(item.get("title")),
                        _md_prose(item.get("bottleneck_solved")),
                        _md_prose(item.get("tradeoff_summary")),
                        _md_prose(item.get("vllm_ascend_summary")),
                        source_ids([*item.get("paper_ids", []), *item.get("pr_ids", [])]),
                    ]
                    for key, item in context["routes"].items()
                ],
            )
        )

    heading("## 2. Problem Framing, Core Bottlenecks & Taxonomy")
    heading("### 2.1 Problem Framing")
    lines.extend([_md_prose(background.get("problem_framing")) or "Not recorded.", ""])
    heading("### 2.2 Core Bottlenecks")
    lines.extend(
        _fields(
            {
                "bottleneck_analysis": background.get("bottleneck_analysis"),
                "bottleneck_cards": background.get("bottleneck_cards", []),
            }
        )
        or ["Not recorded."]
    )
    lines.append("")
    heading("### 2.3 Taxonomy and Evidence Bindings")
    for item in background.get("taxonomy_overview", []):
        lines.extend(_fields(item))
        lines.append("")

    heading("## 3. Per-Route Deep Analysis")
    rendered_paper_ids, rendered_pr_ids = {}, {}

    def cards(ids, paper, section):
        lookup = context["papers" if paper else "prs"]
        rendered = rendered_paper_ids if paper else rendered_pr_ids
        for index, key in enumerate(dict.fromkeys(ids), 1):
            card = lookup.get(key)
            if card is None:
                lines.extend([f"- Unavailable core source: {_md_code(key)}", ""])
                continue
            title = _md_prose(card.get("title"))
            if key in rendered:
                lines.extend(
                    [
                        f"- See full card: {_md_code(key)} — {title} (rendered in Section 3.{rendered[key]})",
                        "",
                    ]
                )
                continue
            rendered[key] = section
            heading(
                f"#### 3.{section}.{'P' if paper else 'PR'}{index}. Core {'Paper' if paper else 'PR'} — {title}"
            )
            lines.extend(_core_card(card, paper, context["companions_by_card"].get(key, [])))

    for index, (key, route) in enumerate(context["routes"].items(), 1):
        heading(f"### 3.{index}. {_md_prose(route.get('title') or key)}")
        lines.extend(
            _fields(
                {
                    field: route.get(field)
                    for field in (
                        "route_id",
                        "bottleneck_solved",
                        "brief_lead",
                        "comparative_narrative",
                        "tradeoff_summary",
                        "vllm_ascend_summary",
                    )
                }
            )
        )
        lines.append("")
        cards(route.get("paper_ids", []), True, index)
        cards(route.get("pr_ids", []), False, index)
    unassigned_papers = [key for key in context["papers"] if key not in rendered_paper_ids]
    unassigned_prs = [key for key in context["prs"] if key not in rendered_pr_ids]
    if unassigned_papers or unassigned_prs:
        heading("### 3.0. Unassigned Core Evidence")
        cards(unassigned_papers, True, 0)
        cards(unassigned_prs, False, 0)

    heading("## 4. vLLM & Ascend Engineering Roadmap & Open Gaps")
    roadmap = data.get("engineering_roadmap") or {}
    for key, label in (
        ("ready_for_ascend", "4.1 Ready for Ascend"),
        ("needs_porting_or_validation", "4.2 Porting or Validation Required"),
        ("hardware_blocked", "4.3 Hardware Blockers"),
        ("open_gaps", "4.4 Open Gaps"),
    ):
        heading("### " + label)
        for item in roadmap.get(key, []):
            lines.extend(_fields(item))
            lines.append("")
        if not roadmap.get(key):
            lines.extend(["No records.", ""])

    heading("## 5. Supplementary References (Compact 1-Row Table)")
    for paper, label in (
        (True, "5.1 Supplementary Papers"),
        (False, "5.2 Supplementary PRs"),
    ):
        heading("### " + label)
        if legacy and not context["is_v26"]:
            lines.extend(["Legacy report does not contain V2.6 verified secondary items.", ""])
        elif not context["is_v26"]:
            lines.extend(["V2/V2.5 report does not contain V2.6 verified secondary items.", ""])
        else:
            lines.extend(
                _secondary(context["secondary_papers" if paper else "secondary_prs"], paper)
            )

    heading("## 6. Evidence Provenance Summary")
    evidence = context["core_evidence"] if context["is_v26"] else context["evidence"]
    lines.extend(
        [
            f"- Core evidence references indexed: {len(evidence)} (inline ref IDs appear on each core card in Section 3).",
            "- 完整排除台账与原始引文目录已留存于同任务 report.json。",
            "",
        ]
    )

    heading("## 7. Funnel Exclusion Totals & Unresolved Verification Failures")
    heading("### 7.1 Two-Stage Funnel & Exclusion Totals")
    totals = _v26_funnel_totals(context)
    lines.extend(
        _table(
            ["阶段 / 类别", "论文", "PR", "合计"],
            [
                [_md_cell(label), *(str(totals[key]) for key in (paper, pr, total))]
                for label, paper, pr, total in (
                    (
                        "预筛排除 (prefiltered)",
                        "paper_prefiltered",
                        "pr_prefiltered",
                        "prefiltered_total",
                    ),
                    ("核心入选 (include)", "core_papers", "core_prs", "include_total"),
                    ("同类合并 (merge)", "merged_papers", "merged_prs", "merge_total"),
                    (
                        "次要参考 (supplement)",
                        "secondary_papers",
                        "secondary_prs",
                        "supplement_total",
                    ),
                    ("初筛排除 (ledger)", "excluded_papers", "excluded_prs", "ledger_total"),
                )
            ],
        )
    )
    lines.extend(["完整排除台账与原始引文目录已留存于同任务 report.json。", ""])

    heading("### 7.2 Unresolved Core Verification Failures")
    if context["verification_issues"]:
        lines.extend(
            _table(
                ["来源", "阶段 / 状态", "可重试", "说明"],
                [
                    [
                        _md_link(item.get("source_id"), _source_url(item)),
                        " / ".join(
                            _md_code(item[key]) for key in ("stage", "status") if item.get(key)
                        )
                        or "—",
                        _md_cell(json.dumps(item.get("retryable"))),
                        _md_prose(item.get("reason")),
                    ]
                    for item in context["verification_issues"]
                ],
            )
        )
    else:
        lines.extend(["None.", ""])

    heading("### 7.3 Legacy Unverified Inventories")
    rows = [
        [
            kind,
            _md_link(
                item.get("title") or item.get("paper_id") or item.get("pr_id") or item.get("id"),
                _source_url(item),
            ),
            _md_cell(
                _compact_excerpt(
                    sanitize_prose(
                        item.get("one_line_note")
                        or item.get("archive_reason")
                        or item.get("reason")
                    ),
                    180,
                )
            ),
        ]
        for kind, items in (("Paper", context["legacy_unread"]), ("PR", context["legacy_archive"]))
        for item in items
    ]
    lines.extend(_table(["类型", "条目", "说明"], rows))

    heading("## 8. Retrieval Coverage & Delivery Gate Details")
    coverage = (data.get("appendices") or {}).get("retrieval_coverage_summary") or {}
    coverage_rows = _v26_coverage_rows(coverage, context)
    heading("### 8.1 Retrieval Coverage")
    lines.extend(
        _table(
            ["Metric", "Value"],
            [
                [_md_cell(label), _md_cell(value)]
                for label, value in coverage_rows[: len(_V2_COVERAGE)]
            ],
        )
    )
    lines.extend([*(f"- {_md_prose(note)}" for note in coverage.get("notes", [])), ""])
    if legacy and data.get("coverage"):
        lines.extend(_fields(data["coverage"]))
        lines.append("")
    heading("### 8.2 Two-Stage Funnel & Verification Completeness")
    lines.extend(
        _table(
            ["Metric", "Value"],
            [
                [_md_cell(label), _md_cell(value)]
                for label, value in coverage_rows[len(_V2_COVERAGE) :]
            ],
        )
    )
    heading("### 8.3 Elastic Budget and Stop Reason")
    lines.extend(
        _table(
            ["Metric", "Value"],
            [
                [_md_cell(label), _md_cell(value)]
                for label, value in _v26_budget_rows(metadata["budget"] or {})
            ],
        )
    )
    heading("### 8.4 Delivery Gate Checks")
    gate = data.get("delivery_gate") or {}
    lines.extend(
        [f"- **Status:** {metadata['delivery_gate_status']} — {_md_cell(_v2_gate(gate)[0])}", ""]
    )
    lines.extend(
        _table(
            ["Metric", "Value"],
            [
                [_md_cell(label), _md_cell(value)]
                for label, value in _v2_gate_metrics(gate, context)
            ],
        )
    )
    lines.extend(
        _table(
            ["Check", "Passed", "Detail"],
            [
                [
                    _md_code(item.get("name")),
                    _md_cell(json.dumps(item.get("passed"))),
                    _md_prose(_v2_gate_check_detail(item, context)),
                ]
                for item in gate.get("checks", [])
            ],
        )
    )
    lines.extend([*(f"- Failed check: {_md_code(item)}" for item in gate.get("failures", [])), ""])
    heading("### 8.5 Rendering Diagnostics")
    lines.extend(
        [f"- {_md_cell(warning)}" for warning in metadata["render_warnings"]]
        or ["No rendering warnings."]
    )
    body = "\n".join(lines).replace("\r\n", "\n").replace("\r", "\n").rstrip() + "\n"
    return _dump_yaml_frontmatter(metadata) + "\n" + body
