"""Real V2 SAGE feedback: supplement, repair, independent review and bounded retry."""

import html
import json
from collections import Counter

import httpx
import pytest
from test_topic_agent_integration import OfflineQuery, assert_native_runtime
from test_topic_agent_integration import offline_environment as offline_environment

from sage_vllm_daily.topics import query, reader_session, research_agent
from sage_vllm_daily.topics.feedback_controller import READER_ACTIONS
from sage_vllm_daily.topics.reports import html_report


def coverage(kind, rows, terms, repository=None):
    return {
        "source": kind,
        "status": "complete",
        "returned": len(rows),
        "note": "Frozen evidence.",
        "queries": [{"query": term, "status": "complete", "returned": len(rows)} for term in terms],
        **({"repository": repository} if repository else {}),
    }


def task(payload):
    text = payload["messages"][1]["content"]
    for _ in range(4):
        text = html.unescape(text)
    return json.JSONDecoder().raw_decode(text[text.index("{") :])[0]


def reply(content=None, *, read_ids=None):
    message = {"role": "assistant", "content": None}
    if read_ids is not None:
        message["tool_calls"] = [
            {
                "id": "read-" + read_ids[0],
                "type": "function",
                "function": {
                    "name": "read_sources",
                    "arguments": json.dumps({"sourceIds": read_ids}),
                },
            }
        ]
    else:
        message["content"] = json.dumps(content, ensure_ascii=False)
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": message,
                    "finish_reason": "tool_calls" if read_ids is not None else "stop",
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 25, "total_tokens": 75},
        },
    )


@pytest.fixture
def offline_query(monkeypatch):
    return OfflineQuery(monkeypatch)


@pytest.fixture(autouse=True)
def prohibit_wrapped_business_loops(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Feedback must be dispatched by real SAGE nodes, never a wrapped Python loop")

    monkeypatch.setattr(query._ResearchWorkflow, "run", forbidden)
    monkeypatch.setattr(query._ResearchWorkflow, "run_collected", forbidden)
    monkeypatch.setattr(research_agent, "synthesize_research", forbidden)
    monkeypatch.setattr(query, "synthesize_research", forbidden, raising=False)


def test_query_native_feedback_supplements_and_revises_paper_pr_and_research(
    offline_query, monkeypatch
):
    monkeypatch.setattr(query._ResearchWorkflow, "polish_mode", "always", raising=False)
    case = offline_query
    case.supplement_prs = case.supplement_papers = True
    case.reject_pr_once = case.reject_paper_once = case.reject_synthesis_once = True
    report = case.run()
    runtime = assert_native_runtime(report)
    visits = runtime["visits"]
    for node in (
        "PlanSupplement",
        "FetchSupplement",
        "PlanPaperSupplement",
        "FetchPaperSupplement",
    ):
        assert visits[node] == 1
    assert visits["TriagePapers"] == visits["AssessPaperCoverage"] == 2
    assert visits["AssemblePaperCard"] == visits["RevisePaperCard"] == 1
    assert visits["ReviewPaperCard"] == visits["RoutePaperCard"] == 2
    assert visits["ReviewPR"] == visits["RoutePR"] == 2
    assert visits["PreparePRRevision"] == visits["RevisePR"] == 1
    assert visits["DraftResearch"] == visits["PolishResearch"] == 1
    assert visits["ReviewResearch"] == visits["RouteResearch"] == 2
    assert visits["ReviseResearch"] == visits["FinishResearch"] == 1
    transitions = {(row["from"], row["to"], row["node"]) for row in runtime["transitions"]}
    assert {
        ("assess_evidence", "plan_supplement", "AssessEvidence"),
        ("plan_supplement", "fetch_supplement", "PlanSupplement"),
        ("fetch_supplement", "assess_evidence", "FetchSupplement"),
        ("route_pr", "prepare_pr_revision", "RoutePR"),
        ("prepare_pr_revision", "revise_pr", "PreparePRRevision"),
        ("revise_pr", "review_pr", "RevisePR"),
        ("assess_paper_coverage", "plan_paper_supplement", "AssessPaperCoverage"),
        ("plan_paper_supplement", "fetch_paper_supplement", "PlanPaperSupplement"),
        ("fetch_paper_supplement", "triage_papers", "FetchPaperSupplement"),
        ("assemble_paper_card", "review_paper_card", "AssemblePaperCard"),
        ("route_paper_card", "revise_paper_card", "RoutePaperCard"),
        ("revise_paper_card", "review_paper_card", "RevisePaperCard"),
    } <= transitions
    research_path = [
        row["from"]
        for row in runtime["transitions"]
        if row["from"] in READER_ACTIONS - {"prepare_research"}
    ]
    assert research_path == [
        "draft_research",
        "polish_research",
        "review_research",
        "route_research",
        "revise_research",
        "review_research",
        "route_research",
        "finish_research",
    ]
    assert runtime["transitions"][-1]["to"] == "complete"
    assert not {"DraftPaperFinding", "ReadPaperChunk", "ReadEvidence"} & set(runtime["nodes"])

    assert report["researchProcess"]["supplementRounds"][0]["addedSourceIds"] == [
        "pr-vllm-1",
        "pr-vllm-2",
    ]
    assert len(report["researchProcess"]["supplementRounds"]) == 1
    assert report["review"]["revisionRounds"] == 1
    assert case.pr_reviews == {"pr-vllm-1": 2, "pr-vllm-2": 1}
    assert report["review"]["checks"][1]["reusedPRIds"] == ["pr-vllm-2"]
    pr_revision = next(call["data"] for call in case.model_calls if call["stage"] == "revise_pr")
    assert pr_revision["expectedPRIds"] == ["pr-vllm-1"]
    assert any("pr-vllm-1" in issue["sourceIds"] for issue in pr_revision["reviewIssues"])
    assert "永久保留" in pr_revision["previousCards"][0]["optimization"]
    assert all("永久保留" not in row["optimization"] for row in report["prProgress"])
    assert all(row["status"] == "reviewed" for row in report["prProgress"])
    assert report["prCoverage"]["summarized"] == 2
    searches = [
        request.url.params["q"]
        for request in case.source_calls
        if request.url.path == "/search/issues"
    ]
    assert len(searches) == 6  # Empty initial groups broaden; supplements succeed immediately.
    assert all("workspace reuse" not in expression for expression in searches[:4])
    assert all("workspace reuse" in expression for expression in searches[4:])

    checks = report["paperReview"]["checks"]
    assert len(checks) == 5 and {row["reviewType"] for row in checks} == {"deterministic"}
    # The reader now rejects an empty card before the separate review action.
    rejected = [
        row for row in report["paperCoverage"]["diagnostics"] if row["code"] == "empty_section"
    ]
    assert len(rejected) == 1 and rejected[0]["sourceId"] == case.papers[0]["id"]
    assert rejected[0]["field"] == "ascend_relevance" and rejected[0]["issues"]
    assert all(row["approved"] for row in checks)
    assert {row["sourceId"] for row in checks if row["revision"] == 1} == {
        p["id"] for p in case.papers
    }
    assert report["paperReview"]["jsonValidCount"] == 4
    assert report["paperReview"]["cardsAcceptedCount"] == 3
    assert case.paper_reads == {
        case.papers[0]["id"]: 2,
        case.papers[1]["id"]: 1,
        case.papers[2]["id"]: 1,
    }
    revised_papers = [
        call["data"]
        for call in case.model_calls
        if call["stage"] == "paper_card" and call["data"]["issues"]
    ]
    assert len(revised_papers) == 1
    assert revised_papers[0]["paper"]["paper_id"] == case.papers[0]["id"]
    assert report["paperReview"]["status"] == "approved"
    assert report["paperReview"]["fullTextReadCount"] == 3
    supplement = report["paperCoverage"]["supplementRounds"][0]
    assert supplement["mode"] == "recent_recovery"
    assert len(supplement["queries"]) == 2
    assert all(row["period"] == "recent" and row["returned"] == 2 for row in supplement["queries"])

    revision = next(call["data"] for call in case.model_calls if call["stage"] == "revise_research")
    assert any(issue["reason"] == case.feedback for issue in revision["reviewIssues"])
    assert revision["failedDeliveryGateChecks"] == revision["validationIssues"] == []
    assert report["abstract"] == case.revised_answer
    assert report["review"]["status"] == report["researchSynthesis"]["status"] == "approved"
    assert report["deliveryGate"]["passed"] is True and report["synthesisStatus"] == "generated"
    assert len(report["researchSynthesis"]["attempts"]) == 2
    expected_ids = sorted([p["id"] for p in case.papers] + ["pr-vllm-1", "pr-vllm-2"])
    assert report["researchSynthesis"]["readSourceIds"] == expected_ids
    assert [row["sourceId"] for row in report["researchSynthesis"]["reads"]] == expected_ids
    draft_transition = next(
        row for row in runtime["transitions"] if row["from"] == "draft_research"
    )
    assert draft_transition["state"]["readSourceIds"] == expected_ids
    assert draft_transition["state"]["readerAttempt"] == 1
    assert runtime["transitions"][-1]["state"]["readerAttempt"] == 2
    assert runtime["transitions"][-1]["state"]["deliveryGatePassed"] is True
    assert case.requests["revise_pr"] == case.requests["revise_research"] == 1
    assert not any(record["kind"] == "tool" for record in case.trace)
    document = html_report(report)
    assert report["abstract"] in document
    assert all(row["url"] in document for row in report["references"])


def test_query_tiny_deadline_finishes_graph_once_without_starting_model_work(offline_query):
    case = offline_query
    report = case.run(max_seconds=0.000001)
    runtime = assert_native_runtime(report)
    assert case.source_calls == case.model_calls == case.trace == []
    assert report["researchSynthesis"]["status"] != "approved"
    assert "CollectEvidence" not in runtime["nodes"] and "DraftResearch" not in runtime["nodes"]
    assert runtime["visits"]["FinishPapers"] == runtime["visits"]["FinishPR"] == 1
    assert runtime["visits"]["FinishResearch"] == 1
    assert any(row["node"] == "GuardAction" for row in runtime["transitions"])


@pytest.mark.parametrize("rate_action", ["draft_research", "review_research", "revise_research"])
def test_field_repair_and_rate_limit_wait_are_real_sage_nodes(
    monkeypatch, offline_query, rate_action
):
    monkeypatch.setattr(query._ResearchWorkflow, "polish_mode", "always", raising=False)
    case = offline_query
    case.repair_pr, case.rate_action = True, rate_action
    case.reject_synthesis_once = rate_action == "revise_research"
    clock, sleeps = [0.0], []

    def advance(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(reader_session, "monotonic", lambda: clock[0])
    monkeypatch.setattr(reader_session, "sleep", advance)
    report = case.run()
    runtime = assert_native_runtime(report)
    visits = runtime["visits"]
    assert visits["RepairPRFields"] == 1
    assert case.requests["draft_pr"] == case.requests["repair_pr_fields"] == 1
    repair = next(call["data"] for call in case.model_calls if call["stage"] == "repair_pr_fields")
    assert repair["expectedPRIds"] == ["pr-vllm-1"]
    assert repair["previousCards"][0]["optimization"] == ""
    assert repair["previousCards"][0]["is_placeholder"] is True
    assert repair["reviewIssues"]
    assert all(
        issue["stage"] == "pr_card_validation"
        and issue["code"] == "placeholder_prose"
        and issue["sourceIds"] == ["pr-vllm-1"]
        for issue in repair["reviewIssues"]
    )
    assert case.requests["revise_pr"] == 0
    assert visits["ReviewPR"] == 1 and case.requests["review_pr"] == 2
    assert case.pr_reviews == {"pr-vllm-1": 1, "pr-vllm-2": 1}
    assert all(not card["isPlaceholder"] and card["optimization"] for card in report["prCards"])
    assert visits["WaitModel"] == 1 and sleeps == [1.0]
    assert visits["DraftResearch"] == (2 if rate_action == "draft_research" else 1)
    assert visits["PolishResearch"] == 1
    assert visits["ReviewResearch"] == (1 if rate_action == "draft_research" else 2)
    assert visits.get("ReviseResearch", 0) == (2 if rate_action == "revise_research" else 0)
    assert len(report["researchSynthesis"]["attempts"]) == (
        2 if rate_action == "revise_research" else 1
    )
    assert case.requests[rate_action] == 2, "The retry must leave and re-enter its SAGE node"
    limits = report["researchSynthesis"]["modelRateLimits"]
    assert report["researchSynthesis"]["rateLimitRetries"] == len(limits) == 1
    assert limits[0] == {
        "action": rate_action,
        "retryAfterSeconds": 1,
        "retry": 1,
        "status": "retrying",
    }
    assert "waitReason" not in report["researchSynthesis"]
    assert report["researchSynthesis"]["waitRemainingSeconds"] == 0
    records = [record for record in case.trace if record["kind"] == "llm"]
    assert sum(record.get("http_status") == 429 for record in records) == 1
    transitions = [(row["from"], row["to"]) for row in runtime["transitions"]]
    assert ("draft_pr", "repair_pr_fields") in transitions
    assert ("repair_pr_fields", "review_pr") in transitions
    assert (rate_action, "wait_model") in transitions
    assert ("wait_model", rate_action) in transitions
    actions = [row["from"] for row in runtime["transitions"] if row["node"] != "GuardAction"]
    waiting = actions.index("wait_model")
    assert actions[waiting - 1 : waiting + 2] == [rate_action, "wait_model", rate_action]
    by_action = Counter(call["stage"] for call in case.model_calls)
    for action, node in (
        ("draft_research", "DraftResearch"),
        ("review_research", "ReviewResearch"),
        ("revise_research", "ReviseResearch"),
    ):
        assert by_action[action] == visits.get(node, 0)
    assert report["review"]["status"] == report["researchSynthesis"]["status"] == "approved"
    assert report["deliveryGate"]["passed"] is True and report["synthesisStatus"] == "generated"
    expected_ids = sorted([p["id"] for p in case.papers] + ["pr-vllm-1", "pr-vllm-2"])
    assert [row["sourceId"] for row in report["researchSynthesis"]["reads"]] == expected_ids
    assert {row["id"] for row in report["references"]} == set(expected_ids) | {
        ref["refId"] for ref in report["reportV2"]["appendices"]["evidenceCatalog"]
    }
