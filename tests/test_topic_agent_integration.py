"""Exercise the real SAGE graph and tool reader through the public query function."""

import json
from copy import deepcopy
from datetime import datetime, timezone

import httpx
import pytest
from test_topic_pr_coverage import pr_sources

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import query
from sage_vllm_daily.topics.reports import html_report
from sage_vllm_daily.topics.research_agent import (
    READER_PROMPT,
    READER_REVIEW_PROMPT,
    READER_REVISION_PROMPT,
)


@pytest.fixture(autouse=True)
def keep_pr_reader_test_scope(monkeypatch):
    """The paper lane has its own native integration tests."""
    monkeypatch.setattr(query, "_make_paper_session", lambda *args, **kwargs: None)


@pytest.mark.parametrize("reader_approved", [True, False])
@pytest.mark.parametrize("expire_after_review", [False, True])
def test_query_runs_sage_tool_read_and_independent_synthesis_review(
    monkeypatch, reader_approved, expire_after_review
):
    deadlines = []
    original_deadline = query.Deadline

    def tracked_deadline(seconds):
        deadline = original_deadline(seconds)
        deadlines.append(deadline)
        return deadline

    monkeypatch.setattr(query, "Deadline", tracked_deadline)
    source = pr_sources("vllm-project/vllm", 1)[0]
    source["summary"] = (
        "KV cache metadata is retained before capture and restored into shared replay buffers. "
        "The author reports no paired latency measurement."
    )

    def source_coverage(kind, rows, repository=None):
        return {
            "source": kind,
            "status": "complete",
            "returned": len(rows),
            "note": "Frozen integration evidence.",
            **({"repository": repository} if repository else {}),
        }

    monkeypatch.setattr(query, "_search_papers", lambda *args: ([], source_coverage("arXiv", [])))
    monkeypatch.setattr(
        query,
        "_search_prs",
        lambda client, repository, *args: (
            [deepcopy(source)],
            source_coverage("GitHub", [source], repository),
        ),
    )
    candidate = query.Synthesis().model_dump()
    candidate.update(
        prDecisions=[
            {"sourceId": source["id"], "relevance": "direct", "reason": "改变缓存捕获与回放缓冲。"}
        ],
        prProgress=[
            {
                "sourceId": source["id"],
                "problem": "本次目标是保留捕获与回放所需的缓存元数据。",
                "optimization": "捕获前保留元数据，再恢复到共享回放缓冲。",
                "effects_and_limits": "作者未报告配对时延测量。",
            }
        ],
        references=[],
    )
    monkeypatch.setattr(query, "_synthesize", lambda *args, **kwargs: deepcopy(candidate))
    monkeypatch.setattr(
        query,
        "review_candidate",
        lambda *args, **kwargs: {
            "approved": True,
            "issues": [],
            "supplementQueries": [],
            "gapAssessments": [],
            "prAssessments": [
                {
                    "sourceId": source["id"],
                    "verdict": "supported",
                    "relevanceSupported": True,
                    "reason": "与作者的元数据说明一致。",
                    "sourceIds": [source["id"]],
                }
            ],
        },
    )
    draft = {
        "abstract": "当前材料可借鉴的是将元数据保存与共享回放缓冲恢复分开处理；性能收益仍需配对验证。",
        "researchQuestions": [
            "固定缓存容量和请求序列，对照是否保留元数据，测量回放失败数与尾时延。"
        ],
        "sections": [
            {
                "title": "可借鉴的状态交接",
                "paragraphs": [
                    "建议先确认共享缓冲的生命周期，再分别验证捕获前保存和回放前恢复的状态。"
                ],
                "sourceIds": [source["id"]],
            },
            {
                "title": "优先阅读",
                "paragraphs": [
                    "先读该 PR 的作者说明中保留与恢复元数据的段落，核对共享缓冲的使用前提。"
                ],
                "sourceIds": [source["id"]],
            },
        ],
        "taxonomy": [
            {
                "problem": "捕获与回放之间的元数据状态交接",
                "approach": "捕获前保留元数据，回放前恢复到共享缓冲。",
                "tradeoff": "共享缓冲的生命周期需匹配；材料未提供配对性能测量。",
                "sourceIds": [source["id"]],
            }
        ],
        "evidenceUses": [{"sourceId": source["id"], "quote": source["summary"][:84]}],
    }
    calls, stages = [], []

    def model_response(request):
        payload = json.loads(request.content)
        messages = payload["messages"]
        if READER_REVIEW_PROMPT in messages[0]["content"]:
            calls.append("independent_review")
            if expire_after_review:
                deadlines[0].expires = 0
            assert source["summary"] in messages[1]["content"]
            output = {
                "approved": reader_approved,
                "evidenceSupported": True,
                "mechanismExplained": True,
                "transferActionable": reader_approved,
                "readingPrioritized": True,
                "issues": [] if reader_approved else ["验证步骤仍需具体到共享缓冲的失败条件。"],
            }
        elif READER_REVISION_PROMPT in messages[0]["content"]:
            calls.append("revise")
            assert "tools" not in payload
            assert source["summary"] in messages[1]["content"]
            output = {}
        else:
            assert READER_PROMPT in messages[0]["content"]
            if not any(message["role"] == "tool" for message in messages):
                calls.append("read_sources")
                assert payload["tools"][0]["function"]["name"] == "read_sources"
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "read-captured-source",
                                            "type": "function",
                                            "function": {
                                                "name": "read_sources",
                                                "arguments": json.dumps(
                                                    {"sourceIds": [source["id"]]}
                                                ),
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {"total_tokens": 100},
                    },
                )
            calls.append("synthesize")
            assert source["summary"] in next(
                message["content"] for message in messages if message["role"] == "tool"
            )
            output = draft
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(output)}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 100},
            },
        )

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="integration-reader"),
        transport=httpx.MockTransport(model_response),
        api_key="integration-key",
    ) as model:
        report = query.run_query(
            "KV cache",
            days=30,
            now=datetime(2026, 11, 23, tzinfo=timezone.utc),
            repositories=("vllm-project/vllm",),
            github_token="",
            model=model,
            progress=stages.append,
            transport=httpx.MockTransport(lambda request: pytest.fail("Unexpected source request")),
        )
    runtime = report["researchProcess"]["runtime"]
    assert runtime["engine"] == "sage-local"
    assert runtime["nativeFeedback"] is True
    assert {"from": "FeedbackTransition", "to": "GuardAction"} in runtime["topology"]["edges"]
    assert report["review"]["status"] == "approved"
    assert report["researchSynthesis"]["readSourceIds"] == [source["id"]]
    expected_rounds = 1 if reader_approved or expire_after_review else 3
    assert runtime["visits"]["DraftResearch"] == 2
    assert runtime["visits"]["ReadEvidence"] == 1
    assert runtime["visits"]["ReviewResearch"] == expected_rounds
    assert runtime["visits"].get("ReviseResearch", 0) == expected_rounds - 1
    assert runtime["visits"]["CaptureResearch"] == 1
    assert runtime["visits"]["FinishResearch"] == 1
    assert calls == ["read_sources", "synthesize", "independent_review"] + [
        stage for _ in range(expected_rounds - 1) for stage in ("revise", "independent_review")
    ]
    assert len(report["researchSynthesis"]["reads"]) == 1
    assert len(report["researchSynthesis"]["attempts"]) == expected_rounds
    document = html_report(report)
    if reader_approved:
        assert report["researchSynthesis"]["status"] == "approved"
        assert report["abstract"] == draft["abstract"]
        assert report["sections"][1]["title"] == "优先阅读"
        assert report["taxonomy"] == draft["taxonomy"]
        assert report["references"][0]["id"] == source["id"]
        assert report["references"][0]["url"] == source["url"]
        rendered = document.split('<section id="research-analysis">', 1)[1].split(
            '<section id="pull-requests">', 1
        )[0]
        assert draft["abstract"] in rendered
        assert source["url"] in rendered
    else:
        assert report["researchSynthesis"]["status"] == "needs_review"
        assert report["sections"] == report["taxonomy"] == []
        assert draft["abstract"] not in document
