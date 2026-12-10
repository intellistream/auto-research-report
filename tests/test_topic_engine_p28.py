"""GOLD_R4 regressions, entirely offline; transport fixtures never send to a host."""

import json
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from html import escape
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest
import test_topic_p2b_synthesis_and_budget as p2b
import test_topic_research_synthesis as fixture
from test_topic_engine_p27 import workflow
from test_topic_research_quality import research_report

from sage_vllm_daily.agents import harness
from sage_vllm_daily.config import ModelConfig, ResearchStagePolicy
from sage_vllm_daily.lookup import arxiv
from sage_vllm_daily.topics import evidence_reading as reader
from sage_vllm_daily.topics import paper_fulltext, quality, query, query_plan, reports
from sage_vllm_daily.topics import research_synthesis as synthesis
from sage_vllm_daily.topics.model_budget import CountedModel, transport_retry_reserve
from sage_vllm_daily.topics.verification import Deadline

GOLD = json.loads(
    (Path(__file__).parent / "fixtures/topic_engine_p28_r4.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("byte_count", [40000, 55000, 70000])
@pytest.mark.parametrize("recovers", [False, True])
def test_realistic_chinese_retry_reserve_admits_exactly_one_retry(
    byte_count, recovers, monkeypatch
):
    messages = [{"role": "user", "content": "中文综合证据" * (byte_count // 18)}]
    assert (
        byte_count - 40 < len(json.dumps(messages, ensure_ascii=False).encode()) < byte_count + 60
    )
    reserve = transport_retry_reserve(messages, 16384)
    assert 2 * 16384 < reserve < 96000
    calls, sleeps = [], []
    monkeypatch.setattr("sage_vllm_daily.topics.model_budget.time.sleep", sleeps.append)

    def respond(request):
        calls.append(request)
        if len(calls) == 1 or not recovers:
            raise httpx.RemoteProtocolError("offline disconnection", request=request)
        return fixture.response({"answer": "修补成功"})

    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline", max_tokens=16384),
        api_key="fixture",
        transport=httpx.MockTransport(respond),
    ) as client:
        flow = workflow(client, seconds=1800)
        budget = harness.Budget("topic-research-local-repair", max_seconds=240, max_tokens=96000)
        if recovers:
            assert (
                json.loads(flow.model.complete("research", messages, budget).message["content"])[
                    "answer"
                ]
                == "修补成功"
            )
        else:
            with pytest.raises(harness.ModelTransportError):
                flow.model.complete("research", messages, budget)
        assert len(calls) == len(flow.model.attempts) == 2
        assert sleeps == [0.25]
        records = flow.receipts()["researchProcess"]["modelCalls"]
        failed = [row for row in records if row["status"] == "remote_protocol_error"]
        assert len(failed) == (1 if recovers else 2)
        assert all(row["usage_unknown"] and row["tokens"] is None for row in failed)
        assert not any(row["status"] == "budget_exceeded" for row in records)


@pytest.mark.parametrize("stage_policy", [False, True])
def test_slow_draft_gets_fresh_repair_window_and_large_chinese_patch_recovers(
    stage_policy, monkeypatch
):
    paper, draft, plan = p2b.draft_fixture()
    paper["summary"] = "背景" * 2200 + "。" + paper["summary"]
    deadline, budgets, calls = Deadline(1800), [], []
    monkeypatch.setattr("sage_vllm_daily.topics.model_budget.time.sleep", lambda _: None)

    class RecordedModel(CountedModel):
        def _complete(self, role, messages, budget, **kwargs):
            budgets.append(budget)
            return super()._complete(role, messages, budget, **kwargs)

    def respond(request):
        wire, payload = fixture.unpack(request)
        calls.append((wire, payload))
        if len(calls) == 1:
            budgets[-1]._started -= 205
            deadline.expires -= 205
            return fixture.response(draft)
        assert budgets[-1] is not budgets[0]
        assert budgets[-1].remaining_seconds > 220
        assert deadline.remaining < 1600
        message_bytes = len(json.dumps(wire["messages"], ensure_ascii=False).encode())
        assert 40000 <= message_bytes <= 70000
        assert transport_retry_reserve(wire["messages"], 16384) < 96000
        if len(calls) == 2:
            raise httpx.RemoteProtocolError("offline", request=request)
        return fixture.response(
            {"repairs": [{"path": "sections.1.paragraphs.1", "text": "在 A100 上，吞吐提升 20%。"}]}
        )

    config = (
        ModelConfig.for_report("opencode-go")
        if stage_policy
        else ModelConfig(base_url="https://offline.invalid/v1", model="offline", max_tokens=16384)
    )
    with harness.LLMClient(
        config,
        api_key="fixture",
        research_stage_policy=ResearchStagePolicy() if stage_policy else None,
        transport=httpx.MockTransport(respond),
    ) as client:
        counted = RecordedModel(client, deadline)
        result = synthesis.synthesize_research(
            plan, [fixture.reading(paper)], [paper], [], {}, counted, deadline
        )
        assert len(calls) == 3
        assert [row["stage"] for row in counted.attempts] == [
            "topic-research-synthesis",
            "topic-research-local-repair",
            "topic-research-local-repair",
        ]
        assert budgets[1] is budgets[2] and budgets[0].card_id == "topic-research-synthesis"
        assert result["sections"][1]["paragraphs"][1] == "在 A100 上，吞吐提升 20%。"
        assert not result.get("needsReview")


@pytest.mark.parametrize(
    "limit", ["tokens", "stage_time", "query_time", "request_deadline", "attempts"]
)
def test_large_prompt_true_shortfalls_do_not_retry(limit, monkeypatch):
    calls, sleeps = [], []
    monkeypatch.setattr("sage_vllm_daily.topics.model_budget.time.sleep", sleeps.append)
    messages = [{"role": "user", "content": "中文" * 9000}]

    def respond(request):
        calls.append(request)
        raise httpx.RemoteProtocolError("offline", request=request)

    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline", max_tokens=16384),
        api_key="fixture",
        transport=httpx.MockTransport(respond),
    ) as client:
        counted = CountedModel(
            client,
            Deadline(1 if limit == "query_time" else 1800),
            max_attempts=1 if limit == "attempts" else 10,
        )
        budget = harness.Budget(
            "topic-research-local-repair",
            max_seconds=1 if limit == "stage_time" else 240,
            max_tokens=transport_retry_reserve(messages, 16384) - 1 if limit == "tokens" else 96000,
        )
        kwargs = {"deadline": time.monotonic() + 0.5} if limit == "request_deadline" else {}
        with pytest.raises(harness.ModelTransportError):
            counted.complete("research", messages, budget, **kwargs)
        assert len(calls) == 1 and not sleeps


FAITHFUL_KAIROS = (
    "在突发重尾负载下，在生产风格 A100 集群（2P2D）上，prefill 执行只占 P95 TTFT 的 2–23%。"
)


def supported(text, source):
    return all(
        synthesis._supported_claim(part, context, source)
        for part, context in synthesis._claims(text)
        if synthesis._requires_measurement_binding(part, context, path="abstract")
    )


def test_kairos_exact_read_sentence_accepts_complete_cross_language_conditions():
    assert supported(FAITHFUL_KAIROS, GOLD["kairos"])


@pytest.mark.parametrize(
    "before,after",
    [
        ("A100", "H100"),
        ("2P2D", "4P2D"),
        ("P95", "P99"),
        ("2–23%", "2–80%"),
        ("2–23%", "2–23 ms"),
        ("TTFT", "TPOT"),
        ("突发", "平稳"),
        ("重尾", ""),
        ("生产风格", ""),
        ("只占", "提升"),
    ],
)
def test_kairos_forged_values_metrics_hardware_and_workload_still_fail(before, after):
    assert not supported(FAITHFUL_KAIROS.replace(before, after), GOLD["kairos"])


@pytest.mark.parametrize(
    "source,claim",
    [
        ("In general, throughput increases 20%.", "吞吐提升 20%。"),
        ("In this paper, throughput increases 20%.", "吞吐提升 20%。"),
        ("Under bursty workloads, throughput increases 20%.", "突发负载下，吞吐提升 20%。"),
        ("With caching enabled, throughput increases 20%.", "启用缓存时，吞吐提升 20%。"),
        (
            "Under long-context workloads, throughput increases 20%.",
            "长上下文负载下，吞吐提升 20%。",
        ),
        ("Under high concurrency, throughput increases 20%.", "高并发下，吞吐提升 20%。"),
        ("On Ascend, throughput increases 20%.", "在昇腾上，吞吐提升 20%。"),
        ("On NPU, throughput increases 20%.", "在神经网络处理器上，吞吐提升 20%。"),
        (
            "At sequence length 4096, throughput increases 20%.",
            "序列长度为 4096 时，吞吐提升 20%。",
        ),
    ],
)
def test_bounded_condition_aliases_accept_translations(source, claim):
    assert supported(claim, {"text": source, "context": source})


@pytest.mark.parametrize(
    "source,claim",
    [
        ("With a proprietary scheduler, throughput increases 20%.", "吞吐提升 20%。"),
        ("Only when caching is enabled, throughput increases 20%.", "吞吐提升 20%。"),
        ("With caching disabled, throughput increases 20%.", "启用缓存时，吞吐提升 20%。"),
        (
            "Under long-context workloads, throughput increases 20%.",
            "短上下文负载下，吞吐提升 20%。",
        ),
        ("Latency decreases 20%.", "时延提升 20%。"),
    ],
)
def test_unknown_or_dropped_conditions_and_reversed_direction_fail(source, claim):
    assert not supported(claim, {"text": source, "context": source})


def test_multi_source_warning_has_actual_metric_candidate_not_first_citation():
    paper, draft, _ = p2b.draft_fixture()
    other = {"id": "semi-pd", "summary": "A separate mechanism describes KV transfer."}
    draft["abstractSourceIds"] = [other["id"], paper["id"]]
    draft["abstract"] = "在 H100 上，吞吐提升 20%。"
    _, warnings = synthesis._research_bindings(
        draft, [fixture.reading(other), fixture.reading(paper)], [other, paper]
    )
    warning = next(row for row in warnings if row["path"] == "abstract")
    assert warning["sourceIds"] == [other["id"], paper["id"]]
    assert warning["matchedSourceId"] == warning["sourceId"] == paper["id"]
    fabricated = next(row for row in warnings if row["path"] != "abstract")
    assert fabricated["sourceId"] == fabricated["matchedSourceId"] == ""


def test_revision_reconciles_resolved_and_deleted_warning_paths():
    paper, draft, plan = p2b.draft_fixture()
    previous = deepcopy(draft)
    previous["needsReview"] = [
        {
            "path": path,
            "sourceIds": [paper["id"]],
            "reasonCode": "numeric_binding_unverified",
            "claim": "吞吐提升 80%",
        }
        for path in ("sections.1.paragraphs.1", "sections.4.paragraphs.3")
    ]
    draft["sections"][1]["paragraphs"][1] = "在 A100 上，吞吐提升 20%。"
    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda _: fixture.response(draft)),
    ) as client:
        result = synthesis.synthesize_research(
            plan,
            [fixture.reading(paper)],
            [paper],
            [],
            {},
            client,
            Deadline(1800),
            previous=previous,
        )
    assert not result.get("needsReview")


@pytest.mark.parametrize("repaired", [False, True])
def test_publication_reconciles_revision_checklist_and_translates_gap_paths(repaired, monkeypatch):
    paper = {
        "id": fixture.PAPER_ID,
        "title": "KV cache",
        "summary": fixture.SUMMARY,
        "url": "https://arxiv.org/abs/2611.00001v1",
        "publishedAt": "2026-12-09T00:00:00Z",
        "evidenceLevel": "Abstract only",
    }
    pr = {
        "id": fixture.PR_ID,
        "title": "KV cache handoff",
        "summary": "Buffer handoff.",
        "repository": "vllm-project/vllm",
        "url": "https://github.com/vllm-project/vllm/pull/701",
        "createdAt": "2026-12-09T00:00:00Z",
        "evidenceLevel": "Author description",
    }
    gap = {
        "title": "Evidence boundary",
        "observation": "The mechanism needs independent validation.",
        "question": "Can the mechanism generalize?",
        "validation": "待执行验证计划：固定模型并比较。",
        "sourceIds": [paper["id"]],
    }
    current = {
        "path": "gaps.0.observation",
        "field": "gaps.0.observation",
        "section": "gaps.0",
        "reasonCode": "numeric_binding_unverified",
        "sourceIds": [paper["id"]],
        "claim": "Withdrawn result.",
    }
    drafts, reviews = [], []

    def draft(plan, *args, **kwargs):
        result = fixture.body(plan)
        result["gaps"] = [deepcopy(gap)]
        if not repaired or not drafts:
            result["needsReview"] = [deepcopy(current)]
        drafts.append(result)
        return result

    def review(*args, **kwargs):
        approved = repaired and bool(reviews)
        result = {
            "status": "approved" if approved else "needs_revision",
            "approved": approved,
            "issues": [],
        }
        reviews.append(result)
        return result

    monkeypatch.setattr(
        query, "read_evidence", lambda *a, **k: [fixture.reading(paper), fixture.reading(pr)]
    )
    monkeypatch.setattr(query, "synthesize_research", draft)
    monkeypatch.setattr(query, "review_research", review)
    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda _: pytest.fail("No model call needed")),
    ) as client:
        flow = workflow(client, seconds=1800)
        flow.papers, flow.pull_requests = [paper], [pr]
        monkeypatch.setattr(
            flow,
            "_run_pr",
            lambda: {
                "gaps": [deepcopy(gap)],
                "needsReview": [{**current, "path": "sections.9.paragraphs.3"}],
            },
        )
        published = flow.run()
    assert len(drafts) == len(reviews) == 2
    assert len(published["gaps"]) == 2
    assert all(row["path"] != "sections.9.paragraphs.3" for row in published.get("needsReview", []))
    if repaired:
        assert not published.get("needsReview")
    else:
        warning = published["needsReview"][0]
        assert warning["path"] == warning["field"] == "gaps.1.observation"
        assert warning["section"] == "gaps.1"
        assert synthesis._get_text(published, warning["path"]) == gap["observation"]
        assert drafts[-1]["needsReview"][0]["path"] == "gaps.0.observation"


@pytest.mark.parametrize(
    "fault",
    [
        "unknown_source",
        "duplicate_source",
        "section",
        "duplicate_section",
        "uncovered_source",
        "missing",
        "duplicate",
        "unknown_id",
        "issue",
    ],
)
def test_review_binding_error_is_per_item_and_keeps_other_question_coverage(fault):
    report = research_report()
    paper = report["papers"][0]
    plan = report["queryPlan"]
    plan["questions"] = [{"id": f"q{i}", "text": f"问题 {i}？"} for i in range(4)]
    candidate = {
        key: report[key]
        for key in ("abstract", "abstractSourceIds", "sections", "taxonomy", "gaps")
    }
    candidate["researchQuestions"] = [row["text"] for row in plan["questions"]]
    template = {
        "verdict": "supported",
        "reason": "所选章节有直接证据。",
        "sourceIds": [paper["id"]],
        "sectionIndexes": [0],
    }
    review = {
        "approved": True,
        "questionAssessments": [
            {**deepcopy(template), "questionId": q["id"]} for q in plan["questions"]
        ],
        "requirementAssessments": [
            {**deepcopy(template), "requirementId": key} for key in plan["requestedOutputs"]
        ],
        "issues": [],
    }
    bad = review["questionAssessments"][0]
    if fault == "unknown_source":
        bad["sourceIds"] = ["private/unread-source"]
    if fault == "duplicate_source":
        bad["sourceIds"] *= 2
    if fault == "section":
        bad["sectionIndexes"] = [99]
    if fault == "duplicate_section":
        bad["sectionIndexes"] *= 2
    if fault == "uncovered_source":
        bad["sourceIds"] = []
    if fault == "missing":
        review["questionAssessments"].pop(0)
    if fault == "duplicate":
        review["questionAssessments"][0] = deepcopy(review["questionAssessments"][1])
    if fault == "unknown_id":
        bad["questionId"] = "private-question"
    if fault == "issue":
        review["issues"] = [
            {
                "kind": "citation_error",
                "claim": "局部引文",
                "reason": "待核",
                "sourceIds": ["private/unread-source"],
            }
        ]
    # The fixture's second source is optional PR author material; this replay
    # binds the body and all assessments solely to the actually read paper.
    for section in candidate["sections"]:
        section["sourceIds"] = [paper["id"]]
        section.pop("questionIds", None)
    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda _: fixture.response(review)),
    ) as client:
        result = synthesis.review_research(
            plan, candidate, [fixture.reading(paper)], [paper], [], client, Deadline(1800)
        )
    assert result["status"] == "needs_revision" and not result["approved"]
    assert result["bindingErrors"] and "private" not in json.dumps(result["bindingErrors"])
    kept = [row for row in result["questionAssessments"] if row["verdict"] == "supported"]
    assert len(kept) == (2 if fault == "duplicate" else 4 if fault == "issue" else 3)
    report.update(candidate)
    report["evidenceReadings"] = [fixture.reading(paper)]
    report["researchSynthesis"] = {"status": "needs_revision", "review": result}
    assessed = quality.evaluate_research_quality(report)
    assert sum(row["status"] == "answered" for row in assessed["questionCoverage"]) == len(kept)


@pytest.mark.parametrize(
    "row", GOLD["damagedFields"], ids=lambda row: row["queryId"] + row["path"] + row["text"][:10]
)
def test_every_real_r4_fragment_is_quarantined_as_a_complete_sentence(row):
    fragment = row["text"].strip("；")
    if fragment[-1] not in "。.!?！？":
        fragment += "。"
    # The preserved outputs are replayed literally; this does not pretend an
    # unavailable original model draft has been recovered.
    text = fragment + "证据范围需要单独核查。"
    warning = {
        "path": "abstract",
        "claim": "已撤回的结果",
        "context": text,
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    result = synthesis._retain_draft({"abstract": text}, [warning])
    assert row["text"].strip("；。") not in result["abstract"]
    assert "证据范围需要单独核查。" in result["abstract"]
    assert result["needsReview"] and result["abstract"].count("待人工复核") <= 1


@pytest.mark.parametrize(
    "row", GOLD["damagedFields"], ids=lambda row: row["queryId"] + row["path"] + row["text"][:10]
)
def test_real_r4_complete_paragraphs_do_not_hide_fragments_behind_valid_sentences(row):
    warning = {
        "path": "abstract",
        "claim": "已撤回的结果",
        "context": row["paragraph"],
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    result = synthesis._retain_draft({"abstract": row["paragraph"]}, [warning])
    assert row["text"].strip("；。") not in result["abstract"]
    assert result["needsReview"]


@pytest.mark.parametrize(
    "text,claims",
    [
        (
            "作者报告，在服务 DeepSeek 系列模型时，平均延迟降低 20%；在 Llama 系列模型上按 SLO attainment 评价时，请求数提升 30%。",
            ["平均延迟降低 20%", "请求数提升 30%"],
        ),
        (
            "统一或混合部署中，优先 prefill 提高吞吐，但会显著恶化运行中请求的 TPOT。",
            ["优先 prefill 提高吞吐"],
        ),
        ("脚本修复后，吞吐提升 80%。该数字需要核查。", ["吞吐提升 80%"]),
        (
            "混合流量下，吞吐提升 80%；长上下文流量下，吞吐提升 90%。",
            ["吞吐提升 80%", "吞吐提升 90%"],
        ),
    ],
)
def test_reconstructed_failed_results_leave_no_conditions_or_dangling_references(text, claims):
    safe = "相邻机制仍需独立验证。"
    warnings = [
        {
            "path": "abstract",
            "claim": claim,
            "context": text,
            "sourceIds": ["p"],
            "reasonCode": "numeric_binding_unverified",
        }
        for claim in claims
    ]
    result = synthesis._retain_draft({"abstract": text + safe}, warnings)
    assert result["abstract"] == safe + "待人工复核。"


def test_retained_numbers_can_still_have_a_legitimate_reference_and_prose_has_no_dense_markers():
    body = {
        "abstract": "来源有限。",
        "sections": [{"paragraphs": ["吞吐提升 20%。该数字仅属于本场景。错误提升 80%。"]}],
    }
    warnings = [
        {
            "path": "sections.0.paragraphs.0",
            "claim": "错误提升 80%",
            "context": "错误提升 80%",
            "sourceIds": ["p"],
            "reasonCode": "numeric_binding_unverified",
        }
    ]
    result = synthesis._retain_draft(body, warnings)
    assert result["sections"][0]["paragraphs"] == ["吞吐提升 20%。该数字仅属于本场景。"]


@pytest.mark.parametrize("row", GOLD["titles"], ids=lambda row: row["id"])
@pytest.mark.parametrize("format", ["html", "pdf"])
def test_real_paper_title_typography_matches_without_changing_evidence(row, format, monkeypatch):
    title, base = row["title"], row["id"].removeprefix("arxiv-")
    rendered = title.replace("--", "—").replace(":", ":\n").upper()
    stamp = f"arXiv: {base}v1"
    text = "Method: original evidence stays byte exact."
    if format == "html":
        body = f"<html><head><title>{escape(rendered)}</title></head><body>{stamp}<h1>{escape(rendered)}</h1><section id='S1'><h2>Method</h2><p>{text}</p></section></body></html>".encode()
    else:
        body = b"offline PDF fixture"
        monkeypatch.setattr(
            arxiv,
            "bounded_pdf_pages",
            lambda *a, **k: (
                stamp + " " + rendered + " " + text,
                {"page-1": stamp + " " + rendered + " " + text},
                {"metadata_title": rendered},
            ),
        )
    items, _ = arxiv.parse_fixed_version_source(
        body,
        arxiv_id=base,
        version="v1",
        title=title,
        format=format,
        deadline=time.monotonic() + 20,
        title_normalizer=paper_fulltext.normalize_paper_title,
    )
    assert items and any(text in item.text for item in items)


@pytest.mark.parametrize("format", ["html", "pdf"])
@pytest.mark.parametrize(
    "fault",
    ["different_title", "reference_only", "wrong_version", "number_changed", "word_changed"],
)
def test_wrong_paper_html_pdf_and_body_only_title_mentions_are_rejected(format, fault, monkeypatch):
    title = "VPP: Virtual Pipeline Parallelism for Efficient Chunked Prefill in Long-Context LLM Inference"
    actual = (
        title
        if fault == "wrong_version"
        else title.replace("Virtual", "Vertical")
        if fault == "word_changed"
        else title + " 2"
        if fault == "number_changed"
        else "A Different Paper on Graph Theory"
    )
    stamp = "arXiv: 2608.26523" + ("v2" if fault == "wrong_version" else "v1")
    if format == "html":
        body = f"<title>{title}</title>{stamp}<h1>{actual}</h1><section id='S1'><h2>Method</h2>References: {title}</section>".encode()
    else:
        body = b"offline PDF fixture"
        pages = {"page-1": stamp + " " + actual, "page-2": "References: " + title}
        if fault != "reference_only":
            pages["page-1"] += " Abstract: unrelated content."
        monkeypatch.setattr(
            arxiv,
            "bounded_pdf_pages",
            lambda *a, **k: (" ".join(pages.values()), pages, {"metadata_title": actual}),
        )
    with pytest.raises(arxiv.ArxivSourceIntegrityError):
        arxiv.parse_fixed_version_source(
            body,
            arxiv_id="2608.26523",
            version="v1",
            title=title,
            format=format,
            deadline=time.monotonic() + 20,
            title_normalizer=paper_fulltext.normalize_paper_title,
        )


@pytest.mark.parametrize(
    "metadata,rendered",
    [
        ("S$^2$: Efficient GPU--CPU Serving", "S²: Efficient GPU–CPU Serving"),
        ("KVLearn: Learning KV-Cache Retention", "KVLEARN : Learning KV Cache Retention"),
        ("arXiv: 2610.28637v1 KVLearn: A Method", "KVLearn: A Method"),
    ],
)
def test_title_latex_superscript_prefix_and_dash_normalization(metadata, rendered):
    assert paper_fulltext.normalize_paper_title(metadata) == paper_fulltext.normalize_paper_title(
        rendered
    )


@pytest.mark.parametrize("format", ["html", "pdf"])
def test_title_metadata_fallback_and_pdf_prefix_with_arxiv_header(format, monkeypatch):
    title = "KVLearn: Learning KV Cache Retention"
    stamp = "arXiv: 2610.28637v1 [cs.DC] 10 Dec 2026"
    if format == "html":
        body = f"<title>[2610.28637] {title.upper()}</title>{stamp}<section id='S1'><h2>Method</h2>Original evidence.</section>".encode()
    else:
        body = b"PDF fixture"
        first = stamp + " " + title.upper() + " Abstract. Original evidence."
        monkeypatch.setattr(
            arxiv, "bounded_pdf_pages", lambda *a, **k: (first, {"page=1": first}, {})
        )
    items, _ = arxiv.parse_fixed_version_source(
        body,
        arxiv_id="2610.28637",
        version="v1",
        title=title,
        format=format,
        deadline=time.monotonic() + 20,
        title_normalizer=paper_fulltext.normalize_paper_title,
    )
    assert items


def test_pdf_abstract_mention_without_matching_title_or_metadata_is_not_identity(monkeypatch):
    title = "KVLearn: Learning KV Cache Retention"
    first = "arXiv: 2610.28637v1 A Different Paper. Abstract: We compare with " + title
    monkeypatch.setattr(arxiv, "bounded_pdf_pages", lambda *a, **k: (first, {"page=1": first}, {}))
    with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
        arxiv.parse_fixed_version_source(
            b"PDF fixture",
            arxiv_id="2610.28637",
            version="v1",
            title=title,
            format="pdf",
            deadline=time.monotonic() + 20,
            title_normalizer=paper_fulltext.normalize_paper_title,
        )


def test_topic_typography_policy_does_not_relax_legacy_screening_title_contract():
    title = "A Bound Paper Title"
    body = f"<h1>{title.upper()}</h1>arXiv: 2610.28637v1<section><h2>Method</h2>Original evidence.</section>".encode()
    with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
        arxiv.parse_fixed_version_source(
            body,
            arxiv_id="2610.28637",
            version="v1",
            title=title,
            format="html",
            deadline=time.monotonic() + 20,
        )


def sources(count=10):
    papers = [
        {
            "id": f"p{i}",
            "title": f"KV cache mechanism {i}",
            "summary": "KV cache stores generation state.",
            "relevanceScore": count - i,
        }
        for i in range(count)
    ]
    prs = [
        {
            "id": f"pr{i}",
            "repository": "vllm-project/vllm",
            "title": f"KV cache PR {i}",
            "summary": "Authors describe buffer handoff.",
        }
        for i in range(8)
    ]
    return papers, prs


def test_source_class_quotas_deduplicate_and_cover_subquestions():
    papers, prs = sources()
    papers.append({**papers[0]})
    papers[1]["workId"], papers[2]["workId"] = "same-paper", "same-paper"
    plan = {"concepts": [{"terms": ["KV cache"]}, {"terms": ["graph replay"]}]}
    papers[-2]["title"] = "graph replay"
    papers[-2]["relevanceScore"] = papers[0]["relevanceScore"]
    selected = reader._select_sources(
        papers, prs, plan, [{"sourceId": "pr0", "relevance": "excluded"}]
    )
    assert len(selected) == 12
    assert len({row.get("workId") or row["id"] for row in selected}) == 12
    assert sum(bool(row.get("repository")) for row in selected) == 6
    assert "pr0" not in {row["id"] for row in selected}
    assert any(row["title"] == "graph replay" for row in selected)


@pytest.mark.parametrize("failure", ["acquisition", "abstract_selection", "invalid_excerpt"])
def test_reading_replenishes_papers_to_six_without_taking_pr_slots(failure, monkeypatch):
    papers, prs = sources()
    acquired, calls = [], []

    def acquire(pool, *args, **kwargs):
        acquired.extend(pool)
        for paper in pool:
            if not paper.get("repository") and not (
                failure == "acquisition" and paper["id"] in {"p0", "p1"}
            ):
                paper["fullText"] = (
                    "Method: store KV state. Evaluation: results have bounded conditions."
                )

    monkeypatch.setattr(reader, "acquire_paper_fulltext", acquire)

    def respond(request):
        _, payload = fixture.unpack(request)
        batch = []
        calls.append(payload["sources"])
        for source in payload["sources"]:
            full = source["hasFullText"]
            if failure == "abstract_selection" and source["sourceId"] in {"p0", "p1"}:
                full = False
            field = "fullText" if full else "summary"
            spans = [span for span in source["spans"] if span["field"] == field]
            row = {
                "sourceId": source["sourceId"],
                "contentHash": source["contentHash"],
                "spanIds": [spans[0]["spanId"]],
                "readDepth": "full_text_sections"
                if full
                else "metadata_excerpt"
                if "repository" in source
                else "abstract_only",
                "relevance": "direct",
                "readStatus": "read",
                "limitations": ["Only selected spans were read."],
            }
            if failure == "invalid_excerpt" and source["sourceId"] in {"p0", "p1"}:
                row["spanIds"] = ["missing"]
            batch.append(row)
        return fixture.response({"readings": batch})

    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(respond),
    ) as client:
        counted = CountedModel(client, Deadline(1800), max_attempts=64)
        records = reader.read_evidence(papers, prs, {}, counted, counted.deadline, client=object())
    assert (
        sum(
            row["readStatus"] == "read" and row["readDepth"] == "full_text_sections"
            for row in records
        )
        == 6
    )
    assert (
        sum(
            row["readStatus"] == "read" and row["readDepth"] == "metadata_excerpt"
            for row in records
        )
        == 6
    )
    assert len(acquired) == 16 and len(records) <= 16
    assert len({source["sourceId"] for batch in calls for source in batch}) == len(records)
    assert reader.validate_excerpt_bindings(records, papers, prs)


def test_acquisition_fallback_is_bounded_to_ten_papers_and_twenty_requests(monkeypatch):
    papers, _ = sources(24)
    for index, paper in enumerate(papers):
        paper["url"] = f"https://arxiv.org/abs/2610.{index:05d}v1"
    calls = []

    def fetch(*args, **kwargs):
        calls.append((args, kwargs))
        return {
            "items": [],
            "http_requests": 2,
            "receipts": [{"error": "offline"}, {"error": "offline"}],
        }

    monkeypatch.setattr(paper_fulltext, "fetch_fixed_version_sources", fetch)
    paper_fulltext.acquire_paper_fulltext(papers, object(), Deadline(1800))
    assert len(calls) == 10
    assert all(
        kwargs["max_requests"] == 2
        and kwargs["title_normalizer"] is paper_fulltext.normalize_paper_title
        for _, kwargs in calls
    )
    assert all(p["fullTextAcquisition"]["status"] == "abstract_only" for p in papers[:10])
    assert all("fullTextAcquisition" not in p for p in papers[10:])


def test_long_chinese_fulltexts_share_reading_pool_by_context_cost_instead_of_source_count():
    papers, prs = sources(6)
    for paper in papers:
        paper["fullText"] = "机制说明" * 5200 + "。"
    calls = []

    def respond(request):
        _, payload = fixture.unpack(request)
        calls.append(payload)
        readings = []
        for source in payload["sources"]:
            field = "fullText" if source["hasFullText"] else "summary"
            span = next(span for span in source["spans"] if span["field"] == field)
            readings.append(
                {
                    "sourceId": source["sourceId"],
                    "contentHash": source["contentHash"],
                    "spanIds": [span["spanId"]],
                    "readDepth": source["readDepth"],
                    "readStatus": "read",
                    "relevance": "direct",
                    "limitations": ["Read only the selected span."],
                }
            )
        response = fixture.response({"readings": readings})
        output = json.loads(response.content)
        output["usage"] = {"prompt_tokens": 20000, "completion_tokens": 1000, "total_tokens": 21000}
        return httpx.Response(200, json=output)

    with harness.LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(respond),
    ) as client:
        records = reader.read_evidence(papers, prs, {}, client, Deadline(1800))
    assert len(records) == 12 and all(row["readStatus"] == "read" for row in records)
    assert sum(row["readDepth"] == "full_text_sections" for row in records) == 6
    assert len(calls) == 8 and sum(len(batch["sources"]) for batch in calls) == 12


def test_narrow_graph_first_academic_query_is_portable_and_offtopic_fallback_is_rejected():
    plan = query_plan.build_query_plan("vLLM Ascend ACL Graph capture replay")
    groups = plan.recentPaperQueries[0].groups
    assert len(groups) == 2 and "CUDA graph" in groups[0]
    assert not any(group == ["vLLM"] or group == ["Ascend"] for group in groups)
    unrelated = {
        "title": "Adaptive LLM Serving Scheduler",
        "summary": "We optimize attention and batch admission.",
        "categories": ["cs.DC"],
    }
    assert query._paper_relevance(unrelated, plan) == 0
    related = {**unrelated, "title": "CUDA Graph Replay for LLM Inference"}
    assert query._paper_relevance(related, plan) > 0


def test_engineering_budget_deduplicates_queries_and_preserves_core_ascend_prs(monkeypatch):
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)
    seen = []
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0)
    monkeypatch.setattr(
        query,
        "compile_github_queries",
        lambda repo, terms, start, end: [
            f'"ACL Graph" repo:{repo} is:pr',
            f'"aclgraph" repo:{repo} is:pr',
            f'"ACL Graph" repo:{repo} is:pr',
        ],
    )

    def respond(request):
        if request.url.host == "export.arxiv.org":
            return httpx.Response(200, text='<feed xmlns="http://www.w3.org/2005/Atom"></feed>')
        expression = request.url.params["q"]
        seen.append(expression)
        repo = "vllm-project/vllm-ascend" if "ascend" in expression else "vllm-project/vllm"
        numbers = (
            [18604, 20427, 21256, 23481] if '"aclgraph"' in expression and "ascend" in repo else []
        )
        items = [
            {
                "number": n,
                "repository_url": f"https://api.github.com/repos/{repo}",
                "title": "ACL Graph memory capture",
                "body": "Authors describe ACL Graph replay.",
                "state": "open",
                "created_at": "2026-12-09T00:00:00Z",
                "updated_at": "2026-12-09T00:00:00Z",
                "pull_request": {"html_url": f"https://github.com/{repo}/pull/{n}"},
            }
            for n in numbers
        ]
        return httpx.Response(
            200, json={"items": items, "total_count": len(items), "incomplete_results": False}
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        flow = query._ResearchWorkflow(
            "vLLM Ascend ACL Graph",
            model=None,
            client=client,
            start=now - timedelta(days=90),
            end=now,
            repositories=("vllm-project/vllm", "vllm-project/vllm-ascend"),
            token=None,
            deadline=Deadline(1800),
            progress=None,
        )
        flow._initial_search()
        assert {row["number"] for row in flow.pull_requests} == {18604, 20427, 21256, 23481}
        assert len(seen) == len(set(seen)) == 4
        assert "vllm-ascend" in seen[0]
        assert flow.retrieval_budget.http <= 20 and flow.engineering_budget.http <= 12


def test_local_repair_failure_notice_preserves_body_and_identifies_stage():
    report = research_report()
    report["papers"][0]["publishedAt"] = "2026-12-09T00:00:00Z"
    report["researchProcess"] = {
        "stopReason": "completed",
        "modelAttempts": [
            {
                "stage": "topic-research-local-repair",
                "status": "remote_protocol_error",
                "usage_unknown": True,
            }
        ],
    }
    quality.apply_research_quality(report)
    assert report["quality"]["bodyProduced"]
    assert "local_repair_limited" in report["quality"]["reasonCodes"]
    assert "model_unavailable" not in report["quality"]["reasonCodes"]
    assert any("局部修补受限" in issue["reason"] for issue in report["review"]["issues"])


def test_original_html_has_stable_escaped_abstract_and_section_anchors():
    report = research_report()
    report["papers"][0]["publishedAt"] = "2026-12-09T00:00:00Z"
    report["sections"][0]["title"] = '<script>"bad" & unsafe</script>'
    rendered = reports.html_report(report)

    class Anchors(HTMLParser):
        def __init__(self):
            super().__init__()
            self.ids, self.links = [], []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if "id" in attrs:
                self.ids.append(attrs["id"])
            if tag == "a" and attrs.get("href", "").startswith("#"):
                self.links.append(attrs["href"][1:])

    parsed = Anchors()
    parsed.feed(rendered)
    expected = {
        "abstract",
        "pull-requests",
        "papers",
        "gaps",
        *(f"section-{i}" for i in range(1, len(report["sections"]) + 1)),
    }
    assert expected <= set(parsed.ids) and expected <= set(parsed.links)
    assert len(parsed.ids) == len(set(parsed.ids))
    assert "<script>" not in rendered and "&lt;script&gt;" in rendered
