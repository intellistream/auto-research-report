"""Reconcile confirmed candidates separately from the selected report scope.

This gate never changes native outcomes, counts, screening decisions or QA.
Call validate_coverage_files on the full run archive, not a three-file web bundle.
"""

from __future__ import annotations

import hashlib
import json
import re
import runpy
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit


class CoverageError(ValueError):
    pass


def _require(condition, message):
    if not condition:
        raise CoverageError(message)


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
    manifest, report_ids, outcomes, collection, ledger, plan, *, source_responses=None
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
        all(row.get("status") in {"included", "excluded"} for row in outcomes),
        "Pending or unknown outcome remains",
    )
    included = {
        identity for identity, row in zip(outcome_ids, outcomes) if row["status"] == "included"
    }
    excluded = set(outcome_ids) - included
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
        actual
        == included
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
        _unique(requested, "selected request identity") == included,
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
        if identity in included:
            _require(
                shortlist is not None
                and shortlist.get("status") == "selected"
                and not candidate.get("exclusion_reason"),
                "Included candidate is not finally selected",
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
        "pending": 0,
        "excluded": len(excluded),
    }
    _require(
        manifest.get("candidate_coverage") == coverage
        and all(type(value) is int for value in manifest["candidate_coverage"].values())
        and coverage["total"] == sum(coverage[key] for key in ("included", "pending", "excluded")),
        "Native coverage counts disagree with the identity reconciliation",
    )
    _require(
        type(manifest.get("pending_cards")) is int and manifest["pending_cards"] == 0,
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
        metadata.get("announcement_date") == day and metadata["version"] == "v1",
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
    return sources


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

    checks = {}
    for field, row in receipt["fields"].items():
        _require(
            row.get("ok") is True
            and not row.get("diagnostic_code")
            and evidence(row.get("citations")),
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
            and evidence(row.get("citations")),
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
    _require(not manifest.get("pending_papers"), "Pending paper remains in the native report")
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
        _require(set(native) == set(records), "Collected paper has no native decision")
    else:
        _require(
            publication_selection["status"] == "complete"
            and not publication_selection["pending_card_ids"]
            and set(publication_selection["archive_paper_ids"]) == set(records),
            "Paper publication selection does not cover the complete archive",
        )
        selected_for_publication = set(publication_selection["selected_card_ids"])
        if publication_selection["mode"] == "recovery":
            _require(set(native) == set(records), "Recovery must retain every original paper Card")
        else:
            _require(
                set(native) == selected_for_publication,
                "Screened native papers differ from the retained selection",
            )
        _require(
            selected_for_publication <= set(native),
            "Selected paper has no native decision",
        )
    included, excluded = set(), set()
    relevance_excluded = set()
    publication_excluded = set(records) - set(native)
    for identity, card in native.items():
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
        included == set(report) == delivery_ids, "Published and native paper identities differ"
    )
    result = {
        "paper_counts": {
            "total": len(records),
            "included": len(included),
            "excluded": len(excluded),
            "pending": 0,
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
            "pending": 0,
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


def validate_coverage_files(report_dir, day_root, collection_dir, *, generator_src=None):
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
    if mixed:
        paper_files = {
            name: _read_verified(report_dir, name, artifacts)
            for name in ("cards.jsonl", "reader-delivery.json")
        }
        cards = [
            json.loads(line) for line in paper_files["cards.jsonl"].splitlines() if line.strip()
        ]
        publication_selection = None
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
                validator = runpy.run_path(str(contract))["validate_selection"]
                publication_selection = validator(
                    report_dir / selection_name,
                    report_dir / "cards.jsonl",
                    day=report["day"],
                    collection_path=collection_dir,
                    source_snapshot_replay=paper_selection_source_replay(source),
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
    )
    result.update(paper_proof)
    result["evidence_sha256"] = {
        "run_manifest": _sha(manifest_raw),
        "collection_manifest": _sha(collection_manifest_raw),
        "shortlist": _sha(plan_raw),
        **{name: _sha(raw) for name, raw in blobs.items()},
    }
    return result
