"""Offline P2B regressions: faithful prose, retained drafts and bounded stage routing."""

import json
import threading
import time
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
import test_topic_research_synthesis as replay_fixture
from pydantic import ValidationError
from test_topic_research_quality import research_report
from test_topic_research_synthesis import reading, response, unpack

from sage_vllm_daily import config
from sage_vllm_daily.agents.harness import (
    Budget,
    BudgetExceeded,
    HarnessError,
    LLMClient,
    RoleConfig,
)
from sage_vllm_daily.topics import research_synthesis as synthesis
from sage_vllm_daily.topics.model_budget import CountedModel, ModelAttemptLimit
from sage_vllm_daily.topics.quality import apply_research_quality, evaluate_research_quality
from sage_vllm_daily.topics.verification import CitationError, Deadline, ResearchDeadline


@pytest.mark.parametrize(
    "source,claim",
    [
        ("On A100, throughput increases 20%.", "在 A100 上，吞吐提升 20%。"),
        ("On H100, throughput increases 20%.", "在 H100 上，吞吐提升 20%。"),
        ("On 910B, throughput increases 20%.", "在 910B 上，吞吐提升 20%。"),
        ("On A5, throughput increases 20%.", "在 A5 上，吞吐提升 20%。"),
        ("On Ascend, throughput increases 20%.", "在 Ascend 上，吞吐提升 20%。"),
        ("At batch size 32, throughput increases 20%.", "批量为 32 时，吞吐提升 20%。"),
        (
            "Separating prefill and decode reduces interference.",
            "Separating prefill and decode reduces interference.",
        ),
        (
            "Separating prefill and decode reduces interference.",
            "分离 prefill 与 decode 可降低相互干扰。",
        ),
        (
            "Latency decreased by 40% and throughput increased by 20%.",
            "吞吐提升 20% 且时延降低 40%。",
        ),
        ("At batch size 32 throughput increases 20%.", "批量为 32 时，吞吐提升 20%。"),
    ],
)
def test_faithful_translation_and_qualitative_mechanisms_pass(source, claim):
    excerpt = {"text": source, "context": source}
    assert all(
        synthesis._supported_claim(part, context, excerpt)
        for part, context in synthesis._claims(claim)
        if synthesis._GAIN.search(part) or synthesis.extract_numbers(part)
    )


@pytest.mark.parametrize(
    "source,claim",
    [
        ("On A100, throughput increases 20%.", "在 A100 上，吞吐提升 80%。"),
        ("On A100, throughput increases 20%.", "吞吐提升 20%。"),
        ("On A100, throughput increases 20%.", "在 H100 上，吞吐提升 20%。"),
        ("Latency is 10 ms.", "时延为 10 s。"),
        ("At batch size 32, throughput increases 20%.", "批量为 64 时，吞吐提升 20%。"),
        ("On A100 with caching enabled, throughput increases 20%.", "在 A100 上，吞吐提升 20%。"),
        (
            "Latency decreased by 40% and throughput increased by 20%.",
            "吞吐提升 40% 且时延降低 20%。",
        ),
    ],
)
def test_numeric_unit_and_condition_tampering_stays_rejected(source, claim):
    excerpt = {"text": source, "context": source}
    assert not all(
        synthesis._supported_claim(part, context, excerpt)
        for part, context in synthesis._claims(claim)
        if synthesis._GAIN.search(part) or synthesis.extract_numbers(part)
    )


def draft_fixture():
    paper = {
        "id": "paper-p2b",
        "summary": "On A100, throughput increases 20%. "
        "Separating prefill and decode reduces interference.",
    }
    draft = {
        "abstract": "分离 prefill 与 decode 可降低相互干扰。",
        "abstractSourceIds": [paper["id"]],
        "researchQuestions": ["分离机制与工程边界是什么？"],
        "sections": [
            {"title": title, "paragraphs": [text], "sourceIds": [paper["id"]]}
            for title, text in [
                ("瓶颈与路线", "分离 prefill 与 decode 可降低相互干扰。"),
                ("论文机制", "在 A100 上，吞吐提升 20%。"),
                ("工程边界", "摘录未覆盖跨平台实验，需要另行验证。"),
            ]
        ],
        "taxonomy": [],
        "gaps": [],
    }
    draft["sections"][1]["paragraphs"].append("在 A100 上，吞吐提升 80%。")
    plan = {
        "questions": [{"id": "q1", "text": draft["researchQuestions"][0]}],
        "requestedOutputs": [],
    }
    return paper, draft, plan


@pytest.mark.parametrize("repair", ["invalid", "fixed", "unavailable", "wrong_path"])
def test_local_repair_keeps_all_valid_prose_and_marks_unresolved_claim(repair):
    paper, draft, plan = draft_fixture()
    calls = []

    def responder(request):
        wire, payload = unpack(request)
        calls.append((wire, payload))
        if len(calls) == 1:
            return response(draft)
        assert payload["previousDraft"] == draft
        assert payload["bindingWarnings"][0]["path"] == "sections.1.paragraphs.1"
        if repair == "unavailable":
            return httpx.Response(503)
        return response(
            {
                "repairs": [
                    {
                        "path": "sections.0.sourceIds"
                        if repair == "wrong_path"
                        else "sections.1.paragraphs.1",
                        "text": "在 A100 上，吞吐提升 20%。"
                        if repair == "fixed"
                        else "吞吐提升 80%。",
                    }
                ]
            }
        )

    with LLMClient(
        config.ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(responder),
    ) as model:
        result = synthesis.synthesize_research(
            plan, [reading(paper)], [paper], [], {}, model, Deadline(600)
        )
    assert len(calls) == 2
    assert result["abstract"] == draft["abstract"]
    assert len(result["sections"]) == 3
    for actual, original in zip(result["sections"], draft["sections"]):
        assert actual["title"] == original["title"]
        assert actual["paragraphs"][0] == original["paragraphs"][0]
        assert actual["sourceIds"] == original["sourceIds"]
    assert "80%" not in json.dumps(
        {k: v for k, v in result.items() if k not in {"needsReview", "withdrawnClaims"}},
        ensure_ascii=False,
    )
    if repair == "fixed":
        assert not result.get("needsReview")
    else:
        assert result["withdrawnClaims"][0]["path"] == "sections.1.paragraphs.1"
        assert "80%" in result["withdrawnClaims"][0]["claim"]
        assert result["withdrawnClaims"][0]["relocationStatus"] == "withdrawn"
        assert "已撤回" in result["sections"][1]["paragraphs"][1]
    assert synthesis.validate_research_bindings(result, [reading(paper)], [paper])


@pytest.mark.parametrize("fault", ["fake_source", "empty_section", "unread"])
def test_bad_citation_is_isolated_but_empty_prose_or_no_read_evidence_still_fail(fault):
    paper, draft, plan = draft_fixture()
    draft["sections"][1]["paragraphs"].pop()
    readings = [reading(paper)]
    if fault == "fake_source":
        draft["sections"][0]["sourceIds"] = ["forged"]
    elif fault == "empty_section":
        draft["sections"][0]["paragraphs"] = [" "]
    else:
        readings[0].update(readStatus="skipped", excerpts=[])
    calls = []

    def responder(request):
        calls.append(request)
        return response(draft)

    with LLMClient(
        config.ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(responder),
    ) as model:
        if fault == "fake_source":
            result = synthesis.synthesize_research(
                plan, readings, [paper], [], {}, model, Deadline(600)
            )
            assert result["sections"][0]["sourceIds"] == []
            assert result["abstract"] and len(result["sections"]) == 3
            assert result["needsReview"][0]["sourceId"] == "forged"
        else:
            with pytest.raises((CitationError, ValidationError, HarnessError)):
                synthesis.synthesize_research(plan, readings, [paper], [], {}, model, Deadline(600))
    assert len(calls) <= 2  # Schema repair is bounded; no citation salvage call.


@pytest.mark.parametrize("limit", [32, 64])
def test_attempt_limit_is_configurable_beyond_ten(limit):
    with LLMClient(
        config.ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda request: response({})),
    ) as client:
        counted = CountedModel(client, Deadline(600), max_attempts=limit)
        assert counted.max_attempts == limit
        for _ in range(limit):
            counted.complete("research", [], Budget("fixture"))
        with pytest.raises(ModelAttemptLimit):
            counted.complete("research", [], Budget("fixture"))
        assert len(counted.attempts) == limit


@pytest.mark.parametrize("resource", ["tokens", "seconds"])
def test_one_stage_exhaustion_leaves_synthesis_available(resource):
    calls = []

    def responder(request):
        calls.append(request)
        return response({})

    with LLMClient(
        config.ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(responder),
    ) as client:
        counted = CountedModel(client, Deadline(600))
        exhausted = Budget(
            "topic-evidence-reading", max_tokens=1, clock=(lambda: 100), max_seconds=1
        )
        if resource == "seconds":
            exhausted._started = 0
        else:
            counted.complete("research", [], exhausted)
            assert exhausted.tokens > exhausted.max_tokens
        with pytest.raises(BudgetExceeded):
            counted.complete("research", [], exhausted)
        assert not counted.blocked and counted.stop_reason is None
        counted.complete("research", [], Budget("topic-research-synthesis"))
        assert counted.attempts[-1]["status"] == "complete"


def test_opt_in_policy_routes_same_transport_and_reserves_final_calls():
    policy = config.ResearchStagePolicy(max_attempts=9)
    calls = []

    def responder(request):
        calls.append((json.loads(request.content), request.extensions["timeout"]))
        return response({})

    with LLMClient(
        config.ModelConfig.for_report("opencode-go"),
        research_stage_policy=policy,
        api_key="fixture",
        transport=httpx.MockTransport(responder),
    ) as client:
        counted = CountedModel(client, Deadline(600))
        assert counted.max_attempts == 9
        for _ in range(4):
            counted.complete("research", [], Budget("topic-query-plan"))
        with pytest.raises(ModelAttemptLimit):
            counted.complete("research", [], Budget("topic-query-plan"))
        assert not counted.blocked
        counted.complete("research", [], Budget("topic-evidence-reading"))
        for stage, role in [
            ("topic-research-synthesis", "research"),
            ("topic-research-revision", "research"),
            ("topic-research-review", "review"),
            ("topic-research-review", "review"),
        ]:
            counted.complete(role, [], Budget(stage))
        assert len(counted.attempts) == 9
    fast, fast_timeout = calls[0]
    strong, strong_timeout = calls[5]
    assert (fast["model"], fast["reasoning_effort"], fast["max_tokens"]) == (
        "deepseek-v4.1-flash",
        "none",
        4096,
    )
    assert (strong["model"], strong["reasoning_effort"], strong["max_tokens"]) == (
        "kimi-k3.1-pro",
        "high",
        16384,
    )
    assert fast_timeout["read"] == pytest.approx(90, abs=0.1)
    assert strong_timeout["read"] == pytest.approx(240, abs=0.1)
    assert calls[-1][0]["max_tokens"] == 8192


@pytest.mark.parametrize("fault", ["model", "provider", "endpoint", "effort", "output", "attempts"])
def test_stage_policy_preserves_approved_zdr_route(fault):
    model_config = config.ModelConfig.for_report("opencode-go")
    with pytest.raises(ValueError):
        policy = config.ResearchStagePolicy()
        if fault == "model":
            policy = replace(policy, synthesis=replace(policy.synthesis, model="unapproved-free"))
        elif fault == "provider":
            model_config = replace(model_config, provider="sage")
        elif fault == "endpoint":
            model_config = replace(model_config, base_url="https://other.invalid/v1")
        elif fault == "effort":
            policy = replace(policy, synthesis=replace(policy.synthesis, reasoning_effort="none"))
        elif fault == "output":
            policy = replace(policy, synthesis=replace(policy.synthesis, max_tokens=65536))
        else:
            policy = replace(policy, max_attempts=65)
        with LLMClient(
            model_config,
            research_stage_policy=policy,
            api_key="fixture",
            transport=httpx.MockTransport(lambda request: pytest.fail("Network")),
        ):
            pass


@pytest.mark.parametrize("nested", [False, True])
def test_sampling_boundary_does_not_downgrade_a_complete_reviewed_body(nested):
    report = research_report()
    sampled = {
        "source": "arXiv",
        "status": "limited",
        "returned": 12,
        "total": 701,
        "reasonCode": "result_limit",
        "limited": True,
    }
    if nested:
        sampled = {"source": "arXiv", "status": "limited", "queries": [sampled]}
    report["coverage"]["sources"] = [sampled]
    saved = deepcopy(report["sections"])
    apply_research_quality(report)
    assert report["quality"]["status"] == "sufficient"
    assert report["synthesisStatus"] == "generated" and report["review"]["status"] == "approved"
    assert report["sections"] == saved and report["quality"]["bodyProduced"]
    assert report["quality"]["coverageWarnings"][0]["reasonCode"] == "result_limit"
    assert "source_limited" not in report["quality"]["reasonCodes"]


def test_sampling_does_not_hide_failed_queries_or_pending_reading():
    report = research_report()
    report["coverage"]["sources"] = [
        {
            "source": "GitHub",
            "status": "limited",
            "queries": [
                {"status": "limited", "reasonCode": "result_limit"},
                {"status": "failed", "reasonCode": "http_error"},
            ],
        }
    ]
    apply_research_quality(report)
    assert report["quality"]["status"] == "limited"
    assert "source_limited" in report["quality"]["reasonCodes"]


@pytest.mark.parametrize("protocol", ["invalid_json", "truncated"])
def test_synthesis_protocol_repair_is_bounded_and_shares_budget(protocol):
    paper, draft, plan = draft_fixture()
    draft["sections"][1]["paragraphs"].pop()
    calls = []

    def responder(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            payload = response({}).json()
            payload["choices"][0]["message"]["content"] = "{"
            payload["choices"][0]["finish_reason"] = "length" if protocol == "truncated" else "stop"
            return httpx.Response(200, json=payload)
        return response(draft)

    with LLMClient(
        config.ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(responder),
    ) as client:
        counted = CountedModel(client, Deadline(600))
        result = synthesis.synthesize_research(
            plan, [reading(paper)], [paper], [], {}, counted, counted.deadline
        )
        assert len(counted.attempts) == len(calls) == 2
    assert result == draft


def test_local_patch_consumes_remaining_synthesis_budget_and_preserves_draft():
    paper, draft, plan = draft_fixture()
    calls = []

    def responder(request):
        calls.append(request)
        payload = response(draft if len(calls) == 1 else {"repairs": []}).json()
        payload["usage"]["total_tokens"] = 90000 if len(calls) == 1 else 10000
        return httpx.Response(200, json=payload)

    with LLMClient(
        config.ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(responder),
    ) as client:
        counted = CountedModel(client, Deadline(600))
        result = synthesis.synthesize_research(
            plan, [reading(paper)], [paper], [], {}, counted, counted.deadline
        )
        assert counted.attempts[-1]["status"] == "complete"
        assert not counted.blocked
    assert len(calls) == 2 and len(result["sections"]) == 3
    assert result["withdrawnClaims"] and "80%" not in json.dumps(result["sections"])
    assert "80%" in result["withdrawnClaims"][0]["claim"]


def test_full_query_keeps_valid_body_and_cannot_auto_approve_pending_claim(monkeypatch):
    monkeypatch.setattr(
        replay_fixture, "SUMMARY", replay_fixture.SUMMARY + " On A100, throughput increases 20%."
    )
    monkeypatch.setattr(replay_fixture.query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(replay_fixture.query, "_last_arxiv_request", 0)
    calls = []
    base = replay_fixture.model_responder(calls)

    def responder(request):
        wire, payload = unpack(request)
        system = wire["messages"][0]["content"]
        if synthesis.LOCAL_REPAIR_PROMPT in system:
            calls.append(("local_repair", payload))
            return response({"repairs": []})
        result = base(request)
        if synthesis.SYNTHESIS_PROMPT in system:
            draft = json.loads(result.json()["choices"][0]["message"]["content"])
            draft["sections"][0]["paragraphs"].append("在 A100 上，吞吐提升 80%。")
            return response(draft)
        return result

    with LLMClient(
        config.ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        api_key="offline-p2b-key",
        transport=httpx.MockTransport(responder),
    ) as model:
        report = replay_fixture.query.run_query(
            replay_fixture.PUBLIC_QUERY,
            model=model,
            github_token="",
            now=replay_fixture.NOW,
            repositories=("vllm-project/vllm",),
            transport=httpx.MockTransport(replay_fixture.frozen_sources),
        )
    assert sum(kind == "local_repair" for kind, _ in calls) == 1, (
        [kind for kind, _ in calls],
        report["researchProcess"],
        report["quality"],
    )
    assert report["abstract"] and len(report["sections"]) == 3
    assert "80%" not in json.dumps(report["sections"])
    assert report["withdrawnClaims"] and report["quality"]["bodyProduced"]
    assert report["quality"]["status"] == "limited"
    assert "local_claims_need_review" in report["quality"]["reasonCodes"]
    assert report["review"]["status"] == "needs_revision"


def test_reading_route_is_strong_but_still_respects_the_query_deadline():
    policy = config.ResearchStagePolicy()
    calls = []

    def responder(request):
        calls.append((json.loads(request.content), request.extensions["timeout"]["read"]))
        return response({})

    with LLMClient(
        config.ModelConfig.for_report("opencode-go"),
        research_stage_policy=policy,
        api_key="fixture",
        transport=httpx.MockTransport(responder),
    ) as client:
        counted = CountedModel(client, Deadline(1))
        counted.complete("research", [], Budget("topic-evidence-reading"))
        assert counted.attempts[0]["researchStage"] == "reading"
    wire, timeout = calls[0]
    assert (wire["model"], wire["reasoning_effort"], wire["max_tokens"]) == (
        "kimi-k3.1-pro",
        "high",
        8192,
    )
    assert 0 < timeout <= 1


@pytest.mark.parametrize("attempts", [0, -1, 65, True])
def test_task_attempt_limit_is_always_bounded(attempts):
    with pytest.raises(ValueError):
        CountedModel(object(), Deadline(), max_attempts=attempts)


def test_workflow_wrapper_inherits_the_callers_larger_attempt_budget():
    with LLMClient(
        config.ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda request: response({})),
    ) as client:
        inner = CountedModel(client, Deadline(600), max_attempts=32)
        outer = CountedModel(inner, Deadline(600))
        assert outer.max_attempts == 32
        for _ in range(32):
            outer.complete("research", [], Budget("fixture"))
        assert len(inner.attempts) == len(outer.attempts) == 32


def test_local_notice_cannot_overflow_and_discard_a_full_length_paragraph():
    paper, draft, plan = draft_fixture()
    bad = "在 A100 上，吞吐提升 80%。"
    prefix = "机制说明。" * ((synthesis.MAX_TEXT_LENGTH - len(bad)) // len("机制说明。"))
    draft["sections"][1]["paragraphs"][1] = prefix + bad
    calls = []

    def responder(request):
        calls.append(request)
        return response(draft) if len(calls) == 1 else httpx.Response(503)

    with LLMClient(
        config.ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(responder),
    ) as model:
        result = synthesis.synthesize_research(
            plan, [reading(paper)], [paper], [], {}, model, Deadline(600)
        )
    paragraph = result["sections"][1]["paragraphs"][1]
    assert paragraph.startswith(prefix) and "80%" not in paragraph
    assert len(paragraph) <= synthesis.MAX_TEXT_LENGTH
    assert "待人工复核" not in paragraph  # The checklist carries the withdrawn result.
    assert result["withdrawnClaims"] and len(result["sections"]) == 3


@pytest.mark.parametrize(
    "quantity",
    [
        "两倍",
        "三倍",
        "翻倍",
        "加倍",
        "一半",
        "减半",
        "百分之二十",
        "百分之20",
        "数倍",
        "成倍",
        "几成",
        "显著提升三倍",
    ],
)
@pytest.mark.parametrize("metric", ["吞吐", "整体性能"])
def test_fix2_unbound_chinese_magnitudes_cannot_bypass_validation(quantity, metric):
    paper, draft, _ = draft_fixture()
    paper["summary"] = "Throughput increases. Separating stages reduces interference."
    draft["abstract"] = f"{metric}提升{quantity}。"
    draft["sections"] = [
        {"title": "机制说明", "paragraphs": ["这里只依据摘要。"], "sourceIds": [paper["id"]]}
    ]
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(draft, [reading(paper)], [paper])


@pytest.mark.parametrize(
    "source,claim,accepted",
    [
        ("Separating stages reduces interference.", "分离阶段降低相互干扰。", True),
        ("Separating stages does not reduce interference.", "分离阶段降低相互干扰。", False),
        ("Separating stages does not reduce interference.", "分离阶段不降低相互干扰。", True),
        ("Separating stages may reduce interference.", "分离阶段降低相互干扰。", False),
        ("Separating stages may reduce interference.", "分离阶段可能降低相互干扰。", True),
        ("Separating stages may reduce interference.", "分离阶段有望降低相互干扰。", True),
        ("On A100, separating stages reduces interference.", "分离阶段降低相互干扰。", False),
        (
            "On A100, separating stages reduces interference.",
            "在 A100 上，分离阶段降低相互干扰。",
            True,
        ),
        (
            "Only when caching is enabled, separating stages reduces interference.",
            "分离阶段降低相互干扰。",
            False,
        ),
        ("吞吐提升两倍。", "吞吐提升两倍。", True),
    ],
)
def test_fix2_qualitative_guards_precede_mechanism_tolerance(source, claim, accepted):
    excerpt = {"text": source, "context": source}
    assert (
        all(
            synthesis._supported_claim(part, context, excerpt)
            for part, context in synthesis._claims(claim)
            if synthesis._GAIN.search(part)
        )
        is accepted
    )


@pytest.mark.parametrize("hardware", ["A100", "H100", "H200", "Ascend", "NPU", "910B"])
@pytest.mark.parametrize("change", ["faithful", "drop", "swap", "broaden"])
def test_fix2_result_hardware_scope_is_bound_exactly(hardware, change):
    source = f"On {hardware}, throughput increases 20%."
    other = "H200" if hardware != "H200" else "A100"
    scope = {
        "faithful": f"在 {hardware} 上，",
        "drop": "",
        "swap": f"在 {other} 上，",
        "broaden": f"在 {hardware}、{other} 上，",
    }[change]
    claim = scope + "吞吐提升 20%。"
    assert all(
        synthesis._supported_claim(part, context, {"text": source, "context": source})
        for part, context in synthesis._claims(claim)
        if synthesis._GAIN.search(part)
    ) is (change == "faithful")


@pytest.mark.parametrize("precision", ["FP16", "BF16", "FP32", "FP8", "INT8", "INT4"])
@pytest.mark.parametrize("change", ["faithful", "drop", "swap", "broaden"])
def test_fix2_unmarked_precision_still_limits_the_result(precision, change):
    source = f"{precision} throughput increases 20%."
    other = "BF16" if precision != "BF16" else "FP16"
    scope = {"faithful": precision, "drop": "", "swap": other, "broaden": precision + "、" + other}[
        change
    ]
    claim = scope + " 吞吐提升 20%。"
    assert synthesis._supported_claim(claim, claim, {"text": source, "context": source}) is (
        change == "faithful"
    )


@pytest.mark.parametrize("status", ["failed", "unavailable", "error", "unknown"])
def test_fix2_parent_failure_status_is_not_a_sampling_receipt(status):
    report = research_report()
    report["coverage"]["sources"] = [
        {
            "status": status,
            "reasonCode": "result_limit",
            "queries": [{"status": "limited", "reasonCode": "result_limit"}],
        }
    ]
    assert evaluate_research_quality(report)["status"] != "sufficient"


@pytest.mark.parametrize("status", ["complete", "limited"])
@pytest.mark.parametrize(
    "reason", ["complete", "source_failure", "unknown_cause", "budget_exhausted"]
)
def test_fix2_sampling_checks_success_and_failure_reasons_on_each_node(status, reason):
    report = research_report()
    report["coverage"]["sources"] = [
        {
            "status": "limited",
            "queries": [
                {"status": "limited", "reasonCode": "result_limit"},
                {
                    "status": status,
                    "reasonCode": reason,
                    "queries": [{"status": "complete", "reasonCode": "complete"}],
                },
            ],
        }
    ]
    assert (evaluate_research_quality(report)["status"] == "sufficient") is (
        status == "complete" and reason == "complete"
    )


@pytest.mark.parametrize("reason", ["source_failure", "unknown_cause", "budget_exhausted"])
def test_fix2_complete_parent_status_cannot_hide_its_failure_reason(reason):
    report = research_report()
    report["coverage"]["sources"] = [
        {
            "status": "complete",
            "reasonCode": reason,
            "queries": [{"status": "limited", "reasonCode": "result_limit"}],
        }
    ]
    assert evaluate_research_quality(report)["status"] != "sufficient"


def test_fix2_explicit_parent_sample_limit_can_aggregate_complete_queries():
    report = research_report()
    report["coverage"]["sources"] = [
        {
            "status": "limited",
            "reasonCode": "result_limit",
            "queries": [{"status": "complete", "reasonCode": "complete"}],
        }
    ]
    quality = evaluate_research_quality(report)
    assert quality["status"] == "sufficient"
    assert quality["coverageWarnings"][0]["reasonCode"] == "result_limit"


def test_fix2_local_patch_cannot_remove_a_repeated_untouched_sentence():
    body = {"abstract": "保留这句。保留这句。吞吐提升 80%。"}
    warning = {"path": "abstract", "context": "吞吐提升 80%"}
    with pytest.raises(HarnessError):
        synthesis._check_repair_preserves_sentences(
            body, {"path": "abstract", "text": "保留这句。吞吐提升 20%。"}, [warning]
        )


@pytest.mark.parametrize(
    "text",
    [
        "待执行验证计划：比较同一模型。不成立：机制解释仅依赖摘要。吞吐提升 20%。",
        "待执行验证计划：比较同一模型。机制解释仅依赖摘要的说法不成立。吞吐提升 20%。",
        "待执行验证计划：比较同一模型，机制解释仅依赖摘要。吞吐提升 20%。",
        "待执行验证计划：比较同一模型。机制解释仅依赖摘要，吞吐提升 20%。",
        "机制解释仅依赖摘要。待执行验证计划：比较同一模型。吞吐提升 20%。",
    ],
    ids=["prefix", "suffix", "merge_previous", "merge_next", "reorder"],
)
def test_fix3_local_patch_rejects_changes_to_whole_untouched_sentences(text):
    body = {"abstract": "待执行验证计划：比较同一模型。机制解释仅依赖摘要。吞吐提升 80%。"}
    with pytest.raises(HarnessError):
        synthesis._check_repair_preserves_sentences(
            body,
            {"path": "abstract", "text": text},
            [{"path": "abstract", "context": "吞吐提升 80%"}],
        )


@pytest.mark.parametrize("replacement", ["吞吐提升 20%。", ""])
def test_fix3_local_patch_allows_only_failed_sentence_to_change(replacement):
    body = {"abstract": "  待执行验证计划：比较同一模型。机制解释  仅依赖摘要。吞吐提升 80%。"}
    synthesis._check_repair_preserves_sentences(
        body,
        {
            "path": "abstract",
            "text": "待执行验证计划：比较同一模型。 机制解释 仅依赖摘要。" + replacement,
        },
        [{"path": "abstract", "context": "吞吐提升 80%"}],
    )


@pytest.mark.parametrize(
    "patch",
    [
        "faithful",
        "drop_plan",
        "change_good_sentence",
        "prefix",
        "suffix",
        "merge",
        "unavailable",
        "empty",
    ],
)
def test_fix2_local_patch_preserves_untouched_sentences_and_required_plan(patch):
    paper, draft, plan = draft_fixture()
    plan["requestedOutputs"] = ["minimal_validation"]
    good = "待执行验证计划：比较同一模型。机制解释仅依赖摘要。"
    bad = "在 A100 上，吞吐提升 80%。"
    draft["sections"][1]["paragraphs"] = [good + bad]
    texts = {
        "faithful": good + "在 A100 上，吞吐提升 20%。",
        "drop_plan": "这里只依据给定摘要。",
        "change_good_sentence": "待执行验证计划：比较同一模型。替换了合法机制说明。",
        "prefix": good.replace("机制解释", "不成立：机制解释") + "在 A100 上，吞吐提升 20%。",
        "suffix": good.replace("仅依赖摘要。", "仅依赖摘要的说法不成立。")
        + "在 A100 上，吞吐提升 20%。",
        "merge": good.replace("同一模型。", "同一模型，") + "在 A100 上，吞吐提升 20%。",
    }
    calls = []

    def responder(request):
        calls.append(request)
        if len(calls) == 1:
            return response(draft)
        if patch == "unavailable":
            return httpx.Response(503)
        return response(
            {
                "repairs": []
                if patch == "empty"
                else [{"path": "sections.1.paragraphs.0", "text": texts[patch]}]
            }
        )

    with LLMClient(
        config.ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(responder),
    ) as model:
        result = synthesis.synthesize_research(
            plan, [reading(paper)], [paper], [], {}, model, Deadline(600)
        )
    assert len(calls) == 2
    assert result["sections"][1]["paragraphs"][0].startswith(good)
    assert result["researchQuestions"] == [row["text"] for row in plan["questions"]]
    assert "80%" not in json.dumps(
        {k: v for k, v in result.items() if k not in {"needsReview", "withdrawnClaims"}}
    )
    assert bool(result.get("withdrawnClaims")) is (patch != "faithful")


@pytest.mark.parametrize(
    "reason", ["source_failure", "unknown_cause", "budget_exhausted", "result_limit", None]
)
@pytest.mark.parametrize("depth", [1, 3])
def test_fix2_parent_failure_cannot_be_laundered_by_sampled_children(reason, depth):
    receipt = {"status": "limited", "reasonCode": "result_limit"}
    for _ in range(depth):
        receipt = {"status": "limited", "queries": [receipt]}
    if reason is not None:
        receipt["reasonCode"] = reason
    report = research_report()
    report["coverage"]["sources"] = [receipt]
    quality = evaluate_research_quality(report)
    assert (quality["status"] == "sufficient") is (reason in {None, "result_limit"})
    assert bool(quality["coverageWarnings"]) is (reason in {None, "result_limit"})


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("earliest", ["task", "stage", "caller", "inner"])
def test_fix2_transport_deadline_only_tightens(nested, earliest):
    captured = {}
    fake = SimpleNamespace(
        config=SimpleNamespace(model="offline"),
        roles={"research": RoleConfig()},
        complete=lambda role, messages, budget, **kwargs: captured.update(kwargs),
    )
    task = Deadline(600 if earliest != "task" else 5)
    inner_deadline = Deadline(3 if earliest == "inner" else 800)
    inner = CountedModel(fake, inner_deadline) if nested else fake
    counted = CountedModel(inner, task)
    budget = Budget("topic-research-synthesis", max_seconds=2 if earliest == "stage" else 200)
    before = time.monotonic()
    caller_deadline = before + (1 if earliest == "caller" else 900)
    counted.complete("research", [], budget, deadline=caller_deadline)
    forwarded = captured["deadline"]
    expected = min(
        task.expires,
        before + budget.max_seconds,
        caller_deadline,
        inner_deadline.expires if nested else float("inf"),
    )
    assert forwarded == pytest.approx(expected, abs=0.05)
    assert forwarded <= task.expires and forwarded <= caller_deadline
    if nested:
        assert forwarded <= inner_deadline.expires


def test_fix2_mock_stream_is_closed_at_shared_absolute_deadline():
    class StalledBody(httpx.SyncByteStream):
        def __init__(self):
            self.closed = threading.Event()

        def __iter__(self):
            assert self.closed.wait(2), "Absolute deadline did not close the stalled body"
            yield b"{}"

        def close(self):
            self.closed.set()

    stream, sent = StalledBody(), []

    def responder(request):
        sent.append(request)
        return httpx.Response(200, stream=stream)

    with LLMClient(
        config.ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(responder),
    ) as client:
        counted = CountedModel(client, Deadline(0.15))
        started = time.monotonic()
        with pytest.raises(ResearchDeadline):
            counted.complete("research", [], Budget("topic-research-synthesis"))
    assert len(sent) == 1 and stream.closed.is_set()
    assert time.monotonic() - started < 1
    assert counted.attempts[0]["status"] != "complete"


def test_fix2_manual_review_hint_and_root_causes_survive_eight_code_limit():
    report = research_report()
    report.update(evidenceReadings=[], paperReview={"status": "unavailable"})
    report["coverage"]["sources"] = [{"status": "failed", "reasonCode": "source_failure"}]
    report["researchProcess"].update(stopReason="deadline", modelAttempts=[{"status": "failed"}])
    report["needsReview"] = [
        {
            "path": "abstract",
            "sourceIds": ["paper-prefill-decode"],
            "reasonCode": "numeric_binding_unverified",
        }
    ]
    codes = evaluate_research_quality(report)["reasonCodes"]
    assert len(codes) > 8
    assert {
        "model_unavailable",
        "budget_exhausted",
        "source_unavailable",
        "local_claims_need_review",
    } <= set(codes[:8])
