"""Collection 1.0 reader and opt-in 1.1 mixed-source protocol."""

import hashlib
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, HttpUrl, StringConstraints, model_validator

from sage_vllm_daily.schemas import Contract, Repository

Text = Annotated[str, StringConstraints(min_length=1)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
SourceType = Literal["github", "arxiv"]
EventKind = Literal[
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
    "first_submission",
    "publication",
    "version_update",
]


class ScreenCitation(Contract):
    """An exact quote the judgment rests on, located in the original body by code.

    Offsets and the digest are computed from the archived text. For supplementary
    evidence, source_field is a JSON Pointer into the response in the search plan.
    """

    segment_id: Text
    quote: Text
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    sha256: Digest
    response_id: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    source_field: Text | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def located(self):
        if self.end < self.start or self.end - self.start != len(self.quote):
            raise ValueError("Citation range must span exactly the quote")
        if hashlib.sha256(self.quote.encode("utf-8")).hexdigest() != self.sha256:
            raise ValueError("Citation sha256 does not match the quote")
        return self


class ReportSelection(Contract):
    status: Literal["new", "increment", "duplicate", "review"]
    reason: Text
    prior_record_ids: list[Text] = Field(default_factory=list)
    evidence: ScreenCitation | None = None

    @model_validator(mode="after")
    def require_comparison(self):
        if self.status in ("increment", "duplicate") and (
            not self.prior_record_ids or self.evidence is None
        ):
            raise ValueError("A report comparison needs prior work and current evidence")
        return self


class ShortlistDecision(Contract):
    status: Literal["selected", "reserve", "deferred"]
    reason: Text
    citations: list[ScreenCitation] = Field(default_factory=list, max_length=3)
    input_sha256: Digest
    outcome: Literal["judged", "failed"] = "judged"

    @model_validator(mode="after")
    def require_evidence(self):
        if self.status in {"selected", "deferred"} and (
            not self.citations or self.outcome != "judged"
        ):
            raise ValueError("A shortlist selection or deferral needs a judged evidence citation")
        return self


class ScreeningReceipt(Contract):
    """Auditable relevance decision retained with the collection request.

    The reason is routing context, not source evidence.  Keeping the hashes here
    lets downstream analysis identify the exact screen without copying source
    bodies or model configuration into every card.

    ``verdict`` and ``outcome`` are orthogonal. The verdict answers "what did the screen
    say"; the outcome answers "did the screen actually run". A judged receipt may
    exclude an irrelevant candidate or a relevant candidate with an evidenced duplicate.

    * ``judged`` — the model answered and the answer passed validation.
    * ``failed`` — the call or the validation failed. The candidate is kept.
    * ``budget_stopped`` — the run ran out of screening budget. The candidate is kept.
    * ``legacy_unknown`` — written before outcomes existed (the default). Kept, because an
      archive cannot be retroactively declared verified.
    """

    record_id: Text
    verdict: Literal["relevant", "irrelevant", "uncertain"]
    reason: Text
    stage: Literal["initial", "bounded_review"] = "initial"
    input_sha256: Digest
    policy_version: Text
    prompt_sha256: Digest | None = None
    model: Text | None = None
    inference_sha256: Digest | None = None
    # --- S4 additions: all optional, so a 1.1 archive keeps validating unchanged --------
    outcome: Literal["judged", "failed", "budget_stopped", "legacy_unknown"] = "legacy_unknown"
    attempt: int = Field(default=1, ge=1)
    citations: list[ScreenCitation] = Field(default_factory=list)
    #: What the screen could not decide from the material it had; required for `uncertain`.
    gap: str | None = None
    #: The object and action the judgment is about, in the author's words where possible.
    object: str = ""
    action: str = ""
    #: Completeness of the material the screen actually saw, and the rule that built it.
    material_state: Literal[
        "absent",
        "template_only",
        "budget_truncated",
        "source_truncated",
        "source_unknown",
        "unstructured",
        "complete",
    ] = "complete"
    input_rule_version: Text = "screen-input-v0"
    report_selection: ReportSelection | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    shortlist: ShortlistDecision | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def excludes(self) -> bool:
        """The relevance gate and the optional shortlist both control detailed fetch."""
        return self.relevance_excludes or (
            self.shortlist is not None and self.shortlist.status != "selected"
        )

    @property
    def screening_pending(self) -> bool:
        """Withheld from detail collection, without a verified exclusion judgment."""
        return (
            self.shortlist is not None
            and self.shortlist.status == "reserve"
            and self.shortlist.outcome == "failed"
            and (self.verdict == "uncertain" or self.outcome != "judged")
        )

    @property
    def relevance_excludes(self) -> bool:
        return self.outcome == "judged" and (
            self.verdict == "irrelevant"
            or (
                self.verdict == "relevant"
                and self.report_selection is not None
                and self.report_selection.status == "duplicate"
            )
        )

    @model_validator(mode="after")
    def exclusions_carry_evidence(self):
        # ReportSelection validates the evidence for a duplicate separately.
        # `custom-*` policies are the injection point for an alternative screen. That screen
        # never sees segments and cannot cite them, so it keeps its own contract; it is
        # marked as such in `policy_version` rather than being silently treated as validated.
        if (
            self.verdict == "irrelevant"
            and self.relevance_excludes
            and not self.policy_version.startswith("custom-")
        ):
            if not self.citations:
                raise ValueError("A judged irrelevant receipt must cite the text that excludes it")
            if self.material_state not in {"complete", "unstructured"}:
                raise ValueError("An incomplete source cannot support a verified exclusion")
        if self.shortlist is not None and self.relevance_excludes:
            raise ValueError(
                "A PR already excluded by relevance must not have a shortlist decision"
            )
        return self


class Window(Contract):
    start: AwareDatetime
    end_exclusive: AwareDatetime
    timezone: Literal["UTC", "Asia/Shanghai"] = "Asia/Shanghai"

    @model_validator(mode="after")
    def ordered(self):
        if self.start >= self.end_exclusive:
            raise ValueError("window start must precede end_exclusive")
        self.start = self.start.astimezone(timezone.utc)
        self.end_exclusive = self.end_exclusive.astimezone(timezone.utc)
        return self

    @classmethod
    def for_day(cls, day: date, timezone_name: str = "Asia/Shanghai"):
        if timezone_name not in ("UTC", "Asia/Shanghai"):
            raise ValueError("Supported timezones: UTC, Asia/Shanghai")
        zone = timezone.utc if timezone_name == "UTC" else timezone(timedelta(hours=8))
        start = datetime.combine(day, time.min, zone).astimezone(timezone.utc)
        return cls(start=start, end_exclusive=start + timedelta(days=1), timezone=timezone_name)

    def contains(self, timestamp: datetime) -> bool:
        return self.start <= timestamp < self.end_exclusive


class GitHubSource(Contract):
    source_type: Literal["github"] = "github"
    repositories: list[Repository] = Field(
        default_factory=lambda: ["vllm-project/vllm", "vllm-project/vllm-ascend"],
        min_length=1,
    )
    credential_env: str = Field(default="GITHUB_TOKEN", pattern=r"^[A-Z][A-Z0-9_]*$")
    # Off by default: one extra request per PR, and the payload can be large.
    archive_pull_files: bool = False
    versioned_patch_evidence: bool = Field(default=False, exclude_if=lambda enabled: not enabled)
    # The single discovery axis. "activity" keeps the original four-qualifier sweep;
    # "merged" restricts discovery to pull requests merged inside the window and makes
    # the detail `merged_at` the admission authority. candidate_policy is the single
    # candidate filter for both scopes — see docs/contracts/collection.md.
    candidate_policy: Literal["all", "performance-v1", "selected-v1"] = "all"
    candidate_limit: int = Field(default=24, ge=1)
    selected_records: list[str] | None = None
    screening_receipts: list[ScreeningReceipt] = Field(default_factory=list)
    discovery_cutoff: AwareDatetime | None = None
    search_split_threshold: Literal[100, 1000] | None = None
    discovery_scope: Literal["activity", "merged"] = Field(
        default="activity", exclude_if=lambda scope: scope == "activity"
    )

    @property
    def search_qualifiers(self) -> tuple[str, ...]:
        return (
            ("merged",)
            if self.discovery_scope == "merged"
            else ("created", "merged", "closed", "updated")
        )

    @property
    def split_threshold(self) -> int:
        """Page count above which one query is split. Search and replay must agree."""
        return self.search_split_threshold or (
            100 if self.candidate_policy == "performance-v1" else 1000
        )

    @model_validator(mode="after")
    def unique(self):
        if self.discovery_scope == "merged" and self.candidate_policy == "performance-v1":
            raise ValueError("Merged inventory cannot be limited by the performance policy")
        if self.candidate_policy == "selected-v1" and self.selected_records is None:
            raise ValueError("selected-v1 requires an explicit selection plan")
        if self.selected_records is not None and len(set(self.selected_records)) != len(
            self.selected_records
        ):
            raise ValueError("Duplicate selected records")
        receipt_ids = [receipt.record_id for receipt in self.screening_receipts]
        if len(receipt_ids) != len(set(receipt_ids)):
            raise ValueError("Duplicate screening receipt")
        if self.screening_receipts and self.candidate_policy != "selected-v1":
            raise ValueError("Screening receipts require selected-v1")
        if self.screening_receipts:
            if any(r.shortlist is not None for r in self.screening_receipts) and (
                self.discovery_scope != "merged"
                or any(
                    r.shortlist is None and not r.relevance_excludes
                    for r in self.screening_receipts
                )
            ):
                raise ValueError("The shortlist must cover the entire retained merged cohort")
            # A receipt that never ran must not be excluded, so the retained set is "not a
            # verified exclusion" rather than "not irrelevant". Archives written before
            # `outcome` existed recorded the old rule; replay preserves what they recorded
            # instead of re-judging them, but never promotes them to verified.
            tracked = any(r.outcome != "legacy_unknown" for r in self.screening_receipts)
            retained = {
                receipt.record_id
                for receipt in self.screening_receipts
                if not (receipt.excludes if tracked else receipt.verdict == "irrelevant")
            }
            if retained != set(self.selected_records or ()):
                raise ValueError("Screening receipts disagree with selected records")
        if len(set(self.repositories)) != len(self.repositories):
            raise ValueError("Duplicate repositories")
        if self.versioned_patch_evidence and not self.archive_pull_files:
            raise ValueError("Versioned patch evidence requires archiving PR files")
        return self


class ArxivSource(Contract):
    date_basis: Literal["first_submission", "announcement"] = Field(
        default="first_submission", exclude_if=lambda value: value == "first_submission"
    )
    source_type: Literal["arxiv"] = "arxiv"
    queries: list[Text] = Field(min_length=1)
    categories: list[Text] = Field(default_factory=list)


class Budget(Contract):
    max_requests: int = Field(default=500, ge=1)
    max_pages: int = Field(default=200, ge=1)
    max_records: int = Field(default=1000, ge=1)
    max_raw_bytes: int = Field(default=104857600, ge=1)
    max_query_splits: int = Field(default=32, ge=0)
    max_elapsed_seconds: float = Field(default=900, gt=0, allow_inf_nan=False)


class RetryPolicy(Contract):
    max_attempts: int = Field(default=3, ge=1, le=10)
    timeout_seconds: float = Field(default=30, gt=0, le=60, allow_inf_nan=False)
    base_delay_seconds: float = Field(default=1, ge=0, allow_inf_nan=False)
    max_delay_seconds: float = Field(default=60, ge=0, le=60, allow_inf_nan=False)


class RetrievalRequest(Contract):
    schema_version: Literal["1.0"] = "1.0"
    window: Window
    sources: list[Annotated[GitHubSource | ArxivSource, Field(discriminator="source_type")]] = (
        Field(default_factory=lambda: [GitHubSource()], min_length=1)
    )
    budget: Budget = Field(default_factory=Budget)
    retry: RetryPolicy = Field(default_factory=RetryPolicy)

    @model_validator(mode="after")
    def unique_sources(self):
        if len({s.source_type for s in self.sources}) != len(self.sources):
            raise ValueError("Configure each source_type once")
        return self


class GitHubMetadata(Contract):
    kind: Literal["github_pull_request"] = "github_pull_request"
    repository: Repository
    pr_number: int = Field(gt=0)
    node_id: Text
    author: str | None
    draft: bool
    status_observed: Literal["open", "closed", "merged"]
    head_sha: Text
    base_sha: Text
    created_at: AwareDatetime
    updated_at: AwareDatetime
    merged_at: AwareDatetime | None
    closed_at: AwareDatetime | None
    labels: list[str]


class ArxivMetadata(Contract):
    kind: Literal["arxiv_paper"] = "arxiv_paper"
    identifier: Text
    version: Text | None
    atom_id: HttpUrl | None = None
    primary_category: str | None = None
    authors: list[Text]
    categories: list[Text]
    published: AwareDatetime
    updated: AwareDatetime
    pdf_url: HttpUrl | None
    announcement_date: date | None = Field(default=None, exclude_if=lambda value: value is None)


class SourceRecord(Contract):
    record_id: Text
    source_type: SourceType
    canonical_url: HttpUrl
    title: Text
    content: str
    content_temporality: Literal["captured_state_only", "versioned_record"] = "captured_state_only"
    observed_at: AwareDatetime
    material_ids: list[Text]
    metadata: Annotated[GitHubMetadata | ArxivMetadata, Field(discriminator="kind")]

    @model_validator(mode="after")
    def source_matches(self):
        if self.source_type == "github":
            if not isinstance(self.metadata, GitHubMetadata):
                raise ValueError("GitHub record requires GitHub metadata")
            m = self.metadata
            if (
                str(self.canonical_url).rstrip("/")
                != f"https://github.com/{m.repository}/pull/{m.pr_number}"
            ):
                raise ValueError("PR URL must match metadata")
            if self.record_id != f"github:pull:{m.repository}:{m.pr_number}":
                raise ValueError("record_id must match metadata")
        elif not isinstance(self.metadata, ArxivMetadata):
            raise ValueError("arXiv record requires arXiv metadata")
        else:
            expected = f"arxiv:{self.metadata.identifier}"
            if self.record_id != expected:
                raise ValueError("arXiv record_id must match metadata")
            if str(self.canonical_url).rstrip("/") != (
                f"https://arxiv.org/abs/{self.metadata.identifier}"
            ):
                raise ValueError("arXiv canonical URL must match metadata")
            if self.content_temporality == "versioned_record" and not self.metadata.version:
                raise ValueError("Pinned arXiv record requires an observed version")
        return self


class Material(Contract):
    material_id: Text
    record_id: Text
    object_id: Text
    kind: Literal[
        "pr_body",
        "issue_comment",
        "review",
        "review_comment",
        "commit",
        "timeline",
        "paper_abstract",
        "code_diff",
        "metadata",
    ]
    url: HttpUrl
    created_at: AwareDatetime | None = None
    updated_at: AwareDatetime | None = None
    captured_at: AwareDatetime
    content: str
    sha256: Digest
    response_id: Text
    locator: Text
    temporality: Literal["captured_state_only", "versioned_record"] = "captured_state_only"

    @classmethod
    def create(cls, *, content: str, **kwargs):
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        identity = f"{kwargs['record_id']}:{kwargs['object_id']}:{digest}"
        return cls(material_id=identity, content=content, sha256=digest, **kwargs)

    @model_validator(mode="after")
    def verify_content(self):
        if hashlib.sha256(self.content.encode("utf-8")).hexdigest() != self.sha256:
            raise ValueError("Material sha256 mismatch")
        if self.material_id != f"{self.record_id}:{self.object_id}:{self.sha256}":
            raise ValueError("Material identity must include object identity and content hash")
        return self


class SourceEvent(Contract):
    event_id: Text
    record_id: Text
    source_type: SourceType = "github"
    event_type: EventKind
    occurred_at: AwareDatetime | None
    date_membership: Literal["in_window", "outside_window", "uncertain"]
    time_basis: Text
    response_id: Text
    locator: Text
    material_ids: list[Text]
    date_note: Text


class CandidateDecision(Contract):
    policy: Literal["performance-v1", "selected-v1"] = "performance-v1"
    title: str
    labels: list[str]
    score: int
    signals: list[str]
    lifecycle: bool
    selected: bool
    rank: int | None = None
    reason: Literal[
        "selected",
        "rank_limit",
        "no_title_label_signal",
        "created_after_window",
        "nonruntime_title_scope",
        "not_selected",
    ]


class Discovery(Contract):
    record_id: Text
    query_ids: list[Text]
    resolution: Literal[
        "supported_events_found", "no_supported_event_found", "fetch_failed", "excluded_by_policy"
    ]
    candidate_decision: CandidateDecision | None = None


class QueryTrace(Contract):
    source_type: Literal["github"] = "github"
    query_id: Text
    repository: Repository
    qualifier: Literal["created", "merged", "closed", "updated"]
    start: AwareDatetime
    end_inclusive: AwareDatetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    end_exclusive: AwareDatetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    parent_id: str | None = None
    total_count: int | None = None
    incomplete_results: bool = False
    pages: int = 0
    fetched: int = 0
    response_ids: list[str] = Field(default_factory=list)
    status: Literal["pending", "complete", "split", "partial"] = "pending"

    @model_validator(mode="after")
    def exactly_one_end(self):
        if (self.end_inclusive is None) == (self.end_exclusive is None):
            raise ValueError("Query requires exactly one interval end")
        return self


class ArxivQueryTrace(Contract):
    source_type: Literal["arxiv"] = "arxiv"
    query_id: Text
    expression: Text
    start: AwareDatetime
    end_exclusive: AwareDatetime
    page_size: int = Field(default=100, ge=1, le=2000)
    total_count: int | None = Field(default=None, ge=0)
    pages: int = Field(default=0, ge=0)
    fetched: int = Field(default=0, ge=0)
    outside_window: int = Field(default=0, ge=0)
    response_ids: list[Text] = Field(default_factory=list)
    status: Literal["pending", "complete", "partial"] = "pending"


SourceQueryTrace = Annotated[QueryTrace | ArxivQueryTrace, Field(discriminator="source_type")]


class SourceOutcome(Contract):
    source_type: SourceType
    status: Literal["complete", "partial", "failed"]
    planned_scopes: int = Field(ge=1)
    completed_scopes: int = Field(ge=0)
    useful_records: int = Field(ge=0)
    requests: int = Field(ge=0)
    pages: int = Field(ge=0)
    raw_bytes: int = Field(ge=0)

    @model_validator(mode="after")
    def complete_means_all_scopes(self):
        if self.completed_scopes > self.planned_scopes:
            raise ValueError("completed scopes exceed plan")
        if self.status == "complete" and self.completed_scopes != self.planned_scopes:
            raise ValueError("complete source has unfinished scopes")
        return self


class Failure(Contract):
    source_type: SourceType
    scope: Text
    code: Text
    message: Text
    response_id: str | None = None


class RawResponse(Contract):
    source_type: SourceType = "github"
    origin: Literal["network", "cache"] = "network"
    reused_at: AwareDatetime | None = None
    body_format: Literal["json", "atom", "binary"] = "json"
    query_id: str | None = None
    page_offset: int | None = Field(default=None, ge=0)
    retry_index: int = Field(default=0, ge=0)
    response_id: Text
    method: Literal["GET"] = "GET"
    url: HttpUrl
    captured_at: AwareDatetime
    status_code: int | None
    headers: dict[str, str] = Field(default_factory=dict)
    body_sha256: Digest | None = None
    body_bytes: int = Field(default=0, ge=0)
    error: str | None = None

    @model_validator(mode="after")
    def cache_time_is_separate(self):
        if self.origin == "cache" and (self.reused_at is None or self.reused_at < self.captured_at):
            raise ValueError("Cached observation requires reuse time after original capture")
        return self


class CollectionBundle(Contract):
    schema_version: Literal["1.0", "1.1"] = "1.0"
    run_id: Text
    request: RetrievalRequest
    started_at: AwareDatetime
    finished_at: AwareDatetime
    status: Literal["complete", "partial", "failed"] = "failed"
    records: list[SourceRecord] = Field(default_factory=list)
    events: list[SourceEvent] = Field(default_factory=list)
    materials: list[Material] = Field(default_factory=list)
    discoveries: list[Discovery] = Field(default_factory=list)
    queries: list[SourceQueryTrace] = Field(default_factory=list)
    source_outcomes: list[SourceOutcome] = Field(default_factory=list)
    raw_responses: list[RawResponse] = Field(default_factory=list)
    failures: list[Failure] = Field(default_factory=list)
    coverage_limitations: list[str] = Field(default_factory=list)
    statistics: dict[str, int] = Field(default_factory=dict)
    authentication_mode: Literal["anonymous", "token", "not_applicable"] = "not_applicable"
    collector_version: Literal["1.0"] = "1.0"

    @property
    def complete_merge_discovery(self) -> bool:
        """A full merge cohort can survive failures fetching individual details."""
        source = next((s for s in self.request.sources if s.source_type == "github"), None)
        complete_sources = {o.source_type for o in self.source_outcomes if o.status == "complete"}
        return (
            source is not None
            and source.discovery_scope == "merged"
            and any(
                o.source_type == "github"
                and o.completed_scopes == o.planned_scopes == len(source.repositories)
                for o in self.source_outcomes
            )
            and all(s.source_type in complete_sources for s in self.request.sources if s != source)
        )

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_queries(cls, value):
        # 1.0 queries were GitHub-only and had no discriminator. The discovery scope is
        # not injected: "activity" is the default, which is what every 1.0 archive used.
        if isinstance(value, dict) and value.get("schema_version", "1.0") == "1.0":
            value = dict(value)
            value["queries"] = [
                {"source_type": "github", **q} if isinstance(q, dict) else q
                for q in value.get("queries", [])
            ]
        return value

    @model_validator(mode="after")
    def validate_graph(self):
        if self.finished_at < self.started_at:
            raise ValueError("finished_at precedes started_at")
        if self.status == "complete" and (
            self.failures or any(q.status in ("pending", "partial") for q in self.queries)
        ):
            raise ValueError("complete collection cannot contain failures or unfinished queries")
        indexes = {}
        for field, key in [
            ("records", "record_id"),
            ("events", "event_id"),
            ("materials", "material_id"),
            ("queries", "query_id"),
            ("raw_responses", "response_id"),
        ]:
            items = getattr(self, field)
            ids = {getattr(item, key) for item in items}
            if len(ids) != len(items):
                raise ValueError(f"Duplicate {key}")
            indexes[field] = ids
        for query in self.queries:
            if not set(query.response_ids) <= indexes["raw_responses"]:
                raise ValueError("Query has a dangling response reference")
            if (
                isinstance(query, QueryTrace)
                and query.parent_id is not None
                and query.parent_id not in indexes["queries"]
            ):
                raise ValueError("Query has a dangling parent reference")
        for discovery in self.discoveries:
            if not set(discovery.query_ids) <= indexes["queries"]:
                raise ValueError("Discovery has a dangling query reference")
            if (
                discovery.resolution not in ("fetch_failed", "excluded_by_policy")
                and discovery.record_id not in indexes["records"]
            ):
                raise ValueError("Discovery has a dangling record reference")
        for item in [*self.materials, *self.events]:
            if (
                item.record_id not in indexes["records"]
                or item.response_id not in indexes["raw_responses"]
            ):
                raise ValueError("Dangling record/response reference")
        by_material = {m.material_id: m for m in self.materials}
        for item in [*self.records, *self.events]:
            for mid in item.material_ids:
                if mid not in by_material or by_material[mid].record_id != item.record_id:
                    raise ValueError("Dangling or cross-record material reference")
        for event in self.events:
            if event.date_membership == "in_window" and (
                event.occurred_at is None or not self.request.window.contains(event.occurred_at)
            ):
                raise ValueError("Event incorrectly marked in_window")

        records = {r.record_id: r for r in self.records}
        raws = {r.response_id: r for r in self.raw_responses}
        queries = {q.query_id: q for q in self.queries}
        for item in self.events:
            if records[item.record_id].source_type != item.source_type:
                raise ValueError("Cross-source event reference")
        for item in [*self.events, *self.materials]:
            if records[item.record_id].source_type != raws[item.response_id].source_type:
                raise ValueError("Cross-source material/response reference")
        for query in self.queries:
            if any(raws[rid].source_type != query.source_type for rid in query.response_ids):
                raise ValueError("Cross-source query response")
        for raw in self.raw_responses:
            if raw.query_id is not None and (
                raw.query_id not in queries or queries[raw.query_id].source_type != raw.source_type
            ):
                raise ValueError("Raw response references an unknown/cross-source query")
        configured = {s.source_type for s in self.request.sources}
        for item in [
            *self.records,
            *self.events,
            *self.raw_responses,
            *self.queries,
            *self.failures,
        ]:
            if item.source_type not in configured:
                raise ValueError("Artifact source was not requested")
        if self.schema_version == "1.1":
            by_source = {o.source_type: o for o in self.source_outcomes}
            if len(by_source) != len(self.source_outcomes) or set(by_source) != configured:
                raise ValueError("1.1 requires exactly one outcome per requested source")
            values = [o.status for o in self.source_outcomes]
            expected = (
                "complete"
                if all(s == "complete" for s in values)
                else "failed"
                if all(s == "failed" for s in values)
                else "partial"
            )
            if self.status != expected:
                raise ValueError("Aggregate status disagrees with source outcomes")
            for failure in self.failures:
                if by_source[failure.source_type].status == "complete":
                    raise ValueError("Complete source contains a failure")
        return self
