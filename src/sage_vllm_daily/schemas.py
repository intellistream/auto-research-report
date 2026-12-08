"""Shared contracts between collection, analysis and delivery."""

import hashlib
import json
import re
import unicodedata
from typing import Literal

from pydantic import AwareDatetime, Field, HttpUrl, model_validator

from sage_vllm_daily.contracts.base import Contract as Contract
from sage_vllm_daily.contracts.base import NonEmptyText as NonEmptyText
from sage_vllm_daily.contracts.card_content import CardReportContent, report_input_digest
from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.evidence import EvidenceCardV2 as BaseEvidenceCardV2

Repository = Literal["vllm-project/vllm", "vllm-project/vllm-ascend"]
ReviewField = Literal[
    "problem",
    "mechanism",
    "performance",
    "conditions",
    "limitations",
    "format",
    "relevance",
    "report_section",
]
IssueType = Literal[
    "unsupported", "overclaim", "number_mismatch", "condition_missing", "evidence_gap", "format"
]
ReviewStatus = Literal["needs_review", "auto_passed", "escalated"]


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
    reason: NonEmptyText | None = None
    issue_type: IssueType
    target: Literal["search", "research", "human"]
    search_hint: NonEmptyText | None = None
    severity: Literal["blocker", "major", "minor"]
    source: Literal["rule", "llm"]
    fingerprint: str = Field(default="", pattern=r"^[0-9a-f]{64}$")

    @property
    def needs_evidence(self) -> bool:
        return self.target == "search" and (
            (self.issue_type == "evidence_gap" and self.field != "format")
            or (self.issue_type == "condition_missing" and self.field == "conditions")
        )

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
    report_section: ReportSectionAssignment | None = None

    def check_review_references(self, card_id: str) -> None:
        items = {item.item_id: item for item in self.evidence_items}
        if len(items) != len(self.evidence_items):
            raise ValueError("Duplicate evidence item IDs")
        if self.report_section is not None:
            if not set(self.report_section.evidence_item_ids) <= items.keys():
                raise ValueError("Unknown classification evidence IDs")
            section = self.report_section.section_id
            if section is not None and (section == "papers") != is_paper_source(self):
                raise ValueError("Classification conflicts with source kind")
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
    """One archived arXiv observation without fabricated pull-request fields."""

    schema_version: Literal["1.0"] = "1.0"
    source_type: Literal["arxiv"] = "arxiv"
    event_id: NonEmptyText
    arxiv_id: NonEmptyText
    version: NonEmptyText | None = None
    title: NonEmptyText
    url: HttpUrl
    event_type: Literal["first_submission", "version_update", "publication"]
    date_note: str | None = Field(default=None, exclude_if=lambda value: value is None)
    occurred_at: AwareDatetime
    observed_at: AwareDatetime
    abstract: NonEmptyText
    provenance: Literal["arxiv", "synthetic"]

    @model_validator(mode="after")
    def identity(self):
        if self.observed_at < self.occurred_at:
            raise ValueError("observed_at must not precede occurred_at")
        if self.version is not None and not re.fullmatch(r"v[1-9]\d*", self.version):
            raise ValueError("arXiv version must look like v1, v2, ...")
        suffix = self.version or ""
        expected = f"https://arxiv.org/abs/{self.arxiv_id}{suffix}"
        normalized = str(self.url).rstrip("/").replace("http://", "https://", 1)
        if normalized != expected:
            raise ValueError("Paper URL must match the arXiv identifier and version")
        return self


class PullRequestActivity(Contract):
    """One dated source event retained on a PR-level analysis subject."""

    event_id: NonEmptyText
    event_type: Literal[
        "opened",
        "merged",
        "closed",
        "reopened",
        "issue_comment",
        "issue_comment_edited",
        "review",
        "review_comment",
        "review_comment_edited",
        "code_revision",
    ]
    occurred_at: AwareDatetime
    response_id: NonEmptyText
    locator: NonEmptyText
    time_basis: NonEmptyText
    version_sha: NonEmptyText | None = None
    version_relation: Literal[
        "selected_head",
        "other_revision",
        "pr_activity",
    ] = "pr_activity"


class PatchCoverage(Contract):
    """What the archived GitHub files response exposes for the selected version."""

    material_id: NonEmptyText
    total_files: int = Field(ge=0, strict=True)
    files_with_patch: int = Field(ge=0, strict=True)
    unavailable: dict[NonEmptyText, Literal["binary_or_unavailable", "empty_patch"]] = Field(
        default_factory=dict
    )

    @model_validator(mode="after")
    def counts_match(self):
        if self.files_with_patch + len(self.unavailable) != self.total_files:
            raise ValueError("Patch coverage must account for every changed file")
        return self


class PullRequestVersion(Contract):
    """Stable code version selected for one PR card in this report batch."""

    base_sha: NonEmptyText
    head_sha: NonEmptyText
    selection: Literal[
        "latest_admissible_archived_diff",
        "observed_record_without_patch",
    ]
    patch: PatchCoverage | None = None

    @model_validator(mode="after")
    def patch_matches_selection(self):
        if self.selection == "latest_admissible_archived_diff" and self.patch is None:
            raise ValueError("Archived diff selection requires patch coverage")
        if self.selection == "observed_record_without_patch" and self.patch is not None:
            raise ValueError("A version without an archived patch cannot claim patch coverage")
        return self


class PullRequestSubject(Contract):
    """One PR-level initial-analysis unit with its report-window activity."""

    schema_version: Literal["1.0"] = "1.0"
    subject_type: Literal["github_pull_request"] = "github_pull_request"
    subject_id: NonEmptyText
    repository: Repository
    pr_number: int = Field(gt=0)
    title: NonEmptyText
    url: HttpUrl
    status: Literal["open", "merged", "closed"]
    observed_at: AwareDatetime
    body: str
    provenance: Literal["github", "synthetic"]
    version: PullRequestVersion
    activity_events: list[PullRequestActivity] = Field(min_length=1)

    @property
    def event_id(self) -> str:
        """Compatibility accessor for agents and budgets that consume an input ID."""
        return self.subject_id

    @property
    def occurred_at(self):
        """Earliest included activity; the full list remains authoritative."""
        return min(event.occurred_at for event in self.activity_events)

    @model_validator(mode="after")
    def identity_and_activity(self):
        expected_id = f"github:pull:{self.repository}:{self.pr_number}"
        if self.subject_id != expected_id:
            raise ValueError("PR subject_id must match repository and pr_number")
        expected_url = f"https://github.com/{self.repository}/pull/{self.pr_number}"
        if str(self.url).rstrip("/") != expected_url:
            raise ValueError("PR subject URL must match repository and pr_number")
        ids = [event.event_id for event in self.activity_events]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate activity event ID")
        if any(event.occurred_at > self.observed_at for event in self.activity_events):
            raise ValueError("PR activity cannot follow the selected observation")
        selected_heads = [
            event.version_sha
            for event in self.activity_events
            if event.version_relation == "selected_head"
        ]
        if any(sha != self.version.head_sha for sha in selected_heads):
            raise ValueError("Selected-head activity must match the analyzed version")
        return self


class PaperSubject(Contract):
    """One version-pinned paper analysis unit backed by archived abstract evidence."""

    schema_version: Literal["1.0"] = "1.0"
    subject_type: Literal["arxiv_paper"] = "arxiv_paper"
    subject_id: NonEmptyText
    arxiv_id: NonEmptyText
    version: NonEmptyText
    title: NonEmptyText
    url: HttpUrl
    observed_at: AwareDatetime
    provenance: Literal["arxiv", "synthetic"]
    activity_events: list[PaperEvent] = Field(min_length=1)

    @property
    def event_id(self) -> str:
        return self.subject_id

    @property
    def occurred_at(self):
        return min(event.occurred_at for event in self.activity_events)

    @model_validator(mode="after")
    def identity_and_activity(self):
        if not re.fullmatch(r"v[1-9]\d*", self.version):
            raise ValueError("Paper subject requires an explicit arXiv version")
        if self.subject_id != f"arxiv:{self.arxiv_id}@{self.version}":
            raise ValueError("Paper subject_id must match the arXiv identifier and version")
        expected = f"https://arxiv.org/abs/{self.arxiv_id}{self.version}"
        if str(self.url).rstrip("/").replace("http://", "https://", 1) != expected:
            raise ValueError("Paper subject URL must name the pinned arXiv version")
        ids = [event.event_id for event in self.activity_events]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate paper activity event ID")
        if any(
            event.arxiv_id != self.arxiv_id or event.version != self.version
            for event in self.activity_events
        ):
            raise ValueError("Paper activity must match the subject identifier and version")
        if any(event.occurred_at > self.observed_at for event in self.activity_events):
            raise ValueError("Paper activity cannot follow the selected observation")
        return self


InputEvent = RawEvent | PaperEvent
AnalysisSubject = PullRequestSubject | PaperSubject


class Snapshot(Contract):
    schema_version: Literal["1.0"] = "1.0"
    collection_complete: bool
    collection_notes: list[str] = Field(default_factory=list)
    events: list[InputEvent]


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
    event: InputEvent | AnalysisSubject
    analysis: Analysis
    analysis_source: Literal["fixture", "llm"]
    model: str | None = None
    report_content: CardReportContent | None = None

    @property
    def card_id(self) -> str:
        """Legacy cards use an event ID; PR-level cards use the PR subject ID."""
        return self.event.event_id

    @model_validator(mode="after")
    def check_quotes(self):
        self.check_review_references(self.card_id)
        # A collection PR subject's body is metadata retained for compatibility;
        # only explicitly handed-off items crossed the evidence budget boundary.
        sources = [item.text for item in self.evidence_items]
        if isinstance(self.event, RawEvent):
            sources.insert(0, self.event.body)
        elif isinstance(self.event, PaperEvent):
            sources.insert(0, self.event.abstract)
        for quote in self.analysis.evidence_quotes:
            if not quote.strip() or not any(quote in text for text in sources):
                raise ValueError(
                    "Every evidence quote must occur verbatim in the source body or evidence items"
                )
        return self

    @model_validator(mode="after")
    def check_paper_analysis_shape(self):
        if not isinstance(self.event, (PaperEvent, PaperSubject)):
            return self
        problem = self.analysis.problem.strip()
        mechanism = self.analysis.mechanism.strip()
        if (
            not self.analysis.relevant
            and not problem
            and not mechanism
            and self.analysis.performance_summary is None
        ):
            return self
        if re.search(r"[?？]", problem) or re.search(
            r"(?:^|[，。；、\s])(?:如何|怎样|怎么|是否|为何|为什么|能否|何种|哪些)",
            problem,
        ):
            raise ValueError("Paper problem must be a declarative statement, not a question")
        if not re.match(r"^Key idea：\S", mechanism):
            raise ValueError("Paper mechanism must start with 'Key idea：'")
        if not re.search(r"\nDesign：\s*\n1[.、]\s*\S", mechanism):
            raise ValueError("Paper mechanism must contain a numbered Design list")
        if self.analysis.performance_summary is not None:
            result_cue = re.compile(
                r"experiment|evaluation|results?|benchmark|measur|achiev|demonstrat|report|"
                r"speedup|reduc|decreas|increas|improv|outperform|lower|higher|save|"
                r"实验|评估|结果|基准|测量|报告|达到|加速|降低|减少|提升|优于|缩短|节省",
                re.I,
            )
            quantified_faster = re.compile(
                r"\b(?:is|are|was|were|runs?|ran|decodes?|decoded)\b"
                r"[^.!?。！？\n]{0,120}?(?<![\w.])\d+(?:\.\d+)?\s*(?:%|x|×)"
                r"\s+faster\s+than\b",
                re.I,
            )
            reported_performance = re.compile(
                r"\b(?:delivers?|delivered|sustains?|sustained|attains?|attained)\b"
                r"\s+(?:up\s+to\s+)?(?<![\w.])\d+(?:\.\d+)?\s*(?:x|×|%)"
                r"\s+(?:of\s+)?(?:the\s+)?(?:serving\s+|inference\s+)?"
                r"(?:throughput|performance|speed)\s+(?:of|over|versus|vs\.?)\s+\S",
                re.I,
            )
            prospective = re.compile(
                r"\b(?:aims?|goals?|objectives?|plans?|expects?|expected|hopes?|"
                r"intends?|intended|seeks?|designed\s+to|potentially|"
                r"if|unless|assuming|suppos(?:e[sd]?|ing)|"
                r"hypothesiz(?:e[sd]?|ing)|propos(?:e[sd]?|ing)|may|might|could|would|should|will)\b",
                re.I,
            )
            negated_performance = re.compile(
                r"\b(?:not|never|cannot|can't|doesn't|don't|didn't|fail(?:s|ed)?\s+to)"
                r"\s+(?:deliver(?:s|ed)?|sustain(?:s|ed)?|attain(?:s|ed)?|improve(?:s|d)?)\b",
                re.I,
            )
            if not any(
                any(
                    (
                        result_cue.search(sentence)
                        or quantified_faster.search(sentence)
                        or reported_performance.search(sentence)
                    )
                    and not prospective.search(
                        re.sub(
                            r"\bservice[\s-]+level[\s-]+objectives?\b",
                            "SLO",
                            sentence,
                            flags=re.I,
                        )
                    )
                    and not negated_performance.search(sentence)
                    # Layout breaks must not detach a result from its plan or condition.
                    for sentence in re.split(r"(?<=[.!?。！？])\s+", re.sub(r"\s+", " ", quote))
                )
                for quote in self.analysis.evidence_quotes
            ):
                raise ValueError("Paper effect statement requires experimental or result evidence")
        return self

    @model_validator(mode="after")
    def check_report_content(self):
        if self.report_content is None:
            return self
        content = self.report_content
        if content.card_id != self.card_id:
            raise ValueError("report_content belongs to another card")
        if content.input_digest != report_input_digest(self.model_dump(mode="json")):
            raise ValueError("report_content is stale for this event, analysis or evidence")
        sources = {item.item_id: item.text for item in self.evidence_items}
        for source_id, text in content.packet.sources.items():
            if sources.get(source_id) != text:
                raise ValueError("report_content source does not match card evidence_items")
        return self


class EvidenceCardV2(BaseEvidenceCardV2, ReviewState):
    """Add loop state without duplicating v2 claims, measurements or source validation."""

    review_status: ReviewStatus = "needs_review"

    @model_validator(mode="after")
    def check_review(self):
        self.check_review_references(self.card_id)
        return self


def card_pull_request(card) -> tuple[str, int] | None:
    """The pull request a card belongs to, from its origin (v2) or event (v1).

    Both live here because search and review must agree on what "this card's PR"
    means: an item found at another PR is another event's evidence.
    """
    origin = getattr(card, "origin", None)
    if getattr(origin, "kind", None) == "github_pr":
        return origin.repository, origin.pr_number
    event = getattr(card, "event", None)
    repository = getattr(event, "repository", None)
    number = getattr(event, "pr_number", None)
    if not repository or number is None:
        return None
    return repository, number


def is_paper_source(value) -> bool:
    """Recognize explicit paper identity on both card versions and input events."""
    if getattr(getattr(value, "origin", None), "kind", None) == "paper":
        return True
    return isinstance(getattr(value, "event", value), (PaperEvent, PaperSubject))


def card_paper(card) -> tuple[str, str] | None:
    """Return the explicit paper identifier and version for v1 or v2 cards."""
    origin = getattr(card, "origin", None)
    if getattr(origin, "kind", None) == "paper":
        identifier = origin.identifier.removeprefix("arXiv:").strip()
        version = origin.version
        if not identifier or not version:
            return None
        # V2 also represents non-arXiv publications and synthetic fixtures, whose
        # version labels are intentionally not constrained to arXiv's ``vN`` form.
        return (
            (identifier.removesuffix(version), version)
            if re.fullmatch(r"v[1-9]\d*", version)
            else (identifier, version)
        )
    event = getattr(card, "event", None)
    if isinstance(event, (PaperEvent, PaperSubject)) and event.version is not None:
        return event.arxiv_id, event.version
    return None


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

    assignment = getattr(card, "report_section", None)
    if assignment is not None:
        content["report_section"] = assignment.model_dump(exclude={"status", "verification"})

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
