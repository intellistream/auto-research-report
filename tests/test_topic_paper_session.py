"""Independent paper feedback: real model harness, source anchors, and SAGE steps."""

import html
import json
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from test_topic_pr_repair import draft as pr_draft
from test_topic_pr_repair import review as pr_review
from test_topic_pr_repair import source as pr_source
from test_topic_pr_repair import workflow as pr_workflow

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import paper_search, paper_session, query
from sage_vllm_daily.topics.agent_runtime import run_research_graph
from sage_vllm_daily.topics.feedback_controller import ResearchController
from sage_vllm_daily.topics.paper_reading import (
    CARD_PROMPT,
    CHUNK_PROMPT,
    FINDING_PROMPT,
    PAPER_REVIEW_PROMPT,
    PAPER_REVISION_PROMPT,
    FocusedChunkNotes,
    PaperCardDraft,
    PaperFindingText,
)
from sage_vllm_daily.topics.paper_session import PaperSession
from sage_vllm_daily.topics.verification import Deadline

START = datetime(2026, 11, 1, tzinfo=timezone.utc)
END = datetime(2026, 11, 24, tzinfo=timezone.utc)
PAPER_ID = "arxiv-2401.12345"
PAPER = {
    "id": PAPER_ID,
    "arxivId": "2401.12345",
    "version": "v2",
    "title": "Replaying execution graphs for accelerator inference",
    "authors": ["A. Author"],
    "url": "https://arxiv.org/abs/2401.12345v2",
    "publishedAt": "2024-01-10T00:00:00Z",
    "updatedAt": "2026-11-10T00:00:00Z",
    "summary": "Graph replay reuses the execution schedule for fixed-shape inference.",
    "period": "background",
    "metadataVerified": True,
    "evidenceLevel": "arXiv 预印本摘要",
}
QUOTES = [
    "Repeated host-side dispatch is a source of inference overhead.",
    "The runtime captures a fixed execution graph and replays its schedule.",
    "The reported comparison uses fixed-shape workloads on one accelerator.",
    "Dynamic shapes and other accelerator families were not evaluated.",
]
BLOCKS = [
    {
        "id": f"2401.12345v2:block-{index + 1}",
        "page": index + 1,
        "section": section,
        "text": quote + " Source context remains unchanged. " * 200,
    }
    for index, (quote, section) in enumerate(
        zip(QUOTES, ("Introduction", "Method", "Evaluation", "Limitations"))
    )
]


@pytest.fixture(autouse=True)
def review_defaults(monkeypatch):
    monkeypatch.delenv("RESEARCH_REVIEW_MODEL", raising=False)
    monkeypatch.setattr(query, "_last_arxiv_request", 0.0)


def spec(number):
    return {
        "groups": [[f"graph execution mechanism {number}"], ["inference"]],
        "reason": "检索可迁移的图执行机制。",
    }


def planned(number):
    return {
        "status": "complete",
        "diagnostics": [],
        "recentQueries": [spec(number)],
        "backgroundQueries": [spec(number)],
    }


def fulltext(**changes):
    return {
        "status": "available",
        "coverage": "complete",
        "identityVerified": True,
        "format": "html",
        "blocks": deepcopy(BLOCKS),
        "visualLimitations": ["未对图像与曲线进行视觉核查。"],
        **changes,
    }


def state(model=None, client=None, *, with_pr=True):
    notifications = []
    return SimpleNamespace(
        query="ACL Graph",
        model=model,
        client=client,
        start=START,
        end=END,
        coverage={"sources": []},
        papers=[],
        pull_requests=[{"id": "pr-vllm-301", "summary": "A supported graph execution PR."}]
        if with_pr
        else [],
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


def notes(chunk):
    first = chunk["blocks"][0]
    return {
        "coveredBlockIds": [block["id"] for block in chunk["blocks"]],
        "findings": [
            {
                "claim": "作者讨论本段机制及其适用范围。",
                "blockId": first["id"],
                "quote": first["text"][:100],
            }
        ],
        "caveats": ["未视觉核查图表。"],
    }


def focused_notes(chunk):
    legacy = notes(chunk)
    return {
        "coveredBlockIds": legacy["coveredBlockIds"],
        "problem": None,
        "method": legacy["findings"][0],
        "result": None,
        "conditions": None,
        "limitations": None,
        "relatedWork": None,
        "caveats": legacy["caveats"],
    }


def card(*, corrected=True):
    return {
        "problem": "作者研究重复主机派发造成的推理开销。",
        "method": "先捕获固定执行图，再重放已建立的调度计划。",
        "conditions": "作者比较固定形状、单种加速器负载。"
        if corrected
        else "作者证明所有动态形状和所有硬件均有收益。",
        "limitations": "作者未评估动态形状与其他加速器，本文图表未视觉核查。",
        "transfer": "建议先核对负载形状稳定性，再对照捕获与重放路径。",
        "readingGuide": "建议先读方法，再核查评测条件和限制；未执行独立复现。",
        "findings": [
            {
                "claim": "作者方法复用固定执行图调度。",
                "blockId": BLOCKS[1]["id"],
                "quote": QUOTES[1],
            }
        ],
        "support": [
            {"field": field, "blockId": block["id"], "quote": quote}
            for field, block, quote in zip(
                ("problem", "method", "conditions", "limitations"), BLOCKS, QUOTES
            )
        ],
    }


def card_draft(payload, *, corrected=True, count=1):
    """Model drafts select actual raw evidence IDs; they never author findings."""
    result = card(corrected=corrected)
    result.pop("findings")
    catalog = payload["evidenceCatalog"]
    by_section = {
        block["section"]: next(
            entry
            for entry in catalog
            if entry["section"] == block["section"] and quote in entry["quote"]
        )
        for block, quote in zip(BLOCKS, QUOTES, strict=True)
    }
    for anchor, block in zip(result["support"], BLOCKS, strict=True):
        anchor["blockId"] = by_section[block["section"]]["blockId"]
    preferred = by_section["Method"]
    ranked = [preferred, *(entry for entry in catalog if entry["id"] != preferred["id"])]
    result["findingIds"] = [entry["id"] for entry in ranked[:count]]
    return result


def assert_finding_context(payload, block):
    assert set(payload) == {"evidence", "sourceContext", "validationCorrection"}
    evidence, context = payload["evidence"], payload["sourceContext"]
    assert "claim" not in evidence
    quote_start = (
        (evidence["span"] - 1) * 400
        if evidence.get("span") is not None
        else block["text"].index(evidence["quote"])
    )
    start = max(0, quote_start - 400)
    end = min(len(block["text"]), quote_start + len(evidence["quote"]) + 400)
    assert context == {
        "blockId": evidence["blockId"],
        "start": start,
        "end": end,
        "text": block["text"][start:end],
    }
    assert evidence["quote"] in context["text"]
    assert len(context["text"]) <= len(evidence["quote"]) + 800


def finding_text(payload):
    evidence = payload["evidence"]
    block = next(
        block
        for index, block in enumerate(BLOCKS, start=1)
        if evidence["blockId"] in {block["id"], f"B{index:03}"}
    )
    assert_finding_context(payload, block)
    return {"claim": "作者说明：" + payload["evidence"]["quote"].split(". ", 1)[0]}


def paper_review(approved=True):
    return {
        "approved": approved,
        "evidenceSupported": approved,
        "mechanismExplained": True,
        "conditionsPreserved": approved,
        "limitationsPreserved": True,
        "issues": []
        if approved
        else ["conditions：原文只评估固定形状和一种加速器，须撤回对全部硬件及动态形状的泛化。"],
    }


def drive(session, *, before=None):
    actions = []
    while session.next_action != "collect_evidence":
        assert len(actions) < 80, "Paper session must make a bounded handoff to the PR stage"
        action = session.next_action
        actions.append(action)
        if before:
            before(session, action)
        session.step(action)
    return actions


def run_paper_graph(session):
    class PaperOnlyController:
        initial_action = session.next_action
        result = None

        def guard(self, action):
            if (
                action not in {"complete", "route_paper_card", "finish_papers"}
                and not session.deadline.remaining
            ):
                return session.abort("deadline")
            return action

        def step(self, action):
            following = session.step(action)
            if action == "finish_papers":
                self.result = session.workflow.papers
                return "complete"
            return following

    return run_research_graph(PaperOnlyController(), [session.workflow.query])


def simple_search(monkeypatch, document=None):
    """A single genuine-ID metadata capture; each period remains independent."""
    plans = []

    def plan(query_text, model, deadline, previous_queries=(), issues=()):
        plans.append({"previous": deepcopy(previous_queries), "issues": list(issues)})
        return planned(len(plans))

    def search(client, query_spec, start, end, period, deadline):
        papers = [deepcopy(PAPER)] if period == "background" else []
        return papers, {
            "period": period,
            "status": "complete",
            "querySpec": query_spec,
            "returned": len(papers),
            "expression": f"offline {period} {query_spec['groups']}",
        }

    def triage(query_text, papers, model, deadline):
        return [
            {
                "sourceId": paper["id"],
                "relevance": "related",
                "reason": "可迁移的图重放机制。",
                "priority": 1,
                "targetSections": ["Method", "Evaluation"],
            }
            for paper in papers
        ]

    monkeypatch.setattr(paper_session, "plan_paper_search", plan)
    monkeypatch.setattr(paper_session, "search_papers", search)
    monkeypatch.setattr(paper_session, "triage_papers", triage)
    monkeypatch.setattr(
        paper_session, "fetch_full_text", lambda *args: deepcopy(document or fulltext())
    )
    return plans


def model_step(prompt, payload, schema, label, seconds, *, review=False):
    if prompt == CHUNK_PROMPT:
        assert schema is FocusedChunkNotes
        return focused_notes(payload["chunk"])
    if prompt in {CARD_PROMPT, PAPER_REVISION_PROMPT}:
        assert schema is PaperCardDraft
        assert "chunkNotes" not in payload
        return card_draft(payload)
    if prompt == FINDING_PROMPT:
        assert schema is PaperFindingText
        return finding_text(payload)
    assert prompt == PAPER_REVIEW_PROMPT
    return paper_review()


def atom(background=False):
    entry = (
        (
            "<entry><id>https://arxiv.org/abs/2401.12345v2</id>"
            f"<title>{PAPER['title']}</title><summary>{PAPER['summary']}</summary>"
            "<author><name>A. Author</name></author><category term='cs.DC'/>"
            "<published>2024-01-10T00:00:00Z</published><updated>2026-11-10T00:00:00Z</updated>"
            "<link title='pdf' href='https://arxiv.org/pdf/2401.12345v2'/></entry>"
        )
        if background
        else ""
    )
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:os="http://a9.com/-/spec/opensearch/1.1/">'
        f"<os:totalResults>{int(background)}</os:totalResults><os:startIndex>0</os:startIndex>"
        f"<os:itemsPerPage>24</os:itemsPerPage>{entry}</feed>"
    ).encode()


def test_independent_two_supplements_all_chunks_then_pro_reject_revision_and_reapproval(
    monkeypatch,
):
    plans = simple_search(monkeypatch)
    # Exercise the actual metadata collector rather than inventing a paper in a model response.
    monkeypatch.setattr(paper_session, "search_papers", paper_search.search_papers)
    queries, calls = [], []
    clock = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(
        paper_search,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock.value,
            sleep=lambda seconds: setattr(clock, "value", clock.value + seconds),
        ),
    )

    def source_http(request):
        expression = request.url.params["search_query"]
        queries.append(expression)
        return httpx.Response(200, content=atom(background="199101010000" in expression))

    def model_http(request):
        payload = json.loads(request.content)
        system, data = payload["messages"][0]["content"], task(payload)
        calls.append((system, payload["model"], data))
        if CHUNK_PROMPT in system:
            return reply(focused_notes(data["chunk"]))
        if CARD_PROMPT in system:
            assert "chunkNotes" not in data
            return reply(card_draft(data, corrected=False, count=2))
        if PAPER_REVISION_PROMPT in system:
            assert "conditions" in data["issues"][0]
            assert data["previousCard"]["conditions"] != card()["conditions"]
            return reply(card_draft(data, count=2))
        if FINDING_PROMPT in system:
            return reply(finding_text(data))
        assert PAPER_REVIEW_PROMPT in system
        assert payload["model"] == "deepseek-v4-pro"
        review_number = sum(PAPER_REVIEW_PROMPT in prompt for prompt, _, _ in calls)
        if review_number == 2:
            assert data["card"]["conditions"] == card()["conditions"]
        return reply(paper_review(review_number == 2))

    with (
        httpx.Client(transport=httpx.MockTransport(source_http)) as client,
        LLMClient(
            ModelConfig(
                base_url="https://model.invalid/v1",
                model="deepseek-v4.1-flash",
                provider="opencode-go",
            ),
            api_key="fixture-session-token-c0729",
            transport=httpx.MockTransport(model_http),
        ) as model,
    ):
        workflow = state(model, client, with_pr=True)
        session = PaperSession(workflow, Deadline(200))
        actions = drive(session)

    counts = Counter(actions)
    assert workflow.pull_requests and len(plans) == 3
    assert len(session.coverage["supplementRounds"]) == 2
    assert counts["plan_paper_supplement"] == counts["fetch_paper_supplement"] == 2
    assert len(queries) == 4
    assert all(
        "recent" in round_["missingPeriods"] and "background" not in round_["missingPeriods"]
        for round_ in session.coverage["supplementRounds"]
    )
    assert len(plans[1]["previous"]) == 2 and len(plans[2]["previous"]) == 3
    assert all("recent" in call["issues"][0] for call in plans[1:])
    assert session.coverage["recent"]["accepted"] == session.coverage["recent"]["fullTextRead"] == 0
    assert session.coverage["recent"]["status"] == "empty_after_supplement"
    assert session.coverage["background"]["fullTextRead"] == 1
    paper = workflow.papers[0]
    assert paper["period"] == "background" and paper["publishedAt"] < START.isoformat()
    assert paper["updatedAt"].startswith("2026-11") and paper["version"] == "v2"
    assert counts["read_paper_chunk"] == len(BLOCKS) == len(session.review_receipt["readChunks"])
    assert {
        block for chunk in session.review_receipt["readChunks"] for block in chunk["blockIds"]
    } == {block["id"] for block in BLOCKS}
    assert counts["review_paper_card"] == 2 and counts["revise_paper_card"] == 1
    assert counts["draft_paper_finding"] == 4
    assert len(session.review_receipt["draftedFindings"]) == 4
    assert [check["approved"] for check in session.review_receipt["checks"]] == [False, True]
    assert paper["readingCard"]["status"] == "approved"
    assert paper["readingCard"]["accessLevel"] == "full_text_read"
    assert (
        paper["readingCard"]["readChunkCount"]
        == paper["readingCard"]["totalChunkCount"]
        == len(BLOCKS)
    )
    assert paper["readingCard"]["visualLimitations"]
    assert all(
        segment["text"]
        in next(block["text"] for block in BLOCKS if block["id"] == segment["blockId"])
        for segment in paper["evidenceSegments"]
    )
    assert session.review_receipt["status"] == "approved"
    assert session.coverage["status"] == "limited"  # The missing recent lane stays visible.


@pytest.mark.parametrize(
    "document",
    [
        fulltext(blocks=[]),
        fulltext(coverage="partial"),
        fulltext(status="unavailable", coverage="none", blocks=[]),
        fulltext(identityVerified=False),
    ],
)
def test_fetch_availability_alone_cannot_claim_full_text_read(monkeypatch, document):
    simple_search(monkeypatch, document)
    session = PaperSession(state(), Deadline(100))
    monkeypatch.setattr(
        session,
        "_model",
        lambda *args, **kwargs: pytest.fail("Incomplete access must not reach model reading"),
    )
    actions = drive(session)
    paper = session.workflow.papers[0]
    assert "read_paper_chunk" not in actions and "review_paper_card" not in actions
    assert paper["readingCard"]["accessLevel"] == "abstract_only"
    assert paper["readingCard"]["status"] == "unavailable"
    assert session.coverage["background"]["fullTextRead"] == 0
    assert session.review_receipt["status"] == "unavailable"
    assert "evidenceSegments" not in paper


@pytest.mark.parametrize("fault", ["missing_block", "forged_quote"])
def test_invalid_second_chunk_retries_once_then_keeps_honest_partial(monkeypatch, fault):
    simple_search(monkeypatch)
    session = PaperSession(state(), Deadline(100))

    def reading(prompt, payload, *args, **kwargs):
        assert prompt == CHUNK_PROMPT
        result = focused_notes(payload["chunk"])
        if payload["chunk"]["index"] == 1:
            if fault == "missing_block":
                result["coveredBlockIds"] = ["invented-block"]
            else:
                result["method"]["quote"] = (
                    "This sentence was never present in the captured source text."
                )
        return result

    monkeypatch.setattr(session, "_model", reading)
    actions = drive(session)
    paper = session.workflow.papers[0]
    assert Counter(actions)["read_paper_chunk"] == 3  # One good chunk, two failed attempts.
    assert "assemble_paper_card" not in actions and "review_paper_card" not in actions
    assert len(session.review_receipt["readChunks"]) == 1
    assert paper["readingCard"]["accessLevel"] == "full_text_partial"
    assert paper["readingCard"]["readChunkCount"] == 1
    assert paper["readingCard"]["totalChunkCount"] == len(BLOCKS)
    assert session.coverage["background"]["fullTextRead"] == 0
    assert "evidenceSegments" not in paper


def test_forged_card_anchor_never_reaches_reviewer_or_public_reading_evidence(monkeypatch):
    simple_search(monkeypatch)
    session = PaperSession(state(), Deadline(100))

    def reading(prompt, payload, *args, **kwargs):
        if prompt == CHUNK_PROMPT:
            return focused_notes(payload["chunk"])
        assert prompt == CARD_PROMPT
        result = card_draft(payload)
        result["support"][0]["quote"] = "Invented evidence that the paper never contained."
        return result

    monkeypatch.setattr(session, "_model", reading)
    actions = drive(session)
    assert Counter(actions)["assemble_paper_card"] == 2
    assert "review_paper_card" not in actions
    assert session.workflow.papers[0]["readingCard"]["accessLevel"] == "full_text_partial"
    assert session.review_receipt["checks"] == []
    assert "evidenceSegments" not in session.workflow.papers[0]


def test_independent_rejection_after_single_revision_does_not_publish_full_read(monkeypatch):
    simple_search(monkeypatch)
    session = PaperSession(state(), Deadline(100))

    def reading(prompt, payload, *args, **kwargs):
        if prompt == PAPER_REVIEW_PROMPT:
            return paper_review(False)
        return model_step(prompt, payload, *args, **kwargs)

    monkeypatch.setattr(session, "_model", reading)
    actions = drive(session)
    assert Counter(actions)["review_paper_card"] == 2
    assert Counter(actions)["revise_paper_card"] == 1
    paper = session.workflow.papers[0]
    assert paper["readingCard"]["status"] == "needs_review"
    assert paper["readingCard"]["accessLevel"] == "full_text_partial"
    assert session.review_receipt["status"] == "unavailable"
    assert session.coverage["background"]["fullTextRead"] == 0


def test_deadline_after_one_chunk_retains_partial_and_returns_pr_handoff(monkeypatch):
    simple_search(monkeypatch)
    session = PaperSession(state(), Deadline(100))

    def reading(prompt, payload, *args, **kwargs):
        result = focused_notes(payload["chunk"])
        session.deadline.expires = 0
        return result

    monkeypatch.setattr(session, "_model", reading)
    actions = drive(session)
    assert actions[-1] == "finish_papers"
    assert session.next_action == "collect_evidence"
    assert session.coverage["stopReason"] == "deadline"
    assert session.workflow.papers[0]["readingCard"]["accessLevel"] == "full_text_partial"
    assert session.workflow.papers[0]["fullText"]["readStatus"] == "partial"
    assert session.workflow.papers[0]["readingCard"]["readChunkCount"] == 1
    assert "evidenceSegments" not in session.workflow.papers[0]


def test_pro_approval_returned_at_deadline_is_published_without_another_model_call(monkeypatch):
    simple_search(monkeypatch)
    session = PaperSession(state(), Deadline(100))

    def reading(prompt, payload, *args, **kwargs):
        result = model_step(prompt, payload, *args, **kwargs)
        if prompt == PAPER_REVIEW_PROMPT:
            session.deadline.expires = 0
        return result

    monkeypatch.setattr(session, "_model", reading)
    actions = drive(session)
    assert actions[-3:] == ["review_paper_card", "route_paper_card", "finish_papers"]
    assert session.workflow.papers[0]["readingCard"]["status"] == "approved"
    assert session.review_receipt["status"] == "approved"


def test_steps_reject_out_of_order_action_and_abort_defers_finalization(monkeypatch):
    simple_search(monkeypatch)
    session = PaperSession(state(), Deadline(100))
    with pytest.raises(ValueError, match="pending"):
        session.step("read_paper_chunk")
    assert session.next_action == "plan_paper_search"
    session.abort("bounded_exit")
    assert "background" not in session.coverage
    assert session.step("finish_papers") == "collect_evidence"
    assert session.coverage["stopReason"] == "bounded_exit"


def native_controller(monkeypatch, *, expire=None):
    simple_search(monkeypatch)
    rows = [pr_source(301)]
    workflow = pr_workflow(rows)
    workflow.query, workflow.start, workflow.end = "ACL Graph", START, END
    workflow.coverage["searchTerms"] = ["ACL Graph"]
    deadline = Deadline(200)
    calls = Counter()

    def collect(terms):
        workflow.deadline.check()
        calls["collect_pr"] += 1

    def draft(**options):
        calls["draft_pr"] += 1
        assert options["repair_fields"] is False
        return pr_draft(rows)

    def review_pr(candidate):
        calls["review_pr"] += 1
        return pr_review(rows)

    def paper_model(self, prompt, payload, *args, **kwargs):
        if prompt == CHUNK_PROMPT:
            calls["chunk"] += 1
            result = focused_notes(payload["chunk"])
            if expire == "paper":
                self.deadline.expires = 0
            return result
        if prompt == CARD_PROMPT:
            return card_draft(payload, corrected=False, count=2)
        if prompt == PAPER_REVISION_PROMPT:
            return card_draft(payload, count=2)
        if prompt == FINDING_PROMPT:
            calls["finding"] += 1
            return finding_text(payload)
        assert prompt == PAPER_REVIEW_PROMPT
        calls["review_paper"] += 1
        approved = calls["review_paper"] == 2
        if approved and expire == "root_after_approval":
            deadline.expires = 0
        return paper_review(approved)

    monkeypatch.setattr(workflow, "collect", collect)
    monkeypatch.setattr(workflow, "_draft", draft)
    monkeypatch.setattr(workflow, "_review", review_pr)
    monkeypatch.setattr(PaperSession, "_model", paper_model)
    controller = ResearchController(
        workflow, ["ACL Graph"], deadline, include_research=False, paper_factory=PaperSession
    )
    return controller, workflow, calls


def test_native_sage_schedules_every_chunk_review_revision_and_one_capture(monkeypatch):
    controller, workflow, calls = native_controller(monkeypatch)
    result, runtime = run_research_graph(controller, ["ACL Graph"])
    assert runtime["nativeFeedback"] is True
    visits = runtime["visits"]
    assert visits["ReadPaperChunk"] == len(BLOCKS)
    assert visits["ReviewPaperCard"] == 2 and visits["RevisePaperCard"] == 1
    assert visits["DraftPaperFinding"] == 4 and calls["finding"] == 4
    assert sum("action" in node for node in runtime["topology"]["nodes"]) == 37
    assert visits["PlanPaperSupplement"] == visits["FetchPaperSupplement"] == 2
    assert visits["FinishPapers"] == visits["CollectEvidence"] == visits["CaptureResearch"] == 1
    assert visits["ReviewPR"] == 1 and calls["collect_pr"] == 1
    assert workflow.papers[0]["readingCard"]["accessLevel"] == "full_text_read"
    assert [row["sourceId"] for row in result["prProgress"]] == ["pr-vllm-301"]
    transitions = [(row["from"], row["to"]) for row in runtime["transitions"]]
    assert ("route_paper_card", "revise_paper_card") in transitions
    assert ("read_paper_chunk", "read_paper_chunk") in transitions
    assert ("draft_paper_finding", "draft_paper_finding") in transitions


def test_native_paper_deadline_still_allows_pr_collection_review_and_publication(monkeypatch):
    controller, workflow, calls = native_controller(monkeypatch, expire="paper")
    result, runtime = run_research_graph(controller, ["ACL Graph"])
    visits = runtime["visits"]
    assert calls["chunk"] == 1
    assert visits["FinishPapers"] == visits["CollectEvidence"] == visits["ReviewPR"] == 1
    assert visits["CaptureResearch"] == 1
    assert workflow.papers[0]["readingCard"]["accessLevel"] == "full_text_partial"
    assert workflow.papers[0]["readingCard"]["readChunkCount"] == 1
    assert controller.paper.coverage["stopReason"] == "deadline"
    assert controller.paper.review_receipt["status"] == "unavailable"
    assert [row["sourceId"] for row in result["prProgress"]] == ["pr-vllm-301"]
    assert workflow.deadline.remaining > 0


def test_native_root_deadline_after_paper_approval_preserves_card_and_finishes_once(monkeypatch):
    controller, workflow, calls = native_controller(monkeypatch, expire="root_after_approval")
    result, runtime = run_research_graph(controller, ["ACL Graph"])
    visits = runtime["visits"]
    assert calls["review_paper"] == 2
    assert calls["collect_pr"] == calls["draft_pr"] == 0
    assert visits["RoutePaperCard"] == 2 and visits["FinishPapers"] == 1
    assert visits["FinishPR"] == visits["CaptureResearch"] == 1
    assert workflow.papers[0]["readingCard"]["status"] == "approved"
    assert controller.paper.review_receipt["status"] == "approved"
    assert result is None


def test_excluded_candidate_keeps_verified_metadata_and_reason_without_full_text_selection(
    monkeypatch,
):
    simple_search(monkeypatch)
    excluded = {
        **deepcopy(PAPER),
        "id": "arxiv-2401.54321",
        "arxivId": "2401.54321",
        "version": "v3",
        "title": "Language annotation at the ACL conference",
        "url": "https://arxiv.org/abs/2401.54321v3",
        "pdfUrl": "https://arxiv.org/pdf/2401.54321v3",
        "summary": "An annotation protocol for a computational linguistics workshop.",
    }
    fetched = []

    def search(client, query_spec, start, end, period, deadline):
        papers = [deepcopy(PAPER), deepcopy(excluded)] if period == "background" else []
        return papers, {
            "period": period,
            "status": "complete",
            "querySpec": query_spec,
            "returned": len(papers),
            "expression": "offline metadata capture",
        }

    def triage(query_text, papers, model, deadline):
        return [
            {
                "sourceId": paper["id"],
                "relevance": "excluded" if paper["id"] == excluded["id"] else "related",
                "reason": "ACL会议缩写相同，实际主题是语言标注而非加速器图执行。"
                if paper["id"] == excluded["id"]
                else "图重放机制可借鉴。",
                "priority": 5 if paper["id"] == excluded["id"] else 1,
                "targetSections": [],
            }
            for paper in papers
        ]

    def fetch(client, paper, deadline):
        fetched.append(paper["id"])
        return fulltext()

    monkeypatch.setattr(paper_session, "search_papers", search)
    monkeypatch.setattr(paper_session, "triage_papers", triage)
    monkeypatch.setattr(paper_session, "fetch_full_text", fetch)
    session = PaperSession(state(), Deadline(100))
    monkeypatch.setattr(session, "_model", model_step)
    drive(session)
    assert fetched == [PAPER_ID]
    assert [paper["id"] for paper in session.workflow.papers] == [PAPER_ID]
    candidates = {paper["id"]: paper for paper in session.coverage["candidates"]}
    preserved = candidates[excluded["id"]]
    for field in (
        "arxivId",
        "version",
        "authors",
        "url",
        "pdfUrl",
        "publishedAt",
        "updatedAt",
        "period",
        "metadataVerified",
        "summary",
    ):
        assert preserved[field] == excluded[field]
    assert preserved["triage"]["relevance"] == "excluded"
    assert "语言标注" in preserved["triage"]["reason"]
    assert "readingCard" not in preserved


def test_supplement_planner_fallback_remains_visible_in_final_receipt(monkeypatch):
    simple_search(monkeypatch, fulltext(status="unavailable", coverage="none", blocks=[]))
    calls = []

    def plan(query_text, model, deadline, previous_queries=(), issues=()):
        number = len(calls)
        calls.append(number)
        result = planned(number)
        if number:
            result.update(
                status="fallback",
                diagnostics=[{"code": "paper_plan_unavailable", "errorType": "HarnessError"}],
            )
        return result

    monkeypatch.setattr(paper_session, "plan_paper_search", plan)
    session = PaperSession(state(), Deadline(100))
    drive(session)
    assert session.coverage["planningStatus"] == "complete"
    assert len(session.coverage["supplementRounds"]) == 2
    assert all(
        round_["planningStatus"] == "fallback" for round_ in session.coverage["supplementRounds"]
    )
    assert (
        sum(
            diagnostic["code"] == "paper_plan_unavailable"
            for diagnostic in session.coverage["diagnostics"]
        )
        == 2
    )


def test_native_expired_root_before_paper_construction_finishes_without_model_or_collect(
    monkeypatch,
):
    plans = simple_search(monkeypatch)
    workflow = pr_workflow([pr_source(301)])
    deadline = Deadline(20)
    deadline.expires = 0
    monkeypatch.setattr(
        workflow, "collect", lambda *args: pytest.fail("Expired root must not collect")
    )
    controller = ResearchController(
        workflow, ["ACL Graph"], deadline, include_research=False, paper_factory=PaperSession
    )
    result, runtime = run_research_graph(controller, ["ACL Graph"])
    assert plans == [] and result is None
    assert runtime["visits"]["FinishPapers"] == 1
    assert runtime["visits"]["FinishPR"] == runtime["visits"]["CaptureResearch"] == 1
    assert runtime["visits"].get("PlanPaperSearch", 0) == 0
    assert runtime["visits"].get("CollectEvidence", 0) == 0
    assert controller.paper.coverage["stopReason"] == "deadline"


@pytest.mark.parametrize("unknown_alias", [False, True])
def test_actual_model_requests_use_short_aliases_and_only_known_output_ids_are_restored(
    monkeypatch, unknown_alias
):
    document = fulltext()
    # Identifier-like source prose must remain exact: only structured ID fields are aliased.
    document["blocks"][0]["text"] += (
        " The diagnostic label 2401.12345v2:block-1 is part of the source text."
    )
    original_blocks = deepcopy(document["blocks"])
    simple_search(monkeypatch, document)
    by_alias = {f"B{index + 1:03}": block for index, block in enumerate(original_blocks)}
    reverse = {block["id"]: alias for alias, block in by_alias.items()}
    calls = Counter()

    def wire_card(data):
        result = card_draft(data)
        if unknown_alias:
            result["support"][0]["blockId"] = "B999"
        return result

    def handler(request):
        payload = json.loads(request.content)
        system, data = payload["messages"][0]["content"], task(payload)
        if FINDING_PROMPT in system:
            calls["finding"] += 1
            assert data["evidence"]["blockId"] in by_alias
            assert_finding_context(data, by_alias[data["evidence"]["blockId"]])
            return reply(finding_text(data))
        assert data["paper"]["id"] == PAPER_ID
        if CHUNK_PROMPT in system:
            calls["read"] += 1
            for block in data["chunk"]["blocks"]:
                assert block["id"] in by_alias
                original = by_alias[block["id"]]
                assert block["text"] == original["text"]
                assert block["page"] == original["page"] and block["section"] == original["section"]
            return reply(focused_notes(data["chunk"]))
        if CARD_PROMPT in system:
            calls["assemble"] += 1
            scope = data["readingScope"]
            assert scope["textCoverage"] == "complete"
            assert scope["readChunkCount"] == scope["totalChunkCount"] == calls["read"]
            assert (
                scope["readCharacters"]
                == scope["sourceCharacters"]
                == sum(len(block["text"]) for block in original_blocks)
            )
            assert set(scope["sections"]) == {block["section"] for block in original_blocks}
            assert scope["visualReview"] == "not_performed"
            assert scope["notesRepresentation"] == "representative_findings_after_chunk_reading"
            assert "chunkNotes" not in data
            assert {entry["blockId"] for entry in data["evidenceCatalog"]} == set(by_alias)
            assert all("claim" not in entry for entry in data["evidenceCatalog"])
            return reply(wire_card(data))
        assert PAPER_REVIEW_PROMPT in system
        calls["review"] += 1
        assert data["readingScope"]["textCoverage"] == "complete"
        assert data["readingScope"]["readChunkCount"] == calls["read"]
        assert not unknown_alias
        assert payload["model"] == "deepseek-v4-pro"
        assert {block["id"] for block in data["evidence"]} == set(by_alias)
        assert all(
            anchor["blockId"] in by_alias
            for anchor in [*data["card"]["findings"], *data["card"]["support"]]
        )
        return reply(paper_review())

    with LLMClient(
        ModelConfig(
            base_url="https://model.invalid/v1", model="deepseek-v4.1-flash", provider="opencode-go"
        ),
        api_key="fixture-alias-token-027b1",
        transport=httpx.MockTransport(handler),
    ) as model:
        session = PaperSession(state(model=model), Deadline(180))
        drive(session)

    paper = session.workflow.papers[0]
    assert calls["read"] == len(original_blocks)
    assert paper["fullText"]["blocks"] == original_blocks
    assert paper["fullText"]["readingBlockAliases"] == {
        alias: block["id"] for alias, block in by_alias.items()
    }
    assert {
        source_id
        for chunk in session.review_receipt["readChunks"]
        for source_id in chunk["blockIds"]
    } == set(reverse)
    assert {
        source_id for chunk in session._chunk_notes for source_id in chunk["coveredBlockIds"]
    } == set(reverse)
    if unknown_alias:
        assert calls["assemble"] == 2 and calls["review"] == calls["finding"] == 0
        assert paper["readingCard"]["accessLevel"] == "full_text_partial"
        assert "evidenceSegments" not in paper
    else:
        assert calls["assemble"] == calls["review"] == calls["finding"] == 1
        assert paper["readingCard"]["status"] == "approved"
        assert all(
            anchor["blockId"] in reverse
            for anchor in [*paper["readingCard"]["findings"], *paper["readingCard"]["support"]]
        )
        assert all(segment["blockId"] in reverse for segment in paper["evidenceSegments"])


def test_unknown_evidence_id_never_reaches_finding_writer_or_reviewer(monkeypatch):
    simple_search(monkeypatch)
    session = PaperSession(state(), Deadline(100))

    def model(prompt, payload, *args, **kwargs):
        if prompt == CARD_PROMPT:
            result = card_draft(payload)
            result["findingIds"] = ["E999"]
            return result
        assert prompt not in {FINDING_PROMPT, PAPER_REVIEW_PROMPT}
        return model_step(prompt, payload, *args, **kwargs)

    monkeypatch.setattr(session, "_model", model)
    _, runtime = run_paper_graph(session)
    assert runtime["visits"]["AssemblePaperCard"] == 2
    assert runtime["visits"].get("DraftPaperFinding", 0) == 0
    assert runtime["visits"].get("ReviewPaperCard", 0) == 0
    assert session.workflow.papers[0]["readingCard"]["accessLevel"] == "full_text_partial"


def test_catalog_support_may_use_unselected_quote_but_not_unoffered_full_text(monkeypatch):
    late_quote = "A later original detail was not included in the representative evidence catalog."
    document = fulltext()
    document["blocks"][0]["text"] += late_quote
    simple_search(monkeypatch, document)

    def execute(use_late_quote):
        session = PaperSession(state(), Deadline(100))

        def model(prompt, payload, *args, **kwargs):
            if prompt == CARD_PROMPT:
                result = card_draft(payload)
                selected = next(
                    entry
                    for entry in payload["evidenceCatalog"]
                    if entry["id"] == result["findingIds"][0]
                )
                assert selected["section"] == "Method"
                assert len(payload["evidenceCatalog"]) >= 4
                assert result["support"][0]["blockId"] != selected["blockId"]
                assert late_quote in session._chunks[0]["blocks"][0]["text"]
                assert all(late_quote not in entry["quote"] for entry in payload["evidenceCatalog"])
                if use_late_quote:
                    result["support"][0]["quote"] = late_quote
                return result
            return model_step(prompt, payload, *args, **kwargs)

        monkeypatch.setattr(session, "_model", model)
        _, runtime = run_paper_graph(session)
        return session, runtime

    good, good_runtime = execute(False)
    assert good.workflow.papers[0]["readingCard"]["status"] == "approved"
    assert (
        good_runtime["visits"]["DraftPaperFinding"]
        == good_runtime["visits"]["ReviewPaperCard"]
        == 1
    )
    bad, bad_runtime = execute(True)
    assert bad.workflow.papers[0]["readingCard"]["accessLevel"] == "full_text_partial"
    assert bad_runtime["visits"].get("DraftPaperFinding", 0) == 0
    assert bad_runtime["visits"].get("ReviewPaperCard", 0) == 0


@pytest.mark.parametrize("repair", [True, False])
def test_native_finding_numeric_guard_has_bounded_shared_budget_retries_before_review(
    monkeypatch, repair
):
    document = fulltext()
    original_text = document["blocks"][1]["text"]
    document["blocks"][1]["text"] = (
        original_text[:250] + " A separate setup measurement costs 20 ms. " + original_text[250:]
    )
    simple_search(monkeypatch, document)
    calls = Counter()
    budget_ids = []
    corrections = []

    def handler(request):
        payload = json.loads(request.content)
        system, data = payload["messages"][0]["content"], task(payload)
        if CHUNK_PROMPT in system:
            return reply(focused_notes(data["chunk"]))
        if CARD_PROMPT in system:
            return reply(card_draft(data))
        if FINDING_PROMPT in system:
            calls["finding"] += 1
            assert set(data) == {"evidence", "sourceContext", "validationCorrection"}
            assert "20" not in data["evidence"]["quote"]
            assert_finding_context(data, document["blocks"][1])
            assert "20 ms" in data["sourceContext"]["text"]
            corrections.append(data["validationCorrection"])
            if calls["finding"] == 1 or not repair:
                return reply({"claim": "作者报告时延为20 ms。"})
            return reply({"claim": "作者说明：" + QUOTES[1]})
        assert PAPER_REVIEW_PROMPT in system
        calls["review"] += 1
        assert "20" not in data["card"]["findings"][0]["claim"]
        return reply(paper_review())

    with LLMClient(
        ModelConfig(
            base_url="https://model.invalid/v1", model="deepseek-v4.1-flash", provider="opencode-go"
        ),
        api_key="fixture-numeric-finding-b275",
        transport=httpx.MockTransport(handler),
    ) as model:
        session = PaperSession(state(model=model), Deadline(100))
        original_model = session._model

        def watched(prompt, payload, schema, label, *args, **kwargs):
            try:
                return original_model(prompt, payload, schema, label, *args, **kwargs)
            finally:
                if prompt == FINDING_PROMPT:
                    budget = session._budgets[label]
                    budget_ids.append(id(budget))
                    assert budget.max_seconds <= 55

        monkeypatch.setattr(session, "_model", watched)
        _, runtime = run_paper_graph(session)

    expected_attempts = 2 if repair else 3
    assert calls["finding"] == runtime["visits"]["DraftPaperFinding"] == expected_attempts
    assert len(set(budget_ids)) == 1
    assert corrections[0] is None and all("20" in error for error in corrections[1:])
    card_result = session.workflow.papers[0]["readingCard"]
    if repair:
        assert calls["review"] == 1 and card_result["status"] == "approved"
        assert len(session.review_receipt["draftedFindings"]) == 1
    else:
        assert calls["review"] == 0 and card_result["accessLevel"] == "full_text_partial"
        assert session.review_receipt.get("draftedFindings", []) == []


@pytest.mark.parametrize("context_number_error", [False, True])
def test_native_finding_scope_and_context_number_errors_retry_same_node_before_review(
    monkeypatch, context_number_error
):
    measured_quote = "All executed cells matched the reference token IDs."
    skipped_quote = "Oversized workspace configurations were skipped rather than passed."
    document = fulltext()
    document["blocks"][1]["text"] += (
        " " + measured_quote + " " + skipped_quote + " A separate setup measurement costs 20 ms."
    )
    simple_search(monkeypatch, document)
    calls = Counter()
    corrections, budget_ids = [], []

    def handler(request):
        payload = json.loads(request.content)
        system, data = payload["messages"][0]["content"], task(payload)
        if CHUNK_PROMPT in system:
            result = focused_notes(data["chunk"])
            for block in data["chunk"]["blocks"]:
                if block["section"] == "Method":
                    result["result"] = {
                        "claim": "This AI-authored note must not reach the finding writer.",
                        "blockId": block["id"],
                        "quote": measured_quote,
                    }
            return reply(result)
        if CARD_PROMPT in system:
            result = card_draft(data)
            result["findingIds"] = [
                next(
                    entry["id"]
                    for entry in data["evidenceCatalog"]
                    if entry["quote"] == measured_quote
                )
            ]
            return reply(result)
        if FINDING_PROMPT in system:
            calls["finding"] += 1
            assert set(data) == {"evidence", "sourceContext", "validationCorrection"}
            assert data["evidence"]["quote"] == measured_quote
            assert_finding_context(data, document["blocks"][1])
            assert skipped_quote in data["sourceContext"]["text"]
            assert "20 ms" in data["sourceContext"]["text"]
            assert "20" not in data["evidence"]["quote"]
            assert "AI-authored" not in json.dumps(data)
            assert calls["review"] == 0
            corrections.append(data["validationCorrection"])
            if calls["finding"] == 1:
                claim = "所有单元格均匹配参考token IDs。"
            elif context_number_error and calls["finding"] == 2:
                claim = "实际执行的单元格均匹配参考token IDs，另有20 ms准备耗时。"
            else:
                claim = "实际执行的单元格均匹配参考token IDs。"
            return reply({"claim": claim})
        assert PAPER_REVIEW_PROMPT in system
        calls["review"] += 1
        assert calls["finding"] == (3 if context_number_error else 2)
        assert data["card"]["findings"][0]["claim"] == "实际执行的单元格均匹配参考token IDs。"
        assert skipped_quote in json.dumps(data["evidence"])
        return reply(paper_review())

    with LLMClient(
        ModelConfig(
            base_url="https://model.invalid/v1", model="deepseek-v4.1-flash", provider="opencode-go"
        ),
        api_key="fixture-scoped-finding-274d",
        transport=httpx.MockTransport(handler),
    ) as model:
        session = PaperSession(state(model=model), Deadline(100))
        original_model = session._model

        def watched(prompt, payload, schema, label, *args, **kwargs):
            try:
                return original_model(prompt, payload, schema, label, *args, **kwargs)
            finally:
                if prompt == FINDING_PROMPT:
                    budget = session._budgets[label]
                    budget_ids.append(id(budget))
                    assert budget.max_seconds <= 55

        monkeypatch.setattr(session, "_model", watched)
        _, runtime = run_paper_graph(session)

    expected_attempts = 3 if context_number_error else 2
    assert calls == {"finding": expected_attempts, "review": 1}
    assert runtime["visits"]["DraftPaperFinding"] == expected_attempts
    assert len(set(budget_ids)) == 1
    assert corrections[0] is None and "actually executed or measured" in corrections[1]
    if context_number_error:
        assert "New numbers absent from the selected source quote: 20" in corrections[2]
    transitions = [(item["from"], item["to"]) for item in runtime["transitions"]]
    assert ("draft_paper_finding", "draft_paper_finding") in transitions
    assert len(session.review_receipt["draftedFindings"]) == 1
    assert session.workflow.papers[0]["readingCard"]["status"] == "approved"
