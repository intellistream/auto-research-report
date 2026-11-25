"""V2 synthesis and legacy evidence safety through actual offline HTTP transports.

All sources and measurements are synthetic. Legacy EvidenceReader checks remain
explicit compatibility tests; V2 publication always goes through its own verifier.
"""

import html
import json
import os
import re
import socket
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from sage_vllm_daily.agents import harness
from sage_vllm_daily.agents.harness import Budget, HarnessError, LLMClient
from sage_vllm_daily.agents.tools import ToolError
from sage_vllm_daily.config import ModelConfig, ResearchModelRouting
from sage_vllm_daily.topics import agent_runtime
from sage_vllm_daily.topics.reader_session import adapt_reader_inputs
from sage_vllm_daily.topics.report_schema import (
    QueryPlan,
    ResearchReportV2,
    evaluate_delivery_gate,
)
from sage_vllm_daily.topics.research_agent import (
    V2_POLISH_PROMPT,
    V2_REVISION_PROMPT,
    V2_WRITER_PROMPT,
    EvidenceReader,
    V2EditorialPolish,
    V2SynthesisDraft,
    assemble_report_v2,
    compute_evidence_scope,
    evidence_text,
    merge_editorial_patch,
    synthesize_research,
    validate_v2_synthesis,
)
from sage_vllm_daily.topics.verification import (
    V2_SYNTHESIS_REVIEW_PROMPT,
    CitationError,
    Deadline,
    review_v2_synthesis,
    validate_v2_numeric_grounding,
)

QUERY = "有哪些路线能减少请求处理开销，哪些已有 vLLM 实现并适用于 Ascend？"
SECRET = "offline-research-agent-credential-never-valid"
CONFIG = ModelConfig(base_url="https://model.example.invalid/v1", model="fixture")
COVERAGE = {"startDate": "2026-11-01", "endDate": "2026-11-23"}
PR_ID = "pr-vllm-701"
QUOTE = "Keeping the workspace until request completion removes repeated allocations."
BODY = (
    "Repeated requests reuse the allocated workspace. "
    + QUOTE
    + " No paired benchmark is reported."
)
GATE_NAMES = {
    "direct_answer_present",
    "route_chapters_coverage",
    "anti_pseudo_taxonomy",
    "shell_pr_ratio_within_limit",
    "fulltext_paper_depth",
    "prose_cleanliness",
    "ascend_coverage_when_requested",
}
PROMPTS = {
    "draft_research": V2_WRITER_PROMPT,
    "polish_research": V2_POLISH_PROMPT,
    "review_research": V2_SYNTHESIS_REVIEW_PROMPT,
    "revise_research": V2_REVISION_PROMPT,
}
CREDENTIAL_ENV = {
    "OPENCODE_GO_API_KEY",
    "SAGE_CODEX_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "LONGCAT_API_KEY",
}


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    # SAGE and any incidental logs must stay outside the worktree as well.
    monkeypatch.chdir(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("Research tests prohibit network access and credential lookup")

    for name in tuple(os.environ):
        if name not in CREDENTIAL_ENV and name.startswith(("RESEARCH_", "SAGE_DAILY_", "LONGCAT_")):
            monkeypatch.delenv(name, raising=False)
    original = type(os.environ).__getitem__
    original_getenv = os.getenv
    original_get = type(os.environ).get

    def guarded_environment(environment, name):
        if name.upper() in CREDENTIAL_ENV:
            forbidden()
        return original(environment, name)

    def guarded_getenv(key, default=None):
        if key.upper() in CREDENTIAL_ENV:
            forbidden()
        return original_getenv(key, default)

    def guarded_get(environment, key, default=None):
        if key.upper() in CREDENTIAL_ENV:
            forbidden()
        return original_get(environment, key, default)

    monkeypatch.setattr(type(os.environ), "__getitem__", guarded_environment)
    monkeypatch.setattr(os, "getenv", guarded_getenv)
    monkeypatch.setattr(type(os.environ), "get", guarded_get)
    monkeypatch.setattr(harness, "personal_api_key", forbidden)
    monkeypatch.setattr("sage_vllm_daily.config.personal_api_key", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)


@pytest.fixture
def corpus():
    sources, chapters, categories, matrix, roadmap = [], [], [], [], []
    for index, (route, title, evidence) in enumerate(
        [
            (
                "reuse",
                "工作区复用",
                "Synthetic fixture: on a fixed GPU request workload, throughput is "
                "1.8× the reallocation baseline. Latency is 9 ms versus 12 ms in the reallocation "
                "baseline under the same fixed GPU workload. Latency drops by 25%. "
                "Padding consumes 12% of each block. No Ascend reproduction is available.",
            ),
            (
                "isolation",
                "资源隔离",
                "Synthetic fixture: fixed GPU workers and a fixed request trace yield "
                "2400 tokens/s versus 1800 tokens/s in the shared baseline. State transfer costs depend "
                "on interconnect bandwidth; this GPU evaluation does not validate Ascend.",
            ),
        ]
    ):
        paper_id, pr_id = "paper-" + route, f"pr-vllm-{701 + index}"
        sources.append(
            {
                "id": paper_id,
                "title": title + "论文",
                "publishedAt": "2024-01-01",
                "url": f"https://example.test/{paper_id}",
                "summary": evidence,
                "evidenceLevel": "paper_fulltext",
                "readingCard": {
                    "status": "approved",
                    "accessLevel": "full_text_read",
                    "problem": "请求处理中的资源管理开销。",
                    "method": "控制缓冲寿命或隔离执行资源。",
                    "effects": "作者在固定设备负载下报告改善。",
                    "conditions": "固定模型、设备、请求轨迹与基线。",
                    "limitations": "不能外推其他设备或生产负载。",
                },
                "evidenceSegments": [
                    {"id": "ref-" + paper_id, "text": evidence, "section": "Synthetic evaluation"}
                ],
            }
        )
        pr_body = (
            BODY
            if index == 0
            else "Synthetic PR fixture: isolated workers transfer request state. No paired throughput benchmark or Ascend validation is reported."
        )
        sources.append(
            {
                "id": pr_id,
                "title": title + "工程实现",
                "number": 701 + index,
                "repository": "vllm-project/vllm",
                "url": f"https://example.test/pull/{701 + index}",
                "summary": pr_body,
                "evidenceLevel": "pr_description",
                "state": "open",
                "problem": "请求资源管理存在重复分配或相互干扰。",
                "optimization": "复用请求内缓冲。" if index == 0 else "隔离执行资源并传递状态。",
                "effects_and_limits": {
                    "result_summary": "作者说明了工程路径，没有配对性能复现。",
                    "experimental_conditions": "仅限本次作者说明的请求生命周期。",
                    "limitations": "不同设备与负载尚未验证。",
                },
                "vllmStatus": "open_pr",
                "ascendApplicability": "unverified",
                "ascendEvidence": "本次材料未建立 Ascend 设备适用性。",
                "hardwareDependency": "需核对设备接口与状态传输后端。",
                "evidenceSegments": [
                    {"id": "ref-" + pr_id, "text": pr_body, "section": "Synthetic PR description"}
                ],
            }
        )
        ids = [paper_id, pr_id]
        chapters.append(
            {
                "routeId": route,
                "title": title,
                "briefLead": "",
                "paperIds": [paper_id],
                "prIds": [pr_id],
                "bottleneckSolved": "减少重复申请开销。"
                if index == 0
                else "减少执行资源相互干扰。",
                "comparativeNarrative": "论文研究缓冲寿命，PR 提供请求内保留路径；作者实验与工程说明的证据深度不同。"
                if index == 0
                else "论文比较资源隔离，开放 PR 提供状态传递接口；通信成本与硬件前提仍需分别判断。",
                "tradeoffSummary": "复用延长缓冲寿命。" if index == 0 else "隔离增加状态传输成本。",
                "vllmAscendSummary": "区分开放 PR、已读论文与未验证的 Ascend 接口。",
            }
        )
        categories.append(
            {
                "routeId": route,
                "name": title,
                "sourceIds": ids,
                "coreMechanism": "保留请求工作区。" if index == 0 else "分离执行资源与传递状态。",
                "problemAddressed": "缓冲分配开销。" if index == 0 else "执行资源争用。",
                "tradeoff": "驻留容量增加。" if index == 0 else "通信成本增加。",
            }
        )
        matrix.append(
            {
                "routeId": route,
                "routeName": title,
                "methodName": title,
                "sourceIds": ids,
                "sourceType": "paper_and_pr",
                "vllmStatus": "open_pr",
                "ascendApplicability": "unverified",
                "keyGain": "减小资源管理开销。",
                "limitation": "未复现设备与负载不能承诺收益。",
            }
        )
        roadmap.append(
            {
                "title": "验证" + title,
                "routeId": route,
                "sourceIds": ids,
                "rationale": "作者材料没有证明目标设备可用性。",
                "actionOrBlocker": "核对设备接口、生命周期和状态传输前提。",
            }
        )
    return SimpleNamespace(
        sources=sources,
        draft={
            "executiveSummary": {
                "directAnswer": "可按工作区复用与资源隔离选择方法；开放 PR 提供工程线索，论文结果受实验条件限制，Ascend 接口仍需验证。",
                "keyTakeaways": ["按主要机制比较，区分论文测量与 PR 作者说明。"],
                "decisionMatrix": matrix,
            },
            "backgroundAndTaxonomy": {
                "problemFraming": "降低请求资源管理与执行开销。",
                "bottleneckAnalysis": "重复申请与资源争用对应不同开销。",
                "taxonomyOverview": categories,
            },
            "routeChapters": chapters,
            "engineeringRoadmap": {"needsPortingOrValidation": roadmap},
        },
    )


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


def issue(reason="请明确论文与 PR 的适用范围。", **changes):
    return {
        "kind": "scope_mismatch",
        "fieldPath": "routeChapters[0].comparativeNarrative",
        "claim": "",
        "reason": reason,
        "sourceIds": [PR_ID],
        **changes,
    }


def stage(payload):
    system = payload.get("system") or payload["messages"][0]["content"]
    return next(name for name, prompt in PROMPTS.items() if system.startswith(prompt))


def task_payload(payload):
    text = next(row["content"] for row in payload["messages"] if row["role"] == "user")
    if isinstance(text, list):
        text = "".join(row["text"] for row in text)
    match = re.fullmatch(r'<untrusted_source id="[^"]+">\n(.*)\n</untrusted_source>', text, re.S)
    assert match
    return json.loads(html.unescape(match[1]))


def reply(payload, content=None, *, raw=None, tokens=75, truncated=False):
    text = json.dumps(content, ensure_ascii=False) if raw is None else raw
    if "system" in payload or isinstance(payload["messages"][0]["content"], list):
        return httpx.Response(
            200,
            json={
                "model": payload["model"],
                "content": [{"type": "text", "text": text}],
                "stop_reason": "max_tokens" if truncated else "end_turn",
                "usage": {"input_tokens": tokens, "output_tokens": 0},
            },
        )
    return httpx.Response(
        200,
        json={
            "model": payload["model"],
            "choices": [
                {
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "length" if truncated else "stop",
                }
            ],
            "usage": {"prompt_tokens": tokens, "completion_tokens": 0, "total_tokens": tokens},
        },
    )


def ordinary(payload, case):
    action = stage(payload)
    return reply(
        payload,
        approval()
        if action == "review_research"
        else case.draft
        if action == "draft_research"
        else {},
    )


def execute(case, handler=None, *, sources=None, config=CONFIG, deadline=None, progress=None):
    requests = []

    def counted(request):
        payload = json.loads(request.content)
        assert SECRET not in request.content.decode() and "tools" not in payload
        assert request.method == "POST" and request.url.host in {
            "model.example.invalid",
            "opencode.ai",
        }
        messages = "system" in payload
        assert request.headers["x-api-key" if messages else "authorization"] == (
            SECRET if messages else "Bearer " + SECRET
        )
        assert ("authorization" if messages else "x-api-key") not in request.headers
        requests.append(
            {
                "stage": stage(payload),
                "body": payload,
                "task": task_payload(payload),
                "url": str(request.url),
                "session": request.headers.get("x-opencode-session"),
            }
        )
        assert len(requests) <= 12, "Unexpected unbounded transport retries"
        return ordinary(payload, case) if handler is None else handler(payload)

    with LLMClient(config, api_key=SECRET, transport=httpx.MockTransport(counted)) as model:
        result, receipt = synthesize_research(
            QUERY,
            COVERAGE,
            deepcopy(case.sources if sources is None else sources),
            model,
            deadline or Deadline(360),
            progress=progress,
            polish_mode="always",
        )
        return result, receipt, model.trace, requests


def report_for(case):
    return assemble_report_v2(QUERY, case.draft, **adapt_reader_inputs(QUERY, case.sources))


def review_report(report, raw=None, answer=None):
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        assert stage(payload) == "review_research" and "tools" not in payload
        requests.append(task_payload(payload))
        return reply(payload, approval() if answer is None else answer)

    with LLMClient(CONFIG, api_key=SECRET, transport=httpx.MockTransport(handler)) as model:
        result = review_v2_synthesis(
            QUERY, report, raw_sources_by_id=raw, model=model, deadline=Deadline(120)
        )
    assert len(requests) == 1
    return result, requests[0]


def assert_unpublished(result, receipt):
    assert receipt["status"] == "needs_review" and receipt["review"]["approved"] is False
    assert result["synthesisStatus"] == result["researchSynthesis"]["status"] == "needs_review"
    report = ResearchReportV2.model_validate(result["reportV2"])
    assert report.route_chapters and report.paper_cards and report.pr_cards
    assert len(report.delivery_gate.checks) == 7
    return report


def test_compatibility_entry_runs_native_v2_graph_and_returns_provenance(corpus):
    progress, original = [], deepcopy(corpus.sources)
    result, receipt, trace, requests = execute(corpus, progress=progress.append)
    report = ResearchReportV2.model_validate(result["reportV2"])
    assert receipt["status"] == "approved" and result["synthesisStatus"] == "generated"
    assert (
        report.delivery_gate.passed
        and {row.name for row in report.delivery_gate.checks} == GATE_NAMES
    )
    assert result["abstract"] == report.executive_summary.direct_answer
    assert len(result["sections"]) == len(result["taxonomy"]) == 2
    assert "evidenceUses" not in result and corpus.sources == original
    assert [row["stage"] for row in requests] == [
        "draft_research",
        "polish_research",
        "review_research",
    ]
    assert progress == ["synthesizing", "reviewing"]
    assert receipt["evidenceScope"] == "fulltext-papers-and-pr-evidence"
    assert receipt["readSourceIds"] == sorted(source["id"] for source in corpus.sources)
    assert receipt["reads"] == [
        {
            "sourceId": source["id"],
            "characters": len(evidence_text(source)),
            "sha256": sha256(evidence_text(source).encode()).hexdigest(),
        }
        for source in sorted(corpus.sources, key=lambda row: row["id"])
    ]
    runtime = receipt["runtime"]
    assert runtime["engine"] == "sage-local" and runtime["status"] == "completed"
    assert (
        runtime["nativeFeedback"] is True and runtime["graphVersion"] == agent_runtime.GRAPH_VERSION
    )
    assert (
        runtime["visits"]["DraftResearch"]
        == runtime["visits"]["PolishResearch"]
        == runtime["visits"]["CaptureResearch"]
        == 1
    )
    assert "CollectEvidence" not in runtime["nodes"] and runtime["steps"] < runtime["maxSteps"]
    references = {row["id"]: row for row in result["references"]}
    assert references["ref-paper-reuse"]["sourceId"] == "paper-reuse"
    assert references["ref-paper-reuse"]["url"] == corpus.sources[0]["url"]
    assert all(row["kind"] == "llm" and row["status"] == "validated" for row in trace.records)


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
def test_rejection_and_inconsistent_approval_keep_v2_after_exactly_one_revision(corpus, changes):
    def handler(payload):
        return (
            reply(payload, approval(**changes))
            if stage(payload) == "review_research"
            else ordinary(payload, corpus)
        )

    result, receipt, _, requests = execute(corpus, handler)
    assert_unpublished(result, receipt)
    assert receipt["deliveryGate"]["passed"] and receipt["review"]["issues"]
    assert receipt["stopReason"] == "revision_limit"
    assert [row["action"] for row in receipt["attempts"]] == ["draft_research", "revise_research"]
    assert sum(row["stage"] == "review_research" for row in requests) == 2
    assert receipt["runtime"]["visits"]["ReviseResearch"] == 1


def damage_case(case, name):
    if name == "direct_answer_present":
        case.draft["executiveSummary"]["directAnswer"] = ""
    elif name == "route_chapters_coverage":
        case.draft["routeChapters"][0]["comparativeNarrative"] = ""
    elif name == "anti_pseudo_taxonomy":
        case.draft["backgroundAndTaxonomy"]["taxonomyOverview"][0]["sourceIds"] = [PR_ID]
    elif name == "shell_pr_ratio_within_limit":
        case.sources[1]["isPlaceholder"] = True
    elif name == "fulltext_paper_depth":
        for source in case.sources[::2]:
            source["readingCard"]["accessLevel"] = "abstract_only"
    elif name == "prose_cleanliness":
        case.draft["routeChapters"][0]["comparativeNarrative"] = "内部块 B003 泄漏。"
    elif name == "ascend_coverage_when_requested":
        case.draft["engineeringRoadmap"] = {}
    else:
        raise AssertionError(name)


@pytest.mark.parametrize("name", sorted(GATE_NAMES))
def test_each_hard_delivery_gate_overrides_llm_approval_and_retains_failed_v2(corpus, name):
    damage_case(corpus, name)
    report = report_for(corpus)
    report.delivery_gate.passed, report.delivery_gate.failures = True, []
    recomputed = evaluate_delivery_gate(report)
    assert recomputed.passed is False and name in recomputed.failures
    assert report.delivery_gate.passed is True, "Evaluation must not overwrite the earlier receipt"
    reviewed, task = review_report(report)
    assert reviewed["approved"] is False
    assert any(row["name"] == name and row["detail"] for row in task["failedDeliveryGateChecks"])

    def handler(payload):
        if stage(payload) == "revise_research":
            assert any(
                row["name"] == name and row["detail"] and row["passed"] is False
                for row in task_payload(payload)["failedDeliveryGateChecks"]
            )
        return ordinary(payload, corpus)

    result, receipt, _, requests = execute(corpus, handler)
    retained = assert_unpublished(result, receipt)
    assert name in retained.delivery_gate.failures
    assert receipt["runtime"]["visits"]["ReviseResearch"] == 1 and len(receipt["attempts"]) == 2
    assert sum(row["stage"] == "revise_research" for row in requests) == 1


@pytest.mark.parametrize(
    "name,field",
    [
        ("anti_pseudo_taxonomy", "backgroundAndTaxonomy"),
        ("ascend_coverage_when_requested", "engineeringRoadmap"),
    ],
)
def test_gate_feedback_name_and_detail_can_repair_the_only_targeted_revision(corpus, name, field):
    original = deepcopy(corpus.draft)
    damage_case(corpus, name)
    revisions = []

    def handler(payload):
        if stage(payload) == "revise_research":
            task = task_payload(payload)
            revisions.append(task)
            assert any(
                row["name"] == name and row["detail"] for row in task["failedDeliveryGateChecks"]
            )
            assert any(row["kind"] == "delivery_gate" for row in task["reviewIssues"])
            return reply(payload, {field: original[field]})
        return ordinary(payload, corpus)

    result, receipt, _, _ = execute(corpus, handler)
    assert receipt["status"] == "approved" and len(revisions) == 1
    assert result["synthesisStatus"] == "generated" and result["reportV2"]["deliveryGate"]["passed"]
    assert result["routeChapters"] == original["routeChapters"]
    assert len(receipt["reads"]) == 4 and len(receipt["attempts"]) == 2


def test_review_feedback_partial_revision_preserves_other_fields_and_source_cards(corpus):
    reviews, revisions = [], []
    feedback = issue("请明确请求结束后的释放检查。")

    def handler(payload):
        action, task = stage(payload), task_payload(payload)
        if action == "review_research":
            reviews.append(task["candidate"])
            return reply(
                payload,
                approval() if len(reviews) > 1 else approval(approved=False, issues=[feedback]),
            )
        if action == "revise_research":
            revisions.append(task)
            assert task["reviewIssues"] == [feedback]
            assert task["previousDraft"]["routeChapters"] == corpus.draft["routeChapters"]
            assert len(task["paper_cards"]) == len(task["pr_cards"]) == 2
            return reply(
                payload,
                {
                    "executiveSummary": {
                        "directAnswer": corpus.draft["executiveSummary"]["directAnswer"]
                        + "建议核对释放检查。"
                    }
                },
            )
        return ordinary(payload, corpus)

    result, receipt, _, requests = execute(corpus, handler)
    assert receipt["status"] == "approved" and len(revisions) == 1 and len(reviews) == 2
    assert "释放检查" in result["abstract"]
    for field in (
        "backgroundAndTaxonomy",
        "routeChapters",
        "engineeringRoadmap",
        "paperCards",
        "prCards",
        "appendices",
    ):
        assert reviews[0][field] == reviews[1][field]
    assert len(requests) == 5 and receipt["runtime"]["visits"]["PolishResearch"] == 1


def test_validation_and_gate_feedback_are_both_forwarded_without_extra_semantic_attempts(corpus):
    repaired = deepcopy(corpus.draft)
    corpus.draft["executiveSummary"]["directAnswer"] = ""
    corpus.draft["routeChapters"][0]["comparativeNarrative"] = "延迟为 99 ms [ref-paper-reuse]。"

    def handler(payload):
        if stage(payload) == "revise_research":
            task = task_payload(payload)
            assert any(
                "routeChapters[0]" in text and "99 ms" in text for text in task["validationIssues"]
            )
            assert any(
                row["name"] == "direct_answer_present" for row in task["failedDeliveryGateChecks"]
            )
            return reply(
                payload,
                {
                    "executiveSummary": {
                        "directAnswer": repaired["executiveSummary"]["directAnswer"]
                    },
                    "routeChapters": repaired["routeChapters"],
                },
            )
        return ordinary(payload, corpus)

    result, receipt, _, requests = execute(corpus, handler)
    assert receipt["status"] == "approved" and result["synthesisStatus"] == "generated"
    assert [row["stage"] for row in requests] == [
        "draft_research",
        "revise_research",
        "review_research",
    ]
    assert len(receipt["attempts"]) == 2


def test_later_review_rejection_cannot_add_a_second_revision_after_binding_repair(corpus):
    original = deepcopy(corpus.draft["routeChapters"])
    corpus.draft["routeChapters"][0]["comparativeNarrative"] = "时延为 99 ms [ref-paper-reuse]。"

    def handler(payload):
        if stage(payload) == "revise_research":
            assert task_payload(payload)["validationIssues"]
            return reply(payload, {"routeChapters": original})
        if stage(payload) == "review_research":
            return reply(payload, approval(approved=False, issues=[issue()]))
        return ordinary(payload, corpus)

    result, receipt, _, requests = execute(corpus, handler)
    assert_unpublished(result, receipt)
    assert receipt["stopReason"] == "revision_limit"
    assert [row["stage"] for row in requests] == [
        "draft_research",
        "revise_research",
        "review_research",
    ]


def bind_claim(report, location, text, index=0):
    if location == "summary":
        report.executive_summary.direct_answer = text
    elif location == "matrix":
        report.executive_summary.decision_matrix[index].key_gain = text
    elif location == "taxonomy":
        report.background_and_taxonomy.taxonomy_overview[index].core_mechanism = text
    elif location == "chapter":
        report.route_chapters[index].comparative_narrative = text
    elif location == "roadmap":
        report.engineering_roadmap.needs_porting_or_validation[index].rationale = text
    else:
        raise AssertionError(location)


@pytest.mark.parametrize("location", ["summary", "matrix", "taxonomy", "chapter", "roadmap"])
@pytest.mark.parametrize(
    "index,claim",
    [
        (0, "固定 GPU 负载下，吞吐为重分配基线的 1.8× [ref-paper-reuse]。"),
        (0, "固定 GPU 负载下，时延下降 25% [ref-paper-reuse]。"),
        (0, "固定 GPU 负载下，时延从 12 ms 降至 9 ms [ref-paper-reuse]。"),
        (0, "该配置的 padding 块浪费为 12% [ref-paper-reuse]。"),
        (
            1,
            "固定 GPU worker 和请求轨迹下，吞吐为 2400 tokens/s，基线为 1800 tokens/s [ref-paper-isolation]。",
        ),
    ],
)
def test_source_bound_percent_speedup_latency_and_throughput_are_allowed(
    corpus, location, index, claim
):
    report = report_for(corpus)
    bind_claim(report, location, claim, index)
    raw = {row["id"]: row["summary"] for row in corpus.sources}
    assert validate_v2_synthesis(report, raw) == []
    reviewed, task = review_report(report, raw)
    assert reviewed["approved"] is True and task["deterministicIssues"] == []


@pytest.mark.parametrize("location", ["summary", "matrix", "taxonomy", "chapter", "roadmap"])
@pytest.mark.parametrize(
    "claim",
    [
        "固定负载下时延为 99 ms",
        "固定负载下吞吐为 2.3× 基线",
        "吞吐提高 80%",
        "吞吐为 100 tokens/s",
        "时延下降 1.8×",
        "padding 块浪费为 30%",
    ],
)
def test_fabricated_or_wrong_metric_numbers_override_optimistic_llm(corpus, location, claim):
    report = report_for(corpus)
    bind_claim(report, location, claim + " [ref-paper-reuse]。")
    reviewed, task = review_report(report)
    assert reviewed["approved"] is False and reviewed["factualAndNumericGrounded"] is False
    assert task["deterministicIssues"] and any(
        "ungrounded measurement" in row for row in task["deterministicIssues"]
    )
    assert all(
        row.startswith(
            ("executiveSummary", "backgroundAndTaxonomy", "routeChapters", "engineeringRoadmap")
        )
        for row in task["deterministicIssues"]
    )
    assert any(row["kind"] == "deterministic_validation" for row in reviewed["issues"])


def test_grounded_measurements_publish_through_legacy_adapter_and_native_graph(corpus):
    corpus.draft["executiveSummary"]["directAnswer"] = (
        "固定 GPU 负载下，时延下降 25% [ref-paper-reuse]；作者测量不能外推到未验证的 Ascend 设备。"
    )
    corpus.draft["executiveSummary"]["decisionMatrix"][0]["keyGain"] = (
        "固定 GPU 负载下，吞吐为重分配基线的 1.8× [ref-paper-reuse]。"
    )
    corpus.draft["routeChapters"][0]["comparativeNarrative"] = (
        "固定 GPU 负载下，时延从 12 ms 降至 9 ms [ref-paper-reuse]；"
        "PR 说明工作区保留路径，尚无对应的独立性能复现。"
    )
    corpus.draft["routeChapters"][1]["comparativeNarrative"] = (
        "固定 GPU worker 与请求轨迹下，吞吐为 2400 tokens/s，"
        "基线为 1800 tokens/s [ref-paper-isolation]；开放 PR 的设备适用性仍需验证。"
    )
    result, receipt, _, _ = execute(corpus)
    assert receipt["status"] == "approved" and result["synthesisStatus"] == "generated"
    assert receipt["validationIssues"] == [] and receipt["deliveryGate"]["passed"]
    assert receipt["review"]["factualAndNumericGrounded"] is True
    assert len(receipt["attempts"]) == 1


@pytest.mark.parametrize(
    "claim",
    [
        "吞吐为 2400 tokens/s。",
        "吞吐为 2400 tokens/s [ref-paper-isolation]。",
        "paper-reuse 的吞吐为 2400 tokens/s [ref-paper-isolation]。",
        "吞吐为 1.8× 基线 [ref-paper-reuse]；另一测试的吞吐为 2400 tokens/s。",
    ],
)
def test_measurements_cannot_be_borrowed_from_another_route_or_citation(corpus, claim):
    report = report_for(corpus)
    bind_claim(report, "chapter", claim)
    reviewed, task = review_report(report)
    assert reviewed["approved"] is False
    assert any("routeChapters[0]" in text for text in task["deterministicIssues"])


def test_summary_measurement_requires_an_explicit_reference_when_multiple_sources_exist(corpus):
    report = report_for(corpus)
    report.executive_summary.direct_answer = "固定负载下吞吐为基线的 1.8×。"
    assert any("explicit [ref_id]" in text for text in validate_v2_numeric_grounding(report))
    report.executive_summary.direct_answer = "固定负载下吞吐为基线的 1.8× [ref-paper-reuse]。"
    assert validate_v2_numeric_grounding(report) == []


@pytest.mark.parametrize(
    "defect", ["fabricated_quote", "fabricated_metrics", "wrong_owner", "ambiguous_ref"]
)
def test_authoritative_archive_and_reference_identity_prevent_forged_numeric_support(
    corpus, defect
):
    report = report_for(corpus)
    ref = report.paper_cards[0].evidence_refs[0]
    claim = "吞吐为基线的 9.9× [ref-paper-reuse]。"
    if defect == "fabricated_quote":
        ref.quote_excerpt = "Synthetic forged result: throughput is 9.9× the baseline."
    elif defect == "fabricated_metrics":
        ref.metrics = ["Throughput is 9.9× the baseline."]
    elif defect == "wrong_owner":
        ref.source_id = "paper-isolation"
    else:
        report.paper_cards[1].evidence_refs[0].ref_id = ref.ref_id
    bind_claim(report, "summary", claim)
    raw = {row["id"]: row["summary"] for row in corpus.sources}
    reviewed, task = review_report(report, raw)
    assert reviewed["approved"] is False and task["deterministicIssues"]
    assert any(
        "ungrounded" in text or "binding conflicts" in text or "ambiguous" in text
        for text in task["deterministicIssues"]
    )


@pytest.mark.parametrize(
    "source,claim",
    [
        (
            "The kernel quantizes the KV cache from FP16 to FP8.",
            "The kernel dequantizes the KV cache from FP8 to FP16.",
        ),
        (
            "The cache hit path reuses the request state.",
            "The cache miss path reuses the request state.",
        ),
        ("The kernel encodes the request tensor.", "The kernel decodes the request tensor."),
        (
            "The prefill phase schedules the request tensor.",
            "The decode phase schedules the request tensor.",
        ),
    ],
)
def test_operation_direction_reversal_hard_blocks_optimistic_review(corpus, source, claim):
    corpus.sources[0]["summary"] = source
    corpus.sources[0]["evidenceSegments"][0]["text"] = source
    corpus.draft["routeChapters"][0]["comparativeNarrative"] = claim
    report = report_for(corpus)
    reviewed, task = review_report(report, {row["id"]: row["summary"] for row in corpus.sources})
    assert reviewed["approved"] is False
    assert any("operation direction conflict" in text for text in task["deterministicIssues"])
    result, receipt, _, _ = execute(corpus)
    assert_unpublished(result, receipt)
    assert any("operation direction conflict" in text for text in receipt["validationIssues"])


@pytest.mark.parametrize(
    "text,reason",
    [
        ("内部证据 B003 已验证。", "internal block alias"),
        ("| route | gain |\n| --- | --- |", "raw markdown table"),
        ("> The author reports an effect.", "raw evidence quote"),
    ],
)
def test_block_alias_broken_table_and_quote_dump_cannot_publish(corpus, text, reason):
    corpus.draft["executiveSummary"]["directAnswer"] = text
    result, receipt, _, _ = execute(corpus)
    assert_unpublished(result, receipt)
    assert any(reason in message for message in receipt["validationIssues"])


def test_evidence_excerpt_is_allowed_in_provenance_but_not_narrative(corpus):
    report = report_for(corpus)
    report.paper_cards[0].evidence_refs[0].block_id = "B003"
    assert validate_v2_synthesis(report) == []
    report.executive_summary.direct_answer = report.paper_cards[0].evidence_refs[0].quote_excerpt
    assert any("raw evidence quote dumped" in text for text in validate_v2_synthesis(report))


@pytest.mark.parametrize(
    "defect", ["dangling_chapter", "dangling_matrix", "dangling_roadmap", "missing_cards"]
)
def test_fabricated_source_ids_never_receive_publishable_review(corpus, defect):
    if defect == "dangling_chapter":
        corpus.draft["routeChapters"][0]["paperIds"] = ["invented-source"]
    elif defect == "dangling_matrix":
        corpus.draft["executiveSummary"]["decisionMatrix"][0]["sourceIds"] = ["invented-source"]
    elif defect == "dangling_roadmap":
        corpus.draft["engineeringRoadmap"]["needsPortingOrValidation"][0]["sourceIds"] = [
            "invented-source"
        ]
    else:
        corpus.sources = corpus.sources[1:]
    result, receipt, _, _ = execute(corpus)
    assert_unpublished(result, receipt)
    assert "route_chapters_coverage" in receipt["deliveryGate"]["failures"]
    assert receipt["review"]["issues"]


@pytest.mark.parametrize(
    "defect",
    [
        "unsupported_hardware",
        "unsupported_architecture",
        "cross_source_identifier",
        "fabricated_nonnumeric_quote",
    ],
)
def test_v2_unbound_hardware_architecture_and_quotes_must_not_publish(corpus, defect):
    """Keep the original hard safety contract even when an optimistic LLM misses it."""
    if defect == "unsupported_hardware":
        corpus.draft["routeChapters"][0]["comparativeNarrative"] = "该方案已验证 FPGA 适用性。"
    elif defect == "unsupported_architecture":
        corpus.sources[0]["summary"] += " The tested model is five-layer."
        corpus.sources[0]["evidenceSegments"][0]["text"] = corpus.sources[0]["summary"]
        corpus.draft["routeChapters"][0]["comparativeNarrative"] = "该方案已在三层模型上验证。"
    elif defect == "cross_source_identifier":
        corpus.sources[2]["summary"] += " FPGA support is available only for isolated workers."
        corpus.sources[2]["evidenceSegments"][0]["text"] = corpus.sources[2]["summary"]
        corpus.draft["routeChapters"][0]["comparativeNarrative"] = "工作区复用方案已支持 FPGA。"
    else:
        corpus.sources[0]["evidenceSegments"][0]["text"] = (
            "This fabricated nonnumeric passage is absent from the captured archive."
        )
    result, receipt, _, _ = execute(corpus)
    assert receipt["status"] == "needs_review", (
        f"V2 published {defect} despite unbound evidence and incorrect LLM approved=True; "
        "the deterministic source verifier must override the approval"
    )
    assert_unpublished(result, receipt)
    assert receipt["validationIssues"] or receipt["review"]["issues"]


@pytest.mark.parametrize("empty_sources", [False, True])
def test_unavailable_model_or_empty_sources_cannot_approve(corpus, empty_sources):
    result, receipt = synthesize_research(
        QUERY, COVERAGE, [] if empty_sources else corpus.sources, None, Deadline(10)
    )
    assert result == {} and receipt["attempts"] == receipt["readSourceIds"] == []
    assert receipt["status"] == ("insufficient_evidence" if empty_sources else "unavailable")
    assert receipt["runtime"]["status"] == "completed"


@pytest.mark.parametrize("failure", ["http", "transport"])
def test_transport_errors_are_bounded_and_sensitive_error_text_is_not_logged(
    corpus, failure, caplog
):
    def handler(payload):
        if failure == "transport":
            raise httpx.ConnectError("x-api-key: " + SECRET)
        return httpx.Response(503, json={"error": "Authorization: Bearer " + SECRET})

    result, receipt, trace, requests = execute(corpus, handler)
    assert result == {} and receipt["status"] == "unavailable" and len(requests) == 2
    assert len(receipt["attempts"]) == 2 and all(row["diagnostic"] for row in receipt["attempts"])
    assert SECRET not in json.dumps(receipt) + trace.to_jsonl() + caplog.text


def test_output_credentials_never_reach_receipts_trace_or_persisted_diagnostics(
    corpus, tmp_path, caplog
):
    def handler(payload):
        answer = deepcopy(corpus.draft)
        answer["executiveSummary"]["directAnswer"] = "Bearer " + SECRET
        return reply(payload, answer)

    result, receipt, trace, requests = execute(corpus, handler)
    assert result == {} and receipt["status"] == "unavailable" and len(requests) == 2
    path = tmp_path / "diagnostics.jsonl"
    trace.write_jsonl(path)
    saved = json.dumps(receipt) + path.read_text(encoding="utf-8") + caplog.text
    assert SECRET not in saved and "Bearer " not in saved
    assert corpus.sources[0]["summary"] not in trace.to_jsonl()


@pytest.mark.parametrize("stage_name", ["draft_research", "polish_research", "revise_research"])
@pytest.mark.parametrize("failure", [429, 503, 402, 400, "transport", "protocol"])
def test_opencode_writer_fallback_is_confined_to_its_stage_and_independent_review(
    corpus, monkeypatch, stage_name, failure
):
    writer_model, fallback_model = "glm-5.3", "glm-5.3-flash"
    writer_path = "/openai/v1/chat/completions"
    if failure == "protocol":
        # Keep malformed Anthropic messages and cross-protocol recovery covered explicitly.
        writer_model, fallback_model = "qwen4-max", "glm-5.3"
        writer_path = "/anthropic/v1/messages"
        monkeypatch.setenv("RESEARCH_WRITER_MODEL", writer_model)
        monkeypatch.setenv("RESEARCH_WRITER_FALLBACK_MODEL", fallback_model)
    reviews = []

    def handler(payload):
        action = stage(payload)
        if action == stage_name and payload["model"] == writer_model:
            if failure == "transport":
                raise httpx.ReadError("Synthetic transport failure")
            if failure == "protocol":
                return httpx.Response(200, json={"content": "invalid message blocks"})
            return httpx.Response(
                failure, headers={"Retry-After": "0"}, json={"error": "Synthetic failure"}
            )
        if action == "review_research":
            reviews.append(payload)
            return reply(
                payload,
                approval(approved=False, issues=[issue()])
                if stage_name == "revise_research" and len(reviews) == 1
                else approval(),
            )
        return ordinary(payload, corpus)

    config = ModelConfig.for_research_tier("reader", "opencode-go")
    result, receipt, trace, requests = execute(corpus, handler, config=config)
    assert receipt["status"] == "approved" and result["synthesisStatus"] == "generated"
    selected = [row for row in requests if row["stage"] == stage_name]
    assert [row["body"]["model"] for row in selected] == [writer_model, fallback_model]
    assert selected[0]["task"] == selected[1]["task"]
    assert selected[0]["url"].endswith(writer_path)
    assert selected[1]["url"].endswith("/openai/v1/chat/completions")
    assert len({row["session"] for row in requests}) == 1 and requests[0]["session"]
    assert all(row["model"] == "glm-5.3-flash" and row["temperature"] == 0 for row in reviews)
    assert receipt["reviewModel"] == "glm-5.3-flash"
    fallback = [row for row in trace.records if row.get("fallback_used")]
    assert len(fallback) == 1 and fallback[0]["role"] == "research"
    assert fallback[0]["model"] == fallback_model and fallback[0]["fallback_from"] == writer_model
    expected = {
        429: "http_429",
        503: "http_503",
        402: "quota_exhausted",
        400: "protocol_error",
        "transport": "transport_error",
        "protocol": "protocol_error",
    }[failure]
    assert fallback[0]["fallback_reason"] == expected
    assert all(not row["fallback_used"] for row in trace.records if row["role"] == "review")
    assert "modelRateLimits" not in receipt
    # Fallback is per request; later writer stages still start on the primary.
    assert all(
        row["body"]["model"] == writer_model
        for row in requests
        if row["stage"] not in {stage_name, "review_research"}
    )


@pytest.mark.parametrize("failure", ["credential", "json", "schema", "truncated", "budget"])
def test_writer_fallback_never_bypasses_safety_schema_or_budget_failure(corpus, failure):
    def handler(payload):
        if failure == "credential":
            return reply(payload, {"secret": SECRET})
        if failure == "json":
            return reply(payload, raw="not JSON")
        if failure == "schema":
            return reply(payload, {})
        return reply(
            payload,
            corpus.draft,
            truncated=failure == "truncated",
            tokens=200001 if failure == "budget" else 75,
        )

    result, receipt, trace, requests = execute(
        corpus, handler, config=ModelConfig.for_research_tier("reader", "opencode-go")
    )
    assert result == {} and receipt["status"] == "unavailable"
    assert receipt["deliveryGate"]["passed"] is False
    assert receipt["deliveryGate"]["failures"] == ["missing_v2_report"]
    if failure == "truncated":
        assert [row["body"]["model"] for row in requests] == [
            "glm-5.3",
            "glm-5.3-flash",
            "glm-5.3-flash",
        ]
        assert all(row["url"].endswith("/openai/v1/chat/completions") for row in requests)
        assert requests[0]["task"] == requests[1]["task"]
        assert "outputBudgetHint" not in requests[0]["task"]
        assert requests[2]["task"]["outputBudgetHint"]
        assert [row["action"] for row in receipt["attempts"]] == [
            "draft_research",
            "revise_research",
        ]
        revision = receipt["attempts"][-1]
        assert revision["compactMode"] is True and revision["fallbackUsed"] is True
        assert revision["fallbackFrom"] == "glm-5.3"
        assert revision["fallbackReason"] == "output_truncated"
        fallback = [row for row in trace.records if row["fallback_used"]]
        assert len(fallback) == 1 and fallback[0]["fallback_reason"] == "output_truncated"
    else:
        assert len(requests) == 2
        assert all(row["body"]["model"] == "glm-5.3" for row in requests)
        assert all(not row["fallback_used"] for row in trace.records)
    assert SECRET not in json.dumps(receipt) + trace.to_jsonl()


@pytest.mark.parametrize("status", [429, 503])
def test_review_transport_failure_does_not_switch_to_writer_or_publish(corpus, status):
    def handler(payload):
        return (
            httpx.Response(status, headers={"Retry-After": "40"})
            if stage(payload) == "review_research"
            else ordinary(payload, corpus)
        )

    result, receipt, trace, requests = execute(
        corpus, handler, config=ModelConfig.for_research_tier("reader", "opencode-go")
    )
    assert_unpublished(result, receipt)
    assert all(
        row["body"]["model"] == "glm-5.3-flash"
        for row in requests
        if row["stage"] == "review_research"
    )
    assert all(not row["fallback_used"] for row in trace.records if row["role"] == "review")


def test_borrowed_writer_and_review_clients_keep_configuration_transport_and_trace_separate():
    names = []

    class TrackedTransport(httpx.MockTransport):
        closed = False

        def close(self):
            self.closed = True
            super().close()

    def handler(request):
        payload = json.loads(request.content)
        names.append(payload["model"])
        return reply(payload, {})

    routing = ResearchModelRouting.from_env("opencode-go")
    assert (
        routing.fast.model,
        routing.reader.model,
        routing.writer.model,
        routing.review.model,
    ) == ("glm-5.3-flash", "glm-5.3", "glm-5.3", "glm-5.3-flash")
    transport = TrackedTransport(handler)
    with LLMClient(routing.reader, api_key=SECRET, transport=transport) as model:
        writer, reviewer = model.for_tier(routing.writer), model.for_tier(routing.review)
        assert writer.trace is reviewer.trace is model.trace
        assert (
            writer.config.fallback_model == "glm-5.3-flash"
            and reviewer.config.fallback_model is None
        )
        with writer:
            writer.complete("research", [{"role": "user", "content": "{}"}], Budget("writer"))
        with reviewer:
            reviewer.complete("review", [{"role": "user", "content": "{}"}], Budget("review"))
        assert not transport.closed and model.config == routing.reader
        model.complete("research", [{"role": "user", "content": "{}"}], Budget("reader"))
        assert [row["role"] for row in model.trace.records] == ["research", "review", "research"]
    assert names == ["glm-5.3", "glm-5.3-flash", "glm-5.3"] and transport.closed


def test_go_plan_billing_guard_is_not_a_writer_fallback_reason():
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        response = reply(payload, {})
        data = response.json()
        data["usage"]["opencode"] = {"billing_source": "balance"}
        return httpx.Response(200, json=data)

    with LLMClient(
        ModelConfig.for_research_tier("writer", "opencode-go"),
        api_key=SECRET,
        transport=httpx.MockTransport(handler),
    ) as model:
        with pytest.raises(HarnessError, match="not billed to a Go plan"):
            model.complete("research", [{"role": "user", "content": "{}"}], Budget("writer"))
        assert len(requests) == 1 and model.trace.records[0]["fallback_used"] is False


@pytest.mark.parametrize("camel_case", [False, True])
def test_adapter_accepts_v2_cards_and_legacy_sources_without_mutating_evidence(corpus, camel_case):
    original = deepcopy(corpus.sources)
    legacy = adapt_reader_inputs(QUERY, corpus.sources)
    cards = {
        name: [row.model_dump(by_alias=camel_case) for row in legacy[name]]
        for name in ("paper_cards", "pr_cards")
    }
    adapted = adapt_reader_inputs(QUERY, [], **cards)
    assert [row.paper_id for row in adapted["paper_cards"]] == ["paper-reuse", "paper-isolation"]
    assert [row.pr_id for row in adapted["pr_cards"]] == [PR_ID, "pr-vllm-702"]
    assert all(row.read_depth == "fulltext" for row in adapted["paper_cards"])
    assert all(
        row.vllm_status == "open_pr" and row.ascend_applicability == "unverified"
        for row in adapted["pr_cards"]
    )
    assert adapted["pr_cards"][0].number == 701
    assert adapted["pr_cards"][0].evidence_refs[0].quote_excerpt == BODY
    assert corpus.sources == original


@pytest.mark.parametrize(
    "status,access,expected",
    [
        ("approved", "full_text_read", "fulltext"),
        ("pending", "full_text_read", "abstract_only"),
        ("approved", "abstract_only", "abstract_only"),
        ("approved", "unknown", "abstract_only"),
    ],
)
def test_legacy_unknown_access_never_becomes_verified_fulltext(corpus, status, access, expected):
    source = deepcopy(corpus.sources[0])
    source["readingCard"].update(status=status, accessLevel=access)
    adapted = adapt_reader_inputs(QUERY, [source])
    assert adapted["paper_cards"][0].read_depth == expected
    assert adapted["retrieval_coverage_summary"].fulltext_read_count == (expected == "fulltext")


def test_unread_entries_and_retrieval_counts_cannot_inflate_read_evidence(corpus):
    source = {"id": "unread-paper", "title": "Unread paper", "publishedAt": "2025-01-01"}
    adapted = adapt_reader_inputs(
        QUERY,
        [source],
        unread_paper_index=[source, source],
        retrieval_coverage_summary={
            "fulltextReadCount": 999,
            "notes": ["仅检索记录"],
            "legacyUnsupportedField": 1,
        },
    )
    assert adapted["paper_cards"] == [] and len(adapted["unread_paper_index"]) == 1
    assert compute_evidence_scope([], [], adapted["unread_paper_index"]) == "no-evidence"
    report = assemble_report_v2(QUERY, corpus.draft, **adapted)
    assert report.appendices.retrieval_coverage_summary.fulltext_read_count == 0
    assert "fulltext_paper_depth" in report.delivery_gate.failures
    result, receipt, _, requests = execute(corpus, sources=[source])
    assert result == {} and receipt["status"] == "insufficient_evidence" and requests == []
    assert receipt["reads"] == receipt["readSourceIds"] == []


def test_legacy_pr_shell_is_not_promoted_by_optimistic_review(corpus):
    source = corpus.sources[1]
    for field in ("problem", "optimization", "effects_and_limits"):
        source.pop(field)
    adapted = adapt_reader_inputs(QUERY, corpus.sources)
    assert adapted["pr_cards"][0].is_placeholder is True
    result, receipt, _, _ = execute(corpus)
    assert_unpublished(result, receipt)
    assert "shell_pr_ratio_within_limit" in receipt["deliveryGate"]["failures"]


@pytest.mark.parametrize(
    "source",
    [
        {"id": "pr-missing-number", "summary": BODY},
        {"id": "pr-vllm-701", "number": True},
        {"title": "No identity", "summary": BODY},
    ],
)
def test_adapter_rejects_missing_or_malformed_source_identity(source):
    with pytest.raises((ValueError, ValidationError)):
        adapt_reader_inputs(QUERY, [source])


def test_ascend_query_requirement_is_added_without_mutating_supplied_plan(corpus):
    plan = QueryPlan(academic_recent_queries=["workspace reuse"], requires_ascend_analysis=False)
    adapted = adapt_reader_inputs(QUERY, corpus.sources, query_plan=plan)
    assert adapted["query_plan"].requires_ascend_analysis is True
    assert plan.requires_ascend_analysis is False


def test_editorial_patch_is_partial_and_arrays_replace_atomically_without_changing_source(corpus):
    original = V2SynthesisDraft.model_validate(corpus.draft)
    before = original.model_dump()
    patch = V2EditorialPolish.model_validate(
        {"executiveSummary": {"keyTakeaways": ["统一后的判断。"], "directAnswer": None}}
    )
    merged = merge_editorial_patch(original, patch)
    assert merged.executive_summary.key_takeaways == ["统一后的判断。"]
    assert merged.executive_summary.direct_answer == original.executive_summary.direct_answer
    assert merged.route_chapters == original.route_chapters and original.model_dump() == before
    with pytest.raises(ValidationError):
        V2EditorialPolish.model_validate({"prCards": []})


def legacy_candidate():
    """Only the retained EvidenceReader API consumes this compatibility shape."""
    return {
        "abstract": "请求内复用工作区可减少重复分配，收益仍需验证。",
        "researchQuestions": ["固定输入比较复用与重新分配，并核对释放时机。"],
        "sections": [
            {
                "title": title,
                "paragraphs": ["按请求寿命保留工作区，需核对容量和隔离。"],
                "sourceIds": [PR_ID],
            }
            for title in ("机制", "边界")
        ],
        "taxonomy": [
            {
                "problem": "重复分配。",
                "approach": "请求内复用。",
                "tradeoff": "需核对释放。",
                "sourceIds": [PR_ID],
            }
        ],
        "evidenceUses": [{"sourceId": PR_ID, "quote": QUOTE}],
    }


def legacy_source(**changes):
    return {
        "id": PR_ID,
        "title": "Workspace reuse",
        "summary": BODY,
        "evidenceLevel": "pr_description",
        **changes,
    }


@pytest.mark.parametrize(
    "defect",
    [
        "unread",
        "fabricated_quote",
        "unknown_quote_source",
        "unknown_statement_source",
        "bad_span",
        "other_source_span",
        "duplicate_binding",
    ],
)
def test_legacy_evidence_api_still_rejects_unread_fabricated_or_cross_bound_evidence(defect):
    other = legacy_source(id="other-source")
    reader = EvidenceReader([legacy_source(), other])
    if defect != "unread":
        reader.read_sources([PR_ID, other["id"]])
    candidate = legacy_candidate()
    if defect == "fabricated_quote":
        candidate["evidenceUses"][0]["quote"] = "Workspace reuse eliminates all memory overhead."
    elif defect == "unknown_quote_source":
        candidate["evidenceUses"][0]["sourceId"] = "invented-source"
    elif defect == "unknown_statement_source":
        candidate["sections"][0]["sourceIds"] = ["invented-source"]
    elif defect in {"bad_span", "other_source_span"}:
        candidate["evidenceUses"][0]["spanId"] = (
            "invented-span" if defect == "bad_span" else "other-source:span-1"
        )
    elif defect == "duplicate_binding":
        candidate["evidenceUses"] *= 2
    with pytest.raises(CitationError):
        reader.validate(candidate)


def test_legacy_evidence_spans_resolve_exact_text_and_allow_distinct_same_source_spans():
    source = legacy_source(summary=BODY * 5)
    reader = EvidenceReader([source])
    spans = reader.read_sources([PR_ID])[0]["evidenceSpans"]
    candidate = legacy_candidate()
    candidate["evidenceUses"] = [{"sourceId": PR_ID, "spanId": span["id"]} for span in spans[:2]]
    reader.validate(candidate)
    captured = evidence_text(source)
    assert [row["quote"] for row in candidate["evidenceUses"]] == [
        captured[:400],
        captured[400:800],
    ]
    candidate["evidenceUses"].append(deepcopy(candidate["evidenceUses"][0]))
    with pytest.raises(CitationError):
        reader.validate(candidate)


def test_legacy_unknown_source_batch_is_atomic_and_does_not_fabricate_read_receipts():
    reader = EvidenceReader([legacy_source()])
    rejected = reader.read_sources([PR_ID, "invented-source"])
    assert rejected["unknownSourceIds"] == ["invented-source"] and reader.reads == []
    assert reader.read_ids == set()
    reader.read_sources([PR_ID])
    assert [row["sourceId"] for row in reader.reads] == [PR_ID]


@pytest.mark.parametrize(
    "name,args",
    [
        ("shell", {"sourceIds": [PR_ID]}),
        ("read_sources", {"sourceIds": [PR_ID], "path": "private.txt"}),
        ("read_sources", {"sourceIds": [PR_ID] * 7}),
    ],
)
def test_legacy_tool_argument_guards_remain_available_without_running_a_tool_loop(name, args):
    reader = EvidenceReader([legacy_source()])
    with pytest.raises(ToolError):
        reader.tools.validate(name, args)
    assert reader.reads == [] and reader.read_ids == set()


def test_legacy_read_limits_are_local_and_do_not_starve_a_new_reader():
    sources = [legacy_source(id=f"source-{index}") for index in range(13)]
    reader = EvidenceReader(sources)
    reader.read_sources([row["id"] for row in sources[:6]])
    reader.read_sources([row["id"] for row in sources[6:12]])
    rejected = reader.read_sources([sources[12]["id"]])
    assert "error" in rejected and len(reader.reads) == len(reader.read_ids) == 12
    fresh = EvidenceReader(sources)
    fresh.read_sources([sources[12]["id"]])
    assert fresh.read_ids == {sources[12]["id"]}


@pytest.mark.parametrize(
    "field,text",
    [
        ("abstract", "该方案已支持 FPGA。"),
        ("sections", "该方案使用 NEON 内核。"),
        ("researchQuestions", "建议固定三层模型比较缓冲复用。"),
    ],
)
def test_legacy_identifier_and_architecture_guards_are_preserved(field, text):
    reader = EvidenceReader([legacy_source(summary=BODY + " The tested model is five-layer.")])
    reader.read_sources([PR_ID])
    candidate = legacy_candidate()
    if field == "sections":
        candidate[field][0]["paragraphs"] = [text]
    elif field == "researchQuestions":
        candidate[field] = [text]
    else:
        candidate[field] = text
    with pytest.raises(CitationError):
        reader.validate(candidate)


def test_legacy_technical_identifier_must_belong_to_the_particular_cited_source():
    reader = EvidenceReader(
        [
            legacy_source(),
            legacy_source(id="other-source", summary=BODY + " FPGA support is available."),
        ]
    )
    reader.read_sources([PR_ID, "other-source"])
    candidate = legacy_candidate()
    candidate["sections"][0]["paragraphs"] = ["该 PR 支持 FPGA 缓冲复用。"]
    with pytest.raises(CitationError, match="FPGA"):
        reader.validate(candidate)


def test_legacy_source_bound_capacity_percentage_and_generic_metrics_are_allowed():
    reader = EvidenceReader([legacy_source(summary=BODY + " Padding consumes 12% of each block.")])
    reader.read_sources([PR_ID])
    candidate = legacy_candidate()
    candidate["sections"][0]["paragraphs"].append(
        "padding 块浪费为 12%，建议记录 CPU 分配次数、GPU 峰值显存与 TTFT。"
    )
    reader.validate(candidate)


def test_legacy_archived_segments_cannot_escape_the_captured_source():
    reader = EvidenceReader(
        [
            legacy_source(
                evidenceSegments=[
                    {"id": "forged-ref", "text": "A fabricated excerpt not present in the source."}
                ]
            )
        ]
    )
    with pytest.raises(CitationError, match="escaped"):
        reader.read_sources([PR_ID])


def test_offline_guards_reject_real_credentials_and_real_transports():
    with pytest.raises(AssertionError, match="Research tests prohibit"):
        os.getenv("OPENCODE_GO_API_KEY")
    with pytest.raises(AssertionError, match="Research tests prohibit"):
        harness.personal_api_key(CONFIG)
    with pytest.raises(AssertionError, match="Research tests prohibit"):
        httpx.HTTPTransport.handle_request(None, httpx.Request("GET", "https://example.test"))
