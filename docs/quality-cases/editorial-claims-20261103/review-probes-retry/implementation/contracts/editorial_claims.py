"""Atomic claim proposals and program-owned bindings; never semantic approval."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from sage_vllm_daily.contracts.editorial import SourceRef
from sage_vllm_daily.schemas import Contract
from sage_vllm_daily.schemas import NonEmptyText as Text

ClaimField = Literal["headline", "location", "problem", "method", "delivery", "attribution"]
PremiseStatus = Literal["explicit_conjunction", "literal_scope", "unresolved", "not_identified"]


class ClaimProposal(Contract):
    """Only exact atomic excerpts and Chinese wording may come from the writer."""

    source_id: Text
    subject: Text
    action: Text
    outcome: Text | None = None
    text: Annotated[str, Field(min_length=1, max_length=350, pattern=r"[\u3400-\u9fff]")]


class BoundClaim(Contract):
    """Created by bind_claim, not a model output schema or an entailment proof."""

    claim_id: Text
    target_field: ClaimField
    proposal: ClaimProposal
    source: SourceRef
    source_type: Literal["pr_body", "arxiv_abstract", "arxiv_section", "review_comment"]
    premises: list[SourceRef]
    premise_status: PremiseStatus
    limitations: list[Text]
    rendered_text: Text
    semantic_status: Literal["needs_semantic_review"] = "needs_semantic_review"

    @model_validator(mode="after")
    def single_source(self):
        if self.source.source_id != self.proposal.source_id:
            raise ValueError("claim source identity must match the proposal")
        for premise in self.premises:
            if premise.source_id != self.source.source_id or premise.quote not in self.source.quote:
                raise ValueError("claim premise must be an exact excerpt of its own source")
        return self
