"""Versioned business handoffs. Runtime traces, clients and budgets stay in memory."""

import hashlib
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from sage_vllm_daily.reporting import StructuredReport
from sage_vllm_daily.schemas import (
    AnalysisUnit,
    EvidenceCard,
    EvidenceItem,
    InputEvent,
    Snapshot,
)

Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]

# Why one selected event has no usable initial evidence. Kept as a closed set so
# Review can switch on it without parsing prose.
GapReason = Literal["record_missing", "no_materials", "material_excluded", "char_budget"]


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
    # The retained prefix is the whole item: the flag records that the material was
    # longer, so consumers never mistake a budget cut for the full text. The same
    # flag lives on EvidenceItem, which is what later rounds compare against; this
    # copy is validated against it so the two can never drift.
    truncated: bool = False

    @model_validator(mode="after")
    def identity(self):
        if self.item.item_id != self.material_id:
            raise ValueError("Evidence item ID must be the source material ID")
        if hashlib.sha256(self.item.text.encode("utf-8")).hexdigest() != self.sha256:
            raise ValueError("Evidence text does not match its digest")
        if self.item.retrieved_round != 0:
            raise ValueError("Initial evidence must be retrieved in round 0")
        if self.truncated != self.item.truncated:
            raise ValueError("Attachment and item must agree on whether text is a prefix")
        return self


class ExcludedMaterial(Handoff):
    """A material that exists for the event but cannot be initial evidence."""

    material_id: str = Field(min_length=1)
    cause: str = Field(min_length=1)


class EvidenceGap(Handoff):
    """What one selected event lost before analysis, and why.

    `EvidenceAttachment` says what analysis received; this says what it did not.
    The reason set is closed so a consumer can branch on it, while `cause` keeps the
    exact predicate message from the selection step for humans.
    """

    event_id: str = Field(min_length=1)
    record_id: str | None = None
    reason: GapReason
    cause: str = Field(min_length=1)
    excluded: list[ExcludedMaterial] = Field(default_factory=list)

    @model_validator(mode="after")
    def excluded_unique(self):
        ids = [entry.material_id for entry in self.excluded]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate excluded material ID")
        return self


class OmittedMaterial(Handoff):
    """A material of a selected event that analysis did not receive.

    `EvidenceGap` means the event reached analysis with no evidence at all. This is
    the partial case: the event has evidence, and these materials were left out by
    the character budget, the eligibility rules or the cutoff. Keeping them in one
    list is what stops "some evidence" from being read as "complete evidence".
    """

    event_id: str = Field(min_length=1)
    material_id: str = Field(min_length=1)
    cause: str = Field(min_length=1)


class PreparedInput(Handoff):
    snapshot: Snapshot
    events: list[InputEvent]
    # Empty means the legacy one-event-one-analysis mapping. Non-empty means these
    # units are the analysis targets and must partition `events` exactly.
    units: list[AnalysisUnit] = Field(default_factory=list)
    # Optional so old batches and checkpoints keep validating unchanged.
    evidence: list[EvidenceAttachment] = Field(default_factory=list)
    evidence_gaps: list[EvidenceGap] = Field(default_factory=list)
    omitted: list[OmittedMaterial] = Field(default_factory=list)
    # `event.body` is a verbatim single material only on the legacy snapshot path;
    # `snapshot_v1` joins several materials into one string.
    body_semantics: Literal["single_material", "flattened_summary"] = "single_material"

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

    @model_validator(mode="after")
    def gaps_accounted(self):
        selected = {event.event_id for event in self.events}
        seen: set[str] = set()
        by_event = {attachment.event_id for attachment in self.evidence}
        for gap in self.evidence_gaps:
            if gap.event_id not in selected:
                raise ValueError("Evidence gap belongs to an unselected event")
            if gap.event_id in seen:
                raise ValueError("One evidence gap per event")
            seen.add(gap.event_id)
            if gap.excluded and gap.reason not in ("material_excluded", "char_budget"):
                raise ValueError("Only excluded materials may list material IDs")
            if gap.reason in ("material_excluded", "char_budget") and not gap.excluded:
                raise ValueError("Excluded materials require at least one entry")
            if gap.event_id in by_event:
                raise ValueError("An event with evidence cannot claim it is missing")
        return self

    @model_validator(mode="after")
    def omitted_accounted(self):
        selected = {event.event_id for event in self.events}
        attached = {(item.event_id, item.material_id) for item in self.evidence}
        gapped = {gap.event_id for gap in self.evidence_gaps}
        seen: set[tuple[str, str]] = set()
        for entry in self.omitted:
            if entry.event_id not in selected:
                raise ValueError("Omitted material belongs to an unselected event")
            key = (entry.event_id, entry.material_id)
            if key in seen:
                raise ValueError("Duplicate omitted material for one event")
            seen.add(key)
            if key in attached:
                raise ValueError("An attached material cannot also be omitted")
            if entry.event_id in gapped:
                raise ValueError("An event with a gap already lists what it lacks")
        return self

    @model_validator(mode="after")
    def units_partition_events(self):
        """Every selected event belongs to exactly one unit, and to no other.

        This is the only place that can prove an aggregation did not drop an event
        and did not merge two code versions, so it is checked on the handoff itself
        rather than left to the operator that built it.
        """
        if not self.units:
            return self
        if len({unit.unit_id for unit in self.units}) != len(self.units):
            raise ValueError("Duplicate analysis unit")
        claimed = [event_id for unit in self.units for event_id in unit.event_ids]
        if len(set(claimed)) != len(claimed):
            raise ValueError("One event is claimed by more than one unit")
        selected = {event.event_id for event in self.events}
        if set(claimed) != selected:
            raise ValueError("Units must cover every selected event and nothing else")
        events = {event.event_id: event for event in self.events}
        for unit in self.units:
            for event_id in unit.event_ids:
                event = events[event_id]
                if not unit.accepts(event):
                    raise ValueError(
                        f"{unit.source_type} unit {unit.unit_id} cannot cover "
                        f"{event.source_type} event {event_id}"
                    )
                # The unit describes the subject its events reported. Checking here,
                # not in the model, because only the handoff can tell a real source
                # URL from the deliberately synthetic ones fixtures use.
                if str(unit.url).rstrip("/") != str(event.url).rstrip("/"):
                    raise ValueError(
                        f"Unit URL {unit.url} does not match event {event_id} ({event.url})"
                    )
        return self

    def _cards_match_handoff(self, cards):
        """A unit card may restate a declared unit and its events, never edit them.

        The card carries its own copies so downstream does not need the batch; this is
        the only object that holds both sides, so these checks belong here rather than
        repeated in every consumer. `unit_id` alone is not enough: title, URL and event
        order are part of what the handoff declared.
        """
        by_id = {event.event_id: event for event in self.events}
        for card in cards:
            if card.unit not in self.units:
                raise ValueError("Card unit is not a declared analysis unit")
            if card.events != [by_id[event_id] for event_id in card.unit.event_ids]:
                raise ValueError("Card event does not match the handoff input")

    def evidence_index(self) -> dict[str, list[EvidenceItem]]:
        """Internal index: event -> its evidence items, in declared order."""
        index: dict[str, list[EvidenceItem]] = {}
        for attachment in self.evidence:
            index.setdefault(attachment.event_id, []).append(attachment.item)
        return index

    def gap_index(self) -> dict[str, EvidenceGap]:
        """Internal index: event -> why its evidence is incomplete."""
        return {gap.event_id: gap for gap in self.evidence_gaps}


class AnalyzedBatch(PreparedInput):
    cards: list[EvidenceCard]

    @model_validator(mode="after")
    def cards_match(self):
        if self.units:
            if [card.unit for card in self.cards] != self.units:
                raise ValueError("Cards must match the declared analysis units in order")
            self._cards_match_handoff(self.cards)
            return self
        if any(card.unit is not None for card in self.cards):
            raise ValueError("A batch without units cannot carry unit cards")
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
    # The identity of the analysis that failed: an event ID for single-event cards,
    # a unit ID for unit cards. Failure is reported per analysis, not per event,
    # because that is the granularity a rerun would address.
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
        if self.units:
            if sorted(success + failed) != sorted(unit.unit_id for unit in self.units):
                raise ValueError("Failure checkpoint must account for every analysis unit")
            self._cards_match_handoff(self.cards)
            return self
        if set(success + failed) != {event.event_id for event in self.events}:
            raise ValueError("Failure checkpoint must account for every selected event")
        events = {event.event_id: event for event in self.events}
        if any(card.event != events[card.card_id] for card in self.cards):
            raise ValueError("Checkpoint card does not match input event")
        return self
