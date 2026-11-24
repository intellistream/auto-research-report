"""Full query feedback with real SAGE branches and mocked model HTTP only."""

import html
import json
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from threading import Lock

import httpx
import pytest

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import query, research_agent, verification
from sage_vllm_daily.topics.reports import html_report
from sage_vllm_daily.topics.research_agent import (
    READER_PROMPT,
    READER_REVIEW_PROMPT,
    READER_REVISION_PROMPT,
)

NOW = datetime(2026, 11, 24, 1, tzinfo=timezone.utc)
CONFIG = ModelConfig(base_url="https://model.example.invalid/v1", model="fixture")


@pytest.fixture(autouse=True)
def keep_pr_reader_test_scope(monkeypatch):
    """Exercise the original PR/reader feedback contract without paper search."""
    monkeypatch.setattr(query, "_make_paper_session", lambda *args, **kwargs: None)


def sources():
    bodies = [
        "The old path reallocates workspace on each decode call. "
        "Keep workspace until request completion and release it when the request ends. "
        "No paired performance measurement is reported.",
        "Metadata is saved before capture and restored before replay. "
        "Requests reuse the shared buffer without changing its lifetime. "
        "No paired performance measurement is reported.",
    ]
    return [
        {
            "id": f"pr-vllm-{index}",
            "workId": f"github:vllm-project/vllm#{index}",
            "repository": "vllm-project/vllm",
            "number": index,
            "title": "KV cache workspace reuse" if index == 1 else "KV cache metadata replay",
            "url": f"https://github.com/vllm-project/vllm/pull/{index}",
            "summary": body,
            "evidenceLevel": "PR author description",
            "state": "open",
            "event": "updated",
            "eventAt": "2026-11-23T17:00:00Z",
            "createdAt": "2026-11-23T17:00:00Z",
        }
        for index, body in enumerate(bodies, 1)
    ]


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


def overview(rows):
    ids = [row["id"] for row in rows]
    return {
        "abstract": "可借鉴的是分别约束工作区生命周期和元数据恢复顺序；前者减少重复分配，后者保持回放所需状态。作者说明没有提供配对性能测量。",
        "researchQuestions": [
            "建议固定输入与缓冲容量，对照请求内复用和逐次分配，检查分配次数及参考输出一致性。"
        ],
        "sections": [
            {
                "title": "分别核查寿命和状态",
                "paragraphs": [
                    "工作区保留到请求结束再释放，元数据则在捕获前保存、回放前恢复。借鉴时应分别检查缓冲容量、释放时机和恢复顺序。"
                ],
                "sourceIds": ids,
            },
            {
                "title": "优先阅读顺序",
                "paragraphs": [
                    "先读工作区说明中的请求结束释放约束，再读元数据说明中的保存与恢复顺序，核对共享缓冲是否满足相同生命周期。"
                ],
                "sourceIds": ids,
            },
        ],
        "taxonomy": [
            {
                "problem": "重复分配与回放状态交接。",
                "approach": "请求内复用工作区，捕获与回放之间保存并恢复元数据。",
                "tradeoff": "缓冲存活更久，需独立验证释放和恢复边界；性能收益还须配对测量。",
                "sourceIds": ids,
            }
        ],
        "evidenceUses": [
            {"sourceId": source_id, "spanId": f"{source_id}:span-1"} for source_id in ids
        ],
    }


def test_query_native_feedback_supplements_revises_pr_reads_more_and_revises_research(monkeypatch):
    rows = sources()
    first, second = [row["id"] for row in rows]
    retrievals, model_events, requested_reads = [], [], []
    pr_reviews = Counter()
    reader_reviews = 0
    concurrency = Lock()
    feedback = "请加入独立参考输出，并明确复用开关的单因素对照与重复顺序。"
    revised_questions = [
        "建议固定输入和缓冲容量，用独立参考输出核对正确性，交叉重复复用开关的单因素对照，记录分配次数、尾时延和离散度。"
    ]

    def papers(client, terms, *args):
        return [], coverage("arXiv", [], terms)

    def prs(client, repository, terms, *args):
        selected = [] if terms == ["KV cache"] else deepcopy(rows)
        retrievals.append({"terms": list(terms), "sourceIds": [row["id"] for row in selected]})
        return selected, coverage("GitHub", selected, terms, repository)

    def forbidden(*args, **kwargs):
        pytest.fail("Native query feedback must not call a wrapped legacy business loop")

    monkeypatch.setattr(query, "_search_papers", papers)
    monkeypatch.setattr(query, "_search_prs", prs)
    monkeypatch.setattr(query._ResearchWorkflow, "run", forbidden)
    monkeypatch.setattr(query._ResearchWorkflow, "run_collected", forbidden)
    monkeypatch.setattr(research_agent, "synthesize_research", forbidden)
    monkeypatch.setattr(query, "synthesize_research", forbidden, raising=False)
    monkeypatch.delenv("RESEARCH_REVIEW_MODEL", raising=False)

    def model_response(request):
        nonlocal reader_reviews
        payload = json.loads(request.content)
        system = payload["messages"][0]["content"]
        data = task(payload)
        if verification.SUPPLEMENT_PROMPT in system:
            model_events.append("plan_supplement")
            assert data["searchedTerms"] == ["KV cache"]
            return reply({"queries": ["workspace reuse"]})
        if query.SYNTHESIS_PROMPT in system:
            revised = "previousDraft" in data
            model_events.append("revise_pr" if revised else "draft_pr")
            if revised:
                assert data["expectedPRIds"] == [first]
                assert any(first in issue["sourceIds"] for issue in data["issues"])
            decisions = []
            for source_id in data["expectedPRIds"]:
                decisions.append(
                    {
                        "sourceId": source_id,
                        "relevance": "direct",
                        "reason": "直接调整缓存缓冲的交接路径。",
                        "problem": "本次目标是约束工作区复用与状态交接。",
                        "optimization": (
                            "工作区保留至请求结束并在结束时释放。"
                            if revised
                            else "请求结束后仍永久保留工作区。"
                        )
                        if source_id == first
                        else "捕获前保存元数据，回放前恢复到共享缓冲。",
                        "effects_and_limits": "作者未报告配对性能测量，性能收益仍待验证。",
                    }
                )
            return reply({"prDecisions": decisions, "gaps": []})
        if verification.REVIEW_PROMPT in system:
            assert len(data["requiredPRIds"]) == 1
            source_id = data["requiredPRIds"][0]
            with concurrency:
                pr_reviews[source_id] += 1
                reject = source_id == first and pr_reviews[source_id] == 1
                model_events.append("review_pr:" + source_id)
            if reject:
                assert "永久保留" in data["candidate"]["prProgress"][0]["optimization"]
            else:
                assert "永久保留" not in data["candidate"]["prProgress"][0]["optimization"]
            return reply(
                {
                    "approved": not reject,
                    "issues": [
                        {
                            "kind": "unsupported_claim",
                            "claim": "请求结束后永久保留工作区。",
                            "reason": "作者要求请求结束时释放，请纠正释放时机。",
                            "sourceIds": [source_id],
                        }
                    ]
                    if reject
                    else [],
                    "supplementQueries": [],
                    "gapAssessments": [],
                    "prAssessments": [
                        {
                            "sourceId": source_id,
                            "verdict": "unsupported" if reject else "supported",
                            "relevanceSupported": True,
                            "reason": "释放时机与作者说明不一致。"
                            if reject
                            else "三段与作者说明一致。",
                            "sourceIds": [source_id],
                        }
                    ],
                }
            )
        if READER_REVIEW_PROMPT in system:
            reader_reviews += 1
            model_events.append("review_research")
            assert {row["id"] for row in data["evidence"]} == {first, second}
            if reader_reviews > 1:
                assert data["candidate"]["researchQuestions"] == revised_questions
            return reply(
                {
                    "approved": reader_reviews > 1,
                    "evidenceSupported": True,
                    "mechanismExplained": True,
                    "transferActionable": reader_reviews > 1,
                    "readingPrioritized": True,
                    "issues": [feedback] if reader_reviews == 1 else [],
                }
            )
        if READER_REVISION_PROMPT in system:
            model_events.append("revise_research")
            assert "tools" not in payload
            assert data["reviewIssues"]["issues"] == [feedback]
            assert {row["id"] for row in data["evidence"]} == {first, second}
            return reply({"researchQuestions": revised_questions})
        assert READER_PROMPT in system
        tool_outputs = [message for message in payload["messages"] if message["role"] == "tool"]
        if not tool_outputs:
            assert {row["id"] for row in data["sourceCatalog"]} == {first, second}
            requested_reads.append([first])
            model_events.append("request_read:" + first)
            return reply(read_ids=[first])
        if len(tool_outputs) == 1:
            assert rows[0]["summary"] in html.unescape(tool_outputs[0]["content"])
            requested_reads.append([second])
            model_events.append("request_read:" + second)
            return reply(read_ids=[second])
        assert rows[1]["summary"] in html.unescape(tool_outputs[1]["content"])
        model_events.append("draft_research")
        return reply(overview(rows))

    with LLMClient(
        CONFIG, api_key="offline-feedback-test", transport=httpx.MockTransport(model_response)
    ) as model:
        report = query.run_query(
            "KV cache",
            days=30,
            now=NOW,
            repositories=("vllm-project/vllm",),
            github_token="",
            model=model,
            transport=httpx.MockTransport(
                lambda request: pytest.fail("Unexpected real source request")
            ),
        )
        tool_calls = [record for record in model.trace.records if record["kind"] == "tool"]

    assert retrievals == [
        {"terms": ["KV cache"], "sourceIds": []},
        {"terms": ["workspace reuse"], "sourceIds": [first, second]},
    ]
    assert report["researchProcess"]["supplementRounds"][0]["addedSourceIds"] == [first, second]
    assert report["review"]["status"] == "approved"
    assert report["review"]["revisionRounds"] == 1
    assert pr_reviews == {first: 2, second: 1}
    assert report["prCoverage"]["summarized"] == 2
    assert all(row["status"] == "reviewed" for row in report["prProgress"])
    assert all("永久保留" not in row["optimization"] for row in report["prProgress"])
    assert requested_reads == [[first], [second]]
    assert [record["args"]["sourceIds"] for record in tool_calls] == [[first], [second]]
    assert report["researchSynthesis"]["status"] == "approved"
    assert [row["sourceId"] for row in report["researchSynthesis"]["reads"]] == [first, second]
    assert len(report["researchSynthesis"]["attempts"]) == 2
    assert report["researchQuestions"] == revised_questions
    assert report["taxonomy"] == overview(rows)["taxonomy"]
    assert {row["id"] for row in report["references"]} == {first, second}
    document = html_report(report)
    assert all(row["url"] in document for row in rows)
    assert report["abstract"] in document

    runtime = report["researchProcess"]["runtime"]
    assert runtime["status"] == "completed" and runtime["nativeFeedback"] is True
    assert {"from": "FeedbackTransition", "to": "GuardAction"} in runtime["topology"]["edges"]
    assert runtime["visits"]["PlanSupplement"] == runtime["visits"]["FetchSupplement"] == 1
    assert runtime["visits"]["ReviewPR"] == 2 and runtime["visits"]["RevisePR"] == 1
    assert runtime["visits"]["DraftResearch"] == 3 and runtime["visits"]["ReadEvidence"] == 2
    assert runtime["visits"]["ReviewResearch"] == 2 and runtime["visits"]["ReviseResearch"] == 1
    assert runtime["visits"]["CaptureResearch"] == runtime["visits"]["FinishResearch"] == 1
    read_transitions = [row for row in runtime["transitions"] if row["from"] == "read_evidence"]
    assert [row["state"]["readSourceIds"] for row in read_transitions] == [[first], [first, second]]
    assert model_events.count("revise_pr") == model_events.count("revise_research") == 1


def test_query_tiny_deadline_finishes_graph_once_without_starting_model_work(monkeypatch):
    calls = []

    def forbidden(*args, **kwargs):
        pytest.fail("An expired query must not start retrieval")

    monkeypatch.setattr(query, "_search_papers", forbidden)
    monkeypatch.setattr(query, "_search_prs", forbidden)
    with LLMClient(
        CONFIG,
        api_key="offline-feedback-test",
        transport=httpx.MockTransport(lambda request: calls.append(request)),
    ) as model:
        report = query.run_query(
            "KV cache", days=30, now=NOW, github_token="", model=model, max_seconds=0.000001
        )

    assert calls == []
    assert report["researchSynthesis"]["status"] != "approved"
    runtime = report["researchProcess"]["runtime"]
    assert runtime["nativeFeedback"] is True and runtime["status"] == "completed"
    assert runtime["visits"]["CaptureResearch"] == 1
    assert "CollectEvidence" not in runtime["nodes"]
    assert "DraftResearch" not in runtime["nodes"]


@pytest.mark.parametrize("rate_action", ["draft_research", "review_research", "revise_research"])
def test_field_repair_and_rate_limit_wait_are_real_sage_nodes(monkeypatch, rate_action):
    rows = sources()
    first = rows[0]["id"]
    expected_ids = [row["id"] for row in rows]
    requests = Counter()
    repair_inputs = []
    config = ModelConfig(
        base_url="https://model.example.invalid/v1",
        model="deepseek-v4.1-flash",
        provider="opencode-go",
    )
    revised_questions = [
        "建议保持输入和容量不变，交叉重复缓冲复用开关的对照，以独立参考输出核对正确性，同时记录分配次数和尾时延离散度。"
    ]

    monkeypatch.setattr(
        query, "_search_papers", lambda client, terms, *args: ([], coverage("arXiv", [], terms))
    )
    monkeypatch.setattr(
        query,
        "_search_prs",
        lambda client, repository, terms, *args: (
            deepcopy(rows),
            coverage("GitHub", rows, terms, repository),
        ),
    )
    monkeypatch.delenv("RESEARCH_REVIEW_MODEL", raising=False)

    def forbidden(*args, **kwargs):
        pytest.fail("Neither a business-loop callback nor hidden retry may execute")

    monkeypatch.setattr(query._ResearchWorkflow, "run_collected", forbidden)
    monkeypatch.setattr(research_agent, "synthesize_research", forbidden)

    def model_response(request):
        payload = json.loads(request.content)
        system, data = payload["messages"][0]["content"], task(payload)
        if query.SYNTHESIS_PROMPT in system:
            requests["draft_pr"] += 1
            return reply(
                {
                    "prDecisions": [
                        {
                            "sourceId": source_id,
                            "relevance": "direct",
                            "reason": "直接改变缓存状态交接。",
                            "problem": "本次目标是支持缓存缓冲复用。",
                            "optimization": None
                            if source_id == first
                            else "捕获前保存并在回放前恢复元数据。",
                            "effects_and_limits": "作者未报告配对性能测量，收益仍需验证。",
                        }
                        for source_id in data["expectedPRIds"]
                    ],
                    "gaps": [],
                }
            )
        if query.PR_FIELD_REPAIR_PROMPT in system:
            requests["repair_pr_fields"] += 1
            repair_inputs.append(data)
            assert data["expectedPRIds"] == [first]
            assert data["failedFields"][first] == ["optimization"]
            return reply(
                {
                    "prProgress": [
                        {
                            "sourceId": first,
                            "problem": "本次目标是支持缓存缓冲复用。",
                            "optimization": "将工作区保留到请求结束，再在结束时释放。",
                            "effects_and_limits": "作者未报告配对性能测量，收益仍需验证。",
                        }
                    ]
                }
            )
        if verification.REVIEW_PROMPT in system:
            requests["review_pr"] += 1
            source_id = data["requiredPRIds"][0]
            if source_id == first:
                assert (
                    data["candidate"]["prProgress"][0]["optimization"]
                    == "将工作区保留到请求结束，再在结束时释放。"
                )
            return reply(
                {
                    "approved": True,
                    "issues": [],
                    "supplementQueries": [],
                    "gapAssessments": [],
                    "prAssessments": [
                        {
                            "sourceId": source_id,
                            "verdict": "supported",
                            "relevanceSupported": True,
                            "reason": "三段与实际作者说明一致。",
                            "sourceIds": [source_id],
                        }
                    ],
                }
            )

        action = (
            "review_research"
            if READER_REVIEW_PROMPT in system
            else "revise_research"
            if READER_REVISION_PROMPT in system
            else "draft_research"
        )
        requests[action] += 1
        if action == rate_action and requests[action] == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, json={"error": "rate limited"})
        if action == "review_research":
            reject = rate_action == "revise_research" and requests[action] == 1
            return reply(
                {
                    "approved": not reject,
                    "evidenceSupported": True,
                    "mechanismExplained": True,
                    "transferActionable": not reject,
                    "readingPrioritized": True,
                    "issues": ["请加入独立参考输出与交叉重复的对照条件。"] if reject else [],
                }
            )
        if action == "revise_research":
            assert "tools" not in payload
            return reply({"researchQuestions": revised_questions})
        assert READER_PROMPT in system
        if not any(message["role"] == "tool" for message in payload["messages"]):
            return reply(read_ids=expected_ids)
        return reply(overview(rows))

    with LLMClient(
        config, api_key="offline-feedback-test", transport=httpx.MockTransport(model_response)
    ) as model:
        report = query.run_query(
            "KV cache",
            days=30,
            now=NOW,
            github_token="",
            model=model,
            repositories=("vllm-project/vllm",),
        )
        model_records = [record for record in model.trace.records if record["kind"] == "llm"]

    runtime = report["researchProcess"]["runtime"]
    assert runtime["nativeFeedback"] is True
    assert report["review"]["status"] == report["researchSynthesis"]["status"] == "approved"
    assert (
        len(repair_inputs)
        == requests["repair_pr_fields"]
        == runtime["visits"]["RepairPRFields"]
        == 1
    )
    assert runtime["visits"]["ReviewPR"] == 1
    assert requests["draft_pr"] == 1 and requests["review_pr"] == 2
    assert runtime["visits"]["WaitModel"] == 1
    assert runtime["visits"]["CaptureResearch"] == 1
    assert runtime["visits"]["DraftResearch"] == (3 if rate_action == "draft_research" else 2)
    assert runtime["visits"]["ReviewResearch"] == (1 if rate_action == "draft_research" else 2)
    assert runtime["visits"].get("ReviseResearch", 0) == (
        2 if rate_action == "revise_research" else 0
    )
    assert runtime["visits"]["ReadEvidence"] == 1
    assert len(report["researchSynthesis"]["attempts"]) == (
        2 if rate_action == "revise_research" else 1
    )
    assert report["researchSynthesis"]["rateLimitRetries"] == 1
    assert report["researchSynthesis"]["modelRateLimits"][0]["action"] == rate_action
    assert report["researchSynthesis"]["modelRateLimits"][0]["retryAfterSeconds"] == 1
    assert any(record.get("http_status") == 429 for record in model_records)
    transitions = [(row["from"], row["to"]) for row in runtime["transitions"]]
    assert ("draft_pr", "repair_pr_fields") in transitions
    assert ("repair_pr_fields", "review_pr") in transitions
    assert (rate_action, "route_research") in transitions
    assert ("route_research", "wait_model") in transitions
    assert ("wait_model", rate_action) in transitions
    assert [(row["sourceId"]) for row in report["researchSynthesis"]["reads"]] == expected_ids
    assert {row["id"] for row in report["references"]} == set(expected_ids)
