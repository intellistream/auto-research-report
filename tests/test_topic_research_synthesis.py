"""Offline illustrative public technical topics; no private queries or live claims."""

import html
import json
from copy import deepcopy
from datetime import datetime, timezone

import httpx
import pytest
from pydantic import ValidationError

from sage_vllm_daily.agents.harness import HarnessError, LLMClient, RoleConfig
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import (
    evidence_reading,
    query,
    query_plan,
    report_title,
    research_synthesis,
    verification,
)
from sage_vllm_daily.topics.evidence_reading import read_evidence, validate_excerpt_bindings
from sage_vllm_daily.topics.model_budget import CountedModel, ModelAttemptLimit
from sage_vllm_daily.topics.quality import apply_research_quality
from sage_vllm_daily.topics.reports import digest
from sage_vllm_daily.topics.research_synthesis import validate_research_bindings
from sage_vllm_daily.topics.verification import CitationError, Deadline

NOW = datetime(2026, 11, 22, 1, tzinfo=timezone.utc)
PAPER_ID = "arxiv-2611.00001"
PR_ID = "pr-vllm-701"
SUMMARY = "Prefill processes prompt tokens. Decode reuses KV cache for generation. No paired performance measurements are provided."
PUBLIC_QUERY = "Prefill Decode KV cache"


@pytest.fixture(autouse=True)
def offline_pacing(monkeypatch):
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0)


def unpack(request):
    payload = json.loads(request.content)
    text = payload["messages"][1]["content"]
    for _ in range(4):
        text = html.unescape(text)
    return payload, json.JSONDecoder().raw_decode(text[text.index("{") :])[0]


def response(output):
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": json.dumps(output)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 100, "total_tokens": 200},
        },
    )


def frozen_sources(request, *, no_papers=False, many_prs=False):
    if request.url.host == "arxiv.org":
        return httpx.Response(404, text="Frozen fixture has no full text.")
    if request.url.host == "export.arxiv.org":
        background = "199101010000" in request.url.params["search_query"]
        identity = "1706.00001" if background else "2611.00001"
        date = "2017-06-01T00:00:00Z" if background else "2026-11-21T17:00:00Z"
        entry = (
            ""
            if no_papers
            else f"""<entry><id>https://arxiv.org/abs/{identity}v1</id>
        <title>Prefill Decode KV cache mechanisms</title><summary>{SUMMARY}</summary>
        <published>{date}</published><updated>{date}</updated><author><name>Public fixture</name></author>
        <category term="cs.DC"/></entry>"""
        )
        return httpx.Response(
            200,
            text=f"""<feed xmlns="http://www.w3.org/2005/Atom"
        xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
        <opensearch:totalResults>{0 if no_papers else 1}</opensearch:totalResults>
        <opensearch:startIndex>0</opensearch:startIndex><opensearch:itemsPerPage>24</opensearch:itemsPerPage>
        {entry}</feed>""",
        )
    assert request.url.host == "api.github.com"
    rows = [
        {
            "number": number,
            "repository_url": "https://api.github.com/repos/vllm-project/vllm",
            "title": "Prefill Decode KV cache handoff",
            "state": "open",
            "body": "Prefill writes KV cache state and decode reuses it. The patch adapts buffer handoff. No paired benchmark is supplied.",
            "created_at": "2026-11-21T17:00:00Z",
            "updated_at": "2026-11-21T17:00:00Z",
            "pull_request": {"html_url": f"https://github.com/vllm-project/vllm/pull/{number}"},
        }
        for number in range(701, 713 if many_prs else 702)
    ]
    return httpx.Response(
        200, json={"total_count": len(rows), "incomplete_results": False, "items": rows}
    )


def reading(source, *, relevance="direct"):
    if "spans" in source:
        field = (
            "fullText"
            if source.get("hasFullText")
            else "abstract"
            if any(span["field"] == "abstract" for span in source["spans"])
            else "summary"
        )
        return {
            "sourceId": source["id"],
            "readDepth": source["readDepth"],
            "relevance": relevance,
            "readStatus": "read",
            "excerpts": [
                {"field": field, "start": 0, "end": len(span["text"]), "text": span["text"]}
                for span in source["spans"]
                if span["field"] == field
            ][:8],
            "limitations": ["仅阅读给定范围，未复现。"],
        }
    text = source["summary"]
    return {
        "sourceId": source["id"],
        "readDepth": "metadata_excerpt" if source.get("repository") else "abstract_only",
        "relevance": relevance,
        "readStatus": "read",
        "excerpts": [{"field": "summary", "start": 0, "end": len(text), "text": text}],
        "limitations": ["仅阅读摘要或作者描述，未核查全文图表或复现实验。"],
    }


def body(plan):
    return {
        "abstract": "Prefill 处理提示词，Decode 复用 KV Cache；现有摘要不足以判定性能收益。",
        "abstractSourceIds": [PAPER_ID],
        "researchQuestions": [row["text"] for row in plan["questions"]],
        "sections": [
            {
                "title": "机制比较",
                "paragraphs": ["Prefill 处理提示词，Decode 在生成时复用缓存；PR 调整缓冲交接。"],
                "sourceIds": [PAPER_ID, PR_ID],
            },
            {
                "title": "适用与证据边界",
                "paragraphs": ["来源仅限摘要和作者描述，缺少配对基准，不能据此判定跨硬件收益。"],
                "sourceIds": [PAPER_ID],
            },
            {
                "title": "待执行验证计划",
                "paragraphs": [
                    "待执行验证计划：固定模型、请求长度和并发，对照缓冲交接开关，记录阶段时延与缓存占用；若输出不一致则否定兼容性假设。"
                ],
                "sourceIds": [PAPER_ID, PR_ID],
            },
        ],
        "taxonomy": [],
        "gaps": [],
    }


def research_review(plan, *, approved=True):
    assessment = {
        "verdict": "supported" if approved else "needs_evidence",
        "reason": "正文在摘录支持范围内回答问题。" if approved else "需收窄条件。",
        "sourceIds": [PAPER_ID, PR_ID],
        "sectionIndexes": [0],
    }
    return {
        "approved": approved,
        "questionAssessments": [
            {**assessment, "questionId": row["id"]} for row in plan["questions"]
        ],
        "requirementAssessments": [
            {**assessment, "requirementId": output, "sectionIndexes": [index]}
            for index, output in enumerate(plan["requestedOutputs"])
        ],
        "issues": []
        if approved
        else [
            {
                "kind": "scope_mismatch",
                "claim": "适用条件",
                "reason": "需收窄到摘要与作者描述。",
                "sourceIds": [PAPER_ID],
            }
        ],
    }


def model_responder(
    calls,
    *,
    verdicts=(True,),
    related_only=False,
    corrupt=None,
    title_output="Decode 复用 KV Cache",
    title_status=200,
):
    reviews = 0

    def respond(request):
        nonlocal reviews
        wire = json.loads(request.content)
        assert wire["model"] == "fixture-model"
        system = wire["messages"][0]["content"]
        if query_plan.PLAN_PROMPT in system:
            calls.append(("plan", {}))
            return response(query_plan.build_query_plan(PUBLIC_QUERY).model_dump())
        _, payload = unpack(request)
        if report_title.TITLE_PROMPT in system:
            calls.append(("title", payload))
            if title_status != 200:
                return httpx.Response(title_status, json={"error": "Frozen title failure"})
            output = {"title": title_output}
        elif evidence_reading.READING_PROMPT in system:
            calls.append(("read", payload))
            output = {
                "readings": [
                    reading(row, relevance="related" if related_only else "direct")
                    for row in payload["sources"]
                ]
            }
            if corrupt:
                output["readings"][0]["excerpts"][0]["text"] = "invented excerpt"
        elif research_synthesis.SYNTHESIS_PROMPT in system:
            calls.append(("synthesis", payload))
            output = body(payload["queryPlan"])
        elif research_synthesis.REVIEW_PROMPT in system:
            calls.append(("research_review", payload))
            output = research_review(
                payload["queryPlan"], approved=verdicts[min(reviews, len(verdicts) - 1)]
            )
            reviews += 1
        elif verification.REVIEW_PROMPT in system:
            calls.append(("pr_review", payload))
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
                        "reason": "对应作者描述。",
                        "sourceIds": [source_id],
                    }
                    for source_id in payload["requiredPRIds"]
                ],
            }
        else:
            assert query.SYNTHESIS_PROMPT in system
            calls.append(("pr_write", payload))
            output = {
                "prDecisions": [
                    {
                        "sourceId": source_id,
                        "relevance": "related" if related_only else "direct",
                        "reason": "作者描述中的缓存交接。",
                        **(
                            {}
                            if related_only
                            else {
                                "problem": "缓冲交接需要适配。",
                                "optimization": "调整缓存状态交接。",
                                "effects_and_limits": "未提供配对性能测量。",
                            }
                        ),
                    }
                    for source_id in payload["expectedPRIds"]
                ],
                "gaps": [],
            }
        return response(output)

    return respond


def replay(
    monkeypatch,
    *,
    verdicts=(True,),
    no_papers=False,
    related_only=False,
    corrupt=None,
    progress=None,
    many_prs=False,
    max_attempts=10,
    query_text=PUBLIC_QUERY,
    title_output="Decode 复用 KV Cache",
    title_status=200,
):
    calls = []
    counted = query.CountedModel
    monkeypatch.setattr(
        query, "CountedModel", lambda *args: counted(*args, max_attempts=max_attempts)
    )
    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(
            model_responder(
                calls,
                verdicts=verdicts,
                related_only=related_only,
                corrupt=corrupt,
                title_output=title_output,
                title_status=title_status,
            )
        ),
        api_key="public-fixture-key",
    ) as model:
        monkeypatch.setattr(
            query, "LLMClient", lambda *args, **kwargs: pytest.fail("Extra client created")
        )
        report = query.run_query(
            query_text,
            days=7,
            repositories=("vllm-project/vllm",),
            github_token="",
            now=NOW,
            model=model,
            progress=progress,
            transport=httpx.MockTransport(
                lambda request: frozen_sources(request, no_papers=no_papers, many_prs=many_prs)
            ),
        )
        assert len([row for row in model.trace.records if row.get("kind") == "llm"]) == len(calls)
    return report, calls


def test_frozen_a2_to_a3_replay_passes_a1_and_preserves_digest(monkeypatch):
    report, calls = replay(monkeypatch)
    assert report["quality"]["status"] == "sufficient"
    assert report["synthesisStatus"] == "generated" and report["review"]["status"] == "approved"
    assert (
        report["quality"]["bodyProduced"] is True
        and report["quality"]["evidence"]["papersRead"] == 2
    )
    assert report["researchQuestions"] == [row["text"] for row in report["queryPlan"]["questions"]]
    assert report["queryPlan"]["planningStatus"] == "fallback"
    assert {row["track"] for row in report["papers"]} == {"recent", "background"}
    assert report["prReview"]["status"] == "approved"
    assert report["paperReview"]["status"] == "complete"
    assert report["researchSynthesis"]["review"]["status"] == "approved"
    assert report["version"] == digest(
        {key: value for key, value in report.items() if key != "version"}
    )
    assert [name for name, _ in calls] == [
        "pr_write",
        "pr_review",
        "read",
        "synthesis",
        "research_review",
        "title",
    ]
    assert report["researchProcess"]["model_attempts"] == len(calls) <= 10
    assert validate_excerpt_bindings(
        report["evidenceReadings"], report["papers"], report["pullRequests"]
    )


def test_planning_batches_and_research_revision_share_ten_attempts(monkeypatch):
    report, calls = replay(
        monkeypatch,
        many_prs=True,
        verdicts=(False, True),
        query_text="Compare Prefill Decode and KV cache mechanisms",
    )
    assert report["quality"]["status"] == "sufficient"
    assert report["queryPlan"]["planningStatus"] == "generated"
    assert report["researchProcess"]["model_attempts"] == len(calls) == 10
    assert [kind for kind, _ in calls].count("pr_write") == 2
    assert [kind for kind, _ in calls].count("pr_review") == 2


@pytest.mark.parametrize("verdicts, approved", [((False, True), True), ((False, False), False)])
def test_research_rejection_has_only_one_same_evidence_revision(monkeypatch, verdicts, approved):
    report, calls = replay(monkeypatch, verdicts=verdicts)
    assert report["researchSynthesis"]["revisionUsed"] is True
    assert len(report["researchSynthesis"]["checks"]) == 2
    writes = [payload for kind, payload in calls if kind == "synthesis"]
    assert len(writes) == 2 and writes[0]["readings"] == writes[1]["readings"]
    assert len([kind for kind, _ in calls if kind == "read"]) == 1
    assert report["quality"]["status"] == ("sufficient" if approved else "limited")
    assert report["review"]["status"] == ("approved" if approved else "needs_revision")
    assert report["prReview"]["status"] == "approved"
    assert report["researchProcess"]["model_attempts"] == 8


@pytest.mark.parametrize(
    "mutation",
    ["source", "text", "field", "empty", "depth", "duplicate", "boolean"],
)
def test_exact_excerpt_binding_rejects_tampering(mutation):
    paper = {"id": PAPER_ID, "summary": SUMMARY}
    item = reading(paper)
    records = [item]
    if mutation == "source":
        item["sourceId"] = "invented"
    elif mutation == "text":
        item["excerpts"][0]["text"] = "paraphrase"
    elif mutation == "field":
        item["excerpts"][0]["field"] = "title"
    elif mutation == "empty":
        item["excerpts"] = []
    elif mutation == "depth":
        item["readDepth"] = "metadata_excerpt"
    elif mutation == "duplicate":
        records.append(deepcopy(item))
    else:
        item["excerpts"][0]["start"] = False
    with pytest.raises((CitationError, ValidationError)):
        validate_excerpt_bindings(records, [paper])


@pytest.mark.parametrize(
    "mutation", ["abstract_source", "empty_source", "unread_source", "number", "performance"]
)
def test_synthesis_hard_rejects_unbound_sources_and_claims(mutation):
    paper = {"id": PAPER_ID, "summary": SUMMARY}
    pr = {
        "id": PR_ID,
        "summary": "Prefill decode buffer handoff.",
        "repository": "vllm-project/vllm",
    }
    plan = query_plan.build_query_plan(PUBLIC_QUERY).model_dump()
    candidate = body(plan)
    readings = [reading(paper), reading(pr)]
    if mutation == "abstract_source":
        candidate["abstractSourceIds"] = ["fake-source"]
    elif mutation == "empty_source":
        candidate["sections"][0]["sourceIds"] = []
    elif mutation == "unread_source":
        readings[0].update(readStatus="skipped", excerpts=[])
    elif mutation == "number":
        candidate["sections"][0]["paragraphs"] = ["作者报告吞吐提升 42%。"]
    else:
        candidate["sections"][0]["paragraphs"] = ["吞吐显著提高。"]
    with pytest.raises((CitationError, ValidationError)):
        validate_research_bindings(candidate, readings, [paper], [pr])


def test_numeric_support_comes_from_read_text_and_unicode_slices_are_exact():
    paper = {"id": PAPER_ID, "summary": "摘要🙂\nLatency is 10 ms in the stated workload."}
    pr = {"id": PR_ID, "summary": "Buffer handoff.", "repository": "vllm-project/vllm"}
    item = reading(paper)
    excerpt = item["excerpts"][0]
    excerpt.update(start=4, text=paper["summary"][4:])
    assert validate_excerpt_bindings([item], [paper])
    candidate = body(query_plan.build_query_plan(PUBLIC_QUERY).model_dump())
    candidate["sections"][0]["paragraphs"] = ["作者报告特定负载时延为 10 ms，其他条件未知。"]
    assert validate_research_bindings(candidate, [item, reading(pr)], [paper], [pr])
    excerpt.update(start=0, end=2, text=paper["summary"][:2])
    with pytest.raises(CitationError, match="numeric"):
        validate_research_bindings(candidate, [item, reading(pr)], [paper], [pr])


@pytest.mark.parametrize(
    "corruption", ["question", "requirement", "source", "section", "contradiction"]
)
def test_independent_review_isolates_unbound_or_contradictory_receipts(corruption):
    plan = query_plan.build_query_plan(PUBLIC_QUERY).model_dump()
    paper = {"id": PAPER_ID, "summary": SUMMARY}
    pr = {"id": PR_ID, "summary": "Buffer handoff.", "repository": "vllm-project/vllm"}
    candidate = body(plan)
    receipt = research_review(plan)
    if corruption == "question":
        receipt["questionAssessments"].pop()
    elif corruption == "requirement":
        receipt["requirementAssessments"].append(deepcopy(receipt["requirementAssessments"][0]))
    elif corruption == "source":
        receipt["questionAssessments"][0]["sourceIds"] = ["invented-source"]
    elif corruption == "section":
        receipt["questionAssessments"][0]["sectionIndexes"] = [999]
    else:
        receipt["questionAssessments"][0]["verdict"] = "unsupported"
    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(lambda request: response(receipt)),
        api_key="public-fixture-key",
    ) as client:
        result = research_synthesis.review_research(
            plan, candidate, [reading(paper), reading(pr)], [paper], [pr], client, Deadline()
        )
    assert not result["approved"] and result["status"] == "needs_revision"
    assert result["bindingErrors"]
    assert len(result["questionAssessments"]) == len(plan["questions"])
    assert len(result["requirementAssessments"]) == len(plan["requestedOutputs"])


def test_moe_offloading_acl_graph_replay_preserves_unknown_compatibility():
    plan = query_plan.build_query_plan("MoE offloading ACL Graph").model_dump()
    paper = {
        "id": PAPER_ID,
        "summary": "Expert offloading changes residency. Static graph replay requires stable captured buffer addresses. The abstract does not establish ACL Graph compatibility.",
    }
    pr = {
        "id": PR_ID,
        "repository": "vllm-project/vllm-ascend",
        "summary": "ACL Graph is background context; compatibility with expert offloading was not tested.",
    }
    candidate = body(plan)
    candidate.update(abstract="专家卸载改变驻留；当前材料尚未建立 ACL Graph 兼容性。")
    candidate["sections"][0]["paragraphs"] = [
        "卸载涉及驻留变化，图回放依赖捕获地址稳定；现有摘要没有证明具体平台的兼容性。"
    ]
    candidate["sections"][1]["paragraphs"] = [
        "只有摘要与背景 PR，缺少专家卸载与 ACL Graph 的直接配对实验。"
    ]
    candidate["sections"][2]["paragraphs"] = [
        "待执行验证计划：固定模型与硬件，对照图回放和卸载开关，记录地址、输出一致性与阶段时延；地址变化导致输出不一致时否定兼容性假设。"
    ]
    calls = []

    def respond(request):
        wire, payload = unpack(request)
        system = wire["messages"][0]["content"]
        calls.append(system)
        if evidence_reading.READING_PROMPT in system:
            return response(
                {
                    "readings": [
                        reading(
                            source, relevance="related" if source.get("repository") else "direct"
                        )
                        for source in payload["sources"]
                    ]
                }
            )
        if research_synthesis.SYNTHESIS_PROMPT in system:
            return response(candidate)
        return response(research_review(plan))

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(respond),
        api_key="public-fixture-key",
    ) as client:
        records = read_evidence([paper], [pr], plan, client, Deadline())
        written = research_synthesis.synthesize_research(
            plan, records, [paper], [pr], {}, client, Deadline()
        )
        receipt = research_synthesis.review_research(
            plan, written, records, [paper], [pr], client, Deadline()
        )
    report = {
        **written,
        "queryPlan": plan,
        "papers": [paper],
        "pullRequests": [pr],
        "evidenceReadings": records,
        "references": [{"id": PAPER_ID}, {"id": PR_ID}],
        "review": receipt,
        "researchSynthesis": {"status": "generated", "review": receipt},
    }
    apply_research_quality(report)
    assert report["quality"]["status"] == "sufficient" and len(calls) == 3
    assert "尚未建立" in report["abstract"]
    assert report["quality"]["evidence"]["papersRead"] == 1


def test_reused_client_receipts_only_include_current_query_calls():
    calls = []
    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(model_responder(calls)),
        api_key="public-fixture-key",
    ) as client:
        reports = [
            query.run_query(
                PUBLIC_QUERY,
                model=client,
                github_token="",
                now=NOW,
                repositories=("vllm-project/vllm",),
                transport=httpx.MockTransport(frozen_sources),
            )
            for _ in range(2)
        ]
    assert len(calls) == 12
    assert all(
        report["researchProcess"]["model_attempts"]
        == len(report["researchProcess"]["modelCalls"])
        == 6
        for report in reports
    )


def test_invalid_reading_is_isolated_and_cannot_be_cited_by_research(monkeypatch):
    report, calls = replay(monkeypatch, corrupt=True)
    assert report["quality"]["evidence"]["papersRead"] == 1
    assert report["evidenceReadings"][0]["reasonCode"] == "quote_not_found_in_source"
    assert all(row["readStatus"] == "read" for row in report["evidenceReadings"][1:])
    assert report["review"]["status"] != "approved"
    assert any(kind == "synthesis" for kind, _ in calls)
    assert any(kind == "research_review" for kind, _ in calls)
    assert report["quality"]["bodyProduced"] and report["needsReview"]
    assert all(row["sourceId"] == PAPER_ID for row in report["needsReview"])
    assert all(PAPER_ID not in row["sourceIds"] for row in report["sections"])
    assert len(report["papers"]) == 2 and report["pullRequests"]


def test_related_pr_without_papers_keeps_body_with_limited_quality(monkeypatch):
    report, _ = replay(monkeypatch, no_papers=True, related_only=True)
    assert report["quality"]["status"] == "limited"
    assert (
        report["synthesisStatus"] == "generated" and report["review"]["status"] == "needs_revision"
    )
    assert report["papers"] == [] and len(report["pullRequests"]) == 1
    assert report["quality"]["bodyProduced"] is True
    assert {"no_papers", "related_only_pr", "local_claims_need_review"} <= set(
        report["quality"]["reasonCodes"]
    )


@pytest.mark.parametrize("limit", [2, 4, 6])
def test_budget_exhaustion_retains_material_and_never_fake_approves(monkeypatch, limit):
    report, calls = replay(monkeypatch, max_attempts=limit, verdicts=(False, True))
    assert len(calls) <= limit
    assert report["researchProcess"]["model_attempts"] == len(calls)
    if limit in {2, 4}:
        assert report["researchProcess"]["stopReason"] == "synthesis_unavailable"
        assert report["synthesisBoundary"] == "synthesis_unavailable"
        assert report["synthesisStatus"] == "unavailable" and report["sections"]
        assert report["evidenceReadings"]
        assert all(
            row["readStatus"] == "skipped"
            and row["reasonCode"] == "evidence_reading_downstream_reserved"
            for row in report["evidenceReadings"]
        )
        assert not any(stage in {"read", "synthesis", "research_review"} for stage, _ in calls)
    else:
        assert report["researchProcess"]["stopReason"] == "model_call_limit"
    assert report["quality"]["status"] != "sufficient"
    assert report["papers"] and report["pullRequests"]
    assert report["review"]["status"] != "approved"


def test_guard_counts_failed_attempts_and_disables_hidden_rate_retry():
    calls = []

    def limited(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "0"})

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(limited),
        api_key="public-fixture-key",
    ) as client:
        counted = CountedModel(client, Deadline())
        for _ in range(10):
            with pytest.raises(HarnessError):
                counted.complete("research", [], Deadline().budget("fixture", 20, 1000))
        with pytest.raises(ModelAttemptLimit):
            counted.complete("research", [], Deadline().budget("fixture", 20, 1000))
        assert len(calls) == len(counted.attempts) == 10


def test_role_override_cannot_switch_approved_model():
    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        roles={"review": RoleConfig(model="unapproved-pro")},
        transport=httpx.MockTransport(lambda request: pytest.fail("Model switched")),
        api_key="public-fixture-key",
    ) as client:
        counted = CountedModel(client, Deadline())
        with pytest.raises(HarnessError, match="configured model"):
            counted.complete("review", [], Deadline().budget("fixture", 20, 1000))
        assert counted.attempts == []


def test_one_step_token_budget_does_not_lock_later_independent_stages(monkeypatch):
    calls = []
    respond = model_responder(calls)

    def over_budget(request):
        result = respond(request)
        output = json.loads(result.content)
        output["usage"]["total_tokens"] = 100000
        return httpx.Response(200, json=output)

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(over_budget),
        api_key="public-fixture-key",
    ) as client:
        report = query.run_query(
            PUBLIC_QUERY,
            model=client,
            github_token="",
            now=NOW,
            repositories=("vllm-project/vllm",),
            transport=httpx.MockTransport(frozen_sources),
        )
    assert report["researchProcess"]["model_attempts"] == len(calls)
    assert [kind for kind, _ in calls][:3] == ["pr_write", "pr_review", "read"]
    assert "synthesis" in [kind for kind, _ in calls]
    assert all(row["status"] == "complete" for row in report["researchProcess"]["modelAttempts"])
    assert report["abstract"] and report["sections"]
    assert report["papers"] and report["pullRequests"]


@pytest.mark.parametrize(
    "stage",
    ["reading_evidence", "synthesizing_research", "reviewing_research", "revising_research"],
)
def test_cancellation_stops_before_the_next_call(monkeypatch, stage):
    class ExecutionCancelled(RuntimeError):
        pass

    def cancel(current):
        if current == stage:
            raise ExecutionCancelled("cancelled")

    with pytest.raises(ExecutionCancelled):
        replay(monkeypatch, progress=cancel, verdicts=(False, True))


def test_reading_selection_is_representative_and_bounded_in_small_batches():
    papers = [
        {
            "id": f"paper-{index}",
            "title": "Prefill decode",
            "summary": SUMMARY,
            "track": "recent" if index < 8 else "background",
        }
        for index in range(12)
    ]
    prs = [
        {
            "id": f"pr-{index}",
            "title": "KV cache",
            "summary": "Buffer handoff.",
            "repository": "vllm-project/vllm",
        }
        for index in range(12)
    ]
    calls = []

    def respond(request):
        _, payload = unpack(request)
        calls.append(payload)
        return response({"readings": [reading(row) for row in payload["sources"]]})

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(respond),
        api_key="public-fixture-key",
    ) as client:
        records = read_evidence(
            papers, prs, query_plan.build_query_plan(PUBLIC_QUERY).model_dump(), client, Deadline()
        )
    assert len(records) == 12 and len(calls) == 8
    assert all(len(call["sources"]) <= 3 for call in calls)
    assert len({source["id"] for call in calls for source in call["sources"]}) == 12
    paper_call = next(call for call in calls if not call["sources"][0].get("repository"))
    assert {row.get("track") for row in paper_call["sources"]} >= {"recent", "background"}
    assert sum(bool(row.get("repository")) for call in calls for row in call["sources"]) == 6


def test_deadline_during_reading_retains_collected_sources(monkeypatch):
    expired = False
    original_budget = CountedModel.complete

    def expire_after_read(self, role, messages, budget, **kwargs):
        nonlocal expired
        result = original_budget(self, role, messages, budget, **kwargs)
        if budget.card_id == "topic-evidence-reading":
            expired = True
            self.deadline.expires = 0
        return result

    monkeypatch.setattr(CountedModel, "complete", expire_after_read)
    report, calls = replay(monkeypatch)
    assert expired and report["researchProcess"]["stopReason"] == "deadline"
    assert report["papers"] and report["pullRequests"]
    assert [kind for kind, _ in calls][-1] == "read"
    assert report["quality"]["status"] != "sufficient"
