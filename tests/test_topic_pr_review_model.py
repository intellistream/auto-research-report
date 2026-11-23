"""Research PR review selects the intended client without changing draft roles."""

import json
from collections import Counter
from copy import deepcopy
from threading import Lock

import httpx
import pytest
from test_topic_feedback_integration import coverage, reply, task
from test_topic_pr_repair import draft, review, source, workflow

from sage_vllm_daily.agents.harness import LLMClient, RoleConfig
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import query
from sage_vllm_daily.topics.agent_runtime import run_research_graph
from sage_vllm_daily.topics.feedback_controller import ResearchController
from sage_vllm_daily.topics.verification import REVIEW_PROMPT


@pytest.mark.parametrize(
    "provider,base_model,role_model,environment_model,expected",
    [
        ("opencode-go", "deepseek-v4.1-flash", None, None, "deepseek-v4-pro"),
        ("opencode-go", "deepseek-v4.1-flash", "role-review", None, "role-review"),
        (
            "opencode-go",
            "deepseek-v4.1-flash",
            "role-review",
            "environment-review",
            "environment-review",
        ),
        ("longcat", "LongCat-2.5", None, None, "LongCat-2.5"),
        ("longcat", "LongCat-2.5", "role-review", None, "role-review"),
        ("sage", "Qwen/Qwen3.5-35B-A3B", None, None, "Qwen/Qwen3.5-35B-A3B"),
    ],
)
def test_pr_review_model_priority_updates_config_and_payload_with_shared_transport(
    monkeypatch, provider, base_model, role_model, environment_model, expected
):
    monkeypatch.delenv("RESEARCH_REVIEW_MODEL", raising=False)
    if environment_model is not None:
        monkeypatch.setenv("RESEARCH_REVIEW_MODEL", environment_model)
    sources = [source(701)]
    state = workflow(sources)
    requests, borrowed = [], []
    original_review = query.review_candidate

    def inspect_review(_query, candidate, coverage, evidence, reviewer, deadline):
        borrowed.append(reviewer)
        assert reviewer.config.model == reviewer.roles["review"].model == expected
        assert reviewer.roles["review"].temperature == 0.13
        return original_review(_query, candidate, coverage, evidence, reviewer, deadline)

    def respond(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert payload["model"] == expected
        return reply(review([sources[0]]))

    monkeypatch.setattr(query, "review_candidate", inspect_review)
    with LLMClient(
        ModelConfig(
            base_url="https://model.example.invalid/v1", model=base_model, provider=provider
        ),
        roles={"review": RoleConfig(model=role_model, temperature=0.13)},
        api_key="offline-review-key",
        transport=httpx.MockTransport(respond),
    ) as model:
        state.model = model
        result = state._review(draft(sources))
        assert result["approved"]
        assert model.config.model == base_model and model.roles["review"].model == role_model
        assert borrowed[0].trace is model.trace and borrowed[0]._client is model._client
        assert borrowed[0]._owns_client is False
        borrowed[0].close()
        assert not model._client.is_closed
        assert [record["model"] for record in model.trace.records if record["kind"] == "llm"] == [
            expected
        ]
    assert len(requests) == 1


def test_invalid_explicit_review_model_is_not_hidden_by_a_valid_role_override(monkeypatch):
    monkeypatch.setenv("RESEARCH_REVIEW_MODEL", "invalid model name")
    sources = [source(701)]
    state = workflow(sources)
    with LLMClient(
        ModelConfig(
            base_url="https://model.example.invalid/v1",
            model="deepseek-v4.1-flash",
            provider="opencode-go",
        ),
        roles={"review": RoleConfig(model="role-review")},
        api_key="offline-review-key",
        transport=httpx.MockTransport(
            lambda request: pytest.fail("Invalid configuration must not call the model")
        ),
    ) as model:
        state.model = model
        with pytest.raises(ValueError, match="Invalid research review model name"):
            state._review(draft(sources))
    assert state.diagnostics[-1]["errorType"] == "ValueError"


def test_bare_pr_workflow_test_double_is_passed_through_unchanged(monkeypatch):
    sources = [source(701)]
    state = workflow(sources)
    bare = state.model
    passed = []

    def inspect_review(_query, candidate, coverage, evidence, reviewer, deadline):
        passed.append(reviewer)
        return review(sources)

    monkeypatch.setattr(query, "review_candidate", inspect_review)
    assert state._review(draft(sources))["approved"]
    assert passed == [bare]


def test_true_sage_rejects_reversed_operation_even_when_pro_approves_then_revises_only_that_pr(
    monkeypatch,
):
    monkeypatch.delenv("RESEARCH_REVIEW_MODEL", raising=False)
    repository = "vllm-project/vllm-ascend"
    bad_id, good_id = "pr-vllm-ascend-22115", "pr-vllm-ascend-21569"
    bad_optimization = (
        "按草稿自身配方加载并保留未量化草稿的浮点KV，独立解析融合投影；"
        "对全MLA查询做共享per-token/head去量化并散射FP8 staging行，"
        "向DCP流程传匹配Q descale与FP8当前KV并请求LSE。"
    )
    corrected = "对完整MLA查询使用共享per-token/head descale做量化，再将FP8暂存行散射到分页KV缓存。"
    primary_body = (
        "Enable QuantFlashMLA decode for Kimi DSpark C8 drafts.\n"
        "- Load the draft's own ModelSlim recipe and preserve floating KV storage for unquantized drafts. "
        "Resolve the fused projection methods independently of KV precision.\n"
        "- Quantize the full MLA query with a shared per-token/head descale and scatter the writer's "
        "FP8 staging rows into the paged KV cache.\n"
        "- Pass the matching Q descales and FP8 current KV to the existing DCP attention flow, "
        "and request LSE for the merge."
    )
    rows = [
        {
            **source(number),
            "id": source_id,
            "repository": repository,
            "workId": f"github:{repository}#{number}",
            "url": f"https://github.com/{repository}/pull/{number}",
            "title": "QuantFlashMLA decode integration",
            "summary": body,
        }
        for number, source_id, body in (
            (22115, bad_id, primary_body),
            (
                21569,
                good_id,
                "Keep the RoPE layout and pass Q and KV descale parameters to the FP8 MLA operator.",
            ),
        )
    ]
    monkeypatch.setattr(
        query, "_search_papers", lambda client, terms, *args: ([], coverage("arXiv", [], terms))
    )
    monkeypatch.setattr(
        query,
        "_search_prs",
        lambda client, selected_repository, terms, *args: (
            deepcopy(rows),
            coverage("GitHub", rows, terms, selected_repository),
        ),
    )
    written, reviewer_calls = [], Counter()
    lock = Lock()

    def respond(request):
        payload = json.loads(request.content)
        system, data = payload["messages"][0]["content"], task(payload)
        if query.SYNTHESIS_PROMPT in system:
            assert payload["model"] == "deepseek-v4.1-flash"
            revision = "previousDraft" in data
            written.append(data["expectedPRIds"])
            if revision:
                assert data["expectedPRIds"] == [bad_id]
                assert all(issue["kind"] == "unsupported_claim" for issue in data["issues"])
                assert any("quantize" in issue["reason"] for issue in data["issues"])
            decisions = [
                {
                    "sourceId": source_id,
                    "relevance": "direct",
                    "reason": "直接适配MLA解码路径。",
                    "problem": "本次目标是适配量化MLA解码。",
                    "optimization": (corrected if revision else bad_optimization)
                    if source_id == bad_id
                    else "保持RoPE布局并传递Q与KV descale参数。",
                    "effects_and_limits": "本次摘录描述接入机制，尚不能单独支持性能收益归因。",
                }
                for source_id in data["expectedPRIds"]
            ]
            return reply({"prDecisions": decisions, "gaps": []})
        assert REVIEW_PROMPT in system
        assert payload["model"] == "deepseek-v4-pro"
        assert "不能只核对技术名词相同" in system
        assert "unsupported_claim" in system and "缺少性能实验" in system
        source_id = data["requiredPRIds"][0]
        with lock:
            reviewer_calls[source_id] += 1
        # Reproduce the observed false approval; the program guard must override it.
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
                        "reason": "模拟Pro错误批准。",
                        "sourceIds": [source_id],
                    }
                ],
            }
        )

    with LLMClient(
        ModelConfig(
            base_url="https://model.example.invalid/v1",
            model="deepseek-v4.1-flash",
            provider="opencode-go",
        ),
        api_key="offline-direction-test",
        transport=httpx.MockTransport(respond),
    ) as model:
        state = workflow(rows)
        state.model, state.query, state.repositories = model, "QuantFlashMLA", (repository,)
        controller = ResearchController(
            state, ["QuantFlashMLA"], state.deadline, include_research=False
        )
        result, runtime = run_research_graph(controller, ["QuantFlashMLA"])
    assert [check["approved"] for check in state.checks] == [False, True]
    rejected = next(row for row in state.checks[0]["prAssessments"] if row["sourceId"] == bad_id)
    assert rejected["verdict"] == "unsupported" and rejected["relevanceSupported"] is True
    assert state.checks[1]["reusedPRIds"] == [good_id]
    assert reviewer_calls == {bad_id: 2, good_id: 1}
    assert written == [[bad_id, good_id], [bad_id]]
    assert any(row["code"] == "pr_operation_direction_conflict" for row in state.diagnostics)
    assert state.rounds == [] and state.review_status == "approved"
    assert (
        next(row for row in result["prProgress"] if row["sourceId"] == bad_id)["optimization"]
        == corrected
    )
    assert state.pull_requests[0]["summary"] == primary_body
    assert runtime["nativeFeedback"] is True
    assert runtime["visits"]["ReviewPR"] == 2 and runtime["visits"]["RevisePR"] == 1
    assert runtime["visits"]["CaptureResearch"] == 1
