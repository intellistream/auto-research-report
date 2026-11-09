import hashlib
import json

import httpx
from test_screen_wiring import DAY, NOW, REPO, item

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.search import editorial, focus, planning
from sage_vllm_daily.operators.search.shortlist import apply_shortlist
from sage_vllm_daily.retrieval.contracts import (
    GitHubSource,
    RetrievalRequest,
    ScreenCitation,
    ShortlistDecision,
    Window,
)


def test_runtime_recheck_rescues_evidenced_change_before_collection(tmp_path, monkeypatch):
    bodies = {
        1: "## Claims\n\nReuse processed weights and scales across engine restarts.",
        2: "## Changes\n\nAdd a token-count field to the response.",
        3: "## Changes\n\nAvoid temporary allocations in the benchmark fixture.",
    }
    phases, paths = [], []

    def github(request):
        paths.append(request.url.path)
        assert request.url.path == "/search/issues"
        return httpx.Response(
            200,
            json={
                "total_count": len(bodies),
                "incomplete_results": False,
                "items": [item(number, body) for number, body in bodies.items()],
            },
        )

    def call(self, batch, phase, prompt, *, context=None):
        phases.append((phase, [row["number"] for row in batch]))
        if phase == "shortlist":
            return {
                row["record_id"]: {
                    "id": f"p{index}",
                    "impact": "local",
                    "support": "direct",
                    "novelty": "independent",
                    "reason": "功能支持",
                    "evidence": [row["segments"][0]["id"]],
                }
                for index, row in enumerate(batch, 1)
            }
        return {
            row["record_id"]: {
                "id": f"p{index}",
                "verdict": "relevant"
                if phase == "runtime-recheck" and row["number"] == 1
                else "irrelevant",
                "reason": "支持权重重新挂载" if row["number"] == 1 else "仅修改测试或统计",
                "object": "权重缓存",
                "action": "复用处理后的权重",
                "evidence": row["segments"][0]["id"],
            }
            for index, row in enumerate(batch, 1)
        }

    monkeypatch.setattr(editorial.CompactScreen, "_call", call)
    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=[REPO], discovery_scope="merged")],
    )
    with httpx.Client(transport=httpx.MockTransport(github)) as client:
        selected, plan = planning.prepare_daily_collection(
            request,
            tmp_path,
            config=ModelConfig("https://example.com", "test"),
            client=client,
            now=lambda: NOW,
            input_policy=editorial.POLICY_V2,
        )
    rid = f"github:pull:{REPO}:1"
    assert paths == ["/search/issues"]
    assert phases == [("initial", [1, 2, 3]), ("runtime-recheck", [1, 3])]
    assert selected.sources[0].selected_records == [rid]
    assert plan["editorial"]["runtime_recheck"]["recovered"] == [rid]
    receipt = selected.sources[0].screening_receipts[0]
    assert (receipt.verdict, receipt.stage, receipt.attempt) == ("relevant", "bounded_review", 2)
    assert "Reuse processed weights" in receipt.citations[0].quote
    shortlisted, _ = apply_shortlist(
        selected.sources[0].screening_receipts,
        plan["inventory"],
        plan["editorial"],
        ModelConfig("https://example.com", "test"),
        tmp_path,
    )
    assert shortlisted[0].shortlist.status == "reserve"
    assert shortlisted[0].shortlist.citations == receipt.citations


def test_focus_retries_invalid_evidence_and_keeps_only_the_cited_source(tmp_path, monkeypatch):
    rid = f"github:pull:{REPO}:1"
    verified = "Share one RoPE cache across all layers. " + "Tested on H200. " * 75
    citations = [
        ScreenCitation(
            segment_id=f"s{i}",
            quote=quote,
            start=0,
            end=len(quote),
            sha256=hashlib.sha256(quote.encode()).hexdigest(),
            response_id="response" if i == 2 else None,
            source_field="/items/0/body" if i == 2 else None,
        )
        for i, quote in enumerate(("Enable a new buffer path.", verified), 1)
    ]
    prior = ShortlistDecision(
        status="selected", reason="需要细读", citations=citations, input_sha256="0" * 64
    )
    attempts, locations = [], []

    def read(response_id, field):
        locations.append((response_id, field))
        return verified + " Unrelated text."

    def ask(config, payload, correction, calls):
        candidate = payload["candidates"][0]
        attempts.append(correction)
        assert candidate["source_excerpts"][1]["text"] == citations[1].quote
        return focus.FocusReply.model_validate(
            {
                "focus": [
                    {
                        "id": candidate["id"],
                        "category": "resource",
                        "reason": "跨层共享缓存",
                        "evidence": ["e2" if correction else "e3"],
                    }
                ],
                "reserve": [],
            }
        )

    monkeypatch.setattr(focus, "_ask", ask)
    decisions, _ = focus.focus_shortlist(
        [{"record_id": rid, "title": "Share the cache"}],
        {rid: prior},
        ModelConfig("https://example.com", "test"),
        tmp_path,
        read_source=read,
    )
    assert len(attempts) == 2
    assert decisions[rid].citations == [citations[1]]
    assert locations == [("response", "/items/0/body")]


def test_focus_keeps_more_than_thirty_qualifying_prs_across_batches(tmp_path, monkeypatch):
    quote = "The CPU scheduler no longer repeatedly sums parked loads."
    citation = ScreenCitation(
        segment_id="s1",
        quote=quote,
        start=0,
        end=len(quote),
        sha256=hashlib.sha256(quote.encode()).hexdigest(),
    )
    prior = ShortlistDecision(
        status="selected",
        reason="进入比较",
        citations=[citation],
        input_sha256="0" * 64,
    )
    rows = [
        {"record_id": f"github:pull:{REPO}:{number}", "title": f"Change {number}"}
        for number in range(52)
    ]
    batches = []

    def ask(config, payload, correction, calls):
        batches.append(len(payload["candidates"]))
        assert len(payload["day_catalog"]) == 52
        assert "max_full_fetch" not in payload
        return focus.FocusReply.model_validate(
            {
                "focus": [
                    {
                        "id": row["id"],
                        "category": "resource",
                        "evidence": ["e1"],
                        "reason": "移除重复求和",
                    }
                    for row in payload["candidates"]
                ],
                "reserve": [],
            }
        )

    monkeypatch.setattr(focus, "_ask", ask)
    decisions, _ = focus.focus_shortlist(
        rows,
        {row["record_id"]: prior for row in rows},
        ModelConfig("https://example.com", "test"),
        tmp_path,
    )
    assert len(batches) == 2
    assert all(decision.status == "selected" for decision in decisions.values())


def test_focus_carries_the_verified_increment_for_a_prior_report(tmp_path, monkeypatch):
    rid = f"github:pull:{REPO}:1"
    body = (
        "## Overview\n\nUse the previously reported shared cache.\n\n"
        "## Validation\n\nThe new comparison confirms reuse after a restart."
    )
    row = {
        "record_id": rid,
        "title": "Reuse the cache after restarting",
        **editorial.make_segments(body, REPO, 1000, source_complete=True),
    }
    overview, validation = (segment["id"] for segment in row["segments"])
    row["shortlist_context"] = {
        "prior": {
            "status": "increment",
            "evidence": editorial._citation(row, validation, "The new comparison confirms reuse"),
        }
    }
    prior = ShortlistDecision(
        status="selected",
        reason="进入比较",
        input_sha256="0" * 64,
        citations=[editorial._citation(row, overview)],
    )
    attempts = []

    def ask(config, payload, correction, calls):
        (candidate,) = payload["candidates"]
        attempts.append(correction)
        assert candidate["prior"]["increment_evidence"] == ["e2"]
        return focus.FocusReply.model_validate(
            {
                "focus": [
                    {
                        "id": candidate["id"],
                        "category": "workload",
                        "evidence": ["e1"],
                        "reason": "新增重启后复用缓存的验证",
                    }
                ],
                "reserve": [],
            }
        )

    monkeypatch.setattr(focus, "_ask", ask)
    decisions, _ = focus.focus_shortlist(
        [row],
        {rid: prior},
        ModelConfig("https://example.com", "test"),
        tmp_path,
    )
    assert attempts == [""]
    assert [citation.segment_id for citation in decisions[rid].citations] == [overview, validation]


def test_focus_keeps_joint_and_reference_comparisons_separate(tmp_path, monkeypatch):
    rid = f"github:pull:{REPO}:1"
    body = (
        "## Overview\n\nUse FP8 MMA without dequantizing KV in full attention.\n\n"
        "## Validation\n\nOn one H200 at TP=1, compare with the base of both PRs.\n\n"
        "On four H200 GPUs at TP4, compare with BF16 KV and BF16 MMA."
    )
    row = {
        "record_id": rid,
        "title": "Use FP8 MMA",
        **editorial.make_segments(body, REPO, 1000, source_complete=True),
    }
    prior = ShortlistDecision(
        status="selected",
        reason="核对全注意力计算路径",
        input_sha256="0" * 64,
        citations=[editorial._citation(row, segment["id"]) for segment in row["segments"]],
    )
    joint = {"kind": "joint", "baseline": "base of both PRs", "conditions": "one H200 at TP=1"}
    reference = {
        "kind": "reference",
        "baseline": "BF16 KV and BF16 MMA",
        "conditions": "four H200 GPUs at TP4",
    }
    corrections = []

    def ask(config, payload, correction, calls):
        (candidate,) = payload["candidates"]
        corrections.append(correction)
        if correction:
            return focus.FocusReply.model_validate(
                {
                    "focus": [],
                    "reserve": [
                        {
                            "id": candidate["id"],
                            "reason": "服务测量来自联合版本",
                            "comparisons": [
                                joint,
                                reference,
                                {**joint, "conditions": "eight H200 GPUs"},
                            ],
                            "verified_resource": {
                                "reason": "全注意力改用 FP8 MMA，省去对 KV 的反量化",
                                "evidence": ["e1", "e2"],
                            },
                        }
                    ],
                }
            )
        return focus.FocusReply.model_validate(
            {
                "focus": [
                    {
                        "id": candidate["id"],
                        "category": "deployment",
                        "evidence": ["e1", "e2"],
                        "reason": "全注意力改用 FP8 MMA，省去对 KV 的反量化",
                        "comparisons": [joint, reference],
                    }
                ],
                "reserve": [],
            }
        )

    monkeypatch.setattr(focus, "_ask", ask)
    decisions, _ = focus.focus_shortlist(
        [row], {rid: prior}, ModelConfig("https://example.com", "test"), tmp_path
    )
    assert "部署结论需要可归因的配对对照" in corrections[1]
    assert len(corrections) == 2
    assert decisions[rid].status == "selected"
    report = json.loads((tmp_path / "shortlist-focus.json").read_bytes())
    assert report["batches"][0]["reply"]["focus"][0]["comparisons"] == [joint, reference]
    assert report["batches"][0]["validation_attempts"][1]["invalid_comparison_scopes"]
