"""Shared V2 report contract, deterministic delivery checks, and legacy projections.

Python fields use snake_case; JSON uses camelCase. Evidence excerpts belong only
in provenance fields, never in rendered narrative. Construction permits unfinished
prose so drafts can be repaired; delivery checks decide whether they may ship.
"""

import re
from collections.abc import Iterator, Mapping, Sequence
from copy import deepcopy
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

REPORT_SCHEMA_VERSION = "research-report-v2"
REPORT_CONTRACT_REVISION = 3
MAX_ENGINEERING_APPLICABILITY_CHARS = 85

ReportAudience = Literal["human", "agent"]
CheckingMode = Literal["tiered_full", "legacy"]
PaperCheckScope = Literal["abstract", "fulltext_excerpt", "metadata"]
PRCheckScope = Literal["pr_body", "metadata"]
CheckStatus = Literal["verified", "unchecked_limit"]
SecondaryTriageDecision = Literal["supplement", "related"]
ExcludedSourceType = Literal["paper", "pr"]
MergedSourceType = Literal["paper", "pr"]
VerificationIssueSourceType = Literal["paper", "pr", "synthesis"]
ReadDepth = Literal["fulltext", "abstract_only"]
VenueTier = Literal["ccf_a", "top_venue", "peer_reviewed", "preprint", "unknown"]
PublicationStatus = Literal["accepted", "preprint"]
VllmStatus = Literal[
    "merged_core",
    "merged_recent",
    "open_pr",
    "rfc_or_draft",
    "paper_prototype",
    "not_verified_in_vllm",
]
AscendApplicability = Literal[
    "ascend_native",
    "ascend_pr_available",
    "portable_framework",
    "cuda_specific_needs_port",
    "unverified",
]
SourceType = Literal["paper", "pr", "paper_and_pr"]

_QueryText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
_QUERY_GROUPS = (
    "academic_classic_queries",
    "academic_recent_queries",
    "accepted_venue_queries",
    "vllm_historical_queries",
    "vllm_recent_queries",
    "ascend_queries",
)


class _ReportModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        str_strip_whitespace=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class EvidenceRef(_ReportModel):
    """Machine-verifiable provenance; excluded from narrative cleanliness scans."""

    ref_id: str
    section: str
    quote_excerpt: str
    metrics: list[str] = Field(default_factory=list)
    source_id: str | None = None
    source_url: str | None = None
    block_id: str | None = None


class QueryPlan(_ReportModel):
    """At most 20 queries per channel and 80 overall, deduplicated per channel."""

    academic_classic_queries: list[_QueryText] = Field(default_factory=list, max_length=20)
    academic_recent_queries: list[_QueryText] = Field(default_factory=list, max_length=20)
    accepted_venue_queries: list[_QueryText] = Field(default_factory=list, max_length=20)
    vllm_historical_queries: list[_QueryText] = Field(default_factory=list, max_length=20)
    vllm_recent_queries: list[_QueryText] = Field(default_factory=list, max_length=20)
    ascend_queries: list[_QueryText] = Field(default_factory=list, max_length=20)
    focus_dimensions: list[_QueryText] = Field(default_factory=list, max_length=20)
    original_query: str = ""
    sub_questions: list[_QueryText] = Field(default_factory=list, max_length=20)
    requires_ascend_analysis: bool = False
    target_hardware: list[_QueryText] = Field(default_factory=list, max_length=20)

    @field_validator(*_QUERY_GROUPS, "focus_dimensions", "sub_questions", "target_hardware")
    @classmethod
    def deduplicate(cls, values: list[str]) -> list[str]:
        # Preserve the first spelling and query order while folding whitespace/case.
        unique: dict[str, str] = {}
        for value in values:
            unique.setdefault(" ".join(value.split()).casefold(), value)
        return list(unique.values())

    @model_validator(mode="after")
    def query_budget(self) -> Self:
        count = sum(len(getattr(self, name)) for name in _QUERY_GROUPS)
        if not 1 <= count <= 80:
            raise ValueError("QueryPlan requires at least one query and at most 80 queries")
        return self


class PaperProblem(_ReportModel):
    scenario: str
    existing_gap: str
    impact: str


class DesignPoint(_ReportModel):
    title: str
    challenge_addressed: str
    mechanism: str


class PaperMethod(_ReportModel):
    key_idea: str
    concrete_design: str = ""
    design_points: list[DesignPoint] = Field(default_factory=list)

    @model_validator(mode="after")
    def synthesize_concrete_design(self) -> Self:
        if self.design_points and not self.concrete_design.strip():
            self.concrete_design = "\n".join(
                f"{index}. {point.title}（针对{point.challenge_addressed}）：{point.mechanism}"
                for index, point in enumerate(self.design_points, start=1)
            )
        return self


class PaperEffectsAndLimits(_ReportModel):
    performance_summary: str
    experimental_conditions: str
    limitations: str
    engineering_applicability: str = ""


class MergedCompanionItem(_ReportModel):
    source_id: str
    source_type: MergedSourceType
    title: str
    url: str | None = None
    repository: str | None = None
    number: int | None = Field(default=None, ge=1)
    relation_note: str
    merged_into: str


class PaperReadingCard(_ReportModel):
    paper_id: str
    arxiv_id: str | None = None
    title: str
    venue_or_year: str
    venue_name: str = ""
    venue_tier: VenueTier = "unknown"
    publication_status: PublicationStatus = "preprint"
    citation_count: int | None = Field(default=None, ge=0)
    read_depth: ReadDepth
    route_id: str
    vllm_relation: str = ""
    ascend_relevance: str = ""
    problem: PaperProblem
    method: PaperMethod
    effects_and_limits: PaperEffectsAndLimits
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    url: str | None = None
    authors: list[str] = Field(default_factory=list)
    merged_companions: list[MergedCompanionItem] = Field(default_factory=list)


class PREffectsAndLimits(_ReportModel):
    result_summary: str
    experimental_conditions: str
    limitations: str

    def as_summary_text(self) -> str:
        return (
            f"效果：{self.result_summary}\n"
            f"实验条件：{self.experimental_conditions}\n"
            f"局限：{self.limitations}"
        )


_PLACEHOLDER_PATTERNS = (
    "当前保留pr原始标题与作者说明",
    "原有问题待核查",
    "尚未完成独立核查",
    "作者说明摘录documenttimestamp",
    "本条仅保留作者材料",
    "待补充",
    "待核查",
    "placeholder",
)
_EMPTY_PROSE = {"", "tbd", "todo", "n/a", "na", "none", "null", "pending", "待完善", "暂无"}


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold()


def _substantive(text: str) -> bool:
    value = _compact(text).strip(".。:：;；-—…")
    return (
        value not in _EMPTY_PROSE
        and any(char.isalnum() for char in value)
        and not any(pattern in value for pattern in _PLACEHOLDER_PATTERNS)
    )


def is_placeholder_pr_text(problem: str, optimization: str, effects_text: str) -> bool:
    """Recognize shells without treating an honest lack of benchmarks as a shell."""
    fields = (problem, optimization, effects_text)
    if not all(_substantive(value) for value in fields):
        return True
    # Structured summaries must not hide an empty result behind their labels.
    lines = effects_text.splitlines()
    return any(
        not _substantive(line.split("：", 1)[1])
        for line in lines
        if line.startswith(("效果：", "实验条件：", "局限："))
    )


class PRProgressCard(_ReportModel):
    pr_id: str
    repository: str
    number: int = Field(ge=1)
    title: str
    url: str | None = None
    state: str = "open"
    merged_at: str | None = None
    evidence_level: str = "pr_description"
    problem: str
    optimization: str
    effects_and_limits: PREffectsAndLimits
    vllm_status: VllmStatus
    ascend_applicability: AscendApplicability
    ascend_evidence: str
    hardware_dependency: str
    route_id: str
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    is_placeholder: bool = False
    merged_companions: list[MergedCompanionItem] = Field(default_factory=list)

    @model_validator(mode="after")
    def mark_placeholder(self) -> Self:
        if is_placeholder_pr_text(self.problem, self.optimization, self.effects_and_limits_text):
            self.is_placeholder = True
        return self

    @property
    def effects_and_limits_text(self) -> str:
        return self.effects_and_limits.as_summary_text()

    def to_legacy_pr_progress(self) -> dict[str, Any]:
        shell = self.is_placeholder or is_placeholder_pr_text(
            self.problem, self.optimization, self.effects_and_limits_text
        )
        return {
            "sourceId": self.pr_id,
            "sourceIds": [self.pr_id],
            "title": self.title,
            "url": self.url,
            "repository": self.repository,
            "number": self.number,
            "problem": self.problem,
            "optimization": self.optimization,
            "effects_and_limits": self.effects_and_limits_text,
            "evidenceLevel": self.evidence_level,
            "status": "metadata_only" if shell else "reviewed",
            "vllmStatus": self.vllm_status,
            "ascendApplicability": self.ascend_applicability,
            "ascendEvidence": self.ascend_evidence,
            "hardwareDependency": self.hardware_dependency,
            "routeId": self.route_id,
            "isPlaceholder": shell,
        }


class DecisionMatrixRow(_ReportModel):
    route_name: str
    method_name: str
    source_type: SourceType
    vllm_status: VllmStatus
    ascend_applicability: AscendApplicability
    key_gain: str
    limitation: str
    route_id: str | None = None
    source_ids: list[str] = Field(default_factory=list)


class ExecutiveSummary(_ReportModel):
    direct_answer: str
    key_takeaways: list[str]
    decision_matrix: list[DecisionMatrixRow] = Field(default_factory=list)


class TaxonomyCategory(_ReportModel):
    route_id: str
    name: str
    core_mechanism: str
    core_idea_summary: str = ""
    vllm_ascend_status: str = ""
    problem_addressed: str
    tradeoff: str
    source_ids: list[str]


class BottleneckCard(_ReportModel):
    index: int = Field(ge=1)
    title: str
    summary: str

    @field_validator("title")
    @classmethod
    def strip_title_bold(cls, value: str) -> str:
        value = re.sub(r"\*\*(.+?)\*\*", r"\1", value)
        return re.sub(r"^\*\*+|\*\*+$", "", value).strip()


class BackgroundAndTaxonomy(_ReportModel):
    problem_framing: str
    bottleneck_analysis: str = ""
    bottleneck_cards: list[BottleneckCard] = Field(default_factory=list)
    taxonomy_overview: list[TaxonomyCategory]


class RouteChapter(_ReportModel):
    route_id: str
    title: str
    bottleneck_solved: str
    comparative_narrative: str = ""
    brief_lead: str = ""
    tradeoff_summary: str
    paper_ids: list[str]
    pr_ids: list[str]
    vllm_ascend_summary: str


class RoadmapItem(_ReportModel):
    title: str
    route_id: str
    source_ids: list[str]
    rationale: str
    action_or_blocker: str


class EngineeringRoadmap(_ReportModel):
    ready_for_ascend: list[RoadmapItem] = Field(default_factory=list)
    needs_porting_or_validation: list[RoadmapItem] = Field(default_factory=list)
    hardware_blocked: list[RoadmapItem] = Field(default_factory=list)
    open_gaps: list[RoadmapItem] = Field(default_factory=list)


class UnreadPaperIndexItem(_ReportModel):
    paper_id: str
    arxiv_id: str | None = None
    title: str
    venue_or_year: str
    citation_count: int | None = Field(default=None, ge=0)
    period: str
    route_id: str | None = None
    one_line_note: str
    url: str | None = None


class SecondaryPaperItem(_ReportModel):
    paper_id: str
    arxiv_id: str | None = None
    title: str
    venue_or_year: str = ""
    venue_name: str = ""
    venue_tier: VenueTier = "unknown"
    publication_status: PublicationStatus = "preprint"
    citation_count: int | None = Field(default=None, ge=0)
    route_id: str | None = None
    url: str | None = None
    check_scope: PaperCheckScope = "abstract"
    check_status: CheckStatus = "verified"
    relevance_reason: str = ""
    light_summary: str
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    triage_decision: SecondaryTriageDecision | None = None
    impact: str | None = None
    support: str | None = None
    novelty: str | None = None


class SecondaryPRItem(_ReportModel):
    pr_id: str
    repository: str
    number: int = Field(ge=1)
    title: str
    url: str | None = None
    state: str = "open"
    merged_at: str | None = None
    route_id: str | None = None
    vllm_status: VllmStatus | None = None
    ascend_applicability: AscendApplicability | None = None
    ascend_evidence: str | None = None
    hardware_dependency: str | None = None
    check_scope: PRCheckScope = "pr_body"
    check_status: CheckStatus = "verified"
    relevance_reason: str = ""
    light_summary: str
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    triage_decision: SecondaryTriageDecision | None = None
    impact: str | None = None
    support: str | None = None
    novelty: str | None = None


class ExcludedEvidenceItem(_ReportModel):
    source_id: str
    source_type: ExcludedSourceType
    title: str
    url: str | None = None
    repository: str | None = None
    number: int | None = Field(default=None, ge=1)
    reason_code: str
    reason: str


class VerificationIssueItem(_ReportModel):
    source_id: str
    source_type: VerificationIssueSourceType
    stage: str
    reason: str
    retryable: bool = False


class RetrievalCoverageSummary(_ReportModel):
    academic_classic_fetched: int = Field(default=0, ge=0)
    academic_recent_fetched: int = Field(default=0, ge=0)
    accepted_venue_papers: int = Field(default=0, ge=0)
    ccf_a_papers_read: int = Field(default=0, ge=0)
    vllm_historical_fetched: int = Field(default=0, ge=0)
    vllm_recent_fetched: int = Field(default=0, ge=0)
    ascend_fetched: int = Field(default=0, ge=0)
    daily_corpus_hits: int = Field(default=0, ge=0)
    fulltext_read_count: int = Field(default=0, ge=0)
    direct_pr_total: int | None = Field(default=None, ge=0)
    dropped_shell_pr_count: int | None = Field(default=None, ge=0)
    notes: list[str] = Field(default_factory=list)
    checking_mode: CheckingMode | None = None
    uncapped_mode: bool | None = None
    verification_complete: bool | None = None
    paper_candidates_total: int | None = Field(default=None, ge=0)
    core_papers_total: int | None = Field(default=None, ge=0)
    core_papers_read: int | None = Field(default=None, ge=0)
    secondary_papers_total: int | None = Field(default=None, ge=0)
    secondary_papers_verified: int | None = Field(default=None, ge=0)
    excluded_papers_count: int | None = Field(default=None, ge=0)
    pr_candidates_total: int | None = Field(default=None, ge=0)
    core_prs_total: int | None = Field(default=None, ge=0)
    core_prs_carded: int | None = Field(default=None, ge=0)
    secondary_prs_total: int | None = Field(default=None, ge=0)
    secondary_prs_verified: int | None = Field(default=None, ge=0)
    excluded_prs_count: int | None = Field(default=None, ge=0)
    budget_seconds_allocated: float | None = Field(default=None, ge=0)
    budget_seconds_used: float | None = Field(default=None, ge=0)
    max_graph_steps_allocated: int | None = Field(default=None, ge=0)
    max_graph_steps_used: int | None = Field(default=None, ge=0)
    stop_reason: str | None = None
    pr_window_days: int | None = Field(default=None, ge=1)
    pr_historical_backfill_used: bool | None = None
    paper_prefiltered_count: int | None = Field(default=None, ge=0)
    pr_prefiltered_count: int | None = Field(default=None, ge=0)
    merged_papers_count: int | None = Field(default=None, ge=0)
    merged_prs_count: int | None = Field(default=None, ge=0)


class ReportAppendices(_ReportModel):
    unread_paper_index: list[UnreadPaperIndexItem] = Field(default_factory=list)
    evidence_catalog: list[EvidenceRef] = Field(default_factory=list)
    retrieval_coverage_summary: RetrievalCoverageSummary = Field(
        default_factory=RetrievalCoverageSummary
    )
    secondary_papers: list[SecondaryPaperItem] = Field(default_factory=list)
    secondary_prs: list[SecondaryPRItem] = Field(default_factory=list)
    excluded_papers: list[ExcludedEvidenceItem] = Field(default_factory=list)
    excluded_prs: list[ExcludedEvidenceItem] = Field(default_factory=list)
    verification_issues: list[VerificationIssueItem] = Field(default_factory=list)
    merged_items: list[MergedCompanionItem] = Field(default_factory=list)


class DeliveryGateCheck(_ReportModel):
    name: str
    passed: bool
    detail: str


class DeliveryGate(_ReportModel):
    # An unevaluated draft must never imply delivery approval.
    passed: bool = False
    checks: list[DeliveryGateCheck] = Field(default_factory=list)
    failures: list[str] = Field(default_factory=list)
    shell_pr_ratio: float = Field(default=0.0, ge=0, le=1)
    fulltext_paper_count: int = Field(default=0, ge=0)
    route_count: int = Field(default=0, ge=0)


class ResearchReportV2(_ReportModel):
    schema_version: Literal["research-report-v2"] = REPORT_SCHEMA_VERSION
    report_contract_revision: int | None = Field(default=None, ge=1)
    audience: ReportAudience | None = None
    query: str
    query_plan: QueryPlan | None = None
    executive_summary: ExecutiveSummary
    background_and_taxonomy: BackgroundAndTaxonomy
    route_chapters: list[RouteChapter]
    paper_cards: list[PaperReadingCard] = Field(default_factory=list)
    pr_cards: list[PRProgressCard] = Field(default_factory=list)
    engineering_roadmap: EngineeringRoadmap
    appendices: ReportAppendices
    delivery_gate: DeliveryGate = Field(default_factory=DeliveryGate)


_PROVENANCE_FIELDS = {
    "evidence_refs",
    "evidenceRefs",
    "evidence_catalog",
    "evidenceCatalog",
    "query_plan",
    "queryPlan",
    "delivery_gate",
    "deliveryGate",
    "schema_version",
    "schemaVersion",
    "query",
    "paper_id",
    "paperId",
    "pr_id",
    "prId",
    "arxiv_id",
    "arxivId",
    "route_id",
    "routeId",
    "source_ids",
    "sourceIds",
    "source_id",
    "sourceId",
    "merged_into",
    "mergedInto",
    "triage_decision",
    "triageDecision",
    "paper_ids",
    "paperIds",
    "pr_ids",
    "prIds",
    "url",
    "authors",
    "repository",
    "merged_at",
    "mergedAt",
    "read_depth",
    "readDepth",
    "state",
    "source_type",
    "sourceType",
    "venue_tier",
    "venueTier",
    "publication_status",
    "publicationStatus",
    "vllm_status",
    "vllmStatus",
    "ascend_applicability",
    "ascendApplicability",
    "evidence_level",
    "evidenceLevel",
    "check_scope",
    "checkScope",
    "check_status",
    "checkStatus",
    "reason_code",
    "reasonCode",
    "stop_reason",
    "stopReason",
    "checking_mode",
    "checkingMode",
    "audience",
    "report_contract_revision",
    "reportContractRevision",
    "stage",
    "retryable",
}
_BLOCK_ALIAS = re.compile(
    r"(?<![A-Za-z0-9_])B0\d{2,}(?![A-Za-z0-9_])"
    r"|(?i:(?:blocks?|原文块|段落块|块)\s*[:#：]?\s*B\d{3,}(?![A-Za-z0-9_]))"
)
_TABLE_RULE = re.compile(r"\|\s*:?-{3,}:?\s*\|")
_RAW_QUOTE = re.compile(
    r'(?m)^\s*>\s|["\'](?:quote_excerpt|quoteExcerpt|block_id|blockId)["\']\s*:'
)


def _prose_fields(value: object, path: str = "prose") -> Iterator[tuple[str, str]]:
    if isinstance(value, EvidenceRef):
        return
    if isinstance(value, BaseModel):
        value = value.model_dump()
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, Mapping):
        for key, child in value.items():
            if key not in _PROVENANCE_FIELDS:
                yield from _prose_fields(child, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            yield from _prose_fields(child, f"{path}[{index}]")


def audit_prose_cleanliness(
    value: object, *, evidence_refs: Sequence[EvidenceRef] = ()
) -> list[str]:
    """Return field-addressed diagnostics, excluding evidence and identity fields.

    Exact evidence excerpts of at least 24 characters, quote metadata and raw
    blockquotes are treated as quote dumps. This is a deterministic formatting
    guard, not a semantic claim verifier or a paraphrase detector.
    """
    excerpts = [_compact(ref.quote_excerpt) for ref in evidence_refs]
    excerpts = [excerpt for excerpt in excerpts if len(excerpt) >= 24]
    issues: list[str] = []
    for path, prose in _prose_fields(value):
        if _BLOCK_ALIAS.search(prose):
            issues.append(f"{path}: internal block alias leaked into prose")
        if _TABLE_RULE.search(prose):
            issues.append(f"{path}: raw markdown table separator in prose")
        if _RAW_QUOTE.search(prose) or any(excerpt in _compact(prose) for excerpt in excerpts):
            issues.append(f"{path}: raw evidence quote dumped into prose")
    return issues


def validate_card_prose(card: PaperReadingCard | PRProgressCard) -> list[str]:
    """Return diagnostics for a draft card without mutating or rejecting the draft."""
    return audit_prose_cleanliness(card, evidence_refs=card.evidence_refs)


_DESIGN_IMPLEMENTATION = re.compile(
    r"(?<![A-Za-z0-9_])Algorithm\s+\d+|算法\s*\d+|"
    r"\d+(?:\.\d+)?\s*[Kk万]?\s*行\s*(?:Python|C\+\+|CUDA|代码)|"
    r"\d+(?:\.\d+)?[Kk]?\s+lines?\s+of\s+(?:Python|C\+\+|CUDA|code)|"
    r"(?<![A-Za-z0-9_])(?:nanoGPT|xformers|FlashAttention(?:\s*v?\d+)?|"
    r"FlashInfer|NCCL|CudaMemcpy(?:Async)?|vLLM\s+fork)(?![A-Za-z0-9_])",
    re.I,
)
_SOURCE_FILE = re.compile(
    r"(?<![A-Za-z0-9_])(?:vllm|vllm_ascend|csrc|tests|python|src)/"
    r"[\w./{},-]+\.(?:py|cu|cuh|cpp|cc|h|hpp)(?![A-Za-z0-9_])|"
    r"(?<![A-Za-z0-9_.-])[A-Za-z_][\w-]*\.(?:py|cu|cuh|cpp|cc|hpp)"
    r"(?![A-Za-z0-9_])"
)
_PRIVATE_SYMBOL = re.compile(r"(?<![A-Za-z0-9/])_[a-z][a-z0-9_]{3,}")
_SNAKE_SYMBOL = re.compile(r"(?<![A-Za-z0-9_])[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?![A-Za-z0-9_])")
_PROSE_SNAKE_TERMS = {"kv_cache", "end_to_end", "vllm_ascend"}
_CODE_VERB = re.compile(r"(?:execute|sample|apply|prepare|flash_attn)_")
_PASCAL_SYMBOL = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Za-z0-9]*(?![A-Za-z0-9_])")
_CAMEL_HUMP = re.compile(r"[A-Z]+(?=[A-Z][a-z]|[0-9]|$)|[A-Z][a-z]+")
_INTERNAL_CLASS_SUFFIX = re.compile(
    r"(?:Scorer|Runner|Manager|Handler|Wrapper|Mixin|Dispatcher|Worker|Executor|"
    r"Connector|Builder|Factory|Registry|Hook|Tracker|Planner|Allocator|Coordinator)"
    r"(?:V?\d+)?$"
)
_PUBLIC_SYSTEM_NAMES = {
    "PagedAttention",
    "ChunkedPrefill",
    "FlashAttention",
    "TensorRTLLM",
    "FlashMLA",
    "FlashInfer",
    "MindIE",
    "SGLang",
    "MegatronLM",
    "DeepSeek",
    "MindStudio",
    "Ascend",
    "vLLM",
    "OpenAlex",
    "DistServe",
    "Splitwise",
    "NanoFlow",
    "Sarathi",
    "Mooncake",
    "HiSparse",
    "LoongServe",
}
_GITHUB_MENTION = re.compile(
    r"(?<![A-Za-z0-9_.])@[A-Za-z0-9](?:[A-Za-z0-9_-]{0,38})(?![A-Za-z0-9_.-])"
)
_DIFF_COUNTS = re.compile(r"新增\s*\d+\s*行|删除\s*\d+\s*行|[+-]\d+\s*/\s*[+-]\d+|\+\d+\s*,\s*-\d+")


def audit_paper_design_abstraction(
    key_idea: str,
    concrete_design: str,
    design_points: Sequence[DesignPoint] = (),
    *,
    engineering_applicability: str = "",
) -> list[str]:
    """Suggest abstract design prose without mutating or rejecting a draft."""
    issues: list[str] = []
    if len(key_idea.strip()) > 160:
        issues.append("key_idea: condense to 1–2 sentences (<= 160 chars)")
    if len(design_points) > 3:
        issues.append("design_points: group details into 2–3 core challenges, not 4+ fragments")
    if len(engineering_applicability.strip()) > MAX_ENGINEERING_APPLICABILITY_CHARS:
        issues.append(
            "engineering_applicability: condense to 1–2 sentences "
            f"(<= {MAX_ENGINEERING_APPLICABILITY_CHARS} chars)"
        )
    fields = [("concrete_design", concrete_design)]
    fields.extend(
        (f"design_points[{index}].{name}", getattr(point, name))
        for index, point in enumerate(design_points)
        for name in ("title", "challenge_addressed", "mechanism")
    )
    for field, text in fields:
        if match := _DESIGN_IMPLEMENTATION.search(text):
            issues.append(
                f"{field}: move implementation detail '{match.group()}' to "
                "experimental_conditions or engineering_applicability; describe the mechanism"
            )
    return issues


def audit_pr_macro_readability(
    problem: str, optimization: str, effects_text: str = ""
) -> list[str]:
    """Flag code-level noise while preserving ordinary prose and public system names."""
    issues: list[str] = []
    for field, text in (("problem", problem), ("optimization", optimization)):
        for pattern, action in (
            (_SOURCE_FILE, "replace source paths/filenames with the affected component"),
            (_PRIVATE_SYMBOL, "explain the private symbol's role in plain language"),
            (_GITHUB_MENTION, "remove contributor mentions from the technical explanation"),
            (_DIFF_COUNTS, "replace diff line counts with the behavioral change"),
        ):
            if match := pattern.search(text):
                issues.append(f"{field}: {action} ('{match.group()}')")
        for match in _SNAKE_SYMBOL.finditer(text):
            name = match.group()
            if name not in _PROSE_SNAKE_TERMS and (
                name.count("_") >= 2
                or _CODE_VERB.match(name)
                or re.match(r"\s*\(", text[match.end() :])
            ):
                issues.append(
                    f"{field}: describe what '{name}' does instead of its code identifier"
                )
                break
        for match in _PASCAL_SYMBOL.finditer(text):
            name = match.group()
            base_name = re.sub(r"(?:[VR]\d+|MoE)$", "", name)
            if base_name not in _PUBLIC_SYSTEM_NAMES and (
                len(_CAMEL_HUMP.findall(name)) >= 3 or _INTERNAL_CLASS_SUFFIX.search(name)
            ):
                issues.append(
                    f"{field}: replace internal class '{name}' with its architectural role"
                )
                break
    if effects_text:
        assignments = re.findall(
            r"(?<![A-Za-z0-9_])[a-z][a-z0-9_]+\s*=(?!=)\s*[^\s、，,;；。]+", effects_text
        )
        keys = [assignment.split("=", 1)[0].strip() for assignment in assignments]
        keys = [key for key in keys if key not in _PROSE_SNAKE_TERMS]
        snake_keys = {
            match.group()
            for match in _SNAKE_SYMBOL.finditer(effects_text)
            if match.group() not in _PROSE_SNAKE_TERMS
        }
        if (
            sum(bool(_SNAKE_SYMBOL.fullmatch(key)) for key in keys) >= 2
            or len(keys) >= 3
            or len(snake_keys) >= 3
        ):
            issues.append(
                "effects: summarize the configuration in plain language instead of dumping raw config keys"
            )
    return issues


class _GateComponents(_ReportModel):
    """Accept report components before a complete report or a gate exists."""

    report_contract_revision: int | None = Field(default=None, ge=1)
    audience: ReportAudience | None = None
    query_plan: QueryPlan | None = None
    executive_summary: ExecutiveSummary
    background_and_taxonomy: BackgroundAndTaxonomy
    route_chapters: list[RouteChapter]
    paper_cards: list[PaperReadingCard] = Field(default_factory=list)
    pr_cards: list[PRProgressCard] = Field(default_factory=list)
    engineering_roadmap: EngineeringRoadmap
    appendices: ReportAppendices = Field(default_factory=ReportAppendices)


def _gate_components(report: ResearchReportV2 | Mapping[str, Any]) -> _GateComponents:
    if isinstance(report, ResearchReportV2):
        return _GateComponents.model_validate(
            {name: getattr(report, name) for name in _GateComponents.model_fields}
        )
    # Top-level metadata (query, schemaVersion, or a previous gate) is not input
    # to the checks. Nested models still reject extra fields and incorrect types.
    values: dict[str, Any] = {}
    for name, field in _GateComponents.model_fields.items():
        key = name if name in report else field.alias or name
        if key in report:
            values[name] = report[key]
    return _GateComponents.model_validate(values)


def _roadmap_items(roadmap: EngineeringRoadmap) -> list[RoadmapItem]:
    return [
        *roadmap.ready_for_ascend,
        *roadmap.needs_porting_or_validation,
        *roadmap.hardware_blocked,
        *roadmap.open_gaps,
    ]


_MISSING_EVIDENCE = re.compile(
    r"缺少|缺失|缺口|未读|尚无|暂无|无成卡|无已读|未成卡|"
    r"没有[^。；;\n]{0,12}(?:全文|论文|PR|实测|证据|卡)|"
    r"\b(?:missing|unread|no\s+(?:read|fulltext|card|evidence|benchmark)|"
    r"lack(?:s|ing)?|absent|unverified|not\s+yet)\b",
    re.I,
)


def _declares_missing_evidence(text: str) -> bool:
    return bool(_MISSING_EVIDENCE.search(text))


def _first_pr_count(name: str, *values: object) -> int | None:
    value = next((value for value in values if value is not None), None)
    if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
        raise ValueError(f"{name} must be a non-negative integer or None")
    return value


def _is_shell_pr_progress(entry: Mapping[str, Any]) -> bool:
    if (
        entry.get("isPlaceholder")
        or entry.get("is_placeholder")
        or entry.get("status") != "reviewed"
    ):
        return True
    effects = entry.get("effects_and_limits", entry.get("effectsAndLimits", ""))
    if isinstance(effects, Mapping):
        effects = PREffectsAndLimits(
            result_summary=effects.get("result_summary", effects.get("resultSummary", "")),
            experimental_conditions=effects.get(
                "experimental_conditions", effects.get("experimentalConditions", "")
            ),
            limitations=effects.get("limitations", ""),
        ).as_summary_text()
    return is_placeholder_pr_text(
        entry.get("problem") or "", entry.get("optimization") or "", effects or ""
    )


def evaluate_delivery_gate(
    report_or_components: ResearchReportV2 | Mapping[str, Any],
    *,
    min_routes: int = 2,
    max_shell_pr_ratio: float = 0.15,
    min_fulltext_papers: int = 1,
    require_non_empty_direct_answer: bool = True,
    forbid_single_pr_taxonomy: bool = True,
    require_route_integrity: bool = True,
    direct_pr_total: int | None = None,
    dropped_shell_pr_count: int | None = None,
) -> DeliveryGate:
    """Recompute seven checks, plus exhaustive coverage for tiered-full reports.

    The route minimum is capped by the number of distinct report sources. No
    sources still requires one populated chapter. Fulltext depth applies when
    either read cards or an unread-paper index contains papers. ``unverified``
    Ascend applicability is valid only with an explicit explanation and roadmap.
    """
    if min_routes < 0 or min_fulltext_papers < 0 or not 0 <= max_shell_pr_ratio <= 1:
        raise ValueError("Invalid delivery gate thresholds")
    data = _gate_components(report_or_components)
    paper_ids = {card.paper_id for card in data.paper_cards}
    pr_ids = {card.pr_id for card in data.pr_cards}
    unread_ids = {item.paper_id for item in data.appendices.unread_paper_index}
    source_ids = paper_ids | pr_ids | unread_ids
    route_ids = {chapter.route_id for chapter in data.route_chapters if chapter.route_id}
    route_count = len(route_ids)
    fulltext_count = len(
        {card.paper_id for card in data.paper_cards if card.read_depth == "fulltext"}
    )
    surviving_total = len(data.pr_cards)
    surviving_shells = sum(
        card.is_placeholder
        or is_placeholder_pr_text(card.problem, card.optimization, card.effects_and_limits_text)
        for card in data.pr_cards
    )
    inputs = report_or_components if isinstance(report_or_components, Mapping) else {}
    progress = inputs.get("prProgress", inputs.get("pr_progress"))
    progress_total = None
    progress_shells = None
    if isinstance(progress, Sequence) and not isinstance(progress, (str, bytes, bytearray)):
        unseen_direct = [
            entry
            for entry in progress
            if isinstance(entry, Mapping)
            and entry.get("relevance") == "direct"
            and entry.get("triageDecision") != "merge"
            and entry.get("triage_decision") != "merge"
            and (
                entry.get("sourceId") or entry.get("prId") or entry.get("pr_id") or entry.get("id")
            )
            not in pr_ids
        ]
        progress_total = surviving_total + len(unseen_direct) if unseen_direct else None
        progress_shells = (
            sum(_is_shell_pr_progress(entry) for entry in unseen_direct) if progress else None
        )

    pr_coverage = inputs.get("prCoverage", inputs.get("pr_coverage"))
    coverage_direct = None
    coverage_dropped = None
    if isinstance(pr_coverage, Mapping):
        coverage_direct = _first_pr_count("prCoverage.direct", pr_coverage.get("direct"))
        summarized = _first_pr_count(
            "prCoverage.summarized", pr_coverage.get("summarized"), surviving_total
        )
        pending = _first_pr_count("prCoverage.pending", pr_coverage.get("pending"), 0)
        if pending > 0 or (coverage_direct is not None and coverage_direct > summarized):
            coverage_dropped = max(pending, (coverage_direct or 0) - summarized)

    coverage = data.appendices.retrieval_coverage_summary
    explicit_direct_total = _first_pr_count(
        "direct_pr_total",
        direct_pr_total,
        inputs.get("direct_pr_total"),
        inputs.get("directPrTotal"),
        coverage.direct_pr_total,
        progress_total,
        coverage_direct,
    )
    explicit_dropped_shells = _first_pr_count(
        "dropped_shell_pr_count",
        dropped_shell_pr_count,
        inputs.get("dropped_shell_pr_count"),
        inputs.get("droppedShellPrCount"),
        coverage.dropped_shell_pr_count,
        progress_shells,
        coverage_dropped,
    )
    dropped_shells = (
        max(0, (explicit_direct_total or 0) - surviving_total)
        if explicit_dropped_shells is None
        else explicit_dropped_shells
    )
    total_prs = max(surviving_total + dropped_shells, explicit_direct_total or 0)
    total_shells = min(total_prs, surviving_shells + dropped_shells)
    shell_ratio = total_shells / total_prs if total_prs else 0.0
    checks: list[DeliveryGateCheck] = []

    def check(name: str, passed: bool, detail: str) -> None:
        checks.append(DeliveryGateCheck(name=name, passed=passed, detail=detail))

    summary = data.executive_summary
    categories = data.background_and_taxonomy.taxonomy_overview
    if summary.decision_matrix:
        overview_ok = all(
            all(
                _substantive(text)
                for text in (row.route_name, row.method_name, row.key_gain, row.limitation)
            )
            for row in summary.decision_matrix
        )
    else:
        overview_ok = bool(categories) and all(
            _substantive(category.name)
            and _substantive(category.problem_addressed)
            and (_substantive(category.core_idea_summary) or _substantive(category.core_mechanism))
            for category in categories
        )
    direct_ok = _substantive(summary.direct_answer) and overview_ok
    check(
        "direct_answer_present",
        not require_non_empty_direct_answer or direct_ok,
        "Direct answer and decision matrix (or taxonomy overview) must contain substantive text."
        if require_non_empty_direct_answer
        else "Direct answer check disabled.",
    )

    required_routes = min(min_routes, max(1, len(source_ids)))
    route_issues: list[str] = []
    if route_count < required_routes:
        route_issues.append(f"Expected at least {required_routes} routes, found {route_count}")
    for chapter in data.route_chapters:
        if not (_substantive(chapter.brief_lead) or _substantive(chapter.comparative_narrative)):
            route_issues.append(f"{chapter.route_id}: missing brief lead or comparative narrative")
    if require_route_integrity:
        if len(source_ids) != len(data.paper_cards) + len(data.pr_cards) + len(
            unread_ids - paper_ids
        ):
            route_issues.append("Duplicate or conflicting source IDs")
        if "" in source_ids or len(route_ids) != len(data.route_chapters):
            route_issues.append("Empty or duplicate route/source IDs")
        covered: set[str] = set()
        for chapter in data.route_chapters:
            ids = [*chapter.paper_ids, *chapter.pr_ids]
            if (
                not ids
                or len(ids) != len(set(ids))
                or not set(chapter.paper_ids) <= paper_ids
                or not set(chapter.pr_ids) <= pr_ids
            ):
                route_issues.append(f"{chapter.route_id}: invalid paperIds/prIds")
            covered.update(ids)
        if not (paper_ids | pr_ids) <= covered:
            route_issues.append("Some report cards are not covered by a route chapter")
        for card in [*data.paper_cards, *data.pr_cards]:
            card_id = card.paper_id if isinstance(card, PaperReadingCard) else card.pr_id
            if not any(
                chapter.route_id == card.route_id
                and card_id in [*chapter.paper_ids, *chapter.pr_ids]
                for chapter in data.route_chapters
            ):
                route_issues.append(f"{card_id}: card route does not bind this source")
        for item in [
            *data.background_and_taxonomy.taxonomy_overview,
            *summary.decision_matrix,
            *_roadmap_items(data.engineering_roadmap),
        ]:
            if (
                (item.route_id is not None and item.route_id not in route_ids)
                or not set(item.source_ids) <= source_ids
                or len(item.source_ids) != len(set(item.source_ids))
            ):
                route_issues.append("Taxonomy, decision matrix or roadmap has dangling references")
    check(
        "route_chapters_coverage",
        not route_issues,
        "; ".join(route_issues) or "Route coverage is valid.",
    )

    single_pr_routes = [
        category.route_id
        for category in categories
        if len(set(category.source_ids)) == 1 and set(category.source_ids) <= pr_ids
    ]
    taxonomy_required = forbid_single_pr_taxonomy and len(source_ids) >= 2
    taxonomy_ok = (
        bool(categories)
        and all(category.source_ids for category in categories)
        and not single_pr_routes
    )
    check(
        "anti_pseudo_taxonomy",
        not taxonomy_required or taxonomy_ok,
        f"Single-PR taxonomy routes: {', '.join(single_pr_routes)}"
        if single_pr_routes
        else "Taxonomy must group sources by mechanism when the corpus allows.",
    )
    check(
        "shell_pr_ratio_within_limit",
        shell_ratio <= max_shell_pr_ratio,
        f"{total_shells}/{total_prs} placeholder PR cards "
        f"(surviving={surviving_shells}/{surviving_total}, dropped={dropped_shells}); "
        f"limit {max_shell_pr_ratio:.0%}.",
    )
    check(
        "fulltext_paper_depth",
        not (paper_ids | unread_ids) or fulltext_count >= min_fulltext_papers,
        f"{fulltext_count} fulltext paper cards; required {min_fulltext_papers} when papers exist.",
    )
    evidence = [
        *data.appendices.evidence_catalog,
        *(
            ref
            for card in [
                *data.paper_cards,
                *data.pr_cards,
                *data.appendices.secondary_papers,
                *data.appendices.secondary_prs,
            ]
            for ref in card.evidence_refs
        ),
    ]
    prose_issues = audit_prose_cleanliness(data, evidence_refs=evidence)
    check(
        "prose_cleanliness",
        not prose_issues,
        "; ".join(prose_issues) or "Prose and evidence are separated.",
    )
    ascend_required = data.query_plan is not None and data.query_plan.requires_ascend_analysis
    roadmap = _roadmap_items(data.engineering_roadmap)
    evidence_roadmap = [
        *data.engineering_roadmap.ready_for_ascend,
        *data.engineering_roadmap.needs_porting_or_validation,
        *data.engineering_roadmap.hardware_blocked,
    ]
    ascend_ok = (
        bool(roadmap)
        and (not (paper_ids | pr_ids) or any(item.source_ids for item in roadmap))
        and all(
            _substantive(item.rationale)
            and _substantive(item.action_or_blocker)
            and bool(item.source_ids)
            and set(item.source_ids) <= source_ids
            for item in evidence_roadmap
        )
        and all(
            _substantive(item.rationale)
            and _substantive(item.action_or_blocker)
            and (
                set(item.source_ids) <= source_ids
                if item.source_ids
                else _declares_missing_evidence(
                    f"{item.title} {item.rationale} {item.action_or_blocker}"
                )
            )
            for item in data.engineering_roadmap.open_gaps
        )
        and all(
            _substantive(card.ascend_evidence) and _substantive(card.hardware_dependency)
            for card in data.pr_cards
        )
        and all(
            _substantive(card.effects_and_limits.engineering_applicability)
            or _substantive(card.ascend_relevance)
            for card in data.paper_cards
        )
    )
    check(
        "ascend_coverage_when_requested",
        not ascend_required or ascend_ok,
        "Requested Ascend analysis needs explicit applicability/evidence and an actionable roadmap."
        if ascend_required
        else "Ascend analysis was not requested.",
    )
    if coverage.checking_mode == "tiered_full":
        secondary_papers = data.appendices.secondary_papers
        secondary_prs = data.appendices.secondary_prs
        sec_paper_ids = {item.paper_id for item in secondary_papers}
        sec_pr_ids = {item.pr_id for item in secondary_prs}
        exc_paper_ids = {item.source_id for item in data.appendices.excluded_papers}
        exc_pr_ids = {item.source_id for item in data.appendices.excluded_prs}
        secondary_ids = sec_paper_ids | sec_pr_ids
        excluded_ids = exc_paper_ids | exc_pr_ids
        core_ids = paper_ids | pr_ids
        coverage_issues: list[str] = []
        all_merged = list(data.appendices.merged_items)
        for card in [*data.paper_cards, *data.pr_cards]:
            card_id = card.paper_id if isinstance(card, PaperReadingCard) else card.pr_id
            companion_ids = {item.source_id for item in card.merged_companions}
            if len(companion_ids) != len(card.merged_companions):
                coverage_issues.append(f"{card_id}: duplicate merged companion source IDs")
            if any(item.merged_into != card_id for item in card.merged_companions):
                coverage_issues.append(f"{card_id}: merged companions must name their host card")
            all_merged.extend(card.merged_companions)
        merged_paper_ids = {item.source_id for item in all_merged if item.source_type == "paper"}
        merged_pr_ids = {item.source_id for item in all_merged if item.source_type == "pr"}
        merged_ids = merged_paper_ids | merged_pr_ids
        if any(item.merged_into not in core_ids for item in all_merged):
            coverage_issues.append("Merged items reference missing core cards")
        if any(not _substantive(item.relation_note) for item in all_merged):
            coverage_issues.append("Merged items need substantive relation notes")
        if coverage.verification_complete is False or coverage.stop_reason == "hard_time_limit":
            coverage_issues.append("Verification was incomplete or stopped at the hard time limit")
        for name, ids, items in (
            ("secondary_papers", sec_paper_ids, secondary_papers),
            ("secondary_prs", sec_pr_ids, secondary_prs),
            ("excluded_papers", exc_paper_ids, data.appendices.excluded_papers),
            ("excluded_prs", exc_pr_ids, data.appendices.excluded_prs),
            (
                "merged_items",
                {item.source_id for item in data.appendices.merged_items},
                data.appendices.merged_items,
            ),
        ):
            if len(ids) != len(items):
                coverage_issues.append(f"{name}: duplicate source IDs")
        if (
            core_ids & merged_ids
            or core_ids & secondary_ids
            or core_ids & excluded_ids
            or merged_ids & secondary_ids
            or merged_ids & excluded_ids
            or secondary_ids & excluded_ids
        ):
            coverage_issues.append(
                "Core, merged, secondary and excluded source IDs must be disjoint"
            )
        for name, ids, total in (
            ("merged_papers", merged_paper_ids, coverage.merged_papers_count),
            ("merged_prs", merged_pr_ids, coverage.merged_prs_count),
        ):
            if total is not None and len(ids) < total:
                coverage_issues.append(f"{name}: declared merged coverage is incomplete")
        if any(
            item.check_status != "verified" or not _substantive(item.light_summary)
            for item in [*secondary_papers, *secondary_prs]
        ):
            coverage_issues.append("Secondary items need verified checks and substantive summaries")
        for name, items, total, verified in (
            (
                "secondary_papers",
                secondary_papers,
                coverage.secondary_papers_total,
                coverage.secondary_papers_verified,
            ),
            (
                "secondary_prs",
                secondary_prs,
                coverage.secondary_prs_total,
                coverage.secondary_prs_verified,
            ),
        ):
            if total is not None and (
                len(items) < total or (verified is not None and verified < total)
            ):
                coverage_issues.append(f"{name}: declared verification coverage is incomplete")
        core_paper_issue_ids = {
            item.source_id
            for item in data.appendices.verification_issues
            if item.source_type == "paper"
        }
        core_pr_issue_ids = {
            item.source_id
            for item in data.appendices.verification_issues
            if item.source_type == "pr"
        }
        if (
            coverage.core_papers_total is not None
            and len(paper_ids | core_paper_issue_ids) < coverage.core_papers_total
        ):
            coverage_issues.append("Some core papers have neither cards nor verification issues")
        if (
            coverage.core_prs_total is not None
            and len(pr_ids | core_pr_issue_ids) < coverage.core_prs_total
        ):
            coverage_issues.append("Some core PRs have neither cards nor verification issues")
        check(
            "exhaustive_coverage_complete",
            not coverage_issues,
            "; ".join(coverage_issues)
            or "All core, merged, secondary and excluded candidates are accounted for.",
        )
    return DeliveryGate(
        passed=all(item.passed for item in checks),
        checks=checks,
        failures=[item.name for item in checks if not item.passed],
        shell_pr_ratio=shell_ratio,
        fulltext_paper_count=fulltext_count,
        route_count=route_count,
    )


def serialize_report_v2(v2: ResearchReportV2) -> dict[str, Any]:
    """Produce JSON-safe camelCase data; evaluation remains an explicit operation."""
    return v2.model_dump(mode="json", by_alias=True)


def apply_v2_to_legacy_report(base_report: dict[str, Any], v2: ResearchReportV2) -> dict[str, Any]:
    """Return an independent report with V2 sections and renderer-compatible prose.

    Preserve the caller's inventories, reviews and generation metadata. A gate is
    not an independent scientific review; never fabricate a review approval here.
    """
    report = deepcopy(base_report)
    report.update(serialize_report_v2(v2))
    report["abstract"] = v2.executive_summary.direct_answer
    report["sections"] = [
        {
            "title": chapter.title,
            "paragraphs": [
                paragraph
                for paragraph in (
                    chapter.bottleneck_solved,
                    chapter.brief_lead or chapter.comparative_narrative,
                    chapter.tradeoff_summary,
                    chapter.vllm_ascend_summary,
                )
                if paragraph
            ],
            "sourceIds": list(dict.fromkeys([*chapter.paper_ids, *chapter.pr_ids])),
        }
        for chapter in v2.route_chapters
    ]
    report["taxonomy"] = [
        {
            "problem": category.problem_addressed,
            "approach": category.core_idea_summary or category.core_mechanism,
            "tradeoff": category.tradeoff,
            "sourceIds": list(category.source_ids),
        }
        for category in v2.background_and_taxonomy.taxonomy_overview
    ]
    report["prProgress"] = [card.to_legacy_pr_progress() for card in v2.pr_cards]
    report["gaps"] = [
        {
            "id": f"gap-v2-{index}",
            "title": item.title,
            "observation": item.rationale,
            "question": item.title,
            "validation": item.action_or_blocker,
            "sourceIds": list(item.source_ids),
        }
        for index, item in enumerate(v2.engineering_roadmap.open_gaps, start=1)
    ]
    report["synthesisStatus"] = "generated" if v2.delivery_gate.passed else "needs_review"
    return report
