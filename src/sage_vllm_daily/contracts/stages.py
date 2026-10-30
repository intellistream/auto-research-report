"""Versioned business handoffs. Runtime traces, clients and budgets stay in memory."""

import hashlib
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from sage_vllm_daily.reporting import StructuredReport
from sage_vllm_daily.schemas import EvidenceCard, EvidenceItem, RawEvent, Snapshot

Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class Handoff(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1.0"] = "1.0"

    @classmethod
    def from_batch(cls, batch):
        return cls.model_validate({key: batch[key] for key in cls.model_fields if key in batch})

    def apply_to(self, batch=None):
        result = {} if batch is None else batch
        result.update({key: getattr(self, key) for key in type(self).model_fields})
        return result


class EvidenceAttachment(Handoff):
    """One initial-round evidence item plus the identity it came from.

    `item.item_id` is the collection material ID, so the attachment stays traceable
    to `Material -> RawResponse` without copying the collection into the handoff.
    """

    event_id: str = Field(min_length=1)
    record_id: str = Field(min_length=1)
    material_id: str = Field(min_length=1)
    response_id: str | None = None
    sha256: Digest
    item: EvidenceItem

    @model_validator(mode="after")
    def identity(self):
        if self.item.item_id != self.material_id:
            raise ValueError("Evidence item ID must be the source material ID")
        if hashlib.sha256(self.item.text.encode("utf-8")).hexdigest() != self.sha256:
            raise ValueError("Evidence text does not match its digest")
        if self.item.retrieved_round != 0:
            raise ValueError("Initial evidence must be retrieved in round 0")
        return self


class PreparedInput(Handoff):
    snapshot: Snapshot
    events: list[RawEvent]
    # Optional so old batches and checkpoints keep validating unchanged.
    evidence: list[EvidenceAttachment] = Field(default_factory=list)

    @model_validator(mode="after")
    def complete_unique(self):
        if not self.snapshot.collection_complete:
            raise ValueError("Snapshot collection is incomplete")
        ids = [event.event_id for event in self.events]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate event_id")
        known = {event.event_id: event for event in self.snapshot.events}
        if any(known.get(event.event_id) != event for event in self.events):
            raise ValueError("Selected event does not match snapshot")
        return self

    @model_validator(mode="after")
    def evidence_attached(self):
        selected = {event.event_id for event in self.events}
        by_material: dict[str, tuple[str, str]] = {}
        locators: set[tuple[str, str]] = set()
        for attachment in self.evidence:
            if attachment.event_id not in selected:
                raise ValueError("Evidence belongs to an unselected event")
            key = (attachment.event_id, attachment.item.locator)
            if key in locators:
                raise ValueError("Duplicate evidence locator for one event")
            locators.add(key)
            fingerprint = (attachment.sha256, attachment.item.text)
            previous = by_material.setdefault(attachment.material_id, fingerprint)
            if previous != fingerprint:
                raise ValueError("Same material ID carries different evidence text")
        return self

    def evidence_index(self) -> dict[str, list[EvidenceItem]]:
        """Internal index: event -> its evidence items, in declared order."""
        index: dict[str, list[EvidenceItem]] = {}
        for attachment in self.evidence:
            index.setdefault(attachment.event_id, []).append(attachment.item)
        return index


class AnalyzedBatch(PreparedInput):
    cards: list[EvidenceCard]

    @model_validator(mode="after")
    def cards_match(self):
        if [card.card_id for card in self.cards] != [event.event_id for event in self.events]:
            raise ValueError("Card IDs must match selected events in order")
        if any(card.event != event for card, event in zip(self.cards, self.events, strict=True)):
            raise ValueError("Card event does not match input")
        return self


class ReviewedBatch(AnalyzedBatch):
    review_log: list[dict] = Field(default_factory=list)
    review_disabled: bool = False

    @model_validator(mode="after")
    def terminal(self):
        if not self.review_disabled and any(card.final_status == "pending" for card in self.cards):
            raise ValueError("Report requires terminal reviewed cards")
        return self


class RenderedBatch(ReviewedBatch):
    report_structured: StructuredReport
    report: str


class ReportBatch(RenderedBatch):
    report_review: Literal["auto_passed", "escalated"]
    report_review_issues: list[dict]
    report_review_reason: str | None
    report_review_log: list[dict]


class AnalysisFailure(Handoff):
    event_id: str
    stage: Literal["analysis"] = "analysis"
    error_type: str


class AnalysisCheckpoint(PreparedInput):
    status: Literal["failed"] = "failed"
    cards: list[EvidenceCard]
    failures: list[AnalysisFailure]

    @model_validator(mode="after")
    def accounted_results(self):
        success = [card.card_id for card in self.cards]
        failed = [failure.event_id for failure in self.failures]
        if not failed or len(set(success + failed)) != len(success + failed):
            raise ValueError("Failure checkpoint requires unique disjoint results and failures")
        if set(success + failed) != {event.event_id for event in self.events}:
            raise ValueError("Failure checkpoint must account for every selected event")
        events = {event.event_id: event for event in self.events}
        if any(card.event != events[card.card_id] for card in self.cards):
            raise ValueError("Checkpoint card does not match input event")
        return self
