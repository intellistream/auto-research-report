"""Bounded, source-local claim review and text-only repair for editorial drafts."""

import re
from collections import defaultdict
from typing import Annotated, Literal

from pydantic import Field, create_model

from sage_vllm_daily.contracts.editorial import EditorialField, EditorialIssue
from sage_vllm_daily.contracts.editorial_claims import BoundClaim, ClaimProposal
from sage_vllm_daily.editorial.claims import (
    bind_claim,
    render_claims,
    replace_claim_text,
    resolve_source_excerpt,
)
from sage_vllm_daily.editorial.facts import AUTHOR_TYPES, prose_blocks
from sage_vllm_daily.schemas import Contract, NonEmptyText


class ClaimComparison(Contract):
    segment_id: NonEmptyText
    source_object: NonEmptyText
    text_object: NonEmptyText
    object_relation: Literal["same", "changed", "unclear"]
    scope: Literal["retained", "expanded", "unclear"]
    result: Literal["supported", "added", "unclear"]


class ClaimOpinion(Contract):
    claim_id: NonEmptyText
    comparisons: list[ClaimComparison]
    issue_code: Literal[
        "none",
        "scope_expanded",
        "mechanism_changed",
        "unsupported_causality",
        "source_role",
        "missing_context",
        "other",
    ]
    reason: NonEmptyText
    verdict: Literal["supported", "unsupported", "uncertain"]


class ClaimOpinions(Contract):
    reviews: list[ClaimOpinion] = Field(min_length=1, max_length=4)


class ClaimText(Contract):
    text: str = Field(min_length=1, max_length=350)


class GroundedProposal(Contract):
    proposal: ClaimProposal | None


class ClaimLoopResult(Contract):
    fields: dict[str, EditorialField] = Field(default_factory=dict)
    claims: list[BoundClaim] = Field(default_factory=list)
    reviews: list[dict] = Field(default_factory=list)
    issues: list[EditorialIssue] = Field(default_factory=list)


def _issue(field, code, message, identity=""):
    return EditorialIssue(
        issue_id=f"{field}:{code}:{identity}", target_field=field, code=code, message=message
    )


def claim_segments(text: str) -> list[dict[str, str]]:
    """Split only listed punctuation; leave ASCII periods/decimals/versions intact.

    These are bounded review units, not a grammatical sentence parser. A unit
    can be a condition or list fragment; review also receives the whole claim.
    """
    pieces = [part.strip() for part in re.split(r"[，,；;。！？!?]+", text) if part.strip()]
    return [dict(segment_id=f"s{index}", text=part) for index, part in enumerate(pieces, 1)]


def validate_claim_opinion(claim: BoundClaim, opinion: ClaimOpinion) -> ClaimOpinion:
    """Validate one opinion without allowing its failure to discard other claims."""
    segments = {part["segment_id"]: part["text"] for part in claim_segments(claim.proposal.text)}
    ids = [comparison.segment_id for comparison in opinion.comparisons]
    if len(ids) != len(set(ids)) or set(ids) != set(segments):
        raise ValueError("Review must cover exactly this claim's segments once")
    if (opinion.verdict == "supported") != (opinion.issue_code == "none"):
        raise ValueError("Supported verdict and issue code disagree")
    comparisons = []
    for comparison in opinion.comparisons:
        source_object = resolve_source_excerpt(claim.source.quote, comparison.source_object)
        if comparison.text_object not in segments[comparison.segment_id]:
            raise ValueError("Review text object must quote its own proposed segment")
        if opinion.verdict == "supported" and (
            comparison.object_relation != "same"
            or comparison.scope != "retained"
            or comparison.result != "supported"
        ):
            raise ValueError(
                "Supported verdict contradicts a segment object/scope/result comparison"
            )
        comparisons.append(comparison.model_copy(update={"source_object": source_object}))
    return opinion.model_copy(update={"comparisons": comparisons})


def run_claim_loop(call, catalog, author, reviews, *, requirements, max_repairs=3, scope_blocks=()):
    """Return supported proposals only; every rejected/failed attempt stays auditable.

    Model support is an opinion, never a release verdict. The caller keeps the
    whole document in needs_semantic_review and independently validates coverage.
    """
    result = ClaimLoopResult()
    bound = []
    repairs = 0
    by_id = catalog.by_id()
    eligible = {b.source_id for b in prose_blocks(catalog)[0]}
    author = [
        by_id[b.source_id]
        for b in author
        if b.source_id in eligible and by_id[b.source_id].source_type in AUTHOR_TYPES
    ]
    reviews = [
        by_id[b.source_id]
        for b in reviews
        if b.source_id in eligible and by_id[b.source_id].source_type == "review_comment"
    ]
    scope_blocks = [by_id[b.source_id] for b in scope_blocks if b.source_id in eligible]
    allowed = {b.source_id for b in [*author, *reviews]}
    for task, fields, blocks in [
        ("opening", ["headline", "location", "problem", "method"], author),
        ("boundaries", ["delivery", "attribution"], reviews),
    ]:
        if not blocks:
            continue
        field_allowed = {b.source_id for b in blocks}
        schema = create_model(
            "_Atomic" + task.title(),
            __base__=Contract,
            **{
                key: (Annotated[list[ClaimProposal], Field(min_length=1, max_length=2)] | None, ...)
                for key in fields
            },
        )
        try:
            proposal = schema.model_validate(
                call(
                    task,
                    blocks,
                    schema,
                    fields=fields,
                    required=[
                        r.model_dump(mode="json", exclude={"evidence"})
                        for r in requirements
                        if r.target_field in fields
                    ],
                )
            )
            for field in fields:
                for index, raw in enumerate(getattr(proposal, field) or []):
                    identity = f"{field}.{index + 1}"
                    try:
                        bound.append(bind_claim(identity, field, raw, catalog, field_allowed))
                    except ValueError as exc:
                        record = {
                            "claim_id": identity,
                            "status": "invalid_binding",
                            "proposal": raw.model_dump(mode="json"),
                            "error": str(exc),
                        }
                        if repairs < max_repairs and raw.source_id in field_allowed:
                            repairs += 1
                            try:
                                grounded = GroundedProposal.model_validate(
                                    call(
                                        "claim_ground",
                                        [by_id[raw.source_id]],
                                        GroundedProposal,
                                        field=field,
                                        proposal=raw.model_dump(mode="json"),
                                        error=str(exc),
                                    )
                                ).proposal
                                record["proposed_grounding"] = (
                                    grounded.model_dump(mode="json") if grounded else None
                                )
                                if grounded is None or grounded.source_id != raw.source_id:
                                    raise ValueError("Grounding must retain the original source")
                                fixed = bind_claim(
                                    identity, field, grounded, catalog, field_allowed
                                )
                                bound.append(fixed)
                                record.update(
                                    status="grounded", grounded=fixed.model_dump(mode="json")
                                )
                            except Exception as grounding_error:
                                record["grounding_error"] = (
                                    str(grounding_error)
                                    if isinstance(grounding_error, ValueError)
                                    else type(grounding_error).__name__
                                )
                        if record["status"] != "grounded":
                            result.issues.append(
                                _issue(field, "claim_binding_failed", str(exc), identity)
                            )
                        result.reviews.append(record)
        except Exception as exc:
            result.issues.append(_issue(task, "claim_writing_failed", type(exc).__name__))

    def review_batch(claims):
        source_ids = {c.source.source_id for c in claims}
        item_ids = {by_id[sid].item_id for sid in source_ids}
        blocks = [by_id[sid] for sid in dict.fromkeys(c.source.source_id for c in claims)]
        blocks += [
            b for b in scope_blocks if b.item_id in item_ids and b.source_id not in source_ids
        ]
        payload = [
            dict(
                claim_id=c.claim_id,
                field=c.target_field,
                text=c.rendered_text,
                proposed_text=c.proposal.text,
                segments=claim_segments(c.proposal.text),
                source_id=c.source.source_id,
                source_type=c.source_type,
                subject=c.proposal.subject,
                action=c.proposal.action,
                outcome=c.proposal.outcome,
                premises=[r.model_dump(mode="json") for r in c.premises],
                premise_status=c.premise_status,
                limitations=c.limitations,
            )
            for c in claims
        ]
        parsed = ClaimOpinions.model_validate(
            call("claim_review", blocks, ClaimOpinions, claims=payload)
        )
        ids = [v.claim_id for v in parsed.reviews]
        if len(ids) != len(set(ids)) or set(ids) != {c.claim_id for c in claims}:
            raise ValueError("Review must cover exactly the requested claims once")
        return {v.claim_id: v for v in parsed.reviews}

    for start in range(0, len(bound), 4):
        batch = bound[start : start + 4]
        try:
            opinions = review_batch(batch)
        except Exception as exc:
            for claim in batch:
                result.issues.append(
                    _issue(
                        claim.target_field,
                        "claim_review_failed",
                        type(exc).__name__,
                        claim.claim_id,
                    )
                )
                result.reviews.append(
                    {
                        "claim_id": claim.claim_id,
                        "status": "withheld",
                        "before": claim.model_dump(mode="json"),
                        "error": type(exc).__name__,
                    }
                )
            continue
        for claim in batch:
            opinion = opinions[claim.claim_id]
            record = {
                "claim_id": claim.claim_id,
                "before": claim.model_dump(mode="json"),
                "review": opinion.model_dump(mode="json"),
                "status": "withheld",
            }
            try:
                opinion = validate_claim_opinion(claim, opinion)
                record["validated_review"] = opinion.model_dump(mode="json")
            except ValueError as exc:
                record["error"] = str(exc)
                result.issues.append(
                    _issue(claim.target_field, "claim_review_invalid", str(exc), claim.claim_id)
                )
                result.reviews.append(record)
                continue
            if opinion.verdict == "supported":
                result.claims.append(claim)
                record["status"] = "model_supported"
            elif repairs < max_repairs:
                repairs += 1
                try:
                    source = by_id[claim.source.source_id]
                    replacement = ClaimText.model_validate(
                        call(
                            "claim_patch",
                            [source],
                            ClaimText,
                            current=claim.model_dump(mode="json"),
                            issue=opinion.model_dump(mode="json"),
                        )
                    )
                    record["proposed_text"] = replacement.text
                    if "".join(replacement.text.split()) == "".join(claim.proposal.text.split()):
                        raise ValueError("No-op claim repair")
                    fixed = replace_claim_text(
                        claim,
                        claim.proposal.model_copy(update={"text": replacement.text}),
                        catalog,
                        allowed,
                    )
                    after = review_batch([fixed])[fixed.claim_id]
                    record["after_review"] = after.model_dump(mode="json")
                    after = validate_claim_opinion(fixed, after)
                    record["validated_after_review"] = after.model_dump(mode="json")
                    if after.verdict == "supported":
                        result.claims.append(fixed)
                        record["after"] = fixed.model_dump(mode="json")
                        record["status"] = "repaired_supported"
                except Exception as exc:
                    record["error"] = (
                        str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                    )
            if record["status"] == "withheld":
                result.issues.append(
                    _issue(claim.target_field, "claim_unresolved", opinion.reason, claim.claim_id)
                )
            result.reviews.append(record)
    grouped = defaultdict(list)
    for claim in result.claims:
        grouped[claim.target_field].append(claim)
    result.fields = {field: render_claims(claims) for field, claims in grouped.items()}
    return result
