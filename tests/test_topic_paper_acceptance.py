"""Actual paper-source binding and persisted cache acceptance contracts."""

import html
import json
from copy import deepcopy

import httpx
import pytest
from test_topic_paper_session import (
    PAPER,
    assert_native_runtime,
    card_response,
    fulltext,
    model_client,
    run_paper_graph,
    simple_search,
    state,
)
from test_topic_verification import with_verification, workflow_report

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics.paper_reading import (
    CARD_V2_PROMPT,
    build_paper_reading_context,
    read_paper_card_v2,
)
from sage_vllm_daily.topics.paper_session import PaperSession
from sage_vllm_daily.topics.query import _evidence_excerpts
from sage_vllm_daily.topics.report_schema import ResearchReportV2, validate_card_prose
from sage_vllm_daily.topics.research_agent import (
    V2_POLISH_PROMPT,
    V2_WRITER_PROMPT,
    EvidenceReader,
    synthesize_research,
)
from sage_vllm_daily.topics.storage import ResearchStore
from sage_vllm_daily.topics.verification import (
    V2_SYNTHESIS_REVIEW_PROMPT,
    CitationError,
    Deadline,
)

ORIGINAL_METHOD = (
    "The replay path uses explicit source layouts instead of restoring them from shapes."
)
ORIGINAL_LIMIT = "The reported evaluation only covers one device and fixed input shapes."
AI_PROSE = "MODEL_AUTHORED_CARD_PROSE_IS_NOT_AN_ORIGINAL_QUOTATION"
PR = {
    "id": "pr-graph-source",
    "repository": "vllm-project/vllm",
    "number": 701,
    "title": "Explicit replay metadata",
    "summary": "The PR stores explicit layout metadata for replay. Hardware validation is pending.",
    "evidenceLevel": "GitHub PR 作者说明",
}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Acceptance tests must not use real HTTP or credentials")

    monkeypatch.setattr("sage_vllm_daily.agents.harness.personal_api_key", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.delenv("RESEARCH_REVIEW_MODEL", raising=False)


def paper(period="recent"):
    source_id = "paper-" + period
    return {
        "id": source_id,
        "title": "Explicit graph layouts " + period,
        "url": "https://arxiv.org/abs/2611.00001",
        "period": period,
        "publishedAt": "2026-11-24T00:00:00Z" if period == "recent" else "2023-01-01T00:00:00Z",
        "summary": "The original abstract introduces explicit replay layouts.",
        "evidenceLevel": "论文全文文字精读（图像未作视觉复核）",
        "fullText": {"status": "available", "visualLimitations": ["图像未视觉复核"]},
        "readingCard": {
            "status": "approved",
            "accessLevel": "full_text_read",
            "problem": AI_PROSE,
            "method": AI_PROSE,
            "transfer": AI_PROSE,
        },
        "evidenceText": ORIGINAL_METHOD + "\n\n" + ORIGINAL_LIMIT,
        "evidenceSegments": [
            {
                "id": source_id + ":reading-1",
                "blockId": "method",
                "page": 2,
                "section": "3. Method",
                "text": ORIGINAL_METHOD,
            },
            {
                "id": source_id + ":reading-2",
                "blockId": "limitations",
                "page": 9,
                "section": "7. Limitations",
                "text": ORIGINAL_LIMIT,
            },
        ],
    }


def synthesis(source_id, evidence_use):
    return {
        "abstract": "显式记录重放布局可以作为工程借鉴，需保留适用范围并独立验证。",
        "researchQuestions": ["固定输入，对比隐式恢复与显式布局的输出一致性。"],
        "sections": [
            {
                "title": "布局机制",
                "paragraphs": ["将布局显式保存供重放读取。"],
                "sourceIds": [source_id],
            },
            {
                "title": "阅读路线",
                "paragraphs": ["先读方法，再核查评估的设备与形状限制。"],
                "sourceIds": [source_id],
            },
        ],
        "taxonomy": [
            {
                "problem": "重放依赖隐式状态。",
                "approach": "记录明确布局。",
                "tradeoff": "验证范围有限，需要独立实验。",
                "sourceIds": [source_id],
            }
        ],
        "evidenceUses": [evidence_use],
    }


@pytest.mark.parametrize("period", ["recent", "background"])
def test_paper_read_tool_keeps_period_and_original_segments_separate_from_ai_card(period):
    source = paper(period)
    reader = EvidenceReader([source])
    result = reader.read_sources([source["id"]])[0]
    assert result["period"] == period
    assert result["readingCard"]["problem"] == AI_PROSE
    assert AI_PROSE not in result["text"]
    assert ORIGINAL_METHOD in result["text"] and ORIGINAL_LIMIT in result["text"]
    assert result["evidenceSpans"] == [
        {
            "id": source["id"] + ":reading-1",
            "startsWith": ORIGINAL_METHOD[:80],
            "page": 2,
            "section": "3. Method",
        },
        {
            "id": source["id"] + ":reading-2",
            "startsWith": ORIGINAL_LIMIT[:80],
            "page": 9,
            "section": "7. Limitations",
        },
    ]
    good = synthesis(
        source["id"], {"sourceId": source["id"], "spanId": source["id"] + ":reading-1"}
    )
    reader.validate(good)
    assert good["evidenceUses"][0]["quote"] == ORIGINAL_METHOD
    bad = synthesis(source["id"], {"sourceId": source["id"], "quote": AI_PROSE})
    with pytest.raises(CitationError, match="exact captured"):
        reader.validate(bad)


def test_noncontiguous_full_text_segments_cannot_be_stitched_into_one_quote():
    source = paper()
    reader = EvidenceReader([source])
    reader.read_sources([source["id"]])
    draft = synthesis(source["id"], {"sourceId": source["id"], "quote": source["evidenceText"]})
    with pytest.raises(CitationError):
        reader.validate(draft)


def test_pr_review_paper_excerpt_does_not_claim_full_text_access():
    source = paper("background")
    excerpt = _evidence_excerpts([source])[0]
    assert excerpt["accessScope"] == "abstract_only"
    assert excerpt["period"] == "background"
    assert excerpt["evidenceLevel"] == "论文摘要（全文精读另行验收）"
    assert excerpt["summary"] == source["summary"]
    assert ORIGINAL_METHOD not in excerpt["summary"]
    assert AI_PROSE not in excerpt["summary"]


@pytest.mark.parametrize("period", ["recent", "background"])
def test_pr_only_synthesis_is_rejected_when_approved_paper_is_available(period):
    source = paper(period)
    reader = EvidenceReader([source, PR])
    reader.read_sources([PR["id"]])
    draft = synthesis(PR["id"], {"sourceId": PR["id"], "quote": PR["summary"]})
    with pytest.raises(CitationError, match="papers must be read and cited"):
        reader.validate(draft)
    reader.read_sources([source["id"]])
    # Merely opening the paper does not make a PR-only citation acceptable.
    with pytest.raises(CitationError, match="papers must be read and cited"):
        reader.validate(draft)


def _task(payload):
    text = payload["messages"][1]["content"]
    for _ in range(4):
        text = html.unescape(text)
    return json.JSONDecoder().raw_decode(text[text.index("{") :])[0]


def _reply(value=None, read_ids=None):
    message = {"role": "assistant", "content": None}
    if read_ids is not None:
        message["tool_calls"] = [
            {
                "id": "actual-source-read",
                "type": "function",
                "function": {
                    "name": "read_sources",
                    "arguments": json.dumps({"sourceIds": read_ids}),
                },
            }
        ]
    else:
        message["content"] = json.dumps(value, ensure_ascii=False)
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": message,
                    "finish_reason": "tool_calls" if read_ids is not None else "stop",
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 25, "total_tokens": 75},
        },
    )


def _v2_synthesis_draft(recent_id, background_id, pr_id):
    routes = [
        ("layout-replay", "显式布局重放", [recent_id], [pr_id]),
        ("shape-validation", "形状约束验证", [background_id], []),
    ]
    chapters, taxonomy, matrix, roadmap = [], [], [], []
    for route_id, name, papers, prs in routes:
        ids = [*papers, *prs]
        chapters.append(
            {
                "routeId": route_id,
                "title": name,
                "bottleneckSolved": "执行计划复用需要明确布局与形状前提。",
                "comparativeNarrative": "论文给出机制边界，工程描述提供实现线索；设备泛化仍需验证。",
                "tradeoffSummary": "复用执行状态可减少派发工作，但要求输入布局稳定。",
                "paperIds": papers,
                "prIds": prs,
                "vllmAscendSummary": "需核对图接口和设备支持，现有材料不能确认跨设备可用性。",
            }
        )
        taxonomy.append(
            {
                "routeId": route_id,
                "name": name,
                "coreMechanism": "显式保存可重用状态，并核对输入形状约束。",
                "problemAddressed": "重复派发与状态恢复的正确性。",
                "tradeoff": "增加状态管理与条件检查。",
                "sourceIds": ids,
            }
        )
        matrix.append(
            {
                "routeId": route_id,
                "routeName": name,
                "methodName": "显式状态与条件核对",
                "sourceType": "paper_and_pr" if prs else "paper",
                "vllmStatus": "open_pr",
                "ascendApplicability": "unverified",
                "keyGain": "支持执行计划复用的机制分析。",
                "limitation": "尚缺不同设备与动态形状的对照验证。",
                "sourceIds": ids,
            }
        )
        roadmap.append(
            {
                "title": "核对图接口和布局前提",
                "routeId": route_id,
                "sourceIds": ids,
                "rationale": "设备支持和输入稳定性决定机制适用范围。",
                "actionOrBlocker": "固定输入布局，核对目标设备接口后再开展一致性测试。",
            }
        )
    return {
        "executiveSummary": {
            "directAnswer": "显式布局支持重放分析；形状约束和目标设备支持必须分别核对。",
            "keyTakeaways": ["近期论文、背景论文与工程描述各自保留证据边界。"],
            "decisionMatrix": matrix,
        },
        "backgroundAndTaxonomy": {
            "problemFraming": "执行图复用依赖布局状态和输入形状。",
            "bottleneckAnalysis": "重复派发与隐式恢复状态增加实现复杂度。",
            "taxonomyOverview": taxonomy,
        },
        "routeChapters": chapters,
        "engineeringRoadmap": {"needsPortingOrValidation": roadmap},
    }


def test_real_sage_reader_preserves_paper_periods_and_reviews_original_passages():
    recent, background = paper("recent"), paper("background")
    engineering = {
        **deepcopy(PR),
        "url": "https://github.com/vllm-project/vllm/pull/701",
        "state": "open",
        "problem": "重放不能依赖从输入形状隐式恢复布局。",
        "optimization": "显式保存布局元数据供重放读取。",
        "effects_and_limits": {
            "result_summary": "作者描述支持显式布局重放，尚未独立验证。",
            "experimental_conditions": "仅依据 PR 描述，硬件验证尚未完成。",
            "limitations": "不能推定其他设备或动态输入也已通过验证。",
        },
    }
    sources = [recent, background, engineering]
    originals = deepcopy(sources)
    ids = [source["id"] for source in sources]
    requests = []

    # V2 cards encode the publication year; the raw reader retains the exact period.
    reader = EvidenceReader(sources)
    original_reads = {row["sourceId"]: row for row in reader.read_sources(ids)}
    for source in (recent, background):
        read = original_reads[source["id"]]
        assert read["period"] == source["period"]
        assert read["readingCard"]["problem"] == AI_PROSE
        assert AI_PROSE not in read["text"]
        assert ORIGINAL_METHOD in read["text"] and ORIGINAL_LIMIT in read["text"]

    def assert_paper_evidence(cards):
        by_id = {card["paperId"]: card for card in cards}
        assert set(by_id) == {recent["id"], background["id"]}
        for source in (recent, background):
            card = by_id[source["id"]]
            assert card["readDepth"] == "fulltext"
            assert card["venueOrYear"] == source["publishedAt"][:4]
            assert card["problem"]["existingGap"] == AI_PROSE
            assert [ref["quoteExcerpt"] for ref in card["evidenceRefs"]] == [
                ORIGINAL_METHOD,
                ORIGINAL_LIMIT,
            ]
            assert all(AI_PROSE not in ref["quoteExcerpt"] for ref in card["evidenceRefs"])

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        prompt, data = payload["messages"][0]["content"], _task(payload)
        if V2_WRITER_PROMPT in prompt:
            assert_paper_evidence(data["paper_cards"])
            assert data["pr_cards"][0]["repository"] == "vllm-project/vllm"
            assert data["pr_cards"][0]["number"] == 701
            return _reply(_v2_synthesis_draft(*ids))
        if V2_POLISH_PROMPT in prompt:
            assert_paper_evidence(data["paper_cards"])
            assert len(data["previousDraft"]["routeChapters"]) == 2
            return _reply({})
        assert V2_SYNTHESIS_REVIEW_PROMPT in prompt
        candidate = data["candidate"]
        report = ResearchReportV2.model_validate(candidate)
        assert report.delivery_gate.passed
        assert_paper_evidence(candidate["paperCards"])
        assert candidate["prCards"][0]["prId"] == engineering["id"]
        assert data["deterministicIssues"] == data["failedDeliveryGateChecks"] == []
        assert set(data["rawSourcesById"]) == set(ids)
        for source in (recent, background):
            raw = data["rawSourcesById"][source["id"]]
            assert ORIGINAL_METHOD in raw and ORIGINAL_LIMIT in raw and AI_PROSE not in raw
        raw_pr = data["rawSourcesById"][engineering["id"]]
        assert (
            engineering["summary"] in raw_pr
            and engineering["title"] in raw_pr
            and AI_PROSE not in raw_pr
        )
        return _reply(
            {
                "approved": True,
                "factualAndNumericGrounded": True,
                "userQuestionAnswered": True,
                "taxonomyAndComparisonClear": True,
                "ascendAnalysisAdequate": True,
                "issues": [],
            }
        )

    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="fixture"),
        api_key="offline-test-key",
        transport=httpx.MockTransport(handler),
    ) as model:
        result, receipt = synthesize_research("graph replay", {}, sources, model, Deadline(120))
    assert len(requests) in {2, 3} and sources == originals
    assert V2_WRITER_PROMPT in requests[0]["messages"][0]["content"]
    assert V2_SYNTHESIS_REVIEW_PROMPT in requests[-1]["messages"][0]["content"]
    assert receipt["status"] == "approved" and set(receipt["readSourceIds"]) == set(ids)
    assert receipt["review"]["approved"] is True
    assert receipt["runtime"]["engine"] == "sage-local"
    assert receipt["runtime"]["nativeFeedback"] is True
    assert receipt["runtime"]["visits"]["CaptureResearch"] == 1
    assert receipt["runtime"]["visits"]["DraftResearch"] == 1
    assert receipt["runtime"]["visits"].get("PolishResearch", 0) == len(requests) - 2
    assert receipt["runtime"]["visits"]["ReviewResearch"] == 1
    assert result["reportV2"] and result["deliveryGate"]["passed"] is True
    assert_paper_evidence(result["reportV2"]["paperCards"])


@pytest.mark.parametrize(
    "paper_status, expected_cached", [("needs_review", False), ("approved", True)]
)
def test_persisted_completed_query_cache_requires_independent_paper_approval(
    tmp_path, paper_status, expected_cached
):
    def clock():
        return 1795500000.0

    store = ResearchStore(tmp_path, clock=clock)
    kwargs = {"fingerprint": "same-query-and-window", "model": {"backend": "fixture"}}
    first, reused = store.enqueue("graph replay", 90, **kwargs)
    assert not reused
    assert store.claim_next()["id"] == first["id"]
    report = with_verification(workflow_report())
    report["query"] = "graph replay"
    report["coverage"]["sources"] = [{"source": "arXiv", "status": "complete", "queries": []}]
    report["review"]["status"] = "approved"
    report["researchSynthesis"] = {"status": "approved"}
    report["paperReview"] = {"status": paper_status}
    report["prCoverage"] = {"pending": 0, "direct": 1, "summarized": 1}
    store.complete(first["id"], report, "<p>completed private report</p>", b"%PDF-fixture")
    # Reopen SQLite and exercise ordinary enqueue selection, not the gate's private boolean.
    restarted = ResearchStore(tmp_path, clock=clock)
    assert restarted.artifacts(first["id"])[0]["paperReview"]["status"] == paper_status
    first_metadata = restarted.get(first["id"])
    assert first_metadata["prReviewStatus"] == "approved"
    assert first_metadata["paperReviewStatus"] == paper_status
    assert first_metadata["reviewStatus"] == (
        "approved" if paper_status == "approved" else "needs_review"
    )
    second, reused = restarted.enqueue("graph replay", 90, **kwargs)
    assert second["cached"] is expected_cached
    assert reused is expected_cached
    assert (second["id"] == first["id"]) is expected_cached
    assert second["status"] == ("complete" if expected_cached else "queued")
    assert restarted.artifacts(first["id"])[1:] == (
        "<p>completed private report</p>",
        b"%PDF-fixture",
    )


def test_actual_paper_model_alias_roundtrip_changes_ids_but_never_source_quotes():
    block_id = "page-3-method:chars-12000-24000"
    quote = "The literal source mentions " + block_id + " and B003 on the B200 GPU, unchanged."
    document = fulltext()
    document["blocks"][1].update(id=block_id, page=3, text=quote)
    original = deepcopy(document)
    context, passages = build_paper_reading_context(document)
    passage = next(p for p in passages if p["block_id"] == block_id)
    assert passage["text"] == quote and quote in context
    assert passage["passage_tag"] == "2" and passage["page"] == 3

    def answer(data):
        assert data["readingScope"]["fulltextVerified"] is True
        assert data["readingScope"]["visualReview"] == "not_performed"
        assert quote in data["passages"]
        result = card_response(data)
        result["method"]["key_idea"] += " B003 |---|---|"
        # All model-authored identities are rebound to the captured paper and block.
        for ref in result["evidence_refs"]:
            assert ref["block_id"].isdigit()
            ref.update(source_id="invented-paper", source_url="https://invented.invalid")
        return result

    with model_client(answer) as (model, calls):
        card = read_paper_card_v2(
            {**deepcopy(PAPER), "fullText": document},
            "graph replay",
            None,
            model,
            Deadline(60),
            card_index=7,
        )
    assert len(calls) == 1 and CARD_V2_PROMPT in calls[0]["prompt"]
    assert document == original and card.read_depth == "fulltext"
    ref = next(ref for ref in card.evidence_refs if ref.block_id == block_id)
    assert ref.quote_excerpt == quote and ref.ref_id == "P7-E2"
    assert all(
        ref.source_id == PAPER["id"] and ref.source_url == PAPER["url"]
        for ref in card.evidence_refs
    )
    prose = json.dumps(
        {key: value for key, value in card.model_dump().items() if key != "evidence_refs"}
    )
    assert "B003" not in prose and "|---|" not in prose and quote not in prose
    assert "B200 GPU" in card.effects_and_limits.experimental_conditions
    assert validate_card_prose(card) == []


@pytest.mark.parametrize("valid_card_response", [True, False])
def test_public_paper_flow_uses_raw_catalog_and_isolated_finding_writer_without_legacy_bypass(
    monkeypatch, valid_card_response
):
    document = fulltext()
    document["blocks"][1]["text"] = ORIGINAL_METHOD
    document["blocks"][3]["text"] = ORIGINAL_LIMIT
    simple_search(monkeypatch, document=document)

    def answer(data):
        assert set(data) == {
            "query",
            "queryPlan",
            "paper",
            "routeHint",
            "read_depth",
            "issues",
            "readingScope",
            "passages",
        }
        assert data["readingScope"]["fulltextVerified"] is True
        assert data["readingScope"]["visualReview"] == "not_performed"
        assert ORIGINAL_METHOD in data["passages"] and ORIGINAL_LIMIT in data["passages"]
        assert AI_PROSE not in json.dumps(data)
        result = card_response(data)
        result["method"]["key_idea"] += AI_PROSE
        if not valid_card_response:
            # Remains invalid after the one allowed revision.
            result["evidence_refs"] = []
        return result

    with model_client(answer) as (model, calls):
        session = PaperSession(state(model=model), Deadline(180))
        _, runtime = run_paper_graph(session)

    assert_native_runtime(runtime)
    assert runtime["visits"]["SearchAcceptedVenuePapers"] == 1
    venue_receipts = [
        receipt
        for receipt in session.coverage["queries"]
        if receipt.get("channel") == "accepted_venue" or receipt.get("track") == "title_enrichment"
    ]
    assert {receipt["source"] for receipt in venue_receipts} == {"OpenAlex", "Crossref"}
    assert all(receipt["status"] == "complete" for receipt in venue_receipts)
    assert all(CARD_V2_PROMPT in call["prompt"] for call in calls)
    result = session.workflow.papers[0]
    if valid_card_response:
        assert len(calls) == 1 and session._revisions == 0
        assert len(session.paper_cards) == 1
        card = session.paper_cards[0]
        assert card.read_depth == "fulltext" and validate_card_prose(card) == []
        assert result["readingCard"]["status"] == "approved"
        assert result["readingCard"]["accessLevel"] == "full_text_read"
        assert AI_PROSE in result["readingCard"]["method"]
        assert AI_PROSE not in result["evidenceText"]
        assert (
            ORIGINAL_METHOD in result["evidenceText"] and ORIGINAL_LIMIT in result["evidenceText"]
        )
        assert session.review_receipt["status"] == "approved"
    else:
        assert len(calls) == 2 and session._revisions == 1
        assert calls[0]["data"]["issues"] == [] and calls[1]["data"]["issues"]
        assert runtime["visits"]["RevisePaperCard"] == 1
        assert session.paper_cards == [] and session.review_receipt["status"] == "unavailable"
        assert "readingCard" not in result and "evidenceText" not in result
        assert session.unread_paper_index == []
        assert any(
            item.source_id == result["id"] and item.stage == "paper_card_reading"
            for item in session.verification_issues
        )
