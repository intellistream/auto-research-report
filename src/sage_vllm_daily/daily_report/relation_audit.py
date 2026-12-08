"""Independent, source-bound semantic relation review for paper delivery."""

import re
from typing import Literal

from pydantic import Field

from sage_vllm_daily.contracts.base import Contract, NonEmptyText
from sage_vllm_daily.daily_report.reader import reader_source_hash

DIMENSIONS = {
    "sequence": "optimization",
    "attribution": "effects_and_limits",
    "comparison": "effects_and_limits",
}

# Only read a labelled final verdict. A reason may legitimately discuss
# rejected alternatives or contain several verdict words in quoted material.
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


class RelationAuditError(ValueError):
    """Safe error code; no model content or credentials in failure diagnostics."""


class RelationCheck(Contract):
    verdict: Literal["supported", "contradicted", "not_established", "not_applicable"]
    display_field: Literal["optimization", "effects_and_limits"]
    source_quote: str
    citations: list[NonEmptyText] = Field(max_length=8)
    reason: NonEmptyText


class RelationAudit(Contract):
    sequence: RelationCheck
    attribution: RelationCheck
    comparison: RelationCheck


def bind_relation_audit(reply, fields, sources, catalog):
    from sage_vllm_daily.daily_report.reader_delivery import _single_passage_groups

    checks = RelationAudit.model_validate(reply)
    aliases = _single_passage_groups(sources, catalog)
    rows = {}
    for key, check in checks:
        conclusion = _FINAL_VERDICT.search(check.reason)
        if conclusion and conclusion[1].lower() != check.verdict:
            raise RelationAuditError("paper_relation_conflicting_verdict")
        if check.display_field != DIMENSIONS[key]:
            raise RelationAuditError("paper_relation_incomplete_display_coverage")
        if check.verdict == "not_applicable":
            if (
                key != "sequence"
                or conclusion is None
                or not _NO_SEQUENCE_REVIEW.search(check.reason)
            ):
                raise RelationAuditError("paper_relation_not_applicable_unconfirmed")
            if any(_SEQUENCE_CLAIM.search(text) for text in fields.values()):
                raise RelationAuditError("paper_relation_sequence_claimed")
        selected = [aliases.get(ref, ref) for ref in check.citations]
        if any(ref not in catalog for ref in selected):
            raise RelationAuditError("paper_relation_unknown_citation")
        refs = [catalog[ref] for ref in dict.fromkeys(selected)]
        # A lack of evidence cannot itself have a supporting quote. Keep that
        # finding pending; every affirmative or contrary finding still needs proof.
        abstained = check.verdict == "not_established" and not refs and check.source_quote == ""
        if not abstained and not (
            check.source_quote.strip() and any(check.source_quote in ref["quote"] for ref in refs)
        ):
            raise RelationAuditError("paper_relation_unknown_source_quote")
        rows[key] = {
            **check.model_dump(exclude={"citations", "display_field"}),
            "display_quote": fields[check.display_field],
            "citations": refs,
        }
    return {
        "policy": "paper-relations/1",
        "source_sha256": reader_source_hash(sources),
        "fields_sha256": reader_source_hash(fields),
        "status": "verified"
        if all(c.verdict in {"supported", "not_applicable"} for _, c in checks)
        else "needs_revision",
        "checks": rows,
    }


def validate_relation_audit(receipt, fields, sources):
    from sage_vllm_daily.daily_report.reader_delivery import _source_anchor_is_valid

    if (
        not isinstance(receipt, dict)
        or receipt.get("policy") != "paper-relations/1"
        or receipt.get("source_sha256") != reader_source_hash(sources)
        or receipt.get("fields_sha256") != reader_source_hash(fields)
        or not isinstance(receipt.get("checks"), dict)
        or set(receipt["checks"]) != set(DIMENSIONS)
    ):
        raise ValueError("paper_relation_stale_receipt")
    catalog, raw = {}, {}
    for key, row in receipt["checks"].items():
        if not isinstance(row, dict) or row.get("display_quote") != fields[DIMENSIONS[key]]:
            raise ValueError("paper_relation_incomplete_display_coverage")
        ids = []
        for ref in row["citations"]:
            if not _source_anchor_is_valid(ref, sources):
                raise ValueError("paper_relation_invalid_anchor")
            identity = f"p{len(catalog) + 1}"
            catalog[identity] = ref
            ids.append(identity)
        raw[key] = {k: v for k, v in row.items() if k != "display_quote"}
        raw[key].update(display_field=DIMENSIONS[key], citations=ids)
    rebound = bind_relation_audit(raw, fields, sources, catalog)
    if rebound["status"] != receipt["status"]:
        raise ValueError("paper_relation_conflicting_status")
    return receipt
