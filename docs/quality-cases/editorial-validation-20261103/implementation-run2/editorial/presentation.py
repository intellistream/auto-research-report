"""A lossless reading layout; never promotes a model draft to publication.

Only the existing closed comparison conjunction is rendered in Chinese. Unknown
natural-language scopes stay verbatim in a visible block at their first use.
Every later use keeps a local context marker. Model prose is never rewritten.
"""

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass

from sage_vllm_daily.contracts.editorial import EditorialField
from sage_vllm_daily.editorial.claims import _conjunction, bind_claim, render_claims
from sage_vllm_daily.editorial.render import render_document

_ORDER = (
    "headline",
    "location",
    "problem",
    "method",
    "measurement",
    "interpretation",
    "scope",
    "delivery",
    "attribution",
    "validation",
)
_FIXED = {"measurement", "interpretation", "scope", "validation"}


@dataclass(frozen=True)
class ReadingView:
    markdown: str
    audit: dict


def _condition(quote):
    text = re.sub(r"^(?:for|if|when|under|provided that)\s+", "", quote.strip(), flags=re.I)
    if text == quote.strip() or not _conjunction(text):
        return None
    parts = re.split(r"\s*,\s*(?:and\s+)?|\s+and\s+", text.replace("`", ""), flags=re.I)
    parts = [f"`{part.strip()}`" for part in parts]
    return "、".join(parts[:-1]) + " 且 " + parts[-1] if len(parts) > 1 else parts[0]


def reading_view(result):
    """Render accepted assertions only after checking against their audit document."""
    original = result.document
    if set(original.fields).difference(_ORDER):
        raise ValueError("Reading view cannot omit unknown document fields")
    document = original.model_copy(deep=True)
    grouped = defaultdict(list)
    identities = set()
    for claim in result.claims:
        if claim.claim_id in identities:
            raise ValueError("Duplicate claim binding")
        identities.add(claim.claim_id)
        expected = bind_claim(
            claim.claim_id,
            claim.target_field,
            claim.proposal,
            result.catalog,
            {claim.source.source_id},
        )
        if expected != claim:
            raise ValueError("Reading view cannot change a source binding")
        grouped[claim.target_field].append(claim)
    contexts, field_notes = {}, {}
    preserved = []
    for field in _ORDER:
        claims = grouped.get(field, [])
        if not claims:
            continue
        if original.fields.get(field) != render_claims(claims):
            raise ValueError("Reading view claims differ from the audit document")
        statements, notes = [], []
        for claim in claims:
            preserved.append(claim.claim_id)
            statement = claim.proposal.text
            conditions = [_condition(ref.quote) for ref in claim.premises]
            if claim.premise_status == "explicit_conjunction" and conditions and all(conditions):
                statement = "在 " + "，且".join(conditions) + " 条件下，" + statement
            elif claim.premises:
                key = (
                    claim.source.source_id,
                    claim.premise_status,
                    tuple(r.quote for r in claim.premises),
                )
                if key not in contexts:
                    label = f"C{len(contexts) + 1}"
                    contexts[key] = label
                    raw = "\n".join(ref.quote for ref in claim.premises)
                    notes.append(
                        f"**来源上下文 {label}（限定关系待核验）：**\n\n> "
                        + raw.replace("\n", "\n> ")
                    )
                statement += f"〔见 {contexts[key]}，限定关系待核验〕"
            statements.append(statement)
        roles = {c.source_type == "review_comment" for c in claims}
        if len(roles) != 1:
            raise ValueError("Reading view cannot merge author and reviewer roles")
        attribution = "审阅者指出：" if True in roles else "作者报告："
        document.fields[field] = EditorialField(
            text=attribution + (" " if field == "headline" else "\n").join(statements),
            source_ids=original.fields[field].source_ids,
        )
        if notes:
            field_notes[field] = "\n\n".join(notes)
    fixed_unchanged = all(document.fields.get(k) == original.fields.get(k) for k in _FIXED)
    assert fixed_unchanged
    markdown = render_document(result.title, document, result.catalog, field_notes=field_notes)
    assert all(c.proposal.text in markdown for c in result.claims)
    assert all(c.source.quote in markdown for c in result.claims)
    return ReadingView(
        markdown=markdown,
        audit={
            "original_document_sha256": hashlib.sha256(
                original.model_dump_json().encode()
            ).hexdigest(),
            "preserved_claim_ids": preserved,
            "model_text_changed": False,
            "fixed_fields_unchanged": fixed_unchanged,
            "verbatim_context_blocks": len(contexts),
            "source_ids_preserved": all(
                document.fields[k].source_ids == v.source_ids for k, v in original.fields.items()
            ),
            "semantic_status": "needs_semantic_review",
            "translation_scope": "Closed numeric/boolean AND only; other premises remain visible verbatim",
        },
    )
