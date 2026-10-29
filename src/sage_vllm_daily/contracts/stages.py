"""Versioned business handoffs. Runtime traces, clients and budgets stay in memory."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from sage_vllm_daily.reporting import StructuredReport
from sage_vllm_daily.schemas import EvidenceCard, RawEvent, Snapshot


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


class PreparedInput(Handoff):
    snapshot: Snapshot
    events: list[RawEvent]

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
