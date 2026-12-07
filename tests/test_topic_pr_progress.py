"""Keep PR daily prose bound to its original evidence and available on partial runs."""

import json
from datetime import datetime, timezone

import httpx
import pytest

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import query, verification


@pytest.fixture(autouse=True)
def isolate_legacy_pr_replay(monkeypatch):
    monkeypatch.setattr(query, "read_evidence", lambda *args, **kwargs: [])


def progress_fields(
    source_id="pr-vllm-701", effect="作者报告单负载时延为10 ms，其他负载仍待核查。"
):
    return {
        "sourceId": source_id,
        "problem": "旧路径重复传输缓存元数据。",
        "optimization": "复用已有缓存元数据，减少重复传输。",
        "effects_and_limits": effect,
    }


@pytest.mark.parametrize("model_available", [True, False])
def test_pr_material_is_preserved_after_independent_missing_paper_supplements(
    monkeypatch, model_available
):
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    source_id = "pr-vllm-701"
    stages, model_calls = [], []

    def sources(request):
        if request.url.host == "export.arxiv.org":
            return httpx.Response(503)
        assert request.url.host == "api.github.com"
        row = {
            "number": 701,
            "repository_url": "https://api.github.com/repos/vllm-project/vllm",
            "title": "KV cache metadata reuse",
            "state": "open",
            "body": (
                "KV cache metadata was repeatedly transferred. Reuse existing metadata. "
                "The author reports 10 ms latency in one workload."
            ),
            "created_at": "2026-11-21T17:00:00Z",
            "updated_at": "2026-11-21T17:00:00Z",
            "closed_at": None,
            "pull_request": {
                "html_url": "https://github.com/vllm-project/vllm/pull/701",
                "merged_at": None,
            },
        }
        return httpx.Response(
            200, json={"total_count": 1, "incomplete_results": False, "items": [row]}
        )

    def model_response(request):
        if not model_available:
            return httpx.Response(503)
        system = json.loads(request.content)["messages"][0]["content"]
        if verification.REVIEW_PROMPT in system:
            model_calls.append("review")
            output = {
                "approved": True,
                "issues": [],
                "supplementQueries": [],
                "gapAssessments": [],
                "prAssessments": [
                    {
                        "sourceId": source_id,
                        "verdict": "supported",
                        "relevanceSupported": True,
                        "reason": "三段与对应作者说明一致。",
                        "sourceIds": [source_id],
                    }
                ],
            }
        else:
            model_calls.append("write")
            output = {
                "prDecisions": [
                    {
                        **progress_fields(),
                        "relevance": "direct",
                        "reason": "直接复用缓存元数据，改变重复传输路径。",
                    }
                ],
                "gaps": [],
            }
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(output)}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 200},
            },
        )

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture"),
        transport=httpx.MockTransport(model_response),
        api_key="fixture-key",
    ) as model:
        result = query.run_query(
            "KV cache",
            days=1,
            now=datetime(2026, 11, 22, 1, tzinfo=timezone.utc),
            repositories=("vllm-project/vllm",),
            github_token="",
            model=model,
            transport=httpx.MockTransport(sources),
            progress=stages.append,
        )
    assert len(result["researchProcess"]["supplementRounds"]) == 2
    assert any(stage.startswith("supplementing") for stage in stages)
    assert len(result["prProgress"]) == len(result["pullRequests"]) == 1
    entry = result["prProgress"][0]
    assert entry["sourceId"] == source_id and entry["sourceIds"] == [source_id]
    assert entry["workId"] == "github:vllm-project/vllm#701"
    assert entry["url"] == "https://github.com/vllm-project/vllm/pull/701"
    assert all(entry[field] for field in verification.PROSE_FIELDS)
    if model_available:
        assert model_calls == ["write", "review"]
        assert entry["status"] == "reviewed"
        assert entry["effects_and_limits"] == progress_fields()["effects_and_limits"]
        assert result["review"]["publicationCitationCheck"] == {
            "checkedStatements": 1,
            "sourceIds": [source_id],
        }
    else:
        assert entry["status"] == "metadata_only"
        assert "10 ms" in entry["optimization"]
        assert result["synthesisStatus"] == "unavailable"


@pytest.mark.parametrize(
    "body,effect",
    [
        ("Benchmark latency is 10 ms.", "时延为20 ms。"),
        ("PR #10 updated on 2026-11-22.", "时延为10 ms。"),
        ("Benchmark not supplied.\n```diff\n+ latency = 10 ms\n```", "时延为10 ms。"),
        ("Benchmark not supplied. ```diff + latency = 10 ms ```", "时延为10 ms。"),
        ("Benchmark not supplied. ```patch + latency = 10 ms", "时延为10 ms。"),
    ],
)
def test_pr_measurements_require_same_source_body_outside_diff(body, effect):
    candidate = {
        "sections": [],
        "taxonomy": [],
        "gaps": [],
        "prProgress": [progress_fields(effect=effect)],
    }
    sources = [
        {
            "id": "pr-vllm-701",
            "repository": "vllm-project/vllm",
            "summary": body,
            "createdAt": "2026-11-22T10:00:00Z",
            "number": 10,
        }
    ]
    with pytest.raises(verification.CitationError, match="measurement"):
        verification.validate_citations(candidate, sources)
    sources.append(
        {
            "id": "pr-vllm-702",
            "repository": "vllm-project/vllm",
            "summary": effect,
        }
    )
    with pytest.raises(verification.CitationError, match="measurement"):
        verification.validate_citations(candidate, sources)
