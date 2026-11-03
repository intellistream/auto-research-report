"""Program-extracted source facts, without claims of exhaustive extraction."""

from typing import Literal

from pydantic import Field

from sage_vllm_daily.contracts.editorial import Refs
from sage_vllm_daily.schemas import Contract
from sage_vllm_daily.schemas import NonEmptyText as Text


class SourceFact(Contract):
    fact_id: Text
    role: Literal["configuration", "performance_protocol", "limitation", "test"]
    raw_text: Text
    evidence: Refs
    status: Literal["reported"] = "reported"
    group_id: Text
    item_id: Text
    ancestry: list[Text]
    source_type: Text
    attribution: Literal["author", "reviewer"]


class TestEvidence(SourceFact):
    role: Literal["test"] = "test"
    test_kind: Literal["UT", "E2E", "accuracy", "other"]
    # These strings are source excerpts, not inferred correctness guarantees.
    scope: Text | None = None
    reference: Text | None = None
    limitations: list[Text] = Field(default_factory=list)


class FactInventory(Contract):
    facts: list[SourceFact] = Field(default_factory=list)
    tests: list[TestEvidence] = Field(default_factory=list)
    scanned_source_ids: list[Text] = Field(default_factory=list)
    excluded_source_ids: list[Text] = Field(default_factory=list)
    # "not_identified" means the bounded recognizer found none, never that the
    # original document reported none. Excluded/truncated text stays auditable.
    category_status: dict[Text, Literal["reported", "not_identified"]] = Field(default_factory=dict)
