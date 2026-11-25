"""Versioned business handoffs. Runtime traces, clients and budgets stay in memory."""

import hashlib
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.reporting import StructuredReport
from sage_vllm_daily.retrieval.contracts import ScreeningReceipt
from sage_vllm_daily.schemas import (
    AnalysisSubject,
    EvidenceCard,
    EvidenceItem,
    InputEvent,
    PaperSubject,
    PullRequestSubject,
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


class SourceExcerpt(Handoff):
    """Exact character range in one archived material, with an exclusive end."""

    material_id: str = Field(min_length=1)
    start: int = Field(gt=0)
    end: int = Field(gt=0)


class EvidenceAttachment(Handoff):
    """One initial-round evidence item plus the identity it came from.

    `item.item_id` is the collection material ID, so the attachment stays traceable
    to `Material -> RawResponse` without copying the collection into the handoff.
    """

    # Compatibility field name: SearchEvents stores a PR subject_id here; the old
    # snapshot path stores an event_id.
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
    source_excerpt: SourceExcerpt | None = Field(default=None, exclude_if=lambda span: span is None)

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
        if self.source_excerpt is not None:
            excerpt = self.source_excerpt
            if (
                self.truncated
                or excerpt.end - excerpt.start != len(self.item.text)
                or self.material_id != f"{excerpt.material_id}:chars:{excerpt.start}-{excerpt.end}"
            ):
                raise ValueError("Evidence excerpt does not match the archived range identity")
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

    # Analysis-unit ID (PR subject_id for collection input, event_id otherwise).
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

    # Analysis-unit ID; name retained for serialized checkpoint compatibility.
    event_id: str = Field(min_length=1)
    material_id: str = Field(min_length=1)
    cause: str = Field(min_length=1)


class PreparedInput(Handoff):
    snapshot: Snapshot
    # Compatibility event projection. Collection-backed analysis uses `subjects`
    # as the card units while retaining these dated events for older consumers.
    events: list[InputEvent]
    subjects: list[AnalysisSubject] = Field(default_factory=list)
    # Explicit for intraday pilots; legacy snapshots may omit it. Search and
    # analysis must share this material cutoff, never silently advance it.
    evidence_as_of: AwareDatetime | None = None
    # Optional so old batches and checkpoints keep validating unchanged.
    evidence: list[EvidenceAttachment] = Field(default_factory=list)
    evidence_gaps: list[EvidenceGap] = Field(default_factory=list)
    omitted: list[OmittedMaterial] = Field(default_factory=list)
    # Only retained decisions cross this boundary.  The complete inventory and
    # irrelevant receipts remain in the archived selection plan/request.
    screening: list[ScreeningReceipt] = Field(default_factory=list)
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
        subject_ids = [subject.subject_id for subject in self.subjects]
        if len(subject_ids) != len(set(subject_ids)):
            raise ValueError("Duplicate PR analysis subject")
        if self.subjects:
            selected_events = {event.event_id: event for event in self.events}
            activity_ids = [
                event.event_id for subject in self.subjects for event in subject.activity_events
            ]
            if len(activity_ids) != len(set(activity_ids)):
                raise ValueError("One source event cannot belong to multiple PR subjects")
            if set(activity_ids) != set(ids):
                raise ValueError("PR subjects must account for every selected event")
            for subject in self.subjects:
                for activity in subject.activity_events:
                    event = selected_events[activity.event_id]
                    if isinstance(subject, PullRequestSubject):
                        if not hasattr(event, "repository") or (
                            event.repository,
                            event.pr_number,
                        ) != (subject.repository, subject.pr_number):
                            raise ValueError(
                                "PR subject contains an event from another pull request"
                            )
                        if event.occurred_at != activity.occurred_at:
                            raise ValueError(
                                "PR activity timestamp does not match the selected event"
                            )
                    elif isinstance(subject, PaperSubject) and event != activity:
                        raise ValueError("Paper subject event does not match the selected event")
        return self

    def analysis_inputs(self) -> list[InputEvent | AnalysisSubject]:
        """Return collection subjects, or legacy events when no subjects exist."""
        return list(self.subjects or self.events)

    def analysis_ids(self) -> set[str]:
        return {item.event_id for item in self.analysis_inputs()}

    @model_validator(mode="after")
    def evidence_attached(self):
        selected = self.analysis_ids()
        subjects = {subject.subject_id: subject for subject in self.subjects}
        by_material: dict[str, tuple[str, str]] = {}
        locators: set[tuple[str, str]] = set()
        for attachment in self.evidence:
            if attachment.event_id not in selected:
                raise ValueError("Evidence belongs to an unselected event")
            subject = subjects.get(attachment.event_id)
            if isinstance(subject, PullRequestSubject):
                if attachment.record_id != subject.subject_id:
                    raise ValueError("Evidence record does not match the PR subject")
                patch = subject.version.patch
                if attachment.item.source_type == "diff" and (
                    patch is None or attachment.material_id != patch.material_id
                ):
                    raise ValueError("Evidence diff does not match the selected PR version")
            elif isinstance(subject, PaperSubject):
                if attachment.record_id != f"arxiv:{subject.arxiv_id}":
                    raise ValueError("Evidence record does not match the paper subject")
                if attachment.item.source_type != "arxiv_abstract":
                    raise ValueError("Initial paper evidence must be the archived abstract")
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
        selected = self.analysis_ids()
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
        selected = self.analysis_ids()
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
    def screening_accounted(self):
        if not self.screening:
            return self  # Legacy snapshots and collections have no receipt field.
        selected = (
            {
                subject.subject_id
                for subject in self.subjects
                if isinstance(subject, PullRequestSubject)
            }
            if self.subjects
            else {event.event_id for event in self.events if hasattr(event, "repository")}
        )
        ids = [receipt.record_id for receipt in self.screening]
        if len(ids) != len(set(ids)) or set(ids) != selected:
            raise ValueError("Screening receipts must cover every PR analysis input exactly once")
        # Only a verified exclusion is barred here. A receipt whose screen failed or never
        # ran is retained on purpose, so its conservative verdict may still be "irrelevant"
        # in an archive that predates outcomes; that one is analysed rather than dropped.
        if any(receipt.excludes for receipt in self.screening):
            raise ValueError("A verified irrelevant receipt cannot enter analysis")
        return self

    def evidence_index(self) -> dict[str, list[EvidenceItem]]:
        """Internal index: event -> its evidence items, in declared order."""
        index: dict[str, list[EvidenceItem]] = {}
        for attachment in self.evidence:
            index.setdefault(attachment.event_id, []).append(attachment.item)
        return index

    def gap_index(self) -> dict[str, EvidenceGap]:
        """Internal index: event -> why its evidence is incomplete."""
        return {gap.event_id: gap for gap in self.evidence_gaps}

    def screening_index(self) -> dict[str, ScreeningReceipt]:
        """Internal index: analysis unit -> its auditable routing decision."""
        return {receipt.record_id: receipt for receipt in self.screening}


class AnalysisUsage(Handoff):
    tokens: int = Field(default=0, ge=0, strict=True)
    tool_calls: int = Field(default=0, ge=0, strict=True)
    seconds: float = Field(default=0, ge=0, allow_inf_nan=False)


class AnalysisReceipt(Handoff):
    """One current-run outcome for one initial-analysis input."""

    event_id: str = Field(min_length=1)
    status: Literal["succeeded", "failed", "reused"]
    input_sha256: Digest
    analysis_fingerprint: Digest
    usage: AnalysisUsage = Field(default_factory=AnalysisUsage)
    error_type: str | None = None
    retryable: bool | None = None

    @model_validator(mode="after")
    def outcome_matches(self):
        failed = self.status == "failed"
        if failed != (self.error_type is not None) or failed != (self.retryable is not None):
            raise ValueError("Only failed analysis receipts carry failure metadata")
        return self


class AnalysisFailure(Handoff):
    event_id: str
    stage: Literal["analysis"] = "analysis"
    error_type: str
    retryable: bool = False
    report_section: ReportSectionAssignment | None = None


class AnalyzedBatch(PreparedInput):
    cards: list[EvidenceCard]

    analysis_failures: list[AnalysisFailure] = Field(default_factory=list)
    analysis_fingerprint: Digest | None = None
    analysis_receipts: list[AnalysisReceipt] = Field(default_factory=list)

    @model_validator(mode="after")
    def cards_match(self):
        success = [card.card_id for card in self.cards]
        failed = [failure.event_id for failure in self.analysis_failures]
        inputs = {item.event_id: item for item in self.analysis_inputs()}
        if len(set(success + failed)) != len(success + failed) or set(success + failed) != set(
            inputs
        ):
            raise ValueError("Card IDs and analysis failures must partition the analysis inputs")
        if success != [input_id for input_id in inputs if input_id not in failed]:
            raise ValueError("Card IDs must match successful analysis inputs in order")
        if any(card.event != inputs[card.card_id] for card in self.cards):
            raise ValueError("Card input does not match prepared input")
        if self.analysis_receipts:
            receipts = {receipt.event_id: receipt for receipt in self.analysis_receipts}
            if len(receipts) != len(self.analysis_receipts) or set(receipts) != set(inputs):
                raise ValueError("Analysis receipts must partition the analysis inputs")
            if self.analysis_fingerprint is None or any(
                receipt.analysis_fingerprint != self.analysis_fingerprint
                for receipt in receipts.values()
            ):
                raise ValueError("Analysis receipts require one matching fingerprint")
            if any(receipts[key].status == "failed" for key in success):
                raise ValueError("Successful cards cannot carry failed receipts")
            if any(receipts[key].status != "failed" for key in failed):
                raise ValueError("Analysis failures require failed receipts")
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

    @model_validator(mode="after")
    def incomplete_analysis_cannot_pass(self):
        if self.analysis_failures and self.report_review == "auto_passed":
            raise ValueError("Initial analysis failures require an escalated partial draft")
        return self


class AnalysisCheckpoint(PreparedInput):
    status: Literal["running", "failed", "complete"] = "failed"
    cards: list[EvidenceCard]
    failures: list[AnalysisFailure]
    analysis_fingerprint: Digest | None = None
    analysis_receipts: list[AnalysisReceipt] = Field(default_factory=list)

    @model_validator(mode="after")
    def accounted_results(self):
        success = [card.card_id for card in self.cards]
        failed = [failure.event_id for failure in self.failures]
        accounted = set(success + failed)
        inputs = {item.event_id: item for item in self.analysis_inputs()}
        if len(accounted) != len(success + failed) or not accounted <= inputs.keys():
            raise ValueError("Checkpoint requires unique results and failures for known inputs")
        if self.status != "running" and accounted != inputs.keys():
            raise ValueError("Terminal checkpoint must account for every analysis input")
        if (self.status == "failed" and not failed) or (self.status == "complete" and failed):
            raise ValueError("Checkpoint status conflicts with analysis failures")
        if any(card.event != inputs[card.card_id] for card in self.cards):
            raise ValueError("Checkpoint card does not match analysis input")
        if self.analysis_receipts or self.status != "failed":
            receipts = {receipt.event_id: receipt for receipt in self.analysis_receipts}
            if len(receipts) != len(self.analysis_receipts) or receipts.keys() != accounted:
                raise ValueError("Checkpoint receipts must cover every completed attempt")
            if self.analysis_fingerprint is None or any(
                receipt.analysis_fingerprint != self.analysis_fingerprint
                for receipt in receipts.values()
            ):
                raise ValueError("Checkpoint receipts require one matching fingerprint")
            if any(receipts[key].status == "failed" for key in success):
                raise ValueError("Checkpoint cards cannot carry failed receipts")
            if any(receipts[key].status != "failed" for key in failed):
                raise ValueError("Checkpoint failures require failed receipts")
        return self
