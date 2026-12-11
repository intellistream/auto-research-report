"""Provisional upstream display handoff; does not replace evidence/claim models."""

import re
import unicodedata
from datetime import date
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import AfterValidator, Field, HttpUrl, PlainSerializer, TypeAdapter, model_validator

from sage_vllm_daily.schemas import Contract, NonEmptyText, Repository


def public_reader_text(value):
    """Reader notices may describe scope, never an internal review queue."""
    text = "".join(ch for ch in value if unicodedata.category(ch) != "Cf")
    if not text.strip():
        raise ValueError("reader notices must not be blank")
    # Source URLs and explicitly named titles/technical terms are reader content,
    # even when their paths or names happen to contain a review-code spelling.
    text = re.sub(r"https?://[^\s<>\"'“”‘’《》，；。]+", " ", text, flags=re.IGNORECASE)
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"\s*_\s*", "_", text)
    # Assignments and Chinese queue headings remain internal even inside quotes;
    # only ordinary names/titles may disambiguate a bare code spelling below.
    if re.search(
        r"待\s*人\s*工\s*审\s*稿(?:\s*签\s*字|\s*:)|读\s*者\s*稿\s*缺\s*项\s*:"
        r"|待\s*核\s*条\s*目\s*:(?!\s*\d+\s*[项条篇](?:\s*[，,。.;；]|\s*$))"
        r"|(?<![a-z0-9_./-])[\"'`]?(?:card_id|reasons)[\"'`]?\s*[:=]"
        r"|(?<![a-z0-9_./-])[\"'`]?review[_-]checklist[\"'`]?\s*[:=]\s*[\[{]",
        text,
    ):
        raise ValueError("internal review details are not allowed in reader notices")
    text = re.sub(r"《[^》\r\n]*》", " ", text)
    text = re.sub(
        r"(?:论文(?:标题|名)?|标题|仓库(?:名称|名)?|项目(?:名称|名)?|技术词|参数)\s*[:：]?\s*"
        r"(?:`[^`\r\n]+`|\"[^\"\r\n]+\"|'[^'\r\n]+'|“[^”\r\n]+”|‘[^’\r\n]+’"
        r"|[a-z0-9_./-]+(?![a-z0-9_./-]|\s*[:=]))",
        " ",
        text,
    )
    text = re.sub(r"(?<![a-z0-9_./:@-])[a-z0-9_./-]+\s*(?=仓库|项目|论文|参数|技术词)", " ", text)
    # Keep ordinary names and count-only disclosures such as 待核条目：3项 valid.
    if re.search(
        r"(?<![a-z0-9_./-])[\"'`]?review[_-]checklist[\"'`]?\s*[:=]"
        r"|(?<![a-z0-9_./-])(?:upstream_alert_unresolved|claim_not_supported"
        r"|reader_receipt_missing|needs_revision|draft_missing"
        r"|checkpoint_receipt_missing(?:_or_unconfirmed)?)(?![a-z0-9_./-])"
        r"|(?<![a-z0-9_./-])github\s*:\s*pull\s*:"
        r"|(?<![a-z0-9_./-])arxiv\s*:\s*[a-z0-9./_-]+\s*@v\d+",
        text,
    ):
        raise ValueError("internal review details are not allowed in reader notices")
    return value


PublicReaderText = Annotated[
    NonEmptyText,
    AfterValidator(public_reader_text),
    PlainSerializer(public_reader_text, return_type=str),
]
ReaderNote = Annotated[
    NonEmptyText,
    Field(max_length=160, pattern=r"^[^\r\n]+$"),
    AfterValidator(public_reader_text),
    PlainSerializer(public_reader_text, return_type=str),
]
_ReaderNotesValue = Annotated[list[ReaderNote], Field(max_length=2)]
_READER_NOTES = TypeAdapter(_ReaderNotesValue)


def serialize_reader_notes(value):
    """Unchecked model copies/construction must satisfy the entire field contract."""
    return _READER_NOTES.validate_python(value)


ReaderNotes = Annotated[
    _ReaderNotesValue,
    PlainSerializer(serialize_reader_notes, return_type=_ReaderNotesValue),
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
    coverage_notice: PublicReaderText | None
    reader_notes: ReaderNotes = Field(
        default_factory=list,
        exclude_if=lambda notes: isinstance(notes, list) and not notes,
        description="Short reader-facing scope and review notices; internal queues stay in run artifacts.",
    )
    # Preserve the original Card in full. Only the adapter reads its shape.
    cards: list[dict]
    pr_outcomes: list[PROutcome] | None = Field(
        default=None, exclude_if=lambda items: items is None
    )
    pending_cards: list[DisplayCard] = Field(
        default_factory=list, exclude_if=lambda items: not items
    )
    pending_in_body: bool = Field(default=True, exclude_if=lambda flag: flag)
    pending_papers_in_body: bool = Field(default=True, exclude_if=lambda flag: flag)
    reader_ready_ids: list[NonEmptyText] | None = Field(
        default=None,
        exclude_if=lambda items: items is None,
        description="Optional publication projection; upstream Cards and candidate rows stay intact.",
    )
    reader_draft_ids: list[NonEmptyText] | None = Field(
        default=None,
        exclude_if=lambda items: items is None,
        description="Written preview entries, independent of publication permission.",
    )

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


class DailyReport(Contract):
    schema_version: Literal["daily-report/0.4"] = "daily-report/0.4"
    day: date
    synthetic: bool
    coverage_notice: PublicReaderText | None
    reader_notes: ReaderNotes = Field(
        default_factory=list,
        exclude_if=lambda notes: isinstance(notes, list) and not notes,
        description="Short reader-facing scope and review notices; never card IDs or machine reasons.",
    )
    summary: str
    chapters: list[DailyChapter]
    numbers: dict[str, str]
    diagram_numbers: dict[str, list[str]]
    pending_prs: list[PROutcome] = Field(default_factory=list, exclude_if=lambda items: not items)
