"""Shared contracts between collection, analysis and delivery."""

import hashlib
import json
import unicodedata
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl, model_validator

from sage_vllm_daily.evidence import EvidenceCardV2 as BaseEvidenceCardV2

Repository = Literal["vllm-project/vllm", "vllm-project/vllm-ascend"]
NonEmptyText = Annotated[str, Field(min_length=1, pattern=r"\S")]
ReviewField = Literal[
    "problem", "mechanism", "performance", "conditions", "limitations", "format", "relevance"
]
IssueType = Literal[
    "unsupported", "overclaim", "number_mismatch", "condition_missing", "evidence_gap", "format"
]
ReviewStatus = Literal["needs_review", "auto_passed", "escalated"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EvidenceItem(Contract):
    item_id: NonEmptyText
    source_type: Literal[
        "pr_body",
        "review_comment",
        "issue_comment",
        "diff",
        "arxiv_abstract",
        "arxiv_section",
        "arxiv_table",
    ]
    locator: NonEmptyText
    text: NonEmptyText
    retrieved_at: AwareDatetime
    retrieved_round: int = Field(ge=0, strict=True)
    # The text is a prefix of the material at `locator`, not the whole of it. A
    # later observation may extend it in place; see evidence_upgrade.
    truncated: bool = Field(default=False, strict=True)


class ReviewIssue(Contract):
    issue_id: NonEmptyText
    card_id: NonEmptyText
    field: ReviewField
    claim: NonEmptyText
    issue_type: IssueType
    target: Literal["search", "research", "human"]
    search_hint: NonEmptyText | None = None
    severity: Literal["blocker", "major", "minor"]
    source: Literal["rule", "llm"]
    fingerprint: str = Field(default="", pattern=r"^[0-9a-f]{64}$")

    @staticmethod
    def make_fingerprint(field: ReviewField, issue_type: IssueType, claim: str) -> str:
        """SHA-256 of field, type and NFKC/casefold/whitespace-normalized claim."""
        normalized = " ".join(unicodedata.normalize("NFKC", claim).casefold().split())
        payload = json.dumps(
            [field, issue_type, normalized], ensure_ascii=False, separators=(",", ":")
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @model_validator(mode="after")
    def check_issue(self):
        if self.target == "search" and self.search_hint is None:
            raise ValueError("search target requires search_hint")
        expected = self.make_fingerprint(self.field, self.issue_type, self.claim)
        if self.fingerprint and self.fingerprint != expected:
            raise ValueError("fingerprint must match field, issue_type and normalized claim")
        self.fingerprint = expected
        return self


class ClaimCheck(Contract):
    claim: NonEmptyText
    field: ReviewField
    verdict: Literal["supported", "partial", "unsupported"]
    evidence_item_ids: list[NonEmptyText]

    @model_validator(mode="after")
    def check_support(self):
        if self.verdict != "unsupported" and not self.evidence_item_ids:
            raise ValueError("Supported/partial claims require evidence_item_ids")
        return self


class ReviewVerdict(Contract):
    card_id: NonEmptyText
    round: int = Field(ge=0, strict=True)
    decision: Literal["pass", "revise", "escalate"]
    issues: list[ReviewIssue]
    claim_checks: list[ClaimCheck]
    escalate_reason: NonEmptyText | None = None

    @model_validator(mode="after")
    def check_verdict(self):
        if self.decision == "pass" and any(i.severity in {"blocker", "major"} for i in self.issues):
            raise ValueError("Passing review cannot contain blocker/major issues")
        if self.decision == "pass" and any(c.verdict == "unsupported" for c in self.claim_checks):
            raise ValueError("Passing review cannot contain unsupported claims")
        if self.decision == "escalate" and self.escalate_reason is None:
            raise ValueError("escalate requires escalate_reason")
        if any(issue.card_id != self.card_id for issue in self.issues):
            raise ValueError("Review issues must belong to the same card")
        if len({issue.issue_id for issue in self.issues}) != len(self.issues):
            raise ValueError("Duplicate issue IDs in review")
        return self


class SearchOutcome(Contract):
    issue_id: NonEmptyText
    found: bool = Field(strict=True)
    new_item_ids: list[NonEmptyText]

    @model_validator(mode="after")
    def check_outcome(self):
        if not self.found and self.new_item_ids:
            raise ValueError("Unsuccessful search cannot supply new_item_ids")
        if len(set(self.new_item_ids)) != len(self.new_item_ids):
            raise ValueError("Duplicate new_item_ids")
        return self


class LoopGuardConfig(Contract):
    max_rounds: int = Field(default=8, gt=0, strict=True)
    max_tokens_per_card: int = Field(gt=0, strict=True)
    max_tool_calls_per_card: int = Field(gt=0, strict=True)
    max_seconds_per_card: float = Field(gt=0, allow_inf_nan=False)
    no_progress_rounds: int = Field(default=2, gt=0, strict=True)


class RevisionNote(Contract):
    status: Literal["fixed", "weakened", "removed", "cannot_fix"]
    explanation: NonEmptyText


class ReviewState(Contract):
    """Loop metadata shared by the legacy card and the existing v2 card extension."""

    evidence_items: list[EvidenceItem] = Field(default_factory=list)
    round: int = Field(default=0, ge=0, strict=True)
    review_history: list[ReviewVerdict] = Field(default_factory=list)
    revision_notes: dict[NonEmptyText, RevisionNote] = Field(default_factory=dict)
    final_status: Literal["pending", "passed", "escalated"] = "pending"
    review_status: ReviewStatus = "needs_review"

    def check_review_references(self, card_id: str) -> None:
        items = {item.item_id: item for item in self.evidence_items}
        if len(items) != len(self.evidence_items):
            raise ValueError("Duplicate evidence item IDs")
        if any(item.retrieved_round > self.round for item in items.values()):
            raise ValueError("Evidence retrieved_round must not exceed card round")
        previous_round = -1
        for review in self.review_history:
            if review.card_id != card_id:
                raise ValueError("Review history belongs to another card")
            if not previous_round < review.round <= self.round:
                raise ValueError("Review history rounds must increase and not exceed card round")
            previous_round = review.round
            available = {key for key, item in items.items() if item.retrieved_round <= review.round}
            if any(not set(check.evidence_item_ids) <= available for check in review.claim_checks):
                raise ValueError("Claim check references unknown or future evidence items")


class RawEvent(Contract):
    schema_version: Literal["1.0"] = "1.0"
    source_type: Literal["github"] = "github"
    event_id: str = Field(min_length=1)
    repository: Repository
    pr_number: int = Field(gt=0)
    title: str = Field(min_length=1)
    url: HttpUrl
    event_type: Literal["opened", "updated", "merged", "closed"]
    occurred_at: AwareDatetime
    observed_at: AwareDatetime
    status: Literal["open", "merged", "closed"]
    body: str = Field(min_length=1)
    provenance: Literal["github", "synthetic"]

    @model_validator(mode="after")
    def check_identity(self):
        if self.observed_at < self.occurred_at:
            raise ValueError("observed_at must not precede occurred_at")
        if self.provenance == "github":
            expected = f"https://github.com/{self.repository}/pull/{self.pr_number}"
            if str(self.url).rstrip("/") != expected:
                raise ValueError("PR URL must match repository and pr_number")
        return self


class PaperEvent(Contract):
    """A paper submission observed at one arXiv version.

    It is a separate type rather than a `RawEvent` with empty PR fields: a paper has
    no repository, no pull request and no status, so expressing it as a GitHub event
    with blanks would make every consumer carry a "maybe missing" branch on the
    majority path. `abstract` is deliberately not called `body`: the archived text of
    a paper is its abstract, and treating it as full text is the overclaim this
    project keeps having to correct.
    """

    schema_version: Literal["1.0"] = "1.0"
    source_type: Literal["arxiv"] = "arxiv"
    event_id: str = Field(min_length=1)
    arxiv_id: str = Field(min_length=1)
    # None means "observed without a pinned version". Never filled from `updated_at`.
    version: str | None = None
    title: str = Field(min_length=1)
    url: HttpUrl
    event_type: Literal["first_submission", "version_update"]
    occurred_at: AwareDatetime
    observed_at: AwareDatetime
    abstract: str = Field(min_length=1)
    provenance: Literal["arxiv", "synthetic"]

    @model_validator(mode="after")
    def check_identity(self):
        if self.observed_at < self.occurred_at:
            raise ValueError("observed_at must not precede occurred_at")
        if self.version is not None and not (
            self.version.startswith("v") and self.version[1:].isdigit()
        ):
            raise ValueError("arXiv version must look like v1, v2, ...")
        expected = f"https://arxiv.org/abs/{self.arxiv_id}"
        if self.version is not None:
            expected = f"{expected}{self.version}"
        normalized = str(self.url).rstrip("/").replace("http://", "https://", 1)
        if normalized != expected:
            raise ValueError("Paper URL must name the same identifier and version")
        return self


# A plain union, not a discriminated one: archives written before `source_type`
# existed have no discriminator value, and the two models forbid extra fields with
# mutually required keys, so the choice is still unambiguous.
InputEvent = RawEvent | PaperEvent


class Snapshot(Contract):
    schema_version: Literal["1.0"] = "1.0"
    collection_complete: bool
    collection_notes: list[str] = Field(default_factory=list)
    events: list[InputEvent]


class AnalysisUnit(Contract):
    """What one structured analysis is about: a source identity at one version.

    A version may only be claimed when the handoff can prove which version the events
    belong to. Only arXiv can: `PaperEvent.version` is the archived Atom version and
    every event of the unit must carry it. No GitHub event reaching this handoff
    carries a version at all -- `RawEvent` has no such field, and the archived
    `code_revision` events are dropped upstream because their date membership is
    `uncertain` -- so a GitHub unit stays unversioned and covers exactly one event.
    Stage 3 owns the witness (an archived head commit) and the grouping that uses it.
    """

    unit_id: str = Field(min_length=1)
    source_type: Literal["github", "arxiv"]
    # "vllm-project/vllm#12345" or "2407.08608" -- the type lives in source_type.
    source_identity: str = Field(min_length=1)
    # "v2" when the source proves it; None otherwise. Never filled from a guess.
    version_identity: str | None = None
    event_ids: list[str] = Field(min_length=1)
    # The subject's title and URL, because they belong to the analysed thing rather
    # than to any one of the events that reported it.
    title: str = Field(min_length=1)
    url: HttpUrl

    @classmethod
    def create(cls, *, source_type, source_identity, version_identity, event_ids, title, url):
        return cls(
            unit_id=cls.canonical_id(
                source_type, source_identity, version_identity, event_ids=event_ids
            ),
            source_type=source_type,
            source_identity=source_identity,
            version_identity=version_identity,
            event_ids=list(event_ids),
            title=title,
            url=url,
        )

    @staticmethod
    def canonical_id(source_type, source_identity, version_identity, *, event_ids):
        """Stable identity. An unversioned unit is identified by its single event.

        Two unproven analyses of one pull request are two different analyses, so they
        must not share an ID; and they may not be merged into one, because nothing
        proves they saw the same code.
        """
        if version_identity is not None:
            return f"{source_type}:{source_identity}@{version_identity}"
        return f"{source_type}:{source_identity}@unknown:{event_ids[0]}"

    @model_validator(mode="after")
    def check_identity(self):
        if len(set(self.event_ids)) != len(self.event_ids):
            raise ValueError("A unit cannot list the same event twice")
        if self.version_identity is None:
            if len(self.event_ids) != 1:
                raise ValueError(
                    "A unit without a proven version covers exactly one event: "
                    "merging events requires a version witness (Stage 3)"
                )
        elif self.source_type == "github":
            raise ValueError(
                "A GitHub unit cannot claim a version: no event arriving here proves "
                "which commit it belongs to; add the archived head witness (Stage 3)"
            )
        elif not (self.version_identity.startswith("v") and self.version_identity[1:].isdigit()):
            raise ValueError("arXiv version identity must look like v1, v2, ...")
        expected = self.canonical_id(
            self.source_type,
            self.source_identity,
            self.version_identity,
            event_ids=self.event_ids,
        )
        if self.unit_id != expected:
            raise ValueError("unit_id must be derived from the source identity and version")
        return self

    def pull_request(self) -> tuple[str, int] | None:
        """The PR this unit analyses, or None for a paper."""
        if self.source_type != "github":
            return None
        repository, _, number = self.source_identity.partition("#")
        return (repository, int(number)) if number.isdigit() else None

    def accepts(self, event: InputEvent) -> bool:
        """Whether this unit may cover the event: same source, identity and version."""
        if isinstance(event, PaperEvent):
            return (
                self.source_type == "arxiv"
                and self.source_identity == event.arxiv_id
                and self.version_identity == event.version
            )
        return self.pull_request() == (event.repository, event.pr_number)


class Analysis(Contract):
    relevant: bool
    relevance_reason: str = ""
    category: Literal[
        "kv_cache", "scheduling", "quantization", "kernel", "communication", "memory", "other"
    ]
    problem: str
    mechanism: str
    evidence_level: Literal["end_to_end", "microbenchmark", "correctness_only", "proposal", "none"]
    performance_summary: str | None
    limitations: list[str]
    evidence_quotes: list[str]

    @model_validator(mode="after")
    def require_evidence(self):
        if self.relevant and not any(q.strip() for q in self.evidence_quotes):
            raise ValueError("Relevant entries require at least one source quote")
        return self


class EvidenceCard(ReviewState):
    # Exactly one scope is set: a single event (legacy shape, unchanged) or a unit
    # plus the events that selected it. Both are optional so archives written before
    # units existed keep validating byte-for-byte.
    event: RawEvent | None = None
    unit: AnalysisUnit | None = None
    events: list[InputEvent] = Field(default_factory=list)
    analysis: Analysis
    analysis_source: Literal["fixture", "llm"]
    model: str | None = None

    @property
    def card_id(self) -> str:
        """Legacy cards keep the event ID; unit cards take the versioned unit ID."""
        return self.unit.unit_id if self.unit is not None else self.event.event_id

    @model_validator(mode="after")
    def scoped(self):
        if self.unit is None:
            if self.event is None:
                raise ValueError("A card needs exactly one scope: an event or a unit")
            if self.events:
                raise ValueError("A single-event card must not also list unit events")
            return self
        if self.event is not None:
            raise ValueError("A card needs exactly one scope: an event or a unit")
        if [item.event_id for item in self.events] != self.unit.event_ids:
            raise ValueError("Card events must match unit.event_ids in order")
        if not all(self.unit.accepts(item) for item in self.events):
            raise ValueError("Card event does not belong to the unit's source version")
        return self

    @model_validator(mode="after")
    def check_quotes(self):
        self.check_review_references(self.card_id)
        # A unit card may only quote archived evidence: there is no single "original
        # body" to fall back on, and picking one event's text would attribute the
        # whole change to that moment.
        sources = [item.text for item in self.evidence_items]
        if self.event is not None:
            sources.append(self.event.body)
        for quote in self.analysis.evidence_quotes:
            if not quote.strip() or not any(quote in text for text in sources):
                raise ValueError(
                    "Every evidence quote must occur verbatim in the source body or evidence items"
                )
        return self


class EvidenceCardV2(BaseEvidenceCardV2, ReviewState):
    """Add loop state without duplicating v2 claims, measurements or source validation."""

    review_status: ReviewStatus = "needs_review"

    @model_validator(mode="after")
    def check_review(self):
        self.check_review_references(self.card_id)
        return self


def card_pull_request(card) -> tuple[str, int] | None:
    """The pull request a card belongs to, from its origin (v2), unit or event (v1).

    Both live here because search and review must agree on what "this card's PR"
    means: an item found at another PR is another event's evidence.
    """
    origin = getattr(card, "origin", None)
    if getattr(origin, "kind", None) == "github_pr":
        return origin.repository, origin.pr_number
    unit = getattr(card, "unit", None)
    if unit is not None:
        return unit.pull_request()
    event = getattr(card, "event", None)
    repository = getattr(event, "repository", None)
    number = getattr(event, "pr_number", None)
    if not repository or number is None:
        return None
    return repository, number


def card_content_hash(card: EvidenceCard | BaseEvidenceCardV2) -> str:
    """Hash analysis only, excluding identity, citations, evidence and loop bookkeeping."""
    if isinstance(card, EvidenceCard):
        content = card.analysis.model_dump(mode="json", exclude={"evidence_quotes"})
    elif isinstance(card, BaseEvidenceCardV2):
        content = card.model_dump(
            mode="json",
            include={
                "relevant",
                "relevance_reason",
                "category",
                "problem",
                "mechanism",
                "effects",
                "measurements",
                "no_measurement_reason",
                "limitations",
                "unknowns",
            },
        )
    else:
        raise TypeError("card_content_hash requires an EvidenceCard or EvidenceCardV2")

    def without_references(value):
        if isinstance(value, dict):
            return {
                key: without_references(item)
                for key, item in value.items()
                if key not in {"evidence_ids", "measurement_id"}
            }
        if isinstance(value, list):
            return [without_references(item) for item in value]
        return value

    payload = json.dumps(
        without_references(content), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
