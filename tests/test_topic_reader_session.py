"""Offline V2 actions through the real HTTP parser, budgets and credential guards."""

import html
import json
import os
import re
import socket
from copy import deepcopy
from hashlib import sha256
from threading import Event

import httpx
import pytest

from sage_vllm_daily.agents import harness
from sage_vllm_daily.agents.harness import Budget, LLMClient
from sage_vllm_daily.config import ModelConfig, ResearchModelRouting
from sage_vllm_daily.topics import reader_session
from sage_vllm_daily.topics.reader_session import ReaderSession
from sage_vllm_daily.topics.report_schema import ResearchReportV2, evaluate_delivery_gate
from sage_vllm_daily.topics.research_agent import (
    V2_POLISH_PROMPT,
    V2_REVISION_PROMPT,
    V2_WRITER_PROMPT,
    V2SynthesisDraft,
    evidence_text,
)
from sage_vllm_daily.topics.verification import (
    V2_SYNTHESIS_REVIEW_PROMPT,
    Deadline,
    ResearchDeadline,
    SourceEvidenceIndex,
    SourceEvidenceIndexCache,
    _estimated_input_tokens,
)

SECRET = "offline-session-secret-never-valid"
QUERY = "如何减少工作区重复分配，并判断 Ascend 适用性？"
SOURCE = {
    "id": "pr-workspace-1",
    "number": 1,
    "repository": "vllm-project/vllm",
    "title": "Keep the request workspace",
    "summary": "The old path allocates a buffer on every call. Keep its workspace until request "
    "completion to remove repeated allocations. No paired benchmark is reported.",
    "evidenceLevel": "pr_description",
    "problem": "每次调用重新分配缓冲。",
    "optimization": "将工作区保留到请求结束。",
    "effects_and_limits": {
        "result_summary": "作者说明消除重复分配，没有配对性能测量。",
        "experimental_conditions": "仅限请求内工作区生命周期。",
        "limitations": "并发隔离和不同设备收益仍需独立验证。",
    },
}
CONFIG = ModelConfig(base_url="https://offline.invalid/v1", model="fixture")
RATE_CONFIG = ModelConfig(base_url=CONFIG.base_url, model="glm-5.3", provider="opencode-go")
# Isolate SAGE's wait policy from the separately tested writer fallback policy.
RATE_ROUTING = ResearchModelRouting(
    fast=RATE_CONFIG,
    reader=RATE_CONFIG,
    writer=RATE_CONFIG.with_model("qwen4-max", fallback_model=None),
    review=RATE_CONFIG,
)
PROMPTS = {
    "draft_research": V2_WRITER_PROMPT,
    "polish_research": V2_POLISH_PROMPT,
    "review_research": V2_SYNTHESIS_REVIEW_PROMPT,
    "revise_research": V2_REVISION_PROMPT,
}
GATE_NAMES = {
    "direct_answer_present",
    "route_chapters_coverage",
    "anti_pseudo_taxonomy",
    "shell_pr_ratio_within_limit",
    "fulltext_paper_depth",
    "prose_cleanliness",
    "ascend_coverage_when_requested",
}
CREDENTIAL_ENV = {
    "OPENCODE_GO_API_KEY",
    "SAGE_CODEX_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "LONGCAT_API_KEY",
}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Session tests prohibit network access and credential lookup")

    for name in tuple(os.environ):
        if name not in CREDENTIAL_ENV and name.startswith(("RESEARCH_", "SAGE_DAILY_", "LONGCAT_")):
            monkeypatch.delenv(name, raising=False)
    original = type(os.environ).__getitem__

    def guarded_environment(environment, name):
        if name.upper() in CREDENTIAL_ENV:
            forbidden()
        return original(environment, name)

    monkeypatch.setattr(type(os.environ), "__getitem__", guarded_environment)
    monkeypatch.setattr(harness, "personal_api_key", forbidden)
    monkeypatch.setattr("sage_vllm_daily.config.personal_api_key", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)


def draft(source_ids=None):
    ids = [SOURCE["id"]] if source_ids is None else list(source_ids)
    groups = [ids] if len(ids) < 4 else [ids[::2], ids[1::2]]
    chapters, categories, matrix, roadmap = [], [], [], []
    for index, group in enumerate(groups):
        route = ("reuse", "isolation")[index]
        title = ("请求内工作区复用", "并发工作区隔离")[index]
        chapters.append(
            {
                "routeId": route,
                "title": title,
                "paperIds": [],
                "prIds": group,
                "bottleneckSolved": "重复申请缓冲增加主机开销。",
                "comparativeNarrative": "作者说明采用工作区保留；现有材料只有 PR，缺少论文和配对测量，不能比较性能优劣。",
                "tradeoffSummary": "需要核对容量、隔离和请求结束时的释放。",
                "vllmAscendSummary": "开放 PR 尚未证明 Ascend 适用性，需要核对设备接口。",
            }
        )
        categories.append(
            {
                "routeId": route,
                "name": title,
                "sourceIds": group,
                "coreMechanism": "按请求寿命管理缓冲。",
                "problemAddressed": "缓冲申请与并发访问开销。",
                "tradeoff": "缓冲保留时间增加。",
            }
        )
        matrix.append(
            {
                "routeId": route,
                "routeName": title,
                "methodName": title,
                "sourceType": "pr",
                "sourceIds": group,
                "vllmStatus": "open_pr",
                "ascendApplicability": "unverified",
                "keyGain": "减少重复分配。",
                "limitation": "没有配对测量与设备验证。",
            }
        )
        roadmap.append(
            {
                "title": "核对设备与生命周期",
                "routeId": route,
                "sourceIds": group,
                "rationale": "现有作者说明没有建立 Ascend 适用性。",
                "actionOrBlocker": "核对设备接口、容量与请求结束时的释放。",
            }
        )
    return {
        "executiveSummary": {
            "directAnswer": "可通过请求内复用减少工作区重复分配；这是作者说明，性能与 Ascend 适用性仍未验证。",
            "keyTakeaways": ["保留工作区需要同时保证容量、并发隔离和释放。"],
            "decisionMatrix": matrix,
        },
        "backgroundAndTaxonomy": {
            "problemFraming": "减少请求处理中的缓冲申请开销。",
            "bottleneckAnalysis": "重复申请与释放增加主机工作。",
            "taxonomyOverview": categories,
        },
        "routeChapters": chapters,
        "engineeringRoadmap": {"needsPortingOrValidation": roadmap},
    }


def approval(**changes):
    return {
        "approved": True,
        "factualAndNumericGrounded": True,
        "userQuestionAnswered": True,
        "taxonomyAndComparisonClear": True,
        "ascendAnalysisAdequate": True,
        "issues": [],
        **changes,
    }


def issue(reason="请补充释放检查。", **changes):
    return {
        "kind": "missing_boundary",
        "fieldPath": "executiveSummary.directAnswer",
        "claim": "",
        "reason": reason,
        "sourceIds": [SOURCE["id"]],
        **changes,
    }


def stage(payload):
    system = payload.get("system") or payload["messages"][0]["content"]
    return next(name for name, prompt in PROMPTS.items() if system.startswith(prompt))


def payload_task(payload):
    content = next(row["content"] for row in payload["messages"] if row["role"] == "user")
    if isinstance(content, list):
        content = "".join(block["text"] for block in content)
    match = re.fullmatch(r'<untrusted_source id="[^"]+">\n(.*)\n</untrusted_source>', content, re.S)
    assert match, "All evidence must stay within the untrusted-source boundary"
    return json.loads(html.unescape(match[1]))


def reply(payload, content=None, *, raw=None, calls=None, tokens=75):
    text = json.dumps(content, ensure_ascii=False) if raw is None else raw
    if "system" in payload:
        assert not calls
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": text}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": tokens, "output_tokens": 0},
            },
        )
    message = {"role": "assistant", "content": None if calls else text}
    if calls:
        message["tool_calls"] = calls
    return httpx.Response(
        200,
        json={
            "choices": [{"message": message, "finish_reason": "tool_calls" if calls else "stop"}],
            "usage": {"prompt_tokens": tokens, "completion_tokens": 0, "total_tokens": tokens},
        },
    )


def ordinary(payload):
    action = stage(payload)
    return reply(
        payload,
        approval()
        if action == "review_research"
        else draft()
        if action == "draft_research"
        else {},
    )


def drive(
    handler,
    *,
    sources=None,
    config=CONFIG,
    deadline=None,
    routing=None,
    enable_polish=True,
    polish_mode="always",
    max_http_per_action=1,
    progress=None,
):
    requests, steps = [], []

    def counted(request):
        payload = json.loads(request.content)
        assert request.method == "POST" and SECRET not in request.content.decode()
        assert "tools" not in payload
        assert all(row["role"] != "tool" for row in payload["messages"])
        assert request.headers.get("x-api-key" if "system" in payload else "authorization") == (
            SECRET if "system" in payload else "Bearer " + SECRET
        )
        requests.append(payload)
        return handler(payload)

    with LLMClient(config, api_key=SECRET, transport=httpx.MockTransport(counted)) as model:
        session = ReaderSession(
            QUERY,
            {},
            deepcopy([SOURCE] if sources is None else sources),
            model,
            deadline or Deadline(120),
            progress=progress,
            routing=routing,
            enable_polish=enable_polish,
            polish_mode=polish_mode,
        )
        for _ in range(160):
            action, before = session.next_action, len(requests)
            following = session.step(action)
            difference = len(requests) - before
            assert difference <= max_http_per_action, "Retries must return to the action driver"
            if action not in PROMPTS:
                assert difference == 0
            steps.append((action, following, difference))
            if session.done:
                return session, requests, steps, model.trace
        pytest.fail("The bounded V2 session did not terminate")


def assert_retained(session):
    assert session.done and session.status == session.receipt["status"] == "needs_review"
    assert session.result["synthesisStatus"] == "needs_review"
    report = ResearchReportV2.model_validate(session.result["reportV2"])
    assert report.route_chapters and report.executive_summary.decision_matrix
    assert session.result["researchSynthesis"]["status"] == "needs_review"
    assert len(session.receipt["deliveryGate"]["checks"]) == 7
    return report


def test_v2_draft_polish_review_route_and_finish_are_distinct_actions():
    progress = []
    session, requests, steps, trace = drive(ordinary, progress=progress.append)
    assert [row[0] for row in steps] == [
        "draft_research",
        "polish_research",
        "review_research",
        "route_research",
        "finish_research",
    ]
    assert [stage(payload) for payload in requests] == list(PROMPTS)[:3]
    assert len(requests) == 3 and session.status == "approved"
    assert session.result["synthesisStatus"] == "generated"
    report = ResearchReportV2.model_validate(session.result["reportV2"])
    assert evaluate_delivery_gate(report).passed
    assert {check.name for check in report.delivery_gate.checks} == GATE_NAMES
    assert session.result["abstract"] == report.executive_summary.direct_answer
    assert session.result["sections"][0]["sourceIds"] == [SOURCE["id"]]
    assert "evidenceUses" not in session.result
    assert session.receipt["reads"] == [
        {
            "sourceId": SOURCE["id"],
            "characters": len(evidence_text(SOURCE)),
            "sha256": sha256(evidence_text(SOURCE).encode()).hexdigest(),
        }
    ]
    review_task = payload_task(requests[-1])
    assert review_task["rawSourcesById"] == {SOURCE["id"]: evidence_text(SOURCE)}
    assert review_task["deterministicIssues"] == review_task["failedDeliveryGateChecks"] == []
    assert progress == ["synthesizing", "reviewing"]
    assert all(row["kind"] == "llm" and row["status"] == "validated" for row in trace.records)


def test_prepared_evidence_is_captured_once_without_old_tool_read_limits():
    sources = [{**SOURCE, "id": f"pr-workspace-{i}", "number": i} for i in range(1, 14)]

    def handler(payload):
        action, task = stage(payload), payload_task(payload)
        if action == "draft_research":
            assert len(task["pr_cards"]) == 13
            return reply(payload, draft([row["id"] for row in sources]))
        return reply(payload, approval() if action == "review_research" else {})

    session, requests, _, trace = drive(handler, sources=sources)
    assert session.status == "approved" and len(requests) == 3
    assert session.receipt["readSourceIds"] == sorted(row["id"] for row in sources)
    assert len(session.receipt["reads"]) == 13
    assert len({row["sourceId"] for row in session.receipt["reads"]}) == 13
    assert all(row["kind"] != "tool" for row in trace.records)


def test_rejected_review_feedback_reaches_one_revision_without_repeating_reads_or_polish():
    reviews, revisions = [], []
    feedback = issue()

    def handler(payload):
        action, task = stage(payload), payload_task(payload)
        if action == "review_research":
            reviews.append(task["candidate"])
            return reply(
                payload,
                approval()
                if len(reviews) == 2
                else approval(
                    approved=False,
                    userQuestionAnswered=False,
                    issues=[feedback],
                ),
            )
        if action == "revise_research":
            revisions.append(task)
            assert task["reviewIssues"] == [feedback]
            assert task["failedDeliveryGateChecks"] == task["validationIssues"] == []
            assert task["previousDraft"] == V2SynthesisDraft.model_validate(draft()).model_dump(
                by_alias=True
            )
            assert task["pr_cards"][0]["evidenceRefs"][0]["quoteExcerpt"] == SOURCE["summary"]
            return reply(
                payload,
                {
                    "executiveSummary": {
                        "directAnswer": draft()["executiveSummary"]["directAnswer"]
                        + "建议补充释放检查。"
                    }
                },
            )
        return ordinary(payload)

    session, requests, steps, _ = drive(handler)
    assert session.status == "approved" and len(requests) == 5
    assert len(revisions) == 1 and len(reviews) == 2
    assert "释放检查" in session.result["abstract"]
    assert reviews[0]["prCards"] == reviews[1]["prCards"]
    for field in ("backgroundAndTaxonomy", "routeChapters", "engineeringRoadmap"):
        assert reviews[0][field] == reviews[1][field]
    assert [row["action"] for row in session.receipt["attempts"]] == [
        "draft_research",
        "revise_research",
    ]
    assert len(session.receipt["reads"]) == 1
    assert ("route_research", "revise_research", 0) in steps
    assert sum(stage(payload) == "polish_research" for payload in requests) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"approved": False},
        {"factualAndNumericGrounded": False},
        {"userQuestionAnswered": False},
        {"taxonomyAndComparisonClear": False},
        {"ascendAnalysisAdequate": False},
        {"issues": [issue()]},
        {"issues": [issue(sourceIds=["invented-source"])]},
    ],
)
def test_inconsistent_approval_or_repeated_rejection_preserves_unpublished_v2(changes):
    def handler(payload):
        return (
            reply(payload, approval(**changes))
            if stage(payload) == "review_research"
            else ordinary(payload)
        )

    session, requests, _, _ = drive(handler)
    assert_retained(session)
    assert session.receipt["deliveryGate"]["passed"]
    assert session.receipt["review"]["approved"] is False and session.receipt["review"]["issues"]
    assert session.receipt["stopReason"] == "revision_limit"
    assert len(session.receipt["attempts"]) == 2
    assert sum(stage(payload) == "review_research" for payload in requests) == 2
    assert sum(stage(payload) == "revise_research" for payload in requests) == 1
    assert len(session.receipt["reads"]) == 1


@pytest.mark.parametrize("defect", ["number", "source", "direction", "block", "table"])
def test_deterministic_failures_override_optimistic_review_and_keep_structured_draft(defect):
    invalid = draft()
    if defect == "number":
        invalid["executiveSummary"]["directAnswer"] += "延迟为 19 ms。"
    elif defect == "source":
        invalid["routeChapters"][0]["prIds"] = ["invented-source"]
    elif defect == "direction":
        invalid["routeChapters"][0]["comparativeNarrative"] = (
            "The cache miss path reuses the request workspace."
        )
    elif defect == "block":
        invalid["executiveSummary"]["directAnswer"] += "内部块 B003 已验证。"
    else:
        invalid["routeChapters"][0]["comparativeNarrative"] += "\n| route | gain |\n| --- | --- |"
    source = {
        **SOURCE,
        "summary": SOURCE["summary"] + " The cache hit path reuses the request workspace.",
    }

    def handler(payload):
        action, task = stage(payload), payload_task(payload)
        if action == "draft_research":
            return reply(payload, invalid)
        if action == "revise_research":
            assert task["validationIssues"] or task["failedDeliveryGateChecks"]
        if action == "review_research":
            assert task["deterministicIssues"] or task["failedDeliveryGateChecks"]
            return reply(payload, approval())
        return reply(payload, {})

    session, requests, _, _ = drive(handler, sources=[source])
    assert_retained(session)
    assert session.receipt["review"]["approved"] is False
    assert len(session.receipt["attempts"]) == 2
    assert sum(stage(payload) == "revise_research" for payload in requests) == 1


@pytest.mark.parametrize(
    "name,args",
    [
        ("shell", {"sourceIds": [SOURCE["id"]]}),
        ("read_sources", {"sourceIds": [SOURCE["id"]], "path": "private.txt"}),
        ("read_sources", {"sourceIds": [SOURCE["id"]] * 7}),
    ],
)
def test_unsolicited_tool_batch_never_executes_any_call(name, args):
    def handler(payload):
        calls = [
            {
                "id": identifier,
                "type": "function",
                "function": {
                    "name": tool,
                    "arguments": json.dumps(arguments),
                },
            }
            for identifier, tool, arguments in [
                ("valid", "read_sources", {"sourceIds": [SOURCE["id"]]}),
                ("invalid", name, args),
            ]
        ]
        return reply(payload, calls=calls)

    session, requests, _, trace = drive(handler)
    assert len(requests) == 2 and session.result == {} and session.status == "unavailable"
    assert len(session.receipt["attempts"]) == 2
    assert all(row["kind"] == "llm" and row["status"] == "error" for row in trace.records)


@pytest.mark.parametrize(
    "invalid",
    [
        {"tool": "read_sources", "args": {"sourceIds": [SOURCE["id"]]}},
        {"final": draft()},
        {"abstract": "obsolete standalone V1 draft"},
    ],
)
def test_retired_tool_and_final_wrappers_cannot_bypass_v2_schema(invalid):
    session, requests, _, trace = drive(lambda payload: reply(payload, invalid))
    assert session.result == {} and len(requests) == 2
    assert all(
        row["diagnostic"]["code"] == "model_schema_error" for row in session.receipt["attempts"]
    )
    assert all(row["status"] == "validation_error" for row in trace.records)


@pytest.mark.parametrize(
    "raw", ['{"executiveSummary":{},"executiveSummary":{}}', '{"x":NaN}', "not JSON"]
)
def test_protocol_retries_are_one_draft_and_one_revision_owned_by_the_driver(raw):
    session, requests, steps, _ = drive(lambda payload: reply(payload, raw=raw))
    assert session.result == {} and len(requests) == 2
    assert [row["action"] for row in session.receipt["attempts"]] == [
        "draft_research",
        "revise_research",
    ]
    assert ("draft_research", "route_research", 1) in steps
    assert ("route_research", "revise_research", 0) in steps


@pytest.mark.parametrize("schema_failure_stage", ["draft_research", "revise_research"])
def test_round10_schema_repair_preserves_independent_content_revision(schema_failure_stage):
    reviews, repairs, content_revisions = [], [], []
    feedback = issue()
    patch = {
        "executiveSummary": {
            "directAnswer": draft()["executiveSummary"]["directAnswer"] + "建议检查释放。",
        }
    }

    def handler(payload):
        action, task = stage(payload), payload_task(payload)
        if action == "review_research":
            reviews.append(task)
            return reply(
                payload,
                approval()
                if len(reviews) == 2
                else approval(
                    approved=False,
                    issues=[feedback],
                ),
            )
        if task.get("schemaCorrection"):
            repairs.append(task)
            assert any(d["code"] == "model_schema_error" for d in task["diagnostics"])
            return reply(payload, draft() if task["previousDraft"] is None else patch)
        if action == "revise_research":
            content_revisions.append(task)
            assert task["reviewIssues"] == [feedback]
        if action == schema_failure_stage:
            return reply(
                payload,
                {
                    **(draft() if action == "draft_research" else patch),
                    "unexpectedField": "schema-only defect",
                },
            )
        return reply(payload, draft() if action == "draft_research" else patch)

    session, requests, _, _ = drive(handler, enable_polish=False)
    assert session.status == "approved" and len(requests) == 5
    assert len(repairs) == len(content_revisions) == session._schema_repairs == 1
    assert session._revised and len(reviews) == 2
    assert "建议检查释放" in session.result["abstract"]
    assert [row["action"] for row in session.receipt["attempts"]] == [
        "draft_research",
        "revise_research",
        "revise_research",
    ]
    failed = [row for row in session.receipt["stages"] if row["status"] == "failed"]
    assert len(failed) == 1 and "extra_forbidden" in json.dumps(failed)


def test_round10_persistent_schema_errors_stop_after_one_repair():
    session, requests, _, _ = drive(
        lambda payload: reply(payload, {**draft(), "unexpectedField": "schema-only defect"}),
        enable_polish=False,
    )
    assert len(requests) == 2 and session._schema_repairs == reader_session.MAX_SCHEMA_REPAIRS == 1
    assert session.result == {} and not session._revised
    assert [row["action"] for row in session.receipt["attempts"]] == [
        "draft_research",
        "revise_research",
    ]
    assert all(row["status"] == "failed" for row in session.receipt["attempts"])


def test_longcat_receives_v2_json_without_emulated_tools_or_final_wrapper():
    def handler(payload):
        assert "Available tools:" not in payload["messages"][0]["content"]
        return ordinary(payload)

    session, requests, _, _ = drive(
        handler,
        config=ModelConfig(
            base_url=CONFIG.base_url,
            model="fixture",
            provider="longcat",
        ),
    )
    assert session.status == "approved" and len(requests) == 3


@pytest.mark.parametrize("tokens,approved", [(150000, True), (200001, False)])
def test_v2_stage_token_budget_allows_larger_draft_but_bounds_exhaustion(tokens, approved):
    def handler(payload):
        return (
            ordinary(payload)
            if stage(payload) in {"polish_research", "review_research"}
            else reply(payload, draft(), tokens=tokens)
        )

    session, requests, _, trace = drive(handler)
    if approved:
        assert session.status == "approved" and len(requests) == 3
    else:
        assert session.result == {} and len(requests) == 2
        assert all(
            row["diagnostic"]["code"] == "step_token_budget" for row in session.receipt["attempts"]
        )
        assert all(row["status"] == "budget_exceeded" for row in trace.records)


def test_expired_shared_deadline_finishes_without_a_model_call():
    deadline = Deadline(10)
    deadline.expires = 0
    session, requests, _, _ = drive(ordinary, deadline=deadline)
    assert requests == [] and session.done and session.result == {}
    assert session.receipt["stopReason"] == "deadline"


@pytest.mark.parametrize(
    "sources,status", [([], "insufficient_evidence"), ([SOURCE], "unavailable")]
)
def test_no_sources_or_model_has_no_false_approved_result(sources, status):
    session = ReaderSession(QUERY, {}, sources, None, Deadline(120))
    assert session.step("draft_research") == "finish_research"
    session.step("finish_research")
    assert session.done and session.result == {} and session.receipt["attempts"] == []
    assert session.receipt["status"] == status


def test_abort_and_action_order_have_no_model_side_effects():
    with LLMClient(
        CONFIG,
        api_key=SECRET,
        transport=httpx.MockTransport(
            lambda request: pytest.fail("No model call expected"),
        ),
    ) as model:
        session = ReaderSession(QUERY, {}, [SOURCE], model, Deadline(120))
        for action in ("review_research", "read_evidence", "prepare_reader_attempt"):
            with pytest.raises(ValueError, match="pending action"):
                session.step(action)
        assert session.abort(SECRET) == "finish_research"
        session.step("finish_research")
        session.step("finish_research")
        assert session.done and session.result == {} and model.trace.records == []
        assert SECRET not in json.dumps(session.receipt)


@pytest.mark.parametrize("failure", ["http", "transport"])
def test_transport_failure_is_bounded_without_hiding_retries_or_error_text(failure, caplog):
    def handler(payload):
        if failure == "transport":
            raise httpx.ConnectError("Authorization: Bearer " + SECRET)
        return httpx.Response(503, json={"error": {"message": "Bearer " + SECRET}})

    session, requests, _, trace = drive(handler)
    assert session.result == {} and len(requests) == 2 and len(session.receipt["attempts"]) == 2
    assert all(row["diagnostic"]["code"] == "model_error" for row in session.receipt["attempts"])
    assert SECRET not in json.dumps(session.receipt) + trace.to_jsonl() + caplog.text


@pytest.mark.parametrize(
    "action", ["draft_research", "polish_research", "review_research", "revise_research"]
)
def test_model_output_secret_is_discarded_from_receipts_trace_and_logs(action, monkeypatch, caplog):
    def handler(payload):
        current = stage(payload)
        if current == action:
            return reply(
                payload,
                {"private-field": "&#" + ";&#".join(str(ord(char)) for char in SECRET) + ";"},
            )
        if current == "review_research" and action == "revise_research":
            return reply(payload, approval(approved=False, issues=[issue()]))
        return ordinary(payload)

    session, _, _, trace = drive(handler)
    assert any(row.get("diagnostic") for row in session.receipt["stages"]) or session.receipt[
        "review"
    ].get("_diagnostics")
    if action in {"review_research", "revise_research"}:
        assert_retained(session)
    exported = []

    def capture_export(path, text, *, encoding):
        assert path.name == "trace.jsonl" and encoding == "utf-8"
        exported.append(text)
        return len(text)

    # Check the real export boundary without creating a directory or writing a log.
    monkeypatch.setattr(harness.Path, "write_text", capture_export)
    trace.write_jsonl("trace.jsonl")
    assert len(exported) == 1
    recorded = json.dumps(session.receipt) + json.dumps(session.result) + exported[0] + caplog.text
    assert SECRET not in html.unescape(recorded)
    assert SOURCE["summary"] not in trace.to_jsonl()


def test_secret_in_captured_source_is_blocked_before_any_http_request(caplog):
    source = {**SOURCE, "summary": "x" * 410 + SECRET}
    session, requests, _, trace = drive(ordinary, sources=[source])
    assert session.result == {} and requests == [] and len(session.receipt["attempts"]) == 2
    assert session.receipt["reads"] == [
        {
            "sourceId": SOURCE["id"],
            "characters": len(evidence_text(source)),
            "sha256": sha256(evidence_text(source).encode()).hexdigest(),
        }
    ]
    assert SECRET not in json.dumps(session.receipt) + trace.to_jsonl() + caplog.text


def test_schema_diagnostics_keep_known_paths_without_echoing_untrusted_keys():
    invalid = draft()
    invalid["executiveSummary"]["directAnswer"] = {"private-invalid-value": "must-never-be-echoed"}
    invalid["arbitrary-attacker-field"] = "must-never-be-echoed"
    session, _, _, trace = drive(lambda payload: reply(payload, invalid))
    diagnostic = session.receipt["attempts"][0]["diagnostic"]
    assert {tuple(row["location"]) for row in diagnostic["validation"]} == {
        ("executiveSummary", "directAnswer"),
        ("field",),
    }
    recorded = json.dumps(session.receipt) + trace.to_jsonl()
    assert "must-never-be-echoed" not in recorded and "arbitrary-attacker-field" not in recorded


def _v26_reader(count=70, **kwargs):
    sources = [
        {
            **deepcopy(SOURCE),
            "id": f"pr-synthetic-{i}",
            "number": i + 1,
            "title": f"Synthetic workspace change {i}",
        }
        for i in range(count)
    ]
    return ReaderSession(QUERY, {}, sources, None, Deadline(1800), **kwargs)


def test_v261_reader_carries_merged_items_coverage_and_references():
    merged = dict(
        source_id="synthetic-companion",
        source_type="pr",
        title="Synthetic companion",
        merged_into="pr-synthetic-0",
        relation_note="该材料补充主卡的生命周期约束。",
    )
    fields = dict(
        checking_mode="tiered_full",
        pr_window_days=30,
        pr_historical_backfill_used=False,
        paper_prefiltered_count=0,
        pr_prefiltered_count=0,
        merged_papers_count=0,
        merged_prs_count=1,
    )
    session = _v26_reader(1, merged_items=[merged], retrieval_coverage_summary=fields)
    assert session.merged_items[0].source_id == merged["source_id"]
    assert session._synthesis_index()["secondaryCoverage"]["mergedPRs"] == 1
    session._adopt(V2SynthesisDraft.model_validate(draft([session.pr_cards[0].pr_id])))
    report = session.v2_report
    assert report.pr_cards[0].merged_companions == report.appendices.merged_items
    assert {
        name: getattr(report.appendices.retrieval_coverage_summary, name) for name in fields
    } == fields
    session._finish_research()
    reference = next(
        row for row in session.result["references"] if row["id"] == merged["source_id"]
    )
    assert reference["evidenceLevel"] == "merged_companion"
    assert {name: getattr(session.merged_items[0], name) for name in merged} == merged


def test_v261_interrupted_reader_retains_orphan_merge_without_core_cards():
    session = ReaderSession(
        QUERY,
        {},
        [],
        None,
        Deadline(90),
        retrieval_coverage_summary={"checking_mode": "tiered_full"},
        merged_items=[
            dict(
                source_id="orphan-companion",
                source_type="paper",
                title="Synthetic orphan",
                merged_into="absent-paper",
                relation_note="与尚未取得的主卡相关。",
            )
        ],
    )
    session.abort("deadline")
    session.step("finish_research")
    assert session.v2_report.appendices.merged_items[0].source_id == "orphan-companion"
    assert session.v2_report.appendices.retrieval_coverage_summary.verification_complete is False
    assert session.receipt["validationIssues"] and not session.receipt["review"]["approved"]
    assert session.result["references"][0]["evidenceLevel"] == "merged_companion"


@pytest.mark.parametrize(
    "mode,seconds,hard_limit,reason",
    [
        ("tiered_full", 90, 5400, "deadline"),
        ("tiered_full", reader_session.MIN_DYNAMIC_SECONDS, 5400, "hard_time_limit"),
        ("tiered_full", 900, 90, "deadline"),
        (None, 900, 5400, "deadline"),
    ],
)
def test_v261_reader_deadline_reason_uses_effective_limit(mode, seconds, hard_limit, reason):
    session = _v26_reader(1, retrieval_coverage_summary={"checking_mode": mode})
    session.deadline = Deadline(seconds, hard_limit_seconds=hard_limit)
    session._fail(ResearchDeadline("deadline reached"), "draft_research")
    assert session.receipt["stopReason"] == reason
    if mode == "tiered_full":
        assert session.retrieval_coverage_summary.verification_complete is False
        assert session.retrieval_coverage_summary.stop_reason == reason


@pytest.mark.parametrize(
    "provenance", ["triageDecision", "triage_decision", "merged_items", "companions", "candidate"]
)
@pytest.mark.parametrize("aggregates", [False, True])
def test_v261_merge_pr_never_counts_as_direct_or_dropped_shell(provenance, aggregates):
    session = _v26_reader(1)
    companion = dict(
        source_id="synthetic-companion",
        source_type="pr",
        title="Companion",
        merged_into=session.pr_cards[0].pr_id,
        relation_note="该材料补充同一机制。",
    )
    progress = {"sourceId": companion["source_id"], "relevance": "direct", "cardStatus": "pending"}
    candidate = {"prProgress": [progress, progress]}
    kwargs = {}
    if provenance in {"triageDecision", "triage_decision"}:
        progress[provenance] = "merge"
    elif provenance == "merged_items":
        kwargs["merged_items"] = [companion, companion]
    elif provenance == "companions":
        session.pr_cards[0].merged_companions = reader_session.ReportAppendices.model_validate(
            {"merged_items": [companion]}
        ).merged_items
    else:
        candidate["mergedItems"] = [companion]
    if aggregates:
        candidate.update(
            directPrTotal=2,
            droppedShellPrCount=1,
            prCoverage={"direct": 2, "pending": 1, "summarized": 1},
        )
    stats = reader_session._delivery_gate_statistics(
        [], session.pr_cards, candidate=candidate, **kwargs
    )
    assert stats["direct_pr_total"] == 1
    assert stats["dropped_shell_pr_count"] == 0 and stats["shell_pr_ratio"] == 0
    # A genuinely dropped include card must still count against the gate.
    candidate["prProgress"].append(
        {"sourceId": "missing-core-pr", "relevance": "direct", "cardStatus": "pending"}
    )
    stats = reader_session._delivery_gate_statistics(
        [], session.pr_cards, candidate=candidate, **kwargs
    )
    assert stats["direct_pr_total"] == 2
    assert stats["dropped_shell_pr_count"] == 1 and stats["shell_pr_ratio"] == 0.5


def test_v261_reader_rejects_malformed_merged_schema_and_defaults_empty():
    assert _v26_reader(1).merged_items == []
    with pytest.raises(ValueError):
        _v26_reader(1, merged_items=[{"source_id": "missing-required-fields"}])


def test_v261_merge_without_legacy_progress_is_not_a_dropped_core_shell():
    session = _v26_reader(1)
    companion = dict(
        source_id="unlisted-companion",
        source_type="pr",
        title="Companion",
        merged_into=session.pr_cards[0].pr_id,
        relation_note="补充主卡边界。",
    )
    stats = reader_session._delivery_gate_statistics(
        [],
        session.pr_cards,
        retrieval={"direct_pr_total": 2, "dropped_shell_pr_count": 1},
        merged_items=[companion],
    )
    assert stats["direct_pr_total"] == 1
    assert stats["dropped_shell_pr_count"] == 0 and stats["shell_pr_ratio"] == 0


def test_v26_reader_large_payload_dynamic_budgets_and_agent_audience():
    events = []
    secondary = [
        {
            "pr_id": f"secondary-synthetic-{i}",
            "repository": "synthetic/project",
            "number": i + 1,
            "title": f"Supplement {i}",
            "light_summary": "仅附录展示的次要摘要，不提供给主文写作。",
        }
        for i in range(50)
    ]
    session = _v26_reader(channel="agent", on_progress=events.append, secondary_prs=secondary)
    payload = session._payload()
    assert len(payload["pr_cards"]) == len(payload["synthesisIndex"]["sourceCatalog"]) == 70
    assert _estimated_input_tokens(payload) <= 32000
    assert "quoteExcerpt" not in json.dumps(payload)
    assert secondary[0]["light_summary"] not in json.dumps(payload, ensure_ascii=False)
    assert payload["secondaryCoverage"]["secondaryPRs"] == 50
    assert session._stage_seconds("draft_research") == 260
    assert session._stage_seconds("revise_research") == 260
    report = session._assemble(draft(card.pr_id for card in session.pr_cards))
    assert report.audience == "agent"
    session.step("draft_research")
    assert events and events[-1]["stage"] == "draft_research"
    assert "papersCoreTotal" in events[-1] and "prsSecondaryDone" in events[-1]
    assert events[-1]["prsCoreTotal"] == events[-1]["prsCoreDone"] == 70
    assert events[-1]["prsSecondaryDone"] == 50


def test_v26_reader_all_validation_stages_share_cache(monkeypatch):
    cache = SourceEvidenceIndexCache()
    session = _v26_reader(1, index_cache=cache)
    value = V2SynthesisDraft.model_validate(draft([session.pr_cards[0].pr_id]))
    session._adopt(value)
    assert session._index_cache is cache and cache._indexes

    def rebuilt(*args, **kwargs):
        pytest.fail("Cross-stage validation rebuilt an evidence index")

    monkeypatch.setattr(SourceEvidenceIndex, "build", rebuilt)
    monkeypatch.setattr(
        reader_session,
        "complete_v2",
        lambda model, role, prompt, payload, schema, budget: (schema.model_validate({}), None),
    )
    session._polish_research()
    session._review_research()
    session._finish_research()
    assert session.done


@pytest.mark.parametrize("during_wait", [False, True])
def test_v26_reader_cancel_preserves_evidence_and_finishes(during_wait):
    cancel = Event()
    events = []
    session = _v26_reader(3, cancel_event=cancel, on_progress=events.append, channel="agent")
    if during_wait:
        session._retry_action = "draft_research"
        session._stage_budget("draft_research", 200)
        session._rate_limit_record = {"status": "waiting"}
        session.next_action = "wait_model"
    cancel.set()
    assert session.step(session.next_action) == "finish_research"
    session.step("finish_research")
    assert session.done and session.receipt["stopReason"] == "cancelled"
    report = session.v2_report
    assert report.audience == "agent" and len(report.pr_cards) == 3
    assert report.appendices.retrieval_coverage_summary.verification_complete is False
    assert report.appendices.retrieval_coverage_summary.stop_reason == "cancelled"
    assert events[-1]["stage"] == "finish_research"


def test_v26_reader_truncation_and_large_revision_bound_entire_request(monkeypatch):
    session = _v26_reader(90)
    session._last_truncated = True
    session._writer = object()
    captured = []

    def complete(model, role, prompt, payload, schema, budget):
        captured.append((prompt, payload, schema, budget))
        return V2SynthesisDraft.model_validate(draft(card.pr_id for card in session.pr_cards)), None

    monkeypatch.setattr(reader_session, "complete_v2", complete)
    session._revise_research()
    prompt, payload, schema, budget = captured[0]
    assert (
        "8,000 tokens" in payload["outputBudgetHint"]
        and "briefLead ≤120" in payload["outputBudgetHint"]
    )
    assert (
        _estimated_input_tokens(payload)
        + _estimated_input_tokens({"prompt": prompt, "schema": schema.model_json_schema()})
        + 2048
        <= 32000
    )
    assert len(payload["synthesisIndex"]["sourceCatalog"]) == 90
    assert budget.max_seconds == 300


class FakeDeadline:
    def __init__(self, seconds=360):
        self.now, self.expires = 0.0, seconds
        self.budgets = []

    @property
    def remaining(self):
        return max(0.0, self.expires - self.now)

    def check(self):
        if not self.remaining:
            raise ResearchDeadline("expired")

    def budget(self, name, seconds, tokens):
        self.check()
        budget = Budget(
            name,
            max_seconds=min(seconds, self.remaining),
            max_tokens=tokens,
            clock=lambda: self.now,
            global_deadline=self.expires,
            deadline_remaining=lambda: self.remaining,
        )
        self.budgets.append(budget)
        return budget


@pytest.fixture
def fake_wait(monkeypatch):
    deadline, sleeps = FakeDeadline(), []

    def sleep(seconds):
        assert 0 < seconds <= 5
        sleeps.append(seconds)
        deadline.now += seconds

    monkeypatch.setattr(reader_session, "monotonic", lambda: deadline.now)
    monkeypatch.setattr(reader_session, "sleep", sleep)
    # The shared HTTP cooldown and the SAGE wait must observe the same clock.
    monkeypatch.setattr(harness.time, "monotonic", lambda: deadline.now)

    def hidden_wait(seconds):
        pytest.fail("A session retry must wait through wait_model, not inside HTTP transport")

    monkeypatch.setattr(harness.time, "sleep", hidden_wait)
    return deadline, sleeps


def limited(delay=None):
    return httpx.Response(429, headers={} if delay is None else {"Retry-After": str(delay)})


def rate_drive(handler, deadline):
    return drive(handler, deadline=deadline, config=RATE_CONFIG, routing=RATE_ROUTING)


def budgets_for(deadline, action):
    return [budget for budget in deadline.budgets if budget.card_id == "research-v2-" + action]


def test_draft_rate_limit_wait_is_chunked_and_reuses_request_attempt_and_budget(fake_wait):
    deadline, sleeps = fake_wait
    drafts = []

    def handler(payload):
        if stage(payload) == "draft_research":
            drafts.append(payload)
            if len(drafts) == 1:
                return limited(12)
        return ordinary(payload)

    session, requests, steps, _ = rate_drive(handler, deadline)
    assert sleeps == [5, 5, 2] and session.status == "approved"
    assert drafts[0] == drafts[1] and len(requests) == 4
    assert len(session.receipt["attempts"]) == len(budgets_for(deadline, "draft_research")) == 1
    assert [row[1] for row in steps if row[0] == "wait_model"] == [
        "wait_model",
        "wait_model",
        "draft_research",
    ]
    assert session.receipt["modelRateLimits"] == [
        {
            "action": "draft_research",
            "retryAfterSeconds": 12,
            "retry": 1,
            "status": "retrying",
        }
    ]
    assert "waitReason" not in session.receipt and session.receipt["waitRemainingSeconds"] == 0


def test_persistent_rate_limit_stops_after_two_retries_without_semantic_retry_loop(fake_wait):
    deadline, sleeps = fake_wait
    session, requests, _, _ = rate_drive(lambda payload: limited(), deadline)
    assert len(requests) == 3 and sleeps == [2, 4]
    assert session.result == {} and len(session.receipt["attempts"]) == 1
    assert session.receipt["rateLimitRetries"] == 2
    assert session.receipt["stopReason"] == "rate_limit_exhausted"
    assert session.receipt["modelRateLimits"][-1]["status"] == "rate_limit_exhausted"


@pytest.mark.parametrize(
    "seconds,delay,reason",
    [
        (1, None, "rate_limit_deadline"),
        (360, 161, "rate_limit_budget"),
    ],
)
def test_wait_longer_than_global_or_stage_budget_stops_without_sleep(
    fake_wait, seconds, delay, reason
):
    deadline, sleeps = fake_wait
    deadline.expires = seconds
    session, requests, steps, _ = rate_drive(lambda payload: limited(delay), deadline)
    assert len(requests) == 1 and sleeps == [] and session.result == {}
    assert session.receipt["stopReason"] == reason
    assert session.receipt.get("rateLimitRetries", 0) == 0
    assert not any(row[0] == "wait_model" for row in steps)


def test_review_rate_limit_reuses_messages_stage_budget_and_validated_draft(fake_wait):
    deadline, sleeps = fake_wait
    reviews = []

    def handler(payload):
        if stage(payload) == "review_research":
            reviews.append(payload)
            if len(reviews) == 1:
                return limited(2)
        return ordinary(payload)

    session, requests, steps, _ = rate_drive(handler, deadline)
    assert session.status == "approved" and sleeps == [2] and len(requests) == 4
    assert reviews[0] == reviews[1] and len(budgets_for(deadline, "review_research")) == 1
    assert len(session.receipt["attempts"]) == len(session.receipt["reads"]) == 1
    assert ("wait_model", "review_research", 0) in steps


def test_review_retry_after_must_fit_review_budget_and_retains_valid_draft(fake_wait):
    deadline, sleeps = fake_wait
    session, requests, _, _ = rate_drive(
        lambda payload: limited(301) if stage(payload) == "review_research" else ordinary(payload),
        deadline,
    )
    assert_retained(session)
    assert sleeps == [] and len(requests) == 3
    assert session.receipt["stopReason"] == "rate_limit_budget"
    assert len(session.receipt["attempts"]) == 1


def test_revision_rate_limit_keeps_one_revision_and_fresh_independent_review_budget(fake_wait):
    deadline, sleeps = fake_wait
    revisions, reviews = [], []

    def handler(payload):
        if stage(payload) == "review_research":
            reviews.append(payload)
            return reply(
                payload,
                approval() if len(reviews) > 1 else approval(approved=False, issues=[issue()]),
            )
        if stage(payload) == "revise_research":
            revisions.append(payload)
            return (
                limited(7)
                if len(revisions) == 1
                else reply(
                    payload,
                    {
                        "executiveSummary": {
                            "directAnswer": draft()["executiveSummary"]["directAnswer"]
                            + "建议检查释放。"
                        }
                    },
                )
            )
        return ordinary(payload)

    session, _, steps, _ = rate_drive(handler, deadline)
    assert session.status == "approved" and sleeps == [5, 2]
    assert len(session.receipt["attempts"]) == 2 and revisions[0] == revisions[1]
    assert len(budgets_for(deadline, "revise_research")) == 1
    assert len(budgets_for(deadline, "review_research")) == 2
    assert len(session.receipt["reads"]) == 1 and ("wait_model", "revise_research", 0) in steps


def test_revision_wait_is_charged_to_original_stage_budget_and_preserves_step_a(fake_wait):
    deadline, sleeps = fake_wait
    revisions = []

    def handler(payload):
        if stage(payload) == "review_research":
            return reply(payload, approval(approved=False, issues=[issue()]))
        if stage(payload) == "revise_research":
            revisions.append(payload)
            if len(revisions) == 1:
                return limited(60)
            deadline.now += 71
            return reply(payload, {})
        return ordinary(payload)

    session, _, _, _ = rate_drive(handler, deadline)
    assert_retained(session)
    assert len(revisions) == 2 and sum(sleeps) == 60 and max(sleeps) <= 5
    assert len(budgets_for(deadline, "revise_research")) == 1
    assert session.receipt["attempts"][-1]["diagnostic"]["code"] == "step_timeout"
    assert session.result["abstract"] == draft()["executiveSummary"]["directAnswer"]


def test_wall_budget_is_not_refreshed_when_routing_to_the_single_revision(fake_wait):
    deadline, _ = fake_wait

    def handler(payload):
        deadline.now += 161
        return reply(payload, draft())

    session, requests, _, _ = drive(handler, deadline=deadline)
    assert session.result == {} and len(requests) == 2
    assert (
        len(budgets_for(deadline, "draft_research"))
        == len(budgets_for(deadline, "revise_research"))
        == 1
    )
    assert all(row["diagnostic"]["code"] == "step_timeout" for row in session.receipt["attempts"])


def test_global_deadline_during_wait_prevents_another_model_request(fake_wait, monkeypatch):
    deadline, sleeps = fake_wait

    def expire(seconds):
        sleeps.append(seconds)
        deadline.now = deadline.expires

    monkeypatch.setattr(reader_session, "sleep", expire)
    session, requests, _, _ = rate_drive(lambda payload: limited(12), deadline)
    assert len(requests) == 1 and sleeps == [5] and session.result == {}
    assert session.receipt["stopReason"] == "deadline"
    assert session.receipt["modelRateLimits"][0]["status"] == "expired"


def test_rate_limit_cannot_create_a_third_semantic_attempt(fake_wait):
    deadline, sleeps = fake_wait
    session, requests, _, _ = rate_drive(
        lambda payload: limited(2)
        if payload_task(payload).get("diagnostics")
        else reply(payload, {}),
        deadline,
    )
    assert len(requests) == 4 and sleeps == [2, 2] and session.result == {}
    assert [row["action"] for row in session.receipt["attempts"]] == [
        "draft_research",
        "revise_research",
    ]
    assert session.receipt["stopReason"] == "rate_limit_exhausted"


@pytest.mark.parametrize("failure", ["transport", "rate_limit"])
def test_optional_polish_failure_keeps_step_a_and_still_allows_independent_review(
    fake_wait, failure
):
    deadline, sleeps = fake_wait

    def handler(payload):
        if stage(payload) == "polish_research":
            return limited(91) if failure == "rate_limit" else httpx.Response(503)
        return ordinary(payload)

    session, requests, _, _ = rate_drive(handler, deadline)
    assert session.status == "approved" and len(requests) == 3 and sleeps == []
    assert session.result["abstract"] == draft()["executiveSummary"]["directAnswer"]
    assert len(session.receipt["attempts"]) == 1


@pytest.mark.parametrize("defect", ["number", "block", "empty_answer"])
def test_degraded_polish_is_discarded_and_review_sees_faithful_step_a(defect):
    bad_answer = {"number": "时延下降 88%。", "block": "参见内部块 B003。", "empty_answer": ""}[
        defect
    ]

    def handler(payload):
        if stage(payload) == "polish_research":
            return reply(payload, {"executiveSummary": {"directAnswer": bad_answer}})
        if stage(payload) == "review_research":
            assert (
                payload_task(payload)["candidate"]["executiveSummary"]["directAnswer"]
                == draft()["executiveSummary"]["directAnswer"]
            )
        return ordinary(payload)

    session, requests, _, _ = drive(handler)
    assert session.status == "approved" and len(requests) == 3
    polish = next(row for row in session.receipt["stages"] if row["action"] == "polish_research")
    assert polish["status"] == "discarded"
    assert polish["validationIssues"] or polish["deliveryGate"]["failures"]
    assert session.result["abstract"] == draft()["executiveSummary"]["directAnswer"]


def test_polish_can_be_disabled_or_skipped_when_time_is_short(fake_wait):
    deadline, _ = fake_wait
    deadline.expires = 29
    for options in ({"deadline": deadline}, {"enable_polish": False}):
        session, requests, _, _ = drive(ordinary, **options)
        assert session.status == "approved"
        assert [stage(payload) for payload in requests] == ["draft_research", "review_research"]


def test_finish_recomputes_gate_instead_of_trusting_previous_approval():
    with LLMClient(
        CONFIG,
        api_key=SECRET,
        transport=httpx.MockTransport(
            lambda request: ordinary(json.loads(request.content)),
        ),
    ) as model:
        session = ReaderSession(QUERY, {}, [SOURCE], model, Deadline(120))
        for _ in range(12):
            if session.next_action == "finish_research":
                break
            session.step(session.next_action)
        else:
            pytest.fail("The valid draft did not reach finish_research within the V2 limit")
        assert session.status == "approved"
        session.v2_report.executive_summary.direct_answer = ""
        session.v2_report.delivery_gate.passed = True
        session.step("finish_research")
        assert_retained(session)
        assert "direct_answer_present" in session.receipt["deliveryGate"]["failures"]


def test_abort_after_draft_keeps_structured_result_but_never_approves():
    with LLMClient(
        CONFIG,
        api_key=SECRET,
        transport=httpx.MockTransport(
            lambda request: ordinary(json.loads(request.content)),
        ),
    ) as model:
        session = ReaderSession(QUERY, {}, [SOURCE], model, Deadline(120))
        session.step("draft_research")
        session.abort(SECRET)
        session.step("finish_research")
        assert_retained(session)
        assert SECRET not in json.dumps(session.result) + json.dumps(session.receipt)
