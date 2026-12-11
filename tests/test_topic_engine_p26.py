"""P2.6 production-sized, entirely offline regression gates (zero model calls)."""

import json
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import test_topic_research_synthesis as fixture
from pydantic import BaseModel
from test_topic_live_gold_fixes import _html, _paper
from test_topic_query_plan import atom
from test_topic_research_quality import research_report

from sage_vllm_daily.agents.harness import Budget, BudgetExceeded, LLMClient, run_structured
from sage_vllm_daily.config import ModelConfig, ResearchStagePolicy
from sage_vllm_daily.lookup import arxiv
from sage_vllm_daily.topics import evidence_reading as reader
from sage_vllm_daily.topics import paper_fulltext, query, query_plan, reports
from sage_vllm_daily.topics import research_synthesis as synthesis
from sage_vllm_daily.topics.model_budget import CountedModel
from sage_vllm_daily.topics.pdf import render_pdf
from sage_vllm_daily.topics.verification import CitationError, Deadline

GOLD = json.loads(
    (Path(__file__).parent / "fixtures/topic_engine_p26_gold.json").read_text(encoding="utf-8")
)
NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)
START = NOW - timedelta(days=90)


@pytest.fixture(autouse=True)
def offline_pacing(monkeypatch):
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0)


def selection(source):
    field = (
        "fullText"
        if source["hasFullText"]
        else "summary"
        if source.get("repository")
        else "abstract"
    )
    return {
        "sourceId": source["sourceId"],
        "contentHash": source["contentHash"],
        "spanIds": [next(span["spanId"] for span in source["spans"] if span["field"] == field)],
        "readDepth": source["readDepth"],
        "readStatus": "read",
        "relevance": "direct",
        "limitations": ["仅读取给定章节，未复现。"],
    }


def test_two_real_24000_character_papers_have_one_compact_copy_and_estimated_batches():
    papers = deepcopy(GOLD["papers"])
    catalogs = {row["sourceId"]: row for row in reader.build_span_catalog(papers)}
    payload = reader._reading_payload(papers, GOLD["plan"], catalogs)
    size = len(json.dumps(payload, ensure_ascii=False))
    assert all(len(paper["fullText"]) == 24000 for paper in papers)
    assert size < GOLD["legacyPayloadCharacters"] * 0.4
    for original, sent in zip(papers, payload["sources"]):
        assert not {"fullText", "abstract", "summary", "title"} & sent.keys()
        assert all(
            not {"sourceId", "contentHash", "start", "end"} & span.keys() for span in sent["spans"]
        )
        spans = [span for span in catalogs[original["id"]]["spans"] if span["field"] == "fullText"]
        assert all(
            original["fullText"][span["start"] : span["end"]] == span["text"] for span in spans
        )
        assert all(a["end"] <= b["start"] for a, b in zip(spans, spans[1:]))
    batches = list(reader._reading_batches(papers * 2, GOLD["plan"], catalogs))
    assert len(batches) >= 2
    assert all(
        reader._estimated_reading_tokens(batch, GOLD["plan"], catalogs)
        <= reader.READING_CALL_TOKENS
        for batch in batches
    )


@pytest.mark.parametrize("stage_policy", [False, True])
def test_multiple_paid_batches_beyond_old_64k_keep_papers_and_pr(stage_policy):
    papers = deepcopy(GOLD["papers"])
    papers += [{**deepcopy(papers[0]), "id": "third-paper"}]
    pr = {
        "id": "pr-offline",
        "repository": "vllm-project/vllm",
        "summary": "The patch overlaps KV cache transfer with decode.",
    }
    calls = []

    def respond(request):
        _, payload = fixture.unpack(request)
        calls.append(payload)
        data = fixture.response({"readings": [selection(row) for row in payload["sources"]]}).json()
        data["usage"] = {"prompt_tokens": 35000, "completion_tokens": 5000, "total_tokens": 40000}
        return httpx.Response(200, json=data)

    config = (
        ModelConfig.for_report("opencode-go")
        if stage_policy
        else ModelConfig(base_url="https://offline.invalid/v1", model="offline")
    )
    with LLMClient(
        config,
        api_key="fixture",
        research_stage_policy=ResearchStagePolicy() if stage_policy else None,
        transport=httpx.MockTransport(respond),
    ) as raw:
        deadline = Deadline(600)
        model = CountedModel(raw, deadline, max_attempts=16)
        readings = reader.read_evidence(papers, [pr], GOLD["plan"], model, deadline)
        assert sum(row["tokens"] for row in raw.trace.records) > 64000
        assert all(row["status"] == "validated" for row in raw.trace.records)
    assert len(calls) >= 2
    assert len(readings) == 4 and all(row["readStatus"] == "read" for row in readings)
    assert all(row["readStatus"] == "read" and row["excerpts"] for row in [*papers, pr])
    assert reader.validate_excerpt_bindings(readings, papers, [pr]) == readings


def test_threshold_response_is_validated_and_saved_before_next_call_is_blocked(
    monkeypatch, tmp_path
):
    papers = [{**deepcopy(GOLD["papers"][0]), "id": f"p{i}"} for i in range(2)]
    # One 64k share per source; exactly the first returned call crosses the cap.
    monkeypatch.setattr(reader, "READING_STAGE_TOKENS", 64000)
    monkeypatch.setattr(reader, "READING_CALL_TOKENS", 1)
    calls = []

    def respond(request):
        _, payload = fixture.unpack(request)
        calls.append(payload)
        data = fixture.response({"readings": [selection(row) for row in payload["sources"]]}).json()
        data["usage"]["total_tokens"] = 64001
        return httpx.Response(200, json=data)

    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(respond),
    ) as raw:
        readings = reader.read_evidence(papers, [], {}, raw, Deadline(600))
        assert raw.trace.records[0]["status"] == "validated"
    assert len(calls) == 1
    assert readings[0]["readStatus"] == papers[0]["readStatus"] == "read"
    assert all(
        row["reasonCode"] in {"evidence_reading_budget_exhausted", "reading_stage_budget_exhausted"}
        for row in readings[1:]
    )
    saved = tmp_path / "readings.json"
    saved.write_text(json.dumps(readings), encoding="utf-8")
    restored = json.loads(saved.read_text(encoding="utf-8"))
    assert reader.validate_excerpt_bindings(restored, papers) == readings


def test_failing_source_repair_cannot_spend_other_sources_protected_share(monkeypatch):
    papers = [{**deepcopy(GOLD["papers"][0]), "id": f"p{i}"} for i in range(3)]
    monkeypatch.setattr(reader, "READING_CALL_TOKENS", 1)
    calls = []

    def respond(request):
        _, payload = fixture.unpack(request)
        identity = payload["sources"][0]["id"]
        calls.append(identity)
        data = fixture.response({"readings": [selection(row) for row in payload["sources"]]}).json()
        data["usage"]["total_tokens"] = 50000
        if identity == "p0":
            data["choices"][0]["message"]["content"] = "{"
        return httpx.Response(200, json=data)

    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(respond),
    ) as raw:
        deadline = Deadline(600)
        readings = reader.read_evidence(
            papers, [], {}, CountedModel(raw, deadline, max_attempts=16), deadline
        )
    assert calls == ["p0", "p0", "p1", "p2"]
    assert readings[0]["readStatus"] == "failed"
    assert all(row["readStatus"] == "read" for row in readings[1:])


def test_crossing_64k_response_is_parsed_bound_and_persisted_before_next_request(tmp_path):
    paper = deepcopy(GOLD["papers"][0])
    quote = paper["fullText"][:120]
    reading = {
        "sourceId": paper["id"],
        "readDepth": "full_text_sections",
        "relevance": "direct",
        "readStatus": "read",
        "excerpts": [{"field": "fullText", "start": 0, "end": len(quote), "text": quote}],
        "limitations": ["仅阅读给定全文核心章节。"],
    }
    requests = []
    saved = tmp_path / "evidence-readings.json"

    def respond(request):
        requests.append(request)
        data = fixture.response(reading).json()
        data["usage"] = {"prompt_tokens": 61000, "completion_tokens": 3001, "total_tokens": 64001}
        return httpx.Response(200, json=data)

    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(respond),
    ) as raw:
        budget = Budget("topic-evidence-reading", max_tokens=64000)
        model = CountedModel(raw, Deadline(600))
        parsed = run_structured(
            "research",
            "offline reading",
            "bounded excerpt",
            reader.EvidenceReading,
            budget,
            client=model,
            max_retries=0,
        )
        validated = reader.validate_excerpt_bindings([parsed], [paper])
        saved.write_text(json.dumps(validated), encoding="utf-8")
        assert json.loads(saved.read_text(encoding="utf-8"))[0]["excerpts"][0]["text"] == quote
        assert raw.trace.records[0]["status"] == "validated" and budget.tokens == 64001
        with pytest.raises(BudgetExceeded):
            run_structured(
                "research",
                "offline reading",
                "next source",
                reader.EvidenceReading,
                budget,
                client=model,
                max_retries=0,
            )
        assert len(requests) == 1


@pytest.mark.parametrize(
    "fault,stage", [("usage", "usage"), ("model", "model_identifier"), ("message", "message")]
)
def test_protocol_value_errors_have_only_safe_stage_metadata(fault, stage):
    secret = "sentinel-private-body-and-key"
    data = fixture.response({}).json()
    if fault == "usage":
        data["usage"]["total_tokens"] = secret
    elif fault == "model":
        data["model"] = {"secret": secret}
    else:
        data["choices"] = []
    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=data)),
    ) as raw:
        with pytest.raises(Exception, match="protocol validation"):
            raw.complete("research", [{"role": "user", "content": secret}], Budget("topic-test"))
        trace = raw.trace.records[0]
        assert trace["protocol_stage"] == stage
        assert trace["protocol_error"] in {"ValueError", "IndexError"}
        assert secret not in json.dumps(trace)


def test_four_arxiv_timeout_queries_and_eight_github_requests_cannot_starve_recovery():
    calls = []

    def respond(request):
        calls.append(request.url.host)
        if request.url.host == "export.arxiv.org":
            if calls.count("export.arxiv.org") <= 8:
                raise httpx.ReadTimeout(
                    "Authorization: Bearer secret https://private/?token=secret", request=request
                )
            return atom(
                [
                    (
                        "2612.00101",
                        "Prefill decode disaggregation for LLM serving",
                        "KV cache transfer in language model serving.",
                        "2026-12-08T00:00:00Z",
                    )
                ]
            )
        return httpx.Response(
            200,
            json={
                "items": [{"number": i} for i in range(24)],
                "total_count": 48,
                "incomplete_results": False,
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        workflow = query._ResearchWorkflow(
            "prefill decode",
            None,
            client,
            start=START,
            end=NOW,
            repositories=query_plan.REPOSITORIES,
            token="",
            deadline=Deadline(600),
            progress=None,
        )
        workflow._initial_search()
        process = workflow.receipts()["researchProcess"]
    assert calls.count("api.github.com") == 8
    assert calls.count("export.arxiv.org") == 9
    assert workflow.papers
    assert workflow.academic_budget.http == 8 and workflow.recovery_budget.http == 1
    failed = [row for row in process["searchReceipts"] if row.get("errorType") == "ReadTimeout"]
    assert len(failed) == 4 and all(
        row["failureReason"] == "timeout" and row["errorStage"] == "arxiv_search" for row in failed
    )
    assert "secret" not in json.dumps(process)
    assert all(row["transientRetryCount"] == 1 for row in failed)


def test_github_rate_limit_breaks_same_pool_across_repositories_and_deferred_pages():
    calls, deferred = [], []
    budget = query.RetrievalBudget()

    def respond(request):
        calls.append(request)
        return httpx.Response(
            403,
            headers={"x-ratelimit-remaining": "0"},
            json={"message": "API rate limit exceeded for secret https://x/?token=secret"},
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        coverages = []
        for repo in query_plan.REPOSITORIES:
            _, coverage = query._search_prs(
                client,
                repo,
                ["KV cache transfer", "graph capture"],
                START,
                NOW,
                "",
                budget=budget,
                deferred_pages=deferred,
            )
            coverages.append(coverage)
        for _, resume in deferred:
            resume()
    assert len(calls) == budget.http == budget.expressions == 1
    assert budget.blocked_reason == "github_rate_limited"
    assert all(
        coverage["status"] == "limited" and "率限" in coverage["note"] for coverage in coverages
    )
    receipts = [row for coverage in coverages for row in coverage["queries"]]
    assert all(row["reasonCode"] == "github_rate_limited" for row in receipts)
    assert "secret" not in json.dumps(receipts)


@pytest.mark.parametrize(
    "title,expected",
    [
        ("vla-hip", False),
        ("Motion Mamba 2.0", False),
        ("DexOAK", False),
        ("Mobile GUI", False),
        ("Tackling the Dynamicity", True),
        ("AgentCompile", True),
        ("TrimR", True),
        ("YouZhi", True),
    ],
)
def test_eight_real_domain_subjects(title, expected):
    paper = next(row for row in GOLD["domainPapers"] if title.casefold() in row["title"].casefold())
    plan = (
        query_plan.QueryPlanV1.model_validate(GOLD["plan"])
        if title in {"Tackling the Dynamicity", "TrimR", "YouZhi"}
        else query_plan.build_query_plan("vLLM Ascend ACL Graph prefill decode KV cache")
    )
    assert bool(query._paper_relevance(paper, plan)) is expected


def test_secondary_and_groups_relax_only_for_relevant_llm_mechanisms():
    entries = [
        (
            f"2612.00{i:03}",
            "LLM serving with chunked prefill",
            "Hybrid batching reduces prefill and decode interference.",
            "2026-12-08T00:00:00Z",
        )
        for i in range(5)
    ]
    entries += [
        (
            "2612.00999",
            "Robot motion with chunked prefill",
            "A VLA robot controller uses a language model, CUDA graph and kernel launch.",
            "2026-12-08T00:00:00Z",
        )
    ]
    spec = query_plan.PaperQuery(
        id="multi-and",
        conceptIds=["c1"],
        groups=[["continuous batching"], ["Ascend"], ["decode waiting time"]],
    )
    with httpx.Client(transport=httpx.MockTransport(lambda _: atom(entries))) as client:
        rows, coverage = query._search_papers(
            client, spec, START, NOW, query_plan=query_plan.QueryPlanV1.model_validate(GOLD["plan"])
        )
    assert len(rows) == 5
    assert coverage["queries"][0]["phraseRelaxed"] == 5
    assert coverage["queries"][0]["domainRejected"] == 1


def test_robot_control_cannot_borrow_a_language_system_baseline_with_neutral_title():
    plan = query_plan.build_query_plan("vLLM Ascend ACL Graph")
    paper = {
        "title": "Real-Time Policy Acceleration",
        "categories": ["cs.RO"],
        "abstract": "We accelerate robot VLA action policies with CUDA graph and kernel launch. The vLLM language model inference baseline motivates our implementation.",
    }
    assert query._paper_relevance(paper, plan) == 0


def html_tables():
    paper = _paper(1)
    tables = "".join(
        f'<figure class="ltx_table" id="S2.T{i}"><figcaption>Table 1: experiment {i}</figcaption><table><tr><th>Model</th><th>Speedup</th></tr><tr><td>model-{i}</td><td>{i}%</td></tr></table></figure>'
        for i in (1, 2)
    )
    return paper, _html(paper).replace("</section>", tables + "</section>", 1).encode()


def test_duplicate_table_numbers_preserve_distinct_tables_and_spans_without_mixing(monkeypatch):
    paper, body = html_tables()
    items, _ = arxiv.parse_fixed_version_source(
        body,
        arxiv_id="2611.00001",
        version="v1",
        title=paper["title"],
        format="html",
        deadline=time.monotonic() + 10,
    )
    tables = [item for item in items if item.source_type == "arxiv_table"]
    assert len(tables) == 2 and len({item.locator for item in tables}) == 2
    assert all(
        "experiment 1" not in item.text and "experiment 2" not in item.text
        for item in items
        if item.source_type == "arxiv_section"
    )
    monkeypatch.setattr(
        paper_fulltext, "fetch_fixed_version_sources", lambda *args, **kwargs: {"items": items}
    )
    paper_fulltext.acquire_paper_fulltext([paper], object(), Deadline(600))
    spans = reader.build_span_catalog([paper])[0]["spans"]
    assert not any("model-1" in span["text"] and "model-2" in span["text"] for span in spans)
    for section in paper["fullTextSections"]:
        for span in (row for row in spans if row["field"] == "fullText"):
            assert not (span["start"] < section["end"] < span["end"])
    assert any("model-1" in span["text"] for span in spans)
    assert any("model-2" in span["text"] for span in spans)


@pytest.mark.parametrize(
    "fault", ["title_mismatch", "external_redirect", "byte_cap", "parse_timeout"]
)
def test_duplicate_tolerance_keeps_all_fulltext_safety_boundaries(fault):
    paper, body = html_tables()
    if fault == "title_mismatch":
        with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
            arxiv.parse_fixed_version_source(
                body,
                arxiv_id="2611.00001",
                version="v1",
                title="Another unrelated title",
                format="html",
                deadline=time.monotonic() + 10,
            )
    elif fault == "parse_timeout":
        with pytest.raises(arxiv.ArxivBudgetExceeded):
            arxiv.parse_fixed_version_source(
                body,
                arxiv_id="2611.00001",
                version="v1",
                title=paper["title"],
                format="html",
                deadline=time.monotonic() - 1,
            )
    elif fault == "byte_cap":
        with pytest.raises(arxiv.ArxivBudgetExceeded):
            arxiv.parse_fixed_version_source(
                body + b" " * 8000001,
                arxiv_id="2611.00001",
                version="v1",
                title=paper["title"],
                format="html",
                deadline=time.monotonic() + 10,
            )
    else:
        calls = []

        def respond(request):
            calls.append(str(request.url))
            return httpx.Response(302, headers={"Location": "https://external.invalid/steal"})

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            with pytest.raises(arxiv.ArxivSourceIntegrityError):
                arxiv.fetch_fixed_version_sources(
                    "2611.00001",
                    "v1",
                    paper["title"],
                    deadline=time.monotonic() + 10,
                    client=client,
                    pacer=arxiv.RequestPacer(),
                )
        assert len(calls) == 1 and "external.invalid" not in calls[0]


SOURCE = "AdaptiveSpec (Combined) attains the best speedup in every (model, benchmark) cell, improving over the EAGLE-3 baseline by 12-56%."


@pytest.mark.parametrize(
    "claim", [SOURCE, "相对 EAGLE-3 基线提升 12–56%", "相对 EAGLE-3 基线加速比提升 12-56%"]
)
def test_adaptivespec_cross_comma_binding_in_both_languages(claim):
    assert all(
        synthesis._supported_claim(part, context, {"text": SOURCE, "context": SOURCE})
        for part, context in synthesis._claims(claim)
    )


@pytest.mark.parametrize(
    "claim",
    [
        "相对 EAGLE-3 基线提升 13–56%",
        "相对 EAGLE-2 基线提升 12–56%",
        "相对 EAGLE-3 基线吞吐提升 12–56%",
        "相对 EAGLE-3 基线提升 12–99%",
    ],
)
def test_fabricated_numbers_baseline_and_metric_remain_strict(claim):
    assert not synthesis._supported_claim(claim, claim, {"text": SOURCE, "context": SOURCE})


def test_strict_document_validator_keeps_real_comparison_coordinates_and_plan():
    prefix = "背景。" * 3037
    paper = {"id": fixture.PAPER_ID, "fullText": prefix + SOURCE}
    reading = {
        "sourceId": paper["id"],
        "readDepth": "full_text_sections",
        "relevance": "direct",
        "readStatus": "read",
        "limitations": ["仅核验选中原文。"],
        "excerpts": [
            {
                "field": "fullText",
                "start": len(prefix),
                "end": len(paper["fullText"]),
                "text": SOURCE,
            }
        ],
    }
    draft = fixture.body(query_plan.build_query_plan("speculative decoding").model_dump())
    draft["abstract"] = "相对 EAGLE-3 基线提升 12–56%。"
    for section in draft["sections"]:
        section["sourceIds"] = [paper["id"]]
    draft["sections"][0]["paragraphs"] = [
        draft["abstract"],
        f"原文偏移 {len(prefix)}–{len(paper['fullText'])}，可回查作者说明。",
    ]
    draft["sections"][2]["paragraphs"] = [
        "待执行验证计划：batch size 32，对照 MTP-2 与 EAGLE-3，记录吞吐与单步验证延迟。"
    ]
    assert synthesis.validate_research_bindings(draft, [reading], [paper])
    draft["abstract"] = "相对 EAGLE-3 基线提升 13–56%。"
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(draft, [reading], [paper])


def test_model_version_source_offsets_plans_and_mechanisms_are_not_measured_results():
    assert not synthesis._numbers("EAGLE-3 与 MTP-2")
    for text, path in [
        ("原文偏移 9111–9241，说明来自作者报告。", "sections.0.paragraphs.0"),
        (
            "待执行验证计划：batch size 32，对照 MTP-2 与 EAGLE-3，记录吞吐与单步验证延迟。",
            "sections.0.paragraphs.0",
        ),
        ("拟在并发 64 下验证是否减少等待。", "gaps.0.validation"),
        ("MTP-2 复用已有状态。", "abstract"),
    ]:
        assert not any(
            synthesis._requires_measurement_binding(part, context, path=path)
            for part, context in synthesis._claims(text)
        )
    assert synthesis._requires_measurement_binding(
        "实测吞吐提升 80%", "待执行验证计划，实测吞吐提升 80%", path="gaps.0.validation"
    )
    assert synthesis._requires_measurement_binding(
        "吞吐提升 80%", "吞吐提升 80%", path="gaps.0.validation"
    )
    assert synthesis._numbers("throughput-999 improved")
    assert synthesis._numbers("TPS-999 improved")


def test_local_failure_removes_only_bad_clause_and_aggregates_marker():
    good = "缓冲交接保留状态语义"
    text = good + "，吞吐提升 80%，需要继续验证。其他合法分析仍然保留。"
    body = {"abstract": text, "needsReview": []}
    warnings = [
        {
            "path": "abstract",
            "context": text,
            "claim": "吞吐提升 80%",
            "sourceId": "p",
            "sourceIds": ["p"],
            "reasonCode": "numeric_binding_unverified",
        }
    ] * 37
    result = synthesis._retain_draft(body, warnings)
    assert good in result["abstract"] and "其他合法分析仍然保留" in result["abstract"]
    assert "80%" not in result["abstract"] and result["abstract"].count("待人工复核") == 1
    assert len(result["needsReview"]) == 1


def test_html_pdf_front_page_has_compact_summary_and_safe_markdown(tmp_path):
    from pypdf import PdfReader

    report = research_report()
    report["queryPlan"]["questions"][0]["text"] = report["researchQuestions"][0]
    report["papers"][0]["publishedAt"] = "2026-11-21T00:00:00Z"
    report["quality"] = {
        "status": "limited",
        "missingRequirements": ["source_traceability", "local_claim_review"],
        "reasonCodes": [],
    }
    report["needsReview"] = [
        {
            "sourceId": "p",
            "path": f"sections.{i}.paragraphs.0",
            "reason": "numeric_or_performance_claim_not_bound_to_read_excerpt",
        }
        for i in range(62)
    ]
    text = "作者说明摘录（未独立核验）\n### Method\n**Buffers** [source](https://example.org/pr)\n```python\nreplay()\n```\n<script>alert(1)</script>"
    # Both the summarized and author-excerpt branch use the shared formatter.
    pr = {
        "id": "pr-vllm-1",
        "repository": "vllm-project/vllm",
        "number": 1,
        "title": "Safe method",
        "url": "https://github.com/vllm-project/vllm/pull/1",
        "event": "updated",
        "eventAt": "2026-12-08T00:00:00Z",
        "state": "open",
        "updatedAt": "2026-12-08T00:00:00Z",
    }
    pr["summary"] = text
    report["pullRequests"] = [pr]
    report["prProgress"] = [{"sourceId": pr["id"], "status": "reviewed", "optimization": text}]
    report.pop("prCoverage")
    html = reports.html_report(report)
    front = html.split("<h2>摘要</h2>")[0]
    assert len(list(reports.reader_quality_lines(report))) == 3
    assert "来源可追溯性" in front and "局部声明核验" in front and "62 条待复核" in front
    assert "sections.61.paragraphs.0" not in front
    assert html.index("核验诊断附录</h2>") > html.index("<h2>摘要</h2>")
    assert "sections.61.paragraphs.0" in html
    assert "**Buffers**" not in html and "### Method" not in html and "```" not in html
    assert "[source](" not in html and "<script>" not in html
    assert "&lt;script&gt;" in html and "未独立核验" in html
    output = render_pdf(report, tmp_path / "report.pdf")
    document = PdfReader(output)
    first = document.pages[0].extract_text()
    entire = "\n".join(page.extract_text() for page in document.pages)
    assert "摘要" in first and "sections.0.paragraphs.0" not in first
    assert "sections.61.paragraphs.0" in entire and "核验诊断附录" in entire
    assert "**Buffers**" not in entire and "```" not in entire and "### Method" not in entire
    assert "replay()" in entire and "未独立核验" in entire


def test_completed_topic_budget_never_accepts_invalid_schema():
    class Result(BaseModel):
        value: int

    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda _: fixture.response({"value": "bad"})),
    ) as raw:
        budget = Budget("topic-test", max_tokens=1, preserve_completed=True)
        with pytest.raises(Exception, match="schema validation"):
            run_structured("research", "test", "test", Result, budget, client=raw, max_retries=0)
        assert raw.trace.records[0]["status"] == "validation_error"
        with pytest.raises(BudgetExceeded):
            budget.before_llm()


def test_long_question_diagnostics_cannot_expand_the_front_summary():
    report = {
        "queryPlan": {
            "questions": [{"id": f"q{i}", "text": "复杂研究问题" * 50} for i in range(4)]
        },
        "quality": {
            "status": "limited",
            "missingRequirements": [f"question:q{i}" for i in range(4)],
        },
        "needsReview": [{"path": f"sections.{i}.paragraphs.0"} for i in range(62)],
    }
    lines = list(reports.reader_quality_lines(report))
    assert len(lines) == 3 and sum(map(len, lines)) < 150
    assert "复杂研究问题" not in "".join(lines) and "62 条待复核" in lines[-1]
