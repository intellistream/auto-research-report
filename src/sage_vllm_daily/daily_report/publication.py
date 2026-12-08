"""Independent, evidence-bound publication receipts; upstream Cards are read-only.

These contracts record validator results, not new semantic judgements. A caller
must explicitly reconcile every historical blocking alert against current reader
evidence. Neither a Card escalation nor a bare reader ``verified`` grants release.
"""

import copy
import json
from enum import Enum
from typing import Literal

from pydantic import ConfigDict, Field, StrictBool

from sage_vllm_daily.contracts.base import Contract, NonEmptyText
from sage_vllm_daily.daily_report.reader import FIELDS, reader_source_hash

READER_VALIDATOR_VERSION = "reader-publication/1"
DisplayField = Literal["title_zh", "problem", "optimization", "effects_and_limits"]


class FrozenContract(Contract):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DiagnosticCategory(str, Enum):
    FORMAT = "format"
    BINDING = "binding"
    EVIDENCE_GAP = "evidence_gap"
    FACT_CONFLICT = "fact_conflict"
    RUNTIME_BUDGET = "runtime_budget"


class Diagnostic(FrozenContract):
    code: NonEmptyText
    category: DiagnosticCategory
    recognized: StrictBool = True


_CATEGORIES = {
    "format": DiagnosticCategory.FORMAT,
    "reader_review_wire_shape": DiagnosticCategory.FORMAT,
    "reader_review_protocol": DiagnosticCategory.FORMAT,
    "reader_review_rate_limited": DiagnosticCategory.RUNTIME_BUDGET,
    "reader_review_model_unavailable": DiagnosticCategory.RUNTIME_BUDGET,
    "reader_fields_or_sources_missing": DiagnosticCategory.EVIDENCE_GAP,
    "binding": DiagnosticCategory.BINDING,
    "unanchored_repair": DiagnosticCategory.BINDING,
    "no_progress": DiagnosticCategory.BINDING,
    "oscillation": DiagnosticCategory.BINDING,
    "source_bound_reader_rework": DiagnosticCategory.BINDING,
    "reader_review_disjoint_display_spans": DiagnosticCategory.BINDING,
    "reader_review_unknown_display_span": DiagnosticCategory.BINDING,
    "reader_review_unknown_span": DiagnosticCategory.BINDING,
    "reader_review_source_mismatch": DiagnosticCategory.BINDING,
    "reader_required_facts_mismatch": DiagnosticCategory.BINDING,
    "reader_native_validation_failed": DiagnosticCategory.BINDING,
    "reader_review_headline_actions": DiagnosticCategory.BINDING,
    "reader_review_headline_method_refs": DiagnosticCategory.BINDING,
    "reader_review_headline_overlapping_refs": DiagnosticCategory.BINDING,
    "reader_review_prior_claims_missing_or_extra": DiagnosticCategory.BINDING,
    "reader_review_prior_claim_unanchored_display": DiagnosticCategory.BINDING,
    "reader_review_prior_claim_unanchored_correction": DiagnosticCategory.EVIDENCE_GAP,
    "reader_citation_repair_scope": DiagnosticCategory.BINDING,
    "reader_evidence_plan_source_mismatch": DiagnosticCategory.BINDING,
    "reader_evidence_plan_binding": DiagnosticCategory.BINDING,
    "reader_citation_repair_shape": DiagnosticCategory.FORMAT,
    "reader_evidence_plan_shape": DiagnosticCategory.FORMAT,
    "reader_review_fields": DiagnosticCategory.FORMAT,
    "reader_evidence_duplicate_fact": DiagnosticCategory.FORMAT,
    "reader_review_result": DiagnosticCategory.EVIDENCE_GAP,
    "reader_review_unanchored_field": DiagnosticCategory.EVIDENCE_GAP,
    "reader_evidence_unanchored_number": DiagnosticCategory.EVIDENCE_GAP,
    "reader_evidence_unrepairable": DiagnosticCategory.EVIDENCE_GAP,
    "reader_review_metric_fact": DiagnosticCategory.FACT_CONFLICT,
    "reader_citation_repair_budget": DiagnosticCategory.RUNTIME_BUDGET,
    "evidence_gap": DiagnosticCategory.EVIDENCE_GAP,
    "unsupported": DiagnosticCategory.EVIDENCE_GAP,
    "condition_missing": DiagnosticCategory.EVIDENCE_GAP,
    "search_exhausted": DiagnosticCategory.EVIDENCE_GAP,
    "fact_conflict": DiagnosticCategory.FACT_CONFLICT,
    "number_mismatch": DiagnosticCategory.FACT_CONFLICT,
    "overclaim": DiagnosticCategory.FACT_CONFLICT,
    "relevance_disputed": DiagnosticCategory.FACT_CONFLICT,
    "runtime_budget": DiagnosticCategory.RUNTIME_BUDGET,
    "node_error": DiagnosticCategory.RUNTIME_BUDGET,
    "budget": DiagnosticCategory.RUNTIME_BUDGET,
    "max_rounds": DiagnosticCategory.RUNTIME_BUDGET,
}


def map_diagnostic(reason: str) -> Diagnostic:
    """Closed whitelist: an unknown code stays visible and requires human review."""
    code = reason.split(":", 1)[0].strip() if isinstance(reason, str) else "unknown"
    code = code or "unknown"
    return Diagnostic(
        code=code,
        category=_CATEGORIES.get(code, DiagnosticCategory.BINDING),
        recognized=code in _CATEGORIES,
    )


class ResolutionStatus(str, Enum):
    RESOLVED = "resolved_by_reader_evidence"
    APPLICABLE = "still_applicable"
    UNRESOLVED = "unresolved"


class EvidenceAnchor(FrozenContract):
    source_id: NonEmptyText
    quote: NonEmptyText
    start: int = Field(ge=0, strict=True)
    end: int = Field(gt=0, strict=True)

    def matches(self, sources):
        text = sources.get(self.source_id, "")
        return self.start < self.end <= len(text) and text[self.start : self.end] == self.quote


class DisplayAnchor(FrozenContract):
    field: DisplayField
    quote: NonEmptyText
    start: int = Field(ge=0, strict=True)
    end: int = Field(gt=0, strict=True)

    def matches(self, fields):
        text = fields.get(self.field) or ""
        return self.start < self.end <= len(text) and text[self.start : self.end] == self.quote


class ClaimCheck(FrozenContract):
    check_id: NonEmptyText
    kind: Literal["field", "key_fact"]
    claim: NonEmptyText
    verdict: Literal["supported", "failed", "unverified"]
    category: DiagnosticCategory | None = None
    evidence: tuple[EvidenceAnchor, ...] = ()
    display: tuple[DisplayAnchor, ...] = ()
    resolution: ResolutionStatus = ResolutionStatus.UNRESOLVED


class UpstreamAlert(FrozenContract):
    alert_id: NonEmptyText
    diagnostic: Diagnostic
    field: str = ""
    claim: str = ""


class AlertResolution(FrozenContract):
    alert_id: NonEmptyText
    status: ResolutionStatus
    basis: Literal["reader_evidence", "not_in_display"] = "reader_evidence"
    claim_check_ids: tuple[NonEmptyText, ...] = ()
    reason: str = ""


class UpstreamResolutionReply(FrozenContract):
    source_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    fields_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    upstream_history_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    upstream_resolutions: tuple[AlertResolution, ...]


def _card_json(card):
    if card is None:
        return "null"
    value = card.model_dump(mode="json") if hasattr(card, "model_dump") else card
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def upstream_history_hash(card) -> str:
    """Bind externally supplied alert resolutions to this complete upstream Card."""
    return reader_source_hash(json.loads(_card_json(card)))


def upstream_alerts(card) -> tuple[UpstreamAlert, ...]:
    """Keep every blocking occurrence, including earlier rounds and stop reasons."""
    value = json.loads(_card_json(card)) or {}
    alerts = []
    for index, review in enumerate(value.get("review_history", ()), 1):
        prefix = f"review:{index}"
        if reason := review.get("escalate_reason"):
            alerts.append(
                UpstreamAlert(alert_id=prefix + ":stop", diagnostic=map_diagnostic(reason))
            )
        for issue_index, issue in enumerate(review.get("issues", ()), 1):
            if issue.get("severity") == "minor":
                continue
            alerts.append(
                UpstreamAlert(
                    alert_id=f"{prefix}:issue:{issue_index}",
                    diagnostic=map_diagnostic(issue.get("issue_type", "unknown")),
                    field=issue.get("field", ""),
                    claim=issue.get("claim", ""),
                )
            )
        for check_index, check in enumerate(review.get("claim_checks", ()), 1):
            if check.get("verdict") != "unsupported":
                continue
            alerts.append(
                UpstreamAlert(
                    alert_id=f"{prefix}:claim:{check_index}",
                    diagnostic=map_diagnostic("unsupported"),
                    field=check.get("field", ""),
                    claim=check.get("claim", ""),
                )
            )
    if value.get("final_status") == "escalated" and not alerts:
        alerts.append(
            UpstreamAlert(alert_id="upstream:unexplained", diagnostic=map_diagnostic("unknown"))
        )
    return tuple(alerts)


class ReaderReceipt(FrozenContract):
    schema_version: Literal["reader-receipt/1"] = "reader-receipt/1"
    status: Literal["verified", "needs_revision", "unverified"]
    source_hash: str = ""
    fields_hash: str = ""
    validator_version: str = ""
    claim_checks: tuple[ClaimCheck, ...] = ()
    upstream_alerts: tuple[UpstreamAlert, ...] = ()
    upstream_resolutions: tuple[AlertResolution, ...] = ()
    # A string makes even nested upstream state immutable. The original input
    # bytes remain archived separately by orchestration, without reserialization.
    upstream_card_json: str = "null"
    diagnostics: tuple[Diagnostic, ...] = ()


class PublicationStatus(str, Enum):
    READY = "ready"
    RETRYABLE = "retryable"
    EXPERT_REQUIRED = "expert_required"
    BLOCKED = "blocked"


class PublicationDecision(FrozenContract):
    item_id: NonEmptyText
    status: PublicationStatus
    categories: tuple[DiagnosticCategory, ...] = ()
    reasons: tuple[NonEmptyText, ...] = ()
    unresolved_alert_ids: tuple[NonEmptyText, ...] = ()


class IssuePublicationStatus(str, Enum):
    READY = "ready"
    PARTIAL = "partial"
    BLOCKED = "blocked"


class IssuePublicationDecision(FrozenContract):
    schema_version: Literal["publication-decision/1"] = "publication-decision/1"
    status: IssuePublicationStatus = IssuePublicationStatus.BLOCKED
    ready_items: tuple[PublicationDecision, ...] = ()
    expert_required_items: tuple[PublicationDecision, ...] = ()
    retryable_items: tuple[PublicationDecision, ...] = ()
    blocked_items: tuple[PublicationDecision, ...] = ()

    @property
    def missing_items(self):
        return self.expert_required_items + self.retryable_items + self.blocked_items


def aggregate_publication(decisions) -> IssuePublicationDecision:
    decisions = tuple(decisions)
    if len({row.item_id for row in decisions}) != len(decisions):
        raise ValueError("Duplicate publication item")
    ready = sum(row.status == PublicationStatus.READY for row in decisions)
    return IssuePublicationDecision(
        status=IssuePublicationStatus.READY
        if ready and ready == len(decisions)
        else IssuePublicationStatus.PARTIAL
        if ready
        else IssuePublicationStatus.BLOCKED,
        **{
            status.value + "_items": tuple(row for row in decisions if row.status == status)
            for status in PublicationStatus
        },
    )


def project_candidate_outcomes(outcomes, publication, *, item_ids_by_work=None):
    """The output ledger grants inclusion only to a current READY decision."""
    ready = {row.item_id for row in publication.ready_items} if publication else set()
    missing = {row.item_id: row for row in publication.missing_items} if publication else {}
    projected = []
    for row in outcomes:
        if row.status == "excluded":
            projected.append(row)
            continue
        work_id = f"github:{row.candidate.repository}#{row.candidate.pr_number}"
        identity = row.candidate.event_id or (item_ids_by_work or {}).get(work_id, work_id)
        if identity in ready:
            update = {"status": "included", "reason": "已按归档原文完成读者稿核对并入稿"}
        else:
            decision = missing.get(identity)
            detail = decision.status.value if decision else "blocked"
            update = {"status": "pending", "reason": "读者稿放行待完成：" + detail}
        projected.append(row.model_copy(update=update))
    return projected


_ALERT_FIELDS = {
    "problem": {"problem"},
    "mechanism": {"optimization"},
    "performance": {"effects_and_limits"},
    "conditions": {"optimization", "effects_and_limits"},
    "limitations": {"effects_and_limits"},
    "format": set(FIELDS),
}


def decide_publication(
    item_id,
    receipt,
    fields,
    sources,
    *,
    upstream_card=None,
    validator_version=READER_VALIDATOR_VERSION,
    failure=None,
) -> PublicationDecision:
    """Recheck against *actual final* fields, sources and the current validator.

    Integrity failures take precedence. Without a usable receipt, a budget-only
    failure is retryable; unresolved factual or unknown diagnostics need experts.
    """
    alerts = upstream_alerts(upstream_card)
    diagnostics = [alert.diagnostic for alert in alerts]
    if failure is not None:
        diagnostics.append(map_diagnostic(failure))

    def result(status, reasons, categories=(), unresolved=()):
        return PublicationDecision(
            item_id=item_id,
            status=status,
            reasons=tuple(dict.fromkeys(reasons)),
            categories=tuple(dict.fromkeys(categories)),
            unresolved_alert_ids=tuple(unresolved),
        )

    if receipt is not None:
        if not isinstance(receipt, ReaderReceipt):
            try:
                receipt = ReaderReceipt.model_validate(receipt)
            except ValueError:
                return result(
                    PublicationStatus.BLOCKED,
                    ["invalid_reader_receipt"],
                    [DiagnosticCategory.FORMAT],
                )
        mismatches = []
        if (
            not sources
            or not receipt.source_hash
            or receipt.source_hash != reader_source_hash(sources)
        ):
            mismatches.append("source_hash_mismatch")
        if set(fields) != set(FIELDS) or any(
            not isinstance(text, str) or not text.strip() for text in fields.values()
        ):
            mismatches.append("display_fields_incomplete")
        if not receipt.fields_hash or receipt.fields_hash != reader_source_hash(fields):
            mismatches.append("fields_hash_mismatch")
        if (
            not validator_version
            or not receipt.validator_version
            or receipt.validator_version != validator_version
        ):
            mismatches.append("validator_version_mismatch")
        if (
            receipt.upstream_card_json != _card_json(upstream_card)
            or receipt.upstream_alerts != alerts
        ):
            mismatches.append("upstream_history_mismatch")
        if mismatches:
            return result(PublicationStatus.BLOCKED, mismatches, [DiagnosticCategory.BINDING])

    # An interrupted one-shot review makes no factual decision. Keep all old
    # alerts unresolved and retain their categories, while allowing a later
    # explicitly authorised attempt. This never grants publication authority.
    if (
        failure is not None
        and map_diagnostic(failure).category == DiagnosticCategory.RUNTIME_BUDGET
        and (receipt is None or receipt.status == "unverified")
    ):
        return result(
            PublicationStatus.RETRYABLE,
            [failure, "reader_not_verified"],
            [row.category for row in diagnostics],
            [a.alert_id for a in alerts],
        )

    if receipt is None:
        categories = [row.category for row in diagnostics]
        status = (
            PublicationStatus.EXPERT_REQUIRED
            if any(
                not row.recognized or row.category == DiagnosticCategory.FACT_CONFLICT
                for row in diagnostics
            )
            else PublicationStatus.RETRYABLE
            if categories and set(categories) == {DiagnosticCategory.RUNTIME_BUDGET}
            else PublicationStatus.BLOCKED
        )
        return result(
            status,
            ["reader_receipt_missing"],
            categories or [DiagnosticCategory.EVIDENCE_GAP],
            [a.alert_id for a in alerts],
        )

    reasons, categories, unresolved = [], [], []
    expert = False

    def block(reason, category, *, manual=False):
        nonlocal expert
        reasons.append(reason)
        categories.append(category)
        expert |= manual or category == DiagnosticCategory.FACT_CONFLICT

    checks = {check.check_id: check for check in receipt.claim_checks}
    if len(checks) != len(receipt.claim_checks):
        block("duplicate_claim_check", DiagnosticCategory.BINDING)
    supported = {}
    for check in receipt.claim_checks:
        category = check.category or DiagnosticCategory.EVIDENCE_GAP
        if (
            check.verdict != "supported"
            or check.category is not None
            or check.resolution != ResolutionStatus.RESOLVED
        ):
            block("claim_not_supported:" + check.check_id, category)
        elif not check.evidence or not all(ref.matches(sources) for ref in check.evidence):
            block("claim_evidence_invalid:" + check.check_id, DiagnosticCategory.EVIDENCE_GAP)
        elif not check.display or not all(ref.matches(fields) for ref in check.display):
            block("claim_display_invalid:" + check.check_id, DiagnosticCategory.BINDING)
        elif len(set((ref.field, ref.start, ref.end) for ref in check.display)) != len(
            check.display
        ) or (len(check.display) > 1 and len({ref.source_id for ref in check.evidence}) != 1):
            block("claim_multispan_invalid:" + check.check_id, DiagnosticCategory.BINDING)
        else:
            from sage_vllm_daily.daily_report.reader_delivery import (
                ReaderReviewProtocol,
                _validate_display_evidence,
                _validate_independent_display,
            )

            try:
                citations = [r.model_dump() for r in check.evidence]
                if len(check.display) > 1:
                    _validate_independent_display(
                        [{**ref.model_dump(), "citations": citations} for ref in check.display],
                        fields,
                        sources,
                    )
                else:
                    _validate_display_evidence(check.display[0].quote, citations, sources)
                _validate_display_evidence(check.claim, citations, sources)
            except ReaderReviewProtocol as error:
                diagnostic = map_diagnostic(str(error))
                reason = (
                    "claim_multispan_invalid"
                    if diagnostic.category == DiagnosticCategory.BINDING
                    else diagnostic.code
                )
                block(reason + ":" + check.check_id, diagnostic.category)
            else:
                supported[check.check_id] = check
    covered = {
        check.display[0].field
        for check in supported.values()
        if check.kind == "field"
        and len(check.display) == 1
        and check.display[0].start == 0
        and check.claim == check.display[0].quote == fields[check.display[0].field]
        and check.display[0].end == len(check.claim)
    }
    if covered != set(FIELDS):
        block("display_claim_coverage_incomplete", DiagnosticCategory.EVIDENCE_GAP)
    if not any(check.kind == "key_fact" for check in supported.values()):
        block("key_fact_coverage_incomplete", DiagnosticCategory.EVIDENCE_GAP)
    resolutions = {row.alert_id: row for row in receipt.upstream_resolutions}
    if len(resolutions) != len(receipt.upstream_resolutions) or resolutions.keys() - {
        a.alert_id for a in alerts
    }:
        block("upstream_resolution_scope_invalid", DiagnosticCategory.BINDING)
    for alert in alerts:
        resolution = resolutions.get(alert.alert_id)
        linked = (
            [supported[key] for key in resolution.claim_check_ids if key in supported]
            if resolution
            else []
        )
        covered = {ref.field for check in linked for ref in check.display}
        required = _ALERT_FIELDS.get(alert.field, set(FIELDS))
        resolved = (
            alert.diagnostic.recognized
            and resolution is not None
            and resolution.status == ResolutionStatus.RESOLVED
            and bool(resolution.reason.strip())
            and bool(linked)
            and len(linked) == len(set(resolution.claim_check_ids))
            and set(resolution.claim_check_ids) <= supported.keys()
            and required <= covered
        )
        if resolved and resolution.basis == "not_in_display":
            resolved = bool(alert.claim.strip()) and all(
                alert.claim not in text for text in fields.values()
            )
        if not resolved:
            unresolved.append(alert.alert_id)
            block(
                "upstream_alert_unresolved:" + alert.alert_id,
                alert.diagnostic.category,
                manual=not alert.diagnostic.recognized,
            )
    for diagnostic in receipt.diagnostics:
        block(diagnostic.code, diagnostic.category, manual=not diagnostic.recognized)
    if failure is not None:
        diagnostic = map_diagnostic(failure)
        block(diagnostic.code, diagnostic.category, manual=not diagnostic.recognized)
    if receipt.status != "verified":
        reasons.append("reader_not_verified")
    if expert:
        status = PublicationStatus.EXPERT_REQUIRED
    elif reasons:
        status = (
            PublicationStatus.RETRYABLE
            if categories and set(categories) == {DiagnosticCategory.RUNTIME_BUDGET}
            else PublicationStatus.BLOCKED
        )
    else:
        status = PublicationStatus.READY
    return result(status, reasons, categories, unresolved)


def receipt_from_native(native, fields, sources, *, upstream_card=None) -> ReaderReceipt:
    """Adapt a native validator result without editing it or inventing resolutions.

    Old receipts remain readable; a missing version is deliberately not release
    authority. New reviews supply explicit ``upstream_resolutions`` bound to the
    current history hash. Missing evidence offsets can be uniquely re-anchored.
    """
    from sage_vllm_daily.daily_report.reader_delivery import (
        ReaderReviewProtocol,
        reanchor_evidence,
        replay_reader_review,
    )

    diagnostics = []
    # Rebind only absent locators on a copy. Existing offsets are checked by the
    # native replay and contract guards; they are never silently relocated.
    native = copy.deepcopy(native)
    if native.get("status") == "unverified" and native.get("reason"):
        diagnostics.append(map_diagnostic(native["reason"]))
    rows = [*native.get("fields", {}).values(), *native.get("key_facts", ())]
    rows += [
        anchor for row in native.get("key_facts", ()) for anchor in row.get("display_anchors", ())
    ]
    for row in rows:
        bound = []
        for ref in row.get("citations", ()):
            if "start" in ref and "end" in ref:
                bound.append(ref)
                continue
            try:
                bound.append(reanchor_evidence(ref, sources))
            except ReaderReviewProtocol as error:
                diagnostics.append(map_diagnostic(str(error)))
        row["citations"] = bound
    if native.get("status") == "verified":
        try:
            replay_reader_review(native, fields, sources, current_provenance_check=True)
        except ReaderReviewProtocol as error:
            diagnostics.append(map_diagnostic(str(error)))
        except (KeyError, TypeError, ValueError):
            # Explicit field/fact failures are already classified below. Keep
            # additional native rejection visible when those verdicts claim pass.
            if all(row.get("ok") is True for row in native.get("fields", {}).values()) and all(
                row.get("present") is True for row in native.get("key_facts", ())
            ):
                diagnostics.append(map_diagnostic("reader_native_validation_failed"))
    if not native.get("key_facts"):
        diagnostics.append(map_diagnostic("evidence_gap"))
    if native.get("upstream_resolutions") and native.get(
        "upstream_history_hash"
    ) != upstream_history_hash(upstream_card):
        diagnostics.append(map_diagnostic("binding"))
    checks = []
    for field in FIELDS:
        row = native.get("fields", {}).get(field, {})
        if row.get("ok") is True and row.get("diagnostic_code"):
            diagnostics.append(map_diagnostic(row["diagnostic_code"]))
        if row.get("ok") is not True and "diagnostic_code" in row:
            diagnostic = map_diagnostic(row["diagnostic_code"])
            if not diagnostic.recognized:
                diagnostics.append(diagnostic)
        text = fields.get(field) or ""
        checks.append(
            ClaimCheck(
                check_id="field:" + field,
                kind="field",
                claim=text or field,
                verdict="supported" if row.get("ok") is True else "failed",
                category=None
                if row.get("ok") is True
                else map_diagnostic(row.get("diagnostic_code", "unsupported")).category,
                evidence=tuple(
                    EvidenceAnchor.model_validate(ref) for ref in row.get("citations", ())
                ),
                display=(DisplayAnchor(field=field, quote=text, start=0, end=len(text)),)
                if text
                else (),
                resolution=ResolutionStatus.RESOLVED
                if row.get("ok") is True
                else ResolutionStatus.APPLICABLE,
            )
        )
    for index, row in enumerate(native.get("key_facts", ()), 1):
        field, quote = row.get("display_field"), row.get("display_quote")
        text = fields.get(field) or ""
        start = text.find(quote) if quote else -1
        anchors = row.get("display_anchors")
        display = (
            tuple(
                DisplayAnchor.model_validate({k: v for k, v in a.items() if k != "citations"})
                for a in anchors
            )
            if anchors is not None
            else (DisplayAnchor(field=field, quote=quote, start=start, end=start + len(quote)),)
            if start >= 0
            else ()
        )
        present = (
            row.get("present") is True and bool(display) and all(a.matches(fields) for a in display)
        )
        checks.append(
            ClaimCheck(
                check_id=f"fact:{index}",
                kind="key_fact",
                claim=row["fact"],
                verdict="supported" if present else "failed",
                category=None if present else DiagnosticCategory.EVIDENCE_GAP,
                evidence=tuple(
                    EvidenceAnchor.model_validate(ref) for ref in row.get("citations", ())
                ),
                display=display if present else (),
                resolution=ResolutionStatus.RESOLVED if present else ResolutionStatus.APPLICABLE,
            )
        )
    return ReaderReceipt(
        status=native.get("status", "unverified"),
        source_hash=native.get("source_sha256", ""),
        fields_hash=native.get("fields_sha256", ""),
        validator_version=native.get("validator_version", ""),
        claim_checks=tuple(checks),
        upstream_alerts=upstream_alerts(upstream_card),
        upstream_resolutions=tuple(
            AlertResolution.model_validate(row) for row in native.get("upstream_resolutions", ())
        ),
        upstream_card_json=_card_json(upstream_card),
        diagnostics=tuple(dict.fromkeys(diagnostics)),
    )
