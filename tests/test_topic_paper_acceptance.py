"""Actual paper-source binding and persisted cache acceptance contracts."""

import html
import json
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest
from test_topic_verification import with_verification, workflow_report

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics.paper_reading import (
    CARD_PROMPT,
    CHUNK_PROMPT,
    FINDING_PROMPT,
    PAPER_REVIEW_PROMPT,
    FocusedChunkNotes,
    normalize_focused_notes,
    validate_notes,
)
from sage_vllm_daily.topics.paper_session import PaperSession
from sage_vllm_daily.topics.query import _evidence_excerpts
from sage_vllm_daily.topics.research_agent import (
    READER_REVIEW_PROMPT,
    EvidenceReader,
    synthesize_research,
)
from sage_vllm_daily.topics.storage import ResearchStore
from sage_vllm_daily.topics.verification import CitationError, Deadline

ORIGINAL_METHOD = (
    "The replay path uses explicit source layouts instead of restoring them from shapes."
)
ORIGINAL_LIMIT = "The reported evaluation only covers one device and fixed input shapes."
AI_PROSE = "MODEL_AUTHORED_CARD_PROSE_IS_NOT_AN_ORIGINAL_QUOTATION"
PR = {
    "id": "pr-graph-source",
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


def test_real_sage_reader_preserves_paper_periods_and_reviews_original_passages():
    recent, background = paper("recent"), paper("background")
    sources = [recent, background, deepcopy(PR)]
    ids = [source["id"] for source in sources]
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if READER_REVIEW_PROMPT in payload["messages"][0]["content"]:
            task = _task(payload)
            by_id = {source["id"]: source for source in task["evidence"]}
            for source in [recent, background]:
                evidence = by_id[source["id"]]
                assert evidence["period"] == source["period"]
                assert AI_PROSE not in evidence["summary"]
                assert ORIGINAL_METHOD in evidence["summary"]
            assert task["candidate"]["evidenceUses"][0]["quote"] == ORIGINAL_METHOD
            return _reply(
                {
                    "approved": True,
                    "evidenceSupported": True,
                    "mechanismExplained": True,
                    "transferActionable": True,
                    "readingPrioritized": True,
                    "issues": [],
                }
            )
        if not any(message["role"] == "tool" for message in payload["messages"]):
            catalog = {row["id"]: row for row in _task(payload)["sourceCatalog"]}
            assert catalog[recent["id"]]["period"] == "recent"
            assert catalog[background["id"]]["period"] == "background"
            assert catalog[recent["id"]]["accessLevel"] == "full_text_read"
            return _reply(read_ids=ids)
        return _reply(
            synthesis(
                recent["id"],
                {"sourceId": recent["id"], "spanId": recent["id"] + ":reading-1", "quote": None},
            )
        )

    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="fixture"),
        api_key="offline-test-key",
        transport=httpx.MockTransport(handler),
    ) as model:
        result, receipt = synthesize_research("graph replay", {}, sources, model, Deadline(60))
    assert result["sections"]
    assert len(requests) == 3
    assert receipt["status"] == "approved" and set(receipt["readSourceIds"]) == set(ids)
    assert receipt["evidenceUses"][0]["quote"] == ORIGINAL_METHOD
    assert receipt["runtime"]["engine"] == "sage-local"
    assert receipt["runtime"]["nativeFeedback"] is True
    assert receipt["runtime"]["visits"]["ReadEvidence"] == 1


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
    quote = "The literal source mentions " + block_id + " and must remain unchanged."
    chunk = {
        "index": 0,
        "characters": len(quote),
        "sha256": sha256(quote.encode()).hexdigest(),
        "blocks": [{"id": block_id, "page": 3, "section": "Method", "text": quote}],
    }
    seen = []

    def handler(request):
        payload = json.loads(request.content)
        seen.append(payload)
        task = _task(payload)
        assert task["chunk"]["blocks"][0]["id"] == "b1"
        assert task["chunk"]["blocks"][0]["text"] == quote
        assert task["paper"]["period"] == "background"
        return _reply(
            {
                "coveredBlockIds": ["b1"],
                "problem": None,
                "method": {"claim": "原文保留其字面标识。", "blockId": "b1", "quote": quote},
                "result": None,
                "conditions": None,
                "limitations": None,
                "relatedWork": None,
                "caveats": [],
            }
        )

    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="fixture"),
        api_key="offline-test-key",
        transport=httpx.MockTransport(handler),
    ) as model:
        now = datetime(2026, 11, 24, tzinfo=timezone.utc)
        workflow = SimpleNamespace(start=now, end=now, query="graph replay", model=model)
        session = PaperSession(workflow, Deadline(60))
        session._aliases = {"b1": block_id}
        notes = session._model(
            CHUNK_PROMPT,
            {"paper": {"id": "real-paper-id", "period": "background"}, "chunk": chunk},
            FocusedChunkNotes,
            "alias-acceptance",
            30,
        )
        assert session._last_request_hash
    assert len(seen) == 1
    notes = normalize_focused_notes(notes, chunk)
    assert notes["coveredBlockIds"] == [block_id]
    assert notes["findings"][0]["blockId"] == block_id
    assert notes["findings"][0]["quote"] == quote
    assert validate_notes(notes, chunk) == notes


@pytest.mark.parametrize("legacy_card_response", [False, True])
def test_public_paper_flow_uses_raw_catalog_and_isolated_finding_writer_without_legacy_bypass(
    monkeypatch, legacy_card_response
):
    from test_topic_paper_session import (
        card,
        card_draft,
        finding_text,
        focused_notes,
        paper_review,
        run_paper_graph,
        simple_search,
        state,
    )

    simple_search(monkeypatch)
    calls = {"card": 0, "finding": 0, "review": 0}
    selected_ids = []

    def handler(request):
        payload = json.loads(request.content)
        system, data = payload["messages"][0]["content"], _task(payload)
        if CHUNK_PROMPT in system:
            notes = focused_notes(data["chunk"])
            # Note claims/caveats are deliberately untrustworthy; original anchors remain valid.
            notes["method"]["claim"] = AI_PROSE + " 999999"
            notes["caveats"] = [AI_PROSE + "_CAVEAT"]
            return _reply(notes)
        if CARD_PROMPT in system:
            calls["card"] += 1
            assert set(data) == {
                "query",
                "paper",
                "readingScope",
                "evidenceCatalog",
                "previousCard",
                "issues",
            }
            assert AI_PROSE not in json.dumps(data)
            assert "chunkNotes" not in data
            assert data["readingScope"]["textCoverage"] == "complete"
            assert all(
                "claim" not in entry and "caveats" not in entry for entry in data["evidenceCatalog"]
            )
            if legacy_card_response:
                return _reply(card())
            draft = card_draft(data, count=2)
            selected_ids.extend(draft["findingIds"])
            assert "findings" not in draft
            return _reply(draft)
        if FINDING_PROMPT in system:
            calls["finding"] += 1
            assert set(data) == {"evidence", "sourceContext", "validationCorrection"}
            assert data["evidence"]["id"] in selected_ids
            assert AI_PROSE not in json.dumps(data) and "999999" not in json.dumps(data)
            assert "paper" not in data and "query" not in data and "card" not in data
            assert payload["model"] == "deepseek-v4.1-flash"
            return _reply(finding_text(data))
        assert PAPER_REVIEW_PROMPT in system
        calls["review"] += 1
        assert payload["model"] == "deepseek-v4-pro"
        assert all(
            AI_PROSE not in finding["claim"] and "999999" not in finding["claim"]
            for finding in data["card"]["findings"]
        )
        assert data["readingScope"]["visualReview"] == "not_performed"
        return _reply(paper_review())

    with LLMClient(
        ModelConfig(
            base_url="https://offline.invalid/v1",
            model="deepseek-v4.1-flash",
            provider="opencode-go",
        ),
        api_key="source-only-acceptance-730ea",
        transport=httpx.MockTransport(handler),
    ) as model:
        session = PaperSession(state(model=model), Deadline(180))
        _, runtime = run_paper_graph(session)

    assert runtime["nativeFeedback"] is True
    assert sum("action" in node for node in runtime["topology"]["nodes"]) == 37
    assert runtime["visits"]["CaptureResearch"] == 1
    result = session.workflow.papers[0]
    if legacy_card_response:
        assert calls == {"card": 2, "finding": 0, "review": 0}
        assert runtime["visits"].get("DraftPaperFinding", 0) == 0
        assert result["readingCard"]["accessLevel"] == "full_text_partial"
        assert session.review_receipt["checks"] == []
    else:
        assert calls == {"card": 1, "finding": 2, "review": 1}
        assert runtime["visits"]["DraftPaperFinding"] == 2
        assert result["readingCard"]["status"] == "approved"
        assert len(result["readingCard"]["findings"]) == 2
        assert AI_PROSE not in result["evidenceText"]
        assert all(
            len(row["quoteSha256"]) == len(row["claimSha256"]) == len(row["requestHash"]) == 64
            for row in session.review_receipt["draftedFindings"]
        )
