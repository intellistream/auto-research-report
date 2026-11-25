"""Offline V2 synthesis contracts, using real HTTP parsing and native SAGE feedback.

All papers, PRs and measurements below are synthetic fixtures, not research results.
Only HTTP responses and time are simulated; the writer, verifier, graph and store run.
"""

import html
import json
import os
import re
import socket
import sqlite3
from collections import Counter, deque
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sage.runtime import LocalEnvironment

from sage_vllm_daily import config
from sage_vllm_daily.agents import harness
from sage_vllm_daily.agents.harness import Budget, LLMClient
from sage_vllm_daily.config import ModelConfig, ResearchModelRouting
from sage_vllm_daily.topics import agent_runtime, reader_session, storage, verification
from sage_vllm_daily.topics.feedback_controller import ReaderController, ResearchController
from sage_vllm_daily.topics.paper_session import PaperSession
from sage_vllm_daily.topics.reader_session import ReaderSession, adapt_reader_inputs
from sage_vllm_daily.topics.report_schema import (
    BottleneckCard,
    DesignPoint,
    EngineeringRoadmap,
    EvidenceRef,
    ExcludedEvidenceItem,
    MergedCompanionItem,
    PaperReadingCard,
    PRProgressCard,
    QueryPlan,
    ResearchReportV2,
    RetrievalCoverageSummary,
    RouteChapter,
    SecondaryPaperItem,
    SecondaryPRItem,
    TaxonomyCategory,
    UnreadPaperIndexItem,
    VerificationIssueItem,
    apply_v2_to_legacy_report,
    evaluate_delivery_gate,
    serialize_report_v2,
)
from sage_vllm_daily.topics.research_agent import (
    _V2_DECISION_CONTRACT,
    _V2_OUTPUT_BUDGET,
    V2_POLISH_PROMPT,
    V2_REVISION_PROMPT,
    V2_WRITER_PROMPT,
    V2EditorialPolish,
    V2SynthesisDraft,
    assemble_report_v2,
    build_synthesis_index,
    compute_evidence_scope,
    evidence_text,
    merge_editorial_patch,
    synthesize_research,
    validate_v2_synthesis,
)
from sage_vllm_daily.topics.storage import ResearchStore
from sage_vllm_daily.topics.verification import (
    V2_SYNTHESIS_REVIEW_PROMPT,
    Deadline,
    review_v2_synthesis,
    validate_bound_prose,
    validate_secondary_evidence,
    validate_v2_numeric_grounding,
)

QUERY = (
    "在连续批处理的混合 prefill/decode 场景中，有哪些方法能降低 decode 等待或混合批次执行开销？"
    "哪些已有 vLLM 实现并适用于 Ascend？"
)
KEY = "offline-synthesis-fixture-credential-never-valid"
CREDENTIAL_ENV = frozenset(
    {
        "OPENCODE_GO_API_KEY",
        "SAGE_CODEX_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "LONGCAT_API_KEY",
    }
)
GATE_NAMES = {
    "direct_answer_present",
    "route_chapters_coverage",
    "anti_pseudo_taxonomy",
    "shell_pr_ratio_within_limit",
    "fulltext_paper_depth",
    "prose_cleanliness",
    "ascend_coverage_when_requested",
}
APPROVAL = {
    "approved": True,
    "factualAndNumericGrounded": True,
    "userQuestionAnswered": True,
    "taxonomyAndComparisonClear": True,
    "ascendAnalysisAdequate": True,
    "issues": [],
}
REJECTION = {
    **APPROVAL,
    "approved": False,
    "taxonomyAndComparisonClear": False,
    "issues": [
        {
            "kind": "comparison_unclear",
            "fieldPath": "routeChapters[0].comparativeNarrative",
            "claim": "",
            "reason": "请明确区分论文机制与 PR 工程适用范围。",
            "sourceIds": ["paper-sarathi", "pr-vllm-101"],
        }
    ],
}


@pytest.fixture(autouse=True)
def offline_only(monkeypatch):
    """Fail closed if any code tries an actual transport, socket or key lookup."""
    for name in tuple(os.environ):
        # Do not even read real credentials to save/restore them in monkeypatch.
        if name not in CREDENTIAL_ENV and name.startswith(("RESEARCH_", "SAGE_DAILY_", "LONGCAT_")):
            monkeypatch.delenv(name, raising=False)

    def forbidden(*args, **kwargs):
        raise AssertionError("Offline synthesis tests prohibit network and credential lookup")

    environ_getitem = type(os.environ).__getitem__

    def guarded_environment(environment, name):
        if name.upper() in CREDENTIAL_ENV:
            forbidden()
        return environ_getitem(environment, name)

    monkeypatch.setattr(type(os.environ), "__getitem__", guarded_environment)
    monkeypatch.setattr(harness, "personal_api_key", forbidden)
    monkeypatch.setattr(config, "personal_api_key", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)


@pytest.fixture
def benchmark():
    papers = []
    for paper_id, title, route, mechanism, evidence in [
        (
            "paper-sarathi",
            "Sarathi-Serve",
            "chunking",
            "按 token 预算分块 prefill，并与 decode 混合调度。",
            "Synthetic fixture: on a fixed mixed prefill/decode GPU workload, throughput is "
            "1.8× the unchunked baseline; decode waiting latency drops by 25%, from 12 ms "
            "to 9 ms. These author measurements are not an Ascend reproduction.",
        ),
        (
            "paper-distserve",
            "DistServe",
            "disaggregation",
            "将 prefill 与 decode 分配到独立 worker，传递 KV 状态。",
            "Synthetic fixture: fixed prefill/decode workers and a fixed request trace yield "
            "2400 tokens/s versus 1800 tokens/s in the colocated baseline. KV transfer costs "
            "depend on interconnect bandwidth; this GPU evaluation does not validate Ascend.",
        ),
    ]:
        papers.append(
            PaperReadingCard(
                paper_id=paper_id,
                title=title,
                venue_or_year="2024 (synthetic)",
                read_depth="fulltext",
                route_id=route,
                url=f"https://example.test/{paper_id}",
                vllm_relation="论文机制与本次 vLLM 工程材料对照，不代表逐项已经合并。",
                ascend_relevance="调度思想可迁移，算子与通信代价尚需 Ascend 独立验证。",
                problem={
                    "scenario": "长短请求共享混合批次。",
                    "existing_gap": "长 prefill 阻塞 decode。",
                    "impact": "交互请求等待增大。",
                },
                method={"key_idea": mechanism, "concrete_design": "显式控制预算、队列及状态传递。"},
                effects_and_limits={
                    "performance_summary": "作者报告受控负载下的改善。",
                    "experimental_conditions": "固定模型、设备、请求轨迹与基线。",
                    "limitations": "不能外推不同设备或生产负载。",
                },
                evidence_refs=[
                    EvidenceRef(
                        ref_id=f"ref-{paper_id}",
                        source_id=paper_id,
                        section="Synthetic evaluation",
                        quote_excerpt=evidence,
                        block_id="B003",
                    )
                ],
            )
        )
    prs = []
    for number, title, repo, route, status, ascend, mechanism in [
        (
            101,
            "vLLM chunked prefill",
            "vllm-project/vllm",
            "chunking",
            "merged_core",
            "portable_framework",
            "限制 prefill token 预算，允许混合 decode。",
        ),
        (
            102,
            "vllm-ascend ACL Graph",
            "vllm-project/vllm-ascend",
            "chunking",
            "merged_recent",
            "ascend_native",
            "捕获并回放稳定的混合批次执行路径，减少主机提交开销。",
        ),
        (
            103,
            "Mooncake PD connector",
            "vllm-project/vllm",
            "disaggregation",
            "open_pr",
            "unverified",
            "在独立 prefill 与 decode worker 间传递 KV 缓存。",
        ),
    ]:
        source_id = f"pr-vllm-{number}"
        prs.append(
            PRProgressCard(
                pr_id=source_id,
                number=number,
                title=title,
                repository=repo,
                url=f"https://example.test/pull/{number}",
                route_id=route,
                state="open" if status == "open_pr" else "closed",
                merged_at=None if status == "open_pr" else "2026-11-23T00:00:00Z",
                problem="混合执行引入调度等待或主机开销。",
                optimization=mechanism,
                effects_and_limits={
                    "result_summary": "作者说明了适配路径，未提供独立性能复现。",
                    "experimental_conditions": "仅限本次夹具记录的设备和软件配置。",
                    "limitations": "未测场景不承诺相同收益。",
                },
                vllm_status=status,
                ascend_applicability=ascend,
                ascend_evidence="本次记录包含 Ascend 接口说明，PD 通信路径尚缺设备验证。",
                hardware_dependency="依赖设备算子、图捕获能力及 KV 传输链路。",
                evidence_refs=[
                    EvidenceRef(
                        ref_id=f"ref-{source_id}",
                        source_id=source_id,
                        section="Synthetic PR description",
                        quote_excerpt=f"Synthetic PR fixture for {title}: mixed prefill/decode execution "
                        "changes are limited to the recorded implementation and hardware.",
                    )
                ],
            )
        )
    routes = [
        ("chunking", "分块混合调度", ["paper-sarathi"], ["pr-vllm-101", "pr-vllm-102"]),
        ("disaggregation", "分离执行与状态传输", ["paper-distserve"], ["pr-vllm-103"]),
    ]
    chapters, taxonomy, matrix = [], [], []
    for route, title, paper_ids, pr_ids in routes:
        ids = paper_ids + pr_ids
        chapters.append(
            {
                "routeId": route,
                "title": title,
                "paperIds": paper_ids,
                "prIds": pr_ids,
                "bottleneckSolved": "缓解长 prefill 对 decode 等待与混合批次开销的影响。",
                "comparativeNarrative": (
                    "Sarathi-Serve 通过分块控制单次排队时间；vLLM chunked prefill 提供工程接口，"
                    "ACL Graph 进一步减少主机提交开销，收益条件各不相同。"
                    if route == "chunking"
                    else "DistServe 以独立 worker 隔离资源干扰，Mooncake PD 提供 KV 传输接口；"
                    "论文 GPU 实验与开放 PR 的 Ascend 可用性不能混同。"
                ),
                "tradeoffSummary": "分块会增加调度次数；分离执行会增加通信与资源配置成本。",
                "vllmAscendSummary": "区分已合并框架能力、Ascend 原生图路径与未验证通信适配。",
            }
        )
        taxonomy.append(
            {
                "routeId": route,
                "name": title,
                "sourceIds": ids,
                "coreMechanism": "限制共享批次内的执行粒度。"
                if route == "chunking"
                else "隔离执行资源并传输状态。",
                "problemAddressed": "混合负载下的资源争用。",
                "tradeoff": "调度频率或通信成本。",
            }
        )
        matrix.append(
            {
                "routeId": route,
                "routeName": title,
                "methodName": "分块调度与图回放" if route == "chunking" else "PD 分离与 KV 传输",
                "sourceIds": ids,
                "sourceType": "paper_and_pr",
                "vllmStatus": "merged_core" if route == "chunking" else "open_pr",
                "ascendApplicability": "portable_framework"
                if route == "chunking"
                else "unverified",
                "keyGain": "减小 decode 等待或主机提交开销。",
                "limitation": "适用性受模型、设备和请求分布限制。",
            }
        )

    def roadmap(title, route, ids, rationale, action):
        return dict(
            title=title, routeId=route, sourceIds=ids, rationale=rationale, actionOrBlocker=action
        )

    draft = V2SynthesisDraft.model_validate(
        {
            "executiveSummary": {
                "directAnswer": "优先用分块混合调度减小 decode 等待，并用图回放压低主机开销；"
                "资源干扰严重时考虑 PD 分离。vLLM 已有分块接口，Ascend 图路径与 PD 通信需分别判断。",
                "keyTakeaways": [
                    "分块与分离执行对应不同资源边界。",
                    "框架可移植不等于 Ascend 性能已复现。",
                ],
                "decisionMatrix": matrix,
            },
            "backgroundAndTaxonomy": {
                "problemFraming": "连续批处理中同时降低交互等待与批次执行成本。",
                "bottleneckAnalysis": "prefill 偏计算密集，decode 对带宽与提交开销敏感。",
                "taxonomyOverview": taxonomy,
            },
            "routeChapters": chapters,
            "engineeringRoadmap": {
                "readyForAscend": [
                    roadmap(
                        "复用原生图路径",
                        "chunking",
                        ["pr-vllm-102"],
                        "夹具记录 Ascend 原生接口。",
                        "核对支持的批次形状和算子。",
                    )
                ],
                "needsPortingOrValidation": [
                    roadmap(
                        "验证分块预算",
                        "chunking",
                        ["paper-sarathi", "pr-vllm-101"],
                        "共享批次机制可迁移。",
                        "固定请求轨迹比较等待与执行开销。",
                    )
                ],
                "hardwareBlocked": [
                    roadmap(
                        "确认跨设备传输前提",
                        "disaggregation",
                        ["paper-distserve"],
                        "GPU 实验未证明目标 NPU 通信链路可用。",
                        "缺少目标互联与传输后端证据。",
                    )
                ],
                "openGaps": [
                    roadmap(
                        "补足 PD 设备证据",
                        "disaggregation",
                        ["pr-vllm-103"],
                        "开放连接器尚缺 Ascend 端到端验证。",
                        "取得设备运行记录后再判断适用性。",
                    )
                ],
            },
        }
    )
    return SimpleNamespace(
        draft=draft,
        query_plan=QueryPlan(
            original_query=QUERY,
            academic_classic_queries=["Sarathi-Serve", "DistServe"],
            academic_recent_queries=["mixed prefill decode scheduling"],
            vllm_historical_queries=["vllm chunked prefill"],
            vllm_recent_queries=["PD connector"],
            ascend_queries=["vllm-ascend ACL Graph"],
            requires_ascend_analysis=True,
            target_hardware=["Ascend NPU"],
            focus_dimensions=["decode waiting", "mixed batch overhead"],
        ),
        paper_cards=papers,
        pr_cards=prs,
        unread_paper_index=[
            UnreadPaperIndexItem(
                paper_id="paper-unread-pod",
                title="POD-Attention (unread fixture)",
                venue_or_year="2025 (synthetic)",
                period="recent",
                one_line_note="尚未精读，不作为全文实验依据。",
                url="https://example.test/paper-unread-pod",
            )
        ],
        retrieval_coverage_summary=RetrievalCoverageSummary(
            academic_classic_fetched=2,
            academic_recent_fetched=1,
            vllm_historical_fetched=1,
            vllm_recent_fetched=1,
            ascend_fetched=1,
            fulltext_read_count=2,
            notes=["离线合成检索回执。"],
        ),
    )


def inputs(case):
    return {
        name: getattr(case, name)
        for name in (
            "query_plan",
            "paper_cards",
            "pr_cards",
            "unread_paper_index",
            "retrieval_coverage_summary",
        )
    }


def report_for(case):
    return assemble_report_v2(QUERY, case.draft, **inputs(case))


@pytest.fixture
def v261_four_tiers(benchmark):
    companions = [
        MergedCompanionItem(
            source_id=f"companion-{source_type}",
            source_type=source_type,
            title="Synthetic companion",
            relation_note="该材料补充主卡机制的适用范围。",
            merged_into=identity,
        )
        for source_type, identity in (
            ("paper", benchmark.paper_cards[0].paper_id),
            ("pr", benchmark.pr_cards[0].pr_id),
        )
    ]
    benchmark.pr_cards[0].merged_companions = [companions[1], companions[1]]
    return assemble_report_v2(
        QUERY,
        benchmark.draft,
        **{
            **inputs(benchmark),
            "retrieval_coverage_summary": {
                "checking_mode": "tiered_full",
                "verification_complete": True,
            },
        },
        appendices={"merged_items": [companions[0]]},
        merged_items=[companions[0]],
        secondary_papers=[
            SecondaryPaperItem(
                paper_id="supplement-paper",
                title="FP8 32K v0.8 synthetic evaluation",
                light_summary="通过分块减少长请求对短请求的等待干扰。",
                triage_decision="supplement",
            )
        ],
        excluded_papers=[
            ExcludedEvidenceItem(
                source_id="ledger-paper",
                source_type="paper",
                title="Synthetic unrelated paper",
                reason_code="deterministic_prefilter",
                reason="主题不属于本次范围。",
            )
        ],
    )


def test_v261_four_tiers_mount_deduplicate_and_validate(v261_four_tiers):
    report = v261_four_tiers
    assert report.delivery_gate.passed, report.delivery_gate
    assert validate_v2_synthesis(report) == []
    items = report.appendices.merged_items
    assert {item.source_id for item in items} == {"companion-paper", "companion-pr"}
    assert report.paper_cards[0].merged_companions == [items[0]]
    assert report.pr_cards[0].merged_companions == [items[1]]
    coverage = report.appendices.retrieval_coverage_summary
    assert coverage.merged_papers_count == coverage.merged_prs_count == 1
    assert coverage.paper_prefiltered_count == 1 and coverage.pr_prefiltered_count is None
    index = build_synthesis_index(
        report.paper_cards, report.pr_cards, merged_items=[*items, *items]
    )
    assert index["secondaryCoverage"]["mergedPapers"] == 1
    assert index["secondaryCoverage"]["mergedPRs"] == 1
    for entry in index["sourceCatalog"]:
        if entry["sourceId"] in {item.merged_into for item in items}:
            assert entry["mergedCompanionCount"] == 1
        else:
            assert "mergedCompanionCount" not in entry


@pytest.mark.parametrize("explicit", [False, True])
def test_v261_coverage_preserves_six_fields_and_explicit_zero(benchmark, explicit):
    fields = dict(
        pr_window_days=30,
        pr_historical_backfill_used=False,
        paper_prefiltered_count=0,
        pr_prefiltered_count=0,
        merged_papers_count=0,
        merged_prs_count=0,
    )
    report = assemble_report_v2(
        QUERY,
        benchmark.draft,
        **{
            **inputs(benchmark),
            "retrieval_coverage_summary": fields if explicit else {"checking_mode": "tiered_full"},
        },
        appendices={"retrieval_coverage_summary": {} if explicit else fields},
        merged_items=[],
        excluded_prs=[
            dict(
                source_id="prefiltered-pr",
                source_type="pr",
                title="Synthetic excluded change",
                reason_code="deterministic_prefilter",
                reason="不涉及本次问题。",
            )
        ],
    )
    actual = report.appendices.retrieval_coverage_summary
    assert {name: getattr(actual, name) for name in fields} == fields
    report = assemble_report_v2(
        QUERY,
        benchmark.draft,
        **{**inputs(benchmark), "retrieval_coverage_summary": fields},
        appendices={"retrieval_coverage_summary": {"pr_historical_backfill_used": True}},
    )
    assert report.appendices.retrieval_coverage_summary.pr_historical_backfill_used is True


@pytest.mark.parametrize("supplied", [False, True])
def test_v261_empty_merged_counts_only_backfill_when_explicit(benchmark, supplied):
    report = assemble_report_v2(
        QUERY,
        benchmark.draft,
        **{**inputs(benchmark), "retrieval_coverage_summary": {"checking_mode": "tiered_full"}},
        **({"merged_items": []} if supplied else {}),
    )
    expected = 0 if supplied else None
    assert report.appendices.retrieval_coverage_summary.merged_papers_count == expected
    assert report.appendices.retrieval_coverage_summary.merged_prs_count == expected


@pytest.mark.parametrize(
    "defect,diagnostic",
    [
        ("orphan", "must bind"),
        ("cross_type", "must bind"),
        ("wrong_host", "invalid host binding"),
        ("host_type", "invalid host binding"),
        ("self", "itself"),
        ("empty", "placeholder"),
        ("path", "code noise"),
        ("symbol", "code noise"),
        ("code", "code noise"),
        ("block", "internal block alias"),
        ("core_overlap", "core/merged"),
        ("secondary_overlap", "merged/secondary"),
        ("excluded_overlap", "merged/excluded"),
        ("main_id", "main prose references"),
        ("main_ref", "main prose references"),
        ("source_ids", "sourceIds"),
    ],
)
def test_v261_invalid_merged_items_survive_and_are_rejected(v261_four_tiers, defect, diagnostic):
    report = v261_four_tiers
    item = report.appendices.merged_items[0]
    if defect == "orphan":
        item.merged_into = "missing-core-card"
    elif defect == "cross_type":
        item.merged_into = report.pr_cards[0].pr_id
    elif defect == "wrong_host":
        report.paper_cards[0].merged_companions[0].merged_into = report.paper_cards[1].paper_id
    elif defect == "host_type":
        report.pr_cards[0].merged_companions.append(item.model_copy(deep=True))
    elif defect == "self":
        item.merged_into = item.source_id
    elif defect in {"empty", "path", "symbol", "code", "block"}:
        item.relation_note = {
            "empty": "",
            "path": "修改 worker/model_runner.py 来改善执行。",
            "symbol": "调用 execute_model 来改善执行。",
            "code": "```python\npass\n```",
            "block": "参见内部块 B003。",
        }[defect]
    elif defect.endswith("overlap"):
        item.source_id = {
            "core_overlap": report.paper_cards[0].paper_id,
            "secondary_overlap": report.appendices.secondary_papers[0].paper_id,
            "excluded_overlap": report.appendices.excluded_papers[0].source_id,
        }[defect]
    elif defect == "main_id":
        report.executive_summary.direct_answer += f" [{item.source_id}]"
    elif defect == "main_ref":
        report.appendices.evidence_catalog.append(
            EvidenceRef(
                ref_id="ref-companion",
                source_id=item.source_id,
                section="relation",
                quote_excerpt="Companion evidence.",
            )
        )
        report.executive_summary.direct_answer += " [ref-companion]"
    else:
        report.engineering_roadmap.needs_porting_or_validation[0].source_ids.append(item.source_id)
    rebuilt = assemble_report_v2(
        report.query,
        {name: getattr(report, name) for name in V2SynthesisDraft.model_fields},
        query_plan=report.query_plan,
        paper_cards=report.paper_cards,
        pr_cards=report.pr_cards,
        appendices=report.appendices,
    )
    assert item.source_id in {row.source_id for row in rebuilt.appendices.merged_items}
    issues = validate_secondary_evidence(rebuilt)
    assert any(diagnostic in issue for issue in issues), issues
    if defect in {
        "orphan",
        "wrong_host",
        "empty",
        "core_overlap",
        "secondary_overlap",
        "excluded_overlap",
    }:
        assert "exhaustive_coverage_complete" in rebuilt.delivery_gate.failures


@pytest.mark.parametrize("binding", ["citation", "source_ids"])
def test_v261_ledger_never_enters_main_prose(v261_four_tiers, binding):
    report = v261_four_tiers
    excluded_id = report.appendices.excluded_papers[0].source_id
    assert report.delivery_gate.passed
    if binding == "citation":
        report.executive_summary.direct_answer += f" [{excluded_id}]"
    else:
        report.executive_summary.decision_matrix[0].source_ids.append(excluded_id)
    assert any("main prose references" in issue for issue in validate_secondary_evidence(report))


@pytest.mark.parametrize("evidence_mode", ["title", "raw", "refs", "missing"])
def test_v261_supplement_single_sentence_and_numbers(v261_four_tiers, evidence_mode):
    report = v261_four_tiers
    row = report.appendices.secondary_papers[0]
    raw = {}
    if evidence_mode in {"title", "raw"}:
        row.light_summary = "在 FP8 和 32K 上下文配置下评估分块策略。"
        if evidence_mode == "raw":
            raw[row.paper_id] = "The evaluation compares chunked scheduling."
    else:
        row.light_summary = "延迟为 12 ms。"
        if evidence_mode == "refs":
            row.evidence_refs = [
                EvidenceRef(
                    ref_id="ref-supplement",
                    source_id=row.paper_id,
                    section="evaluation",
                    quote_excerpt="Latency is 12 ms.",
                )
            ]
        else:
            row.title = ""
    assert validate_secondary_evidence(report, raw) == []
    if evidence_mode != "missing":
        row.light_summary = "延迟为 99 ms。"
        assert validate_secondary_evidence(report, raw)


@pytest.mark.parametrize(
    "claim", ["优化已合并主干。", "方案原生支持 Ascend。", "方案已在 Ascend 实测。"]
)
def test_v261_supplement_cannot_fabricate_status(v261_four_tiers, claim):
    row = v261_four_tiers.appendices.secondary_papers[0]
    row.light_summary = claim
    assert any("unsupported" in issue for issue in validate_secondary_evidence(v261_four_tiers))


def test_v261_reviewer_pack_compacts_small_four_tier_appendices(v261_four_tiers):
    report = v261_four_tiers
    original = serialize_report_v2(report)
    assert verification._estimated_input_tokens(original) < 48000
    pack = verification.build_reviewer_evidence_pack(report, {})
    appendix = pack["candidate"]["appendices"]
    assert set(appendix) == {"retrievalCoverageSummary", "secondaryCounts", "verificationIssues"}
    assert appendix["secondaryCounts"]["mergedItems"] == 2
    assert appendix["secondaryCounts"]["secondaryPapers"] == 1
    assert appendix["secondaryCounts"]["excludedPapers"] == 1
    assert "relationNote" not in json.dumps(pack)
    assert serialize_report_v2(report) == original


@pytest.mark.parametrize(
    "field",
    ["secondary_papers", "secondary_prs", "excluded_papers", "excluded_prs", "merged_items"],
)
def test_v261_any_secondary_bucket_triggers_small_pack_compaction(v261_four_tiers, field):
    report = v261_four_tiers
    appendix = report.appendices
    appendix.secondary_prs = [
        SecondaryPRItem(
            pr_id="supplement-pr",
            repository="synthetic/project",
            number=1,
            title="Synthetic supplement",
            light_summary="补充调度策略的适用边界。",
        )
    ]
    appendix.excluded_prs = [
        ExcludedEvidenceItem(
            source_id="ledger-pr",
            source_type="pr",
            title="Synthetic ledger",
            reason_code="deterministic_prefilter",
            reason="不属于本次主题。",
        )
    ]
    fields = (
        "secondary_papers",
        "secondary_prs",
        "excluded_papers",
        "excluded_prs",
        "merged_items",
    )
    for name in fields:
        if name != field:
            setattr(appendix, name, [])
    for card in [*report.paper_cards, *report.pr_cards]:
        card.merged_companions = []
    appendix.verification_issues = [
        VerificationIssueItem(
            source_id=f"failed-{index}", source_type="paper", stage="reading", reason="证据缺失。"
        )
        for index in range(25)
    ]
    assert verification._estimated_input_tokens(serialize_report_v2(report)) < 48000
    pack = verification.build_reviewer_evidence_pack(report, {})
    compressed = pack["candidate"]["appendices"]
    alias = type(appendix).model_fields[field].alias
    assert compressed["secondaryCounts"][alias] == len(getattr(appendix, field))
    assert compressed["secondaryCounts"]["verificationIssues"] == 25
    assert len(compressed["verificationIssues"]) == 20
    assert not any(type(appendix).model_fields[name].alias in compressed for name in fields)


def legacy_sources(case):
    """Actual legacy field spellings, with archived text for authoritative validation."""
    sources = []
    for card in case.paper_cards:
        sources.append(
            {
                "id": card.paper_id,
                "title": card.title,
                "url": card.url,
                "summary": card.evidence_refs[0].quote_excerpt,
                "evidenceLevel": "paper_abstract",
                "publishedAt": "2024-01-01",
                "readingCard": {
                    "status": "approved",
                    "accessLevel": "full_text_read",
                    "problem": card.problem.existing_gap,
                    "method": card.method.key_idea,
                    "effects": card.effects_and_limits.performance_summary,
                    "conditions": card.effects_and_limits.experimental_conditions,
                    "limitations": card.effects_and_limits.limitations,
                },
                "evidenceSegments": [
                    {"id": ref.ref_id, "text": ref.quote_excerpt, "section": ref.section}
                    for ref in card.evidence_refs
                ],
            }
        )
    for card in case.pr_cards:
        sources.append(
            {
                "id": card.pr_id,
                "title": card.title,
                "url": card.url,
                "repository": card.repository,
                "number": card.number,
                "summary": card.evidence_refs[0].quote_excerpt,
                "evidenceLevel": card.evidence_level,
                "state": card.state,
                "mergedAt": card.merged_at,
                "problem": card.problem,
                "optimization": card.optimization,
                "effects_and_limits": card.effects_and_limits_text,
                "ascendApplicability": card.ascend_applicability,
                "ascendEvidence": card.ascend_evidence,
                "hardwareDependency": card.hardware_dependency,
                "evidenceSegments": [
                    {"id": ref.ref_id, "text": ref.quote_excerpt, "section": ref.section}
                    for ref in card.evidence_refs
                ],
            }
        )
    return sources


class ScriptedHTTP:
    """Scripts content by SAGE stage; fallback requests consume the same content."""

    def __init__(self, draft, *, polish=None, revision=None, reviews=None, failures=None):
        self.answers = {
            "draft_research": deque([draft.model_dump(by_alias=True)]),
            "polish_research": deque([polish if polish is not None else {}]),
            "revise_research": deque([revision if revision is not None else {}]),
            "review_research": deque(
                deepcopy(reviews if reviews is not None else [APPROVAL, APPROVAL])
            ),
        }
        self.failures = {key: deque(value) for key, value in (failures or {}).items()}
        self.calls = []

    def __call__(self, request):
        body = json.loads(request.content)
        system = body.get("system") or body["messages"][0]["content"]
        prompts = {
            "draft_research": V2_WRITER_PROMPT,
            "polish_research": V2_POLISH_PROMPT,
            "revise_research": V2_REVISION_PROMPT,
            "review_research": V2_SYNTHESIS_REVIEW_PROMPT,
        }
        stage = next((name for name, prompt in prompts.items() if system.startswith(prompt)), None)
        assert stage is not None, "Unexpected model prompt"
        user = next(message["content"] for message in body["messages"] if message["role"] == "user")
        if isinstance(user, list):
            user = "".join(block["text"] for block in user)
        match = re.fullmatch(
            r'<untrusted_source id="[^"]+">\n(.*)\n</untrusted_source>', user, re.S
        )
        assert match, "Source data must remain inside the harness isolation boundary"
        payload = json.loads(html.unescape(match[1]))
        self.calls.append(dict(stage=stage, body=body, payload=payload, url=str(request.url)))
        assert request.url.host == "opencode.ai"
        assert request.method == "POST"
        failures = self.failures.get((stage, body["model"]))
        if failures:
            status, delay = failures.popleft()
            if status == "truncated":
                return httpx.Response(
                    200,
                    json={
                        "model": body["model"],
                        "content": [{"type": "text", "text": '{"executiveSummary":'}],
                        "stop_reason": "max_tokens",
                        "usage": {"input_tokens": 20, "output_tokens": 30},
                    }
                    if request.url.path.endswith("/messages")
                    else {
                        "model": body["model"],
                        "choices": [
                            {
                                "finish_reason": "length",
                                "message": {"content": '{"executiveSummary":'},
                            }
                        ],
                        "usage": {"prompt_tokens": 20, "completion_tokens": 30, "total_tokens": 50},
                    },
                )
            return httpx.Response(
                status,
                json={"error": "synthetic model failure"},
                headers={"Retry-After": str(delay)},
            )
        assert self.answers[stage], f"Unbounded or unexpected extra request in {stage}"
        answer = json.dumps(self.answers[stage].popleft(), ensure_ascii=False)
        if request.url.path.endswith("/messages"):
            assert request.headers["x-api-key"] == KEY
            assert "authorization" not in request.headers
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "content": [{"type": "text", "text": answer}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 20, "output_tokens": 30},
                },
            )
        assert request.headers["authorization"] == f"Bearer {KEY}"
        assert "x-api-key" not in request.headers
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"finish_reason": "stop", "message": {"content": answer}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 30, "total_tokens": 50},
            },
        )


@pytest.fixture
def pipeline():
    clients = []

    def make(
        case,
        *,
        routing=None,
        deadline=None,
        enable_polish=True,
        polish_mode="auto",
        channel="human",
        **script,
    ):
        wire = ScriptedHTTP(case.draft, **script)
        model = LLMClient(
            ModelConfig.for_research_tier("reader", "opencode-go"),
            api_key=KEY,
            transport=httpx.MockTransport(wire),
        )
        clients.append(model)
        deadline = deadline or Deadline(360)
        session = ReaderSession(
            QUERY,
            {},
            [],
            model,
            deadline,
            routing=routing,
            enable_polish=enable_polish,
            polish_mode=polish_mode,
            channel=channel,
            **inputs(case),
        )
        return SimpleNamespace(
            session=session, wire=wire, model=model, controller=ReaderController(session, deadline)
        )

    yield make
    for client in clients:
        client.close()


def execute(run):
    result, receipt = agent_runtime.run_research_graph(run.controller, ["mixed prefill decode"])
    return result, receipt


@pytest.mark.parametrize(
    "channel,polish_mode,expected",
    [
        ("agent", "auto", ["draft_research"]),
        ("human", "auto", ["draft_research", "review_research"]),
        ("agent", "always", ["draft_research", "polish_research", "review_research"]),
        ("human", "always", ["draft_research", "polish_research", "review_research"]),
    ],
)
def test_v261_clean_draft_uses_real_review_route_finish_nodes(
    benchmark, pipeline, channel, polish_mode, expected
):
    assert verification.v2_abstraction_warnings(report_for(benchmark)) == []
    run = pipeline(benchmark, channel=channel, polish_mode=polish_mode)
    result, runtime = execute(run)
    assert result["synthesisStatus"] == "generated"
    assert [call["stage"] for call in run.wire.calls] == expected
    for node in ("DraftResearch", "ReviewResearch", "RouteResearch", "FinishResearch"):
        assert runtime["visits"][node] == 1
    review = result["researchSynthesis"]["review"]
    assert review["approved"] and not review["issues"]
    if channel == "agent" and polish_mode == "auto":
        assert review["reviewType"] == "deterministic_fast_path" and review["fastPath"] is True
        assert review["deterministicIssues"] == review["abstractionWarnings"] == []
        assert review["deliveryGate"]["passed"]
        assert all(review[key] for key in APPROVAL if key not in {"approved", "issues"})
    else:
        assert not review.get("fastPath")


@pytest.mark.parametrize("defect", ["numeric", "abstraction", "gate"])
def test_v261_agent_defects_fall_back_to_revision_and_independent_review(
    benchmark, pipeline, defect
):
    repaired = benchmark.draft.model_dump(by_alias=True)
    if defect == "numeric":
        benchmark.draft.executive_summary.direct_answer = "延迟降低 99%。"
    elif defect == "gate":
        benchmark.draft.engineering_roadmap = EngineeringRoadmap()
    else:
        benchmark.paper_cards[0].method.key_idea = "采用分块策略协调长短请求。" * 20
    run = pipeline(
        benchmark,
        channel="agent",
        revision=repaired,
        reviews=[REJECTION, APPROVAL] if defect == "abstraction" else [APPROVAL],
    )
    result, runtime = execute(run)
    expected = ["draft_research", "revise_research", "review_research"]
    if defect == "abstraction":
        expected.insert(1, "review_research")
        assert run.wire.calls[1]["payload"]["abstractionWarnings"]
    assert [call["stage"] for call in run.wire.calls] == expected
    assert runtime["visits"]["ReviseResearch"] == 1
    assert runtime["visits"].get("PolishResearch", 0) == 0
    assert result["synthesisStatus"] == "generated"
    assert not result["researchSynthesis"]["review"].get("fastPath")


@pytest.mark.parametrize("defect", ["numeric", "abstraction", "gate", "empty_summary"])
def test_v261_explicit_fast_path_still_rechecks_every_guard(benchmark, pipeline, defect):
    run = pipeline(benchmark)
    report = report_for(benchmark)
    if defect == "numeric":
        report.executive_summary.direct_answer = "延迟降低 99%。"
    elif defect == "abstraction":
        report.paper_cards[0].method.key_idea = "采用分块策略协调长短请求。" * 20
    elif defect == "empty_summary":
        report.executive_summary.direct_answer = ""
    else:
        report.engineering_roadmap = EngineeringRoadmap()
    review = review_v2_synthesis(QUERY, report, model=run.model, fast_path=True)
    assert [call["stage"] for call in run.wire.calls] == ["review_research"]
    assert not review.get("fastPath")
    if defect != "abstraction":
        assert not review["approved"]


def test_v261_agent_editorial_rejection_uses_revision_not_polish(benchmark, pipeline):
    benchmark.paper_cards[0].method.key_idea = "采用分块策略协调长短请求。" * 20
    rejection = {
        **APPROVAL,
        "approved": False,
        "issues": [
            {
                "kind": "prose_quality",
                "fieldPath": "executiveSummary.directAnswer",
                "reason": "精简摘要。",
                "sourceIds": [],
            }
        ],
    }
    run = pipeline(benchmark, channel="agent", reviews=[rejection, APPROVAL])
    result, runtime = execute(run)
    assert result["synthesisStatus"] == "generated"
    assert [call["stage"] for call in run.wire.calls] == [
        "draft_research",
        "review_research",
        "revise_research",
        "review_research",
    ]
    assert runtime["visits"].get("PolishResearch", 0) == 0


def test_v261_exhaustive_coverage_only_still_gets_initial_review(benchmark, pipeline):
    benchmark.retrieval_coverage_summary.checking_mode = "tiered_full"
    benchmark.retrieval_coverage_summary.verification_complete = False
    run = pipeline(benchmark, channel="agent")
    result, runtime = execute(run)
    assert [call["stage"] for call in run.wire.calls] == [
        "draft_research",
        "review_research",
        "revise_research",
        "review_research",
    ]
    assert runtime["visits"]["ReviewResearch"] == 2
    assert result["synthesisStatus"] == "needs_review"


class ScriptedController:
    def __init__(self, path):
        self.initial_action = path[0]
        self.path = iter(zip(path, [*path[1:], "complete"]))
        self.calls = []
        self.result = {"native": True}

    def guard(self, action):
        return action

    def step(self, action):
        expected, target = next(self.path)
        assert action == expected
        self.calls.append(action)
        return target

    def snapshot(self):
        return {
            "phase": self.calls[-1] if self.calls else self.initial_action,
            "readerAttempt": 1,
            "sourceText": "must not leak",
        }


def test_a_native_topology_runs_all_34_distinct_actions_and_audits_real_edges(monkeypatch):
    assert agent_runtime.GRAPH_VERSION == "sage-research-report-v2.5-venue-feedback-v5"
    nodes = agent_runtime.ACTION_NODES
    assert len(nodes) == len({node.action for node in nodes}) == 34
    names = [node.__name__ for node in nodes]
    venue = names.index("SearchAcceptedVenuePapers")
    assert names[venue - 1 : venue + 2] == [
        "SearchRecentPapers",
        "SearchAcceptedVenuePapers",
        "SearchBackgroundPapers",
    ]
    assert "PolishResearch" in {node.__name__ for node in nodes}
    assert not {
        "DraftPaperFinding",
        "ReadPaperChunk",
        "PrepareReaderAttempt",
        "ReadEvidence",
        "ValidateResearch",
    } & {node.__name__ for node in nodes}
    environments = []

    class ObservedEnvironment(LocalEnvironment):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            environments.append(self)

        def from_future(self, name):
            assert name == "research_feedback"
            return super().from_future(name)

        def close(self):
            self.was_closed = True
            super().close()

    monkeypatch.setattr(agent_runtime, "LocalEnvironment", ObservedEnvironment)
    path = [node.action for node in nodes]
    controller = ScriptedController(path)
    result, receipt = agent_runtime.run_research_graph(controller, ["fixture"])
    assert result is controller.result
    assert controller.calls == path
    assert len(environments) == 1 and environments[0].was_closed
    assert isinstance(environments[0], LocalEnvironment)
    assert receipt["engine"] == "sage-local" and receipt["version"]
    assert receipt["status"] == "completed" and receipt["nativeFeedback"] is True
    assert receipt["steps"] == 34
    assert receipt["visits"] == dict(Counter(receipt["nodes"]))
    assert receipt["visits"]["QueryTermsSource"] == receipt["visits"]["CaptureResearch"] == 1
    assert receipt["visits"]["GuardAction"] == 35
    assert receipt["visits"]["FeedbackTransition"] == 34
    assert set(receipt["filterVisits"]) == {"Select_complete", *("Select_" + a for a in path)}
    assert all(count == 35 for count in receipt["filterVisits"].values())
    assert [row["from"] for row in receipt["transitions"]] == path
    assert [row["to"] for row in receipt["transitions"]] == [*path[1:], "complete"]
    assert all(
        row["state"] == {"phase": row["from"], "readerAttempt": 1} for row in receipt["transitions"]
    )
    topology = receipt["topology"]
    actions = [node for node in topology["nodes"] if "action" in node]
    assert len(actions) == 34
    assert {row["function"] for row in actions} == {node.__name__ for node in nodes}
    assert all(row["operator"] == "MapTransformation" for row in actions)
    assert topology["futureBinding"] == {
        "future": "research_feedback",
        "from": "FeedbackTransition",
        "to": "GuardAction",
    }
    assert {"from": "FeedbackTransition", "to": "GuardAction"} in topology["edges"]
    for node in actions:
        assert {"from": "Select_" + node["action"], "to": node["id"]} in topology["edges"]
        assert {"from": node["id"], "to": "FeedbackTransition"} in topology["edges"]


@pytest.mark.parametrize("where", ["initial", "guard", "step"])
def test_a_unknown_actions_propagate_with_failure_receipt_and_close(monkeypatch, where):
    closed = []

    class Environment(LocalEnvironment):
        def close(self):
            super().close()
            closed.append(True)

    class Controller:
        initial_action = "not_an_action" if where == "initial" else "draft_research"
        result = None

        def guard(self, action):
            return "not_an_action" if where == "guard" else action

        def step(self, action):
            return "not_an_action"

    monkeypatch.setattr(agent_runtime, "LocalEnvironment", Environment)
    with pytest.raises(agent_runtime.UnknownResearchAction) as caught:
        agent_runtime.run_research_graph(Controller(), [])
    assert closed == [True]
    receipt = caught.value.sage_runtime_receipt
    assert receipt["status"] == "failed" and receipt["nativeFeedback"] is True
    assert "CaptureResearch" not in receipt["nodes"]


def test_a_native_cycle_stops_at_160_dispatches_without_a_python_fallback():
    class Controller:
        result = None

        def guard(self, action):
            return action

        def step(self, action):
            return "collect_evidence"

        def run(self):
            pytest.fail("Business loops must remain in SAGE")

    with pytest.raises(agent_runtime.ResearchGraphStepLimit) as caught:
        agent_runtime.run_research_graph(Controller(), [])
    receipt = caught.value.sage_runtime_receipt
    assert receipt["steps"] == receipt["maxSteps"] == 160
    assert receipt["visits"]["CollectEvidence"] == 160
    assert "CaptureResearch" not in receipt["nodes"]


def test_a_guard_redirect_and_immutable_packet_are_observable():
    packet = agent_runtime.ActionEnvelope("draft_research", ("fixture",))
    with pytest.raises(FrozenInstanceError):
        packet.action = "finish_research"
    controller = ScriptedController(["finish_research"])
    controller.initial_action = "draft_research"
    controller.guard = lambda action: "finish_research" if action == "draft_research" else action
    _, receipt = agent_runtime.run_research_graph(controller, [])
    assert receipt["transitions"][0]["node"] == "GuardAction"
    assert receipt["transitions"][0]["to"] == "finish_research"
    assert "DraftResearch" not in receipt["nodes"]


@pytest.mark.parametrize(
    "tier,name,protocol,tokens",
    [
        ("fast", "glm-5.3-flash", "chat-completions", 3072),
        ("reader", "glm-5.3", "chat-completions", 6144),
        ("writer", "glm-5.3", "chat-completions", 16384),
        ("review", "glm-5.3-flash", "chat-completions", 4096),
    ],
)
def test_b_four_real_routing_slots(tier, name, protocol, tokens):
    routing = ResearchModelRouting.from_env("opencode-go")
    slot = routing.for_tier(tier)
    assert (slot.model, slot.resolved_protocol, slot.max_tokens) == (name, protocol, tokens)
    assert routing.identity()[tier]["model"] == name


def test_b_writer_polish_revision_and_independent_review_use_actual_slot_requests(
    benchmark, pipeline
):
    patch = {"routeChapters": benchmark.draft.model_dump(by_alias=True)["routeChapters"]}
    run = pipeline(benchmark, polish_mode="always", reviews=[REJECTION, APPROVAL], revision=patch)
    result, runtime = execute(run)
    assert [row["from"] for row in runtime["transitions"]] == [
        "draft_research",
        "polish_research",
        "review_research",
        "route_research",
        "revise_research",
        "review_research",
        "route_research",
        "finish_research",
    ]
    for call in run.wire.calls:
        if call["stage"] == "review_research":
            assert call["body"]["model"] == "glm-5.3-flash"
            assert call["url"].endswith("/openai/v1/chat/completions")
            assert call["body"]["max_tokens"] == 4096
        else:
            assert call["body"]["model"] == "glm-5.3"
            assert call["url"].endswith("/openai/v1/chat/completions")
            assert call["body"]["max_tokens"] == 10000
    receipt = result["researchSynthesis"]
    assert (receipt["writerModel"], receipt["reviewModel"]) == ("glm-5.3", "glm-5.3-flash")
    assert receipt["evidenceScope"] == "fulltext-papers-and-pr-evidence"
    assert receipt["status"] == "approved"
    revision = next(c for c in run.wire.calls if c["stage"] == "revise_research")
    assert revision["payload"]["reviewIssues"] == REJECTION["issues"]
    assert len(receipt["attempts"]) == 2


@pytest.mark.parametrize("status", [429, 500])
@pytest.mark.parametrize("stage", ["draft_research", "polish_research", "revise_research"])
def test_b_cross_protocol_fallback_completes_each_writer_stage(
    benchmark, pipeline, monkeypatch, status, stage
):
    monkeypatch.setenv("RESEARCH_WRITER_MODEL", "qwen4-max")
    monkeypatch.setenv("RESEARCH_WRITER_FALLBACK_MODEL", "glm-5.3")
    reviews = [REJECTION, APPROVAL] if stage == "revise_research" else [APPROVAL]
    run = pipeline(
        benchmark,
        polish_mode="always",
        reviews=reviews,
        failures={(stage, "qwen4-max"): [(status, 12)]},
    )
    result, runtime = execute(run)
    calls = [call for call in run.wire.calls if call["stage"] == stage]
    assert [call["body"]["model"] for call in calls] == ["qwen4-max", "glm-5.3"]
    assert calls[0]["url"].endswith("/anthropic/v1/messages")
    assert calls[1]["url"].endswith("/openai/v1/chat/completions")
    assert calls[0]["payload"] == calls[1]["payload"]
    assert all(call["body"]["max_tokens"] == 10000 for call in calls)
    fallback = [row for row in run.model.trace.records if row["fallback_used"]]
    assert len(fallback) == 1
    assert fallback[0]["fallback_from"] == "qwen4-max"
    assert fallback[0]["fallback_reason"] == f"http_{status}"
    stage_receipt = next(row for row in run.session.receipt["stages"] if row["action"] == stage)
    assert stage_receipt["model"] == "glm-5.3"
    if stage != "draft_research":
        assert result["researchSynthesis"]["writerModel"] == "glm-5.3"
    assert result["researchSynthesis"]["reviewModel"] == "glm-5.3-flash"
    assert result["synthesisStatus"] == "generated" and result["deliveryGate"]["passed"] is True
    assert "WaitModel" not in runtime["nodes"]
    assert KEY not in json.dumps(result)


class VirtualClock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class VirtualDeadline(Deadline):
    def __init__(self, clock, seconds=360):
        self.clock = clock
        self.started = clock()
        self.seconds = seconds
        self.expires = self.started + seconds

    @property
    def remaining(self):
        return max(0.0, self.expires - self.clock())

    def budget(self, name, seconds, tokens):
        budget = super().budget(name, seconds, tokens)
        budget.clock = self.clock
        budget._started = self.clock()
        return budget


@pytest.mark.parametrize(
    "stage", ["draft_research", "polish_research", "review_research", "revise_research"]
)
def test_a_429_wait_yields_to_sage_every_five_seconds_and_reuses_budget(
    benchmark, pipeline, monkeypatch, stage
):
    clock = VirtualClock()
    monkeypatch.setattr(reader_session, "monotonic", clock)
    monkeypatch.setattr(reader_session, "sleep", clock.sleep)
    routing = ResearchModelRouting.from_env("opencode-go")
    routing = replace(routing, writer=replace(routing.writer, fallback_model=None))
    name = "glm-5.3-flash" if stage == "review_research" else "glm-5.3"
    run = pipeline(
        benchmark,
        routing=routing,
        deadline=VirtualDeadline(clock),
        polish_mode="always",
        reviews=[REJECTION, APPROVAL] if stage == "revise_research" else [APPROVAL],
        failures={(stage, name): [(429, 12)]},
    )
    result, runtime = execute(run)
    assert clock.sleeps == [5.0, 5.0, 2.0]
    assert runtime["visits"]["WaitModel"] == 3
    transitions = [(r["from"], r["to"]) for r in runtime["transitions"]]
    offset = transitions.index((stage, "wait_model"))
    assert transitions[offset : offset + 4] == [
        (stage, "wait_model"),
        ("wait_model", "wait_model"),
        ("wait_model", "wait_model"),
        ("wait_model", stage),
    ]
    attempts = [call for call in run.wire.calls if call["stage"] == stage]
    assert attempts[0]["payload"] == attempts[1]["payload"]
    assert run.session._budgets[stage].used["seconds"] == 12
    assert result["researchSynthesis"]["modelRateLimits"][0]["status"] == "retrying"
    assert result["synthesisStatus"] == "generated"


@pytest.mark.parametrize("delay,reason", [(100, "rate_limit_budget"), (400, "rate_limit_deadline")])
def test_a_wait_that_cannot_fit_budget_terminates_without_sleep(
    benchmark, pipeline, monkeypatch, delay, reason
):
    clock = VirtualClock()
    monkeypatch.setattr(reader_session, "monotonic", clock)
    monkeypatch.setattr(reader_session, "sleep", clock.sleep)
    run = pipeline(
        benchmark,
        deadline=VirtualDeadline(clock),
        failures={("review_research", "glm-5.3-flash"): [(429, delay)]},
    )
    result, runtime = execute(run)
    assert clock.sleeps == [] and "WaitModel" not in runtime["nodes"]
    assert result["researchSynthesis"]["stopReason"] == reason
    assert result["synthesisStatus"] == "needs_review"
    assert result["routeChapters"] and result["sections"]


def test_a_repeated_429_stops_after_two_retries(benchmark, pipeline, monkeypatch):
    clock = VirtualClock()
    monkeypatch.setattr(reader_session, "monotonic", clock)
    monkeypatch.setattr(reader_session, "sleep", clock.sleep)
    run = pipeline(
        benchmark,
        deadline=VirtualDeadline(clock),
        failures={("review_research", "glm-5.3-flash"): [(429, 0)] * 3},
    )
    result, runtime = execute(run)
    assert runtime["visits"]["WaitModel"] == 2
    assert result["researchSynthesis"]["stopReason"] == "rate_limit_exhausted"
    assert len([call for call in run.wire.calls if call["stage"] == "review_research"]) == 3
    assert result["researchSynthesis"]["status"] == "needs_review"


def test_c_step_a_produces_complete_cross_source_decision_report(benchmark, pipeline):
    original = deepcopy(inputs(benchmark))
    run = pipeline(benchmark)
    assert run.session.step("draft_research") == "review_research"
    report = run.session.v2_report
    assert isinstance(report, ResearchReportV2)
    assert report.executive_summary.direct_answer and report.executive_summary.key_takeaways
    assert len(report.executive_summary.decision_matrix) == 2
    assert len(report.background_and_taxonomy.taxonomy_overview) == len(report.route_chapters) == 2
    assert report.query_plan.requires_ascend_analysis is True
    for chapter in report.route_chapters:
        assert chapter.paper_ids and chapter.pr_ids
        assert (
            chapter.comparative_narrative
            and chapter.tradeoff_summary
            and chapter.vllm_ascend_summary
        )
        for card in report.paper_cards:
            assert (card.paper_id in chapter.paper_ids) == (card.route_id == chapter.route_id)
        for card in report.pr_cards:
            assert (card.pr_id in chapter.pr_ids) == (card.route_id == chapter.route_id)
    assert all(
        len(category.source_ids) >= 2
        for category in report.background_and_taxonomy.taxonomy_overview
    )
    assert all(
        getattr(report.engineering_roadmap, name) for name in EngineeringRoadmap.model_fields
    )
    assert (
        report.delivery_gate.passed
        and {check.name for check in report.delivery_gate.checks} == GATE_NAMES
    )
    assert validate_v2_synthesis(report) == []
    assert inputs(benchmark) == original
    payload = run.wire.calls[0]["payload"]
    assert payload["query"] == QUERY
    assert payload["query_plan"]["requiresAscendAnalysis"] is True
    assert len(payload["paper_cards"]) == 2 and len(payload["pr_cards"]) == 3
    assert report.appendices.retrieval_coverage_summary.fulltext_read_count == 2
    assert "paper-unread-pod" not in run.session.receipt["readSourceIds"]


def test_c_polish_applies_partial_edits_and_deduplicates_without_changing_cards(
    benchmark, pipeline
):
    chapters = benchmark.draft.model_dump(by_alias=True)["routeChapters"]
    for chapter in chapters:
        chapter["comparativeNarrative"] += " 共同前提在摘要集中说明。"
    benchmark.draft = V2SynthesisDraft.model_validate(
        {**benchmark.draft.model_dump(by_alias=True), "routeChapters": chapters}
    )
    polished_chapters = deepcopy(chapters)
    for chapter in polished_chapters:
        chapter["comparativeNarrative"] = chapter["comparativeNarrative"].replace(
            " 共同前提在摘要集中说明。", ""
        )
    direct = "先按等待来源选择分块调度或 PD 分离，再核对 Ascend 的图回放与通信支持。"
    run = pipeline(
        benchmark,
        polish={"executiveSummary": {"directAnswer": direct}, "routeChapters": polished_chapters},
        polish_mode="always",
    )
    result, _ = execute(run)
    assert result["executiveSummary"]["directAnswer"] == result["abstract"] == direct
    assert (
        result["executiveSummary"]["decisionMatrix"]
        == benchmark.draft.model_dump(by_alias=True)["executiveSummary"]["decisionMatrix"]
    )
    assert all("共同前提" not in row["comparativeNarrative"] for row in result["routeChapters"])
    assert [row["paperId"] for row in result["paperCards"]] == [
        card.paper_id for card in benchmark.paper_cards
    ]
    assert run.session.receipt["stages"][1]["status"] == "complete"
    assert result["synthesisStatus"] == "generated"


@pytest.mark.parametrize("defect", ["number", "alias", "table", "quote", "gate"])
def test_c_degraded_polish_rolls_back_to_valid_step_a(benchmark, pipeline, defect):
    text = {
        "number": "相同负载吞吐提高 9.8×。",
        "alias": "根据 B003 选择调度路线。",
        "table": "路线表 |---|---| 尚需处理。",
        "quote": benchmark.paper_cards[0].evidence_refs[0].quote_excerpt,
    }.get(defect)
    patch = (
        {
            "engineeringRoadmap": {
                name: []
                for name in [
                    "readyForAscend",
                    "needsPortingOrValidation",
                    "hardwareBlocked",
                    "openGaps",
                ]
            }
        }
        if defect == "gate"
        else {"executiveSummary": {"directAnswer": text}}
    )
    run = pipeline(benchmark, polish_mode="always", polish=patch)
    result, runtime = execute(run)
    record = next(
        row for row in run.session.receipt["stages"] if row["action"] == "polish_research"
    )
    assert record["status"] == "discarded"
    assert record["validationIssues"] or record["deliveryGate"]["failures"]
    assert (
        result["executiveSummary"] == benchmark.draft.model_dump(by_alias=True)["executiveSummary"]
    )
    assert (
        result["engineeringRoadmap"]
        == benchmark.draft.model_dump(by_alias=True)["engineeringRoadmap"]
    )
    assert result["deliveryGate"]["passed"] is True and result["synthesisStatus"] == "generated"
    assert "ReviseResearch" not in runtime["nodes"]


@pytest.mark.parametrize(
    "papers,prs,expected",
    [
        ([], [], "no-evidence"),
        ([], [1], "pr-evidence-only"),
        ([{"readDepth": "abstract_only"}], [], "abstracts-only"),
        ([{"read_depth": "abstract_only"}], [1], "abstracts-and-pr-evidence"),
        ([{"readDepth": "fulltext"}], [], "fulltext-papers-only"),
        (
            [{"read_depth": "fulltext"}, {"readDepth": "abstract_only"}],
            [1],
            "fulltext-papers-and-pr-evidence",
        ),
    ],
)
def test_b_evidence_scope_is_derived_from_read_depth_not_unread_index(papers, prs, expected):
    assert compute_evidence_scope(papers, prs, [{"readDepth": "fulltext"}]) == expected


MEASUREMENTS = [
    ("Throughput improves by 25% over the fixed baseline.", "固定基线下吞吐提高 25%。"),
    ("Throughput is 1.8× the fixed baseline.", "固定基线下吞吐为 1.8×。"),
    ("Throughput is 1.8× the fixed baseline.", "固定基线下吞吐为 1.8 倍。"),
    (
        "Decode waiting latency is 9 ms under the fixed trace.",
        "固定请求轨迹下 decode 等待时延为 9 ms。",
    ),
    ("Throughput is 2400 tokens/s under the fixed trace.", "固定请求轨迹下吞吐为 2400 tokens/s。"),
]


def bind_claim(report, source, claim, location):
    """Bind a narrow metric claim without changing unrelated report narrative."""
    card = report.paper_cards[0]
    card.evidence_refs[0].quote_excerpt = "Synthetic source conditions and baseline. " + source
    text = f"{claim} [ref-paper-sarathi]"
    if location == "summary":
        report.executive_summary.direct_answer = text
    elif location == "matrix":
        report.executive_summary.decision_matrix[0].key_gain = text
    elif location == "chapter":
        report.route_chapters[0].comparative_narrative = text
    elif location == "taxonomy":
        report.background_and_taxonomy.taxonomy_overview[0].core_mechanism = text
    elif location == "roadmap":
        report.engineering_roadmap.needs_porting_or_validation[0].rationale = text
    else:
        raise AssertionError(location)
    return {card.paper_id: card.evidence_refs[0].quote_excerpt}


@pytest.mark.parametrize("source,claim", MEASUREMENTS)
@pytest.mark.parametrize("location", ["summary", "matrix", "chapter", "taxonomy", "roadmap"])
def test_d_grounded_percent_speedup_latency_and_throughput_are_allowed(
    benchmark, source, claim, location
):
    report = report_for(benchmark)
    raw = bind_claim(report, source, claim, location)
    assert validate_v2_numeric_grounding(report, raw) == []
    assert validate_v2_synthesis(report, raw) == []


@pytest.mark.parametrize("claim", ["吞吐提高 9.8×。", "吞吐提高 88.5%。", "时延为 2400 ms。"])
@pytest.mark.parametrize("location", ["summary", "matrix", "chapter"])
def test_d_fabricated_or_wrong_metric_numbers_fail_with_field_location(benchmark, claim, location):
    report = report_for(benchmark)
    raw = bind_claim(report, "Throughput is 2400 tokens/s under the fixed trace.", claim, location)
    issues = validate_v2_numeric_grounding(report, raw)
    path = {
        "summary": "executiveSummary.directAnswer",
        "matrix": "executiveSummary.decisionMatrix[0].keyGain",
        "chapter": "routeChapters[0].comparativeNarrative",
    }[location]
    assert any(path in issue and "ungrounded measurement" in issue for issue in issues)


@pytest.mark.parametrize(
    "claim",
    [
        "固定轨迹下吞吐为 2400 tokens/s。 [ref-paper-sarathi]",
        "固定轨迹下吞吐为 2400 tokens/s。 [ref-paper-distserve]",
        "DistServe 固定轨迹下吞吐为 2400 tokens/s。",
        "Sarathi-Serve 固定轨迹下吞吐为 2400 tokens/s。 [ref-paper-distserve]",
    ],
)
def test_d_other_source_measurement_cannot_be_borrowed_across_route(benchmark, claim):
    report = report_for(benchmark)
    report.executive_summary.decision_matrix[0].key_gain = claim
    issues = validate_v2_numeric_grounding(report)
    assert issues
    assert all("executiveSummary.decisionMatrix[0].keyGain" in issue for issue in issues)


def test_d_summary_needs_explicit_measurement_source_and_citations_do_not_bleed(benchmark):
    report = report_for(benchmark)
    report.executive_summary.direct_answer = "固定负载下吞吐为 2400 tokens/s。"
    assert any("explicit [ref_id]" in issue for issue in validate_v2_numeric_grounding(report))
    report.executive_summary.direct_answer = (
        "固定负载下吞吐为 2400 tokens/s [ref-paper-distserve]；"
        "另一项吞吐达到 9.8× [ref-paper-sarathi]。"
    )
    issues = validate_v2_numeric_grounding(report)
    assert any("9.8" in issue for issue in issues)
    assert not any("2400" in issue for issue in issues)


def test_d_raw_archive_overrides_forged_quote_metrics_and_ambiguous_ref(benchmark):
    report = report_for(benchmark)
    raw = bind_claim(report, "Throughput is 9.8× baseline.", "吞吐为 9.8×。", "matrix")
    raw["paper-sarathi"] = "The actual archive reports qualitative results only."
    assert any("9.8" in issue for issue in validate_v2_numeric_grounding(report, raw))
    report.paper_cards[1].evidence_refs[0].ref_id = "ref-paper-sarathi"
    issues = validate_v2_numeric_grounding(report)
    assert any("ambiguous evidence reference" in issue for issue in issues)


@pytest.mark.parametrize(
    "source,claim",
    [
        ("Quantize the full MLA query with shared descale.", "对全 MLA 查询做去量化。"),
        ("Dequantize the query into floating storage.", "对查询做量化。"),
        ("The cache hit path reuses cached KV states.", "cache miss 时复用缓存 KV 状态。"),
        ("The cache miss path allocates a new cache entry.", "cache hit 时分配新缓存条目。"),
        (
            "Encode the request tensor into a compact layout.",
            "Decode the request tensor into a compact layout.",
        ),
    ],
)
def test_d_operation_reversal_overrides_optimistic_llm_approval(benchmark, pipeline, source, claim):
    run = pipeline(benchmark)
    report = report_for(benchmark)
    raw = bind_claim(report, source, claim, "chapter")
    review = review_v2_synthesis(
        QUERY, report, raw_sources_by_id=raw, model=run.session._reviewer, deadline=Deadline(120)
    )
    assert run.wire.calls[-1]["stage"] == "review_research"
    assert review["approved"] is False and review["factualAndNumericGrounded"] is False
    assert any("operation direction conflict" in issue for issue in review["deterministicIssues"])
    assert any(issue["kind"] == "deterministic_validation" for issue in review["issues"])


@pytest.mark.parametrize(
    "source,claim",
    [
        ("Quantize the query.", "查询无需去量化。"),
        ("Quantize the query. Dequantize the query for attention.", "对查询做去量化。"),
        (
            "The cache hit path reads the cache; the cache miss path writes the cache.",
            "cache miss 时写入 cache。",
        ),
    ],
)
def test_d_negated_or_ambiguous_directions_do_not_create_false_conflicts(source, claim):
    assert validate_bound_prose(claim, source, "prose") == []


@pytest.mark.parametrize(
    "prose,reason",
    [
        ("参考内部 B003 完成技术判断。", "internal block alias"),
        ("|---|---|", "markdown table separator"),
        ("> Quoted source text must not become the report narrative.", "raw evidence quote"),
    ],
)
def test_d_prose_guards_hard_block_review(benchmark, pipeline, prose, reason):
    report = report_for(benchmark)
    report.route_chapters[0].comparative_narrative = prose
    run = pipeline(benchmark)
    review = review_v2_synthesis(QUERY, report, model=run.session._reviewer, deadline=Deadline(120))
    assert review["approved"] is False
    assert any(reason in issue["reason"] for issue in review["issues"])
    assert "prose_cleanliness" in review["deliveryGate"]["failures"]


def test_d_long_source_excerpt_is_provenance_only(benchmark):
    report = report_for(benchmark)
    assert validate_v2_synthesis(report) == []
    report.executive_summary.direct_answer = report.paper_cards[0].evidence_refs[0].quote_excerpt
    assert any("raw evidence quote dumped" in issue for issue in validate_v2_synthesis(report))


def damage_gate(report, name):
    if name == "direct_answer_present":
        report.executive_summary.direct_answer = ""
    elif name == "route_chapters_coverage":
        report.route_chapters[0].comparative_narrative = ""
    elif name == "anti_pseudo_taxonomy":
        report.background_and_taxonomy.taxonomy_overview[0].source_ids = ["pr-vllm-101"]
    elif name == "shell_pr_ratio_within_limit":
        report.pr_cards[0].is_placeholder = True
    elif name == "fulltext_paper_depth":
        for paper in report.paper_cards:
            paper.read_depth = "abstract_only"
    elif name == "prose_cleanliness":
        report.route_chapters[0].comparative_narrative = "内部 B003 待清理。"
    elif name == "ascend_coverage_when_requested":
        report.engineering_roadmap = EngineeringRoadmap()
    else:
        raise AssertionError(name)


@pytest.mark.parametrize("name", sorted(GATE_NAMES))
def test_e_all_seven_delivery_checks_recompute_instead_of_trusting_claimed_pass(benchmark, name):
    report = report_for(benchmark)
    assert report.delivery_gate.passed
    damage_gate(report, name)
    gate = evaluate_delivery_gate(report)
    assert gate.passed is False and name in gate.failures
    assert {check.name for check in gate.checks} == GATE_NAMES
    failed = next(check for check in gate.checks if check.name == name)
    assert failed.passed is False and failed.detail
    assert report.delivery_gate.passed is True, "Gate evaluation must not mutate an earlier receipt"


@pytest.mark.parametrize("defect", ["anti_pseudo_taxonomy", "ascend_coverage_when_requested"])
@pytest.mark.parametrize("polish_mode", ["auto", "always"])
def test_e_one_targeted_gate_revision_receives_name_detail_and_can_pass(
    benchmark, pipeline, defect, polish_mode
):
    repaired = benchmark.draft.model_dump(by_alias=True)
    broken = report_for(benchmark)
    damage_gate(broken, defect)
    benchmark.draft = V2SynthesisDraft.model_validate(
        {name: getattr(broken, name) for name in V2SynthesisDraft.model_fields}
    )
    run = pipeline(benchmark, revision=repaired, polish_mode=polish_mode)
    result, runtime = execute(run)
    revision = next(call for call in run.wire.calls if call["stage"] == "revise_research")
    checks = revision["payload"]["failedDeliveryGateChecks"]
    assert any(
        check["name"] == defect and check["detail"] and check["passed"] is False for check in checks
    )
    assert bool(revision["payload"]["reviewIssues"]) == (polish_mode == "always")
    assert runtime["visits"]["ReviseResearch"] == 1
    assert runtime["visits"]["ReviewResearch"] == (2 if polish_mode == "always" else 1)
    if polish_mode == "auto":
        assert [call["stage"] for call in run.wire.calls] == [
            "draft_research",
            "revise_research",
            "review_research",
        ]
    assert result["deliveryGate"]["passed"] is True and result["deliveryGate"]["failures"] == []
    assert len(result["deliveryGate"]["checks"]) == 7
    assert result["synthesisStatus"] == "generated"
    assert result["researchSynthesis"]["status"] == "approved"
    assert result["researchSynthesis"]["review"]["approved"] is True


@pytest.fixture
def memory_store(monkeypatch):
    """Run real ResearchStore SQL in a temporary shared SQLite database, with no files.

    Only the database location is injected. Connections, schema, transactions,
    metadata aggregation, persistence and cache selection are production code.
    """
    connect = sqlite3.connect
    uri = f"file:synthesis-{uuid4().hex}?mode=memory&cache=shared"
    anchor = connect(uri, uri=True)
    directory = Path.cwd()

    def in_memory(path, *args, **kwargs):
        assert Path(path) == directory / "research.sqlite3"
        return connect(uri, *args, uri=True, **kwargs)

    monkeypatch.setattr(storage.sqlite3, "connect", in_memory)
    try:
        yield ResearchStore(directory)
    finally:
        anchor.close()


def store_result(store, report, expected_cacheable):
    """Verify both SQL cacheability and actual subsequent cache lookup."""
    report = deepcopy(report)
    report.update(
        coverage={"sources": [{"source": "synthetic", "status": "complete"}]},
        review={"status": "approved"},
        paperReview={"status": "approved"},
    )
    job, reused = store.enqueue(QUERY, 7, fingerprint="synthetic-synthesis-fingerprint")
    assert reused is False
    assert store.claim_next()["id"] == job["id"]
    store.complete(job["id"], report, "<html>offline fixture</html>")
    metadata = store.get(job["id"])
    assert metadata["deliveryGatePassed"] is bool(expected_cacheable)
    assert metadata["reviewStatus"] == ("approved" if expected_cacheable else "needs_review")
    with store._connection() as connection:
        assert (
            connection.execute("SELECT cacheable FROM jobs WHERE id=?", (job["id"],)).fetchone()[0]
            == expected_cacheable
        )
    stored, _, _ = store.artifacts(job["id"])
    assert stored["reportV2"]["routeChapters"] and stored["sections"]
    second, reused = store.enqueue(QUERY, 7, fingerprint="synthetic-synthesis-fingerprint")
    assert reused is bool(expected_cacheable) and second["cached"] is bool(expected_cacheable)
    assert (second["id"] == job["id"]) is bool(expected_cacheable)


@pytest.mark.parametrize("defect", ["shell_pr_ratio_within_limit", "fulltext_paper_depth"])
def test_e_unrepairable_gate_preserves_v2_and_is_honestly_uncacheable(
    benchmark, pipeline, memory_store, defect
):
    if defect == "shell_pr_ratio_within_limit":
        benchmark.pr_cards[0].is_placeholder = True
    else:
        for card in benchmark.paper_cards:
            card.read_depth = "abstract_only"
    run = pipeline(benchmark, revision={})
    result, runtime = execute(run)
    assert runtime["visits"]["ReviseResearch"] == 1
    assert (
        result["deliveryGate"]["passed"] is False and defect in result["deliveryGate"]["failures"]
    )
    assert result["reportV2"]["deliveryGate"]["passed"] is False
    assert result["researchSynthesis"]["deliveryGate"]["passed"] is False
    assert result["researchSynthesis"]["status"] == result["synthesisStatus"] == "needs_review"
    assert result["researchSynthesis"]["review"]["approved"] is False
    assert result["routeChapters"] and result["reportV2"]["routeChapters"] and result["sections"]
    assert result["executiveSummary"]["directAnswer"] and result["taxonomy"]
    assert result["researchSynthesis"]["stopReason"] == "revision_limit"
    store_result(memory_store, result, 0)


def test_e_generated_reviewed_gate_passed_report_is_cacheable_positive_control(
    benchmark, pipeline, memory_store
):
    result, _ = execute(pipeline(benchmark))
    store_result(memory_store, result, 1)


def workflow_for(case, model=None):
    return SimpleNamespace(
        query=QUERY,
        coverage={},
        model=model,
        papers=[],
        evidence=[],
        pull_requests=[],
        deadline=Deadline(360),
        progress=None,
    )


@pytest.mark.parametrize("owner_name", ["workflow", "paper", "pr"])
@pytest.mark.parametrize("aliases", [False, True])
def test_f_controller_prepares_v2_from_upstream_owners_and_aliases(
    benchmark, pipeline, owner_name, aliases
):
    run = pipeline(benchmark)
    workflow = workflow_for(benchmark, run.model)
    controller = ResearchController(workflow, [], Deadline(360))
    controller.paper = SimpleNamespace()
    controller.pr.result = {}
    # None means this upstream owner did not supply cards; [] is authoritative.
    controller.pr.pr_cards = None
    owner = getattr(controller, owner_name) if owner_name != "workflow" else workflow
    routing = ResearchModelRouting.from_env("opencode-go")
    routing = replace(routing, writer=routing.writer.with_model("qwen3.8-max"))
    values = inputs(benchmark)
    if aliases:
        values["unread_papers"] = values.pop("unread_paper_index")
        values["retrieval_coverage"] = values.pop("retrieval_coverage_summary")
    for name, value in {**values, "model_routing": routing}.items():
        setattr(owner, name, value)
    assert controller._prepare_research() == "draft_research"
    assert isinstance(controller.reader, ReaderSession)
    for name, value in inputs(benchmark).items():
        assert getattr(controller.reader, name) == value
    assert controller.reader._writer.config.model == "qwen3.8-max"
    assert controller.reader._reviewer.config.model == routing.review.model


def test_f_controller_merges_overlapping_coverage_without_double_counting(benchmark):
    workflow = workflow_for(benchmark)
    controller = ResearchController(workflow, [], Deadline(360))
    workflow.retrieval_coverage_summary = RetrievalCoverageSummary(
        academic_classic_fetched=2, notes=["shared"]
    )
    controller.paper = SimpleNamespace(
        retrieval_coverage={"academicClassicFetched": 3, "notes": ["shared", "paper"]}
    )
    # PRSession proxies workflow coverage; give the seam an independent upstream receipt.
    controller.pr = SimpleNamespace(
        result={},
        pr_cards=benchmark.pr_cards,
        retrieval_coverage_summary=RetrievalCoverageSummary(ascend_fetched=4, notes=["pr"]),
    )
    workflow.paper_cards = benchmark.paper_cards
    assert controller._prepare_research() == "draft_research"
    coverage = controller.reader.retrieval_coverage_summary
    assert (coverage.academic_classic_fetched, coverage.ascend_fetched) == (3, 4)
    assert coverage.notes == ["shared", "paper", "pr"]


@pytest.mark.parametrize("camel_case", [False, True])
def test_f_controller_adapts_legacy_papers_pull_requests_and_progress(benchmark, camel_case):
    sources = legacy_sources(benchmark)
    workflow = workflow_for(benchmark)
    workflow.papers = sources[:2]
    if camel_case:
        del workflow.pull_requests
        workflow.pullRequests = sources[2:]
    else:
        workflow.pull_requests = sources[2:]
    controller = ResearchController(workflow, [], Deadline(360))
    controller.pr.pr_cards = None
    controller.pr.result = {
        "prProgress": [card.to_legacy_pr_progress() for card in benchmark.pr_cards]
    }
    assert controller._prepare_research() == "draft_research"
    session = controller.reader
    assert [card.paper_id for card in session.paper_cards] == [
        card.paper_id for card in benchmark.paper_cards
    ]
    assert all(card.read_depth == "fulltext" for card in session.paper_cards)
    assert [(card.pr_id, card.number, card.title) for card in session.pr_cards] == [
        (card.pr_id, card.number, card.title) for card in benchmark.pr_cards
    ]
    assert all(card.evidence_refs for card in session.pr_cards)
    assert {row["id"] for row in session.sources} == {row["id"] for row in sources}


def test_f_combine_embeds_camelcase_v2_and_all_legacy_projections(benchmark, pipeline):
    run = pipeline(benchmark)
    overview, _ = execute(run)
    workflow = workflow_for(benchmark, run.model)
    controller = ResearchController(workflow, [], Deadline(360))
    controller.reader = run.session
    candidate = {
        "papers": [{"id": "inventory-paper"}],
        "pullRequests": [{"id": "inventory-pr"}],
        "review": {"status": "approved"},
        "references": [{"id": "preserved", "title": "inventory"}],
    }
    original = deepcopy(candidate)
    result = controller._combine(candidate, overview)
    v2 = run.session.v2_report
    combined = ResearchReportV2.model_validate(result["reportV2"])
    assert combined.appendices.retrieval_coverage_summary.budget_seconds_allocated == 360
    combined.appendices.retrieval_coverage_summary = v2.appendices.retrieval_coverage_summary
    assert combined == v2
    projection = apply_v2_to_legacy_report({}, v2)
    for field in ("abstract", "sections", "taxonomy", "prProgress", "gaps", "deliveryGate"):
        assert result[field] == projection[field]
    for field in (
        "executiveSummary",
        "backgroundAndTaxonomy",
        "routeChapters",
        "paperCards",
        "prCards",
        "engineeringRoadmap",
        "appendices",
        "queryPlan",
    ):
        assert result[field] == result["reportV2"][field]
    assert (
        result["synthesisStatus"] == "generated"
        and result["researchSynthesis"]["status"] == "approved"
    )
    assert (
        result["papers"] == candidate["papers"]
        and result["pullRequests"] == candidate["pullRequests"]
    )
    ids = {ref["id"] for ref in result["references"]}
    assert {"preserved", "paper-unread-pod", "ref-paper-sarathi", "ref-paper-distserve"} <= ids
    assert workflow.publication_check["checkedStatements"] > 0
    assert candidate == original
    result["researchSynthesis"]["status"] = "changed"
    assert run.session.receipt["status"] == "approved"


def test_f_combine_recomputes_failed_gate_and_downgrades_stale_approval(benchmark, pipeline):
    run = pipeline(benchmark)
    overview, _ = execute(run)
    damage_gate(run.session.v2_report, "fulltext_paper_depth")
    controller = ResearchController(workflow_for(benchmark), [], Deadline(360))
    controller.reader = run.session
    result = controller._combine({}, overview)
    assert result["deliveryGate"]["passed"] is False
    assert result["synthesisStatus"] == result["researchSynthesis"]["status"] == "needs_review"
    assert result["researchSynthesis"]["deliveryGate"] == result["deliveryGate"]
    assert result["sections"] and result["reportV2"]["routeChapters"]


@pytest.mark.parametrize("remaining", [520, 220, 80])
def test_f_finish_papers_preserves_dynamic_reserve_for_complete_synthesis(benchmark, remaining):
    deadline = Deadline(600)
    deadline.expires = monotonic() + remaining
    workflow = workflow_for(benchmark)
    paper = SimpleNamespace(step=lambda action: "collect_evidence")
    controller = ResearchController(workflow, [], deadline)
    controller.paper = paper
    assert controller.step("finish_papers") == "collect_evidence"
    pr_seconds = workflow.deadline.remaining
    stages = verification.compute_stage_budgets(0, 0)
    reserve = min(
        2 * (stages["writer_seconds"] + stages["review_seconds"]) + stages["polish_seconds"],
        deadline.seconds * 0.35,
    )
    assert pr_seconds <= max(0.001, min(stages["pr_seconds"], remaining - reserve))
    assert deadline.remaining - pr_seconds >= min(reserve, remaining) - 0.1
    assert workflow.deadline.expires <= deadline.expires


def test_g_compatibility_entry_uses_native_sage_and_returns_v2_and_runtime(benchmark, pipeline):
    benchmark.draft.executive_summary.direct_answer = (
        "固定混合负载下吞吐为未分块基线的 1.8× [ref-paper-sarathi]；"
        "作者设备上的收益仍需在 Ascend 独立验证。"
    )
    run = pipeline(benchmark)
    result, receipt = synthesize_research(
        QUERY, {}, legacy_sources(benchmark), run.model, Deadline(360), polish_mode="always"
    )
    assert ResearchReportV2.model_validate(result["reportV2"]).query == QUERY
    assert receipt["status"] == "approved" and result["synthesisStatus"] == "generated"
    assert receipt["evidenceScope"] == "fulltext-papers-and-pr-evidence"
    assert receipt["runtime"]["nativeFeedback"] is True
    assert receipt["runtime"]["graphVersion"] == agent_runtime.GRAPH_VERSION
    assert receipt["runtime"]["visits"]["DraftResearch"] == 1
    assert receipt["runtime"]["visits"]["PolishResearch"] == 1
    assert receipt["runtime"]["visits"]["CaptureResearch"] == 1
    assert "CollectEvidence" not in receipt["runtime"]["nodes"]
    references = {row["id"]: row for row in result["references"]}
    assert references["ref-paper-sarathi"]["sourceId"] == "paper-sarathi"
    assert references["ref-paper-sarathi"]["url"] == benchmark.paper_cards[0].url


def test_c_patch_does_not_mutate_draft_and_replaces_arrays_atomically(benchmark):
    before = benchmark.draft.model_dump()
    patch = V2EditorialPolish.model_validate(
        {"executiveSummary": {"keyTakeaways": ["统一后的判断。"]}}
    )
    revised = merge_editorial_patch(benchmark.draft, patch)
    assert revised.executive_summary.key_takeaways == ["统一后的判断。"]
    assert (
        revised.executive_summary.direct_answer == benchmark.draft.executive_summary.direct_answer
    )
    assert benchmark.draft.model_dump() == before


def test_f_unread_legacy_entries_and_unknown_read_depth_stay_honest(benchmark):
    legacy = legacy_sources(benchmark)[0]
    legacy["readingCard"]["accessLevel"] = "abstract_only"
    adapted = adapt_reader_inputs(
        QUERY,
        [legacy],
        unread_paper_index=[
            {
                "id": "unread-legacy",
                "title": "Unread index",
                "publishedAt": "2025-01-01",
            }
        ],
    )
    assert adapted["paper_cards"][0].read_depth == "abstract_only"
    assert adapted["unread_paper_index"][0].paper_id == "unread-legacy"
    assert adapted["retrieval_coverage_summary"].fulltext_read_count == 0


def test_e5_local_writer_timeout_uses_global_deadline_and_independent_fallback(
    benchmark, pipeline, monkeypatch
):
    clock = VirtualClock()
    monkeypatch.setattr(verification, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(
        verification, "Budget", lambda *args, **kwargs: Budget(*args, clock=clock, **kwargs)
    )
    deadline = Deadline(360)
    run = pipeline(benchmark, deadline=deadline, enable_polish=False)
    budgets = []
    original_complete = LLMClient._complete

    def capture_budget(self, role, messages, budget, **kwargs):
        budgets.append(budget)
        return original_complete(self, role, messages, budget, **kwargs)

    monkeypatch.setattr(LLMClient, "_complete", capture_budget)
    original_wire = run.wire.__class__.__call__

    def timeout_primary(self, request):
        payload = json.loads(request.content)
        if payload["model"] == "glm-5.3":
            clock.now += request.extensions["timeout"]["read"] + 0.01
            raise httpx.ReadTimeout("Synthetic local stage timeout", request=request)
        return original_wire(self, request)

    monkeypatch.setattr(ScriptedHTTP, "__call__", timeout_primary)
    result, _ = execute(run)
    primary, fallback = budgets[:2]
    assert primary.max_seconds == 130
    assert primary.global_deadline == fallback.global_deadline == deadline.expires
    assert primary.deadline_remaining() == deadline.remaining > 25
    assert (
        fallback is not primary
        and fallback.max_seconds == run.session._writer.config.fallback_config().timeout_seconds
    )
    assert primary.used["seconds"] > primary.max_seconds
    assert result["synthesisStatus"] == "generated"
    assert ResearchReportV2.model_validate(result["reportV2"]).delivery_gate.passed
    stage = run.session.receipt["stages"][0]
    assert (stage["model"], stage["fallbackUsed"], stage["fallbackFrom"]) == (
        "glm-5.3-flash",
        True,
        "glm-5.3",
    )
    assert stage["fallbackReason"] == "timeout"
    records = [row for row in run.model.trace.records if row["kind"] == "llm"]
    assert [row["model"] for row in records[:2]] == ["glm-5.3", "glm-5.3-flash"]
    assert records[1]["fallback_used"] and records[1]["fallback_reason"] == "timeout"
    assert run.wire.calls[0]["url"].endswith("/openai/v1/chat/completions")


def test_e5_revision_without_a_draft_requests_full_writer_schema(benchmark, pipeline):
    run = pipeline(
        benchmark,
        enable_polish=False,
        failures={
            ("draft_research", "glm-5.3"): [(500, 0)],
            ("draft_research", "glm-5.3-flash"): [(500, 0)],
        },
    )
    result, runtime = execute(run)
    calls = [row for row in run.wire.calls if row["stage"] == "draft_research"]
    assert len(calls) == 3
    retry = calls[-1]
    assert retry["payload"]["previousDraft"] is None
    assert retry["payload"]["diagnostics"][0]["stage"] == "draft_research"
    schema = json.loads(retry["body"]["messages"][0]["content"].split("Final JSON schema:\n", 1)[1])
    assert schema["title"] == "V2SynthesisDraft"
    assert runtime["visits"]["ReviseResearch"] == 1
    assert result["synthesisStatus"] == "generated" and result["reportV2"]["routeChapters"]
    assert run.session._budgets["revise_research"].max_seconds == 130


def test_e5_both_models_fail_with_explicit_missing_v2_gate(benchmark, pipeline):
    run = pipeline(
        benchmark,
        enable_polish=False,
        failures={
            ("draft_research", "glm-5.3"): [(500, 0)] * 2,
            ("draft_research", "glm-5.3-flash"): [(500, 0)] * 2,
        },
    )
    overview, runtime = execute(run)
    assert len(run.wire.calls) == 4 and runtime["visits"]["ReviseResearch"] == 1
    assert run.session.v2_report is None and run.session.receipt["status"] == "unavailable"
    gate = run.session.receipt["deliveryGate"]
    assert not gate["passed"] and gate["failures"] == ["missing_v2_report"]
    assert len(gate["checks"]) == 1 and gate["checks"][0]["detail"]
    controller = ResearchController(workflow_for(benchmark), [], Deadline())
    controller.reader = run.session
    combined = controller._combine({}, overview)
    assert combined["synthesisStatus"] == combined["researchSynthesis"]["status"] == "unavailable"
    assert combined["deliveryGate"] == combined["researchSynthesis"]["deliveryGate"] == gate


@pytest.mark.parametrize("non_direct_only", [False, True])
def test_e4_only_direct_prs_call_llm_with_ascend_first(monkeypatch, non_direct_only):
    from test_topic_feedback_integration import reply, task
    from test_topic_pr_repair import draft, source

    sources = [source(number) for number in range(1, 25)]
    for row in sources[-2:]:
        row["repository"] = "vllm-project/vllm-ascend"
    batches = [draft(sources[offset : offset + 6]) for offset in range(0, 24, 6)]
    candidate = {
        **batches[0],
        "prDecisions": [row for batch in batches for row in batch["prDecisions"]],
        "prProgress": [row for batch in batches for row in batch["prProgress"]],
    }
    for index, row in enumerate(candidate["prDecisions"]):
        row["relevance"] = (
            "direct"
            if index >= 18 and not non_direct_only
            else "related"
            if index < 15
            else "excluded"
        )
    direct = {row["sourceId"] for row in candidate["prDecisions"] if row["relevance"] == "direct"}
    candidate["prProgress"] = [row for row in candidate["prProgress"] if row["sourceId"] in direct]
    original = deepcopy(candidate)
    calls = []
    monkeypatch.setattr(verification, "PR_REVIEW_WORKERS", 1)

    def respond(request):
        payload = json.loads(request.content)
        assert payload["model"] == "glm-5.3-flash"
        ids = task(payload)["requiredPRIds"]
        calls.extend(ids)
        return reply(
            {
                "approved": True,
                "issues": [],
                "supplementQueries": [],
                "gapAssessments": [],
                "prAssessments": [
                    {
                        "sourceId": source_id,
                        "sourceIds": [source_id],
                        "verdict": "supported",
                        "relevanceSupported": True,
                        "reason": "Supported by the captured PR.",
                    }
                    for source_id in ids
                ],
            }
        )

    with LLMClient(
        ModelConfig.for_research_tier("review", "opencode-go"),
        api_key=KEY,
        transport=httpx.MockTransport(respond),
    ) as model:
        result = verification.review_candidate(
            "KV cache", candidate, {}, sources, model, Deadline()
        )
    assert len(calls) == (0 if non_direct_only else 6)
    if calls:
        assert calls[:2] == [row["id"] for row in sources[-2:]]
        assert calls[2:] == [row["id"] for row in sources[18:22]]
    assert result["approved"] and len(result["prAssessments"]) == 24
    assert [row["sourceId"] for row in result["prAssessments"]] == [row["id"] for row in sources]
    assert all(
        row["processingStatus"] == "complete" and row["relevanceSupported"]
        for row in result["prAssessments"]
        if row["sourceId"] not in direct
    )
    assert candidate == original


@pytest.mark.parametrize("defect", ["missing_source", "empty_reason", "direction"])
def test_e4_lightweight_rejections_never_call_llm(defect):
    from test_topic_pr_repair import draft, source

    sources = [source(1)]
    sources[0]["summary"] = "Quantize the full MLA query into FP8 staging rows."
    candidate = draft(sources)
    candidate["prDecisions"][0]["relevance"] = "related"
    candidate["prProgress"] = []
    if defect == "empty_reason":
        candidate["prDecisions"][0]["reason"] = "  "
    elif defect == "missing_source":
        sources = []
    else:
        candidate["prProgress"] = [
            {
                "sourceId": sources[0]["id"],
                "problem": "Query staging.",
                "optimization": "Dequantize the full MLA query into FP8 staging rows.",
                "effects_and_limits": "No measurements.",
            }
        ]
    result = verification.review_candidate("KV cache", candidate, {}, sources, None, Deadline())
    assert not result["approved"] and result["issues"]
    assert result["prAssessments"][0]["verdict"] == "unsupported"
    assert result["prAssessments"][0]["processingStatus"] == "complete"
    assert result["_formatAttempts"] == 0 and result["_reviewBatches"] == []


def test_e4_pending_classifications_retain_explicit_incomplete_assessments():
    from test_topic_pr_repair import draft, source

    sources = [source(1), source(2)]
    candidate = draft(sources)
    candidate["prDecisions"][0]["relevance"] = "pending"
    candidate["prDecisions"][1]["relevance"] = "related"
    candidate["prProgress"] = []
    result = verification.review_candidate("KV cache", candidate, {}, sources, None, Deadline())
    assert not result["approved"] and result["_formatAttempts"] == 0
    pending, related = result["prAssessments"]
    assert pending["sourceId"] == sources[0]["id"]
    assert pending["verdict"] == "needs_evidence" and pending["processingStatus"] == "pending"
    assert pending["relevanceSupported"] is None
    assert related["sourceId"] == sources[1]["id"] and related["verdict"] == "supported"


@pytest.mark.parametrize("workflow_cards", [None, []])
def test_e6_empty_paper_session_never_manufactures_25_abstract_cards(benchmark, workflow_cards):
    workflow = workflow_for(benchmark)
    workflow.start = workflow.end = datetime(2026, 11, 24, tzinfo=timezone.utc)
    workflow.papers = [
        {"id": f"paper-{index}", "title": f"Paper {index}", "summary": "Unread abstract."}
        for index in range(25)
    ]
    controller = ResearchController(workflow, [], Deadline(), paper_factory=PaperSession)
    workflow.paper_cards = workflow_cards
    controller.pr.result = {}
    assert controller.paper.paper_cards == []
    assert controller._prepare_research() == "draft_research"
    assert controller.reader.paper_cards == []
    assert controller.reader.receipt["evidenceScope"] == "no-evidence"
    assert adapt_reader_inputs(QUERY, workflow.papers, paper_cards=[])["paper_cards"] == []
    assert len(adapt_reader_inputs(QUERY, workflow.papers, paper_cards=None)["paper_cards"]) == 25
    assert controller.reader.step("draft_research") == "finish_research"
    controller.reader.step("finish_research")
    assert controller.reader.receipt["deliveryGate"]["failures"] == ["missing_v2_report"]


def test_e6_authoritative_paper_and_pr_owners_win_over_stale_workflow_lists(benchmark):
    workflow = workflow_for(benchmark)
    workflow.paper_cards = workflow.pr_cards = workflow.unread_paper_index = []
    controller = ResearchController(workflow, [], Deadline())
    controller.paper = SimpleNamespace(
        paper_cards=benchmark.paper_cards,
        unread_paper_index=benchmark.unread_paper_index,
        pr_cards=[],
    )
    controller.pr = SimpleNamespace(result={}, pr_cards=benchmark.pr_cards)
    controller._prepare_research()
    assert controller.reader.paper_cards == benchmark.paper_cards
    assert controller.reader.pr_cards == benchmark.pr_cards
    assert controller.reader.unread_paper_index == benchmark.unread_paper_index


@pytest.mark.parametrize("legacy_overview", [False, True])
def test_e6_combine_without_v2_overrides_stale_approval(benchmark, legacy_overview):
    controller = ResearchController(workflow_for(benchmark), [], Deadline())
    candidate = {"prProgress": [], "sections": [], "taxonomy": [], "gaps": [], "papers": []}
    overview = (
        {"abstract": "Legacy overview.", "synthesisStatus": "generated"} if legacy_overview else {}
    )
    controller.research_receipt = {"status": "approved", "review": {"approved": True}}
    result = controller._combine(candidate, overview)
    assert result["synthesisStatus"] == result["researchSynthesis"]["status"] == "unavailable"
    assert result["deliveryGate"]["failures"] == ["missing_v2_report"]
    assert result["deliveryGate"] == result["researchSynthesis"]["deliveryGate"]
    assert result["papers"] == []
    if legacy_overview:
        assert result["abstract"] == overview["abstract"]


@pytest.mark.parametrize("provenance", ["coverage", "progress", "explicit", "camel", "both"])
def test_e6_combine_counts_dropped_shell_prs_before_publication(benchmark, provenance):
    report = report_for(benchmark)
    assert report.delivery_gate.passed
    controller = ResearchController(workflow_for(benchmark), [], Deadline())
    controller.reader = SimpleNamespace(
        v2_report=report, receipt={"status": "approved", "review": {"approved": True}}
    )
    candidate = {
        "coverage": {"prCoverage": {"direct": 6, "summarized": 3, "pending": 3}},
        "progress": {
            "prProgress": [
                {"sourceId": f"dropped-{index}", "relevance": "direct", "status": "pending"}
                for index in range(3)
            ]
        },
        "explicit": {"direct_pr_total": 6, "dropped_shell_pr_count": 3},
        "camel": {"directPrTotal": 6, "droppedShellPrCount": 3},
        "both": {
            "prCoverage": {"direct": 6, "summarized": 3, "pending": 3},
            "prProgress": [card.to_legacy_pr_progress() for card in report.pr_cards],
        },
    }[provenance]
    result = controller._combine(candidate, {})
    assert result["deliveryGate"]["shellPrRatio"] == 0.5
    assert "shell_pr_ratio_within_limit" in result["deliveryGate"]["failures"]
    assert result["researchSynthesis"]["deliveryGate"] == result["reportV2"]["deliveryGate"]
    assert result["synthesisStatus"] == result["researchSynthesis"]["status"] == "needs_review"
    assert evaluate_delivery_gate(result["reportV2"]).shell_pr_ratio == 0.5


@pytest.mark.parametrize("target", ["FPGA", "TPU", "ASIC", "Apple Silicon", "Metal", "MPS", "NEON"])
def test_unbound_platform_and_technical_assertions_are_rejected(target):
    claim = f"该方案已验证 {target} 适用性。"
    assert validate_bound_prose(claim, "A workspace reuse implementation.", "routeChapters[0]")
    assert not validate_bound_prose(claim, f"Verified {target} support.", "routeChapters[0]")


@pytest.mark.parametrize(
    "claim",
    [
        "Ascend 收益仍待实测。",
        "Ascend 端到端证据缺口。",
        "尚缺 FPGA 验证。",
        "TPU support is unverified.",
        "建议核对 NPU 和 vLLM 接口。",
        "需要验证 Apple Silicon 与 MPS 的适配。",
        "BERT 与 GPT 是候选模型。",
    ],
)
def test_honest_platform_gaps_and_generic_models_are_not_verification_claims(claim):
    assert not validate_bound_prose(claim, "A workspace reuse implementation.", "roadmap")


@pytest.mark.parametrize(
    "claim", ["已在三层模型上验证。", "A three-layer model is verified.", "Uses 3 layers."]
)
def test_model_layer_count_must_match_bound_architecture(claim):
    assert validate_bound_prose(claim, "A five-layer model is tested.", "routeChapters[0]")
    assert not validate_bound_prose(claim, "A three-layer model is tested.", "routeChapters[0]")


def test_authoritative_quotes_allow_only_whitespace_normalization(benchmark):
    report = report_for(benchmark)
    ref = report.pr_cards[0].evidence_refs[0]
    assert not validate_v2_numeric_grounding(
        report,
        {
            ref.source_id: ref.quote_excerpt.replace(" ", "\n  "),
        },
    )


def test_offline_guards_reject_accidental_keys_or_real_transport():
    with pytest.raises(AssertionError, match="Offline synthesis"):
        os.getenv("OPENCODE_GO_API_KEY")
    with pytest.raises(AssertionError, match="Offline synthesis"):
        harness.personal_api_key(ModelConfig.for_research_tier("reader"))
    with pytest.raises(AssertionError, match="Offline synthesis"):
        httpx.HTTPTransport.handle_request(None, httpx.Request("GET", "https://example.test"))


@pytest.mark.parametrize(
    "prompt", [V2_WRITER_PROMPT, V2_REVISION_PROMPT], ids=["writer", "revision"]
)
def test_r3_v26_synthesis_output_budget_forbids_card_duplication(prompt):
    assert all(
        field in prompt
        for field in (
            "executiveSummary",
            "backgroundAndTaxonomy",
            "routeChapters",
            "engineeringRoadmap",
            "paperIds/prIds",
            "严禁抄写卡片明细",
            "三段明细",
            "5,000–8,000 tokens",
            "10,000 tokens",
            "200–320",
            "3–5",
            "≤80",
            "≤120",
            "≤100",
            "bottleneckCards",
            "decisionMatrix 必须输出空列表 []",
            "完整闭合",
        )
    )
    assert "不复述卡片三段明细" in V2_POLISH_PROMPT


@pytest.mark.parametrize("fallback_available", [True, False])
def test_r3_truncation_recovers_with_compact_payload_and_available_fallback(
    benchmark, pipeline, fallback_available
):
    routing = ResearchModelRouting.from_env("opencode-go")
    routing = replace(
        routing,
        writer=replace(
            routing.writer,
            max_tokens=20000,
            fallback_max_tokens=8192,
            fallback_model="glm-5.3-flash" if fallback_available else None,
        ),
    )
    benchmark.paper_cards[0].method.concrete_design = "冗长描述。" * 500
    benchmark.unread_paper_index[0].one_line_note = "未精读说明。" * 300
    run = pipeline(
        benchmark,
        routing=routing,
        enable_polish=False,
        failures={
            ("draft_research", "glm-5.3"): [("truncated", 0)],
            ("draft_research", "glm-5.3-flash"): [("truncated", 0)] if fallback_available else [],
        },
    )
    original = run.session._payload()
    result, runtime = execute(run)
    assert ResearchReportV2.model_validate(result["reportV2"]).delivery_gate.passed
    assert result["synthesisStatus"] == "generated"
    assert runtime["visits"]["ReviseResearch"] == 1
    calls = [call for call in run.wire.calls if call["stage"] == "draft_research"]
    assert len(calls) == (3 if fallback_available else 2)
    assert calls[0]["body"]["max_tokens"] == 10000
    compact = calls[-1]["payload"]
    assert "8,000 tokens" in compact["outputBudgetHint"]
    assert "严禁复述卡片明细" in compact["outputBudgetHint"]
    for name in ("query", "query_plan", "coverage", "retrieval_coverage_summary"):
        assert compact[name] == original[name]
    for name in ("paper_cards", "pr_cards"):
        assert len(compact[name]) == len(original[name])
        for before, after in zip(original[name], compact[name]):
            identity = before.get("paperId", before.get("prId"))
            catalog = next(
                row
                for row in compact["synthesisIndex"]["sourceCatalog"]
                if row["sourceId"] == identity
            )
            for field in ("paperId", "prId"):
                if field in before:
                    assert after[field] == before[field]
            for field in ("title", "readDepth", "vllmStatus", "ascendApplicability"):
                if field in before:
                    assert catalog[field] == before[field]
    assert len(json.dumps(compact)) < len(json.dumps(original))
    assert "synthesisIndex" in run.session._payload()
    assert (
        run.session.paper_cards[0].method.concrete_design
        == original["paper_cards"][0]["method"]["concreteDesign"]
    )
    assert run.session._budgets["draft_research"].max_seconds == 130
    assert run.session._budgets["revise_research"].max_seconds == 130
    record = next(
        row for row in run.session.receipt["stages"] if row["action"] == "revise_research"
    )
    assert record["compactMode"] is True
    assert record["writerModel"] == ("glm-5.3-flash" if fallback_available else "glm-5.3")
    assert run.session.receipt["stages"][0]["diagnostic"]["code"] == "model_output_truncated"
    if fallback_available:
        assert [call["body"]["model"] for call in calls] == [
            "glm-5.3",
            "glm-5.3-flash",
            "glm-5.3-flash",
        ]
        assert calls[-1]["body"]["max_tokens"] == 10000
        assert record["fallbackReason"] == "output_truncated"
        assert record["fallbackFrom"] == "glm-5.3"
    else:
        assert calls[-1]["body"]["max_tokens"] == 10000
    assert calls[-1]["payload"] != calls[0]["payload"]


@pytest.mark.parametrize("seconds", [100, 360])
def test_r3_writer_budgets_scale_and_preserve_routing(benchmark, pipeline, seconds):
    routing = ResearchModelRouting.from_env("opencode-go")
    routing = replace(routing, writer=replace(routing.writer, max_tokens=24000))
    run = pipeline(
        benchmark,
        routing=routing,
        deadline=VirtualDeadline(VirtualClock(), seconds),
        polish_mode="always",
        reviews=[REJECTION, APPROVAL],
    )
    result, _ = execute(run)
    assert result["synthesisStatus"] == "generated"
    budgets = run.session._budgets
    assert budgets["draft_research"].max_seconds == min(130, seconds)
    assert budgets["revise_research"].max_seconds == min(130, seconds)
    assert budgets["polish_research"].max_seconds == min(90, seconds)
    assert all(
        call["body"]["max_tokens"] == 10000
        for call in run.wire.calls
        if call["stage"] != "review_research"
    )


@pytest.mark.parametrize("owner", ["reader", "workflow"])
@pytest.mark.parametrize("provenance", ["coverage", "progress", "retrieval", "combined"])
@pytest.mark.parametrize("cards_available", [False, True])
def test_r3_missing_v2_keeps_real_gate_counts_in_both_receipts(
    benchmark, owner, provenance, cards_available
):
    workflow = workflow_for(benchmark)
    controller = ResearchController(workflow, [], Deadline())
    controller.reader = SimpleNamespace(v2_report=None, receipt={"status": "approved"})
    cards = [
        card.model_copy(update={"paper_id": f"fulltext-{index}"})
        for index, card in enumerate(benchmark.paper_cards * 2)
    ]
    target = getattr(controller, owner)
    target.paper_cards = cards
    target.pr_cards = benchmark.pr_cards[:2] if cards_available else []
    candidate = {}
    if provenance in {"coverage", "combined"}:
        candidate["prCoverage"] = {"direct": 9, "summarized": 2, "pending": 7}
    if provenance in {"progress", "combined"}:
        candidate["prProgress"] = [
            *[
                {**card.to_legacy_pr_progress(), "relevance": "direct"}
                for card in benchmark.pr_cards[:2]
            ],
            *[
                {"sourceId": f"failed-{index}", "relevance": "direct", "status": "failed"}
                for index in range(7)
            ],
        ]
    if provenance in {"retrieval", "combined"}:
        target.retrieval_coverage_summary = RetrievalCoverageSummary(
            direct_pr_total=9, dropped_shell_pr_count=7
        )
    result = controller._combine(candidate, {})
    gate = result["deliveryGate"]
    assert gate == result["researchSynthesis"]["deliveryGate"]
    assert gate is not result["researchSynthesis"]["deliveryGate"]
    assert gate["fulltextPaperCount"] == 4
    assert gate["shellPrRatio"] == pytest.approx(7 / 9, rel=1e-3)
    assert gate["failures"] == ["missing_v2_report"]
    assert result["synthesisStatus"] == result["researchSynthesis"]["status"] == "unavailable"


def test_r3_reader_missing_v2_counts_and_clamps_gate(benchmark):
    case = deepcopy(benchmark)
    case.paper_cards += [
        card.model_copy(update={"paper_id": f"extra-{i}"})
        for i, card in enumerate(benchmark.paper_cards)
    ]
    case.pr_cards = case.pr_cards[:2]
    case.retrieval_coverage_summary.direct_pr_total = 9
    case.retrieval_coverage_summary.dropped_shell_pr_count = 7
    session = ReaderSession(QUERY, {}, [], None, Deadline(), **inputs(case))
    session.step("draft_research")
    session.step("finish_research")
    gate = session.receipt["deliveryGate"]
    assert gate["fulltextPaperCount"] == 4 and gate["shellPrRatio"] == pytest.approx(7 / 9)
    gate = reader_session.missing_v2_delivery_gate(
        shell_pr_ratio=2, fulltext_paper_count=-4, route_count=-2
    )
    assert (gate.shell_pr_ratio, gate.fulltext_paper_count, gate.route_count) == (1, 0, 0)
    assert reader_session.missing_v2_delivery_gate(shell_pr_ratio=-1).shell_pr_ratio == 0


@pytest.mark.parametrize("error_kind", ["harness", "binding", "paper", "custom"])
@pytest.mark.parametrize("camel", [False, True])
def test_r3_structured_failure_metadata_is_allowlisted_and_redacted(error_kind, camel):
    from sage_vllm_daily.topics.paper_reading import PaperEvidenceError

    error = {
        "harness": harness.HarnessError("unsafe body " + KEY),
        "binding": verification.ReviewBindingError("bad_binding", "unsafe body " + KEY),
        "paper": PaperEvidenceError("unsafe body " + KEY),
        "custom": ValueError("unsafe body " + KEY),
    }[error_kind]
    error.trace = harness.Trace(secrets=(KEY,))
    error.code, error.field = "evidence_mismatch", "routeChapters[0].comparativeNarrative"
    for snake, alias, value in (
        ("ref_id", "refId", "ref-1"),
        ("source_id", "sourceId", "paper-1"),
        ("block_id", "blockId", "block-1"),
    ):
        setattr(error, alias if camel else snake, value)
    error.reason = "Unsupported claim " + KEY + " Bearer fixture-token"
    error.issues = [
        {
            "code": "mismatch",
            "field": "problem",
            "reason": "sk-abcdef123456",
            "api_key": KEY,
            "draft": {"body": KEY},
        }
    ]
    error.api_key, error.draft = KEY, {"body": KEY}
    record = verification.failure_diagnostic(error, "reviewing", attempt=2)
    assert record["code"] == "evidence_mismatch" and record["field"] == error.field
    assert (record["refId"], record["sourceId"], record["blockId"]) == (
        "ref-1",
        "paper-1",
        "block-1",
    )
    assert record["reason"].startswith("Unsupported claim")
    assert set(record["issues"][0]) == {"code", "field", "reason"}
    serialized = json.dumps(record)
    assert all(
        secret not in serialized
        for secret in (KEY, "sk-abcdef123456", "fixture-token", "api_key", "unsafe body")
    )


@pytest.mark.parametrize(
    "text",
    [
        "延迟从 151.8s 降至 106.8s，降低 42%",
        "延迟 151.8→106.8s，减少 42%",
        "延迟 151.8s -> 106.8s，下降 42%",
        "从 151.8 降到 106.8，降低 42%",
        "延迟从151.8s降至106.8s，降低42%",
        "latency from 151.8 to 106.8, 42% reduction",
        "吞吐从 100 提升至 150，提升 80%",
        "吞吐 100 升至 150，增加 80%",
        "吞吐 100 增至 150，增加 80%",
        "吞吐 from 100 to 150, 80% increase",
        "时延 100→50ms，增加 50%",
    ],
)
def test_r3_arithmetic_mismatch_blocks_even_source_quoted_error(text):
    issues = validate_bound_prose(text, text, "routeChapters[0].comparativeNarrative")
    assert any("arithmetic mismatch" in issue for issue in issues)
    if "151.8" in text:
        assert any("29.6%" in issue for issue in issues)


@pytest.mark.parametrize(
    "text",
    [
        "延迟从 151.8s 降至 106.8s，降低 29.6%",
        "延迟从 151.8s 降至 106.8s（原文写降低 42%，按起止值实算为 29.6%）",
        "延迟 151.8→106.8s，原文降低 42%，实际为 29.6%",
        "延迟 151.8→106.8s，原文降低 42%；按起止值实算为 29.6%",
        "延迟 151.8→106.8s；吞吐增加 42%",
        "延迟 151.8→106.8s; 吞吐增加 42%",
        "延迟 151.8→106.8s。吞吐增加 42%",
        "延迟 151.8→106.8ms，吞吐提升 80%",
        "latency 151.8→106.8ms, throughput increased by 80%",
        "延迟从151.8降到106.8且吞吐提升80%",
        "延迟 100→50ms，降低 55%",
        "从 0 升至 100，增加 80%",
        "延迟 1s→500ms，降低 50%",
    ],
)
def test_r3_arithmetic_accepts_correct_disclosed_or_unrelated_claims(text):
    assert not validate_bound_prose(text, text, "paperCards[0].effectsAndLimits")


@pytest.mark.parametrize("raw_dict", [False, True])
@pytest.mark.parametrize("snake_case", [False, True])
def test_r4_pr_capture_keeps_file_comment_enrichment_and_paths(benchmark, raw_dict, snake_case):
    report = report_for(benchmark)
    card = report.pr_cards[0]
    source = {
        "summary": card.evidence_refs[0].quote_excerpt,
        "title": "Mixed batch backend support",
        "fileSummary": "本页修改调度与注意力后端。",
        "enrichmentText": "Captured implementation details.",
        "commentSummary": "Captured reviewer discussion.",
        "changedFiles": [
            "vllm/attention/backends/rocm_flash_attn.py",
            {"filename": "vllm/core/scheduler.py"},
            {"path": "vllm/config.py"},
            "vllm/core/scheduler.py",
        ],
    }
    card.evidence_refs.append(
        EvidenceRef(
            ref_id=card.pr_id + ":fileSummary",
            source_id=card.pr_id,
            section="Changed files",
            quote_excerpt=source["fileSummary"],
        )
    )
    if snake_case:
        source = {re.sub(r"([A-Z])", r"_\1", key).lower(): value for key, value in source.items()}
    captured = evidence_text(source)
    assert captured.count("vllm/core/scheduler.py") == 1
    for text in ("rocm_flash_attn.py", "Captured implementation", "Captured reviewer", "本页修改"):
        assert text in captured
    card.ascend_applicability = "ascend_pr_available"
    card.ascend_evidence = "vllm-ascend #22045 提供对应适配。"
    card.hardware_dependency = "见本来源后端文件。"
    report.route_chapters[
        0
    ].vllm_ascend_summary = f"AMD ROCm 后端与 ascend 适配各有边界 [{card.pr_id}:fileSummary]。"
    assert not validate_v2_numeric_grounding(
        report,
        {card.pr_id: source if raw_dict else captured},
    )
    assert not validate_bound_prose("AMD ROCm 后端适用。", captured, "legacy.abstract")


def test_r4_paper_capture_preserves_approved_reading_boundary():
    source = {"summary": "Abstract", "evidenceText": "Verified passage"}
    assert evidence_text(source) == "Abstract"
    source["readingCard"] = {"status": "approved"}
    assert evidence_text(source) == "Abstract\n\nVerified passage"


@pytest.mark.parametrize(
    "citation,arxiv_id",
    [
        ("（arXiv:2403.02310，P2-E4）", "2403.02310"),
        ("(arXiv:2401.09670, P2-E4)", "2401.09670"),
        ("（P2-E4）", "2403.02310"),
        ("（[P2-E4][P3-E1]）", "2403.02310"),
        ("(P2-E4; P3-E1)", "2403.02310"),
        ("[P2-E4][P3-E1]", "2403.02310"),
        ("（paper-sarathi）", "2403.02310"),
    ],
)
def test_r4_compound_citations_bind_known_sources(benchmark, citation, arxiv_id):
    report = report_for(benchmark)
    card = report.paper_cards[0]
    card.arxiv_id = arxiv_id
    card.evidence_refs[0].ref_id = "P2-E4"
    card.evidence_refs.append(card.evidence_refs[0].model_copy(update={"ref_id": "P3-E1"}))
    report.executive_summary.key_takeaways = [f"固定负载下吞吐为 1.8× 基线 {citation}。"]
    assert not validate_v2_numeric_grounding(report)


@pytest.mark.parametrize("explanation", ["（单位：ms）", "（约 3.7 倍）", "(GPU workload)"])
def test_r4_ordinary_parentheses_stay_prose(explanation):
    text = "说明" + explanation
    assert list(verification._cited_segments(text, {"p2-e4"})) == [(text, [])]


@pytest.mark.parametrize(
    "name", ["SPAD", "TaiChi", "Sarathi-Serve", "ReKV", "DistServe", "POD-Attention"]
)
@pytest.mark.parametrize("separator", [": ", " — "])
def test_r4_system_short_name_binds_its_own_measurements(benchmark, name, separator):
    report = report_for(benchmark)
    card = report.paper_cards[0]
    card.title = name + separator + "Large Language Model Inference"
    report.paper_cards[1].title = "Independent disaggregation study"
    report.route_chapters[0].comparative_narrative = "本路线比较调度与执行开销。"
    report.route_chapters[1].comparative_narrative = "另一条路线比较资源隔离机制。"
    report.executive_summary.key_takeaways = [f"{name} 固定负载下吞吐为 1.8× 基线。"]
    assert not validate_v2_numeric_grounding(report)


@pytest.mark.parametrize(
    "label", ["2403.02310", "arXiv:2403.02310", "#101", "PR #101", "vllm#101", "vllm-ascend#102"]
)
def test_r4_arxiv_and_pr_short_labels_bind_measurements(benchmark, label):
    report = report_for(benchmark)
    report.paper_cards[0].arxiv_id = "2403.02310"
    card = report.paper_cards[0] if "2403" in label else report.pr_cards[1 if "102" in label else 0]
    card.evidence_refs[0].quote_excerpt = "Throughput is 1.8× baseline under a fixed workload."
    report.executive_summary.key_takeaways = [f"{label} 固定负载下吞吐为 1.8× 基线。"]
    assert not validate_v2_numeric_grounding(report)


def test_r4_explicit_quote_retains_same_source_fulltext_conditions(benchmark):
    report = report_for(benchmark)
    card = report.paper_cards[0]
    ref = card.evidence_refs[0]
    ref.quote_excerpt = "Chat workload request rate is 2.0–4.6× vLLM."
    raw = {card.paper_id: ref.quote_excerpt + " Experiments use FP16 OPT with 90% SLO attainment."}
    report.route_chapters[0].comparative_narrative = (
        "其多节点参考 GPU 集群、跨节点带宽受限、FP16 OPT 系列、90% SLO 条件下，"
        f"聊天负载相对 vLLM 可承载 2.0–4.6× 请求率 [{ref.ref_id}]。"
    )
    assert not validate_v2_numeric_grounding(report, raw)


@pytest.mark.parametrize(
    "claim,diagnostic",
    [
        ("FPGA 已验证。", "FPGA"),
        ("TPU 已验证。", "TPU"),
        ("ASIC 已验证。", "ASIC"),
        ("吞吐为 2400 tokens/s。", "2400"),
        ("吞吐为 9.8×。", "9.8"),
        ("已验证三层模型。", "layer count"),
    ],
)
def test_r4_explicit_owner_cannot_borrow_other_bound_card(benchmark, claim, diagnostic):
    report = report_for(benchmark)
    report.pr_cards[0].hardware_dependency = "FPGA TPU ASIC 已验证。"
    report.pr_cards[0].evidence_refs[0].quote_excerpt = "Throughput is 2400 tokens/s; 3 layers."
    report.route_chapters[0].comparative_narrative = claim + " [ref-paper-sarathi]"
    issues = validate_v2_numeric_grounding(report)
    assert any(diagnostic in issue and "sourceIds=paper-sarathi" in issue for issue in issues)


def test_r4_fabricated_nonnumeric_quote_still_fails_with_valid_fulltext(benchmark):
    report = report_for(benchmark)
    card = report.paper_cards[0]
    raw = {card.paper_id: card.evidence_refs[0].quote_excerpt}
    card.evidence_refs[0].quote_excerpt = "Fabricated architecture quotation."
    assert any("quote is absent" in issue for issue in validate_v2_numeric_grounding(report, raw))


@pytest.mark.parametrize(
    "extra,diagnostic",
    [
        ("吞吐 9.8×", "9.8"),
        ("FPGA 已验证", "FPGA"),
        ("P9-E99", "outside bound sources"),
    ],
)
def test_r4_parenthetical_gloss_does_not_hide_unsupported_claims(benchmark, extra, diagnostic):
    report = report_for(benchmark)
    report.executive_summary.key_takeaways = [f"有条件的收益（ref-paper-sarathi，{extra}）。"]
    assert any(diagnostic in issue for issue in validate_v2_numeric_grounding(report))


@pytest.mark.parametrize("degrade", [False, True])
def test_r4_auto_editorial_rejection_uses_polish_and_rechecks(benchmark, pipeline, degrade):
    review = {
        **APPROVAL,
        "approved": False,
        "issues": [
            {
                "kind": "prose_quality",
                "fieldPath": "executiveSummary.directAnswer",
                "reason": "统一摘要术语。",
                "sourceIds": ["paper-sarathi"],
            }
        ],
    }
    run = pipeline(
        benchmark,
        reviews=[review, APPROVAL],
        polish={"executiveSummary": {"directAnswer": "吞吐提升 99×。"}} if degrade else {},
    )
    result, runtime = execute(run)
    assert result["synthesisStatus"] == "generated"
    assert [call["stage"] for call in run.wire.calls] == [
        "draft_research",
        "review_research",
        "polish_research",
        "review_research",
    ]
    assert runtime["visits"]["PolishResearch"] == 1
    record = next(
        row for row in run.session.receipt["stages"] if row["action"] == "polish_research"
    )
    assert record["status"] == ("discarded" if degrade else "complete")


@pytest.mark.parametrize(
    "applicability,allowed",
    [
        ("portable_framework", False),
        ("cuda_specific_needs_port", False),
        ("unverified", False),
        ("ascend_native", True),
        ("ascend_pr_available", True),
    ],
)
def test_r4_ready_for_ascend_requires_verified_card(benchmark, applicability, allowed):
    report = report_for(benchmark)
    report.pr_cards[1].ascend_applicability = applicability
    issues = validate_v2_numeric_grounding(report)
    assert (
        any("requires verified ascend_native or ascend_pr_available" in i for i in issues)
        != allowed
    )


@pytest.mark.parametrize(
    "prompt", [V2_WRITER_PROMPT, V2_REVISION_PROMPT, V2_SYNTHESIS_REVIEW_PROMPT]
)
def test_r4_writer_revision_review_share_decision_contract(prompt):
    for term in (
        "paper_prototype",
        "not_verified_in_vllm",
        "rfc_or_draft",
        "readyForAscend",
        "ascend_native",
        "ascend_pr_available",
        "portable_framework",
        "needsPortingOrValidation",
        "模型",
        "硬件",
        "实验条件",
        "在本次检索成卡范围内",
        "Yi-34B",
        "A100",
        "90% SLO",
    ):
        assert term in prompt


def test_r4_default_approved_gate_skips_polish_on_native_graph(benchmark, pipeline):
    run = pipeline(benchmark)
    result, runtime = execute(run)
    assert run.session.polish_mode == "auto"
    gate = evaluate_delivery_gate(run.session.v2_report)
    assert gate.passed and all(check.passed for check in gate.checks)
    assert result["researchSynthesis"]["review"]["approved"]
    assert [call["stage"] for call in run.wire.calls] == ["draft_research", "review_research"]
    assert runtime["visits"].get("PolishResearch", 0) == 0
    assert runtime["visits"]["FinishResearch"] == 1
    assert any(
        row["action"] == "polish_research"
        and row["status"] == "skipped"
        and row["reason"] == "step_a_approved_and_gate_passed"
        for row in result["researchSynthesis"]["stages"]
    )


def test_r4_round_three_archive_replay_is_read_only():
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r3/report.json"
    if not path.is_file():
        pytest.skip(f"Archived Round 3 benchmark report not present: {path}")
    original = path.read_bytes()
    archived = json.loads(original)
    report = ResearchReportV2.model_validate(archived["reportV2"])
    raw = {row["id"]: evidence_text(row) for row in archived["pullRequests"]}
    for row in archived["papers"]:
        blocks = row.get("fullText", {}).get("blocks", [])
        if blocks:
            raw[row["id"]] = row["summary"] + "\n" + "\n".join(b["text"] for b in blocks)
    issues = validate_v2_numeric_grounding(report, raw)
    assert issues and all(":summary: ambiguous evidence reference" in issue for issue in issues)
    for card in report.pr_cards:
        counts = Counter()
        for ref in card.evidence_refs:
            counts[ref.ref_id] += 1
            if counts[ref.ref_id] > 1:
                ref.ref_id += f":{counts[ref.ref_id]}"
    assert not validate_v2_numeric_grounding(report, raw)
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "prompt",
    [V2_WRITER_PROMPT, V2_POLISH_PROMPT, V2_REVISION_PROMPT],
    ids=["writer", "polish", "revision"],
)
def test_v25_v26_writer_contract_is_concise_and_macro_level(prompt):
    for term in (
        "decisionMatrix",
        "空列表 []",
        "bottleneckCards",
        "3–4",
        "≤20",
        "≤90",
        "coreIdeaSummary",
        "vllmAscendStatus",
        "briefLead",
        "2–3",
        "≤120",
        "4–6",
        "200–320",
        "3–5",
        "≤80",
        "[ref_id]",
        "源码路径",
        "_prepare_input",
        "execute_model",
        "@github_user",
        "Algorithm 1",
        "6.5K 行 Python",
    ):
        assert term in prompt
    for obsolete in ("每格 ≤40", "300–500", "100–200", "一页速查表"):
        assert obsolete not in prompt
    assert "全篇唯一总览表" in V2_WRITER_PROMPT
    assert "4–7 条互斥路线" in V2_WRITER_PROMPT


@pytest.fixture
def v25_benchmark(benchmark):
    case = deepcopy(benchmark)
    extra = case.paper_cards[1].model_copy(deep=True)
    extra.paper_id, extra.title, extra.route_id = "paper-cache", "CacheRelay", "cache"
    extra.evidence_refs = [
        EvidenceRef(
            ref_id="ref-paper-cache",
            source_id=extra.paper_id,
            section="Synthetic design",
            quote_excerpt="Synthetic cache relay batches state transfers across workers.",
        )
    ]
    case.paper_cards.append(extra)
    case.draft.route_chapters.append(
        RouteChapter(
            route_id="cache",
            title="状态传输合批",
            bottleneck_solved="小块传输的调度开销。",
            brief_lead="合并小块状态传输。CacheRelay 提供论文机制，工程侧仍需核验。",
            tradeoff_summary="等待合批会增加少量延迟。",
            paper_ids=[extra.paper_id],
            pr_ids=[],
            vllm_ascend_summary="尚未取得对应的 vLLM 与 Ascend 实现证据。",
        )
    )
    case.draft.background_and_taxonomy.taxonomy_overview.append(
        TaxonomyCategory(
            route_id="cache",
            name="状态传输合批",
            core_mechanism="合并小块传输。",
            problem_addressed="传输派发开销。",
            tradeoff="等待合批。",
            source_ids=[extra.paper_id],
        )
    )
    case.draft.executive_summary.decision_matrix = []
    case.draft.executive_summary.key_takeaways = [
        "分块缓解交互等待，分离减少资源干扰。",
        "状态传输合批减少派发开销，需权衡等待时间。",
        "框架可迁移不等于目标设备已验证。",
    ]
    case.draft.background_and_taxonomy.bottleneck_cards = [
        BottleneckCard(index=i, title=f"**{title}**", summary=summary)
        for i, (title, summary) in enumerate(
            [
                ("长任务阻塞短任务", "长提示占据执行时间，交互请求需要等待。"),
                ("计算与带宽争用", "不同阶段共用资源，难以分别调优。"),
                ("状态搬运开销", "小块状态频繁搬运，增加派发成本。"),
            ],
            1,
        )
    ]
    for chapter in case.draft.route_chapters:
        chapter.brief_lead = chapter.brief_lead or chapter.comparative_narrative
        chapter.comparative_narrative = ""
    for row in case.draft.background_and_taxonomy.taxonomy_overview:
        row.core_idea_summary = row.core_mechanism
        row.vllm_ascend_status = "论文与工程证据分别核验，Ascend 性能仍需验证。"
    for paper in case.paper_cards[:2]:
        paper.venue_name, paper.venue_tier, paper.publication_status = "OSDI", "ccf_a", "accepted"
        paper.method.design_points = [
            DesignPoint(
                title="限制资源争用",
                challenge_addressed="长任务独占资源",
                mechanism="拆分任务并限制每次执行预算。",
            )
        ]
        paper.effects_and_limits.engineering_applicability = "调度思路可迁移，目标设备仍需验证。"
    case.query_plan.accepted_venue_queries = ["OSDI inference scheduling"]
    case.retrieval_coverage_summary.accepted_venue_papers = 5
    case.retrieval_coverage_summary.ccf_a_papers_read = 1
    return case


@pytest.mark.parametrize("polish_mode", ["auto", "always"])
def test_v25_complete_synthesis_and_independent_review(v25_benchmark, pipeline, polish_mode):
    run = pipeline(v25_benchmark, polish_mode=polish_mode)
    result, runtime = execute(run)
    report = ResearchReportV2.model_validate(result["reportV2"])
    assert result["researchSynthesis"]["review"]["approved"] is True
    assert report.delivery_gate.passed and not validate_v2_synthesis(report)
    assert report.executive_summary.decision_matrix == []
    assert len(report.background_and_taxonomy.bottleneck_cards) == 3
    assert len(report.route_chapters) == 3
    assert all(0 < len(c.brief_lead) <= 120 for c in report.route_chapters)
    counts = report.appendices.retrieval_coverage_summary
    assert (counts.accepted_venue_papers, counts.ccf_a_papers_read) == (5, 2)
    assert runtime["visits"].get("PolishResearch", 0) == (polish_mode == "always")
    assert [call["stage"] for call in run.wire.calls] == (
        ["draft_research", "polish_research", "review_research"]
        if polish_mode == "always"
        else ["draft_research", "review_research"]
    )
    assert report.paper_cards[0].method.design_points
    assert report.paper_cards[0].venue_tier == "ccf_a"


def test_v25_bottleneck_patch_and_compaction_preserve_new_evidence(v25_benchmark, pipeline):
    run = pipeline(v25_benchmark)
    card = run.session.paper_cards[0]
    card.method.design_points[0].mechanism = "机制解释。" * 120
    card.effects_and_limits.engineering_applicability = "工程适用边界。" * 100
    original = run.session._payload()
    compact = run.session._compact_payload()
    before, after = original["paper_cards"][0], compact["synthesisIndex"]["sourceCatalog"][0]
    for name in ("venueName", "venueTier", "publicationStatus"):
        assert before[name] == after[name]
    assert "designPoints" not in json.dumps(compact)
    assert (
        card.method.design_points[0].mechanism == before["method"]["designPoints"][0]["mechanism"]
    )
    assert (
        card.effects_and_limits.engineering_applicability
        == before["effectsAndLimits"]["engineeringApplicability"]
    )
    assert compact["retrieval_coverage_summary"] == original["retrieval_coverage_summary"]
    assert compact["retrieval_coverage_summary"]["acceptedVenuePapers"] == 5
    assert compact["retrieval_coverage_summary"]["ccfAPapersRead"] == 1
    patch = {
        "backgroundAndTaxonomy": {
            "bottleneckCards": [
                {"index": 1, "title": "**等待成本**", "summary": "长任务延长交互等待。"}
            ]
        }
    }
    polished = merge_editorial_patch(v25_benchmark.draft, patch)
    assert len(polished.background_and_taxonomy.bottleneck_cards) == 1
    assert len(v25_benchmark.draft.background_and_taxonomy.bottleneck_cards) == 3
    assert polished.route_chapters == v25_benchmark.draft.route_chapters


@pytest.mark.parametrize("upstream", [0, 7])
def test_v25_controller_passes_venue_counts_and_assembly_keeps_max(v25_benchmark, upstream):
    workflow = workflow_for(v25_benchmark)
    workflow.paper_cards = v25_benchmark.paper_cards
    workflow.pr_cards = v25_benchmark.pr_cards
    workflow.retrieval_coverage_summary = RetrievalCoverageSummary(accepted_venue_papers=4)
    controller = ResearchController(workflow, [], Deadline(360))
    controller.pr.pr_cards = v25_benchmark.pr_cards
    controller.paper = SimpleNamespace(
        retrieval_coverage={
            "acceptedVenuePapers": 6,
            "ccfAPapersRead": upstream,
        }
    )
    assert controller._prepare_research() == "draft_research"
    coverage = controller.reader.retrieval_coverage_summary
    assert (coverage.accepted_venue_papers, coverage.ccf_a_papers_read) == (6, upstream)
    report = controller.reader._assemble(v25_benchmark.draft)
    assert report.appendices.retrieval_coverage_summary.ccf_a_papers_read == max(2, upstream)


@pytest.mark.parametrize("connector", ["with", "via", "using", "through", "called", "named"])
def test_v25_title_tail_alias_binds_its_measurement(benchmark, connector):
    report = report_for(benchmark)
    report.paper_cards[
        0
    ].title = f"Taming Throughput-Latency Tradeoff in LLM Inference {connector} Sarathi-Serve"
    report.executive_summary.direct_answer = "Sarathi-Serve 吞吐为基线的 1.8×。"
    assert not validate_v2_numeric_grounding(report)
    report.executive_summary.direct_answer = "Sarathi-Serve 吞吐为 2400 tokens/s。"
    assert any("2400" in issue for issue in validate_v2_numeric_grounding(report))


@pytest.mark.parametrize(
    "name",
    [
        "Sarathi-Serve",
        "POD-Attention",
        "LMCache",
        "DistServe",
        "Mooncake",
        "ReKV",
        "TaiChi",
        "SPAD",
        "HiSparse",
        "Splitwise",
        "NanoFlow",
        "LoongServe",
    ],
)
def test_v25_distinct_system_names_and_generic_title_words(name):
    title = f"Efficient LLM Inference Serving Attention Throughput-Latency Enterprise-Scale {name}"
    assert verification._title_aliases(title) == {name}
    assert not verification._title_aliases("Serving LLM Inference with Chunked Prefills")


def test_v25_sentence_source_binding_handles_sarathi_and_sarathi_serve(benchmark):
    report = report_for(benchmark)
    report.paper_cards[0].title = "SARATHI: Efficient Inference"
    report.paper_cards[1].title = "Taming Inference with Sarathi-Serve"
    report.route_chapters[0].comparative_narrative = "SARATHI 提供分块调度机制。"
    report.route_chapters[1].comparative_narrative = "Sarathi-Serve 提供分离执行机制。"
    report.executive_summary.direct_answer = (
        "SARATHI 吞吐为基线的 1.8×；Sarathi-Serve 吞吐为 2400 tokens/s。"
    )
    assert not validate_v2_numeric_grounding(report)
    report.executive_summary.direct_answer = (
        "SARATHI 吞吐为 2400 tokens/s；Sarathi-Serve 吞吐为基线的 1.8×。"
    )
    issues = validate_v2_numeric_grounding(report)
    assert any("2400" in i and "sourceIds=paper-sarathi" in i for i in issues)
    assert any("1.8" in i and "sourceIds=paper-distserve" in i for i in issues)


@pytest.mark.parametrize(
    "hardware,aliases",
    [
        *[
            (name, "AMD ROCm")
            for name in ("MI250X", "MI300X", "MI325X", "MI350", "MI355X", "ROCm", "HIP", "Instinct")
        ],
        *[
            (name, "Ascend 昇腾 NPU")
            for name in ("910B", "910C", "Ascend", "CANN", "ACL", "vllm-ascend")
        ],
        *[
            (name, "NVIDIA CUDA")
            for name in (
                "A100",
                "A800",
                "H100",
                "H200",
                "H800",
                "B100",
                "B200",
                "B300",
                "GB200",
                "GB300",
                "A6000",
                "L40",
                "CUDA",
                "NVLink",
                "CUTLASS",
                "TensorRT",
            )
        ],
    ],
)
def test_v25_hardware_vendor_aliases_stay_source_bound(hardware, aliases):
    assert not validate_bound_prose(f"已在 {aliases} 平台验证。", hardware, "fixture")
    for other in ("FPGA", "TPU", "ASIC"):
        assert validate_bound_prose(f"已在 {other} 平台验证。", hardware, "fixture")


@pytest.mark.parametrize(
    "source,claim",
    [
        (r"Throughput is $3.7\times$ baseline.", "吞吐为 3.7× 基线。"),
        (r"Throughput is $4.0\times$ baseline.", "吞吐为 4.0 倍基线。"),
        (r"Throughput improves $57\%$.", "吞吐提升 57％。"),
        (r"TTFT is $30\,\text{seconds}$.", "TTFT 为 30 秒。"),
        (r"Latency is $30~\mathrm{s}$.", "时延为 30 秒。"),
        ("TBT is 0.1 seconds per token.", "TBT 上限每 token 0.1 秒。"),
        ("Latency is 3 ms.", "时延为 3 毫秒。"),
        ("Latency is 3 us.", "时延为 3 微秒。"),
        ("Throughput is 2400 tok/s.", "吞吐为 2400 tokens/s。"),
        (r"Throughput is $1.16-1.63\times$.", "吞吐为 1.16–1.63×。"),
        ("Throughput is 2.0–4.6×.", "吞吐为 2.0-4.6 倍。"),
        ("Throughput improves 9–47%.", "吞吐提升 9-47%。"),
        ("Latency decreases 29–77%.", "时延下降 29-77%。"),
        (
            "TTFT is 30 seconds, while TBT is 0.1 seconds per token. "
            "Only 57% of requests meet the TBT SLO.",
            "TTFT 上限 30 秒、TBT 上限每 token 0.1 秒，57% 请求满足 TBT SLO。",
        ),
        (
            "Throughput improves, with enhancements ranging from 50% to 525%.",
            "吞吐提升 50% 至 525%。",
        ),
        (
            "Mooncake handles 75% more requests under its SLO.",
            "Mooncake 的 75% 是满足 SLO 的请求数增量。",
        ),
        (
            "Chunking affects overall prefill runtime. Smaller chunks introduce higher overhead. "
            "The measured overhead is at most 25%.",
            "prefill 耗时增加 25%。",
        ),
    ],
)
def test_v25_measurement_notations_and_local_metric_context(source, claim):
    assert not validate_bound_prose(claim, source, "fixture")


@pytest.mark.parametrize(
    "claim",
    [
        "吞吐为 1.15–1.63×。",
        "吞吐为 1.16–1.64×。",
        "吞吐为 116–163%。",
        "时延为 1.16–1.63×。",
        "吞吐为 9.8×。",
    ],
)
def test_v25_range_equivalence_cannot_invent_endpoints_units_or_metrics(claim):
    assert validate_bound_prose(claim, r"Throughput is $1.16-1.63\times$.", "fixture")


@pytest.mark.parametrize("claim", ["时延降低 57%。", "吞吐提升 57%。"])
def test_v25_request_attainment_is_not_latency_or_throughput_gain(claim):
    source = "Only 57% of requests meet the TBT SLO."
    assert validate_bound_prose(claim, source, "fixture")


def test_v25_roadmap_can_explicitly_bind_multiple_routes(benchmark):
    report = report_for(benchmark)
    row = report.engineering_roadmap.open_gaps[0]
    row.source_ids = ["paper-sarathi", "paper-distserve", "pr-vllm-103"]
    row.rationale = "Sarathi-Serve 吞吐为 1.8×；DistServe 吞吐为 2400 tokens/s。"
    assert not validate_v2_numeric_grounding(report)
    row.source_ids.remove("paper-distserve")
    assert any("outside bound sources" in i for i in validate_v2_numeric_grounding(report))
    row.source_ids.append("invented-card")
    assert not evaluate_delivery_gate(report).passed


def test_v25_named_comparison_cannot_borrow_third_source_hardware(benchmark):
    report = report_for(benchmark)
    report.pr_cards[1].hardware_dependency = "FPGA TPU ASIC"
    report.route_chapters[0].brief_lead = "Sarathi-Serve 与 PR #101 已在 FPGA 上验证。"
    assert any("FPGA" in issue for issue in validate_v2_numeric_grounding(report))


def test_v25_integration_host_does_not_replace_the_cited_measurement_owner(benchmark):
    report = report_for(benchmark)
    card = report.paper_cards[1]
    card.evidence_refs[
        0
    ].quote_excerpt = "Integrated into Sarathi-Serve, this method improves throughput by 22%."
    report.route_chapters[
        1
    ].brief_lead = "集成进 Sarathi-Serve 后吞吐提升 22% [ref-paper-distserve]。"
    assert not validate_v2_numeric_grounding(report)
    report.route_chapters[1].brief_lead = "Sarathi-Serve 吞吐提升 22% [ref-paper-distserve]。"
    assert any(
        "conflicts with the named source" in i for i in validate_v2_numeric_grounding(report)
    )
    report.route_chapters[
        1
    ].brief_lead = "集成进 Sarathi-Serve 后吞吐为 1.8× [ref-paper-distserve]。"
    assert any("1.8" in i for i in validate_v2_numeric_grounding(report))


@pytest.mark.parametrize("field", ["bottleneck", "core_idea", "status", "brief_lead"])
def test_v25_new_prose_fields_are_grounded(v25_benchmark, field):
    report = report_for(v25_benchmark)
    target, name = {
        "bottleneck": (report.background_and_taxonomy.bottleneck_cards[0], "summary"),
        "core_idea": (report.background_and_taxonomy.taxonomy_overview[0], "core_idea_summary"),
        "status": (report.background_and_taxonomy.taxonomy_overview[0], "vllm_ascend_status"),
        "brief_lead": (report.route_chapters[0], "brief_lead"),
    }[field]
    setattr(target, name, "吞吐提升 9.8× [ref-paper-sarathi]。")
    assert any("9.8" in issue for issue in validate_v2_synthesis(report))


@pytest.mark.parametrize(
    "prose",
    [
        "修改 vllm/worker/model_runner.py。",
        "调用 _prepare_input。",
        "execute_model 完成执行。",
    ],
)
@pytest.mark.parametrize(
    "field", ["summary", "takeaway", "bottleneck", "taxonomy", "lead", "roadmap"]
)
def test_v25_macro_prose_blocks_code_noise(v25_benchmark, prose, field):
    report = report_for(v25_benchmark)
    if field == "takeaway":
        report.executive_summary.key_takeaways = [prose]
    else:
        target, name = {
            "summary": (report.executive_summary, "direct_answer"),
            "bottleneck": (report.background_and_taxonomy.bottleneck_cards[0], "summary"),
            "taxonomy": (report.background_and_taxonomy.taxonomy_overview[0], "core_idea_summary"),
            "lead": (report.route_chapters[0], "brief_lead"),
            "roadmap": (report.engineering_roadmap.open_gaps[0], "rationale"),
        }[field]
        setattr(target, name, prose)
    assert verification.validate_v2_macro_prose(report)
    assert validate_v2_synthesis(report)


def test_v25_abstract_card_warnings_are_structured_and_nonblocking(benchmark, pipeline):
    benchmark.paper_cards[0].method.concrete_design = "Algorithm 1 uses 6.5K lines of Python."
    benchmark.pr_cards[0].optimization = "修改 vllm/worker/runner.py 中的 _prepare_input。"
    run = pipeline(benchmark)
    result, _ = execute(run)
    review = result["researchSynthesis"]["review"]
    assert review["approved"] and not review["deterministicIssues"]
    warnings = review["abstractionWarnings"]
    assert {w["sourceIds"][0] for w in warnings} == {"paper-sarathi", "pr-vllm-101"}
    assert {w["fieldPath"] for w in warnings} == {
        "paperCards[0].method.concreteDesign",
        "prCards[0].optimization",
    }
    assert all(w["kind"] == "abstraction_warning" and w["reason"] for w in warnings)
    payload = next(call["payload"] for call in run.wire.calls if call["stage"] == "review_research")
    assert payload["abstractionWarnings"] == warnings
    assert "非阻断" in V2_SYNTHESIS_REVIEW_PROMPT


def test_v25_macro_guard_preserves_public_systems_and_pr_numbers(v25_benchmark):
    report = report_for(v25_benchmark)
    report.executive_summary.direct_answer = (
        "PR #123 对比 Sarathi-Serve、POD-Attention、LMCache、DistServe、Mooncake、ReKV、"
        "TaiChi、SPAD、HiSparse、Splitwise、NanoFlow、LoongServe。"
        "LLaMA-13B 与 LLaMA2 的状态为 not_verified_in_vllm，PR 状态为 ascend_pr_available。"
    )
    assert not verification.validate_v2_macro_prose(report)


def test_v25_optimistic_review_cannot_approve_source_path_leak(v25_benchmark, pipeline):
    run = pipeline(v25_benchmark)
    report = report_for(v25_benchmark)
    report.route_chapters[0].brief_lead = "调用 vllm/worker/model_runner.py 的 _prepare_input。"
    review = review_v2_synthesis(QUERY, report, model=run.model, deadline=Deadline(60))
    assert review["approved"] is False
    assert any("routeChapters[0].briefLead" in i for i in review["deterministicIssues"])
    assert any(i["kind"] == "deterministic_validation" for i in review["issues"])


def test_v25_venue_counts_preserve_existing_appendix_receipt(v25_benchmark):
    report = assemble_report_v2(
        QUERY,
        v25_benchmark.draft,
        **inputs(v25_benchmark),
        appendices={"retrievalCoverageSummary": {"acceptedVenuePapers": 9, "ccfAPapersRead": 7}},
    )
    counts = report.appendices.retrieval_coverage_summary
    assert (counts.accepted_venue_papers, counts.ccf_a_papers_read) == (9, 7)


def test_v25_ready_for_ascend_cannot_use_only_paper_or_empty_evidence(benchmark):
    report = report_for(benchmark)
    row = report.engineering_roadmap.ready_for_ascend[0]
    for ids in (["paper-sarathi"], ["missing-source"]):
        row.source_ids = ids
        assert any("requires verified" in i for i in validate_v2_numeric_grounding(report))


def test_v25_round_four_archive_replay_is_read_only():
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r4/report.json"
    if not path.is_file():
        pytest.skip(f"Archived Round 4 benchmark report not present: {path}")
    original = path.read_bytes()
    archived = json.loads(original)
    report = ResearchReportV2.model_validate(archived["reportV2"])
    raw = {row["id"]: evidence_text(row) for row in archived["pullRequests"]}
    for row in archived["papers"]:
        blocks = row.get("fullText", {}).get("blocks", [])
        if blocks:
            raw[row["id"]] = row["summary"] + "\n" + "\n".join(b["text"] for b in blocks)
    for sources in (None, raw):
        issues = validate_v2_numeric_grounding(report, sources)
        # These two archive paragraphs really omit attribution; preserving their
        # diagnostics protects the summary guard while all cited regressions clear.
        assert set(issues) == {
            f"{path}: measurements need an explicit [ref_id] or named source"
            for path in (
                "executiveSummary.keyTakeaways[1]",
                "backgroundAndTaxonomy.bottleneckAnalysis",
            )
        }
    assert path.read_bytes() == original


@pytest.fixture(params=["current", "before_r6_shared_changes"])
def r6_shared_rules(request, monkeypatch):
    """Exercise the verifier with and without the parallel parser extensions."""
    if request.param == "current":
        return
    from sage_vllm_daily.topics import numeric_evidence as numeric

    def legacy_negated(text):
        return bool(
            re.search(
                r"未(?:提供|给出|测量|测得|测试|验证|报告|证实|证明|知)|尚无|无(?:数据|实验|测量|收益)|"
                r"不(?:能|代表|意味着|保证|支持)|没有|待验证|待核实|未披露|未说明|"
                r"\b(?:not|never|without|unknown|unmeasured|unverified)\b|"
                r"\bno\s+(?:data|measurable|measurement|evidence|benchmark|speedup)",
                text,
                re.I,
            )
        )

    capacity_aliases = {
        "serving capacity",
        "capacity",
        "load",
        "goodput",
        "request rate",
        "服务容量",
        "容量",
        "请求速率",
        "吞吐容量",
    }
    monkeypatch.setattr(numeric.rules, "_negated", legacy_negated)
    monkeypatch.setattr(
        numeric,
        "_EXTRA_METRICS",
        {
            kind: tuple(alias for alias in aliases if alias not in capacity_aliases)
            for kind, aliases in numeric._EXTRA_METRICS.items()
        },
    )


@pytest.mark.parametrize(
    "claim",
    [
        "主仓合入版本与 Ascend 侧支持程度本轮无 PR 证据，均未核验。",
        "主仓与 Ascend 状态, 本轮均未核验。",
        "需先核验 Ascend 侧支持分块 prefill 的注意力算子，本轮无合并 PR 证据。",
        "先在目标版本核对分块与拼批，再在 Ascend 上做算子正确性与输出延迟对照实测。",
        "无法判定各机制在主仓与 Ascend 插件中的合入版本。",
        "Ascend 侧没有可复核结果，尚未核验。",
        "Ascend 适用性尚未验证。",
        "Ascend 结果无证据。",
        "Ascend 结果无可核验材料。",
        "Ascend 无可用结果，无实测。",
        "Ascend 未实测，无法确认适用性。",
        "未提供 Ascend 结果，缺乏设备证据。",
        "缺少 Ascend 端到端证据。",
        "Ascend 算子待移植，接口待适配，结果待核对。",
        "Ascend 方案尚需评估，仍需验证。",
        "需要在 Ascend 上评估并移植。",
        "补做 Ascend 核验，核验算子是否支持分块。",
        "Ascend 存在证据缺口，建议先对照实测。",
        "Ascend is unverified, no PR evidence; plan testing whether it can be ported.",
        "均为 CUDA 原型，未见主仓或 Ascend 实现证据。",
        "落地前须核验 Ascend 量化传输与恢复算子，并补齐端到端验证。",
        "核验 Ascend 侧对等高速互联与零拷贝传输能力，替换后重测交接时延。",
        "Ascend 无等价机制证据。",
        "需 Ascend 提供等价的算子级资源分区原语，否则只能保留延迟预测思想。",
        "补读 Ascend 相关候选并做本地端到端与尾延迟对照。",
        "需求方要知道各自适用条件，以及在 vLLM 与昇腾上的真实落地边界。",
        "尚未取得对应的 vLLM 与 Ascend 实现证据。",
        "Ascend 侧需替换原语并实测，本轮无合并证据。",
        "Ascend 侧需核对等价注意力与采样算子。",
        "绝对数字不可直接外推到 Ascend 集群。",
        "论文侧无 Ascend 数据。",
        "分块调度在 Ascend 上的标定",
        "验证 Ascend 注意力算子的正确性，重测开销后再定预算。",
        "适配 Ascend 注意力与采样算子。",
        "改写为 Ascend 算子，实测 HCCL 带宽与消息大小曲线。",
        "核对 vllm-ascend 的探测接口，再重跑测试。",
        "替换为 HCCL 等价接口、验证 NPU 异步拷贝。",
        "需 Ascend 融合注意力算子支持跨块访问。",
        "Ascend 侧无确认移植证据。",
        "在 Ascend 运行时提供图重放能力前，优化不可原样启用。",
        "chunked prefill 在 vllm-ascend 的合并状态未取证。",
    ],
)
def test_r6_unverified_hardware_scopes_are_not_assertions(r6_shared_rules, claim):
    assert validate_bound_prose(claim, "Workspace reuse on CUDA GPU and vLLM.", "fixture") == []


@pytest.mark.parametrize(
    "claim,hardware",
    [
        ("该方案已验证 FPGA 适用性。", "FPGA"),
        ("工作区复用方案已支持 FPGA。", "FPGA"),
        ("已在 Ascend NPU 实测提速 2×。", "Ascend"),
        ("虽未在 TPU 上验证，但已在 FPGA 上加速 2×。", "FPGA"),
        ("TPU 尚未核验，但是工作区复用方案已支持 FPGA。", "FPGA"),
        ("TPU is unverified, but FPGA is supported.", "FPGA"),
        ("Ascend 尚未核验。工作区复用方案已支持 FPGA。", "FPGA"),
        ("验证结果表明该方案已支持 FPGA。", "FPGA"),
        ("已完成工作区复用方案在 Ascend 上的标定", "Ascend"),
    ],
)
def test_r6_affirmative_hardware_claims_stay_blocked(r6_shared_rules, claim, hardware):
    issues = validate_bound_prose(claim, "Workspace reuse on GPU. Speedup is 2x.", "fixture")
    assert any(f"ungrounded technical identifiers: {hardware}" in issue for issue in issues)
    assert not any("identifiers: TPU" in issue for issue in issues)


@pytest.mark.parametrize(
    "source_metric", ["serving capacity", "capacity", "load", "goodput", "request rate"]
)
@pytest.mark.parametrize("claim_metric", ["容量", "服务容量", "请求速率", "吞吐容量"])
def test_r6_capacity_multiple_is_not_its_latency_slo(r6_shared_rules, source_metric, claim_metric):
    source = f"Yi-34B on 2x A100: 3.7x higher {source_metric} under strict tail latency SLO."
    claim = f"严格尾延迟 SLO 下 Yi-34B（2×A100）{claim_metric}为 vLLM 的 3.7×。"
    assert validate_bound_prose(claim, source, "fixture") == []


def test_r6_capacity_label_after_multiple_overrides_preceding_tbt_slo(r6_shared_rules):
    source = "P99 TBT SLO allows 3.7x higher serving capacity."
    claim = "P99 TBT SLO 下容量为基线的 3.7×。"
    assert validate_bound_prose(claim, source, "fixture") == []


def test_r6_slo_attainment_percentage_is_not_adjacent_capacity(r6_shared_rules):
    source = "At 90% SLO attainment, serving capacity is 3.7x higher."
    claim = "90% SLO 达成率下容量为 3.7×。"
    assert validate_bound_prose(claim, source, "fixture") == []
    assert validate_bound_prose("吞吐提升 90%。", source, "fixture")


@pytest.mark.parametrize(
    "claim,source",
    [
        ("容量为 5.5×。", "Serving capacity is 3.7x."),
        ("容量为 9.8×。", "Serving capacity is 3.7x."),
        ("容量降低 3.7×。", "Serving capacity is 3.7x higher."),
        ("尾延迟降低 3.7×。", "Serving capacity is 3.7x higher under tail latency SLO."),
        ("容量为 3.7×。", "Latency is 3.7x."),
        ("容量为 3.7×。", "Throughput is 3.7x."),
        ("容量试验的 TTFT 提升 3.7×。", "Serving capacity is 3.7x higher."),
        ("容量为 3.7×。", "The capacity experiment's TTFT is 3.7x."),
        ("服务容量为 3.7×。", "Memory capacity is 3.7x."),
        ("服务容量为 3.7×。", "KV cache capacity is 3.7x."),
        ("服务容量为 3.7×。", "Load time is 3.7x."),
        ("显存容量为 3.7×。", "Serving capacity is 3.7x."),
    ],
)
def test_r6_capacity_cannot_change_value_direction_or_metric(r6_shared_rules, claim, source):
    assert any(
        "ungrounded measurement" in issue
        for issue in validate_bound_prose(claim, source, "fixture")
    )


@pytest.mark.parametrize("label", ["输出延迟", "token 间延迟", "每 token 延迟", "decoding latency"])
@pytest.mark.parametrize("unit", ["s", "ms", "us", "ns"])
def test_r6_output_latency_uses_the_tbt_metric(r6_shared_rules, label, unit):
    assert validate_bound_prose(f"{label}低于 150 {unit}。", f"TBT < 150 {unit}.", "fixture") == []


@pytest.mark.parametrize(
    "claim,source",
    [
        ("输出延迟低于 150 ms。", "TTFT < 150 ms."),
        ("TTFT 低于 150 ms。", "TBT < 150 ms."),
        ("输出延迟低于 120 ms。", "TBT < 150 ms."),
        ("输出延迟低于 150 ms。", "TBT < 120 ms."),
        ("输出延迟试验的 TTFT 低于 150 ms。", "TBT < 150 ms."),
    ],
)
def test_r6_output_latency_cannot_borrow_ttft_or_invent_values(r6_shared_rules, claim, source):
    assert any(
        "ungrounded measurement" in issue
        for issue in validate_bound_prose(claim, source, "fixture")
    )


@pytest.mark.parametrize("with_raw", [False, True])
@pytest.mark.parametrize("hardware", ["Ascend", "FPGA"])
def test_r6_engineering_interpretation_cannot_endorse_hardware(benchmark, with_raw, hardware):
    report = report_for(benchmark)
    paper = report.paper_cards[0]
    paper.effects_and_limits.engineering_applicability = f"{hardware} 尚未核验。"
    report.route_chapters[0].brief_lead = f"Sarathi-Serve 工作区复用方案已支持 {hardware}。"
    raw = {paper.paper_id: paper.evidence_refs[0].quote_excerpt} if with_raw else None
    issues = validate_v2_numeric_grounding(report, raw)
    assert any(
        "briefLead: ungrounded technical identifiers: " + hardware in issue for issue in issues
    )
    report.route_chapters[0].brief_lead = f"Sarathi-Serve 的 {hardware} 结果本轮尚未核验。"
    assert validate_v2_numeric_grounding(report, raw) == []


@pytest.mark.parametrize("applicability", ["ascend_native", "ascend_pr_available"])
def test_r6_verified_pr_metadata_still_establishes_ascend_scope(benchmark, applicability):
    report = report_for(benchmark)
    card = report.pr_cards[0]
    card.ascend_applicability = applicability
    report.route_chapters[0].brief_lead = f"{card.title} 已支持 Ascend NPU。"
    assert validate_v2_numeric_grounding(report) == []


def test_r6_synthesis_prompts_require_plain_text_and_exact_latency_terms():
    assert "加粗核心标题" not in _V2_OUTPUT_BUDGET
    assert "全部 JSON 文本字段" in _V2_OUTPUT_BUDGET
    assert "bottleneckCards[].title" in _V2_OUTPUT_BUDGET
    assert "严禁使用 Markdown **...** 星号加粗" in _V2_OUTPUT_BUDGET
    assert "粗体样式由渲染层统一控制" in _V2_OUTPUT_BUDGET
    assert all(term in _V2_DECISION_CONTRACT for term in ("TTFT", "TBT", "ITL", "TPOT", "精确术语"))
    for prompt in (V2_WRITER_PROMPT, V2_POLISH_PROMPT, V2_REVISION_PROMPT):
        assert _V2_OUTPUT_BUDGET in prompt and _V2_DECISION_CONTRACT in prompt


def test_r6_assembly_cleans_title_markers_outside_schema_validation(benchmark, monkeypatch):
    # Constructed model instances bypass field validators, including schema cleanup.
    benchmark.draft.background_and_taxonomy.bottleneck_cards = [
        BottleneckCard.model_construct(index=1, title="**长任务**阻塞短任务", summary="等待执行。")
    ]
    observed = []
    original_dump = V2SynthesisDraft.model_dump

    def inspect_dump(draft, *args, **kwargs):
        observed.append(draft.background_and_taxonomy.bottleneck_cards[0].title)
        return original_dump(draft, *args, **kwargs)

    monkeypatch.setattr(V2SynthesisDraft, "model_dump", inspect_dump)
    report = report_for(benchmark)
    assert observed == ["长任务阻塞短任务"]
    assert report.background_and_taxonomy.bottleneck_cards[0].title == "长任务阻塞短任务"
    assert (
        benchmark.draft.background_and_taxonomy.bottleneck_cards[0].title == "**长任务**阻塞短任务"
    )


def test_r6_round_five_archive_replay_has_zero_false_positives(r6_shared_rules):
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r5/report.json"
    if not path.is_file():
        pytest.skip(f"Archived Round 5 benchmark report not present: {path}")
    original = path.read_bytes()
    archived = json.loads(original)
    report = ResearchReportV2.model_validate(archived["reportV2"])
    raw = {row["id"]: evidence_text(row) for row in archived["pullRequests"]}
    for row in archived["papers"]:
        blocks = row.get("fullText", {}).get("blocks", [])
        if blocks:
            raw[row["id"]] = row["summary"] + "\n" + "\n".join(block["text"] for block in blocks)
    try:
        assert validate_v2_numeric_grounding(report, raw) == []
        assert validate_v2_numeric_grounding(report) == []
    finally:
        assert path.read_bytes() == original


@pytest.fixture
def r7_archive():
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r6/report.json"
    if not path.is_file():
        pytest.skip(f"Archived Round 6 benchmark report not present: {path}")
    original = path.read_bytes()
    archived = json.loads(original)
    raw = {row["id"]: evidence_text(row) for row in archived["papers"] + archived["pullRequests"]}
    for row in archived["papers"]:
        raw[row["id"]] += "\n" + "\n".join(
            block["text"] for block in row.get("fullText", {}).get("blocks", [])
        )
    try:
        yield ResearchReportV2.model_validate(archived["reportV2"]), raw
    finally:
        assert sha256(path.read_bytes()).digest() == sha256(original).digest()


def test_r7_round_six_archive_has_zero_grounding_false_positives(r7_archive, r6_shared_rules):
    report, raw = r7_archive
    assert validate_v2_numeric_grounding(report, raw) == []


def test_r7_archived_pod_arithmetic_error_and_disclosure(r7_archive):
    report, raw = r7_archive
    index, pod = next(
        (index, card)
        for index, card in enumerate(report.paper_cards)
        if card.paper_id == "arxiv-2410.18038"
    )
    text = pod.effects_and_limits.performance_summary
    path = f"paperCards[{index}].effectsAndLimits.performanceSummary"
    expected = f"{path}: arithmetic mismatch: 151.8->106.8 is 29.6%, not 42%"
    assert verification._arithmetic_change_issues(text, path) == [expected]
    assert expected in validate_bound_prose(text, raw[pod.paper_id], path)
    disclosed = text.replace("106.8 对 151.8 秒", "106.8 对 151.8 秒，实降 29.6%")
    assert verification._arithmetic_change_issues(disclosed, path) == []
    assert not any(
        "arithmetic mismatch" in issue
        for issue in validate_bound_prose(disclosed, raw[pod.paper_id], path)
    )


@pytest.mark.parametrize("round_number", [5, 6])
def test_r7_other_archived_prose_has_no_arithmetic_false_positives(round_number):
    path = (
        Path(__file__).resolve().parents[1]
        / f"outputs/v2-benchmark-verify-r{round_number}/report.json"
    )
    if not path.is_file():
        pytest.skip(f"Archived Round {round_number} benchmark report not present: {path}")
    original = path.read_bytes()

    def check(value, field_path="reportV2"):
        if isinstance(value, dict):
            if value.get("paperId") == "arxiv-2410.18038":
                return
            for key, item in value.items():
                check(item, f"{field_path}.{key}")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                check(item, f"{field_path}[{index}]")
        elif isinstance(value, str):
            assert verification._arithmetic_change_issues(value, field_path) == []

    try:
        check(json.loads(original)["reportV2"])
    finally:
        assert sha256(path.read_bytes()).digest() == sha256(original).digest()


@pytest.mark.parametrize(
    "raw,cleaned",
    [
        (
            "| metric | result |\n| :--- | ---: |\n| latency | 12 ms |",
            "| metric | result | | latency | 12 ms |",
        ),
        ("Captured result.\n---\nLatency is 12 ms.", "Captured result. Latency is 12 ms."),
        ("  ```text\nLatency is 12 ms.\n```", "Latency is 12 ms."),
        ("> B003 Captured result.\n  > Latency is 12 ms.", "Captured result. Latency is 12 ms."),
    ],
)
def test_r7_quote_cleanup_matches_capture_without_changing_content(benchmark, raw, cleaned):
    from sage_vllm_daily.topics.query import _clean_pr_quote

    assert verification._clean_quote_for_match(raw) == cleaned
    assert verification._clean_quote_for_match(raw) == " ".join(_clean_pr_quote(raw).split())
    report = report_for(benchmark)
    card = report.pr_cards[0]
    card.evidence_refs[0].quote_excerpt = cleaned
    assert validate_v2_numeric_grounding(report, {card.pr_id: raw}) == []
    card.evidence_refs[0].quote_excerpt = raw
    assert validate_v2_numeric_grounding(report, {card.pr_id: cleaned}) == []


@pytest.mark.parametrize(
    "forged",
    [
        "Latency is 99 ms.",
        "> B003 Throughput is 12 ms.",
        "```text\nFabricated architecture quotation.\n```",
        "Latency is 12 ms. Added nonexistent words.",
        "B003\n---\n```",
    ],
)
def test_r7_quote_cleanup_never_accepts_forged_words_or_numbers(benchmark, forged):
    report = report_for(benchmark)
    card = report.pr_cards[0]
    card.evidence_refs[0].quote_excerpt = forged
    issues = validate_v2_numeric_grounding(report, {card.pr_id: "> B003 Latency is 12 ms.\n---"})
    assert any(
        f"evidenceRefs.{card.evidence_refs[0].ref_id}: quote is absent" in issue for issue in issues
    )


@pytest.mark.parametrize(
    "path,claim,source",
    [
        (
            "routeChapters[2].briefLead",
            "ReKV 联合决策传输精度与重算切点，昇腾侧 PR 把卸载路径的逐层同步拷贝改为异步批量搬运。",
            "ReKV controls transfer precision. Ascend PR batches asynchronous copies.",
        ),
        (
            "routeChapters[3].vllmAscendSummary",
            "两篇论文按 paper_prototype 判定且依赖计算单元级共置，昇腾需等价流复用与抢占能力；原地输出 PR 为 open 状态、限 ROCm 后端。",
            "ROCm backend.",
        ),
        (
            "engineeringRoadmap.needsPortingOrValidation[0].title",
            "分块预填充与无停顿批处理在昇腾的等价实现",
            "",
        ),
        (
            "engineeringRoadmap.needsPortingOrValidation[2].title",
            "图模式分发与动态投机长度的昇腾适配",
            "",
        ),
        (
            "engineeringRoadmap.needsPortingOrValidation[2].rationale",
            "图模式依赖 CUDA Graph 与特定注意力后端；动态投机仅有 H100 证据，昇腾侧接口、算子库与设备测试均未取得。",
            "CUDA Graph on H100.",
        ),
        (
            "engineeringRoadmap.needsPortingOrValidation[3].actionOrBlocker",
            "在昇腾集群上核验跨卡/跨节点 KV 传输带宽与注意力算子，再按真实输入输出比重设 P:D 比例并测 TTFT/TBT 达成率。",
            "",
        ),
        (
            "engineeringRoadmap.hardwareBlocked[0].actionOrBlocker",
            "阻塞于设备侧算子级流复用与抢占能力；在此之前无法在昇腾设备上复现其 SLO 保障机制。",
            "",
        ),
        (
            "engineeringRoadmap.hardwareBlocked[1].actionOrBlocker",
            "需重写为昇腾算子级融合并确认同类共置与片上内存控制能力，属内核重写而非配置移植。",
            "",
        ),
        (
            "engineeringRoadmap.openGaps[0].actionOrBlocker",
            "缺用重建 Q8 缓存做后续解码的质量与延迟证据，也缺昇腾侧分组反量化算子与双流重叠的验证。",
            "",
        ),
        ("engineeringRoadmap.openGaps[1].title", "昇腾上分块预填充调度的公开对比证据", ""),
        (
            "engineeringRoadmap.openGaps[1].actionOrBlocker",
            "需补充昇腾后端的实现状态与匹配基线的 TBT/吞吐对比，才能给出可部署结论。",
            "",
        ),
    ],
)
def test_r7_all_eleven_chinese_platform_scopes(r6_shared_rules, path, claim, source):
    assert validate_bound_prose(claim, source, path) == []


@pytest.mark.parametrize(
    "claim",
    [
        "昇腾侧设备测试未取得。",
        "尚无昇腾证据。",
        "未在昇腾运行。",
        "无法在昇腾运行。",
        "无法在昇腾部署。",
        "无法在昇腾启用。",
        "无法在昇腾支持。",
        "无法在昇腾验证。",
        "昇腾接口待补，也缺实测数据。",
        "昇腾需对应同步原语。",
        "昇腾需具备抢占机制。",
        "昇腾需提供重算路径。",
        "在昇腾上测试算子。",
        "在 Ascend 侧评估算子。",
    ],
)
def test_r7_platform_gaps_do_not_depend_on_shared_negation(r6_shared_rules, claim):
    assert validate_bound_prose(claim, "CUDA implementation.", "fixture") == []


@pytest.mark.parametrize("bucket", ["needsPortingOrValidation", "openGaps"])
@pytest.mark.parametrize("target", ["Ascend", "昇腾", "NPU", "CANN", "ACL"])
def test_r7_only_target_platforms_are_allowed_in_prospective_titles(bucket, target):
    assert (
        validate_bound_prose(f"{target} 的等价实现", "", f"engineeringRoadmap.{bucket}[0].title")
        == []
    )


def test_r7_title_missing_measurement_evidence_is_not_a_completed_test(r6_shared_rules):
    assert (
        validate_bound_prose(
            "Ascend 实测与调度公平性证据缺口", "", "engineeringRoadmap.openGaps[1].title"
        )
        == []
    )


@pytest.mark.parametrize(
    "path,claim,hardware",
    [
        ("engineeringRoadmap.needsPortingOrValidation[0].title", "FPGA 与昇腾的等价实现", "FPGA"),
        ("engineeringRoadmap.openGaps[0].title", "TPU 与 Ascend 的等价实现", "TPU"),
        ("engineeringRoadmap.needsPortingOrValidation[0].title", "需补充 FPGA 与昇腾适配", "FPGA"),
        ("engineeringRoadmap.openGaps[0].title", "昇腾已原生支持，仍需补充验证", "昇腾"),
        ("engineeringRoadmap.needsPortingOrValidation[0].title", "已在昇腾实测提速 2×", "昇腾"),
        ("engineeringRoadmap.openGaps[0].title", "昇腾加速方案", "昇腾"),
        ("engineeringRoadmap.openGaps[0].title", "昇腾原生支持", "昇腾"),
        ("engineeringRoadmap.openGaps[0].title", "昇腾实测", "昇腾"),
        ("engineeringRoadmap.readyForAscend[0].title", "昇腾等价实现", "昇腾"),
        ("engineeringRoadmap.needsPortingOrValidation[0].rationale", "昇腾等价实现", "昇腾"),
        ("fixture", "已在昇腾集群上核验并实测提速 2×", "昇腾"),
        ("fixture", "已在昇腾集群上核验提速 2×", "昇腾"),
        ("fixture", "已在 Ascend 910B 完成验证", "Ascend"),
        ("fixture", "在昇腾集群上核验通过", "昇腾"),
        ("fixture", "在昇腾集群上实测提速 2×", "昇腾"),
        ("fixture", "昇腾已原生支持", "昇腾"),
        ("fixture", "FPGA 加速", "FPGA"),
    ],
)
def test_r7_positive_or_unrelated_hardware_stays_blocked(r6_shared_rules, path, claim, hardware):
    issues = validate_bound_prose(claim, "GPU speedup is 2x.", path)
    assert any(
        "ungrounded technical identifiers" in issue and hardware in issue for issue in issues
    )


def test_r7_mixed_route_restores_only_its_companion_sources(benchmark):
    report = report_for(benchmark)
    report.paper_cards[0].title = "ReKV: Quantized KV transfer"
    chapter = report.route_chapters[0]
    chapter.brief_lead = (
        "ReKV 联合决策传输精度与重算切点，昇腾侧 PR 把逐层同步拷贝改为异步批量搬运。"
    )
    assert validate_v2_numeric_grounding(report) == []
    chapter.pr_ids.remove("pr-vllm-102")
    assert any(
        "briefLead: ungrounded technical identifiers: 昇腾" in issue
        for issue in validate_v2_numeric_grounding(report)
    )
    chapter.brief_lead = "DistServe 处理分离调度，昇腾侧 PR 搬运缓存。"
    assert any(
        "named source is outside bound sources" in issue
        for issue in validate_v2_numeric_grounding(report)
    )


def test_r7_mixed_route_restores_paper_identifiers_symmetrically(benchmark):
    report = report_for(benchmark)
    report.paper_cards[0].effects_and_limits.experimental_conditions = "CUDA evaluation."
    report.route_chapters[0].brief_lead = "PR #101 限制调度预算，论文原型依赖 CUDA。"
    assert validate_v2_numeric_grounding(report) == []


@pytest.mark.parametrize("reverse", [False, True])
def test_r7_mixed_route_cannot_borrow_companion_measurements(benchmark, reverse):
    report = report_for(benchmark)
    paper, pr = report.paper_cards[0], report.pr_cards[0]
    paper.title = "ReKV: Quantized KV transfer"
    donor, owner = (paper, pr) if reverse else (pr, paper)
    donor.evidence_refs[0].quote_excerpt = "Synthetic measurement: throughput improves by 20%."
    report.route_chapters[0].brief_lead = (
        "PR #101 吞吐提速 20%，论文原型处理 KV。" if reverse else "ReKV 提速 20%，PR 已合并。"
    )
    issues = validate_v2_numeric_grounding(report)
    owner_id = owner.pr_id if reverse else owner.paper_id
    assert any(
        "ungrounded measurement '20%'" in issue and f"sourceIds={owner_id}" in issue
        for issue in issues
    )


def test_r7_explicit_paper_reference_cannot_restore_uncited_pr_hardware(benchmark):
    report = report_for(benchmark)
    report.route_chapters[
        0
    ].brief_lead = "Sarathi-Serve 分块调度，昇腾侧 PR 异步搬运 [ref-paper-sarathi]。"
    assert any(
        "ungrounded technical identifiers: 昇腾" in issue
        for issue in validate_v2_numeric_grounding(report)
    )


@pytest.mark.parametrize(
    "text,expected",
    [
        ("P99 请求延迟较 vLLM 最高降 42%（106.8 对 151.8 秒）。", "151.8->106.8 is 29.6%, not 42%"),
        ("延迟降 42% (151.8 vs 106.8 s)", "151.8->106.8 is 29.6%, not 42%"),
        ("延迟最高降 42%（106.8 对 151.8）", "151.8->106.8 is 29.6%, not 42%"),
        ("延迟降低 42% (106.8 vs 151.8 s)", "151.8->106.8 is 29.6%, not 42%"),
        ("吞吐最高提升 50%（150 对 120 tok/s）", "120->150 is 25.0%, not 50%"),
        ("Latency reduced by 42% (106.8 versus 151.8 s).", "151.8->106.8 is 29.6%, not 42%"),
        ("吞吐加速 50%（120 对 150 tok/s）", "120->150 is 25.0%, not 50%"),
    ],
)
def test_r7_adjacent_parenthetical_percentage_arithmetic(text, expected):
    assert verification._arithmetic_change_issues(text, "fixture") == [
        f"fixture: arithmetic mismatch: {expected}"
    ]
    assert any(expected in issue for issue in validate_bound_prose(text, text, "fixture"))


@pytest.mark.parametrize(
    "text",
    [
        "延迟降 29.6%（106.8 对 151.8 秒）",
        "吞吐提升 25%（150 对 120 tok/s）",
        "能耗最高降 35%（均值 20.5%）",
        "P99 TTFT 最多降 4.3 倍",
        "中位 TTFT 从 25.4/46.2 秒降至 7.5/11.74 秒",
        "延迟最高降 42%（106.8 对 151.8 秒，实降 29.6%）",
        "延迟最高降 42%（106.8 对 151.8 秒）；实降 29.6%",
        "延迟降 42%，比例对照为 106.8 对 151.8",
        "延迟降 42%（比例 106.8 对 151.8）",
        "延迟降 42%（106.8/100 对 151.8/100）",
        "延迟降 42%（106.8% 对 151.8%）",
        "延迟降 42%（106.8 ms 对 151.8 s）",
        "缓存命中率大幅下降（如从 36.6% 降至 4.2%）",
    ],
)
def test_r7_parenthetical_arithmetic_ignores_correct_disclosed_or_ambiguous_pairs(text):
    assert verification._arithmetic_change_issues(text, "fixture") == []


@pytest.mark.parametrize("prompt", [V2_WRITER_PROMPT, V2_POLISH_PROMPT, V2_REVISION_PROMPT])
def test_r7_synthesis_prompt_scientific_and_chinese_prose_contract(prompt):
    for term in (
        "paper_prototype",
        "not_verified_in_vllm",
        "rfc_or_draft",
        "ascend_native",
        "ascend_pr_available",
        "portable_framework",
        "cuda_specific_needs_port",
        "unverified",
        "仅用于结构化枚举字段",
        "等任何中文正文字段原样输出",
        "必须改写为自然中文",
        "联合配置收益",
        "不得将总收益全部归因于单一改动或单个 PR",
        "该评测分数一致",
        "得分持平",
        "不得推演为“未改变输出”或“数值完全等价”",
        "禁止臆造",
        "谱系关系",
        "无原文引用不得称某 PR 是某论文的简化版",
        "85–115 字",
        "≤120 字",
        "含标点与英文字符",
        "严格不超过 120 字",
    ):
        assert term in prompt
    assert _V2_DECISION_CONTRACT in prompt and _V2_OUTPUT_BUDGET in prompt


def test_r7_reviewer_checks_the_same_editorial_boundaries():
    assert all(
        term in V2_SYNTHESIS_REVIEW_PROMPT
        for term in (
            "严禁在任何中文正文中原样输出",
            "联合配置收益",
            "未改变输出",
            "谱系关系",
            "briefLead 严格 ≤120 字",
            "含标点与英文字符",
        )
    )


def test_round9_r8_archive_preserves_only_missing_pr_binding(r6_shared_rules):
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r8/report.json"
    if not path.is_file():
        pytest.skip(f"Archived Round 8 benchmark report not present: {path}")
    original = path.read_bytes()
    digest = sha256(original).hexdigest()
    archived = json.loads(original)
    report = ResearchReportV2.model_validate(archived["reportV2"])
    raw = {row["id"]: evidence_text(row) for row in archived["pullRequests"]}
    for row in archived["papers"]:
        blocks = row.get("fullText", {}).get("blocks", [])
        if blocks:
            raw[row["id"]] = row["summary"] + "\n" + "\n".join(b["text"] for b in blocks)
    try:
        assert validate_v2_numeric_grounding(report, raw) == [
            "backgroundAndTaxonomy.taxonomyOverview[1].vllmAscendStatus: "
            "ungrounded technical identifiers: Ascend; sourceIds=arxiv-2407.00079"
        ]
        repaired = report.model_copy(deep=True)
        pr_id = "pr-vllm-ascend-15851"
        row = repaired.background_and_taxonomy.taxonomy_overview[1]
        row.source_ids.append(pr_id)
        chapter = next(c for c in repaired.route_chapters if c.route_id == row.route_id)
        chapter.pr_ids.append(pr_id)
        assert validate_v2_numeric_grounding(repaired, raw) == []
    finally:
        assert sha256(path.read_bytes()).hexdigest() == digest


@pytest.mark.parametrize(
    "path,claim",
    [
        (
            "backgroundAndTaxonomy.taxonomyOverview[3].vllmAscendStatus",
            "PagedAttention 即 vLLM 奠基机制，已随核心具备；vAttention 为绑定 CUDA 内存接口的论文实现，Ascend 需等价接口否则不可行。",
        ),
        (
            "routeChapters[0].vllmAscendSummary",
            "调度间隔已在主干合并、位于平台无关框架层，Ascend 需验证接口与行为；Medha 的并行与分块算子仍属论文原型。",
        ),
        (
            "routeChapters[1].vllmAscendSummary",
            "池化与缓存调度硬件无关，但 Ascend 落地需先核验低延迟 KV 传输原语与逐层异步加载算子；本轮无 Ascend 分离式调度 PR 卡可比较。",
        ),
        (
            "engineeringRoadmap.needsPortingOrValidation[0].rationale",
            "改动位于平台无关的框架调度层且已合并主干，但证据中无 Ascend 实测。",
        ),
        (
            "engineeringRoadmap.needsPortingOrValidation[0].actionOrBlocker",
            "在 Ascend 部署上复跑长上下文负载 A/B，确认与缓存感知准入的联合效果及短上下文无退化。",
        ),
        (
            "engineeringRoadmap.needsPortingOrValidation[1].rationale",
            "主干已合并但为 CUDA/NVIDIA 设备路径，Ascend 无确认适配证据。",
        ),
        (
            "engineeringRoadmap.needsPortingOrValidation[1].actionOrBlocker",
            "重写设备端匹配与增量状态更新算子并验证 Ascend 后端路径，补充接受率与正确性指标。",
        ),
        (
            "engineeringRoadmap.openGaps[0].rationale",
            "本次成卡范围内该路线只有论文证据，无法量化其在 Ascend 混合批次中的实际开销。",
        ),
    ],
)
def test_round9_r8_eight_platform_false_positives_clear(r6_shared_rules, path, claim):
    assert validate_bound_prose(claim, "vLLM on CUDA/NVIDIA GPU.", path) == []


@pytest.mark.parametrize(
    "claim,hardware",
    [
        (
            "Splitwise 与 Mooncake 均为论文原型，vLLM 主干未核验；本次成卡范围内无对应主干调度 PR，Ascend 侧仅见其他 PR 使用 Mooncake 连接器。",
            "Ascend",
        ),
        ("已在 Ascend 910B 实测提速 2×，后续需验证多卡扩展", "Ascend"),
        ("已在 Ascend 合并支持，待复跑压测", "Ascend"),
        ("已在 Ascend 合并支持，待补充压测", "Ascend"),
        ("已重写并验证通过 Ascend 后端路径", "Ascend"),
        ("已在 Ascend 复跑实测提速 2×", "Ascend"),
        ("已在 FPGA 实测提速 2×，后续需验证", "FPGA"),
    ],
)
def test_round9_completed_claims_cannot_borrow_disclaimers(r6_shared_rules, claim, hardware):
    issues = validate_bound_prose(claim, "vLLM on CUDA/NVIDIA GPU.", "fixture")
    assert any(
        "ungrounded technical identifiers" in issue and hardware in issue for issue in issues
    )
    if "2×" in claim:
        assert any(
            "ungrounded measurement" in issue and re.search(r"2[x×]", issue) for issue in issues
        )


@pytest.mark.parametrize(
    "claim",
    [
        "Ascend 910B 与 CANN，本次均未核验",
        "PR 已合并，Ascend 与 CANN，本次均未核验",
        "PR 已合并, Ascend 与 CANN, 本次均未核验",
        "FPGA 需等价接口",
        "补充 Ascend 适配数据",
        "复跑 Ascend 压测",
        "Ascend 后端路径，再核验接口",
        "Ascend 后端路径，先复跑压测",
        "本轮无 Ascend 合并 PR",
        "Ascend 无适配证据",
        "Ascend 无确认支持证据",
    ],
)
def test_round9_pending_clauses_keep_trailing_disclaimers(r6_shared_rules, claim):
    assert validate_bound_prose(claim, "", "fixture") == []


@pytest.mark.parametrize(
    "source,supported",
    [
        ("PR 已合并，Ascend 与 CANN，本次均未核验", False),
        ("已在 Ascend 合并支持，CANN 需验证", True),
        ("CANN 需验证，已在 Ascend 合并支持", True),
    ],
)
def test_round9_hardware_evidence_uses_the_same_claim_units(r6_shared_rules, source, supported):
    issues = validate_bound_prose("已在 Ascend 合并支持", source, "fixture")
    assert issues == ([] if supported else ["fixture: ungrounded technical identifiers: Ascend"])


def test_round9_generic_hardware_title_is_not_a_target_platform_exemption():
    issues = validate_bound_prose(
        "FPGA 需等价接口", "", "engineeringRoadmap.needsPortingOrValidation[0].title"
    )
    assert any("ungrounded technical identifiers: FPGA" in issue for issue in issues)


@pytest.mark.parametrize("prompt", [V2_WRITER_PROMPT, V2_POLISH_PROMPT, V2_REVISION_PROMPT])
def test_round9_taxonomy_pr_facts_require_route_source_bindings(prompt):
    assert (
        "taxonomyOverview[].vllmAscendStatus 凡提及 Ascend 或 vLLM PR（包括使用 Mooncake 连接器的其他 PR），\n"
        "必须将对应真实 PR ID 绑定进该路线的 prIds 与 sourceIds。"
    ) in prompt
    assert "不得在当前总览断言该 PR 的事实" in prompt
    assert "跨路线 PR 情况请在可跨路线绑定 sourceIds 的 engineeringRoadmap 中说明" in prompt


def test_round9_negated_completion_keeps_gap_disclaimer(r6_shared_rules):
    path = "engineeringRoadmap.openGaps[1].actionOrBlocker"
    assert (
        validate_bound_prose(
            "缺口：vllm-ascend 中 chunked prefill 与混合批调度的合并 PR 及配置文档证据，"
            "不能据论文推断已支持。",
            "",
            path,
        )
        == []
    )
    for claim in (
        "已在 Ascend 合并支持，待补充压测",
        "已在 Ascend 910B 实测提速 2×，后续需验证多卡扩展",
    ):
        issues = validate_bound_prose(claim, "", path)
        assert any(
            "ungrounded technical identifiers" in issue and "Ascend" in issue for issue in issues
        )
        if "2×" in claim:
            assert any("ungrounded measurement" in issue for issue in issues)


@pytest.mark.parametrize("raw_dict", [False, True])
def test_round10_r9_archive_clears_all_24_issues_read_only(raw_dict):
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r9/report.json"
    if not path.is_file():
        pytest.skip(f"Archived Round 9 benchmark report not present: {path}")
    original = path.read_bytes()
    digest = sha256(original).digest()
    archived = json.loads(original)
    raw = {
        row["id"]: row if raw_dict else evidence_text(row)
        for row in archived["papers"] + archived["pullRequests"]
    }
    try:
        assert validate_v2_numeric_grounding(archived["reportV2"], raw) == []
    finally:
        assert sha256(path.read_bytes()).digest() == digest


@pytest.mark.parametrize(
    "marker",
    [
        "[20M]",
        "[4M]",
        "[3P+1D]",
        "[10P+10D]",
        "[0,0,0]",
        "[0,560,560]",
        "[CCF-A · OSDI 2024]",
    ],
)
def test_round10_plain_brackets_preserve_prose_and_source_scope(benchmark, marker):
    report = report_for(benchmark)
    claim = f"vLLM-{marker} 吞吐为 1.8×"
    report.route_chapters[0].brief_lead = claim
    assert validate_v2_numeric_grounding(report) == []
    report.paper_cards[0].evidence_refs[0].ref_id = "P6-E3"
    report.route_chapters[0].brief_lead = claim + " [P6-E3]"
    assert validate_v2_numeric_grounding(report) == []
    segments = list(verification._cited_segments(claim + " [P6-E3]", {"p6-e3"}))
    assert len(segments) == 1 and marker in segments[0][0] and segments[0][1] == ["P6-E3"]


@pytest.mark.parametrize(
    "citation",
    [
        "P9-E99",
        "pr-vllm-99999",
        "ref-missing",
        "paper-missing",
        "arxiv-0000.00000",
        "src-missing",
        "arXiv:0000.00000",
    ],
)
def test_round10_unknown_citations_still_outside_bound(benchmark, citation):
    report = report_for(benchmark)
    report.route_chapters[0].brief_lead = f"吞吐为 1.8× [{citation}]"
    assert any("outside bound sources" in issue for issue in validate_v2_numeric_grounding(report))


def test_round10_venue_acronyms_and_pdf_system_aliases(benchmark):
    assert validate_bound_prose("ACM/OSDI/TOS/ASPLOS/ICML 论文。", "", "fixture") == []
    assert any("FPGA" in issue for issue in validate_bound_prose("FPGA 已验证。", "", "fixture"))
    assert {"POD-Attention", "POD"} <= verification._title_aliases("POD-A ttention : A study")
    assert "GPU" not in verification._title_aliases("GPU-Attention: A study")
    report = report_for(benchmark)
    report.paper_cards[0].venue_name = "TESTCONF"
    report.route_chapters[0].brief_lead = "TESTCONF 论文 [ref-paper-sarathi]"
    assert validate_v2_numeric_grounding(report) == []


@pytest.mark.parametrize(
    "comparison,accepted",
    [
        ("106.8 对 151.8 秒（约 29.6%）", True),
        ("106.8 vs. 151.8 秒（约 29.6%）", True),
        ("106.8 对 151.8 秒（约 35.0%）", False),
        ("70.4 对 100 秒（约 29.6%）", False),
    ],
)
def test_round10_derived_percentage_requires_real_pair_and_exact_arithmetic(comparison, accepted):
    source = "Request latency decreases (106.8 seconds vs 151.8 seconds)."
    issues = validate_bound_prose("请求延迟降低至 " + comparison, source, "fixture")
    assert (issues == []) is accepted
    if not accepted:
        assert any("ungrounded measurement" in issue and "%" in issue for issue in issues)


@pytest.mark.parametrize(
    "claim",
    [
        "昇腾需要等价的核粒度分区与共享内存对齐能力，属需算子移植或硬件阻塞",
        "PR 未含昇腾硬件验证",
        "未在昇腾硬件上测试",
        "昇腾需在算子层重建等价能力",
        "在昇腾注意力算子内实现等价共置与共享内存对齐后才可评估",
        "昇腾需等价算子实现后评估",
    ],
)
def test_round10_prospective_platform_wording(claim):
    assert validate_bound_prose(claim, "", "fixture") == []


@pytest.mark.parametrize(
    "claim,accepted",
    [
        ("SM 粒度空间分区复用需要 NPU 等价原语", True),
        ("SM 粒度空间分区复用需要 FPGA 等价原语", False),
        ("SM 粒度空间分区复用需要 TPU 等价原语", False),
        ("已在昇腾实测提速 2×", False),
        ("已在昇腾实现并验证通过", False),
    ],
)
def test_round10_hardware_blocked_title_keeps_completed_claim_guard(claim, accepted):
    path = "engineeringRoadmap.hardwareBlocked[0].title"
    issues = validate_bound_prose(claim, "SM spatial partitioning", path)
    assert (issues == []) is accepted
    if not accepted:
        assert any("ungrounded technical identifiers" in issue for issue in issues)


@pytest.mark.parametrize(
    "claim,source",
    [
        ("TBT 为 50 ms", "TBT is 50\u200bm\u200bs"),
        ("SLO 达成率 90%", "We stay within latency constraints for >90% of requests."),
        ("90% SLO 满足率", "SLO attainment is 90%."),
        (
            "93.5% 平均 GPU 利用率（Dynamo 74.6%，其切换约 40 秒）",
            "Achieving 1.4× higher throughput and 93.5% average GPU utilization; "
            "Dynamo reaches 74.6% utilization. Reconfiguration latency is roughly 40 s.",
        ),
        (
            "显存开销 6.2%",
            "Creating contexts requires 4MB compared to total memory. "
            "Integrating with graph capture incurs a 6.2% overhead.",
        ),
    ],
)
def test_round10_local_measurement_metrics_are_symmetric(claim, source):
    assert validate_bound_prose(claim, source, "fixture") == []


def test_round10_utilization_and_time_cannot_be_throughput():
    text = verification._normalized_measurements(
        "1.4× 吞吐与 93.5% 平均 GPU 利用率（Dynamo 74.6%，其切换约 40 秒）"
    )
    facts = list(verification._prose_measurement_facts(text))
    assert [fact.metric for fact in facts if fact.number.unit == "%"] == [
        "utilization",
        "utilization",
    ]
    assert [fact.metric for fact in facts if fact.number.unit == "s"] == ["latency"]
    assert validate_bound_prose("吞吐提升 93.5%", "GPU utilization is 93.5%.", "fixture")
    assert validate_bound_prose(
        "显存开销 6.2%", "Total memory is 4MB. Runtime overhead is 6.2%.", "fixture"
    )


@pytest.mark.parametrize(
    "approved,available,verified,blocks",
    [
        (True, True, True, True),
        (False, True, True, True),
        (True, False, True, True),
        (True, True, False, True),
        (True, True, True, False),
    ],
)
def test_round10_fulltext_requires_approval_and_verified_identity(
    approved, available, verified, blocks
):
    source = {
        "summary": "Abstract",
        "evidenceText": "Verified passage",
        "readingCard": {"status": "approved" if approved else "rejected"},
        "fullText": {
            "status": "available" if available else "unavailable",
            "identityVerified": verified,
            "blocks": [{"text": "Full text measurement 22%."}] if blocks else [],
        },
    }
    for captured in (evidence_text(source), verification._raw_evidence(source)):
        assert ("Full text measurement" in captured) is (
            approved and available and verified and blocks
        )
    if approved and not (available and verified and blocks):
        assert evidence_text(source) == "Abstract\n\nVerified passage"


@pytest.mark.parametrize(
    "metric,claim,accepted",
    [
        ("吞吐为 1.8×", "吞吐为 1.8×", True),
        ("吞吐为 9.8×", "吞吐为 9.8×", False),
        ("987654", "吞吐为 987654×", False),
    ],
)
def test_round10_ref_metrics_cannot_inject_absent_numbers(
    benchmark, monkeypatch, metric, claim, accepted
):
    report = report_for(benchmark)
    card = report.paper_cards[0]
    ref = card.evidence_refs[0]
    ref.metrics = [metric]
    source = ref.quote_excerpt
    report.route_chapters[0].brief_lead = f"{claim} [{ref.ref_id}]"
    bound_evidence = []
    original = verification.validate_bound_prose

    def capture(text, evidence, path, **kwargs):
        if path == "routeChapters[0].briefLead":
            bound_evidence.append(evidence)
        return original(text, evidence, path, **kwargs)

    monkeypatch.setattr(verification, "validate_bound_prose", capture)
    issues = validate_v2_numeric_grounding(report, {card.paper_id: source})
    assert (issues == []) is accepted
    assert bound_evidence and any(metric in body for body in bound_evidence) is accepted


@pytest.mark.parametrize("prompt", [V2_WRITER_PROMPT, V2_POLISH_PROMPT, V2_REVISION_PROMPT])
def test_round10_correctness_only_pr_is_not_performance_evidence(prompt):
    assert "仅含单元测试、功能正确性或容器镜像校验的 PR" in prompt
    assert "不得在路线图或正文中扩写为端到端性能实测数据来源" in prompt


@pytest.mark.parametrize(
    "papers,prs,secondary,expected",
    [
        (0, 0, 0, 950),
        (4, 3, 0, 1259),
        (25, 45, 0, 4010),
        (100, 100, 400, 5400),
    ],
)
def test_v26_dynamic_budget_formula(papers, prs, secondary, expected):
    budgets = verification.compute_stage_budgets(papers, prs, secondary, hard_limit_seconds=5400)
    assert budgets["total_seconds"] == expected
    assert (
        verification.compute_dynamic_budget_seconds(papers, prs, secondary, hard_limit_seconds=5400)
        == expected
    )
    assert set(budgets) == {
        "paper_seconds",
        "pr_seconds",
        "secondary_seconds",
        "writer_seconds",
        "review_seconds",
        "polish_seconds",
        "total_seconds",
        "hard_limit_seconds",
    }


def test_v26_dynamic_budget_environment_clamps_and_explicit_legacy_limit(monkeypatch):
    monkeypatch.setenv("RESEARCH_MAX_DYNAMIC_SECONDS", "3601")
    assert verification.compute_dynamic_budget_seconds(25, 45) == 3601
    monkeypatch.setenv("RESEARCH_MAX_DYNAMIC_SECONDS", "99999")
    assert verification.compute_dynamic_budget_seconds(100, 100) == 5400
    monkeypatch.setenv("RESEARCH_MAX_DYNAMIC_SECONDS", "invalid")
    assert verification.compute_dynamic_budget_seconds(100, 100) == 5400
    assert verification.compute_dynamic_budget_seconds(25, 45, hard_limit_seconds=1) == 3600
    assert verification.compute_dynamic_budget_seconds(25, 45, explicit_max_seconds=120) == 120
    assert verification.compute_dynamic_budget_seconds(0, 0, review_input_tokens=-1) == 720
    assert (
        verification.compute_stage_budgets(0, 0, review_input_tokens=100000)["review_seconds"]
        == 300
    )
    assert (
        verification.DEFAULT_MAX_DYNAMIC_SECONDS,
        verification.MIN_DYNAMIC_SECONDS,
        verification.MAX_DYNAMIC_SECONDS,
    ) == (5400, 3600, 5400)


def test_v26_dynamic_graph_steps_formula_and_cap():
    assert verification.compute_dynamic_graph_steps(0, 0) == 160
    assert verification.compute_dynamic_graph_steps(25, 45) == 348
    assert verification.compute_dynamic_graph_steps(25, 45, wait_seconds=160) == 387
    assert verification.compute_dynamic_graph_steps(25, 45, 21) == 353
    assert verification.compute_dynamic_graph_steps(10000, 10000) == 2048
    assert agent_runtime.compute_dynamic_graph_steps is verification.compute_dynamic_graph_steps
    assert agent_runtime.ProgressReporter is verification.ProgressReporter


def test_v26_deadline_expansion_fixed_cap_cancellation_and_budget(monkeypatch):
    from threading import Event

    clock = [100.0]
    monkeypatch.setattr(verification.time, "monotonic", lambda: clock[0])
    event = Event()
    deadline = Deadline(720, hard_limit_seconds=5400, cancel_event=event)
    clock[0] += 60
    assert deadline.expand_to(4010) == 4010 and deadline.remaining == 3950
    assert deadline.started == 100 and deadline.expires == 4110
    assert deadline.expand_to(9999) == 5400
    assert deadline.expand_to(10) == 5400
    assert deadline.budget("review", 8000, 200000).max_seconds == 5340
    fixed = Deadline(120)
    assert fixed.expand_to(5400) == 120
    capped = Deadline(120, hard_limit_seconds=5400, explicit_max_seconds=360)
    assert capped.expand_to(5400) == 360
    event.set()
    assert deadline.is_cancelled
    with pytest.raises(verification.ResearchCancelled) as caught:
        deadline.check()
    assert caught.value.stop_reason == "cancelled"
    assert verification.failure_diagnostic(caught.value, "review")["code"] == "cancelled"
    with pytest.raises(verification.ResearchCancelled):
        deadline.budget("review", 60, 200000)
    clock[0] += 6000
    with pytest.raises(verification.ResearchDeadline) as caught:
        fixed.check()
    assert caught.value.stop_reason == "hard_time_limit"


def test_v26_source_index_is_immutable_versioned_and_reused(monkeypatch):
    cache = verification.SourceEvidenceIndexCache()
    source = "On A100, throughput rises from 100 tokens/s to 200 tokens/s. A 32-layer model."
    parses = []
    original = verification._source_measurement_facts

    def counted(text):
        parses.append(text)
        yield from original(text)

    monkeypatch.setattr(verification, "_source_measurement_facts", counted)
    index = cache.get("paper", source)
    assert index is cache.get("paper", source)
    assert index.key == ("paper", sha256(source.encode()).hexdigest(), cache.parser_version)
    assert index.model_layers == frozenset({32}) and index.facts and index.ordered_pairs
    assert isinstance(index.facts, tuple) and "NVIDIA" in index.identifier_text
    with pytest.raises(FrozenInstanceError):
        index.raw_text = "changed"
    for _ in range(3):
        assert not validate_bound_prose(
            "吞吐提升100%（从100 tokens/s到200 tokens/s）",
            source,
            "test",
            index_cache=cache,
            bound_indexes=(index,),
        )
    assert len(parses) == 1
    assert cache.get("paper", source + " changed").content_hash != index.content_hash
    cache.parser_version = "next-parser"
    assert cache.get("paper", source).parser_version != index.parser_version
    assert len(parses) == 3


@pytest.mark.parametrize(
    "source,claim,valid",
    [
        ("Throughput is 2x on A100; a 32-layer model.", "吞吐为2倍，使用32层模型与NVIDIA", True),
        ("Throughput is 2x on A100; a 32-layer model.", "吞吐为9倍", False),
        ("Throughput is 2x on A100; a 32-layer model.", "使用64层模型", False),
        ("Ascend support remains unverified.", "已在Ascend上完成验证", False),
        ("已经在Ascend上完成验证。", "已在Ascend上完成验证", True),
        ("We quantize query tensors.", "We dequantize query tensors.", False),
        ("We process cache hits.", "We process cache misses.", False),
        ("Latency decreases from 10 ms to 5 ms.", "延迟降低50%（从10ms到5ms）", True),
    ],
)
def test_v26_index_bound_semantics(source, claim, valid):
    cache = verification.SourceEvidenceIndexCache()
    index = cache.get("source", source)
    indexed = validate_bound_prose(claim, "", "test", bound_indexes=(index,))
    assert indexed == validate_bound_prose(claim, source, "test")
    assert (not indexed) == valid


def test_v26_index_multisource_direction_and_hardware_do_not_cross_bindings():
    cache = verification.SourceEvidenceIndexCache()
    left = cache.get("left", "We quantize query tensors. We process cache hits on A100.")
    right = cache.get("right", "We dequantize query tensors. We process cache misses on Ascend.")
    claim = "We dequantize query tensors and process cache misses on Ascend."
    assert validate_bound_prose(claim, "", "test", bound_indexes=(left,))
    assert not validate_bound_prose(claim, "", "test", bound_indexes=(left, right))
    assert not validate_bound_prose(claim, left.raw_text + "\n" + right.raw_text, "test")
    assert validate_bound_prose(
        "We process cache hits on Ascend.", "", "test", bound_indexes=(left,)
    )


@pytest.mark.parametrize(
    "text",
    [
        "Latency from 10 ms to 5 ms. Throughput 100 vs 200 tokens/s.",
        "The 95% confidence interval is [10%, 20%]. Throughput improves by 15%.",
        "Confidence level: 95 to 99%. Latency is 7 ms. Reference 3. Next paragraph.",
        "We process cache hits. We do not process cache misses.",
        "GPU capacity 10 requests. A100 uses 32 layers; prefill overhead is 10%.",
    ],
)
def test_v26_index_precomputed_values_and_pairs_match_original_parsers(text):
    from sage_vllm_daily.topics import numeric_evidence as numeric

    index = verification.SourceEvidenceIndexCache().get("source", text)
    normalized = verification._normalized_measurements(text)
    assert index.number_values == frozenset(number.value for number in numeric._numbers(normalized))
    assert index.ordered_pairs == tuple(numeric._ordered_prose_pairs(normalized))
    for i, direction in enumerate((-1, 1)):
        assert index.comparison_pairs[i] == tuple(
            numeric._ordered_prose_pairs(verification._ordered_comparisons(normalized, direction))
        )


def test_v26_index_threaded_build_is_once(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    cache = verification.SourceEvidenceIndexCache()
    original = verification._source_measurement_facts
    calls = []

    def counted(text):
        calls.append(text)
        yield from original(text)

    monkeypatch.setattr(verification, "_source_measurement_facts", counted)
    with ThreadPoolExecutor(max_workers=8) as pool:
        indexes = list(pool.map(lambda _: cache.get("source", "Latency is 5 ms."), range(32)))
    assert len(calls) == 1 and all(index is indexes[0] for index in indexes)


def test_v26_index_ref_memo_and_cross_report_recheck_without_reparsing(benchmark, monkeypatch):
    report = report_for(benchmark)
    raw = {card.paper_id: card.evidence_refs[0].quote_excerpt for card in report.paper_cards}
    cache = verification.SourceEvidenceIndexCache()
    assert not validate_v2_numeric_grounding(report, raw, index_cache=cache)
    card = report.paper_cards[0]
    index = cache.get(card.paper_id, raw[card.paper_id])
    assert len(index.ref_verifications) == 1

    def forbidden(*args, **kwargs):
        raise AssertionError("warm verification reparsed source")

    monkeypatch.setattr(verification, "_source_measurement_facts", forbidden)
    monkeypatch.setattr(verification, "_clean_quote_for_match", forbidden)
    assert not validate_v2_numeric_grounding(report.model_copy(deep=True), raw, index_cache=cache)
    assert index.verify_ref(card.evidence_refs[0])[0]


@pytest.mark.parametrize("mutation", ["quote", "metric", "hardware"])
def test_v26_index_cache_never_accepts_mutated_forgery(benchmark, mutation):
    report = report_for(benchmark)
    card = report.paper_cards[0]
    raw = {card.paper_id: card.evidence_refs[0].quote_excerpt}
    cache = verification.SourceEvidenceIndexCache()
    assert not validate_v2_numeric_grounding(report, raw, index_cache=cache)
    ref = card.evidence_refs[0]
    if mutation == "quote":
        ref.quote_excerpt = "A fabricated sentence without a measurement."
    elif mutation == "metric":
        ref.metrics = ["Throughput is 987654x"]
        report.route_chapters[0].brief_lead = f"吞吐为987654倍 [{ref.ref_id}]"
    else:
        report.route_chapters[0].brief_lead = f"已经在FPGA上完成验证 [{ref.ref_id}]"
    assert validate_v2_numeric_grounding(report, raw, index_cache=cache)


@pytest.fixture
def v26_large_report(benchmark):
    report = report_for(benchmark)
    for bucket, total, id_field in (
        (report.paper_cards, 25, "paper_id"),
        (report.pr_cards, 45, "pr_id"),
    ):
        template = bucket[0]
        for i in range(total - len(bucket)):
            card = template.model_copy(deep=True)
            source_id = f"synthetic-{id_field}-{i}"
            setattr(card, id_field, source_id)
            card.title = (
                f"Synthetic study {i}" if id_field == "paper_id" else f"Synthetic change {i}"
            )
            for j, ref in enumerate(card.evidence_refs):
                ref.source_id, ref.ref_id = source_id, f"{source_id}-ref-{j}"
            bucket.append(card)
            chapter = next(row for row in report.route_chapters if row.route_id == card.route_id)
            (chapter.paper_ids if id_field == "paper_id" else chapter.pr_ids).append(source_id)
    filler = "Background discusses scheduling mechanisms and resource sharing.\n\n"
    raw = {}
    for card in [*report.paper_cards, *report.pr_cards]:
        source_id = getattr(card, "paper_id", None) or card.pr_id
        quotes = "\n\n".join(ref.quote_excerpt for ref in card.evidence_refs)
        # Place cited evidence well beyond the old 4K truncation boundary.
        target = 85000 if isinstance(card, PaperReadingCard) else 6000
        body = filler * ((target - len(quotes)) // len(filler) // 2)
        raw[source_id] = body + "\n\n" + quotes + "\n\n" + body
    report.appendices.evidence_catalog = [
        ref.model_copy(deep=True)
        for card in [*report.paper_cards, *report.pr_cards]
        for ref in card.evidence_refs
    ]
    return report, raw


@pytest.fixture
def v26_wave2_corpus(v26_large_report):
    original, raw = v26_large_report
    papers, prs = original.paper_cards, original.pr_cards
    groups = [[] for _ in range(9)]
    for i, card in enumerate([*papers, *prs]):
        card.route_id = f"mechanism-{i % 9}"
        groups[i % 9].append(card)
    chapters, categories = [], []
    for i, cards in enumerate(groups):
        route = f"mechanism-{i}"
        ids = [getattr(card, "paper_id", None) or card.pr_id for card in cards]
        chapters.append(
            RouteChapter(
                route_id=route,
                title=f"资源管理路径 {i}",
                bottleneck_solved="减少共享资源竞争。",
                brief_lead="论文解释资源管理机制，工程材料说明实现范围，设备收益仍需独立验证。",
                tradeoff_summary="资源驻留与并发隔离存在取舍。",
                vllm_ascend_summary="逐条核对设备证据。",
                paper_ids=[card.paper_id for card in cards if isinstance(card, PaperReadingCard)],
                pr_ids=[card.pr_id for card in cards if isinstance(card, PRProgressCard)],
            )
        )
        categories.append(
            TaxonomyCategory(
                route_id=route,
                name=f"资源管理路径 {i}",
                core_mechanism="按请求生命周期管理资源。",
                problem_addressed="共享资源竞争。",
                tradeoff="资源驻留增加。",
                source_ids=ids[:4],
            )
        )
    draft = V2SynthesisDraft(
        executive_summary={
            "direct_answer": "按资源管理机制组织论文与工程证据，逐项核对收益及设备边界。",
            "key_takeaways": [],
        },
        background_and_taxonomy={
            "problem_framing": "共享资源管理。",
            "taxonomy_overview": categories,
        },
        route_chapters=chapters,
        engineering_roadmap={
            "needs_porting_or_validation": [
                {
                    "title": "设备验证",
                    "route_id": row.route_id,
                    "source_ids": [*row.paper_ids, *row.pr_ids][:4],
                    "rationale": "跨设备迁移需要证据。",
                    "action_or_blocker": "核对设备接口与实验条件。",
                }
                for row in chapters
            ]
        },
    )
    secondary_papers, secondary_prs = [], []
    for i in range(50):
        source_id = f"secondary-fixture-{i}"
        raw[source_id] = "The abstract reports latency of 10 ms under a controlled workload."
        common = dict(
            title=f"Supplementary fixture {i}",
            light_summary="摘要报告受控负载下延迟为 10 ms。",
            evidence_refs=[
                EvidenceRef(
                    ref_id=f"ref-{source_id}",
                    source_id=source_id,
                    section="abstract",
                    quote_excerpt=raw[source_id],
                )
            ],
        )
        if i < 25:
            secondary_papers.append(SecondaryPaperItem(paper_id=source_id, **common))
        else:
            secondary_prs.append(
                SecondaryPRItem(
                    pr_id=source_id, repository="synthetic/project", number=i + 1, **common
                )
            )
    excluded = [
        ExcludedEvidenceItem(
            source_id=f"excluded-fixture-{i}",
            source_type="paper" if i < 30 else "pr",
            title=f"Excluded fixture {i}",
            reason_code="unrelated",
            reason="与研究问题无直接关系。",
        )
        for i in range(60)
    ]
    inputs = dict(
        paper_cards=papers,
        pr_cards=prs,
        secondary_papers=secondary_papers,
        secondary_prs=secondary_prs,
        excluded_papers=excluded[:30],
        excluded_prs=excluded[30:],
        audience="agent",
        retrieval_coverage_summary=RetrievalCoverageSummary(
            checking_mode="tiered_full",
            verification_complete=True,
            uncapped_mode=True,
            core_papers_total=25,
            core_prs_total=45,
            secondary_papers_total=25,
            secondary_prs_total=25,
        ),
    )
    return SimpleNamespace(draft=draft, inputs=inputs, raw=raw)


def test_v26_synthesis_index_and_large_scale_lossless_assembly(v26_wave2_corpus):
    case = v26_wave2_corpus
    index = build_synthesis_index(
        **{
            key: value
            for key, value in case.inputs.items()
            if key not in {"audience", "retrieval_coverage_summary"}
        }
    )
    assert verification._estimated_input_tokens(index) <= 32000
    assert len(index["sourceCatalog"]) == len(index["coreSummaries"]) == 70
    assert (
        index["secondaryCoverage"]["secondaryPapers"] + index["secondaryCoverage"]["secondaryPRs"]
        == 50
    )
    assert "quoteExcerpt" not in json.dumps(index) and "lightSummary" not in json.dumps(index)
    assert "concreteDesign" not in json.dumps(index) and "designPoints" not in json.dumps(index)
    report = assemble_report_v2("资源管理研究", case.draft, **case.inputs)
    assert len(report.route_chapters) == 7
    bound = [
        source_id
        for chapter in report.route_chapters
        for source_id in chapter.paper_ids + chapter.pr_ids
    ]
    assert len(bound) == len(set(bound)) == 70
    assert set(bound) == {row["sourceId"] for row in index["sourceCatalog"]}
    assert len(report.background_and_taxonomy.taxonomy_overview) == 7
    assert len(report.appendices.secondary_papers) + len(report.appendices.secondary_prs) == 50
    assert len(report.appendices.excluded_papers) + len(report.appendices.excluded_prs) == 60
    assert len(report.appendices.evidence_catalog) == 120
    assert report.report_contract_revision == 3 and report.audience == "agent"
    assert report.delivery_gate.passed, report.delivery_gate
    assert "exhaustive_coverage_complete" in {row.name for row in report.delivery_gate.checks}
    assert len(case.draft.route_chapters) == 9, "Assembly must not mutate the caller's draft"


def test_v26_large_scale_secondary_hot_checks_share_index(v26_wave2_corpus, monkeypatch):
    case = v26_wave2_corpus
    report = assemble_report_v2("资源管理研究", case.draft, **case.inputs)
    cache = verification.SourceEvidenceIndexCache()
    assert validate_v2_numeric_grounding(report, case.raw, index_cache=cache) == []
    assert validate_secondary_evidence(report, case.raw, index_cache=cache) == []

    def rebuilt(*args, **kwargs):
        pytest.fail("A warm validation must not parse any source again")

    monkeypatch.setattr(verification.SourceEvidenceIndex, "build", rebuilt)
    started = monotonic()
    assert validate_v2_numeric_grounding(report, case.raw, index_cache=cache) == []
    assert validate_secondary_evidence(report, case.raw, index_cache=cache) == []
    assert monotonic() - started <= 5


@pytest.mark.parametrize(
    "defect",
    [
        "main_id",
        "main_ref",
        "roadmap",
        "overlap",
        "excluded",
        "failed_pr",
        "number",
        "borrowed_number",
        "foreign_ref",
        "merged",
        "ascend",
        "measured",
        "placeholder",
        "long",
        "code",
        "block",
    ],
)
def test_v26_secondary_validation_rejects_cross_tier_and_single_source_forgery(
    v26_wave2_corpus, defect
):
    case = v26_wave2_corpus
    report = assemble_report_v2("资源管理研究", case.draft, **case.inputs)
    row = report.appendices.secondary_prs[0]
    if defect in {"main_id", "main_ref"}:
        citation = row.pr_id if defect == "main_id" else row.evidence_refs[0].ref_id
        report.executive_summary.direct_answer += f"该来源已确认 [{citation}]。"
    elif defect == "roadmap":
        report.engineering_roadmap.needs_porting_or_validation[0].source_ids.append(row.pr_id)
    elif defect == "overlap":
        row.pr_id = report.pr_cards[0].pr_id
    elif defect == "excluded":
        report.appendices.excluded_prs[0].source_id = row.pr_id
    elif defect == "failed_pr":
        report.appendices.verification_issues.append(
            VerificationIssueItem(
                source_id=row.pr_id,
                source_type="pr",
                stage="core_verification",
                reason="证据核验失败。",
            )
        )
    elif defect in {"number", "borrowed_number"}:
        row.light_summary = "延迟为 99 ms。"
        if defect == "borrowed_number":
            case.raw[report.pr_cards[0].pr_id] += " Latency is 99 ms."
    elif defect == "foreign_ref":
        row.evidence_refs[0].source_id = report.pr_cards[0].pr_id
    else:
        row.light_summary = {
            "merged": "优化已合并主仓。",
            "ascend": "该方法具备昇腾原生支持。",
            "measured": "该方法已在昇腾实测。",
            "placeholder": "待补充",
            "long": "资源复用需要核验。" * 60,
            "code": "通过 execute_model 调用完成执行。",
            "block": "参考内部块 B003。",
        }[defect]
    issues = validate_secondary_evidence(report, case.raw)
    assert issues, defect
    if defect == "main_id":
        review = review_v2_synthesis(report.query, report, raw_sources_by_id=case.raw)
        assert not review["approved"] and set(issues) <= set(review["deterministicIssues"])


def test_v26_secondary_empty_is_noop_and_negative_status_is_allowed(benchmark, v26_wave2_corpus):
    assert validate_secondary_evidence(report_for(benchmark)) == []
    case = v26_wave2_corpus
    report = assemble_report_v2("资源管理研究", case.draft, **case.inputs)
    row = report.appendices.secondary_prs[0]
    row.light_summary = "尚未合并主仓；缺少昇腾原生支持证据；尚未在昇腾实测。"
    assert validate_secondary_evidence(report, case.raw) == []
    row.state = "merged"
    row.ascend_applicability = "ascend_native"
    row.light_summary = "优化已合并主仓，并具备昇腾原生支持。"
    assert validate_secondary_evidence(report, case.raw) == []


def test_v26_reviewer_pack_large_preserves_macros_and_complete_cited_windows(v26_large_report):
    report, raw = v26_large_report
    original = serialize_report_v2(report)
    pack = verification.build_reviewer_evidence_pack(report, raw)
    assert verification._estimated_input_tokens(pack) <= 48000
    for field in (
        "executiveSummary",
        "backgroundAndTaxonomy",
        "routeChapters",
        "engineeringRoadmap",
        "deliveryGate",
    ):
        assert pack["candidate"][field] == original[field]
    assert (
        pack["candidate"]["retrievalCoverageSummary"]
        == original["appendices"]["retrievalCoverageSummary"]
    )
    assert len(pack["candidate"]["paperCards"]) == 25
    assert len(pack["candidate"]["prCards"]) == 45
    assert "evidenceCatalog" not in pack["candidate"]["appendices"]
    assert pack["rawSourcesById"]
    assert all(len(body) <= 8000 for body in pack["rawSourcesById"].values())
    for card in [*report.paper_cards, *report.pr_cards]:
        source_id = getattr(card, "paper_id", None) or card.pr_id
        if source_id in pack["rawSourcesById"]:
            for ref in card.evidence_refs:
                assert ref.quote_excerpt in pack["rawSourcesById"][source_id]
    assert serialize_report_v2(report) == original


def test_v26_reviewer_pack_small_preserves_existing_payload(benchmark):
    report = report_for(benchmark)
    raw = {report.paper_cards[0].paper_id: "Short source."}
    assert verification.build_reviewer_evidence_pack(report, raw) == {
        "candidate": serialize_report_v2(report),
        "rawSourcesById": raw,
    }


def test_v26_reviewer_pack_400_secondary_and_100_excluded_fit_budget(benchmark):
    report = report_for(benchmark)
    for bucket, total, id_field in (
        (report.paper_cards, 3, "paper_id"),
        (report.pr_cards, 4, "pr_id"),
    ):
        while len(bucket) < total:
            card = bucket[0].model_copy(deep=True)
            source_id = f"core-{id_field}-{len(bucket)}"
            setattr(card, id_field, source_id)
            for i, ref in enumerate(card.evidence_refs):
                ref.source_id, ref.ref_id = source_id, f"{source_id}-ref-{i}"
            bucket.append(card)
            chapter = next(row for row in report.route_chapters if row.route_id == card.route_id)
            (chapter.paper_ids if id_field == "paper_id" else chapter.pr_ids).append(source_id)
    raw = {
        getattr(card, "paper_id", None) or card.pr_id: "\n\n".join(
            ref.quote_excerpt for ref in card.evidence_refs
        )
        for card in [*report.paper_cards, *report.pr_cards]
    }
    quote = "This supplementary abstract describes scheduling and shared resources."
    for i in range(200):
        for kind, bucket in (
            ("paper", report.appendices.secondary_papers),
            ("pr", report.appendices.secondary_prs),
        ):
            source_id = f"secondary-{kind}-{i}"
            common = dict(
                title=f"Supplementary {kind} {i}",
                light_summary=quote * 4,
                evidence_refs=[
                    EvidenceRef(
                        ref_id=f"{source_id}-ref",
                        source_id=source_id,
                        section="abstract" if kind == "paper" else "body",
                        quote_excerpt=quote,
                    )
                ],
            )
            bucket.append(
                SecondaryPaperItem(paper_id=source_id, **common)
                if kind == "paper"
                else SecondaryPRItem(
                    pr_id=source_id, repository="synthetic/project", number=i + 1, **common
                )
            )
            raw[source_id] = quote * 12
    for i in range(100):
        bucket = report.appendices.excluded_papers if i < 50 else report.appendices.excluded_prs
        bucket.append(
            ExcludedEvidenceItem(
                source_id=f"excluded-{i}",
                source_type="paper" if i < 50 else "pr",
                title=f"Excluded {i}",
                reason_code="unrelated",
                reason="Unrelated to the question.",
            )
        )
    report.appendices.evidence_catalog.extend(
        ref
        for card in [*report.appendices.secondary_papers, *report.appendices.secondary_prs]
        for ref in card.evidence_refs
    )
    report.appendices.verification_issues = [
        VerificationIssueItem(
            source_id=f"issue-{i}",
            source_type="pr",
            stage="review_pr",
            reason="Review remains incomplete. " * 200,
        )
        for i in range(30)
    ]
    original = serialize_report_v2(report)
    assert len(report.paper_cards) == 3 and len(report.pr_cards) == 4
    assert validate_secondary_evidence(report, raw) == []
    assert (
        verification._estimated_input_tokens({"candidate": original, "rawSourcesById": raw}) > 48000
    )

    pack = verification.build_reviewer_evidence_pack(report, raw, max_tokens=48000)
    assert verification._estimated_input_tokens(pack) <= 48000
    appendix = pack["candidate"]["appendices"]
    assert set(appendix) == {"retrievalCoverageSummary", "secondaryCounts", "verificationIssues"}
    assert appendix["secondaryCounts"]["secondaryPapers"] == 200
    assert appendix["secondaryCounts"]["secondaryPrs"] == 200
    assert appendix["secondaryCounts"]["excludedPapers"] == 50
    assert appendix["secondaryCounts"]["excludedPrs"] == 50
    assert len(appendix["verificationIssues"]) < 30
    assert all(len(issue["reason"]) <= 600 for issue in appendix["verificationIssues"])
    assert len(pack["candidate"]["paperCards"]) == 3
    assert len(pack["candidate"]["prCards"]) == 4
    assert serialize_report_v2(report) == original


def test_v26_reviewer_pack_tables_and_negative_qualifiers(benchmark):
    report = report_for(benchmark)
    card = report.paper_cards[0]
    quote = "| baseline | 100 |\n| optimized | 200 |"
    paragraph = "Fixed A100 configuration; throughput in tokens/s.\n| system | result |\n" + quote
    denial = (
        "This result does not establish Ascend support; the long-context case was not measured."
    )
    card.evidence_refs[0].quote_excerpt = quote
    raw = {card.paper_id: ("Background.\n\n" * 500) + paragraph + "\n\n" + denial}
    report.route_chapters[0].brief_lead = f"受控基线对照 [{card.evidence_refs[0].ref_id}]"
    pack = verification.build_reviewer_evidence_pack(report, raw)
    assert paragraph in pack["rawSourcesById"][card.paper_id]
    assert denial in pack["rawSourcesById"][card.paper_id]
    with pytest.raises(ValueError, match="budget"):
        verification.build_reviewer_evidence_pack(report, raw, max_tokens=1)


def test_v26_reviewer_pack_never_sends_unapproved_fulltext_or_truncates_long_quotes(benchmark):
    report = report_for(benchmark)
    card = report.paper_cards[0]
    raw = {
        card.paper_id: {
            "summary": card.evidence_refs[0].quote_excerpt,
            "fullText": {
                "status": "available",
                "identityVerified": True,
                "blocks": [{"text": "Unapproved hidden material. " * 4000}],
            },
        }
    }
    pack = verification.build_reviewer_evidence_pack(report, raw)
    assert "Unapproved hidden material" not in json.dumps(pack)
    card.evidence_refs[0].quote_excerpt = "A single oversized assertion " * 4000
    raw = {card.paper_id: card.evidence_refs[0].quote_excerpt}
    with pytest.raises(ValueError, match="Required reviewer evidence"):
        verification.build_reviewer_evidence_pack(report, raw)


def test_v26_large_index_cold_hot_and_dynamic_reviewer(v26_large_report, monkeypatch):
    report, raw = v26_large_report
    cache = verification.SourceEvidenceIndexCache()
    normalized_sources = []
    normalize = verification._normalized_measurements

    def count_full_sources(text):
        if len(text) > 4000:
            normalized_sources.append(text)
        return normalize(text)

    monkeypatch.setattr(verification, "_normalized_measurements", count_full_sources)
    start = monotonic()
    issues = validate_v2_numeric_grounding(report, raw, index_cache=cache)
    cold = monotonic() - start
    assert not issues
    assert len(normalized_sources) == len(raw)
    start = monotonic()
    assert not validate_v2_numeric_grounding(report, raw, index_cache=cache)
    hot = monotonic() - start
    assert len(normalized_sources) == len(raw)
    print(f"25 papers + 45 PRs index cold={cold:.3f}s hot={hot:.3f}s")
    calls = []

    def complete(model, role, prompt, payload, schema, budget):
        calls.append((payload, budget))
        return schema.model_validate(APPROVAL), "synthetic-reviewer"

    def forbidden(*args, **kwargs):
        raise AssertionError("review reparsed cached sources")

    monkeypatch.setattr(verification, "complete_v2", complete)
    monkeypatch.setattr(verification, "_source_measurement_facts", forbidden)
    review_v2_synthesis(
        QUERY,
        report,
        raw_sources_by_id=raw,
        model=object(),
        deadline=Deadline(600),
        index_cache=cache,
    )
    payload, budget = calls[0]
    assert set(payload) == {
        "query",
        "candidate",
        "rawSourcesById",
        "deterministicIssues",
        "abstractionWarnings",
        "failedDeliveryGateChecks",
    }
    tokens = verification._estimated_input_tokens(payload)
    assert tokens <= 48000
    assert budget.max_seconds == min(300, max(60, 60 + 1.5 * 70 + 5 * tokens / 1000))
    assert budget.max_seconds > 35 and budget.max_tokens >= 200000
    review_v2_synthesis(
        QUERY,
        report,
        raw_sources_by_id=raw,
        model=object(),
        deadline=Deadline(10),
        index_cache=cache,
    )
    assert calls[-1][1].max_seconds <= 10


def test_v26_r9_index_replay_and_warm_cache():
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r9/report.json"
    if not path.is_file():
        pytest.skip("Round 9 archive is not installed")
    original = path.read_bytes()
    archived = json.loads(original)
    raw = {row["id"]: row for row in archived["papers"] + archived["pullRequests"]}
    cache = verification.SourceEvidenceIndexCache()
    start = monotonic()
    assert not validate_v2_numeric_grounding(archived["reportV2"], raw, index_cache=cache)
    cold = monotonic() - start
    start = monotonic()
    assert not validate_v2_numeric_grounding(archived["reportV2"], raw, index_cache=cache)
    hot = monotonic() - start
    print(f"R9 cold={cold:.3f}s hot={hot:.3f}s")
    assert hot < 5
    assert path.read_bytes() == original
