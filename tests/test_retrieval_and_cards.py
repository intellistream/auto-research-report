"""Offline V2 retrieval, reading-card and real SAGE handoff contracts.

HTTP and model replies use MockTransport; production parsing, strict schemas,
thread pools, sessions, delivery checks and graph dispatch remain in the loop.
Concurrency checks use barriers, never timing-dependent speed comparisons.
"""

import html
import io
import json
import os
import re
import time
import unicodedata
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Event, Lock, get_ident
from types import SimpleNamespace
from xml.sax.saxutils import escape

import httpx
import pytest
from pydantic import ValidationError
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from sage_vllm_daily.agents.harness import BudgetExceeded, HarnessCancelled, LLMClient
from sage_vllm_daily.config import ModelConfig, ResearchModelRouting
from sage_vllm_daily.topics import (
    agent_runtime,
    paper_fulltext,
    paper_reading,
    paper_search,
    pr_evidence,
    query,
)
from sage_vllm_daily.topics.paper_session import (
    PAPER_ACTIONS,
    PaperSession,
    _compact_chinese_prose,
    _same_paper_family,
)
from sage_vllm_daily.topics.pr_evidence import (
    AscendSignalIndex,
    _table_line_indices,
    build_ascend_signal_index,
    enrich_pr_evidence,
    infer_ascend_signals,
    is_sparse_or_template_pr_body,
    pr_excerpt,
    search_daily_corpus,
    search_daily_corpus_with_receipt,
)
from sage_vllm_daily.topics.pr_session import PRSession
from sage_vllm_daily.topics.report_schema import (
    MAX_ENGINEERING_APPLICABILITY_CHARS,
    DesignPoint,
    PaperReadingCard,
    PRProgressCard,
    QueryPlan,
    ResearchReportV2,
    RetrievalCoverageSummary,
    UnreadPaperIndexItem,
    audit_paper_design_abstraction,
    audit_pr_macro_readability,
    evaluate_delivery_gate,
    validate_card_prose,
)
from sage_vllm_daily.topics.verification import Deadline, ResearchCancelled

START = datetime(2026, 11, 1, tzinfo=timezone.utc)
END = datetime(2026, 11, 24, tzinfo=timezone.utc)
CORE, ASCEND = query.REPOSITORIES
MODEL_URL = "https://model.invalid/v1"
INTRO = "Long prompts can delay token scheduling in mixed workloads."
METHOD = "The scheduler limits prefill tokens and retains decode progress."
EVALUATION = "On the B200 GPU, the fixture holds model and workload constant."
DESCRIPTION = (
    "The token scheduler previously admitted a long prefill before waiting decode requests. "
    "This change separates the token budget from request admission, preserves decode progress, "
    "and tests mixed workloads with a deterministic scheduler fixture. "
    "No paired device latency benchmark is supplied."
)
TEMPLATE = "## Description\nDocument timestamp: 2026-11-24\nStatus: Draft\n- [ ] Tests\n"
ROUTES = ("token-scheduling", "expert-quantization")


@pytest.fixture(autouse=True)
def isolated_offline_environment(monkeypatch):
    for name in tuple(os.environ):
        if name.startswith(("RESEARCH_", "SAGE_DAILY_", "LONGCAT_")) or name in {
            "GITHUB_TOKEN",
            "OPENCODE_GO_API_KEY",
            "SAGE_CODEX_API_KEY",
        }:
            monkeypatch.delenv(name, raising=False)
    # Remove only the public API pacing delay; keep real HTTP parsing and budgets.
    monkeypatch.setattr(paper_search, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0.0)


@pytest.fixture
def routing():
    return ResearchModelRouting(
        **{
            tier: ModelConfig(base_url=MODEL_URL, model=name, max_tokens=16000)
            for tier, name in (
                ("fast", "glm-5.3-flash"),
                ("reader", "glm-5.3"),
                ("writer", "glm-5.3"),
                ("review", "glm-5.3-flash"),
            )
        }
    )


def _reply(data):
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {"role": "assistant", "content": json.dumps(data)},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 30, "completion_tokens": 50, "total_tokens": 80},
        },
    )


def _task(payload):
    text = payload["messages"][1]["content"]
    for _ in range(4):
        text = html.unescape(text)
    return json.JSONDecoder().raw_decode(text[text.index("{") :])[0]


@pytest.fixture
def model_factory(routing):
    with ExitStack() as stack:

        def make(answer):
            calls = []
            lock = Lock()

            def handle(request):
                payload = json.loads(request.content)
                data = _task(payload)
                with lock:
                    calls.append((payload["model"], data))
                result = answer(data)
                return result if isinstance(result, httpx.Response) else _reply(result)

            model = stack.enter_context(
                LLMClient(
                    routing.reader,
                    api_key="offline-fixture-credential",
                    transport=httpx.MockTransport(handle),
                )
            )
            return model, calls

        yield make


def _plan(query_text="mixed token scheduling", *, topic="token scheduling", ascend=False):
    return QueryPlan(
        original_query=query_text,
        academic_classic_queries=[topic, f"{topic} architecture"],
        academic_recent_queries=[topic, f"{topic} serving"],
        vllm_historical_queries=[f"repo:{CORE} {topic}", f"repo:{CORE} admission"],
        vllm_recent_queries=[f"repo:{CORE} {topic}", f"repo:{CORE} progress"],
        ascend_queries=[f"repo:{ASCEND} {topic}"] if ascend else [],
        focus_dimensions=["latency", "memory footprint"],
        sub_questions=[f"How does {topic} change the bottleneck?"],
        requires_ascend_analysis=ascend,
    )


@pytest.mark.parametrize("collector", ["workflow", "standalone"])
@pytest.mark.parametrize(
    "recent_count,noise_count,historical", [(3, 0, False), (2, 8, False), (3, 0, True)]
)
def test_v261_recent_window_and_minimal_backfill(
    monkeypatch, routing, collector, recent_count, noise_count, historical
):
    start = END - timedelta(days=29)
    question = (
        "vLLM chunked prefill 历史演进与早期实现"
        if historical
        else "vLLM Ascend chunked prefill 调度优化"
    )
    plan = _plan(question, topic="chunked prefill", ascend=True)
    calls = []

    def search(client, expression, **kwargs):
        calls.append((expression, kwargs))
        repo = ASCEND if f"repo:{ASCEND} " in expression else CORE
        if "is:merged" in expression:
            items = [_github_item(99, repository=repo, historical=True)]
        elif repo == ASCEND:
            items = []
        else:
            items = [_github_item(n) for n in range(1, recent_count + 1)]
            items += [
                {**_github_item(20 + n), "title": "[Docs] Update guide"} for n in range(noise_count)
            ]
            items.append(
                _github_item(90, historical=True)
            )  # Search API drift must still be rejected.
        return {"items": items, "total_count": len(items), "incomplete_results": False}

    monkeypatch.setattr(query, "_github_search_v2", search)
    monkeypatch.setattr(
        query,
        "search_daily_corpus_with_receipt",
        lambda *a, **k: ([], {"configured": False, "matched": 0}),
    )
    if collector == "workflow":
        state = _workflow(None, None, routing, plan=plan)
        state.query, state.start = question, start
        state.collect_v2(["chunked prefill"])
        rows = state.pull_requests
        days, used = state.pr_window_days, state.pr_historical_backfill_used
        assert state.retrieval_coverage.pr_window_days == days
        assert state.retrieval_coverage.pr_historical_backfill_used == used
        assert state.pr_prefiltered_count == noise_count
    else:
        rows, _, receipt = query.collect_pull_requests_v2(
            None, plan, start, END, query=question, terms=["chunked prefill"]
        )
        days, used = receipt["prWindowDays"], receipt["prHistoricalBackfillUsed"]
        assert receipt["prPrefilteredCount"] == noise_count
    expected = recent_count < 3 or historical
    assert days == 30 and used is expected
    backfills = [
        (expression, kwargs) for expression, kwargs in calls if "updated:" not in expression
    ]
    assert bool(backfills) is expected
    assert all(
        kwargs["max_pages"] == 1
        and "is:merged" in expression
        and "is:open" not in expression
        and " OR " not in expression
        for expression, kwargs in backfills
    )
    if not expected:
        assert all(start <= query._time(row["updatedAt"]) <= END for row in rows)
    assert all("updated:" in expression for expression, _ in calls if "is:merged" not in expression)


@pytest.mark.parametrize(
    "question,expected",
    [
        ("vLLM Ascend chunked prefill 调度优化", False),
        ("已有 vLLM 实现", True),
        ("existing upstream token scheduler", True),
        ("latency optimization", False),
        ("prefill origins and timeline", True),
        ("推理系统发展脉络", True),
    ],
)
def test_v261_historical_intent_is_explicit(question, expected):
    assert query._wants_historical_pr_backfill(question, _plan()) is expected


@pytest.mark.parametrize("schema", [paper_search._DecisionV2, query.PRTriageDecisionV2])
def test_v261_triage_schema_legacy_and_rubric(schema):
    base = {"sourceId": "source", "reason": "按研究机制评估取材层级。"}
    assert schema(**base, relevance="direct").triageDecision == "include"
    assert schema(**base, relevance="related").triageDecision == "supplement"
    for fields, action, relevance in [
        ({"triageDecision": "include", "impact": "local"}, "supplement", "related"),
        (
            {"triageDecision": "include", "novelty": "repeated", "mergedInto": "host"},
            "merge",
            "related",
        ),
        ({"triageDecision": "merge", "mergedInto": "source"}, "supplement", "related"),
        ({"triageDecision": "merge"}, "supplement", "related"),
        ({"triageDecision": "ledger", "relevance": "direct"}, "ledger", "excluded"),
    ]:
        decision = schema(**base, **fields)
        assert (decision.triageDecision, decision.relevance) == (action, relevance)


def test_v261_pr_prefilter_drops_sixteen_noise_rows_before_reading(
    monkeypatch, model_factory, routing
):
    titles = [
        "[Docs] Update guide",
        "[CI] Fix jobs",
        "[Test] Add cases",
        "[Chore] Clean repo",
        "[Lint] Fix imports",
        "[Build] Update packaging",
        "[Release] Prepare release",
        "[Typing] Add hints",
        "Merge branch main",
        'Revert "previous change"',
        "Bump ruff",
        "fix typo",
        "[Model] Add UnrelatedModel-7B",
        "[ROCm] Fix hip build",
        "Refresh badges",
        "Rename project icons",
    ]
    noise = [{**_pr(n + 10), "title": title, "summary": ""} for n, title in enumerate(titles)]
    core = [_pr(n) for n in range(1, 5)]
    triaged, enriched = [], []

    def answer(data):
        if "pull_requests" in data:
            triaged.extend(row["id"] for row in data["pull_requests"])
            return {
                "decisions": [
                    {
                        "sourceId": row["id"],
                        "triageDecision": "include",
                        "reason": "直接改变目标调度机制。",
                    }
                    for row in data["pull_requests"]
                ]
            }
        return _pr_answer(data)

    model, _ = model_factory(answer)
    monkeypatch.setattr(
        query,
        "enrich_pr_evidence",
        lambda client, row, **k: enriched.append(row["id"]) or dict(row),
    )
    state = _workflow(None, model, routing, plan=_plan())
    state.pull_requests = [*noise, *core]
    session = PRSession(state)
    session._draft_pr()
    session._finish_pr()
    assert set(triaged) == set(enriched) == {row["id"] for row in core}
    assert len(session.excluded_prs) == state.retrieval_coverage.pr_prefiltered_count == 16
    assert state.retrieval_coverage.pr_candidates_total == 20
    assert {item.reason_code for item in session.excluded_prs} == {"deterministic_prefilter"}


def test_v261_paper_prefilter_precedes_venue_and_model(monkeypatch, routing):
    from sage_vllm_daily.topics import paper_session

    noise = [
        {
            "id": f"noise-{n}",
            "title": title,
            "venueName": venue,
            "summary": "A field study of the stated subject.",
        }
        for n, (title, venue) in enumerate(
            [
                ("Cardiac recovery", "Clinical Medicine"),
                ("Organic compounds", "Chemistry"),
                ("Inflation forecasting", "Economics"),
                ("Erratum: Neural inference", "SOSP"),
                ("Editorial: Systems", "SOSP"),
                ("Book Review: Serving", "SOSP"),
                ("Seasonal wildflower populations", ""),
            ]
        )
    ]
    core = [{**_paper(n), "publicationStatus": "accepted", "venueTier": "ccf_a"} for n in (1, 2)]
    triaged = []

    def triage(question, plan, papers, *args, **kwargs):
        triaged.extend(row["id"] for row in papers)
        return [
            {"sourceId": row["id"], "relevance": "direct", "reason": "目标机制研究论文。"}
            for row in papers
        ]

    monkeypatch.setattr(paper_session, "triage_papers_v2", triage)
    for name in (
        "enrich_papers_with_arxiv_atom_venues",
        "enrich_papers_with_crossref_venue",
        "enrich_papers_with_venue_metadata",
    ):
        monkeypatch.setattr(
            paper_session, name, lambda *a, **k: pytest.fail("unexpected venue fetch")
        )
    state = _workflow(None, None, routing, plan=_plan())
    session = PaperSession(state, state.deadline)
    session.papers = [*noise, *core]
    session._triage_papers()
    session._finish_papers()
    assert triaged == [row["id"] for row in core]
    assert len(session._triaged_ids) == len(session.papers)
    assert session.retrieval_coverage.paper_prefiltered_count == len(noise)
    assert {item.source_id for item in session.excluded_papers} == {row["id"] for row in noise}
    assert {item.reason_code for item in session.excluded_papers} == {"deterministic_prefilter"}


def test_v261_prefilter_keeps_runtime_and_chinese_mechanism_evidence():
    rows = [
        {**_pr(1), "title": "Cache migration", "labels": ["documentation"]},
        {**_pr(2), "title": "减少预填充阶段的调度阻塞", "summary": "", "labels": ["ci"]},
        {**_pr(3), "title": "[ROCm] Improve prefill scheduling", "summary": ""},
        {**_pr(4), "title": "Support scheduler fairness", "summary": ""},
        {**_pr(5), "title": "Bump prefill token capacity", "summary": ""},
        {**_pr(6), "title": "Refresh project branding", "labels": ["documentation"], "summary": ""},
        {
            **_pr(7),
            "title": "Organize directory layout",
            "summary": "",
            "changedFiles": [{"filename": "docs/setup.md"}, {"path": ".github/test.yml"}],
        },
    ]
    surviving, excluded = pr_evidence.prefilter_pr_candidates(
        rows, query="vLLM 预填充调度与缓存迁移"
    )
    assert {row["number"] for row in surviving} == {1, 2, 3, 4, 5}
    assert {item.number for item in excluded} == {6, 7}
    item = _github_item(11)
    item["labels"] = [{"name": "performance"}, "runtime"]
    assert query._engineering_pr_row(item, CORE)["labels"] == ["performance", "runtime"]


@pytest.mark.parametrize("paper", [True, False])
def test_v261_secondary_requires_clean_grounded_triage_summary(paper):
    row = _paper() if paper else _pr()
    builder = (
        paper_reading.build_secondary_paper_from_triage
        if paper
        else query.build_secondary_pr_from_triage
    )
    decision = {
        "triageDecision": "supplement",
        "impact": "local",
        "support": "partial",
        "novelty": "independent",
        "oneLineSummary": "该工作独立分配预填充预算，以维持解码请求进度。",
        "quoteExcerpt": METHOD if paper else "preserves decode progress",
    }
    item = builder(row, decision)
    assert (
        item is not None
        and item.check_status == "verified"
        and item.triage_decision == "supplement"
    )
    assert (item.impact, item.support, item.novelty) == ("local", "partial", "independent")
    assert item.evidence_refs[0].quote_excerpt in row["summary"]
    assert builder(row, {"relevance": "related", "reason": "相关研究线索。"}) is None
    rebound = builder(row, {**decision, "quoteExcerpt": "paraphrased source quotation"})
    assert rebound is not None and rebound.evidence_refs[0].quote_excerpt in row["summary"]
    assert builder(row, {**decision, "oneLineSummary": "该工作将吞吐量提高了 998877 倍。"}) is None
    assert builder(row, {**decision, "oneLineSummary": "This is an English summary."}) is None
    if not paper:
        assert builder(row, {**decision, "routeId": "Invalid route"}) is None


def test_v261_coverage_merge_retains_all_six_fields():
    values = dict(
        pr_window_days=30,
        pr_historical_backfill_used=False,
        paper_prefiltered_count=8,
        pr_prefiltered_count=16,
        merged_papers_count=2,
        merged_prs_count=3,
    )
    coverage = RetrievalCoverageSummary(**values)
    merged = query._merge_v2_retrieval_coverage_summary(
        coverage, RetrievalCoverageSummary(pr_historical_backfill_used=True)
    )
    assert {name: getattr(merged, name) for name in values} == values
    assert (
        query._merge_v2_retrieval_coverage_summary(
            RetrievalCoverageSummary(), coverage
        ).model_dump()
        == coverage.model_dump()
    )


def test_v261_papers_keep_all_years_in_all_search_tracks(monkeypatch, routing):
    from sage_vllm_daily.topics import paper_session

    papers = [
        {
            **_paper(n),
            "publishedAt": f"{year}-01-10T00:00:00Z",
            "publicationStatus": "accepted",
            "venueTier": "ccf_a",
        }
        for n, year in enumerate((2023, 2024, 2025, 2026), 1)
    ]
    seen = []
    monkeypatch.setattr(paper_search, "_paced_request", lambda *a, **k: _atom(papers))
    monkeypatch.setattr(paper_search, "search_openalex_papers", lambda *a, **k: ([], []))
    monkeypatch.setattr(
        paper_search, "search_openalex_accepted_venue_papers", lambda *a, **k: (papers, [])
    )
    monkeypatch.setattr(paper_search, "search_crossref_venue_papers", lambda *a, **k: ([], []))
    state = _workflow(None, None, routing, plan=_plan())
    state.start = END - timedelta(days=29)
    session = PaperSession(state, state.deadline)
    session._search_recent_papers()
    session._search_accepted_venue_papers()
    session._search_background_papers()

    def triage(question, plan, rows, *a, **k):
        seen.extend(rows)
        return [
            {"sourceId": p["id"], "relevance": "excluded", "reason": "测试只核对检索覆盖。"}
            for p in rows
        ]

    monkeypatch.setattr(paper_session, "triage_papers_v2", triage)
    session._triage_papers()
    assert {p["publishedAt"][:4] for p in seen} == {"2023", "2024", "2025", "2026"}
    assert len(session._fetched["recent"]) == len(session._fetched["classic"]) == 4
    arxiv = [r for r in session.coverage["queries"] if r.get("source") == "arXiv"]
    assert arxiv and all(r["dateExcluded"] == 0 for r in arxiv)
    assert all(
        "submittedDate:[199101010000" in r["expression"]
        if r["period"] == "background"
        else "submittedDate:" not in r["expression"]
        for r in arxiv
    )


def test_v261_four_tiers_single_pass_merges_and_delivery_gate(monkeypatch, model_factory, routing):
    from sage_vllm_daily.topics import paper_session

    papers = [
        {**_paper(n, fulltext=True), "publicationStatus": "accepted", "venueTier": "ccf_a"}
        for n in range(1, 8)
    ]
    prs = [_pr(n) for n in range(1, 8)]
    fetched, enriched = [], []
    decisions = {}
    for rows, paper in ((papers, True), (prs, False)):
        for n, row in enumerate(rows, 1):
            action = (
                "include"
                if n <= 3
                else "merge"
                if n in (4, 5)
                else "supplement"
                if n == 6
                else "ledger"
            )
            decisions[row["id"]] = {
                "sourceId": row["id"],
                "triageDecision": action,
                "impact": "material" if action == "include" else "local",
                "support": "direct",
                "novelty": "repeated" if action == "merge" else "independent",
                "mergedInto": rows[0]["id"] if n == 4 else "missing-host" if n == 5 else None,
                "relationNote": "补充主项的请求准入与预算隔离机制。" if action == "merge" else None,
                "reason": "依据调度预算与请求准入机制分层。",
                "routeId": ROUTES[n % 2],
                "routeHint": ROUTES[n % 2],
                "oneLineSummary": "该论文通过独立预填充预算维持解码请求的进度。"
                if paper and n == 6
                else "该变更分离工作预算与请求准入，以维持解码进度。"
                if n == 6
                else None,
                "quoteExcerpt": METHOD if paper else "preserves decode progress",
            }

    def answer(data):
        if "passages" in data:
            return _paper_answer(data)
        if "papers" in data:
            assert "sourceId" in data["papers"][0], "secondary paper model call was not skipped"
            return {"decisions": [decisions[p["sourceId"]] for p in data["papers"]]}
        if "pull_requests" in data:
            assert "id" in data["pull_requests"][0], "secondary PR model call was not skipped"
            return {
                "decisions": [
                    {
                        k: v
                        for k, v in decisions[p["id"]].items()
                        if k in query.PRTriageDecisionV2.model_fields
                    }
                    for p in data["pull_requests"]
                ]
            }
        return _pr_answer(data)

    model, calls = model_factory(answer)
    monkeypatch.setattr(paper_session, "search_recent_papers_v2", lambda *a, **k: (papers, []))
    monkeypatch.setattr(paper_session, "search_classic_papers", lambda *a, **k: ([], []))
    monkeypatch.setattr(paper_session, "search_accepted_venue_papers", lambda *a, **k: ([], []))
    monkeypatch.setattr(
        paper_session,
        "verify_secondary_papers_parallel",
        lambda *a, **k: pytest.fail("redundant paper verification"),
    )
    monkeypatch.setattr(
        query,
        "verify_secondary_prs_parallel",
        lambda *a, **k: pytest.fail("redundant PR verification"),
    )

    def fetch(client, rows, *a, **k):
        fetched.extend(p["id"] for p in rows)
        return {p["id"]: p["fullText"] for p in rows}

    monkeypatch.setattr(paper_session, "fetch_full_texts_parallel", fetch)
    monkeypatch.setattr(
        query,
        "enrich_pr_evidence",
        lambda client, row, **k: enriched.append(row["id"]) or dict(row),
    )
    monkeypatch.setattr(query, "review_candidate", _supported_review)
    state = _workflow(None, model, routing, plan=_plan())
    state.coverage["searchTerms"] = ["token scheduling"]
    paper_lane = PaperSession(state, state.deadline)
    _steps(paper_lane, "collect_evidence")
    state.pull_requests = prs
    pr_lane = PRSession(state)
    _steps(pr_lane, "prepare_research")
    assert set(fetched) == {row["id"] for row in papers[:3]}
    assert set(enriched) == {row["id"] for row in prs[:3]}
    assert len(paper_lane.paper_cards) == len(pr_lane.pr_cards) == 3
    for rows, cards, secondary, excluded, merged in (
        (
            papers,
            paper_lane.paper_cards,
            paper_lane.secondary_papers,
            paper_lane.excluded_papers,
            paper_lane.merged_papers,
        ),
        (prs, pr_lane.pr_cards, pr_lane.secondary_prs, pr_lane.excluded_prs, pr_lane.merged_prs),
    ):
        assert len(merged) == 1 and merged[0].source_id == rows[3]["id"]
        assert merged[0].merged_into == rows[0]["id"]
        host = next(
            c for c in cards if getattr(c, "paper_id", getattr(c, "pr_id", None)) == rows[0]["id"]
        )
        assert host.merged_companions == merged
        assert len(secondary) == 2 and all(
            item.check_status == "verified" and item.triage_decision == "supplement"
            for item in secondary
        )
        assert all(item.impact == "local" and item.support == "direct" for item in secondary)
        assert len(excluded) == 1 and excluded[0].source_id == rows[6]["id"]
        buckets = [
            {getattr(c, "paper_id", getattr(c, "pr_id", None)) for c in cards},
            {item.source_id for item in merged},
            {getattr(c, "paper_id", getattr(c, "pr_id", None)) for c in secondary},
            {item.source_id for item in excluded},
        ]
        assert sum(map(len, buckets)) == len(set.union(*buckets)) == len(rows)
    assert state.retrieval_coverage.direct_pr_total == 3
    assert state.retrieval_coverage.dropped_shell_pr_count == 0
    assert (
        state.retrieval_coverage.merged_papers_count
        == state.retrieval_coverage.merged_prs_count
        == 1
    )
    report = _report_v2(
        state.query,
        dict(
            query_plan=state.query_plan,
            paper_cards=state.paper_cards,
            pr_cards=state.pr_cards,
            unread_paper_index=[],
            retrieval_coverage_summary=RetrievalCoverageSummary(),
        ),
    )
    report.audience = "agent"
    report.appendices.retrieval_coverage_summary = state.retrieval_coverage
    for name in (
        "secondary_papers",
        "secondary_prs",
        "excluded_papers",
        "excluded_prs",
        "verification_issues",
    ):
        setattr(report.appendices, name, getattr(state, name))
    query._sync_v2_merged_items(report, state)
    assert len(report.appendices.merged_items) == 2
    gate = evaluate_delivery_gate(report)
    assert gate.passed, gate.failures
    assert next(
        check for check in gate.checks if check.name == "exhaustive_coverage_complete"
    ).passed
    assert all("pr_id" not in row for _, data in calls for row in data.get("pull_requests", []))
    assert len(PAPER_ACTIONS) == 15
    from sage_vllm_daily.topics.pr_session import PR_ACTIONS

    assert len(PR_ACTIONS) == 10


def _paper(number=1, *, period="recent", version="v2", fulltext=False):
    base = f"2611.{10000 + number}"
    paper = {
        "id": f"arxiv-{base}",
        "arxivId": base,
        "version": version,
        "title": f"Token Scheduling for Efficient Serving {number}",
        "url": f"https://arxiv.org/abs/{base}{version or ''}",
        "pdfUrl": f"https://arxiv.org/pdf/{base}{version or ''}.pdf",
        "authors": ["Fixture Author"],
        "publishedAt": "2026-11-10T00:00:00Z",
        "summary": f"{INTRO} {METHOD}",
        "period": period,
        "venueOrYear": "SOSP 2025",
        "citationCount": number + 20,
        "triage": {
            "sourceId": f"arxiv-{base}",
            "relevance": "direct",
            "priority": 1,
            "routeHint": ROUTES[number % 2],
            "oneLineNote": "分析调度或量化机制的适用条件。",
        },
    }
    if fulltext:
        paper["fullText"] = {
            "status": "available",
            "coverage": "complete",
            "identityVerified": True,
            "blocks": [
                {"id": f"{base}:B00{index}", "section": section, "text": text}
                for index, (section, text) in enumerate(
                    (("Introduction", INTRO), ("Method", METHOD), ("Evaluation", EVALUATION)), 1
                )
            ],
        }
    return paper


def _html_paper(paper):
    identity = paper["arxivId"] + (paper.get("version") or "")
    return (
        f"<html><head><meta name='citation_title' content='{paper['title']}'>"
        f"<link rel='canonical' href='https://arxiv.org/html/{identity}'></head><body>"
        f"<article class='ltx_document'><h1>{paper['title']}</h1>"
        f"<h2>Introduction</h2><p>{INTRO * 3}</p>"
        f"<h2>Method</h2><p>{METHOD * 3}</p>"
        f"<h2>Evaluation</h2><p>{EVALUATION * 3}</p></article></body></html>"
    ).encode()


def _atom(papers):
    entries = []
    for paper in papers:
        identity = paper["arxivId"] + (paper.get("version") or "")
        stamp = paper["publishedAt"]
        venues = "".join(
            f"<arxiv:{tag}>{escape(paper[field])}</arxiv:{tag}>"
            for tag, field in (("journal_ref", "journalRef"), ("comment", "comment"))
            if paper.get(field)
        )
        entries.append(
            f"<entry><id>https://arxiv.org/abs/{identity}</id>"
            f"<title>{escape(paper['title'])}</title><summary>{escape(paper['summary'])}</summary>"
            "<author><name>Fixture Author</name></author><category term='cs.DC'/>"
            f"<published>{stamp}</published><updated>{stamp}</updated>"
            f"<link title='pdf' href='https://arxiv.org/pdf/{identity}'/>{venues}</entry>"
        )
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:arxiv="http://arxiv.org/schemas/atom" '
        'xmlns:os="http://a9.com/-/spec/opensearch/1.1/">'
        f"<os:totalResults>{len(entries)}</os:totalResults><os:startIndex>0</os:startIndex>"
        "<os:itemsPerPage>24</os:itemsPerPage>" + "".join(entries) + "</feed>"
    ).encode()


def _work(paper, *, citations=100, year=2025):
    words = paper["summary"].split()
    inverted = {}
    for index, word in enumerate(words):
        inverted.setdefault(word, []).append(index)
    return {
        "id": "https://openalex.org/W" + paper["arxivId"].replace(".", ""),
        "title": paper["title"],
        "ids": {"arxiv": paper["url"]},
        "publication_year": year,
        "publication_date": None,
        "cited_by_count": citations,
        "abstract_inverted_index": inverted,
        "authorships": [{"author": {"display_name": "Fixture Author"}}],
        "primary_location": {"source": {"display_name": "SOSP"}, "landing_page_url": paper["url"]},
        "best_oa_location": {"pdf_url": paper["pdfUrl"]},
    }


def _crossref_item(paper, *, venue="OSDI", year=2024):
    return {
        "DOI": "10.1145/offline-token-scheduling",
        "title": [paper["title"]],
        "container-title": [venue],
        "published": {"date-parts": [[year]]},
        "type": "proceedings-article",
        "author": [{"given": "Fixture", "family": "Author"}],
        "is-referenced-by-count": 500,
    }


def _paper_card_data(metadata, *, route=ROUTES[0], refs=()):
    return {
        **metadata,
        "read_depth": "fulltext",
        "route_id": route,
        "vllm_relation": "可对照 vLLM 的 token 预算与请求准入逻辑。",
        "ascend_relevance": "需核对 Ascend NPU 的调度接口与 CANN 算子支持。",
        "problem": {
            "scenario": "长提示词与逐 token 生成混合运行。",
            "existing_gap": "长预填充会延迟解码请求。",
            "impact": "影响等待时间与吞吐。",
        },
        "method": {
            "key_idea": "用 token 预算约束每次预填充。",
            "concrete_design": "保留解码进度，并将预算与请求准入分开。",
        },
        "effects_and_limits": {
            "performance_summary": "减少调度阻塞，未报告额外加速比。",
            "experimental_conditions": "固定模型和混合请求负载，使用 B200 GPU。",
            "limitations": "尚未在 Ascend 设备上复现。",
        },
        "evidence_refs": list(refs),
    }


def _paper_answer(data):
    passages = re.findall(
        r"\[(\d+)\] ([^\n]+)\n(.*?)(?=\n\n\[\d+\] |\Z)", data["passages"], flags=re.S
    )
    refs = [
        {
            "ref_id": f"draft-{tag}",
            "block_id": tag,
            "section": section,
            "quote_excerpt": text.split(". ")[0].strip(),
            "metrics": [],
        }
        for tag, section, text in passages
        if section in {"Introduction", "Method", "Evaluation"}
    ]
    if not refs:
        tag, section, text = passages[0]
        refs = [
            {
                "ref_id": "draft-abstract",
                "block_id": tag,
                "section": section,
                "quote_excerpt": text[:100],
            }
        ]
    result = _paper_card_data(data["paper"], route=data.get("routeHint") or ROUTES[0], refs=refs)
    result["read_depth"] = data["read_depth"]
    return result


def _v25_paper_card(paper=None, *, point_count=2):
    paper = paper or _paper(fulltext=True)
    data = _paper_card_data(
        {
            "paper_id": paper["id"],
            "arxiv_id": paper["arxivId"],
            "title": paper["title"],
            "url": paper["url"],
            "venue_or_year": paper.get("venueName", "OSDI 2024"),
            "venue_name": paper.get("venueName", "OSDI 2024"),
            "venue_tier": paper.get("venueTier", "ccf_a"),
            "publication_status": "accepted",
        },
        refs=[
            {
                "ref_id": "P1-E1",
                "source_id": paper["id"],
                "source_url": paper["url"],
                "section": "Method",
                "block_id": f"{paper['arxivId']}:B002",
                "quote_excerpt": METHOD,
            }
        ],
    )
    data.update(vllm_relation="", ascend_relevance="")
    data["method"] = {
        "key_idea": "把请求准入与工作预算分开，避免长预填充阻塞解码。",
        "design_points": [
            {
                "title": "控制预填充工作量",
                "challenge_addressed": "长请求独占计算资源。",
                "mechanism": "以预算划分可中断的工作片段。",
            },
            {
                "title": "保护解码进度",
                "challenge_addressed": "混合负载下生成请求等待过久。",
                "mechanism": "在每轮分配中为解码保留资源。",
            },
            {
                "title": "协调请求准入",
                "challenge_addressed": "待处理请求与可用预算不一致。",
                "mechanism": "根据剩余容量决定新请求能否进入。",
            },
        ][:point_count],
    }
    data["effects_and_limits"]["engineering_applicability"] = (
        "可用于分离调度预算与请求准入；迁移至昇腾前需核对设备接口。"
    )
    return PaperReadingCard.model_validate(data)


def _pr(number=1, *, repository=CORE, summary=DESCRIPTION, state="merged"):
    return {
        "id": f"pr-{repository.split('/')[-1]}-{number}",
        "workId": f"github:{repository}#{number}",
        "repository": repository,
        "number": number,
        "title": f"Token scheduling budget {number}",
        "url": f"https://github.com/{repository}/pull/{number}",
        "summary": summary,
        "state": state,
        "mergedAt": "2026-11-10T00:00:00Z" if state == "merged" else None,
        "createdAt": "2026-11-02T00:00:00Z",
        "updatedAt": "2026-11-10T00:00:00Z",
        "event": "merged" if state == "merged" else "updated",
        "eventAt": "2026-11-10T00:00:00Z",
        "evidenceLevel": "GitHub PR description",
        "changedFiles": ["vllm/v1/core/sched/scheduler.py"],
        "sourceOrigin": "github",
    }


def _github_item(number, *, repository=CORE, historical=False, body=DESCRIPTION):
    row = _pr(number, repository=repository, summary=body)
    stamp = "2025-01-10T00:00:00Z" if historical else row["eventAt"]
    return {
        "number": number,
        "repository_url": f"https://api.github.com/repos/{repository}",
        "html_url": row["url"],
        "pull_request": {"html_url": row["url"], "merged_at": stamp},
        "title": row["title"],
        "body": body,
        "state": "closed",
        "draft": False,
        "created_at": stamp,
        "updated_at": stamp,
        "closed_at": stamp,
        "comments": 12,
        "reactions": {"total_count": 15},
    }


def _pr_card_data(source, *, dirty=False):
    return {
        "pr_id": source["id"],
        "repository": source["repository"],
        "number": source["number"],
        "title": source["title"],
        "url": source["url"],
        "problem": "placeholder" if dirty else "长预填充阻塞已经等待的解码请求。",
        "optimization": "按 token 预算分配预填充工作，并保留解码进度。",
        "effects_and_limits": {
            "result_summary": "调度路径得到覆盖，未给出设备加速比。",
            "experimental_conditions": "使用确定性调度测试，未提供设备基准。",
            "limitations": "需要在目标负载和 Ascend 设备上验证。",
        },
        "route_id": ROUTES[0],
        "evidence_refs": [],
        "is_placeholder": False,
        **(source.get("ascendSignals") or infer_ascend_signals(source)),
    }


def _pr_answer(data, *, dirty_ids=()):
    return {
        "prDecisions": [
            {
                "sourceId": source["id"],
                "relevance": "direct",
                "reason": "直接调整调度机制。",
                "card": _pr_card_data(source, dirty=source["id"] in dirty_ids),
            }
            for source in data["evidence"]
        ]
    }


def _assert_persisted_pr_repair_issues(repair_issues, diagnostics):
    assert repair_issues
    for issue in repair_issues:
        assert "rejectedDraft" not in issue
        matches = [
            diagnostic
            for diagnostic in diagnostics
            if {key: value for key, value in diagnostic.items() if key != "rejectedDraft"} == issue
        ]
        assert len(matches) == 1
        diagnostic = matches[0]
        assert {"unboundNumbers", "unboundDetails", "sourceFactsSample", "rejectedDraft"} <= (
            diagnostic.keys()
        )
        draft = diagnostic["rejectedDraft"]
        assert draft.keys() == {"prId", "routeId", "problem", "optimization", "effectsAndLimits"}
        assert draft["prId"] == issue["sourceId"]
        assert draft["effectsAndLimits"].keys() == {
            "resultSummary",
            "experimentalConditions",
            "limitations",
        }
        prose = [value for key, value in draft.items() if key != "effectsAndLimits"] + list(
            draft["effectsAndLimits"].values()
        )
        assert all(isinstance(value, str) and 0 < len(value) <= 400 for value in prose)
        assert all(
            detail["raw"] in draft["effectsAndLimits"]["resultSummary"]
            for detail in diagnostic["unboundDetails"]
        )


def _workflow(client, model, routing, *, plan=None):
    state = query._ResearchWorkflow(
        "mixed token scheduling on Ascend NPU",
        model,
        client,
        start=START,
        end=END,
        repositories=(CORE, ASCEND),
        token="",
        deadline=Deadline(120),
        progress=None,
    )
    state.query_plan = plan
    state.model_routing = routing
    state.v2_enabled = True
    state.pr_only = True
    return state


def _steps(session, stop):
    actions = []
    action = session.next_action
    while action != stop:
        assert len(actions) < 45, "session did not reach its bounded handoff"
        actions.append(action)
        action = session.step(action)
    return actions


def test_v26_wave2_full_stratified_sessions_and_delivery_gate(monkeypatch, model_factory, routing):
    from sage_vllm_daily.topics import paper_session
    from sage_vllm_daily.topics.report_schema import SecondaryPaperItem, SecondaryPRItem

    papers = [
        _paper(n, period="classic" if n % 2 else "recent", fulltext=True) for n in range(1, 31)
    ]
    prs = [_pr(n, repository=ASCEND if n % 2 else CORE) for n in range(1, 41)]
    paper_ids = [p["id"] for p in papers]
    direct_ids = {row["id"] for row in prs[:20]}
    failed_pr = prs[0]["id"]
    triaged, enriched, fetched, enriched_prs, events = [], [], [], [], []

    def answer(data):
        if "passages" in data:
            return _paper_answer(data)
        if "papers" in data and "sourceId" in data["papers"][0]:
            rows = data["papers"]
            triaged.extend(row["sourceId"] for row in rows)
            return {
                "decisions": [
                    {
                        "sourceId": row["sourceId"],
                        "relevance": "direct"
                        if paper_ids.index(row["sourceId"]) < 15
                        else "related"
                        if paper_ids.index(row["sourceId"]) < 25
                        else "excluded",
                        "priority": 1,
                        "routeHint": ROUTES[paper_ids.index(row["sourceId"]) % 2],
                        "reason": "对照调度预算与请求准入机制。",
                        "oneLineNote": "分析相关调度机制。",
                    }
                    for row in rows
                ]
            }
        if "papers" in data:
            return {
                "items": [
                    {
                        "paper_id": row["paper_id"],
                        "light_summary": "该论文研究长预填充与解码请求的调度干扰。其预算分配机制可用于对照当前研究问题。",
                        "quote_excerpt": METHOD,
                    }
                    for row in data["papers"]
                ]
            }
        if "pull_requests" in data:
            rows = data["pull_requests"]
            if "pr_id" in rows[0]:
                return {
                    "items": [
                        {
                            "pr_id": row["pr_id"],
                            "route_id": "token-scheduling",
                            "light_summary": "该变更分离工作预算与请求准入，以维持解码进度。它提供了混合请求调度的工程线索。",
                            "quote_excerpt": "preserves decode progress",
                        }
                        for row in rows
                    ]
                }
            return {
                "decisions": [
                    {
                        "sourceId": row["id"],
                        "relevance": "direct"
                        if row["number"] <= 20
                        else "related"
                        if row["number"] <= 35
                        else "excluded",
                        "reason": "根据变更说明核对与调度机制的联系。",
                    }
                    for row in rows
                ]
            }
        return _pr_answer(data, dirty_ids={failed_pr})

    model, calls = model_factory(answer)

    def search(client, plan, start, end, deadline, *, limit, **kwargs):
        assert limit is None and "on_progress" in kwargs
        return papers, [{"source": "OpenAlex", "status": "complete", "returned": 30}]

    def enrich(client, targets, deadline, *, max_ids, **kwargs):
        assert max_ids is None
        enriched.extend(p["id"] for p in targets)
        for p in targets:
            p.update(publicationStatus="accepted", venueTier="ccf_a", venueName="SOSP")
        return targets, []

    def fetch(client, targets, deadline, *, target_count, max_count, **kwargs):
        assert target_count is max_count is None
        fetched.extend(p["id"] for p in targets)
        return {
            p["id"]: p["fullText"]
            if p["id"] not in paper_ids[:2]
            else {"status": "unavailable", "coverage": "none", "blocks": []}
            for p in targets
        }

    def enrich_pr(client, row, **kwargs):
        enriched_prs.append(row["id"])
        return {
            **row,
            "fileSummary": "调度层变更",
            "changedFiles": ["vllm/v1/core/sched/scheduler.py"],
        }

    monkeypatch.setattr(paper_session, "search_recent_papers_v2", search)
    monkeypatch.setattr(paper_session, "search_classic_papers", lambda *a, **k: ([], []))
    monkeypatch.setattr(paper_session, "search_accepted_venue_papers", lambda *a, **k: ([], []))
    monkeypatch.setattr(paper_session, "enrich_papers_with_arxiv_atom_venues", enrich)
    monkeypatch.setattr(paper_session, "fetch_full_texts_parallel", fetch)
    monkeypatch.setattr(query, "enrich_pr_evidence", enrich_pr)
    monkeypatch.setattr(query, "review_candidate", _supported_review)
    state = _workflow(None, model, routing, plan=_plan())
    state.deadline = Deadline(5400)
    state.on_progress = events.append
    state.coverage["searchTerms"] = ["token scheduling"]
    paper_lane = PaperSession(state, state.deadline)
    assert paper_lane.deadline is state.deadline and paper_lane.coverage["maxFullTexts"] is None
    _steps(paper_lane, "collect_evidence")
    assert Counter(triaged) == Counter(paper_ids)
    assert set(enriched) == set(paper_ids[:25])
    assert set(fetched) == set(paper_ids[:15])
    assert len(paper_lane.paper_cards) == 15
    assert Counter(card.read_depth for card in paper_lane.paper_cards) == {
        "fulltext": 13,
        "abstract_only": 2,
    }
    assert len(paper_lane.secondary_papers) == 10
    assert len(paper_lane.excluded_papers) == 5 and not paper_lane.unread_paper_index
    assert all(
        isinstance(item, SecondaryPaperItem)
        and item.check_scope == "abstract"
        and item.check_status == "verified"
        and item.evidence_refs
        and item.evidence_refs[0].source_id == item.paper_id
        and item.light_summary.count("。") in {1, 2}
        for item in paper_lane.secondary_papers
    )
    paper_sets = [
        {c.paper_id for c in paper_lane.paper_cards},
        {c.paper_id for c in paper_lane.secondary_papers},
        {c.source_id for c in paper_lane.excluded_papers},
    ]
    assert sum(map(len, paper_sets)) == len(set.union(*paper_sets)) == 30
    state.pull_requests = prs
    pr_lane = PRSession(state)
    _steps(pr_lane, "prepare_research")
    assert set(enriched_prs) == direct_ids
    assert {card.pr_id for card in pr_lane.pr_cards} == direct_ids - {failed_pr}
    assert len(pr_lane.secondary_prs) == 15 and len(pr_lane.excluded_prs) == 5
    assert all(
        isinstance(item, SecondaryPRItem)
        and item.check_scope == "pr_body"
        and item.check_status == "verified"
        and item.evidence_refs
        and item.vllm_status
        and item.ascend_applicability
        and item.ascend_evidence
        and item.hardware_dependency
        and item.light_summary.count("。") in {1, 2}
        for item in pr_lane.secondary_prs
    )
    assert any(
        item.source_id == failed_pr and item.stage == "pr_card_validation"
        for item in pr_lane.verification_issues
    )
    assert {d["sourceId"] for d in state.pr_decisions if d["relevance"] == "direct"} == direct_ids
    assert "超出本轮深读预算" not in json.dumps(state.pr_decisions, ensure_ascii=False)
    assert not any(d.get("cardStatus") == "deferred" for d in state.pr_decisions)
    pr_sets = [
        {c.pr_id for c in pr_lane.pr_cards},
        {c.pr_id for c in pr_lane.secondary_prs},
        {c.source_id for c in pr_lane.excluded_prs},
    ]
    assert sum(map(len, pr_sets)) == len(set.union(*pr_sets)) == 39
    coverage = state.retrieval_coverage
    expected = dict(
        paper_candidates_total=30,
        core_papers_total=15,
        core_papers_read=15,
        secondary_papers_total=10,
        secondary_papers_verified=10,
        excluded_papers_count=5,
        pr_candidates_total=40,
        core_prs_total=20,
        core_prs_carded=19,
        secondary_prs_total=15,
        secondary_prs_verified=15,
        excluded_prs_count=5,
        direct_pr_total=20,
        dropped_shell_pr_count=1,
    )
    assert {key: getattr(coverage, key) for key in expected} == expected
    assert coverage.verification_complete is True
    assert events and events[-1]["budgetSeconds"] == 360 + 35 * 15 + 30 * 20 + 5 * 25
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
    assert len([data for _, data in calls if "expectedPRIds" in data]) >= 10

    # Start with the established valid report fixture, then add actual tiered outputs.
    report = _report_v2(
        state.query,
        dict(
            query_plan=state.query_plan,
            paper_cards=state.paper_cards,
            pr_cards=state.pr_cards,
            unread_paper_index=[],
            retrieval_coverage_summary=RetrievalCoverageSummary(),
        ),
    )
    report.audience, report.report_contract_revision = "agent", 3
    report.appendices.retrieval_coverage_summary = coverage
    for name in (
        "secondary_papers",
        "secondary_prs",
        "excluded_papers",
        "excluded_prs",
        "verification_issues",
    ):
        setattr(report.appendices, name, getattr(state, name))
    gate = evaluate_delivery_gate(report)
    assert gate.passed, gate.failures
    assert next(
        check for check in gate.checks if check.name == "exhaustive_coverage_complete"
    ).passed
    paper_lane.deadline.expires = 0
    paper_lane._finish_papers()
    report.appendices.retrieval_coverage_summary = state.retrieval_coverage
    assert state.retrieval_coverage.verification_complete is False
    assert state.retrieval_coverage.stop_reason == "hard_time_limit"
    gate = evaluate_delivery_gate(report)
    assert not gate.passed and "exhaustive_coverage_complete" in gate.failures


def test_v26_wave2_uncapped_pr_extraction_and_explicit_legacy_limit(model_factory, routing):
    sources = [_pr(n, repository=ASCEND if n % 2 else CORE) for n in range(1, 45)]
    model, calls = model_factory(_pr_answer)
    result = query.extract_pr_cards_v2(
        "token scheduling", sources, model, Deadline(60), routing=routing
    )
    assert len(result["prCards"]) == len(sources) == 44
    assert Counter(
        source_id for _, data in calls for source_id in data["expectedPRIds"]
    ) == Counter(row["id"] for row in sources)
    assert not any(d.get("cardStatus") == "deferred" for d in result["prDecisions"])
    legacy = {
        "prCards": list(result["prCards"]),
        "prDecisions": [dict(d) for d in result["prDecisions"]],
    }
    query._limit_pr_cards_v2(legacy, sources, ["token scheduling"], max_cards=16)
    assert len(legacy["prCards"]) == 16
    assert Counter(card.repository for card in legacy["prCards"]) == {CORE: 8, ASCEND: 8}
    review = query._direct_pr_review_v2(
        {
            **result,
            "prCards": [c.model_dump() for c in result["prCards"]],
            "prProgress": [c.to_legacy_pr_progress() for c in result["prCards"]],
        },
        sources,
        [],
    )
    assert len(review["prProgress"]) == 44
    assert len(query._pr_progress(sources, review, v2_enabled=True)) == 44


def test_v26_wave2_secondary_retry_compatibility_and_cancellation(monkeypatch, routing):
    from types import SimpleNamespace

    from sage_vllm_daily.agents.harness import HarnessCancelled

    class OldClient:
        def for_tier(self, config):
            return self

    papers = [_paper(n) for n in range(1, 8)]
    calls, events = [], []

    # Both budget and structured-call doubles deliberately predate cancel_event.
    deadline = SimpleNamespace(remaining=30, check=lambda: None, budget=lambda *args: args)

    def structured(role, prompt, payload, schema, budget, *, client, max_retries):
        data = json.JSONDecoder().raw_decode(
            html.unescape(payload)[html.unescape(payload).index("{") :]
        )[0]
        calls.append(len(data["papers"]))
        if len(data["papers"]) > 1:
            raise httpx.ReadTimeout("transient")
        return schema(
            items=[
                dict(
                    paper_id=row["paper_id"],
                    light_summary="该论文分析调度预算如何影响解码进度，可用于对照混合请求调度。",
                    quote_excerpt=METHOD,
                )
                for row in data["papers"]
            ]
        )

    monkeypatch.setattr(paper_reading, "run_structured", structured)
    items, issues, _ = paper_reading.verify_secondary_papers_parallel(
        papers, "调度", _plan(), OldClient(), deadline, routing=routing, on_progress=events.append
    )
    assert len(items) == 7 and not issues and calls.count(1) == 7 and events
    cancelled = Event()
    cancelled.set()
    items, issues, _ = paper_reading.verify_secondary_papers_parallel(
        papers, "调度", _plan(), None, deadline, cancel_event=cancelled
    )
    assert len(items) == len(issues) == 7 and all(
        i.check_status == "unchecked_limit" for i in items
    )
    with pytest.raises(HarnessCancelled):
        paper_reading.read_paper_card_v2(
            papers[0], "调度", _plan(), None, deadline, cancel_event=cancelled
        )
    fallback, issues, _ = paper_reading.verify_secondary_papers_parallel(
        papers, "调度", _plan(), None, deadline
    )
    assert not issues and all(i.check_status == "verified" for i in fallback)


def test_v26_wave2_completion_order_and_bounded_submission(monkeypatch):
    release = Event()
    events = []
    papers = [_paper(n) for n in range(1, 21)]
    started = []

    def read(paper, *args, **kwargs):
        started.append(paper["id"])
        if paper is papers[0]:
            assert release.wait(3), "completion callback was blocked behind the first future"
        return paper_reading._abstract_card(paper, "调度", _plan(), 1)

    def progress(event):
        events.append(event)
        release.set()

    monkeypatch.setattr(paper_reading, "read_paper_card_v2", read)
    cards, diagnostics = paper_reading.read_paper_cards_parallel(
        papers, "调度", _plan(), None, Deadline(10), max_workers=2, on_progress=progress
    )
    assert len(cards) == len(started) == len(events) == 20 and not diagnostics
    assert [card.paper_id for card in cards] == [row["id"] for row in papers]


@pytest.mark.parametrize("seconds, ceiling", [(25, 25), (None, 3600), (9999, 3600)])
def test_v26_wave2_run_query_elastic_ceiling_channel_heartbeat_and_cancel(
    monkeypatch, model_factory, seconds, ceiling
):
    from sage_vllm_daily.topics import feedback_controller

    original = feedback_controller.ResearchController
    captured, events, legacy = {}, [], []
    cancel = Event()
    model, _ = model_factory(_pipeline_answer)

    def controller(workflow, terms, deadline, **kwargs):
        forwarded = {
            key: kwargs.pop(key)
            for key in ("channel", "on_progress", "cancel_event", "max_dynamic_seconds")
        }
        captured.update(forwarded)
        captured["workflow"] = workflow
        assert workflow.deadline is deadline and deadline.seconds == ceiling
        return original(workflow, terms, deadline, **kwargs)

    def graph(controller, terms, *, channel, on_progress, cancel_event, max_dynamic_seconds):
        assert channel == "agent" and cancel_event is cancel and on_progress == events.append
        assert max_dynamic_seconds == 3600
        workflow = controller.workflow
        workflow._emit_progress(
            stage="triage_papers",
            papersFetched=30,
            papersTriaged=30,
            papersCoreTotal=15,
            papersSecondaryTotal=10,
        )
        cancel_event.set()
        return None, {"engine": "offline", "status": "cancelled"}

    monkeypatch.setattr(feedback_controller, "ResearchController", controller)
    monkeypatch.setattr(agent_runtime, "run_research_graph", graph)
    report = query.run_query(
        "token scheduling",
        model=model,
        channel="agent",
        on_progress=events.append,
        progress=legacy.append,
        cancel_event=cancel,
        max_dynamic_seconds=3600,
        max_seconds=seconds,
        github_token="",
        transport=httpx.MockTransport(lambda r: pytest.fail("no HTTP expected")),
    )
    assert captured["channel"] == report["audience"] == "agent"
    assert report["researchProcess"]["deadlineSeconds"] == ceiling
    assert report["retrievalCoverageSummary"]["verificationComplete"] is False
    assert report["retrievalCoverageSummary"]["stopReason"] == "cancelled"
    fields = {
        channel + suffix
        for channel in ("papers", "prs")
        for suffix in (
            "Fetched",
            "Triaged",
            "CoreTotal",
            "CoreDone",
            "SecondaryTotal",
            "SecondaryDone",
            "Excluded",
        )
    }
    fields |= {"stage", "elapsedSeconds", "budgetSeconds", "hardLimitSeconds", "waitingFor", "seq"}
    assert all(fields <= event.keys() and event["hardLimitSeconds"] == ceiling for event in events)
    assert legacy and all(isinstance(stage, str) for stage in legacy)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    # An already-cancelled caller must never schedule graph work or model calls.
    monkeypatch.setattr(feedback_controller, "ResearchController", original)
    monkeypatch.setattr(
        agent_runtime, "run_research_graph", lambda *a, **k: pytest.fail("cancelled graph ran")
    )
    cancelled = query.run_query(
        "token scheduling",
        model=model,
        cancel_event=cancel,
        channel="agent",
        github_token="",
        max_seconds=10,
    )
    assert cancelled["retrievalCoverageSummary"]["stopReason"] == "cancelled"


def test_v26_wave2_github_pagination_cache_and_interruptible_wait(monkeypatch):
    requests, events = [], []

    def handler(request):
        requests.append(request)
        page = int(request.url.params["page"])
        return httpx.Response(
            200,
            json={
                "total_count": 205,
                "incomplete_results": False,
                "items": [{"number": n} for n in range((page - 1) * 100, min(205, page * 100))],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = query._github_search_v2(client, "repo:fixture is:pr", deadline=Deadline(30))
        assert len(result["items"]) == 205 and len(requests) == 3
        query._github_search_v2(client, "repo:fixture is:pr", deadline=Deadline(30))
        assert len(requests) == 3
    sleeps = []
    monkeypatch.setattr(query.time, "sleep", sleeps.append)
    assert query._wait_github_search(25, Deadline(60), None, events.append)
    assert sleeps == [10, 10, 5] and any(e.get("waitingFor") == "github_search" for e in events)
    stopped = Event()
    stopped.set()
    assert not query._wait_github_search(25, Deadline(60), stopped, events.append)


def test_v26_wave2_canonical_work_dedupe_keeps_distinct_family_members(routing):
    first = _paper(1)
    first["doi"] = "https://doi.org/10.1234/work"
    accepted = {
        **_paper(2),
        "doi": "10.1234/WORK",
        "publicationStatus": "accepted",
        "venueTier": "ccf_a",
        "triage": {"relevance": "related", "priority": 2},
    }
    # This record links DOI and title identities transitively.
    bridge = {**_paper(3), "title": first["title"], "arxivId": accepted["arxivId"] + "v2"}
    family = [
        {**_paper(n), "title": f"Nebula-{n}: Serving", "authors": ["Lee Doe"]} for n in (4, 5)
    ]
    assert _same_paper_family(*family)
    state = _workflow(None, None, routing, plan=_plan())
    session = PaperSession(state, Deadline(1000))
    session.papers = [first, accepted, bridge, *family]
    assert session._select_paper_full_texts() == "fetch_paper_full_text"
    assert {p["id"] for p in session._selected} == {accepted["id"], *(p["id"] for p in family)}
    assert not session._reserve and not session._secondary_targets
    assert {p.source_id for p in session.excluded_papers} == {first["id"], bridge["id"]}
    assert all(p.reason_code == "duplicate_work" for p in session.excluded_papers)


def test_v26_wave2_harness_cancel_stops_secondary_scheduling_without_schema_errors(monkeypatch):
    from sage_vllm_daily.agents.harness import HarnessCancelled

    calls = []

    def cancel(*args, **kwargs):
        calls.append(True)
        raise HarnessCancelled("cancelled")

    monkeypatch.setattr(paper_reading, "run_structured", cancel)
    items, issues, diagnostics = paper_reading.verify_secondary_papers_parallel(
        [_paper(n) for n in range(30)],
        "调度",
        _plan(),
        object(),
        Deadline(60),
        batch_size=1,
        max_workers=1,
    )
    assert 1 <= len(calls) <= 2
    assert len(items) == len(issues) == len(diagnostics) == 30
    assert all(item.check_status == "unchecked_limit" for item in items)
    assert {item.reason for item in issues} == {"cancelled"}


def test_v26_wave2_submission_bound_and_midflight_cancel(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    cancelled, released = Event(), Event()
    submissions = []

    class ObservedPool(ThreadPoolExecutor):
        def submit(self, *args, **kwargs):
            submissions.append(True)
            future = super().submit(*args, **kwargs)
            if len(submissions) == 4:
                cancelled.set()
                released.set()
            return future

    def blocked(paper, *args, **kwargs):
        assert released.wait(3)
        return paper_reading._abstract_card(paper, "调度", _plan(), 1)

    monkeypatch.setattr(paper_reading, "ThreadPoolExecutor", ObservedPool)
    monkeypatch.setattr(paper_reading, "read_paper_card_v2", blocked)
    papers = [_paper(n) for n in range(20)]
    cards, diagnostics = paper_reading.read_paper_cards_parallel(
        papers,
        "调度",
        _plan(),
        None,
        Deadline(10),
        max_workers=2,
        cancel_event=cancelled,
    )
    assert len(submissions) == 4
    assert len(cards) + len(diagnostics) == 20
    assert all(d["code"] == "cancelled" for d in diagnostics)


def test_v26_wave2_supplement_preserves_pr_tiers(monkeypatch, model_factory, routing):
    def answer(data):
        if "pull_requests" in data:
            rows = data["pull_requests"]
            if "pr_id" in rows[0]:
                return {
                    "items": [
                        {
                            "pr_id": row["pr_id"],
                            "route_id": "token-scheduling",
                            "light_summary": "该变更分离工作预算与请求准入，可用于对照混合请求的调度进度。",
                            "quote_excerpt": "preserves decode progress",
                        }
                        for row in rows
                    ]
                }
            return {
                "decisions": [
                    {
                        "sourceId": row["id"],
                        "relevance": {2: "related", 3: "excluded"}.get(row["number"], "direct"),
                        "reason": "按调度机制相关性分层。",
                    }
                    for row in rows
                ]
            }
        return _pr_answer(data)

    model, _ = model_factory(answer)
    monkeypatch.setattr(query, "enrich_pr_evidence", lambda client, row, **kwargs: dict(row))
    state = _workflow(None, model, routing, plan=_plan())
    state.coverage["searchTerms"] = ["token scheduling"]
    state.pull_requests = [_pr(1)]
    session = PRSession(state)
    session._draft_pr()
    first_card = session.pr_cards[0]
    state.pull_requests.extend(_pr(n) for n in (2, 3, 4))
    session._stratify_supplement()
    assert session.pr_cards == [first_card]
    assert {row["number"] for row in session._card_sources()} == {1, 4}
    assert [item.number for item in session.secondary_prs] == [2]
    assert [item.number for item in session.excluded_prs] == [3]
    assert len(session._triage_decisions) == 4


@pytest.mark.parametrize(
    "question,topic,ascend",
    [
        (
            "昇腾 Ascend NPU 上如何联合 Prefill/Decode 调度、CANN 图执行和 KV 传输？",
            "prefill decode scheduling",
            True,
        ),
        (
            "How do MoE expert routing and weight quantization affect NVIDIA GPU memory and latency?",
            "MoE weight quantization",
            False,
        ),
    ],
)
def test_query_planning_uses_fast_strict_general_purpose_plan(
    question,
    topic,
    ascend,
    model_factory,
    routing,
):
    expected = _plan(question, topic=topic, ascend=ascend)
    response = expected.model_dump()
    response["academic_classic_queries"].append(topic.upper())
    response["focus_dimensions"].append(" LATENCY ")
    model, calls = model_factory(lambda data: response)
    actual = paper_search.plan_research_query(question, model, Deadline(30), routing=routing)
    assert isinstance(actual, QueryPlan)
    normalized = unicodedata.normalize("NFKC", question)
    assert actual.original_query == normalized
    assert actual.academic_classic_queries == expected.academic_classic_queries
    assert actual.focus_dimensions == expected.focus_dimensions
    assert actual.requires_ascend_analysis is ascend
    assert topic in actual.academic_recent_queries
    assert calls == [("glm-5.3-flash", {"query": normalized})]
    assert QueryPlan.model_validate_json(actual.model_dump_json()) == actual
    with pytest.raises(ValidationError):
        QueryPlan.model_validate({**actual.model_dump(), "unknown_topic_override": "ignored?"})


@pytest.mark.parametrize(
    "hardware,expected",
    [
        ("Ascend", True),
        ("昇腾", True),
        ("NPU", True),
        ("CANN", True),
        ("NVIDIA B200 GPU", False),
        ("general GPU", False),
    ],
)
def test_query_plan_fallback_detects_requested_hardware(hardware, expected):
    result = paper_search.plan_research_query(
        f"{hardware} inference scheduling and quantization",
        None,
        Deadline(30),
    )
    assert result.requires_ascend_analysis is expected
    assert result.academic_classic_queries and result.academic_recent_queries
    for channel in (result.academic_classic_queries, result.vllm_recent_queries):
        assert len(channel) == len({value.casefold() for value in channel})


@pytest.mark.parametrize("failure", ["http", "invalid_schema", "ambiguous_acl", "expired"])
def test_query_planner_errors_and_bare_acl_use_validated_fallback(
    failure,
    model_factory,
    routing,
):
    question = "Ascend ACL Graph 的 prefill decode scheduling 怎么做？"
    response = _plan(question).model_dump()
    if failure == "invalid_schema":
        response["requires_ascend_analysis"] = "yes"
    if failure == "ambiguous_acl":
        response["academic_classic_queries"] = ["ACL", "token scheduling"]
    model, calls = model_factory(
        lambda data: httpx.Response(500) if failure == "http" else response
    )
    deadline = Deadline(30)
    if failure == "expired":
        deadline.expires = deadline.started - 1
    diagnostics = {}
    result = paper_search.plan_research_query(
        question, model, deadline, routing=routing, diagnostics=diagnostics
    )
    fallback = paper_search.plan_research_query(question, None, Deadline(30))
    if failure == "ambiguous_acl":
        assert "token scheduling" in result.academic_classic_queries
        assert result.academic_recent_queries == response["academic_recent_queries"]
        assert result.vllm_historical_queries == response["vllm_historical_queries"]
        assert 2 <= len(result.academic_classic_queries) <= 5
    else:
        assert result == fallback
    assert QueryPlan.model_validate(result.model_dump()) == result
    assert diagnostics["plannerFallbackReason"]
    assert paper_search.get_plan_fallback_reason(result) == diagnostics["plannerFallbackReason"]
    assert result.requires_ascend_analysis
    for name in (
        "academic_classic_queries",
        "academic_recent_queries",
        "vllm_historical_queries",
        "vllm_recent_queries",
        "ascend_queries",
    ):
        assert getattr(result, name)
        assert not any(
            re.search(r"\bacl\b(?!\s*graph)", term, re.I) for term in getattr(result, name)
        )
    assert len(calls) == (0 if failure == "expired" else 1)


def test_model_cannot_erase_explicit_ascend_requirement(model_factory, routing):
    model, _ = model_factory(lambda data: _plan().model_dump())
    result = paper_search.plan_research_query(
        "昇腾 CANN token scheduling", model, Deadline(30), routing=routing
    )
    assert result.requires_ascend_analysis and result.ascend_queries
    assert "Ascend NPU" in result.target_hardware


def test_query_planner_clamps_minor_excess_without_fallback(model_factory, routing):
    question = "Ascend mixed prefill decode continuous batching"
    response = _plan(question, ascend=True).model_dump()
    response["academic_classic_queries"] = [
        "token scheduling",
        "chunked prefill scheduling",
        "kv cache management",
        "decode latency scheduling",
        "continuous batching architecture",
        "expert routing inference",
    ]
    response["academic_recent_queries"] = [
        "mixed prefill decode request scheduling",
        "continuous batching inference",
    ]
    response["ascend_queries"] = [
        "graph replay",
        "token scheduling",
        "kv cache offload",
        "expert routing",
    ]
    model, calls = model_factory(lambda _: response)
    diagnostics = {}
    plan = paper_search.plan_research_query(
        question, model, Deadline(30), routing=routing, diagnostics=diagnostics
    )
    assert plan.academic_classic_queries == response["academic_classic_queries"][:5]
    assert plan.academic_recent_queries == [
        "mixed prefill decode request",
        "continuous batching inference",
    ]
    assert plan.ascend_queries == response["ascend_queries"][:3]
    assert plan.vllm_recent_queries == response["vllm_recent_queries"]
    assert plan.vllm_historical_queries == response["vllm_historical_queries"]
    assert paper_search.get_plan_fallback_reason(plan) is None
    assert diagnostics["plannerFallbackReason"] is None
    assert len(calls) == 1


@pytest.mark.parametrize("failure", ["no_model", "exception"])
def test_planner_failure_reason_reaches_diagnostics_and_paper_coverage(
    model_factory, routing, failure
):
    def unavailable(_):
        raise httpx.ConnectError("offline planner failure")

    model, calls = model_factory(unavailable)
    if failure == "no_model":
        model = None
    question = "mixed prefill decode continuous batching"
    diagnostics = {}
    plan = paper_search.plan_research_query(
        question, model, Deadline(30), routing=routing, diagnostics=diagnostics
    )
    reason = diagnostics["plannerFallbackReason"]
    assert isinstance(reason, str) and reason.strip()
    assert paper_search.get_plan_fallback_reason(plan) == reason
    if failure == "no_model":
        assert reason == "model_unavailable"
    else:
        assert "planner_failed" in reason
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("planning must not fetch sources"))
    ) as client:
        state = _workflow(client, model, routing)
        state.query = question
        session = PaperSession(state, Deadline(60))
        assert session._plan_paper_search() == "search_recent_papers"
    assert session.coverage["plannerFallbackReason"] == reason
    assert paper_search.get_plan_fallback_reason(session.query_plan) == reason
    assert any(reason in note for note in session.retrieval_coverage.notes)
    assert len(calls) == (0 if failure == "no_model" else 2)


def test_fallback_plan_uses_distinct_multiword_serving_mechanisms():
    plan = paper_search._fallback_research_plan("mixed prefill decode continuous batching")
    channels = (
        plan.academic_classic_queries,
        plan.academic_recent_queries,
        plan.vllm_historical_queries,
        plan.vllm_recent_queries,
        plan.ascend_queries,
    )
    assert {
        "chunked prefill continuous batching",
        "mixed prefill decode batching",
        "prefill decode interference",
    } <= set(plan.academic_classic_queries)
    for terms in channels:
        assert terms
        for term in terms:
            words = term.casefold().split()
            assert len(words) >= 2
            assert len(words) == len(set(words))
            assert term not in {"prefill", "decoding", "batching"}
            assert "prefill decode decode" not in term.casefold()


@pytest.mark.parametrize(
    "identifier",
    [
        "https://doi.org/10.1109/micro50266.2020.00073",
        "2020.00073",
        "https://doi.org/10.1145/3620665.3640421",
        "0501.12345",
    ],
)
def test_arxiv_identity_rejects_doi_tails_and_invalid_dates(identifier):
    assert paper_search._arxiv_base(identifier) is None
    assert paper_search._arxiv_base(identifier, allow_bare=True) is None
    work = {
        "id": "https://openalex.org/W700",
        "title": "Token scheduling without a verified arXiv identity",
        "ids": {"arxiv": identifier},
        "doi": identifier,
        "primary_location": {"landing_page_url": identifier},
        "best_oa_location": {"pdf_url": identifier},
    }
    paper = paper_search._openalex_paper(work)
    assert paper is not None and paper["arxivId"] is None
    assert paper["id"] == "openalex-W700" and paper["url"] == identifier
    assert "arxiv.org" not in paper["pdfUrl"]
    assert paper_search._openalex_paper({**work, "id": None}) is None


@pytest.mark.parametrize(
    "identifier,allow_bare,expected",
    [
        ("https://arxiv.org/abs/2401.09670v2", False, "2401.09670"),
        ("https://doi.org/10.48550/arXiv.2410.18038", False, "2410.18038"),
        ("arXiv:2302.07863", False, "2302.07863"),
        ("2401.09670", True, "2401.09670"),
    ],
)
def test_arxiv_identity_accepts_trusted_prefixes_and_opt_in_bare_ids(
    identifier, allow_bare, expected
):
    assert paper_search._arxiv_base(identifier, allow_bare=allow_bare) == expected
    if allow_bare:
        assert paper_search._arxiv_base(identifier) is None
    work = {
        "id": "https://openalex.org/W701",
        "title": "Token scheduling with a verified arXiv identity",
        "ids": {"arxiv": identifier} if allow_bare else {},
        "doi": None if allow_bare else identifier,
    }
    paper = paper_search._openalex_paper(work)
    assert paper["arxivId"] == expected and paper["id"] == f"arxiv-{expected}"
    assert paper["url"] == f"https://arxiv.org/abs/{expected}"
    assert paper["pdfUrl"] == f"https://arxiv.org/pdf/{expected}.pdf"


@pytest.mark.parametrize("failure", ["timeout", "http_503"])
def test_recent_openalex_fallback_runs_despite_sufficient_classic_papers(routing, failure):
    classics = [_work(_paper(n, period="classic")) for n in range(1, 7)]
    recent = [_work(_paper(n), year=2026) for n in (101, 102)]
    for work in classics:
        work["publication_date"] = "2025-01-10"
    for work in recent:
        work["publication_date"] = "2026-11-10"
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.host == "api.openalex.org":
            is_recent = request.url.params.get("sort") == "publication_date:desc"
            return httpx.Response(
                200, json={"results": [*recent, classics[0]] if is_recent else classics}
            )
        if request.url.host == "api.semanticscholar.org":
            return httpx.Response(200, json={"data": []})
        assert request.url.host == "export.arxiv.org"
        if failure == "timeout":
            raise httpx.ReadTimeout("offline arXiv timeout", request=request)
        return httpx.Response(503)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        state = _workflow(client, None, routing, plan=_plan())
        session = PaperSession(state, Deadline(60))
        # Populate the classic channel first: its success must never mask recent failure.
        assert session._search_background_papers() == "triage_papers"
        assert session.retrieval_coverage.academic_classic_fetched == 6
        assert session._search_recent_papers() == "search_accepted_venue_papers"
    arxiv_receipts = [
        r for r in session.coverage["queries"] if r["source"] == "arXiv" and r["period"] == "recent"
    ]
    assert len(arxiv_receipts) == len(session.query_plan.academic_recent_queries)
    assert all(r["period"] == "recent" and r["returned"] == 0 for r in arxiv_receipts)
    error_type = "ReadTimeout" if failure == "timeout" else "HTTPStatusError"
    assert all(r["diagnostic"]["errorType"] == error_type for r in arxiv_receipts)
    recovered = session._fetched["recent"]
    assert len(recovered) == session.retrieval_coverage.academic_recent_fetched == 3
    assert {p["arxivId"] for p in recovered} == {"2611.10101", "2611.10102", "2611.10001"}
    assert all(
        p["period"] == "recent" and p["sourceOrigin"] == "openalex_recent" for p in recovered
    )
    fallback_receipts = [
        r for r in session.coverage["queries"] if r.get("track") == "recent_fallback"
    ]
    fallback_requests = [
        r
        for r in requests
        if r.url.host == "api.openalex.org" and r.url.params.get("sort") == "publication_date:desc"
    ]
    assert 1 <= len(fallback_requests) == len(fallback_receipts) <= 4
    for request, receipt in zip(fallback_requests, fallback_receipts, strict=True):
        assert request.url.params["filter"] == "has_abstract:true"
        assert int(request.url.params["per-page"]) <= 25
        assert receipt["source"] == "OpenAlex" and receipt["period"] == "recent"
        assert receipt["status"] == "complete" and receipt["returned"] == 3
        assert receipt["dateField"] is None and not receipt["windowWidened"]


@pytest.mark.parametrize("identifier", ["ids", "doi", "landing"])
def test_openalex_reconstructs_metadata_and_prioritizes_systems_over_medical(identifier):
    paper = _paper()
    work = _work(paper, citations=700)
    work["ids"] = {}
    work["primary_location"].pop("landing_page_url")
    if identifier == "ids":
        work["ids"]["arxiv"] = "https://arxiv.org/abs/2611.10001v4"
    elif identifier == "doi":
        work["doi"] = "https://doi.org/10.48550/arXiv.2611.10001"
    else:
        work["primary_location"]["landing_page_url"] = "https://arxiv.org/abs/2611.10001v3"
    medical = {
        **_work(_paper(9), citations=50000),
        "title": "Medical trial scheduling",
        "abstract_inverted_index": {"medical": [0], "trial": [1]},
        "ids": {},
    }
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.host == "api.openalex.org"
        return httpx.Response(200, json={"results": [medical, work]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipts = paper_search.search_openalex_papers(
            client,
            ["token scheduling efficient serving", "token scheduling efficient serving"],
            Deadline(30),
        )
    result = rows[0]
    assert result["arxivId"] == paper["arxivId"]
    assert result["summary"] == paper["summary"] == result["abstract"]
    assert result["authors"] == ["Fixture Author"]
    assert result["venueOrYear"] == "SOSP 2025" and result["citationCount"] == 700
    assert result["pdfUrl"] == paper["pdfUrl"]
    assert result["publishedAt"] == "2025-01-01T00:00:00Z"
    assert rows[1]["citationCount"] == 50000
    assert len(requests) == len(receipts) == 2
    assert {request.url.params.get("sort") for request in requests} == {
        "cited_by_count:desc",
        None,
    }
    assert {receipt["track"] for receipt in receipts} == {"high_citation", "relevance"}
    assert all(receipt["status"] == "complete" for receipt in receipts)


def test_classic_search_runs_fifth_query_on_both_tracks_and_ranks_foundations_first():
    plan = _plan().model_copy(
        update={
            "academic_classic_queries": [
                "token scheduling",
                "continuous batching",
                "paged attention",
                "graph replay",
                "mixture of experts routing",
            ]
        }
    )
    foundation = {
        **_paper(1, period="classic"),
        "title": "Foundational Systems for Language Model Serving",
        "summary": "Token scheduling enables iteration-level batching in model serving.",
    }
    incidental = {
        **_paper(2),
        "title": "Token scheduling",
        "summary": "A brief incidental keyword note.",
    }
    medical = {
        **_paper(3),
        "title": "Clinical efficacy in cardiovascular disease",
        "summary": "Patient outcomes after randomized medical treatment.",
    }
    works = [
        _work(medical, citations=50000),
        _work(incidental, citations=0),
        _work(foundation, citations=4500, year=2018),
    ]
    requests = []

    def handle(request):
        requests.append((request.url.params["search"], request.url.params.get("sort")))
        return httpx.Response(200, json={"results": works})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipts = paper_search.search_openalex_papers(
            client, plan.academic_classic_queries, Deadline(30)
        )
    assert Counter(requests) == Counter(
        (term, sort)
        for term in plan.academic_classic_queries
        for sort in ("cited_by_count:desc", None)
    )
    assert len(receipts) == 10 and all(row["status"] == "complete" for row in receipts)
    expected = [foundation["id"], incidental["id"]]
    assert [row["id"] for row in rows] == expected
    assert [
        row["id"] for row in paper_search._rank_papers(list(reversed(rows)), ["token scheduling"])
    ] == expected
    assert medical["arxivId"] not in {row.get("arxivId") for row in rows}


@pytest.mark.parametrize(
    "text,groups",
    [
        (
            "token scheduling for language model serving",
            [["token scheduling"], ["language model serving"]],
        ),
        (
            "paged attention with efficient memory management",
            [["paged attention"], ["efficient memory management"]],
        ),
        (
            "distributed inference token budget admission control",
            [["distributed inference token"], ["budget admission control"]],
        ),
    ],
)
def test_long_academic_queries_keep_natural_groups_and_query_tail(text, groups):
    specs = paper_search._v2_specs([text])
    assert len(specs) == 1 and isinstance(specs[0], paper_search.QuerySpec)
    assert specs[0].groups == groups
    assert text.split()[-1] in specs[0].groups[-1][0].split()


@pytest.mark.parametrize("favor_classics", [True, False])
def test_fulltext_selection_protects_foundations_and_recent_niche_routes(routing, favor_classics):
    classics = [_paper(n, period="classic") for n in range(1, 7)]
    recent = [_paper(n) for n in range(7, 12)]
    for paper in classics:
        paper["citationCount"] = 10000 if favor_classics else 100
        paper["triage"]["routeHint"] = "foundation-" + paper["arxivId"]
    for paper in recent:
        paper["citationCount"] = 0 if favor_classics else 100000
        paper["triage"]["routeHint"] = "niche-" + paper["arxivId"]
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("selection is local"))
    ) as client:
        session = PaperSession(
            _workflow(client, None, routing, plan=_plan()), Deadline(30), uncapped=False
        )
        session.papers = [*recent, *classics]
        session.next_action = "select_paper_full_texts"
        assert session.step("select_paper_full_texts") == "fetch_paper_full_text"
    selected = session._selected
    assert len(selected) == len({paper["id"] for paper in selected}) == 6
    counts = Counter(paper["period"] for paper in selected)
    assert counts == {"classic": 4 if favor_classics else 3, "recent": 2 if favor_classics else 3}
    assert session.coverage["selectedFullTextIds"] == [paper["id"] for paper in selected]
    assert session._reserve[0]["period"] == "classic"


@pytest.mark.parametrize(
    "date,year,expected",
    [
        (None, 2024, "2024-01-01T00:00:00Z"),
        ("invalid", 2023, "2023-01-01T00:00:00Z"),
        (None, None, ""),
        (None, "2025", ""),
        ("2025-06-02", 2024, "2025-06-02T00:00:00Z"),
    ],
)
def test_openalex_timestamp_is_always_a_sortable_string(date, year, expected):
    work = _work(_paper(), year=year)
    work["publication_date"] = date
    assert paper_search._openalex_paper(work)["publishedAt"] == expected


@pytest.mark.parametrize(
    "year,expected", [(2024, "2024-01-01T00:00:00Z"), (None, ""), ("2024", ""), (True, "")]
)
def test_semantic_scholar_supplement_has_arxiv_citations_and_timestamp(year, expected):
    data = {
        "data": [
            {
                "title": "Token scheduling for serving",
                "year": year,
                "externalIds": {"ArXiv": "2401.12345v2"},
                "citationCount": 321,
                "venue": "OSDI",
                "abstract": METHOD,
                "openAccessPdf": {"url": "https://papers.example.org/paper.pdf"},
            }
        ]
    }

    def handle(request):
        assert request.url.host == "api.semanticscholar.org"
        assert request.url.path == "/graph/v1/paper/search"
        assert request.url.params["query"] == "token scheduling"
        assert set(request.url.params["fields"].split(",")) == {
            "title",
            "abstract",
            "authors",
            "year",
            "venue",
            "citationCount",
            "externalIds",
            "openAccessPdf",
            "url",
        }
        return httpx.Response(200, json=data)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipts = paper_search.search_semantic_scholar_papers(
            client,
            ["token scheduling"],
            Deadline(30),
        )
    assert rows[0]["arxivId"] == "2401.12345" and rows[0]["citationCount"] == 321
    assert rows[0]["publishedAt"] == expected
    assert rows[0]["venue"] == "OSDI" and receipts[0]["status"] == "complete"
    assert rows[0]["sourceOrigin"] == "semantic_scholar"
    assert rows[0]["venueName"] == ("OSDI 2024" if type(year) is int else "OSDI")
    assert rows[0]["venueTier"] == "ccf_a" and rows[0]["publicationStatus"] == "accepted"


def test_semantic_scholar_429_stops_immediately_without_sleep_retry_or_error(monkeypatch):
    calls = []
    monkeypatch.setattr(paper_search.time, "sleep", lambda seconds: pytest.fail("unexpected sleep"))

    def handle(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "3600"})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipts = paper_search.search_semantic_scholar_papers(
            client,
            ["token scheduling", "MoE quantization"],
            Deadline(30),
        )
    assert rows == [] and len(calls) == len(receipts) == 1
    assert receipts[0]["status"] == "rate_limited" and receipts[0]["returned"] == 0


def test_dual_track_retrieval_deduplicates_arxiv_versions_and_normalized_titles():
    classic, recent = _paper(1, period="classic"), _paper(2)
    classic["publishedAt"] = "2024-01-01T00:00:00Z"
    recent["title"] = classic["title"].upper().replace(" ", " - ")
    plan = _plan()
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.host == "api.openalex.org":
            return httpx.Response(200, json={"results": [_work(classic, citations=300, year=2024)]})
        if request.url.host == "api.semanticscholar.org":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "title": classic["title"],
                            "abstract": METHOD,
                            "year": 2024,
                            "venue": "SOSP",
                            "externalIds": {"ArXiv": classic["arxivId"] + "v7"},
                            "citationCount": 900,
                        }
                    ]
                },
            )
        assert request.url.host == "export.arxiv.org"
        background = "199101010000" in request.url.params["search_query"]
        return httpx.Response(200, content=_atom([classic] if background else [recent, recent]))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        old, receipts = paper_search.search_classic_papers(
            client, plan, START, END, Deadline(60), enable_semantic_scholar=True
        )
        new, recent_receipts = paper_search.search_recent_papers_v2(
            client, plan, START, END, Deadline(60)
        )
    assert len(old) == len(new) == 1
    combined = paper_search._dedupe_papers([*old, *new])
    assert len(combined) == 1
    assert combined[0]["citationCount"] == 900 and combined[0]["venueName"] == "SOSP 2024"
    assert combined[0]["venueTier"] == "ccf_a" and combined[0]["publicationStatus"] == "accepted"
    assert combined[0]["period"] == "recent"
    assert set(combined[0]["sourceOrigins"]) >= {"openalex", "semantic_scholar", "arxiv"}
    assert receipts and recent_receipts and requests


def test_triage_batches_really_overlap_on_fast_tier_and_fail_locally(model_factory, routing):
    papers = [_paper(number) for number in range(6)]
    barrier = Barrier(3, timeout=2)
    threads = set()
    lock = Lock()

    def answer(data):
        with lock:
            threads.add(get_ident())
            initial = len(calls) <= 3
        if initial:
            barrier.wait()
        if data["papers"][0]["sourceId"] == papers[2]["id"]:
            return httpx.Response(500)
        return {
            "decisions": [
                {
                    "sourceId": paper["sourceId"],
                    "relevance": "direct",
                    "priority": 1,
                    "routeHint": "token-scheduling",
                    "oneLineNote": "直接调整调度预算。",
                    "reason": "摘要描述了调度。",
                }
                for paper in data["papers"]
            ]
        }

    model, calls = model_factory(answer)
    decisions = paper_search.triage_papers_v2(
        "token scheduling",
        _plan(),
        papers,
        model,
        Deadline(30),
        routing=routing,
        batch_size=2,
        max_workers=3,
    )
    assert len(threads) == 3 and len(calls) == 6
    assert {tier for tier, _ in calls} == {"glm-5.3-flash"}
    assert [row["sourceId"] for row in decisions] == [paper["id"] for paper in papers]
    assert decisions[0]["priority"] == 1 and decisions[2]["priority"] != 1
    for row in decisions:
        assert row["relevance"] in {"direct", "related", "excluded", "pending"}
        assert 1 <= row["priority"] <= 5 and row["routeHint"] and row["oneLineNote"]
    assert decisions[2]["triageMethod"] == "pending"
    assert decisions[3]["triageMethod"] == "llm"
    fallback = paper_search.triage_papers_v2(
        "token scheduling", _plan(), papers, None, Deadline(30)
    )
    assert len(fallback) == len(papers) and all(row["reason"] for row in fallback)


def _pdf_bytes(paper):
    writer = PdfWriter()
    writer.add_metadata({"/Title": paper["title"]})
    font = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    page = writer.add_blank_page(width=612, height=792)
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        }
    )
    lines = [f"BT /F1 16 Tf 50 750 Td ({paper['title']}) Tj ET"]
    for index in range(12):
        lines.append(f"BT /F1 10 Tf 50 {720 - index * 15} Td ({METHOD}) Tj ET")
    stream = DecodedStreamObject()
    stream.set_data("\n".join(lines).encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.fixture
def inline_pdf_parser(monkeypatch):
    # Exercise the real PDF parser without a Windows subprocess per tiny fixture.
    # Worker isolation and its deadlines have separate full-text regression tests.
    monkeypatch.setattr(
        paper_fulltext,
        "_parse_pdf",
        lambda raw, paper, pinned, budget: paper_fulltext._pdf_document(
            raw,
            paper,
            pinned,
            paper_fulltext._limits(),
        ),
    )


@pytest.mark.parametrize("version", ["v2", None])
def test_fulltext_fetches_canonical_pinned_and_unversioned_arxiv_html(version):
    paper = _paper(version=version)
    requests = []

    def handle(request):
        requests.append(request)
        assert "authorization" not in request.headers and "cookie" not in request.headers
        return httpx.Response(
            200, content=_html_paper(paper), headers={"Content-Type": "text/html"}
        )

    with httpx.Client(
        transport=httpx.MockTransport(handle),
        auth=("private", "password"),
        headers={"Cookie": "private=session"},
    ) as client:
        result = paper_fulltext.fetch_paper_full_text_v2(client, paper, Deadline(30))
    assert result["status"] == "available" and result["identityVerified"]
    assert result["coverage"] == "complete" and result["format"] == "html"
    assert [str(request.url) for request in requests] == [
        f"https://arxiv.org/html/{paper['arxivId']}{version or ''}",
    ]


@pytest.mark.usefixtures("inline_pdf_parser")
@pytest.mark.parametrize("external", [False, True])
def test_unversioned_arxiv_pdf_fallback_and_public_oa_pdf(external):
    paper = _paper(version=None)
    if external:
        paper.update(arxivId=None, pdfUrl="https://papers.example.org/paper.pdf")
    requests = []

    def handle(request):
        requests.append(request)
        assert "authorization" not in request.headers and "cookie" not in request.headers
        if "/html/" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(
            200, content=_pdf_bytes(paper), headers={"Content-Type": "application/pdf"}
        )

    with httpx.Client(
        transport=httpx.MockTransport(handle),
        auth=("private", "password"),
        cookies={"session": "private"},
    ) as client:
        result = paper_fulltext.fetch_paper_full_text_v2(client, paper, Deadline(30))
    assert result["status"] == "available", result
    assert result["identityVerified"] and result["format"] == "pdf"
    assert result["identity"]["method"] == "title"
    expected = (
        [paper["pdfUrl"]]
        if external
        else [
            f"https://arxiv.org/html/{paper['arxivId']}",
            f"https://arxiv.org/pdf/{paper['arxivId']}.pdf",
        ]
    )
    assert [str(request.url) for request in requests] == expected


@pytest.mark.parametrize(
    "url",
    [
        "http://papers.example.org/paper.pdf",
        "https://localhost/paper.pdf",
        "https://127.0.0.1/paper.pdf",
        "https://10.0.0.1/paper.pdf",
        "https://172.16.0.2/paper.pdf",
        "https://192.168.1.1/paper.pdf",
        "https://[::1]/paper.pdf",
        "https://user:password@papers.example.org/paper.pdf",
    ],
)
def test_fulltext_rejects_unsafe_oa_urls_before_any_request(url):
    paper = _paper()
    paper.update(arxivId=None, pdfUrl=url)
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda request: pytest.fail(f"unsafe URL was requested: {request.url}"),
        )
    ) as client:
        result = paper_fulltext.fetch_paper_full_text_v2(client, paper, Deadline(30))
    assert result["status"] == "unavailable" and result["blocks"] == []
    assert result["attempts"] == []


def test_oa_redirect_cannot_reach_private_destination_or_leak_credentials():
    paper = {**_paper(), "arxivId": None, "pdfUrl": "https://papers.example.org/paper.pdf"}
    calls = []

    def handle(request):
        calls.append(request)
        assert request.url.host == "papers.example.org"
        assert "authorization" not in request.headers and "cookie" not in request.headers
        return httpx.Response(302, headers={"Location": "https://127.0.0.1/private.pdf"})

    with httpx.Client(
        transport=httpx.MockTransport(handle),
        auth=("private", "password"),
        cookies={"session": "private"},
    ) as client:
        result = paper_fulltext.fetch_paper_full_text_v2(client, paper, Deadline(30))
    assert result["status"] == "unavailable" and result["failureReason"] == "unsafe_redirect"
    assert len(calls) == 1


def test_parallel_fulltext_failure_is_abstract_only_and_reserves_backfill_six():
    papers = [_paper(number) for number in range(1, 9)]
    by_base = {paper["arxivId"]: paper for paper in papers}
    initial_threads = set()
    seen = []
    lock = Lock()

    def handle(request):
        base = re.search(r"2611\.\d{5}", request.url.path)[0]
        with lock:
            seen.append(base)
            position = len(seen)
            if position <= 4:
                initial_threads.add(get_ident())
        if base == papers[4]["arxivId"]:
            return httpx.Response(404)
        if base == papers[5]["arxivId"]:
            raise RuntimeError("isolated downloader failure")
        return httpx.Response(
            200, content=_html_paper(by_base[base]), headers={"Content-Type": "text/html"}
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        results = paper_fulltext.fetch_full_texts_parallel(
            client,
            papers[:6],
            Deadline(60),
            reserve_papers=[*papers[6:], papers[0]],
            target_count=6,
            max_workers=4,
        )
    assert initial_threads and len(results) == 8
    assert sum(result["status"] == "available" for result in results.values()) == 6
    assert {paper["id"] for paper in papers[6:]} <= results.keys()
    for paper in papers[4:6]:
        assert paper["fullText"]["status"] == "unavailable"
        card = paper_reading.read_paper_card_v2(
            paper, "token scheduling", _plan(), None, Deadline(30)
        )
        assert card.read_depth == "abstract_only"
    assert all(paper["fullText"] is results[paper["id"]] for paper in papers)


@pytest.mark.parametrize(
    "order",
    [
        ("Limitations", "Evaluation", "Method", "Introduction"),
        ("Evaluation", "Introduction", "Limitations", "Method"),
    ],
)
def test_legacy_paper_card_binds_fields_by_semantics_independent_of_ref_order(order):
    passages = {
        "Introduction": INTRO,
        "Method": METHOD,
        "Evaluation": EVALUATION + " Latency decreased by 29.6%.",
        "Limitations": "Ascend validation remains outside the evaluated workload.",
    }
    refs = [
        {
            "ref_id": f"e-{section.lower()}",
            "block_id": f"paper:{section.lower()}",
            "section": section,
            "quote_excerpt": passages[section],
        }
        for section in order
    ]
    data = _paper_card_data(paper_reading._card_metadata(_paper()), refs=refs)
    data["effects_and_limits"].update(
        performance_summary="延迟降低 29.6%。",
        limitations="Ascend validation 尚未完成。",
    )
    card = PaperReadingCard.model_validate(data)
    legacy = paper_reading.paper_card_to_legacy_reading_card(card)
    expected = {
        "problem": "Introduction",
        "method": "Method",
        "conditions": "Evaluation",
        "limitations": "Limitations",
    }
    assert {row["field"]: row["blockId"] for row in legacy["support"]} == {
        field: f"paper:{section.lower()}" for field, section in expected.items()
    }
    assert all(row["quote"] == passages[expected[row["field"]]] for row in legacy["support"])
    assert legacy["findings"] == [
        {
            "claim": card.effects_and_limits.performance_summary,
            "blockId": "paper:evaluation",
            "quote": passages["Evaluation"],
        }
    ]
    assert [ref.section for ref in card.evidence_refs] == list(order)


@pytest.mark.parametrize(
    "percentage,should_warn",
    [("42%", True), ("29.6%", False), ("约 30%", False), ("34.6%", False), ("34.7%", True)],
)
def test_arithmetic_audit_warns_without_discarding_valid_paper_card(
    model_factory, routing, percentage, should_warn
):
    claim = f"151.8s → 106.8s，降低 {percentage}"
    findings = paper_reading.audit_arithmetic_consistency(claim)
    assert bool(findings) is should_warn
    if should_warn:
        assert len(findings) == 1
        finding = findings[0]
        assert (finding["from_val"], finding["to_val"]) == (151.8, 106.8)
        assert finding["actual_pct"] == pytest.approx(29.6, abs=0.05)
        assert finding["diff_pp"] > 5
        assert "算术一致性核验提示" in finding["note"] and "29.6%" in finding["note"]
    paper = _paper(fulltext=True)
    paper["fullText"]["blocks"][-1]["text"] += " Timing changed from 151.8s to 106.8s."

    def answer(data):
        result = _paper_answer(data)
        result["effects_and_limits"]["performance_summary"] = claim
        return result

    model, calls = model_factory(answer)
    card = paper_reading.read_paper_card_v2(
        paper, "token scheduling", _plan(), model, Deadline(30), routing=routing
    )
    assert isinstance(card, PaperReadingCard) and card.read_depth == "fulltext"
    assert card.paper_id == paper["id"] and card.evidence_refs
    assert card.effects_and_limits.performance_summary == claim
    assert "尚未在 Ascend 设备上复现。" in card.effects_and_limits.limitations
    assert ("算术一致性核验提示" in card.effects_and_limits.limitations) is should_warn
    if should_warn:
        assert findings[0]["note"] in card.effects_and_limits.limitations
    assert len(calls) == 1


def test_cross_section_paper_card_cleans_artifacts_and_binds_real_evidence(model_factory, routing):
    paper = _paper(fulltext=True)
    dump = (
        "English source evidence describes scheduling and must stay outside the narrative. " * 6
    ).strip()
    paper["fullText"]["blocks"].append({"id": "B004", "section": "Limitations", "text": dump})

    def answer(data):
        assert all(
            section in data["passages"] for section in ("Introduction", "Method", "Evaluation")
        )
        assert data["readingScope"]["fulltextVerified"]
        card = _paper_answer(data)
        card["method"]["key_idea"] += " B003–B004 |---|---| " + dump
        card["evidence_refs"].append(
            {
                "ref_id": "raw-quote",
                "section": "Limitations",
                "block_id": "4",
                "quote_excerpt": dump,
            }
        )
        return card

    model, calls = model_factory(answer)
    card = paper_reading.read_paper_card_v2(
        paper, "token scheduling", _plan(), model, Deadline(30), routing=routing, card_index=7
    )
    assert isinstance(card, PaperReadingCard) and card.read_depth == "fulltext"
    assert validate_card_prose(card) == []
    assert "B200 GPU" in card.effects_and_limits.experimental_conditions
    prose = json.dumps(
        {key: value for key, value in card.model_dump().items() if key != "evidence_refs"}
    )
    assert not re.search(r"B00[34]|\|---\|", prose) and dump not in prose
    assert all(
        value.strip()
        for group in (card.problem, card.method, card.effects_and_limits)
        for name, value in group.model_dump().items()
        if isinstance(value, str) and name != "engineering_applicability"
    )
    assert all(
        value.strip()
        for point in card.method.design_points
        for value in point.model_dump().values()
    )
    assert card.effects_and_limits.engineering_applicability or (
        card.vllm_relation and card.ascend_relevance
    )
    assert {ref.section for ref in card.evidence_refs} >= {"Introduction", "Method", "Evaluation"}
    assert all(
        ref.source_id == paper["id"]
        and ref.source_url == paper["url"]
        and ref.ref_id.startswith("P7-E")
        and len(ref.quote_excerpt) <= 360
        for ref in card.evidence_refs
    )
    assert {tier for tier, _ in calls} == {"glm-5.3"}


@pytest.mark.parametrize("artifact", ["B003–B004", "|---|---|", "quote"])
def test_card_validator_blocks_prose_leaks_but_keeps_gpu_names(artifact):
    paper = _paper(fulltext=True)
    dump = "This English quote is source evidence, not a narrative explanation. " * 7
    card = PaperReadingCard.model_validate(
        _paper_card_data(
            paper_reading._card_metadata(paper),
            refs=[{"ref_id": "e1", "section": "Method", "quote_excerpt": dump}],
        )
    )
    assert validate_card_prose(card) == []
    dirty = card.model_copy(deep=True)
    dirty.method.key_idea = dump if artifact == "quote" else artifact
    assert validate_card_prose(dirty)
    cleaned = paper_reading._clean_v2_card(card)
    assert "B200 GPU" in cleaned.effects_and_limits.experimental_conditions


def test_prose_cleanup_preserves_gpu_models_and_strips_only_block_aliases():
    cleaned = paper_reading.strip_prose_artifacts(
        "在 B200/B300 和 B100 上测试，GB200 提升 2x（见 B003–B004）"
    )
    assert all(model in cleaned for model in ("B200/B300", "B100", "GB200", "2x"))
    assert "B003" not in cleaned and "B004" not in cleaned


@pytest.mark.parametrize(
    "quote", ["latency falls by half", "2x", "Latency improves by 2x on B200 GPUs."]
)
def test_valid_passage_backfills_paraphrased_short_or_unicode_metric_quotes(
    model_factory, routing, quote
):
    paper = _paper(fulltext=True)
    passage = "Latency improves by 2× on B200 GPUs. Model and workload are fixed."
    paper["fullText"]["blocks"][2]["text"] = passage

    def answer(data):
        result = _paper_answer(data)
        ref = next(ref for ref in result["evidence_refs"] if ref["section"] == "Evaluation")
        ref.update(quote_excerpt=quote, metrics=["2x", "9001 ms"])
        return result

    model, calls = model_factory(answer)
    card = paper_reading.read_paper_card_v2(
        paper, "token scheduling", _plan(), model, Deadline(30), routing=routing
    )
    ref = next(ref for ref in card.evidence_refs if ref.section == "Evaluation")
    expected = "Latency improves by 2× on B200 GPUs." if quote.startswith("Latency") else passage
    assert ref.quote_excerpt == expected and ref.quote_excerpt in passage
    assert ref.block_id == paper["fullText"]["blocks"][2]["id"]
    assert ref.metrics == ["2x"] and validate_card_prose(card) == []
    assert len(calls) == 1


@pytest.mark.parametrize("repair", [True, False])
def test_structured_paper_error_preserves_draft_and_field_diagnostics_for_one_revision(
    model_factory, routing, repair
):
    paper = _paper(fulltext=True)
    drafts = []

    def answer(data):
        result = _paper_answer(data)
        if not data["issues"] or not repair:
            result["evidence_refs"][0].update(
                block_id="999", quote_excerpt="No supplied passage contains this invented claim."
            )
        if data["issues"]:
            assert data["previousCard"] == drafts[0]
            assert [json.loads(issue) for issue in data["issues"]] == [detail]
        else:
            drafts.append(PaperReadingCard.model_validate(result).model_dump(mode="json"))
        return result

    model, calls = model_factory(answer)
    with pytest.raises(paper_reading.PaperEvidenceError) as caught:
        paper_reading.read_paper_card_v2(
            paper, "token scheduling", _plan(), model, Deadline(30), routing=routing
        )
    error = caught.value
    detail = error.to_diagnostic()
    assert error.code == "unknown_block_id" and error.field == "evidence_refs"
    assert error.ref_index == 0 and error.block_id == "999" and error.reason
    assert error.draft == drafts[0] and error.json_valid is True
    assert detail == {
        "code": error.code,
        "field": error.field,
        "ref_index": error.ref_index,
        "block_id": error.block_id,
        "reason": error.reason,
    }
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("reading is local"))
    ) as client:
        session = PaperSession(_workflow(client, model, routing, plan=_plan()), Deadline(60))
        session.papers = session._read_targets = [paper]
        session.next_action = "assemble_paper_card"
        assert session.step("assemble_paper_card") == "review_paper_card"
        assert session.review_receipt["jsonValidCount"] == 1
        assert session.review_receipt["cardsAcceptedCount"] == 0
        diagnostic = session.coverage["diagnostics"][0]
        assert diagnostic["failed_draft"] == error.draft
        assert diagnostic["issues"] == [json.dumps(detail, ensure_ascii=False)]
        actions = _steps(session, "collect_evidence")
    assert len(calls) == 3 and actions.count("revise_paper_card") == 1
    assert len(session.paper_cards) == int(repair)
    expected = {"jsonValidCount": 2, "cardsAcceptedCount": int(repair)}
    assert session.coverage["readingStats"] == expected
    assert {key: session.review_receipt[key] for key in expected} == expected


def test_paper_cards_parallel_use_reader_tier_and_isolate_one_bad_citation(model_factory, routing):
    papers = [_paper(number, fulltext=True) for number in range(6)]
    barrier = Barrier(3, timeout=2)
    threads = set()
    lock = Lock()
    count = 0

    def answer(data):
        nonlocal count
        with lock:
            count += 1
            position = count
            threads.add(get_ident())
        if position <= 3:
            barrier.wait()
        result = _paper_answer(data)
        if data["paper"]["paper_id"] == papers[2]["id"]:
            result["evidence_refs"][0]["block_id"] = "999"
            result["evidence_refs"][0]["quote_excerpt"] = (
                "Fabricated evidence is not present in any passage."
            )
        return result

    model, calls = model_factory(answer)
    cards, diagnostics = paper_reading.read_paper_cards_parallel(
        papers,
        "token scheduling",
        _plan(),
        model,
        Deadline(30),
        routing=routing,
        max_workers=3,
    )
    assert len(threads) == 3 and len(calls) == 6
    assert [card.paper_id for card in cards] == [
        paper["id"] for index, paper in enumerate(papers) if index != 2
    ]
    assert all(validate_card_prose(card) == [] and card.read_depth == "fulltext" for card in cards)
    assert diagnostics[0]["paper_id"] == papers[2]["id"] and len(diagnostics) == 1
    assert diagnostics[0]["code"] == "unknown_block_id"
    assert diagnostics[0]["block_id"] == "999"
    assert {tier for tier, _ in calls} == {"glm-5.3"}


def test_unread_index_is_compact_deduplicated_and_omits_english_abstracts():
    papers = [_paper(number) for number in range(4)]
    long_abstract = "An extremely long English abstract that is not reader prose. " * 100
    for paper in papers:
        paper["summary"] = long_abstract
        paper["triage"]["oneLineNote"] = "B003–B004 " + "描述相关调度机制。" * 50
    papers[2]["triage"]["relevance"] = "excluded"
    items = paper_reading.build_unread_paper_index([*papers, papers[1]], {papers[0]["id"]})
    assert [item.paper_id for item in items] == [papers[1]["id"], papers[3]["id"]]
    assert all(
        isinstance(item, UnreadPaperIndexItem) and len(item.one_line_note) <= 160 for item in items
    )
    serialized = json.dumps([item.model_dump() for item in items])
    assert long_abstract[:200] not in serialized and "summary" not in serialized
    assert "B003" not in serialized and "B004" not in serialized


def _paper_http_handler():
    classic = [_paper(number, period="classic", version=None) for number in range(1, 7)]
    recent = [_paper(number) for number in range(7, 11)]
    by_base = {paper["arxivId"]: paper for paper in [*classic, *recent]}

    def handle(request):
        if request.url.host == "api.openalex.org":
            return httpx.Response(200, json={"results": [_work(paper) for paper in classic]})
        if request.url.host == "api.crossref.org":
            return httpx.Response(200, json={"message": {"items": []}})
        if request.url.host == "api.semanticscholar.org":
            return httpx.Response(200, json={"data": []})
        if request.url.host == "export.arxiv.org":
            return httpx.Response(200, content=_atom(recent))
        assert request.url.host == "arxiv.org" and "/html/" in request.url.path
        base = re.search(r"2611\.\d{5}", request.url.path)[0]
        return httpx.Response(
            200, content=_html_paper(by_base[base]), headers={"Content-Type": "text/html"}
        )

    return handle


def _pipeline_answer(data):
    if "passages" in data:
        return _paper_answer(data)
    if "papers" in data:
        return {
            "decisions": [
                {
                    "sourceId": paper["sourceId"],
                    "relevance": "direct",
                    "priority": 1,
                    "routeHint": ROUTES[index % 2],
                    "oneLineNote": "可对照调度与量化设计。",
                    "reason": "机制相关。",
                }
                for index, paper in enumerate(data["papers"])
            ]
        }
    if "expectedPRIds" in data:
        return _pr_answer(data)
    if "pull_requests" in data:
        return {
            "decisions": [
                {"sourceId": row["id"], "relevance": "direct", "reason": "直接调整调度机制。"}
                for row in data["pull_requests"]
            ]
        }
    return _plan(data["query"], ascend=True).model_dump()


def test_paper_session_has_exact_fifteen_streamlined_actions():
    assert PAPER_ACTIONS == {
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
    assert len(PAPER_ACTIONS) == 15
    assert not {"read_paper_chunk", "draft_paper_finding"} & PAPER_ACTIONS


def test_paper_session_reads_ten_candidates_and_target_revises_once(model_factory, routing):
    dirty_id = None
    lock = Lock()
    barrier = Barrier(3, timeout=2)
    initial_reads = 0
    threads = set()

    def answer(data):
        nonlocal dirty_id, initial_reads
        if "passages" not in data:
            return _pipeline_answer(data)
        with lock:
            if dirty_id is None:
                dirty_id = data["paper"]["paper_id"]
            initial_reads += not bool(data["issues"])
            wait = not data["issues"] and initial_reads <= 3
            threads.add(get_ident())
        if wait:
            barrier.wait()
        result = _paper_answer(data)
        if data["paper"]["paper_id"] == dirty_id and not data["issues"]:
            # Cleaning empties this required section, forcing the targeted repair.
            result["method"]["key_idea"] = "B003–B004 |---|---|"
        return result

    model, calls = model_factory(answer)
    with httpx.Client(transport=httpx.MockTransport(_paper_http_handler())) as client:
        state = _workflow(client, model, routing)
        state.retrieval_coverage_summary.vllm_historical_fetched = 3
        session = PaperSession(state, Deadline(120), uncapped=False)
        actions = _steps(session, "collect_evidence")
    assert actions[:5] == [
        "plan_paper_search",
        "search_recent_papers",
        "search_accepted_venue_papers",
        "search_background_papers",
        "triage_papers",
    ]
    assert actions[-1] == "finish_papers" and actions.count("revise_paper_card") == 1
    assert actions.count("review_paper_card") == 2 and len(threads) >= 3
    assert len(session.papers) == 10 and len(session.paper_cards) == 6
    assert all(
        card.read_depth == "fulltext" and validate_card_prose(card) == []
        for card in session.paper_cards
    )
    assert session.query_plan is state.query_plan and session.paper_cards is state.paper_cards
    assert session.unread_paper_index is session.unread_papers is state.unread_papers
    assert (
        session.unread_paper_index is state.unread_paper_index and len(session.unread_papers) == 4
    )
    assert session.retrieval_coverage is state.retrieval_coverage_summary
    assert session.retrieval_coverage_summary.fulltext_read_count == 6
    assert session.retrieval_coverage.academic_classic_fetched == 10
    assert session.retrieval_coverage.academic_recent_fetched == 4
    assert session.retrieval_coverage.accepted_venue_papers == 6
    assert session.retrieval_coverage.ccf_a_papers_read == 4
    assert session.retrieval_coverage.vllm_historical_fetched == 3
    reading_calls = [data for tier, data in calls if "passages" in data]
    assert len(reading_calls) == 7
    revised = [data for data in reading_calls if data["issues"]]
    assert len(revised) == 1 and revised[0]["paper"]["paper_id"] == dirty_id
    assert (
        session.review_receipt["status"] == "approved" and session.coverage["status"] == "complete"
    )


@pytest.mark.parametrize(
    "body,sparse",
    [
        ("", True),
        ("Fix scheduler", True),
        (TEMPLATE, True),
        (TEMPLATE * 20, True),
        (DESCRIPTION, False),
    ],
)
def test_sparse_pr_detection_counts_substance_instead_of_template_length(body, sparse):
    assert is_sparse_or_template_pr_body(body) is sparse


def _enrichment_reply(request):
    if "/files" in request.url.path:
        return httpx.Response(
            200,
            json=[
                {
                    "filename": "vllm/v1/core/sched/scheduler.py",
                    "status": "modified",
                    "additions": 7,
                    "deletions": 2,
                    "patch": "@@\n+def schedule_tokens(request):\n+    preserve_decode(request)\n",
                }
            ],
        )
    assert "/comments" in request.url.path
    return httpx.Response(
        200,
        json=[
            {"user": {"login": "automation", "type": "Bot"}, "body": "BOT_ONLY benchmark passed"},
            {"user": {"login": "ci[bot]", "type": "User"}, "body": "LOGIN_BOT_ONLY tests passed"},
            {
                "user": {"login": "maintainer", "type": "User"},
                "author_association": "MEMBER",
                "body": "Scheduler tests preserve decode progress and mixed prefill admission. No latency benchmark was run.",
            },
        ],
    )


def test_sparse_pr_enrichment_fetches_files_and_human_discussion():
    source = _pr(summary=TEMPLATE)
    source.pop("changedFiles")
    requests = []

    def handle(request):
        requests.append(request)
        return _enrichment_reply(request)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        enriched = enrich_pr_evidence(client, source, deadline=Deadline(30))
    assert [request.url.path for request in requests] == [
        f"/repos/{CORE}/pulls/1/files",
        f"/repos/{CORE}/issues/1/comments",
    ]
    assert enriched["changedFiles"] == ["vllm/v1/core/sched/scheduler.py"]
    assert enriched["fileStats"][0]["additions"] == 7
    assert "schedule_tokens" in enriched["fileSummary"]
    assert "preserve_decode" in enriched["fileSummary"]
    assert "maintainer" in enriched["discussionHighlights"]
    assert "BOT_ONLY" not in enriched["enrichmentText"]
    assert enriched["summary"] == TEMPLATE and "changedFiles" not in source
    assert enriched["evidenceLevel"] != source["evidenceLevel"]


@pytest.mark.parametrize("status", [403, 429])
def test_pr_enrichment_rate_limit_is_silent_and_blocks_followup_calls(status, monkeypatch):
    requests = []
    monkeypatch.setattr(
        query.time, "sleep", lambda seconds: pytest.fail("unexpected rate-limit sleep")
    )

    def handle(request):
        requests.append(request)
        return httpx.Response(status, headers={"Retry-After": "3600"})

    source = _pr(summary=TEMPLATE)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        for original in (source, _pr(2)):
            enriched = enrich_pr_evidence(client, original, deadline=Deadline(30))
            assert all(enriched[key] == value for key, value in original.items())
            assert enriched["rateLimited"] and enriched["resetAt"]
            assert enriched["filesTruncated"]
    assert len(requests) == 1


@pytest.mark.parametrize(
    "repository,state,files,peer,expected",
    [
        (ASCEND, "merged", ["vllm_ascend/worker/model_runner.py"], False, "ascend_native"),
        (ASCEND, "open", ["vllm_ascend/worker/model_runner.py"], False, "ascend_pr_available"),
        (CORE, "merged", [], True, "ascend_pr_available"),
        (CORE, "merged", ["csrc/attention_kernel.cu"], False, "cuda_specific_needs_port"),
        (CORE, "merged", ["vllm/attention/flashinfer.py"], False, "cuda_specific_needs_port"),
        (CORE, "merged", ["csrc/quantization/cutlass.cu"], False, "cuda_specific_needs_port"),
        (CORE, "merged", ["vllm/v1/core/sched/scheduler.py"], False, "portable_framework"),
        (CORE, "open", [], False, "unverified"),
    ],
)
def test_ascend_inference_covers_all_five_applicability_classes(
    repository, state, files, peer, expected
):
    source = _pr(repository=repository, state=state)
    source.update(changedFiles=files, windowStart=START.isoformat())
    peers = (
        [
            {
                **_pr(9, repository=ASCEND, state="open"),
                "summary": "Port of https://github.com/vllm-project/vllm/pull/1",
            }
        ]
        if peer
        else []
    )
    result = infer_ascend_signals(source, ascend_prs=peers)
    assert result["ascend_applicability"] == expected
    assert result["ascend_evidence"] and result["hardware_dependency"]
    assert result["vllm_status"] == ("merged_recent" if state == "merged" else "open_pr")
    if peer:
        assert "#9" in result["ascend_evidence"]


@pytest.mark.parametrize(
    "files,summary,hardware",
    [
        (["csrc/attention.cu", "vllm/config/cache.py"], "CUDA graph execution changes.", "CUDA"),
        (["vllm/platforms/rocm.py", "vllm/config/model.py"], "ROCm HIP graph execution.", "ROCm"),
    ],
)
def test_mixed_framework_and_cuda_or_rocm_changes_require_ascend_port(files, summary, hardware):
    source = {**_pr(), "changedFiles": files, "summary": summary}
    signals = infer_ascend_signals(source)
    assert signals["ascend_applicability"] == "cuda_specific_needs_port"
    assert hardware in signals["hardware_dependency"]
    assert hardware in signals["ascend_evidence"]
    assert "vllm/config/" in signals["hardware_dependency"]


@pytest.mark.parametrize("repository", [CORE, ASCEND])
def test_compact_github_queries_strip_repository_noise_and_quote_only_known_bigrams(repository):
    redundant = "vllm vllm-ascend ascend" if repository == ASCEND else "vllm"
    queries = query._compact_github_queries(
        [f"repo:{repository} {redundant} token scheduler admission fairness"],
        1,
        repository=repository,
    )
    assert queries == ["token scheduler admission fairness"]
    assert query._compact_github_queries(
        [f"repo:{repository} {redundant} chunked prefill"], 1, repository=repository
    ) == ['"chunked prefill"']
    assert query._compact_github_queries(
        [f"repo:{repository} {redundant} chunked prefill reduces decode stalls"],
        1,
        repository=repository,
    ) == ['"chunked prefill" reduces decode stalls']


@pytest.mark.parametrize("repository", [CORE, ASCEND])
def test_github_qualifiers_are_stripped_before_planning_terms_and_live_query_compaction(repository):
    noisy = [
        f"repo:{ASCEND} is:pr is:merged prefill decode batching",
        f"repo:{CORE} is:pr is:merged kv cache offload",
        "repo project prefill",
    ]
    plan = _plan(ascend=True).model_copy(
        update={
            "vllm_recent_queries": noisy,
            "vllm_historical_queries": noisy,
            "ascend_queries": noisy,
        }
    )
    terms = query._query_plan_terms(plan, noisy[0])
    assert terms[:3] == ["prefill decode batching", "kv cache offload", "prefill"]
    assert not any(re.search(r"\b(?:repo|project)\b", term, re.I) for term in terms)
    compacted = query._compact_github_queries(noisy, 2, repository=repository)
    assert compacted == ['(prefill decode batching OR "kv cache" offload)', "prefill"]
    assert not any(re.search(r"\b(?:repo|project)\b", term, re.I) for term in compacted)
    expressions = []

    def handle(request):
        assert request.url.host == "api.github.com" and request.url.path == "/search/issues"
        expressions.append(request.url.params["q"])
        return httpx.Response(
            200,
            json={
                "items": [_github_item(71, repository=repository)],
                "total_count": 1,
                "incomplete_results": False,
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipt = query._search_engineering_track(
            client,
            repository,
            noisy,
            token="",
            limit=10,
            deadline=Deadline(30),
            window_start=START,
            end=END,
        )
    assert rows and receipt["status"] == "complete" and expressions
    for expression in expressions:
        # The trusted repository scope is required; it must not leak into search terms.
        expression = " ".join(expression.split())
        assert expression.startswith(f"repo:{repository} is:pr is:public ")
        assert expression.count("repo:") == 1
        clause = expression.split(" is:public ", 1)[1].split(" in:title,body", 1)[0]
        assert not re.search(r"\b(?:repo|project)\b|is:merged|is:pr", clause, re.I)
        assert "prefill" in clause


def test_all_three_ascend_queries_execute_before_one_unquoted_relaxed_fallback():
    plan = _plan(ascend=True).model_copy(
        update={
            "ascend_queries": [
                f"repo:{ASCEND} vllm-ascend ascend chunked prefill",
                f"repo:{ASCEND} vllm graph replay caching",
                f"repo:{ASCEND} ascend expert routing quantization",
            ]
        }
    )
    requests = []

    def handle(request):
        requests.append(request.url.params["q"])
        items = [_github_item(73, repository=ASCEND)] if len(requests) == 3 else []
        return httpx.Response(
            200, json={"items": items, "total_count": len(items), "incomplete_results": False}
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipt = query._search_engineering_track(
            client,
            ASCEND,
            plan.ascend_queries,
            token="",
            limit=10,
            deadline=Deadline(30),
            window_start=START,
            end=END,
        )
    assert len(requests) == len(receipt["queries"]) == 3
    assert all(expression.startswith(f"repo:{ASCEND} is:pr ") for expression in requests)
    clauses = [
        expression.split(" is:public ")[1].split(" in:title,body")[0] for expression in requests
    ]
    assert '"chunked prefill"' in clauses[0] and "graph replay caching" in clauses[0]
    assert clauses[1] == "expert routing quantization"
    assert '"' not in clauses[2] and " OR " not in clauses[2]
    assert all(not re.search(r"\b(?:vllm|ascend)\b", clause) for clause in clauses)
    assert [row["number"] for row in rows] == [73] and receipt["status"] == "complete"


def _write_corpus(directory):
    directory.mkdir(parents=True, exist_ok=True)
    duplicate = _pr(2)
    local = _pr(50, summary="Local daily record of token scheduling and decode admission.")
    irrelevant = {**_pr(99), "title": "Medical imaging", "summary": "Clinical medicine diagnosis."}
    (directory / "cards.jsonl").write_text(
        "\n".join(
            [json.dumps(duplicate), "malformed line", json.dumps(local), json.dumps(irrelevant)]
        ),
        encoding="utf-8",
    )
    daily = {
        "reportV2": {
            "prCards": [
                {
                    **duplicate,
                    "summary": DESCRIPTION + " Longer archived implementation discussion.",
                },
                local,
            ]
        }
    }
    (directory / "2026-11-23.json").write_text(json.dumps(daily), encoding="utf-8")
    return directory


def test_daily_corpus_loads_jsonl_and_nested_report_and_deduplicates_work_id(tmp_path, monkeypatch):
    directory = _write_corpus(tmp_path / "daily")
    monkeypatch.setenv("RESEARCH_DAILY_CORPUS_DIR", str(directory))
    rows = search_daily_corpus(_plan(), ["token scheduling"])
    assert {row["workId"] for row in rows} == {f"github:{CORE}#2", f"github:{CORE}#50"}
    assert len(rows) == 2 and all(row["sourceOrigin"] == "daily_corpus" for row in rows)
    assert "Longer archived" in next(row for row in rows if row["number"] == 2)["summary"]


@pytest.mark.parametrize("configuration", ["unset", "missing", "partial"])
def test_daily_corpus_receipt_distinguishes_configuration_parsing_and_matches(
    tmp_path, configuration
):
    directory = None if configuration == "unset" else tmp_path / "corpus"
    if configuration == "partial":
        _write_corpus(directory)
        (directory / "bad.json").write_text("not JSON", encoding="utf-8")
    rows, receipt = search_daily_corpus_with_receipt(
        _plan(), ["token scheduling"], corpus_dir=directory
    )
    partial = configuration == "partial"
    assert receipt == {
        "configured": configuration != "unset",
        "corpus_dir": str(directory) if directory is not None else None,
        "scanned": 3 if partial else 0,
        "parsed": 2 if partial else 0,
        "matched": 2 if partial else 0,
        "error_count": 2 if partial else int(configuration == "missing"),
    }
    assert len(rows) == (2 if partial else 0)


@pytest.mark.parametrize("unset", [True, False])
def test_daily_corpus_missing_configuration_or_directory_is_silent(tmp_path, monkeypatch, unset):
    if not unset:
        monkeypatch.setenv("RESEARCH_DAILY_CORPUS_DIR", str(tmp_path / "does-not-exist"))
    assert search_daily_corpus(_plan(), ["token scheduling"]) == []


def _engineering_http_handler(requests, *, status=None):
    def handle(request):
        requests.append(request)
        assert request.url.host == "api.github.com"
        assert "authorization" not in request.headers
        if request.url.path != "/search/issues":
            return _enrichment_reply(request)
        if status is not None:
            return httpx.Response(status, headers={"Retry-After": "3600"})
        expression = request.url.params["q"]
        repository = ASCEND if f"repo:{ASCEND} " in expression else CORE
        historical = "updated:" not in expression
        if "is:open" in expression:
            items = []
        else:
            number = (4 if historical else 3) if repository == ASCEND else (2 if historical else 1)
            items = [
                _github_item(
                    number,
                    repository=repository,
                    historical=historical,
                    body=TEMPLATE if number == 1 else DESCRIPTION,
                )
            ]
        return httpx.Response(
            200, json={"total_count": len(items), "incomplete_results": False, "items": items}
        )

    return handle


def test_collect_v2_fuses_recent_historical_ascend_and_daily_without_thirty_day_deadlock(
    tmp_path,
    monkeypatch,
    routing,
):
    monkeypatch.setenv("RESEARCH_DAILY_CORPUS_DIR", str(_write_corpus(tmp_path / "corpus")))
    monkeypatch.setattr(query, "_wait_github_search", lambda *args: True)
    requests = []
    with httpx.Client(transport=httpx.MockTransport(_engineering_http_handler(requests))) as client:
        state = _workflow(client, None, routing, plan=_plan(ascend=True))
        state.collect_v2(["token scheduling"])
        rows = state.pull_requests
        coverage = state.retrieval_coverage_summary
        assert isinstance(coverage, RetrievalCoverageSummary)
        assert coverage.vllm_recent_fetched == 1 and coverage.vllm_historical_fetched == 1
        assert coverage.ascend_fetched == 2 and coverage.daily_corpus_hits == 2
        historical = next(row for row in rows if row["repository"] == CORE and row["number"] == 2)
        assert (
            START - datetime.fromisoformat(historical["eventAt"].replace("Z", "+00:00"))
        ).days > 30
        assert (
            historical["state"] == "merged"
            and historical["ascendSignals"]["vllm_status"] == "merged_core"
        )
        assert set(historical["sourceOrigins"]) == {"github", "daily_corpus"}
        assert "2025-01-10" in historical["eventAt"]  # Live timestamps beat a stale daily snapshot.
        sparse = next(row for row in rows if row["repository"] == CORE and row["number"] == 1)
        assert not sparse.get(
            "enrichmentAttempted"
        )  # Stage A retrieves before deciding what to enrich.
        sparse = query.enrich_pull_request_evidence(client, [sparse], deadline=state.deadline)[0]
        assert sparse["fileSummary"] and "maintainer" in sparse["discussionHighlights"]
        assert "BOT_ONLY" not in sparse["enrichmentText"]
        assert len(rows) == len({row["workId"] for row in rows}) == 5
        search_requests = [request for request in requests if request.url.path == "/search/issues"]
        assert all(
            "updated:" not in request.url.params["q"]
            for request in search_requests
            if "is:merged" in request.url.params["q"]
        )
        for index in range(4):
            state.collect_v2([f"additional mechanism {index}"], reason="offline cap check")
        search_count = len(
            [request for request in requests if request.url.path == "/search/issues"]
        )
        assert search_count == client._pr_search_budget["calls"] > 10
        assert client._pr_core_budget["calls"] > 0
        assert state.coverage["dailyCorpus"] == {
            "configured": True,
            "corpus_dir": str(tmp_path / "corpus"),
            "scanned": 2,
            "parsed": 2,
            "matched": 2,
            "error_count": 1,
        }
    assert {receipt["track"] for receipt in state.coverage["sources"]} >= {
        "recent",
        "historical_core",
        "ascend_core",
    }


@pytest.mark.parametrize("status", [403, 429])
def test_collect_v2_rate_limit_keeps_local_evidence_and_never_sleeps(
    tmp_path,
    monkeypatch,
    routing,
    status,
):
    monkeypatch.setenv("RESEARCH_DAILY_CORPUS_DIR", str(_write_corpus(tmp_path / "corpus")))
    monkeypatch.setattr(
        query.time, "sleep", lambda seconds: pytest.fail("unexpected rate-limit sleep")
    )
    requests = []
    with httpx.Client(
        transport=httpx.MockTransport(_engineering_http_handler(requests, status=status))
    ) as client:
        state = _workflow(client, None, routing, plan=_plan(ascend=True))
        state.collect_v2(["token scheduling"])
    assert len([request for request in requests if request.url.path == "/search/issues"]) == 1
    assert len(state.pull_requests) == 2 and state.retrieval_coverage.daily_corpus_hits == 2
    assert all(receipt["status"] == "unavailable" for receipt in state.coverage["sources"])


def test_date_sorting_handles_missing_and_none_paper_and_pr_timestamps():
    papers = [
        {"id": "no-date", "title": "token scheduling"},
        {"id": "null-date", "title": "token scheduling", "publishedAt": None},
        {"id": "dated", "title": "token scheduling", "publishedAt": "2026-11-01T00:00:00Z"},
    ]
    prs = [
        {"id": "pr-no-date", "title": "token scheduling", "repository": CORE},
        {"id": "pr-null-date", "title": "token scheduling", "repository": ASCEND, "eventAt": None},
    ]
    for rows, key in ((papers, "publishedAt"), (prs, "eventAt")):
        ranked = query._prefer_title(rows, ["token"], key, len(rows))
        assert {row["id"] for row in ranked} == {row["id"] for row in rows}
    result = query._synthesis_sources({"searchTerms": ["token"]}, papers, prs)
    assert result[0]["id"] == "dated"
    assert {row["id"] for row in result} == {row["id"] for row in [*papers, *prs]}


@pytest.mark.parametrize("ascend_count,core_count", [(22, 22), (3, 22), (22, 3)])
def test_pr_ranking_and_card_limit_balance_repositories_and_backfill(ascend_count, core_count):
    sources = [
        *[_pr(n, repository=ASCEND) for n in range(1, ascend_count + 1)],
        *[_pr(n) for n in range(1, core_count + 1)],
    ]
    ranked = query._prioritize_prs_v2(sources, ["token scheduling"])
    assert ranked[0]["repository"] == ASCEND
    assert len(ranked) == len(sources)
    assert {r["id"] for r in ranked} == {r["id"] for r in sources}
    paired = min(ascend_count, core_count, 8)
    assert [r["repository"] for r in ranked[: paired * 2]] == [ASCEND, CORE] * paired
    expected_ascend = min(ascend_count, 8) if core_count >= 8 else 16 - core_count
    assert Counter(r["repository"] for r in ranked[:16]) == {
        ASCEND: expected_ascend,
        CORE: 16 - expected_ascend,
    }
    result = {
        "prCards": [PRProgressCard.model_validate(_pr_card_data(row)) for row in reversed(sources)],
        "prDecisions": [{"sourceId": row["id"], "relevance": "direct"} for row in sources],
    }
    query._limit_pr_cards_v2(result, sources, ["token scheduling"], max_cards=16)
    assert [card.pr_id for card in result["prCards"]] == [
        row["id"] for row in ranked[: query.MAX_PR_CARDS_V2]
    ]
    assert Counter(card.repository for card in result["prCards"]) == {
        ASCEND: expected_ascend,
        CORE: query.MAX_PR_CARDS_V2 - expected_ascend,
    }
    assert all(row["relevance"] == "direct" for row in result["prDecisions"])


@pytest.mark.parametrize("ascend_count,core_count", [(22, 22), (3, 22), (22, 3)])
def test_pr_extraction_spends_sixteen_read_slots_without_starving_either_repo(
    model_factory, routing, ascend_count, core_count
):
    sources = [
        *[_pr(n, repository=ASCEND) for n in range(1, ascend_count + 1)],
        *[_pr(n) for n in range(1, core_count + 1)],
    ]
    model, calls = model_factory(_pr_answer)
    extracted = query.extract_pr_cards_v2(
        "token scheduling", sources, model, Deadline(60), routing=routing, max_cards=16
    )
    ranked = query._prioritize_prs_v2(sources, ["token scheduling"])
    read_ids = [source_id for _, payload in calls for source_id in payload["expectedPRIds"]]
    assert len(calls) == 8
    assert Counter(read_ids) == Counter(row["id"] for row in ranked[:16])
    assert len(extracted["_draftCards"]) == 16
    assert Counter(card.repository for card in extracted["_draftCards"]) == Counter(
        row["repository"] for row in ranked[:16]
    )
    assert [card.pr_id for card in extracted["prCards"]] == [
        row["id"] for row in ranked[: query.MAX_PR_CARDS_V2]
    ]
    assert extracted["repairPRIds"] == extracted["_repairIssues"] == []
    pending = {r["sourceId"] for r in extracted["prDecisions"] if r["cardStatus"] == "pending"}
    assert pending == {row["id"] for row in ranked[16:]}


@pytest.mark.parametrize("anchor", ["catalog_id", "section_alias"])
@pytest.mark.parametrize("quote_style", ["paraphrased", "repunctuated"])
def test_pr_evidence_backfills_source_excerpt_and_normalizes_route(anchor, quote_style):
    source = _pr()
    catalog = query._pr_card_evidence(source)[0]
    quote = (
        "Decode keeps progressing while prefill admission obeys a separate token budget."
        if quote_style == "paraphrased"
        else DESCRIPTION.split(". ")[0].upper().replace(" ", "  ") + "!!!"
    )
    data = _pr_card_data(source)
    data.update(
        route_id="KV_Offload",
        evidence_refs=[
            {
                "ref_id": catalog.ref_id if anchor == "catalog_id" else "reader-description",
                "section": "unrecognized label" if anchor == "catalog_id" else "PR_DESCRIPTION",
                "source_id": source["id"],
                "source_url": source["url"],
                "quote_excerpt": quote,
                "metrics": ["88%"],
                "block_id": "invented-block",
            }
        ],
    )
    bound = query._bind_pr_card(data, source)
    assert bound.route_id == "kv-offload" and query._pr_card_issues(bound, source) == []
    assert len(bound.evidence_refs) == 1
    ref = bound.evidence_refs[0]
    assert ref.ref_id == catalog.ref_id + "-1" and ref.section == catalog.section
    assert ref.source_id == source["id"] and ref.source_url == source["url"]
    assert ref.quote_excerpt and ref.quote_excerpt in catalog.quote_excerpt
    assert ref.quote_excerpt != quote and len(ref.quote_excerpt) <= 360
    assert ref.metrics == [] and ref.block_id is None


@pytest.mark.parametrize("field", ["source_id", "source_url"])
def test_pr_evidence_binding_rejects_another_pr_identity_even_with_valid_ref_id(field):
    source, other = _pr(1), _pr(2)
    ref = query._pr_card_evidence(source)[0].model_dump()
    ref[field] = other["id"] if field == "source_id" else other["url"]
    data = _pr_card_data(source)
    data["evidence_refs"] = [ref]
    with pytest.raises(query.PRCardValidationError, match="different PR") as caught:
        query._bind_pr_card(data, source)
    diagnostic = caught.value.to_diagnostic()
    assert diagnostic["code"] == "mismatched_source" and diagnostic["sourceId"] == source["id"]


def test_pr_evidence_binding_rejects_template_only_source():
    source = _pr(summary=TEMPLATE)
    with pytest.raises(query.PRCardValidationError, match="template-only") as caught:
        query._bind_pr_card(_pr_card_data(source), source)
    assert caught.value.code == "empty_evidence" and caught.value.source_id == source["id"]


def test_pr_extraction_rejects_a_route_named_for_one_pr(model_factory, routing):
    source = _pr(123)

    def answer(data):
        result = _pr_answer(data)
        result["prDecisions"][0]["card"]["route_id"] = "pr-123"
        return result

    model, _ = model_factory(answer)
    extracted = query.extract_pr_cards_v2(
        "token scheduling", [source], model, Deadline(30), routing=routing
    )
    assert extracted["prCards"] == [] and extracted["repairPRIds"] == [source["id"]]
    assert any(
        issue["code"] == "invalid_route_id"
        and issue["field"] == "route_id"
        and issue["sourceId"] == source["id"]
        for issue in extracted["_repairIssues"]
    )


@pytest.mark.parametrize(
    "source_numbers,claim_numbers",
    [
        ("30.0%; batch size 1,024", "30%，批量为 1024"),
        ("30%; batch size 1024", "30.0%，批量为 1,024"),
    ],
)
def test_pr_numeric_grounding_accepts_precision_paths_numbers_and_hardware(
    source_numbers, claim_numbers
):
    source = _pr(123, summary=DESCRIPTION + f" Throughput increased by {source_numbers}.")
    source["title"] = "Token scheduling budget"
    path = "benchmarks/30ms/test_qwen3_8.py"
    source["changedFiles"] = [path]
    data = _pr_card_data(source)
    data["effects_and_limits"].update(
        result_summary=f"作者报告吞吐提升 {claim_numbers}。",
        experimental_conditions=f"PR #123 修改 {path}，使用 Qwen3.8、Ascend 910B、B200 和 FP8。",
    )
    card = PRProgressCard.model_validate(data)
    assert query._pr_card_issues(card, source) == []
    card.effects_and_limits.result_summary = "作者报告吞吐提升 88%。"
    issues = query._pr_card_issue_records(card, source)
    assert query._pr_card_issues(card, source)
    assert any(
        issue["code"] == "numeric_claim_unbound" and issue["field"] == "effects_and_limits"
        for issue in issues
    )


@pytest.mark.parametrize(
    "table,claim",
    [
        pytest.param(
            "| Configuration | TPOT (ms) |\n|---|---:|\n"
            "| Before | 22.6 |\n| After | **19.6 (-13.3%)** |",
            "TPOT 为 19.6 ms，TPOT 降低 13.3%。",
            id="signed-tpot-delta",
        ),
        pytest.param(
            "| Metric | Before | After |\n|---|---:|---:|\n"
            "| Output Throughput (tokens/s) | 1310 | 1506 |",
            "输出吞吐为 1506 tokens/s。",
            id="output-throughput-row",
        ),
        pytest.param(
            "**p90 interactivity (tok/s/user)**\n"
            "| concurrency | baseline | with both options |\n|---|---:|---:|\n"
            "| 44 | 11.94 | 17.28 (+44.7%) |",
            "p90 interactivity 从 11.94 升至 17.28 tok/s/user，p90 interactivity 提升 44.7%。",
            id="captioned-interactivity",
        ),
        pytest.param(
            "| Configuration | tok/s |\n|---|---:|\n| Baseline | 7,983 |",
            "吞吐为 7983 tok/s。",
            id="comma-separated-throughput",
        ),
        pytest.param(
            "| Batch | TPOT (ms) |\n|---:|---:|\n| 32 | 7.67 |",
            "TPOT 为 7.67 ms。",
            id="bare-tpot-column",
        ),
    ],
)
def test_pr_card_numeric_grounding_accepts_benchmark_tables_and_rejects_fabricated_latency(
    table, claim
):
    source = _pr(summary=table)
    data = _pr_card_data(source)
    data["effects_and_limits"].update(
        result_summary=claim,
        experimental_conditions="依据 PR 作者提供的基准表，尚未独立复现。",
    )
    card = PRProgressCard.model_validate(data)
    assert query._pr_card_issue_records(card, source) == []

    card.effects_and_limits.result_summary += " 延迟降低 88%。"
    issues = query._pr_card_issue_records(card, source)
    assert len(issues) == 1
    issue = issues[0]
    assert issue["code"] == "numeric_claim_unbound" and issue["field"] == "effects_and_limits"
    assert issue["sourceId"] == source["id"]
    assert issue["unboundNumbers"] == ["88% (latency)"]


def test_pr_session_hands_exact_field_issues_and_previous_cards_to_repair(
    monkeypatch, model_factory, routing
):
    sources = [_pr(1), _pr(2, repository=ASCEND)]
    failed_id = sources[0]["id"]

    def answer(data):
        result = _pr_answer(data)
        if not data["previousCards"]:
            for decision in result["prDecisions"]:
                if decision["sourceId"] == failed_id:
                    decision["card"]["effects_and_limits"]["result_summary"] = (
                        "作者报告吞吐提升 88%。"
                    )
        return result

    model, calls = model_factory(answer)
    repair_handoffs = []
    repair = query.repair_pr_cards_v2

    def capture_repair(question, cards, *args, **kwargs):
        repair_handoffs.append((cards, kwargs))
        return repair(question, cards, *args, **kwargs)

    monkeypatch.setattr(query, "repair_pr_cards_v2", capture_repair)
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("card repair uses supplied evidence"))
    ) as client:
        state = _workflow(client, model, routing, plan=_plan(ascend=True))
        state.pull_requests = sources
        state.coverage["searchTerms"] = ["token scheduling"]
        session = PRSession(state, max_cards=16)
        assert session._draft_pr() == "repair_pr_fields"
        numeric_issue = session._v2_repair_issues[0]
        assert numeric_issue["unboundNumbers"] == ["88% (throughput)"]
        assert numeric_issue["missingReason"]
        _assert_persisted_pr_repair_issues(session._v2_repair_issues, state.diagnostics)
        assert session._repair_pr_fields() == "review_pr"
    assert len(repair_handoffs) == 1
    previous, kwargs = repair_handoffs[0]
    assert failed_id in {card.pr_id for card in previous}
    assert kwargs["source_ids"] == [failed_id] and kwargs["issues"]
    assert len(calls) == 2
    payload = calls[-1][1]
    assert payload["expectedPRIds"] == [failed_id]
    assert payload["reviewIssues"] and payload["reviewIssues"] == kwargs["issues"]
    for issue in payload["reviewIssues"]:
        assert {"code", "field", "sourceId", "sourceIds", "stage", "reason"} <= issue.keys()
        assert issue["sourceId"] == failed_id and issue["sourceIds"] == [failed_id]
        assert issue["code"] == "numeric_claim_unbound" and issue["field"] == "effects_and_limits"
        assert issue["stage"] == "pr_card_validation" and issue["reason"].strip()
        assert issue["unboundNumbers"] == ["88% (throughput)"]
        assert issue["unboundNumbers"][0] in issue["reason"]
        assert issue["missingReason"] in issue["reason"]
    assert len(payload["previousCards"]) == 1
    assert payload["previousCards"][0]["pr_id"] == failed_id
    assert "88%" in payload["previousCards"][0]["effects_and_limits"]["result_summary"]
    assert {card.pr_id for card in session.pr_cards} == {source["id"] for source in sources}
    assert session._v2_repair_ids == []


def test_parallel_pr_extraction_repairs_enriched_dirty_card_and_preserves_failed_direct(
    model_factory, routing
):
    sources = [_pr(number) for number in range(1, 7)]
    sources[0]["summary"] = TEMPLATE
    sources[1].update(summary="", changedFiles=[])
    with httpx.Client(transport=httpx.MockTransport(_enrichment_reply)) as client:
        sources[0] = enrich_pr_evidence(client, sources[0], deadline=Deadline(30))
    dirty = {source["id"] for source in sources[:3]}
    barrier = Barrier(3, timeout=2)
    attempts = Counter()
    threads = set()
    lock = Lock()

    def answer(data):
        with lock:
            first = all(attempts[source_id] == 0 for source_id in data["expectedPRIds"])
            attempts.update(data["expectedPRIds"])
            if first:
                threads.add(get_ident())
        if first:
            barrier.wait()
        result = _pr_answer(data, dirty_ids=dirty if first else {sources[1]["id"]})
        if first:
            for decision in result["prDecisions"]:
                if decision["sourceId"] == sources[2]["id"]:
                    decision["card"]["problem"] = "B003–B004 |---|---| 调度路径存在阻塞。"
        else:
            for enriched in data["evidence"]:
                if enriched["id"] == sources[0]["id"]:
                    assert enriched["changedFiles"] and enriched["discussionHighlights"]
            assert data["previousCards"]
        return result

    model, calls = model_factory(answer)
    extracted = query.extract_pr_cards_v2(
        "token scheduling", sources, model, Deadline(30), routing=routing
    )
    assert set(extracted["repairPRIds"]) == dirty
    assert len(extracted["prCards"]) == 3 and len(threads) == 3
    repaired = query.repair_pr_cards_v2(
        "token scheduling",
        list(
            {
                card.pr_id: card for card in [*extracted["_draftCards"], *extracted["prCards"]]
            }.values()
        ),
        sources,
        model,
        Deadline(30),
        routing=routing,
        source_ids=extracted["repairPRIds"],
    )
    cards = repaired["prCards"]
    assert len(cards) == 5 and all(isinstance(card, PRProgressCard) for card in cards)
    assert all(not card.is_placeholder and validate_card_prose(card) == [] for card in cards)
    assert sum(card.is_placeholder for card in cards) / len(cards) == 0.0
    failed = next(row for row in repaired["prDecisions"] if row["sourceId"] == sources[1]["id"])
    assert failed["relevance"] == "direct" and failed["cardStatus"] == "failed"
    assert sources[1]["id"] not in {card.pr_id for card in cards}
    assert repaired["repairPRIds"] == []
    assert {tier for tier, _ in calls} == {"glm-5.3"}
    assert attempts[sources[0]["id"]] == attempts[sources[1]["id"]] == 2


@pytest.mark.parametrize(
    "evidence,claim,unbound,omitted_arms",
    [
        (
            "TPOT 19.6 seconds. Throughput 1506 requests/s.",
            "TPOT 为 19.6 ms，吞吐为 1506 tokens/s。TPOT 为 19.6 ms。",
            ["19.6 ms (tpot)", "1506 tokens/s (throughput)"],
            False,
        ),
        (
            "Throughput increased by 30%.",
            "吞吐提升 88%。吞吐提升 88%。",
            ["88% (throughput)"],
            False,
        ),
        ("Latency: base graph 100 ms versus MTP graph 80 ms.", "延迟为 100 ms。", [], True),
        (
            "Latency: base graph 100 ms versus MTP graph 80 ms.",
            "延迟为 100 ms，吞吐提升 88%。",
            ["88% (throughput)"],
            True,
        ),
    ],
)
def test_round4_numeric_diagnostics_name_exact_claims_and_missing_comparison_arms(
    evidence, claim, unbound, omitted_arms
):
    source = _pr(summary=evidence)
    data = _pr_card_data(source)
    data["effects_and_limits"]["result_summary"] = claim
    issues = query._pr_card_issue_records(PRProgressCard.model_validate(data), source)
    assert len(issues) == 1
    issue = issues[0]
    assert issue["code"] == "numeric_claim_unbound" and issue["field"] == "effects_and_limits"
    assert issue["unboundNumbers"] == unbound and issue["omitted_arms"] is omitted_arms
    assert issue["missingReason"] and issue["missingReason"] in issue["reason"]
    assert all(number in issue["reason"] for number in unbound)
    if omitted_arms:
        assert all(term in issue["missingReason"] for term in ("MTP", "base", "两个比较组"))
    if unbound:
        assert "同单位/同指标" in issue["missingReason"]


def test_round4_numeric_details_survive_extraction_diagnostics_and_repair(model_factory, routing):
    source = _pr()

    def answer(data):
        result = _pr_answer(data)
        if not data["reviewIssues"]:
            result["prDecisions"][0]["card"]["effects_and_limits"]["result_summary"] = (
                "吞吐提升 88%。"
            )
        return result

    model, calls = model_factory(answer)
    extracted = query.extract_pr_cards_v2("token scheduling", [source], model, routing=routing)
    _assert_persisted_pr_repair_issues(extracted["_repairIssues"], extracted["_batchDiagnostics"])
    issue = extracted["_repairIssues"][0]
    assert issue["unboundNumbers"] == ["88% (throughput)"]
    assert issue["missingReason"] and "88%" in issue["reason"]
    repaired = query.repair_pr_cards_v2(
        "token scheduling",
        extracted["_draftCards"],
        [source],
        model,
        routing=routing,
        issues=extracted["_repairIssues"],
        source_ids=extracted["repairPRIds"],
    )
    assert calls[-1][1]["reviewIssues"] == [issue]
    assert len(repaired["prCards"]) == 1 and not repaired["_repairIssues"]


@pytest.mark.parametrize(
    "number,title",
    [(12193, "Ngram speculative decoding"), (9291, "Support ngram speculative decoding")],
)
def test_round4_ngram_does_not_match_gdn_even_when_long_body_mentions_ngram(number, title):
    source = {**_pr(number), "title": title}
    peer = {
        **_pr(22045, repository=ASCEND),
        "title": "[Feature][2/N] [Spec Decode][Qwen GDN] Enable Qwen GDN RecoverSSM on Ascend",
        "body": ("Support ngram speculative decoding prefill cache attention. " * 100)[:4374],
    }
    result = infer_ascend_signals(source, ascend_prs=[peer])
    assert result == infer_ascend_signals(source)
    assert "#22045" not in result["ascend_evidence"]
    assert set(result) == {
        "vllm_status",
        "ascend_applicability",
        "ascend_evidence",
        "hardware_dependency",
    }


@pytest.mark.parametrize("field", ["title", "body", "summary", "dailyCorpusSummary"])
@pytest.mark.parametrize(
    "link",
    [
        "https://github.com/vllm-project/vllm/pull/12193",
        "vllm-project/vllm#12193",
        "vllm upstream #12193",
    ],
)
def test_round4_explicit_upstream_links_match_in_any_evidence_section(field, link):
    source = {**_pr(12193), "title": "Ngram speculative decoding"}
    peer = {**_pr(900, repository=ASCEND), field: f"Port of {link}"}
    result = infer_ascend_signals(source, ascend_prs=[peer])
    assert result["ascend_applicability"] == "ascend_pr_available"
    assert "#900" in result["ascend_evidence"]
    assert "显式引用上游 vllm-project/vllm#12193" in result["ascend_evidence"]


@pytest.mark.parametrize(
    "title,peer_title,matched",
    [
        ("Support Mooncake KV transfer", "Add Mooncake KV transfer connector on Ascend", True),
        ("Ngram speculative decoding", "Enable ngram on Ascend", True),
        ("Enable chunked_prefill", "Support chunked-prefill", True),
        ("Enable prefix_caching", "Support prefix-caching", True),
        ("Enable kv_offload", "Support kv-offload", True),
        ("Support FlashMLA", "Add FlashMLA", True),
        ("Qwen speculative decode", "Qwen GDN RecoverSSM", False),
        ("Support DeepSeek", "Enable DeepSeek", False),
        ("Support Llama", "Enable Llama", False),
        ("Support Mistral", "Enable Mistral", False),
        ("Support Gemma", "Enable Gemma", False),
        ("Enable spec-decode", "Support spec_decode", False),
        ("Enable prefill cache", "Add prefill cache", False),
        ("Mooncake connector admission fairness", "Mooncake connector", False),
    ],
)
def test_round4_peer_matching_requires_distinctive_title_mechanisms(title, peer_title, matched):
    source = {**_pr(500), "title": title}
    peer = {**_pr(900, repository=ASCEND), "title": peer_title}
    result = infer_ascend_signals(source, ascend_prs=[peer])
    assert (result["ascend_applicability"] == "ascend_pr_available") is matched
    if matched:
        assert (
            "#900" in result["ascend_evidence"]
            and "依据标题机制词匹配" in result["ascend_evidence"]
        )


def test_round4_explicit_link_beats_earlier_heuristic_and_bare_unrelated_number():
    source = {**_pr(500), "title": "Support Mooncake KV transfer"}
    heuristic = {**_pr(900, repository=ASCEND), "title": "Add Mooncake KV transfer connector"}
    explicit = {**_pr(901, repository=ASCEND), "summary": "Port vllm-project/vllm#500"}
    result = infer_ascend_signals(source, ascend_prs=[heuristic, explicit])
    assert "#901" in result["ascend_evidence"] and "显式引用上游" in result["ascend_evidence"]
    unrelated = {**_pr(902, repository=ASCEND), "summary": "Fix #500 in the connector."}
    assert infer_ascend_signals(source, ascend_prs=[unrelated]) == infer_ascend_signals(source)


@pytest.mark.parametrize("peer_kind", [None, "heuristic", "explicit"])
@pytest.mark.parametrize(
    "judgment", ["unverified", "cuda_specific_needs_port", "portable_framework"]
)
def test_round4_binding_respects_grounded_caution_over_upstream_heuristics(peer_kind, judgment):
    source = {**_pr(500), "title": "Support Mooncake KV transfer"}
    peer = {**_pr(900, repository=ASCEND), "title": "Add Mooncake KV transfer connector on Ascend"}
    if peer_kind == "explicit":
        peer["summary"] = "Port of vllm-project/vllm#500."
    source["ascendSignals"] = infer_ascend_signals(source, ascend_prs=[peer] if peer_kind else [])
    data = _pr_card_data(source)
    evidence = "Mooncake 传输接口未提供 CANN 路径验证，设备通信后端仍有具体适配缺口。"
    data.update(ascend_applicability=judgment, ascend_evidence=evidence)
    card = query._bind_pr_card(data, source)
    assert card.ascend_applicability == judgment
    if judgment != source["ascendSignals"]["ascend_applicability"]:
        assert card.ascend_evidence == evidence


@pytest.mark.parametrize("evidence", ["", "placeholder", "待补充", "暂无"])
def test_round4_placeholder_caution_does_not_override_source_signals(evidence):
    source = _pr()
    data = _pr_card_data(source)
    data.update(ascend_applicability="unverified", ascend_evidence=evidence)
    card = query._bind_pr_card(data, source)
    assert card.ascend_applicability == "portable_framework"
    assert card.ascend_evidence == infer_ascend_signals(source)["ascend_evidence"]


@pytest.mark.parametrize("judgment", ["ascend_native", "ascend_pr_available", "portable_framework"])
@pytest.mark.parametrize(
    "kind", ["unverified", "framework", "cuda", "rocm", "native", "ascend_open"]
)
def test_round4_binding_enforces_repository_and_hardware_authority(kind, judgment):
    source = _pr(
        repository=ASCEND if kind.startswith("ascend") or kind == "native" else CORE,
        state="open" if kind == "ascend_open" else "merged",
    )
    source["changedFiles"] = {
        "unverified": [],
        "framework": ["vllm/core/scheduler.py"],
        "cuda": ["csrc/kernel.cu"],
        "rocm": ["vllm/platforms/rocm.py"],
        "native": ["vllm_ascend/worker/model_runner.py"],
        "ascend_open": ["vllm_ascend/worker/model_runner.py"],
    }[kind]
    data = _pr_card_data(source)
    data.update(ascend_applicability=judgment, ascend_evidence="模型自行声称已完成设备适配。")
    card = query._bind_pr_card(data, source)
    signals = infer_ascend_signals(source)
    assert card.ascend_applicability == signals["ascend_applicability"]
    assert card.ascend_evidence == signals["ascend_evidence"]


@pytest.mark.parametrize("summary_origin", ["github", "daily_corpus"])
def test_round4_pr_evidence_ids_are_unique_sequential_and_rebinding_is_idempotent(summary_origin):
    source = _pr(9291)
    source.update(
        summaryOrigin=summary_origin,
        fileSummary="Changed scheduler.py to separate request admission from token budgets.",
        discussionHighlights="Maintainer confirmed that decode progress is retained.",
        dailyCorpusSummary="Daily corpus describes scheduling behavior without device benchmarks.",
    )
    catalog = query._pr_card_evidence(source)
    data = _pr_card_data(source)
    data["evidence_refs"] = [
        catalog[0].model_copy(update={"quote_excerpt": DESCRIPTION.split(". ")[0]}),
        catalog[0].model_copy(update={"quote_excerpt": DESCRIPTION.split(". ")[1]}),
        *catalog[1:],
    ]
    bound = query._bind_pr_card(data, source)
    ids = [ref.ref_id for ref in bound.evidence_refs]
    assert ids == [
        f"{source['id']}:{suffix}"
        for suffix in ("summary-1", "summary-2", "files-1", "comments-1", "daily-1")
    ]
    assert len(ids) == len(set(ids))
    assert query._bind_pr_card(bound, source) == bound
    rebound_data = bound.model_dump()
    for ref in rebound_data["evidence_refs"]:
        ref["section"] = "unknown section"  # Sequential ID lookup must work independently.
    assert query._bind_pr_card(rebound_data, source) == bound
    auto = query._bind_pr_card(_pr_card_data(source), source)
    assert [ref.ref_id for ref in auto.evidence_refs] == [
        f"{source['id']}:summary-1",
        f"{source['id']}:files-1",
    ]
    assert query._bind_pr_card(auto, source) == auto


_POD_ATTENTION_CLAIM = (
    "P99 请求延迟相对 vLLM 在内部负载 QPS 1.2 下最多降低 42%（106.8 秒对 151.8 秒），"
    "arXiv 负载 QPS 0.95 下最多降低 17%（333 秒对 401.2 秒）。"
)


@pytest.mark.parametrize(
    "claim",
    [_POD_ATTENTION_CLAIM, "Latency reduced by up to 42% (106.8s vs 151.8s)."],
)
def test_round4_pod_paired_upper_bound_is_audited_and_appended_to_limitations(
    model_factory, routing, claim
):
    findings = paper_reading.audit_arithmetic_consistency(claim)
    assert len(findings) == 1
    finding = findings[0]
    assert (finding["from_val"], finding["to_val"], finding["claimed_pct"]) == (151.8, 106.8, 42.0)
    assert finding["direction"] == "decrease"
    assert finding["actual_pct"] == pytest.approx(29.6, abs=0.05)
    assert finding["diff_pp"] == pytest.approx(12.4, abs=0.05)
    paper = _paper(fulltext=True)
    paper["fullText"]["blocks"][-1]["text"] += " " + claim

    def answer(data):
        result = _paper_answer(data)
        result["effects_and_limits"]["performance_summary"] = claim
        return result

    model, _ = model_factory(answer)
    card = paper_reading.read_paper_card_v2(
        paper, "POD-Attention", _plan(), model, Deadline(30), routing=routing
    )
    assert card.effects_and_limits.performance_summary == claim
    assert card.effects_and_limits.limitations.count("算术一致性核验提示") == 1
    assert finding["note"] in card.effects_and_limits.limitations
    assert "尚未在 Ascend 设备上复现。" in card.effects_and_limits.limitations


@pytest.mark.parametrize("connector", ["对", "对比", "相比", "vs", "vs.", "versus", "VS."])
@pytest.mark.parametrize("reverse", [False, True])
def test_round4_paired_arithmetic_is_order_independent(connector, reverse):
    lhs, rhs = (151.8, 106.8) if reverse else (106.8, 151.8)
    findings = paper_reading.audit_arithmetic_consistency(
        f"延迟降低最多 42%（{lhs} 秒{connector} {rhs} 秒）"
    )
    assert len(findings) == 1 and findings[0]["actual_pct"] == pytest.approx(29.6, abs=0.05)
    increases = paper_reading.audit_arithmetic_consistency(
        f"吞吐最高提升 80%（{lhs} tokens/s {connector} {rhs} tokens/s）"
    )
    assert len(increases) == 1 and increases[0]["direction"] == "increase"
    assert increases[0]["from_val"] == 106.8 and increases[0]["actual_pct"] == pytest.approx(
        42.1, abs=0.05
    )


@pytest.mark.parametrize(
    "claim",
    [
        "最多降低 17%（333 秒对 401.2 秒）",
        "能耗最多降低 35%（平均 20.5%）",
        "能耗最多降低 35%",
        "吞吐最多提升 22%",
        "Latency reduced by up to 35%.",
        "Latency reduced by 10%–42% (106.8s vs 151.8s).",
        "降低 42%（80% 对 100%）",
        "降低 42%（106.8 ms 对 151.8 s）",
        "降低 42%（106.8s → 151.8s）",
        "下降 42%（从 106.8 秒降至 151.8 秒）",
        "reduced from 106.8s to 151.8s by 42%",
        "延迟最多降低 42%，吞吐对照为 106.8 vs 151.8。",
    ],
)
def test_round4_arithmetic_skips_unpaired_bounds_ranges_and_invalid_direction_or_units(claim):
    assert paper_reading.audit_arithmetic_consistency(claim) == []


@pytest.mark.parametrize(
    "claim",
    [
        "至多降低 42%（151.8s → 106.8s）",
        "up to reduced by 42% (151.8s to 106.8s)",
        "reduced from 151.8s to 106.8s by up to 42%",
    ],
)
def test_round4_upper_bounds_with_directional_measurements_are_still_checked(claim):
    findings = paper_reading.audit_arithmetic_consistency(claim)
    assert len(findings) == 1 and findings[0]["actual_pct"] == pytest.approx(29.6, abs=0.05)


def _supported_review(_query, candidate, *args, **kwargs):
    return {
        "approved": True,
        "issues": [],
        "supplementQueries": [],
        "gapAssessments": [],
        "prAssessments": [
            {
                "sourceId": row["sourceId"],
                "verdict": "supported",
                "relevanceSupported": True,
                "reason": "与已提供的工程证据一致。",
                "sourceIds": [row["sourceId"]],
            }
            for row in candidate.get("prDecisions", [])
        ],
    }


def test_v2_pr_review_sends_only_direct_cards_in_ascend_first_order(
    monkeypatch, model_factory, routing
):
    sources = [_pr(1), _pr(2, repository=ASCEND), _pr(3), _pr(4, repository=ASCEND)]
    sources[0].update(comments=999, prTrack="historical_core")
    relevance = dict(
        zip(
            (row["id"] for row in sources), ("direct", "direct", "related", "excluded"), strict=True
        )
    )
    ranked = query._prioritize_prs_v2(sources, ["token scheduling"])
    assert [row["repository"] for row in ranked] == [ASCEND, CORE, ASCEND, CORE]

    def answer(data):
        result = _pr_answer(data)
        for decision in result["prDecisions"]:
            decision["relevance"] = relevance[decision["sourceId"]]
            if decision["relevance"] != "direct":
                decision["card"] = None
        return result

    reviewed = []

    def review(question, candidate, *args, **kwargs):
        reviewed.append(candidate)
        return _supported_review(question, candidate)

    model, _ = model_factory(answer)
    monkeypatch.setattr(query, "review_candidate", review)
    with httpx.Client(transport=httpx.MockTransport(_enrichment_reply)) as client:
        state = _workflow(client, model, routing, plan=_plan(ascend=True))
        state.pull_requests = sources
        state.coverage["searchTerms"] = ["token scheduling"]
        session = PRSession(state, max_cards=16)
        assert session._draft_pr() == "review_pr"
        assert session._review_pr() == "route_pr"
    expected = [sources[1]["id"], sources[0]["id"]]
    assert len(reviewed) == 1
    for field in ("prDecisions", "prProgress"):
        assert [row["sourceId"] for row in reviewed[0][field]] == expected
    assert [row["prId"] for row in reviewed[0]["prCards"]] == expected
    assert {row["sourceId"] for row in state.pr_decisions} == {row["id"] for row in sources}
    assert [row["relevance"] for row in reviewed[0]["prDecisions"]] == ["direct", "direct"]


@pytest.mark.parametrize("marked_placeholder", [True, False])
def test_v2_drops_shells_into_compact_appendix_and_syncs_full_direct_denominator(
    routing, marked_placeholder
):
    sources = [_pr(number) for number in range(1, 5)]
    good, shell, unreviewed = [
        PRProgressCard.model_validate(_pr_card_data(source)) for source in sources[:3]
    ]
    shell.is_placeholder = marked_placeholder
    if not marked_placeholder:
        shell.problem = "placeholder"
    decisions = [
        {
            "sourceId": source["id"],
            "relevance": "direct",
            "reason": "Direct mechanism evidence.",
            "cardStatus": status,
        }
        for source, status in zip(sources[:3], ("ok", "failed", "ok"), strict=True)
    ]
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("publication is local"))
    ) as client:
        state = _workflow(client, None, routing, plan=_plan())
        state.pull_requests, state.pr_decisions = sources, decisions
        state.coverage["searchTerms"] = ["token scheduling"]
        session = PRSession(state, max_cards=16)
        session.result = {
            "prCards": [
                card.model_dump(mode="json", by_alias=True) for card in (good, shell, unreviewed)
            ],
            "prProgress": [card.to_legacy_pr_progress() for card in (good, shell)],
        }
        session._sync_pr_cards()
    coverage = state.retrieval_coverage_summary
    assert session.retrieval_coverage is coverage and state.pr_cards == [good]
    assert coverage.direct_pr_total == 3 and coverage.dropped_shell_pr_count == 2
    assert decisions[1]["relevance"] == "direct" and decisions[1]["cardStatus"] == "failed"
    assert decisions[2]["cardStatus"] == "unreviewed"
    report = session.result
    report["prProgress"] = query._pr_progress(sources, report, decisions, v2_enabled=True)
    query._set_pr_coverage_v2(report, sources, decisions)
    assert [row["sourceId"] for row in report["prProgress"]] == [good.pr_id]
    assert all(
        not query.is_placeholder_pr_text(*(row[field] for field in query.PROSE_FIELDS))
        for row in report["prProgress"]
    )
    assert all(not card["isPlaceholder"] for card in report["prCards"])
    appendix = report["pendingPrAppendix"]
    assert [row["id"] for row in appendix] == [source["id"] for source in sources[1:]]
    assert [row["cardStatus"] for row in appendix] == ["failed", "unreviewed", "pending"]
    assert all(
        set(row) == {"id", "repo", "number", "title", "url", "relevance", "cardStatus", "reason"}
        for row in appendix
    )
    assert all(len(row["reason"]) <= 300 for row in appendix)
    assert report["prCoverage"]["directPrTotal"] == coverage.direct_pr_total
    assert report["prCoverage"]["droppedShellPrCount"] == coverage.dropped_shell_pr_count
    v2 = ResearchReportV2(
        query="token scheduling",
        executive_summary={
            "direct_answer": "Validate the scheduling mechanism on the target device.",
            "key_takeaways": [],
            "decision_matrix": [],
        },
        background_and_taxonomy={
            "problem_framing": "Mixed token scheduling.",
            "bottleneck_analysis": "Long prefills delay decode requests.",
            "taxonomy_overview": [],
        },
        route_chapters=[],
        pr_cards=state.pr_cards,
        engineering_roadmap={},
        appendices={"retrieval_coverage_summary": coverage},
    )
    gate = evaluate_delivery_gate(v2)
    assert gate.shell_pr_ratio == pytest.approx(2 / 3)
    assert not gate.passed and "shell_pr_ratio_within_limit" in gate.failures


@pytest.mark.parametrize(
    "v2,with_card,with_direct,total,dropped",
    [
        (True, False, False, 0, 0),
        (True, True, False, 1, 0),
        (False, True, False, 1, 0),
        (False, False, False, None, None),
        (True, False, True, 1, 1),
        (False, False, True, 1, 1),
    ],
)
def test_pr_denominator_sync_handles_empty_ledgers_and_legacy_cards(
    routing, v2, with_card, with_direct, total, dropped
):
    source = _pr()
    card = PRProgressCard.model_validate(_pr_card_data(source))
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("sync is local"))
    ) as client:
        state = _workflow(client, None, routing)
        state.v2_enabled = v2
        state.pull_requests = [source]
        state.pr_decisions = (
            [{"sourceId": source["id"], "relevance": "direct"}] if with_direct else []
        )
        state.coverage["searchTerms"] = ["token scheduling"]
        session = PRSession(state, max_cards=16)
        session.result = {
            "prCards": [card.model_dump(mode="json", by_alias=True)] if with_card else [],
            "prProgress": [card.to_legacy_pr_progress()] if with_card else [],
        }
        session._sync_pr_cards()
    assert len(state.pr_cards) == int(with_card)
    assert state.retrieval_coverage_summary.direct_pr_total == total
    assert state.retrieval_coverage_summary.dropped_shell_pr_count == dropped


@pytest.mark.parametrize("repair", [False, True])
def test_pr_session_v2_publishes_cards_through_explicit_graph_actions(
    monkeypatch,
    model_factory,
    routing,
    repair,
):
    source = _pr()
    calls_by_id = Counter()

    def answer(data):
        calls_by_id.update(data["expectedPRIds"])
        return _pr_answer(
            data, dirty_ids={source["id"]} if repair and calls_by_id[source["id"]] == 1 else ()
        )

    model, _ = model_factory(answer)
    monkeypatch.setattr(query, "review_candidate", _supported_review)
    with httpx.Client(transport=httpx.MockTransport(_enrichment_reply)) as client:
        state = _workflow(client, model, routing, plan=_plan())
        state.pull_requests = [source]
        state.coverage["searchTerms"] = ["token scheduling"]
        state.retrieval_coverage.vllm_recent_fetched = 1
        session = PRSession(state, max_cards=16)
        actions = _steps(session, "prepare_research")
    assert actions == [
        "assess_evidence",
        "draft_pr",
        *(["repair_pr_fields"] if repair else []),
        "review_pr",
        "route_pr",
        "finish_pr",
    ]
    assert len(session.pr_cards) == 1 and session.pr_cards is state.pr_cards
    assert session.result["prCards"] == [
        card.model_dump(mode="json", by_alias=True) for card in session.pr_cards
    ]
    assert session.retrieval_coverage is state.retrieval_coverage_summary
    assert session.retrieval_coverage.vllm_recent_fetched == 1
    assert not session.pr_cards[0].is_placeholder and state.review_status == "approved"
    with pytest.raises(ValueError, match="transition"):
        session.step("finish_pr")


def _report_v2(question, inputs, *, delivery_passed=True):
    papers, prs = inputs["paper_cards"], inputs["pr_cards"]
    chapters, categories, matrix, roadmap = [], [], [], []
    for route in ROUTES:
        paper_ids = [card.paper_id for card in papers if card.route_id == route]
        pr_ids = [card.pr_id for card in prs if card.route_id == route]
        ids = [*paper_ids, *pr_ids]
        assert ids, "the fixture must exercise both populated research routes"
        chapters.append(
            {
                "route_id": route,
                "title": f"机制比较：{route}",
                "bottleneck_solved": "减少调度阻塞或专家权重的内存压力。",
                "comparative_narrative": "论文给出机制与实验边界，工程条目补充实现接口与验证状态。",
                "tradeoff_summary": "收益依赖请求组成，设备开销需要单独测量。",
                "paper_ids": paper_ids,
                "pr_ids": pr_ids,
                "vllm_ascend_summary": "先核对 CANN 接口，再验证混合负载下的等待时间。",
            }
        )
        categories.append(
            {
                "route_id": route,
                "name": f"机制路线 {route}",
                "core_mechanism": "分配工作预算与状态。",
                "problem_addressed": "请求干扰与内存压力。",
                "tradeoff": "预算约束增加调度成本。",
                "source_ids": ids,
            }
        )
        matrix.append(
            {
                "route_id": route,
                "route_name": route,
                "method_name": "预算与状态解耦",
                "source_type": "paper_and_pr" if pr_ids else "paper",
                "vllm_status": "merged_core",
                "ascend_applicability": "portable_framework",
                "key_gain": "改善调度进度。",
                "limitation": "设备效果需要测量。",
                "source_ids": ids,
            }
        )
        roadmap.append(
            {
                "title": f"验证 {route} 的设备路径",
                "route_id": route,
                "source_ids": ids,
                "rationale": "调度机制与设备执行需要共同核对。",
                "action_or_blocker": "固定模型和到达序列，对照 CANN 路径与原始预算策略。",
            }
        )
    report = ResearchReportV2(
        audience="human",
        report_contract_revision=3,
        query=question,
        query_plan=inputs["query_plan"],
        executive_summary={
            "direct_answer": "先分离工作预算与请求准入，再对照目标设备进行测量。"
            if delivery_passed
            else "",
            "key_takeaways": ["调度层与设备内核的证据应分别核对。"],
            "decision_matrix": matrix,
        },
        background_and_taxonomy={
            "problem_framing": "混合请求存在资源竞争。",
            "bottleneck_analysis": "长预填充干扰解码进度。",
            "taxonomy_overview": categories,
        },
        route_chapters=chapters,
        paper_cards=papers,
        pr_cards=prs,
        engineering_roadmap={"needs_porting_or_validation": roadmap},
        appendices={
            "unread_paper_index": inputs["unread_paper_index"],
            "retrieval_coverage_summary": inputs["retrieval_coverage_summary"],
            "evidence_catalog": [ref for card in [*papers, *prs] for ref in card.evidence_refs],
        },
    )
    report.delivery_gate = evaluate_delivery_gate(report)
    assert report.delivery_gate.passed is delivery_passed, report.delivery_gate.failures
    return report


COMPOUND_QUERY = (
    "请综合分析 Ascend NPU 与 NVIDIA GPU 上 Prefill/Decode 的调度隔离、CANN/ACL Graph 捕获、"
    "MoE expert routing、KV cache 传输和 weight quantization；区分经典论文、近期论文、"
    "历史已合并 PR 与 vllm-ascend 适配，说明 TTFT、TPOT、吞吐和显存的收益条件，"
    "逐项给出实验边界以及可落地的验证步骤。"
)


@pytest.fixture
def p1_query_runner(monkeypatch):
    monkeypatch.setattr(query, "_plan_query_v2", lambda question, *a, **k: _plan(question))

    def run(graph, **options):
        monkeypatch.setattr(agent_runtime, "run_research_graph", graph)
        return query.run_query(
            "token scheduling",
            model=object(),
            github_token="",
            now=END,
            transport=httpx.MockTransport(lambda r: pytest.fail("no HTTP expected")),
            **options,
        )

    return run


def _p1_v2_synthesis(controller, coverage):
    workflow = controller.workflow
    workflow.paper_cards = [
        _v25_paper_card(_paper(number)).model_copy(update={"route_id": ROUTES[number % 2]})
        for number in range(1, 4)
    ]
    workflow.review_status = "approved"
    controller.research_receipt = {"status": "approved"}
    v2 = _report_v2(
        workflow.query,
        dict(
            query_plan=workflow.query_plan,
            paper_cards=workflow.paper_cards,
            pr_cards=[],
            unread_paper_index=[],
            retrieval_coverage_summary=RetrievalCoverageSummary(),
        ),
    )
    v2.appendices.retrieval_coverage_summary = coverage
    return {"reportV2": v2.model_dump(mode="json", by_alias=True), "synthesisStatus": "generated"}


@pytest.mark.parametrize("stop_reason", ["all_candidates_verified", "hard_time_limit", "deadline"])
def test_p1_run_query_merges_controller_coverage(p1_query_runner, stop_reason):
    captured = {}
    counts = dict(
        academic_classic_fetched=7,
        academic_recent_fetched=11,
        accepted_venue_papers=5,
        ccf_a_papers_read=3,
        vllm_historical_fetched=9,
        vllm_recent_fetched=13,
        ascend_fetched=4,
        paper_candidates_total=18,
        core_papers_total=3,
        core_papers_read=3,
        secondary_papers_total=10,
        secondary_papers_verified=10,
        excluded_papers_count=5,
        pr_candidates_total=26,
        core_prs_total=6,
        core_prs_carded=4,
        secondary_prs_total=15,
        secondary_prs_verified=15,
        excluded_prs_count=5,
        checking_mode="tiered_full",
        uncapped_mode=True,
    )

    def graph(controller, terms):
        workflow = controller.workflow
        captured["workflow"] = workflow
        workflow.retrieval_coverage_summary = RetrievalCoverageSummary(
            **counts,
            verification_complete=True,
            budget_seconds_used=18,
            direct_pr_total=4,
            dropped_shell_pr_count=1,
        )
        synthesis = _p1_v2_synthesis(
            controller,
            RetrievalCoverageSummary(
                max_graph_steps_allocated=200,
                max_graph_steps_used=30,
                budget_seconds_allocated=3600,
                budget_seconds_used=12,
                stop_reason=stop_reason,
                direct_pr_total=6,
                dropped_shell_pr_count=2,
            ),
        )
        return synthesis, {"engine": "offline", "status": "completed"}

    report = p1_query_runner(graph)
    coverage = report["retrievalCoverageSummary"]
    assert coverage == report["reportV2"]["appendices"]["retrievalCoverageSummary"]
    assert coverage == captured["workflow"].retrieval_coverage_summary.model_dump(
        mode="json", by_alias=True
    )
    expected = {
        **counts,
        "max_graph_steps_allocated": 200,
        "max_graph_steps_used": 30,
        "budget_seconds_allocated": 3600,
        "budget_seconds_used": 12,
        "direct_pr_total": 6,
        "dropped_shell_pr_count": 2,
        "stop_reason": stop_reason,
        "verification_complete": stop_reason == "all_candidates_verified",
    }
    for name, value in expected.items():
        assert coverage[RetrievalCoverageSummary.model_fields[name].alias] == value


@pytest.mark.parametrize(
    "explicit,workflow_reason,synth_reason,expected",
    [
        ("cancelled", "deadline", "hard_time_limit", "cancelled"),
        ("completed", "cancelled", "deadline", "cancelled"),
        ("deadline", "completed", "cancelled", "cancelled"),
        ("deadline", "hard_time_limit", "completed", "deadline"),
        ("completed", "hard_time_limit", "deadline", "hard_time_limit"),
        ("completed", None, "deadline", "deadline"),
        ("completed", None, "all_candidates_verified", "all_candidates_verified"),
        (None, "all_candidates_verified", "completed", "all_candidates_verified"),
        (None, None, None, None),
        ("review_rejected", None, "all_candidates_verified", "review_rejected"),
    ],
)
def test_p1_coverage_merge_keeps_receipts_and_stop_priority(
    explicit, workflow_reason, synth_reason, expected
):
    workflow = RetrievalCoverageSummary(stop_reason=workflow_reason, budget_seconds_used=18)
    synthesis = RetrievalCoverageSummary(stop_reason=synth_reason, budget_seconds_used=12)
    merged = query._merge_v2_retrieval_coverage_summary(workflow, synthesis, stop_reason=explicit)
    assert merged.stop_reason == expected and merged.budget_seconds_used == 18
    assert workflow.stop_reason == workflow_reason and synthesis.stop_reason == synth_reason
    if expected in {"cancelled", "hard_time_limit", "deadline"}:
        assert merged.verification_complete is False


@pytest.mark.parametrize("steps,expected", [(200, 200), (0, 0), (-1, None)])
def test_p1_coverage_merge_runtime_fallbacks(monkeypatch, steps, expected):
    with monkeypatch.context() as patch:
        patch.setattr(query.time, "monotonic", lambda: 102.3456)
        merged = query._merge_v2_retrieval_coverage_summary(
            RetrievalCoverageSummary(),
            controller=SimpleNamespace(max_graph_steps=steps, _graph_steps=steps),
            deadline=SimpleNamespace(seconds=60, started=100),
        )
    assert merged.max_graph_steps_allocated == merged.max_graph_steps_used == expected
    assert merged.budget_seconds_allocated == 60 and merged.budget_seconds_used == 2.346


@pytest.mark.parametrize(
    "source",
    [
        "pre_cancelled",
        "harness",
        "event",
        "late_event",
        "deadline",
        "workflow",
        "controller",
        "synthesis",
    ],
)
@pytest.mark.parametrize("legacy", [False, True])
def test_p1_run_query_cancellation_is_consistent(monkeypatch, p1_query_runner, source, legacy):
    cancel = Event()
    if source == "pre_cancelled":
        cancel.set()
    if legacy:
        monkeypatch.setattr(query, "_make_paper_session", lambda *a, **k: None)
        monkeypatch.setattr(query, "_search_terms", lambda *a: ["token scheduling"])
    if source == "late_event":
        project = query.apply_v2_to_legacy_report

        def cancel_after_projection(*args):
            report = project(*args)
            cancel.set()
            return report

        monkeypatch.setattr(query, "apply_v2_to_legacy_report", cancel_after_projection)

    def graph(controller, terms):
        assert source != "pre_cancelled", "a pre-cancelled query must not enter the graph"
        if source == "harness":
            raise HarnessCancelled("x")
        workflow = controller.workflow
        mode = None if source == "late_event" else "tiered_full"
        workflow.retrieval_coverage_summary = RetrievalCoverageSummary(
            checking_mode=mode, verification_complete=True
        )
        synthesis = _p1_v2_synthesis(
            controller,
            RetrievalCoverageSummary(checking_mode=mode, verification_complete=True),
        )
        if source == "event":
            cancel.set()
        elif source == "deadline":
            controller.deadline.cancel_event = Event()
            controller.deadline.cancel_event.set()
        elif source == "workflow":
            workflow.stop_reason = "cancelled"
        elif source == "controller":
            controller._stop_reason = "cancelled"
        elif source == "synthesis":
            synthesis["stopReason"] = "cancelled"
        return synthesis, {"engine": "offline", "status": "completed"}

    report = p1_query_runner(
        graph, cancel_event=cancel if source in {"pre_cancelled", "event", "late_event"} else None
    )
    assert report["stopReason"] == report["researchProcess"]["stopReason"] == "cancelled"
    coverage = report["retrievalCoverageSummary"]
    assert coverage["stopReason"] == "cancelled" and coverage["verificationComplete"] is False
    assert report["synthesisStatus"] == ("needs_review" if "reportV2" in report else "unavailable")
    assert (
        report["researchSynthesis"]["status"]
        == report["generation"]["status"]
        == report["synthesisStatus"]
    )
    assert report["review"]["status"] != "approved"
    if "reportV2" in report:
        assert coverage == report["reportV2"]["appendices"]["retrievalCoverageSummary"]
        assert report["deliveryGate"] == report["reportV2"]["deliveryGate"]
        assert report["deliveryGate"] == report["researchSynthesis"]["deliveryGate"]
        assert report["deliveryGate"]["passed"] is False
        assert "exhaustive_coverage_complete" in report["deliveryGate"]["failures"]
    else:
        assert report["researchProcess"]["runtime"]["status"] == "cancelled"


@pytest.mark.parametrize(
    "seconds,cancelled,error,expected",
    [
        (5400, False, None, "hard_time_limit"),
        (3600, False, None, "hard_time_limit"),
        (1e-9, False, None, "deadline"),
        (60, False, None, "deadline"),
        (5400, True, None, "cancelled"),
        (60, False, HarnessCancelled("x"), "cancelled"),
        (60, False, ResearchCancelled("x"), "cancelled"),
    ],
)
def test_p1_work_stop_reason_distinguishes_deadlines(seconds, cancelled, error, expected):
    cancel = Event()
    if cancelled:
        cancel.set()
    assert paper_reading._work_stop_reason(Deadline(seconds), cancel, error=error) == expected


def test_p1_run_query_short_deadline_is_not_dynamic_hard_limit(p1_query_runner):
    report = p1_query_runner(
        lambda *a: pytest.fail("an expired query must not enter the graph"), max_seconds=1e-9
    )
    assert report["stopReason"] == report["researchProcess"]["stopReason"] == "deadline"
    assert report["retrievalCoverageSummary"]["stopReason"] == "deadline"
    assert report["retrievalCoverageSummary"]["verificationComplete"] is False


def _run_query_graph(
    monkeypatch,
    model_factory,
    *,
    delivery_passed=True,
    reader_approved=True,
    with_v2=True,
    invalid_v2=False,
):
    captured = {}
    monkeypatch.setattr(query, "_wait_github_search", lambda *args: True)
    model, calls = model_factory(_pipeline_answer)
    paper_handler = _paper_http_handler()
    requests = []
    github_handler = _engineering_http_handler(requests)

    def handle(request):
        if request.url.host == "api.github.com":
            return github_handler(request)
        requests.append(request)
        return paper_handler(request)

    class OfflineReader:
        next_action = "draft_research"

        def __init__(self, question, coverage, sources, model, deadline, **inputs):
            captured["inputs"] = inputs
            captured["sources"] = sources
            self.v2_report = (
                _report_v2(question, inputs, delivery_passed=delivery_passed) if with_v2 else None
            )
            self.result = (
                {"reportV2": self.v2_report.model_dump(mode="json", by_alias=True)}
                if with_v2
                else {}
            )
            self.receipt = {
                "status": "approved" if reader_approved else "needs_review",
                "review": {"approved": reader_approved},
                "readSourceIds": [row["id"] for row in sources],
            }
            captured["reader"] = self

        def step(self, action):
            following = {
                "draft_research": "review_research",
                "review_research": "route_research",
                "route_research": "finish_research",
                "finish_research": "complete",
            }
            assert action == self.next_action
            self.next_action = following[action]
            return self.next_action

        def abort(self, reason):
            pytest.fail(f"the offline reader unexpectedly aborted: {reason}")

    monkeypatch.setattr(query, "_make_reader_session", OfflineReader)
    monkeypatch.setattr(query, "review_candidate", _supported_review)
    if invalid_v2:
        native_run = agent_runtime.run_research_graph

        def invalid_graph_output(*args, **kwargs):
            synthesis, runtime = native_run(*args, **query._supported_kwargs(native_run, **kwargs))
            # Exercise run_query's validation boundary after the native graph completes.
            synthesis["reportV2"] = {"query": None, "paperCards": "invalid schema"}
            return synthesis, runtime

        monkeypatch.setattr(agent_runtime, "run_research_graph", invalid_graph_output)
    # The native graph and both sessions execute for every scenario.
    report = query.run_query(
        COMPOUND_QUERY,
        days=24,
        now=END,
        github_token="",
        model=model,
        transport=httpx.MockTransport(handle),
        max_seconds=120,
    )
    captured.update(calls=calls, requests=requests)
    return report, captured


@pytest.mark.parametrize(
    "delivery_passed,reader_approved", [(True, True), (False, True), (True, False), (False, False)]
)
def test_run_query_preserves_v2_cards_and_rejection_through_real_sage_graph(
    monkeypatch,
    model_factory,
    delivery_passed,
    reader_approved,
):
    assert 120 < len(COMPOUND_QUERY) <= 512
    report, captured = _run_query_graph(
        monkeypatch,
        model_factory,
        delivery_passed=delivery_passed,
        reader_approved=reader_approved,
    )
    expected = captured["reader"].v2_report.model_dump(mode="json", by_alias=True)
    coverage = report["retrievalCoverageSummary"]
    assert report["reportV2"]["appendices"]["retrievalCoverageSummary"] == coverage
    for field in ("maxGraphStepsAllocated", "maxGraphStepsUsed", "budgetSecondsAllocated"):
        assert coverage[field] is not None and coverage[field] > 0
    assert coverage["budgetSecondsUsed"] is not None and coverage["budgetSecondsUsed"] >= 0
    assert coverage["stopReason"] == "completed"
    # Only the controller's runtime receipts may differ from the reader snapshot.
    for field in (
        "maxGraphStepsAllocated",
        "maxGraphStepsUsed",
        "budgetSecondsAllocated",
        "budgetSecondsUsed",
        "stopReason",
    ):
        expected["appendices"]["retrievalCoverageSummary"][field] = coverage[field]
    assert report["query"] == COMPOUND_QUERY
    assert report["queryPlan"] == captured["inputs"]["query_plan"].model_dump(
        mode="json", by_alias=True
    )
    assert report["queryPlan"]["requiresAscendAnalysis"]
    assert report["schemaVersion"] == "research-report-v2"
    assert report["reportV2"] == expected
    for field in ("deliveryGate", "executiveSummary", "routeChapters", "paperCards", "prCards"):
        assert report[field] == expected[field]
    assert len(report["paperCards"]) == 10 and report["prCards"]
    assert len(report["unreadPaperIndex"]) == 0
    assert report["appendices"]["unreadPaperIndex"] == report["unreadPaperIndex"]
    assert report["deliveryGate"]["passed"] is delivery_passed
    if not delivery_passed or not reader_approved:
        assert report["synthesisStatus"] == "needs_review"
        assert report["generation"]["status"] == "needs_review"
        assert report["review"]["status"] != "approved"
    else:
        assert report["synthesisStatus"] == "generated" and report["review"]["status"] == "approved"
    runtime = report["researchProcess"]["runtime"]
    assert runtime["engine"] == "sage-local" and runtime["status"] == "completed"
    assert runtime["nativeFeedback"] and runtime["topology"]["futureBinding"]
    actions = [transition["from"] for transition in runtime["transitions"]]
    assert all(
        action in actions
        for action in (
            "plan_paper_search",
            "finish_papers",
            "collect_evidence",
            "assess_evidence",
            "draft_pr",
            "review_pr",
            "finish_pr",
            "prepare_research",
            "finish_research",
        )
    )
    assert captured["requests"] and captured["calls"]


@pytest.mark.parametrize("invalid_v2", [False, True])
def test_run_query_keeps_cards_but_blocks_delivery_without_valid_v2_report(
    monkeypatch, model_factory, invalid_v2
):
    report, captured = _run_query_graph(
        monkeypatch, model_factory, with_v2=False, invalid_v2=invalid_v2
    )
    assert "reportV2" not in report
    assert report["synthesisStatus"] == report["generation"]["status"] == "unavailable"
    assert report["review"]["status"] != "approved"
    assert report["deliveryGate"]["passed"] is False
    assert report["deliveryGate"]["failures"] == ["missing_v2_report"]
    assert report["paperCards"] == [
        card.model_dump(mode="json", by_alias=True) for card in captured["inputs"]["paper_cards"]
    ]
    assert report["unreadPaperIndex"] == [
        item.model_dump(mode="json", by_alias=True)
        for item in captured["inputs"]["unread_paper_index"]
    ]
    assert len(report["paperCards"]) == 10 and len(report["unreadPaperIndex"]) == 0


def test_run_query_syncs_stale_delivery_gate_without_v2_report(monkeypatch, model_factory):
    native_run = agent_runtime.run_research_graph
    stale_gate = {
        "passed": True,
        "checks": [{"name": "stale_check", "passed": True, "detail": "Before final publication"}],
        "failures": [],
        "shellPrRatio": 0.0,
        "fulltextPaperCount": 0,
        "routeCount": 0,
    }
    captured = {}

    def graph_with_stale_gate(controller, terms):
        synthesis, runtime = native_run(controller, terms)
        assert synthesis.get("reportV2") is None
        # Model a direct PR rejected before publication, absent from the accepted cards.
        rejected = _pr(999)
        workflow = controller.workflow
        workflow.pull_requests.append(rejected)
        workflow.pr_decisions.append(
            {
                "sourceId": rejected["id"],
                "relevance": "direct",
                "reason": "调度机制相关，但卡片证据不足。",
                "cardStatus": "failed",
            }
        )
        captured["fulltext_count"] = sum(
            card.read_depth == "fulltext" for card in workflow.paper_cards
        )
        captured["direct_count"] = sum(
            row["relevance"] == "direct" for row in workflow.pr_decisions
        )
        captured["rejected_id"] = rejected["id"]
        controller.research_receipt["deliveryGate"] = json.loads(json.dumps(stale_gate))
        synthesis["deliveryGate"] = json.loads(json.dumps(stale_gate))
        return synthesis, runtime

    monkeypatch.setattr(agent_runtime, "run_research_graph", graph_with_stale_gate)
    report, _ = _run_query_graph(monkeypatch, model_factory, with_v2=False)
    assert "reportV2" not in report
    gate = report["deliveryGate"]
    assert gate == report["researchSynthesis"]["deliveryGate"]
    assert not gate["passed"] and gate["failures"] == ["missing_v2_report"]
    assert [check["name"] for check in gate["checks"]] == ["v2_report_present"]
    assert report["prCoverage"]["directPrTotal"] == captured["direct_count"]
    assert report["prCoverage"]["droppedShellPrCount"] == 1
    assert gate["shellPrRatio"] == pytest.approx(1 / captured["direct_count"])
    assert gate["shellPrRatio"] > stale_gate["shellPrRatio"]
    assert gate["fulltextPaperCount"] == captured["fulltext_count"] == 10
    assert gate["fulltextPaperCount"] > stale_gate["fulltextPaperCount"]
    assert report["researchSynthesis"]["status"] == report["synthesisStatus"] == "unavailable"
    assert captured["rejected_id"] not in {card["prId"] for card in report["prCards"]}


@pytest.mark.parametrize("length", [121, 512])
def test_normalize_query_keeps_long_compound_queries_up_to_512_characters(length):
    text = "NVIDIA MoE quantization " + "x" * (length - len("NVIDIA MoE quantization "))
    assert query.normalize_query("  " + text + "\n") == text
    assert len(query.normalize_query(text)) == length


def test_normalize_query_rejects_input_over_512_characters():
    with pytest.raises(ValueError):
        query.normalize_query("x" * 513)


@pytest.mark.parametrize("classic_count", [2, 4])
@pytest.mark.parametrize("omit_channel", [True, False])
def test_v25_llm_venue_queries_are_derived_without_heuristic_fallback(
    model_factory, routing, classic_count, omit_channel
):
    response = _plan().model_dump()
    response["academic_classic_queries"] = [
        "token scheduling",
        "chunked prefill",
        "kv cache management",
        "continuous batching",
    ][:classic_count]
    if omit_channel:
        response.pop("accepted_venue_queries")
    model, calls = model_factory(lambda _: response)
    diagnostics = {}
    plan = paper_search.plan_research_query(
        "mixed token scheduling", model, Deadline(30), routing=routing, diagnostics=diagnostics
    )
    assert plan.accepted_venue_queries == response["academic_classic_queries"]
    assert paper_search.get_plan_fallback_reason(plan) is None
    assert diagnostics["plannerFallbackReason"] is None and len(calls) == 1


def test_v25_planner_only_reports_channels_backfilled_from_heuristics(model_factory, routing):
    response = _plan().model_dump()
    response.pop("accepted_venue_queries")
    response["vllm_recent_queries"] = []
    model, _ = model_factory(lambda _: response)
    diagnostics = {}
    plan = paper_search.plan_research_query(
        "mixed token scheduling", model, Deadline(30), routing=routing, diagnostics=diagnostics
    )
    assert plan.accepted_venue_queries == response["academic_classic_queries"]
    assert plan.vllm_recent_queries
    assert diagnostics["plannerFallbackReason"] == "channel_backfill: vllm_recent_queries (empty)"


@pytest.mark.parametrize(
    "venue,name,tier",
    [
        ("OSDI 2024", "OSDI 2024", "ccf_a"),
        ("ASPLOS 2025", "ASPLOS 2025", "ccf_a"),
        ("USENIX ATC 2024", "USENIX ATC 2024", "ccf_a"),
        ("ATC 2024 (USENIX)", "USENIX ATC 2024", "ccf_a"),
        ("FAST 2025", "FAST 2025", "ccf_a"),
        ("EuroSys 2025", "EuroSys 2025", "ccf_a"),
        ("NeurIPS 2024", "NeurIPS 2024", "ccf_a"),
        ("Annual Meeting of the Association for Computational Linguistics", "ACL", "ccf_a"),
        ("MLSys 2025", "MLSys 2025", "top_venue"),
        ("ICLR 2025", "ICLR 2025", "top_venue"),
        ("SoCC 2024", "SoCC 2024", "top_venue"),
    ],
)
def test_v25_venue_precision_distinguishes_ccf_a_from_other_top_venues(venue, name, tier):
    assert paper_search.classify_venue(venue) == (name, tier, "accepted")


@pytest.mark.parametrize(
    "venue",
    [
        "NeurIPS 2024 Workshop on Efficient Inference",
        "ACL Graph",
        "A MICRO batch study",
        "microscope",
        "arXiv preprint",
        "ATC 2024",
        "Submitted to OSDI 2024",
    ],
)
def test_v25_venue_guards_reject_workshops_and_ambiguous_acronyms(venue):
    assert paper_search.classify_venue(venue)[1] not in {"ccf_a", "top_venue"}


@pytest.mark.parametrize("field", ["comment", "journal_ref"])
def test_v25_arxiv_publication_metadata_overrides_preprint_location(field):
    assert paper_search.classify_venue("arXiv", **{field: "Accepted to OSDI 2024"}) == (
        "OSDI 2024",
        "ccf_a",
        "accepted",
    )


@pytest.mark.parametrize(
    "metadata,expected",
    [
        ({"journalRef": "OSDI 2024"}, ("OSDI 2024", "ccf_a", "accepted")),
        ({"comment": "Accepted to ASPLOS 2025"}, ("ASPLOS 2025", "ccf_a", "accepted")),
        (
            {"comment": "NeurIPS 2024 Workshop on Serving"},
            ("NeurIPS 2024 Workshop on Serving", "preprint", "preprint"),
        ),
        ({}, ("arXiv 2026", "preprint", "preprint")),
    ],
)
def test_v25_arxiv_atom_extracts_journal_reference_and_acceptance_comment(metadata, expected):
    paper = {**_paper(), **metadata}
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.host == "export.arxiv.org"
        return httpx.Response(200, content=_atom([paper]))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipt = paper_search.search_papers(
            client,
            {"groups": [["token scheduling"]], "reason": "检索调度机制。"},
            START,
            END,
            "recent",
            Deadline(30),
        )
    assert len(rows) == len(requests) == 1 and receipt["status"] == "complete"
    row = rows[0]
    assert (
        tuple(row[field] for field in ("venueName", "venueTier", "publicationStatus")) == expected
    )
    assert row["journalRef"] == metadata.get("journalRef", "")
    assert row["comment"] == metadata.get("comment", "")
    assert row["arxivId"] == paper["arxivId"] and row["summary"] == paper["summary"]


def test_v25_accepted_venue_tracks_merge_crossref_openalex_and_arxiv_without_dblp():
    paper = _paper()
    work = _work(paper, citations=100)
    work["type"] = "conference-paper"
    work["primary_location"]["source"] = {"display_name": "MLSys", "type": "conference"}
    crossref = _crossref_item(paper)
    crossref["title"] = [paper["title"].upper().replace(" ", " - ")]
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.host in {"api.openalex.org", "api.crossref.org", "export.arxiv.org"}
        if request.url.host == "api.openalex.org":
            assert request.url.path == "/works"
            assert request.url.params["filter"] == (
                "has_abstract:true,type:article|conference-paper,primary_location.source.type:conference|journal"
            )
            assert "proceedings-article" not in request.url.params["filter"]
            assert "publication_date" not in request.url.params["filter"]
            return httpx.Response(200, json={"results": [work]})
        if request.url.host == "api.crossref.org":
            assert request.url.scheme == "https" and request.url.path == "/works"
            assert request.url.params["filter"] == "type:proceedings-article"
            return httpx.Response(200, json={"message": {"items": [crossref]}})
        return httpx.Response(200, content=_atom([paper]))

    plan = _plan().model_copy(update={"accepted_venue_queries": ["token scheduling"]})
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        accepted, receipts = paper_search.search_accepted_venue_papers(
            client, plan, START, END, Deadline(30)
        )
        recent, _ = paper_search.search_recent_papers_v2(client, plan, START, END, Deadline(30))
    assert len(accepted) == 1
    combined = paper_search._dedupe_papers([*recent, *accepted])
    assert len(combined) == 1
    row = combined[0]
    assert row["id"] == paper["id"] and row["arxivId"] == paper["arxivId"]
    assert row["version"] == paper["version"] and row["url"] == paper["url"]
    assert row["summary"] == row["abstract"] == paper["summary"]
    assert (row["venueName"], row["venueTier"], row["publicationStatus"]) == (
        "OSDI 2024",
        "ccf_a",
        "accepted",
    )
    assert row["citationCount"] == 500
    assert set(row["sourceOrigins"]) >= {"openalex_venue", "crossref", "arxiv"}
    assert {receipt["source"] for receipt in receipts} == {"OpenAlex", "Crossref"}
    assert all(receipt["status"] == "complete" for receipt in receipts)
    openalex_requests = [r for r in requests if r.url.host == "api.openalex.org"]
    assert len(openalex_requests) == 2
    assert openalex_requests[0].url.params["sort"] == "cited_by_count:desc"
    assert "sort" not in openalex_requests[1].url.params


@pytest.mark.parametrize("exact_match", [True, False])
def test_v25_crossref_enrichment_requires_exact_normalized_title_and_preserves_source(exact_match):
    paper = {
        **_paper(),
        "sourceOrigin": "arxiv",
        "venueName": "arXiv 2026",
        "venueTier": "preprint",
        "publicationStatus": "preprint",
    }
    before = paper.copy()
    unrelated = _crossref_item({**paper, "title": paper["title"] + " unrelated extension"})
    items = [unrelated]
    if exact_match:
        match = _crossref_item(paper, venue="MLSys", year=2025)
        match["title"] = [paper["title"].upper().replace(" ", " - ")]
        items.append(match)
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.host == "api.crossref.org" and request.url.path == "/works"
        assert request.url.params["query.title"] == paper["title"]
        assert "filter" not in request.url.params
        return httpx.Response(200, json={"message": {"items": items}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipts = paper_search.enrich_papers_with_crossref_venue(
            client, [paper], Deadline(30)
        )
    assert rows[0] is paper and len(requests) == 1
    assert receipts[0]["status"] == "complete" and receipts[0]["returned"] == int(exact_match)
    for field in ("id", "arxivId", "title", "summary", "url", "version", "sourceOrigin"):
        assert paper[field] == before[field]
    if exact_match:
        assert (paper["venueName"], paper["venueTier"], paper["publicationStatus"]) == (
            "MLSys 2025",
            "top_venue",
            "accepted",
        )
        assert set(paper["sourceOrigins"]) == {"arxiv", "crossref"}
    else:
        assert paper == before


@pytest.mark.parametrize("failure", ["http", "timeout", "json", "schema"])
def test_v25_semantic_scholar_errors_stop_without_retry_or_sleep(monkeypatch, failure):
    requests = []
    monkeypatch.setattr(paper_search.time, "sleep", lambda _: pytest.fail("unexpected sleep"))

    def handle(request):
        requests.append(request)
        assert request.url.host == "api.semanticscholar.org"
        if failure == "timeout":
            raise httpx.ReadTimeout("offline failure", request=request)
        if failure == "http":
            return httpx.Response(503)
        if failure == "json":
            return httpx.Response(200, content=b"not JSON")
        return httpx.Response(200, json={"data": None})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipts = paper_search.search_semantic_scholar_papers(
            client, ["token scheduling", "continuous batching"], Deadline(30)
        )
    assert rows == [] and len(requests) == len(receipts) == 1
    assert receipts[0]["status"] == "unavailable" and receipts[0]["returned"] == 0


@pytest.mark.parametrize("ccf_a_count", [3, 4])
@pytest.mark.parametrize("recent_count", [1, 2])
def test_v25_fulltext_pool_protects_ccf_a_and_recent_slots(routing, ccf_a_count, recent_count):
    accepted = [
        {
            **_paper(n, period="classic"),
            "venueName": "OSDI 2024",
            "venueTier": "ccf_a",
            "publicationStatus": "accepted",
            "citationCount": 1,
        }
        for n in range(1, ccf_a_count + 1)
    ]
    recent = [_paper(n) for n in range(21, 21 + recent_count)]
    highly_cited = [
        {**_paper(n, period="classic"), "citationCount": 1000000, "venueTier": "preprint"}
        for n in range(101, 107)
    ]
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("selection is local"))
    ) as client:
        session = PaperSession(
            _workflow(client, None, routing, plan=_plan()), Deadline(30), uncapped=False
        )
        session.papers = [*highly_cited, *recent, *accepted]
        session.next_action = "select_paper_full_texts"
        assert session.step("select_paper_full_texts") == "fetch_paper_full_text"
    selected = session._selected
    assert len(selected) == len({p["id"] for p in selected}) == 6
    assert sum(p.get("venueTier") == "ccf_a" for p in selected) == ccf_a_count
    assert sum(p["period"] == "recent" for p in selected) == recent_count
    assert session.coverage["selectedFullTextIds"] == [p["id"] for p in selected]


def test_v25_venue_coverage_deduplicates_sources_and_only_counts_accepted_cards(routing):
    papers = [
        {**_paper(n, period="classic"), "venueTier": tier, "publicationStatus": "accepted"}
        for n, tier in ((1, "ccf_a"), (2, "ccf_a"), (3, "top_venue"))
    ]
    cards = [_v25_paper_card(paper) for paper in papers]
    cards[1].method.key_idea = ""
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("coverage is local"))
    ) as client:
        state = _workflow(client, None, routing, plan=_plan())
        session = PaperSession(state, Deadline(30))
        session.papers = [*papers, papers[0].copy(), _paper(4)]
        session.paper_cards = cards
        session._sync()
    summary = session.retrieval_coverage
    assert isinstance(summary, RetrievalCoverageSummary)
    assert summary.accepted_venue_papers == 3 and summary.ccf_a_papers_read == 1
    assert session.coverage["acceptedVenue"] == {
        "fetched": 3,
        "ccfA": 2,
        "topVenue": 1,
        "peerReviewed": 0,
        "ccfAPapersRead": 1,
    }
    assert state.retrieval_coverage_summary is summary


@pytest.mark.parametrize("point_count", [2, 3])
def test_v25_clean_abstract_design_card_passes_with_engineering_applicability(point_count):
    original = _v25_paper_card(point_count=point_count)
    card = paper_reading._clean_v2_card(original)
    assert len(card.method.key_idea) <= 100 and len(card.method.design_points) == point_count
    assert all(isinstance(point, DesignPoint) for point in card.method.design_points)
    assert card.vllm_relation == card.ascend_relevance == ""
    assert 0 < len(card.effects_and_limits.engineering_applicability) <= 80
    assert (card.venue_name, card.venue_tier, card.publication_status) == (
        "OSDI 2024",
        "ccf_a",
        "accepted",
    )
    assert (
        audit_paper_design_abstraction(
            card.method.key_idea, card.method.concrete_design, card.method.design_points
        )
        == []
    )
    assert card._abstraction_issues == PaperSession._card_issues(card) == []
    assert card.evidence_refs == original.evidence_refs


@pytest.mark.parametrize(
    "fault,expected",
    [
        ("Algorithm 1", "Algorithm 1"),
        ("6.5K 行 Python", "6.5K 行 Python"),
        ("FlashInfer", "FlashInfer"),
        ("four_points", "2–3"),
        ("long_idea", "key_idea"),
    ],
)
def test_v25_design_abstraction_issues_route_to_actionable_revision(routing, fault, expected):
    card = _v25_paper_card(point_count=3)
    if fault == "four_points":
        card.method.design_points.append(card.method.design_points[0].model_copy(deep=True))
    elif fault == "long_idea":
        card.method.key_idea = "核心洞察" * 41
        assert len(card.method.key_idea) > 160
    else:
        card.method.design_points[0].mechanism += f"使用 {fault}。"
    card = paper_reading._clean_v2_card(card)
    issues = PaperSession._card_issues(card)
    assert issues and any(expected in issue for issue in issues)
    assert card._abstraction_issues
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("review is local"))
    ) as client:
        session = PaperSession(_workflow(client, None, routing, plan=_plan()), Deadline(60))
        session.paper_cards = [card]
        session.next_action = "review_paper_card"
        assert session.step("review_paper_card") == "route_paper_card"
        assert session.step("route_paper_card") == "revise_paper_card"
    assert session._failed_cards[card.paper_id] == issues
    assert (
        session._failed_drafts[card.paper_id]["evidence_refs"] == card.model_dump()["evidence_refs"]
    )


@pytest.mark.parametrize("field", ["problem", "optimization"])
@pytest.mark.parametrize(
    "leak",
    ["vllm/v1/worker.py", "_prepare_input", "BatchExpansionTop1Scorer", "@sroy745", "新增 477 行"],
)
def test_v25_pr_macro_prose_gate_sends_exact_feedback_and_accepts_repair(
    model_factory, routing, field, leak
):
    source = _pr(summary=DESCRIPTION + f" Implementation notes: {leak}.")
    draft = _pr_card_data(source)
    draft[field] += f"涉及 {leak}。"
    card = PRProgressCard.model_validate(draft)
    assert audit_pr_macro_readability(card.problem, card.optimization)
    records = query._pr_card_issue_records(card, source)
    assert any(
        issue["code"] == "code_level_pr_prose"
        and issue["field"] == field
        and leak in issue["reason"]
        for issue in records
    )

    def answer(data):
        result = _pr_answer(data)
        if not data["previousCards"]:
            result["prDecisions"][0]["card"][field] = draft[field]
        return result

    model, calls = model_factory(answer)
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("repair uses supplied evidence"))
    ) as client:
        state = _workflow(client, model, routing, plan=_plan())
        state.pull_requests = [source]
        state.coverage["searchTerms"] = ["token scheduling"]
        session = PRSession(state, max_cards=16)
        assert session._draft_pr() == "repair_pr_fields"
        repair_issues = list(session._v2_repair_issues)
        assert any(
            issue["code"] == "code_level_pr_prose"
            and issue["field"] == field
            and leak in issue["reason"]
            for issue in repair_issues
        )
        assert session._repair_pr_fields() == "review_pr"
    assert len(calls) == 2
    repair_payload = calls[-1][1]
    assert repair_payload["reviewIssues"] == repair_issues
    assert repair_payload["expectedPRIds"] == [source["id"]]
    assert repair_payload["previousCards"][0][field] == draft[field]
    assert session._v2_repair_ids == [] and len(session.pr_cards) == 1
    repaired = session.pr_cards[0]
    assert audit_pr_macro_readability(repaired.problem, repaired.optimization) == []
    assert query._pr_card_issue_records(repaired, source) == []


@pytest.mark.parametrize(
    "fault,code,detail",
    [
        ("number", "numeric_claim_unbound", "88% (throughput)"),
        ("route", "invalid_route_id", "路线标识"),
        ("code", "code_level_pr_prose", "_prepare_input"),
    ],
)
def test_v25_failed_direct_pr_retains_specific_reason_in_pending_appendix(
    model_factory, routing, fault, code, detail
):
    source = _pr()

    def answer(data):
        result = _pr_answer(data)
        card = result["prDecisions"][0]["card"]
        if fault == "number":
            card["effects_and_limits"]["result_summary"] = "作者报告吞吐提升 88%。"
        elif fault == "route":
            card["route_id"] = "pr-1"
        else:
            card["problem"] += "涉及 _prepare_input。"
        return result

    model, calls = model_factory(answer)
    extracted = query.extract_pr_cards_v2(
        "token scheduling", [source], model, Deadline(30), routing=routing
    )
    assert extracted["repairPRIds"] == [source["id"]]
    assert any(issue["code"] == code for issue in extracted["_repairIssues"])
    repaired = query.repair_pr_cards_v2(
        "token scheduling",
        extracted["_draftCards"],
        [source],
        model,
        Deadline(30),
        routing=routing,
        source_ids=extracted["repairPRIds"],
        issues=extracted["_repairIssues"],
        decisions=extracted["prDecisions"],
    )
    assert len(calls) == 2 and repaired["prCards"] == []
    decision = repaired["prDecisions"][0]
    assert decision["relevance"] == "direct" and decision["cardStatus"] == "failed"
    assert detail in decision["cardReason"]
    assert "已尝试结合文件与讨论补证，仍不足以形成可核验的工程卡片。" not in decision["cardReason"]
    report = {"prProgress": [], "prCards": [], "prDecisions": repaired["prDecisions"]}
    query._set_pr_coverage_v2(report, [source])
    appendix = report["pendingPrAppendix"]
    assert len(appendix) == 1 and appendix[0]["id"] == source["id"]
    assert appendix[0]["relevance"] == "direct" and appendix[0]["cardStatus"] == "failed"
    assert appendix[0]["reason"] == decision["cardReason"]
    assert report["prCoverage"]["directPrTotal"] == report["prCoverage"]["droppedShellPrCount"] == 1


@pytest.fixture
def r5_archive():
    archive = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r5/report.json"
    if not archive.is_file():
        pytest.skip("R5 benchmark archive is not available")
    return json.loads(archive.read_text(encoding="utf-8"))


def test_round6_r5_archive_prioritizes_21688_in_balanced_read_pool(r5_archive):
    sources = r5_archive["pullRequests"]
    original_order = [source["id"] for source in sources]
    ranked = query._prioritize_prs_v2(sources, r5_archive["coverage"]["searchTerms"])
    pool = ranked[:16]
    assert "pr-vllm-ascend-21688" in {source["id"] for source in pool}
    assert Counter(source["repository"] for source in pool) == {ASCEND: 8, CORE: 8}
    assert [source["repository"] for source in pool] == [ASCEND, CORE] * 8
    assert Counter(source["id"] for source in ranked) == Counter(original_order)
    assert [source["id"] for source in sources] == original_order


@pytest.mark.parametrize(
    "source_id,claim,problem,optimization,conditions,expected_sample",
    [
        pytest.param(
            "pr-vllm-ascend-21624",
            "DP8 TP8 DCP8 对照组的 TPOT 41.83 ms，11,262 tokens/s；"
            "未分片模块的显存占用约 64.86 GiB。",
            "多卡部署中复制投影与共享专家权重，占用可用于缓存的显存。",
            "在固定专家并行拓扑内，对投影与共享专家分别分片，减少重复存储。",
            "作者使用 A5 设备比较局部分片与对照拓扑；显存表统计权重，不代表服务总占用。",
            [
                ("44.8", "us", "latency", 0),
                ("42.1", "us", "latency", 0),
                ("68.1", "us", "latency", 0),
                ("67.7", "us", "latency", 0),
            ],
            id="21624-tpot-throughput-rounded-memory",
        ),
        pytest.param(
            "pr-vllm-ascend-20311",
            "SP only 配置下，相对 No PP / no SP，TTFT 降低 +25.48%。",
            "模型扩展到多卡后，流水线切分和序列通信会改变首字等待。",
            "支持流水线与序列并行组合，并在同一负载下分别比较两者的影响。",
            "作者比较 Qwen 模型的并行策略；百分比以未启用两种策略的对应负载为基线。",
            [
                ("+25.48%", "%", "ttft", -1),
                ("+10.60%", "%", "tpot", -1),
                ("+28.79%", "%", "throughput", 1),
                ("+20.56%", "%", "ttft", -1),
                ("+18.75%", "%", "tpot", -1),
                ("+35.23%", "%", "throughput", 1),
                ("+13.53%", "%", "ttft", -1),
                ("+7.72%", "%", "tpot", -1),
            ],
            id="20311-positive-ttft-improvement-is-a-decrease",
        ),
        pytest.param(
            "pr-vllm-ascend-20485",
            "作者报告 Prefill Gain 2.96×，同时需要核对解码代价。",
            "混合状态模型的投机解码需要正确回放和提交已接受的状态。",
            "保存状态回放记录并按接受前缀提交，使投机解码与阶段分离协同工作。",
            "作者在 A3 的 Qwen 模型上比较 SSM 与基线，收益依赖输入输出长度和并发。",
            [("84.91%", "%", "accuracy", 0), ("85.67%", "%", "accuracy", 0)],
            id="20485-prefill-gain-column",
        ),
        pytest.param(
            "pr-vllm-54627",
            "作者报告吞吐接近不变，变化为 −2.4% / −4.1%。",
            "单引擎中预填充频繁打断解码，已有准入间隔只在数据并行时生效。",
            "将预填充准入间隔用于单引擎，让解码连续推进，并在无解码工作时及时准入。",
            "作者在 Kimi 模型的长上下文轨迹上联合启用准入间隔与已有选项，不能单独归因。",
            [
                ("+44.7%", "%", "throughput", 1),
                ("+44.3%", "%", "throughput", 1),
                ("+7.9%", "%", "throughput", 1),
                ("+15.6%", "%", "throughput", 1),
                ("+5.5%", "%", "throughput", 1),
                ("+6.0%", "%", "throughput", 1),
                ("44%", "%", "throughput", 1),
                ("−2.4%", "%", None, -1),
            ],
            id="54627-archived-throughput-deltas",
        ),
    ],
)
def test_round6_r5_direct_prs_bind_real_metrics_and_persist_fabricated_claims(
    r5_archive,
    model_factory,
    routing,
    source_id,
    claim,
    problem,
    optimization,
    conditions,
    expected_sample,
):
    source = next(source for source in r5_archive["pullRequests"] if source["id"] == source_id)
    decision = next(row for row in r5_archive["prDecisions"] if row["sourceId"] == source_id)
    assert decision["relevance"] == "direct" and decision["cardStatus"] == "failed"
    data = _pr_card_data(source)
    data.update(problem=problem, optimization=optimization)
    data["effects_and_limits"].update(
        result_summary=claim,
        experimental_conditions=conditions,
        limitations="仅为作者报告，尚未在目标设备和负载上独立复现。",
    )
    card = query._bind_pr_card(data, source)
    assert card.evidence_refs and all(ref.source_id == source_id for ref in card.evidence_refs)
    assert query._pr_card_issue_records(card, source) == []

    fabricated = card.model_copy(deep=True)
    fabricated.effects_and_limits.result_summary = "延迟降低 88%。"
    issues = query._pr_card_issue_records(fabricated, source)
    assert len(issues) == 1
    issue = issues[0]
    assert issue["code"] == "numeric_claim_unbound" and issue["field"] == "effects_and_limits"
    assert issue["unboundNumbers"] == ["88% (latency)"]
    assert issue["unboundDetails"] == [
        {
            "raw": "88%",
            "unit": "%",
            "metric": "latency",
            "direction": -1,
            "sentence": "效果: 延迟降低 88%",
        }
    ]
    assert issue["sourceFactsSample"] == [
        {"raw": raw, "unit": unit, "metric": metric, "direction": direction}
        for raw, unit, metric, direction in expected_sample
    ]
    assert not issue["omitted_arms"] and issue["missingReason"] in issue["reason"]

    def answer(payload):
        return {
            "prDecisions": [
                {
                    "sourceId": source_id,
                    "relevance": "direct",
                    "reason": "直接改变并行或调度机制。",
                    "card": fabricated.model_dump(mode="json"),
                }
            ]
        }

    model, calls = model_factory(answer)
    extracted = query.extract_pr_cards_v2(
        r5_archive["query"], [source], model, Deadline(30), routing=routing
    )
    assert len(calls) == 1 and extracted["prCards"] == []
    assert extracted["repairPRIds"] == [source_id]
    assert extracted["_repairIssues"] == [
        {**issue, "attempt": 1, "errorType": "PRCardValidationError"}
    ]
    _assert_persisted_pr_repair_issues(extracted["_repairIssues"], extracted["_batchDiagnostics"])
    draft = extracted["_batchDiagnostics"][0]["rejectedDraft"]
    assert draft == {
        "prId": source_id,
        "routeId": card.route_id,
        "problem": problem,
        "optimization": optimization,
        "effectsAndLimits": {
            "resultSummary": "延迟降低 88%。",
            "experimentalConditions": conditions,
            "limitations": data["effects_and_limits"]["limitations"],
        },
    }


def test_round6_cjk_comma_keeps_tpot_and_thousands_throughput_separate():
    source = _pr(
        summary="| Configuration | TPOT (ms) | Output throughput (tokens/s) |\n"
        "|---|---:|---:|\n| DP8 TP8 DCP8 | 41.83 | 11,262 |"
    )
    claim = "TPOT 41.83 ms，11,262 tokens/s"
    assert query._pr_numeric_text(claim, source) == "TPOT 41.83 ms, 11,262 tokens/s"
    data = _pr_card_data(source)
    data["effects_and_limits"]["result_summary"] = claim
    assert query._pr_card_issue_records(query._bind_pr_card(data, source), source) == []


@pytest.mark.parametrize("long_body", [False, True])
def test_round6_pr_excerpt_unfolds_hard_wrapped_throughput_as_one_block(long_body):
    # A complete offline paragraph covers what R5's already-truncated #54627
    # snapshot cannot recover: the metric label on the omitted wrapped line.
    paragraph = (
        "Throughput is close to unchanged over the same runs, as expected for a change that\n"
        "defers prefill admission rather than removing work. Output throughput changes by\n"
        "(−2.4%) and by (−4.1%) at the two measured concurrencies."
    )
    noise = "\n\n".join(["Unrelated setup details for the scheduler." * 5] * 15)
    body = (
        f"## Purpose\nDefer prefill admission.\n\n{noise}\n\n"
        f"## Serving results\n{paragraph}\n\n{noise}"
        if long_body
        else paragraph
    )
    excerpt = pr_excerpt(body, lambda text: "−4.1%" in text, limit=900)
    assert len(excerpt) <= 900
    assert " ".join(paragraph.split()) in excerpt
    if long_body:
        assert len(body) > 900 and "[…]" in excerpt
    else:
        assert "[…]" not in excerpt
    source = _pr(54627, summary=excerpt)
    data = _pr_card_data(source)
    data["effects_and_limits"]["result_summary"] = "作者报告吞吐变化 −2.4% / −4.1%。"
    assert query._pr_card_issue_records(query._bind_pr_card(data, source), source) == []


@pytest.mark.parametrize("year", [None, "2025", True, 2025.0, 1899, 2101])
def test_round6_venue_year_ignores_malformed_or_out_of_range_fallbacks(year):
    assert paper_search.classify_venue("OSDI", year=year) == ("OSDI", "ccf_a", "accepted")
    assert paper_search.classify_venue("OSDI '24", year=year) == ("OSDI 2024", "ccf_a", "accepted")


def test_round6_venue_year_and_workshop_main_track_guards():
    assert paper_search.classify_venue("OSDI", year=2025) == ("OSDI 2025", "ccf_a", "accepted")
    assert paper_search.classify_venue("OSDI '24", year=2025) == ("OSDI 2024", "ccf_a", "accepted")
    name, tier, status = paper_search.classify_venue(
        "NeurIPS 2024 Workshop on Efficiency", source_type="conference"
    )
    assert name == "NeurIPS 2024 Workshop on Efficiency"
    assert tier not in {"ccf_a", "top_venue"} and status != "accepted"


def test_round6_arxiv_atom_venue_recovery_batches_openalex_ids_and_excludes_workshops():
    atom_papers = [
        {**_paper(1), "journalRef": "OSDI '24"},
        {**_paper(2), "comment": "Accepted to OSDI '24"},
        {**_paper(3), "comment": "NeurIPS 2024 Workshop on Efficiency"},
    ]
    papers = []
    for paper in atom_papers:
        work = _work(paper, year=2023)
        work["primary_location"]["source"] = {"display_name": "arXiv", "type": "preprint"}
        row = paper_search._openalex_paper(work)
        assert row["sourceOrigin"] == "openalex" and row["publicationStatus"] != "accepted"
        papers.append(row)
    duplicate = papers[0].copy()
    accepted = {
        **_paper(4),
        "venueName": "SOSP 2025",
        "publicationStatus": "accepted",
        "sourceOrigin": "arxiv",
    }
    papers.extend([duplicate, accepted])
    original = [paper.copy() for paper in papers]
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.host == "export.arxiv.org"
        assert dict(request.url.params) == {
            "id_list": ",".join(paper["arxivId"] for paper in atom_papers),
            "max_results": "3",
        }
        return httpx.Response(200, content=_atom(atom_papers))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        enriched, receipts = paper_search.enrich_papers_with_arxiv_atom_venues(
            client, papers, Deadline(30)
        )
    assert len(requests) == 1 and enriched is papers
    assert receipts == [
        {
            "source": "arXiv",
            "track": "arxiv_id_venue_enrichment",
            "arxivIds": [paper["arxivId"] for paper in atom_papers],
            "status": "complete",
            "returned": 2,
            "matchedCount": 3,
            "candidateCount": 3,
        }
    ]
    for paper in [papers[0], papers[1], duplicate]:
        assert tuple(paper[key] for key in ("venueName", "venueTier", "publicationStatus")) == (
            "OSDI 2024",
            "ccf_a",
            "accepted",
        )
        assert paper["venue"] == paper["venueOrYear"] == "OSDI 2024"
        assert "'24" in paper["venueEvidence"]
    assert papers[2] == {**original[2], "comment": atom_papers[2]["comment"]}
    assert accepted == original[4]
    for before, after in zip(original, papers, strict=True):
        assert all(after[key] == before[key] for key in ("id", "url", "summary", "sourceOrigin"))


def test_round6_fulltext_front_matter_recovers_osdi_two_digit_year():
    statement = (
        "Appears in Proceedings of the 18th USENIX Symposium on Operating Systems "
        "Design and Implementation (OSDI '24)"
    )
    paper = {
        **_paper(fulltext=True),
        "year": 2023,
        "venueName": "arXiv 2023",
        "venueTier": "preprint",
        "publicationStatus": "preprint",
    }
    paper["fullText"]["blocks"].insert(
        0, {"id": "B000", "section": "Front matter", "text": statement}
    )
    assert paper_search.enrich_paper_venue_from_fulltext(paper) is True
    assert tuple(paper[key] for key in ("venueName", "venueTier", "publicationStatus")) == (
        "OSDI 2024",
        "ccf_a",
        "accepted",
    )
    assert paper["venue"] == paper["venueOrYear"] == "OSDI 2024"
    assert paper["venueEvidence"] == statement
    assert paper_search.enrich_paper_venue_from_fulltext(paper) is False


@pytest.mark.parametrize(
    "index,section,text",
    [
        (0, "Body", "We compare schedulers described at OSDI '24."),
        (0, "Related Work", "Earlier work appears in Proceedings of OSDI '24."),
        (0, "References", "Proceedings of OSDI '24."),
        (2, "Introduction", "Earlier work appears in Proceedings of OSDI '24."),
        (0, "Front matter", "Accepted to NeurIPS 2024 Workshop on Efficiency."),
        (0, "Front matter", "Submitted to OSDI '24; under review."),
    ],
)
def test_round6_fulltext_venue_recovery_ignores_body_mentions_and_non_main_tracks(
    index, section, text
):
    paper = {**_paper(fulltext=True), "venueTier": "preprint", "publicationStatus": "preprint"}
    paper["fullText"]["blocks"].insert(
        index, {"id": "venue-mention", "section": section, "text": text}
    )
    before = paper.copy()
    assert paper_search.enrich_paper_venue_from_fulltext(paper) is False
    assert paper == before


def test_round6_fulltext_selection_prioritizes_direct_priority_one_ccf_a_over_citations(routing):
    direct = {
        **_paper(1, period="classic"),
        "citationCount": 0,
        "venueTier": "ccf_a",
        "publicationStatus": "accepted",
    }
    related = []
    for number in range(2, 10):
        paper = {
            **_paper(number, period="classic"),
            "citationCount": 10**12,
            "venueTier": "ccf_a",
            "publicationStatus": "accepted",
        }
        paper["triage"].update(relevance="related", priority=2)
        assert PaperSession._rank(paper) > PaperSession._rank(direct)
        related.append(paper)
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("full-text selection is local"))
    ) as client:
        session = PaperSession(
            _workflow(client, None, routing, plan=_plan()), Deadline(30), uncapped=False
        )
        session.papers = [*related, direct]
        assert session._select_paper_full_texts() == "fetch_paper_full_text"
    assert len(session._selected) == 6 and session._selected[0] is direct
    assert session.coverage["selectedFullTextIds"][0] == direct["id"]
    assert all(paper["triage"]["relevance"] == "related" for paper in session._selected[1:])


@pytest.mark.parametrize("compacted", [False, True])
@pytest.mark.parametrize("copies", [1, 2])
def test_round6_paper_reader_keeps_one_canonical_reading_disclaimer(
    model_factory, routing, compacted, copies
):
    paper = _paper(fulltext=True)
    if compacted:
        paper["fullText"]["blocks"].append(
            {"id": "B004", "section": "Discussion", "text": METHOD * 1500}
        )
    disclaimer = "阅读依据为跨章节节选，未覆盖全部正文细节；图表未进行视觉核验。"

    def answer(data):
        assert data["readingScope"]["compacted"] is compacted
        result = _paper_answer(data)
        result["effects_and_limits"]["limitations"] = (
            "尚未在 Ascend 设备上复现。" + disclaimer * copies
        )
        return result

    model, calls = model_factory(answer)
    card = paper_reading.read_paper_card_v2(
        paper, "token scheduling", _plan(), model, Deadline(30), routing=routing
    )
    assert len(calls) == 1 and card.read_depth == "fulltext" and card.evidence_refs
    limitations = card.effects_and_limits.limitations
    assert "尚未在 Ascend 设备上复现" in limitations
    assert limitations.count("阅读依据为跨章节节选") == int(compacted)
    assert limitations.count("未覆盖全部正文细节") == int(compacted)
    assert limitations.count("图表未进行视觉核验") == 1


@pytest.mark.parametrize(
    "conditions,flagged",
    [
        ("使用 B200 GPU，约 3000 行 Python。", True),
        ("使用 B200 GPU，about 3000 lines of Python。", True),
        ("固定模型和混合请求负载，使用 B200 GPU。", False),
    ],
)
def test_round6_paper_conditions_exclude_code_lines(conditions, flagged):
    card = _v25_paper_card()
    card.effects_and_limits.experimental_conditions = conditions
    issues = PaperSession._card_issues(card)
    assert len(issues) == int(flagged)
    if flagged:
        assert "experimental_conditions" in issues[0] and "代码行数" in issues[0]


@pytest.mark.parametrize("length", [84, 85, 86])
def test_round6_engineering_applicability_uses_one_shared_85_char_limit(length):
    assert MAX_ENGINEERING_APPLICABILITY_CHARS == 85
    card = _v25_paper_card()
    card.effects_and_limits.engineering_applicability = " " + "用" * length + " "
    shared_issues = audit_paper_design_abstraction(
        card.method.key_idea,
        card.method.concrete_design,
        card.method.design_points,
        engineering_applicability=card.effects_and_limits.engineering_applicability,
    )
    session_issues = PaperSession._card_issues(card)
    for issues in (shared_issues, session_issues):
        assert len(issues) == int(length > MAX_ENGINEERING_APPLICABILITY_CHARS)
        if issues:
            assert "engineering_applicability" in issues[0] and "85" in issues[0]


@pytest.mark.parametrize(
    "title,flagged", [("Chunked-prefills", True), ("限制预填充（Chunked-prefills）", False)]
)
def test_round6_paper_design_titles_require_chinese(title, flagged):
    card = _v25_paper_card()
    card.method.design_points[0].title = title
    issues = PaperSession._card_issues(card)
    assert len(issues) == int(flagged)
    if flagged:
        assert "design_points[0].title" in issues[0] and "中文标题" in issues[0]


@pytest.mark.parametrize(
    "title,expected",
    [
        ("带宽感知的放置算法（Placement Algorithm）", "带宽感知的放置算法（Placement Algorithm）"),
        (
            " ：“带宽感知的放置算法（Placement Algorithm）”' : ",
            "带宽感知的放置算法（Placement Algorithm）",
        ),
        ("（完整外层（嵌套括号））", "完整外层（嵌套括号）"),
        ("((中文机制))", "中文机制"),
        ("(A) text (B)", "(A) text (B)"),
        ("（中文甲）和（中文乙）", "（中文甲）和（中文乙）"),
        ("【中文标题】", "【中文标题】"),
        ("[中文标题]", "[中文标题]"),
        ("（已有未闭合（括号）", "（已有未闭合（括号）"),
    ],
)
def test_round7_clean_card_preserves_suffix_parentheses_and_only_peels_whole_wrappers(
    title, expected
):
    card = _v25_paper_card()
    card.method.design_points[0].title = title
    cleaned = paper_reading._clean_v2_card(card)
    assert cleaned.method.design_points[0].title == expected
    assert paper_reading._clean_v2_card(cleaned).method.design_points[0].title == expected


_R6_POD_CLAIM = "P99 请求延迟较 vLLM 最高降 42%（106.8 对 151.8 秒）。"


def test_round7_pod_single_character_decrease_adds_arithmetic_note(model_factory, routing):
    findings = paper_reading.audit_arithmetic_consistency(_R6_POD_CLAIM)
    assert len(findings) == 1
    finding = findings[0]
    assert (finding["from_val"], finding["to_val"], finding["claimed_pct"]) == (151.8, 106.8, 42.0)
    assert finding["actual_pct"] == pytest.approx(29.6, abs=0.05)
    assert finding["diff_pp"] == pytest.approx(12.4, abs=0.05)
    paper = _paper(fulltext=True)
    paper["fullText"]["blocks"][-1]["text"] += " " + _R6_POD_CLAIM

    def answer(data):
        result = _paper_answer(data)
        result["effects_and_limits"]["performance_summary"] = _R6_POD_CLAIM
        return result

    model, _ = model_factory(answer)
    card = paper_reading.read_paper_card_v2(
        paper, "推理调度", _plan(), model, Deadline(30), routing=routing
    )
    assert card.effects_and_limits.performance_summary == _R6_POD_CLAIM
    assert finding["note"] in card.effects_and_limits.limitations
    assert "29.6%" in card.effects_and_limits.limitations
    assert card.effects_and_limits.limitations.count("算术一致性核验提示") == 1


@pytest.mark.parametrize(
    "claim",
    [
        "注意力计算较独立优化内核最高提速 59%（均值 28%）",
        "能耗最高降 35%（均值 20.5%）",
        "端到端吞吐最高提升 22%",
        "最多降 17%（333 对 401.2 秒）",
        "升序排列，比较 106.8 对 151.8 秒。",
        "增量计算使用 42% 显存。",
    ],
)
def test_round7_arithmetic_does_not_infer_pairs_from_means_or_unrelated_words(claim):
    assert paper_reading.audit_arithmetic_consistency(claim) == []


@pytest.mark.parametrize("cue", ["减", "升", "增", "提速"])
def test_round7_arithmetic_recognizes_short_change_cues(cue):
    pair = "100 对 200" if cue == "减" else "200 对 100"
    findings = paper_reading.audit_arithmetic_consistency(f"吞吐{cue} 25%（{pair}）。")
    assert len(findings) == 1
    assert findings[0]["direction"] == ("decrease" if cue == "减" else "increase")


@pytest.mark.parametrize("bounded", [False, True])
@pytest.mark.parametrize("dashes", ["--", "---"])
def test_round7_leading_pipe_free_table_keeps_caption_headers_and_long_rows(bounded, dashes):
    caption = "A5 950DT Qwen PD Aggregation, num_speculative_tokens=7:"
    header = "Scenario | data_num | concurrency | TTFT/ms | Output Gain | Note"
    separator = "|".join([dashes] * 6)
    row = "baseline | 100 | 50 | 60502.7 | 1.65x | " + "测量" * 300
    table = "\n".join((caption, header, separator, row))
    body = "## Purpose\nPreserve the scheduler budget.\n\n## Test Result\n" + table
    if bounded:
        body += "\n\n" + "Unrelated background. " * 500
    excerpt = pr_excerpt(body, lambda text: "1.65x" in text, limit=1800)
    assert len(excerpt) <= 1800
    assert table in excerpt
    assert row in excerpt.splitlines()
    assert header in excerpt.splitlines()
    assert caption in excerpt.splitlines()


def test_round7_table_indices_skip_fences_and_stop_at_headings_or_blank_lines():
    lines = [
        "```markdown",
        "Fake | Header",
        "---|---",
        "fake | row",
        "```",
        "~~~",
        "| also | code |",
        "~~~",
        "Name | Value",
        ":---|---:",
        "baseline | 1.65x",
        "",
        "prose | alternative",
        "## Next | heading",
        "| Name | Value |",
        "| --- | --- |",
        "| real | 2 |",
    ]
    assert _table_line_indices(lines) == {8, 9, 10, 14, 15, 16}


_R6_SCHEDULER_FILES = [
    "tests/v1/core/test_scheduler.py",
    "tests/v1/core/utils.py",
    "vllm/config/scheduler.py",
    "vllm/v1/core/sched/scheduler.py",
]
_R6_CONTAINER_NOTE = (
    "Environment note: the host for these runs has no torch, so tests ran inside "
    "the vllm/vllm-openai-rocm:nightly image"
)


@pytest.mark.parametrize("heading", ["## Test Result", "## Test Plan"])
@pytest.mark.parametrize("field", ["body", "summary", "enrichmentText"])
def test_round7_scheduler_container_note_does_not_claim_backend_dependency(heading, field):
    pr = {**_pr(), "changedFiles": _R6_SCHEDULER_FILES, field: heading + "\n" + _R6_CONTAINER_NOTE}
    assert infer_ascend_signals(pr)["ascend_applicability"] == "portable_framework"


@pytest.mark.parametrize(
    "files,prose",
    [
        (["csrc/custom_kernel.cu"], _R6_CONTAINER_NOTE),
        (["vllm/platforms/rocm.py"], _R6_CONTAINER_NOTE),
        (["vllm/attention/flashinfer.py"], _R6_CONTAINER_NOTE),
        (_R6_SCHEDULER_FILES, _R6_CONTAINER_NOTE + "\nThe scheduler calls ROCm kernels."),
        (_R6_SCHEDULER_FILES, "Tested in a container; implementation requires CUDA ops."),
        (_R6_SCHEDULER_FILES, "Docker image processing uses torch.cuda for execution."),
        (_R6_SCHEDULER_FILES, "The image scheduler adds CUDA Graphs support."),
        ([], _R6_CONTAINER_NOTE),
    ],
)
def test_round7_hardware_files_and_real_kernel_dependencies_remain_authoritative(files, prose):
    pr = {**_pr(), "changedFiles": files, "body": "## Test Result\n" + prose}
    assert infer_ascend_signals(pr)["ascend_applicability"] == "cuda_specific_needs_port"


@pytest.mark.parametrize(
    "venue", ["ACM TACO 2025", "ACM Transactions on Architecture and Code Optimization"]
)
def test_round7_taco_is_an_accepted_ccf_a_venue(venue):
    assert paper_search.classify_venue(venue, year=2025) == ("ACM TACO 2025", "ccf_a", "accepted")


def test_round7_arxiv_keeps_raw_venue_fields_without_acceptance():
    raw = {**_paper(), "comment": "12 pages; under review", "journalRef": "arXiv preprint 2026"}
    paper = {**_paper(), "publicationStatus": "preprint", "venueTier": "preprint"}
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=_atom([raw])))
    ) as client:
        _, receipts = paper_search.enrich_papers_with_arxiv_atom_venues(
            client, [paper], Deadline(30)
        )
    assert paper["comment"] == raw["comment"]
    assert paper["journalRef"] == raw["journalRef"]
    assert paper["publicationStatus"] == "preprint"
    assert receipts[0]["returned"] == 0


@pytest.mark.parametrize("section", ["Front Matter", "Acknowledgements", "Footnote"])
def test_round7_fulltext_recovers_explicit_journal_acceptance_in_author_notes(section):
    paper = {**_paper(fulltext=True), "publicationStatus": "preprint", "year": 2024}
    statement = (
        "This paper was accepted by ACM Transactions on Architecture and Code Optimization (2025)."
    )
    paper["fullText"]["blocks"].append({"id": "author-note", "section": section, "text": statement})
    assert paper_search.enrich_paper_venue_from_fulltext(paper)
    assert (paper["venueName"], paper["venueTier"], paper["publicationStatus"]) == (
        "ACM TACO 2025",
        "ccf_a",
        "accepted",
    )


@pytest.mark.parametrize("publication_only", [False, True])
def test_round7_semantic_scholar_arxiv_identity_recovers_osdi_with_bounded_lookups(
    publication_only,
):
    papers = [
        {**_paper(n), "arxivId": f"2403.{2310 + n - 1:05}", "publicationStatus": "preprint"}
        for n in range(1, 9)
    ]
    papers.insert(0, {**_paper(10), "publicationStatus": "accepted"})
    requests = []
    venue = "USENIX Symposium on Operating Systems Design and Implementation"

    def handle(request):
        requests.append(request)
        assert request.url.host == "api.semanticscholar.org"
        assert request.url.params["fields"] == "title,venue,year,publicationVenue"
        assert max(request.extensions["timeout"].values()) <= 5
        return httpx.Response(
            200,
            json={
                "title": "A paper",
                "year": 2024,
                "venue": "" if publication_only else venue,
                "publicationVenue": {"name": venue},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipts = paper_search.enrich_papers_with_venue_metadata(
            client, papers, Deadline(30), max_lookups=6
        )
    assert rows is papers and len(requests) == len(receipts) == 6
    assert requests[0].url.path == "/graph/v1/paper/ARXIV:2403.02310"
    for paper in papers[1:7]:
        assert (paper["venueName"], paper["venueTier"], paper["publicationStatus"]) == (
            "OSDI 2024",
            "ccf_a",
            "accepted",
        )
        assert paper["venue"] == paper["venueOrYear"] == "OSDI 2024"
        assert venue in paper["venueEvidence"] and paper["arxivId"] in paper["venueEvidence"]
    assert papers[-1]["publicationStatus"] == "preprint"


@pytest.mark.parametrize("failure", [429, 500, "timeout", "invalid-json", "list-json", "unmocked"])
def test_round7_optional_venue_metadata_stops_on_first_error_without_sleep(monkeypatch, failure):
    requests = []
    monkeypatch.setattr(
        paper_search.time, "sleep", lambda _: pytest.fail("Optional lookup must never sleep")
    )

    def handle(request):
        requests.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("offline timeout", request=request)
        if failure == "unmocked":
            raise AssertionError("Optional URL is not served by this mock")
        if failure == "invalid-json":
            return httpx.Response(200, content=b"not json")
        return (
            httpx.Response(failure, headers={"Retry-After": "60"})
            if isinstance(failure, int)
            else httpx.Response(200, json=[])
        )

    papers = [_paper(1), _paper(2)]
    before = [paper.copy() for paper in papers]
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        _, receipts = paper_search.enrich_papers_with_venue_metadata(client, papers, Deadline(30))
    assert papers == before and len(requests) == len(receipts) == 1
    assert receipts[0]["returned"] == 0


def test_round7_venue_coverage_excludes_rejected_and_non_cs_journals(routing):
    venues = [
        ("OSDI", "ccf_a"),
        ("MLSys", "top_venue"),
        ("Journal of Systems", "peer_reviewed"),
        ("Chemistry Letters", "peer_reviewed"),
        ("Biology Reports", "peer_reviewed"),
        ("SOSP", "ccf_a"),
    ]
    papers = [
        {**_paper(n), "venueName": venue, "venueTier": tier, "publicationStatus": "accepted"}
        for n, (venue, tier) in enumerate(venues, 1)
    ]
    papers[-1]["triage"]["relevance"] = "excluded"
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("Coverage is local"))
    ) as client:
        session = PaperSession(_workflow(client, None, routing), Deadline(30))
        session.papers = papers + [papers[0].copy()]
        session.paper_cards = [_v25_paper_card(papers[0]), _v25_paper_card(papers[-1])]
        session._sync_coverage()
    assert session.retrieval_coverage.accepted_venue_papers == 3
    assert session.coverage["acceptedVenue"] == {
        "fetched": 3,
        "ccfA": 1,
        "topVenue": 1,
        "peerReviewed": 1,
        "ccfAPapersRead": 1,
    }


@pytest.mark.parametrize("field", ["key_idea", "engineering_applicability", "both"])
@pytest.mark.parametrize("low_deadline", [False, True])
def test_round7_paper_route_revises_then_compacts_retained_card_to_hard_limits(
    routing, field, low_deadline
):
    card = _v25_paper_card()
    if field in {"key_idea", "both"}:
        card.method.key_idea = (
            "将请求准入与工作预算分开，" + "保护解码进度并减少调度等待" * 10 + "（长补充说明）。"
        )
    if field in {"engineering_applicability", "both"}:
        card.effects_and_limits.engineering_applicability = (
            "迁移前应核对设备接口；" + "根据平台能力验证执行路径" * 10 + "。"
        )
    refs = list(card.evidence_refs)
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("Routing is local"))
    ) as client:
        session = PaperSession(
            _workflow(client, None, routing), Deadline(10 if low_deadline else 60)
        )
        session.paper_cards = [card]
        if not low_deadline:
            assert session._failed_cards == {}
            assert session._route_paper_card() == "revise_paper_card"
            assert card.paper_id in session._failed_drafts
            session._revisions = 1  # Simulate a revision that still exceeds the limits.
        assert session._route_paper_card() == "finish_papers"
        assert session.paper_cards == [card] and card.read_depth == "fulltext"
        assert card.paper_id in session._retained_soft_ids
        assert session._card_accepted(card)
    assert 0 < len(card.method.key_idea) <= 100
    assert 0 < len(card.effects_and_limits.engineering_applicability) <= 85
    assert card.evidence_refs == refs
    assert session.review_receipt["checks"][-1]["retainedWithWarnings"]


@pytest.mark.parametrize(
    "text",
    [
        "保留机制。" + "后续说明" * 40,
        "保留机制；" + "后续说明" * 40,
        "保留机制，" + "后续说明" * 40,
        "机制（" + "补充说明" * 40 + "）",
        "（" + "完整内容" * 40 + "）",
        "完全没有标点的说明" * 30,
    ],
)
def test_round7_prose_compaction_keeps_clean_boundary_without_dangling_parentheses(text):
    compact = _compact_chinese_prose(text, 85)
    assert 0 < len(compact) <= 85 and compact.endswith("。")
    assert compact.count("（") == compact.count("）")
    if "保留机制" in text:
        assert compact == "保留机制。"
    assert _compact_chinese_prose(compact, 85) == compact


@pytest.mark.parametrize("supports_effects", [False, True])
def test_round7_macro_audit_forwards_effects_only_when_supported(monkeypatch, supports_effects):
    source = _pr()
    card = PRProgressCard.model_validate(_pr_card_data(source))
    calls = []

    def legacy(problem, optimization):
        calls.append((problem, optimization))
        return []

    def current(problem, optimization, *, effects_text=""):
        calls.append((problem, optimization, effects_text))
        return ["effects_and_limits: 配置列表需要改写"]

    monkeypatch.setattr(
        query, "audit_pr_macro_readability", current if supports_effects else legacy
    )
    issues = query._pr_card_issue_records(card, source)
    assert len(calls) == 1
    if supports_effects:
        assert calls[0][2] == card.effects_and_limits_text
        assert any(
            issue["code"] == "code_level_pr_prose" and issue["field"] == "effects_and_limits"
            for issue in issues
        )
    else:
        assert calls[0] == (card.problem, card.optimization)


@pytest.fixture
def r6_archive():
    archive = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r6/report.json"
    if not archive.is_file():
        pytest.skip("R6 benchmark archive is not available")
    return json.loads(archive.read_text(encoding="utf-8"))


def test_round7_r6_archive_replays_all_six_cards_without_losing_restored_right_parentheses(
    r6_archive,
):
    assert len(r6_archive["paperCards"]) == 6
    titles, restored = 0, 0
    for raw in r6_archive["paperCards"]:
        card = PaperReadingCard.model_validate(raw)
        for point in card.method.design_points:
            titles += 1
            # R6 stores the already-damaged output, not the LLM's original title.
            # Restore only the known stripped delimiter to replay the cleaner's input.
            missing = point.title.count("（") - point.title.count("）")
            if missing > 0:
                point.title += "）" * missing
                restored += 1
        expected = [point.title for point in card.method.design_points]
        cleaned = paper_reading._clean_v2_card(card)
        assert [point.title for point in cleaned.method.design_points] == expected
        assert all(title.count("（") == title.count("）") for title in expected)
    assert titles == 18 and restored == 15


def test_round7_r6_archive_replays_scheduler_portability_and_pod_arithmetic(r6_archive):
    scheduler = next(pr for pr in r6_archive["pullRequests"] if pr["number"] == 54627)
    assert infer_ascend_signals(scheduler)["ascend_applicability"] == "portable_framework"
    pod = next(card for card in r6_archive["paperCards"] if card["arxivId"] == "2410.18038")
    findings = paper_reading.audit_arithmetic_consistency(
        pod["effectsAndLimits"]["performanceSummary"]
    )
    assert len(findings) == 1
    assert findings[0]["claimed_pct"] == 42 and findings[0]["actual_pct"] == pytest.approx(
        29.6, abs=0.05
    )


def test_round7_r6_archive_replays_22045_table_cells_with_restored_markdown_rows(r6_archive):
    source = next(pr for pr in r6_archive["pullRequests"] if pr["number"] == 22045)
    lines, tables = [], []
    for line in source["summary"].splitlines():
        separator = re.search(r"--\s*(?:\|\s*--\s*)+\|", line)
        if separator is None:
            lines.append(line)
            continue
        # R6 flattened row breaks before saving the summary. Rehydrate by column
        # count, preserving the original separator and every cell.
        caption, header = line[: separator.start()].rsplit(":", 1)
        header = header.strip().rstrip("|").strip()
        columns = len(header.split("|"))
        cells = [cell.strip() for cell in line[separator.end() :].strip().strip("|").split("|")]
        assert len(cells) % columns == 0
        rows = [" | ".join(cells[i : i + columns]) for i in range(0, len(cells), columns)]
        table = [caption + ":", header, separator[0].strip(), *rows]
        tables.append(table)
        lines.extend(table)
    assert len(tables) == 3
    excerpt = pr_excerpt("\n".join(lines), lambda text: "1.65×" in text, limit=10000)
    for table in tables:
        assert "\n".join(table) in excerpt
    assert any("1.65×" in row for row in excerpt.splitlines())


def _round8_shell_gate(cards, coverage):
    return evaluate_delivery_gate(
        ResearchReportV2(
            query="token scheduling",
            executive_summary={
                "direct_answer": "Verify the scheduling mechanism.",
                "key_takeaways": [],
            },
            background_and_taxonomy={
                "problem_framing": "Mixed token scheduling.",
                "bottleneck_analysis": "Long prefills delay decoding.",
                "taxonomy_overview": [],
            },
            route_chapters=[],
            pr_cards=cards,
            engineering_roadmap={},
            appendices={"retrieval_coverage_summary": coverage},
        )
    )


def test_round8_twelve_direct_cards_survive_every_publication_boundary(model_factory, routing):
    sources = [_pr(n, repository=CORE if n % 2 else ASCEND) for n in range(1, 21)]
    ranked = query._prioritize_prs_v2(sources, ["token scheduling"])
    direct_ids = {p["id"] for p in ranked[:12]}
    related_ids = {p["id"] for p in ranked[12:15]}
    overflow_ids = {p["id"] for p in ranked[query.MAX_PR_CARDS_V2 :]}
    for source in ranked[query.MAX_PR_CARDS_V2 :]:
        source["relevance"] = "direct"  # Retrieval hints are not completed card screening.

    def answer(data):
        result = _pr_answer(data)
        for decision in result["prDecisions"]:
            if decision["sourceId"] not in direct_ids:
                decision.update(
                    relevance="related" if decision["sourceId"] in related_ids else "excluded",
                    card=None,
                )
        return result

    model, calls = model_factory(answer)
    extracted = query.extract_pr_cards_v2(
        "token scheduling", sources, model, Deadline(60), routing=routing, max_cards=16
    )
    assert len(calls) == query.MAX_PR_CARDS_V2 // 2
    assert all(len(data["expectedPRIds"]) == 2 for _, data in calls)
    assert {card.pr_id for card in extracted["prCards"]} == direct_ids
    assert {
        d["sourceId"] for d in extracted["prDecisions"] if d["relevance"] == "pending"
    } == overflow_ids
    candidate = {
        "prCards": [card.model_dump(by_alias=True) for card in extracted["prCards"]],
        "prDecisions": extracted["prDecisions"],
        "prProgress": [card.to_legacy_pr_progress() for card in extracted["prCards"]],
    }
    reviewed = query._direct_pr_review_v2(candidate, sources, ["token scheduling"], max_cards=16)
    assert len(reviewed["prCards"]) == len(reviewed["prProgress"]) == 12
    assert {d["sourceId"] for d in reviewed["prDecisions"]} == direct_ids
    progress = query._pr_progress(sources, candidate, v2_enabled=True, max_cards=16)
    assert {row["sourceId"] for row in progress} == direct_ids
    report = {**candidate, "prProgress": progress}
    query._set_pr_coverage_v2(report, sources, max_cards=16)
    assert report["prCoverage"] == {
        "fetched": 20,
        "screened": 16,
        "direct": 12,
        "related": 3,
        "excluded": 1,
        "pending": 4,
        "summarized": 12,
        "directPrTotal": 12,
        "droppedShellPrCount": 0,
    }
    with httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("local sync"))) as client:
        state = _workflow(client, model, routing, plan=_plan())
        state.pull_requests, state.pr_decisions = sources, extracted["prDecisions"]
        state.coverage["searchTerms"] = ["token scheduling"]
        session = PRSession(state, max_cards=16)
        session.result = report
        session._sync_pr_cards()
    assert len(session.pr_cards) == len(session.result["prCards"]) == 12
    assert session.retrieval_coverage.direct_pr_total == 12
    assert session.retrieval_coverage.dropped_shell_pr_count == 0
    assert _round8_shell_gate(session.pr_cards, session.retrieval_coverage).shell_pr_ratio == 0.0


@pytest.mark.parametrize("missing_status", [None, "failed", "pending", "unreviewed", "ok"])
def test_round8_validated_overflow_is_deferred_but_missing_direct_cards_still_count(
    routing, missing_status
):
    sources = [_pr(n, repository=CORE if n % 2 else ASCEND) for n in range(1, 19)]
    cards = [query._bind_pr_card(_pr_card_data(source), source) for source in sources]
    decisions = [
        {"sourceId": source["id"], "relevance": "direct", "cardStatus": "ok"} for source in sources
    ]
    missing = _pr(19)
    if missing_status:
        sources.append(missing)
        decisions.append(
            {"sourceId": missing["id"], "relevance": "direct", "cardStatus": missing_status}
        )
    extracted = {"prCards": list(cards), "prDecisions": [dict(d) for d in decisions]}
    query._limit_pr_cards_v2(extracted, sources, [], max_cards=16)
    assert len(extracted["prCards"]) == query.MAX_PR_CARDS_V2
    deferred = {d["sourceId"] for d in extracted["prDecisions"] if d["cardStatus"] == "deferred"}
    assert len(deferred) == 2
    assert all(d["relevance"] == "direct" for d in extracted["prDecisions"])
    report = {
        **extracted,
        "prProgress": [card.to_legacy_pr_progress() for card in extracted["prCards"]],
    }
    query._set_pr_coverage_v2(report, sources, max_cards=16)
    failed_count = int(missing_status is not None)
    assert report["prCoverage"]["summarized"] == query.MAX_PR_CARDS_V2
    assert report["prCoverage"]["directPrTotal"] == query.MAX_PR_CARDS_V2 + failed_count
    assert report["prCoverage"]["droppedShellPrCount"] == failed_count
    assert {
        row["id"] for row in report["pendingPrAppendix"] if row["cardStatus"] == "deferred"
    } == deferred

    # Independently exercise session capping, including a rejected signed card.
    with httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("local sync"))) as client:
        state = _workflow(client, None, routing, plan=_plan())
        state.pull_requests, state.pr_decisions = sources, decisions
        state.coverage["searchTerms"] = []
        session = PRSession(state, max_cards=16)
        session.result = {
            "prCards": [card.model_dump(by_alias=True) for card in cards],
            "prProgress": [card.to_legacy_pr_progress() for card in cards],
        }
        if missing_status == "ok":
            rejected = PRProgressCard.model_validate(_pr_card_data(missing, dirty=True))
            session.result["prCards"].append(rejected.model_dump(by_alias=True))
            session.result["prProgress"].append(rejected.to_legacy_pr_progress())
        session._sync_pr_cards()
        session._sync_pr_cards()  # Deferred decisions survive subsequent synchronization.
    assert len(session.pr_cards) == query.MAX_PR_CARDS_V2
    assert {d["sourceId"] for d in decisions if d["cardStatus"] == "deferred"} == deferred
    assert all(
        str(query.MAX_PR_CARDS_V2) in d["cardReason"]
        for d in decisions
        if d["sourceId"] in deferred
    )
    if missing_status:
        assert decisions[-1]["cardStatus"] == (
            "unreviewed" if missing_status == "ok" else missing_status
        )
    assert session.retrieval_coverage.direct_pr_total == query.MAX_PR_CARDS_V2 + failed_count
    assert session.retrieval_coverage.dropped_shell_pr_count == failed_count
    gate = _round8_shell_gate(session.pr_cards, session.retrieval_coverage)
    assert gate.shell_pr_ratio == pytest.approx(
        failed_count / (query.MAX_PR_CARDS_V2 + failed_count)
    )


def test_round8_supplement_repair_keeps_overflow_decisions(model_factory, routing):
    sources = [_pr(n) for n in range(1, 19)]
    cards = [query._bind_pr_card(_pr_card_data(source), source) for source in sources]
    model, _ = model_factory(_pr_answer)
    repaired = query.repair_pr_cards_v2(
        "token scheduling",
        cards,
        sources,
        model,
        Deadline(60),
        routing=routing,
        source_ids=[source["id"] for source in sources[-2:]],
        max_cards=16,
    )
    assert len(repaired["prCards"]) == query.MAX_PR_CARDS_V2
    assert len(repaired["prDecisions"]) == 18
    assert sum(d["cardStatus"] == "deferred" for d in repaired["prDecisions"]) == 2
    report = {
        **repaired,
        "prProgress": [card.to_legacy_pr_progress() for card in repaired["prCards"]],
    }
    query._set_pr_coverage_v2(report, sources, max_cards=16)
    assert report["prCoverage"]["directPrTotal"] == query.MAX_PR_CARDS_V2
    assert report["prCoverage"]["droppedShellPrCount"] == 0


@pytest.mark.parametrize("recovers", [True, False])
def test_round8_repair_retries_invalid_json_without_batch_collateral_damage(
    model_factory, routing, recovers
):
    sources = [_pr(22181, repository=ASCEND), _pr(68821)]
    broken_id, good_id = (source["id"] for source in sources)
    barrier, lock = Barrier(2, timeout=5), Lock()
    attempts, threads = Counter(), set()

    def answer(data):
        assert len(data["expectedPRIds"]) == 1
        source_id = data["expectedPRIds"][0]
        with lock:
            attempts[source_id] += 1
            attempt = attempts[source_id]
            threads.add(get_ident())
        if attempt == 1:
            barrier.wait()
        if source_id == broken_id and (attempt == 1 or not recovers):
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "malformed non-JSON response",
                            },
                            "finish_reason": "stop",
                        }
                    ]
                },
            )
        return _pr_answer(data)

    model, calls = model_factory(answer)
    repaired = query.repair_pr_cards_v2(
        "token scheduling",
        [PRProgressCard.model_validate(_pr_card_data(source, dirty=True)) for source in sources],
        sources,
        model,
        Deadline(60),
        routing=routing,
        source_ids=[broken_id, good_id],
        decisions=[
            {"sourceId": source["id"], "relevance": "direct", "cardStatus": "failed"}
            for source in sources
        ],
        max_cards=16,
    )
    assert len(threads) == 2 and len(calls) == 3
    assert attempts == {broken_id: 2, good_id: 1}
    assert {name for name, _ in calls} == {"glm-5.3"}
    assert {card.pr_id for card in repaired["prCards"]} == (
        {broken_id, good_id} if recovers else {good_id}
    )
    decisions = {d["sourceId"]: d for d in repaired["prDecisions"]}
    assert decisions[good_id]["cardStatus"] == "ok"
    assert decisions[broken_id]["relevance"] == "direct"
    assert decisions[broken_id]["cardStatus"] == ("ok" if recovers else "failed")


def test_round8_initial_read_still_has_no_invalid_json_retry(model_factory, routing):
    def invalid(_):
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "not JSON"},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    model, calls = model_factory(invalid)
    extracted = query.extract_pr_cards_v2(
        "token scheduling", [_pr(1), _pr(2)], model, routing=routing, max_cards=16
    )
    assert len(calls) == 1 and len(calls[0][1]["expectedPRIds"]) == 2
    assert len(extracted["repairPRIds"]) == 2 and not extracted["prCards"]


def test_round8_pr_prompt_requires_metric_exception_and_acronym_fidelity():
    prompt = " ".join(query.PR_CARD_PROMPT_V2.split())
    assert "严格保留指标的原始语义类别" in prompt
    assert "acceptance rate / acceptance length（接受率 / 平均接受长度）" in prompt
    assert "绝不能改称“吞吐率”或“吞吐量”" in prompt
    assert "保留原文指标名" in prompt
    assert "少数样本例外、尾部差异必须如实报告原文给出的准确数量与性质" in prompt
    assert "EOS、换行或边界差异" in prompt
    assert "禁止概括为“全部 N 对一致”或“全部通过”" in prompt
    assert "禁止编造或猜测英文技术缩写的中文全称" in prompt
    assert "原文未明确展开缩写时，直接保留英文缩写" in prompt
    assert "PCP" in prompt and "Prefill Context Parallel（预填充上下文并行）" in prompt
    assert "不得猜写成“跨阶段并行”" in prompt


@pytest.mark.parametrize(
    "title_a,authors_a,title_b,authors_b,expected",
    [
        (
            "Taming latency with Sarathi-Serve",
            ["Amey Agrawal", "Nitin Kedia", "Ashish Panwar"],
            "SARATHI: Efficient LLM Inference",
            ["Amey Agrawal", "Ashish Panwar", "Jayashree Mohan"],
            True,
        ),
        (
            "FlashAttention: Fast Attention",
            ["Tri Dao"],
            "FlashAttention-2: Faster Attention",
            ["Dao, Tri"],
            True,
        ),
        (
            "A System: Token-Scheduling!",
            ["Different Person"],
            "a system token scheduling",
            ["Someone Else"],
            True,
        ),
        (
            "Taming latency with Sarathi-Serve",
            ["Amey Agrawal", "Nitin Kedia", "Ashish Panwar"],
            "Serving with Medha",
            ["Amey Agrawal", "Haoran Qiu", "Junda Chen"],
            False,
        ),
        (
            "DistServe: Disaggregated Serving",
            ["Yinmin Zhong", "Shengyu Liu", "Junda Chen"],
            "LoongServe: Elastic Serving",
            ["Bingyang Wu", "Shengyu Liu", "Yinmin Zhong"],
            False,
        ),
        (
            "POD-Attention: Efficient Inference",
            ["Amey Agrawal", "Ashish Panwar"],
            "SARATHI: Efficient Inference",
            ["Amey Agrawal", "Ashish Panwar"],
            False,
        ),
        ("DuetServe: Serving", ["Alice Smith"], "DUET: Scheduling", ["Bob Jones"], False),
        (
            "Replaying execution graphs for accelerator inference 1",
            ["Fixture Author"],
            "Replaying execution graphs for accelerator inference 2",
            ["Fixture Author"],
            False,
        ),
        (
            "SARATHI: Original",
            ["Agrawal, Amey", "Panwar, Ashish"],
            "Serving via Sarathi-Serve",
            ["Ashish Panwar", "Amey Agrawal"],
            True,
        ),
        ("Execution using Nebula-v2", [], "Nebula: Execution", ["Alice Smith"], True),
        ("Memory in Aurora", ["Alice Smith"], "Aurora: Memory", [], True),
        ("MuxWise: Serving", ["Alice Smith"], "Scaling MuxWise", ["Bob Jones"], False),
        ("Flash-Attention: Serving", ["Tri Dao"], "Flash-Cache: Scheduling", ["Tri Dao"], False),
        (
            "High-Performance: GPU CUDA DRAM HBM",
            ["Alice Smith"],
            "Efficient Inference: GPU CUDA DRAM HBM",
            ["Alice Smith"],
            False,
        ),
    ],
)
def test_round8_same_paper_family_uses_names_and_authors(
    title_a, authors_a, title_b, authors_b, expected
):
    a, b = {"title": title_a, "authors": authors_a}, {"title": title_b, "authors": authors_b}
    assert _same_paper_family(a, b) is expected
    assert _same_paper_family(b, a) is expected


def _round8_paper_pool(*, family_selected):
    titles = ["POD-Attention", "DistServe", "Mooncake", "ShuffleInfer", "MuxWise", "DuetServe"]
    papers = []
    for index, title in enumerate(titles):
        paper = _paper(index + 1, period="classic")
        paper.update(
            title=f"{title}: Efficient serving",
            authors=[f"Researcher Surname{index}"],
            venueTier="ccf_a",
            publicationStatus="accepted",
            citationCount=1000 - index if index < 4 else 1,
        )
        paper["triage"].update(priority=1 if index < 4 else 2, routeHint=title.lower())
        if title in {"MuxWise", "DuetServe"}:
            paper["venueName"] = "ASPLOS 2026" if title == "MuxWise" else "ICML 2026"
        papers.append(paper)
    serve = _paper(7, period="recent" if family_selected else "classic")
    serve.update(
        title="Taming latency with Sarathi-Serve",
        authors=["Amey Agrawal", "Nitin Kedia", "Ashish Panwar"],
        citationCount=1_000_000,
        publicationStatus="preprint",
    )
    predecessor = _paper(8, period="classic")
    predecessor.update(
        title="SARATHI: Efficient LLM Inference",
        authors=["Amey Agrawal", "Ashish Panwar", "Jayashree Mohan"],
        citationCount=900_000,
        publicationStatus="preprint",
    )
    papers.extend([serve, predecessor])
    for index, title in enumerate(["Cedar", "Willow", "Juniper"], 9):
        paper = _paper(index)
        paper.update(
            title=f"{title}: Token scheduling", citationCount=0, publicationStatus="preprint"
        )
        paper["triage"]["routeHint"] = title.lower()
        papers.append(paper)
    return papers


def test_round8_initial_selection_uses_distinct_families_when_protected_pool_is_redundant(routing):
    papers = [_paper(n, period="classic" if n <= 3 else "recent") for n in range(1, 9)]
    for index, paper in enumerate(papers[:3]):
        paper.update(
            title=f"Nebula-{index + 1}: Serving",
            authors=["Alice Smith"],
            venueTier="ccf_a",
            publicationStatus="accepted",
            citationCount=10000,
        )
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("local selection"))
    ) as client:
        session = PaperSession(
            _workflow(client, None, routing, plan=_plan()), Deadline(30), uncapped=False
        )
        session.papers = papers
        session._select_paper_full_texts()
    assert len(session._selected) == 6
    assert sum(p in papers[:3] for p in session._selected) == 1
    assert all(p in session._selected for p in papers[3:])
    assert len(session._reserve) == 2 and all(p in papers[:3] for p in session._reserve)


@pytest.mark.parametrize("family_selected", [True, False])
def test_round8_reserve_and_fulltext_backfill_prefer_distinct_verified_papers(
    routing, family_selected
):
    papers = _round8_paper_pool(family_selected=family_selected)
    by_arxiv = {p["arxivId"]: p for p in papers}
    failures, fetched = set(), set()
    lock = Lock()

    def handle(request):
        match = re.search(r"2611\.\d+", request.url.path)
        assert match and match[0] in by_arxiv
        paper = by_arxiv[match[0]]
        with lock:
            fetched.add(paper["id"])
        if paper["id"] in failures:
            return httpx.Response(404)
        return httpx.Response(
            200, content=_html_paper(paper), headers={"content-type": "text/html"}
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        session = PaperSession(
            _workflow(client, None, routing, plan=_plan()), Deadline(60), uncapped=False
        )
        session.papers = papers
        assert session._select_paper_full_texts() == "fetch_paper_full_text"
        assert len(session._selected) == 6
        assert all(
            not _same_paper_family(p, other)
            for i, p in enumerate(session._selected)
            for other in session._selected[i + 1 :]
        )
        assert session._reserve[:2] == papers[4:6]  # Verified ASPLOS / ICML papers.
        assert session._reserve[-1] is papers[7]  # Predecessor follows every distinct family.
        assert (papers[6] in session._selected) is family_selected
        if not family_selected:
            assert session._reserve.index(papers[6]) < session._reserve.index(papers[7])
        failures.update(p["id"] for p in session._selected[:2])
        assert session._fetch_paper_full_text() == "assemble_paper_card"
    expected = {p["id"] for p in [*session._selected, *papers[4:6]]}
    assert fetched == expected
    assert set(session.coverage["attemptedFullTextIds"]) == expected
    assert {p["id"] for p in session._read_targets} == expected - failures
    assert len(session._read_targets) == 6
    assert all(p["fullText"]["identityVerified"] for p in session._read_targets)


@pytest.mark.parametrize(
    "text,label",
    [("吞吐率为 0.14804。", "0.14804 (throughput)"), ("接受率为 11.43。", "11.43 (acceptance)")],
)
def test_round9_unitless_acceptance_errors_have_concrete_diagnostics(text, label):
    source = _pr(32374, summary="acceptance rate: 0.14804. acceptance length: 2.81.")
    prose = dict.fromkeys(query.PROSE_FIELDS, "")
    prose["effects_and_limits"] = text
    details = query._unbound_numeric_details(prose, source, query.PROSE_FIELDS)[
        "effects_and_limits"
    ]
    assert details["unboundNumbers"] == [label]
    assert details["unboundDetails"] and details["sourceFactsSample"]
    assert any(fact["metric"] == "acceptance" for fact in details["sourceFactsSample"])
    assert all(
        "  (" not in number and number == number.strip() for number in details["unboundNumbers"]
    )
    data = _pr_card_data(source)
    data["effects_and_limits"]["result_summary"] = text
    card = query._bind_pr_card(data, source)
    issue = next(
        issue
        for issue in query._pr_card_issue_records(card, source)
        if issue["code"] == "numeric_claim_unbound"
    )
    assert label in issue["reason"] and issue["missingReason"]
    assert issue["reason"] != "effects_and_limits: 。"
    assert label in query._pr_card_failure_reason([issue], source["id"])


def test_round9_unit_claim_details_preserve_supported_derived_percentages():
    prose = dict.fromkeys(query.PROSE_FIELDS, "")
    prose["effects_and_limits"] = "吞吐率提升约 25%；延迟降低 88%。"
    details = query._unbound_numeric_details(
        prose, {"summary": "throughput improved from 100 tok/s to 125 tok/s."}, query.PROSE_FIELDS
    )["effects_and_limits"]
    assert details["unboundNumbers"] == ["88% (latency)"]


@pytest.mark.parametrize(
    "text,label",
    [
        ("吞吐率为 91，待核对。", "91 (throughput)"),
        ("观测值为 91，待核对。", "91"),
        ("指标主张待核对。", None),
        ("接受率为 0.14804，待核对。", None),
    ],
)
def test_round9_numeric_rejection_fallback_never_has_an_empty_reason(monkeypatch, text, label):
    from sage_vllm_daily.topics import numeric_evidence

    monkeypatch.setattr(
        numeric_evidence,
        "unsupported_fields",
        lambda prose, source, fields: [field for field in fields if "待核对" in prose[field]],
    )
    source = _pr(summary="acceptance rate: 0.14804")
    data = _pr_card_data(source)
    data["effects_and_limits"]["result_summary"] = text
    card = query._bind_pr_card(data, source)
    issue = next(
        issue
        for issue in query._pr_card_issue_records(card, source)
        if issue["code"] == "numeric_claim_unbound"
    )
    assert issue["unboundDetails"] and issue["missingReason"]
    assert issue["reason"] != "effects_and_limits: 。"
    if label:
        assert issue["unboundNumbers"] == [label]
    else:
        assert issue["unboundNumbers"] == []
        assert "无单位指标或数值主张" in issue["reason"]
    reason = query._pr_card_failure_reason([issue], source["id"])
    assert "数值校验未通过" in reason and (label or issue["missingReason"]) in reason


@pytest.fixture(
    params=[
        "search_openalex_papers",
        "search_openalex_accepted_venue_papers",
        "search_openalex_recent_papers",
    ]
)
def round9_openalex_search(request):
    recent = request.param == "search_openalex_recent_papers"

    def search(client, deadline, queries=("token scheduling", "token scheduling budget")):
        args = (START, END, deadline) if recent else (deadline,)
        return getattr(paper_search, request.param)(client, queries, *args)

    return search, 2 if recent else 4


def _round9_openalex_results():
    return {"results": [{**_work(_paper(), year=2026), "publication_date": "2026-11-10"}]}


@pytest.mark.parametrize("mailto", [None, "  offline@example.invalid  "])
def test_round9_openalex_polite_pool_on_all_search_lanes(
    monkeypatch, round9_openalex_search, mailto
):
    monkeypatch.delenv("OPENALEX_MAILTO", raising=False)
    if mailto is not None:
        monkeypatch.setenv("OPENALEX_MAILTO", mailto)
    expected_mailto = mailto.strip() if mailto else paper_search.DEFAULT_OPENALEX_MAILTO
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.params["mailto"] == expected_mailto
        assert f"mailto:{expected_mailto}" in request.headers["User-Agent"]
        return httpx.Response(200, json=_round9_openalex_results())

    search, expected = round9_openalex_search
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipts = search(client, Deadline(30))
    assert rows and len(requests) == len(receipts) == expected
    assert all(receipt["status"] == "complete" for receipt in receipts)


@pytest.mark.parametrize(
    "primary,secondary,expected",
    [(None, "fallback@example.invalid", "fallback@example.invalid"), ("   ", "unused", None)],
)
def test_round9_openalex_mailto_environment_fallback(monkeypatch, primary, secondary, expected):
    monkeypatch.delenv("OPENALEX_MAILTO", raising=False)
    if primary is not None:
        monkeypatch.setenv("OPENALEX_MAILTO", primary)
    monkeypatch.setenv("RESEARCH_OPENALEX_MAILTO", secondary)
    assert paper_search._openalex_mailto() == (expected or paper_search.DEFAULT_OPENALEX_MAILTO)


def test_round9_metadata_request_params_are_copied_and_other_user_agents_stay_clean():
    params = {"search": "token scheduling"}
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        paper_search._metadata_response(
            client, "https://api.openalex.org/works", params, Deadline(30), "openalex"
        )
        paper_search._metadata_response(
            client, "https://api.crossref.org/works", params, Deadline(30), "crossref"
        )
    assert params == {"search": "token scheduling"}
    assert "mailto" in requests[0].url.params
    assert "mailto" in requests[1].url.params
    assert "crossref; mailto:" in requests[1].headers["User-Agent"]


def test_round9_openalex_transient_429_retries_and_finishes_queries(
    monkeypatch, round9_openalex_search
):
    requests, delays = [], []
    monkeypatch.setattr(paper_search.time, "sleep", delays.append)

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200, json=_round9_openalex_results())

    search, expected = round9_openalex_search
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipts = search(client, Deadline(30))
    assert rows and len(receipts) == expected and len(requests) == expected + 1
    assert len(delays) == 1 and 1.5 <= delays[0] <= 2.5
    assert requests[0].url == requests[1].url
    assert all(receipt["status"] == "complete" for receipt in receipts)
    assert {receipt["query"] for receipt in receipts} == {
        "token scheduling",
        "token scheduling budget",
    }


@pytest.mark.parametrize("seconds,expected_calls,expected_sleeps", [(1.0, 2, 0), (30.0, 3, 1)])
def test_round9_openalex_persistent_429_has_one_retry_and_stops_cleanly(
    monkeypatch, round9_openalex_search, seconds, expected_calls, expected_sleeps
):
    requests, delays = [], []
    monkeypatch.setattr(paper_search.time, "sleep", delays.append)

    def handle(request):
        requests.append(request)
        return httpx.Response(429)

    search, _ = round9_openalex_search
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipts = search(client, Deadline(seconds))
    assert not rows and len(receipts) == 2 and len(requests) == expected_calls
    assert len(delays) == expected_sleeps and all(1.5 <= delay <= 2.5 for delay in delays)
    assert all(receipt["status"] == "rate_limited" for receipt in receipts)


def test_round9_openalex_success_resets_consecutive_429s(monkeypatch, round9_openalex_search):
    requests, delays = [], []
    monkeypatch.setattr(paper_search.time, "sleep", delays.append)

    def handle(request):
        requests.append(request)
        if len(requests) in {1, 2, 4}:
            return httpx.Response(429)
        return httpx.Response(200, json=_round9_openalex_results())

    search, usual_count = round9_openalex_search
    queries = [
        f"token scheduling {suffix}" for suffix in ("budget", "latency", "progress", "admission")
    ]
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipts = search(client, Deadline(30), queries)
    assert rows and len(receipts) == usual_count * 2 and len(requests) == len(receipts) + 1
    assert [receipt["status"] for receipt in receipts[:4]] == [
        "rate_limited",
        "complete",
        "rate_limited",
        "complete",
    ]
    assert len(delays) == 1


@pytest.mark.parametrize("failure", ["server", "timeout", "invalid_results"])
def test_round9_openalex_query_failure_keeps_remaining_queries(
    monkeypatch, round9_openalex_search, failure
):
    requests = []
    monkeypatch.setattr(paper_search.time, "sleep", lambda _: pytest.fail("unexpected sleep"))

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("offline timeout", request=request)
            return httpx.Response(503) if failure == "server" else httpx.Response(200, json={})
        return httpx.Response(200, json=_round9_openalex_results())

    search, expected = round9_openalex_search
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipts = search(client, Deadline(30))
    assert rows and len(receipts) == len(requests) == expected
    assert receipts[0]["status"] == "unavailable"
    assert all(receipt["status"] == "complete" for receipt in receipts[1:])


def test_round9_openalex_deadline_failure_stops_the_round(round9_openalex_search):
    requests = []

    def handle(request):
        requests.append(request)
        raise paper_search.ResearchDeadline("offline deadline")

    search, _ = round9_openalex_search
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipts = search(client, Deadline(30))
    assert not rows and len(requests) == len(receipts) == 1
    assert receipts[0]["status"] == "unavailable"
    assert receipts[0]["errorType"] == "ResearchDeadline"


@pytest.mark.parametrize(
    "header,expected", [(None, 1.8), ("0", 1.5), ("2.1", 2.1), ("3600", 3600.0), ("invalid", 1.8)]
)
def test_round9_openalex_backoff_honors_numeric_retry_after(header, expected):
    response = httpx.Response(429, headers={"Retry-After": header} if header else {})
    error = httpx.HTTPStatusError(
        "offline rate limit",
        request=httpx.Request("GET", "https://api.openalex.org/works"),
        response=response,
    )
    assert paper_search._openalex_backoff_delay(error) == expected


@pytest.mark.parametrize("compacted", [False, True])
@pytest.mark.parametrize("copies", [0, 2])
def test_round9_formal_venue_arxiv_notice_is_canonical_across_revisions(
    model_factory, routing, compacted, copies
):
    paper = _paper(fulltext=True)
    paper.update(
        venueName="ACM TOS 2026",
        venueOrYear="ACM TOS 2026",
        venueTier="ccf_a",
        publicationStatus="accepted",
    )
    paper["fullText"]["url"] = "https://arxiv.org/html/2407.00079v2"
    if compacted:
        paper["fullText"]["blocks"].append(
            {"id": "B004", "section": "Discussion", "text": METHOD * 1500}
        )

    def answer(data):
        assert data["readingScope"]["compacted"] is compacted
        result = _paper_answer(data)
        prior = data.get("previousCard") or result
        result["effects_and_limits"]["limitations"] = (
            prior["effects_and_limits"]["limitations"] + "本文所读全文为 arXiv 公开版本；" * copies
        )
        return result

    model, calls = model_factory(answer)
    previous = None
    for _ in range(2):
        card = paper_reading.read_paper_card_v2(
            paper,
            "token scheduling",
            _plan(),
            model,
            Deadline(30),
            routing=routing,
            previous_card=previous,
        )
        limitations = card.effects_and_limits.limitations
        expected = (
            "阅读依据为跨章节节选，未覆盖全部正文细节；" if compacted else ""
        ) + "所读全文为 arXiv 公开版本；图表未进行视觉核验。"
        assert card.read_depth == "fulltext" and limitations.endswith(expected)
        assert limitations.count("所读全文为 arXiv 公开版本") == 1
        assert limitations.count("图表未进行视觉核验") == 1
        assert limitations.count("阅读依据为跨章节节选") == int(compacted)
        previous = card.model_dump()
    assert len(calls) == 2


@pytest.mark.parametrize("case", ["preprint", "publisher", "abstract"])
def test_round9_arxiv_notice_is_absent_for_other_reading_sources(model_factory, routing, case):
    paper = _paper(fulltext=True)
    paper.update(
        venueName="ACM TOS 2026",
        venueOrYear="ACM TOS 2026",
        venueTier="ccf_a",
        publicationStatus="accepted",
    )
    paper["fullText"]["url"] = "https://arxiv.org/html/2407.00079v2"
    if case == "preprint":
        paper.update(
            venueName="arXiv 2026",
            venueOrYear="arXiv 2026",
            venueTier="preprint",
            publicationStatus="preprint",
        )
    elif case == "publisher":
        paper["fullText"]["url"] = "https://dl.acm.org/doi/pdf/10.1145/1234567"
    else:
        paper["fullText"]["coverage"] = "partial"

    def answer(data):
        result = _paper_answer(data)
        result["effects_and_limits"]["limitations"] += "本卡所读全文为 arXiv 公开版本。"
        return result

    model, _ = model_factory(answer)
    card = paper_reading.read_paper_card_v2(
        paper, "token scheduling", _plan(), model, Deadline(30), routing=routing
    )
    assert card.read_depth == ("abstract_only" if case == "abstract" else "fulltext")
    assert "所读全文为 arXiv 公开版本" not in card.effects_and_limits.limitations


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://arxiv.org/html/1", True),
        ("https://ar5iv.labs.arxiv.org/html/1", True),
        ("https://export.arxiv.org/pdf/1", True),
        ("https://arxiv.org.example.invalid/1", False),
        ("https://publisher.invalid/arxiv.org/1", False),
        ("https://[invalid", False),
    ],
)
def test_round9_arxiv_url_uses_hostname(url, expected):
    assert paper_reading._is_arxiv_url(url) is expected


@pytest.mark.parametrize(
    "fulltext,expected",
    [
        ({}, True),
        ({"url": "https://publisher.invalid/paper"}, False),
        ({"canonicalUrl": "https://publisher.invalid/paper"}, False),
        ({"attempts": [{"url": "https://publisher.invalid/paper", "status": "ok"}]}, False),
        (
            {
                "url": "https://publisher.invalid/paper",
                "attempts": [{"url": "https://arxiv.org/html/1", "status": "failed"}],
            },
            False,
        ),
    ]
    + [
        ({"attempts": [{"url": "https://arxiv.org/html/1", "status": status}]}, True)
        for status in ("available", "complete", "ok")
    ],
)
def test_round9_fulltext_urls_take_precedence_over_paper_arxiv_metadata(fulltext, expected):
    assert paper_reading._fulltext_from_arxiv(_paper(), fulltext) is expected


_ROUND10_PCT_CLAIM = "151.8s → 106.8s，降低 42%"
_ROUND10_PCT_NOTE = (
    "算术核验提示：文中所引“151.8→106.8 秒”对应降幅约 29.6%，"
    "与所述 42% 存在明显偏差，需结合原表口径复核。"
)
_ROUND10_RATIO_CLAIMS = [
    "例如 70B 模型在 8 张 A100 上饱和 GPU 需约 4K 预算，是满足 100ms TBT SLO 预算（256）的 8 倍",
    "A100 饱和约需 4K 预算，是 100ms TBT SLO 预算 256 的 8 倍",
]


@pytest.mark.parametrize(
    "group,field",
    [
        ("problem", "scenario"),
        ("problem", "existing_gap"),
        ("problem", "impact"),
        ("method", "key_idea"),
        ("effects_and_limits", "performance_summary"),
        ("effects_and_limits", "experimental_conditions"),
    ],
)
@pytest.mark.parametrize("existing_warning", [False, True])
def test_round10_paper_arithmetic_deduplicates_before_read_and_hard_review(
    model_factory, routing, group, field, existing_warning
):
    paper = _paper(fulltext=True)
    paper["fullText"]["blocks"][-1]["text"] += " " + _ROUND10_PCT_CLAIM
    draft = _v25_paper_card(paper)
    getattr(draft, group).__setattr__(field, _ROUND10_PCT_CLAIM)
    if existing_warning:
        draft.effects_and_limits.limitations += " " + _ROUND10_PCT_NOTE
    notes = paper_reading._audit_card_arithmetic(draft)
    assert len(notes) == (0 if existing_warning else 1)
    assert any("算术" in issue for issue in PaperSession._card_hard_issues(draft)) is (
        not existing_warning
    )

    def answer(data):
        result = _paper_answer(data)
        result["method"] = draft.method.model_dump()
        result[group][field] = _ROUND10_PCT_CLAIM
        result["effects_and_limits"]["limitations"] = draft.effects_and_limits.limitations
        return result

    model, calls = model_factory(answer)
    card = paper_reading.read_paper_card_v2(
        paper, "token scheduling", _plan(), model, Deadline(30), routing=routing
    )
    limits = card.effects_and_limits.limitations
    assert limits.count("算术") == limits.count("29.6%") == 1
    assert limits.count("算术一致性核验提示") == (0 if existing_warning else 1)
    assert paper_reading._audit_card_arithmetic(card) == []
    assert not any("算术" in issue for issue in PaperSession._card_hard_issues(card))
    assert len(calls) == 1


@pytest.mark.parametrize("claim", _ROUND10_RATIO_CLAIMS)
@pytest.mark.parametrize("existing_warning", [False, True])
def test_round10_ratio_gap_audited_and_appended_once(
    model_factory, routing, claim, existing_warning
):
    (finding,) = paper_reading.audit_arithmetic_consistency(claim)
    assert finding["kind"] == "multiple"
    assert (finding["lhs_raw"], finding["rhs_raw"]) == ("4K", "256")
    assert (finding["lhs_val"], finding["rhs_val"]) == (4096.0, 256.0)
    assert (finding["actual_multiple"], finding["claimed_multiple"]) == (16.0, 8.0)
    paper = _paper(fulltext=True)
    paper["fullText"]["blocks"][0]["text"] += " " + claim

    def answer(data):
        result = _paper_answer(data)
        result["problem"]["existing_gap"] = claim
        if existing_warning:
            result["effects_and_limits"]["limitations"] += (
                " 算术复核：4K 与 256 之比实为 16 倍，非 8 倍。"
            )
        return result

    model, _ = model_factory(answer)
    card = paper_reading.read_paper_card_v2(
        paper, "token scheduling", _plan(), model, Deadline(30), routing=routing
    )
    assert card.effects_and_limits.limitations.count("算术") == 1
    assert "16 倍" in card.effects_and_limits.limitations
    assert paper_reading._audit_card_arithmetic(card) == []
    assert not any("算术" in issue for issue in PaperSession._card_hard_issues(card))


@pytest.mark.parametrize(
    "claim,actual,claimed",
    [
        ("1M 预算相当于 65536 的 8 倍", 16, 8),
        ("1m 预算约为（65536）的约 8×", 16, 8),
        ("4k token 达到 256 token 的高达 8x", 16, 8),
        ("4K budget is about 8x the budget 256", 16, 8),
        ("4K 预算在 100ms SLO 下是 256 的 8 倍", 16, 8),
        ("4K tokens are approximately 8 times that of 256 tokens", 16, 8),
        ("4K budget was roughly 8× the baseline 256", 16, 8),
        ("1M tokens were nearly 8 times the baseline 65536", 16, 8),
        ("80GB 显存是 40GB 的 4 倍", 2, 4),
        ("100ms 耗时为 25ms 的 2 倍", 4, 2),
        ("1K 预算是 300 的 2 倍", 1000 / 300, 2),
        ("4KB 缓存是 1KB 的 2 倍", 4, 2),
        ("4KHz 频率是 1KHz 的 2 倍", 4, 2),
        ("4Kbps 带宽是 1Kbps 的 2 倍", 4, 2),
        ("4KW 功率是 1KW 的 2 倍", 4, 2),
    ],
)
def test_round10_multiple_patterns_scales_and_matching_units(claim, actual, claimed):
    (finding,) = paper_reading.audit_arithmetic_consistency(claim)
    assert finding["kind"] == "multiple"
    assert finding["actual_multiple"] == pytest.approx(actual)
    assert finding["claimed_multiple"] == claimed
    shown = f"{actual:.0f}" if float(actual).is_integer() else f"{actual:.1f}"
    assert f"之比实为 {shown} 倍" in finding["note"]


@pytest.mark.parametrize(
    "claim",
    [
        "4K 预算是 256 的 16 倍",
        "4K 预算是 512 的 8 倍",
        "4K 预算约是 1000 的 4 倍",
        "80GB 显存是 40GB 的 2 倍",
        "100ms TBT SLO 下吞吐提升 2 倍",
        "4K budget is about 16x the budget 256",
        "4K budget is about 4 times the budget 1000",
        "4KB 缓存是 256 的 8 倍",
        "4Kb 缓存是 256 的 8 倍",
        "4KHz 频率是 256 的 8 倍",
        "4Kbps 带宽是 256 的 8 倍",
        "4KW 功率是 256 的 8 倍",
        "70B 模型是 256 的 8 倍",
        "910B 是 256 的 8 倍",
        "A100 是 256 的 8 倍",
        "H100 是 256 的 8 倍",
        "8 张 A100 是 256 的 8 倍",
        "8 gpus are 8x the budget 256",
        "8 NPUs 是 256 的 8 倍",
        "100ms 耗时是 256 的 8 倍",
        "50% 占比是 256 的 8 倍",
        "80GB 显存是 40MB 的 8 倍",
        "4K 预算是 256、512 的 8 倍",
        "4K 预算是 256，另一个实验为 512 的 8 倍",
        "0 预算是 256 的 8 倍",
        "4K 预算是 0 的 8 倍",
        "4K 预算是 256 的 0 倍",
        "11 预算是 1 的 10 倍",  # Relative error is within 15%.
        "2 预算是 1 的 1.6 倍",  # Absolute error is less than 0.5.
    ],
)
def test_round10_multiple_audit_skips_compatible_or_ambiguous_claims(claim):
    assert paper_reading.audit_arithmetic_consistency(claim) == []


@pytest.mark.parametrize(
    "limits,covered",
    [
        (_ROUND10_PCT_NOTE, True),
        ("核验：151.801→106.799 秒的原表口径需复核。", True),
        ("实际降幅 29.8%，并非 42.1%。", True),
        ("核验：起始 151.8 秒，实降 29.6%。", True),
        ("实际应为 29.6%，终值 106.8 秒。", True),
        ("151.8→106.8 秒，降低 42%。", False),
        ("核验：另一个实验从 150 降至 100。", False),
        ("核验：151.8 秒。另一个实验为 106.8 秒。", False),
        ("实际降幅 29.9%，并非 42%。", False),
    ],
)
def test_round10_percentage_warning_semantic_coverage(limits, covered):
    (finding,) = paper_reading.audit_arithmetic_consistency(_ROUND10_PCT_CLAIM)
    assert set(finding) == {
        "from_val",
        "to_val",
        "direction",
        "claimed_pct",
        "actual_pct",
        "diff_pp",
        "note",
    }
    assert paper_reading._arithmetic_finding_covered(limits, finding) is covered


@pytest.mark.parametrize(
    "limits,covered",
    [
        ("核验：之比实为 16 倍，而非 8 倍。", True),
        ("复核：4K 与 256 之比实为 16 倍。", True),
        ("口径：4096 与 256 应为 16.3 倍。", True),
        ("实为 16.25 倍，与所述 8.2 倍有偏差。", True),
        ("核验：4K 与 256 需要复核。", False),
        ("核验：实为 16.4 倍，并非 8 倍。", False),
        ("核验：实为 16 倍。另有 8 倍提升。", False),
        ("4K 和 256 的比值为 16 倍，而非 8 倍。", False),
    ],
)
def test_round10_multiple_warning_semantic_coverage(limits, covered):
    (finding,) = paper_reading.audit_arithmetic_consistency(_ROUND10_RATIO_CLAIMS[0])
    assert paper_reading._arithmetic_finding_covered(limits, finding) is covered


def test_round10_arithmetic_findings_deduplicate_by_pair_and_note_across_fields():
    card = _v25_paper_card()
    card.problem.scenario = _ROUND10_RATIO_CLAIMS[0]
    card.problem.existing_gap = "4096 预算是 256 的 8 倍"
    card.problem.impact = _ROUND10_PCT_CLAIM
    card.method.key_idea = _ROUND10_PCT_CLAIM
    card.effects_and_limits.performance_summary = "延迟降低 42%（106.8s vs 151.8s）"
    card.effects_and_limits.experimental_conditions = "8192 预算是 256 的 8 倍"
    notes = paper_reading._audit_card_arithmetic(card)
    assert len(notes) == 3
    assert sum("16 倍" in note for note in notes) == 1
    assert sum("29.6%" in note for note in notes) == 1
    assert sum("32 倍" in note for note in notes) == 1


@pytest.mark.parametrize(
    "config",
    [
        "batch 128",
        "batch_size=128",
        "batch size = 128",
        "batch-size: 128",
        "bs=128",
        "bsz 128",
        "concurrency 64",
        "seq_len=2048",
        "sequence length: 2048",
        "input_len 256",
        "output_len 128",
        "prompt_length=256",
        "context-len 2048",
        "max_tokens=128",
        "max_num_batched_tokens=2048",
        "max_num_seqs=128",
        "max_model_len=2048",
        "chunk_size=512",
        "block_size=128",
        "num_speculative_tokens=5",
        "top_k=5",
        "top_p=0.9",
        "TP=8",
        "PP=2",
        "DP=4",
        "EP=8",
        "SP=4",
        "CP=4",
        "PCP=2",
        "DCP=1",
        "MTP=5",
        "seed=128",
        "temperature=0.7",
        "port=8000",
        "ISL=256",
        "OSL=128",
        "批大小 128",
        "批次大小=128",
        "有效批大小为128",
        "批尺寸取128",
        "并发 64",
        "并发度设为64",
        "并发数:64",
        "输入长度 256",
        "输出长度 128",
        "序列长度 2048",
        "上下文长度 2048",
        "块大小 128",
        "分块大小 512",
        "投机 token 数 5",
        "张量并行度 8",
        "流水线并行 2",
        "数据并行度 4",
        "随机种子 128",
    ],
)
def test_round10_config_bare_numbers_do_not_pollute_unbound_diagnostics(config):
    from sage_vllm_daily.topics import numeric_evidence as numeric

    (number,) = numeric._numbers(config)
    assert not number.unit
    assert query._is_bare_config_context(config, number)
    text = f"吞吐率为 91，{config}。"
    details = query._unbound_numeric_details(
        {**dict.fromkeys(query.PROSE_FIELDS, ""), "effects_and_limits": text},
        {"summary": "throughput: 100 tok/s."},
        query.PROSE_FIELDS,
    )["effects_and_limits"]
    assert details["unboundNumbers"] == ["91 (throughput)"]
    assert [detail.get("raw") for detail in details["unboundDetails"]] == ["91"]


@pytest.mark.parametrize("claim", ["QPS 为 91", "qps=91", "吞吐率为 91", "接受率为 11.43"])
def test_round10_config_filter_keeps_real_performance_numbers(claim):
    from sage_vllm_daily.topics import numeric_evidence as numeric

    (number,) = numeric._numbers(claim)
    assert not query._is_bare_config_context(claim, number)
    details = query._unbound_numeric_details(
        {**dict.fromkeys(query.PROSE_FIELDS, ""), "effects_and_limits": claim},
        {"summary": "throughput: 100 tok/s."},
        query.PROSE_FIELDS,
    )["effects_and_limits"]
    assert len(details["unboundNumbers"]) == 1
    assert details["unboundDetails"][0]["raw"] in {"91", "11.43"}


def test_round10_config_filter_honors_numeric_adapter_hook(monkeypatch):
    from sage_vllm_daily.topics import numeric_evidence as numeric

    sentence = "custom runtime value 17"
    (number,) = numeric._numbers(sentence)
    calls = []

    def is_config_number(value, text):
        calls.append((value, text))
        return True

    monkeypatch.setattr(numeric, "_is_config_number", is_config_number, raising=False)
    assert query._is_bare_config_context(sentence, number)
    assert calls == [(number, sentence)]


def test_round10_reading_prompts_enforce_factual_fidelity():
    for rule in (
        "输入 token / 序列分块",
        "chunked prefill",
        "按层切分 / 逐层调度",
        "不得混淆或误标",
        "实际实现并评估",
        "Future Work / 未来工作",
        "不得写成已实现的设计点",
    ):
        assert rule in paper_reading.CARD_V2_PROMPT
    for rule in (
        "latency / TTFT / TPOT / ITL",
        "耗时比值 > 1×",
        "退化 / 上升 / 增至 / 变慢",
        "禁止称为“增益 / 加速 / 提升 / 优化”",
        "相邻句不得自相矛盾",
        "全部 N 对一致",
        "全部通过",
        "其中 M 对存在差异",
        "(N-M) 对一致",
        "单元测试 / 功能正确性校验 / 路由一致性检查",
        "未提供端到端吞吐/延迟基准",
        "不得将功能测试包装为性能基准",
    ):
        assert rule in query.PR_CARD_PROMPT_V2


@pytest.mark.parametrize("attempt,seconds", [(1, 90), (2, 75)])
@pytest.mark.parametrize("remaining", [300, 20])
def test_round10_pr_call_budgets_are_named_and_bounded(
    monkeypatch, routing, attempt, seconds, remaining
):
    class FixedDeadline(Deadline):
        @property
        def remaining(self):
            return remaining

    budgets = []

    def capture_budget(_role, _prompt, _payload, _schema, budget, **kwargs):
        budgets.append(budget)
        raise BudgetExceeded("seconds", {"seconds": budget.max_seconds})

    monkeypatch.setattr(query, "run_structured", capture_budget)
    sources = [_pr(1), _pr(2)]
    result = query._extract_pr_cards_v2(
        "token scheduling", sources, object(), FixedDeadline(remaining), routing, attempt=attempt
    )
    assert query.PR_CARD_READ_SECONDS == 90 and query.PR_CARD_REPAIR_SECONDS == 75
    assert len(budgets) == (1 if attempt == 1 else 2)
    for budget in budgets:
        assert budget.card_id == (
            "topic-pr-card-reader" if attempt == 1 else "topic-pr-card-repair"
        )
        assert budget.max_seconds == min(seconds, remaining)
        assert budget.deadline_remaining() == remaining
        assert budget.global_deadline is not None
    assert all(
        d["relevance"] == "pending" and d["cardStatus"] == "failed" for d in result["prDecisions"]
    )
    assert {d["errorType"] for d in result["_batchDiagnostics"]} == {"BudgetExceeded"}


@pytest.mark.parametrize(
    "outcome", ["direct_ok", "direct_numeric", "direct_prose", "related", "excluded", "pending"]
)
def test_round10_timed_out_pr_repair_screening_survives_session_and_coverage(
    monkeypatch, model_factory, routing, outcome
):
    sources = [_pr(1), _pr(2)]
    reading = query.run_structured

    def timeout(*args, **kwargs):
        raise BudgetExceeded("seconds", {"seconds": 90.01})

    def answer(data):
        result = _pr_answer(data)
        decision = result["prDecisions"][0]
        decision["reason"] = "调度机制已筛选，证据范围明确。"
        if outcome in {"related", "excluded"}:
            decision.update(relevance=outcome, card=None)
        elif outcome == "direct_numeric":
            decision["card"]["effects_and_limits"]["result_summary"] = "吞吐提升 88%。"
        elif outcome == "direct_prose":
            decision["card"]["problem"] = "placeholder"
        return result

    model, _ = model_factory(answer)
    monkeypatch.setattr(query, "run_structured", timeout)
    initial = query.extract_pr_cards_v2(
        "token scheduling", sources, model, Deadline(300), routing=routing
    )
    assert all(
        d["relevance"] == "pending" and d["cardStatus"] == "failed" for d in initial["prDecisions"]
    )
    if outcome != "pending":
        monkeypatch.setattr(query, "run_structured", reading)
    repaired = query.repair_pr_cards_v2(
        "token scheduling",
        [],
        sources,
        model,
        Deadline(300),
        routing=routing,
        source_ids=initial["repairPRIds"],
        decisions=initial["prDecisions"],
        issues=initial["_repairIssues"],
    )
    relevance = "direct" if outcome.startswith("direct") else outcome
    status = (
        "ok"
        if outcome == "direct_ok"
        else "not_requested"
        if relevance in {"related", "excluded"}
        else "failed"
    )
    for decision in repaired["prDecisions"]:
        assert decision["relevance"] == relevance and decision["cardStatus"] == status
        assert decision["reason"] == (
            "卡片读取未完成，保留检索证据。"
            if outcome == "pending"
            else "调度机制已筛选，证据范围明确。"
        )
        if outcome == "direct_numeric":
            assert "数值" in decision["cardReason"] and "88%" in decision["cardReason"]

    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("offline session"))
    ) as client:
        state = _workflow(client, model, routing, plan=_plan())
        state.pull_requests = sources
        session = PRSession(state, max_cards=16)
        session._accept_v2_cards(initial)
        session._accept_v2_cards(repaired)
        session.result = dict(session.candidate)
        for _ in range(2):
            session._sync_pr_cards()
            query._set_pr_coverage_v2(session.result, sources, state.pr_decisions)
            direct = 2 if relevance == "direct" else 0
            dropped = 2 if relevance == "direct" and status == "failed" else 0
            assert session.result["prCoverage"] == {
                "fetched": 2,
                "screened": 0 if relevance == "pending" else 2,
                **{
                    key: 2 if key == relevance else 0
                    for key in ("direct", "related", "excluded", "pending")
                },
                "summarized": 2 if status == "ok" else 0,
                "directPrTotal": direct,
                "droppedShellPrCount": dropped,
            }
            assert session.retrieval_coverage.direct_pr_total == direct
            assert session.retrieval_coverage.dropped_shell_pr_count == dropped
            assert len(session.result["pendingPrAppendix"]) == (0 if status == "ok" else 2)


@pytest.mark.parametrize("objection", [False, True])
def test_round10_prior_direct_cannot_be_hidden_by_repair_without_relevance_objection(
    model_factory, routing, objection
):
    source = _pr()

    def answer(data):
        result = _pr_answer(data)
        result["prDecisions"][0].update(relevance="related", reason="属于相邻机制。", card=None)
        return result

    model, _ = model_factory(answer)
    result = query.repair_pr_cards_v2(
        "token scheduling",
        [],
        [source],
        model,
        Deadline(300),
        routing=routing,
        source_ids=[source["id"]],
        decisions=[
            {
                "sourceId": source["id"],
                "relevance": "direct",
                "reason": "直接改变调度机制。",
                "cardStatus": "failed",
            }
        ],
        issues=[{"sourceIds": [source["id"]], "relevanceObjection": True}] if objection else [],
    )
    (decision,) = result["prDecisions"]
    assert decision["relevance"] == ("related" if objection else "direct")
    assert decision["reason"] == ("属于相邻机制。" if objection else "直接改变调度机制。")
    assert decision["cardStatus"] == ("not_requested" if objection else "failed")
    query._set_pr_coverage_v2(result, [source])
    assert result["prCoverage"]["screened"] == 1
    assert (
        result["prCoverage"]["directPrTotal"]
        == result["prCoverage"]["droppedShellPrCount"]
        == int(not objection)
    )


# V2.6 Wave 1: offline retrieval, quota, cancellation and coverage contracts.
def _wave1_atom(papers, *, start=0, total=None):
    raw = _atom(papers)
    return raw.replace(
        b"<os:startIndex>0</os:startIndex>", f"<os:startIndex>{start}</os:startIndex>".encode()
    ).replace(
        f"<os:totalResults>{len(papers)}</os:totalResults>".encode(),
        f"<os:totalResults>{len(papers) if total is None else total}</os:totalResults>".encode(),
    )


@pytest.mark.parametrize("limit,expected,calls", [(None, 57, 3), (12, 12, 1)])
def test_v26_wave1_arxiv_paginates_without_default_cap(limit, expected, calls):
    papers = [_paper(i) for i in range(57)]
    requests, progress = [], []

    def handle(request):
        offset = int(request.url.params["start"])
        requests.append(offset)
        return httpx.Response(
            200, content=_wave1_atom(papers[offset : offset + 24], start=offset, total=len(papers))
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipt = paper_search.search_papers(
            client,
            {"groups": [["token scheduling"]], "reason": "recall"},
            START,
            END,
            "recent",
            Deadline(30),
            limit=limit,
            on_progress=progress.append,
        )
    assert len(rows) == expected and requests == [24 * i for i in range(calls)]
    assert receipt["pagesFetched"] == calls and receipt["returned"] == expected
    assert receipt["recallComplete"] is (limit is None)
    assert receipt["stopReason"] == ("total_results" if limit is None else "limit")
    assert len(progress) == calls


@pytest.mark.parametrize("stop", ["pagination_stalled", "max_pages", "cancelled", "error"])
def test_v26_wave1_arxiv_partial_receipts_keep_prior_pages(stop):
    papers, requests, event = [_paper(i) for i in range(24)], [], Event()

    def handle(request):
        offset = int(request.url.params["start"])
        requests.append(offset)
        if stop == "cancelled":
            event.set()
        if offset and stop == "error":
            return httpx.Response(503)
        return httpx.Response(200, content=_wave1_atom(papers, total=100))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipt = paper_search.search_papers(
            client,
            {"groups": [["token scheduling"]], "reason": "recall"},
            START,
            END,
            "recent",
            Deadline(30),
            max_pages=1 if stop == "max_pages" else 10,
            cancel_event=event,
        )
    assert len(rows) == 24 and not receipt["recallComplete"]
    assert receipt["stopReason"] == stop
    assert len(requests) == (1 if stop in {"max_pages", "cancelled"} else 2)


@pytest.mark.parametrize("provider", ["classic", "venue", "recent", "crossref"])
@pytest.mark.parametrize("stall", [False, True])
def test_v26_wave1_metadata_cursor_pages_uncapped_and_stall(provider, stall):
    papers = [_paper(i) for i in range(37)]
    requests = []

    def handle(request):
        requests.append(request)
        cursor = request.url.params["cursor"]
        offset = 0 if cursor == "*" else int(cursor)
        batch = papers[offset : offset + 20]
        next_cursor = "20" if stall else (str(offset + 20) if offset + 20 < len(papers) else None)
        if stall and offset:
            batch = [_paper(i) for i in range(20, 40)]
        if provider == "crossref":
            return httpx.Response(
                200,
                json={
                    "message": {
                        "items": [dict(_crossref_item(p), DOI=f"10.1234/{p['id']}") for p in batch],
                        "next-cursor": next_cursor,
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    dict(_work(p, year=2026), publication_date="2026-11-10") for p in batch
                ],
                "meta": {"next_cursor": next_cursor},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        func = {
            "classic": paper_search.search_openalex_papers,
            "venue": paper_search.search_openalex_accepted_venue_papers,
            "recent": paper_search.search_openalex_recent_papers,
            "crossref": paper_search.search_crossref_accepted_venue_papers,
        }[provider]
        args = (START, END, Deadline(30)) if provider == "recent" else (Deadline(30),)
        rows, receipts = func(client, ["token scheduling"], *args, per_query=20)
    assert len(rows) == (40 if stall else 37)
    assert all(r["pagesFetched"] == 2 and r["recallComplete"] is (not stall) for r in receipts)
    assert all(
        r["stopReason"] == ("pagination_stalled" if stall else "short_page") for r in receipts
    )
    assert len(requests) == (4 if provider in {"classic", "venue"} else 2)


@pytest.mark.parametrize(
    "search",
    [
        "search_openalex_papers",
        "search_openalex_accepted_venue_papers",
        "search_crossref_venue_papers",
        "search_semantic_scholar_papers",
    ],
)
def test_v26_wave1_queries_are_not_prefix_capped(search):
    requests = []
    terms = [f"token scheduling mechanism {i}" for i in range(25)]

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"results": [], "message": {"items": []}, "data": []})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, _ = getattr(paper_search, search)(client, [*terms, terms[0]], Deadline(30))
    assert not rows
    assert {r.url.params.get("search") or r.url.params.get("query") for r in requests} == set(terms)
    assert len(paper_search._v2_specs(terms)) == 25


def test_v26_wave1_provenance_and_zero_overlap_are_not_discarded():
    origins = [f"origin-{i}" for i in range(40)]
    periods = [f"period-{i}" for i in range(40)]
    target = {**_paper(), "sourceOrigins": origins[:20], "periods": periods[:20]}
    paper_search._merge_paper(
        target, {**_paper(), "sourceOrigins": origins[20:], "periods": periods[20:]}
    )
    assert set(origins) <= set(target["sourceOrigins"])
    assert set(periods) <= set(target["periods"])
    assert len(paper_search._unique_text(origins * 2)) == 40
    assert paper_search._unique_text(origins, 3) == origins[:3]
    assert paper_search._rank_papers([target], ["unrelated terminology"]) == [target]
    assert not paper_search._rank_papers(
        [target], ["unrelated terminology"], drop_zero_overlap=True
    )


@pytest.mark.parametrize("max_ids,expected,sizes", [(None, 63, [50, 13]), (12, 12, [12])])
def test_v26_wave1_arxiv_venue_batches_all_eligible_ids(max_ids, expected, sizes):
    papers = [_paper(i) for i in range(63)]
    by_id = {p["arxivId"]: p for p in papers}
    requests, progress = [], []

    def handle(request):
        ids = request.url.params["id_list"].split(",")
        requests.append(ids)
        return httpx.Response(
            200,
            content=_atom([{**by_id[base], "journalRef": "OSDI 2024"} for base in ids]).replace(
                b"<os:itemsPerPage>24</os:itemsPerPage>",
                f"<os:itemsPerPage>{len(ids)}</os:itemsPerPage>".encode(),
            ),
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipts = paper_search.enrich_papers_with_arxiv_atom_venues(
            client, papers, Deadline(30), max_ids=max_ids, on_progress=progress.append
        )
    assert rows is papers and [len(ids) for ids in requests] == sizes
    assert sum(p.get("publicationStatus") == "accepted" for p in papers) == expected
    assert sum(r["returned"] for r in receipts) == expected and len(progress) == len(sizes)


def test_v26_wave1_crossref_enriches_all_and_survives_bad_json():
    papers = [_paper(i) for i in range(14)]
    requests = []

    def handle(request):
        title = request.url.params["query.title"]
        requests.append(title)
        if title == papers[3]["title"]:
            return httpx.Response(200, content=b"invalid JSON")
        return httpx.Response(200, json={"message": {"items": [_crossref_item({"title": title})]}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        _, receipts = paper_search.enrich_papers_with_crossref_venue(client, papers, Deadline(30))
    assert len(requests) == len(receipts) == 14
    assert sum(p.get("publicationStatus") == "accepted" for p in papers) == 13
    assert receipts[3]["status"] == "unavailable" and receipts[-1]["status"] == "complete"


@pytest.mark.parametrize("remaining,expected_sleeps", [(30, [4.0]), (4, [])])
def test_v26_wave1_openalex_key_full_retry_after_and_deadline(
    monkeypatch, remaining, expected_sleeps
):
    monkeypatch.setenv("OPENALEX_API_KEY", "offline-secret")
    requests, sleeps = [], []
    monkeypatch.setattr(paper_search.time, "sleep", sleeps.append)

    def handle(request):
        requests.append(request)
        assert request.url.params["api_key"] == "offline-secret"
        assert "mailto" in request.url.params and "mailto:" in request.headers["User-Agent"]
        return (
            httpx.Response(429, headers={"Retry-After": "4"})
            if len(requests) == 1
            else httpx.Response(200, json={"results": []})
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        if remaining == 4:
            with pytest.raises(httpx.HTTPStatusError):
                paper_search._fetch_openalex_with_retry(
                    client, {}, Deadline(remaining), "openalex", [1]
                )
        else:
            assert paper_search._fetch_openalex_with_retry(
                client, {}, Deadline(remaining), "openalex", [1]
            ) == {"results": []}
    assert sleeps == expected_sleeps and len(requests) == (2 if expected_sleeps else 1)


def test_v26_wave1_http_date_retry_after_and_interruptible_heartbeats(monkeypatch):
    from datetime import timedelta
    from email.utils import format_datetime

    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=50), usegmt=True)
    assert 48 <= paper_search._retry_after_seconds(future, 1.8) <= 50
    sleeps, progress, event = [], [], Event()
    monkeypatch.setattr(paper_search.time, "sleep", sleeps.append)
    paper_search._wait_with_heartbeat(
        24, Deadline(60), on_progress=progress.append, waiting_for="test"
    )
    assert sleeps == [10.0, 10.0, 4.0] and len(progress) == 2
    sleeps.clear()

    def cancel(seconds):
        sleeps.append(seconds)
        event.set()

    monkeypatch.setattr(paper_search.time, "sleep", cancel)
    with pytest.raises(paper_search.ResearchDeadline):
        paper_search._wait_with_heartbeat(24, Deadline(60), cancel_event=event)
    assert sleeps == [1.0]


def test_v26_wave1_crossref_polite_pool_and_semantic_scholar_fast_fail(monkeypatch):
    monkeypatch.setenv("CROSSREF_MAILTO", "offline@example.invalid")
    monkeypatch.setattr(paper_search.time, "sleep", lambda _: pytest.fail("no sleeps"))
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.host == "api.crossref.org":
            assert request.url.params["mailto"] == "offline@example.invalid"
            assert (
                request.headers["User-Agent"]
                == "auto-research-report/2.0 (crossref; mailto:offline@example.invalid)"
            )
            return httpx.Response(200, json={"message": {"items": []}})
        return httpx.Response(429)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        paper_search.search_crossref_venue_papers(client, ["token scheduling"], Deadline(30))
        rows, receipts = paper_search.search_semantic_scholar_papers(
            client, ["token scheduling", "memory"], Deadline(30)
        )
    assert len(requests) == 2 and not rows and receipts[0]["status"] == "rate_limited"


@pytest.mark.parametrize("cancelled", [False, True])
def test_v26_wave1_fulltext_uncapped_progress_and_cancel(cancelled):
    papers = [_paper(i) for i in range(15)]
    by_base = {p["arxivId"]: p for p in papers}
    requests, progress, event = [], [], Event()
    if cancelled:
        event.set()

    def handle(request):
        requests.append(request)
        base = re.search(r"2611[.]\d{5}", request.url.path)[0]
        return httpx.Response(200, content=_html_paper(by_base[base]))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        results = paper_fulltext.fetch_full_texts_parallel(
            client,
            [*papers, papers[0]],
            Deadline(60),
            cancel_event=event,
            on_progress=progress.append,
        )
    assert len(results) == len(progress) == 15
    assert len(requests) == (0 if cancelled else 15)
    assert progress[-1]["papersFulltextFetched"] == (0 if cancelled else 15)
    assert progress[-1]["papersFulltextFailed"] == (15 if cancelled else 0)
    assert (
        all(r["failureReason"] == "cancelled" for r in results.values())
        if cancelled
        else all(r["status"] == "available" for r in results.values())
    )


@pytest.mark.parametrize(
    "retry_after,remaining,expected", [("4", 30, 2), (None, 30, 2), ("4", 4, 1)]
)
def test_v26_wave1_fulltext_429_retries_once_with_full_delay(
    monkeypatch, retry_after, remaining, expected
):
    requests, sleeps = [], []
    monkeypatch.setattr(paper_search.time, "sleep", sleeps.append)
    paper = _paper()

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": retry_after} if retry_after else {})
        return httpx.Response(200, content=_html_paper(paper))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = paper_fulltext.fetch_paper_full_text_v2(client, paper, Deadline(remaining))
    assert len(requests) == expected
    assert sleeps == ([float(retry_after or 2)] if expected == 2 else [])
    assert result["status"] == ("available" if expected == 2 else "unavailable")
    assert all(request.url == requests[0].url for request in requests)


def test_v26_wave1_fulltext_completion_order_and_bounded_submission(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    papers = [_paper(i) for i in range(15)]
    release, progress, lock = Event(), [], Lock()
    inflight = peak = 0

    class Pool(ThreadPoolExecutor):
        def submit(self, *args, **kwargs):
            nonlocal inflight, peak
            with lock:
                inflight += 1
                peak = max(peak, inflight)
            future = super().submit(*args, **kwargs)

            def finished(_):
                nonlocal inflight
                with lock:
                    inflight -= 1

            future.add_done_callback(finished)
            return future

    def fetch(client, paper, deadline, **kwargs):
        if paper is papers[0]:
            assert release.wait(3)
        return {"status": "available", "coverage": "complete", "identityVerified": True}

    def report(value):
        progress.append(value)
        if len(progress) == 1:
            assert "fullText" not in papers[0]
            release.set()

    monkeypatch.setattr(paper_fulltext, "ThreadPoolExecutor", Pool)
    monkeypatch.setattr(paper_fulltext, "fetch_paper_full_text_v2", fetch)
    results = paper_fulltext.fetch_full_texts_parallel(
        None, papers, Deadline(30), max_workers=2, on_progress=report
    )
    assert len(results) == len(progress) == 15 and peak <= 4
    assert next(iter(results)) != papers[0]["id"]


@pytest.mark.parametrize(
    "host,maximum", [("arxiv.org", 1), ("export.arxiv.org", 1), ("papers.example.org", 2)]
)
def test_v26_wave1_fulltext_host_concurrency(host, maximum):
    from concurrent.futures import ThreadPoolExecutor

    lock, release, reached = Lock(), Event(), Event()
    active = peak = 0

    def handle(request):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active == maximum:
                reached.set()
        assert release.wait(3)
        with lock:
            active -= 1
        return httpx.Response(200, content=b"offline document")

    with (
        httpx.Client(transport=httpx.MockTransport(handle)) as client,
        ThreadPoolExecutor(max_workers=6) as pool,
    ):
        futures = [
            pool.submit(
                paper_fulltext._download,
                client,
                f"https://{host}/doc/{i}",
                "pdf",
                None,
                paper_fulltext._Budget(Deadline(15)),
                url_validator=lambda _: True,
            )
            for i in range(6)
        ]
        try:
            assert reached.wait(3)
            assert peak == maximum
        finally:
            release.set()
        assert all(future.result()[0] == b"offline document" for future in futures)
    assert peak <= maximum


def test_v26_wave1_fulltext_real_transport_arxiv_pacing(monkeypatch):
    from types import SimpleNamespace

    clock = SimpleNamespace(now=100.0)
    sleeps, requests = [], []

    def sleep(delay):
        sleeps.append(delay)
        clock.now += delay

    class Transport(httpx.BaseTransport):
        def handle_request(self, request):
            requests.append(clock.now)
            return httpx.Response(200, content=b"document")

    fake_time = SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep)
    monkeypatch.setattr(paper_fulltext, "time", fake_time)
    monkeypatch.setattr(paper_search, "time", fake_time)
    monkeypatch.setattr(paper_fulltext, "_HOSTS", {})
    with httpx.Client(transport=Transport()) as client:
        for _ in range(2):
            paper_fulltext._download(
                client,
                "https://arxiv.org/pdf/2611.10001v2",
                "pdf",
                "2611.10001v2",
                paper_fulltext._Budget(Deadline(30)),
            )
    assert requests == [100, 103] and sleeps == [3.0]


def test_v26_wave1_triage_method_progress_and_completion_order(monkeypatch):
    papers, event, progress = [_paper(i) for i in range(12)], Event(), []

    def model_reply(role, prompt, payload, schema, budget, **kwargs):
        # Inputs are quoted with the existing untrusted-source envelope.
        text = payload
        for _ in range(4):
            text = html.unescape(text)
        data = json.JSONDecoder().raw_decode(text[text.index("{") :])[0]
        batch = data["papers"]
        if batch[0]["sourceId"] == papers[0]["id"]:
            assert event.wait(3)
        return schema(
            decisions=[
                {
                    "sourceId": row["sourceId"],
                    "relevance": "related",
                    "priority": 3,
                    "routeHint": "scheduling",
                    "oneLineNote": "Evidence pending",
                    "reason": "abstract",
                }
                for row in batch
            ]
        )

    def report(value):
        progress.append(value)
        if len(progress) == 1:
            assert papers[0]["triageMethod"] == "pending"
            event.set()

    monkeypatch.setattr(paper_search, "run_structured", model_reply)
    rows = paper_search.triage_papers_v2(
        "scheduling",
        _plan(),
        papers,
        object(),
        Deadline(30),
        batch_size=1,
        max_workers=2,
        on_progress=report,
    )
    assert len(rows) == 12 and all(row["triageMethod"] == "llm" for row in rows)
    assert progress[-1]["papersTriaged"] == 12
    fallback = paper_search.triage_papers_v2("scheduling", _plan(), papers, None, Deadline(30))
    assert all(row["triageMethod"] == "heuristic" for row in fallback)


def test_v26_wave1_github_no_twenty_call_cap_and_explicit_override():
    calls = []

    def handle(request):
        calls.append(request)
        return _enrichment_reply(request)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows = [
            enrich_pr_evidence(
                client, _pr(i), token="offline-token", deadline=Deadline(30), fetch_comments=False
            )
            for i in range(1, 26)
        ]
        assert len(calls) == client._pr_evidence_budget["calls"] == 25
        assert all(row["fileStats"] for row in rows)
        enrich_pr_evidence(
            client, _pr(99), token="offline-token", deadline=Deadline(30), max_calls=25
        )
        assert len(calls) == 25
        assert client._pr_evidence_budget["remaining"] == 4975


@pytest.mark.parametrize("status", [403, 429])
def test_v26_wave1_github_rate_limit_reset_recovers(monkeypatch, status):
    from types import SimpleNamespace

    clock, requests = SimpleNamespace(now=1000), []
    monkeypatch.setattr(pr_evidence.time, "time", lambda: clock.now)
    monkeypatch.setattr(paper_search.time, "sleep", lambda _: pytest.fail("reset outside deadline"))

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                status, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1100"}
            )
        return _enrichment_reply(request)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        original = _pr(1)
        first = enrich_pr_evidence(client, original, deadline=Deadline(30), fetch_comments=False)
        assert (
            first["rateLimited"]
            and first["resetAt"] == 1100
            and first["summary"] == original["summary"]
        )
        assert not client._pr_evidence_budget["seen"]
        clock.now = 1101
        second = enrich_pr_evidence(client, original, deadline=Deadline(30), fetch_comments=False)
        assert second["fileStats"] and not second.get("rateLimited")
    assert len(requests) == 2


@pytest.mark.parametrize("failure", [503, "timeout", 404, 410])
def test_v26_wave1_github_seen_only_success_and_permanent_errors(failure):
    requests = []

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("offline", request=request)
            return httpx.Response(failure)
        return _enrichment_reply(request)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        for _ in range(2):
            enrich_pr_evidence(client, _pr(1), deadline=Deadline(30), fetch_comments=False)
    assert len(requests) == (1 if failure in {404, 410} else 2)


def test_v26_wave1_github_short_backoff_files_pages_and_coverage(monkeypatch):
    sleeps, requests, progress = [], [], []
    monkeypatch.setattr(paper_search.time, "sleep", sleeps.append)

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        if "/comments" in request.url.path:
            return httpx.Response(
                200,
                json=[{"body": "test"}] * 5,
                headers={"Link": '<https://api.github.com/next>; rel="next"'},
            )
        page = int(request.url.params.get("page", 1))
        rows = [
            {"filename": f"src/file-{i}.py"} for i in (range(100) if page == 1 else range(100, 120))
        ]
        return httpx.Response(
            200,
            json=rows,
            headers={"Link": '<https://api.github.com/next>; rel="next"'} if page == 1 else {},
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = enrich_pr_evidence(
            client,
            _pr(1, summary=TEMPLATE),
            deadline=Deadline(30),
            max_files=150,
            on_progress=progress.append,
        )
    assert sleeps and sleeps[0] == pytest.approx(2, abs=0.1)
    assert len(result["changedFiles"]) == 120 and result["filesTruncated"] is False
    assert result["commentsTruncated"] is True and progress[-1]["filesFetched"] == 120
    assert len(requests) == 4


def test_v26_wave1_daily_corpus_uncapped_and_oversized_receipt(tmp_path):
    for i in range(205):
        directory = tmp_path / f"part-{i // 50}"
        directory.mkdir(exist_ok=True)
        (directory / f"item-{i}.json").write_text(json.dumps(_pr(i + 1)), encoding="utf-8")
    (tmp_path / "oversized.jsonl").write_bytes(b" " * 2_000_001)
    rows, receipt = search_daily_corpus_with_receipt(
        _plan(), ["token scheduling"], corpus_dir=tmp_path
    )
    assert len(rows) == 205 and receipt["scanned"] == 206 and receipt["oversizedFiles"] == 1
    assert (
        len(
            pr_evidence.load_daily_corpus_entries(
                _plan(), ["token scheduling"], corpus_dir=tmp_path
            )
        )
        == 205
    )
    assert (
        len(search_daily_corpus(_plan(), ["token scheduling"], corpus_dir=tmp_path, limit=12)) == 12
    )
    limited, record = search_daily_corpus_with_receipt(
        _plan(), ["token scheduling"], corpus_dir=tmp_path, max_files=10
    )
    assert len(limited) == 9 and record["scanned"] == 10
    assert not search_daily_corpus(_plan(), ["token scheduling"], corpus_dir=tmp_path, max_dirs=1)


@pytest.mark.parametrize("lane", ["classic", "recent"])
def test_v26_wave1_wrappers_keep_all_specs_and_results(lane):
    terms = [f"token scheduling mechanism {i}" for i in range(5)]
    plan = _plan().model_copy(
        update={"academic_classic_queries": terms, "academic_recent_queries": terms}
    )
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.host == "api.openalex.org":
            # Plenty of arXiv-identified classics must not suppress background queries.
            return httpx.Response(200, json={"results": [_work(_paper(i)) for i in range(8)]})
        expression = request.url.params["search_query"]
        index = next(i for i in range(5) if f"mechanism {i}" in expression)
        papers = [_paper(100 + index * 8 + i) for i in range(8)]
        if lane == "classic":
            for paper in papers:
                paper["publishedAt"] = "2020-01-01T00:00:00Z"
        return httpx.Response(200, content=_atom(papers))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        search = (
            paper_search.search_classic_papers
            if lane == "classic"
            else paper_search.search_recent_papers_v2
        )
        rows, _ = search(client, plan, START, END, Deadline(60))
    assert len(rows) == (48 if lane == "classic" else 40)
    assert sum(r.url.host == "export.arxiv.org" for r in requests) == 5


def test_v26_wave1_semantic_scholar_offset_pagination_and_uncapped_venues():
    requests = []

    def handle(request):
        requests.append(request)
        if "/paper/search" not in request.url.path:
            return httpx.Response(200, json={"venue": "OSDI 2024"})
        offset = int(request.url.params["offset"])
        rows = [
            {"paperId": str(i), "title": f"Token scheduling {i}"}
            for i in range(offset, min(offset + 100, 130))
        ]
        return httpx.Response(200, json={"data": rows, "next": 100 if offset == 0 else None})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipts = paper_search.search_semantic_scholar_papers(
            client, ["token scheduling"], Deadline(30)
        )
        papers = [_paper(i) for i in range(14)]
        paper_search.enrich_papers_with_venue_metadata(client, papers, Deadline(30))
    assert len(rows) == 130 and receipts[0]["pagesFetched"] == 2 and receipts[0]["recallComplete"]
    assert all(paper["publicationStatus"] == "accepted" for paper in papers)
    assert len(requests) == 16


def test_v26_wave1_github_actual_header_quota_and_cancellation():
    calls, event = [], Event()

    def handle(request):
        calls.append(request)
        return httpx.Response(
            200,
            json=[{"filename": "src/test.py"}],
            headers={"X-RateLimit-Remaining": "2", "X-RateLimit-Limit": "5000"},
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        first = enrich_pr_evidence(client, _pr(1), deadline=Deadline(30), fetch_comments=False)
        assert first["fileStats"] and client._pr_evidence_budget["remaining"] == 2
        event.set()
        enrich_pr_evidence(
            client, _pr(2), deadline=Deadline(30), fetch_comments=False, cancel_event=event
        )
        assert len(calls) == 1
        event.clear()
        for i in range(2, 5):
            enrich_pr_evidence(client, _pr(i), deadline=Deadline(30), fetch_comments=False)
        assert len(calls) == 3 and client._pr_evidence_budget["remaining"] == 0


def test_v26_wave1_daily_corpus_scans_beyond_thousand_directories(tmp_path):
    for i in range(1003):
        (tmp_path / f"part-{i:04d}").mkdir()
    (tmp_path / "part-1002" / "entry.json").write_text(json.dumps(_pr(1)), encoding="utf-8")
    rows = search_daily_corpus(_plan(), ["token scheduling"], corpus_dir=tmp_path)
    assert len(rows) == 1
    assert not search_daily_corpus(
        _plan(), ["token scheduling"], corpus_dir=tmp_path, max_dirs=1000
    )


@pytest.mark.parametrize(
    "search",
    [
        "search_openalex_papers",
        "search_openalex_accepted_venue_papers",
        "search_openalex_recent_papers",
    ],
)
def test_v26_wave1_openalex_long_retry_after_stops_provider_round(monkeypatch, search):
    requests = []
    monkeypatch.setattr(paper_search.time, "sleep", lambda _: pytest.fail("wait exceeds deadline"))

    def handle(request):
        requests.append(request)
        return httpx.Response(429, headers={"Retry-After": "3600"})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        args = (START, END, Deadline(30)) if search.endswith("recent_papers") else (Deadline(30),)
        rows, receipts = getattr(paper_search, search)(
            client, ["token scheduling", "cache memory"], *args
        )
    assert not rows and len(requests) == len(receipts) == 1
    assert receipts[0]["status"] == "rate_limited" and not receipts[0]["recallComplete"]


class _LinearAscendSignals(AscendSignalIndex):
    """Independent reference of the original scan, including explicit precedence."""

    def __init__(self, candidates):
        self.candidates = candidates

    def match_peer(self, number, features):
        peer, strength = None, None
        model_families = {"qwen", "llama", "deepseek", "mistral", "gemma"}
        for candidate in self.candidates:
            if candidate.get("repository") != ASCEND or type(candidate.get("number")) is not int:
                continue
            text = " ".join(
                str(candidate.get(key) or "")
                for key in ("title", "body", "summary", "dailyCorpusSummary")
            )
            if number is not None and (
                re.search(rf"vllm-project/vllm(?:/pull/|#){number}(?!\d)", text, re.I)
                or (
                    re.search(r"\bvllm\b", text, re.I)
                    and re.search(rf"(?<!\w)#{number}(?!\d)", text)
                )
            ):
                return candidate, "explicit"
            overlap = features & pr_evidence._feature_words(candidate.get("title", ""))
            distinctive = (
                len(features) == 1
                and overlap == features
                and len(next(iter(features))) >= 5
                and not features & model_families
            )
            if (
                peer is None
                and overlap - model_families
                and (
                    distinctive
                    or (len(overlap) >= 2 and len(overlap) / max(1, len(features)) >= 0.6)
                )
            ):
                peer, strength = candidate, "heuristic"
        return peer, strength


def test_live_blockers_ascend_index_equivalence_and_large_collection_speed():
    peers = [
        {**_pr(10, repository=ASCEND), "title": "Admission fairness", "summary": ""},
        {**_pr(11, repository=ASCEND), "title": "Admission fairness", "summary": ""},
        {
            **_pr(12, repository=ASCEND),
            "title": "Port upstream",
            "summary": "vllm-project/vllm/pull/1 and vllm #7",
        },
        {
            **_pr(13, repository=ASCEND),
            "title": "Later reference",
            "summary": "vllm-project/vllm#1",
        },
        {
            **_pr(14, repository=ASCEND),
            "title": "Unrelated",
            "summary": "vllm-project/vllm/pull/123",
        },
        {**_pr(15, repository=CORE), "title": "Admission fairness", "summary": "vllm #2"},
        {**_pr(16, repository=ASCEND), "number": True, "summary": "vllm #2"},
        {**_pr(17, repository=ASCEND), "title": "Deepseek", "summary": ""},
    ]
    index = build_ascend_signal_index(peers)
    linear = _LinearAscendSignals(peers)
    for number, title, repository in [
        (1, "Admission fairness", CORE),
        (2, "Admission fairness", CORE),
        (3, "Unmatched technique", CORE),
        (4, "Native implementation", ASCEND),
        (7, "Reference only", CORE),
        (8, "Deepseek", CORE),
        (12, "Reference only", CORE),
    ]:
        source = {**_pr(number, repository=repository), "title": title}
        expected = infer_ascend_signals(source, ascend_index=linear)
        assert infer_ascend_signals(source, ascend_index=index) == expected
        assert infer_ascend_signals(source, index) == expected
        assert infer_ascend_signals(source, peers) == expected
    assert index.match_peer(1, frozenset({"admission", "fairness"})) == (peers[2], "explicit")
    assert index.match_peer(2, frozenset({"admission", "fairness"})) == (peers[0], "heuristic")
    assert index.match_peer(None, frozenset({"deepseek"})) == (None, None)

    mixed = [_pr(n, repository=ASCEND if n % 2 else CORE) for n in range(1, 2601)]
    upstream = [_pr(n) for n in range(1, 1001)]
    started = time.perf_counter()
    index = build_ascend_signal_index(mixed)
    results = [infer_ascend_signals(row, ascend_index=index) for row in upstream]
    elapsed = time.perf_counter() - started
    assert len(results) == 1000 and len(index.entries) == 1300
    assert elapsed < 2.0, f"Indexed applicability took {elapsed:.3f}s"


@pytest.mark.parametrize("cancel_via_event", [True, False])
def test_live_blockers_cancel_finish_skips_all_unread_secondary_work(
    monkeypatch, routing, cancel_via_event
):
    state = _workflow(None, None, routing)
    state.cancel_event = Event()
    state.pull_requests = [_pr(n) for n in range(1, 1001)]
    session = PRSession(state)
    session._secondary_targets = state.pull_requests
    session._triage_decisions = {
        row["id"]: {"sourceId": row["id"], "relevance": "related"} for row in state.pull_requests
    }
    if cancel_via_event:
        state.cancel_event.set()
    else:
        session.abort("cancelled")

    def forbidden(*args, **kwargs):
        pytest.fail("Cancelled finish must not inspect unread PR evidence")

    for name in (
        "verify_secondary_prs_parallel",
        "infer_ascend_signals",
        "build_ascend_signal_index",
    ):
        monkeypatch.setattr(query, name, forbidden)
    started = time.perf_counter()
    assert session._finish_pr() == "prepare_research"
    assert time.perf_counter() - started < 1.0
    assert len(session.verification_issues) == 1000
    assert all(
        item.reason == "cancelled" and item.stage == "secondary_pr_verification"
        for item in session.verification_issues
    )
    assert state.retrieval_coverage.verification_complete is False
    assert session.stop_reason == state.stop_reason == "cancelled"
    assert session._finished


@pytest.mark.parametrize("source_type", ["paper", "pr"])
def test_live_blockers_secondary_partial_timeout_and_grounded_recovery(monkeypatch, source_type):
    sources = [_paper(n) if source_type == "paper" else _pr(n) for n in range(1, 27)]
    module = paper_reading if source_type == "paper" else query
    calls, budgets = [], []
    stubborn = sources[4]["id"]
    deadline = SimpleNamespace(
        remaining=120, check=lambda: None, budget=lambda *args: budgets.append(args) or args
    )

    def structured(role, prompt, payload, schema, budget, **kwargs):
        data = _task({"messages": [{}, {"content": payload}]})
        rows = data["papers" if source_type == "paper" else "pull_requests"]
        id_key = "paper_id" if source_type == "paper" else "pr_id"
        ids = tuple(row[id_key] for row in rows)
        calls.append(ids)
        if len(rows) == 6 and sources[6]["id"] in ids:
            raise httpx.ReadTimeout("initial batch transient failure")
        selected = rows[:-2] if len(rows) == 6 else rows
        return schema(
            items=[
                {
                    id_key: row[id_key],
                    "light_summary": "该论文分析调度预算与解码进度的关系。"
                    if source_type == "paper"
                    else "该变更调整调度预算，保留解码请求的处理进度。",
                    "quote_excerpt": row["title"],
                    **({"route_id": "token-scheduling"} if source_type == "pr" else {}),
                }
                for row in selected
                if row[id_key] != stubborn
            ]
        )

    monkeypatch.setattr(module, "run_structured", structured)
    if source_type == "paper":
        items, issues, diagnostics = module.verify_secondary_papers_parallel(
            sources, "调度预算", _plan(), object(), deadline, batch_size=6, max_workers=1
        )
    else:
        items, issues, diagnostics = module.verify_secondary_prs_parallel(
            "调度预算", sources, object(), deadline, batch_size=6, max_workers=1, ascend_prs=sources
        )
    assert len(items) == 26 and all(item.check_status == "verified" for item in items)
    assert not issues
    assert budgets and all(budget[1] == 60 for budget in budgets)
    assert any(len(ids) == 2 and sources[6]["id"] in ids for ids in calls)
    assert sum(sources[0]["id"] in ids for ids in calls) == 1  # Retain valid partial results.
    assert any(
        note["sourceId"] == stubborn and "grounded_fallback" in note["reason"]
        for note in diagnostics
    )


@pytest.mark.parametrize("source_type", ["paper", "pr"])
@pytest.mark.parametrize("stop", ["cancelled", "deadline", "thin_source"])
def test_live_blockers_secondary_fallback_never_verifies_stopped_or_empty_sources(
    monkeypatch, source_type, stop
):
    source = _paper(1) if source_type == "paper" else _pr(1)
    if stop == "thin_source":
        source.update(abstract="", body="", summary="")
    module = paper_reading if source_type == "paper" else query
    deadline = Deadline(120)
    cancelled = Event()

    def fail(*args, **kwargs):
        if stop == "cancelled":
            raise HarnessCancelled("stopped")
        if stop == "deadline":
            raise query.ResearchDeadline("stopped")
        raise httpx.ReadTimeout("transient")

    monkeypatch.setattr(module, "run_structured", fail)
    if source_type == "paper":
        items, issues, _ = module.verify_secondary_papers_parallel(
            [source], "调度", _plan(), object(), deadline, cancel_event=cancelled
        )
    else:
        items, issues, _ = module.verify_secondary_prs_parallel(
            "调度", [source], object(), deadline, cancel_event=cancelled
        )
    assert len(items) == len(issues) == 1 and items[0].check_status == "unchecked_limit"
    if stop != "thin_source":
        assert issues[0].reason == stop


@pytest.mark.parametrize("collector", ["workflow", "standalone"])
def test_live_blockers_engineering_track_isolation_and_supplements(monkeypatch, routing, collector):
    plan = _plan(ascend=True).model_copy(
        update={
            "vllm_recent_queries": ["decode admission fairness"],
            "vllm_historical_queries": ["token budget arbitration"],
            "ascend_queries": ["execution graph replay"],
            "academic_classic_queries": ["academic literature landmark"],
            "focus_dimensions": ["latency"],
        }
    )
    calls = []

    def search(client, repository, queries, **kwargs):
        calls.append((repository, kwargs.get("historical", False), queries))
        return [], {
            "source": "GitHub",
            "repository": repository,
            "track": "historical_core" if kwargs.get("historical") else "recent",
            "status": "complete",
            "returned": 0,
        }

    monkeypatch.setattr(query, "_search_engineering_track", search)
    monkeypatch.setattr(
        query,
        "search_daily_corpus_with_receipt",
        lambda *args, **kwargs: ([], {"configured": False, "matched": 0}),
    )
    state = _workflow(None, None, routing, plan=plan)

    def collect(terms, reason=None):
        if collector == "workflow":
            return state.collect_v2(terms, reason=reason)
        return query.collect_pull_requests_v2(None, plan, START, END, terms=terms, reason=reason)

    collect(query._query_plan_terms(plan, state.query))
    assert len(calls) == 4
    for repository, historical, terms in calls:
        assert terms == (
            plan.ascend_queries
            if repository == ASCEND
            else plan.vllm_historical_queries
            if historical
            else plan.vllm_recent_queries
        )
    calls.clear()
    collect(["targeted resource arbitration"], reason="missing mechanism")
    assert len(calls) == 4 and all(
        terms == ["targeted resource arbitration"] for _, _, terms in calls
    )
    assert query._engineering_track_queries(
        plan.model_copy(update={"vllm_recent_queries": ["repo:ignored is:pr", "the and"]}),
        "vllm_recent_queries",
        ["fallback mechanism"],
    ) == ["fallback mechanism"]


def test_live_blockers_uncapped_search_focus_relevance_and_tail_stop():
    requests = []

    def handle(request):
        requests.append(request)
        assert "sort" not in request.url.params and "order" not in request.url.params
        assert "is:open" not in request.url.params["q"]
        assert " OR " not in request.url.params["q"]
        page = int(request.url.params["page"])
        assert page < 3
        items = (
            [
                {
                    **_github_item(n, repository=ASCEND, historical=True),
                    "title": "Chunked prefill admission fairness",
                }
                for n in range(1, 101)
            ]
            if page == 1
            else [
                {
                    **_github_item(
                        n, repository=ASCEND, historical=True, body="Routine documentation cleanup"
                    ),
                    "title": "Spelling correction",
                }
                for n in range(101, 201)
            ]
        )
        return httpx.Response(
            200, json={"items": items, "total_count": 600, "incomplete_results": False}
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        rows, receipt = query._search_engineering_track(
            client,
            ASCEND,
            ["prefill", "scheduler", "ascend", "chunked prefill", "admission fairness"],
            token="",
            deadline=Deadline(30),
            limit=None,
            historical=True,
        )
        assert len(rows) == 100 and receipt["status"] == "complete"
        assert len(requests) == 4  # Two focused clauses, two pages each.
        expression = requests[0].url.params["q"]
        result = query._github_search_v2(
            client,
            expression,
            sort="",
            relevance_terms=('"chunked prefill"',),
            stop_on_tail_decay=True,
        )
        assert result["stopReason"] == "tail_relevance_decay" and len(result["items"]) == 100
        assert result["incomplete_results"] is False and len(requests) == 4  # Cached pages.


def test_live_blockers_broad_singleton_safety_net_and_mechanism_overlap():
    compact = query._compact_github_queries
    assert compact(
        ["prefill", "ascend"], None, repository=ASCEND, pack_or=False, drop_broad_singletons=True
    ) == ["prefill ascend"]
    assert compact(["vllm"], None, pack_or=False, drop_broad_singletons=True) == ["vllm"]
    assert compact(
        ["prefill", "acl_graph", "q8", "flash-infer"],
        None,
        pack_or=False,
        drop_broad_singletons=True,
    ) == ["acl_graph", "q8", "flash-infer"]
    assert compact(
        ["prefill", "scheduler", "ascend"], None, pack_or=False, drop_broad_singletons=True
    ) == ["prefill scheduler ascend"]
    assert compact(["scheduler"], None, pack_or=False, drop_broad_singletons=True) == ["scheduler"]
    assert compact(
        ["prefill", "scheduler", "admission fairness", "flashinfer"],
        None,
        pack_or=False,
        drop_broad_singletons=True,
    ) == ["admission fairness", "flashinfer"]
    assert compact(["admission fairness", "flashinfer"], 1, pack_or=False) == ["admission fairness"]
    assert query._page_has_mechanism_overlap(
        [{"title": "Chunked prefill execution"}], ('"chunked prefill"',)
    )
    assert query._page_has_mechanism_overlap(
        [{"body": "Fairness through token admission"}], ("admission fairness",)
    )
    assert query._page_has_mechanism_overlap([{"title": "FlashInfer change"}], ("flashinfer",))
    assert not query._page_has_mechanism_overlap(
        [{"title": "scheduler documentation"}], ("scheduler",)
    )
    assert not query._page_has_mechanism_overlap([{"title": "unfairness"}], ("fairness",))


def test_live_blockers_triage_default_batch_and_split_recovery(monkeypatch):
    sources = [_pr(n) for n in range(1, 25)]
    calls, budgets = [], []
    deadline = SimpleNamespace(
        remaining=120, check=lambda: None, budget=lambda *args: budgets.append(args) or args
    )

    def structured(role, prompt, payload, schema, budget, **kwargs):
        rows = _task({"messages": [{}, {"content": payload}]})["pull_requests"]
        calls.append(tuple(row["id"] for row in rows))
        if len(rows) == 12 and sources[12]["id"] in calls[-1]:
            raise httpx.ReadTimeout("initial failure")
        selected = rows[:-1] if len(rows) == 12 else rows
        if len(rows) == 4:
            selected = rows[:-1]
        return schema(
            decisions=[
                {
                    "sourceId": row["id"],
                    "relevance": "related",
                    "reason": "与调度机制存在直接技术关联。",
                }
                for row in selected
            ]
        )

    monkeypatch.setattr(query, "run_structured", structured)
    result = query.triage_prs_v2("调度预算", sources, object(), deadline, max_workers=1)
    assert len(result["related"]) == 24 and not result["pending"]
    assert [len(ids) for ids in calls].count(12) == 2
    assert any(len(ids) == 4 for ids in calls) and any(len(ids) == 1 for ids in calls)
    assert sum(sources[0]["id"] in ids for ids in calls) == 1
    assert budgets and all(budget[1] == 60 for budget in budgets)
    assert len({row["sourceId"] for row in result["decisions"]}) == 24


def test_live_blockers_core_progress_counts_valid_cards_and_never_regresses(model_factory, routing):
    sources = [_pr(n) for n in range(1, 5)]
    model, _ = model_factory(lambda data: _pr_answer(data, dirty_ids={sources[0]["id"]}))
    events = []
    result = query.extract_pr_cards_v2(
        "调度预算", sources, model, Deadline(60), routing=routing, on_progress=events.append
    )
    counts = [event["prsCoreDone"] for event in events if "prsCoreDone" in event]
    assert counts and counts == sorted(counts)
    assert counts[-1] == len(result["prCards"]) == 3
    state = _workflow(None, None, routing)
    state.on_progress = events.append
    cumulative = {
        channel + suffix: 80
        for channel in ("papers", "prs")
        for suffix in ("Fetched", "Triaged", "CoreDone", "SecondaryDone", "Excluded")
    }
    state._emit_progress(**cumulative)
    state._emit_progress(**dict.fromkeys(cumulative, 0))
    session = PRSession(state)
    session._finish_pr()
    assert all(events[-1][key] == 80 for key in cumulative)
    assert events[-1]["stage"] == "finish_pr"


@pytest.mark.parametrize("prior_reason", [None, "hard_time_limit"])
def test_live_blockers_finish_preserves_outer_hard_limit_with_expired_short_stage(
    routing, prior_reason
):
    state = _workflow(None, None, routing)
    session = PRSession(state)
    if prior_reason:
        session.abort(prior_reason)
    state.deadline = Deadline(120)
    state.deadline.expires = 0
    session._finish_pr()
    assert session.stop_reason == state.stop_reason == (prior_reason or "deadline")
    assert state.retrieval_coverage.verification_complete is False


def test_live_blockers_expired_finish_builds_one_shared_ascend_index(monkeypatch, routing):
    state = _workflow(None, None, routing)
    secondary = [_pr(n) for n in range(1, 1001)]
    state.pull_requests = secondary + [_pr(n, repository=ASCEND) for n in range(1, 1601)]
    session = PRSession(state)
    session._secondary_targets = secondary
    session._triage_decisions = {row["id"]: {"relevance": "related"} for row in state.pull_requests}
    state.deadline.expires = 0
    original_build = query.build_ascend_signal_index
    builds = []

    def build(rows):
        builds.append(len(rows))
        return original_build(rows)

    monkeypatch.setattr(query, "build_ascend_signal_index", build)
    started = time.perf_counter()
    session._finish_pr()
    elapsed = time.perf_counter() - started
    assert builds == [2600]
    assert len(session.secondary_prs) == len(session.verification_issues) == 1000
    assert all(item.check_status == "unchecked_limit" for item in session.secondary_prs)
    assert session.stop_reason == "deadline"
    assert elapsed < 1.0, f"Expired indexed finish took {elapsed:.3f}s"


def test_p0_monthly_prefilter_rejects_generic_signals_without_topic_overlap(monkeypatch):
    monkeypatch.setattr(query, "run_structured", lambda *a, **k: pytest.fail("no model needed"))
    titles = [
        "[Perf] Optimize MoE kernel",
        "[V1] Scheduler cleanup for speculative decode",
        "[KV Cache] Fix FP8 memory allocation",
        "[Ascend] Improve ACLGraph runtime",
        "[Model] Add NewModel-7B",
        "[ROCm] Fix attention kernel",
        "[Docs] Explain scheduling",
        "[CI] Update kernel tests",
        "[Test] Check cache eviction",
        "[Chore] Update runtime",
        "Merge branch main",
        "Revert scheduler change",
        "[Kernel] Improve CUDA graph replay",
        "[Scheduler] Improve request bookkeeping",
        "[TPU] Optimize matrix multiplication",
        "[CPU] Improve batching",
        "[XPU] Fix memory use",
        "[Neuron] Enable model loading",
        "[HPU] Fix runtime startup",
        "[Lint] Format graph code",
        "[Build] Update CUDA version",
        "[Release] Update package metadata",
        "[Typing] Annotate cache entries",
        "Bump dependency version",
        "Fix typo in scheduler comments",
        "[Perf] Optimize quantization",
        "[V1] Fix async worker shutdown",
        "[KV Cache] Improve tensor allocation",
        "[Ascend] Improve collective communication",
        "[Kernel] Optimize attention masks",
        "[Model] Add embedding weights",
        "[Perf] Improve parallel decode",
        "[Scheduler] Handle cancelled requests",
        "[V1] Fix engine configuration",
    ]
    noise = [
        {
            **_pr(i, repository=ASCEND if i % 2 else CORE, summary="Runtime performance cleanup."),
            "title": title,
            "labels": ["performance", "runtime"],
        }
        for i, title in enumerate(titles, 1)
    ]
    genuine = [
        {**_pr(i + 100, summary=body), "title": title}
        for i, (title, body) in enumerate(
            [
                ("[V1] Enable chunked prefill", "Separate long prompts into chunks."),
                ("[Ascend] Fix chunked_prefill batching", "Bound prompt work."),
                ("[Scheduler] Tune chunked-prefill budget", "Retain decode progress."),
                ("Fix prefill queue with chunked execution", "Keep admission fair."),
                ("[Perf] Improve prompt admission", "This implements chunked prefill."),
                ("[Ascend] Honor enable_chunked_prefill", "Handle the configured policy."),
            ]
        )
    ]
    plan = QueryPlan(
        vllm_recent_queries=["chunked prefill"],
        vllm_historical_queries=["enable_chunked_prefill"],
        ascend_queries=["chunked prefill"],
        academic_classic_queries=["MoE kernel FP8 quantization"],
        academic_recent_queries=["parallel decode CUDA graph"],
        accepted_venue_queries=["ACLGraph runtime"],
        sub_questions=["How does embedding attention improve memory allocation?"],
        focus_dimensions=["latency", "performance"],
        target_hardware=["ROCm", "TPU", "CPU"],
    )
    kept, excluded = pr_evidence.prefilter_pr_candidates(
        noise + genuine, query="vLLM Ascend chunked prefill 调度优化", query_plan=plan
    )
    assert len(noise + genuine) == 40 and len(excluded) >= 32
    assert {row["id"] for row in kept} == {row["id"] for row in genuine}
    assert all(item.reason_code == "deterministic_prefilter" for item in excluded)
    matcher = pr_evidence._extract_topic_matcher("chunked prefill", plan)
    assert not matcher.all_words & {"moe", "fp8", "quantization", "embedding", "rocm"}


@pytest.mark.parametrize(
    "topic,positive,negative",
    [
        ("prefix caching", "[V1] prefix_caching policy", "[V1] cache memory cleanup"),
        ("speculative decoding", "Improve decoding with speculative execution", "Decode speed"),
        ("cache migration", "Fix cache-migration handoff", "Fix cache allocation"),
        ("前缀缓存", "Improve prefix caching", "Improve scheduler latency"),
        ("准入控制", "Improve admission control", "Improve runtime"),
        ("fairness", "Fix fairness accounting", "Fix unfairness accounting"),
        ("scheduler", "Fix scheduler bookkeeping", "Fix GPU allocation"),
    ],
)
def test_p0_topic_matching_is_general_and_token_bounded(topic, positive, negative):
    matcher = pr_evidence._extract_topic_matcher(topic)
    assert pr_evidence._topic_mechanism_hit(positive, [], "", matcher)
    assert not pr_evidence._topic_mechanism_hit(negative, [], "", matcher)
    assert not pr_evidence._topic_mechanism_hit(
        "Unrelated work", [], "x" * 1001 + positive, matcher
    )


def test_p0_generic_matcher_fallback_requires_distinct_words():
    matcher = pr_evidence._TopicMatcher(all_words={"prefill", "scheduler"})
    assert pr_evidence._topic_mechanism_hit("prefill scheduler", [], "", matcher)
    assert pr_evidence._topic_mechanism_hit("prefill", [], "scheduler", matcher)
    assert not pr_evidence._topic_mechanism_hit("scheduler", [], "scheduler", matcher)
    assert not pr_evidence._topic_mechanism_hit("other", [], "prefill scheduler", matcher)


@pytest.mark.parametrize("limit,sort", [(None, ""), (12, "updated")])
def test_p0_recent_search_uses_relevance_and_focused_expressions(monkeypatch, limit, sort):
    calls = []

    def search(client, expression, **kwargs):
        calls.append((expression, kwargs))
        return {"items": [_github_item(1)], "total_count": 1, "incomplete_results": False}

    monkeypatch.setattr(query, "_github_search_v2", search)
    query._search_engineering_track(
        None,
        CORE,
        ["scheduler prefill", "cache memory", "chunked prefill", "fairness"],
        token="",
        deadline=Deadline(30),
        limit=limit,
        window_start=START,
        end=END,
    )
    assert calls and all(options["sort"] == sort for _, options in calls)
    if limit is None:
        assert all(
            '"chunked prefill"' in expression or "fairness" in expression for expression, _ in calls
        )
        assert all(
            options["max_pages"] == 5 and options["stop_on_tail_decay"] for _, options in calls
        )


def _p0_payload(payload):
    return _task({"messages": [{}, {"content": payload}]})


@pytest.mark.parametrize("paper,count", [(False, 500), (True, 100)])
def test_p0_triage_payload_is_bounded_by_batch_not_pool(monkeypatch, paper, count):
    rows = [_paper(i) if paper else _pr(i) for i in range(count)]
    for i, row in enumerate(rows):
        row["summary"] = ("研究摘要" * 1500) if paper else "runtime work " * 400
        if not paper:
            row["body"] = row["summary"]
            row["labels"] = ["performance", {"name": "runtime"}]
            row["changedFiles"] = row["fileSummary"] = "unknown"
    calls, budgets = [], []

    class RecordingDeadline(Deadline):
        def budget(self, name, seconds, tokens):
            budgets.append((name, seconds))
            return super().budget(name, seconds, tokens)

    def answer(role, prompt, payload, schema, budget, **kwargs):
        data = _p0_payload(payload)
        calls.append(data)
        assert "catalog" not in data and "plan" not in data
        batch = data["papers" if paper else "pull_requests"]
        assert len(batch) <= (10 if paper else 12)
        for row in batch:
            assert len(row["summary" if paper else "excerpt"]) <= (1200 if paper else 700)
            if not paper:
                assert row["labels"] == ["performance", "runtime"]
                assert "changedFiles" not in row and "fileSummary" not in row
        if not paper:
            assert len(json.dumps(data, ensure_ascii=False).encode("utf-8")) < 18000
        return schema(
            decisions=[
                {
                    "sourceId": row["sourceId" if paper else "id"],
                    "relevance": "related",
                    "reason": "摘要仅作背景参考。",
                }
                for row in batch
            ]
        )

    module = paper_search if paper else query
    monkeypatch.setattr(module, "run_structured", answer)
    deadline = RecordingDeadline(120)
    if paper:
        plan = _plan().model_copy(
            update={
                "focus_dimensions": [f"维度{i}" for i in range(10)],
                "sub_questions": [f"问题{i}" for i in range(10)],
            }
        )
        result = paper_search.triage_papers_v2("token scheduling", plan, rows, object(), deadline)
        assert all(row["triageMethod"] == "llm" for row in result)
        assert all(len(data["focusDimensions"]) == len(data["subQuestions"]) == 5 for data in calls)
    else:
        result = query.triage_prs_v2("token scheduling", rows, object(), deadline)
        assert len(result["related"]) == count and not result["pending"]
    assert sum(len(data["papers" if paper else "pull_requests"]) for data in calls) == count
    assert budgets and all(seconds == 60 for _, seconds in budgets)


def test_p0_paper_triage_keeps_partial_results_and_retries_missing_only(monkeypatch):
    papers = [_paper(i) for i in range(10)]
    calls = []

    def answer(role, prompt, payload, schema, budget, **kwargs):
        rows = _p0_payload(payload)["papers"]
        ids = [row["sourceId"] for row in rows]
        calls.append(ids)
        if len(rows) == 10:
            rows = rows[:2]  # A valid partial reply must survive subsequent failures.
        elif len(rows) == 4:
            raise ValueError("malformed batch")
        elif ids == [papers[-1]["id"]]:
            raise TimeoutError("slow singleton")
        return schema(
            decisions=[
                {"sourceId": row["sourceId"], "relevance": "direct", "reason": "直接研究调度机制。"}
                for row in rows
            ]
        )

    monkeypatch.setattr(paper_search, "run_structured", answer)
    result = paper_search.triage_papers_v2("scheduling", _plan(), papers, object(), Deadline(120))
    assert [len(batch) for batch in calls] == [10, 4, 4] + [1] * 8
    assert all(papers[0]["id"] not in batch and papers[1]["id"] not in batch for batch in calls[1:])
    assert all(row["triageMethod"] == "llm" for row in result[:-1])
    assert result[-1]["triageMethod"] == result[-1]["relevance"] == "pending"
    assert [row["sourceId"] for row in result] == [row["id"] for row in papers]


@pytest.mark.parametrize("schema", [paper_search._DecisionV2, query.PRTriageDecisionV2])
@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize(
    "impact,support,novelty,target,expected",
    [
        ("material", "partial", "independent", None, "supplement"),
        ("unclear", "direct", "independent", None, "supplement"),
        ("local", "direct", "independent", None, "supplement"),
        ("material", "direct", "unclear", None, "supplement"),
        ("material", "direct", "repeated", "peer", "merge"),
        ("material", "direct", "repeated", "source", "supplement"),
        ("material", None, None, None, "supplement"),
        ("material", "direct", "independent", None, "include"),
        (None, None, None, None, "include"),
    ],
)
def test_p0_strict_three_dimension_gate_preserves_legacy(
    schema, explicit, impact, support, novelty, target, expected
):
    decision = schema(
        sourceId="source",
        relevance="direct",
        reason="研究核心机制。",
        impact=impact,
        support=support,
        novelty=novelty,
        mergedInto=target,
        summary="该工作研究请求调度。",
        triageDecision="include" if explicit else None,
    )
    assert decision.triageDecision == expected and decision.summary


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize(
    "variant", ["missing_quote", "paraphrase", "two_sentences", "alias", "note", "reason"]
)
def test_p0_secondary_triage_summaries_skip_all_verification_calls(
    monkeypatch, routing, paper, variant
):
    from sage_vllm_daily.topics import paper_session

    row = _paper() if paper else _pr()
    summary = "该工作分离预填充预算与请求准入，以维持解码请求进度。"
    decision = {
        "triageDecision": "supplement",
        "reason": "仅作调度机制的补充参考。",
        "oneLineSummary": summary,
    }
    if variant == "paraphrase":
        decision["quoteExcerpt"] = "The scheduler preserves decoding progress."
    elif variant == "two_sentences":
        decision["oneLineSummary"] = "该工作分离预填充预算与请求准入。该机制用于维持解码请求进度。"
    elif variant == "alias":
        decision["summary"] = decision.pop("oneLineSummary")
    elif variant in {"note", "reason"}:
        decision.pop("oneLineSummary")
        decision["oneLineNote" if variant == "note" else "reason"] = summary
    row["triage"] = decision
    state = _workflow(None, None, routing, plan=_plan())
    state.channel = "agent"
    monkeypatch.setattr(
        query, "verify_secondary_prs_parallel", lambda *a, **k: pytest.fail("redundant PR call")
    )
    monkeypatch.setattr(
        paper_session,
        "verify_secondary_papers_parallel",
        lambda *a, **k: pytest.fail("redundant paper call"),
    )
    if paper:
        monkeypatch.setattr(paper_session, "read_paper_cards_parallel", lambda *a, **k: ([], []))
        session = PaperSession(state, state.deadline)
        session._secondary_targets = [row]
        session._read_targets = []
        assert session._assemble_paper_card() == "review_paper_card"
        items = session.secondary_papers
    else:
        state.pull_requests = [row]
        session = PRSession(state)
        items, issues, diagnostics = session._verify_secondary_targets([row])
        assert not issues and not diagnostics
    assert len(items) == 1 and items[0].check_status == "verified"
    ref = items[0].evidence_refs[0]
    assert ref.quote_excerpt in row["summary"] or ref.quote_excerpt in row["title"]
    assert len(ref.quote_excerpt) <= 360 and ref.source_id == row["id"]


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize(
    "unsafe",
    [
        "该工作将吞吐量提升至每秒 998877 个令牌。",
        "该工作在 vllm/v1/worker.py 中修改调度流程。",
        "该工作依据 B003 调整调度流程。",
        "相关性依据见初筛理由。",
        "该工作调整调度。该机制保护解码。还需要继续测试。",
        "调度机制" * 60,
    ],
)
def test_p0_secondary_rejects_unsafe_or_oversized_prose(paper, unsafe):
    builder = (
        paper_reading.build_secondary_paper_from_triage
        if paper
        else query.build_secondary_pr_from_triage
    )
    assert (
        builder(
            _paper() if paper else _pr(), {"triageDecision": "supplement", "oneLineSummary": unsafe}
        )
        is None
    )


@pytest.mark.parametrize(
    "channel,severe,hard,expected",
    [
        ("agent", True, False, "finish_papers"),
        ("agent", False, True, "revise_paper_card"),
        ("human", False, False, "finish_papers"),
        ("human", True, False, "revise_paper_card"),
    ],
)
def test_p0_style_only_compaction_skips_reader_revision(routing, channel, severe, hard, expected):
    card = _v25_paper_card()
    card.method.key_idea = "将请求准入与工作预算分开。" + "保护解码进度并减少调度等待" * (
        12 if severe else 7
    )
    card.effects_and_limits.engineering_applicability = (
        "迁移前应核对设备接口。" + "根据平台能力验证执行路径" * (12 if severe else 7)
    )
    if hard:
        card.evidence_refs = []
    state = _workflow(None, None, routing, plan=_plan())
    state.channel = channel
    session = PaperSession(state, Deadline(60))
    session.paper_cards = [card]
    assert bool(session._card_hard_issues(card)) == hard
    assert session._review_paper_card() == "route_paper_card"
    assert session._route_paper_card() == expected
    if expected == "finish_papers":
        assert session.paper_cards == [card] and session._revisions == 0
        assert len(card.method.key_idea) <= 100
        assert len(card.effects_and_limits.engineering_applicability) <= 85
        assert any(check.get("retainedWithWarnings") for check in session.review_receipt["checks"])


def test_p0_reading_failure_still_requires_revision_on_agent_channel(routing):
    card = _v25_paper_card()
    state = _workflow(None, None, routing, plan=_plan())
    state.channel = "agent"
    session = PaperSession(state, Deadline(60))
    session.paper_cards = [card]
    session._reading_failures[card.paper_id] = ["原文读取结果需要修复。"]
    assert session._card_hard_issues(card) == []
    assert session._review_paper_card() == "route_paper_card"
    assert session._route_paper_card() == "revise_paper_card"
    assert card.paper_id not in session._retained_soft_ids


def test_p0_paper_prefilter_ignores_planner_boilerplate_and_keeps_all_years():
    papers = [
        {**_paper(i), "publishedAt": f"{year}-01-01T00:00:00Z"}
        for i, year in enumerate((2023, 2024, 2025, 2026))
    ]
    noise = {
        **_paper(99),
        "title": "Policy reform",
        "summary": "Agricultural governance.",
        "arxivId": None,
    }
    plan = QueryPlan(
        academic_recent_queries=["token scheduling"],
        sub_questions=["agricultural governance"],
        focus_dimensions=["policy reform"],
    )
    kept, excluded = paper_search.prefilter_paper_candidates(
        papers + [noise], query="token scheduling", query_plan=plan
    )
    assert kept == papers and [item.source_id for item in excluded] == [noise["id"]]
