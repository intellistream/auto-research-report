"""Source-bound expert proposals from a genuine initial-analysis checkpoint.

This is the established initial-projection/first-review mechanism. It does not
reset terminal cards, run initial analysis, approve proposals, or open the daily
Kimi state. Original terminal cards and receipts remain immutable parents.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import shutil
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

from sage_vllm_daily.contracts.stages import AnalysisCheckpoint, AnalyzedBatch, PreparedInput
from sage_vllm_daily.schemas import (
    Analysis,
    EvidenceCard,
    EvidenceItem,
    LoopGuardConfig,
    ReviewVerdict,
    card_paper,
)

SCHEMA = "source-review-recovery/1"
GUARD = LoopGuardConfig(
    max_rounds=1, max_tokens_per_card=42000, max_tool_calls_per_card=5, max_seconds_per_card=150
)
MAX_SOURCE_CHARS = 16000
PARENT_FILES = (
    "manifest.json",
    "review_log.jsonl",
    "trace.jsonl",
    "analysis-receipts.json",
    "analysis-failures.json",
    "daily-report/manifest.json",
    "daily-report/report.json",
    "daily-report/pending-papers.json",
    "daily-report/pr-inventory.json",
    "daily-report/selection.json",
)
FAILED_READER_PARENT_FILES = tuple(
    name for name in PARENT_FILES if name != "daily-report/report.json"
) + (
    "daily-report/cards.jsonl",
    "daily-report/reader-entries.json",
    "daily-report/reader-delivery.json",
    "daily-report/diagnostics.json",
)
ISSUE_FIELDS = {
    "relevance": {"relevant", "relevance_reason", "category"},
    "problem": {"problem"},
    "mechanism": {"mechanism"},
    "performance": {"performance_summary", "evidence_level", "limitations"},
    "conditions": {"performance_summary", "limitations"},
    "limitations": {"limitations", "performance_summary"},
}


class SourceReviewError(ValueError):
    """Safe source-review configuration or execution failure."""


class SourceReviewPending(SourceReviewError):
    """A real sealed review checkpoint still needs source-bound repair."""

    def __init__(self, result_path, pending_ids):
        self.result_path = Path(result_path)
        self.checkpoint_path = self.result_path.parent.parent
        self.pending_ids = tuple(pending_ids)
        super().__init__(
            "Source review remains pending: "
            + ", ".join(self.pending_ids)
            + "; checkpoint: "
            + str(self.checkpoint_path)
        )


def _require(value, message):
    if not value:
        raise SourceReviewError(message)


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _pairs(rows):
    result = {}
    for key, value in rows:
        _require(key not in result, "Duplicate source-review JSON key")
        result[key] = value
    return result


def _json(raw):
    return json.loads(raw, object_pairs_hook=_pairs)


def _read(path):
    path = Path(path)
    _require(
        path.is_file() and not any(p.is_symlink() for p in (path, *path.parents)),
        "Missing or unsafe source-review file",
    )
    return path.read_bytes()


def _relative(root, name):
    _require(
        isinstance(name, str)
        and name
        and not Path(name).is_absolute()
        and ".." not in Path(name).parts
        and "\\" not in name,
        "Unsafe source-review relative path",
    )
    path = root / name
    _require(path.resolve().is_relative_to(root), "Source-review path escapes its archive")
    return path


def _aware(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    _require(result.utcoffset() is not None, "Source-review timestamps need timezones")
    return result


def _fulltext_title(value):
    """Compare the same rendered title without changing any source text."""
    value = re.sub(
        r"\$\^(?:\{([A-Za-z0-9]+)\}|([A-Za-z0-9]+))\$",
        lambda match: match[1] or match[2],
        value,
    )
    value = value.replace(r"$\mu$", "μ").replace("µ", "μ")
    value = value.replace("’", "'")
    value = value.translate(str.maketrans({"–": "-", "—": "-", "‐": "-", "‑": "-"}))
    # Inline spans next to a display break can join punctuation to the next
    # word; this is typographic spacing, unlike word/number/symbol changes.
    value = re.sub(r"\s*([:\-])\s*", r"\1", value)
    return " ".join(value.split())


def _fulltext_title_matches(title, rendered, *, contained=False):
    """Identity-only typography tolerance; never normalize evidence or quotes."""
    expected, actual = (_fulltext_title(value).casefold() for value in (title, rendered))
    if not expected:
        return False
    if expected == actual or (contained and expected in actual):
        return True

    # A whole long title may lose subtitle punctuation/word boundaries in HTML.
    # Keep mathematical symbols and require equality, not a short keyword hit.
    def compact(value):
        return re.sub(r"[\s:;,.!?'\"’“”\-–—‐‑]+", "", value)

    key = compact(expected)
    if len(key) < 24 or len(expected.split()) < 3:
        return False
    return key in compact(actual) if contained else key == compact(actual)


def read_source_supplement(card, source_root, source_files, source_spec):
    """Replay whole fixed-version HTML sections or PDF pages without HTTP/models.

    The source files and acquisition receipt are hashed inputs. Text and item
    identities are produced by the ordinary released arXiv parser, never by
    guidance, an expert quote, or a fabricated EvidenceItem.
    """
    from sage_vllm_daily.lookup import arxiv

    paper = card_paper(card)
    _require(paper is not None and paper[1] == "v1", "Source review requires the pinned v1 paper")
    identifier, version = paper
    root = Path(source_root).resolve()
    _require(root.is_dir() and isinstance(source_files, dict), "Missing source supplement archive")
    _require(
        set(source_spec) == {"body", "http_receipts", "locators"},
        "Unsupported source supplement specification",
    )
    body_name, receipt_name = source_spec["body"], source_spec["http_receipts"]
    for name in (body_name, receipt_name):
        _require(name in source_files, "Source supplement file is not hash-bound")
    body = _read(_relative(root, body_name))
    receipt_raw = _read(_relative(root, receipt_name))
    _require(
        _sha(body) == source_files[body_name] and _sha(receipt_raw) == source_files[receipt_name],
        "Source supplement fingerprint differs",
    )
    is_pdf = body_name.endswith(".pdf")
    url = f"https://arxiv.org/{'pdf' if is_pdf else 'html'}/{identifier}{version}"
    receipts = _json(receipt_raw)
    _require(isinstance(receipts, list), "Source acquisition must be an actual receipt list")
    matches = [r for r in receipts if r.get("requested_url") == url]
    _require(len(matches) == 1, "Missing or ambiguous fixed-version source acquisition")
    acquisition = matches[0]
    _require(
        acquisition.get("final_url") == url
        and acquisition.get("versioned_id") == identifier + version
        and acquisition.get("http_status") == 200
        and acquisition.get("redirects") == []
        and acquisition.get("error") is None
        and acquisition.get("body_file") == body_name
        and acquisition.get("body_sha256") == _sha(body)
        and acquisition.get("body_bytes") == len(body),
        "Fixed-version source acquisition does not bind the archived bytes",
    )
    captured = _aware(acquisition["finished_at_utc"])
    _require(
        _aware(acquisition["started_at_utc"]) <= captured, "Source acquisition time is inconsistent"
    )
    parser_proof = {}
    if is_pdf:
        from sage_vllm_daily.lookup.arxiv_pdf import read_pages

        try:
            visible, pages, parser_proof = read_pages(body, source_spec["locators"])
        except Exception as error:
            raise SourceReviewError(f"Fixed-version PDF replay failed: {error}") from error
        available = {
            url + "#" + fragment: ("arxiv_section", text) for fragment, text in pages.items()
        }
    else:
        html = arxiv._HTML(body.decode("utf-8")).root
        visible = arxiv._text(html)
        available = {loc: ("arxiv_section", text) for loc, text in arxiv._sections(html, url, ())}
        available.update({loc: ("arxiv_table", text) for loc, text in arxiv._tables(html, url)})
    expected = identifier + version
    stamps = re.findall(r"arXiv:\s*(" + re.escape(identifier) + r"v[1-9]\d*)", visible)
    _require(stamps and set(stamps) == {expected}, "Fulltext version declaration differs")
    _require(
        _fulltext_title(card.event.title)
        in _fulltext_title(" ".join((parser_proof.get("metadata_title", ""), visible))),
        "Fulltext title differs from the original paper",
    )
    fragments = source_spec["locators"]
    _require(
        isinstance(fragments, list)
        and fragments
        and all(
            isinstance(fragment, str) and fragment and "#" not in fragment and "/" not in fragment
            for fragment in fragments
        )
        and len(set(fragments)) == len(fragments),
        "Whole source selections must be explicit and unique",
    )
    locators = [url + "#" + fragment for fragment in fragments]
    _require(all(locator in available for locator in locators), "Whole source selection is missing")
    selected = [(locator, *available[locator]) for locator in locators]
    _require(
        all(text.strip() and len(text) <= MAX_SOURCE_CHARS for _, _, text in selected)
        and sum(len(text) for _, _, text in selected) <= MAX_SOURCE_CHARS,
        "Whole source selections exceed the original source context limit",
    )
    items = [
        EvidenceItem(
            item_id="arxiv:" + _sha(f"{kind}\0{locator}\0{text}".encode()),
            source_type=kind,
            locator=locator,
            text=text,
            retrieved_at=captured,
            retrieved_round=1,
            truncated=False,
        )
        for locator, kind, text in selected
    ]
    proof = {
        "schema_version": "source-review-supplement/1",
        "card_id": card.card_id,
        "raw_source_path": body_name,
        "raw_source_sha256": _sha(body),
        "http_receipt_path": receipt_name,
        "http_receipt_sha256": _sha(receipt_raw),
        "acquisition": acquisition,
        "parser": "lookup.arxiv._HTML/_sections/_tables" if not is_pdf else parser_proof["parser"],
        **parser_proof,
        "items": [item.model_dump(mode="json") for item in items],
        "omitted_source_selections": sorted(set(available) - set(locators)),
        "new_http_requests": 0,
    }
    return items, proof


def _card_rows(raw):
    result = {}
    for line in raw.splitlines(keepends=True):
        _require(line.strip(), "Blank source-review card row")
        card = EvidenceCard.model_validate_json(line)
        _require(card.card_id not in result, "Duplicate source-review card")
        result[card.card_id] = (card, line)
    return result


def _usage(value):
    _require(
        isinstance(value, dict) and set(value) == {"tokens", "tool_calls", "seconds"},
        "Missing genuine review usage",
    )
    _require(
        type(value["tokens"]) is int
        and value["tokens"] >= 0
        and type(value["tool_calls"]) is int
        and value["tool_calls"] >= 0
        and type(value["seconds"]) in (float, int)
        and value["seconds"] >= 0
        and math.isfinite(value["seconds"]),
        "Invalid genuine review usage",
    )
    return dict(value)


def _last_usage(log, identities):
    result = {}
    for record in log:
        identity = record.get("card_id")
        if identity not in identities:
            continue
        current = _usage(record["usage"])
        previous = result.get(identity)
        _require(
            previous is None or all(current[k] >= previous[k] for k in current),
            "Cumulative review usage decreased",
        )
        result[identity] = current
    _require(set(result) == set(identities), "Review usage does not cover the declared targets")
    return result


def _proposed_card(fresh, parent, patch, source_items):
    """Use the identical full-card validation before and during first review."""
    _require(
        fresh.round in {0, 1} and fresh.final_status == "pending" and not fresh.review_history,
        "Expert proposal requires genuine initial bookkeeping",
    )
    retained = [
        item.model_copy(update={"retrieved_round": 1}, deep=True) for item in parent.evidence_items
    ]
    by_id = {item.item_id: item for item in retained}
    for item in source_items:
        previous = by_id.get(item.item_id)
        _require(
            previous is None
            or (
                previous.source_type == item.source_type
                and previous.locator == item.locator
                and previous.text == item.text
            ),
            "Conflicting source item identity",
        )
        by_id[item.item_id] = item.model_copy(deep=True)
    values = fresh.model_dump(mode="json")
    values["round"] = 1
    values["evidence_items"] = [item.model_dump(mode="json") for item in by_id.values()]
    values["analysis"] = parent.analysis.model_dump(mode="json") | patch
    if values.get("report_section") is not None:
        values["report_section"]["status"] = "proposed"
        values["report_section"]["verification"] = None
    return EvidenceCard.model_validate(values)


@dataclass
class SourceReviewPlan:
    seed: dict
    parent_report: Path
    parent_rows: dict
    initial: AnalysisCheckpoint
    projection: AnalyzedBatch
    targets: tuple[str, ...]
    source_items: dict
    source_proofs: dict
    snapshots: dict
    prior_usage: dict
    inventory: dict
    active_targets: tuple[str, ...] = ()
    reused_rows: dict | None = None
    previous_usage: dict | None = None
    previous_rows: dict | None = None


def _failed_reader_pending(parent, rows, initial, report, documents, pending_ids):
    """Separate real source escalations from a failed reader's deferred prose.

    All documents are hash-bound original files. This does not construct a
    report, alter a terminal Card, or treat reader data as a source verdict.
    """
    from sage_vllm_daily.daily_report.reader import (
        FIELDS,
        reader_field,
        reader_source_hash,
        reader_sources,
    )

    _require(
        parent.get("status") == "daily_report_failed"
        and parent.get("daily_report_error_type") == "DailyReportFailed"
        and parent.get("mode") == "live"
        and parent.get("review_enabled") is True
        and parent.get("review_mode") == "rule_and_llm"
        and report.get("pending_papers") == len(pending_ids)
        and report.get("status") == "failed"
        and report.get("stage") == "reader_projection"
        and report.get("error_type") == "ReportCheckFailed"
        and report.get("error_code") == "direct_reader_verification_incomplete",
        "Expected the original failed reader-projection parent",
    )
    accounting = parent.get("analysis_accounting", {})
    initial_statuses = {
        status: sum(receipt.status == status for receipt in initial.analysis_receipts)
        for status in ("succeeded", "reused")
    }
    _require(
        isinstance(accounting, dict)
        and accounting.get("complete") is True
        and accounting.get("inputs") == len(initial.cards)
        and all(accounting.get(key) == count for key, count in initial_statuses.items())
        and sum(initial_statuses.values()) == len(initial.cards)
        and all(accounting.get(key) == 0 for key in ("failed", "untracked")),
        "Failed-reader parent lacks its complete original analysis accounting",
    )
    artifacts = report.get("artifacts")
    _require(
        isinstance(artifacts, dict)
        and artifacts
        and all(
            "daily-report/" + name in documents
            and _sha(documents["daily-report/" + name]) == digest
            for name, digest in artifacts.items()
        )
        and all(
            name.removeprefix("daily-report/") in artifacts
            for name in FAILED_READER_PARENT_FILES
            if name.startswith("daily-report/") and name != "daily-report/manifest.json"
        ),
        "Failed-reader parent needs every declared original artifact binding",
    )
    _require(
        documents["daily-report/cards.jsonl"] == b"".join(line for _, line in rows.values()),
        "Failed-reader Cards differ from the original native Cards",
    )
    logs = [_json(line) for line in documents["review_log.jsonl"].splitlines() if line.strip()]
    _require(all(isinstance(row, dict) for row in logs), "Invalid native review log")
    last = {row.get("card_id"): row for row in logs}
    _require(
        set(last) == set(rows)
        and all(
            card.review_history
            and last[identity].get("after") == card.model_dump(mode="json")
            and last[identity].get("round") == card.round
            and last[identity].get("verdict") == card.review_history[-1].model_dump(mode="json")
            for identity, (card, _) in rows.items()
        ),
        "Failed-reader native Cards do not match their original terminal review logs",
    )
    drafts = _json(documents["daily-report/reader-entries.json"])
    delivery = _json(documents["daily-report/reader-delivery.json"])
    diagnostics = _json(documents["daily-report/diagnostics.json"])
    _require(
        isinstance(drafts, dict)
        and isinstance(delivery, dict)
        and isinstance(diagnostics, dict)
        and all(isinstance(draft, dict) for draft in drafts.values())
        and set(delivery) <= set(drafts) <= set(rows)
        and report.get("reader_entries_completed") == len(delivery)
        and diagnostics.get("reader_source_sha256") == parent.get("source_sha256"),
        "Failed-reader checkpoint or source binding differs",
    )
    unverified = {}
    for identity, entry in delivery.items():
        receipt = entry.get("receipt", {}) if isinstance(entry, dict) else {}
        _require(isinstance(receipt, dict), "Invalid failed-reader delivery receipt")
        status = receipt.get("status")
        _require(
            status in {"verified", "needs_revision", "unverified"}
            and isinstance(drafts[identity], dict)
            and receipt.get("source_sha256") == drafts[identity].get("source_sha256"),
            "Failed-reader delivery does not bind its original draft",
        )
        if status != "verified":
            unverified[identity] = status
    _require(
        unverified
        and isinstance(report.get("check_details"), dict)
        and report.get("check_details", {}).get("entries") == unverified,
        "Failed-reader error does not name its actual unverified deliveries",
    )
    source_pending = set()
    deferred = diagnostics.get("deferred_reader_papers", {})
    blockers = diagnostics.get("reader_blockers", {})
    _require(
        isinstance(deferred, dict) and isinstance(blockers, dict), "Invalid deferred reader audit"
    )
    for identity in pending_ids:
        _require(identity in rows, "Pending paper is not an original native Card")
        card = rows[identity][0]
        _require(card_paper(card) is not None, "Pending source scope contains a non-paper")
        if card.final_status == card.review_status == "escalated":
            source_pending.add(identity)
            continue
        draft = drafts.get(identity, {})
        failure = deferred.get(identity, {})
        sources = reader_sources(card, {})
        fields = draft.get("fields", {}) if isinstance(draft, dict) else {}
        _require(isinstance(fields, dict), "Invalid deferred reader fields")
        invalid = [
            key for key in FIELDS if not reader_field(key, fields.get(key), sources.values())
        ]
        _require(
            card.analysis.relevant
            and card.final_status == "passed"
            and card.review_status == "auto_passed"
            and card.review_history[-1].decision == "pass"
            and not card.review_history[-1].issues
            and identity not in delivery
            and draft.get("source_sha256") == reader_source_hash(sources)
            and invalid
            and isinstance(failure, dict)
            and failure.get("fields") == invalid
            and failure.get("sources") == list(sources)
            and blockers.get(identity) == failure,
            "Pending passed paper needs its genuine source-bound deferred reader fields",
        )
    _require(
        source_pending
        == {
            identity
            for identity, (card, _) in rows.items()
            if card_paper(card) is not None
            and card.final_status == card.review_status == "escalated"
        },
        "Failed-reader pending list omits an original native source escalation",
    )
    return source_pending


def validate_source_review(
    parent_cards, initial_checkpoint, parent_report, source_collection, review_seed, config
):
    """CPU-only validation; does not create output, a client, or a review verdict."""
    from sage_vllm_daily.retrieval.contracts import Window
    from sage_vllm_daily.retrieval.storage import replay_collection

    seed = copy.deepcopy(review_seed)
    required = {
        "schema_version",
        "day",
        "parent_cards_sha256",
        "initial_checkpoint",
        "parent_report",
        "source_collection_manifest_sha256",
        "source_root",
        "source_files",
        "targets",
    }
    _require(
        isinstance(seed, dict)
        and required <= seed.keys()
        and seed.keys()
        <= required | {"rule_applicability", "previous_source_review", "rule_applicability_parent"}
        and seed["schema_version"] == SCHEMA,
        "Unsupported source-review seed",
    )
    _require(
        "rule_applicability_parent" not in seed
        or {"rule_applicability", "previous_source_review"} <= seed.keys(),
        "A previous applicability parent requires its authorization and sealed checkpoint",
    )
    day = date.fromisoformat(seed["day"])
    _require(
        config.model == "deepseek-v4.1-flash"
        and config.provider == "opencode-go"
        and not config.thinking
        and config.reasoning_effort is None,
        "Source review requires the original Flash configuration",
    )
    parent_cards, initial_checkpoint, parent_report, source_collection = map(
        lambda p: Path(p).resolve(),
        (parent_cards, initial_checkpoint, parent_report, source_collection),
    )
    _require(
        parent_cards == parent_report / "cards.jsonl",
        "Parent cards do not belong to the parent run",
    )
    _require(
        Path(seed["initial_checkpoint"]["path"]).is_absolute()
        and Path(seed["parent_report"]["path"]).is_absolute()
        and Path(seed["source_root"]).is_absolute()
        and Path(seed["initial_checkpoint"]["path"]).resolve() == initial_checkpoint
        and Path(seed["parent_report"]["path"]).resolve() == parent_report,
        "Source-review input paths differ from the bound seed",
    )
    snapshots = {}

    def bound(path, expected):
        raw = _read(path)
        _require(
            isinstance(expected, str) and _sha(raw) == expected, "Source-review input hash differs"
        )
        snapshots[path] = _sha(raw)
        return raw

    raw_cards = bound(parent_cards, seed["parent_cards_sha256"])
    raw_initial = bound(initial_checkpoint, seed["initial_checkpoint"]["sha256"])
    files = seed["parent_report"]["files_sha256"]
    parent_mode = seed["parent_report"].get("mode", "report")
    _require(
        isinstance(parent_mode, str) and parent_mode in {"report", "failed_reader"},
        "Unsupported source-review parent mode",
    )
    required_files = FAILED_READER_PARENT_FILES if parent_mode == "failed_reader" else PARENT_FILES
    _require(
        isinstance(files, dict) and set(required_files) <= files.keys(),
        "Source review requires the complete original parent audit bindings",
    )
    documents = {}
    for name, digest in files.items():
        raw = bound(_relative(parent_report, name), digest)
        documents[name] = raw
    if parent_mode == "failed_reader":
        _require(
            "daily-report/report.json" not in documents
            and not (parent_report / "daily-report/report.json").exists(),
            "Failed-reader mode cannot substitute for an existing report",
        )
    source_manifest = bound(
        source_collection / "manifest.json", seed["source_collection_manifest_sha256"]
    )
    collection = replay_collection(source_collection)
    _require(
        collection.status == "complete" and collection.request.window == Window.for_day(day),
        "Source review requires the same complete report-day collection",
    )
    parent_manifest = _json(documents["manifest.json"])
    report_manifest = _json(documents["daily-report/manifest.json"])
    _require(
        parent_manifest.get("report_date") == day.isoformat()
        and parent_manifest.get("source_sha256") == _sha(source_manifest)
        and report_manifest.get("analysis_failures") == 0
        and _json(documents["analysis-failures.json"]) == [],
        "Parent source/date/initial-analysis audit differs",
    )
    rows = _card_rows(raw_cards)
    initial = AnalysisCheckpoint.model_validate_json(raw_initial)
    _require(
        initial.status == "complete"
        and not initial.failures
        and initial.analysis_fingerprint == parent_manifest.get("analysis_fingerprint")
        and _json(documents["analysis-receipts.json"])
        == [receipt.model_dump(mode="json") for receipt in initial.analysis_receipts],
        "Expected the genuine complete initial checkpoint and original receipts",
    )
    _require(
        all(
            card.round == 0
            and card.final_status == "pending"
            and not card.review_history
            and card.report_content is None
            for card in initial.cards
        ),
        "Terminal cards cannot be reset or substituted for initial analysis",
    )
    _require(
        list(rows) == [card.card_id for card in initial.cards]
        and all(rows[card.card_id][0].event == card.event for card in initial.cards),
        "Initial and terminal parent identities, order or source versions differ",
    )
    effective_initial_receipts = {
        receipt.event_id: receipt for receipt in initial.analysis_receipts
    }
    if any(receipt.status == "reused" for receipt in initial.analysis_receipts):
        from sage_vllm_daily.orchestration.analysis_recovery import validated_initial_receipts

        try:
            inherited, inherited_snapshots = validated_initial_receipts(parent_report, initial)
        except ValueError:
            raise SourceReviewError("Invalid reused initial-analysis lineage") from None
        effective_initial_receipts.update(inherited)
        snapshots.update(inherited_snapshots)
    pending = _json(documents["daily-report/pending-papers.json"])
    _require(
        isinstance(pending, list)
        and pending
        and all(
            isinstance(card, dict) and isinstance(card.get("card_id"), str) for card in pending
        ),
        "Parent has no explicit pending papers",
    )
    pending_ids = [card["card_id"] for card in pending]
    expected_targets = (
        _failed_reader_pending(
            parent_manifest, rows, initial, report_manifest, documents, pending_ids
        )
        if parent_mode == "failed_reader"
        else set(pending_ids)
    )
    targets = seed["targets"]
    _require(
        isinstance(targets, dict)
        and targets
        and set(targets) == expected_targets
        and len(pending_ids) == len(set(pending_ids)),
        "Source-review targets must equal the original explicit pending-paper scope",
    )
    ordered = tuple(identity for identity in rows if identity in targets)
    source_items, source_proofs = {}, {}
    source_root = Path(seed["source_root"]).resolve()
    _require(
        isinstance(seed["source_files"], dict) and seed["source_files"],
        "Source supplement files must be hash-bound",
    )
    for name, digest in seed["source_files"].items():
        bound(_relative(source_root, name), digest)
    for identity in ordered:
        parent, line = rows[identity]
        target = targets[identity]
        _require(
            isinstance(target, dict)
            and set(target)
            == {
                "parent_line_sha256",
                "last_issue_ids",
                "analysis_fields",
                "source",
                "source_refs",
            },
            "Unsupported target proposal fields",
        )
        _require(
            card_paper(parent) is not None
            and parent.event.provenance == "arxiv"
            and parent.final_status == parent.review_status == "escalated"
            and parent.analysis_source == "llm"
            and parent.model == config.model
            and parent.review_history
            and parent.review_history[-1].decision == "escalate"
            and _sha(line) == target["parent_line_sha256"],
            "Source review requires the actual same-version pending native escalation",
        )
        issues = parent.review_history[-1].issues
        _require(
            issues and target["last_issue_ids"] == [issue.issue_id for issue in issues],
            "Source review must name the exact original unresolved issue IDs",
        )
        allowed = set().union(*(ISSUE_FIELDS.get(issue.field, set()) for issue in issues))
        allowed.add("evidence_quotes")
        patch = target["analysis_fields"]
        promotion = (
            not parent.analysis.relevant
            and isinstance(patch, dict)
            and patch.get("relevant") is True
            and any(issue.field == "relevance" for issue in issues)
        )
        if promotion:
            allowed = set(Analysis.model_fields)
            _require(
                set(Analysis.model_fields) - {"category"} <= patch.keys(),
                "A positive scope proposal needs complete substantive analysis",
            )
        _require(
            isinstance(patch, dict)
            and patch.keys() <= allowed
            and (patch or any(issue.field == "relevance" for issue in issues)),
            "Expert proposal may only change fields belonging to actual native issues",
        )
        before = parent.analysis.model_dump(mode="json")
        _require(
            promotion or all(before[key] != value for key, value in patch.items()),
            "Expert proposal contains a no-op field edit",
        )
        Analysis.model_validate(before | patch)
        items, proof = read_source_supplement(
            parent, source_root, seed["source_files"], target["source"]
        )
        by_locator = {item.locator: item for item in items}
        refs = target["source_refs"]
        _require(
            isinstance(refs, list) and refs,
            "Expert proposal needs actual original-source references",
        )
        covered = set()
        for ref in refs:
            _require(
                isinstance(ref, dict)
                and set(ref)
                == {
                    "locator",
                    "text_sha256",
                    "quote",
                    "fields",
                }
                and ref["locator"] in by_locator,
                "Expert reference is not an attached whole source",
            )
            item = by_locator[ref["locator"]]
            _require(
                ref["text_sha256"] == _sha(item.text.encode())
                and isinstance(ref["quote"], str)
                and ref["quote"].strip()
                and ref["quote"] in item.text
                and isinstance(ref["fields"], list)
                and set(ref["fields"]) <= allowed,
                "Expert source quote, text hash or field scope differs",
            )
            covered.update(ref["fields"])
        _require(patch.keys() <= covered, "Every expert field edit needs a source reference")
        available_text = [item.text for item in [*parent.evidence_items, *items]]
        proposed_quotes = patch.get("evidence_quotes", [])
        _require(
            all(any(quote in text for text in available_text) for quote in proposed_quotes),
            "Expert evidence quotes are not present in the actual sources",
        )
        fresh = next(card for card in initial.cards if card.card_id == identity)
        _proposed_card(fresh, parent, patch, items)
        source_items[identity], source_proofs[identity] = items, proof
    subjects = [subject for subject in initial.subjects if subject.subject_id in targets]
    activity_ids = {event.event_id for subject in subjects for event in subject.activity_events}
    values = {name: getattr(initial, name) for name in PreparedInput.model_fields}
    values.update(
        subjects=subjects,
        events=[event for event in initial.events if event.event_id in activity_ids],
        evidence=[item for item in initial.evidence if item.event_id in targets],
        evidence_gaps=[item for item in initial.evidence_gaps if item.event_id in targets],
        omitted=[item for item in initial.omitted if item.event_id in targets],
        screening=[],
        cards=[card for card in initial.cards if card.card_id in targets],
        analysis_failures=[],
        analysis_fingerprint=initial.analysis_fingerprint,
        analysis_receipts=[
            receipt for receipt in initial.analysis_receipts if receipt.event_id in targets
        ],
    )
    projection = AnalyzedBatch.model_validate(values)
    old_log = [_json(line) for line in documents["review_log.jsonl"].splitlines() if line.strip()]
    prior_review = _last_usage(old_log, ordered)
    receipts = effective_initial_receipts
    # AnalyzeEvents passes its live Budget to the review graph. The terminal
    # cumulative usage already contains that same initial analysis receipt.
    # Reused receipts remain reused. Only the sealed terminal-reuse ancestry can
    # resolve their original initial cost; an unproven lineage is rejected above.
    _require(
        all(
            receipts[identity].status == "succeeded"
            and all(
                prior_review[identity][key] >= getattr(receipts[identity].usage, key)
                for key in ("tokens", "tool_calls", "seconds")
            )
            for identity in ordered
        ),
        "Parent review must include its genuine initial-analysis budget",
    )
    prior_usage = prior_review
    inventory = _json(documents["daily-report/pr-inventory.json"])
    _require(
        inventory["day"] == seed["day"]
        and inventory["cards_sha256"] == _sha(raw_cards)
        and inventory["collection_manifest_sha256"] == _sha(source_manifest)
        and inventory["analysis_failures"] == [],
        "Original merged inventory does not bind the source-review parent",
    )
    plan = SourceReviewPlan(
        seed,
        parent_report,
        rows,
        initial,
        projection,
        ordered,
        source_items,
        source_proofs,
        snapshots,
        prior_usage,
        inventory,
    )
    plan.active_targets = ordered
    plan.reused_rows = {}
    plan.previous_usage = copy.deepcopy(prior_usage)
    if "previous_source_review" in seed:
        _reuse_previous(plan)
    _applicability(plan, parent_report.parent / "source-review-preflight-unused.jsonl")
    return plan


def _native_output(plan, root, identities, seed=None, *, allow_unproposed_errors=False):
    native = root / "native"
    seed = seed or plan.seed
    manifest = _json(_read(native / "manifest.json"))
    _require(
        manifest.get("review_guard") == GUARD.model_dump(mode="json")
        and manifest.get("model") == "deepseek-v4.1-flash"
        and manifest.get("source_review_seed_sha256") == _sha(_canonical(seed))
        and manifest.get("initial_receipts_are_inherited_projection") is True
        and manifest.get("kimi_or_summary_invoked") is False,
        "Native source-review manifest has different stage or budget bindings",
    )
    trace = [_json(line) for line in _read(native / "trace.jsonl").splitlines() if line.strip()]
    results = _card_rows(_read(native / "cards.jsonl"))
    _require(tuple(results) == tuple(identities), "Native review returned missing or extra targets")
    logs = [_json(line) for line in _read(native / "review_log.jsonl").splitlines() if line.strip()]
    usage = _last_usage(logs, identities)
    for identity, (card, _) in results.items():
        records = [row for row in logs if row.get("card_id") == identity]
        stem = identity.removeprefix("arxiv:").replace("@", "")
        _require(
            card.event == plan.parent_rows[identity][0].event
            and card.round == 1
            and len(card.review_history) == 1
            and card.final_status in {"passed", "escalated"}
            and card.review_history[-1].decision
            == ("pass" if card.final_status == "passed" else "escalate")
            and len(records) == 1
            and records[0].get("round") == 1
            and records[0].get("verdict") == card.review_history[-1].model_dump(mode="json")
            and card.review_status
            == ("auto_passed" if card.final_status == "passed" else "escalated"),
            "Native review did not produce a real terminal result",
        )
        proposal_path = root / (stem + "-proposal.json")
        if not proposal_path.is_file():
            initial = next(item for item in plan.initial.cards if item.card_id == identity)
            bookkeeping = {"round", "review_history", "final_status", "review_status"}
            events = [row for row in trace if row.get("card_id") == identity]
            record = records[0]
            _require(
                allow_unproposed_errors
                and card.final_status == "escalated"
                and card.review_history[-1].escalate_reason
                == "node_error: ReviewAgentNode (ValidationError)"
                and not card.review_history[-1].issues
                and not card.review_history[-1].claim_checks
                and card.model_dump(mode="json", exclude=bookkeeping)
                == initial.model_dump(mode="json", exclude=bookkeeping)
                and record.get("guard") == "node_error"
                and record.get("before")
                == initial.model_copy(update={"round": 1}).model_dump(mode="json")
                and record.get("after") == card.model_dump(mode="json")
                and "review_verdict" not in record
                and "section_review" not in record
                and "source_review_proposal" not in record
                and record.get("added_evidence") == []
                and usage[identity]["tokens"] == 0
                and usage[identity]["tool_calls"] == 2
                and not (root / (stem + "-source.json")).exists()
                and events
                and all(
                    row.get("kind") == "graph_node"
                    and row.get("node") == "ReviewAgentNode"
                    and row.get("status") == "escalated"
                    for row in events
                ),
                "A missing proposal is only valid for an unchanged pre-review node error, never a pass",
            )
            continue
        proposal = _json(_read(proposal_path))
        _require(
            proposal["card_id"] == identity
            and proposal["native_approval"] is False
            and proposal["analysis_fields"] == seed["targets"][identity]["analysis_fields"]
            and proposal["source_refs"] == seed["targets"][identity]["source_refs"]
            and proposal["parent_line_sha256"] == seed["targets"][identity]["parent_line_sha256"]
            and card.analysis.model_dump(mode="json")
            == proposal["proposed_pending_card"]["analysis"],
            "Native result differs from the bound expert proposal",
        )
    return results, usage


def _prior_checkpoint(plan, reference, seen):
    """Replay a sealed local stage and its native results; never approve from a flag."""
    if isinstance(reference, dict) and reference.get("mode") == "failed_native":
        return _failed_checkpoint(plan, reference, seen)
    _require(
        isinstance(reference, dict)
        and set(reference) == {"path", "sha256"}
        and Path(reference["path"]).is_absolute(),
        "Invalid previous source-review reference",
    )
    root = Path(reference["path"]).resolve()
    _require(root not in seen, "Cyclic source-review checkpoint lineage")
    seen = {*seen, root}
    lineage_path = root / "merged/source-review-lineage.json"
    raw = _read(lineage_path)
    _require(_sha(raw) == reference["sha256"], "Previous source-review lineage hash differs")
    plan.snapshots[lineage_path] = _sha(raw)
    lineage = _json(raw)
    files = lineage.get("files_sha256")
    _require(
        isinstance(files, dict) and files and "seed.json" in files,
        "Previous source-review checkpoint has no complete sealed file inventory",
    )
    actual = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and path != lineage_path
    }
    _require(set(files) == actual, "Previous source-review file inventory differs")
    for name, digest in files.items():
        path = _relative(root, name)
        content = _read(path)
        _require(_sha(content) == digest, "Previous source-review file hash differs")
        plan.snapshots[path] = digest
    seed = _json(_read(root / "seed.json"))
    _require(
        lineage.get("schema_version") == SCHEMA
        and lineage.get("seed_sha256") == _sha(_canonical(seed))
        and lineage.get("day") == plan.seed["day"]
        and tuple(lineage.get("targets", [])) == plan.targets
        and lineage.get("parent_cards_sha256") == plan.seed["parent_cards_sha256"]
        and lineage.get("initial_checkpoint_sha256") == plan.seed["initial_checkpoint"]["sha256"]
        and lineage.get("source_collection_manifest_sha256")
        == plan.seed["source_collection_manifest_sha256"]
        and seed.get("parent_report", {}).get("files_sha256")
        == plan.seed["parent_report"]["files_sha256"]
        and seed.get("source_files") == plan.seed["source_files"],
        "Previous source-review checkpoint has different parent, source or target scope",
    )
    reviewed = tuple(lineage.get("reviewed_targets", []))
    reused = tuple(lineage.get("reused_targets", []))
    _require(
        len(set(reviewed + reused)) == len(reviewed + reused)
        and set(reviewed + reused) == set(plan.targets),
        "Previous review target partition differs",
    )
    prior_rows, prior_usage, prior_seed = {}, copy.deepcopy(plan.prior_usage), None
    if "previous_source_review" in seed:
        prior_rows, prior_usage, prior_seed = _prior_checkpoint(
            plan, seed["previous_source_review"], seen
        )
    _require(not reused or prior_seed is not None, "Reused review has no actual parent checkpoint")
    native_rows, stage_usage = _native_output(plan, root, reviewed, seed) if reviewed else ({}, {})
    merged_raw = _read(root / "merged/cards.jsonl")
    rows = _card_rows(merged_raw)
    _require(
        tuple(rows) == tuple(plan.parent_rows)
        and _sha(merged_raw) == lineage.get("merged_cards_sha256"),
        "Previous merged card inventory differs",
    )
    for identity, (card, line) in rows.items():
        if identity not in plan.targets:
            _require(
                line == plan.parent_rows[identity][1], "Previous review changed an unselected row"
            )
        elif identity in native_rows:
            _require(
                line == native_rows[identity][1],
                "Previous merged row differs from its native result",
            )
        else:
            old = prior_rows.get(identity)
            _require(
                old is not None
                and old[0].final_status == "passed"
                and line == old[1]
                and seed["targets"][identity] == prior_seed["targets"][identity],
                "Previous reused row is not an unchanged real native pass",
            )
        if identity in plan.targets:
            expected = {
                "final_status": card.final_status,
                "review_status": card.review_status,
                "relevant": card.analysis.relevant,
            }
            _require(
                lineage["outcomes"][identity] == expected,
                "Previous outcome flag differs from native data",
            )
    cumulative = {
        identity: {
            key: prior_usage[identity][key] + stage_usage.get(identity, {}).get(key, 0)
            for key in ("tokens", "tool_calls", "seconds")
        }
        for identity in plan.targets
    }
    _require(
        lineage.get("prior_usage") == plan.prior_usage
        and lineage.get("previous_cumulative_usage") == prior_usage
        and lineage.get("stage_usage")
        == {
            identity: stage_usage.get(identity, {"tokens": 0, "tool_calls": 0, "seconds": 0.0})
            for identity in plan.targets
        }
        and lineage.get("cumulative_usage") == cumulative,
        "Previous source-review cumulative usage differs from real stage receipts",
    )
    return {identity: rows[identity] for identity in plan.targets}, cumulative, seed


def _failed_checkpoint(plan, reference, seen):
    """Adopt actual SaveRun results from a failed merge, without editing that stage."""
    _require(
        set(reference) == {"mode", "path", "files_sha256", "sha256"}
        and Path(reference["path"]).is_absolute(),
        "Invalid failed-native source-review reference",
    )
    root = Path(reference["path"]).resolve()
    _require(root not in seen, "Cyclic source-review checkpoint lineage")
    files = reference["files_sha256"]
    _require(
        isinstance(files, dict) and files and _sha(_canonical(files)) == reference["sha256"],
        "Failed-native file inventory fingerprint differs",
    )
    actual = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    _require(set(files) == actual, "Failed-native source-review file inventory differs")
    for name, digest in files.items():
        path = _relative(root, name)
        raw = _read(path)
        _require(_sha(raw) == digest, "Failed-native source-review file hash differs")
        plan.snapshots[path] = digest
    seed = _json(_read(root / "seed.json"))
    failure = _json(_read(root / "failure.json"))
    _require(
        failure.get("schema_version") == SCHEMA
        and failure.get("status") == "failed_unapproved"
        and failure.get("native_approval") is False,
        "Expected the retained genuine failed source-review audit",
    )
    _require(
        seed.get("schema_version") == SCHEMA
        and seed.get("day") == plan.seed["day"]
        and seed.get("parent_cards_sha256") == plan.seed["parent_cards_sha256"]
        and seed.get("initial_checkpoint", {}).get("sha256")
        == plan.seed["initial_checkpoint"]["sha256"]
        and seed.get("parent_report", {}).get("files_sha256")
        == plan.seed["parent_report"]["files_sha256"]
        and seed.get("source_collection_manifest_sha256")
        == plan.seed["source_collection_manifest_sha256"]
        and seed.get("source_files") == plan.seed["source_files"]
        and set(seed.get("targets", {})) == set(plan.targets)
        and "previous_source_review" not in seed,
        "Failed-native stage has different parent, version, source or target lineage",
    )
    results, usage = _native_output(plan, root, plan.targets, seed, allow_unproposed_errors=True)
    receipts = [
        row.model_dump(mode="json")
        for row in plan.initial.analysis_receipts
        if row.event_id in plan.targets
    ]
    _require(
        _json(_read(root / "native/analysis-receipts.json")) == receipts
        and _json(_read(root / "native/analysis-failures.json")) == [],
        "Failed-native stage does not retain the genuine initial receipt projection",
    )
    for identity in plan.targets:
        old = seed["targets"][identity]
        _require(
            old.get("parent_line_sha256") == plan.seed["targets"][identity]["parent_line_sha256"]
            and old.get("last_issue_ids") == plan.seed["targets"][identity]["last_issue_ids"],
            "Failed-native target differs from the original pending parent issues",
        )
        stem = identity.removeprefix("arxiv:").replace("@", "")
        if (root / (stem + "-proposal.json")).is_file():
            parent = plan.parent_rows[identity][0]
            items, proof = read_source_supplement(
                parent, plan.seed["source_root"], plan.seed["source_files"], old["source"]
            )
            _require(
                _json(_read(root / (stem + "-source.json"))) == proof,
                "Failed-native source proof differs from the pinned raw archive",
            )
            fresh = next(card for card in plan.initial.cards if card.card_id == identity)
            candidate = _proposed_card(fresh, parent, old["analysis_fields"], items)
            proposal = _json(_read(root / (stem + "-proposal.json")))
            _require(
                proposal["proposed_pending_card"] == candidate.model_dump(mode="json"),
                "Failed-native proposal differs from the genuine initial projection",
            )
        if results[identity][0].final_status == "passed":
            _require(
                old == plan.seed["targets"][identity],
                "A failed-stage native pass cannot be reused with a changed proposal",
            )
    cumulative = {
        identity: {
            key: plan.prior_usage[identity][key] + usage[identity][key]
            for key in ("tokens", "tool_calls", "seconds")
        }
        for identity in plan.targets
    }
    return results, cumulative, seed


def _reuse_previous(plan):
    rows, usage, seed = _prior_checkpoint(plan, plan.seed["previous_source_review"], set())
    if "rule_applicability_parent" in plan.seed:
        _require(
            seed["targets"] == plan.seed["targets"],
            "Previous-pending applicability cannot change any original target proposal",
        )
    reused = {}
    for identity, row in rows.items():
        if row[0].final_status == "passed":
            _require(
                seed["targets"][identity] == plan.seed["targets"][identity],
                "A verified source-review result cannot be reused with a changed proposal",
            )
            reused[identity] = row
    plan.reused_rows, plan.previous_usage, plan.previous_rows = reused, usage, rows
    plan.active_targets = tuple(identity for identity in plan.targets if identity not in reused)
    values = plan.projection.model_dump(mode="json")
    subjects = [s for s in plan.projection.subjects if s.subject_id in plan.active_targets]
    events = {e.event_id for s in subjects for e in s.activity_events}
    values.update(
        subjects=[s.model_dump(mode="json") for s in subjects],
        events=[e.model_dump(mode="json") for e in plan.projection.events if e.event_id in events],
        cards=[
            c.model_dump(mode="json")
            for c in plan.projection.cards
            if c.card_id in plan.active_targets
        ],
        evidence=[
            e.model_dump(mode="json")
            for e in plan.projection.evidence
            if e.event_id in plan.active_targets
        ],
        evidence_gaps=[
            e.model_dump(mode="json")
            for e in plan.projection.evidence_gaps
            if e.event_id in plan.active_targets
        ],
        omitted=[
            e.model_dump(mode="json")
            for e in plan.projection.omitted
            if e.event_id in plan.active_targets
        ],
        analysis_receipts=[
            r.model_dump(mode="json")
            for r in plan.projection.analysis_receipts
            if r.event_id in plan.active_targets
        ],
    )
    plan.projection = AnalyzedBatch.model_validate(values)


def _previous_pending_applicability_parent(plan):
    """Use the actual latest sealed pending result, not a false view of the first parent."""
    from sage_vllm_daily.review.policy_applicability import _generic, _official, _sticky

    reference = plan.seed["previous_source_review"]
    binding = plan.seed["rule_applicability_parent"]
    _require(
        isinstance(binding, dict)
        and set(binding)
        == {"mode", "lineage_sha256", "native_cards_sha256", "native_manifest_sha256"}
        and binding["mode"] == "previous_pending"
        and set(reference) == {"path", "sha256"}
        and plan.previous_rows is not None,
        "Applicability needs the latest normal sealed previous-pending stage",
    )
    root = Path(reference["path"]).resolve()
    paths = {
        "lineage_sha256": root / "merged/source-review-lineage.json",
        "native_cards_sha256": root / "native/cards.jsonl",
        "native_manifest_sha256": root / "native/manifest.json",
    }
    _require(
        binding["lineage_sha256"] == reference["sha256"]
        and all(
            plan.snapshots.get(path) == binding[key] == _sha(_read(path))
            for key, path in paths.items()
        ),
        "Previous-pending applicability hashes differ from the verified latest native stage",
    )
    authorization = plan.seed["rule_applicability"]
    _require(
        isinstance(authorization, dict)
        and isinstance(authorization.get("entries"), list)
        and authorization["entries"],
        "Previous-pending applicability needs explicit authorization entries",
    )
    rows = _card_rows(_read(paths["native_cards_sha256"]))
    logs = [
        _json(line) for line in _read(root / "native/review_log.jsonl").splitlines() if line.strip()
    ]
    trace = [
        _json(line) for line in _read(root / "native/trace.jsonl").splitlines() if line.strip()
    ]
    pending, lines = {}, {}
    for entry in authorization["entries"]:
        _require(
            isinstance(entry, dict)
            and set(entry)
            == {
                "card_id",
                "parent_line_sha256",
                "rule_fingerprint",
                "claim",
                "rationale",
                "signal_item",
                "fulltext_context",
            },
            "Invalid previous-pending authorization entry",
        )
        identity = entry.get("card_id")
        _require(
            isinstance(identity, str)
            and identity not in pending
            and identity in plan.active_targets
            and identity in rows
            and rows[identity][1] == plan.previous_rows[identity][1],
            "Applicability may only use a current active native pending row",
        )
        card, line = rows[identity]
        verdict = card.review_history[-1]
        records = [row for row in logs if row.get("card_id") == identity]
        _require(
            card.analysis.relevant is False
            and card.final_status == card.review_status == "escalated"
            and not _sticky(card)
            and not _sticky(plan.parent_rows[identity][0])
            and len(verdict.issues) == 1
            and _generic(verdict.issues[0], entry, identity)
            and len(records) == 1
            and isinstance(records[0].get("review_verdict"), dict),
            "Previous pending needs only its exact generic rule and a real native review",
        )
        native = ReviewVerdict.model_validate(records[0]["review_verdict"])
        checks = [check for check in native.claim_checks if check.field == "relevance"]
        claim = _canonical(
            {"relevant": False, "relevance_reason": card.analysis.relevance_reason}
        ).decode()
        items = {item.item_id: item for item in card.evidence_items}
        refs = checks[0].evidence_item_ids if len(checks) == 1 else []
        _require(
            all(
                isinstance(entry.get(key), dict) and isinstance(entry[key].get("item_id"), str)
                for key in ("signal_item", "fulltext_context")
            ),
            "Previous-pending authorization needs exact source identities",
        )
        identifier = card.event.arxiv_id + card.event.version
        calls = [
            row
            for row in trace
            if row.get("card_id") == identity
            and row.get("kind") == "llm"
            and row.get("node") == "ReviewAgentNode"
            and row.get("role") == "review"
            and row.get("status") == "validated"
            and row.get("model") == card.model
            and row.get("round") == native.round
            and type(row.get("tokens")) is int
            and row["tokens"] > 0
        ]
        _require(
            native.card_id == identity
            and native.round == card.round == 1
            and native.decision in {"pass", "revise"}
            and (not native.issues or native.issues == verdict.issues)
            and native.claim_checks == verdict.claim_checks
            and len(checks) == 1
            and checks[0].claim == claim
            and checks[0].verdict == "supported"
            and refs
            and len(refs) == len(set(refs))
            and len(items) == len(card.evidence_items)
            and {entry["signal_item"]["item_id"], entry["fulltext_context"]["item_id"]} <= set(refs)
            and set(refs) <= items.keys()
            and all(_official(items[key], identifier) for key in refs)
            and any(items[key].source_type == "arxiv_abstract" for key in refs)
            and any(_official(items[key], identifier, fulltext=True) for key in refs)
            and calls,
            "Previous pending lacks its same-stage native supported-false source check",
        )
        pending[identity], lines[identity] = card, _sha(line)
    return pending, lines, binding["native_cards_sha256"], binding["native_manifest_sha256"]


def _applicability(plan, log_path):
    if "rule_applicability" not in plan.seed:
        return None
    from sage_vllm_daily.review.policy_applicability import PaperRuleApplicability

    if "rule_applicability_parent" in plan.seed:
        pending, lines, cards_sha, manifest_sha = _previous_pending_applicability_parent(plan)
    else:
        pending = {identity: plan.parent_rows[identity][0] for identity in plan.targets}
        lines = {
            identity: plan.seed["targets"][identity]["parent_line_sha256"]
            for identity in plan.targets
        }
        cards_sha = plan.seed["parent_cards_sha256"]
        manifest_sha = plan.seed["parent_report"]["files_sha256"]["daily-report/manifest.json"]
    return PaperRuleApplicability.from_authorization(
        plan.seed["rule_applicability"],
        parent_cards_sha256=cards_sha,
        parent_report_manifest_sha256=manifest_sha,
        pending_cards=pending,
        parent_line_sha256=lines,
        source_items=plan.source_items,
        log_path=log_path,
    )


def _write(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def _unchanged(plan):
    _require(
        all(_sha(_read(path)) == digest for path, digest in plan.snapshots.items()),
        "Source-review parent or source input changed during the stage",
    )


class _ExpertProposal:
    def __init__(self, plan, output, run_id):
        self.plan, self.output, self.run_id, self.done = plan, output, run_id, set()

    def __call__(self, message):
        _require(
            message.run_id == self.run_id
            and message.round == 1
            and message.card.card_id in self.plan.targets
            and message.card.card_id not in self.done
            and not message.card.review_history
            and message.card.final_status == "pending",
            "Expert source proposal requires one genuine initial first round",
        )
        _unchanged(self.plan)
        identity = message.card.card_id
        parent = self.plan.parent_rows[identity][0]
        target = self.plan.seed["targets"][identity]
        before = message.card.model_dump(mode="json")
        budget_before = dict(message.budget.used)
        # Match the historical source adapter's two archive lookup operations.
        message.budget.before_tool()
        message.budget.before_tool()
        message.card = _proposed_card(
            message.card, parent, target["analysis_fields"], self.plan.source_items[identity]
        )
        stem = identity.removeprefix("arxiv:").replace("@", "")
        proof_path = self.output / (stem + "-source.json")
        _write(proof_path, self.plan.source_proofs[identity])
        proposal = {
            "schema_version": "source-review-expert-proposal/1",
            "card_id": identity,
            "parent_line_sha256": target["parent_line_sha256"],
            "actual_prior_issues": [
                issue.model_dump(mode="json") for issue in parent.review_history[-1].issues
            ],
            "analysis_fields": target["analysis_fields"],
            "source_refs": target["source_refs"],
            "inherited_parent_evidence": [
                item.model_dump(mode="json") for item in parent.evidence_items
            ],
            "fresh_initial_before": before,
            "proposed_pending_card": message.card.model_dump(mode="json"),
            "budget_before": budget_before,
            "budget_after_source": dict(message.budget.used),
            "native_approval": False,
            "research_model_requests": 0,
            "analysis_source_disclosure": "Genuine initial LLM origin with an explicit expert field proposal; no new initial analysis.",
        }
        proposal_path = self.output / (stem + "-proposal.json")
        _write(proposal_path, proposal)
        message.record["added_evidence"] = [
            item.model_dump(mode="json") for item in self.plan.source_items[identity]
        ]
        message.record["source_review_proposal"] = {
            "path": proposal_path.name,
            "sha256": _sha(proposal_path.read_bytes()),
        }
        message.context.batch["trace"].record(
            node="SourceReviewExpertProposal",
            kind="expert_analysis_patch",
            card_id=identity,
            round=1,
            status="proposed",
            source_sha256=_sha(proof_path.read_bytes()),
            research_model_requests=0,
        )
        self.done.add(identity)


def _run_native(plan, output, config):
    from sage.foundation import BatchFunction
    from sage.runtime import LocalEnvironment, StopSignal

    from sage_vllm_daily.operators.report.save import SaveRun
    from sage_vllm_daily.orchestration.report import build_report_stage
    from sage_vllm_daily.orchestration.review import build_card_review_graph
    from sage_vllm_daily.reporting import ReportProfile
    from sage_vllm_daily.runtime.card import CardGraphResources, GraphTrace

    run_id = uuid4().hex[:12]
    batch = plan.projection.apply_to()
    batch["trace"], batch["budgets"] = GraphTrace(), {}
    profile = ReportProfile.inference()
    applicability = _applicability(plan, output / "rule-applicability.jsonl")

    class InitialProjection(BatchFunction):
        def __init__(self, value):
            super().__init__()
            self.value = value

        def execute(self):
            if self.value is None:
                return StopSignal("source-review-initial-projection-complete")
            value, self.value = self.value, None
            return value

    env, resources = LocalEnvironment("source-review-" + run_id), CardGraphResources()
    metadata = {
        "run_id": run_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "report_date": plan.seed["day"],
        "timezone": "Asia/Shanghai",
        "mode": "live_initial_projection_expert_proposal_then_native_review",
        "source_mode": "genuine_initial_review_scope_projection_not_new_initial_analysis",
        "source_sha256": plan.seed["initial_checkpoint"]["sha256"],
        "model": config.model,
        "base_url": config.base_url,
        "review_guard": GUARD.model_dump(mode="json"),
        "source_review_seed_sha256": _sha(_canonical(plan.seed)),
        "initial_receipts_are_inherited_projection": True,
        "research_model_requests": 0,
        "daily_report_synthesis_invoked": False,
        "kimi_or_summary_invoked": False,
    }
    try:
        reviewed = build_card_review_graph(
            env,
            env.from_batch(InitialProjection, batch),
            run_id,
            GUARD,
            config=config,
            as_of=plan.projection.evidence_as_of,
            resources=resources,
            profile=profile,
            targeted_rework=True,
            defer_reader_rework=False,
            before_first_review_hook=_ExpertProposal(plan, output, run_id),
            rule_applicability=applicability,
        )
        build_report_stage(
            reviewed, date.fromisoformat(plan.seed["day"]), False, GUARD, profile=profile
        ).sink(SaveRun, output / "native", metadata)
        env.submit(autostop=True)
    finally:
        try:
            resources.close()
        finally:
            env.close()
    _require(
        (output / "native/manifest.json").is_file(), "Native source-review SaveRun output missing"
    )
    return output / "native"


def resume_source_review(
    parent_cards,
    initial_checkpoint,
    parent_report,
    source_collection,
    review_seed,
    output_root,
    config,
):
    """Return a new merged/cards.jsonl; no input or daily model state is rewritten."""
    plan = validate_source_review(
        parent_cards, initial_checkpoint, parent_report, source_collection, review_seed, config
    )
    requested_output = Path(output_root)
    _require(
        not any(path.is_symlink() for path in (requested_output, *requested_output.parents)),
        "Source-review output has a symlink ancestor",
    )
    output = requested_output.resolve()
    staging = output.with_name(output.name + ".pending")
    _require(not output.exists() and not staging.exists(), "Source-review output must be new")
    _require(
        not any(
            output.is_relative_to(root)
            for root in (
                plan.parent_report,
                Path(source_collection).resolve(),
                Path(plan.seed["source_root"]).resolve(),
                Path(initial_checkpoint).resolve().parent,
            )
        ),
        "Source-review output must be separate from its inputs",
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    staging.mkdir(exist_ok=False)
    _write(staging / "seed.json", plan.seed)
    try:
        if "previous_source_review" in plan.seed:
            _write(
                staging / "previous-source-review.json",
                {
                    "schema_version": "source-review-previous-stage/1",
                    "reference": plan.seed["previous_source_review"],
                    "previous_cumulative_usage": plan.previous_usage,
                    "reused_native_line_sha256": {
                        identity: _sha(row[1]) for identity, row in plan.reused_rows.items()
                    },
                    "pending_targets": list(plan.active_targets),
                    "new_approval_granted": False,
                },
            )
        native = _run_native(plan, staging, config) if plan.active_targets else None
        _unchanged(plan)
        new_results, new_usage = (
            _native_output(plan, staging, plan.active_targets) if native else ({}, {})
        )
        results = {
            identity: (new_results | plan.reused_rows)[identity] for identity in plan.targets
        }
        stage_usage = {
            identity: new_usage.get(identity, {"tokens": 0, "tool_calls": 0, "seconds": 0.0})
            for identity in plan.targets
        }
        merged = staging / "merged"
        merged.mkdir()
        merged_raw = b"".join(
            results[identity][1] if identity in results else line
            for identity, (_, line) in plan.parent_rows.items()
        )
        (merged / "cards.jsonl").write_bytes(merged_raw)
        inventory = copy.deepcopy(plan.inventory)
        inventory["cards_sha256"] = _sha(merged_raw)
        _write(merged / "pr-inventory.json", inventory)
        for name in ("analysis-receipts.json", "analysis-failures.json"):
            shutil.copyfile(plan.parent_report / name, merged / name)
        writer = plan.parent_report / "writing-audit.json"
        if writer.is_file():
            old_writer = _json(_read(writer))
            _write(
                merged / "writing-audit.json",
                [row for row in old_writer if row.get("card_id") not in plan.targets],
            )
        preserved = staging / "parent"
        preserved.mkdir()
        for path, digest in plan.snapshots.items():
            if path.is_relative_to(plan.parent_report):
                relative = path.relative_to(plan.parent_report)
            elif path == Path(plan.seed["initial_checkpoint"]["path"]).resolve():
                relative = Path("initial-analysis.json")
            else:
                continue
            target = preserved / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            _require(_sha(target.read_bytes()) == digest, "Parent preservation fingerprint differs")
        shutil.copyfile(parent_cards, preserved / "cards.jsonl")
        lineage = {
            "schema_version": SCHEMA,
            "day": plan.seed["day"],
            "seed_sha256": _sha(_canonical(plan.seed)),
            "parent_cards_sha256": plan.seed["parent_cards_sha256"],
            "initial_checkpoint_sha256": plan.seed["initial_checkpoint"]["sha256"],
            "initial_analysis_fingerprint": plan.initial.analysis_fingerprint,
            "source_collection_manifest_sha256": plan.seed["source_collection_manifest_sha256"],
            "targets": list(plan.targets),
            "reviewed_targets": list(plan.active_targets),
            "reused_targets": list(plan.reused_rows),
            "previous_source_review": plan.seed.get("previous_source_review"),
            "original_card_count": len(plan.parent_rows),
            "protected_line_sha256": {
                identity: _sha(line)
                for identity, (_, line) in plan.parent_rows.items()
                if identity not in results
            },
            "native_cards_sha256": _sha((native / "cards.jsonl").read_bytes()) if native else None,
            "merged_cards_sha256": _sha(merged_raw),
            "prior_usage": plan.prior_usage,
            "previous_cumulative_usage": plan.previous_usage,
            "stage_usage": stage_usage,
            "cumulative_usage": {
                identity: {
                    key: plan.previous_usage[identity][key] + stage_usage[identity][key]
                    for key in ("tokens", "tool_calls", "seconds")
                }
                for identity in plan.targets
            },
            "outcomes": {
                identity: {
                    "final_status": card.final_status,
                    "review_status": card.review_status,
                    "relevant": card.analysis.relevant,
                }
                for identity, (card, _) in results.items()
            },
            "new_initial_analysis_requests": 0,
            "native_initial_receipts_relabelled": False,
            "model_state_opened_or_modified": False,
            "kimi_or_summary_invoked": False,
            "expert_or_publication_approval_granted": False,
            "files_sha256": {
                path.relative_to(staging).as_posix(): _sha(_read(path))
                for path in staging.rglob("*")
                if path.is_file()
            },
        }
        if "rule_applicability_parent" in plan.seed:
            lineage["rule_applicability_parent"] = plan.seed["rule_applicability_parent"]
        _write(merged / "source-review-lineage.json", lineage)
        _unchanged(plan)
    except Exception as error:
        _write(
            staging / "failure.json",
            {
                "schema_version": SCHEMA,
                "status": "failed_unapproved",
                "error_type": type(error).__name__,
                "native_approval": False,
            },
        )
        raise SourceReviewError(
            "Source-review stage failed; original inputs and failure audit retained"
        ) from error
    staging.rename(output)
    result_path = output / "merged/cards.jsonl"
    pending_ids = [
        identity for identity, (card, _) in results.items() if card.final_status != "passed"
    ]
    if pending_ids:
        raise SourceReviewPending(result_path, pending_ids)
    return result_path
