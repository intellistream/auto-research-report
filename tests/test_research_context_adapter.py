"""Offline admission/parity probes; HTTPX transports never access the network."""

import html
import json
import os
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
import test_topic_research_synthesis as fixture
from test_deep_research_quality_bugs import draft

from sage_vllm_daily.agents.harness import (
    AgentHarness,
    Budget,
    LLMClient,
    ModelTransportError,
    RoleConfig,
)
from sage_vllm_daily.agents.tools import untrusted_source
from sage_vllm_daily.config import BACKENDS, ModelConfig, ResearchStagePolicy
from sage_vllm_daily.topics import model_budget as adapter
from sage_vllm_daily.topics import research_synthesis as synthesis
from sage_vllm_daily.topics.verification import CitationError, Deadline, failure_diagnostic

ENVELOPES = [128 * 1024, 400 * 1024, 1024 * 1024]
ENVELOPE_IDS = ["128k", "400k", "1m"]
EVIDENCE = "On H100, goodput increases by 19.9% over Fixed baseline."


@pytest.fixture(autouse=True)
def explicit_default(monkeypatch):
    monkeypatch.delenv("SAGE_RESEARCH_CONTEXT_MODE", raising=False)


def options(limit, **kwargs):
    return adapter.ResearchContextOptions(mode="core", request_bytes_limit=limit, **kwargs)


def payload(background=1):
    current = draft("On H100, goodput increases by 19.9% over Fixed baseline.")
    current["sections"].append(
        {"title": "背景机制", "paragraphs": ["缓存边界与反例。" * 100], "sourceIds": ["background"]}
    )
    current["needsReview"] = [
        {"path": "sections.0.paragraphs.0", "claim": EVIDENCE, "sourceIds": ["paper-1"]}
    ]
    current["withdrawnClaims"] = [{"claim": "999%", "reason": "unsupported"}]
    return {
        "queryPlan": {"questions": [{"id": "q1", "text": "固定基线的有效吞吐和限制？"}]},
        "previousDraft": current,
        "review": {"approved": False, "issues": [], "status": "limited"},
        "bindingWarnings": deepcopy(current["needsReview"]),
        "readings": [
            {
                "sourceId": "paper-1",
                "readDepth": "abstract_only",
                "relevance": "direct",
                "excerpts": [
                    {
                        "field": "summary",
                        "start": 0,
                        "end": len(EVIDENCE),
                        "text": EVIDENCE,
                        "sentences": [{"context": EVIDENCE}],
                    }
                ],
            },
            {
                "sourceId": "background",
                "readDepth": "full_text_sections",
                "relevance": "related",
                "excerpts": [{"text": '背景中文\\"\n<> & ' * background}],
            },
        ],
        "allowedSourceIds": ["paper-1", "background"],
        "prAnalysis": {"background": '背景，JSON 转义：\\"\n<> & ' * background},
    }


def messages(data, budget):
    return AgentHarness(SimpleNamespace(trace=None))._messages(
        synthesis.LOCAL_REPAIR_PROMPT,
        untrusted_source(json.dumps(data, ensure_ascii=False), "local-repair"),
        synthesis.LocalRepairs,
        budget,
    )


def unpack(wire):
    value = json.loads(wire)["messages"][1]["content"]
    for _ in range(3):
        value = html.unescape(value)
    return json.JSONDecoder().raw_decode(value[value.index("{") :])[0]


def client_for(calls, responder=None, **kwargs):
    def respond(request):
        calls.append(request.content)
        return responder(request) if responder else fixture.response({"repairs": []})

    return LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline", max_tokens=4096),
        api_key="offline-fixture-key",
        transport=httpx.MockTransport(respond),
        **kwargs,
    )


@pytest.mark.parametrize("limit", ENVELOPES, ids=ENVELOPE_IDS)
def test_normal_wire_is_identical_in_legacy_and_core(limit):
    data = payload()
    before = deepcopy(data)
    calls = []
    with client_for(calls) as client:
        for mode in ("legacy", "core"):
            budget = Budget("topic-research-local-repair", max_tokens=96000)
            wrapped = adapter.research_context_model(
                client, data, "local-repair", replace(options(limit), mode=mode)
            )
            wrapped.complete("research", messages(data, budget), budget)
    assert calls[0] == calls[1]
    assert unpack(calls[1]) == data == before


@pytest.mark.parametrize("limit", ENVELOPES, ids=ENVELOPE_IDS)
def test_compressed_packet_fits_both_limits_and_preserves_exact_targets(limit, tmp_path):
    data = payload(limit // 10)
    before = deepcopy(data)
    calls = []
    with client_for(calls) as client:
        budget = Budget("topic-research-local-repair", max_tokens=96000)
        wrapped = adapter.ResearchContextModel(client, data, "local-repair", options(limit))
        original_messages = messages(data, budget)
        original = wrapped._measure("research", original_messages, budget, {})
        assert not original.fits_bytes
        # Legacy still sends the unchanged oversized input; no global cap was changed.
        client.complete("research", original_messages, budget)
        wrapped.complete("research", original_messages, budget)
        measured = wrapped.measurements[-1]
    packet = unpack(calls[-1])
    assert data == before
    assert len(calls[0]) == original.serialized_utf8_bytes > limit
    assert measured.admitted and measured.serialized_utf8_bytes == len(calls[-1]) <= limit
    assert measured.estimated_tokens + 4096 + 1024 <= 128000
    assert packet["queryPlan"] == data["queryPlan"]
    for key in ("review", "bindingWarnings", "allowedSourceIds"):
        assert packet[key] == data[key]
    assert packet["previousDraft"]["sections"][0] == data["previousDraft"]["sections"][0]
    assert packet["readings"][0] == data["readings"][0]
    for key in ("needsReview", "withdrawnClaims"):
        assert packet["previousDraft"][key] == data["previousDraft"][key]
    assert [row["title"] for row in packet["contextPacket"]["draftOutline"]] == [
        row["title"] for row in data["previousDraft"]["sections"]
    ]
    preview = packet["readings"][1]["contextPreview"]
    original_text = json.dumps(data["readings"][1], ensure_ascii=False, separators=(",", ":"))
    assert preview["omitted_ranges"] and preview["total_bytes"] == len(
        original_text.encode("utf-8")
    )
    for part in preview["fragments"]:
        assert original_text[part["start_char"] : part["end_char"]] == part["text"]
    (tmp_path / "measurement.json").write_text(
        json.dumps(
            {"envelope": limit, "legacy": original.to_dict(), "core": measured.to_dict()},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
        newline="\n",
    )


class ReservationProbe(Budget):
    reservations = 0

    def before_llm(self):
        self.reservations += 1
        super().before_llm()


@pytest.mark.parametrize("limit", ENVELOPES, ids=ENVELOPE_IDS)
def test_required_evidence_overflow_is_unsent_and_keeps_full_first_draft(limit):
    data = payload()
    data["readings"][0]["excerpts"][0]["text"] = "必要数字及完整条件：19.9%，H100，Fixed。" * (
        limit // 20
    )
    before = deepcopy(data)
    calls = []
    with client_for(calls) as client:
        counted = adapter.CountedModel(client, Deadline(1800))
        wrapped = adapter.ResearchContextModel(counted, data, "local-repair", options(limit))
        budget = ReservationProbe("topic-research-local-repair", max_tokens=96000)
        with pytest.raises(adapter.ModelRequestRejected) as caught:
            wrapped.complete("research", messages(data, budget), budget)
        assert budget.reservations == budget.tokens == 0 and counted.attempts == []
        assert calls == [] and data == before
        assert caught.value.delivery_state == {
            "stage": "not_sent",
            "usage": "none",
            "retry_safe": False,
        }
        assert caught.value.usage_state == "none" and caught.value.retry_safe is False
        assert failure_diagnostic(caught.value, "revising")["code"] == "model_request_rejected"
        assert "19.9" not in str(caught.value)


def test_token_window_is_independent_of_http_envelope():
    data = payload()
    calls = []
    with client_for(calls) as client:
        budget = ReservationProbe("topic-research-local-repair", max_tokens=96000)
        wrapped = adapter.ResearchContextModel(
            client, data, "local-repair", replace(options(1024 * 1024), context_window_tokens=6000)
        )
        with pytest.raises(adapter.ModelRequestRejected) as caught:
            wrapped.complete("research", messages(data, budget), budget)
    assert caught.value.reason == "context_tokens_exceeded"
    assert not calls and budget.reservations == 0


@pytest.mark.parametrize("mode", ["legacy", "core"])
def test_real_synthesis_retains_numeric_guards_and_withdrawn_claims(mode):
    paper = {"id": "paper-1", "summary": EVIDENCE}
    current = draft(EVIDENCE)
    previous = deepcopy(current)
    previous["withdrawnClaims"] = [
        synthesis.LocalWarning(
            path="sections.0.paragraphs.0",
            claim="999%",
            reasonCode="numeric_binding_unverified",
            sourceIds=["paper-1"],
        ).model_dump()
    ]
    before = deepcopy(previous)
    calls = []
    with client_for(calls, lambda _: fixture.response(current)) as client:
        result = synthesis.synthesize_research(
            {"questions": [{"id": "q1", "text": current["researchQuestions"][0]}]},
            [fixture.reading(paper)],
            [paper],
            [],
            {},
            adapter.CountedModel(client, Deadline(1800)),
            Deadline(1800),
            previous=previous,
            research_context_options=replace(options(128 * 1024), mode=mode),
        )
    assert len(calls) == 1 and previous == before
    assert result["withdrawnClaims"] == previous["withdrawnClaims"]
    synthesis.validate_research_bindings(
        result, [fixture.reading(paper)], [paper], allow_local=True
    )
    forged = deepcopy(result)
    forged["sections"][0]["paragraphs"][0] = EVIDENCE.replace("19.9", "99.9")
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(forged, [fixture.reading(paper)], [paper])


def test_refused_local_patch_returns_nonempty_first_draft_with_honest_warning():
    paper = {"id": "paper-1", "summary": EVIDENCE}
    current = draft(EVIDENCE.replace("19.9", "99.9") + " 机制边界需要复核。" * 180)
    before = deepcopy(current)
    calls = []
    with client_for(calls, lambda _: fixture.response(current)) as client:
        args = (
            {"questions": [{"id": "q1", "text": current["researchQuestions"][0]}]},
            [fixture.reading(paper)],
            [paper],
            [],
            {},
            client,
        )
        synthesis.synthesize_research(*args, Deadline(1800))
        assert len(calls) == 2 and len(calls[1]) > len(calls[0])
        limit = len(calls[0])
        calls.clear()
        # A normal first send fits; adding the mandatory faulty paragraph and
        # its numeric diagnostic to the repair request does not fit this envelope.
        result = synthesis.synthesize_research(
            *args,
            Deadline(1800),
            research_context_options=options(limit),
        )
    assert len(calls) == 1 and current == before
    assert result["sections"] and result["abstract"]
    assert result["withdrawnClaims"]
    assert any("99.9" in row["claim"] for row in result["withdrawnClaims"])
    assert "机制边界" in json.dumps(result, ensure_ascii=False)


@pytest.mark.parametrize("provider", ["sage", "longcat", "opencode", "kimi", "stage"])
def test_full_wire_measurement_matches_real_client_for_provider_controls(provider):
    calls = []
    go = provider in {"opencode", "kimi", "stage"}
    config = ModelConfig(
        base_url=BACKENDS["opencode-go"] if go else "https://offline.invalid/v1",
        provider="opencode-go" if go else provider,
        model="kimi-k3.1-pro" if provider == "kimi" else "deepseek-v4.1-flash",
        max_tokens=4096,
    )
    policy = ResearchStagePolicy() if provider == "stage" else None
    data = payload()
    with LLMClient(
        config,
        api_key="offline-fixture-key",
        research_stage_policy=policy,
        roles={"research": RoleConfig(json_object=True)},
        transport=httpx.MockTransport(
            lambda request: calls.append(request.content) or fixture.response({"repairs": []})
        ),
    ) as client:
        counted = adapter.CountedModel(client, Deadline(1800))
        wrapped = adapter.ResearchContextModel(counted, data, "local-repair", options(128 * 1024))
        budget = Budget("topic-research-local-repair", max_tokens=96000)
        original = messages(data, budget)
        wrapped.complete("research", original, budget)
        kwargs = {"research_stage": "synthesis"} if policy else {}
        mirrored, wire = adapter._research_wire(client, "research", original, budget, kwargs)
    assert len(calls) == 1 and wire == calls[0]
    assert mirrored == json.loads(calls[0])
    assert wrapped.measurements[-1].serialized_utf8_bytes == len(calls[0])


def test_sent_unknown_cannot_be_replayed_even_with_an_inconsistent_retry_flag(monkeypatch):
    calls = []
    unknown = ModelTransportError(
        retry_safe=True,
        delivery_state={"stage": "sent_unknown", "usage": "unknown", "retry_safe": False},
    )
    with client_for([]) as client:

        def fail(*args, **kwargs):
            calls.append(True)
            raise unknown

        monkeypatch.setattr(client, "complete", fail)
        model = adapter.CountedModel(client, Deadline(1800))
        data = payload()
        wrapped = adapter.ResearchContextModel(model, data, "local-repair", options(128 * 1024))
        for _ in range(2):
            budget = Budget("topic-research-local-repair", max_tokens=96000)
            with pytest.raises(ModelTransportError) as caught:
                wrapped.complete("research", messages(data, budget), budget)
            assert caught.value is unknown
    assert len(calls) == 1 and len(model.attempts) == 1
    assert model.attempts[0]["usage_unknown"] is True


def test_real_local_repair_compacts_background_then_revalidates_numeric_evidence():
    paper = {"id": "paper-1", "summary": EVIDENCE}
    corrected = EVIDENCE + " 机制仍需验证。" * 200
    current = draft(corrected.replace("19.9", "99.9"))
    before = deepcopy(current)
    calls = []

    def respond(request):
        output = (
            {"repairs": [{"path": "sections.0.paragraphs.0", "text": corrected}]}
            if "本次只修复" in json.loads(request.content)["messages"][0]["content"]
            else current
        )
        return fixture.response(output)

    with client_for(calls, respond) as client:
        args = (
            {"questions": [{"id": "q1", "text": current["researchQuestions"][0]}]},
            [fixture.reading(paper)],
            [paper],
            [],
            {"background": "背景辅助内容。" * 1000},
            client,
        )
        legacy = synthesis.synthesize_research(*args, Deadline(1800))
        assert len(calls) == 2 and len(calls[1]) > len(calls[0])
        limit = len(calls[0]) + 1
        calls.clear()
        core = synthesis.synthesize_research(
            *args,
            Deadline(1800),
            research_context_options=options(limit),
        )
    assert core == legacy and current == before and len(calls) == 2
    assert all(len(wire) <= limit for wire in calls)
    packet = unpack(calls[1])
    assert packet["contextPacket"]["previewFields"] == ["prAnalysis"]
    assert packet["readings"][0]["excerpts"][0]["text"] == EVIDENCE
    assert core["sections"][0]["paragraphs"] == [corrected]
    assert not core.get("needsReview") and not core.get("withdrawnClaims")


def test_schema_retry_history_is_measured_before_a_second_send():
    data = payload()
    calls = []
    with client_for(calls, lambda _: fixture.response({"wrong": "schema"})) as client:
        budget = ReservationProbe("topic-research-local-repair", max_tokens=96000)
        initial_messages = messages(data, budget)
        _, wire = adapter._research_wire(client, "research", initial_messages, budget, {})
        wrapped = adapter.ResearchContextModel(client, data, "local-repair", options(len(wire)))
        # Nothing in this packet can be shortened; only retry history grows.
        wrapped.payload = {"previousDraft": None}
        with pytest.raises(adapter.ModelRequestRejected):
            AgentHarness(wrapped, max_retries=1).run_structured(
                "research",
                synthesis.LOCAL_REPAIR_PROMPT,
                untrusted_source(json.dumps(data, ensure_ascii=False), "local-repair"),
                synthesis.LocalRepairs,
                budget,
            )
    assert len(calls) == 1 and budget.reservations == 1


def test_unlocated_review_never_silently_omits_unknown_required_prose():
    data = payload(10000)
    data["review"]["issues"] = [{"reason": "needs original scope verification"}]
    before = deepcopy(data)
    calls = []
    with client_for(calls) as client:
        wrapped = adapter.ResearchContextModel(client, data, "local-repair", options(128 * 1024))
        budget = ReservationProbe("topic-research-local-repair", max_tokens=96000)
        with pytest.raises(adapter.ModelRequestRejected):
            wrapped.complete("research", messages(data, budget), budget)
    assert not calls and data == before and budget.reservations == 0


def assert_unlocated_refusal(data, context_options=None):
    before = json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")
    calls = []
    with client_for(calls) as client:
        model = adapter.CountedModel(client, Deadline(1800))
        wrapped = adapter.ResearchContextModel(
            model, data, "local-repair", context_options or options(128 * 1024)
        )
        budget = ReservationProbe("topic-research-local-repair", max_tokens=96000)
        assert adapter._repair_targets(data)[0] is None
        assert wrapped._measure("research", messages(data, budget), budget, {}).admitted is False
        assert adapter._context_packet(data, wrapped.core, 512) == data
        with pytest.raises(adapter.ModelRequestRejected) as caught:
            wrapped.complete("research", messages(data, budget), budget)
        assert not calls and not model.attempts and budget.reservations == budget.tokens == 0
        assert caught.value.delivery_state == {
            "stage": "not_sent",
            "usage": "none",
            "retry_safe": False,
        }
        assert caught.value.usage_state == "none" and caught.value.retry_safe is False
        assert before == json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")


def pending_assessment(**kwargs):
    return {
        "verdict": "needs_evidence",
        "reason": "仍需对照完整证据。",
        "sectionIndexes": [],
        "sourceIds": [],
        **kwargs,
    }


@pytest.mark.parametrize("constraint", ["fits", "bytes", "tokens"])
def test_valid_review_mixed_with_unlocated_question_preserves_everything(constraint):
    data = payload(3000 if constraint == "bytes" else 1)
    data["queryPlan"] = {
        "questions": [{"id": "q1", "text": "吞吐如何？"}, {"id": "q2", "text": "边界如何？"}],
        "requestedOutputs": ["mechanism"],
    }
    review = {
        "approved": False,
        "questionAssessments": [
            pending_assessment(
                questionId="q1", verdict="supported", sourceIds=["paper-1"], sectionIndexes=[0]
            ),
            pending_assessment(questionId="q2"),
        ],
        "requirementAssessments": [
            pending_assessment(
                requirementId="mechanism",
                verdict="supported",
                sourceIds=["paper-1"],
                sectionIndexes=[0],
            ),
        ],
        "issues": [
            {
                "kind": "scope_mismatch",
                "claim": EVIDENCE,
                "reason": "核实本节适用条件。",
                "sourceIds": ["paper-1"],
            }
        ],
    }
    data["review"] = synthesis.ResearchReview.model_validate(review).model_dump()
    assert {row["questionId"] for row in data["review"]["questionAssessments"]} == {
        row["id"] for row in data["queryPlan"]["questions"]
    }
    assert {row["requirementId"] for row in data["review"]["requirementAssessments"]} == {
        "mechanism"
    }
    if constraint != "fits":
        context_options = options(128 * 1024)
        if constraint == "tokens":
            context_options = replace(context_options, context_window_tokens=6000)
        assert_unlocated_refusal(data, context_options)
    else:
        calls = []
        before = deepcopy(data)
        with client_for(calls) as client:
            budget = ReservationProbe("topic-research-local-repair", max_tokens=96000)
            wrapped = adapter.ResearchContextModel(
                client, data, "local-repair", options(128 * 1024)
            )
            assert adapter._repair_targets(data)[0] is None
            assert adapter._context_packet(data, wrapped.core, 512) == before
            wrapped.complete("research", messages(data, budget), budget)
        assert len(calls) == budget.reservations == 1
        assert unpack(calls[0]) == data == before


@pytest.mark.parametrize(
    "kind", ["questionAssessments", "requirementAssessments"], ids=["question", "requirement"]
)
@pytest.mark.parametrize("mixed", [False, True], ids=["alone", "mixed"])
@pytest.mark.parametrize(
    "verdict",
    ["needs_evidence", "partial", "unsupported", "unknown", None],
    ids=["needs", "partial", "unsupported", "unknown", "missing"],
)
def test_any_non_supported_unlocated_assessment_blocks_omission(kind, mixed, verdict):
    data = payload(3000)
    row = pending_assessment()
    if verdict is None:
        row.pop("verdict")
    else:
        row["verdict"] = verdict
    data["review"][kind] = [
        *([pending_assessment(sectionIndexes=[0], sourceIds=["paper-1"])] if mixed else []),
        row,
    ]
    if not mixed:
        data["bindingWarnings"] = []
        data["previousDraft"]["needsReview"] = []
    assert_unlocated_refusal(data)


@pytest.mark.parametrize(
    "kind", ["questionAssessments", "requirementAssessments"], ids=["question", "requirement"]
)
@pytest.mark.parametrize("locator", ["sources", "indexes"], ids=["source-only", "multi-index"])
def test_reliable_assessments_keep_all_related_chapters_and_evidence(kind, locator):
    data = payload(3000)
    data["readings"][1]["excerpts"] = [{"text": "完整的背景条件与基线。"}]
    data["previousDraft"]["sections"].extend(
        [
            {
                "title": "同一来源的另一节",
                "paragraphs": ["原有完整条件。"],
                "sourceIds": ["background"],
            },
            {"title": "无关材料", "paragraphs": ["不相关的背景。" * 100], "sourceIds": ["other"]},
        ]
    )
    data["readings"].append(
        {
            "sourceId": "other",
            "readDepth": "full_text_sections",
            "relevance": "related",
            "excerpts": [{"text": "无关背景。" * 10000}],
        }
    )
    data["allowedSourceIds"].append("other")
    row = pending_assessment(
        sourceIds=["background"] if locator == "sources" else [],
        sectionIndexes=[] if locator == "sources" else [1, 2],
    )
    data["review"][kind] = [row]
    before = deepcopy(data)
    calls = []
    with client_for(calls) as client:
        budget = ReservationProbe("topic-research-local-repair", max_tokens=96000)
        wrapped = adapter.ResearchContextModel(client, data, "local-repair", options(128 * 1024))
        assert adapter._repair_targets(data) == ({0, 1, 2}, {"paper-1", "background"})
        wrapped.complete("research", messages(data, budget), budget)
    packet = unpack(calls[0])
    assert data == before and len(calls) == budget.reservations == 1
    assert len(calls[0]) <= 128 * 1024
    assert packet["previousDraft"]["sections"][:3] == before["previousDraft"]["sections"][:3]
    assert packet["readings"][:2] == before["readings"][:2]
    assert packet["review"] == before["review"]
    assert packet["readings"][2]["evidenceOmitted"] is True
    assert "contextPreview" in packet["previousDraft"]["sections"][3]["paragraphs"]


@pytest.mark.parametrize(
    "kind", ["questionAssessments", "requirementAssessments"], ids=["question", "requirement"]
)
@pytest.mark.parametrize(
    "indexes",
    [
        [2],
        [-1],
        [True],
        ["1"],
        [1.0],
        [0, 2],
        [0, 0],
        None,
        "1",
        1,
        {},
    ],
    ids=[
        "oob",
        "negative",
        "boolean",
        "string-item",
        "float",
        "mixed-oob",
        "duplicate",
        "null",
        "string",
        "scalar",
        "object",
    ],
)
@pytest.mark.parametrize("verdict", ["needs_evidence", "supported"], ids=["pending", "supported"])
def test_invalid_assessment_indexes_override_other_valid_locations(kind, indexes, verdict):
    data = payload(3000)
    data["review"][kind] = [
        pending_assessment(sectionIndexes=indexes, sourceIds=["paper-1"], verdict=verdict)
    ]
    assert_unlocated_refusal(data)


@pytest.mark.parametrize(
    "kind", ["questionAssessments", "requirementAssessments"], ids=["question", "requirement"]
)
@pytest.mark.parametrize(
    "source_ids",
    [
        ["missing"],
        ["paper-1", "missing"],
        [True],
        [{}],
        ["paper-1", "paper-1"],
        None,
        "paper-1",
    ],
    ids=["unknown", "mixed-unknown", "boolean", "object-item", "duplicate", "null", "string"],
)
def test_invalid_assessment_sources_override_even_valid_indexes(kind, source_ids):
    data = payload(3000)
    data["review"][kind] = [pending_assessment(sectionIndexes=[0], sourceIds=source_ids)]
    assert_unlocated_refusal(data)


@pytest.mark.parametrize("container", ["issues", "bindingWarnings", "needsReview"])
@pytest.mark.parametrize(
    "bad_row",
    [
        {},
        {"sectionIndexes": [99], "sourceIds": ["paper-1"]},
        {"sourceIds": ["missing"], "path": "sections.0.paragraphs.0"},
        {"sourceIds": ["paper-1"], "path": "sections.99.paragraphs.0"},
        {"sectionIndexes": [True], "sourceIds": ["paper-1"]},
    ],
    ids=["unlocated", "bad-index", "unknown-source", "stale-path", "boolean-index"],
)
def test_issue_and_warning_ambiguity_also_dominates_located_rows(container, bad_row):
    data = payload(3000)
    target = (
        data["review"]
        if container == "issues"
        else data["previousDraft"]
        if container == "needsReview"
        else data
    )
    target[container] = [*target.get(container, []), bad_row]
    assert_unlocated_refusal(data)


@pytest.mark.parametrize(
    "kind", ["questionAssessments", "requirementAssessments"], ids=["question", "requirement"]
)
def test_duplicate_or_unreferenced_source_cannot_authorize_omission(kind):
    for duplicate in (False, True):
        data = payload(3000)
        data["review"][kind] = [pending_assessment(sourceIds=["extra"])]
        extra = deepcopy(data["readings"][0])
        extra["sourceId"] = "extra"
        data["readings"].append(extra)
        if duplicate:
            data["readings"].append(deepcopy(extra))
        assert_unlocated_refusal(data)


@pytest.mark.parametrize("mode", ["CORE", "", "invalid"])
def test_invalid_mode_is_explicitly_refused(mode, monkeypatch):
    monkeypatch.setenv("SAGE_RESEARCH_CONTEXT_MODE", mode)
    with pytest.raises(ValueError, match="research_context_mode"):
        adapter.ResearchContextOptions()


def test_legacy_default_ignores_optional_core_dependency_and_core_fails_closed(tmp_path):
    script = tmp_path / "no_core.py"
    script.write_text(
        "import builtins\n"
        "original = builtins.__import__\n"
        "def blocked(name, *args, **kwargs):\n"
        "    if name.startswith('research_agent_core'):\n"
        "        raise ImportError('fixture missing optional dependency')\n"
        "    return original(name, *args, **kwargs)\n"
        "builtins.__import__ = blocked\n"
        "from sage_vllm_daily.topics.model_budget import (ResearchContextOptions, research_context_model, ModelRequestRejected)\n"
        "from sage_vllm_daily.topics import research_synthesis\n"
        "from sage_vllm_daily.agents.harness import LLMClient, Budget\n"
        "from sage_vllm_daily.config import ModelConfig\n"
        "import httpx\n"
        "client = object()\n"
        "assert research_context_model(client, {}, 'fixture', ResearchContextOptions()) is client\n"
        "sends = []\n"
        "def respond(request):\n"
        "    sends.append(request.content)\n"
        "    return httpx.Response(200, json={'choices': [{'message': {'content': '{}'}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2}})\n"
        "with LLMClient(ModelConfig(base_url='https://offline.invalid/v1', model='offline'), api_key='offline-fixture-key', transport=httpx.MockTransport(respond)) as model:\n"
        "    legacy = research_context_model(model, {}, 'fixture', ResearchContextOptions())\n"
        "    legacy.complete('research', [{'role': 'user', 'content': 'fixture'}], Budget('topic-research-revision'))\n"
        "assert len(sends) == 1\n"
        "try:\n"
        "    research_context_model(client, {}, 'fixture', ResearchContextOptions(mode='core'))\n"
        "except ModelRequestRejected as error:\n"
        "    assert error.usage_state == 'none'\n"
        "    assert error.reason == 'research_context_core_unavailable'\n"
        "else:\n"
        "    raise AssertionError('missing optional core was silently ignored')\n",
        encoding="utf-8",
        newline="\n",
    )
    result = subprocess.run(
        [sys.executable, "-B", str(script)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        env={**os.environ, "PYTHONUTF8": "0"},
    )
    assert result.returncode == 0, result.stderr
