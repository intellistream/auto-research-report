"""P2.9 GOLD_R5 replays; all transports are fake and every input is local."""

import json
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import test_topic_research_synthesis as fixture
from test_topic_engine_p27 import workflow

from sage_vllm_daily.agents import harness
from sage_vllm_daily.config import ModelConfig, ResearchStagePolicy
from sage_vllm_daily.lookup import arxiv
from sage_vllm_daily.topics import evidence_reading as reader
from sage_vllm_daily.topics import paper_fulltext, query, query_plan
from sage_vllm_daily.topics import research_synthesis as synthesis
from sage_vllm_daily.topics.model_budget import CountedModel, transport_retry_reserve
from sage_vllm_daily.topics.verification import Deadline

GOLD = json.loads(
    (Path(__file__).parent / "fixtures/topic_engine_p29_r5.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize(
    "row", GOLD["fragments"], ids=lambda r: r["query"] + r["path"] + r["fragment"][:8]
)
def test_all_fifteen_real_r5_fragments_leave_reader_prose(row):
    # Original final model field, with the actual R5 numeric withdrawal ledger.
    # This is not a fabricated reconstruction of a missing draft.
    body = {"abstract": row["original"]}
    warnings = [{**w, "path": "abstract"} for w in row["warnings"]]
    result = synthesis._retain_draft(body, warnings)
    assert row["fragment"].strip("。；") not in result["abstract"]
    assert result["needsReview"]


COMPLETE = [
    "在 DecodeOnly 重放时，掩码会切换为静态缓冲区。",
    "若主机更新次数没有下降，则只能报告未证实性能改善。",
    "针对该模型，系统在日志中确认捕获与 ACL 重放。",
    "另一方面，调度器保留独立的 decode 队列。",
    "系统直接消除空 CTA 的来源。",
    "缓存生命周期失配导致 delayed-free 块不释放。",
    "控制器以部分平均时延换取更低尾延迟。",
    "以及其他方法均需独立复现才能进行比较。",
    "Under load, the scheduler adapts.",
    "When replay begins, the mask switches to a static buffer.",
    "If the intervals overlap, we cannot claim an improvement.",
    "The controller trades mean latency for lower tail latency.",
    "The cache releases delayed blocks after completion.",
    "For this model, the logs confirm capture and replay.",
    "Meanwhile, the service preserves an independent decode queue.",
    "On this workload, requests accumulate.",
]


@pytest.mark.parametrize("text", COMPLETE)
def test_complete_chinese_and_english_survive_a_real_neighbor_withdrawal(text):
    removed = "作者报告吞吐提升 999%。"
    result = synthesis._retain_draft(
        {"abstract": removed + text},
        [
            {
                "path": "abstract",
                "claim": removed.strip("。"),
                "context": removed,
                "sourceIds": ["p"],
                "reasonCode": "numeric_binding_unverified",
            }
        ],
    )
    assert text in result["abstract"]


@pytest.mark.parametrize(
    "reference,prefix",
    [
        ("两组数字说明计算效率存在差异。", "吞吐为 10 requests/s，时延为 20 ms。"),
        ("该系统级数字不能单独归因于调度。", "吞吐为 10 requests/s。"),
        ("这些结果需要继续复现。", "测试结果显示队列已清空。"),
        ("该检查支持所述场景的一致性。", "一致性检查通过。"),
        ("而 elastic controller 未胜过它。", "固定策略仍是对照基线。"),
    ],
)
def test_matching_retained_antecedents_are_never_quarantined(reference, prefix):
    removed = "另一个未经验证的结果为 999 ms。"
    warning = {
        "path": "abstract",
        "claim": removed.strip("。"),
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    result = synthesis._retain_draft({"abstract": removed + prefix + reference}, [warning])
    assert reference in result["abstract"]


def test_anaphora_and_ambiguous_clauses_without_withdrawal_stay_non_destructive():
    text = "这些结果不是昇腾或 ACL Graph 收益。针对Qwen3模型。"
    result = synthesis._retain_draft(
        {"abstract": text},
        [
            {
                "path": "abstract",
                "claim": "不存在的主张",
                "sourceIds": ["p"],
                "reasonCode": "numeric_binding_unverified",
            }
        ],
    )
    assert text in result["abstract"]
    assert any(
        w.get("diagnosticCode") == "ambiguous_clause_needs_review" for w in result["needsReview"]
    )


@pytest.mark.parametrize("seconds", [0, -1, 0.5])
def test_exhausted_reading_child_is_a_controlled_budget_boundary(seconds):
    stage = harness.Budget("topic-evidence-reading", max_seconds=180, clock=lambda: 1000)
    stage._started = 1000 - 180 + seconds
    with pytest.raises(harness.BudgetExceeded):
        reader._ReadingBudget(stage, 64000)


def test_q2_reading_exhaustion_preserves_completed_batches(monkeypatch):
    now = [0.0]
    stage = harness.Budget(
        "topic-evidence-reading", max_seconds=180, max_tokens=320000, clock=lambda: now[0]
    )
    deadline = Deadline(600)
    monkeypatch.setattr(deadline, "budget", lambda *args: stage)
    papers = [
        {
            "id": f"p{i}",
            "title": "LLM inference graph capture",
            "summary": "The scheduler captures a static graph.",
            "relevanceScore": 10 - i,
        }
        for i in range(4)
    ]

    def complete(*args, **kwargs):
        now[0] = 181
        return SimpleNamespace(
            model_dump=lambda: {"readings": [fixture.reading(p) for p in papers[:3]]}
        )

    monkeypatch.setattr(reader, "run_structured", complete)
    readings = reader.read_evidence(
        papers, [], {"originalQuery": "LLM inference", "concepts": []}, SimpleNamespace(), deadline
    )
    assert [r["readStatus"] for r in readings] == ["read"] * 3 + ["failed"]
    assert readings[-1]["reasonCode"] == "reading_stage_budget_exhausted"
    assert all(r["excerpts"] for r in readings[:3])
    assert reader.validate_excerpt_bindings(readings, papers) == readings


def test_stage_routing_cannot_expand_parent_time_or_tokens():
    with harness.LLMClient(
        ModelConfig.for_report("opencode-go"),
        api_key="fixture",
        research_stage_policy=ResearchStagePolicy(),
        transport=httpx.MockTransport(lambda _: fixture.response({})),
    ) as client:
        stage = harness.Budget("topic-evidence-reading", max_seconds=0.1, max_tokens=1000)
        # Construct while valid, then consume its parent's shared resources.
        stage.max_seconds = 5
        child = reader._ReadingBudget(stage, 900)
        stage.tokens = 400
        model = CountedModel(client, Deadline(600))
        model.complete("research", [], child)
        assert child.max_seconds <= 5
        assert child.max_tokens <= 600
        stage._started -= 10
        with pytest.raises(harness.BudgetExceeded):
            model.complete("research", [], child)


@pytest.mark.parametrize(
    "kind,safe",
    [
        (httpx.ConnectError, True),
        (httpx.ConnectTimeout, True),
        (httpx.PoolTimeout, True),
        (httpx.ReadError, False),
        (httpx.ReadTimeout, False),
        (httpx.WriteError, False),
        (httpx.RemoteProtocolError, False),
    ],
)
def test_transport_retries_only_known_unsent_failures(kind, safe, monkeypatch):
    calls = []
    monkeypatch.setattr("sage_vllm_daily.topics.model_budget.time.sleep", lambda _: None)

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            raise kind("https://private.invalid Bearer private-key payload secret", request=request)
        return fixture.response({"ok": True})

    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="private-key",
        transport=httpx.MockTransport(respond),
    ) as client:
        counted = CountedModel(client, Deadline(600))
        if safe:
            counted.complete(
                "research", [], harness.Budget("topic-research-synthesis", max_tokens=96000)
            )
        else:
            with pytest.raises(harness.ModelTransportError) as error:
                counted.complete(
                    "research", [], harness.Budget("topic-research-synthesis", max_tokens=96000)
                )
            assert error.value.retry_safe is False
        assert len(calls) == (2 if safe else 1)
        record = client.trace.records[0]
        assert record["retry_safe"] is safe
        assert record["error_context"]["send_started"] is True
        assert record["error_context"]["frames"]
        assert "private.invalid" not in client.trace.to_jsonl()
        assert "payload secret" not in client.trace.to_jsonl()


@pytest.mark.parametrize("phase", ["build", "send", "iter_bytes", "close"])
def test_value_error_diagnostics_keep_safe_phase_and_do_not_retry(phase):
    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            if phase == "iter_bytes":
                raise ValueError("private payload secret")
            yield b"{}"

        def close(self):
            if phase == "close":
                raise ValueError("private payload secret")

    def respond(request):
        if phase == "send":
            raise ValueError("private payload secret")
        return httpx.Response(200, stream=BrokenStream())

    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(respond),
    ) as client:
        if phase == "build":

            def build(*args, **kwargs):
                raise ValueError("private payload secret")

            client._client.build_request = build
        counted = CountedModel(client, Deadline(600))
        with pytest.raises(harness.HarnessError) as error:
            counted.complete("research", [], harness.Budget("topic-research-synthesis"))
        context = error.value.error_context
        assert context["exception_type"] == "ValueError"
        assert context["phase"] == ("request_build" if phase == "build" else "transport")
        assert context["send_started"] is (phase != "build")
        assert context["body_started"] is (phase in {"iter_bytes", "close"})
        assert len(counted.attempts) == 1
        assert "payload secret" not in str(error.value) + client.trace.to_jsonl()
        assert error.value.__cause__ is not None


@pytest.mark.parametrize("output,limit", [(16384, 96000), (8192, 64000)])
def test_large_mixed_payload_admits_one_safe_retry(output, limit, monkeypatch):
    messages = [
        {
            "role": "user",
            "content": "English evidence and structured identifiers " * 2000 + "中文证据" * 5000,
        }
    ]
    reserve = transport_retry_reserve(messages, output)
    assert output < reserve < limit
    calls = []
    monkeypatch.setattr("sage_vllm_daily.topics.model_budget.time.sleep", lambda _: None)

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError("offline", request=request)
        return fixture.response({})

    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline", max_tokens=output),
        api_key="fixture",
        transport=httpx.MockTransport(respond),
    ) as client:
        counted = CountedModel(client, Deadline(600))
        counted.complete(
            "research", messages, harness.Budget("topic-research-synthesis", max_tokens=limit)
        )
        assert len(calls) == 2


def test_first_synthesis_failure_exports_verified_local_evidence(monkeypatch):
    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda _: httpx.Response(503)),
    ) as client:
        flow = workflow(client, seconds=600)
        paper = {
            "id": "paper",
            "title": "Prefill decode",
            "summary": fixture.SUMMARY,
            "url": "https://arxiv.org/abs/2611.00001v1",
            "evidenceLevel": "abstract",
            "publishedAt": "2026-12-01T00:00:00Z",
        }
        flow.papers = [paper]
        flow.plan = query_plan.build_query_plan("Prefill decode")
        monkeypatch.setattr(flow, "_run_pr", lambda: None)
        monkeypatch.setattr(
            query, "read_evidence", lambda *args, **kwargs: [fixture.reading(paper)]
        )
        result = flow.run()
        assert result["abstract"] and result["sections"]
        assert result["synthesisBoundary"] == "synthesis_unavailable"
        assert flow.research_synthesis["status"] == "unavailable"
        assert fixture.SUMMARY in result["sections"][0]["paragraphs"][1]
        assert len(flow.evidence_readings) == 1
        report = query._assemble_report(
            flow.query, 90, flow.coverage, flow.papers, [], result, receipts=flow.receipts()
        )
        assert report["synthesisStatus"] == "unavailable"
        assert report["sections"] and report["researchSynthesis"]["status"] == "unavailable"


NEGATIVE = [
    "SEGRA",
    "FlashProve-Next",
    "HyperDBDiag",
    "Generative Learning on Dynamic Text-Attributed Graphs",
    "Constraint Reasoning and Large Language Models Join Forces",
    "LongStraw",
]
POSITIVE = ["Sangam", "BlockServe", "AgentCompile", "Lightning Context Parallel", "SpliceLeak"]


@pytest.mark.parametrize("name", NEGATIVE + POSITIVE)
def test_real_q3_domain_candidates_and_reading_admission(name):
    paper = next(
        p
        for p in GOLD["papers"]
        if name.casefold() in (p["title"] + " " + p.get("abstract", "")).casefold()
    )
    raw_plan = GOLD["plan"] if name in NEGATIVE else GOLD["positivePlan"]
    plan = query_plan.QueryPlanV1.model_validate(raw_plan)
    score = query._paper_relevance(paper, plan)
    admitted = reader._select_sources([paper], [], raw_plan, [])
    if name in NEGATIVE:
        assert score == 0 and not admitted
    else:
        assert score > 0 and admitted


def test_explicit_outside_limitations_cannot_take_a_full_text_slot():
    paper = {
        "id": "p",
        "title": "A general system",
        "fullText": "method",
        "limitations": ["This is unrelated to LLM inference systems."],
    }
    assert not reader._select_sources([paper], [], GOLD["plan"], [])


def parse_html(title, heading, *, version="v1", head=None, normalizer=True):
    body = f"<html><head><title>{head or title}</title></head><body>arXiv:2611.00001{version}<article>{heading}<section id='S1'><h2>Method</h2><p>The system captures static execution graphs.</p></section></article></body></html>".encode()
    return arxiv.parse_fixed_version_source(
        body,
        arxiv_id="2611.00001",
        version="v1",
        title=title,
        format="html",
        deadline=time.monotonic() + 10,
        title_normalizer=paper_fulltext.normalize_paper_title if normalizer else None,
    )


@pytest.mark.parametrize(
    "title,heading",
    [
        (
            "RoCoKV: Robust KV Cache",
            "<h1 class='ltx_title_document'><span>RoCoKV:</span><span>Robust</span><br><span>KV Cache</span></h1>",
        ),
        (
            "CPU-GPU hybrid inference",
            "<h1 class='ltx_title_document'>CPU–GPU hybrid<span class='ltx_note'>OSDI acknowledgement and thanks</span> inference</h1>",
        ),
        (
            "CPU-GPU hybrid inference",
            "<h1 class='ltx_title_document'>CPU—GPU\n hybrid inference</h1>",
        ),
        (
            "Graph m2 replay",
            "<h1 class='ltx_title_document'><span>Graph</span><math><mi>m</mi><mn>2</mn></math><span>replay</span></h1>",
        ),
        ("Robust graph replay", "<div class='document-title'>Robust<br>graph replay</div>"),
    ],
)
def test_topic_html_inline_math_dashes_notes_and_document_title(title, heading):
    items, parser = parse_html(title, heading)
    assert items
    assert any(row["difference"] == "match" for row in parser["titleDiagnostics"])


@pytest.mark.parametrize(
    "heading,version",
    [
        ("<h1>Wrong paper</h1>", "v1"),
        ("<h1 class='ltx_title_document'>Robust graph replay</h1>", "v2"),
        ("<h1>Not found</h1>", "v1"),
        ("<title>Robust graph replay</title><h2>1Introduction</h2>", "v1"),
        ("<h1 class='ltx_title_document'>Wrong paper</h1><h1>Robust graph replay</h1>", "v1"),
    ],
)
def test_html_identity_safety_rejects_metadata_wrong_paper_version_and_error_page(heading, version):
    with pytest.raises(arxiv.ArxivSourceIntegrityError):
        parse_html("Robust graph replay", heading, version=version)


def test_shared_html_default_keeps_exact_typography_policy():
    with pytest.raises(arxiv.ArxivSourceIntegrityError):
        parse_html(
            "RoCoKV: Robust KV Cache",
            "<h1><span>RoCoKV:</span><span>Robust</span><span>KV Cache</span></h1>",
            normalizer=False,
        )


@pytest.mark.parametrize(
    "text,expected",
    [
        ("sparse_mode=3 selects a static mask.", "pr-vllm-ascend-25324"),
        ("3", None),
        ("unrelated_value=3", None),
    ],
)
def test_small_integer_binding_requires_a_unique_technical_entity(text, expected):
    excerpts = [
        {"sourceId": "pr-vllm-ascend-25324", "text": "sparse_mode=3 selects a static mask."},
        {"sourceId": "pr-vllm-ascend-25346", "text": "The KV cache has 3 blocks."},
    ]
    numbers = [(n.value, n.unit) for n in synthesis._numbers(text, measurements=True)]
    assert synthesis._matched_numeric_source(text, text, excerpts, numbers) == expected
    if expected:
        excerpts.append({**excerpts[0], "sourceId": "another"})
        assert synthesis._matched_numeric_source(text, text, excerpts, numbers) is None


def test_repair_history_is_append_only_and_current_diagnostics_are_revision_snapshots():
    flow = workflow(None)
    diag = {"sourceId": "pr-37190", "field": "optimization", "code": "numeric_claim_unbound"}
    flow.pr_revision = 1
    flow._set_pr_diagnostics([diag, diag])
    first = deepcopy(flow.repair_history)
    assert len(flow.current_diagnostics) == len(first) == 1
    flow.pr_revision = 2
    flow._set_pr_diagnostics([diag, {**diag, "field": "problem"}])
    assert len(flow.current_diagnostics) == 2
    assert flow.repair_history[:1] == first
    flow._set_pr_diagnostics([])
    receipt = flow._pr_review_receipt()
    assert receipt["currentDiagnostics"] == [] and not receipt["diagnostics"]
    assert sum(row["resolved"] for row in receipt["repairHistory"]) == 2
    flow.pr_revision = 3
    flow._set_pr_diagnostics([diag])
    assert len(flow.current_diagnostics) == 1


def pr_item(number, title="ACL Graph capture replay"):
    return {
        "number": number,
        "repository_url": "https://api.github.com/repos/vllm-project/vllm-ascend",
        "title": title,
        "body": "Optimize ACL Graph mask and DecodeOnly replay.",
        "state": "open",
        "created_at": "2026-11-02T00:00:00Z",
        "updated_at": "2026-12-01T00:00:00Z",
        "pull_request": {"html_url": f"https://github.com/vllm-project/vllm-ascend/pull/{number}"},
    }


@pytest.mark.parametrize("limited", [False, True])
def test_pr_relevance_and_recent_strata_share_the_fixed_request_and_candidate_caps(limited):
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 2 and limited:
            return httpx.Response(
                403,
                headers={"x-ratelimit-remaining": "0"},
                json={"message": "API rate limit exceeded"},
            )
        items = [pr_item(n, "ACL Graph graph optimization") for n in range(100, 124)]
        if not request.url.params.get("sort"):
            items[0] = pr_item(25324, "ACL Graph mask DecodeOnly replay core")
        return httpx.Response(
            200, json={"total_count": 1411, "incomplete_results": False, "items": items}
        )

    budget = query.RetrievalBudget(max_http=2)
    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        rows, coverage = query._search_prs(
            client,
            "vllm-project/vllm-ascend",
            ["ACL Graph"],
            now - timedelta(days=90),
            now,
            None,
            budget=budget,
            query_plan=query_plan.build_query_plan("ACL Graph mask DecodeOnly replay"),
        )
    assert len(calls) == 2 and len(rows) <= 24
    assert len({r["workId"] for r in rows}) == len(rows)
    assert any(r["number"] == 25324 for r in rows)
    assert "sort" not in calls[0].url.params and calls[1].url.params["sort"] == "updated"
    if limited:
        assert coverage["status"] == "limited" and "率限" in coverage["note"]
        assert budget.blocked_reason == "github_rate_limited"


def test_explicit_pr_lookup_uses_existing_quota_and_retains_named_identity():
    calls = []

    def respond(request):
        calls.append(request)
        assert request.url.path == "/repos/vllm-project/vllm-ascend/pulls/25324"
        item = pr_item(25324, "A named mask correction")
        return httpx.Response(
            200,
            json={
                **item,
                "html_url": item["pull_request"]["html_url"],
                "base": {"repo": {"full_name": "vllm-project/vllm-ascend"}},
            },
        )

    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        rows, _ = query._search_prs(
            client,
            "vllm-project/vllm-ascend",
            ["ACL Graph"],
            now - timedelta(days=90),
            now,
            None,
            budget=query.RetrievalBudget(max_http=1),
            query_plan=query_plan.build_query_plan("inspect #25324"),
        )
    assert len(calls) == 1 and rows[0]["number"] == 25324


def test_r5_actual_sparse_mode_warning_cannot_bind_to_kv_length_pr():
    replay = GOLD["bindingReplay"]
    ids = [p["id"] for p in replay["sources"]]
    body = {
        "abstract": replay["claim"] + "。",
        "abstractSourceIds": ids,
        "researchQuestions": ["掩码与 KV 长度如何区分？"],
        "sections": [
            {"title": "证据范围", "paragraphs": ["本次仅阅读 PR 作者描述。"], "sourceIds": ids}
        ],
        "taxonomy": [],
        "gaps": [],
    }
    _, warnings = synthesis._research_bindings(body, replay["readings"], [], replay["sources"])
    warning = next(w for w in warnings if "sparse_mode=3" in w["claim"])
    assert warning["matchedSourceId"] in {None, "pr-vllm-ascend-25324"}
    assert warning["matchedSourceId"] != "pr-vllm-ascend-25346"


def test_generic_mask_overlap_cannot_replace_a_named_configuration_identifier():
    text = "mask uses sparse_mode=3"
    numbers = [(n.value, n.unit) for n in synthesis._numbers(text, measurements=True)]
    excerpts = [{"sourceId": "wrong", "text": "mask uses another_mode=3"}]
    assert synthesis._matched_numeric_source(text, text, excerpts, numbers) is None


def test_connect_error_after_request_headers_is_not_safe_to_repeat(monkeypatch):
    calls, sleeps = [], []
    monkeypatch.setattr("sage_vllm_daily.topics.model_budget.time.sleep", sleeps.append)

    def respond(request):
        calls.append(request)
        request.extensions["trace"]("http11.send_request_headers.started", {})
        raise httpx.ConnectError("misclassified disconnect after send", request=request)

    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(respond),
    ) as client:
        with pytest.raises(harness.ModelTransportError) as error:
            CountedModel(client, Deadline(600)).complete(
                "research", [], harness.Budget("topic-research-synthesis")
            )
        assert not error.value.retry_safe
    assert len(calls) == 1 and not sleeps


@pytest.mark.parametrize("source_id", ["37190", "24918", "24290", "25096"])
def test_supported_pr_review_resolves_current_numeric_diagnostic(source_id, monkeypatch):
    flow = workflow(None)
    diag = {"sourceId": source_id, "field": "optimization", "code": "numeric_claim_unbound"}
    flow.pr_revision = 1
    flow._set_pr_diagnostics([diag, diag])
    result = {
        "approved": True,
        "issues": [],
        "gapAssessments": [],
        "prAssessments": [
            {"sourceId": source_id, "verdict": "supported", "relevanceSupported": True}
        ],
    }
    monkeypatch.setattr(query, "review_candidate", lambda *args, **kwargs: deepcopy(result))
    flow._review({"gaps": [], "sections": [], "references": []})
    assert not flow.current_diagnostics
    assert len(flow.repair_history) == 2 and flow.repair_history[-1]["resolved"]


def test_pr_reviewed_material_alone_produces_an_honest_fallback():
    source = {
        "id": "pr",
        "title": "Graph capture",
        "summary": "Capture uses a static buffer.",
        "repository": "vllm-project/vllm-ascend",
        "url": "https://github.com/vllm-project/vllm-ascend/pull/1",
        "evidenceLevel": "PR description",
    }
    review = {
        "prAssessments": [{"sourceId": "pr", "verdict": "supported", "relevanceSupported": True}]
    }
    body = synthesis.verified_evidence_fallback(
        {"questions": [{"text": "如何捕获？"}]}, [], [], [source], review
    )
    assert body["sections"] and body["synthesisBoundary"] == "synthesis_unavailable"
    assert source["summary"] in body["sections"][0]["paragraphs"][1]
    assert synthesis.verified_evidence_fallback({}, [], [], [source], {}) is None


def test_post_read_outside_limitations_downgrade_full_text_without_consuming_a_slot(monkeypatch):
    paper = {
        "id": "p",
        "title": "LLM systems background",
        "summary": "A system background.",
        "fullText": "A property graph question answering application.",
    }
    row = {
        "sourceId": "p",
        "readStatus": "read",
        "readDepth": "full_text_sections",
        "relevance": "background",
        "excerpts": [
            {
                "field": "fullText",
                "start": 0,
                "end": len(paper["fullText"]),
                "text": paper["fullText"],
            }
        ],
        "limitations": ["This work is unrelated to LLM inference systems."],
    }
    monkeypatch.setattr(
        reader,
        "run_structured",
        lambda *args, **kwargs: SimpleNamespace(model_dump=lambda: {"readings": [row]}),
    )
    result = reader.read_evidence([paper], [], GOLD["plan"], SimpleNamespace(), Deadline(600))
    assert result[0]["readStatus"] == "failed" and not result[0]["excerpts"]
    assert result[0]["reasonCode"] == "paper_outside_inference_systems"
    assert reader.validate_excerpt_bindings(result, [paper]) == result


def test_five_older_core_prs_survive_recent_miscellaneous_candidates():
    core = [25324, 25346, 23825, 24290, 25096]
    calls = []

    def respond(request):
        calls.append(request)
        items = [pr_item(n, "ACL Graph mask DecodeOnly replay") for n in core] + [
            pr_item(n, "ACL Graph maintenance") for n in range(100, 119)
        ]
        if request.url.params.get("sort"):
            items = [pr_item(n, "ACL Graph maintenance") for n in range(200, 224)]
        return httpx.Response(
            200, json={"total_count": 1411, "incomplete_results": False, "items": items}
        )

    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        rows, _ = query._search_prs(
            client,
            "vllm-project/vllm-ascend",
            ["ACL Graph"],
            now - timedelta(days=90),
            now,
            "",
            budget=query.RetrievalBudget(max_http=2),
            query_plan=query_plan.build_query_plan("ACL Graph mask DecodeOnly replay"),
        )
    assert set(core) <= {r["number"] for r in rows}
    assert len(calls) == 2 and len(rows) == 24


def test_reading_budget_constructor_uses_one_positive_clock_snapshot():
    class AdvancingStage(harness.Budget):
        reads = 0

        @property
        def remaining_seconds(self):
            self.reads += 1
            return 1 if self.reads == 1 else 0

    stage = AdvancingStage("topic-evidence-reading", max_tokens=1000)
    child = reader._ReadingBudget(stage, 2000)
    assert child.max_seconds == 1 and child.max_tokens == 1000
    assert stage.reads == 1
