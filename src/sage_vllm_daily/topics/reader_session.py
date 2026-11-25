"""Two-stage V2 writing with every retry, review and revision owned by SAGE."""

import json
import re
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from time import monotonic, sleep
from typing import Literal

import httpx
from pydantic import BaseModel

from sage_vllm_daily.agents.harness import (
    BudgetExceeded,
    HarnessCancelled,
    HarnessError,
    ModelRateLimited,
)
from sage_vllm_daily.config import ResearchModelRouting

from .report_schema import (
    DeliveryGate,
    DeliveryGateCheck,
    EvidenceRef,
    PaperReadingCard,
    PRProgressCard,
    ReportAppendices,
    RetrievalCoverageSummary,
    UnreadPaperIndexItem,
    _is_shell_pr_progress,
    apply_v2_to_legacy_report,
    evaluate_delivery_gate,
    serialize_report_v2,
)
from .research_agent import (
    AGENT_VERSION,
    V2_POLISH_PROMPT,
    V2_REVISION_PROMPT,
    V2_WRITER_PROMPT,
    WRITER_INPUT_TOKEN_BUDGET,
    WRITER_OUTPUT_TOKEN_BUDGET,
    V2EditorialPolish,
    V2SynthesisDraft,
    assemble_report_v2,
    build_synthesis_index,
    compute_evidence_scope,
    evidence_text,
    make_query_plan,
    merge_editorial_patch,
    validate_v2_synthesis,
)
from .verification import (
    MIN_DYNAMIC_SECONDS,
    CitationError,
    ProgressReporter,
    ResearchCancelled,
    ResearchDeadline,
    SourceEvidenceIndexCache,
    _estimated_input_tokens,
    complete_v2,
    compute_stage_budgets,
    failure_diagnostic,
    review_v2_synthesis,
)

ReaderAction = Literal[
    "draft_research",
    "polish_research",
    "review_research",
    "route_research",
    "revise_research",
    "wait_model",
    "finish_research",
]
MAX_RATE_LIMIT_RETRIES = 2
MAX_SCHEMA_REPAIRS = 1
_ERRORS = (HarnessError, ValueError, httpx.HTTPError, ResearchDeadline)


def missing_v2_delivery_gate(
    detail="No valid V2 synthesis report was produced.",
    *,
    shell_pr_ratio=0.0,
    fulltext_paper_count=0,
    route_count=0,
):
    return DeliveryGate(
        passed=False,
        checks=[DeliveryGateCheck(name="missing_v2_report", passed=False, detail=detail)],
        failures=["missing_v2_report"],
        shell_pr_ratio=max(0.0, min(1.0, shell_pr_ratio)),
        fulltext_paper_count=max(0, int(fulltext_paper_count)),
        route_count=max(0, int(route_count)),
    )


def _mapping(value):
    return value.model_dump() if isinstance(value, BaseModel) else dict(value)


def _get(row, snake, camel=None, default=None):
    return row.get(snake, row.get(camel, default)) if camel else row.get(snake, default)


def _delivery_gate_statistics(
    paper_cards, pr_cards, retrieval=None, candidate=None, *, merged_items=()
):
    """One card/ledger denominator, including shells dropped before synthesis."""
    candidate = candidate or {}
    counts = _mapping(retrieval) if retrieval is not None else {}
    ledger = _get(candidate, "pr_coverage", "prCoverage", {}) or {}
    progress = _get(candidate, "pr_progress", "prProgress", []) or []
    papers = [_mapping(card) for card in paper_cards]
    prs = [PRProgressCard.model_validate(card) for card in pr_cards]
    merged_ids = {
        _get(row, "source_id", "sourceId")
        for item in [
            *(merged_items or ()),
            *(_get(candidate, "merged_items", "mergedItems", []) or []),
            *(item for card in prs for item in card.merged_companions),
            *(
                item
                for card in papers
                for item in _get(card, "merged_companions", "mergedCompanions", [])
            ),
        ]
        for row in [_mapping(item)]
        if _get(row, "source_type", "sourceType") == "pr"
    }
    merged_ids.update(
        row.get("sourceId") or row.get("prId") or row.get("pr_id") or row.get("id")
        for row in progress
        if _get(row, "triage_decision", "triageDecision") == "merge"
    )
    merged_ids.discard(None)
    progress_by_id = {
        row.get("sourceId") or row.get("prId") or row.get("pr_id") or row.get("id"): row
        for row in progress
    }
    merged_shells = sum(
        source_id not in progress_by_id or _is_shell_pr_progress(progress_by_id[source_id])
        for source_id in merged_ids
    )
    prs = [card for card in prs if card.pr_id not in merged_ids]
    ids = {card.pr_id for card in prs}
    surviving_shells = sum(_is_shell_pr_progress(card.to_legacy_pr_progress()) for card in prs)
    unseen = {
        row.get("sourceId") or row.get("prId") or row.get("pr_id") or row.get("id"): row
        for row in progress
        if row.get("relevance") == "direct"
    }
    unseen = {key: row for key, row in unseen.items() if key and key not in ids | merged_ids}
    total = max(
        len(ids) + len(unseen),
        (_get(candidate, "direct_pr_total", "directPrTotal", 0) or 0) - len(merged_ids),
        (_get(counts, "direct_pr_total", "directPrTotal", 0) or 0) - len(merged_ids),
        (ledger.get("directPrTotal", 0) or 0) - len(merged_ids),
        (ledger.get("direct", 0) or 0) - len(merged_ids),
    )
    reported_dropped = [
        max(0, value - merged_shells)
        for value in (
            _get(candidate, "dropped_shell_pr_count", "droppedShellPrCount"),
            _get(counts, "dropped_shell_pr_count", "droppedShellPrCount"),
            ledger.get("droppedShellPrCount"),
        )
        if value is not None
    ]
    unseen_shells = sum(_is_shell_pr_progress(row) for row in unseen.values())
    summarized = max(
        len(ids) + len(unseen) - unseen_shells,
        (ledger.get("summarized", 0) or 0) - (len(merged_ids) - merged_shells),
        total - max(reported_dropped) if reported_dropped else 0,
    )
    dropped = max(
        0,
        *reported_dropped,
        (ledger.get("pending", 0) or 0) - surviving_shells - merged_shells,
        total - summarized,
        unseen_shells,
    )
    total = max(total, len(ids) + dropped)
    return {
        "direct_pr_total": total,
        "dropped_shell_pr_count": dropped,
        "shell_pr_ratio": min(1.0, (surviving_shells + dropped) / total) if total else 0.0,
        "fulltext_paper_count": len(
            {
                _get(card, "paper_id", "paperId")
                for card in papers
                if _get(card, "read_depth", "readDepth") == "fulltext"
            }
        ),
    }


def _legacy_text(value, fallback):
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, list):
        parts = [_legacy_text(item, "") for item in value]
        return "；".join(part for part in parts if part) or fallback
    if isinstance(value, dict):
        return _legacy_text(value.get("claim") or value.get("paragraphs"), fallback)
    return fallback


def _legacy_refs(row, source_id):
    refs = _get(row, "evidence_refs", "evidenceRefs")
    if refs is not None:
        return [EvidenceRef.model_validate(ref) for ref in refs]
    segments = row.get("evidenceSegments") or []
    if not segments and row.get("summary"):
        segments = [
            {
                "id": source_id + ":description",
                "text": row["summary"],
                "section": "Captured description or abstract",
            }
        ]
    return [
        EvidenceRef(
            ref_id=segment.get("id", f"{source_id}:evidence-{index}"),
            source_id=source_id,
            section=segment.get("section") or "Captured evidence",
            quote_excerpt=segment["text"],
            source_url=row.get("url"),
        )
        for index, segment in enumerate(segments, 1)
        if segment.get("text")
    ]


def _legacy_paper(row):
    source_id = str(row.get("id") or row.get("sourceId") or row.get("arxivId") or "")
    if not source_id:
        raise ValueError("Legacy paper is missing its source identity")
    reading = row.get("readingCard") or {}
    full = reading.get("status") == "approved" and (
        reading.get("accessLevel") == "full_text_read"
        or row.get("fullText", {}).get("readStatus") == "full_text_read"
    )
    return PaperReadingCard(
        paper_id=source_id,
        arxiv_id=row.get("arxivId"),
        title=row.get("title", source_id),
        venue_or_year=str(row.get("venueOrYear") or row.get("publishedAt", "")[:4] or "未注明"),
        citation_count=row.get("citationCount"),
        read_depth="fulltext" if full else "abstract_only",
        route_id="",
        url=row.get("url"),
        authors=row.get("authors") or [],
        vllm_relation="需根据本次论文与 vLLM 工程证据比较。",
        ascend_relevance="现有材料未建立 Ascend 硬件适用性，需独立验证。",
        problem={
            "scenario": row.get("title", source_id),
            "existing_gap": _legacy_text(reading.get("problem"), "摘要尚未拆解问题边界。"),
            "impact": "实际影响需结合来源中的实验条件判断。",
        },
        method={
            "key_idea": _legacy_text(reading.get("method"), "机制以现有摘要证据为限。"),
            "concrete_design": "实现细节仅限本次实际取得的材料。",
        },
        effects_and_limits={
            "performance_summary": _legacy_text(
                reading.get("effects"), "尚未整理可比较的量化结论。"
            ),
            "experimental_conditions": _legacy_text(
                reading.get("conditions"), "未独立确认实验配置与基线。"
            ),
            "limitations": _legacy_text(reading.get("limitations"), "未进行独立复现实验。"),
        },
        evidence_refs=_legacy_refs(row, source_id),
    )


def _legacy_pr(row):
    source_id = str(row.get("id") or row.get("sourceId") or "")
    number = row.get("number")
    if not number:
        match = re.search(r"(?:-|#|/)([1-9][0-9]*)$", source_id or row.get("url", ""))
        number = int(match[1]) if match else None
    if not source_id or type(number) is not int or number < 1:
        raise ValueError("Legacy PR requires an actual source ID and PR number")
    effects = _get(row, "effects_and_limits", "effectsAndLimits")
    if isinstance(effects, str):
        effects = {
            "result_summary": effects,
            "experimental_conditions": "以作者说明中的配置与基线为限。",
            "limitations": "尚未独立复现，不能推断其他硬件收益。",
        }
    complete = bool(row.get("problem") and row.get("optimization") and effects)
    merged = _get(row, "merged_at", "mergedAt")
    return PRProgressCard(
        pr_id=source_id,
        repository=row.get("repository") or "unknown",
        number=number,
        title=row.get("title", source_id),
        url=row.get("url"),
        state=row.get("state", "open"),
        merged_at=merged,
        evidence_level=_get(row, "evidence_level", "evidenceLevel", "pr_description"),
        problem=row.get("problem") or "当前保留PR原始标题与作者说明，原有问题待核查。",
        optimization=row.get("optimization") or "具体优化机制尚未完成独立核查。",
        effects_and_limits=effects
        or {
            "result_summary": "尚未完成独立核查。",
            "experimental_conditions": "作者实验条件待核查。",
            "limitations": "不能据此推断性能收益。",
        },
        vllm_status=_get(
            row, "vllm_status", "vllmStatus", "merged_recent" if merged else "open_pr"
        ),
        ascend_applicability=_get(row, "ascend_applicability", "ascendApplicability", "unverified"),
        ascend_evidence=_get(
            row, "ascend_evidence", "ascendEvidence", "未取得 Ascend 适用性证据。"
        ),
        hardware_dependency=_get(
            row, "hardware_dependency", "hardwareDependency", "硬件依赖尚未独立核验。"
        ),
        route_id=_get(row, "route_id", "routeId", ""),
        is_placeholder=bool(row.get("isPlaceholder")) or not complete,
        evidence_refs=_legacy_refs(row, source_id),
    )


def adapt_reader_inputs(
    query,
    sources,
    *,
    query_plan=None,
    paper_cards=None,
    pr_cards=None,
    unread_paper_index=None,
    retrieval_coverage_summary=None,
    secondary_papers=None,
    secondary_prs=None,
    excluded_papers=None,
    excluded_prs=None,
    verification_issues=None,
    merged_items=None,
    channel="human",
    audience=None,
    on_progress=None,
    progress_reporter=None,
    cancel_event=None,
    index_cache=None,
):
    """Deterministic migration: unknown access/status never becomes verified evidence."""
    plan = make_query_plan(query, query_plan)
    papers, prs, unread = [], [], []
    for value in unread_paper_index or []:
        row = _mapping(value)
        if "paper_id" in row or "paperId" in row:
            unread.append(UnreadPaperIndexItem.model_validate(value))
        else:
            source_id = str(row.get("id") or row.get("arxivId") or "")
            if not source_id:
                raise ValueError("Unread paper is missing its source identity")
            unread.append(
                UnreadPaperIndexItem(
                    paper_id=source_id,
                    arxiv_id=row.get("arxivId"),
                    title=row.get("title", source_id),
                    venue_or_year=str(row.get("publishedAt", "")[:4] or "未注明"),
                    citation_count=row.get("citationCount"),
                    period=row.get("period", "unknown"),
                    one_line_note=row.get("oneLineNote") or "未完成全文精读，不作为已读性能证据。",
                    url=row.get("url"),
                )
            )

    def is_pr(row):
        return bool(
            row.get("repository") or row.get("workId") or str(row.get("id", "")).startswith("pr-")
        )

    paper_inputs = (
        paper_cards if paper_cards is not None else [row for row in sources if not is_pr(row)]
    )
    pr_inputs = pr_cards if pr_cards is not None else [row for row in sources if is_pr(row)]
    for value in paper_inputs:
        row = _mapping(value)
        if "paper_id" in row or "paperId" in row:
            papers.append(PaperReadingCard.model_validate(value))
        elif row.get("summary") or row.get("readingCard", {}).get("status") == "approved":
            papers.append(_legacy_paper(row))
        else:
            unread.extend(
                adapt_reader_inputs(query, [], unread_paper_index=[row])["unread_paper_index"]
            )
    for value in pr_inputs:
        row = _mapping(value)
        prs.append(
            PRProgressCard.model_validate(value)
            if "pr_id" in row or "prId" in row
            else _legacy_pr(row)
        )
    if retrieval_coverage_summary is None:
        coverage = RetrievalCoverageSummary(
            fulltext_read_count=sum(card.read_depth == "fulltext" for card in papers)
        )
    else:
        values = _mapping(retrieval_coverage_summary)
        fields = RetrievalCoverageSummary.model_fields
        supported = {
            key: value
            for key, value in values.items()
            if key in fields or key in {field.alias for field in fields.values()}
        }
        coverage = RetrievalCoverageSummary.model_validate(supported)
    extra = {}
    for name, values in (
        ("secondary_papers", secondary_papers),
        ("secondary_prs", secondary_prs),
        ("excluded_papers", excluded_papers),
        ("excluded_prs", excluded_prs),
        ("verification_issues", verification_issues),
        ("merged_items", merged_items),
    ):
        if values is not None:
            extra[name] = getattr(ReportAppendices.model_validate({name: values}), name)
    return {
        "query_plan": plan,
        "paper_cards": papers,
        "pr_cards": prs,
        "unread_paper_index": list({row.paper_id: row for row in unread}.values()),
        "retrieval_coverage_summary": coverage,
        **extra,
    }


class _ReviewDeadline:
    """Keep the same review wall budget across SAGE's rate-limit retries."""

    def __init__(self, session):
        self.session = session

    @property
    def remaining(self):
        return self.session.deadline.remaining

    def budget(self, name, seconds, tokens):
        return self.session._stage_budget("review_research", seconds, tokens)


class ReaderSession:
    initial_action = "draft_research"

    def __init__(
        self,
        query,
        coverage,
        sources,
        model,
        deadline,
        progress=None,
        *,
        query_plan=None,
        paper_cards=None,
        pr_cards=None,
        unread_paper_index=None,
        retrieval_coverage_summary=None,
        routing=None,
        enable_polish=True,
        polish_mode="auto",
        secondary_papers=None,
        secondary_prs=None,
        excluded_papers=None,
        excluded_prs=None,
        verification_issues=None,
        merged_items=None,
        channel="human",
        audience=None,
        on_progress=None,
        progress_reporter=None,
        cancel_event=None,
        index_cache=None,
    ):
        self.query, self.coverage, self.sources = query, coverage, list(sources)
        self.model, self.deadline, self.progress = model, deadline, progress
        self.channel, self.audience = channel, audience if audience is not None else channel
        self.cancel_event = (
            cancel_event if cancel_event is not None else getattr(deadline, "cancel_event", None)
        )
        self.deadline.cancel_event = self.cancel_event
        self._index_cache = index_cache if index_cache is not None else SourceEvidenceIndexCache()
        self.progress_reporter = progress_reporter or ProgressReporter(
            progress=(
                lambda stage: progress(stage) if stage in {"synthesizing", "reviewing"} else None
            )
            if progress
            else None,
            on_progress=on_progress,
            budget_seconds=getattr(deadline, "seconds", None),
            hard_limit_seconds=getattr(deadline, "hard_limit_seconds", None),
        )
        self.enable_polish = enable_polish
        if polish_mode not in {"auto", "always"}:
            raise ValueError("polish_mode must be auto or always")
        self.polish_mode = polish_mode
        self.inputs = adapt_reader_inputs(
            query,
            self.sources,
            query_plan=query_plan,
            paper_cards=paper_cards,
            pr_cards=pr_cards,
            unread_paper_index=unread_paper_index,
            retrieval_coverage_summary=retrieval_coverage_summary,
            secondary_papers=secondary_papers,
            secondary_prs=secondary_prs,
            excluded_papers=excluded_papers,
            excluded_prs=excluded_prs,
            verification_issues=verification_issues,
            merged_items=merged_items,
        )
        for key, value in self.inputs.items():
            setattr(self, key, value)
        for name in (
            "secondary_papers",
            "secondary_prs",
            "excluded_papers",
            "excluded_prs",
            "verification_issues",
            "merged_items",
        ):
            if not hasattr(self, name):
                setattr(self, name, [])
        self.raw_sources_by_id = {
            row["id"]: evidence_text(row)
            for row in self.sources
            if row.get("id") and evidence_text(row)
        }
        self._writer = self._reviewer = model
        if model is not None:
            provider = getattr(getattr(model, "config", None), "provider", None)
            if (
                routing is None
                and provider == "opencode-go"
                and callable(getattr(model, "for_tier", None))
            ):
                routing = ResearchModelRouting.from_env("opencode-go")
            if routing is not None and callable(getattr(model, "for_tier", None)):
                self._writer, self._reviewer = (
                    model.for_tier(routing.writer),
                    model.for_tier(routing.review),
                )
            elif routing is not None and callable(getattr(model, "with_config", None)):
                self._writer, self._reviewer = (
                    model.with_config(routing.writer),
                    model.with_config(routing.review),
                )
        self.next_action: ReaderAction = self.initial_action
        self.done, self.result, self.v2_report = False, {}, None
        self.status = "unavailable"
        self.receipt = {
            "version": AGENT_VERSION,
            "status": self.status,
            "attempts": [],
            "stages": [],
            "readSourceIds": [],
            "reads": [],
            "deliveryGate": missing_v2_delivery_gate().model_dump(by_alias=True),
            "evidenceScope": compute_evidence_scope(
                self.paper_cards, self.pr_cards, self.unread_paper_index
            ),
            "writerModel": self._model_name(self._writer),
            "reviewModel": self._model_name(self._reviewer),
        }
        self._draft = self._review = None
        self._validation_issues = []
        self._budgets, self._records = {}, {}
        self._revised = self._fatal = False
        self._schema_repairs = 0
        self._last_schema_error = False
        self._schema_repair_pending = False
        self._last_truncated = False
        self._rate_limit_retries = 0
        self._retry_action = self._rate_limit_record = None
        self._wait_until = 0.0

    @staticmethod
    def _model_name(model):
        return getattr(getattr(model, "config", None), "model", None)

    def step(self, action: ReaderAction) -> ReaderAction:
        if action != self.next_action or action not in ReaderAction.__args__:
            raise ValueError("Reader action does not match the pending action")
        try:
            counts = {
                "papersCoreDone": len(self.paper_cards),
                "prsCoreDone": len(self.pr_cards),
                "papersCoreTotal": max(
                    len(self.paper_cards), self.retrieval_coverage_summary.core_papers_total or 0
                ),
                "prsCoreTotal": max(
                    len(self.pr_cards), self.retrieval_coverage_summary.core_prs_total or 0
                ),
                "papersSecondaryTotal": max(
                    len(self.secondary_papers),
                    self.retrieval_coverage_summary.secondary_papers_total or 0,
                ),
                "prsSecondaryTotal": max(
                    len(self.secondary_prs),
                    self.retrieval_coverage_summary.secondary_prs_total or 0,
                ),
                "papersSecondaryDone": sum(
                    row.check_status == "verified" for row in self.secondary_papers
                ),
                "prsSecondaryDone": sum(
                    row.check_status == "verified" for row in self.secondary_prs
                ),
                "papersExcluded": len(self.excluded_papers),
                "prsExcluded": len(self.excluded_prs),
            }
            self.progress_reporter.emit(
                stage=action,
                **{
                    key: max(value, self.progress_reporter._event.get(key, 0))
                    for key, value in counts.items()
                },
            )
            if (
                action != "finish_research"
                and self.cancel_event is not None
                and self.cancel_event.is_set()
            ):
                return self.abort("cancelled")
            if action not in {"route_research", "finish_research"}:
                self.deadline.check()
            following = getattr(self, "_" + action)()
        except ModelRateLimited as error:
            following = self._rate_limited(error, action)
        except (HarnessCancelled, ResearchCancelled):
            following = self.abort("cancelled")
        except _ERRORS as error:
            self._fail(error, action)
            # An optional editorial failure must not invalidate a sound Step A.
            following = (
                "review_research"
                if action == "polish_research" and self.v2_report is not None
                else "route_research"
            )
        self.next_action = following
        return following

    def _stage_budget(self, action, seconds, tokens=200000):
        if action not in self._budgets:
            self._budgets[action] = self.deadline.budget("research-v2-" + action, seconds, tokens)
            self._budgets[action].bind_cancel_event(self.cancel_event)
        return self._budgets[action]

    def _stage_seconds(self, action):
        budgets = compute_stage_budgets(
            len(self.paper_cards),
            len(self.pr_cards),
            len(self.secondary_papers) + len(self.secondary_prs),
        )
        key = "polish_seconds" if action == "polish_research" else "writer_seconds"
        return min(budgets[key], self.deadline.remaining)

    def _record(self, action):
        if action not in self._records:
            record = {"attempt": 2 if self._revised else 1, "action": action, "status": "pending"}
            self._records[action] = record
            self.receipt["stages"].append(record)
            if action in {"draft_research", "revise_research"}:
                self.receipt["attempts"].append(record)
        return self._records[action]

    def _payload(self):
        payload = {
            "query": self.query,
            "coverage": self.coverage,
            **{
                key: [item.model_dump(by_alias=True) for item in value]
                if isinstance(value, list)
                else value.model_dump(by_alias=True)
                for key, value in self.inputs.items()
                if key
                in {
                    "query_plan",
                    "paper_cards",
                    "pr_cards",
                    "unread_paper_index",
                    "retrieval_coverage_summary",
                }
            },
        }
        payload["secondaryCoverage"] = self._synthesis_index()["secondaryCoverage"]
        if (
            len(self.paper_cards) + len(self.pr_cards) > 16
            or self._last_truncated
            or _estimated_input_tokens(payload) > 24000
        ):
            return self._project_payload(payload)
        return payload

    def _synthesis_index(self, max_tokens=WRITER_INPUT_TOKEN_BUDGET):
        return build_synthesis_index(
            self.paper_cards,
            self.pr_cards,
            secondary_papers=self.secondary_papers,
            secondary_prs=self.secondary_prs,
            excluded_papers=self.excluded_papers,
            excluded_prs=self.excluded_prs,
            unread_paper_index=self.unread_paper_index,
            merged_items=self.merged_items,
            max_tokens=max_tokens,
        )

    def _project_payload(self, payload, max_tokens=WRITER_INPUT_TOKEN_BUDGET - 4096):
        payload = dict(payload)
        payload.pop("synthesisIndex", None)
        payload["paper_cards"] = [
            {"paperId": card.paper_id, "routeId": card.route_id} for card in self.paper_cards
        ]
        payload["pr_cards"] = [
            {"prId": card.pr_id, "routeId": card.route_id} for card in self.pr_cards
        ]
        payload["unread_paper_index"] = []
        payload["outputBudgetHint"] = (
            "分段预算：总输出 ≤ 8,000 tokens，主路线 ≤7 条，每条 briefLead ≤120 字；"
            "先总览，再路线，最后路线图；严禁复述卡片明细。所有核心 ID 恰好归入一条路线。"
            "次要及排除来源仅统计覆盖，不能引用。返回完整闭合的 JSON。"
        )

        # Revision feedback is bounded independently from the lossless identities.
        def shorten(value, limit):
            if isinstance(value, str):
                return value[:limit]
            if isinstance(value, list):
                return [shorten(item, limit) for item in value]
            if isinstance(value, dict):
                return {
                    key: child if key.endswith(("Id", "Ids")) else shorten(child, limit)
                    for key, child in value.items()
                }
            return value

        for limit in (1200, 600, 240, 120):
            if _estimated_input_tokens(payload) < max_tokens // 2:
                break
            for key in (
                "previousDraft",
                "reviewIssues",
                "validationIssues",
                "diagnostics",
                "coverage",
            ):
                if key in payload:
                    payload[key] = shorten(payload[key], limit)
        available = max_tokens - _estimated_input_tokens(payload) - 32
        payload["synthesisIndex"] = self._synthesis_index(max_tokens=available)
        if _estimated_input_tokens(payload) > max_tokens:
            raise ValueError("Writer request exceeds input token budget")
        return payload

    def _compact_payload(self):
        return self._project_payload(self._payload())

    def _write(self, action, prompt, schema, payload, seconds):
        overhead = (
            _estimated_input_tokens({"prompt": prompt, "schema": schema.model_json_schema()}) + 2048
        )
        if _estimated_input_tokens(payload) + overhead > WRITER_INPUT_TOKEN_BUDGET:
            payload = self._project_payload(payload, WRITER_INPUT_TOKEN_BUDGET - overhead)
        config = getattr(self._writer, "config", None)
        limits = {
            name: WRITER_OUTPUT_TOKEN_BUDGET
            for name in ("max_tokens", "fallback_max_tokens")
            if (getattr(config, name, None) or 0) > WRITER_OUTPUT_TOKEN_BUDGET
        }
        if limits and callable(getattr(self._writer, "with_config", None)):
            self._writer = self._writer.with_config(replace(config, **limits))
        record = self._record(action)
        record.update(
            writerModel=self._model_name(self._writer),
            compactMode="outputBudgetHint" in payload,
        )
        parsed, actual_model = complete_v2(
            self._writer, "research", prompt, payload, schema, self._stage_budget(action, seconds)
        )
        if actual_model:
            self.receipt["writerModel"] = actual_model
            record["model"] = actual_model
            record["writerModel"] = actual_model
        record.update(getattr(parsed, "_fallback_metadata", {}))
        record["status"] = "complete"
        return parsed

    def _assemble(self, draft):
        return assemble_report_v2(
            self.query,
            draft,
            audience=self.audience,
            **{
                **self.inputs,
                **(
                    {"merged_items": self.merged_items}
                    if self.merged_items or "merged_items" in self.inputs
                    else {}
                ),
                **{
                    name: getattr(self, name)
                    for name in (
                        "secondary_papers",
                        "secondary_prs",
                        "excluded_papers",
                        "excluded_prs",
                        "verification_issues",
                    )
                },
            },
        )

    def _adopt(self, draft):
        report = self._assemble(draft)
        self._draft, self.v2_report = draft, report
        self._review = None
        self._validation_issues = validate_v2_synthesis(
            report, self.raw_sources_by_id, index_cache=self._index_cache
        )
        self.status = self.receipt["status"] = "needs_review"
        self.receipt["deliveryGate"] = report.delivery_gate.model_dump(by_alias=True)
        self.receipt["validationIssues"] = list(self._validation_issues)
        return report

    def _draft_research(self):
        if not self.paper_cards and not self.pr_cards:
            self.status = "insufficient_evidence"
            return "finish_research"
        if self._writer is None:
            self.status = "unavailable"
            return "finish_research"
        self.progress_reporter.stage("synthesizing")
        payload = self._payload()
        self.receipt["readSourceIds"] = sorted(
            [card.paper_id for card in self.paper_cards] + [card.pr_id for card in self.pr_cards]
        )
        self.receipt["reads"] = [
            {
                "sourceId": source_id,
                "characters": len(text),
                "sha256": sha256(text.encode()).hexdigest(),
            }
            for source_id in self.receipt["readSourceIds"]
            for text in [
                self.raw_sources_by_id.get(source_id)
                or json.dumps(
                    next(
                        card.model_dump(by_alias=True)
                        for card in [*self.paper_cards, *self.pr_cards]
                        if getattr(card, "paper_id", getattr(card, "pr_id", None)) == source_id
                    ),
                    ensure_ascii=False,
                )
            ]
        ]
        draft = self._write(
            "draft_research",
            V2_WRITER_PROMPT,
            V2SynthesisDraft,
            payload,
            self._stage_seconds("draft_research"),
        )
        self._adopt(draft)
        if self._validation_issues:
            return "route_research"
        if (
            self.polish_mode == "auto"
            and not self.v2_report.delivery_gate.passed
            and set(self.v2_report.delivery_gate.failures) - {"exhaustive_coverage_complete"}
        ):
            return "route_research"
        return (
            "polish_research"
            if self.enable_polish and self.polish_mode == "always" and self.deadline.remaining >= 30
            else "review_research"
        )

    def _polish_research(self):
        patch = self._write(
            "polish_research",
            V2_POLISH_PROMPT,
            V2EditorialPolish,
            {**self._payload(), "previousDraft": self._draft.model_dump(by_alias=True)},
            self._stage_seconds("polish_research"),
        )
        draft = merge_editorial_patch(self._draft, patch)
        report = self._assemble(draft)
        issues = validate_v2_synthesis(
            report, self.raw_sources_by_id, index_cache=self._index_cache
        )
        previous_failures = set(self.v2_report.delivery_gate.failures)
        if issues or set(report.delivery_gate.failures) - previous_failures:
            self._records["polish_research"].update(
                status="discarded",
                validationIssues=issues,
                deliveryGate=report.delivery_gate.model_dump(by_alias=True),
            )
        else:
            self._draft, self.v2_report = draft, report
            self._validation_issues = []
            self.receipt["deliveryGate"] = report.delivery_gate.model_dump(by_alias=True)
        return "review_research"

    def _review_research(self):
        if self.v2_report is None:
            raise CitationError("No structured V2 draft is available for review")
        self.progress_reporter.stage("reviewing")
        review_action = (
            "review_revised_research"
            if self._revised
            else "review_polished_research"
            if "review_research" in self._records and "polish_research" in self._records
            else "review_research"
        )
        record = self._record(review_action)
        self.v2_report.delivery_gate = evaluate_delivery_gate(self.v2_report)
        self._review = review_v2_synthesis(
            self.query,
            self.v2_report,
            query_plan=self.query_plan,
            raw_sources_by_id=self.raw_sources_by_id,
            model=self._reviewer,
            deadline=_ReviewDeadline(self),
            index_cache=self._index_cache,
            fast_path=(
                self.audience == "agent"
                and self.polish_mode == "auto"
                and not self._revised
                and not self._validation_issues
                and self.v2_report.delivery_gate.passed
            ),
        )
        record.update(status="complete", review=deepcopy(self._review))
        self.receipt["review"] = deepcopy(self._review)
        self.receipt["deliveryGate"] = self.v2_report.delivery_gate.model_dump(by_alias=True)
        if self._review.get("reviewModel"):
            self.receipt["reviewModel"] = self._review["reviewModel"]
        return "route_research"

    def _route_research(self):
        if (
            not self._fatal
            and self._last_schema_error
            and self._schema_repairs < MAX_SCHEMA_REPAIRS
            and self._writer is not None
            and self.deadline.remaining >= 20
        ):
            self._schema_repair_pending = True
            self._last_schema_error = False
            self._budgets.pop("revise_research", None)
            self._records.pop("revise_research", None)
            return "revise_research"
        if self._draft is None and self._schema_repairs >= MAX_SCHEMA_REPAIRS:
            self.status = "unavailable"
            self.receipt.setdefault("stopReason", "schema_repair_limit")
            return "finish_research"
        approved = bool(
            self.v2_report is not None
            and self._review
            and self._review["approved"]
            and self.v2_report.delivery_gate.passed
            and not self._validation_issues
        )
        if approved and not self._fatal:
            if self.enable_polish and "polish_research" not in self._records:
                self._record("polish_research").update(
                    status="skipped",
                    reason="step_a_approved_and_gate_passed"
                    if not self._revised
                    else "revision_approved_and_gate_passed",
                )
            self.status = "approved"
            return "finish_research"
        # An editorial-only rejection can use the real SAGE polish node after
        # review. Factual, numeric and delivery defects still take revision.
        review_issues = (self._review or {}).get("issues", [])
        if (
            self.enable_polish
            and self.polish_mode == "auto"
            and self.audience != "agent"
            and "polish_research" not in self._records
            and not self._fatal
            and not self._validation_issues
            and self.v2_report is not None
            and self.v2_report.delivery_gate.passed
            and review_issues
            and all(issue.get("kind") == "prose_quality" for issue in review_issues)
            and self.deadline.remaining >= 30
        ):
            self._budgets.pop("review_research", None)
            return "polish_research"
        if (
            not self._fatal
            and not self._revised
            and self._writer is not None
            and self.deadline.remaining >= 20
        ):
            self._budgets.pop("revise_research", None)
            self._records.pop("revise_research", None)
            return "revise_research"
        self.status = "needs_review" if self.v2_report is not None else "unavailable"
        self.receipt.setdefault("stopReason", "revision_limit" if self._revised else "deadline")
        return "finish_research"

    def _revise_research(self):
        if self._schema_repair_pending:
            self._schema_repair_pending = False
            self._schema_repairs += 1
            self._record("revise_research")["schemaCorrection"] = True
            self._budgets.pop("review_research", None)
        schema_correction = self._records.get("revise_research", {}).get("schemaCorrection", False)
        if not schema_correction and not self._revised:
            self._revised = True
            if self._last_truncated:
                config = getattr(self._writer, "config", None)
                fallback_config = getattr(self._writer, "fallback_config", None)
                if not callable(fallback_config):
                    fallback_config = getattr(config, "fallback_config", None)
                if callable(fallback_config) and callable(
                    getattr(self._writer, "with_config", None)
                ):
                    fallback = fallback_config()
                    if fallback is not None:
                        previous_model = self._model_name(self._writer)
                        fallback = replace(fallback, max_tokens=WRITER_OUTPUT_TOKEN_BUDGET)
                        self._writer = self._writer.with_config(fallback)
                        self._record("revise_research").update(
                            fallbackUsed=True,
                            fallbackFrom=previous_model,
                            fallbackReason="output_truncated",
                        )
            # The second independent review gets a new budget; retries of either
            # review keep that review's original budget through _ReviewDeadline.
            self._budgets.pop("review_research", None)
        checks = (
            [
                check.model_dump(by_alias=True)
                for check in self.v2_report.delivery_gate.checks
                if not check.passed
            ]
            if self.v2_report is not None
            else []
        )
        has_draft = self._draft is not None
        written = self._write(
            "revise_research",
            V2_REVISION_PROMPT if has_draft else V2_WRITER_PROMPT,
            V2EditorialPolish if has_draft else V2SynthesisDraft,
            {
                **(
                    self._compact_payload()
                    if self._last_truncated or len(self.paper_cards) + len(self.pr_cards) > 80
                    else self._payload()
                ),
                "previousDraft": self._draft.model_dump(by_alias=True) if self._draft else None,
                "failedDeliveryGateChecks": checks,
                "reviewIssues": (self._review or {}).get("issues", []),
                "validationIssues": self._validation_issues,
                "schemaCorrection": schema_correction,
                "diagnostics": [
                    record.get("diagnostic")
                    for record in self.receipt["stages"]
                    if record.get("diagnostic")
                ],
            },
            self._stage_seconds("revise_research"),
        )
        draft = merge_editorial_patch(self._draft, written) if has_draft else written
        self._adopt(draft)
        return "review_research"

    def _rate_limited(self, error, action):
        delay = (
            error.retry_after
            if type(error.retry_after) is int and error.retry_after >= 0
            else min(45, 2 * 2**self._rate_limit_retries)
        )
        record = {
            "action": action,
            "retryAfterSeconds": delay,
            "retry": self._rate_limit_retries + 1,
            "status": "waiting",
        }
        self.receipt.setdefault("modelRateLimits", []).append(record)
        budget = self._budgets.get(action)
        reason = (
            "rate_limit_exhausted"
            if self._rate_limit_retries >= MAX_RATE_LIMIT_RETRIES
            else "rate_limit_deadline"
            if delay + 1 >= self.deadline.remaining
            else "rate_limit_budget"
            if budget is None or delay + 1 >= budget.remaining_seconds
            else None
        )
        if reason:
            record["status"] = reason
            self.receipt["stopReason"] = reason
            if action == "polish_research" and self.v2_report is not None:
                return "review_research"
            self._fatal = True
            return "route_research"
        self._rate_limit_retries += 1
        self._retry_action, self._rate_limit_record = action, record
        self._wait_until = monotonic() + delay
        self.receipt.update(
            waitReason="model_rate_limited",
            waitRemainingSeconds=float(delay),
            rateLimitRetries=self._rate_limit_retries,
        )
        return "wait_model"

    def _wait_model(self):
        budget = self._budgets[self._retry_action]
        budget.check()
        remaining = max(0.0, self._wait_until - monotonic())
        if remaining:
            if self.cancel_event is not None:
                if self.cancel_event.wait(min(5.0, remaining)):
                    raise ResearchCancelled("Research cancelled")
            else:
                sleep(min(5.0, remaining))
        self.deadline.check()
        budget.check()
        remaining = max(0.0, self._wait_until - monotonic())
        self.receipt["waitRemainingSeconds"] = round(remaining, 3)
        if remaining:
            return "wait_model"
        action, self._retry_action = self._retry_action, None
        self._rate_limit_record["status"] = "retrying"
        self.receipt.pop("waitReason", None)
        return action

    def abort(self, reason):
        self._fatal = True
        self.status = "needs_review" if self.v2_report is not None else "unavailable"
        trace = getattr(self.model, "trace", None)
        self.receipt["stopReason"] = trace.clean(str(reason)[:120]) if trace else str(reason)[:120]
        if reason in {"cancelled", "hard_time_limit"} or (
            reason == "deadline" and self.retrieval_coverage_summary.checking_mode == "tiered_full"
        ):
            self.retrieval_coverage_summary.verification_complete = False
            self.retrieval_coverage_summary.stop_reason = reason
            if self.v2_report is not None:
                self.v2_report.appendices.retrieval_coverage_summary.verification_complete = False
                self.v2_report.appendices.retrieval_coverage_summary.stop_reason = reason
        if self._rate_limit_record is not None:
            self._rate_limit_record["status"] = "aborted"
        self.next_action = "finish_research"
        return self.next_action

    def _fail(self, error, action):
        diagnostic = failure_diagnostic(error, action)
        self._last_schema_error = (
            action in {"draft_research", "revise_research"}
            and diagnostic.get("code") == "model_schema_error"
        )
        if (
            type(error).__name__ == "_OutputTruncated"
            or diagnostic.get("code") == "model_output_truncated"
        ):
            self._last_truncated = True
        self._record(action).update(status="failed", diagnostic=diagnostic)
        if isinstance(error, CitationError):
            self._validation_issues.append(str(error))
        if action != "polish_research":
            self._review = None
        if isinstance(error, ResearchDeadline):
            self._fatal = True
            limits = [
                value
                for value in (
                    getattr(self.deadline, "seconds", None),
                    getattr(self.deadline, "hard_limit_seconds", None),
                )
                if isinstance(value, (int, float))
            ]
            self.abort(
                "hard_time_limit"
                if self.retrieval_coverage_summary.checking_mode == "tiered_full"
                and limits
                and min(limits) >= MIN_DYNAMIC_SECONDS
                else "deadline"
            )
        elif isinstance(error, BudgetExceeded) and self.deadline.remaining < 20:
            self._fatal = True
            self.receipt["stopReason"] = "budget_exceeded"
        if action == "wait_model" and self._rate_limit_record is not None:
            self._rate_limit_record["status"] = "expired"
            self._retry_action = None

    def _finish_research(self):
        if self.done:
            return "finish_research"
        if self.v2_report is None and (
            self.paper_cards
            or self.pr_cards
            or self.secondary_papers
            or self.secondary_prs
            or self.excluded_papers
            or self.excluded_prs
            or self.verification_issues
            or self.merged_items
        ):
            # Preserve collected evidence on an interrupted run without fabricating synthesis.
            if self.receipt.get("stopReason") in {"cancelled", "hard_time_limit"} or (
                self.receipt.get("stopReason") == "deadline"
                and self.retrieval_coverage_summary.checking_mode == "tiered_full"
            ):
                self.v2_report = self._assemble(
                    {
                        "executiveSummary": {"directAnswer": "", "keyTakeaways": []},
                        "backgroundAndTaxonomy": {"problemFraming": "", "taxonomyOverview": []},
                        "routeChapters": [],
                        "engineeringRoadmap": {},
                    }
                )
        if self.v2_report is not None:
            self.v2_report.delivery_gate = evaluate_delivery_gate(self.v2_report)
            self._validation_issues = validate_v2_synthesis(
                self.v2_report, self.raw_sources_by_id, index_cache=self._index_cache
            )
            approved = bool(
                not self._fatal
                and self._review
                and self._review["approved"]
                and self.v2_report.delivery_gate.passed
                and not self._validation_issues
            )
            self.status = "approved" if approved else "needs_review"
            self.receipt["deliveryGate"] = self.v2_report.delivery_gate.model_dump(by_alias=True)
            self.receipt["review"] = deepcopy(self._review or {"approved": False, "issues": []})
            self.receipt["validationIssues"] = list(self._validation_issues)
            self.result = apply_v2_to_legacy_report({}, self.v2_report)
            self.result["reportV2"] = serialize_report_v2(self.v2_report)
            self.result["synthesisStatus"] = "generated" if approved else "needs_review"
            references = {
                source_id: {
                    "id": source_id,
                    "title": card.title,
                    "url": card.url,
                    "evidenceLevel": getattr(
                        card, "read_depth", getattr(card, "evidence_level", "unread")
                    ),
                }
                for card in [
                    *self.v2_report.paper_cards,
                    *self.v2_report.pr_cards,
                    *self.v2_report.appendices.unread_paper_index,
                    *self.v2_report.appendices.secondary_papers,
                    *self.v2_report.appendices.secondary_prs,
                    *self.v2_report.appendices.excluded_papers,
                    *self.v2_report.appendices.excluded_prs,
                ]
                for source_id in [
                    getattr(
                        card, "paper_id", getattr(card, "pr_id", getattr(card, "source_id", None))
                    )
                ]
            }
            for item in self.v2_report.appendices.merged_items:
                references[item.source_id] = {
                    "id": item.source_id,
                    "title": item.title,
                    "url": item.url,
                    "evidenceLevel": "merged_companion",
                }
            for ref in self.v2_report.appendices.evidence_catalog:
                references.setdefault(
                    ref.ref_id,
                    {
                        "id": ref.ref_id,
                        "sourceId": ref.source_id,
                        "title": ref.section,
                        "url": ref.source_url or references.get(ref.source_id, {}).get("url"),
                        "evidenceLevel": "evidence_excerpt",
                    },
                )
            for issue in self.v2_report.appendices.verification_issues:
                binding = references.setdefault(
                    issue.source_id,
                    {
                        "id": issue.source_id,
                        "title": issue.source_id,
                        "url": None,
                        "evidenceLevel": "verification_issue",
                    },
                )
                binding["verificationIssue"] = issue.model_dump(by_alias=True)
            self.result["references"] = list(references.values())
        else:
            if self.status != "insufficient_evidence":
                self.status = "unavailable"
            statistics = _delivery_gate_statistics(
                self.paper_cards,
                self.pr_cards,
                self.retrieval_coverage_summary,
                merged_items=self.merged_items,
            )
            self.receipt["deliveryGate"] = missing_v2_delivery_gate(
                shell_pr_ratio=statistics["shell_pr_ratio"],
                fulltext_paper_count=statistics["fulltext_paper_count"],
            ).model_dump(by_alias=True)
        self.receipt["status"] = self.status
        if self.result:
            self.result["researchSynthesis"] = deepcopy(self.receipt)
        self.done = True
        return "finish_research"
