"""Independent PR checks run concurrently without sharing evidence identities."""

import html
import json
from collections import Counter
from threading import Barrier, Event, Lock

import pytest

from sage_vllm_daily.agents.harness import HarnessError
from sage_vllm_daily.topics import verification


def inputs(count=7):
    sources = [
        {
            "id": f"pr-vllm-{index}",
            "title": "Adapt KV cache metadata",
            "repository": "vllm-project/vllm",
            "summary": "Adapt the KV cache metadata transfer contract.",
            "evidenceLevel": "PR author description",
            "date": "2026-11-23T03:00:00Z",
        }
        for index in range(count)
    ]
    candidate = {
        "abstract": "",
        "researchQuestions": [],
        "sections": [],
        "taxonomy": [],
        "gaps": [],
        "prDecisions": [
            {"sourceId": source["id"], "relevance": "direct", "reason": "缓存契约发生改变。"}
            for source in sources
        ],
        "prProgress": [
            {
                "sourceId": source["id"],
                "problem": "本次目标是适配缓存元数据交接。",
                "optimization": "调整缓存元数据传输契约。",
                "effects_and_limits": "摘录未提供性能测量。",
            }
            for source in sources
        ],
    }
    return candidate, sources


def payload(value):
    decoded = html.unescape(html.unescape(value))
    return json.JSONDecoder().raw_decode(decoded[decoded.index("{") :])[0]


def accepted(schema, ids):
    return schema(
        approved=True,
        issues=[],
        supplementQueries=[],
        gapAssessments=[],
        prAssessments=[
            {
                "sourceId": source_id,
                "verdict": "supported",
                "relevanceSupported": True,
                "reason": "三段均由本PR的作者说明支撑。",
                "sourceIds": [source_id],
            }
            for source_id in ids
        ],
    )


def test_review_reaches_three_workers_and_merges_in_source_order(monkeypatch):
    candidate, sources = inputs()
    ids = [source["id"] for source in sources]
    lock = Lock()
    first_wave = Barrier(3)
    second_finished = Event()
    active = peak = 0
    finished = []

    def respond(role, system, value, schema, budget, **kwargs):
        nonlocal active, peak
        request = payload(value)
        own = request["requiredPRIds"]
        assert len(own) == 1
        assert [row["id"] for row in request["evidence"]] == own
        assert len(request["candidate"]["prProgress"]) == 1
        assert budget.max_seconds <= 30
        index = ids.index(own[0])
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            if index < 3:
                first_wave.wait(timeout=2)
            if index == 0:
                assert second_finished.wait(timeout=2)
            with lock:
                finished.append(own[0])
            if index == 1:
                second_finished.set()
            return accepted(schema, own)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(verification, "run_structured", respond)
    result = verification.review_candidate(
        "KV cache", candidate, {}, sources, object(), verification.Deadline()
    )
    assert verification.PR_REVIEW_WORKERS == peak == 3
    assert finished.index(ids[1]) < finished.index(ids[0])
    assert result["approved"]
    assert [row["sourceId"] for row in result["prAssessments"]] == ids
    assert [row["sourceIds"] for row in result["_reviewBatches"]] == [[value] for value in ids]
    # Keep the original per-PR 30-second cap while reserving time for the reader.
    assert verification.WORKFLOW_SECONDS == 360


@pytest.mark.parametrize("failure", ["transport", "deadline", "wrong_source"])
def test_one_failed_pr_does_not_discard_successful_neighbors(monkeypatch, failure):
    candidate, sources = inputs(4)
    ids = [source["id"] for source in sources]
    calls = Counter()
    lock = Lock()

    def respond(role, system, value, schema, budget, **kwargs):
        request = payload(value)
        own = request["requiredPRIds"]
        assert len(own) == 1
        with lock:
            calls[own[0]] += 1
        if own == [ids[1]]:
            if failure == "transport":
                raise HarnessError("Fixture transport failure")
            if failure == "deadline":
                raise verification.ResearchDeadline("Fixture deadline")
            return accepted(schema, [ids[0]])
        return accepted(schema, own)

    monkeypatch.setattr(verification, "run_structured", respond)
    result = verification.review_candidate(
        "KV cache", candidate, {}, sources, object(), verification.Deadline()
    )
    assert not result["approved"]
    assert [row["sourceId"] for row in result["prAssessments"]] == ids
    assert [
        row["sourceId"] for row in result["prAssessments"] if row["verdict"] == "supported"
    ] == [ids[0], *ids[2:]]
    rejected = result["prAssessments"][1]
    assert rejected["processingStatus"] == "pending"
    assert rejected["sourceIds"] == [ids[1]]
    assert calls[ids[1]] == (2 if failure == "wrong_source" else 1)
    assert all(calls[source_id] == 1 for source_id in ids if source_id != ids[1])
    assert [row["status"] for row in result["_reviewBatches"]] == [
        "complete",
        "pending",
        "complete",
        "complete",
    ]
    assert all(row["sourceIds"] == [ids[1]] for row in result["_diagnostics"])
    expected = {
        "transport": "model_error",
        "deadline": "deadline",
        "wrong_source": "review_pr_coverage",
    }
    assert all(row["code"] == expected[failure] for row in result["_diagnostics"])


def test_parallel_failures_keep_diagnostics_in_group_order(monkeypatch):
    candidate, sources = inputs(3)
    ids = [source["id"] for source in sources]
    second_failed = Event()

    def respond(role, system, value, schema, budget, **kwargs):
        own = payload(value)["requiredPRIds"]
        if own == [ids[0]]:
            assert second_failed.wait(timeout=2)
            raise HarnessError("First source failed later")
        if own == [ids[1]]:
            second_failed.set()
            raise verification.ResearchDeadline("Second source failed first")
        return accepted(schema, own)

    monkeypatch.setattr(verification, "run_structured", respond)
    result = verification.review_candidate(
        "KV cache", candidate, {}, sources, object(), verification.Deadline()
    )
    assert [(row["sourceIds"], row["code"]) for row in result["_diagnostics"]] == [
        ([ids[0]], "model_error"),
        ([ids[1]], "deadline"),
    ]
    assert result["prAssessments"][2]["verdict"] == "supported"


def test_gap_group_keeps_its_own_sources_and_server_scope(monkeypatch):
    candidate, sources = inputs(1)
    paper = {
        "id": "paper-1",
        "title": "Cache study",
        "summary": "One measured workload.",
        "evidenceLevel": "arXiv abstract",
        "date": "2026-11-23T03:00:00Z",
    }
    sources.append(paper)
    bindings = [source["id"] for source in sources]
    candidate["gaps"] = [
        {
            "id": "gap-1",
            "title": "待验证问题",
            "sourceIds": bindings,
            "observation": "局部测量。",
            "question": "其他负载如何？",
            "validation": "固定配置测试。",
        }
    ]

    def respond(role, system, value, schema, budget, **kwargs):
        request = payload(value)
        if request["requiredPRIds"]:
            return accepted(schema, request["requiredPRIds"])
        assert request["candidate"]["prProgress"] == []
        assert [row["id"] for row in request["evidence"]] == bindings
        assert request["requiredGapBindings"] == [{"gapId": "gap-1", "sourceIds": bindings}]
        return schema(
            approved=False,
            issues=[
                {
                    "kind": "overstated_gap",
                    "claim": "待验证问题",
                    "reason": "观察仍需限定。",
                    "sourceIds": bindings,
                }
            ],
            supplementQueries=[],
            prAssessments=[],
            gapAssessments=[
                {
                    "gapId": "gap-1",
                    "verdict": "unsupported",
                    "reason": "缺少限定。",
                    "sourceIds": bindings,
                }
            ],
        )

    monkeypatch.setattr(verification, "run_structured", respond)
    result = verification.review_candidate(
        "KV cache", candidate, {}, sources, object(), verification.Deadline()
    )
    assert not result["approved"]
    assert result["prAssessments"][0]["verdict"] == "supported"
    assert result["issues"][0]["scope"] == "gaps"
    assert result["gapAssessments"][0]["sourceIds"] == bindings
    assert [row["kind"] for row in result["_reviewBatches"]] == ["pr", "gaps"]
