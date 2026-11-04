"""Bind an atomic proposal to one eligible physical source block.

The closed recognizer understands only explicit identifier-comparison conjunctions
introduced by For/If/When/Under. Other recognized guards remain literal source
sentences. It does not infer cross-line premises or semantic entailment, and
anchored excerpts alone do not prove that the Chinese wording follows from them.
"""

import re
from collections.abc import Collection

from sage_vllm_daily.contracts.editorial import EditorialField, SourceCatalog, SourceRef
from sage_vllm_daily.contracts.editorial_claims import BoundClaim, ClaimProposal
from sage_vllm_daily.editorial.facts import AUTHOR_TYPES, prose_blocks

_AUTHOR_FIELDS = {"headline", "location", "problem", "method"}
_REVIEW_FIELDS = {"delivery", "attribution"}
_IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_.]*"
_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_ATOM = rf"{_IDENTIFIER}\s*(?:==|!=|>=|<=|>|<|=)\s*(?:{_NUMBER}|{_IDENTIFIER})"
_ATOM_FULL = re.compile(rf"{_ATOM}", re.I)
_ATOM_START = re.compile(rf"{_ATOM}(?=\s|,|$)", re.I)
_COMPARISON = re.compile(rf"{_IDENTIFIER}\s*(?:==|!=|>=|<=|>|<|=)")
_INTRO = re.compile(
    r"(?:^|;\s*)(?:\s*(?:[-*+]|\[P\d+\])\s*)?"
    r"(?P<word>provided that|only if|unless|without|for|if|when|under)\b\s*",
    re.I,
)
_OTHER_GUARD = re.compile(r"\b(?:if|when|unless|provided that|only if)\b", re.I)
_UNCERTAIN = re.compile(r"\b(?:or|not|unless|without|except|neither|nor)\b|\|\||!\s*\(", re.I)
_SCOPE = re.compile(r"\bonly\b|\bdepends on\b|\blimited to\b|\bwithin\b|仅|只有|适用于")
_REQUIREMENT = re.compile(r"documented contract|\brequires?\b|\brequired\b|\bmust\b", re.I)
_LIMITATIONS = [
    "Premises are recognized only within this complete SourceBlock; cross-line scope is not inferred.",
    "Exact excerpts and structural checks do not establish semantic entailment or complete premise coverage.",
]


def _without_ticks(text: str) -> str:
    return text.replace("`", "").strip()


def _conjunction(text: str) -> bool:
    """Recognize a closed list of comparisons, requiring an explicit AND."""
    plain = _without_ticks(text)
    parts = re.split(r"\s*,\s*(?:and\s+)?|\s+and\s+", plain, flags=re.I)
    return (
        bool(parts)
        and all(_ATOM_FULL.fullmatch(part) for part in parts)
        and (len(parts) == 1 or bool(re.search(r"\band\b", plain, re.I)))
    )


def _guard(sentence: str) -> tuple[str, str] | None:
    """Return a literal guard and its bounded parse status, without rewriting it."""
    match = _INTRO.search(sentence)
    if match:
        intro = match["word"].lower()
        content = sentence[match.end() :]
        if intro in {"unless", "without", "only if"}:
            return sentence, "unresolved"
        # The first comma followed by prose ends a candidate guard. Commas
        # followed by another comparison belong to its original source list.
        for comma in re.finditer(",", content):
            tail = _without_ticks(content[comma.end() :])
            tail = re.sub(r"^and\s+", "", tail, flags=re.I)
            if _UNCERTAIN.match(tail):
                return sentence, "unresolved"
            if _ATOM_START.match(tail):
                continue
            if _COMPARISON.search(tail.split(",", 1)[0]):
                return sentence, "unresolved"
            condition = content[: comma.start()]
            if _UNCERTAIN.search(condition):
                return sentence, "unresolved"
            if _conjunction(condition):
                if (
                    _OTHER_GUARD.search(tail)
                    or _SCOPE.search(tail)
                    or re.search(r"\bexcept\b", tail, re.I)
                ):
                    return sentence, "unresolved"
                end = match.end() + comma.start()
                return sentence[match.start("word") : end], "explicit_conjunction"
            if _ATOM_START.match(_without_ticks(condition)):
                return sentence, "unresolved"
            return sentence, "literal_scope"
        return sentence, "unresolved" if _UNCERTAIN.search(content) else "literal_scope"
    if _OTHER_GUARD.search(sentence):
        return sentence, "unresolved"
    if _SCOPE.search(sentence):
        return sentence, "literal_scope"
    if _COMPARISON.search(_without_ticks(sentence)):
        # Unknown introducers/languages cannot turn comparisons into an AND.
        return sentence, "unresolved"
    return None


def _premises(source: SourceRef, proposal: ClaimProposal) -> tuple[list[SourceRef], str]:
    sentences = [s.strip() for s in re.split(r"(?<=[.!?。])\s+", source.quote) if s.strip()]
    recognized = [_guard(sentence) for sentence in sentences]
    # Once explicit guarded clauses exist, plain contract equations elsewhere
    # in the same unit must not become additional trigger premises.
    has_guard = any(
        _INTRO.search(sentence) or _OTHER_GUARD.search(sentence) for sentence in sentences
    )
    selected = [
        entry
        for sentence, entry in zip(sentences, recognized)
        if entry is not None
        and not (
            has_guard
            and _REQUIREMENT.search(sentence)
            and not (_INTRO.search(sentence) or _OTHER_GUARD.search(sentence))
        )
    ]
    if not selected:
        return [], "not_identified"
    if any(
        any(
            anchor is not None and anchor not in sentence
            for anchor in (proposal.subject, proposal.action, proposal.outcome)
        )
        for sentence, entry in zip(sentences, recognized)
        if entry in selected and entry is not None
    ):
        # A guard on an old path is context, not a precondition of a later change.
        return [source], "unresolved"
    if len(selected) > 1:
        # Separate guarded sentences may describe alternate scenarios. Their
        # relationship is not established by residing in one physical block.
        return [source], "unresolved"
    quotes = list(dict.fromkeys(quote for quote, _ in selected))
    statuses = {status for _, status in selected}
    status = next(
        s for s in ("unresolved", "literal_scope", "explicit_conjunction") if s in statuses
    )
    return [SourceRef(source_id=source.source_id, quote=q) for q in quotes], status


def _render(
    proposal: ClaimProposal, source_type: str, premises: list[SourceRef], status: str
) -> str:
    attribution = "作者陈述" if source_type in AUTHOR_TYPES else "审阅者指出"
    guard = "；".join(ref.quote for ref in premises)
    label = "来源上下文（条件关系未解析）" if status == "unresolved" else "原文条件/范围"
    prefix = f"{attribution}（{label}：{guard}）：" if guard else f"{attribution}："
    return prefix + " ".join(proposal.text.split())


def resolve_source_excerpt(source: str, fragment: str) -> str:
    """Resolve whitespace/backtick differences to a literal span, never paraphrases."""
    if fragment in source:
        return fragment

    def normalized(text):
        chars, positions = [], []
        for position, char in enumerate(text):
            if char == "`":
                continue
            if char.isspace():
                char = " "
                if chars and chars[-1] == " ":
                    continue
            chars.append(char)
            positions.append(position)
        return "".join(chars), positions

    haystack, positions = normalized(source)
    needle = normalized(fragment)[0].strip()
    offset = haystack.find(needle) if needle else -1
    if offset < 0:
        raise ValueError("anchor is not a source excerpt")
    start, end = positions[offset], positions[offset + len(needle) - 1] + 1
    while start and source[start - 1] == "`":
        start -= 1
    while end < len(source) and source[end] == "`":
        end += 1
    return source[start:end]


def bind_claim(
    claim_id: str,
    target_field: str,
    proposal: ClaimProposal,
    catalog: SourceCatalog,
    allowed_source_ids: Collection[str],
) -> BoundClaim:
    """Validate exact anchors, then fill all source identity and premises in code."""
    proposal = ClaimProposal.model_validate(proposal.model_dump())
    if re.search(
        r"\d+(?:\.\d+)?\s*(?:倍|[%％]|毫秒|秒|(?:[KMGT]i?B|ms|tok/s|tokens/s)(?![A-Za-z]))",
        proposal.text,
        re.I,
    ):
        raise ValueError("measurement values belong in fixed experiment fields, not prose claims")
    block = catalog.by_id().get(proposal.source_id)
    if block is None or proposal.source_id not in allowed_source_ids:
        raise ValueError("claim source must exist in the catalog and allowed source IDs")
    eligible, _ = prose_blocks(catalog)
    if proposal.source_id not in {b.source_id for b in eligible}:
        raise ValueError("claim source is not an eligible complete prose block")
    if target_field in _AUTHOR_FIELDS:
        if block.source_type not in AUTHOR_TYPES:
            raise ValueError("this field requires an author source")
    elif target_field in _REVIEW_FIELDS:
        if block.source_type != "review_comment":
            raise ValueError("this field requires a reviewer source")
    else:
        raise ValueError("unsupported atomic claim field")
    for name in ("subject", "action", "outcome"):
        value = getattr(proposal, name)
        if value is not None:
            try:
                setattr(proposal, name, resolve_source_excerpt(block.text, value))
            except ValueError as exc:
                raise ValueError(
                    f"claim {name} must be an exact excerpt from its source block"
                ) from exc
    source = SourceRef(source_id=block.source_id, quote=block.text)
    premises, status = _premises(source, proposal)
    return BoundClaim(
        claim_id=claim_id,
        target_field=target_field,
        proposal=proposal,
        source=source,
        source_type=block.source_type,
        premises=premises,
        premise_status=status,
        limitations=list(_LIMITATIONS),
        rendered_text=_render(proposal, block.source_type, premises, status),
    )


def render_claims(claims: list[BoundClaim]) -> EditorialField:
    """Keep separately bound claims on separate lines without merging premises."""
    if not claims:
        raise ValueError("at least one bound claim is required")
    if len({claim.target_field for claim in claims}) != 1:
        raise ValueError("claims from different fields cannot be rendered together")
    if len({claim.claim_id for claim in claims}) != len(claims):
        raise ValueError("duplicate claim IDs")
    return EditorialField(
        text="\n".join(claim.rendered_text for claim in claims),
        source_ids=list(dict.fromkeys(claim.source.source_id for claim in claims)),
    )


def replace_claim_text(
    bound: BoundClaim,
    proposal: ClaimProposal,
    catalog: SourceCatalog,
    allowed_source_ids: Collection[str],
) -> BoundClaim:
    """Replace wording only after reconstructing and checking the original binding."""
    identity = ("source_id", "subject", "action", "outcome")
    if any(getattr(proposal, name) != getattr(bound.proposal, name) for name in identity):
        raise ValueError("claim identity cannot change during text replacement")
    expected = bind_claim(
        bound.claim_id, bound.target_field, bound.proposal, catalog, allowed_source_ids
    )
    if expected != bound:
        raise ValueError("program-owned claim binding changed")
    return bind_claim(bound.claim_id, bound.target_field, proposal, catalog, allowed_source_ids)
