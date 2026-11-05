"""Provisional upstream display handoff; does not replace evidence/claim models."""

from datetime import date
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator

from sage_vllm_daily.schemas import Contract, NonEmptyText

Chapter = Literal[
    "startup", "scheduling", "prefill", "pd_transfer", "decode", "speculative", "output", "papers"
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


class ReportContent(Contract):
    # Display projection; production retains its distinct original report_content.
    chapter: Chapter
    title_zh: NonEmptyText
    body: NonEmptyText | None = None
    body_source: Literal["assembled_report_content", "analysis_projection"] | None = None
    problem: NonEmptyText | None = None
    optimization: NonEmptyText | None = None
    effects_and_limits: NonEmptyText | None = None
    source_links: Annotated[list[SourceLink], Field(min_length=1)]
    diagram_nodes: list[DiagramNode]

    @model_validator(mode="after")
    def unique_nodes(self):
        if self.body is None and not all(
            (self.problem, self.optimization, self.effects_and_limits)
        ):
            raise ValueError("body or all legacy prose fields are required")
        if self.body is None and not self.diagram_nodes and self.body_source is None:
            raise ValueError("legacy content requires diagram positions")
        if len(set(self.diagram_nodes)) != len(self.diagram_nodes):
            raise ValueError("duplicate diagram position")
        return self


class DailyReportInput(Contract):
    schema_version: Literal["daily-report-input/0.1"]
    day: date
    synthetic: bool
    coverage_notice: NonEmptyText | None
    # Preserve the original Card in full. Only the adapter reads its shape.
    cards: list[dict]

    @model_validator(mode="after")
    def synthetic_notice(self):
        if self.synthetic and not self.coverage_notice:
            raise ValueError("synthetic batches require an explicit coverage notice")
        return self


class DisplayCard(Contract):
    card_id: NonEmptyText
    work_id: NonEmptyText
    source_type: Literal["ascend", "upstream", "paper"]
    content: ReportContent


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
    schema_version: Literal["daily-report/0.3"] = "daily-report/0.3"
    day: date
    synthetic: bool
    coverage_notice: NonEmptyText | None
    summary: str
    chapters: list[DailyChapter]
    numbers: dict[str, str]
    diagram_numbers: dict[str, list[str]]
