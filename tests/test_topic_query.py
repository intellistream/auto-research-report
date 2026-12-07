import html
import json
from datetime import datetime, timezone

import httpx
import pytest

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import query
from sage_vllm_daily.topics.reports import html_report
from sage_vllm_daily.topics.verification import REVIEW_PROMPT

NOW = datetime(2026, 11, 17, 1, tzinfo=timezone.utc)
PAPER_ID = "arxiv-2611.12345"
PR_ID = "pr-vllm-701"


@pytest.fixture(autouse=True)
def isolate_legacy_pr_replay(monkeypatch):
    # A3 has its own full transport replay in test_topic_research_synthesis.py.
    monkeypatch.setattr(query, "read_evidence", lambda *args, **kwargs: [])


def evidence_response(request):
    if request.url.host == "export.arxiv.org":
        assert "authorization" not in request.headers
        if "199101010000" in request.url.params["search_query"]:
            return httpx.Response(
                200,
                text="""<feed xmlns="http://www.w3.org/2005/Atom"
              xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
              <opensearch:totalResults>0</opensearch:totalResults>
              <opensearch:startIndex>0</opensearch:startIndex>
              <opensearch:itemsPerPage>24</opensearch:itemsPerPage></feed>""",
            )
        assert "submittedDate:[202611161600 TO 202611170100]" in request.url.params["search_query"]
        return httpx.Response(
            200,
            text="""<feed xmlns="http://www.w3.org/2005/Atom"
              xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
              <opensearch:totalResults>1</opensearch:totalResults>
              <opensearch:startIndex>0</opensearch:startIndex>
              <opensearch:itemsPerPage>12</opensearch:itemsPerPage>
              <entry><id>https://arxiv.org/abs/2611.12345v2</id>
                <title>KV Cache Sharing</title><summary>Experiments study cache reuse.</summary>
                <published>2026-11-16T23:00:00Z</published><updated>2026-11-17T00:00:00Z</updated>
                <author><name>Test Author</name></author><category term="cs.DC"/>
              </entry></feed>""",
        )
    assert request.url.host == "api.github.com"
    scope = request.url.params["q"]
    assert '"KV cache" in:title,body is:public' in scope
    assert "updated:2026-11-16T16:00:00Z..2026-11-17T01:00:00Z" in scope
    if "repo:vllm-project/vllm-ascend" in scope:
        return httpx.Response(429)
    assert "repo:vllm-project/vllm is:pr" in scope
    assert request.headers["Authorization"] == "Bearer fake-github-token"
    row = {
        "number": 701,
        "repository_url": "https://api.github.com/repos/vllm-project/vllm",
        "state": "closed",
        "title": "KV cache cleanup",
        "body": "The patch changes cleanup after a repeated request.",
        "created_at": "2026-11-15T00:43:18Z",
        "updated_at": "2026-11-16T17:30:00Z",
        "closed_at": "2026-11-16T17:30:00Z",
        "pull_request": {
            "html_url": "https://github.com/vllm-project/vllm/pull/701",
            "merged_at": "2026-11-16T17:30:00Z",
        },
    }
    return httpx.Response(
        200,
        json={
            "total_count": 3,
            "incomplete_results": False,
            "items": [
                row,
                {**row, "repository_url": "https://api.github.com/repos/private/private"},
                {**row, "title": "Unrelated PR"},
            ],
        },
    )


@pytest.mark.parametrize("gap_citation", [PAPER_ID, "made-up"])
def test_query_keeps_evidence_and_validates_gap_citations(monkeypatch, gap_citation):
    monkeypatch.setattr(query, "_last_arxiv_request", 0.0)
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    progress = []

    def synthesize(request):
        payload = json.loads(request.content)
        messages = payload["messages"]
        user_input = messages[1]["content"]
        if REVIEW_PROMPT not in messages[0]["content"]:
            assert PAPER_ID in user_input and PR_ID in user_input
        assert "fake-github-token" not in user_input
        review = {
            "approved": True,
            "issues": [],
            "supplementQueries": [],
            "prAssessments": [
                {
                    "sourceId": PR_ID,
                    "verdict": "supported",
                    "relevanceSupported": True,
                    "reason": "对应PR的三段与实际来源一致。",
                    "sourceIds": [PR_ID],
                }
            ],
            "gapAssessments": [
                {
                    "gapId": "gap-1",
                    "verdict": "supported",
                    "reason": "当前摘录支持限定到缓存容量的待验证问题。",
                    "sourceIds": [PAPER_ID],
                }
            ],
        }
        if REVIEW_PROMPT in messages[0]["content"]:
            decoded = html.unescape(html.unescape(user_input))
            scoped = json.JSONDecoder().raw_decode(decoded[decoded.index("{") :])[0]
            if not scoped["requiredPRIds"]:
                review["prAssessments"] = []
            if not scoped["requiredGapBindings"]:
                review["gapAssessments"] = []
        synthesis = {
            "prDecisions": [
                {
                    "sourceId": PR_ID,
                    "relevance": "direct",
                    "reason": "作者说明直接改变重复请求后的缓存清理路径。",
                    "problem": "重复请求后需要清理缓存状态。",
                    "optimization": "调整重复请求后的缓存清理。",
                    "effects_and_limits": "本次摘录未见配对性能测试数据。",
                }
            ],
            "abstract": "重复请求下的缓存复用是两份来源共同涉及的问题。",
            "researchQuestions": ["重复请求可能影响哪些缓存行为？"],
            "sections": [
                {
                    "title": "重复请求",
                    "paragraphs": ["工程结果需进一步测试。"],
                    "sourceIds": [PR_ID],
                }
            ],
            "taxonomy": [],
            "gaps": [
                {
                    "title": "缓存复用上限",
                    "observation": "摘录未提供内存占用随并发数变化的测量。",
                    "question": "缓存容量有限时复用对尾时延有何影响？",
                    "validation": "固定请求分布，比较复用开关下的 p99 时延。",
                    "sourceIds": [gap_citation],
                }
            ],
        }
        output = review if REVIEW_PROMPT in messages[0]["content"] else synthesis
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": json.dumps(output)},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="test-model"),
        transport=httpx.MockTransport(synthesize),
        api_key="fake-model-token",
    ) as model:
        result = query.run_query(
            "  KV cache ",
            days=1,
            now=NOW,
            github_token="fake-github-token",
            progress=progress.append,
            transport=httpx.MockTransport(evidence_response),
            model=model,
        )
    expected_progress = ["searching", "synthesizing"]
    if gap_citation == PAPER_ID:
        expected_progress.append("reviewing")
    expected_progress.append("reading_evidence")
    assert [
        stage for index, stage in enumerate(progress) if index == 0 or stage != progress[index - 1]
    ] == expected_progress
    assert result["queryPlan"]["originalQuery"] == "  KV cache "
    assert result["asOf"] == result["coverage"]["startDate"] == "2026-11-17"
    assert [source["status"] for source in result["coverage"]["sources"]] == [
        "complete",
        "limited",
        "unavailable",
        "complete",
    ]
    assert [paper["id"] for paper in result["papers"]] == [PAPER_ID]
    assert [
        (pr["id"], pr["event"], pr["state"], pr["eventAt"]) for pr in result["pullRequests"]
    ] == [(PR_ID, "merged", "merged", "2026-11-16T17:30:00Z")]
    if gap_citation == PAPER_ID:
        # The current PR writer does not produce a research body. Its approval
        # stays available as a receipt but cannot approve the overall research.
        assert result["synthesisStatus"] == "unavailable"
        assert result["review"]["status"] == "unavailable"
        assert result["prReview"]["status"] == "approved"
        assert result["quality"]["bodyProduced"] is False
        assert result["review"]["reviewedGapCount"] == 1
        assert result["review"]["gapAssessments"][0]["verdict"] == "supported"
        assert result["gaps"][0]["status"] == "待验证假设"
        assert {ref["id"] for ref in result["references"]} == {PR_ID, PAPER_ID}
    else:
        assert result["synthesisStatus"] == "unavailable"
        assert result["review"]["status"] == "unavailable"
        assert result["prReview"]["status"] == "needs_review"
        assert result["researchProcess"]["stopReason"] == "synthesis_unavailable"
        assert result["gaps"] == result["references"] == []

    document = html_report(result)
    assert "部分来源暂不可用" in document
    assert "检索与综合方法" not in document
    assert "首次提交于 2026-11-17" in document
    assert "2026-11-17 合入 · 当前状态 已合入" in document
    assert 'href="https://arxiv.org/abs/2611.12345v2"' in document
    assert "fake-github-token" not in document
    assert "本次研究缺口的证据审查尚未完成" in document

    result["papers"][0]["url"] = "javascript:alert(1)"
    with pytest.raises(ValueError, match="public HTTP"):
        html_report(result)


def test_search_qualifiers_cannot_escape_the_topic_phrase(monkeypatch):
    monkeypatch.delenv("LONGCAT_API_KEY", raising=False)
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    monkeypatch.setattr(query, "_last_arxiv_request", 0.0)
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)

    def no_results(request):
        if request.url.host == "api.github.com":
            assert request.url.params["q"].startswith('"cache" in:title,body is:public ')
            assert request.url.params["q"].count("repo:") == 1
            return httpx.Response(
                200, json={"total_count": 0, "incomplete_results": False, "items": []}
            )
        assert "ti:cache" in request.url.params["search_query"]
        assert "private" not in request.url.params["search_query"]
        return httpx.Response(503)

    result = query.run_query(
        'cache" OR repo:private/private',
        days=1,
        now=NOW,
        github_token="",
        transport=httpx.MockTransport(no_results),
    )
    assert result["synthesisStatus"] == "unavailable"
    assert result["quality"]["status"] == "unavailable"
    assert result["coverage"]["sources"][0]["status"] == "unavailable"
    assert not (result["papers"] or result["pullRequests"] or result["gaps"])


@pytest.mark.parametrize(
    ("keyword", "normalized"), [("C++", "C++"), ("P/D", "P D"), ("kv-cache", "kv cache")]
)
def test_search_preserves_technical_keywords(keyword, normalized):
    assert query._search_terms(query.normalize_query(keyword), None) == [normalized]
