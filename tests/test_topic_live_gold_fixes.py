"""Offline regressions for query retrieval, evidence coverage and citation fidelity.

The retrieval fixture contains public query plans and candidate abstracts from
the saved validation artifacts. Model outputs below are synthetic, never live.
"""

import io
import json
import re
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
import test_topic_research_synthesis as fixture
from test_topic_research_quality import research_report

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import evidence_reading, query, query_plan, research_synthesis
from sage_vllm_daily.topics.evidence_reading import read_evidence, validate_excerpt_bindings
from sage_vllm_daily.topics.paper_fulltext import acquire_paper_fulltext
from sage_vllm_daily.topics.quality import apply_research_quality
from sage_vllm_daily.topics.verification import CitationError, Deadline

GOLD = json.loads(
    (Path(__file__).parent / "fixtures/topic_live_gold_retrieval.json").read_text(encoding="utf-8")
)
NOW = datetime(2026, 12, 9, 12, 4, 51, tzinfo=timezone.utc)
START = datetime(2026, 9, 10, 16, tzinfo=timezone.utc)


@pytest.mark.parametrize("case", ["q1", "q3"])
@pytest.mark.parametrize("repository", query_plan.REPOSITORIES)
def test_real_q1_q3_github_queries_fit_complete_provider_budget(case, repository):
    queries = []
    for spec in GOLD[case]["plan"]["engineeringQueries"]:
        queries.extend(query_plan.compile_github_queries(repository, spec["terms"], START, NOW))
    assert len(queries) > 2  # The failing monolithic expressions were split.
    assert all(len(expression) <= 240 for expression in queries)
    assert all(len(re.findall(r"\b(?:AND|OR|NOT)\b", expression)) <= 4 for expression in queries)
    assert all(f"repo:{repository} is:pr" in expression for expression in queries)
    assert all("updated:2026-09-10T16:00:00Z..2026-12-09T12:04:51Z" in q for q in queries)


@pytest.mark.parametrize("http_budget", [1, 6])
def test_github_422_keeps_exact_receipt_retries_core_and_deduplicates(http_budget):
    sent = []
    message = "More than five AND / OR / NOT operators were used."

    def respond(request):
        expression = request.url.params["q"]
        sent.append(expression)
        assert len(expression) <= 240
        assert len(re.findall(r"\b(?:AND|OR|NOT)\b", expression)) <= 4
        if len(sent) == 1:
            return httpx.Response(422, json={"message": message})
        return httpx.Response(
            200,
            json={
                "total_count": 1,
                "incomplete_results": False,
                "items": [
                    {
                        "number": 181,
                        "repository_url": "https://api.github.com/repos/vllm-project/vllm-ascend",
                        "title": "vllm ascend ACL Graph capture and graph replay implementation",
                        "body": "ACL Graph capture implementation and replay constraints.",
                        "state": "open",
                        "created_at": "2026-12-01T00:00:00Z",
                        "updated_at": "2026-12-08T00:00:00Z",
                        "pull_request": {
                            "html_url": "https://github.com/vllm-project/vllm-ascend/pull/181"
                        },
                    }
                ],
            },
        )

    budget = query.RetrievalBudget(max_http=http_budget)
    specs = [
        query_plan.EngineeringQuery.model_validate(row)
        for row in GOLD["q3"]["plan"]["engineeringQueries"]
    ]
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        rows, coverage = query._search_prs(
            client, "vllm-project/vllm-ascend", specs, START, NOW, "", budget=budget
        )
    failed = coverage["queries"][0]
    assert failed["status"] == "unavailable" and failed["httpStatus"] == 422
    assert failed["upstreamMessage"] == message
    fallback = coverage["queries"][1]
    assert fallback["fallbackFor"] == failed["queryId"]
    assert failed["fallbackQueryId"] == fallback["queryId"]
    assert len(fallback["query"]) < len(failed["query"])
    assert len(sent) == budget.http <= http_budget
    if http_budget == 1:
        assert fallback["status"] == "budget_exhausted" and not rows
    else:
        assert [row["workId"] for row in rows] == ["github:vllm-project/vllm-ascend#181"]
        assert sum(row["deduplicated"] for row in coverage["queries"]) > 0
        assert coverage["status"] == "limited"


@pytest.mark.parametrize("bad_id", ["candidate-not-read", "unknown-source"])
def test_q2_10789_token_draft_retains_all_chapters_and_exact_bad_citation_diagnostic(bad_id):
    source = research_report()["papers"][0]
    readings = [fixture.reading(source)]
    unread = {**source, "id": "candidate-not-read"}
    paragraph = "这段讨论缓冲区交接机制及其适用条件，仍需结合已读证据判断工程可行性。" * 50
    draft = {
        "abstract": "本文基于已读证据分析缓存交接机制，工程收益仍需验证。",
        "abstractSourceIds": [source["id"]],
        "researchQuestions": ["KV 传输机制及边界？"],
        "sections": [
            {
                "title": "机制分析 " + "abcdefgh"[index],
                "paragraphs": [paragraph] * 3,
                "sourceIds": [source["id"]],
            }
            for index in range(8)
        ],
        "taxonomy": [],
        "gaps": [],
    }
    draft["sections"][4]["sourceIds"] = [bad_id]
    calls = []

    def respond(request):
        calls.append(request)
        result = fixture.response(draft).json()
        result["usage"] = {"prompt_tokens": 1000, "completion_tokens": 10789, "total_tokens": 11789}
        return httpx.Response(200, json=result)

    with LLMClient(
        ModelConfig(base_url="https://fixture.invalid/v1", model="offline", max_tokens=16384),
        transport=httpx.MockTransport(respond),
        api_key="fixture",
    ) as model:
        body = research_synthesis.synthesize_research(
            {
                "questions": [{"id": "q1", "text": draft["researchQuestions"][0]}],
                "requestedOutputs": [],
            },
            readings,
            [source, unread],
            [],
            {},
            model,
            Deadline(600),
        )
    assert len(calls) == 1 and len(body["sections"]) == 8
    assert sum(len(p) for s in body["sections"] for p in s["paragraphs"]) > 40000
    assert body["abstract"] == draft["abstract"]
    for index in range(8):
        assert all(
            original in actual
            for original, actual in zip(
                draft["sections"][index]["paragraphs"],
                body["sections"][index]["paragraphs"],
                strict=True,
            )
        )
    warning = body["needsReview"][0]
    assert warning["sourceId"] == bad_id and warning["section"] == "sections.4"
    assert warning["field"] == "sourceIds" and warning["path"] == "sections.4.sourceIds"
    assert warning["claim"] and warning["reason"] == (
        "source_not_read" if bad_id == "candidate-not-read" else "unknown_source"
    )
    assert body["sections"][4]["sourceIds"] == []
    report = research_report()
    report.update(body, papers=[source, unread], evidenceReadings=readings)
    apply_research_quality(report)
    assert report["quality"]["bodyProduced"] and report["quality"]["status"] == "limited"
    assert report["quality"]["local_claims_need_review"] == body["needsReview"]
    assert "local_claims_need_review" in report["quality"]["reasonCodes"]


def test_q3_related_readings_at_supplement_limit_still_synthesize_multichapter_body(monkeypatch):
    calls = []
    source = {
        **research_report()["papers"][0],
        "id": fixture.PAPER_ID,
        "evidenceLevel": "arXiv 摘要",
        "publishedAt": "2026-11-21T17:00:00Z",
    }

    def run_pr(workflow):
        workflow.plan = query_plan.QueryPlanV1.model_validate(GOLD["q3"]["plan"])
        workflow.papers = [deepcopy(source)]
        workflow.stop_reason = "supplement_limit"
        workflow.coverage["sources"] = [
            {
                "source": "GitHub",
                "status": "unavailable",
                "returned": 0,
                "queries": [
                    {"httpStatus": 422, "status": "unavailable", "reasonCode": "source_failure"}
                ],
            }
        ]
        return None

    def respond(request):
        wire, payload = fixture.unpack(request)
        system = wire["messages"][0]["content"]
        if evidence_reading.READING_PROMPT in system:
            calls.append("reading")
            return fixture.response(
                {
                    "readings": [
                        fixture.reading(row, relevance="related") for row in payload["sources"]
                    ]
                }
            )
        if research_synthesis.SYNTHESIS_PROMPT in system:
            calls.append("synthesis")
            output = fixture.body(payload["queryPlan"])
            for section in output["sections"]:
                section["sourceIds"] = [fixture.PAPER_ID]
            return fixture.response(output)
        if research_synthesis.REVIEW_PROMPT in system:
            calls.append("review")
            output = fixture.research_review(payload["queryPlan"], approved=False)
            for key in ("questionAssessments", "requirementAssessments"):
                for row in output[key]:
                    row["sourceIds"] = [fixture.PAPER_ID]
                    row["sectionIndexes"] = [0]
            return fixture.response(output)
        return fixture.response({"title": "ACL Graph 证据与边界"})

    monkeypatch.setattr(query._ResearchWorkflow, "_run_pr", run_pr)
    with LLMClient(
        ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
        transport=httpx.MockTransport(respond),
        api_key="fixture",
    ) as model:
        report = query.run_query(
            GOLD["q3"]["query"],
            now=NOW,
            github_token="",
            model=model,
            transport=httpx.MockTransport(lambda request: httpx.Response(404)),
        )
    assert "synthesis" in calls and "review" in calls
    assert report["researchProcess"]["stopReason"] == "supplement_limit"
    assert report["abstract"] and len(report["sections"]) >= 4
    assert "仍缺直接证据" in json.dumps(report["sections"], ensure_ascii=False)
    assert report["quality"]["bodyProduced"] and report["quality"]["status"] == "limited"
    assert report["quality"]["evidence"]["directSources"] == 0


def _paper(number):
    return {
        "id": f"arxiv-2611.{number:05}",
        "title": f"LLM Graph Design {number}",
        "url": f"https://arxiv.org/abs/2611.{number:05}v1",
        "summary": "LLM graph capture abstract.",
        "abstract": "LLM graph capture abstract.",
        "track": "recent",
    }


def _html(paper, *, version="v1"):
    identity = paper["id"].removeprefix("arxiv-")
    return f"""<article><h1>{paper["title"]}</h1><p>arXiv: {identity}{version}</p>
    <section id="S1"><h2>Design and Methods</h2><p>Stable buffers support graph capture and replay.</p></section>
    <section id="S2"><h2>Experiments and Results</h2><p>The evaluation fixes batch shape on Ascend NPU.</p></section>
    <section id="S3"><h2>Limitations</h2><p>Dynamic shapes require recapture; no CPU comparison was performed.</p></section></article>"""


def _pdf(paper):
    from reportlab.pdfgen.canvas import Canvas

    output = io.BytesIO()
    document = Canvas(output)
    document.setTitle(paper["title"])
    document.drawString(40, 780, paper["title"])
    document.drawString(40, 750, "arXiv: " + paper["id"].removeprefix("arxiv-") + "v1")
    document.drawString(40, 720, "Design: fixed buffers support graph replay.")
    document.drawString(40, 690, "Experiments: evaluate fixed shapes on Ascend NPU.")
    document.drawString(40, 660, "Limitations: dynamic shapes need recapture.")
    document.save()
    return output.getvalue()


def test_html_pdf_fulltext_reading_and_one_paper_fallback_are_isolated():
    papers, sent = [_paper(number) for number in range(1, 4)], []
    pdf = _pdf(papers[2])

    def sources(request):
        sent.append(str(request.url))
        if request.url.path == "/html/2611.00001v1":
            return httpx.Response(200, text=_html(papers[0]))
        if request.url.path == "/pdf/2611.00003v1":
            return httpx.Response(200, content=pdf)
        return httpx.Response(404)

    def respond(request):
        _, payload = fixture.unpack(request)
        readings = []
        for source in payload["sources"]:
            field = "fullText" if source.get("hasFullText") else "abstract"
            readings.append(
                {
                    "sourceId": source["sourceId"],
                    "contentHash": source["contentHash"],
                    "readDepth": source["readDepth"],
                    "readStatus": "read",
                    "relevance": "direct",
                    "spanIds": [s["spanId"] for s in source["spans"] if s["field"] == field][:8],
                    "limitations": ["仅阅读给定范围，未复现。"],
                }
            )
        return fixture.response({"readings": readings})

    with (
        httpx.Client(transport=httpx.MockTransport(sources)) as client,
        LLMClient(
            ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
            transport=httpx.MockTransport(respond),
            api_key="fixture",
        ) as model,
    ):
        records = read_evidence(papers, [], {}, model, Deadline(600), client=client)
    assert [row["readDepth"] for row in records] == [
        "full_text_sections",
        "abstract_only",
        "full_text_sections",
    ]
    assert all(row["readStatus"] == "read" for row in records)
    assert "http_404" in " ".join(records[1]["limitations"])
    assert "Methods" in papers[0]["fullText"] and "Results" in papers[0]["fullText"]
    assert "Limitations" in papers[0]["fullText"] and "Design" in papers[2]["fullText"]
    assert papers[2]["fullTextSections"][0]["url"].endswith("#page=1")
    assert len(sent) == 5
    assert validate_excerpt_bindings(records, papers) == records
    for record in records:
        original = next(p for p in papers if p["id"] == record["sourceId"])
        for excerpt in record["excerpts"]:
            assert original[excerpt["field"]][excerpt["start"] : excerpt["end"]] == excerpt["text"]


def test_fulltext_wrong_version_and_timeout_fall_back_per_paper():
    papers = [_paper(number) for number in range(1, 4)]

    def sources(request):
        if "00001" in request.url.path:
            raise httpx.ReadTimeout("Frozen unavailable paper", request=request)
        index = 1 if "00002" in request.url.path else 2
        return httpx.Response(200, text=_html(papers[index], version="v9" if index == 1 else "v1"))

    with httpx.Client(transport=httpx.MockTransport(sources)) as client:
        acquire_paper_fulltext(papers, client, Deadline(600))
    assert "fullText" not in papers[0] and "fullText" not in papers[1]
    assert papers[0]["fullTextAcquisition"]["reasonCode"] == "transport_error"
    assert papers[1]["fullTextAcquisition"]["reasonCode"] == "paper_screen_source_version"
    assert papers[2]["fullText"]


def test_real_q3_dexoak_mobile_gui_rejected_without_rejecting_cuda_graph_systems():
    plan = query_plan.QueryPlanV1.model_validate(GOLD["q3"]["plan"])
    papers = {row["id"]: row for row in GOLD["q3"]["papers"]}
    for identity in ("arxiv-2610.26762", "arxiv-2610.31712"):
        assert query._paper_relevance(papers[identity], plan) == 0
    for identity in (
        "arxiv-2604.23467",
        "arxiv-2606.07665",
        "arxiv-2501.09398",
        "arxiv-2512.22219",
    ):
        assert query._paper_relevance(papers[identity], plan) > 0
    true_system = {
        "title": "ACL Graph capture compiler for LLM inference",
        "categories": ["cs.DC"],
        "abstract": "GPU and NPU graph compilation amortizes kernel launch in LLM serving for robotic workloads.",
    }
    assert query._paper_relevance(true_system, plan) > 0


def test_review_requests_compact_json_and_recovers_one_truncation():
    calls = []
    paper = {**research_report()["papers"][0], "id": fixture.PAPER_ID}
    pr = {"id": fixture.PR_ID, "repository": "vllm-project/vllm", "summary": fixture.SUMMARY}
    plan = query_plan.build_query_plan(fixture.PUBLIC_QUERY).model_dump()

    def respond(request):
        calls.append(request)
        wire, _ = fixture.unpack(request)
        assert "紧凑的结构化 JSON" in wire["messages"][0]["content"]
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": '{"approved":'}, "finish_reason": "length"}
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 8192},
                },
            )
        return fixture.response(fixture.research_review(plan))

    with LLMClient(
        ModelConfig(base_url="https://fixture.invalid/v1", model="offline", max_tokens=8192),
        transport=httpx.MockTransport(respond),
        api_key="fixture",
    ) as model:
        review = research_synthesis.review_research(
            plan,
            fixture.body(plan),
            [fixture.reading(paper), fixture.reading(pr)],
            [paper],
            [pr],
            model,
            Deadline(600),
        )
    assert len(calls) == 2 and review["approved"]


def test_priority_queries_cover_both_repositories_before_variants_consume_budget(monkeypatch):
    sent = []

    def respond(request):
        expression = request.url.params["q"]
        sent.append(expression)
        return httpx.Response(
            200, json={"total_count": 0, "incomplete_results": False, "items": []}
        )

    specs = [
        query_plan.EngineeringQuery.model_validate(row)
        for row in GOLD["q3"]["plan"]["engineeringQueries"]
    ]
    budget = query.RetrievalBudget(max_expressions=6, max_http=6)
    deferred = []
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        for repository in query_plan.REPOSITORIES:
            query._search_prs(
                client, repository, specs, START, NOW, "", budget=budget, deferred_pages=deferred
            )
        assert len(sent) == 4
        assert [re.search(r"repo:([^ ]+)", q)[1] for q in sent] == [
            "vllm-project/vllm",
            "vllm-project/vllm",
            "vllm-project/vllm-ascend",
            "vllm-project/vllm-ascend",
        ]
        for _, resume in deferred:
            resume()
    assert len(sent) == budget.http == 6


def test_q1_unread_pr_gap_is_isolated_without_repeating_missing_source_diagnostic():
    candidate = {
        "abstract": "已读机制与边界。",
        "abstractSourceIds": ["read"],
        "sections": [],
        "taxonomy": [],
        "gaps": [
            {
                "title": "待验证问题",
                "observation": "候选论文尚未精读。",
                "question": "机制是否适用？",
                "validation": "待执行验证计划。",
                "sourceIds": ["arxiv-2612.10091"],
            }
        ],
    }
    result = research_synthesis.isolate_research_citations(
        candidate, {"read"}, {"read", "arxiv-2612.10091"}
    )
    assert result["gaps"][0]["sourceIds"] == [] and result["abstract"] == candidate["abstract"]
    assert result["needsReview"][0]["sourceId"] == "arxiv-2612.10091"
    assert result["needsReview"][0]["reason"] == "source_not_read"
    assert (
        research_synthesis.isolate_research_citations(
            result, {"read"}, {"read", "arxiv-2612.10091"}
        )
        == result
    )


@pytest.mark.parametrize("fault", ["questions", "validation_label"])
def test_post_model_required_output_error_keeps_body_with_precise_local_receipt(fault):
    source = research_report()["papers"][0]
    plan = {
        "questions": [{"id": "q1", "text": "缓存机制？"}],
        "requestedOutputs": ["minimal_validation"],
    }
    draft = {
        "abstract": "缓存交接需要保留状态。",
        "abstractSourceIds": [source["id"]],
        "researchQuestions": ["另一个问题？" if fault == "questions" else "缓存机制？"],
        "sections": [
            {
                "title": "机制与边界",
                "sourceIds": [source["id"]],
                "paragraphs": [
                    "待执行验证计划：对照缓存交接开关。"
                    if fault == "questions"
                    else "缓存交接仍需要执行独立验证。"
                ],
            }
        ],
        "taxonomy": [],
        "gaps": [],
    }
    with LLMClient(
        ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda request: fixture.response(draft)),
    ) as model:
        body = research_synthesis.synthesize_research(
            plan, [fixture.reading(source)], [source], [], {}, model, Deadline(600)
        )
    assert body["abstract"] == draft["abstract"] and body["sections"] == draft["sections"]
    assert body["researchQuestions"] == ["缓存机制？"]
    assert body["needsReview"][0]["reasonCode"] == "required_output_unverified"
    assert body["needsReview"][0]["reason"]


def test_run_query_fetches_fulltext_and_counts_only_verified_fulltext_excerpts(monkeypatch):
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0)
    calls, fulltext_urls = [], []
    fallback = fixture.model_responder(calls)

    def sources(request):
        if request.url.host == "arxiv.org":
            fulltext_urls.append(str(request.url))
            identity = request.url.path.rsplit("/", 1)[-1].removesuffix("v1")
            return httpx.Response(
                200,
                text=_html(
                    {"id": "arxiv-" + identity, "title": "Prefill Decode KV cache mechanisms"}
                ),
            )
        return fixture.frozen_sources(request)

    def respond(request):
        system = json.loads(request.content)["messages"][0]["content"]
        if evidence_reading.READING_PROMPT not in system:
            return fallback(request)
        _, payload = fixture.unpack(request)
        return fixture.response(
            {
                "readings": [
                    {
                        "sourceId": row["sourceId"],
                        "contentHash": row["contentHash"],
                        "spanIds": [
                            span["spanId"]
                            for span in row["spans"]
                            if span["field"]
                            == ("fullText" if row.get("hasFullText") else "summary")
                        ][:8],
                        "readDepth": row["readDepth"],
                        "readStatus": "read",
                        "relevance": "direct",
                        "limitations": ["已读给定核心章节，未复现。"],
                    }
                    for row in payload["sources"]
                ]
            }
        )

    with LLMClient(
        ModelConfig(base_url="https://fixture.invalid/v1", model="fixture-model"),
        transport=httpx.MockTransport(respond),
        api_key="public-fixture-key",
    ) as model:
        report = query.run_query(
            fixture.PUBLIC_QUERY,
            days=7,
            repositories=("vllm-project/vllm",),
            now=fixture.NOW,
            github_token="",
            model=model,
            transport=httpx.MockTransport(sources),
        )
    assert len(fulltext_urls) == 2
    assert report["paperReview"]["fullTextPapersRead"] == 2
    assert report["paperReview"]["readDepth"] == "full_text_sections"
    assert report["quality"]["evidence"]["papersRead"] == 2 and report["quality"]["bodyProduced"]
    assert not any("未读论文全文" in limitation for limitation in report["limitations"])
    records = deepcopy(report["evidenceReadings"])
    full = next(row for row in records if row["readDepth"] == "full_text_sections")
    paper = next(row for row in report["papers"] if row["id"] == full["sourceId"])
    full["excerpts"] = [
        {"field": "abstract", "text": paper["abstract"], "start": 0, "end": len(paper["abstract"])}
    ]
    with pytest.raises(CitationError, match="invalid_read_depth"):
        validate_excerpt_bindings(records, report["papers"], report["pullRequests"])


@pytest.mark.parametrize(
    "domain",
    [
        "robotic kinematics",
        "Mobile GUI control",
        "biomedical protein prediction",
        "crystal materials discovery",
        "traffic transportation",
        "financial trading",
    ],
)
def test_conflicting_application_domains_cannot_borrow_generic_graph_and_inference_words(domain):
    plan = query_plan.QueryPlanV1.model_validate(GOLD["q3"]["plan"])
    paper = {
        "title": f"Graph capture replay for {domain}",
        "categories": ["cs.AI"],
        "abstract": f"We reuse graph state in {domain} to reduce inference overhead and model calls.",
    }
    assert query._paper_relevance(paper, plan) == 0


def test_full_capacity_related_only_draft_keeps_all_prose_and_adds_evidence_boundary():
    source = research_report()["papers"][0]
    draft = {
        "abstract": "缓存状态的交接机制仍需验证。",
        "abstractSourceIds": [source["id"]],
        "researchQuestions": ["机制与边界？"],
        "sections": [
            {
                "title": "机制分析",
                "paragraphs": ["基于现有材料分析缓存状态交接。"] * 4,
                "sourceIds": [source["id"]],
            }
            for _ in range(8)
        ],
        "taxonomy": [],
        "gaps": [],
    }
    with LLMClient(
        ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda request: fixture.response(draft)),
    ) as model:
        body = research_synthesis.synthesize_research(
            {"questions": [{"id": "q1", "text": "机制与边界？"}], "requestedOutputs": []},
            [fixture.reading(source, relevance="related")],
            [source],
            [],
            {},
            model,
            Deadline(600),
        )
    assert body["sections"][:8] == draft["sections"]
    assert body["sections"][8]["title"] == "直接证据与工程边界"


def test_github_error_receipt_does_not_enter_an_unbounded_custom_stream():
    class Unbounded(httpx.SyncByteStream):
        def __iter__(self):
            raise AssertionError("An unbounded error body must never be consumed")

    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(422, stream=Unbounded()))
    ) as client:
        with pytest.raises(httpx.HTTPStatusError) as captured:
            query._request(
                client,
                "https://api.github.com/search/issues",
                params={"q": "ACL Graph"},
                headers={},
            )
    assert captured.value.response.status_code == 422
