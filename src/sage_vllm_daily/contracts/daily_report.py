"""Provisional upstream display handoff; does not replace evidence/claim models."""

import re
from datetime import date
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import AfterValidator, Field, HttpUrl, model_validator

from sage_vllm_daily.schemas import Contract, NonEmptyText, Repository


def validate_chapter_summary(text):
    if (
        not isinstance(text, str)
        or not 1 <= len(text) <= 180
        or text != text.strip()
        or "\n" in text
        or "\r" in text
        or not re.search(r"[\u4e00-\u9fff]", text)
        or re.search(r"[\[\]{}#*`]|^问题总结[：:]", text)
        or re.search(r"[。！？!?][”’」』\"']*\s*\S", text)
    ):
        raise ValueError("chapter summary must be one plain Chinese sentence")
    return text


ChapterSummaryText = Annotated[
    NonEmptyText, Field(max_length=180), AfterValidator(validate_chapter_summary)
]

Chapter = Literal[
    "startup",
    "scheduling",
    "prefill",
    "pd_transfer",
    "decode",
    "speculative",
    "output_return",
    "resource_reclaim",
    "papers",
]
DiagramNode = Literal[
    "startup",
    "scheduling",
    "prefill",
    "pd_transfer",
    "decode",
    "speculative",
    "output_return",
    "resource_reclaim",
]


class SourceLink(Contract):
    label: NonEmptyText
    url: NonEmptyText

    @model_validator(mode="after")
    def valid_link(self):
        parsed = urlsplit(self.url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.username
            or parsed.password
        ):
            raise ValueError("source URL must be HTTP(S) without credentials")
        if any(c.isspace() for c in self.url):
            raise ValueError("source URL must not contain whitespace")
        return self


class PRCandidate(Contract):
    repository: Repository
    pr_number: int = Field(gt=0)
    title: NonEmptyText
    event_id: NonEmptyText | None = None
    screening: Literal["relevant", "irrelevant", "uncertain"] | None = None
    exclusion_reason: NonEmptyText | None = None
    source_issue: NonEmptyText | None = None

    @property
    def identity(self):
        return self.repository, self.pr_number


class CandidateDiagnostic(Contract):
    """A candidate that is not a confirmed merge of this day.

    Deliberately a different type from `PRCandidate`: this row can never be rendered as a
    pull request of the day, and `date_state` is required so a reader is told whether the
    date was verified before anything else about the row is read.
    """

    record_id: NonEmptyText
    repository: Repository
    pr_number: int = Field(gt=0)
    title: str | None = None
    url: HttpUrl
    date_state: Literal["index_only_in", "index_only_out", "confirmed_out", "unresolved"]
    disposition: Literal[
        "confirmed_out",
        "index_out_unverified",
        "failed",
        "screened_out",
        "budget_stopped",
        "retained",
        "not_screened",
        "date_unconfirmed",
    ]
    reason: NonEmptyText
    evidence: list[str] = Field(default_factory=list)


class PROutcome(Contract):
    candidate: PRCandidate
    status: Literal["included", "excluded", "pending"]
    reason: NonEmptyText
    body_disposition: Literal["include", "merge", "supplement", "ledger"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    body_target_card_id: NonEmptyText | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ReportContent(Contract):
    # Display projection; production retains its distinct original report_content.
    chapter: Chapter
    title_zh: NonEmptyText
    original_title: NonEmptyText | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    title_status: Literal["reused", "generated", "failed"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    title_error: NonEmptyText | None = Field(default=None, exclude_if=lambda value: value is None)
    body: NonEmptyText | None = None
    body_source: Literal["assembled_report_content", "analysis_projection"] | None = None
    problem: NonEmptyText | None = None
    optimization: NonEmptyText | None = None
    effects_and_limits: NonEmptyText | None = None
    reader_checked: bool = Field(default=False, exclude_if=lambda flag: not flag)
    presentation: Literal["main", "brief"] = Field(
        default="main", exclude_if=lambda lane: lane == "main"
    )
    source_links: Annotated[list[SourceLink], Field(min_length=1)]
    diagram_nodes: list[DiagramNode]
    location_basis: Literal[
        "delivered_chapter", "title_hint", "default_scheduling", "reader_verified"
    ] = Field(
        default="delivered_chapter",
        exclude_if=lambda basis: basis == "delivered_chapter",
        description="Display placement only; title/default fallback is provisional, never a review receipt.",
    )

    @model_validator(mode="after")
    def unique_nodes(self):
        if self.presentation == "brief" and self.body is not None:
            raise ValueError("a brief requires separate checked prose fields")
        if self.body is None and not all(
            (self.problem, self.optimization, self.effects_and_limits)
        ):
            raise ValueError("body or all legacy prose fields are required")
        if (
            self.body is None
            and not self.diagram_nodes
            and self.body_source is None
            and self.chapter != "papers"
        ):
            raise ValueError("legacy content requires diagram positions")
        if len(set(self.diagram_nodes)) != len(self.diagram_nodes):
            raise ValueError("duplicate diagram position")
        return self


class DisplayCard(Contract):
    card_id: NonEmptyText
    work_id: NonEmptyText
    source_type: Literal["ascend", "upstream", "paper"]
    content: ReportContent
    needs_review: bool = Field(default=False, exclude_if=lambda flag: not flag)


class DailyReportInput(Contract):
    schema_version: Literal["daily-report-input/0.2"]
    day: date
    synthetic: bool
    coverage_notice: NonEmptyText | None
    # Preserve the original Card in full. Only the adapter reads its shape.
    cards: list[dict]
    pr_outcomes: list[PROutcome] | None = Field(
        default=None, exclude_if=lambda items: items is None
    )
    pending_cards: list[DisplayCard] = Field(
        default_factory=list, exclude_if=lambda items: not items
    )
    pending_in_body: bool = Field(default=True, exclude_if=lambda flag: flag)

    @model_validator(mode="after")
    def synthetic_notice(self):
        if self.synthetic and not self.coverage_notice:
            raise ValueError("synthetic batches require an explicit coverage notice")
        if any(not card.needs_review for card in self.pending_cards):
            raise ValueError("Draft entries require a review marker")
        return self


class Group(Contract):
    title: NonEmptyText
    card_ids: Annotated[list[NonEmptyText], Field(min_length=1)]


class GroupReply(Contract):
    intro: NonEmptyText
    groups: list[Group]
    chapter_summary: ChapterSummaryText | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class FrontMatterSummaries(Contract):
    overview_chapter_summary: ChapterSummaryText | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    flow_chapter_summary: ChapterSummaryText | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class DailyEntry(Contract):
    number: NonEmptyText
    card: DisplayCard


class DailyGroup(Contract):
    title: NonEmptyText
    entries: list[DailyEntry]


class DailyChapter(Contract):
    key: Chapter
    title: NonEmptyText
    groups: list[DailyGroup]
    intro: str
    chapter_summary: ChapterSummaryText | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class DailyReport(FrontMatterSummaries):
    schema_version: Literal["daily-report/0.4"] = "daily-report/0.4"
    day: date
    synthetic: bool
    coverage_notice: NonEmptyText | None
    summary: str
    chapters: list[DailyChapter]
    numbers: dict[str, str]
    diagram_numbers: dict[str, list[str]]
    pending_prs: list[PROutcome] = Field(default_factory=list, exclude_if=lambda items: not items)
