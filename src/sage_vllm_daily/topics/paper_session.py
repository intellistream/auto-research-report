"""Bounded V2.5 literature work, exposed as fifteen native SAGE actions."""

import math
import re
import unicodedata

import httpx

from sage_vllm_daily.agents.harness import HarnessCancelled, HarnessError

from .paper_fulltext import fetch_full_texts_parallel
from .paper_reading import (
    _audit_card_arithmetic,
    _bounded_completed,
    _check_work,
    _fallback_light_summary,
    _paper_reading_diagnostic,
    _progress,
    _supported_kwargs,
    _work_stop_reason,
    build_secondary_paper_from_triage,
    build_unread_paper_index,
    paper_card_to_legacy_reading_card,
    read_paper_card_v2,
    read_paper_cards_parallel,
    strip_prose_artifacts,
    validate_card_prose,
    verify_secondary_papers_parallel,
)
from .paper_search import (
    _DecisionV2,
    _dedupe_papers,
    _v2_specs,
    enrich_paper_venue_from_fulltext,
    enrich_papers_with_arxiv_atom_venues,
    enrich_papers_with_crossref_venue,
    enrich_papers_with_venue_metadata,
    get_plan_fallback_reason,
    plan_research_query,
    prefilter_paper_candidates,
    search_accepted_venue_papers,
    search_classic_papers,
    search_openalex_recent_papers,
    search_papers,
    search_recent_papers_v2,
    triage_papers_v2,
)
from .report_schema import (
    MAX_ENGINEERING_APPLICABILITY_CHARS,
    ExcludedEvidenceItem,
    MergedCompanionItem,
    PaperReadingCard,
    QueryPlan,
    RetrievalCoverageSummary,
    SecondaryPaperItem,
    UnreadPaperIndexItem,
    VerificationIssueItem,
    audit_paper_design_abstraction,
)
from .verification import Deadline, ResearchDeadline, failure_diagnostic

_GENERIC_SYSTEM_WORDS = frozenset(
    "serve serving infer inference attention cache prefill decode batch graph model system engine "
    "runtime framework parallel schedule scheduling memory context token layer stage phase cloud "
    "scale bench eval hybrid hetero dynamic elastic async multi chunk split flash fast smart super "
    "hyper ultra micro macro cross efficient large language disaggregated disaggregation "
    "high low performance learning deep neural network networks architecture hardware scalable "
    "aware accelerated acceleration distributed execution replay replaying optimization optimized "
    "llm llms gpu gpus npu npus cpu cpus dram hbm fp16 bf16 int8 int4 moe slo ttft tpot itl cuda "
    "rocm cann mla gqa ffn rag rlhf pim cxl rdma tcp api".split()
)


def _paper_author_surnames(paper):
    surnames = []
    for author in paper.get("authors") or []:
        name = author.get("name", "") if isinstance(author, dict) else str(author)
        parts = name.strip().split()
        surname = name.split(",", 1)[0] if "," in name else parts[-1] if parts else ""
        surname = "".join(
            char for char in unicodedata.normalize("NFKD", surname).casefold() if char.isalnum()
        )
        surnames.append(surname if surname != "author" else "")
    return {surname for surname in surnames if surname}, surnames[0] if surnames else ""


def _paper_system_stems(paper):
    """Find named systems without treating shared domain vocabulary as a family."""
    title = str(paper.get("title") or "")
    token_pattern = r"[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)*"
    names = set()
    prefix, separator, _ = title.partition(":")
    if separator and re.fullmatch(rf"{token_pattern}(?:\s+{token_pattern})?", prefix.strip()):
        names.add(re.sub(r"\s+", "-", prefix.strip()))
    names.update(
        match.group(1)
        for match in re.finditer(rf"\b(?:with|in|via|using)\s+({token_pattern})", title, re.I)
        if match.group(1)[0].isupper()
    )
    for token in re.findall(token_pattern, title):
        if (
            (token.isupper() and len(token) >= 4)
            or re.search(r"[a-z][A-Z]", token)
            or (re.search(r"[-_]", token) and token[0].isupper())
        ):
            names.add(token)
    stems = set()
    for name in names:
        full = re.sub(r"(?:[-_]v?\d+)+$", "", name.casefold())
        parts = re.split(r"[-_]", full)
        if not any(part not in _GENERIC_SYSTEM_WORDS for part in parts):
            continue
        stems.add(full)
        stems.update(part for part in parts if len(part) >= 5 and part not in _GENERIC_SYSTEM_WORDS)
    return stems


def _same_paper_family(a, b):
    def normalized_title(paper):
        return "".join(char for char in str(paper.get("title") or "").casefold() if char.isalnum())

    title = normalized_title(a)
    if title and title == normalized_title(b):
        return True
    surnames_a, first_a = _paper_author_surnames(a)
    surnames_b, first_b = _paper_author_surnames(b)
    author_overlap = len(surnames_a & surnames_b) >= 2 or bool(first_a and first_a == first_b)
    return bool(
        (author_overlap or not surnames_a or not surnames_b)
        and _paper_system_stems(a) & _paper_system_stems(b)
    )


def _canonical_work_groups(papers):
    """Join exact DOI/arXiv/title identities, including transitive duplicate records."""
    parents, keys = list(range(len(papers))), {}

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    for index, paper in enumerate(papers):
        doi = re.sub(
            r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)",
            "",
            str(paper.get("doi") or paper.get("DOI") or "").strip().casefold(),
        )
        arxiv = re.sub(
            r"^(?:https?://(?:export\.)?arxiv\.org/(?:abs|pdf)/|arxiv:)",
            "",
            str(paper.get("arxivId") or "").strip().casefold(),
        )
        arxiv = re.sub(r"v\d+(?:\.pdf)?$", "", arxiv)
        title = "".join(
            c
            for c in unicodedata.normalize("NFKC", str(paper.get("title") or "")).casefold()
            if c.isalnum()
        )
        for key in (("doi", doi), ("arxiv", arxiv), ("title", title)):
            if not key[1]:
                continue
            if key in keys:
                parents[root(index)] = root(keys[key])
            keys[key] = index
    groups = {}
    for index, paper in enumerate(papers):
        groups.setdefault(root(index), []).append(paper)
    return list(groups.values())


PAPER_ACTIONS = frozenset(
    {
        "plan_paper_search",
        "search_recent_papers",
        "search_accepted_venue_papers",
        "search_background_papers",
        "triage_papers",
        "assess_paper_coverage",
        "plan_paper_supplement",
        "fetch_paper_supplement",
        "select_paper_full_texts",
        "fetch_paper_full_text",
        "assemble_paper_card",
        "review_paper_card",
        "route_paper_card",
        "revise_paper_card",
        "finish_papers",
    }
)
TARGET_FULL_TEXTS = 6
MAX_FULL_TEXTS = 8
MAX_PAPER_SUPPLEMENTS = 1
PAPER_SECONDS = 360
_NON_CS_JOURNAL = re.compile(
    r"chem|biolog|medic|clinic|mater|pharm|agric|geolog|ecolog|botan|zoolog|"
    r"nursing|dentist|surgery|oncolog|cardiol|neurosci",
    re.I,
)


def _compact_chinese_prose(text: str, limit: int) -> str:
    """Keep a complete sentence/clause when possible, reserving its final stop."""
    text = text.strip()
    if len(text) <= limit:
        return text
    prefix = text[: limit - 1]
    pairs = {"（": "）", "(": ")", "【": "】", "[": "]"}
    stack, boundaries = [], []
    for index, char in enumerate(prefix):
        if char in pairs:
            stack.append((index, pairs[char]))
        elif stack and char == stack[-1][1]:
            stack.pop()
        elif char in "。；，" and not stack:
            boundaries.append(index)
    if boundaries:
        prefix = prefix[: boundaries[-1]]
    elif stack:
        before = prefix[: stack[0][0]].rstrip()
        if any(char.isalnum() for char in before):
            prefix = before
        else:
            # An oversized outer parenthetical still contains useful prose.
            unclosed = {index for index, _ in stack}
            prefix = "".join(char for index, char in enumerate(prefix) if index not in unclosed)
    return prefix.rstrip(" 。；，,;:：") + "。"


class PaperSession:
    """Each action returns a transition; SAGE owns the next action invocation."""

    enabled = True

    def __init__(
        self, workflow, deadline, *, uncapped: bool | None = None, max_full_texts: int | None = None
    ):
        self.workflow = workflow
        self._uncapped = (
            bool(uncapped)
            if uncapped is not None
            else (max_full_texts is None and getattr(workflow, "uncapped_mode", True))
        )
        self._cap = max_full_texts or MAX_FULL_TEXTS
        self.deadline = (
            deadline
            if self._uncapped
            else Deadline(max(0.001, min(PAPER_SECONDS, deadline.remaining)))
        )
        self.deadline.expires = min(self.deadline.expires, deadline.expires)
        self.cancel_event = getattr(workflow, "cancel_event", None)
        self.on_progress = getattr(workflow, "on_progress", None)
        self.secondary_papers: list[SecondaryPaperItem] = []
        self.excluded_papers: list[ExcludedEvidenceItem] = []
        self.verification_issues: list[VerificationIssueItem] = []
        self.stop_reason: str | None = None
        self.next_action = "plan_paper_search"
        prior_plan = getattr(workflow, "query_plan", None)
        self.query_plan: QueryPlan | None = (
            QueryPlan.model_validate(prior_plan) if prior_plan is not None else None
        )
        self.paper_cards: list[PaperReadingCard] = []
        self.unread_paper_index: list[UnreadPaperIndexItem] = []
        self.retrieval_coverage: RetrievalCoverageSummary = RetrievalCoverageSummary()
        self.papers = []
        self.coverage = {
            "status": "unavailable",
            "queries": [],
            "supplementRounds": [],
            "decisions": [],
            "diagnostics": [],
            "maxFullTexts": None if self._uncapped else self._cap,
            "recentWindow": {"start": workflow.start.isoformat(), "end": workflow.end.isoformat()},
        }
        self.review_receipt = {
            "status": "unavailable",
            "checks": [],
            "readChunks": [],
            "jsonValidCount": 0,
            "cardsAcceptedCount": 0,
        }
        self.coverage["readingStats"] = {"jsonValidCount": 0, "cardsAcceptedCount": 0}
        self.plan = {}
        self._queues = {"recent": [], "background": []}
        self._selected, self._reserve, self._read_targets = [], [], []
        self._secondary_targets = []
        self._merged_targets: list[dict] = []
        self.merged_papers: list[MergedCompanionItem] = []
        self._prefiltered_ids: set[str] = set()
        self._selection_done = False
        self._venue_enriched_ids = set()
        self._triaged_ids = set()
        self._classic_ids, self._recent_ids = set(), set()
        self._fetched = {"classic": [], "recent": []}
        self._supplements = []
        self._supplement_mode = "coverage"
        self._failed_cards = {}
        self._failed_drafts = {}
        self._reading_failures = {}
        self._retained_soft_ids = set()
        self._revisions = 0
        self._aborted = False
        self.current = None  # Legacy observers may inspect the active paper.
        self._sync()

    @property
    def unread_papers(self):
        return self.unread_paper_index

    @property
    def retrieval_coverage_summary(self):
        return self.retrieval_coverage

    @property
    def _routing(self):
        return getattr(self.workflow, "model_routing", None)

    def _notify(self, status):
        notify = getattr(self.workflow, "_notify", None)
        if notify:
            notify(status)

    def _emit(self, event=None, **counts):
        event = {**(event or {}), **counts}
        emit = getattr(self.workflow, "_emit_progress", None)
        if emit:
            emit(**event)
        else:
            _progress(self.on_progress, **event)

    def _options(self, function, **kwargs):
        return _supported_kwargs(
            function, cancel_event=self.cancel_event, on_progress=self._emit, **kwargs
        )

    def _issue(self, paper, stage, reason):
        if not any(
            item.source_id == paper["id"] and item.stage == stage
            for item in self.verification_issues
        ):
            self.verification_issues.append(
                VerificationIssueItem(
                    source_id=paper["id"],
                    source_type="paper",
                    stage=stage,
                    reason=reason,
                    retryable=True,
                )
            )

    def _sync(self):
        self._sync_coverage()
        # Other lanes may update these counters between actions. Never reset them.
        data = self.retrieval_coverage.model_dump()
        for attr in ("retrieval_coverage_summary", "retrieval_coverage"):
            existing = getattr(self.workflow, attr, None)
            if existing is None:
                continue
            try:
                previous = RetrievalCoverageSummary.model_validate(existing)
            except ValueError:
                continue
            for field in (
                "vllm_historical_fetched",
                "vllm_recent_fetched",
                "ascend_fetched",
                "daily_corpus_hits",
            ):
                data[field] = max(data[field], getattr(previous, field))
            data["notes"] = list(dict.fromkeys([*data["notes"], *previous.notes]))
            for field in RetrievalCoverageSummary.model_fields:
                if field.startswith(
                    ("pr_", "core_prs_", "secondary_prs_", "excluded_prs_")
                ) or field in {"direct_pr_total", "dropped_shell_pr_count", "merged_prs_count"}:
                    data[field] = getattr(previous, field)
            if previous.pr_candidates_total is not None and previous.verification_complete is False:
                data["verification_complete"] = False
        data["notes"] = list(
            dict.fromkeys(filter(None, (strip_prose_artifacts(n) for n in data["notes"])))
        )
        self.retrieval_coverage = RetrievalCoverageSummary.model_validate(data)
        for name, value in (
            ("query_plan", self.query_plan),
            ("paper_cards", self.paper_cards),
            ("unread_paper_index", self.unread_paper_index),
            ("unread_papers", self.unread_paper_index),
            ("retrieval_coverage_summary", self.retrieval_coverage),
            ("retrieval_coverage", self.retrieval_coverage),
            ("secondary_papers", self.secondary_papers),
            ("excluded_papers", self.excluded_papers),
        ):
            setattr(self.workflow, name, value)
        other_issues = [
            item
            for item in getattr(self.workflow, "verification_issues", [])
            if item.source_type != "paper"
        ]
        self.workflow.verification_issues = [*other_issues, *self.verification_issues]
        self.workflow.merged_items = [
            item
            for item in getattr(self.workflow, "merged_items", [])
            if item.source_type != "paper"
        ] + self.merged_papers
        if self.stop_reason:
            self.workflow.stop_reason = self.stop_reason

    def _sync_coverage(self):
        excluded_ids = {
            paper["id"]
            for paper in self.papers
            if paper.get("triage", {}).get("relevance") == "excluded"
        }
        excluded_ids.update(item.source_id for item in self.excluded_papers)
        accepted = [
            paper
            for paper in _dedupe_papers(self.papers)
            if paper.get("publicationStatus") == "accepted"
            and paper.get("venueTier") in {"ccf_a", "top_venue", "peer_reviewed"}
            and paper["id"] not in excluded_ids
            and not (
                paper.get("venueTier") == "peer_reviewed"
                and _NON_CS_JOURNAL.search(
                    paper.get("venueName") or paper.get("venue") or paper.get("venueOrYear") or ""
                )
            )
        ]
        self.retrieval_coverage.accepted_venue_papers = len(accepted)
        self.retrieval_coverage.ccf_a_papers_read = len(
            {
                card.paper_id
                for card in self.paper_cards
                if card.venue_tier == "ccf_a"
                and card.paper_id not in excluded_ids
                and card.publication_status == "accepted"
                and card.read_depth == "fulltext"
                and self._card_accepted(card)
            }
        )
        self.coverage["acceptedVenue"] = {
            "fetched": len(accepted),
            "ccfA": sum(p.get("venueTier") == "ccf_a" for p in accepted),
            "topVenue": sum(p.get("venueTier") == "top_venue" for p in accepted),
            "peerReviewed": sum(p.get("venueTier") == "peer_reviewed" for p in accepted),
            "ccfAPapersRead": self.retrieval_coverage.ccf_a_papers_read,
        }

    def abort(self, reason):
        self.stop_reason = (
            "hard_time_limit"
            if reason == "deadline"
            and self._uncapped
            and _work_stop_reason(self.deadline, self.cancel_event) == "hard_time_limit"
            else str(reason)
        )
        if (self.cancel_event is not None and self.cancel_event.is_set()) or getattr(
            self.deadline, "is_cancelled", False
        ):
            self.stop_reason = "cancelled"
        self.coverage["stopReason"] = self.stop_reason
        self._aborted = True
        self.next_action = "finish_papers"
        return self.next_action

    def step(self, action):
        if action not in PAPER_ACTIONS or action != self.next_action:
            raise ValueError("Paper action must match the pending SAGE action")
        try:
            if action not in {"finish_papers", "route_paper_card"}:
                _check_work(self.deadline, self.cancel_event)
            self._emit(stage=action)
            following = getattr(self, "_" + action)()
        except HarnessCancelled:
            following = self.abort("cancelled")
        except (HarnessError, ResearchDeadline, ValueError, httpx.HTTPError) as error:
            self.coverage["diagnostics"].append(failure_diagnostic(error, action))
            following = self.abort(
                "deadline" if isinstance(error, ResearchDeadline) else "paper_stage_unavailable"
            )
        self.next_action = following
        self._sync()
        return following

    def _plan_paper_search(self):
        self._notify("searching")
        previous = getattr(self.workflow, "query_plan", None)
        if self.query_plan is None and previous is not None:
            self.query_plan = QueryPlan.model_validate(previous)
        diagnostics = {}
        if self.query_plan is None:
            self.query_plan = plan_research_query(
                self.workflow.query,
                self.workflow.model,
                self.deadline,
                routing=self._routing,
                diagnostics=diagnostics,
            )
        reason = diagnostics.get("plannerFallbackReason", get_plan_fallback_reason(self.query_plan))
        self.coverage["plannerFallbackReason"] = reason
        if reason is not None:
            self.retrieval_coverage.notes.append(f"研究检索规划使用本地补填：{reason}")
        self.workflow.query_plan = self.query_plan
        self.plan = self.query_plan.model_dump(mode="json", by_alias=True)
        self._queues = {
            "recent": list(self.query_plan.academic_recent_queries),
            "background": list(self.query_plan.academic_classic_queries),
        }
        return "search_recent_papers"

    def _record_search(self, papers, receipts, period):
        self.coverage["queries"].extend(receipts)
        channel = "recent" if period == "recent" else "classic"
        self._fetched[channel] = _dedupe_papers([*self._fetched[channel], *papers])
        self._classic_ids = {p["id"] for p in self._fetched["classic"]}
        self._recent_ids = {p["id"] for p in self._fetched["recent"]}
        self.papers = _dedupe_papers([*self.papers, *papers])
        self.retrieval_coverage.academic_classic_fetched = len(self._classic_ids)
        self.retrieval_coverage.academic_recent_fetched = len(self._recent_ids)
        self._sync_coverage()

    def _search_recent_papers(self):
        papers, receipts = search_recent_papers_v2(
            self.workflow.client,
            self.query_plan,
            self.workflow.start,
            self.workflow.end,
            self.deadline,
            **self._options(search_recent_papers_v2, limit=None if self._uncapped else 16),
        )
        self._record_search(papers, receipts, "recent")
        return "search_accepted_venue_papers"

    def _search_accepted_venue_papers(self):
        papers, receipts = search_accepted_venue_papers(
            self.workflow.client,
            self.query_plan,
            self.workflow.start,
            self.workflow.end,
            self.deadline,
            **self._options(search_accepted_venue_papers, limit=None if self._uncapped else 20),
        )
        self._record_search(papers, receipts, "classic")
        return "search_background_papers"

    def _search_background_papers(self):
        papers, receipts = search_classic_papers(
            self.workflow.client,
            self.query_plan,
            self.workflow.start,
            self.workflow.end,
            self.deadline,
            **self._options(search_classic_papers, limit=None if self._uncapped else 24),
        )
        self._record_search(papers, receipts, "classic")
        if self._uncapped:
            return "triage_papers"
        survivors, excluded = prefilter_paper_candidates(
            self.papers, query=self.workflow.query, query_plan=self.query_plan
        )
        self.excluded_papers.extend(excluded)
        self._prefiltered_ids.update(item.source_id for item in excluded)
        self._triaged_ids.update(self._prefiltered_ids)
        candidates = sorted(
            (
                p
                for p in survivors
                if p.get("publicationStatus") != "accepted"
                and (p.get("period") in {"classic", "background"} or p.get("arxivId"))
            ),
            key=lambda p: (p.get("period") in {"classic", "background"}, self._rank(p)),
            reverse=True,
        )
        _, records = enrich_papers_with_arxiv_atom_venues(
            self.workflow.client, candidates, self.deadline
        )
        self.coverage["queries"].extend(records)
        if self.deadline.remaining > 15:
            _, records = enrich_papers_with_crossref_venue(
                self.workflow.client, candidates, self.deadline, max_lookups=6
            )
            self.coverage["queries"].extend(records)
        if self.deadline.remaining > 5:
            _, records = enrich_papers_with_venue_metadata(
                self.workflow.client, candidates, self.deadline, max_lookups=6
            )
            self.coverage["queries"].extend(records)
        self._sync_coverage()
        return "triage_papers"

    def _triage_papers(self):
        pending = [p for p in self.papers if p["id"] not in self._triaged_ids]
        pending, excluded = prefilter_paper_candidates(
            pending, query=self.workflow.query, query_plan=self.query_plan
        )
        self.excluded_papers.extend(excluded)
        self._prefiltered_ids.update(item.source_id for item in excluded)
        self._triaged_ids.update(self._prefiltered_ids)
        self.retrieval_coverage.paper_prefiltered_count = len(self._prefiltered_ids)
        decisions = triage_papers_v2(
            self.workflow.query,
            self.query_plan,
            pending,
            self.workflow.model,
            self.deadline,
            routing=self._routing,
            **self._options(triage_papers_v2),
        )
        decisions = [
            {
                **decision,
                **_DecisionV2.model_validate(
                    {k: v for k, v in decision.items() if k in _DecisionV2.model_fields}
                ).model_dump(),
            }
            for decision in decisions
        ]
        by_id = {decision["sourceId"]: decision for decision in decisions}
        for paper in pending:
            paper["triage"] = by_id.get(
                paper["id"], {"sourceId": paper["id"], "relevance": "pending"}
            )
            if paper["triage"].get("relevance") in {"direct", "related", "excluded"}:
                self._triaged_ids.add(paper["id"])
        self.coverage["decisions"].extend(decisions)
        if self._uncapped:
            self.excluded_papers = [
                item for item in self.excluded_papers if item.source_id in self._prefiltered_ids
            ] + [
                ExcludedEvidenceItem(
                    source_id=p["id"],
                    source_type="paper",
                    title=p["title"],
                    url=p.get("url"),
                    reason_code="triage_excluded",
                    reason=strip_prose_artifacts(
                        p.get("triage", {}).get("note")
                        or p.get("triage", {}).get("reason")
                        or p.get("triage", {}).get("oneLineNote")
                        or "初筛判定与研究问题不直接相关。"
                    ),
                )
                for p in self.papers
                if p.get("triage", {}).get("relevance") == "excluded"
            ]
            candidates = [p for p in self._accepted() if p["id"] not in self._venue_enriched_ids]
            for enrich, key in (
                (enrich_papers_with_arxiv_atom_venues, "max_ids"),
                (enrich_papers_with_crossref_venue, "max_lookups"),
                (enrich_papers_with_venue_metadata, "max_lookups"),
            ):
                _check_work(self.deadline, self.cancel_event)
                targets = [p for p in candidates if p.get("publicationStatus") != "accepted"]
                if targets:
                    _, records = enrich(
                        self.workflow.client,
                        targets,
                        self.deadline,
                        **self._options(enrich, **{key: None}),
                    )
                    self.coverage["queries"].extend(records)
            self._venue_enriched_ids.update(p["id"] for p in candidates)
            self._emit(
                stage="triage_papers",
                papersFetched=len(self.papers),
                papersTriaged=len(self._triaged_ids),
                papersExcluded=len(self.excluded_papers),
            )
        return "assess_paper_coverage"

    def _accepted(self, period=None):
        excluded_ids = {item.source_id for item in self.excluded_papers}
        return [
            p
            for p in self.papers
            if p.get("triage", {}).get("relevance") in {"direct", "related"}
            and p["id"] not in excluded_ids
            and (
                period is None
                or p.get("period") == period
                or period == "background"
                and p.get("period") == "classic"
            )
        ]

    def _assess_paper_coverage(self):
        recent_failed = not self._accepted("recent") and any(
            record.get("period") == "recent"
            and (record.get("returned") == 0 or record.get("status") == "unavailable")
            for record in self.coverage["queries"]
        )
        background_failed = not self._accepted("background") and any(
            record.get("period") in {"background", "classic"}
            and (record.get("returned") == 0 or record.get("status") == "unavailable")
            for record in self.coverage["queries"]
        )
        if (
            len(self._accepted()) < 3 or recent_failed or (self._uncapped and background_failed)
        ) and len(self.coverage["supplementRounds"]) < MAX_PAPER_SUPPLEMENTS:
            self._supplement_mode = "recent_recovery" if recent_failed else "coverage"
            return "plan_paper_supplement"
        return "select_paper_full_texts"

    def _plan_paper_supplement(self):
        seen = {
            repr(record.get("querySpec", {}).get("groups"))
            for record in self.coverage["queries"]
            if self._supplement_mode != "recent_recovery" or record.get("period") == "recent"
        }
        candidates = [
            *self.query_plan.academic_recent_queries,
            *(
                self.query_plan.academic_classic_queries[:2]
                if self._supplement_mode == "recent_recovery" and not self._uncapped
                else self.query_plan.academic_classic_queries
            ),
        ]
        candidates.extend(" ".join(q.split()[:2]) for q in list(candidates) if len(q.split()) > 2)
        self._supplements = []
        for spec in _v2_specs(candidates, None if self._uncapped else 20):
            if repr(spec.groups) not in seen:
                self._supplements.append(spec)
                seen.add(repr(spec.groups))
            if not self._uncapped and len(self._supplements) >= 2:
                break
        if self._supplement_mode == "recent_recovery" and not self._supplements:
            # One bounded retry is useful after a transport failure even with no new phrase.
            self._supplements = _v2_specs(candidates, None if self._uncapped else 2)
        self.coverage["supplementRounds"].append(
            {
                "round": 1,
                "queries": [],
                "mode": self._supplement_mode,
                "reason": "近期文献通道未返回可用文献，补充一次近期检索。"
                if self._supplement_mode == "recent_recovery"
                else "已接纳文献不足三篇，补充一次机制检索。",
            }
        )
        return "fetch_paper_supplement" if self._supplements else "select_paper_full_texts"

    def _fetch_paper_supplement(self):
        self._notify("supplementing_1")
        recent_hits = 0
        for index, spec in enumerate(self._supplements):
            _check_work(self.deadline, self.cancel_event)
            if self.deadline.remaining <= 10:
                break
            period = (
                "recent"
                if self._supplement_mode == "recent_recovery" or index == 0
                else "background"
            )
            papers, receipt = search_papers(
                self.workflow.client,
                spec.model_dump(),
                self.workflow.start,
                self.workflow.end,
                period,
                self.deadline,
                **self._options(
                    search_papers, limit=None if self._uncapped else 12, date_unlimited=True
                ),
            )
            self._record_search(papers, [receipt], period)
            if period == "recent":
                recent_hits += len(papers)
            self.coverage["supplementRounds"][-1]["queries"].append(receipt)
        openalex_complete = any(
            record.get("source") == "OpenAlex"
            and record.get("period") == "recent"
            and record.get("track") == "recent_fallback"
            and record.get("status") == "complete"
            for record in self.coverage["queries"]
        )
        if (
            self._supplement_mode == "recent_recovery"
            and not recent_hits
            and self.deadline.remaining > 5
            and not openalex_complete
        ):
            queries = list(
                dict.fromkeys(
                    [
                        *self.query_plan.academic_recent_queries,
                        *(
                            self.query_plan.academic_classic_queries
                            if self._uncapped
                            else self.query_plan.academic_classic_queries[:2]
                        ),
                    ]
                )
            )[: None if self._uncapped else 2]
            papers, receipts = search_openalex_recent_papers(
                self.workflow.client,
                queries,
                self.workflow.start,
                self.workflow.end,
                self.deadline,
                **self._options(
                    search_openalex_recent_papers,
                    limit=None if self._uncapped else 16,
                    date_unlimited=True,
                ),
            )
            self._record_search(papers, receipts, "recent")
            self.coverage["supplementRounds"][-1]["queries"].extend(receipts)
        self._supplements = []
        return "triage_papers"

    @staticmethod
    def _rank(paper):
        triage = paper.get("triage", {})
        count = paper.get("citationCount")
        count = max(0, count) if type(count) is int else 0
        return (
            (5 - triage.get("priority", 5)) * 2
            + (3 if triage.get("relevance") == "direct" else 0)
            + math.log1p(count)
            + {"ccf_a": 2.5, "top_venue": 1.2}.get(paper.get("venueTier"), 0)
        )

    def _select_paper_full_texts(self):
        self._selection_done = True
        if self._uncapped:
            # Only exact work identities collapse records. A shared system family
            # is a ranking hint, never a reason to discard a different study.
            ranked = sorted(
                self._accepted(),
                key=lambda p: (
                    p.get("publicationStatus") == "accepted",
                    self._rank(p),
                ),
                reverse=True,
            )
            canonical = []
            for group in _canonical_work_groups(ranked):
                chosen = group[0]
                if any(p.get("triage", {}).get("relevance") == "direct" for p in group):
                    chosen["triage"]["relevance"] = "direct"
                    chosen["triage"]["triageDecision"] = "include"
                canonical.append(chosen)
                for paper in group[1:]:
                    self.excluded_papers.append(
                        ExcludedEvidenceItem(
                            source_id=paper["id"],
                            source_type="paper",
                            title=paper["title"],
                            url=paper.get("url"),
                            reason_code="duplicate_work",
                            reason=f"同一作品的重复记录，已保留 {chosen['id']}。",
                        )
                    )
            self._selected = sorted(
                (p for p in canonical if p["triage"]["relevance"] == "direct"),
                key=lambda p: (
                    -p["triage"].get("priority", 5),
                    p.get("publicationStatus") == "accepted",
                    self._rank(p),
                ),
                reverse=True,
            )
            self._secondary_targets = [
                p
                for p in canonical
                if p["triage"]["relevance"] == "related"
                and p["triage"].get("triageDecision") != "merge"
            ]
            self._merged_targets = [
                p for p in canonical if p["triage"].get("triageDecision") == "merge"
            ]
            self._reserve = []
            estimate = min(
                120 + 35 * len(self._selected) + 5 * len(self._secondary_targets),
                getattr(self.workflow, "max_dynamic_seconds", 5400),
                5400,
                self.deadline.remaining,
            )
            self.coverage["budgetSeconds"] = max(0, estimate)
            self.coverage["selectedFullTextIds"] = [p["id"] for p in self._selected]
            self._emit(
                stage="select_paper_full_texts",
                papersCoreTotal=len(self._selected),
                papersSecondaryTotal=len(self._secondary_targets),
                budgetSeconds=estimate,
            )
            return (
                "fetch_paper_full_text"
                if self._selected
                else "assemble_paper_card"
                if self._secondary_targets
                else "finish_papers"
            )
        ranked = sorted(self._accepted(), key=self._rank, reverse=True)
        chosen, routes = [], set()
        target = min(TARGET_FULL_TEXTS, self._cap, len(ranked))

        def route(paper):
            return paper.get("triage", {}).get("routeHint") or paper.get("routeHint") or paper["id"]

        def take(candidates, *, foundational=False, prioritize_relevance=False):
            candidates = [p for p in candidates if p not in chosen]
            if not candidates or len(chosen) >= target:
                return
            # Keep a distinct family even when a protected pool only has duplicates left.
            if not any(distinct(p, chosen) for p in candidates):
                candidates = [
                    p for p in ranked if p not in chosen and distinct(p, chosen)
                ] or candidates
            paper = max(
                candidates,
                key=lambda p: (
                    distinct(p, chosen),
                    p.get("triage", {}).get("relevance") == "direct"
                    if prioritize_relevance
                    else True,
                    -p.get("triage", {}).get("priority", 5) if prioritize_relevance else 0,
                    bool(p.get("citationCount")) if foundational else True,
                    self._rank(p) + (4 if route(p) not in routes else 0),
                ),
            )
            chosen.append(paper)
            routes.add(route(paper))

        def distinct(paper, seen):
            return not any(_same_paper_family(paper, other) for other in seen)

        classics = [p for p in ranked if p.get("period") in {"classic", "background"}]
        recent = [p for p in ranked if p.get("period") == "recent"]
        ccf_a = [
            p
            for p in ranked
            if p.get("venueTier") == "ccf_a" and p.get("publicationStatus") == "accepted"
        ]
        top = [
            p
            for p in ranked
            if p.get("venueTier") == "top_venue" and p.get("publicationStatus") == "accepted"
        ]
        # Three protected foundations, followed by up to two frontier slots.
        for _ in range(min(3, target)):
            if any(p not in chosen for p in ccf_a):
                take(ccf_a, prioritize_relevance=True)
            elif any(p not in chosen for p in top):
                take(top)
            else:
                take(classics, foundational=True)
        recent_needed = max(0, 2 - sum(p in recent for p in chosen))
        for _ in range(min(recent_needed, max(0, target - len(chosen)))):
            take(recent)
        while len(chosen) < target:
            if any(p not in chosen and distinct(p, chosen) for p in ccf_a):
                take(ccf_a, prioritize_relevance=True)
            else:
                take(ranked)
        self._selected = chosen
        remaining = [p for p in ranked if p not in chosen]
        seen_papers, seen_routes = list(chosen), set(routes)

        def reserve_priority(paper):
            triage = paper.get("triage", {})
            direct = triage.get("relevance") == "direct"
            accepted = paper.get("publicationStatus") == "accepted"
            tier = paper.get("venueTier")
            if accepted and direct and tier == "ccf_a":
                band = 4
            elif accepted and direct and tier == "top_venue":
                band = 3
            elif paper.get("period") in {"classic", "background"} and (
                direct or bool(paper.get("citationCount"))
            ):
                band = 2
            elif accepted and tier in {"ccf_a", "top_venue"}:
                band = 1
            else:
                band = 0
            return (
                distinct(paper, seen_papers),
                band,
                bool(paper.get("citationCount")) if band == 2 else True,
                -triage.get("priority", 5) if band >= 3 else 0,
                self._rank(paper) + (2.5 if route(paper) not in seen_routes else 0.0),
            )

        self._reserve = []
        while remaining:
            paper = max(remaining, key=reserve_priority)
            remaining.remove(paper)
            self._reserve.append(paper)
            seen_papers.append(paper)
            seen_routes.add(route(paper))
        self.coverage["selectedFullTextIds"] = [p["id"] for p in chosen]
        return "fetch_paper_full_text" if chosen else "finish_papers"

    def _fetch_paper_full_text(self):
        self._notify("synthesizing")
        if self._uncapped:
            results = fetch_full_texts_parallel(
                self.workflow.client,
                self._selected,
                self.deadline,
                target_count=None,
                max_count=None,
                **self._options(fetch_full_texts_parallel),
            )
            self._read_targets = []
            for paper in self._selected:
                result = results.get(paper["id"], {})
                complete = (
                    result.get("status") == "available"
                    and result.get("coverage") == "complete"
                    and result.get("identityVerified")
                    and result.get("blocks")
                )
                paper["fullText"] = result
                if complete:
                    enrich_paper_venue_from_fulltext(paper)
                    self._read_targets.append(paper)
                else:
                    reason = "全文未取得完整且身份已核实的正文。"
                    self.coverage["diagnostics"].append(
                        {
                            "sourceId": paper["id"],
                            "stage": "fulltext_fetch",
                            "reason": reason,
                        }
                    )
                    if str(paper.get("summary") or paper.get("abstract") or "").strip():
                        self._read_targets.append(paper)
                    else:
                        self._issue(paper, "fulltext_fetch", reason + "也未提供摘要。")
            self.coverage["attemptedFullTextIds"] = list(results)
            self._sync_coverage()
            return (
                "assemble_paper_card"
                if self._read_targets or self._secondary_targets
                else "finish_papers"
            )
        results = fetch_full_texts_parallel(
            self.workflow.client,
            self._selected,
            self.deadline,
            reserve_papers=self._reserve,
            target_count=TARGET_FULL_TEXTS,
            max_count=self._cap,
        )
        attempted = [p for p in [*self._selected, *self._reserve] if p["id"] in results]
        succeeded = [
            p
            for p in attempted
            if results[p["id"]].get("status") == "available"
            and results[p["id"]].get("coverage") == "complete"
            and results[p["id"]].get("identityVerified")
        ]
        for paper in succeeded:
            paper["fullText"] = results[paper["id"]]
            enrich_paper_venue_from_fulltext(paper)
        self._sync_coverage()
        self._read_targets = succeeded[: self._cap]
        if len(succeeded) < 3:
            foundations = [
                p
                for p in attempted
                if p not in succeeded
                and p.get("period") in {"classic", "background"}
                and (p.get("summary") or p.get("abstract"))
            ]
            foundations.sort(key=self._rank, reverse=True)
            self._read_targets.extend(foundations[:2])
        self.coverage["attemptedFullTextIds"] = list(results)
        return "assemble_paper_card" if self._read_targets else "finish_papers"

    def _assemble_paper_card(self):
        self.paper_cards, diagnostics = read_paper_cards_parallel(
            self._read_targets,
            self.workflow.query,
            self.query_plan,
            self.workflow.model,
            self.deadline,
            routing=self._routing,
            **self._options(read_paper_cards_parallel),
        )
        stopped = next(
            (
                d["code"]
                for d in diagnostics
                if d.get("code") in {"cancelled", "hard_time_limit", "deadline"}
            ),
            None,
        )
        if stopped:
            self.coverage["diagnostics"].extend(diagnostics)
            return self.abort(stopped)
        if self._uncapped:
            self.secondary_papers, remaining = [], []
            for row in self._secondary_targets:
                item = build_secondary_paper_from_triage(row, row.get("triage", {}))
                if item is None:
                    remaining.append(row)
                else:
                    self.secondary_papers.append(item)
            items, issues, secondary_diagnostics = (
                verify_secondary_papers_parallel(
                    remaining,
                    self.workflow.query,
                    self.query_plan,
                    self.workflow.model,
                    self.deadline,
                    routing=self._routing,
                    **self._options(verify_secondary_papers_parallel),
                )
                if remaining
                else ([], [], [])
            )
            self.secondary_papers.extend(items)
            self.verification_issues.extend(issues)
            self.coverage["diagnostics"].extend(secondary_diagnostics)
            stopped = next(
                (
                    item.reason
                    for item in issues
                    if item.reason in {"cancelled", "hard_time_limit", "deadline"}
                ),
                None,
            )
            if stopped:
                return self.abort(stopped)
        self.coverage["diagnostics"].extend(diagnostics)
        self._reading_failures = {d["paper_id"]: d["issues"] for d in diagnostics}
        self._failed_drafts = {
            d["paper_id"]: d["failed_draft"]
            for d in diagnostics
            if d.get("failed_draft") is not None
        }
        self._update_reading_stats(
            sum(
                getattr(card, "_json_valid", self.workflow.model is not None)
                for card in self.paper_cards
            )
            + sum(bool(d.get("json_valid")) for d in diagnostics)
        )
        self.workflow.paper_cards = self.paper_cards
        return "review_paper_card"

    def _update_reading_stats(self, json_valid_count=0):
        # JSON successes count attempts (initial + revision); accepted cards count papers.
        self.review_receipt["jsonValidCount"] += json_valid_count
        self.review_receipt["cardsAcceptedCount"] = sum(
            self._card_accepted(card) for card in self.paper_cards
        )
        self.coverage["readingStats"].update(
            jsonValidCount=self.review_receipt["jsonValidCount"],
            cardsAcceptedCount=self.review_receipt["cardsAcceptedCount"],
        )

    @staticmethod
    def _card_hard_issues(card):
        issues = list(validate_card_prose(card))
        if not card.paper_id.strip() or not any(c.isalnum() for c in card.title):
            issues.append("缺少论文标识或有效题名。")
        issues.extend(
            note
            for note in _audit_card_arithmetic(card)
            if note not in card.effects_and_limits.limitations
        )
        for group in ("problem", "effects_and_limits"):
            if any(
                not any(c.isalnum() for c in value)
                for key, value in getattr(card, group).model_dump().items()
                if key != "engineering_applicability"
            ):
                issues.append(f"{group} 存在空字段，需要根据已提供原文补全。")
        points = card.method.design_points
        valid_points = bool(points) and all(
            any(c.isalnum() for c in value)
            for point in points
            for value in point.model_dump().values()
        )
        if (
            not any(c.isalnum() for c in card.method.key_idea)
            or not (any(c.isalnum() for c in card.method.concrete_design) or valid_points)
            or (points and not valid_points)
        ):
            issues.append("method 存在空字段，需要补全 key_idea 与具体设计或有效 design_points。")
        if not card.route_id.strip() or not (
            any(c.isalnum() for c in card.effects_and_limits.engineering_applicability)
            or (
                any(c.isalnum() for c in card.vllm_relation)
                and any(c.isalnum() for c in card.ascend_relevance)
            )
        ):
            issues.append("缺少机制路线、vLLM 关系或昇腾适用性分析。")
        if not card.evidence_refs:
            issues.append("缺少可回溯的原文证据。")
        return issues

    @staticmethod
    def _card_issues(card):
        issues = PaperSession._card_hard_issues(card)
        issues.extend(
            issue
            for issue in audit_paper_design_abstraction(
                card.method.key_idea, card.method.concrete_design, card.method.design_points
            )
            if not issue.startswith("key_idea:")
        )
        if len(card.method.key_idea.strip()) > 100:
            issues.append("key_idea 过长，请压缩为 1–2 句（≤100 字），仅保留核心洞察。")
        if len(card.method.design_points) == 1:
            issues.append("design_points 请按 2–3 个核心挑战组织抽象机制。")
        for index, point in enumerate(card.method.design_points):
            if not re.search(r"[\u4e00-\u9fff]", point.title):
                issues.append(
                    f"design_points[{index}].title 请改为流畅中文标题，技术英文可放在括号内。"
                )
        design_fields = [("concrete_design", card.method.concrete_design)]
        design_fields.extend(
            (f"design_points[{index}].{key}", value)
            for index, point in enumerate(card.method.design_points)
            for key, value in point.model_dump().items()
        )
        for field, text in design_fields:
            if match := re.search(r"\b\d{2,}\s*/\s*\d{2,}\b", text):
                issues.append(
                    f"{field}: 将实验配置 {match[0]} 移至 experimental_conditions，保留抽象机制。"
                )
        if re.search(
            r"\d+(?:\.\d+)?\s*[Kk万]?\s*行\s*(?:Python|C\+\+|CUDA|代码)|"
            r"\d+(?:\.\d+)?\s*[Kk]?\s+lines?\s+of\s+(?:Python|C\+\+|CUDA|code)",
            card.effects_and_limits.experimental_conditions,
            re.I,
        ):
            issues.append(
                "experimental_conditions 请删除代码行数和无关实现栈，仅保留硬件、模型、"
                "数据集/轨迹、对比基线与负载/SLO 参数。"
            )
        if (
            len(card.effects_and_limits.engineering_applicability.strip())
            > MAX_ENGINEERING_APPLICABILITY_CHARS
        ):
            issues.append(
                "engineering_applicability 过长，请压缩为 1–2 句"
                f"（≤{MAX_ENGINEERING_APPLICABILITY_CHARS} 字）。"
            )
        return issues

    def _card_accepted(self, card):
        if self._card_hard_issues(card):
            return False
        if card.paper_id in self._retained_soft_ids:
            return True
        return card.paper_id not in self._reading_failures and not self._card_issues(card)

    def _review_paper_card(self):
        self._notify("reviewing")
        self._failed_cards = dict(self._reading_failures)
        for card in self.paper_cards:
            issues = self._card_issues(card)
            retained = self._compact_soft_card(card, issues)
            if issues and not retained:
                self._failed_cards[card.paper_id] = issues
                self._failed_drafts[card.paper_id] = card.model_dump(mode="json")
            self.review_receipt["checks"].append(
                {
                    "sourceId": card.paper_id,
                    "revision": self._revisions,
                    "approved": retained or not issues,
                    "issues": issues,
                    "reviewType": "deterministic",
                    "arithmeticWarnings": _audit_card_arithmetic(card),
                    **({"retainedWithWarnings": True} if retained else {}),
                }
            )
        self._update_reading_stats()
        return "route_paper_card"

    def _compact_soft_card(self, card, issues):
        """Resolve permitted style warnings without spending a reader revision."""
        if self._card_hard_issues(card) or card.paper_id in self._reading_failures:
            return False
        if getattr(self.workflow, "channel", "human") != "agent":
            if (
                len(card.method.key_idea.strip()) > 130
                or len(card.effects_and_limits.engineering_applicability.strip()) > 110
                or any(
                    not issue.startswith(("key_idea 过长", "engineering_applicability 过长"))
                    for issue in issues
                )
                or audit_paper_design_abstraction(
                    card.method.key_idea, card.method.concrete_design, card.method.design_points
                )
            ):
                return False
        if not issues:
            return card.paper_id in self._retained_soft_ids
        card.method.key_idea = _compact_chinese_prose(card.method.key_idea, 100)
        card.effects_and_limits.engineering_applicability = _compact_chinese_prose(
            card.effects_and_limits.engineering_applicability,
            MAX_ENGINEERING_APPLICABILITY_CHARS,
        )
        self._retained_soft_ids.add(card.paper_id)
        self._failed_cards.pop(card.paper_id, None)
        return True

    def _route_paper_card(self):
        for card in self.paper_cards:
            issues = self._card_issues(card)
            if card.paper_id not in self._retained_soft_ids and self._compact_soft_card(
                card, issues
            ):
                self.review_receipt["checks"].append(
                    {
                        "sourceId": card.paper_id,
                        "revision": self._revisions,
                        "approved": True,
                        "reviewType": "deterministic",
                        "issues": issues,
                        "retainedWithWarnings": True,
                    }
                )
            if (
                self._card_hard_issues(card)
                or card.paper_id in self._reading_failures
                or (issues and card.paper_id not in self._retained_soft_ids)
            ):
                self._failed_cards[card.paper_id] = issues or self._reading_failures[card.paper_id]
                self._failed_drafts[card.paper_id] = card.model_dump(mode="json")
        if self._failed_cards and self._revisions < 1 and self.deadline.remaining > 20:
            return "revise_paper_card"
        # A bounded repair may fail; keep the best source-bound card if only style remains.
        for card in self.paper_cards:
            if card.paper_id in self._failed_cards and not self._card_hard_issues(card):
                card.method.key_idea = _compact_chinese_prose(card.method.key_idea, 100)
                card.effects_and_limits.engineering_applicability = _compact_chinese_prose(
                    card.effects_and_limits.engineering_applicability,
                    MAX_ENGINEERING_APPLICABILITY_CHARS,
                )
                self._retained_soft_ids.add(card.paper_id)
                self._failed_cards.pop(card.paper_id, None)
                self._reading_failures.pop(card.paper_id, None)
                self.review_receipt["checks"].append(
                    {
                        "sourceId": card.paper_id,
                        "revision": self._revisions,
                        "approved": True,
                        "reviewType": "deterministic",
                        "issues": self._card_issues(card),
                        "retainedWithWarnings": True,
                    }
                )
        self.paper_cards = [
            card
            for card in self.paper_cards
            if card.paper_id not in self._failed_cards and self._card_accepted(card)
        ]
        return "finish_papers"

    def _revise_paper_card(self):
        self._revisions += 1
        self._notify("revising")
        targets = [
            (index, paper)
            for index, paper in enumerate(self._read_targets)
            if paper["id"] in self._failed_cards
        ]

        def read(item):
            index, paper = item
            return read_paper_card_v2(
                paper,
                self.workflow.query,
                self.query_plan,
                self.workflow.model,
                self.deadline,
                routing=self._routing,
                card_index=index + 1,
                issues=self._failed_cards[paper["id"]],
                previous_card=self._failed_drafts.get(paper["id"]),
                **self._options(read_paper_card_v2),
            )

        by_id = {card.paper_id: card for card in self.paper_cards}
        self._reading_failures = dict(self._failed_cards)
        completed, json_valid_count = set(), 0

        def record_failure(error, paper):
            diagnostic = _paper_reading_diagnostic(
                error,
                paper["id"],
                stage="revision",
                deadline=self.deadline,
                cancel_event=self.cancel_event,
            )
            self.coverage["diagnostics"].append(diagnostic)
            self._reading_failures[paper["id"]] = diagnostic["issues"]
            if diagnostic.get("failed_draft") is not None:
                self._failed_drafts[paper["id"]] = diagnostic["failed_draft"]
            return int(diagnostic["json_valid"])

        for _, (_, paper), card, error in _bounded_completed(
            targets,
            read,
            self.deadline,
            cancel_event=self.cancel_event,
            on_progress=self._emit,
            stage="revise_paper_card",
        ):
            completed.add(paper["id"])
            if error is None:
                previous = by_id.get(paper["id"])
                if (
                    previous is None
                    or self._card_hard_issues(previous)
                    or not self._card_hard_issues(card)
                ):
                    by_id[paper["id"]] = card
                json_valid_count += bool(
                    getattr(card, "_json_valid", self.workflow.model is not None)
                )
                self._reading_failures.pop(paper["id"], None)
                self._failed_drafts.pop(paper["id"], None)
            else:
                json_valid_count += record_failure(error, paper)
                if isinstance(error, (HarnessCancelled, ResearchDeadline)):
                    self.abort("cancelled" if isinstance(error, HarnessCancelled) else "deadline")
            self._emit(stage="revise_paper_card", waitingFor=None)
        for _, paper in targets:
            if paper["id"] not in completed:
                record_failure(TimeoutError("Paper revision deadline exhausted"), paper)
        self.paper_cards = [by_id[p["id"]] for p in self._read_targets if p["id"] in by_id]
        self._update_reading_stats(json_valid_count)
        return "finish_papers" if self._aborted else "review_paper_card"

    def _resolve_merged_papers(self, cards):
        self.merged_papers = []
        for card in cards.values():
            card.merged_companions = []
        for row in {p["id"]: p for p in self._merged_targets}.values():
            if row["id"] in cards:
                continue
            triage = row.get("triage", {})
            target = triage.get("mergedInto")
            if target in cards and target != row["id"]:
                note = strip_prose_artifacts(
                    triage.get("relationNote") or triage.get("reason") or ""
                )
                if len(re.sub(r"\s", "", note)) < 8 or not re.search(r"[\u4e00-\u9fff]", note):
                    note = "与主论文属于同族配套工作，已合并保留来源。"
                item = MergedCompanionItem(
                    source_id=row["id"],
                    source_type="paper",
                    title=row["title"],
                    url=row.get("url"),
                    relation_note=note,
                    merged_into=target,
                )
                cards[target].merged_companions.append(item)
                self.merged_papers.append(item)
            else:
                row["triage"] = {**triage, "triageDecision": "supplement", "relevance": "related"}
                item = build_secondary_paper_from_triage(row, row["triage"])
                if item is None:
                    source = (
                        str(row["title"])
                        + " "
                        + str(row.get("abstract") or row.get("summary") or "")
                    )
                    item = build_secondary_paper_from_triage(
                        row,
                        {
                            **row["triage"],
                            "oneLineSummary": _fallback_light_summary(source).split("。")[0] + "。",
                            "quoteExcerpt": row["title"],
                            "routeId": "related-research",
                        },
                    )
                if item is not None:
                    self.secondary_papers.append(item)
                self._secondary_targets.append(row)
        merged_ids = {item.source_id for item in self.merged_papers}
        self._secondary_targets = list(
            {
                p["id"]: p
                for p in self._secondary_targets
                if p["id"] not in set(cards) | merged_ids
            }.values()
        )

    def _finish_papers(self):
        if self._uncapped and not self._selection_done:
            self._select_paper_full_texts()
        self.paper_cards = [
            card
            for card in self.paper_cards
            if card.paper_id not in self._failed_cards and self._card_accepted(card)
        ]
        cards = {card.paper_id: card for card in self.paper_cards}
        self.paper_cards = list(cards.values())
        if self._uncapped:
            self._resolve_merged_papers(cards)
        self.unread_paper_index = (
            [] if self._uncapped else build_unread_paper_index(self.papers, set(cards))
        )
        if self._uncapped:
            if self.deadline.remaining <= 0 or (
                self.cancel_event is not None and self.cancel_event.is_set()
            ):
                self.stop_reason = _work_stop_reason(self.deadline, self.cancel_event)
                self._aborted = True
            for paper in self._selected:
                if paper["id"] not in cards:
                    self._issue(
                        paper,
                        "paper_card_reading",
                        self.stop_reason or "核心论文未通过卡片阅读与验收。",
                    )
            # Even an interrupted stage accounts for every fetched, unclassified source.
            classified = (
                set(cards)
                | {p["id"] for p in self._selected}
                | {p["id"] for p in self._secondary_targets}
                | {item.source_id for item in self.merged_papers}
                | {item.source_id for item in self.excluded_papers}
            )
            for paper in self.papers:
                if paper["id"] not in classified:
                    self._issue(paper, "paper_triage", self.stop_reason or "初筛未完成。")
            secondary_ids = {item.paper_id for item in self.secondary_papers}
            remaining = [p for p in self._secondary_targets if p["id"] not in secondary_ids]
            if remaining:
                # A stopped lane still publishes honest unchecked entries.
                from threading import Event

                stopped = Event()
                stopped.set()
                items, issues, _ = verify_secondary_papers_parallel(
                    remaining,
                    self.workflow.query,
                    self.query_plan,
                    None,
                    self.deadline,
                    cancel_event=stopped,
                )
                self.secondary_papers.extend(items)
                self.verification_issues.extend(issues)
            merged_ids = {item.source_id for item in self.merged_papers}
            self.secondary_papers = list(
                {
                    item.paper_id: item
                    for item in self.secondary_papers
                    if item.paper_id not in set(cards) | merged_ids
                }.values()
            )
            secondary_ids = {item.paper_id for item in self.secondary_papers}
            self.excluded_papers = list(
                {
                    item.source_id: item
                    for item in self.excluded_papers
                    if item.source_id not in set(cards) | merged_ids | secondary_ids
                }.values()
            )
            coverage = self.retrieval_coverage
            coverage.checking_mode, coverage.uncapped_mode = "tiered_full", True
            coverage.paper_candidates_total = len(self.papers)
            coverage.paper_prefiltered_count = len(self._prefiltered_ids)
            coverage.merged_papers_count = len(self.merged_papers)
            coverage.core_papers_total, coverage.core_papers_read = len(self._selected), len(cards)
            coverage.secondary_papers_total = len(self._secondary_targets)
            coverage.secondary_papers_verified = sum(
                item.check_status == "verified" for item in self.secondary_papers
            )
            coverage.excluded_papers_count = len(self.excluded_papers)
            coverage.verification_complete = (
                not self._aborted
                and self.stop_reason not in {"hard_time_limit", "deadline", "cancelled"}
                and coverage.secondary_papers_verified == len(self._secondary_targets)
                and len(self.secondary_papers) == len(self._secondary_targets)
                and len(self._triaged_ids) == len(self.papers)
            )
            coverage.stop_reason = self.stop_reason
        for paper in self.papers:
            card = cards.get(paper["id"])
            if card is None:
                continue
            legacy = paper_card_to_legacy_reading_card(card)
            paper["readingCardV2"] = legacy.pop("readingCardV2")
            paper["readingCard"] = legacy
            paper["evidenceSegments"] = [
                {
                    "id": ref.ref_id,
                    "blockId": ref.block_id,
                    "section": ref.section,
                    "text": ref.quote_excerpt,
                }
                for ref in card.evidence_refs
            ]
            paper["evidenceText"] = "\n\n".join(ref.quote_excerpt for ref in card.evidence_refs)
            paper["evidenceLevel"] = (
                "论文全文阅读（图表未视觉核验）"
                if card.read_depth == "fulltext"
                else "论文摘要级阅读"
            )
            paper.setdefault("fullText", {})["readStatus"] = (
                "full_text_read" if card.read_depth == "fulltext" else "abstract_only"
            )
        read_count = sum(c.read_depth == "fulltext" for c in self.paper_cards)
        self.retrieval_coverage.academic_classic_fetched = len(self._classic_ids)
        self.retrieval_coverage.academic_recent_fetched = len(self._recent_ids)
        self.retrieval_coverage.fulltext_read_count = read_count
        self._sync_coverage()
        notes = [
            "经典、已录用与近期论文三路检索均不受 PR 天数窗口限制，覆盖各年份相关工作；引文数不代表相关性。",
            "全文不可达的核心文献保留摘要卡或核验问题，相关文献另做摘要核验；未进行图表视觉核验。"
            if self._uncapped
            else "全文不可达的候选文献保留在摘要卡或未读索引中；未进行图表视觉核验。",
        ]
        self.retrieval_coverage.notes = list(
            dict.fromkeys([*self.retrieval_coverage.notes, *notes])
        )
        self.workflow.papers = self._accepted()
        for period in ("recent", "background"):
            papers = [
                p for p in self.papers if (p.get("period") == "recent") == (period == "recent")
            ]
            accepted = self._accepted(period)
            self.coverage[period] = {
                "fetched": len(papers),
                "accepted": len(accepted),
                "fullTextRead": sum(
                    p["id"] in cards and cards[p["id"]].read_depth == "fulltext" for p in accepted
                ),
                "status": "available" if accepted else "unavailable",
            }
        self.coverage["candidates"] = [
            {
                key: p[key]
                for key in (
                    "id",
                    "arxivId",
                    "title",
                    "authors",
                    "url",
                    "period",
                    "venueOrYear",
                    "venueName",
                    "venueTier",
                    "publicationStatus",
                    "citationCount",
                    "triage",
                )
                if key in p
            }
            for p in self.papers
        ]
        self.coverage["status"] = (
            "complete"
            if self._accepted("recent") and self._accepted("background") and not self._aborted
            else "limited"
        )
        self.review_receipt["status"] = "approved" if self.paper_cards else "unavailable"
        self.review_receipt["fullTextReadCount"] = read_count
        self.review_receipt["abstractOnlyCount"] = len(self.paper_cards) - read_count
        self._update_reading_stats()
        self._sync()
        sources = self.workflow.coverage.setdefault("sources", [])
        for source in ("OpenAlex", "Crossref", "arXiv"):
            receipts = [r for r in self.coverage["queries"] if r.get("source") == source]
            sources.append(
                {
                    "source": source,
                    "status": "available"
                    if any(r.get("status") in {"complete", "limited"} for r in receipts)
                    else "unavailable",
                    "returned": sum(r.get("returned", 0) for r in receipts),
                    "note": "按技术相关性检索；全文阅读数量与未读候选分别记录。",
                }
            )
        return "collect_evidence"
