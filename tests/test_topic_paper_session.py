"""V2 paper feedback: concurrent cards, source boundaries and native SAGE handoff."""

import html
import json
import os
import re
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from threading import Barrier, Lock, get_ident
from types import SimpleNamespace

import httpx
import pytest
from test_topic_pr_repair import review as pr_review
from test_topic_pr_repair import source as pr_source
from test_topic_pr_repair import workflow as pr_workflow

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import feedback_controller, paper_fulltext, paper_search, paper_session
from sage_vllm_daily.topics.agent_runtime import ACTION_NODES, GRAPH_VERSION, run_research_graph
from sage_vllm_daily.topics.feedback_controller import ResearchController
from sage_vllm_daily.topics.paper_reading import CARD_V2_PROMPT, build_paper_reading_context
from sage_vllm_daily.topics.paper_session import (
    MAX_FULL_TEXTS,
    PAPER_ACTIONS,
    TARGET_FULL_TEXTS,
    PaperSession,
)
from sage_vllm_daily.topics.report_schema import (
    PaperReadingCard,
    PRProgressCard,
    QueryPlan,
    RetrievalCoverageSummary,
    UnreadPaperIndexItem,
    validate_card_prose,
)
from sage_vllm_daily.topics.verification import Deadline

START = datetime(2026, 11, 1, tzinfo=timezone.utc)
END = datetime(2026, 11, 24, tzinfo=timezone.utc)
QUOTES = [
    "Repeated host-side dispatch is a source of inference overhead.",
    "The runtime captures a fixed execution graph and replays its schedule.",
    "The reported comparison uses fixed-shape workloads on the B200 GPU.",
    "Dynamic shapes and other accelerator families were not evaluated.",
]


@pytest.fixture(autouse=True)
def offline_environment(monkeypatch):
    for name in tuple(os.environ):
        if name.startswith(("RESEARCH_", "SAGE_DAILY_", "LONGCAT_")):
            monkeypatch.delenv(name, raising=False)

    def forbidden(*args, **kwargs):
        pytest.fail("Paper session tests must use offline transports and explicit credentials")

    monkeypatch.setattr("sage_vllm_daily.agents.harness.personal_api_key", forbidden)


def plan():
    return QueryPlan(
        original_query="ACL Graph",
        academic_recent_queries=["graph replay", "inference graph capture"],
        academic_classic_queries=["execution graph replay", "graph execution systems"],
        vllm_historical_queries=["repo:vllm-project/vllm graph replay"],
        vllm_recent_queries=["repo:vllm-project/vllm graph capture"],
        ascend_queries=["repo:vllm-project/vllm-ascend graph replay"],
        focus_dimensions=["latency", "hardware portability"],
        sub_questions=["Which replay assumptions require device validation?"],
        requires_ascend_analysis=True,
        target_hardware=["Ascend NPU"],
    )


def metadata(number=1, *, period="background"):
    base = f"{'2611' if period == 'recent' else '2401'}.{10000 + number}"
    return {
        "id": "arxiv-" + base,
        "arxivId": base,
        "version": "v2",
        "title": f"Replaying execution graphs for accelerator inference {number}",
        "authors": ["Fixture Author"],
        "url": f"https://arxiv.org/abs/{base}v2",
        "pdfUrl": f"https://arxiv.org/pdf/{base}v2.pdf",
        "publishedAt": "2026-11-10T00:00:00Z" if period == "recent" else "2024-01-10T00:00:00Z",
        "updatedAt": "2026-11-20T00:00:00Z",
        "summary": "Graph replay reuses the execution schedule for fixed-shape inference.",
        "period": period,
        "metadataVerified": True,
        "evidenceLevel": "arXiv abstract",
        "venueOrYear": "arXiv 2026" if period == "recent" else "SOSP 2024",
        "citationCount": 10 + number,
    }


PAPER = metadata()


def fulltext(paper=None, **changes):
    paper = paper or PAPER
    return {
        "status": "available",
        "coverage": "complete",
        "identityVerified": True,
        "format": "html",
        "blocks": [
            {
                "id": f"{paper['arxivId']}v2:block-{index}",
                "page": index,
                "section": section,
                "text": quote,
            }
            for index, (section, quote) in enumerate(
                zip(("Introduction", "Method", "Evaluation", "Limitations"), QUOTES, strict=True),
                1,
            )
        ],
        "visualLimitations": ["Figures were not visually verified."],
        **changes,
    }


def state(model=None, client=None):
    notifications = []
    return SimpleNamespace(
        query="ACL Graph",
        model=model,
        client=client,
        start=START,
        end=END,
        coverage={"sources": []},
        papers=[],
        pull_requests=[],
        notifications=notifications,
        _notify=notifications.append,
    )


def task(payload):
    value = payload["messages"][1]["content"]
    for _ in range(4):
        value = html.unescape(value)
    return json.JSONDecoder().raw_decode(value[value.index("{") :])[0]


def reply(value):
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {"role": "assistant", "content": json.dumps(value)},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 30, "completion_tokens": 30, "total_tokens": 60},
        },
    )


@contextmanager
def model_client(answer):
    calls, lock = [], Lock()

    def handler(request):
        payload = json.loads(request.content)
        data = task(payload)
        with lock:
            calls.append({"prompt": payload["messages"][0]["content"], "data": data})
        result = answer(data)
        return result if isinstance(result, httpx.Response) else reply(result)

    with LLMClient(
        ModelConfig(base_url="https://model.invalid/v1", model="fixture-v2-reader"),
        api_key="offline-paper-session-key",
        transport=httpx.MockTransport(handler),
    ) as model:
        yield model, calls


def card_data(paper, refs, *, depth="fulltext"):
    return {
        "paper_id": paper.get("paper_id", paper.get("id")),
        "arxiv_id": paper.get("arxiv_id", paper.get("arxivId")),
        "title": paper["title"],
        "venue_or_year": paper.get("venue_or_year", paper.get("venueOrYear", "arXiv 2024")),
        "url": paper.get("url"),
        "authors": paper.get("authors", []),
        "read_depth": depth,
        "route_id": "graph-replay",
        "vllm_relation": "可对照 vLLM 的图捕获与重放接口，合并状态仍需工程证据。",
        "ascend_relevance": "需核对 Ascend NPU 的 CANN 图接口、内存布局和动态形状支持。",
        "problem": {
            "scenario": "固定形状推理存在重复主机派发。",
            "existing_gap": "逐次派发不能复用已有执行计划。",
            "impact": "重复派发增加请求等待和调度开销。",
        },
        "method": {
            "key_idea": "捕获执行计划并复用调度顺序。",
            "concrete_design": "固定输入布局，分别执行图捕获和重放。",
        },
        "effects_and_limits": {
            "performance_summary": "作者讨论减少派发开销，未在此给出通用加速比。",
            "experimental_conditions": "固定形状负载，使用 B200 GPU。",
            "limitations": "动态形状及其他设备尚未评估，图表未做视觉核查。",
        },
        "evidence_refs": refs,
    }


def card_response(data):
    passages = re.findall(r"\[(\d+)\] ([^\n]+)\n(.*?)(?=\n\n\[\d+\] |\Z)", data["passages"], re.S)
    refs = [
        {
            "ref_id": f"draft-{tag}",
            "block_id": tag,
            "section": section,
            "quote_excerpt": text[:300],
        }
        for tag, section, text in passages
    ]
    return card_data(data["paper"], refs, depth=data["read_depth"])


def reading_card(paper):
    return PaperReadingCard.model_validate(
        card_data(
            paper,
            [
                {
                    "ref_id": paper["id"] + ":evidence",
                    "source_id": paper["id"],
                    "source_url": paper["url"],
                    "block_id": paper["fullText"]["blocks"][1]["id"],
                    "section": "Method",
                    "quote_excerpt": QUOTES[1],
                }
            ],
        )
    )


def simple_search(monkeypatch, papers=None, *, document=None, failed_ids=(), patch_plan=True):
    catalog = deepcopy([PAPER] if papers is None else papers)
    observed = SimpleNamespace(plans=[], searches=[], supplements=[], fetches=[], triages=[])

    def planner(query_text, model, deadline, **kwargs):
        observed.plans.append(query_text)
        return plan()

    def search(period, query_plan):
        found = [deepcopy(p) for p in catalog if (p["period"] == "recent") == (period == "recent")]
        observed.searches.append(period)
        terms = (
            query_plan.academic_recent_queries
            if period == "recent"
            else query_plan.academic_classic_queries
        )
        return found, [
            {
                "source": "arXiv" if period == "recent" else "OpenAlex",
                "period": period,
                "status": "complete",
                "returned": len(found),
                "querySpec": {"groups": [[terms[0]]]},
            }
        ]

    def triage(query_text, query_plan, papers, model, deadline, **kwargs):
        observed.triages.append([p["id"] for p in papers])
        return [
            {
                "sourceId": p["id"],
                "relevance": "excluded" if p.get("excluded") else "direct",
                "reason": "同名缩写实际指语言标注，应排除。"
                if p.get("excluded")
                else "执行图重放机制相关。",
                "priority": 5 if p.get("excluded") else 1,
                "routeHint": "graph-replay",
                "oneLineNote": "可对照执行图重放的条件与限制。",
            }
            for p in papers
        ]

    def supplement(client, spec, start, end, period, deadline):
        observed.supplements.append(spec)
        return [], {
            "source": "arXiv",
            "period": period,
            "status": "complete",
            "returned": 0,
            "querySpec": spec,
        }

    def fetch(client, paper, deadline, **kwargs):
        observed.fetches.append(paper["id"])
        if paper["id"] in failed_ids:
            return fulltext(paper, status="unavailable", coverage="none", blocks=[])
        return deepcopy(document) if document is not None else fulltext(paper)

    def venue_metadata(request):
        if request.url.host == "api.crossref.org":
            return httpx.Response(200, json={"message": {"items": []}})
        assert request.url.host == "api.openalex.org"
        assert "primary_location.source.type:conference|journal" in request.url.params["filter"]
        return httpx.Response(200, json={"results": []})

    def offline_metadata(fetch, *args, **kwargs):
        with httpx.Client(transport=httpx.MockTransport(venue_metadata)) as client:
            return fetch(client, *args, **kwargs)

    monkeypatch.setattr(
        paper_session,
        "search_accepted_venue_papers",
        lambda client, *args, **kwargs: offline_metadata(
            paper_search.search_accepted_venue_papers, *args, **kwargs
        ),
    )
    monkeypatch.setattr(
        paper_session,
        "enrich_papers_with_crossref_venue",
        lambda client, *args, **kwargs: offline_metadata(
            paper_search.enrich_papers_with_crossref_venue, *args, **kwargs
        ),
    )

    if patch_plan:
        monkeypatch.setattr(paper_session, "plan_research_query", planner)
    monkeypatch.setattr(
        paper_session, "search_recent_papers_v2", lambda client, plan, *args: search("recent", plan)
    )
    monkeypatch.setattr(
        paper_session,
        "search_classic_papers",
        lambda client, plan, *args: search("background", plan),
    )
    monkeypatch.setattr(paper_session, "triage_papers_v2", triage)
    monkeypatch.setattr(paper_session, "search_papers", supplement)
    # Keep real parallel fetching, reserve backfill and attachment of failed documents.
    monkeypatch.setattr(paper_fulltext, "fetch_paper_full_text_v2", fetch)
    return observed


def drive(session, *, until="collect_evidence"):
    actions = []
    while session.next_action != until:
        assert len(actions) < 40, "Paper work must make a bounded handoff"
        action = session.next_action
        actions.append(action)
        session.step(action)
    return actions


def run_paper_graph(session):
    class PaperOnlyController:
        initial_action = session.next_action
        result = None

        def guard(self, action):
            if action not in {"complete", "route_paper_card", "finish_papers"}:
                if not session.deadline.remaining:
                    return session.abort("deadline")
            return action

        def step(self, action):
            following = session.step(action)
            if action == "finish_papers":
                self.result = session.workflow.papers
                return "complete"
            return following

    return run_research_graph(PaperOnlyController(), [session.workflow.query])


def assert_native_runtime(runtime):
    assert GRAPH_VERSION == "sage-research-report-v2.5-venue-feedback-v5"
    assert len(ACTION_NODES) == 34
    assert sum("action" in node for node in runtime["topology"]["nodes"]) == 34
    assert runtime["engine"] == "sage-local" and runtime["nativeFeedback"] is True
    assert runtime["visits"]["CaptureResearch"] == 1
    assert runtime["visits"].get("ReadPaperChunk", 0) == 0
    assert runtime["visits"].get("DraftPaperFinding", 0) == 0


def test_exact_fifteen_actions_and_controller_partition():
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
    assert TARGET_FULL_TEXTS == 6 and MAX_FULL_TEXTS == 8
    assert feedback_controller.PAPER_ACTIONS == PAPER_ACTIONS
    assert not PAPER_ACTIONS & (feedback_controller.PR_ACTIONS | feedback_controller.READER_ACTIONS)
    assert not {"read_paper_chunk", "draft_paper_finding"} & PAPER_ACTIONS


@pytest.mark.parametrize(
    "action", ["assemble_paper_card", "read_paper_chunk", "draft_paper_finding"]
)
def test_steps_reject_out_of_order_or_removed_actions(action):
    session = PaperSession(state(), Deadline(60))
    with pytest.raises(ValueError, match="pending"):
        session.step(action)
    assert session.next_action == "plan_paper_search" and session.paper_cards == []


@pytest.mark.parametrize("assembled", [False, True])
def test_abort_defers_finalization_and_never_approves_invalid_partial_cards(monkeypatch, assembled):
    simple_search(monkeypatch)
    with model_client(card_response) as (model, _):
        session = PaperSession(state(model), Deadline(90))
        if assembled:
            drive(session, until="review_paper_card")
            session.paper_cards[0].evidence_refs = []
        assert session.abort("bounded_exit") == "finish_papers"
        assert session.coverage["stopReason"] == "bounded_exit"
        assert (
            "background" not in session.coverage and session.review_receipt["status"] != "approved"
        )
        assert session.step("finish_papers") == "collect_evidence"
    assert session.paper_cards == [] and session.review_receipt["status"] == "unavailable"
    assert all("readingCard" not in p for p in session.workflow.papers)


@pytest.mark.parametrize("pending", ["plan_paper_search", "assemble_paper_card"])
def test_expired_session_step_records_deadline_and_finalizes_without_reading(monkeypatch, pending):
    observed = simple_search(monkeypatch)
    with model_client(card_response) as (model, calls):
        session = PaperSession(state(model), Deadline(100), uncapped=False)
        drive(session, until=pending)
        session.deadline.expires = 0
        assert session.step(pending) == "finish_papers"
        assert session.coverage["stopReason"] == "deadline"
        assert session.coverage["diagnostics"]
        assert session.step("finish_papers") == "collect_evidence"
    assert calls == [] and session.paper_cards == []
    assert session.review_receipt["status"] == "unavailable"
    assert all("readingCard" not in p for p in session.workflow.papers)
    if pending == "plan_paper_search":
        assert observed.plans == observed.fetches == []


def test_concurrent_cards_follow_order_and_keep_periods_metadata_and_original_evidence(monkeypatch):
    papers = [metadata(1), metadata(2, period="recent"), metadata(3)]
    observed = simple_search(monkeypatch, papers)
    barrier, threads, lock = Barrier(3, timeout=5), set(), Lock()

    def answer(data):
        with lock:
            threads.add(get_ident())
        barrier.wait()
        return card_response(data)

    with model_client(answer) as (model, calls):
        session = PaperSession(state(model), Deadline(120))
        actions = drive(session)
    assert actions == [
        "plan_paper_search",
        "search_recent_papers",
        "search_accepted_venue_papers",
        "search_background_papers",
        "triage_papers",
        "assess_paper_coverage",
        "select_paper_full_texts",
        "fetch_paper_full_text",
        "assemble_paper_card",
        "review_paper_card",
        "route_paper_card",
        "finish_papers",
    ]
    assert len(threads) == len(calls) == len(session.paper_cards) == 3
    assert all(CARD_V2_PROMPT in call["prompt"] for call in calls)
    assert observed.searches == ["recent", "background"]
    originals = {p["id"]: p for p in papers}
    for paper in session.workflow.papers:
        for key in ("period", "publishedAt", "updatedAt", "version", "metadataVerified"):
            assert paper[key] == originals[paper["id"]][key]
        assert paper["readingCard"]["status"] == "approved"
        assert paper["readingCard"]["accessLevel"] == "full_text_read"
        assert paper["evidenceText"] == "\n\n".join(QUOTES)
        assert all(segment["text"] in QUOTES for segment in paper["evidenceSegments"])
    assert all(
        c.read_depth == "fulltext" and validate_card_prose(c) == [] for c in session.paper_cards
    )
    assert session.coverage["status"] == "complete" and session._revisions == 0
    assert session.review_receipt["status"] == "approved"
    assert all(check["approved"] for check in session.review_receipt["checks"])


@pytest.mark.parametrize(
    "document",
    [
        fulltext(blocks=[]),
        fulltext(coverage="partial"),
        fulltext(status="unavailable", coverage="none", blocks=[]),
        fulltext(identityVerified=False),
    ],
    ids=["empty", "partial", "unavailable", "unverified"],
)
@pytest.mark.parametrize("period", ["recent", "background"])
def test_fetch_availability_alone_cannot_claim_full_text_read(monkeypatch, document, period):
    simple_search(monkeypatch, [metadata(period=period)], document=document)

    def answer(data):
        result = card_response(data)
        result["read_depth"] = "fulltext"  # A model cannot upgrade the captured access level.
        return result

    with model_client(answer) as (model, calls):
        session = PaperSession(state(model), Deadline(100))
        drive(session)
    assert all(call["data"]["read_depth"] == "abstract_only" for call in calls)
    assert all(card.read_depth == "abstract_only" for card in session.paper_cards)
    assert session.retrieval_coverage.fulltext_read_count == 0
    assert session.review_receipt["fullTextReadCount"] == 0
    assert session.coverage[period]["fullTextRead"] == 0
    for paper in session.workflow.papers:
        assert paper.get("readingCard", {}).get("accessLevel") != "full_text_read"
        assert paper["fullText"].get("readStatus") != "full_text_read"


def test_failed_selected_fulltexts_backfill_from_reserves_to_six(monkeypatch):
    papers = [metadata(n, period="recent" if n % 2 else "background") for n in range(1, 9)]
    failed = set()
    observed = simple_search(monkeypatch, papers, failed_ids=failed)
    with model_client(card_response) as (model, _):
        session = PaperSession(state(model), Deadline(120), uncapped=False)
        drive(session, until="fetch_paper_full_text")
        selected = set(session.coverage["selectedFullTextIds"])
        failed.update(p["id"] for p in session._selected[:2])
        reserve_ids = {p["id"] for p in session._reserve}
        assert len(selected) == TARGET_FULL_TEXTS and len(reserve_ids) == 2
        drive(session)
    assert len(observed.fetches) == len(set(observed.fetches)) == 8
    assert reserve_ids <= set(observed.fetches)
    assert {c.paper_id for c in session.paper_cards} == {p["id"] for p in papers} - failed
    assert all(c.read_depth == "fulltext" for c in session.paper_cards)
    assert session.retrieval_coverage.fulltext_read_count == TARGET_FULL_TEXTS
    assert {item.paper_id for item in session.unread_papers} == failed
    assert set(session.coverage["attemptedFullTextIds"]) == set(observed.fetches)


def test_foundational_classics_fall_back_to_abstracts_when_fewer_than_three_fulltexts(monkeypatch):
    papers = [metadata(1), metadata(2), metadata(3, period="recent")]
    failed = {p["id"] for p in papers[:2]}
    simple_search(monkeypatch, papers, failed_ids=failed)
    with model_client(card_response) as (model, _):
        session = PaperSession(state(model), Deadline(100), uncapped=False)
        drive(session)
    depths = {c.paper_id: c.read_depth for c in session.paper_cards}
    assert depths == {**dict.fromkeys(failed, "abstract_only"), papers[2]["id"]: "fulltext"}
    assert session.review_receipt["abstractOnlyCount"] == 2
    assert session.review_receipt["fullTextReadCount"] == 1
    for paper in session.workflow.papers:
        if paper["id"] in failed:
            assert paper["readingCard"]["accessLevel"] == "abstract_only"
            assert paper["evidenceText"] == paper["summary"]


def test_excluded_candidates_keep_metadata_and_reason_but_never_enter_read_or_unread_cards(
    monkeypatch,
):
    papers = [metadata(n, period="recent" if n % 2 else "classic") for n in range(1, 9)]
    for paper in papers:
        paper["summary"] = "An extremely long raw abstract is not narrative prose. " * 100
    excluded = {**metadata(99), "excluded": True, "title": "Language annotation at ACL"}
    observed = simple_search(monkeypatch, [*papers, excluded])
    with model_client(card_response) as (model, _):
        session = PaperSession(state(model), Deadline(120), uncapped=False)
        drive(session)
    assert excluded["id"] not in observed.fetches
    assert excluded["id"] not in session.coverage["selectedFullTextIds"]
    assert excluded["id"] not in {c.paper_id for c in session.paper_cards}
    assert excluded["id"] not in {item.paper_id for item in session.unread_paper_index}
    candidate = next(p for p in session.coverage["candidates"] if p["id"] == excluded["id"])
    for key in (
        "id",
        "arxivId",
        "title",
        "authors",
        "url",
        "period",
        "venueOrYear",
        "citationCount",
    ):
        assert candidate[key] == excluded[key]
    assert candidate["triage"]["relevance"] == "excluded"
    assert "语言标注" in candidate["triage"]["reason"] and "readingCard" not in candidate
    retained = next(p for p in session.papers if p["id"] == excluded["id"])
    assert retained["metadataVerified"] is True and retained["version"] == excluded["version"]
    assert excluded["id"] not in {p["id"] for p in session.workflow.papers}
    unread_ids = {p["id"] for p in papers} - {c.paper_id for c in session.paper_cards}
    assert len(unread_ids) == 2
    assert {item.paper_id for item in session.unread_papers} == unread_ids
    assert all(isinstance(item, UnreadPaperIndexItem) for item in session.unread_papers)
    assert all(len(item.one_line_note) <= 160 for item in session.unread_papers)
    serialized = json.dumps([item.model_dump() for item in session.unread_papers])
    assert "summary" not in serialized and papers[0]["summary"][:200] not in serialized
    assert all("raw abstract" not in c.model_dump_json() for c in session.paper_cards)


@pytest.mark.parametrize("accepted", [0, 1, 2])
def test_insufficient_accepted_papers_trigger_exactly_one_bounded_supplement(monkeypatch, accepted):
    observed = simple_search(monkeypatch, [metadata(n) for n in range(accepted)])
    session = PaperSession(state(), Deadline(100), uncapped=False)
    counts = Counter(drive(session))
    assert counts["plan_paper_supplement"] == counts["fetch_paper_supplement"] == 1
    assert counts["triage_papers"] == counts["assess_paper_coverage"] == 2
    assert len(session.coverage["supplementRounds"]) == 1
    supplement = session.coverage["supplementRounds"][0]
    assert supplement["round"] == 1 and supplement["reason"]
    assert 1 <= len(observed.supplements) <= 2
    arxiv_receipts = [row for row in supplement["queries"] if row["source"] == "arXiv"]
    assert [row["querySpec"] for row in arxiv_receipts] == observed.supplements
    extra_receipts = [row for row in supplement["queries"] if row["source"] != "arXiv"]
    assert len(extra_receipts) <= 4  # At most two queries across two bounded date windows.
    for receipt in extra_receipts:
        assert receipt["source"] == "OpenAlex"
        assert receipt["period"] == "recent" and receipt["track"] == "recent_fallback"
        assert receipt["dateField"] == "publication_date"
        assert START.date().isoformat() == receipt["requestedStartDate"]
        assert receipt["endDate"] == END.date().isoformat()
        assert 0 <= (END.date() - datetime.fromisoformat(receipt["startDate"]).date()).days <= 180
    triaged_ids = [paper_id for batch in observed.triages for paper_id in batch]
    assert len(triaged_ids) == len(set(triaged_ids)) == accepted
    assert session.next_action == "collect_evidence"


@pytest.mark.parametrize("failure", ["no_model", "http", "invalid_schema"])
def test_real_query_planner_fallback_produces_valid_plan_and_finishes(monkeypatch, failure):
    simple_search(monkeypatch, patch_plan=False)

    def answer(data):
        if "passages" in data:
            return card_response(data)
        return httpx.Response(503) if failure == "http" else {"legacyQueries": []}

    with model_client(answer) as (model, calls):
        session = PaperSession(state(None if failure == "no_model" else model), Deadline(100))
        drive(session)
    assert isinstance(session.query_plan, QueryPlan)
    assert QueryPlan.model_validate(session.query_plan.model_dump()) == session.query_plan
    assert session.query_plan.original_query == "ACL Graph"
    assert (
        session.query_plan.academic_recent_queries and session.query_plan.academic_classic_queries
    )
    assert session.query_plan.requires_ascend_analysis and session.query_plan.ascend_queries
    assert session.workflow.query_plan is session.query_plan
    assert len(session.coverage["supplementRounds"]) == 1
    assert session.next_action == "collect_evidence"
    if failure == "no_model":
        assert calls == []
        assert session.paper_cards[0].read_depth == "abstract_only"


def dirty_card(card, fault):
    card = card.model_copy(deep=True)
    if fault == "missing_evidence":
        card.evidence_refs = []
    else:
        card.method.key_idea = {
            "alias": "B003",
            "table": "|---|---|",
            "quote": card.evidence_refs[0].quote_excerpt,
            "blank": " ",
        }[fault]
    return card


@pytest.mark.parametrize("fault", ["alias", "table", "quote", "missing_evidence", "blank"])
@pytest.mark.parametrize("repair", [True, False])
def test_review_allows_one_revision_then_approves_clean_card_or_drops_it(
    monkeypatch, fault, repair
):
    simple_search(monkeypatch)

    def assemble(papers, *args, **kwargs):
        initial = dirty_card(reading_card(papers[0]), fault)
        assert PaperSession._card_issues(initial)
        if fault in {"alias", "table", "quote"}:
            assert validate_card_prose(initial)
        return [initial], []

    def answer(data):
        assert data["issues"]
        good = PaperReadingCard.model_validate(card_response(data))
        return (good if repair else dirty_card(good, fault)).model_dump()

    monkeypatch.setattr(paper_session, "read_paper_cards_parallel", assemble)
    with model_client(answer) as (model, calls):
        session = PaperSession(state(model), Deadline(120))
        actions = drive(session)
    assert session._revisions == Counter(actions)["revise_paper_card"] == len(calls) == 1
    assert Counter(actions)["review_paper_card"] == 2
    assert session.review_receipt["checks"][0]["approved"] is False
    if repair:
        assert len(session.paper_cards) == 1 and validate_card_prose(session.paper_cards[0]) == []
        assert session.review_receipt["checks"][-1]["approved"] is True
        assert session.review_receipt["status"] == "approved"
        assert session.workflow.papers[0]["readingCard"]["status"] == "approved"
    else:
        assert session.paper_cards == [] and session.review_receipt["status"] == "unavailable"
        assert all(not check["approved"] for check in session.review_receipt["checks"])
        assert "readingCard" not in session.workflow.papers[0]
        assert session.retrieval_coverage.fulltext_read_count == 0


@pytest.mark.parametrize("repair", [True, False])
def test_failed_cards_are_revised_in_parallel_without_rewriting_approved_neighbor(
    monkeypatch, repair
):
    papers = [metadata(n) for n in range(3)]
    simple_search(monkeypatch, papers)
    approved, barrier, threads, lock = [], Barrier(2, timeout=5), set(), Lock()

    def assemble(targets, *args, **kwargs):
        cards = [reading_card(p) for p in targets]
        approved.append(cards[-1])
        return [*(dirty_card(c, "missing_evidence") for c in cards[:-1]), cards[-1]], []

    def answer(data):
        assert data["issues"] and data["paper"]["paper_id"] != approved[0].paper_id
        with lock:
            threads.add(get_ident())
        barrier.wait()
        result = card_response(data)
        if not repair:
            result["evidence_refs"] = []
        return result

    monkeypatch.setattr(paper_session, "read_paper_cards_parallel", assemble)
    with model_client(answer) as (model, calls):
        session = PaperSession(state(model), Deadline(120))
        actions = drive(session)
    assert len(threads) == len(calls) == 2
    assert session._revisions == Counter(actions)["revise_paper_card"] == 1
    assert len(session.paper_cards) == (3 if repair else 1)
    assert next(c for c in session.paper_cards if c.paper_id == approved[0].paper_id) is approved[0]
    assert all(validate_card_prose(c) == [] for c in session.paper_cards)
    assert session.review_receipt["status"] == "approved"
    assert session.retrieval_coverage.fulltext_read_count == len(session.paper_cards)


@pytest.mark.parametrize("fault", ["unknown_block", "legacy_shape"])
def test_invalid_evidence_is_rejected_after_one_retry_without_public_reading_claims(
    monkeypatch, fault
):
    simple_search(monkeypatch)

    def answer(data):
        result = card_response(data)
        ref = result["evidence_refs"][0]
        if fault == "unknown_block":
            ref["block_id"] = "B999"
            ref["quote_excerpt"] = "This invented quotation never appeared in the captured paper."
        else:
            return {"problem": "legacy prose", "findingIds": ["E999"]}
        return result

    with model_client(answer) as (model, calls):
        session = PaperSession(state(model), Deadline(120))
        actions = drive(session)
    assert len(calls) == 2 and calls[0]["data"]["issues"] == [] and calls[1]["data"]["issues"]
    assert session._revisions == Counter(actions)["revise_paper_card"] == 1
    assert session.paper_cards == [] and session.review_receipt["status"] == "unavailable"
    assert session.review_receipt["checks"] == []
    assert session.coverage["diagnostics"]
    if fault == "unknown_block":
        diagnostic = session.coverage["diagnostics"][0]
        assert diagnostic["code"] == "unknown_block_id"
        assert diagnostic["field"] == "evidence_refs" and diagnostic["ref_index"] == 0
        assert diagnostic["block_id"] == "B999"
        assert calls[1]["data"]["previousCard"] == diagnostic["failed_draft"]
        assert calls[1]["data"]["issues"] == diagnostic["issues"]
    expected_json_count = 2 if fault == "unknown_block" else 0
    assert session.review_receipt["jsonValidCount"] == expected_json_count
    assert session.review_receipt["cardsAcceptedCount"] == 0
    assert session.coverage["readingStats"] == {
        "jsonValidCount": expected_json_count,
        "cardsAcceptedCount": 0,
    }
    assert "readingCard" not in session.workflow.papers[0]
    assert "evidenceText" not in session.workflow.papers[0]


@pytest.mark.parametrize("fault", ["forged_quote", "unbound_metric"])
def test_valid_block_backfills_source_quote_and_drops_hallucinated_metric(monkeypatch, fault):
    simple_search(monkeypatch)
    invented = "This invented quotation never appeared in the captured paper."

    def answer(data):
        result = card_response(data)
        ref = result["evidence_refs"][0]
        if fault == "forged_quote":
            ref["quote_excerpt"] = invented
        else:
            assert "9001 ms" not in data["passages"]
            ref["metrics"] = ["9001 ms"]
        return result

    with model_client(answer) as (model, calls):
        session = PaperSession(state(model), Deadline(120))
        actions = drive(session)
    assert len(calls) == 1 and "revise_paper_card" not in actions
    assert len(session.paper_cards) == 1 and session.review_receipt["status"] == "approved"
    card = session.paper_cards[0]
    assert card.evidence_refs[0].quote_excerpt == QUOTES[0]
    assert card.evidence_refs[0].metrics == [] and validate_card_prose(card) == []
    public_evidence = json.dumps([ref.model_dump() for ref in card.evidence_refs])
    for text in (public_evidence, session.workflow.papers[0]["evidenceText"]):
        assert invented not in text and "9001 ms" not in text
        assert QUOTES[0] in text
    assert session.coverage["readingStats"] == {"jsonValidCount": 1, "cardsAcceptedCount": 1}
    assert session.review_receipt["jsonValidCount"] == 1
    assert session.review_receipt["cardsAcceptedCount"] == 1


@pytest.mark.parametrize("offered", [True, False])
@pytest.mark.parametrize("known_block", [True, False])
def test_card_evidence_must_come_from_offered_passages_not_unoffered_fulltext(
    monkeypatch, offered, known_block
):
    document = fulltext()
    late_quote = "A late source measurement is outside the supplied reading context."
    document["blocks"][1]["text"] = QUOTES[1] + " Additional source context." * 3000 + late_quote
    context, passages = build_paper_reading_context(document)
    assert late_quote in document["blocks"][1]["text"] and late_quote not in context
    assert any(p["truncated"] for p in passages)
    simple_search(monkeypatch, document=document)

    def answer(data):
        assert data["readingScope"]["compacted"]
        result = card_response(data)
        ref = next(r for r in result["evidence_refs"] if r["section"] == "Method")
        ref["quote_excerpt"] = QUOTES[1] if offered else late_quote
        if not known_block:
            ref["block_id"] = "B999"
        return result

    with model_client(answer) as (model, _):
        session = PaperSession(state(model), Deadline(120))
        drive(session)
    assert bool(session.paper_cards) is (offered or known_block)
    if session.paper_cards:
        card = session.paper_cards[0]
        ref = next(ref for ref in card.evidence_refs if ref.section == "Method")
        supplied = next(p for p in passages if p["block_id"] == ref.block_id)
        assert ref.quote_excerpt in supplied["text"]
        if offered:
            assert ref.quote_excerpt == QUOTES[1]
        assert late_quote not in json.dumps([ref.model_dump() for ref in card.evidence_refs])
        assert late_quote not in session.workflow.papers[0]["evidenceText"]
        assert card.effects_and_limits.limitations and validate_card_prose(card) == []
    else:
        assert session.review_receipt["status"] == "unavailable"
        assert "evidenceText" not in session.workflow.papers[0]


@pytest.mark.parametrize("as_dict", [False, True])
def test_workflow_v2_attributes_stay_synchronized_without_clobbering_pr_counters(
    monkeypatch, as_dict
):
    simple_search(monkeypatch)
    workflow = state()
    first = RetrievalCoverageSummary(vllm_historical_fetched=7, ascend_fetched=3, notes=["PR lane"])
    second = RetrievalCoverageSummary(vllm_recent_fetched=5, daily_corpus_hits=2)
    workflow.retrieval_coverage = first.model_dump(by_alias=True) if as_dict else first
    workflow.retrieval_coverage_summary = second.model_dump() if as_dict else second
    session = PaperSession(workflow, Deadline(100))
    actions = []
    while session.next_action != "collect_evidence":
        action = session.next_action
        if action == "assemble_paper_card":
            workflow.retrieval_coverage_summary = RetrievalCoverageSummary(
                vllm_historical_fetched=9, ascend_fetched=4, notes=["Concurrent PR update"]
            )
        actions.append(action)
        assert len(actions) < 40
        session.step(action)
        assert workflow.query_plan is session.query_plan
        assert workflow.paper_cards is session.paper_cards
        assert workflow.unread_papers is workflow.unread_paper_index is session.unread_papers
        assert workflow.retrieval_coverage is workflow.retrieval_coverage_summary
        assert workflow.retrieval_coverage is session.retrieval_coverage_summary
        assert session.retrieval_coverage.vllm_recent_fetched == 5
        assert session.retrieval_coverage.daily_corpus_hits == 2
    coverage = session.retrieval_coverage
    assert coverage.vllm_historical_fetched == 9 and coverage.ascend_fetched == 4
    assert {"PR lane", "Concurrent PR update"} <= set(coverage.notes)


def native_controller(monkeypatch, model, *, expire=None):
    observed = simple_search(monkeypatch)
    rows = [pr_source(301)]
    workflow = pr_workflow(rows)
    workflow.query, workflow.start, workflow.end, workflow.model = "ACL Graph", START, END, model
    # This graph fixture exercises the legacy paper-only deadline and direct PR reader.
    workflow.uncapped_mode = False
    workflow.coverage["searchTerms"] = ["ACL Graph"]
    deadline, calls = Deadline(200), Counter()
    if expire == "root_before_construction":
        deadline.expires = 0

    def collect(terms):
        workflow.deadline.check()
        assert terms == ["ACL Graph"]
        calls["collect_pr"] += 1

    def extract(query_text, sources, model, deadline, **kwargs):
        calls["draft_pr"] += 1
        source = sources[0]
        card = PRProgressCard(
            pr_id=source["id"],
            repository=source["repository"],
            number=source["number"],
            title=source["title"],
            url=source["url"],
            state="open",
            evidence_level="pr_description",
            problem="原路径重复传输缓存元数据。",
            optimization="复用缓存元数据，减少重复传输。",
            effects_and_limits={
                "result_summary": "作者描述减少元数据传输，尚未独立复现。",
                "experimental_conditions": "仅依据当前 PR 描述，未提供设备对照。",
                "limitations": "不能推广到不同设备或工作负载。",
            },
            route_id="graph-replay",
            vllm_status="open_pr",
            ascend_applicability="unverified",
            ascend_evidence="未取得 Ascend 验证。",
            hardware_dependency="需要核对缓存接口。",
        )
        return {
            "prCards": [card],
            "prDecisions": [
                {"sourceId": source["id"], "relevance": "direct", "reason": "缓存传输相关。"}
            ],
            "repairPRIds": [],
        }

    def review(candidate):
        calls["review_pr"] += 1
        return pr_review(rows)

    original_fetch = PaperSession._fetch_paper_full_text
    original_review = PaperSession._review_paper_card

    def fetch(self):
        following = original_fetch(self)
        if expire == "paper":
            self.deadline.expires = 0
        return following

    def paper_review(self):
        following = original_review(self)
        calls["review_paper"] += 1
        if expire == "root_after_approval":
            assert self.paper_cards and all(c["approved"] for c in self.review_receipt["checks"])
            deadline.expires = 0
        return following

    monkeypatch.setattr(workflow, "collect", collect)
    monkeypatch.setattr(workflow, "_review", review)
    monkeypatch.setattr("sage_vllm_daily.topics.query.extract_pr_cards_v2", extract)
    monkeypatch.setattr(PaperSession, "_fetch_paper_full_text", fetch)
    monkeypatch.setattr(PaperSession, "_review_paper_card", paper_review)
    controller = ResearchController(
        workflow, ["ACL Graph"], deadline, include_research=False, paper_factory=PaperSession
    )
    return controller, workflow, calls, observed


def test_native_sage_runs_papers_then_real_pr_session_to_one_capture(monkeypatch):
    with model_client(card_response) as (model, _):
        controller, workflow, calls, _ = native_controller(monkeypatch, model)
        result, runtime = run_research_graph(controller, ["ACL Graph"])
    assert_native_runtime(runtime)
    visits = runtime["visits"]
    assert visits["FinishPapers"] == visits["CollectEvidence"] == visits["FinishPR"] == 1
    assert visits["ReviewPR"] == calls["review_pr"] == calls["collect_pr"] == 1
    assert calls["draft_pr"] == 1 and calls["review_paper"] == 1
    assert workflow.papers[0]["readingCard"]["accessLevel"] == "full_text_read"
    assert [row["sourceId"] for row in result["prProgress"]] == ["pr-vllm-301"]
    transitions = [(row["from"], row["to"]) for row in runtime["transitions"]]
    assert ("finish_papers", "collect_evidence") in transitions
    assert ("collect_evidence", "assess_evidence") in transitions
    assert ("finish_pr", "complete") in transitions


def test_native_paper_deadline_still_allows_pr_collection_review_and_publication(monkeypatch):
    with model_client(card_response) as (model, model_calls):
        controller, workflow, calls, _ = native_controller(monkeypatch, model, expire="paper")
        result, runtime = run_research_graph(controller, ["ACL Graph"])
    assert_native_runtime(runtime)
    assert model_calls == [] and controller.paper.paper_cards == []
    assert controller.paper.coverage["stopReason"] == "deadline"
    assert controller.paper.review_receipt["status"] == "unavailable"
    assert all("readingCard" not in p for p in workflow.papers)
    assert runtime["visits"]["FinishPapers"] == runtime["visits"]["FinishPR"] == 1
    assert calls["collect_pr"] == calls["draft_pr"] == calls["review_pr"] == 1
    assert [row["sourceId"] for row in result["prProgress"]] == ["pr-vllm-301"]
    assert workflow.deadline.remaining > 0


def test_native_root_deadline_after_paper_approval_preserves_card_and_finishes_once(monkeypatch):
    with model_client(card_response) as (model, model_calls):
        controller, workflow, calls, _ = native_controller(
            monkeypatch, model, expire="root_after_approval"
        )
        result, runtime = run_research_graph(controller, ["ACL Graph"])
    assert_native_runtime(runtime)
    visits = runtime["visits"]
    assert calls["review_paper"] == len(model_calls) == 1
    assert calls["collect_pr"] == calls["draft_pr"] == calls["review_pr"] == 0
    assert visits["RoutePaperCard"] == visits["FinishPapers"] == visits["FinishPR"] == 1
    assert visits.get("CollectEvidence", 0) == 0 and result is None
    assert workflow.papers[0]["readingCard"]["status"] == "approved"
    assert controller.paper.paper_cards[0].read_depth == "fulltext"
    assert controller.paper.review_receipt["status"] == "approved"


def test_native_expired_root_before_paper_construction_finishes_without_model_or_collect(
    monkeypatch,
):
    with model_client(card_response) as (model, model_calls):
        controller, _, calls, observed = native_controller(
            monkeypatch, model, expire="root_before_construction"
        )
        result, runtime = run_research_graph(controller, ["ACL Graph"])
    assert_native_runtime(runtime)
    assert observed.plans == observed.searches == observed.fetches == model_calls == []
    assert calls["collect_pr"] == calls["draft_pr"] == calls["review_pr"] == 0 and result is None
    assert runtime["visits"]["FinishPapers"] == runtime["visits"]["FinishPR"] == 1
    assert runtime["visits"].get("PlanPaperSearch", 0) == 0
    assert runtime["visits"].get("CollectEvidence", 0) == 0
    assert controller.paper.coverage["stopReason"] == "deadline"
