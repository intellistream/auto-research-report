"""Reconcile confirmed candidates separately from the selected report scope.

This gate never changes native outcomes, counts, screening decisions or QA.
Call validate_coverage_files on the full run archive, not a three-file web bundle.
"""

import hashlib
import json
import math
import os
import re
import runpy
import sys
import unicodedata
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote, urlsplit


class CoverageError(ValueError):
    pass


def _require(condition, message):
    if not condition:
        raise CoverageError(message)


def completion_ready(decided, total):
    try:
        return completion_readiness(decided, total)["can_continue"]
    except ValueError:
        raise CoverageError("Invalid completion configuration or counts") from None


def selection_ready(audit):
    return selection_readiness(audit)["can_continue"]


def reviewable_draft(manifest, *, allow_internal=False):
    """A sealed, honest review checklist permits delivery, never automatic publishing."""
    result = manifest.get("delivery_result")
    if result is not None:
        try:
            expected_result = delivery_result(
                manifest["disposition_table"],
            )
        except (KeyError, TypeError, ValueError):
            return False
        if (
            result != expected_result
            or result["state"]
            not in ({"reviewable", "partial_draft"} if allow_internal else {"reviewable"})
            or not result["artifact_valid"]
        ):
            return False
    readiness = manifest.get("automation_readiness", {})
    checklist = manifest.get("review_checklist", [])
    publication = manifest.get("publication_decision", {})
    groups = [
        publication.get(key, [])
        for key in ("ready_items", "expert_required_items", "retryable_items", "blocked_items")
    ]
    if not all(isinstance(rows, list) for rows in groups) or not isinstance(readiness, dict):
        return False
    ids = [row.get("item_id") for rows in groups for row in rows if isinstance(row, dict)]
    ready = {row.get("item_id") for row in groups[0] if isinstance(row, dict)}
    if readiness.get("basis") == "written_drafts":
        written, expected = (
            readiness.get("written_item_ids", []),
            readiness.get("expected_item_ids", []),
        )
        if (
            not isinstance(written, list)
            or not isinstance(expected, list)
            or not all(isinstance(cid, str) and cid for cid in written + expected)
            or len(written) != len(set(written))
            or len(expected) != len(set(expected))
            or not set(written) <= set(expected)
            or readiness.get("decided") != len(written)
            or readiness.get("total") != len(expected)
            or not set(ids) <= set(expected)
            or not isinstance(checklist, list)
            or not (set(expected) - ready)
            <= {row.get("card_id") for row in checklist if isinstance(row, dict)}
        ):
            return False
        decided, total = len(written), len(expected)
    else:
        decided, total = len(ready), len(ids)
    if (
        len(ids) != sum(map(len, groups))
        or len(ids) != len(set(ids))
        or readiness.get("total") != total
        or readiness.get("decided") != decided
    ):
        return False
    return (
        bool(checklist)
        and isinstance(checklist, list)
        and all(
            isinstance(row, dict)
            and row.get("status") == "needs_review"
            and isinstance(row.get("card_id"), str)
            and row["card_id"]
            and isinstance(row.get("reason"), str)
            and row["reason"]
            for row in checklist
        )
        and manifest.get("publication_ready") is False
        and manifest.get("review_status") == "needs_review"
        and (
            completion_ready(readiness.get("decided", 0), readiness.get("total", 0))
            or allow_internal
            and result is not None
            and result["artifact_valid"]
        )
    )


def _pending_review(manifest, *identities, allow_internal=False):
    return reviewable_draft(manifest, allow_internal=allow_internal) and any(
        row["card_id"] in identities for row in manifest["review_checklist"]
    )


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _canonical(repository, number):
    _require(
        isinstance(repository, str) and re.fullmatch(r"[^/:\s]+/[^/:\s]+", repository),
        "Invalid candidate repository",
    )
    _require(type(number) is int and number > 0, "Invalid candidate PR number")
    return f"github:pull:{repository}:{number}"


def candidate_identity(candidate):
    identity = _canonical(candidate.get("repository"), candidate.get("pr_number"))
    _require(
        candidate.get("event_id") in (None, identity),
        "Candidate event_id contradicts its repository/number",
    )
    return identity


def _unique(values, label):
    _require(len(values) == len(set(values)), "Duplicate " + label)
    return set(values)


def _decision(value):
    # Collection reuse rebinds archive-local response IDs. Quote/range/hash and
    # source field must remain exact; verify the sealed receipt's new ID below.
    return {
        "status": value.get("status"),
        "reason": value.get("reason"),
        "input_sha256": value.get("input_sha256"),
        "outcome": value.get("outcome", "judged"),
        "citations": [
            {key: item for key, item in citation.items() if key != "response_id"}
            for citation in value.get("citations", [])
        ],
    }


def _time(value):
    _require(isinstance(value, str), "Missing candidate date evidence")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    _require(result.utcoffset() is not None, "Candidate date must include a timezone")
    return result


def _pointer(value, pointer):
    _require(
        isinstance(pointer, str) and pointer.startswith("/"),
        "Citation needs an original JSON pointer",
    )
    for part in pointer[1:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        value = value[int(part)] if isinstance(value, list) else value[part]
    return value


def _citations(citations, identity, ledger_row, raw_by_id, source_responses):
    _require(
        isinstance(citations, list) and bool(citations), "Excluded candidate has no source citation"
    )
    for citation in citations:
        quote, start, end = citation.get("quote"), citation.get("start"), citation.get("end")
        _require(
            isinstance(quote, str)
            and bool(quote)
            and type(start) is int
            and type(end) is int
            and 0 <= start <= end
            and end - start == len(quote)
            and citation.get("sha256") == _sha(quote.encode()),
            "Invalid exclusion quote/range/hash",
        )
        response_id = citation.get("response_id")
        _require(
            response_id in raw_by_id and response_id in source_responses,
            "Exclusion citation has no archived response",
        )
        raw = raw_by_id[response_id]
        _require(
            raw.get("status_code") == 200 and not raw.get("error"),
            "Exclusion cites a failed response",
        )
        path = urlsplit(raw["url"]).path
        repo, number = ledger_row["repository"], ledger_row["number"]
        own_pull = f"/repos/{repo}/pulls/{number}"
        pointer = citation.get("source_field")
        data = source_responses[response_id]
        if response_id in ledger_row.get("index_response_ids", []) and path == "/search/issues":
            match = re.match(r"^/items/(\d+)(?:/|$)", pointer or "")
            _require(match is not None, "Search citation is not bound to a candidate item")
            item = data["items"][int(match[1])]
            _require(
                item.get("number") == number
                and urlsplit(item.get("html_url", "")).path == f"/{repo}/pull/{number}",
                "Search citation belongs to another PR",
            )
        else:
            _require(
                path in (own_pull, own_pull + "/files"), "Exclusion citation belongs to another PR"
            )
        text = _pointer(data, pointer)
        _require(
            isinstance(text, str) and text[start:end] == quote,
            "Exclusion quote does not match its archived source",
        )


def validate_candidate_coverage(
    manifest,
    report_ids,
    outcomes,
    collection,
    ledger,
    plan,
    *,
    source_responses=None,
    allow_internal=False,
):
    """Pure reconciliation; source_responses maps raw response IDs to verified JSON."""
    source_responses = source_responses or {}
    _require(
        collection.get("status") == "complete" and not collection.get("failures"),
        "Collection is incomplete or has failures",
    )
    _require(
        ledger.get("discovery_complete") is True
        and not ledger.get("budget_truncated")
        and not ledger.get("unreadable_responses"),
        "Candidate ledger discovery is incomplete",
    )
    rows = ledger.get("entries", [])
    ledger_ids = [_canonical(row.get("repository"), row.get("number")) for row in rows]
    _unique(ledger_ids, "ledger identity")
    _require(
        all(row.get("record_id") == identity for row, identity in zip(rows, ledger_ids)),
        "Ledger record_id contradicts its repository/number",
    )
    by_id = dict(zip(ledger_ids, rows))
    confirmed = {
        identity for identity, row in by_id.items() if row.get("date_state") == "confirmed_in"
    }
    window = collection["request"]["window"]
    start, end = _time(window["start"]), _time(window["end_exclusive"])
    _require(
        start < end
        and all(
            start <= _time(by_id[identity].get("detail_merged_at")) < end for identity in confirmed
        ),
        "Confirmed ledger date is outside its collection window",
    )
    retained = {
        identity for identity in confirmed if by_id[identity].get("disposition") == "retained"
    }
    screened = {
        identity for identity in confirmed if by_id[identity].get("disposition") == "screened_out"
    }
    _require(
        confirmed == retained | screened and not retained & screened,
        "Confirmed candidate has an unresolved ledger disposition",
    )
    outcome_ids = [candidate_identity(row["candidate"]) for row in outcomes]
    _require(
        _unique(outcome_ids, "outcome identity") == confirmed,
        "Outcomes must cover every confirmed ledger candidate exactly once",
    )
    _require(
        all(row.get("status") in {"included", "excluded", "pending"} for row in outcomes),
        "Pending or unknown outcome remains",
    )
    included = {
        identity for identity, row in zip(outcome_ids, outcomes) if row["status"] == "included"
    }
    pending = {
        identity for identity, row in zip(outcome_ids, outcomes) if row["status"] == "pending"
    }
    excluded = set(outcome_ids) - included - pending
    _require(
        not pending or reviewable_draft(manifest, allow_internal=allow_internal),
        "Pending candidates lack a reviewable draft",
    )
    records = collection.get("records", [])
    record_ids = [row["record_id"] for row in records]
    actual = _unique(list(report_ids), "report identity")
    decisions = plan.get("decisions", {})
    _require(
        isinstance(decisions, dict) and set(decisions) <= set(by_id),
        "Shortlist contains an unknown candidate",
    )
    selected = {identity for identity, row in decisions.items() if row.get("status") == "selected"}
    _require(
        (
            included <= actual <= included | pending
            if reviewable_draft(manifest, allow_internal=allow_internal)
            else actual == included
        )
        and included | pending
        == _unique(record_ids, "collection record identity")
        == selected
        == retained,
        "Report, included outcomes, collection records, final shortlist and retained ledger differ",
    )
    _require(
        excluded == screened and not excluded & selected,
        "Excluded candidates are unknown or selected work was excluded",
    )
    receipts, requested = {}, []
    for source in collection["request"]["sources"]:
        if source.get("source_type") != "github":
            continue
        requested.extend(source.get("selected_records", []))
        for receipt in source.get("screening_receipts", []):
            identity = receipt["record_id"]
            _require(
                identity not in receipts and identity in by_id,
                "Duplicate or unknown screening receipt",
            )
            receipts[identity] = receipt
    _require(
        _unique(requested, "selected request identity") == included | pending,
        "Collection request selects a different report scope",
    )
    _require(set(receipts) == set(by_id), "Screening receipts do not cover the complete ledger")
    raw_by_id = {raw["response_id"]: raw for raw in collection.get("raw_responses", [])}
    _require(
        len(raw_by_id) == len(collection.get("raw_responses", [])),
        "Duplicate raw response identity",
    )
    kinds = Counter()
    exclusions = []
    for identity, outcome in zip(outcome_ids, outcomes):
        candidate, receipt = outcome["candidate"], receipts[identity]
        _require(
            candidate.get("screening")
            == (receipt.get("verdict") if receipt.get("outcome") == "judged" else "uncertain"),
            "Outcome screening verdict differs from the archived receipt",
        )
        shortlist = receipt.get("shortlist")
        decision = decisions.get(identity)
        if shortlist is not None:
            _require(
                isinstance(decision, dict) and _decision(shortlist) == _decision(decision),
                "Final shortlist differs from the sealed collection receipt",
            )
        else:
            _require(decision is None, "Unplanned screening exclusion gained a shortlist decision")
        if identity in included | pending:
            _require(
                shortlist is not None
                and shortlist.get("status") == "selected"
                and not candidate.get("exclusion_reason"),
                "Included candidate is not finally selected",
            )
            if identity in pending:
                _require(
                    _pending_review(
                        manifest, identity, candidate.get("event_id"), allow_internal=allow_internal
                    ),
                    "Pending candidate is absent from the review checklist",
                )
            continue
        _require(
            receipt.get("outcome") == "judged"
            and receipt.get("policy_version") == "editorial-v2"
            and not candidate.get("source_issue"),
            "Exclusion lacks a verified screening basis",
        )
        if shortlist is not None:
            status = shortlist.get("status")
            _require(
                status in {"reserve", "deferred"}
                and shortlist.get("outcome", "judged") == "judged",
                "Exclusion shortlist judgment is unresolved or selected",
            )
            label = "候补待核" if status == "reserve" else "暂不取材"
            reason = f"高价值初选（{label}）：{shortlist.get('reason', '')}"
            proof, kind = shortlist.get("citations"), "shortlist_" + status
        elif receipt.get("verdict") == "irrelevant":
            _require(
                receipt.get("material_state") in {"complete", "unstructured"},
                "Incomplete relevance evidence cannot exclude a candidate",
            )
            reason, proof, kind = receipt.get("reason"), receipt.get("citations"), "irrelevant"
        else:
            selection = receipt.get("report_selection") or {}
            _require(
                receipt.get("verdict") == "relevant"
                and selection.get("status") == "duplicate"
                and selection.get("prior_record_ids"),
                "Excluded candidate has no legitimate exclusion route",
            )
            reason, proof, kind = selection.get("reason"), [selection.get("evidence")], "duplicate"
        _require(
            isinstance(reason, str)
            and reason.strip()
            and outcome.get("reason") == candidate.get("exclusion_reason") == reason,
            "Exclusion reason differs from its recorded decision",
        )
        _citations(proof, identity, by_id[identity], raw_by_id, source_responses)
        kinds[kind] += 1
        exclusions.append({"record_id": identity, "basis": kind, "reason": reason})
    coverage = {
        "total": len(confirmed),
        "included": len(included),
        "pending": len(pending),
        "excluded": len(excluded),
    }
    _require(
        manifest.get("candidate_coverage") == coverage
        and all(type(value) is int for value in manifest["candidate_coverage"].values())
        and coverage["total"] == sum(coverage[key] for key in ("included", "pending", "excluded")),
        "Native coverage counts disagree with the identity reconciliation",
    )
    _require(
        type(manifest.get("pending_cards")) is int
        and (
            manifest["pending_cards"] == 0
            or reviewable_draft(manifest, allow_internal=allow_internal)
        ),
        "Pending cards remain",
    )
    return {
        "coverage": coverage,
        "confirmed_ids": sorted(confirmed),
        "included_ids": sorted(included),
        "excluded_ids": sorted(excluded),
        "exclusion_bases": dict(kinds),
        "exclusions": exclusions,
    }


def _read_verified(root, name, files):
    root, path = Path(root).resolve(), Path(root) / name
    _require(
        not path.is_symlink() and path.resolve().is_relative_to(root) and path.is_file(),
        "Missing or unsafe evidence file: " + name,
    )
    raw = path.read_bytes()
    _require(files.get(name) == _sha(raw), "Evidence file checksum mismatch: " + name)
    return raw


PAPER_FIELDS = {"title_zh", "problem", "optimization", "effects_and_limits"}
PAPER_RELATIONS = {
    "sequence": "optimization",
    "attribution": "effects_and_limits",
    "comparison": "effects_and_limits",
}

# Keep this stdlib-only contract identical to daily_report/relation_audit.py.
# Cross-module tests pin the patterns and exercise bound receipts through both gates.
_FINAL_VERDICT = re.compile(
    r"(?:结论\s*[=：:]|故为|最终判定为)\s*(supported|contradicted|not_established|not_applicable)\s*[。.！!]?\s*$",
    re.IGNORECASE,
)
_NO_SEQUENCE_REVIEW = re.compile(
    r"(?:^|[。；;，,\s])(?:原文|来源|论文)(?:与|和|及)(?:稿件|正文)"
    r"均(?:未|没有|无)(?:声称)?(?:具体)?(?:执行|前后)?顺序(?:主张)?"
)
_SEQUENCE_CLAIM = re.compile(
    r"先(?!进)|之前|之后|前后|随后|然后|顺序|同时|并行|重叠|"
    r"(?:执行|处理|计算|搬运|加载|合并|完成|调度)(?:之)?[前后]|"
    r"(?:当前|本轮|本块)[^。；]{0,80}(?:下一|下轮|下块)|"
    r"(?:下一|下轮|下块)[^。；]{0,80}(?:当前|本轮|本块)|第[一二三四\d]+(?:步|阶段)|"
    r"\b(?:before|after|then|first|next|overlap\w*|concurrent\w*|parallel\w*|sequen\w*)\b",
    re.I,
)


def _paper_link(url, versioned_id, kinds=("abs", "html", "pdf")):
    if not isinstance(url, str):
        return False
    locator = urlsplit(url)
    kind, _, identifier = unquote(locator.path).lstrip("/").partition("/")
    return (
        locator.scheme in {"http", "https"}
        and locator.hostname in {"arxiv.org", "www.arxiv.org"}
        and not locator.username
        and not locator.password
        and kind in kinds
        and identifier.removesuffix(".pdf") == versioned_id
    )


def _announcement_abstract_locator(collection, record, source, start):
    """Bind announcement membership and the fixed-version abstract to archived HTTP evidence."""
    metadata = record["metadata"]
    day = start.astimezone(timezone(timedelta(hours=8))).date().isoformat()
    versioned_id = metadata["identifier"] + metadata["version"]
    locator = "https://arxiv.org/abs/" + versioned_id
    _require(
        metadata.get("announcement_date") == day
        and metadata["version"] == "v1"
        and metadata.get("atom_id") in (None, locator),
        "Paper announcement date or first version differs from the report day",
    )
    events = [
        row for row in collection.get("events", []) if row.get("record_id") == record["record_id"]
    ]
    _require(len(events) == 1, "Paper announcement has no unique source event")
    event = events[0]
    _require(
        event.get("event_id") == f"{record['record_id']}:publication:{day}"
        and event.get("source_type") == "arxiv"
        and event.get("event_type") == "publication"
        and event.get("date_membership") == "in_window"
        and event.get("time_basis") == "arxiv.catchup.announcement_date"
        and _time(event.get("occurred_at")) == start,
        "Paper announcement event has an invalid date basis",
    )
    raws = {row["response_id"]: row for row in collection.get("raw_responses", [])}
    queries = {row["query_id"]: row for row in collection.get("queries", [])}
    _require(
        len(raws) == len(collection.get("raw_responses", []))
        and len(queries) == len(collection.get("queries", [])),
        "Paper announcement has duplicate raw or query identities",
    )

    def response(response_id):
        raw = raws.get(response_id, {})
        _require(
            raw.get("source_type") == "arxiv"
            and raw.get("method") == "GET"
            and raw.get("status_code") == 200
            and raw.get("error") is None
            and raw.get("body_format") == "binary"
            and re.fullmatch(r"[0-9a-f]{64}", raw.get("body_sha256") or "")
            and raw.get("body_bytes", 0) > 0,
            "Paper announcement references missing or unsuccessful raw evidence",
        )
        query = queries.get(raw.get("query_id"), {})
        try:
            spec = json.loads(query.get("expression", ""))
        except (ValueError, TypeError):
            spec = {}
        _require(
            spec.get("protocol") == "arxiv-daily-announcement-v1"
            and _time(query.get("start")) == start
            and _time(query.get("end_exclusive"))
            == _time(collection["request"]["window"]["end_exclusive"]),
            "Paper announcement query is not bound to the requested window",
        )
        return raw, spec

    listing, spec = response(event.get("response_id"))
    offset = listing.get("page_offset")
    _require(
        spec.get("kind") == "list"
        and spec.get("day") == day
        and spec.get("category") in source.get("categories", [])
        and spec.get("category") in metadata.get("categories", [])
        and type(offset) is int
        and offset >= 0
        and offset % 2000 == 0
        and listing.get("url")
        == f"https://arxiv.org/catchup/{spec['category']}/{day}?abs=True&page={offset // 2000 + 1}"
        and re.fullmatch(r"/html/dl/dt\[[1-9]\d*\]", event.get("locator", "")),
        "Paper announcement list URL, category or locator differs from the requested day",
    )
    materials = [
        row
        for row in collection.get("materials", [])
        if row.get("material_id") in record.get("material_ids", [])
    ]
    _require(
        len(materials) == 1 and event.get("material_ids") == record.get("material_ids"),
        "Paper announcement abstract material is missing or ambiguous",
    )
    material = materials[0]
    digest = _sha(record["content"].encode("utf-8"))
    _require(
        material.get("record_id") == record["record_id"]
        and material.get("object_id") == "abstract:" + metadata["version"]
        and material.get("material_id")
        == f"{record['record_id']}:abstract:{metadata['version']}:{digest}"
        and material.get("kind") == "paper_abstract"
        and material.get("url") == locator
        and material.get("content") == record["content"]
        and material.get("sha256") == digest
        and material.get("temporality") == "versioned_record"
        and material.get("locator") == "/html/blockquote.abstract",
        "Paper announcement abstract is not bound to its archived version",
    )
    raw, spec = response(material.get("response_id"))
    _require(
        spec.get("kind") == "metadata"
        and spec.get("identifier") == metadata["identifier"]
        and raw.get("page_offset") == 0
        and raw.get("url") == locator
        and _time(raw.get("captured_at"))
        == _time(material.get("captured_at"))
        == _time(record.get("observed_at"))
        and _time(material.get("created_at")) == _time(metadata.get("published"))
        and _time(material.get("updated_at")) == _time(metadata.get("updated"))
        and _time(metadata.get("published"))
        <= _time(metadata.get("updated"))
        <= _time(raw.get("captured_at")),
        "Paper announcement abstract raw URL, version or capture differs",
    )
    return locator


def _verify_announcement_raw_files(collection, collection_manifest, collection_dir):
    if not any(
        source.get("source_type") == "arxiv" and source.get("date_basis") == "announcement"
        for source in collection["request"]["sources"]
    ):
        return
    _require(
        collection_manifest.get("source_protocols", {}).get("arxiv")
        == "arxiv-daily-announcement-v1",
        "Announcement collection protocol differs from its requested date basis",
    )
    for raw in collection["raw_responses"]:
        if raw.get("source_type") != "arxiv":
            continue
        digest = raw.get("body_sha256") or ""
        _require(
            raw.get("body_format") == "binary" and re.fullmatch(r"[0-9a-f]{64}", digest),
            "Announcement raw evidence has no original HTML body",
        )
        blob = _read_verified(
            collection_dir, f"raw/sha256/{digest}.bin", collection_manifest["files"]
        )
        _require(
            _sha(blob) == digest and len(blob) == raw.get("body_bytes"),
            "Announcement raw evidence digest or byte count differs",
        )


def _paper_sources(card, record, *, abstract_locator=None):
    # Same source IDs, order and deduplication as the native paper reader.
    sources, seen = {}, set()
    metadata = record["metadata"]
    versioned_id = metadata["identifier"] + metadata["version"]
    has_archived_abstract = False
    for item in card["evidence_items"]:
        if item["item_id"].startswith("arxiv_unavailable:") or not item["text"].strip():
            continue
        kind, locator, body = item["source_type"], item["locator"], item["text"]
        _require(
            kind in {"arxiv_abstract", "arxiv_section", "arxiv_table"}
            and _paper_link(locator, versioned_id),
            "Paper reader source uses a different paper or version: " + card["event"]["subject_id"],
        )
        if (
            kind == "arxiv_abstract"
            and locator == (abstract_locator or metadata["atom_id"])
            and body == record["content"]
        ):
            has_archived_abstract = True
        if (kind, locator, body) in seen:
            continue
        seen.add((kind, locator, body))
        source_id = f"{item['item_id']} | {locator}"
        _require(source_id not in sources, "Duplicate paper reader source ID: " + source_id)
        sources[source_id] = body
    _require(
        has_archived_abstract,
        "Paper card has no matching archived abstract: " + card["event"]["subject_id"],
    )
    selected = select_paper_reader_blocks(
        card["evidence_items"], metadata["identifier"], metadata["version"]
    )
    _require(bool(selected["sources"]), "Paper reader has no complete source block within budget")
    return selected["sources"]


def _reader_hash(value):
    return _sha(json.dumps(value, ensure_ascii=False).encode())


def _paper_citations(refs, sources):
    return bool(refs) and all(
        type(ref["start"]) is int
        and type(ref["end"]) is int
        and 0 <= ref["start"] < ref["end"] <= len(sources.get(ref["source_id"], ""))
        and sources[ref["source_id"]][ref["start"] : ref["end"]] == ref["quote"]
        for ref in refs
    )


# Generated from the native display validator and its numeric dependencies.
# Regenerate with scripts/sync_coverage_evidence.py --write; tests reject drift.
# BEGIN NATIVE EVIDENCE MIRROR (scripts/sync_coverage_evidence.py)
class _EvidenceProfile:
    glossary = {
        "ttft": ("ttft", "time to first token", "首 token 时延", "首字时延"),
        "tpot": ("tpot", "time per output token", "每 token 时延"),
        "latency": ("latency", "latencies", "e2el", "时延", "延迟", "耗时"),
        "throughput": ("throughput", "吞吐"),
        "memory": ("memory", "显存", "内存"),
        "kv_cache": ("kv cache", "kv 缓存", "历史计算结果缓存"),
        "speculative_decoding": ("speculative decoding", "推测解码"),
        "token": ("token", "模型处理的文字单元"),
    }


_device_ARCHITECTURE_NAME = re.compile(
    "MI\\d{3}[A-Za-z]{0,2}|gfx\\d{2,4}[a-z]?|SM\\d{2,3}[a-z]?", re.I
)


def _device_accelerator_singular(term):
    model = re.fullmatch(
        f"(?:\\d+[x-])?{_quantity_ACCELERATOR_PREFIX}({_quantity_ACCELERATOR_MODEL})", term, re.I
    )
    if model:
        term = model[1]
    match = re.fullmatch("((?i:GB|[ABHV])\\d{3})s?", term)
    return match[1] if match else term


_exact_NUMBER = re.compile(
    "[+-]?(?:(?<![A-Za-z0-9_,])\\d{1,3}(?:,\\d{3})+(?![\\d,])|\\d+)(?:\\.\\d+)?(?:[eE][+-]?\\d+)?"
)
_exact_PLUS_MINUS = re.compile(
    "(?<![\\w+])\\+[ \\t]*(?:/[ \\t]*)?-[ \\t]*(?=\\d+(?:\\.\\d+)?[ \\t]*%)", re.ASCII
)
_exact_SUBTRACTION = re.compile(
    "(?P<operand>[*/][ \\t]*\\([ \\t]*[A-Za-z_]\\w*)[ \\t]*-[ \\t]*(?=\\d+(?:\\.\\d+)?[ \\t]*(?:[-+*/][ \\t]*[A-Za-z_(]|\\)))",
    re.ASCII,
)
_exact_CHINESE_QUANTITY = re.compile(
    "(?P<sign>负?)(?P<number>[零〇一二两三四五六七八九十百千万亿点]+)(?=\\s*(?P<unit>倍|%|％|秒|次|个|台|卡))"
)
_exact_CHINESE_DIGITS = dict(zip("零一二三四五六七八九", "0123456789", strict=True))
_exact_CHINESE_DIGITS.update({"两": "2", "〇": "0"})


def _exact_canonical_number(token):
    """Exact decimal identity without context rounding or exponent expansion."""
    token = token.replace(",", "").lower()
    token = "".join(
        (str(unicodedata.decimal(char)) if char.isdecimal() else char for char in token)
    )
    sign = "-" if token.startswith("-") else ""
    token = token.lstrip("+-")
    mantissa, _, power = token.partition("e")
    exponent = int(power or "0")
    whole, _, fraction = mantissa.partition(".")
    digits = (whole + fraction).lstrip("0")
    if not digits:
        return sign + "0"
    exponent -= len(fraction)
    trimmed = digits.rstrip("0")
    exponent += len(digits) - len(trimmed)
    digits = trimmed
    adjusted = exponent + len(digits) - 1
    if exponent <= 0 and adjusted >= -6:
        point = len(digits) + exponent
        value = digits[:point] + "." + digits[point:] if point > 0 else "0." + "0" * -point + digits
        return sign + (digits if exponent == 0 else value)
    coefficient = digits[0] + ("." + digits[1:] if len(digits) > 1 else "")
    return sign + coefficient + "E" + ("+" if adjusted >= 0 else "") + str(adjusted)


def _exact_canonical_chinese_quantity(sign, number):
    """Normalize unambiguous digit sequences, tens and decimals exactly."""
    whole, point, fraction = number.partition("点")
    if point and (not fraction or any((digit not in _exact_CHINESE_DIGITS for digit in fraction))):
        return sign + number
    tens, ten, units = whole.partition("十")
    if ten:
        if (
            tens
            and tens not in _exact_CHINESE_DIGITS
            or (units and units not in _exact_CHINESE_DIGITS)
        ):
            return sign + number
        whole_digits = _exact_CHINESE_DIGITS.get(tens, "1") + _exact_CHINESE_DIGITS.get(units, "0")
    elif whole and all((digit in _exact_CHINESE_DIGITS for digit in whole)):
        whole_digits = "".join((_exact_CHINESE_DIGITS[digit] for digit in whole))
    else:
        return sign + number
    decimal = "." + "".join((_exact_CHINESE_DIGITS[digit] for digit in fraction)) if point else ""
    prefix = "-" if sign == "负" else ""
    return _exact_canonical_number(prefix + whole_digits + decimal)


def _exact_quantity_prefix(text, end):
    while end and text[end - 1].isspace():
        end -= 1
    return (end, text[max(0, end - 32) : end])


def _exact_approximate_hundreds(text):
    """Keep a stated approximate magnitude distinct from every exact count."""
    result = set()
    for match in re.finditer(
        "\\b(?:hundreds|several\\s+hundred|(?:a\\s+)?few\\s+hundred)\\b", text, re.I
    ):
        _, prefix = _exact_quantity_prefix(text, match.start())
        if re.search(
            "\\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|\\d+(?:\\.\\d+)?)$",
            prefix,
            re.I,
        ) or re.match(
            "[\\s-]+(?:of[\\s-]+)?(?:thousands?|millions?|billions?|trillions?)\\b",
            text[match.end() :],
            re.I,
        ):
            continue
        negative = re.search("(?:-|\\bminus|\\bnegative)$", prefix, re.I)
        result.add("approx:-hundreds" if negative else "approx:hundreds")
    return result


def _exact_chinese_quantity(match, text):
    if not match["sign"] and match["number"] == "百":
        end, prefix = _exact_quantity_prefix(text, match.start())
        if prefix.endswith(("数", "几", "上")):
            _, sign = _exact_quantity_prefix(text, end - 1)
            return "approx:-hundreds" if sign.endswith(("-", "负")) else "approx:hundreds"
    return _exact_canonical_chinese_quantity(match["sign"], match["number"])


_exact_TIMES_RATIO = "times(?=[ \\t]+(?:as[ \\t]+[a-z-]+[ \\t]+as|baseline|(?:faster|higher|larger|more|greater|lower|slower|less|smaller)(?:[ \\t]+than|(?=[.,;!?\\n]|$)))\\b)"
_exact_WORD_RATIO = re.compile(
    f"(?<![\\w-])(?P<sign>[+-]?)(?P<word>two|three|four|five|six|seven|eight|nine|ten)(?:-?fold(?![\\w-])|[ \\t]+{_exact_TIMES_RATIO})",
    re.I,
)


def _exact_without_inexact_multipliers(text, *, numeric=False):
    """Mask bounded multipliers before extracting either endpoint as an exact count."""
    word = "(?:zero|one|two|three|four|five|six|seven|eight|nine|ten)"
    value = f"[+-]?(?:{word}|\\d+(?:\\.\\d+)?(?:[eE][+-]?\\d+)?)"
    suffix = "(?:-?[ \\t]*fold|times\\b" + ("|(?<![a-z])[x×]" if numeric else "") + ")"
    endpoint = f"{value}(?:[ \\t]*{suffix})?"
    ranges = f"\\bbetween\\s+{endpoint}\\s+and\\s+{endpoint}|(?<![\\w-])(?:from\\s+)?{endpoint}\\s*(?:--?|[–—]|\\bto\\b|\\bthrough\\b)\\s*{endpoint}"
    text = re.sub(
        f"(?:{ranges})(?![\\w-])",
        lambda m: " " * len(m[0]) if re.search(suffix, m[0], re.I) else m[0],
        text,
        flags=re.I,
    )
    qualifier = "(?:not|no|never)(?:\\s+(?:exactly|strictly|truly|really|quite|necessarily|even|actually)){0,3}|hardly|barely|scarcely|nearly|almost|roughly|approximately|about|around|over|under|between|from|up\\s+to|at\\s+most|at\\s+least|more\\s+than|less\\s+than"
    return re.sub(
        f"\\b(?:{qualifier})\\s+(?:a\\s+)?(?:minus\\s+|negative\\s+)?{value}[ \\t]*{suffix}(?![\\w-])",
        lambda m: " " * len(m[0]),
        text,
        flags=re.I,
    )


_exact_ENGLISH_COUNTS = dict(
    zip("zero one two three four five six seven eight nine ten".split(), range(11), strict=True)
)


def _exact_word_ratio_value(match):
    prefix = match.string[max(0, match.start() - 40) : match.start()]
    negative = re.search("\\b(?:minus|negative)\\s+$", prefix, re.I)
    sign = "-" if negative else match["sign"]
    return int(sign + str(_exact_ENGLISH_COUNTS[match["word"].lower()]))


def _exact_normalized_ratios(text):
    """Keep the comparison context so the normal metric and direction checks apply."""
    text = _exact_WORD_RATIO.sub(lambda m: f"{_exact_word_ratio_value(m)}x", text)
    text = re.sub(f"(?<=\\d)[ \\t]+{_exact_TIMES_RATIO}", "x", text, flags=re.I)
    return re.sub("(?<=[\\dx×倍])--?(?=[+]?\\d+(?:\\.\\d+)?\\s*[x×倍])", "–", text, flags=re.I)


def _exact_numbers(value):
    if isinstance(value, dict):
        return set().union(
            *(
                _exact_numbers(item)
                for key, item in value.items()
                if key not in {"evidence_ids", "measurement_id"}
            )
        )
    if isinstance(value, list):
        return set().union(*(_exact_numbers(item) for item in value))
    if value is None or isinstance(value, bool):
        return set()
    text = unicodedata.normalize("NFKC", str(value).replace("，", "、")).replace("−", "-")
    text = _exact_without_inexact_multipliers(text)
    text = _exact_PLUS_MINUS.sub("±", text)
    text = _exact_SUBTRACTION.sub("\\g<operand> ", text)
    text = re.sub(
        "(?<![\\w.,+-])(?P<start>\\d+(?:,\\d{3})*(?:\\.\\d+)?(?:[eE][+-]?\\d+)?)[ \\t]*--[ \\t]*(?=\\d)",
        "\\g<start> ",
        text,
    )
    text = re.sub("(?<=\\d)[-–—](?=\\d)", " ", text)
    text = re.sub("(?<=[A-Za-z0-9_])-(?=\\d+(?:\\.\\d+)?[MBT]\\b)", " ", text)
    words = {
        _exact_canonical_number(str(_exact_word_ratio_value(m)))
        for m in _exact_WORD_RATIO.finditer(text)
    }
    for match in re.finditer(
        "\\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten)\\b", text, re.I
    ):
        prefix = text[max(0, match.start() - 16) : match.start()]
        sign = "-" if re.search("(?:-|\\bminus|\\bnegative)\\s*$", prefix, re.I) else ""
        words.add(_exact_canonical_number(sign + str(_exact_ENGLISH_COUNTS[match[0].lower()])))
    quantities = {
        _exact_chinese_quantity(match, text)
        for match in _exact_CHINESE_QUANTITY.finditer(text)
        if not (
            not match["sign"]
            and match["number"] == "一"
            and (match["unit"] in {"个", "次", "台", "卡"})
            or (
                not match["sign"]
                and match["number"] in {"二", "三"}
                and (match["unit"] == "次")
                and re.match("(?:时间|空间|计算)?复杂度", text[match.end("unit") :])
            )
            or (
                not match["sign"]
                and match["number"] == "二"
                and (match["unit"] == "次")
                and text[match.end("unit") :].startswith("规划")
            )
        )
    }
    return (
        {_exact_canonical_number(token) for token in _exact_NUMBER.findall(text)}
        | quantities
        | words
        | _exact_approximate_hundreds(text)
    )


_quantity_VALUE = "[+-]?(?:\\d{1,3}(?:,\\d{3})+|\\d+)(?:\\.\\d+)?(?:[eE][+-]?\\d+)?"
_quantity_LATEX_MULTIPLIER = "(?:\\$[ \\t]*)?\\\\+times(?:[ \\t]*\\$)?"
_quantity_ACCELERATOR_MODEL = "(?:(?:GB|[ABHLV])\\d{2,3}S?|MI\\d{3}[A-Za-z]{0,2}|RTX[ \\t-]*(?:PRO[ \\t-]+)?\\d{4}[A-Za-z]*|910[BC])"
_quantity_ACCELERATOR_PREFIX = (
    "(?:(?:NVIDIA|英伟达|Huawei|华为|AMD|Intel|英特尔)[ \\t]*)?(?:(?:Ascend|昇腾)[ \\t]*)?"
)
_quantity_NAMED_ACCELERATOR = f"{_quantity_ACCELERATOR_PREFIX}{_quantity_ACCELERATOR_MODEL}"
_quantity_DEVICE_SUFFIX = (
    "(?:显卡|加速卡|卡|设备|GPUs?|NPUs?|TPUs?|devices?|(?:graphics\\s+)?cards?)"
)
_quantity_DEVICE_COUNT_UNIT = f"(?:(?:[张块颗枚台个x×][ \\t]*)?(?:local[ \\t]+)?{_quantity_NAMED_ACCELERATOR}(?:[ \\t]*{_quantity_DEVICE_SUFFIX})?|(?:[张块颗枚台个][ \\t]*)?(?:local[ \\t]+)?{_quantity_DEVICE_SUFFIX})"
_quantity_DEVICE_HOUR_UNIT = f"(?:{_quantity_DEVICE_COUNT_UNIT}(?:[ \\t]*[-‐‑–][ \\t]*|[ \\t]+)(?:hours?|hrs?|h)(?![A-Za-z])|(?:{_quantity_NAMED_ACCELERATOR}[ \\t]*)?卡(?:小时|时(?!延|间)))"
_quantity_UNIT = f"tokens?\\s*/\\s*s|toks?\\s*/\\s*s|requests?\\s*/\\s*s|req\\s*/\\s*s|(?:词元|令牌|请求)\\s*/\\s*秒|[kmgt]i?b\\s*/\\s*s|milliseconds?|microseconds?|nanoseconds?|seconds?|secs?|[numμµ]?s|毫秒|微秒|纳秒|秒钟?|minutes?|mins?|hours?|hrs?|h|分钟|小时|钟头|{_quantity_DEVICE_HOUR_UNIT}|{_quantity_DEVICE_COUNT_UNIT}|[kmgt]i?b|bytes?|%|％|倍|{_quantity_LATEX_MULTIPLIER}|[x×]|qps|rps"
_quantity_NUMBER = re.compile(
    f"(?<![a-zA-Z0-9_.])(?P<model>{_quantity_NAMED_ACCELERATOR})(?![a-zA-Z0-9_])|(?<![a-zA-Z0-9_.])(?P<value>{_quantity_VALUE})[\\s\\u200b\\u2060]*(?P<unit>{_quantity_UNIT})(?![a-zA-Z0-9_])|(?<![a-zA-Z0-9_.])(?P<bare>{_quantity_VALUE})(?![a-zA-Z0-9_.])",
    re.I,
)
_quantity_TIME_RUNS = re.compile(
    f"(?<![\\w./])(?:{_quantity_VALUE}[ \\t]+/[ \\t]+){{2,}}{_quantity_VALUE}[ \\t]*(?P<unit>ns|us|μs|µs|ms|s|纳秒|微秒|毫秒|秒)(?![a-zA-Z0-9_])",
    re.I,
)
_quantity_BYTE_COUNTER = re.compile("\\bkv_offload_(?:load|store)_bytes_total\\b", re.I)
_quantity_ALIASES = {
    "μs": "us",
    "µs": "us",
    "微秒": "us",
    "毫秒": "ms",
    "纳秒": "ns",
    "秒": "s",
    "秒钟": "s",
    "second": "s",
    "seconds": "s",
    "sec": "s",
    "secs": "s",
    "millisecond": "ms",
    "milliseconds": "ms",
    "microsecond": "us",
    "microseconds": "us",
    "nanosecond": "ns",
    "nanoseconds": "ns",
    "minute": "min",
    "minutes": "min",
    "mins": "min",
    "分钟": "min",
    "hour": "h",
    "hours": "h",
    "hr": "h",
    "hrs": "h",
    "小时": "h",
    "钟头": "h",
    "％": "%",
    "倍": "x",
    "×": "x",
    "token/s": "tok/s",
    "tokens/s": "tok/s",
    "toks/s": "tok/s",
    "词元/秒": "tok/s",
    "令牌/秒": "tok/s",
    "request/s": "req/s",
    "requests/s": "req/s",
    "请求/秒": "req/s",
    "qps": "req/s",
    "rps": "req/s",
    "byte": "b",
    "bytes": "b",
}
_quantity_SCALES = {
    "ns": ("time", Decimal("1e-9")),
    "us": ("time", Decimal("1e-6")),
    "ms": ("time", Decimal("1e-3")),
    "s": ("time", Decimal(1)),
    "min": ("time", Decimal(60)),
    "h": ("time", Decimal(3600)),
}
for _index, _prefix in enumerate(("", "k", "m", "g", "t")):
    _quantity_SCALES[_prefix + "b"] = ("bytes", Decimal(1000) ** _index)
    if _prefix:
        _quantity_SCALES[_prefix + "ib"] = ("bytes", Decimal(1024) ** _index)
for _unit, (_dimension, _scale) in list(_quantity_SCALES.items()):
    if _dimension == "bytes":
        _quantity_SCALES[_unit + "/s"] = ("bandwidth", _scale)


@dataclass(frozen=True)
class _quantity_ExtractedNumber:
    """A number with canonical unit and offsets in the original input string.

    Values retain their written scale (1 ms remains Decimal('1'), unit='ms').
    Precision is used only for derived ratios/percentages, not absolute values.
    ASCII identifiers (A100, FP16, Qwen3) are not numeric assertions.
    """

    value: Decimal
    unit: str
    raw: str
    start: int
    end: int
    decimal_places: int


def _quantity_unit_name(unit):
    if re.fullmatch(_quantity_DEVICE_HOUR_UNIT, unit, re.I):
        return "device_hours"
    if re.fullmatch(_quantity_DEVICE_COUNT_UNIT, unit, re.I):
        return "device_count"
    unit = re.sub("\\s+", "", unit).lower()
    if re.fullmatch(_quantity_LATEX_MULTIPLIER, unit):
        return "x"
    return _quantity_ALIASES.get(unit, unit)


def _quantity_extract_numbers(text):
    """Extract decimal/scientific numbers, %, x, time, devices, rates and byte units."""
    result = []
    for match in _quantity_NUMBER.finditer(text.replace("−", "-")):
        if match["model"]:
            continue
        literal = (match.group("value") or match.group("bare")).replace(",", "")
        value = Decimal(literal)
        result.append(
            _quantity_ExtractedNumber(
                value,
                _quantity_unit_name(match.group("unit") or ""),
                text[match.start() : match.end()].strip(),
                match.start(),
                match.end(),
                max(0, -value.as_tuple().exponent),
            )
        )
    return result


def _quantity_canonical(number):
    dimension, scale = _quantity_SCALES.get(number.unit, (number.unit, Decimal(1)))
    return (dimension, number.value * scale)


def _quantity_equal(a, b):
    return _quantity_canonical(a) == _quantity_canonical(b)


def _quantity_rounded(actual, written):
    return abs(actual - written.value) <= Decimal("0.5") * Decimal(10) ** (-written.decimal_places)


def _quantity_sentences(text):
    return [
        s.strip()
        for s in re.split("[;；。!?！\\n]|\\.(?!\\d)|\\bbut\\b|但是|但", text, flags=re.I)
        if s.strip()
    ]


def _quantity_negated(text):
    text = re.sub("\\b(?:without\\s*/\\s*with|with\\s*/\\s*without)\\b", "with", text, flags=re.I)
    return bool(
        re.search(
            "未(?:提供|给出|测量|测得|测试|验证|报告|证实|证明|知)|尚无|无(?:数据|实验|测量|收益)|不(?:能|代表|意味着|保证|支持)|没有|待验证|待核实|未披露|未说明|\\b(?:not|never|without|unknown|unmeasured|unverified)\\b|\\bno\\s+(?:data|measurable|measurement|evidence|benchmark|speedup)",
            text,
            re.I,
        )
    )


def _quantity_assertions(text, profile):
    """Keep ordered pairs intact, but separate negated or different-metric clauses."""
    result = []
    for sentence in _quantity_sentences(text):
        clauses = re.split(",(?!\\d)|，", sentence)
        metrics = {_quantity_metric(part, profile) for part in clauses} - {None}
        quality_and_runtime = any((_quantity_quality_metric(part) for part in clauses)) and any(
            (
                _quantity_PAPER_RUNTIME.search(part) and (not _quantity_quality_metric(part))
                for part in clauses
            )
        )
        if _quantity_negated(sentence) or len(metrics) > 1 or quality_and_runtime:
            result.extend((part.strip() for part in clauses if part.strip()))
            continue
        if len(clauses) > 1:
            dimensions = {
                frozenset(
                    (
                        _quantity_canonical(n)[0]
                        for n in _quantity_extract_numbers(part)
                        if n.unit not in {"", "%", "x"}
                    )
                )
                for part in clauses
            } - {frozenset()}
            if len(dimensions) > 1:
                result.extend((part.strip() for part in clauses if part.strip()))
                continue
        result.append(sentence)
    return result


def _quantity_metric(text, profile):
    hits = [(match.start(), match[0].lower()) for match in _quantity_BYTE_COUNTER.finditer(text)]
    for kind in ("latency", "throughput", "memory", "ttft", "tpot"):
        for alias in profile.glossary.get(kind, ()):
            for match in re.finditer(re.escape(alias), text, re.I):
                hits.append((match.start(), kind))
    hits.extend(
        (
            (match.start(), kind)
            for kind, label in _quantity_QUALITY_LABELS.items()
            for match in label.finditer(text)
        )
    )
    return max(hits)[1] if hits else None


def _quantity_metric_at(text, number, profile):
    for interval in _quantity_RATE_RANGE.finditer(text):
        if interval.start() <= number.start < interval.end() and re.search(
            "(?:\\bat|在)\\s*$", text[: interval.start()], re.I
        ):
            return "throughput"
    if number.unit == "%" and re.match(
        "\\s*(?:token\\s+)?(?:removal|pruning)\\b|\\s*(?:词元|token)?移除", text[number.end :], re.I
    ):
        return "removal_ratio"
    identifier = re.search(
        "\\b[A-Za-z][A-Za-z0-9_]*\\d[A-Za-z0-9_]*(?:-|[ \\t]+)$", text[: number.start]
    )
    if (
        _quantity_canonical(number)[0] == "bytes"
        and identifier
        and (identifier[0].endswith("-") or _quantity_has_condition(identifier[0], "hardware"))
    ):
        return "memory"
    return _quantity_metric(text[: number.start], profile) or _quantity_metric(
        text[number.end :], profile
    )


def _quantity_direction(text, metric):
    if re.search("降|减少|缩短|reduc|decreas|lower|less|drop", text, re.I):
        return -1
    if re.search("增加|增大|升高|上升|higher|increas|grow|rise", text, re.I):
        return 1
    if re.search("提升|提高|加速|改善|improv|speed.?up|faster|gain|boost", text, re.I):
        return -1 if metric in {"latency", "ttft", "tpot", "memory"} else 1
    return 0


@dataclass(frozen=True)
class _quantity_Pair:
    before: _quantity_ExtractedNumber
    after: _quantity_ExtractedNumber
    metric: str | None


_quantity_TABLE_BASELINE = re.compile("main|base|baseline|before|old", re.I)
_quantity_TABLE_PATCH = re.compile("after|patched|this PR|optimized|new", re.I)
_quantity_TABLE_METRIC = re.compile("metric|measurement|指标|测量项", re.I)
_quantity_STATISTIC_LIST = re.compile(
    "(?<![A-Za-z])(?:mean|avg|median|p\\d{1,3})(?:\\s*/\\s*(?:mean|avg|median|p\\d{1,3}))+(?![A-Za-z])",
    re.I,
)
_quantity_CELL_DELTA = re.compile("\\s+\\([+-]?\\d+(?:\\.\\d+)?\\s*[%％]\\)\\s*$")
_quantity_RATE_WITH_RATIO = re.compile(
    f"(?P<rate>{_quantity_VALUE})\\s+[×x]\\s*\\d+(?:\\.\\d+)?\\s*%(?:\\s*/\\s*\\d+(?:\\.\\d+)?\\s*%)?",
    re.I,
)
_quantity_SCALED_RATE_HEADER = re.compile(
    "(?<![\\w.])[KMG]\\s*(?:tokens?|toks?|requests?)\\s*/\\s*s\\b", re.I
)
_quantity_HEADER_SPAN = re.compile(
    "\\s*\\[((?:rowspan|colspan)=\\d+(?:,\\s*(?:rowspan|colspan)=\\d+)*)\\]\\s*$"
)
_quantity_MEAN_SD = re.compile(f"(?P<mean>{_quantity_VALUE})\\s*±\\s*(?P<sd>{_quantity_VALUE})")
_quantity_MEAN_SD_LABEL = re.compile(
    "\\bmean\\s*±\\s*(?:sample\\s+)?(?:SD|standard deviation)\\b", re.I
)
_quantity_SR_LABEL = re.compile("(?<![A-Za-z0-9_])(?:SR|success rate)(?![A-Za-z0-9_])|成功率", re.I)
_quantity_QUALITY_LABELS = {
    "success_rate": _quantity_SR_LABEL,
    "accuracy": re.compile(
        "(?<![A-Za-z0-9_])(?:accuracy|acc\\.?)(?![A-Za-z0-9_])|准确率|正确率", re.I
    ),
    "win_rate": re.compile("(?<![A-Za-z0-9_])win(?:[ -]rates?)?(?![A-Za-z0-9_])|胜率", re.I),
}
_quantity_MODEL_ID = re.compile(
    "(?<![A-Za-z0-9_.-])(?:Llama|Qwen|DeepSeek|Mistral|Mixtral|Gemma|Phi|GLM|GPT|OPT)[A-Za-z0-9_]*(?:[.-][A-Za-z0-9_]+)+(?![A-Za-z0-9_-]|\\.[A-Za-z0-9_])"
)
_quantity_CARDINALS = dict(
    zip(
        (
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
            "thirteen",
            "fourteen",
            "fifteen",
            "sixteen",
        ),
        range(1, 17),
        strict=True,
    )
)
_quantity_CARDINAL = re.compile("\\b(?:" + "|".join(_quantity_CARDINALS) + ")\\b", re.I)
_quantity_RATE_RANGE = re.compile(
    f"(?<![A-Za-z0-9_.])(?P<low>{_quantity_VALUE})\\s*[–—-]\\s*(?P<high>{_quantity_VALUE})\\s*(?P<unit>(?:requests?|reqs?|tokens?|toks?)\\s*/\\s*s|(?:请求|词元|令牌)\\s*/\\s*秒)(?![A-Za-z])",
    re.I,
)


def _quantity_quality_metric(text):
    hits = [
        (match.start(), kind)
        for kind, label in _quantity_QUALITY_LABELS.items()
        for match in label.finditer(text)
    ]
    return max(hits)[1] if hits else None


def _quantity_table_split(line, arxiv=False):
    return [c.strip() for c in (line if arxiv else line.strip().strip("|")).split("|")]


def _quantity_spanned_header(lines, start, *, arxiv=False):
    """Expand explicit arXiv HTML header spans without guessing data-cell units."""
    if not any((_quantity_HEADER_SPAN.search(cell) for cell in lines[start].split("|"))):
        return None
    grid = {}
    depth, width, row = (1, 0, 0)
    while row < depth:
        if start + row >= len(lines) or "|" not in lines[start + row]:
            return None
        cells = _quantity_table_split(lines[start + row], arxiv)
        column = 0
        for cell in cells:
            span = _quantity_HEADER_SPAN.search(cell)
            label = cell[: span.start()].strip() if span else cell
            numbers = _quantity_extract_numbers(label)
            if len(numbers) == 1 and numbers[0].raw == label:
                return None
            sizes = dict(re.findall("(rowspan|colspan)=(\\d+)", span[1])) if span else {}
            height, length = (int(sizes.get("rowspan", 1)), int(sizes.get("colspan", 1)))
            if not (1 <= height <= 8 and 1 <= length <= 128):
                return None
            while (row, column) in grid:
                column += 1
            if row and (column + length > width or row + height > depth):
                return None
            depth = max(depth, row + height)
            for ri in range(row, row + height):
                for ci in range(column, column + length):
                    if (ri, ci) in grid:
                        return None
                    grid[ri, ci] = label
            column += length
        if not row:
            width = column
        if any(((row, ci) not in grid for ci in range(width))):
            return None
        row += 1
    if arxiv and any(("colspan=" in cell for cell in lines[start].split("|"))):
        next_row = start + depth
        if next_row < len(lines) and "|" in lines[next_row]:
            leaves = _quantity_table_split(lines[next_row], arxiv)
            if len(leaves) == width and all(
                (
                    not _quantity_HEADER_SPAN.search(label)
                    and (
                        not _quantity_extract_numbers(label)
                        or (
                            re.fullmatch("\\d+", label)
                            and re.search("\\bbatch\\b|批", grid[0, ci], re.I)
                        )
                    )
                    for ci, label in enumerate(leaves)
                )
            ):
                for ci, label in enumerate(leaves):
                    grid[depth, ci] = label
                depth += 1
    return (
        [
            " ".join(dict.fromkeys((grid[ri, ci] for ri in range(depth) if grid[ri, ci])))
            for ci in range(width)
        ],
        depth,
    )


def _quantity_arxiv_body_row(cells, width, spans):
    """Align only explicitly shared label cells; never repeat a measurement."""
    row = {column: label for column, (label, _) in spans.items()}
    following = {
        column: (label, remaining - 1)
        for column, (label, remaining) in spans.items()
        if remaining > 1
    }
    column = 0
    for cell in cells:
        while column in row:
            column += 1
        marker = _quantity_HEADER_SPAN.search(cell)
        label = cell[: marker.start()].strip() if marker else cell
        sizes = dict(re.findall("(rowspan|colspan)=(\\d+)", marker[1])) if marker else {}
        height, length = (int(sizes.get("rowspan", 1)), int(sizes.get("colspan", 1)))
        if not (height >= 1 and length >= 1 and (column + length <= width)):
            return None
        numbers = _quantity_extract_numbers(label)
        if height > 1 and (not label or (len(numbers) == 1 and numbers[0].raw == label)):
            return None
        if length > 1 and (
            not label
            or _quantity_MEAN_SD.fullmatch(label)
            or (len(numbers) == 1 and numbers[0].raw == label)
        ):
            return None
        for ci in range(column, column + length):
            if ci in row:
                return None
            row[ci] = label
        if height > 1:
            for ci in range(column, column + length):
                following[ci] = (label, height - 1)
        column += length
    if set(row) != set(range(width)):
        return None
    spans.clear()
    spans.update(following)
    return [row[i] for i in range(width)]


def _quantity_sr_caption_groups(caption, group_line):
    """SR(%) applies only to explicit caption-named result groups, not all cells."""
    declaration = re.search("\\(\\s*(?:SR|success rate)\\s*[%％]\\s*[,，↑↓ ]*\\)", caption, re.I)
    if not declaration or {
        _quantity_unit_name(m.group())
        for m in _quantity_UNIT_LABEL.finditer(
            caption[: declaration.start()] + caption[declaration.end() :]
        )
    } - {"%"}:
        return ()
    groups = []
    if "colspan=" in group_line:
        for cell in _quantity_table_split(group_line, True):
            marker = _quantity_HEADER_SPAN.search(cell)
            label = (cell[: marker.start()] if marker else cell).strip()
            if label and _quantity_table_label_in(label, caption[: declaration.start()]):
                groups.append(label)
    return tuple(groups)


def _quantity_table_label_in(label, text):
    return (
        re.search("(?<![A-Za-z0-9_])" + re.escape(label) + "(?![A-Za-z0-9_])", text, re.I)
        is not None
    )


def _quantity_sr_literal_reading(sentence, heading, text, *, relative_context=None):
    if _quantity_relative_quality_change(
        sentence if relative_context is None else relative_context
    ):
        return False
    lines = text.splitlines()
    index = next((i for i, line in enumerate(lines) if "|" in line), None)
    groups = (
        _quantity_sr_caption_groups("\n".join(lines[:index]), lines[index])
        if index is not None
        else ()
    )
    if groups:
        return any(
            (
                _quantity_table_label_in(group, heading)
                and _quantity_table_label_in(group, sentence)
                for group in groups
            )
        )
    return bool(_quantity_SR_LABEL.search(sentence))


def _quantity_relative_quality_change(sentence):
    if re.search("\\b(?:speedup|relative|by)\\b|增幅|降幅", sentence, re.I):
        return True
    return bool(
        re.search(
            "(?:提升|提高|增加|降低|下降|减少)(?!至|到|达到)|\\b(?:improv\\w*|increas\\w*|decreas\\w*|gain\\w*)\\b(?!\\s+to\\b)",
            sentence,
            re.I,
        )
    )


def _quantity_number_clause(text, number):
    """Keep a numeric reading separate from another comma-delimited metric."""
    boundaries = [m for m in re.finditer(",(?!\\d)|，|、", text)]
    start = max((m.end() for m in boundaries if m.end() <= number.start), default=0)
    end = min((m.start() for m in boundaries if m.start() >= number.end), default=len(text))
    return text[start:end]


def _quantity_quality_literal_reading(kind, sentence, heading, text, number=None):
    local = _quantity_number_clause(sentence, number) if number is not None else sentence
    if kind == "success_rate":
        return _quantity_sr_literal_reading(sentence, heading, text, relative_context=local)
    return (
        kind in _quantity_QUALITY_LABELS
        and _quantity_quality_metric(sentence) == kind
        and (not _quantity_relative_quality_change(local))
    )


def _quantity_row_measurement(header, cells, profile):
    label = next(
        (
            cells[i]
            for i, heading in enumerate(header)
            if i < len(cells) and _quantity_TABLE_METRIC.fullmatch(heading.strip("`* "))
        ),
        "",
    )
    units = {_quantity_unit_name(m.group()) for m in _quantity_UNIT_LABEL.finditer(label)}
    metric = _quantity_metric(label, profile)
    if metric is None and units in ({"tok/s"}, {"req/s"}):
        metric = "throughput"
    return (metric, units, _quantity_STATISTIC_LIST.search(label))


def _quantity_wall_clock_result(header, column, caption):
    if column == 0 or not re.search("\\bwall.clock\\s+in\\s+ms\\b", caption, re.I):
        return False
    label = header[column]
    if re.search(
        "\\b(?:model|method|descriptor|description|config\\w*|sequence|tokens?|count|size|batch|speedup|ratio|vs)\\b",
        label,
        re.I,
    ):
        return False
    if re.fullmatch("before|after|baseline|patch(?:ed)?|measurement|result", label, re.I):
        return True
    return any(
        (
            re.search("(?<![A-Za-z])" + re.escape(word) + "(?![A-Za-z])", caption, re.I)
            for word in re.findall("[A-Za-z]{3,}", label)
        )
    )


def _quantity_table_cells(text, profile):
    """Literal cells with units from their own column, never a neighbouring one.

    Retain the complete row/header context for downstream semantic review. Blank
    lines in archived CRLF text are harmless; other text ends the table. No unit
    is inferred from a card. Explicit metric rows can bind their unit to the
    baseline and patch cells, including a labelled list of latency statistics.
    """
    header = None
    caption = None
    throughput_unit = None
    lines = text.replace("\r", "").splitlines()
    arxiv = any((line.startswith("HTML anchor: ") for line in lines))
    body_spans = {}
    prefix = []
    sr_groups = ()
    mean_sd = False
    skip = 0
    for index, line in enumerate(lines):
        if skip:
            skip -= 1
            continue
        group = (
            _quantity_HEADER_SPAN.search(line)
            if arxiv and header is not None and ("|" not in line)
            else None
        )
        if (
            group
            and group[1] == f"colspan={len(header)}"
            and (not _quantity_extract_numbers(line[: group.start()]))
        ):
            continue
        if header is not None and "|" not in line:
            throughput_unit = None
            if line.strip():
                header = None
                body_spans.clear()
        if line.lstrip().startswith("#"):
            caption = None
            throughput_unit = None
        if re.match("\\s*\\*\\*[^*]+\\*\\*", line) and "|" not in line:
            throughput = re.match(
                "\\s*\\*\\*[^*]*\\bthroughput\\b[^*]*\\*\\*\\s*\\(([^)]*)\\)", line, re.I
            )
            rates = (
                {
                    _quantity_unit_name(m.group())
                    for m in _quantity_UNIT_LABEL.finditer(throughput[1])
                }
                & {"tok/s", "req/s"}
                if throughput
                else set()
            )
            throughput_unit = next(iter(rates)) if len(rates) == 1 else None
        declaration = re.search(
            "\\b(TTFT|TPOT|latency)\\s+in\\s+(seconds|milliseconds|microseconds|ms|us|s)\\b",
            line,
            re.I,
        )
        if declaration:
            caption = (
                declaration[1].lower(),
                {"seconds": "s", "milliseconds": "ms", "microseconds": "us"}.get(
                    declaration[2].lower(), declaration[2].lower()
                ),
            )
        if not line.strip():
            continue
        if "|" not in line:
            header = None
            if arxiv and re.match("Table\\s+[\\w.]+(?:\\s*$|:)", line):
                prefix.clear()
            prefix.append(line)
            continue
        cells = _quantity_table_split(line, arxiv)
        if all((re.fullmatch(":?-+:?", c) for c in cells)):
            continue
        if header is None:
            expanded = _quantity_spanned_header(lines, index, arxiv=arxiv)
            if expanded:
                header, count = expanded
                skip = count - 1
            else:
                header = cells
            body_spans.clear()
            sr_groups = _quantity_sr_caption_groups("\n".join(prefix), line) if arxiv else ()
            mean_sd = bool(_quantity_MEAN_SD_LABEL.search("\n".join(prefix)))
            continue
        if arxiv:
            group = _quantity_HEADER_SPAN.search(cells[0]) if len(cells) == 1 else None
            if (
                group
                and group[1] == f"colspan={len(header)}"
                and (not _quantity_extract_numbers(cells[0][: group.start()]))
            ):
                continue
            cells = _quantity_arxiv_body_row(cells, len(header), body_spans)
            if cells is None:
                header = None
                body_spans.clear()
                continue
        if len(cells) != len(header):
            header = None
            throughput_unit = None
            continue
        row = []
        byte_counter = _quantity_BYTE_COUNTER.fullmatch(cells[0].strip("`* "))
        row_metric, row_units, statistics = _quantity_row_measurement(header, cells, profile)
        import_table = bool(
            re.search("\\bimport(?:\\s+|-)time\\b|\\bimporttime\\b|导入时间", header[0], re.I)
        )
        for column, cell in enumerate(cells):
            cell = cell.strip("*")
            units = {
                _quantity_unit_name(m.group())
                for m in _quantity_UNIT_LABEL.finditer(header[column])
            }
            cell_metric = _quantity_metric(header[column], profile)
            if units == {"%"} and (quality := _quantity_quality_metric(header[column])):
                cell_metric = quality
            if not units and _quantity_wall_clock_result(header, column, "\n".join(prefix)):
                units, cell_metric = ({"ms"}, "latency")
            if (
                not units
                and cell_metric is None
                and (
                    not re.search(
                        "\\b(?:decode|count|size|time|memory|tokens?|requests?)\\b",
                        header[column],
                        re.I,
                    )
                )
                and any((_quantity_table_label_in(group, header[column]) for group in sr_groups))
            ):
                units, cell_metric = ({"%"}, "success_rate")
            role = header[column].strip("`* ")
            comparison = bool(
                _quantity_TABLE_BASELINE.fullmatch(role) or _quantity_TABLE_PATCH.fullmatch(role)
            )
            labelled_row = comparison and row_metric is not None and (len(row_units) == 1)
            if labelled_row:
                if units and units != row_units:
                    continue
                units = row_units
                cell_metric = row_metric
                cell = _quantity_CELL_DELTA.sub("", cell)
            if byte_counter and column:
                cell_metric = byte_counter[0].lower()
                if not units and cell.strip() == "0":
                    units = {"b"}
            if import_table and column and (not units):
                units = {
                    unit
                    for match in _quantity_UNIT_LABEL.finditer(header[0])
                    if (unit := _quantity_unit_name(match.group())) in {"ns", "us", "ms", "s"}
                }
            if (
                not units
                and caption
                and re.fullmatch("median|p\\d+(?:\\.\\d+)?", header[column], re.I)
            ):
                cell_metric, caption_unit = caption
                units = {caption_unit}
            if (
                not units
                and throughput_unit
                and re.fullmatch("main|this pr|before|after|baseline", header[column], re.I)
            ):
                cell_metric, units = ("throughput", {throughput_unit})
            rate_column = units in ({"tok/s"}, {"req/s"})
            if rate_column and _quantity_SCALED_RATE_HEADER.search(header[column]):
                units = set()
                rate_column = False
            if rate_column and (rate := _quantity_RATE_WITH_RATIO.fullmatch(cell)):
                cell = rate["rate"]
            if mean_sd and len(units) == 1 and (statistic := _quantity_MEAN_SD.fullmatch(cell)):
                if Decimal(statistic["sd"].replace(",", "")) < 0:
                    continue
                cell = statistic["mean"]
            values = (
                [part.strip() for part in cell.split("/")]
                if import_table
                and column
                or (labelled_row and statistics)
                or (
                    rate_column
                    and re.fullmatch(f"{_quantity_VALUE}(?:\\s*/\\s*{_quantity_VALUE})+", cell)
                )
                else [cell.strip()]
            )
            if labelled_row and statistics and (len(values) != statistics[0].count("/") + 1):
                continue
            parsed = [_quantity_extract_numbers(value) for value in values]
            if any(
                (
                    len(numbers) != 1 or numbers[0].raw != value
                    for numbers, value in zip(parsed, values)
                )
            ):
                continue
            for (number,) in parsed:
                if not number.unit:
                    if len(units) != 1:
                        continue
                    number = replace(number, unit=next(iter(units)))
                elif units and units != {number.unit}:
                    continue
                row.append((header[column], number, cell_metric))
        yield row


def _quantity_pairs(text, profile):
    pairs = []
    for sentence in _quantity_assertions(text, profile):
        if _quantity_negated(sentence):
            continue
        numbers = _quantity_extract_numbers(sentence)
        for before, after in zip(numbers, numbers[1:]):
            prefix = sentence[max(0, before.start - 70) : before.start]
            bridge = sentence[before.end : after.start]
            labelled = re.search("baseline|before|old|基线|原始|旧|从|由|\\bfrom\\b", prefix, re.I)
            changed = re.search(
                "optimized|candidate|after|new|优化后|新值|降至|升至|到|至|\\bto\\b|[→]|->",
                bridge,
                re.I,
            )
            arrow = re.fullmatch("\\s*(?:→|->|到|至|to)\\s*", bridge, re.I)
            if not (labelled and changed or arrow):
                continue
            if not _quantity_compatible(
                _quantity_metric_at(sentence, before, profile),
                _quantity_metric_at(sentence, after, profile),
            ):
                continue
            if not before.unit and after.unit:
                before = replace(before, unit=after.unit)
            if not after.unit and before.unit:
                after = replace(after, unit=before.unit)
            if _quantity_canonical(before)[0] != _quantity_canonical(after)[0] or before.unit in {
                "%",
                "x",
                "device_count",
                "device_hours",
            }:
                continue
            if not before.unit and _quantity_metric(prefix, profile) is None:
                continue
            pairs.append(
                _quantity_Pair(
                    before,
                    after,
                    _quantity_metric(prefix, profile) or _quantity_metric(sentence, profile),
                )
            )
    for row in _quantity_table_cells(text, profile):
        before = [
            (n, m)
            for h, n, m in row
            if _quantity_TABLE_BASELINE.fullmatch(h.strip("`* "))
            or re.search("\\bbefore\\b|\\bbaseline\\b", h, re.I)
        ]
        after = [
            (n, m)
            for h, n, m in row
            if _quantity_TABLE_PATCH.fullmatch(h.strip("`* "))
            or re.search("\\bafter\\b|\\bpatched\\b", h, re.I)
        ]
        if len(before) == len(after) == 1:
            b, bm = before[0]
            a, am = after[0]
            if (
                b.unit not in {"%", "x", "device_count"}
                and _quantity_canonical(b)[0] == _quantity_canonical(a)[0]
                and _quantity_compatible(bm, am)
            ):
                pairs.append(_quantity_Pair(b, a, bm or am))
    return pairs


def _quantity_context_numbers(text, profile):
    """Inherit units from an explicit comparison or a list of timing repeats."""
    inferred = {
        number.start: number.unit
        for pair in _quantity_pairs(text, profile)
        for number in (pair.before, pair.after)
    }
    for runs in _quantity_TIME_RUNS.finditer(text):
        unit = _quantity_unit_name(runs["unit"])
        inferred.update(
            (
                (runs.start() + number.start, unit)
                for number in _quantity_extract_numbers(runs.group())
            )
        )
    numbers = [
        replace(number, unit=inferred.get(number.start, "")) if not number.unit else number
        for number in _quantity_extract_numbers(text)
    ]
    for interval in _quantity_RATE_RANGE.finditer(text):
        unit = _quantity_unit_name(interval["unit"])
        endpoints = []
        for name in ("low", "high"):
            number = _quantity_extract_numbers(interval[name])[0]
            end = interval.end() if name == "high" else interval.end(name)
            endpoints.append(
                replace(
                    number,
                    unit=unit,
                    raw=text[interval.start(name) : end],
                    start=interval.start(name),
                    end=end,
                )
            )
        numbers = [
            n for n in numbers if n.end <= interval.start() or n.start >= interval.end()
        ] + endpoints
    return sorted(numbers, key=lambda n: n.start)


def _quantity_quantity_object(text, number):
    suffix = text[number.end :]
    if re.match(
        "\\s+(?:(?:visible|compute-enabled|computing|compute)\\s+)*satellites?\\b", suffix, re.I
    ) or re.match("\\s*(?:颗|个)?(?:可见|计算|启用计算的)*卫星", suffix):
        return "satellite"
    return None


def _quantity_source_context_numbers(text, profile):
    masked = list(text)
    for identifier in _quantity_MODEL_ID.finditer(text):
        masked[identifier.start() : identifier.end()] = " " * (
            identifier.end() - identifier.start()
        )
    result = _quantity_context_numbers("".join(masked), profile)
    for word in _quantity_CARDINAL.finditer(text):
        number = _quantity_ExtractedNumber(
            Decimal(_quantity_CARDINALS[word[0].lower()]), "", word[0], word.start(), word.end(), 0
        )
        if _quantity_quantity_object(text, number) is not None:
            result.append(number)
    return sorted(result, key=lambda n: n.start)


def _quantity_literal_quantity_equal(number, sentence, found, source):
    requested = _quantity_quantity_object(sentence, number)
    observed = _quantity_quantity_object(source, found)
    if requested is not None and requested != observed:
        return False
    if found.raw.lower() in _quantity_CARDINALS and (requested is None or requested != observed):
        return False
    return _quantity_equal(number, found)


def _quantity_compatible(left, right):
    return left is None or right is None or left == right


def _quantity_pair_supports(number, metric, direction, pair):
    before, after = (_quantity_canonical(pair.before)[1], _quantity_canonical(pair.after)[1])
    if not before:
        return False
    if number.unit == "%":
        change = (after - before) / before * 100
        expected = -change if direction < 0 else change if direction > 0 else abs(change)
    elif metric in {"latency", "ttft", "tpot", "memory"} or direction < 0:
        if not after:
            return False
        expected = before / after
    else:
        expected = after / before
    return _quantity_rounded(expected, number)


def _quantity_number_supported(number, sentence, texts, profile):
    identifier = next(
        (
            m[0]
            for m in _quantity_MODEL_ID.finditer(sentence)
            if m.start() <= number.start and number.end <= m.end()
        ),
        None,
    )
    if identifier is not None:
        return any(
            (identifier == m[0] for text in texts for m in _quantity_MODEL_ID.finditer(text))
        )
    metric = _quantity_metric_at(sentence, number, profile)
    direction = _quantity_direction(_quantity_number_clause(sentence, number), metric)
    for text in texts:
        if number.unit not in {"", "x"} and any(
            (
                _quantity_equal(number, cell)
                and _quantity_compatible(metric, cell_metric)
                and (
                    number.unit != "%"
                    or _quantity_quality_literal_reading(
                        cell_metric, sentence, heading, text, number
                    )
                )
                for row in _quantity_table_cells(text, profile)
                for heading, cell, cell_metric in row
            )
        ):
            return True
        for source_sentence in _quantity_assertions(text, profile):
            if _quantity_negated(source_sentence):
                continue
            for found in _quantity_source_context_numbers(source_sentence, profile):
                source_metric = _quantity_metric_at(source_sentence, found, profile)
                if not _quantity_literal_quantity_equal(
                    number, sentence, found, source_sentence
                ) or not _quantity_compatible(metric, source_metric):
                    continue
                if (
                    number.unit == "%"
                    and metric in _quantity_QUALITY_LABELS
                    and (source_metric is None)
                    and (not _quantity_QUALITY_LABELS[metric].search(text))
                ):
                    continue
                if metric == "removal_ratio" and source_metric != metric:
                    continue
                source_direction = _quantity_direction(
                    _quantity_number_clause(source_sentence, found), metric
                )
                if (
                    number.unit in {"%", "x"}
                    and direction
                    and source_direction
                    and (direction != source_direction)
                ):
                    continue
                if (
                    number.unit == "%"
                    and (
                        metric in _quantity_QUALITY_LABELS
                        or source_metric in _quantity_QUALITY_LABELS
                    )
                    and (
                        not _quantity_quality_literal_reading(
                            source_metric or metric, sentence, "", source_sentence, number
                        )
                    )
                ):
                    continue
                return True
        if number.unit not in {"%", "x"}:
            continue
        for pair in _quantity_pairs(text, profile):
            if not _quantity_compatible(metric, pair.metric):
                continue
            if _quantity_pair_supports(number, metric, direction, pair):
                return True
    return False


_quantity_CONDITIONS = {
    "hardware": "hardware|硬件|cpu|gpu|npu|ascend|昇腾|accelerator|a100|h100|h200|b200|910|v100|a6000",
    "model": "--model\\b|\\bmodel\\s*(?:name)?\\s*[:=：]|模型\\s*(?:名称)?\\s*[:=：为是]|\\b[\\w.-]+/[\\w.-]*(?:llama|qwen|deepseek|mistral|gemma|phi|glm|opt|gpt|mixtral|yi)[\\w.-]*|llama|qwen|deepseek|mistral|mixtral|gemma|\\bglm-?\\d|\\bopt-\\d|gpt-?oss|\\b(?!(?:the|a|an|this|that|so|our|its|each|every|no)\\b)\\w+\\s+model\\s*(?:[;；]|$)",
    "workload": "workload|负载|batch|并发|concurrency|sequence|prompt|input.length|output.length|elements|tokens|shape|bs\\s*=",
    "baseline": "baseline|基线|before|旧版本|原始|对照|相比|compared (?:with|to)|默认[（(][^）)]+[）)]\\s*(?:时|下)",
}
_quantity_PAPER_RUNTIME = re.compile(
    "吞吐|时延|延迟|加速|提速|速度|耗时|每秒|显存|运行时间|latency|throughput|speed|runtime|memory|tokens/s",
    re.I,
)


def _quantity_has_condition(text, name):
    if name == "hardware" and any(
        (
            re.search("\\b\\d+\\s*[x×]\\s*[A-Za-z][\\w.-]*\\d[\\w.-]*\\b", s)
            and (not _quantity_negated(s))
            for s in _quantity_sentences(text)
        )
    ):
        return True
    if name == "baseline" and any(
        (
            re.search(
                "\\b(?:vs\\.?|versus)\\s+(?:the\\s+)?(?:faster\\s+)?stock\\b|\\bbase\\s*\\|",
                s,
                re.I,
            )
            and (not _quantity_negated(s))
            for s in _quantity_sentences(text)
        )
    ):
        return True
    if name == "model":
        for sentence in _quantity_sentences(text):
            if (
                re.search("\\b(?:model-level|checkpoint)\\b", sentence, re.I)
                and re.search("`[\\w.-]+/[\\w.-]+`", sentence)
                and (not _quantity_negated(sentence))
            ):
                return True
    return any(
        (
            re.search(_quantity_CONDITIONS[name], clause, re.I)
            and (not _quantity_negated(clause))
            and (not _quantity_condition_is_undisclosed(clause, name))
            for sentence in _quantity_sentences(text)
            for clause in re.split(",(?!\\d)|，", sentence)
        )
    )


_quantity_CONDITION_NAMES = {
    "hardware": "\\bhardware\\b|硬件(?:型号)?|设备型号|加速器型号",
    "model": "\\bmodel\\b|模型(?:名称)?",
    "workload": "\\bworkload\\b|负载|批大小|批量大小|序列长度|并发数",
    "baseline": "\\bbaseline\\b|基线|对照(?:版本)?",
}


def _quantity_condition_is_undisclosed(text, name):
    """Recognize a condition-specific disclosure gap, not a generic caveat.

    Only adjacent name/absence predicates within one clause qualify. In
    particular 'model stated, hardware not stated' does not waive model.
    """
    if name not in _quantity_CONDITION_NAMES:
        return False
    text = unicodedata.normalize("NFKC", text)
    alias = _quantity_CONDITION_NAMES[name]
    absent = "(?:未|没有|未曾)(?:明确)?(?:说明|给出|提供|披露|报告|提及)|(?:not\\s+(?:stated|specified|provided|reported|disclosed|mentioned)|unspecified|undisclosed|unreported)\\b"
    patterns = (
        f"(?:{absent})\\s*(?:该|其|具体|实验的|the\\s+)?\\s*(?:{alias})",
        f"(?:{alias})\\s*(?:条件|信息|型号|名称|configuration|details)?\\s*[:：]?\\s*(?:(?:is|was|were|are|has been)\\s+)?(?:{absent})",
    )
    for clause in re.split("[,，;；。.!?\\n]|\\bbut\\b|但是|但", text, flags=re.I):
        if re.search(
            "并非|不是|并不|不能说|并未(?:说明|表示).*(?:未|没有)|\\bnot\\s+(?:true|that)\\b",
            clause,
            re.I,
        ):
            continue
        if any((re.search(pattern, clause, re.I) for pattern in patterns)):
            return True
    return False


_quantity_UNIT_LABEL = re.compile(f"(?<![\\w])({_quantity_UNIT})(?![\\w])", re.I)
_runtime_DECLARATION = re.compile(
    "(?m)^\\+[ \\t]*(?P<name>[A-Z][A-Z_0-9]*_(?P<unit>US|MS|S))[ \\t]*=[ \\t]*(?P<amount>\\d[\\d_]*(?:\\.\\d+)?)[ \\t]*(?:#[^\\r\\n]*)?(?=\\r?$)"
)
_claim_PAIR_VALUE = "(?:\\d{1,3}(?:,\\d{3})+|\\d+)(?:\\.\\d+)?"
_claim_DECLINE_PERCENT = re.compile(
    f"(?:下降|降低|减少|缩短|回落|降)(?:了)?\\s*(?:大约|约|近)?\\s*(?P<amount>{_claim_PAIR_VALUE})\\s*[%％]"
)
_claim_DEVICE = re.compile(
    f"(?:(?<![A-Za-z0-9_.-])|(?<=\\d[x-])){_quantity_ACCELERATOR_PREFIX}({_device_ARCHITECTURE_NAME.pattern}|{_quantity_ACCELERATOR_MODEL})(?:(?![A-Za-z0-9_-]|\\.[A-Za-z0-9_])|(?=[GNT]PUs?(?![A-Za-z0-9_]))|(?=-h(?:ours?|rs?)?\\b))",
    re.I,
)
_claim_DEVICE_PHRASE = re.compile(
    f"(?<![A-Za-z0-9_.-]){_quantity_NAMED_ACCELERATOR}(?![A-Za-z0-9_-])|(?<![A-Za-z0-9_.])(?P<count>[+-]?{_claim_PAIR_VALUE})[ \\t]*(?:(?P<hours>{_quantity_DEVICE_HOUR_UNIT})|{_quantity_DEVICE_COUNT_UNIT})(?![A-Za-z0-9_])",
    re.I,
)
_claim_DEVICE_COLUMN = f"{_quantity_NAMED_ACCELERATOR}[ \\t]*{_quantity_DEVICE_SUFFIX}"


class _claim_ReaderReviewProtocol(ValueError):
    """Stable diagnostic without model response text."""


def _claim_unanchored_fact_numbers(fact, excerpts):
    fact, excerpts = (_claim_display_quantity_text(fact), _claim_display_quantity_text(excerpts))
    missing = _exact_numbers(fact) - _exact_numbers(excerpts)
    missing_bytes = _claim_byte_quantities(fact) - _claim_byte_quantities(excerpts)
    if not missing:
        return missing_bytes
    declines = {
        number.value
        for number in _quantity_extract_numbers(excerpts)
        if number.unit == "%" and number.value < 0
    }
    for match in _claim_DECLINE_PERCENT.finditer(fact):
        amount = match["amount"]
        if Decimal(amount.replace(",", "")).copy_negate() in declines:
            missing.difference_update(_exact_numbers(amount))
    return missing or missing_bytes


def _claim_byte_quantities(text):
    """Retain byte dimensions as well as values after count-scale normalization."""
    result = set()
    for match in re.finditer(
        f"(?<![A-Za-z\\d_.])([+-]?{_claim_PAIR_VALUE})\\s*(?:(?P<prefix>[kKmMgGtT])(?P<binary>i)?B|B|bytes?|字节)(?![A-Za-z\\d_])",
        text,
    ):
        power = "kmgt".index(match["prefix"].lower()) + 1 if match["prefix"] else 0
        value = Decimal(match[1].replace(",", "")) * (1024 if match["binary"] else 1000) ** power
        result.update(("bytes:" + token for token in _exact_numbers(format(value, "f"))))
    return result


def _claim_display_quantity_text(text, *, devices=None):
    text = re.sub(
        "第\\s*[零〇一二两三四五六七八九十百\\d]+\\s*(?:章|节|步|项|条|段|次|轮|个|行)", "", text
    )
    digits = dict(zip("零〇一二两三四五六七八九", "001223456789", strict=True))

    def chinese(number):
        whole, point, fraction = number.partition("点")
        scale = 1
        if point and fraction and (fraction[-1] in "千万亿"):
            scale = {"千": 1000, "万": 10000, "亿": 100000000}[fraction[-1]]
            fraction = fraction[:-1]
        if point and (not fraction or any((char not in digits for char in fraction))):
            return None
        last_unit = max(
            (index for index, char in enumerate(whole) if char in "十百千万亿"), default=-1
        )
        if (
            last_unit >= 0
            and whole[last_unit] != "十"
            and whole[last_unit + 1 :]
            and ("零" not in whole[last_unit + 1 :])
            and ("〇" not in whole[last_unit + 1 :])
        ):
            return None
        if all((char in digits for char in whole)):
            value = "".join((digits[char] for char in whole))
        else:
            total = section = current = 0
            for char in whole:
                if char in digits:
                    current = int(digits[char])
                elif char in "十百千":
                    section += (current or 1) * {"十": 10, "百": 100, "千": 1000}[char]
                    current = 0
                else:
                    group_scale = {"万": 10000, "亿": 100000000}[char]
                    section += current
                    total = (
                        (total + section) * group_scale
                        if char == "亿"
                        else total + section * group_scale
                    )
                    section = current = 0
            value = str(total + section + current)
        value += "." + "".join((digits[char] for char in fraction)) if point else ""
        return format(Decimal(value) * scale, "f")

    def quantity(match):
        number, unit = (match["number"], match["unit"])
        suffix = text[match.end() :]
        if number in {"千", "万", "亿"} and re.search(
            "\\d[\\d,.eE+-]*\\s*$", text[: match.start()]
        ):
            return match[0]
        if (
            unit in {"个", "次", "台"}
            and number == "一"
            or (unit == "次" and re.match("提交|启动|(?:时间|空间|计算)?复杂度", suffix))
            or (unit == "个" and suffix.startswith("批次"))
        ):
            return match[0]
        value = chinese(number)
        if value is None:
            return match[0]
        if unit == "成":
            value, unit = (format(Decimal(value) * 10, "f"), "%")
        if re.fullmatch(_quantity_DEVICE_COUNT_UNIT, unit, re.I):
            unit = " " + unit
        return ("-" if match["sign"] else "") + value + unit

    text = re.sub(
        "百分之([零〇一二两三四五六七八九十百千万亿点]+)",
        lambda match: chinese(match[1]) + "%" if chinese(match[1]) is not None else match[0],
        text,
    )
    text = re.sub(
        "([一二两三四五六七八九十])成([零〇一二两三四五六七八九])",
        lambda match: format(Decimal(chinese(match[1])) * 10 + Decimal(chinese(match[2])), "f")
        + "%",
        text,
    )

    def duration(match):
        def seconds(value):
            return value if value.isdigit() else chinese(value)

        minutes = seconds(match["minutes"])
        remainder = seconds(match["seconds"]) if match["seconds"] else "30"
        if minutes is None or remainder is None:
            return match[0]
        return f"{int(minutes) * 60 + int(remainder)}秒"

    clock_part = "(?:\\d+|[零〇一二两三四五六七八九十百千万亿]+)"
    text = re.sub(
        f"(?<![数几上第.\\d])(?P<minutes>{clock_part})\\s*分(?:钟)?\\s*(?:(?P<seconds>{clock_part})\\s*秒钟?|半钟?)",
        duration,
        text,
    )
    text = re.sub(
        f"(?<![数几上负零〇一二两三四五六七八九十百千万亿点])(?P<sign>负?)(?P<number>[零〇一二两三四五六七八九十百千万亿点]+)\\s*(?P<unit>{_quantity_DEVICE_HOUR_UNIT}|{_quantity_DEVICE_COUNT_UNIT}|[毫微纳]?秒钟?|分钟|小时|钟头|倍|成|[%％]|台|个|次|词元|令牌|请求|[千兆吉太]字节)",
        quantity,
        text,
        flags=re.I,
    )
    text = re.sub("(?<=[A-Za-z0-9_])(?<!\\de)(?<!\\dE)-(?=\\d)", " ", text)
    text = re.sub("\\bboth\\b", "two", text, flags=re.I)
    text = re.sub(f"\\bsingle[ -]+(?={_quantity_DEVICE_COUNT_UNIT}\\b)", "1 ", text, flags=re.I)
    text = re.sub(
        f"(\\d|\\b(?:{'|'.join(_quantity_CARDINALS)}))-(?={_quantity_DEVICE_COUNT_UNIT}\\b)",
        "\\1 ",
        text,
        flags=re.I,
    )
    text = re.sub("(?<=\\d)\\s*(?:个?百分点|percent(?:age\\s+points?)?\\b)", "%", text, flags=re.I)
    text = re.sub(
        f"\\b({'|'.join(_quantity_CARDINALS)})\\b(?=\\s+(?:{_quantity_DEVICE_COUNT_UNIT}|(?:milli|micro|nano)?seconds?|minutes?|hours?)\\b)",
        lambda match: str(_quantity_CARDINALS[match[1].lower()]),
        text,
        flags=re.I,
    )

    def device_count(match):
        if match["count"] is None:
            return match[0] if devices is not None else " "
        if devices is not None:
            model = re.search(_quantity_ACCELERATOR_MODEL, match[0], re.I)
            model = _claim_device_key(model[0]) if model else None
            unit = "device_hours" if match["hours"] else "device_count"
            devices.add((Decimal(match["count"].replace(",", "")), unit, model))
        return match["count"] + (" 卡时 " if match["hours"] else " 卡 ")

    text = re.sub(
        f"(?im)^[ \\t]*({_claim_DEVICE_COLUMN})[ \\t]*[:=][ \\t]*(\\d+)[ \\t]*\\r?$",
        "\\2 \\1",
        text,
    )
    text = _claim_DEVICE_PHRASE.sub(device_count, text)
    if devices is not None:
        return text
    scales = {
        "千": 1000,
        "万": 10000,
        "亿": 100000000,
        "k": 1000,
        "K": 1000,
        "M": 1000000,
        "B": 1000000000,
    }

    def scaled(match):
        if match[2] == "B":
            suffix = text[match.end() :]
            byte_rate = re.match("\\s*(?:/|per\\b|bytes?\\b|字节)", suffix)
            separated = bool(text[match.end(1) : match.start(2)])
            explicit_count = re.match(
                "\\s*(?:tokens?|parameters?|params?|samples?)\\b", suffix, re.I
            )
            money = re.search("[$€£￥]\\s*$", text[: match.start(1)])
            if byte_rate or (separated and (not explicit_count) and (not money)):
                return match[0]
        return format(Decimal(match[1].replace(",", "")) * scales[match[2]], "f")

    text = re.sub(
        f"(?<![A-Za-z\\d_.])([+-]?{_claim_PAIR_VALUE})\\s*([万亿])(?![A-Za-z\\d_.千万亿一能岁象众物事般幸])",
        scaled,
        text,
    )
    return re.sub(
        f"(?<![A-Za-z\\d_.])([+-]?{_claim_PAIR_VALUE})\\s*([千kKMB])(?![A-Za-z\\d_]|\\.[A-Za-z\\d_])",
        scaled,
        text,
    )


def _claim_display_quantity_matches(number, raw, *, decline=False, approximate=False):
    """Compare units and precision before rejecting any competing source quantity."""
    value = raw.value
    source_quantum = Decimal(10) ** (-raw.decimal_places)
    target_quantum = Decimal(10) ** (-number.decimal_places)
    if number.unit:
        dimension, base = _quantity_canonical(raw)
        target_dimension, _ = _quantity_canonical(number)
        if dimension != target_dimension:
            return False
        scale = _quantity_canonical(replace(number, value=Decimal(1)))[1]
        value = base / scale
        source_quantum *= _quantity_canonical(replace(raw, value=Decimal(1)))[1] / scale
    if decline and number.value > 0 and (number.unit != "x"):
        value = abs(value)
    return value == number.value or (
        source_quantum < target_quantum
        and (number.decimal_places > 0 or approximate)
        and _quantity_rounded(value, number)
    )


def _claim_display_source_numbers(excerpts):
    """Read units declared next to a value, including runtime and log labels."""
    excerpts = re.sub(
        f"(?m)\\((?P<unit>{_quantity_UNIT})\\):[ \\t]*(?P<amount>[+-]?{_claim_PAIR_VALUE})[ \\t]*\\r?$",
        "\\g<amount> \\g<unit>",
        excerpts,
        flags=re.I,
    )
    excerpts = _runtime_DECLARATION.sub(
        lambda m: m["amount"].replace("_", "") + " " + m["unit"]
        if m["name"].endswith((f"_POLL_INTERVAL_{m['unit']}", f"_TIMEOUT_{m['unit']}"))
        else m[0],
        excerpts,
    )
    parallel_counts = set()
    for server in re.finditer(
        "(?m)^[ \\t]*vllm[ \\t]+serve[ \\t]+[^\\r\\n]*?--tensor-parallel-size(?:[ \\t]+|=)(\\d+)(?=[ \\t]*(?:--|\\r?$))",
        excerpts,
    ):
        if re.search(f"\\bTP[ \\t]*[:=][ \\t]*{server[1]}\\b", excerpts, re.I):
            parallel_counts.add(server.start(1))
    return [
        replace(n, unit="device_count") if n.start in parallel_counts and (not n.unit) else n
        for n in _quantity_extract_numbers(excerpts)
    ]


_claim_RATIO_CLAUSE = re.compile(
    "[。；;，!！?？\\n]|\\.(?!\\d)|,(?!\\d)|\\b(?:while|whereas|but|and)\\b|(?=\\bwith(?:out)?\\b)|而|但|同时",
    re.I,
)
_claim_RATIO_RANGE = re.compile(
    f"(?<![\\d.])([+]?{_claim_PAIR_VALUE})\\s*[x×倍]?\\s*(?:[-–—~至到]|to)\\s*([+]?{_claim_PAIR_VALUE})\\s*[x×倍]",
    re.I,
)
_claim_RATIO_NEGATED = re.compile(
    "\\b(?:not|no|never|without|cannot|fail(?:s|ed)?\\s+to)\\b|n['’]t\\b|未|没有|并非|不是|不曾|无法|不能",
    re.I,
)


@dataclass(frozen=True)
class _claim_RatioContext:
    metric: str | None
    direction: int
    negated: bool
    qualified: bool
    interval: tuple[Decimal, Decimal] | None


def _claim_ratio_context(text, number, exact):
    parts = _claim_RATIO_CLAUSE.split(text[: number.start])
    before = parts[-1]
    after = _claim_RATIO_CLAUSE.split(text[number.end :], maxsplit=1)[0]
    clause = before + number.raw + after
    profile = _EvidenceProfile()
    before = re.sub("(?:时延|延迟)目标下", "", before)
    metric = _quantity_metric(before, profile) or _quantity_metric(after, profile)
    if (
        not metric
        and len(parts) > 1
        and re.match("with(?:out)?\\b", before, re.I)
        and _quantity_direction(before, None)
        and (not _quantity_direction(parts[-2], None))
        and (not any((n.unit == "x" for n in _quantity_extract_numbers(parts[-2]))))
    ):
        metric = _quantity_metric(parts[-2], profile)
    if re.search("首(?:字|词元| token )(?:延迟|时延|等待)", clause):
        metric = "ttft"
    elif re.search("每(?:个)?输出词元耗时", clause):
        metric = "tpot"
    direction = _quantity_direction(clause, metric)
    if re.search(
        "\\b(?:fell|fall\\w*|declin\\w*|slow\\w*|degrad\\w*|shrank|shrink\\w*|smaller|(?:went|goes?|going)\\s+down|as\\s+low\\s+as)\\b|回落|变慢|下跌|低于",
        clause,
        re.I,
    ):
        direction = -1
    elif not direction and re.search(
        "\\b(?:grew|rose|sped up|larger|more|greater|as high as)\\b|增长|变快|增至", clause, re.I
    ):
        direction = 1
    interval = None
    for match in _claim_RATIO_RANGE.finditer(clause):
        if match.start() <= len(before) < match.end():
            interval = (Decimal(match[1].replace(",", "")), Decimal(match[2].replace(",", "")))
            break
    qualified = not exact[number.start : number.end].strip() or bool(
        re.search("(?:约|近|最多|至少|不到|超过)\\s*$", before)
    )
    return _claim_RatioContext(
        metric, direction, bool(_claim_RATIO_NEGATED.search(clause)), qualified, interval
    )


def _claim_ratio_supported(number, text, source, *, approximate):
    wanted = _claim_ratio_context(
        text, number, _exact_without_inexact_multipliers(text, numeric=True)
    )
    literals = [raw for raw in _quantity_extract_numbers(source) if raw.unit == "x"]
    if not literals:
        return (
            not wanted.negated
            and (not wanted.interval)
            and _quantity_number_supported(number, text, [source], _EvidenceProfile())
        )
    exact = _exact_without_inexact_multipliers(source, numeric=True)
    contexts = [(raw, _claim_ratio_context(source, raw, exact)) for raw in literals]
    if (
        wanted.metric
        and (not wanted.negated)
        and (not wanted.interval)
        and all((ctx.metric != wanted.metric for _, ctx in contexts))
        and any(
            (
                pair.metric == wanted.metric
                and _quantity_pair_supports(number, wanted.metric, wanted.direction, pair)
                for pair in _quantity_pairs(source, _EvidenceProfile())
            )
        )
    ):
        return True
    parallel = (
        len(contexts) > 1
        and all((ctx.metric is None for _, ctx in contexts))
        and (
            [raw.value for raw in literals]
            == [n.value for n in _quantity_extract_numbers(text) if n.unit == "x"]
        )
    )
    supported = False
    for raw, observed in contexts:
        if wanted.metric and wanted.metric != observed.metric and (not parallel):
            continue
        if wanted.interval != observed.interval or not _claim_display_quantity_matches(
            number, raw, approximate=approximate
        ):
            continue
        if observed.negated != wanted.negated:
            return False
        if observed.qualified and (not wanted.qualified) and (not wanted.interval):
            continue
        if observed.direction and wanted.direction and (observed.direction != wanted.direction):
            return False
        if observed.direction < 0 and (not wanted.direction) and wanted.metric:
            return False
        supported = True
    return supported


def _claim_device_key(model):
    model = re.sub("[ \\t-]", "", model)
    return "device:" + _device_accelerator_singular(model).casefold()


def _claim_device_keys(text):
    return {_claim_device_key(match[1]) for match in _claim_DEVICE.finditer(text)}


def _claim_devices_anchored(text, excerpts):
    named = _claim_device_keys(text)
    if not named:
        return True
    if not named <= _claim_device_keys(excerpts):
        return False
    required, available = (set(), set())
    remaining = _claim_display_quantity_text(text, devices=required)
    if re.search(
        f"[\\d零〇一二两三四五六七八九十百千万亿]\\s*[张块颗]\\s*(?!{_quantity_DEVICE_SUFFIX})(?:[A-Za-z]+|[\\u4e00-\\u9fff]{{1,4}})?[ \\t]*{_quantity_NAMED_ACCELERATOR}(?![A-Za-z0-9_])",
        remaining,
        re.I,
    ):
        return False
    bound = {reading for reading in required if reading[2] is not None}
    if not bound:
        return True
    _claim_display_quantity_text(excerpts, devices=available)
    if not bound <= available and "|" in excerpts:
        for row in _quantity_table_cells(excerpts, _EvidenceProfile()):
            for heading, cell, _ in row:
                if cell.unit == "device_count" and re.fullmatch(
                    _claim_DEVICE_COLUMN, heading, re.I
                ):
                    for model in _claim_device_keys(heading):
                        available.add((cell.value, cell.unit, model))
    return bound <= available


def _claim_display_numbers_anchored(text, excerpts):
    if not _claim_devices_anchored(text, excerpts):
        return False
    text = _claim_display_quantity_text(_exact_normalized_ratios(text))
    excerpts = _claim_display_quantity_text(_exact_normalized_ratios(excerpts))
    if _claim_byte_quantities(text) - _claim_byte_quantities(excerpts):
        return False
    readings = _quantity_extract_numbers(text)
    reported = _claim_display_source_numbers(excerpts)
    required = set().union(*(_exact_numbers(n.raw) for n in readings))
    required.update(
        (
            number
            for match in re.finditer(
                "(?<![第负零〇一二两三四五六七八九十百千万亿点])[数几上]?[负零〇一二两三四五六七八九十百千万亿点]+\\s*(?:秒|倍|[%％]|台|卡|个|次)",
                text,
            )
            if not (
                match[0].endswith("次")
                and re.match("提交|启动", text[match.end() :])
                or (
                    match[0] in {"两个", "二个"}
                    and text[match.end() :].startswith("批次")
                    and (
                        len(
                            {
                                n.raw
                                for n in readings
                                if _exact_numbers(n.raw) <= _exact_numbers(excerpts)
                            }
                        )
                        >= 2
                    )
                )
            )
            for number in _exact_numbers(match[0])
        )
    )
    missing = _claim_unanchored_fact_numbers(text, excerpts) & required
    for number in readings:
        dimension = _quantity_canonical(number)[0]
        measured = dimension in {"time", "device_count", "device_hours", "%", "x"}
        check_unit = measured or (
            number.unit and any((raw.value == number.value for raw in reported))
        )
        tokens = _exact_numbers(number.raw) & missing if missing else set()
        if not check_unit and (not tokens):
            continue
        clause = re.split("[。；;\\n]", text[: number.start])[-1]
        decline = bool(re.search("下降|降低|减少|缩短|回落|降|少|差", clause))
        approximate = bool(re.search("(?:约|大约|近)\\s*$", clause))
        if dimension == "x":
            if not _claim_ratio_supported(number, text, excerpts, approximate=approximate):
                return False
            missing.difference_update(tokens)
        elif any(
            (
                _claim_display_quantity_matches(
                    number, raw, decline=decline, approximate=approximate
                )
                for raw in reported
            )
        ) or (
            measured and _quantity_number_supported(number, text, [excerpts], _EvidenceProfile())
        ):
            missing.difference_update(tokens)
        elif check_unit:
            return False
    if re.search("[数几上]百\\s*秒", text) and any(
        (n.unit == "s" and 100 <= n.value < 1000 for n in reported)
    ):
        missing.discard("approx:hundreds")
    return not missing


def _claim_validate_display_evidence(text, citations, sources):
    """Check quantities/devices against only the exactly cited source archives.

    A passage can inherit its device or another sentence's result from the
    same archive. Uncited archives never supply missing numbers or devices.
    """
    if not citations or not all((_claim_source_anchor_is_valid(ref, sources) for ref in citations)):
        raise _claim_ReaderReviewProtocol("evidence_gap")
    excerpts = "\n".join(
        (sources[sid] for sid in dict.fromkeys((r["source_id"] for r in citations)))
    )
    if not _claim_devices_anchored(text, excerpts):
        raise _claim_ReaderReviewProtocol("fact_conflict")
    if not _claim_display_numbers_anchored(text, excerpts):
        raise _claim_ReaderReviewProtocol("number_mismatch")


def _claim_source_anchor_is_valid(citation, sources):
    if not isinstance(citation, dict) or not isinstance(citation.get("source_id"), str):
        return False
    text = sources.get(citation["source_id"], "")
    start, end = (citation.get("start"), citation.get("end"))
    return (
        type(start) is int
        and type(end) is int
        and (0 <= start < end <= len(text))
        and (text[start:end] == citation.get("quote"))
    )


# END NATIVE EVIDENCE MIRROR


def _paper_relation_verdict(key, check, fields):
    if check.get("verdict") == "supported":
        return True
    if key != "sequence" or check.get("verdict") != "not_applicable":
        return False
    reason = check.get("reason")
    if not isinstance(reason, str):
        return False
    conclusion = _FINAL_VERDICT.search(reason)
    return (
        conclusion is not None
        and conclusion[1].lower() == "not_applicable"
        and _NO_SEQUENCE_REVIEW.search(reason) is not None
        and not any(_SEQUENCE_CLAIM.search(text) for text in fields.values())
    )


def _validate_paper_delivery(identity, published, delivery, record, sources):
    content, final = published["content"], delivery.get("final", {})
    metadata = record["metadata"]
    versioned_id = metadata["identifier"] + metadata["version"]
    _require(
        published.get("work_id") == "paper:" + versioned_id
        and content.get("chapter") == "papers"
        and content.get("reader_checked") is True
        and set(final) == PAPER_FIELDS
        and all(
            isinstance(value, str) and value.strip() and content.get(key) == value
            for key, value in final.items()
        ),
        "Published paper fields differ from the verified native reader: " + identity,
    )
    links = content.get("source_links", [])
    _require(
        bool(links)
        and all(_paper_link(link["url"], versioned_id) for link in links)
        and any(_paper_link(link["url"], versioned_id, ("abs",)) for link in links),
        "Published paper source link points to a different paper or version: " + identity,
    )
    receipt = delivery.get("receipt", {})
    source_sha, fields_sha = _reader_hash(sources), _reader_hash(final)
    _require(
        receipt.get("status") == "verified"
        and receipt.get("source_sha256") == source_sha
        and receipt.get("fields_sha256") == fields_sha,
        "Paper reader receipt is pending or uses different sources or text: " + identity,
    )
    checks, facts = receipt.get("fields", {}), receipt.get("key_facts", [])
    _require(
        set(checks) == PAPER_FIELDS
        and all(
            check.get("ok") is True and _paper_citations(check.get("citations"), sources)
            for check in checks.values()
        )
        and any(fact.get("kind") == "result" for fact in facts)
        and all(
            fact.get("present") is True and _paper_citations(fact.get("citations"), sources)
            for fact in facts
        ),
        "Paper reader receipt lacks original-source citations: " + identity,
    )
    relation = receipt.get("paper_relations", {})
    checks = relation.get("checks", {})
    _require(
        relation.get("policy") == "paper-relations/1"
        and relation.get("status") == "verified"
        and relation.get("source_sha256") == source_sha
        and relation.get("fields_sha256") == fields_sha
        and set(checks) == set(PAPER_RELATIONS)
        and all(
            _paper_relation_verdict(key, check, final)
            and check["display_quote"] == final[PAPER_RELATIONS[key]]
            and _paper_citations(check["citations"], sources)
            and check["source_quote"].strip()
            and any(check["source_quote"] in ref["quote"] for ref in check["citations"])
            for key, check in checks.items()
        ),
        "Paper relationship receipt lacks verified sequence, attribution or comparison: "
        + identity,
    )


# Stdlib mirror of publication.py's closed diagnostic/alert contract. Cross-module
# tests pin the whitelist, field mapping, history digest and alert occurrences.
_KNOWN_UPSTREAM_DIAGNOSTICS = set(
    """
format reader_review_wire_shape reader_review_protocol reader_review_rate_limited
reader_review_model_unavailable reader_fields_or_sources_missing binding unanchored_repair
no_progress oscillation source_bound_reader_rework reader_review_disjoint_display_spans
reader_review_unknown_display_span reader_review_unknown_span reader_review_source_mismatch
reader_required_facts_mismatch reader_native_validation_failed reader_review_headline_actions
reader_review_headline_method_refs reader_review_headline_overlapping_refs
reader_review_prior_claims_missing_or_extra reader_review_prior_claim_unanchored_display
reader_review_prior_claim_unanchored_correction reader_citation_repair_scope
reader_evidence_plan_source_mismatch reader_evidence_plan_binding reader_citation_repair_shape
reader_evidence_plan_shape reader_review_fields reader_evidence_duplicate_fact reader_review_result
reader_review_unanchored_field reader_evidence_unanchored_number reader_evidence_unrepairable
reader_review_metric_fact reader_citation_repair_budget evidence_gap unsupported condition_missing
search_exhausted fact_conflict number_mismatch overclaim relevance_disputed runtime_budget node_error
budget max_rounds
""".split()
)
_PAPER_READER_VERSION = "reader-publication/1"
_ALERT_FIELDS = {
    "problem": {"problem"},
    "mechanism": {"optimization"},
    "performance": {"effects_and_limits"},
    "conditions": {"optimization", "effects_and_limits"},
    "limitations": {"effects_and_limits"},
    "format": PAPER_FIELDS,
}


def _paper_upstream_alerts(card):
    alerts = {}

    def add(identity, code, field="", claim=""):
        code = code.split(":", 1)[0].strip() if isinstance(code, str) else "unknown"
        alerts[identity] = {"code": code or "unknown", "field": field, "claim": claim}

    for index, review in enumerate(card.get("review_history", []), 1):
        prefix = f"review:{index}"
        if reason := review.get("escalate_reason"):
            add(prefix + ":stop", reason)
        for issue_index, issue in enumerate(review.get("issues", []), 1):
            if issue.get("severity") != "minor":
                add(
                    f"{prefix}:issue:{issue_index}",
                    issue.get("issue_type", "unknown"),
                    issue.get("field", ""),
                    issue.get("claim", ""),
                )
        for check_index, check in enumerate(review.get("claim_checks", []), 1):
            if check.get("verdict") == "unsupported":
                add(
                    f"{prefix}:claim:{check_index}",
                    "unsupported",
                    check.get("field", ""),
                    check.get("claim", ""),
                )
    if card.get("final_status") == "escalated" and not alerts:
        add("upstream:unexplained", "unknown")
    return alerts


def _paper_upstream_checks(receipt, fields, sources):
    """Reconstruct the native immutable check IDs from actual evidence/display spans."""

    def evidence(refs):
        return (
            isinstance(refs, list)
            and all(
                isinstance(ref, dict)
                and set(ref) == {"source_id", "quote", "start", "end"}
                and isinstance(ref.get("source_id"), str)
                and bool(ref["source_id"].strip())
                and isinstance(ref.get("quote"), str)
                and bool(ref["quote"].strip())
                for ref in refs
            )
            and _paper_citations(refs, sources)
        )

    def supported(text, refs):
        try:
            _claim_validate_display_evidence(text, refs, sources)
        except _claim_ReaderReviewProtocol:
            return False
        return True

    checks = {}
    for field, row in receipt["fields"].items():
        _require(
            row.get("ok") is True
            and not row.get("diagnostic_code")
            and evidence(row.get("citations"))
            and supported(fields[field], row["citations"]),
            "Upstream resolution references an unsupported field",
        )
        checks["field:" + field] = {field}
    order = {
        field: index
        for index, field in enumerate(("title_zh", "problem", "optimization", "effects_and_limits"))
    }
    for index, row in enumerate(receipt["key_facts"], 1):
        _require(
            row.get("present") is True
            and isinstance(row.get("fact"), str)
            and bool(row["fact"].strip())
            and row.get("kind") in {"result", "boundary"}
            and evidence(row.get("citations"))
            and supported(row["fact"], row["citations"]),
            "Upstream resolution references an unsupported fact",
        )
        anchors = row.get("display_anchors")
        if anchors is None:
            field, quote = row.get("display_field"), row.get("display_quote")
            text = fields.get(field, "")
            start = text.find(quote) if isinstance(quote, str) and quote.strip() else -1
            anchors = [
                {
                    "field": field,
                    "quote": quote,
                    "start": start,
                    "end": start + len(quote) if isinstance(quote, str) else -1,
                }
            ]
        _require(bool(anchors), "Upstream fact has no display anchor")
        seen, source_ids = [], set()
        for anchor in anchors:
            field, quote = anchor.get("field"), anchor.get("quote")
            start, end = anchor.get("start"), anchor.get("end")
            text = fields.get(field, "")
            _require(
                field in PAPER_FIELDS
                and isinstance(quote, str)
                and bool(quote.strip())
                and type(start) is int
                and type(end) is int
                and 0 <= start < end <= len(text)
                and text[start:end] == quote
                and (row["kind"] != "result" or field == "effects_and_limits"),
                "Upstream fact has an invalid display quote or offset",
            )
            position = (order[field], start, end)
            _require(
                not seen
                or (position > seen[-1] and (position[0] != seen[-1][0] or start >= seen[-1][2])),
                "Upstream fact has duplicate or overlapping display anchors",
            )
            seen.append(position)
            if "display_anchors" in row:
                _require(
                    set(anchor) == {"field", "quote", "start", "end", "citations"}
                    and evidence(anchor.get("citations")),
                    "Upstream display anchor has invalid source evidence",
                )
                source_ids.update(ref["source_id"] for ref in anchor["citations"])
            _require(
                supported(quote, anchor.get("citations", row["citations"])),
                "Upstream resolution references an unsupported fact display",
            )
        if "display_anchors" in row:

            def refs(rows):
                return {(r["source_id"], r["start"], r["end"], r["quote"]) for r in rows}

            _require(
                len(source_ids) == 1
                and refs(row["citations"])
                == refs([ref for anchor in anchors for ref in anchor["citations"]]),
                "Upstream display/source evidence differs",
            )
        checks[f"fact:{index}"] = {anchor["field"] for anchor in anchors}
    return checks


def _validate_paper_upstream(identity, card, delivery, sources, publication_decisions):
    """Independently recheck all history, binding hashes, native checks and resolutions."""
    try:
        _require(
            isinstance(publication_decisions, dict)
            and publication_decisions.get("schema_version") == "publication-decision/1",
            "Paper publication decisions are missing or invalid",
        )
        rows = [
            row
            for key in ("ready_items", "expert_required_items", "retryable_items", "blocked_items")
            for row in publication_decisions.get(key, [])
        ]
        ids = [row["item_id"] for row in rows]
        _require(len(ids) == len(set(ids)), "Duplicate paper publication decision")
        decisions = {row["item_id"]: row for row in rows}
        decision = decisions.get(identity, {})
        _require(
            decision.get("status") == "ready"
            and decision.get("reasons") == []
            and decision.get("unresolved_alert_ids") == []
            and decision in publication_decisions.get("ready_items", []),
            "Paper publication decision is not ready: " + identity,
        )
        receipt, fields = delivery["receipt"], delivery["final"]
        digest = _sha(json.dumps(card, ensure_ascii=False, sort_keys=True).encode())
        _require(
            receipt.get("validator_version") == _PAPER_READER_VERSION
            and receipt.get("upstream_history_hash") == digest,
            "Paper upstream history or validator differs: " + identity,
        )
        alerts = _paper_upstream_alerts(card)
        checks = _paper_upstream_checks(receipt, fields, sources)
        resolutions = receipt.get("upstream_resolutions", [])
        _require(
            len(resolutions) == len(alerts)
            and {row["alert_id"] for row in resolutions} == set(alerts),
            "Paper upstream alert resolution coverage differs: " + identity,
        )
        for row in resolutions:
            alert = alerts[row["alert_id"]]
            linked = row.get("claim_check_ids", [])
            required = _ALERT_FIELDS.get(alert["field"], PAPER_FIELDS)
            _require(
                set(row) <= {"alert_id", "status", "basis", "claim_check_ids", "reason"}
                and row.get("status") == "resolved_by_reader_evidence"
                and row.get("basis", "reader_evidence") in {"reader_evidence", "not_in_display"}
                and isinstance(row.get("reason"), str)
                and bool(row["reason"].strip())
                and alert["code"] in _KNOWN_UPSTREAM_DIAGNOSTICS
                and isinstance(linked, list)
                and bool(linked)
                and len(linked) == len(set(linked))
                and set(linked) <= checks.keys()
                and required <= set().union(*(checks[key] for key in linked)),
                "Paper upstream alert remains unresolved: " + row["alert_id"],
            )
            if row.get("basis") == "not_in_display":
                _require(
                    bool(alert["claim"].strip())
                    and all(alert["claim"] not in text for text in fields.values()),
                    "Paper upstream claim remains in display: " + row["alert_id"],
                )
    except (KeyError, TypeError, AttributeError) as error:
        raise CoverageError("Invalid paper upstream resolution: " + identity) from error


def _paper_coverage(
    collection,
    report,
    cards,
    deliveries,
    manifest,
    publication_selection=None,
    publication_decisions=None,
    analysis_failed_ids=(),
    drafts=None,
    *,
    allow_internal=False,
    unscreened_failed_ids=(),
):
    request, records = collection["request"], {}
    window = request["window"]
    start, end = _time(window["start"]), _time(window["end_exclusive"])
    requested = [row for row in request["sources"] if row.get("source_type") == "arxiv"]
    _require(len(requested) == 1, "arXiv collection must have one requested source")
    basis = requested[0].get("date_basis", "first_submission")
    _require(basis in {"first_submission", "announcement"}, "Unknown arXiv date basis")
    abstract_locators = {}
    for record in collection["records"]:
        if record.get("source_type") != "arxiv":
            continue
        metadata = record["metadata"]
        arxiv_id, version = metadata.get("identifier", ""), metadata.get("version") or ""
        record_id, identity = f"arxiv:{arxiv_id}", f"arxiv:{arxiv_id}@{version}"
        _require(
            re.fullmatch(r"(?:\d{4}\.\d{4,5}|[A-Za-z.-]+/\d{7})", arxiv_id)
            and re.fullmatch(r"v[1-9]\d*", version)
            and record["record_id"] == record_id
            and metadata.get("kind") == "arxiv_paper"
            and record.get("content_temporality") == "versioned_record"
            and identity not in records,
            "Paper collection has a duplicate, invalid date, identity or version: " + identity,
        )
        if basis == "announcement":
            abstract_locators[identity] = _announcement_abstract_locator(
                collection, record, requested[0], start
            )
        else:
            _require(
                _paper_link(metadata.get("atom_id"), arxiv_id + version, ("abs",))
                and start <= _time(metadata.get("published")) < end,
                "Paper collection has an invalid submission date or Atom identity: " + identity,
            )
        records[identity] = record
    outcome = [
        row for row in collection.get("source_outcomes", []) if row.get("source_type") == "arxiv"
    ]
    _require(
        len(requested) == len(outcome) == 1
        and outcome[0].get("status") == "complete"
        and outcome[0].get("planned_scopes") == outcome[0].get("completed_scopes")
        and outcome[0].get("useful_records") == len(records),
        "arXiv collection is incomplete",
    )
    _require(
        not manifest.get("pending_papers")
        or reviewable_draft(manifest, allow_internal=allow_internal),
        "Pending paper remains in the native report",
    )
    native = {}
    for card in cards:
        event = card.get("event", {})
        identity = event.get("subject_id", "")
        if not identity.startswith("arxiv:"):
            continue
        _require(
            identity in records and identity not in native,
            "Unknown or duplicate native paper: " + identity,
        )
        record = records[identity]
        metadata = record["metadata"]
        _require(
            event.get("subject_type") == "arxiv_paper"
            and event.get("provenance") == "arxiv"
            and event.get("arxiv_id") == metadata["identifier"]
            and event.get("version") == metadata["version"]
            and event.get("title") == record["title"]
            and _paper_link(event["url"], metadata["identifier"] + metadata["version"], ("abs",)),
            "Native paper card identity or version differs from collection: " + identity,
        )
        native[identity] = card
    selected_for_publication = None
    if publication_selection is None:
        _require(
            set(native) | set(unscreened_failed_ids) == set(records)
            and not set(native) & set(unscreened_failed_ids),
            "Collected paper has no native decision or proven unscreened analysis failure",
        )
    else:
        _require(
            set(publication_selection["archive_paper_ids"]) == set(records),
            "Paper publication selection does not cover the complete archive",
        )
        selected_for_publication = set(publication_selection["selected_card_ids"])
        if publication_selection["mode"] == "recovery":
            _require(set(native) == set(records), "Recovery must retain every original paper Card")
        else:
            _require(
                set(native) | set(analysis_failed_ids) == selected_for_publication,
                "Screened native papers differ from the retained selection",
            )
        _require(
            selected_for_publication <= set(native) | set(analysis_failed_ids),
            "Selected paper has no native decision",
        )
    included, excluded = set(), set()
    relevance_excluded = set()
    screen_pending = (
        set(publication_selection["pending_card_ids"])
        if publication_selection
        else set(unscreened_failed_ids)
    )
    _require(
        all(
            _pending_review(manifest, identity, allow_internal=allow_internal)
            for identity in screen_pending
        ),
        "Pending paper screen lacks review checklist entries",
    )
    publication_excluded = set(records) - set(native) - screen_pending
    pending = set(screen_pending) | set(analysis_failed_ids)
    _require(
        set(analysis_failed_ids) <= set(records) and not set(analysis_failed_ids) & set(native),
        "Invalid failed analysis identity",
    )
    _require(
        all(
            _pending_review(manifest, identity, allow_internal=allow_internal)
            for identity in analysis_failed_ids
        ),
        "Failed paper analysis lacks a review checklist entry",
    )
    publication_excluded -= set(analysis_failed_ids)
    for identity, card in native.items():
        if identity in screen_pending:
            _require(identity not in report, "Pending screen paper was published")
            continue
        if selected_for_publication is not None and identity not in selected_for_publication:
            excluded.add(identity)
            publication_excluded.add(identity)
            continue
        if identity in report:
            _require(
                not any(
                    reader_content_issue(report[identity]["content"].get(field))
                    for field in PAPER_FIELDS
                ),
                "Paper reader text contains raw implementation diagnostics: " + identity,
            )
        if identity in report and _pending_review(
            manifest, identity, allow_internal=allow_internal
        ):
            _paper_sources(
                card, records[identity], abstract_locator=abstract_locators.get(identity)
            )
            _require(
                not confirmed_fact_conflict(deliveries.get(identity, {})),
                "Known paper fact conflict cannot count as written: " + identity,
            )
            fields = ("title_zh", "problem", "optimization", "effects_and_limits")
            displayed = report[identity]
            final = deliveries.get(identity, {}).get("final", {})
            if not all(final.get(key) for key in fields):
                final = (drafts or {}).get(identity, {}).get("fields", {})
            _require(
                displayed.get("needs_review") is True
                and all(
                    displayed["content"].get(key) == final.get(key) and final.get(key)
                    for key in fields
                ),
                "Pending paper draft changed or lost its review marker: " + identity,
            )
            pending.add(identity)
            continue
        if (
            identity not in report
            and (selected_for_publication is None or identity in selected_for_publication)
            and _pending_review(manifest, identity, allow_internal=allow_internal)
        ):
            pending.add(identity)
            continue
        analysis = card.get("analysis", {})
        relevant = analysis.get("relevant")
        resolved_reader = (
            card.get("final_status") == card.get("review_status") == "escalated"
            and relevant is True
            and (selected_for_publication is None or identity in selected_for_publication)
            and manifest.get("handoff_mode") in {"source_bound_reader", "paper_source_bound_reader"}
        )
        _require(
            (
                resolved_reader
                or (
                    card.get("final_status") == "passed"
                    and card.get("review_status") == "auto_passed"
                )
            )
            and type(relevant) is bool,
            "Paper review is pending: " + identity,
        )
        sources = _paper_sources(
            card, records[identity], abstract_locator=abstract_locators.get(identity)
        )
        if not relevant:
            history = card.get("review_history", [])
            _require(
                bool(history)
                and history[-1].get("decision") == "pass"
                and bool(analysis.get("relevance_reason", "").strip()),
                "Paper exclusion has no verified relevance decision: " + identity,
            )
            excluded.add(identity)
            relevance_excluded.add(identity)
            continue
        if selected_for_publication is not None and identity not in selected_for_publication:
            excluded.add(identity)
            publication_excluded.add(identity)
            continue
        if identity not in report and _pending_review(
            manifest, identity, allow_internal=allow_internal
        ):
            pending.add(identity)
            continue
        classification = card.get("report_section") or {}
        _require(
            identity in report
            and identity in deliveries
            and classification.get("status") == "confirmed"
            and classification.get("section_id") == "papers",
            "Relevant paper is missing from the report or native reader delivery: " + identity,
        )
        _validate_paper_delivery(
            identity, report[identity], deliveries[identity], records[identity], sources
        )
        if resolved_reader:
            _validate_paper_upstream(
                identity, card, deliveries[identity], sources, publication_decisions
            )
        included.add(identity)
    excluded.update(publication_excluded)
    delivery_ids = {identity for identity in deliveries if identity.startswith("arxiv:")}
    _require(
        included <= set(report) <= included | pending
        and included <= delivery_ids <= included | pending,
        "Published and native paper identities differ",
    )
    result = {
        "paper_counts": {
            "total": len(records),
            "included": len(included),
            "excluded": len(excluded),
            "pending": len(pending),
        },
        "paper_ids": sorted(included),
        "paper_excluded_ids": sorted(excluded),
    }
    if publication_selection is not None:
        result["paper_publication_selection"] = {
            "mode": publication_selection["mode"],
            "eligible": len(publication_selection["eligible_card_ids"]),
            "selected": len(publication_selection["selected_card_ids"]),
            "published": len(included),
            "screen_excluded": len(publication_selection["excluded_card_ids"]),
            "publication_excluded": len(publication_excluded),
            "relevance_excluded": len(relevance_excluded),
            "pending": len(pending),
        }
        result["paper_publication_excluded_ids"] = sorted(publication_excluded)
        result["paper_relevance_excluded_ids"] = sorted(relevance_excluded)
    return result


def paper_selection_source_replay(generator_src):
    """Load original parser services only if a sealed snapshot needs replay."""
    source = Path(generator_src).resolve()

    def require_same_source():
        for name, module in tuple(sys.modules.items()):
            if name != "sage_vllm_daily" and not name.startswith("sage_vllm_daily."):
                continue
            filename = getattr(module, "__file__", None)
            locations = tuple(getattr(module, "__path__", ()))
            _require(filename or locations, "Unknown loaded paper selection module")
            _require(
                (filename is None or Path(filename).resolve().is_relative_to(source))
                and all(Path(path).resolve().is_relative_to(source) for path in locations),
                "Paper selection replay loaded a different generator source",
            )

    def replay(snapshot, candidate, documents):
        _require(source.is_dir(), "Paper selection replay source is missing")
        require_same_source()
        original_path = sys.path[:]
        original_bytecode = sys.dont_write_bytecode
        try:
            # Validation must not add __pycache__ files to a hash-bound release,
            # including when this gate is embedded by a caller without -B.
            sys.dont_write_bytecode = True
            sys.path.insert(0, str(source))
            from sage_vllm_daily.operators.search._paper_screen_sources import (
                make_source_snapshot_replay,
            )
            from sage_vllm_daily.orchestration.source_review import (
                _fulltext_title,
                read_source_supplement,
            )

            require_same_source()
            _require(
                all(
                    Path(function.__code__.co_filename).resolve().is_relative_to(source)
                    for function in (
                        make_source_snapshot_replay,
                        read_source_supplement,
                        _fulltext_title,
                    )
                ),
                "Paper selection replay service has a different source",
            )
            result = make_source_snapshot_replay(
                source_supplement_reader=read_source_supplement,
                title_normalizer=_fulltext_title,
            )(snapshot, candidate, documents)
            require_same_source()
            return result
        finally:
            sys.path[:] = original_path
            sys.dont_write_bytecode = original_bytecode

    return replay


def validate_coverage_files(
    report_dir, day_root, collection_dir, *, generator_src=None, allow_internal=False
):
    """Verify sealed full-run evidence before applying the pure identity gate."""
    report_dir, day_root, collection_dir = map(Path, (report_dir, day_root, collection_dir))
    _require(
        not (report_dir / "manifest.json").is_symlink()
        and not (collection_dir / "manifest.json").is_symlink(),
        "Manifest cannot be a symlink",
    )
    manifest_raw = (report_dir / "manifest.json").read_bytes()
    manifest = json.loads(manifest_raw)
    artifacts = manifest.get("artifacts", {})
    values = {
        name: json.loads(_read_verified(report_dir, name, artifacts))
        for name in ("report.json", "candidate-outcomes.json", "pr-inventory.json")
    }
    collection_manifest_raw = (collection_dir / "manifest.json").read_bytes()
    collection_manifest = json.loads(collection_manifest_raw)
    _require(collection_manifest.get("status") == "complete", "Collection manifest is incomplete")
    files = collection_manifest.get("files", {})
    blobs = {
        name: _read_verified(collection_dir, name, files)
        for name in (
            "collection.json",
            "candidate-ledger.json",
            "records.jsonl",
            "request.json",
            "failures.jsonl",
        )
    }
    collection = json.loads(blobs["collection.json"])
    _verify_announcement_raw_files(collection, collection_manifest, collection_dir)
    ledger = json.loads(blobs["candidate-ledger.json"])
    _require(
        json.loads(blobs["request.json"]) == collection["request"],
        "Collection request sidecar differs",
    )
    _require(
        [json.loads(line) for line in blobs["records.jsonl"].splitlines() if line.strip()]
        == collection["records"],
        "Collection records sidecar differs",
    )
    _require(not blobs["failures.jsonl"].strip(), "Collection failure ledger is nonempty")
    report, inventory = values["report.json"], values["pr-inventory.json"]
    _require(
        inventory.get("collection_manifest_sha256") == _sha(collection_manifest_raw)
        and inventory.get("day") == report.get("day")
        and inventory.get("collection_complete") is True,
        "Report inventory is not bound to this complete collection",
    )
    inventory_rows = {candidate_identity(row): row for row in inventory["candidates"]}
    _require(
        len(inventory_rows) == len(inventory["candidates"])
        and len(values["candidate-outcomes.json"]) == len(inventory_rows)
        and all(
            inventory_rows.get(candidate_identity(row["candidate"])) == row["candidate"]
            for row in values["candidate-outcomes.json"]
        ),
        "Outcomes differ from the sealed PR inventory",
    )
    local_day = datetime.fromisoformat(report["day"]).replace(tzinfo=timezone(timedelta(hours=8)))
    window = collection["request"]["window"]
    _require(
        window.get("timezone") == "Asia/Shanghai"
        and datetime.fromisoformat(window["start"].replace("Z", "+00:00")) == local_day
        and datetime.fromisoformat(window["end_exclusive"].replace("Z", "+00:00"))
        == local_day + timedelta(days=1),
        "Collection window differs from the report's closed Beijing day",
    )
    responses = {}
    raw_by_id = {row["response_id"]: row for row in collection["raw_responses"]}
    needed = set()
    excluded = {
        candidate_identity(row["candidate"])
        for row in values["candidate-outcomes.json"]
        if row["status"] == "excluded"
    }
    for source in collection["request"]["sources"]:
        for receipt in source.get("screening_receipts", []):
            if receipt["record_id"] not in excluded:
                continue
            evidence = (
                receipt.get("shortlist", {}).get("citations", [])
                if receipt.get("shortlist")
                else receipt.get("citations", [])
            )
            if (receipt.get("report_selection") or {}).get("evidence"):
                evidence = [*evidence, receipt["report_selection"]["evidence"]]
            needed.update(row.get("response_id") for row in evidence if isinstance(row, dict))
    for response_id in needed:
        _require(response_id in raw_by_id, "Exclusion references an unknown raw response")
        raw = raw_by_id[response_id]
        name = f"raw/sha256/{raw['body_sha256']}.json"
        blob = _read_verified(collection_dir, name, files)
        _require(_sha(blob) == raw["body_sha256"], "Raw response content digest mismatch")
        responses[response_id] = json.loads(blob)
    plan_path = day_root / "plan" / "high-value-shortlist.json"
    _require(not plan_path.is_symlink(), "Shortlist path is a symlink")
    plan_raw = plan_path.read_bytes()
    pr_ids, papers = [], {}
    for chapter in report["chapters"]:
        for group in chapter["groups"]:
            for entry in group["entries"]:
                card = entry["card"]
                identity = card["card_id"]
                if card.get("source_type") == "paper":
                    _require(
                        chapter.get("key") == "papers" and identity not in papers,
                        "Duplicate paper or paper outside the papers chapter: " + identity,
                    )
                    papers[identity] = card
                else:
                    pr_ids.append(identity)
    mixed = any(source.get("source_type") == "arxiv" for source in collection["request"]["sources"])
    _require(mixed or not papers, "Published arXiv entries have no native arXiv collection")
    paper_proof = {}
    publication_selection = None
    if mixed:
        paper_files = {
            name: _read_verified(report_dir, name, artifacts)
            for name in ("cards.jsonl", "reader-delivery.json")
        }
        cards = [
            json.loads(line) for line in paper_files["cards.jsonl"].splitlines() if line.strip()
        ]
        drafts = {}
        if "reader-entries.json" in artifacts:
            paper_files["reader-entries.json"] = _read_verified(
                report_dir, "reader-entries.json", artifacts
            )
            drafts = json.loads(paper_files["reader-entries.json"])
        publication_selection = None
        analysis_failed_ids = set()
        unscreened_failed_ids = set()
        selection_name = "paper-selection.json"
        has_selection = selection_name in artifacts
        _require(
            has_selection == ("paper_selection_sha256" in manifest),
            "Paper publication selection artifact or binding is missing",
        )
        if has_selection:
            selection_raw = _read_verified(report_dir, selection_name, artifacts)
            _require(
                _sha(selection_raw) == manifest["paper_selection_sha256"]
                and manifest.get("checks", {}).get("paper_high_value_selection") == "passed",
                "Paper publication selection checksum or validation differs",
            )
            _require(
                generator_src is not None, "Paper selection requires the active generator source"
            )
            source = Path(generator_src)
            contract = source / "sage_vllm_daily/contracts/paper_screening.py"
            _require(
                contract.is_file()
                and not any(path.is_symlink() for path in (contract, *contract.parents)),
                "Paper selection validator source is missing or unsafe",
            )
            try:
                contract_tools = runpy.run_path(str(contract))
                validator = contract_tools["validate_selection"]
                failure_proof = None
                if "paper-failure-coverage.json" in artifacts:
                    failure_raw = _read_verified(
                        report_dir, "paper-failure-coverage.json", artifacts
                    )
                    blobs["paper-failure-coverage.json"] = failure_raw
                    failure_proof = json.loads(failure_raw)
                    analysis_failed_ids = contract_tools["validate_analysis_failure_coverage"](
                        failure_proof,
                        report_dir / "cards.jsonl",
                        day=report["day"],
                        collection_path=collection_dir,
                        selection_sha256=manifest["paper_selection_sha256"],
                    )
                publication_selection = validator(
                    report_dir / selection_name,
                    report_dir / "cards.jsonl",
                    day=report["day"],
                    collection_path=collection_dir,
                    source_snapshot_replay=paper_selection_source_replay(source),
                    coverage_disposition=failure_proof,
                )
            except (OSError, ValueError, KeyError, TypeError) as error:
                raise CoverageError("Paper publication selection validation failed") from error
            _require(
                (report_dir / selection_name).read_bytes() == selection_raw,
                "Paper publication selection changed while validating",
            )
            _require(
                manifest.get("paper_selection")
                == {
                    "mode": publication_selection["mode"],
                    "eligible": len(publication_selection["eligible_card_ids"]),
                    "selected": len(publication_selection["selected_card_ids"]),
                    "excluded": len(publication_selection["excluded_card_ids"]),
                    "pending": len(publication_selection["pending_card_ids"]),
                },
                "Paper publication selection counts differ from the bound audit",
            )
            blobs[selection_name] = selection_raw
        else:
            # A legacy failed-event placeholder is not a native keep decision.
            # Recompute its scope from the actual sealed archive and ledgers.
            failure_rows = legacy_analysis_failures(inventory.get("analysis_failures", []))
            if "analysis-failures.json" in artifacts:
                failure_raw = _read_verified(report_dir, "analysis-failures.json", artifacts)
                blobs["analysis-failures.json"] = failure_raw
                _require(
                    legacy_analysis_failures(json.loads(failure_raw)) == failure_rows,
                    "Analysis failure ledgers differ",
                )
            else:
                _require(not failure_rows, "Analysis failure ledger is missing")
            events = []
            if "events.jsonl" in artifacts:
                event_raw = _read_verified(report_dir, "events.jsonl", artifacts)
                blobs["events.jsonl"] = event_raw
                events = [json.loads(line) for line in event_raw.splitlines() if line.strip()]
            try:
                (date_basis,) = (
                    source.get("date_basis", "first_submission")
                    for source in collection["request"]["sources"]
                    if source.get("source_type") == "arxiv"
                )
                failure_scope = legacy_paper_failure_scope(
                    collection["records"],
                    cards,
                    events,
                    failure_rows,
                    date_basis=date_basis,
                    day=report["day"],
                )
            except (ValueError, KeyError, TypeError) as error:
                raise CoverageError("Legacy paper failure attribution is invalid") from error
            unscreened_failed_ids = set(failure_scope["unscreened_failed_item_ids"])
            analysis_failed_ids = unscreened_failed_ids
            if "legacy_archive_paper_ids" in manifest:
                _require(
                    manifest["legacy_archive_paper_ids"] == failure_scope["archive_paper_ids"],
                    "Legacy archive identities differ from the sealed collection",
                )
            if "legacy-paper-failure-scope.json" in artifacts:
                proof_raw = _read_verified(report_dir, "legacy-paper-failure-scope.json", artifacts)
                blobs["legacy-paper-failure-scope.json"] = proof_raw
                proof = json.loads(proof_raw)
                _require(
                    proof
                    == {
                        "schema_version": "legacy-paper-failure-scope/1",
                        "collection_manifest_sha256": _sha(collection_manifest_raw),
                        "date_basis": date_basis,
                        "records": legacy_paper_records(collection["records"]),
                        **failure_scope,
                    },
                    "Legacy paper failure scope differs from the sealed collection",
                )
        publication_decisions = None
        if any(
            card.get("final_status") == "escalated"
            and card.get("event", {}).get("subject_id", "").startswith("arxiv:")
            for card in cards
        ):
            decision_name = "publication-decisions.json"
            paper_files[decision_name] = _read_verified(report_dir, decision_name, artifacts)
            publication_decisions = json.loads(paper_files[decision_name])
        paper_proof = _paper_coverage(
            collection,
            papers,
            cards,
            json.loads(paper_files["reader-delivery.json"]),
            manifest,
            publication_selection,
            publication_decisions,
            analysis_failed_ids,
            drafts,
            allow_internal=allow_internal,
            unscreened_failed_ids=unscreened_failed_ids,
        )
        blobs.update(paper_files)
    pr_collection = (
        {
            **collection,
            "records": [row for row in collection["records"] if row.get("source_type") != "arxiv"],
        }
        if mixed
        else collection
    )
    result = validate_candidate_coverage(
        manifest,
        pr_ids,
        values["candidate-outcomes.json"],
        pr_collection,
        ledger,
        json.loads(plan_raw),
        source_responses=responses,
        allow_internal=allow_internal,
    )
    result.update(paper_proof)
    if manifest.get("disposition_table") is not None:
        table = manifest["disposition_table"]
        stored = manifest.get("delivery_result", {})
        judgment = delivery_result(table)
        _require(
            stored == judgment
            and judgment["state"]
            in ({"reviewable", "partial_draft"} if allow_internal else {"reviewable"}),
            "Internal partial draft is not eligible for public import",
        )
        _require(
            {row["item_id"] for row in table["items"] if row["written"]}
            == set(pr_ids) | set(papers),
            "Disposition table differs from actual report entries",
        )
        expected_prs = {
            candidate_identity(row["candidate"])
            for row in values["candidate-outcomes.json"]
            if row["status"] != "excluded"
        }
        _require(
            {
                row["item_id"]
                for row in table["items"]
                if row["source"] == "engineering" and row["expected"]
            }
            == expected_prs,
            "Disposition expected engineering scope differs from native candidates",
        )
        if mixed and publication_selection is None:
            expected_papers = {
                card["event"]["subject_id"]
                for card in cards
                if card.get("event", {}).get("subject_type") == "arxiv_paper"
                and card.get("analysis", {}).get("relevant") is True
            }
            _require(
                {
                    row["item_id"]
                    for row in table["items"]
                    if row["source"] == "paper" and row["expected"]
                }
                == expected_papers,
                "Disposition expected paper scope differs from native decisions",
            )
            _require(
                {row["item_id"] for row in table["items"] if row["screen"] == "pending"}
                == unscreened_failed_ids
                and {
                    row["item_id"]
                    for row in table["items"]
                    if row["source"] == "paper" and row["analysis_failed"] and not row["expected"]
                }
                == unscreened_failed_ids,
                "Disposition pending papers differ from proven unscreened failures",
            )
        elif not mixed:
            _require(
                not any(row["source"] == "paper" for row in table["items"]),
                "Disposition has papers without a native paper source",
            )
        if mixed and publication_selection is not None:
            for key, state in (
                ("selected_card_ids", "keep"),
                ("excluded_card_ids", "exclude"),
                ("pending_card_ids", "pending"),
            ):
                _require(
                    {row["item_id"] for row in table["items"] if row["screen"] == state}
                    == set(publication_selection[key]),
                    "Disposition table differs from validated paper selection",
                )
    elif mixed and publication_selection is not None:
        # Old manifests have no table. Recompute the same rule from sealed identities.
        expected_prs = [
            candidate_identity(row["candidate"])
            for row in values["candidate-outcomes.json"]
            if row["status"] != "excluded"
        ]
        table = disposition_table(
            expected_prs,
            publication_selection,
            [*pr_ids, *papers],
            failed_ids=sorted(analysis_failed_ids),
        )
        _require(
            delivery_result(table)["state"]
            in ({"reviewable", "partial_draft"} if allow_internal else {"reviewable"}),
            "Internal partial draft is not eligible for public import",
        )
    result["evidence_sha256"] = {
        "run_manifest": _sha(manifest_raw),
        "collection_manifest": _sha(collection_manifest_raw),
        "shortlist": _sha(plan_raw),
        **{name: _sha(raw) for name, raw in blobs.items()},
    }
    return result


# BEGIN NATIVE COVERAGE MIRROR (scripts/sync_coverage_evidence.py)
COVERAGE_VERSION = "daily-disposition/1"


def completion_readiness(decided, total, *, minimum=None, kind="written"):
    """Automation readiness grants a reviewable draft, never human publication approval."""
    value = (
        os.environ.get(
            "SAGE_DAILY_MIN_SCREEN_RATIO" if kind == "screen" else "SAGE_DAILY_MIN_WRITTEN_RATIO",
            "0.85"
            if kind == "screen"
            else os.environ.get("SAGE_DAILY_MIN_COMPLETION_RATIO", "0.85"),
        )
        if minimum is None
        else minimum
    )
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        raise ValueError("completion_minimum_must_be_in_0_1") from None
    if isinstance(value, bool) or not math.isfinite(ratio) or (not 0 < ratio <= 1):
        raise ValueError("completion_minimum_must_be_in_0_1")
    if type(total) is not int or type(decided) is not int or (not 0 <= decided <= total):
        raise ValueError("completion_invalid_counts")
    actual = decided / total if total else 0.0
    return {
        "decided": decided,
        "total": total,
        "decided_ratio": actual,
        "minimum_ratio": ratio,
        "can_continue": total > 0 and actual >= ratio,
    }


def selection_readiness(audit, *, minimum=None):
    total = len(audit["eligible_card_ids"])
    result = completion_readiness(
        total - len(audit["pending_card_ids"]), total, minimum=minimum, kind="screen"
    )
    if total == 0:
        result.update(decided_ratio=1.0, can_continue=True)
    return result


def disposition_table(engineering_ids, selection, written_ids, *, failed_ids=()):
    """Freeze conserved, unique identities before rendering or judging coverage."""

    def identities(values):
        values = list(values)
        if len(values) != len(set(values)) or any(
            (not isinstance(cid, str) or not cid for cid in values)
        ):
            raise ValueError("disposition_invalid_identities")
        return set(values)

    engineering = identities(engineering_ids)
    eligible, selected, excluded, pending = (
        identities(selection.get(key, []))
        for key in (
            "eligible_card_ids",
            "selected_card_ids",
            "excluded_card_ids",
            "pending_card_ids",
        )
    )
    if (
        selected | excluded | pending != eligible
        or selected & excluded
        or selected & pending
        or excluded & pending
        or engineering & eligible
    ):
        raise ValueError("disposition_not_conserved")
    failed, written = (identities(failed_ids), identities(written_ids))
    if (
        any((cid.startswith("arxiv:") for cid in engineering))
        or not failed <= engineering | eligible
    ):
        raise ValueError("disposition_failed_scope_unknown")
    expected = engineering | selected
    if not written <= expected:
        raise ValueError("disposition_written_scope")
    rows = [
        {
            "item_id": cid,
            "source": "paper" if cid in eligible or cid.startswith("arxiv:") else "engineering",
            "screen": "keep"
            if cid in selected
            else "exclude"
            if cid in excluded
            else "pending"
            if cid in pending
            else "not_applicable",
            "expected": cid in expected,
            "written": cid in written,
            "analysis_failed": cid in failed,
        }
        for cid in sorted(eligible | expected)
    ]
    return {
        "schema_version": COVERAGE_VERSION,
        "items": rows,
        "counts": {
            "total": len(written),
            "engineering": len(written & engineering),
            "papers": len(written - engineering),
            "candidates": len(eligible),
            "kept": len(selected),
            "excluded": len(excluded),
            "screen_pending": len(pending),
            "expected": len(expected),
            "writing_pending": len(expected - written),
            "engineering_expected": len(engineering),
            "paper_expected": len(selected),
            "unselected_failed": len(failed & (pending | excluded)),
            "engineering_pending": len(engineering - written),
            "paper_writing_pending": len(selected - written),
        },
    }


def delivery_result(
    table, *, artifact_valid=True, source_gaps=(), minimum_screen=None, minimum_written=None
):
    """Pure, versioned delivery judgment. Human publication authority is never granted."""
    rows = table["items"]
    canonical = disposition_table(
        [row["item_id"] for row in rows if row["source"] == "engineering" and row["expected"]],
        {
            key: [row["item_id"] for row in rows if row["screen"] in states]
            for key, states in (
                ("eligible_card_ids", {"keep", "exclude", "pending"}),
                ("selected_card_ids", {"keep"}),
                ("excluded_card_ids", {"exclude"}),
                ("pending_card_ids", {"pending"}),
            )
        },
        [row["item_id"] for row in rows if row["written"]],
        failed_ids=[row["item_id"] for row in rows if row["analysis_failed"]],
    )
    if json.dumps(canonical, sort_keys=True) != json.dumps(table, sort_keys=True):
        raise ValueError("disposition_table_changed")
    papers = [row for row in rows if row["screen"] != "not_applicable"]
    screen = completion_readiness(
        sum((row["screen"] != "pending" for row in papers)),
        len(papers),
        minimum=minimum_screen,
        kind="screen",
    )
    screen.update(applicable=bool(papers), ratio=screen["decided_ratio"] if papers else None)
    screen["can_continue"] = not papers or screen["can_continue"]
    written = completion_readiness(
        sum((row["written"] for row in rows)),
        sum((row["expected"] for row in rows)),
        minimum=minimum_written,
    )
    valid = bool(artifact_valid and written["decided"])
    warnings = list(source_gaps)
    if not screen["can_continue"]:
        warnings.append("screen_coverage_below_minimum")
    if not written["can_continue"]:
        warnings.append("written_coverage_below_minimum")
    for source in ("paper", "engineering"):
        lane = [row for row in rows if row["source"] == source and row["expected"]]
        if lane and (not any((row["written"] for row in lane))):
            warnings.append(source + "_source_lane_empty")
    return {
        "schema_version": COVERAGE_VERSION,
        "artifact_valid": valid,
        "screen_coverage": screen,
        "written_coverage": written,
        "review_required": True,
        "publication_ready": False,
        "state": "failed" if not valid else "partial_draft" if warnings else "reviewable",
        "warnings": sorted(set(warnings)),
    }


PAPER_READER_SOURCE_CHARACTERS = 32000
PAPER_READER_SELECTION_VERSION = "paper-reader-blocks/1"


def select_paper_reader_blocks(items, arxiv_id, version, *, budget=PAPER_READER_SOURCE_CHARACTERS):
    """Validate every block, then select whole blocks in archive order."""
    if not isinstance(version, str) or not re.fullmatch("v[1-9]\\d*", version):
        raise ValueError("reader_paper_version_required")
    sources, omitted, seen, total = ({}, [], set(), 0)
    expected = arxiv_id + version
    for item in items:
        if item["item_id"].startswith("arxiv_unavailable:") or not item["text"].strip():
            continue
        if item["source_type"] not in {"arxiv_abstract", "arxiv_section", "arxiv_table"}:
            raise ValueError("reader_paper_source_type_invalid")
        locator = urlsplit(item["locator"])
        kind, separator, identifier = unquote(locator.path).lstrip("/").partition("/")
        if (
            locator.scheme not in {"http", "https"}
            or locator.hostname not in {"arxiv.org", "www.arxiv.org"}
            or locator.username
            or locator.password
            or (not separator)
            or (kind not in {"abs", "html", "pdf"})
            or (identifier.removesuffix(".pdf") != expected)
        ):
            raise ValueError("reader_paper_source_version_mismatch")
        identity = (item["source_type"], item["locator"], item["text"])
        if identity in seen:
            continue
        seen.add(identity)
        source_id = item["item_id"] + " | " + item["locator"]
        if source_id in sources or any((row["source_id"] == source_id for row in omitted)):
            raise ValueError("reader_paper_source_id_duplicate")
        size = len(source_id) + len(item["text"])
        if total + size > budget:
            omitted.append(
                {
                    "source_id": source_id,
                    "characters": len(item["text"]),
                    "reason": "evidence_budget",
                }
            )
        else:
            sources[source_id] = item["text"]
            total += size
    return {
        "schema_version": PAPER_READER_SELECTION_VERSION,
        "sources": sources,
        "omitted_blocks": omitted,
    }


READER_FILE_PATH = re.compile(
    "(?<![A-Za-z0-9_])(?:[A-Za-z_][A-Za-z0-9_.-]*[/\\\\])+([A-Za-z_][A-Za-z0-9_.-]*\\.[A-Za-z]+)(?![A-Za-z0-9_])"
)
READER_EXCEPTION_DETAIL = re.compile(
    "(?<![A-Za-z0-9_])([A-Z][A-Za-z0-9_]*(?:Error|Exception))\\s*[:：(]\\s*\\S[^，。；\\n]*"
)
READER_INTERNAL_DIAGNOSTIC = re.compile(
    "(?<![A-Za-z0-9_])(?:reader_[a-z_]+|hybrid_[a-z_]+|paper_selection_[a-z_]+|priority_selection_skipped|budget[:：]\\s*(?:tokens?|seconds?|tool_calls?)\\s+limit reached)(?![A-Za-z0-9_])"
)


def reader_content_issue(text):
    """Evidence cannot authorize implementation coordinates or raw diagnostics."""
    if not isinstance(text, str):
        return None
    text = re.sub("https?://[^\\s<>\\u3400-\\u9fff，。；：]+", "URL", text)
    if (
        READER_FILE_PATH.search(text)
        or READER_EXCEPTION_DETAIL.search(text)
        or re.search("Traceback \\(most recent call last\\)|File [\\\"'].*?, line \\d+", text)
    ):
        return "源码路径、原始报错和堆栈不能进入读者正文，请改成可读的行为说明。"
    if READER_INTERNAL_DIAGNOSTIC.search(text):
        return "内部诊断信息不能进入读者正文。"
    return None


def confirmed_fact_conflict(record):
    """A known false current assertion cannot be retained as a written draft."""
    receipt = record.get("receipt") or {}
    codes = {
        "number_mismatch",
        "fact_conflict",
        "overclaim",
        "reader_review_metric_fact",
        "reader_review_source_mismatch",
        "source_mismatch",
        "device_mismatch",
        "direction_mismatch",
    }
    if receipt.get("reason", "").split(":", 1)[0] in codes:
        return True
    rows = [
        *receipt.get("fields", {}).values(),
        *receipt.get("key_facts", []),
        *receipt.get("claim_checks", []),
        *receipt.get("diagnostics", []),
    ]
    return any(
        (
            row.get("diagnostic_code", row.get("code")) in codes
            or (
                row.get("category") == "fact_conflict"
                and row.get("verdict") in {"failed", "contradicted"}
            )
            for row in rows
        )
    ) or any(
        (
            row.get("verdict") == "contradicted"
            for row in receipt.get("paper_relations", {}).get("checks", {}).values()
        )
    )


def legacy_analysis_failures(rows):
    """Match the native AnalysisFailure defaults without a deployment dependency."""
    result = []
    for row in rows:
        value = {
            "schema_version": "1.0",
            "stage": "analysis",
            "retryable": False,
            "report_section": None,
            **row,
        }
        if (
            set(value)
            != {"schema_version", "stage", "retryable", "report_section", "event_id", "error_type"}
            or value["schema_version"] != "1.0"
            or value["stage"] != "analysis"
            or (type(value["retryable"]) is not bool)
            or (not isinstance(value["event_id"], str))
            or (not value["event_id"])
            or (not isinstance(value["error_type"], str))
            or (not value["error_type"].strip())
        ):
            raise ValueError("legacy_analysis_failure_shape")
        result.append(value)
    return result


def legacy_paper_records(records):
    """Seal just the identity, date and abstract binding from the replayed archive."""
    result = []
    for record in records:
        if record.get("source_type") != "arxiv":
            continue
        metadata = record["metadata"]
        content = record.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("legacy_paper_missing_abstract")
        result.append(
            {
                "source_type": "arxiv",
                "record_id": record["record_id"],
                "title": record["title"],
                "abstract_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "metadata": {
                    key: metadata.get(key)
                    for key in (
                        "identifier",
                        "version",
                        "atom_id",
                        "published",
                        "announcement_date",
                    )
                },
            }
        )
    return result


def _paper_time(value):
    if not isinstance(value, str):
        raise ValueError("legacy_paper_failure_date")
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.utcoffset() is None:
        raise ValueError("legacy_paper_failure_date")
    return moment.astimezone(timezone(timedelta(hours=8)))


def _submission_id_matches(event_id, record_id, identity, occurred):
    if event_id == identity:
        return True
    prefix = f"{record_id}:first_submission:"
    return event_id.startswith(prefix) and _paper_time(event_id[len(prefix) :]) == occurred


def legacy_paper_failure_scope(records, cards, events, failures, *, date_basis=None, day=None):
    archive, native = ({}, {})
    for record in records:
        if record.get("source_type") != "arxiv":
            continue
        metadata = record.get("metadata", {})
        identifier, version = (metadata.get("identifier", ""), metadata.get("version", ""))
        identity = f"arxiv:{identifier}@{version}"
        if (
            not re.fullmatch("(?:\\d{4}\\.\\d{4,5}|[A-Za-z.-]+/\\d{7})", identifier)
            or not re.fullmatch("v[1-9]\\d*", version)
            or record.get("record_id") != f"arxiv:{identifier}"
            or (identity in archive)
            or (not record.get("title"))
        ):
            raise ValueError("legacy_paper_archive_identity")
        archive[identity] = record
    for card in cards:
        event = card.get("event", {})
        identity = card.get("card_id", event.get("subject_id", event.get("event_id", "")))
        if not identity.startswith("arxiv:"):
            continue
        if identity not in archive or identity in native:
            raise ValueError("legacy_paper_native_identity")
        event, record = (card.get("event", {}), archive[identity])
        metadata = record["metadata"]
        if (
            event.get("subject_id", identity) != identity
            or event.get("arxiv_id") != metadata["identifier"]
            or event.get("version") != metadata["version"]
            or (event.get("title") != record["title"])
        ):
            raise ValueError("legacy_paper_native_version")
        native[identity] = card
    failed = {}
    for row in legacy_analysis_failures(failures):
        identity = row.get("event_id", "")
        if identity in failed:
            raise ValueError("legacy_paper_duplicate_failure")
        failed[identity] = row
        if not identity.startswith("arxiv:"):
            continue
        if (
            identity not in archive
            or row.get("stage", "analysis") != "analysis"
            or (not isinstance(row.get("error_type"), str))
            or (not row["error_type"].strip())
            or (type(row.get("retryable", False)) is not bool)
        ):
            raise ValueError("legacy_paper_failure_identity")
    missing = set(archive) - set(native)
    if not missing <= set(failed):
        raise ValueError("legacy_paper_missing_decision_or_failure")
    by_paper = {}
    for event in events:
        if event.get("source_type") == "arxiv":
            event_id = event.get("event_id")
            claimed = (
                re.match("arxiv:([^:@]+)(?:@|:)", event_id) if isinstance(event_id, str) else None
            )
            identifiers = {event.get("arxiv_id")}
            if claimed:
                identifiers.add(claimed[1])
            for identifier in identifiers:
                by_paper.setdefault(identifier, []).append(event)
    for identity in missing:
        record = archive[identity]
        metadata = record["metadata"]
        evidence = by_paper.get(metadata["identifier"], [])
        if (
            len(evidence) != 1
            or evidence[0].get("arxiv_id") != metadata["identifier"]
            or evidence[0].get("version") != metadata["version"]
            or (not isinstance(evidence[0].get("event_id"), str))
            or (not evidence[0].get("event_id"))
        ):
            raise ValueError("legacy_paper_failure_event_missing_or_duplicate")
        event = evidence[0]
        url = f"https://arxiv.org/abs/{metadata['identifier']}{metadata['version']}"
        announcement = metadata.get("announcement_date")
        basis = (
            date_basis
            if date_basis is not None
            else "announcement"
            if announcement is not None
            else "first_submission"
        )
        atom = metadata.get("atom_id")
        occurred = _paper_time(event.get("occurred_at"))
        if day is not None and occurred.date().isoformat() != day:
            raise ValueError("legacy_paper_failure_date")
        if basis == "announcement":
            valid = (
                metadata["version"] == "v1"
                and announcement == occurred.date().isoformat()
                and (occurred.time() == datetime.min.time())
                and (event.get("event_type") == "publication")
                and (event.get("event_id") == f"{record['record_id']}:publication:{announcement}")
                and (atom in (None, url))
            )
        elif basis == "first_submission":
            valid = (
                announcement is None
                and atom == url
                and (event.get("event_type") == "first_submission")
                and (occurred == _paper_time(metadata.get("published")))
                and _submission_id_matches(
                    event["event_id"], record["record_id"], identity, occurred
                )
            )
        else:
            raise ValueError("legacy_paper_failure_date_basis")
        if not valid:
            raise ValueError("legacy_paper_failure_date_or_identity")
        abstract = event.get("abstract")
        if (
            event.get("provenance") != "arxiv"
            or event.get("title") != record["title"]
            or event.get("url") != url
            or (not isinstance(abstract, str))
            or (not abstract.strip())
            or (
                abstract != record["content"]
                if "content" in record
                else hashlib.sha256(abstract.encode("utf-8")).hexdigest()
                != record.get("abstract_sha256")
            )
        ):
            raise ValueError("legacy_paper_failure_event_version")
    return {
        "archive_paper_ids": sorted(archive),
        "unscreened_failed_item_ids": sorted(missing),
        "selected_failed_item_ids": sorted(set(native) & set(failed)),
    }


# END NATIVE COVERAGE MIRROR
