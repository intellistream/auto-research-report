"""V2 report contracts and backend compatibility, without upstream services."""

import ast
import inspect
import json
import runpy
import sqlite3
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import pytest
from pydantic import ValidationError

from sage_vllm_daily.review import rules
from sage_vllm_daily.review.profile import ReportProfile
from sage_vllm_daily.topics import numeric_evidence
from sage_vllm_daily.topics.report_schema import (
    MAX_ENGINEERING_APPLICABILITY_CHARS,
    REPORT_CONTRACT_REVISION,
    REPORT_SCHEMA_VERSION,
    BackgroundAndTaxonomy,
    BottleneckCard,
    CheckingMode,
    CheckStatus,
    DecisionMatrixRow,
    DeliveryGate,
    DesignPoint,
    EngineeringRoadmap,
    EvidenceRef,
    ExcludedEvidenceItem,
    ExcludedSourceType,
    ExecutiveSummary,
    MergedCompanionItem,
    MergedSourceType,
    PaperCheckScope,
    PaperEffectsAndLimits,
    PaperMethod,
    PaperReadingCard,
    PRCheckScope,
    PREffectsAndLimits,
    PRProgressCard,
    QueryPlan,
    ReportAppendices,
    ReportAudience,
    ResearchReportV2,
    RetrievalCoverageSummary,
    RouteChapter,
    SecondaryPaperItem,
    SecondaryPRItem,
    SecondaryTriageDecision,
    TaxonomyCategory,
    VerificationIssueItem,
    VerificationIssueSourceType,
    apply_v2_to_legacy_report,
    audit_paper_design_abstraction,
    audit_pr_macro_readability,
    audit_prose_cleanliness,
    evaluate_delivery_gate,
    is_placeholder_pr_text,
    serialize_report_v2,
    validate_card_prose,
)
from sage_vllm_daily.topics.storage import ResearchStore

V2_ENV_KEYS = (
    "RESEARCH_FAST_MODEL",
    "RESEARCH_READER_MODEL",
    "RESEARCH_WRITER_MODEL",
    "RESEARCH_DAILY_CORPUS_DIR",
)


@pytest.fixture
def mixed_report():
    """Synthetic benchmark evidence; this fixture makes no real performance claims."""
    papers = []
    prs = []
    chapters = []
    taxonomy = []
    matrix = []
    roadmap = []
    for index, (route, paper_title, mechanism) in enumerate(
        (
            ("chunking", "Sarathi-Serve", "按 token 预算分块 prefill，与 decode 混合调度"),
            ("disaggregation", "DistServe", "分离 prefill 与 decode worker 并传输 KV 状态"),
        ),
        start=1,
    ):
        paper_id = f"paper-{index}"
        pr_id = f"pr-vllm-{63543 + index}"
        papers.append(
            PaperReadingCard(
                paper_id=paper_id,
                arxiv_id=f"2401.0000{index}",
                title=paper_title,
                venue_or_year="2024 (fixture)",
                citation_count=10,
                read_depth="fulltext",
                route_id=route,
                vllm_relation="比较 vLLM 的 mixed prefill/decode 执行路径。",
                ascend_relevance="调度机制可迁移，Ascend NPU 的算子与通信开销需单独验证。",
                problem={
                    "scenario": "长 prefill 与逐 token decode 共享批次。",
                    "existing_gap": "长请求使 decode 等待时间增大。",
                    "impact": "混合负载下尾延迟上升。",
                },
                method={"key_idea": mechanism, "concrete_design": "明确 token 预算和队列归属。"},
                effects_and_limits={
                    "performance_summary": "合成测试中 decode 等待下降；不代表生产收益。",
                    "experimental_conditions": "固定模型、输入长度及请求到达率的测试夹具。",
                    "limitations": "未做 Ascend 跨设备复现。",
                },
                evidence_refs=[
                    EvidenceRef(
                        ref_id=f"ref-{index}",
                        section="Evaluation",
                        quote_excerpt="Fixture evidence: the long prefill workload delays decode scheduling.",
                        metrics=["fixture-only latency"],
                        source_id=paper_id,
                        block_id="B003",
                        source_url=f"https://example.test/paper/{index}",
                    )
                ],
                url=f"https://example.test/paper/{index}",
                authors=["Fixture author"],
            )
        )
        prs.append(
            PRProgressCard(
                pr_id=pr_id,
                repository="vllm-project/vllm" if index == 1 else "vllm-project/vllm-ascend",
                number=63543 + index,
                title=f"Fixture: {mechanism}",
                url=f"https://example.test/pull/{index}",
                state="closed" if index == 1 else "open",
                merged_at="2026-11-23T00:00:00Z" if index == 1 else None,
                problem="混合批次的 prefill 占用使 decode 请求排队。",
                optimization=mechanism,
                effects_and_limits=PREffectsAndLimits(
                    result_summary="作者描述队列等待改善，尚无独立性能复现。",
                    experimental_conditions="固定输入长度的 vLLM 测试夹具。",
                    limitations="暂不能外推至不同 NPU 或到达率。",
                ),
                vllm_status="merged_core" if index == 1 else "open_pr",
                ascend_applicability="portable_framework" if index == 1 else "ascend_pr_available",
                ascend_evidence="Ascend 调度接口可用，但仍需核对运行条件。",
                hardware_dependency="NPU 算子与 KV 传输带宽。",
                route_id=route,
            )
        )
        source_ids = [paper_id, pr_id]
        chapters.append(
            dict(
                routeId=route,
                title=mechanism,
                bottleneckSolved="降低混合批次中 decode 的等待时间。",
                comparativeNarrative=f"{paper_title} 的机制与对应 vLLM PR 的实现约束应分别核对。",
                tradeoffSummary="等待下降可能增加调度或 KV 传输开销。",
                paperIds=[paper_id],
                prIds=[pr_id],
                vllmAscendSummary="先核对 Ascend 算子支持，再用固定负载比较。",
            )
        )
        taxonomy.append(
            dict(
                routeId=route,
                name=mechanism,
                coreMechanism=mechanism,
                problemAddressed="prefill/decode 资源竞争",
                tradeoff="调度与通信成本",
                sourceIds=source_ids,
            )
        )
        matrix.append(
            dict(
                routeName=route,
                methodName=mechanism,
                sourceType="paper_and_pr",
                vllmStatus=prs[-1].vllm_status,
                ascendApplicability=prs[-1].ascend_applicability,
                keyGain="减小 decode 等待",
                limitation="依赖负载与设备配置",
                routeId=route,
                sourceIds=source_ids,
            )
        )
        roadmap.append(
            dict(
                title=f"验证 {route} 的 Ascend 路径",
                routeId=route,
                sourceIds=source_ids,
                rationale="调度收益与设备效率需共同衡量。",
                actionOrBlocker="固定模型和请求序列，比较 decode 等待及批次开销。",
            )
        )
    report = ResearchReportV2(
        query="mixed prefill/decode 如何降低等待和批次开销，vLLM 与 Ascend 怎么落地？",
        queryPlan=QueryPlan(
            academic_classic_queries=["Sarathi-Serve", "DistServe", "POD-Attention", "NanoFlow"],
            academic_recent_queries=["mixed prefill decode scheduling"],
            vllm_historical_queries=["vllm chunked prefill"],
            vllm_recent_queries=["vllm decode scheduler"],
            ascend_queries=["vllm-ascend mixed batch"],
            focus_dimensions=[
                "decode_wait_reduction",
                "mixed_batch_overhead",
                "ascend_applicability",
            ],
            original_query="mixed prefill/decode + vLLM + Ascend",
            requires_ascend_analysis=True,
            target_hardware=["Ascend NPU"],
        ),
        executiveSummary={
            "directAnswer": "先验证分块调度能否减少 decode 等待，再评估分离执行的通信代价。",
            "keyTakeaways": ["框架机制可迁移不代表 Ascend 已取得相同性能。"],
            "decisionMatrix": matrix,
        },
        backgroundAndTaxonomy={
            "problemFraming": "同时控制 decode 等待与 mixed batch 开销。",
            "bottleneckAnalysis": "prefill 与 decode 争用算力、带宽与调度时间。",
            "taxonomyOverview": taxonomy,
        },
        routeChapters=chapters,
        paperCards=papers,
        prCards=prs,
        engineeringRoadmap={"needsPortingOrValidation": roadmap, "openGaps": roadmap[:1]},
        appendices={
            "unreadPaperIndex": [
                {
                    "paperId": "paper-unread",
                    "title": "POD-Attention",
                    "venueOrYear": "fixture",
                    "period": "background",
                    "oneLineNote": "待阅读全文后再比较融合执行。",
                }
            ],
            "evidenceCatalog": [papers[0].evidence_refs[0]],
            "retrievalCoverageSummary": {
                "academicClassicFetched": 3,
                "vllmHistoricalFetched": 1,
                "vllmRecentFetched": 1,
                "ascendFetched": 1,
                "fulltextReadCount": 2,
            },
        },
    )
    report.delivery_gate = evaluate_delivery_gate(report)
    return report


def test_query_plan_channels_aliases_deduplication_and_defaults():
    plan = QueryPlan(
        academicClassicQueries=[" Sarathi-Serve ", "sarathi-serve", "DistServe"],
        vllm_historical_queries=["vllm chunked prefill", "vllm  chunked prefill"],
        ascendQueries=["vllm-ascend mixed batch"],
        focus_dimensions=["decode_wait_reduction"],
        requiresAscendAnalysis=True,
    )
    assert plan.academic_classic_queries == ["Sarathi-Serve", "DistServe"]
    assert plan.vllm_historical_queries == ["vllm chunked prefill"]
    assert plan.original_query == "" and plan.sub_questions == []
    assert plan.academic_recent_queries == [] and plan.target_hardware == []
    assert plan.model_dump()["ascend_queries"] == ["vllm-ascend mixed batch"]
    assert plan.model_dump(by_alias=True)["academicClassicQueries"] == [
        "Sarathi-Serve",
        "DistServe",
    ]
    assert QueryPlan.model_validate_json(plan.model_dump_json(by_alias=True)) == plan
    assert QueryPlan.model_validate(plan.model_dump()) == plan


@pytest.mark.parametrize(
    "status",
    [
        "merged_core",
        "merged_recent",
        "open_pr",
        "rfc_or_draft",
        "paper_prototype",
        "not_verified_in_vllm",
    ],
)
def test_all_vllm_statuses_roundtrip_through_models_and_delivery_gate(mixed_report, status):
    row_payload = mixed_report.executive_summary.decision_matrix[0].model_dump()
    if status in {"paper_prototype", "not_verified_in_vllm"}:
        row_payload.update(source_type="paper", source_ids=[mixed_report.paper_cards[0].paper_id])
    row = DecisionMatrixRow.model_validate(row_payload | {"vllm_status": status})
    card = PRProgressCard.model_validate(
        mixed_report.pr_cards[0].model_dump() | {"vllm_status": status}
    )
    assert row.vllm_status == card.vllm_status == status
    assert card.to_legacy_pr_progress()["vllmStatus"] == status
    mixed_report.executive_summary.decision_matrix[0] = row
    mixed_report.pr_cards[0] = card
    encoded = serialize_report_v2(mixed_report)
    assert encoded["executiveSummary"]["decisionMatrix"][0]["vllmStatus"] == status
    assert encoded["prCards"][0]["vllmStatus"] == status
    restored = ResearchReportV2.model_validate_json(json.dumps(encoded))
    assert restored == mixed_report
    assert evaluate_delivery_gate(restored).passed
    assert evaluate_delivery_gate(encoded) == evaluate_delivery_gate(restored)
    assert evaluate_delivery_gate(restored.model_dump()).passed


@pytest.mark.parametrize("status", ["unknown", "paper", "merged", "", "PAPER_PROTOTYPE"])
@pytest.mark.parametrize("target", ["matrix", "pr"])
def test_unknown_vllm_statuses_are_rejected(mixed_report, status, target):
    encoded = serialize_report_v2(mixed_report)
    if target == "matrix":
        payload = encoded["executiveSummary"]["decisionMatrix"][0]
        model = DecisionMatrixRow
    else:
        payload = encoded["prCards"][0]
        model = PRProgressCard
    payload["vllmStatus"] = status
    with pytest.raises(ValidationError, match="vllmStatus"):
        model.model_validate(payload)
    with pytest.raises(ValidationError, match="vllmStatus"):
        ResearchReportV2.model_validate(encoded)
    with pytest.raises(ValidationError, match="vllmStatus"):
        evaluate_delivery_gate(encoded)


def _numeric_unsupported(source, claim):
    return numeric_evidence.unsupported_fields(
        {"effects_and_limits": claim}, {"summary": source}, ("effects_and_limits",)
    )


def _benchmark_table(heading, cell):
    return f"| Workload | {heading} |\n|---|---|\n| measured | {cell} |"


@pytest.mark.parametrize(
    "hardware",
    [
        "8 x Ascend 910B",
        "8×Ascend 910B",
        "8x Ascend910B",
        "8xA100",
        "2×H100",
        "32×A100",
        "8×H200",
        "4×B200",
        "8×MI300X",
        "8×NPU",
        "8×GPU",
        "4×昇腾",
        "8×昇腾910B",
        "8×昇腾910C",
        "8×A800",
        "TP4 × PP1 × DP2",
        "8 X GPU",
        "2x CPU",
        "4×TPU",
        "8×NVIDIA",
        "8×AMD",
        "4×RTX",
        "2×Atlas",
        "8×H800",
        "8×H20",
        "4×B100",
        "4×B300",
        "4×GB200",
        "4×GB300",
        "8×V100",
        "8×L40",
        "8×L40S",
        "8×910B",
        "8x 910B2",
        "8x 910B3",
        "8x 910B4",
        "8×310P",
        "8x 310P3",
        "4×卡",
        "8×卡",
        "2×节点",
        "2×机",
        "4×TP4",
        "2×PP1",
        "2×DP2",
        "4×EP8",
        "4×nodes",
        "4×ranks",
    ],
)
def test_hardware_and_topology_counts_are_not_speedup_evidence(hardware):
    source = f"Hardware: {hardware}."
    assert rules.extract_numbers(source) == []
    assert all(n.unit != "x" for n in numeric_evidence._numbers(source))
    assert all(f.number.unit != "x" for f in numeric_evidence._source_facts(source))
    assert _numeric_unsupported(source, f"实验硬件为{hardware}。") == []
    for fabricated in ("8× 加速", "8x speedup", "8倍加速"):
        assert _numeric_unsupported(source, fabricated) == ["effects_and_limits"]
        number = next(n for n in rules.extract_numbers(fabricated) if n.unit == "x")
        assert not rules._number_supported(number, fabricated, [source], ReportProfile())


@pytest.mark.parametrize(
    "literal",
    [
        "1.65×",
        "3.7×",
        "2x speedup",
        "2x faster",
        "18.40x",
        "1.28×",
        "8倍 Ascend",
        "2.5x speedup on Ascend 910B",
        "2x 加速",
        "在 Ascend 910B 上实现 2x 加速",
        "2倍昇腾加速",
    ],
)
def test_hardware_filter_preserves_real_multipliers_and_literal_offsets(literal):
    number = rules.extract_numbers(literal)[0]
    assert number.unit == "x"
    assert literal[number.start : number.end].strip() == number.raw
    assert any(n.unit == "x" for n in numeric_evidence._numbers(literal))
    source = "Throughput " + literal
    assert _numeric_unsupported(source, source) == []


@pytest.mark.parametrize(
    "separator",
    [
        ", while ",
        " while ",
        " whereas ",
        ", ",
        "，",
        "; ",
        "；",
        "。",
        "!",
        "?",
        "！",
        "？",
        "同时",
        "而",
    ],
)
@pytest.mark.parametrize(
    "metric,label", [("acceptance", "接受率"), ("accuracy", "准确率"), ("cache hit", "缓存命中率")]
)
def test_numeric_directions_and_labels_stay_with_their_local_clause(separator, metric, label):
    source = (
        f"The {metric} rate changed from **19.19%** to **18.75%**"
        + separator
        + "output token throughput increased by **2.05%**."
    )
    assert _numeric_unsupported(source, f"{label}从 19.19% 降至 18.75%；吞吐提升 2.05%。") == []
    assert _numeric_unsupported(source, f"{label}从 19.19% 升至 18.75%。") == ["effects_and_limits"]
    assert _numeric_unsupported(source, f"{label}提升 2.05%。") == ["effects_and_limits"]
    assert _numeric_unsupported(source, "吞吐降低 2.05%。") == ["effects_and_limits"]
    assert _numeric_unsupported(source, "吞吐为 19.19%。") == ["effects_and_limits"]


@pytest.mark.parametrize(
    "transition,claim,inverted,direction",
    [
        ("changed from **19.19%** to **18.75%**", "从19.19%降至18.75%", "从19.19%升至18.75%", -1),
        ("changed from 18.75% to 19.19%", "从18.75%升至19.19%", "从18.75%降至19.19%", 1),
        ("19.19% → 18.75%", "从19.19%降至18.75%", "从19.19%升至18.75%", -1),
        ("从 19.19% 降至 18.75%", "从19.19%降至18.75%", "从19.19%升至18.75%", -1),
    ],
)
def test_explicit_percentage_transitions_infer_direction_without_sibling_verbs(
    transition, claim, inverted, direction
):
    source = "Acceptance rate " + transition
    facts = [f for f in numeric_evidence._source_facts(source) if f.metric == "acceptance"]
    assert len(facts) == 2 and all(f.direction == direction for f in facts)
    assert _numeric_unsupported(source, "接受率" + claim) == []
    assert _numeric_unsupported(source, "接受率" + inverted) == ["effects_and_limits"]


def test_local_direction_keeps_thousands_separators_and_signed_improvements():
    source = "Acceptance rate decreased by 0.44%, while throughput increased to 1,850 tok/s."
    assert _numeric_unsupported(source, "接受率降低0.44%；吞吐为1,850 tok/s。") == []
    source = "Accuracy improved by +2.05%, while latency changed by +3.0%."
    assert _numeric_unsupported(source, "准确率提升2.05%；时延增加3.0%。") == []
    assert _numeric_unsupported(source, "时延降低3.0%。") == ["effects_and_limits"]
    source = "Accuracy changed by +2.05%, while latency improvement is +3.0%."
    assert _numeric_unsupported(source, "准确率提升2.05%；时延降低3.0%。") == []
    assert _numeric_unsupported(source, "时延增加3.0%。") == ["effects_and_limits"]


@pytest.mark.parametrize(
    "heading,cell,expected",
    [
        ("TPOT (ms)", "**19.6 (−13.3%)**", [("19.6", "ms", "tpot"), ("-13.3", "%", "tpot")]),
        ("TPOT (ms)", "21.2 (-6.2%)", [("21.2", "ms", "tpot"), ("-6.2", "%", "tpot")]),
        ("ITL (ms)", "`67.8 (−10.8%)`[^1]", [("67.8", "ms", "tpot"), ("-10.8", "%", "tpot")]),
        (
            "Output throughput (tok/s)",
            "1506 (+15.0%)",
            [("1506", "tok/s", "throughput"), ("15.0", "%", "throughput")],
        ),
        (
            "p90 interactivity (tok/s/user)",
            "17.28 (**+ 44.7 %**)†",
            [("17.28", "tok/s", "throughput"), ("44.7", "%", "throughput")],
        ),
        (
            "tok/s/GPU",
            "8,339 (+4.47%)",
            [("8339", "tok/s", "throughput"), ("4.47", "%", "throughput")],
        ),
        (
            "tok/s/GPU",
            "10,279 (−1.01%)",
            [("10279", "tok/s", "throughput"), ("-1.01", "%", "throughput")],
        ),
        (
            "Output tok/s, off / on",
            "781.89 / 1,079.63 (+38.1%)",
            [
                ("781.89", "tok/s", "throughput"),
                ("1079.63", "tok/s", "throughput"),
                ("38.1", "%", "throughput"),
            ],
        ),
        (
            "Output tok/s, before / after",
            "105.66 / 97.40 (−7.8%)",
            [
                ("105.66", "tok/s", "throughput"),
                ("97.40", "tok/s", "throughput"),
                ("-7.8", "%", "throughput"),
            ],
        ),
        ("Accuracy (%)", "91.5% (+0.8pp)", [("91.5", "%", None), ("0.8", "pp", None)]),
    ],
)
def test_review_table_cells_keep_primary_values_and_signed_deltas(heading, cell, expected):
    rows = list(rules._table_cells(_benchmark_table(heading, cell), ReportProfile()))
    assert [(n.value, n.unit, metric) for row in rows for _, n, metric in row] == [
        (Decimal(value), unit, metric) for value, unit, metric in expected
    ]


@pytest.mark.parametrize(
    "heading,cell,unit,metric,claim",
    [
        ("TPOT (ms)", "19.6", "ms", "tpot", "TPOT为19.6 ms。"),
        ("ITL (ms)", "67.8", "ms", "tpot", "ITL为67.8 ms。"),
        ("inter-token latency (ms)", "67.8", "ms", "tpot", "inter token latency为67.8 ms。"),
        ("Output throughput (tok/s)", "1506", "tok/s", "throughput", "输出吞吐为1506 tok/s。"),
        ("Total throughput (tok/s)", "25626", "tok/s", "throughput", "总吞吐为25626 tok/s。"),
        ("TTFT/ms", "60502.7", "ms", "ttft", "TTFT为60502.7 ms。"),
        ("TPOT/ms", "35", "ms", "tpot", "TPOT为35 ms/token。"),
        ("E2EL/ms", "130505.9", "ms", "latency", "端到端时延为130505.9 ms。"),
        ("E2E (ms)", "130505.9", "ms", "latency", "E2E为130505.9 ms。"),
        ("end-to-end (ms)", "130505.9", "ms", "latency", "时延为130505.9 ms。"),
        ("output  tokens/s", "639.315", "tok/s", "throughput", "输出吞吐为639.315 tokens/s。"),
        ("Request Throughput (req/s)", "0.3197", "req/s", "throughput", "请求吞吐为0.3197 req/s。"),
        ("tok/s/GPU", "8,339", "tok/s", "throughput", "吞吐为8339 tok/s/GPU。"),
        ("tokens/s/GPU", "8,339", "tok/s", "throughput", "吞吐为8339 tokens/s/GPU。"),
        (
            "p90 interactivity (tok/s/user)",
            "17.28",
            "tok/s",
            "throughput",
            "p90 interactivity为17.28 tok/s/user。",
        ),
        ("Mean ITL (ms), off / on", "12.97 / 6.51", "ms", "tpot", "ITL从12.97降至6.51 ms。"),
        ("Mean TTFT (s), off / on", "6.42 / 4.23", "s", "ttft", "TTFT从6.42降至4.23秒。"),
        ("Peak GPU KV %", "59.15 / 56.23", "%", "memory", "GPU KV占用为59.15%和56.23%。"),
        (
            "Min host available GiB",
            "622.9 / 396.0",
            "gib",
            "memory",
            "可用内存为622.9和396.0 GiB。",
        ),
        ("Accuracy (%)", "85.67", "%", "accuracy", "准确率为85.67%。"),
    ],
)
def test_numeric_columns_inherit_only_their_header_unit(heading, cell, unit, metric, claim):
    source = _benchmark_table(heading, cell)
    assert numeric_evidence._units(heading) == {unit}
    facts = list(numeric_evidence._excerpt_table_facts(source))
    assert facts and all(f.metric == metric for f in facts)
    expected_unit = unit + "/token" if metric == "tpot" and unit in rules._SCALES else unit
    assert all(f.number.unit == expected_unit for f in facts)
    assert _numeric_unsupported(source, claim) == []
    assert _numeric_unsupported(source, "TTFT为999999 ms。") == ["effects_and_limits"]


@pytest.mark.parametrize(
    "cell,claim",
    [
        ("1506 tokens/s", "输出吞吐为1506 tokens/s。"),
        ("TTFT 120ms, TPOT 19.6ms", "TTFT为120 ms；TPOT为19.6 ms。"),
        ("TTFT 120ms; TPOT 19.6ms", "TTFT为120 ms；TPOT为19.6 ms。"),
        ("TTFT 120ms / TPOT 19.6ms", "TTFT为120 ms；TPOT为19.6 ms。"),
        ("120ms TTFT / 19.6ms TPOT", "TTFT为120 ms；TPOT为19.6 ms。"),
        ("**120ms TTFT**, `19.6ms TPOT`", "TTFT为120 ms；TPOT为19.6 ms。"),
    ],
)
def test_inline_table_clauses_keep_individual_metric_labels(cell, claim):
    source = _benchmark_table("Result", cell)
    assert list(numeric_evidence._inline_cell_facts(cell))
    assert _numeric_unsupported(source, claim) == []
    for false_claim in ("TTFT为19.6 ms。", "TPOT为120 ms。", "吞吐为1507 tokens/s。"):
        assert _numeric_unsupported(source, false_claim) == ["effects_and_limits"]


@pytest.mark.parametrize(
    "caption",
    [
        "Each cell is `TTFT (ms) / TPOT (ms) / output throughput (tok/s)`.",
        "format: TTFT (ms) / TPOT (ms) / output throughput (tok/s)",
        "格式：TTFT (ms) / TPOT (ms) / output throughput (tok/s)",
    ],
)
def test_caption_tuple_values_have_positional_metrics(caption):
    source = caption + "\n" + _benchmark_table("8K→3", "2012.306 / 34.890 / 2.546")
    facts = list(numeric_evidence._excerpt_table_facts(source))
    assert [(f.number.value, f.number.unit, f.metric) for f in facts] == [
        (Decimal("2012.306"), "ms", "ttft"),
        (Decimal("34.890"), "ms/token", "tpot"),
        (Decimal("2.546"), "tok/s", "throughput"),
    ]
    assert (
        _numeric_unsupported(source, "TTFT为2012.306 ms；TPOT为34.890 ms；吞吐为2.546 tok/s。")
        == []
    )
    for claim in ("TTFT为34.890 ms。", "TPOT为2012.306 ms。", "吞吐为34.890 tok/s。"):
        assert _numeric_unsupported(source, claim) == ["effects_and_limits"]


@pytest.mark.parametrize("word", ["improvement", "改善", "speedup"])
def test_caption_improvement_tuple_preserves_latency_direction(word):
    source = (
        f"Each cell is `TTFT {word} / TPOT {word} / output-throughput {word}`; "
        "lower TTFT/TPOT and higher throughput are better.\n"
        + _benchmark_table("131K→1K", "+44.98% / -22.98% / +18.79%")
    )
    facts = list(numeric_evidence._excerpt_table_facts(source))
    assert [(f.metric, f.direction) for f in facts] == [
        ("ttft", -1),
        ("tpot", 1),
        ("throughput", 1),
    ]
    for claim in (
        "TTFT改善44.98%。",
        "TTFT降低44.98%。",
        "TPOT增加22.98%。",
        "TPOT恶化22.98%。",
        "吞吐提升18.79%。",
    ):
        assert _numeric_unsupported(source, claim) == []
    for claim in (
        "TTFT恶化44.98%。",
        "TTFT增加44.98%。",
        "TPOT改善22.98%。",
        "吞吐降低18.79%。",
        "TTFT降低44.99%。",
    ):
        assert _numeric_unsupported(source, claim) == ["effects_and_limits"]


@pytest.mark.parametrize(
    "caption,cell",
    [
        ("Measurements for three workloads.", "2012.306 / 34.890 / 2.546"),
        ("TTFT (ms) / TPOT (ms) / throughput (tok/s)", "2012.306 / 34.890 / 2.546"),
        ("Each cell is `TTFT (ms) / TPOT (ms) / throughput (tok/s)`", "2012.306 / 34.890"),
        (
            "Each cell is `TTFT (ms) / TPOT (ms) / throughput (tok/s)`",
            "2012.306 / 34.890 / 2.546 / 99",
        ),
        ("Each cell is `TTFT (ms) / TPOT (ms) / throughput (tok/s)`", "2012.306 / failed / 2.546"),
        (
            "Each cell is `TTFT (ms) / TPOT (ms) / throughput (tok/s)`",
            "2012.306 / 34.890 GB / 2.546",
        ),
        (
            "Each cell is `TTFT (ms) / TPOT (ms) / throughput (tok/s)`\nUnrelated table:",
            "2012.306 / 34.890 / 2.546",
        ),
    ],
)
def test_caption_tuple_requires_explicit_format_and_exact_arity(caption, cell):
    assert _numeric_unsupported(
        caption + "\n" + _benchmark_table("8K→3", cell), "TTFT为2012.306 ms。"
    ) == ["effects_and_limits"]


@pytest.mark.parametrize("annotation", ["(16 x 7,296)", "(17)", "(before)", "(44.7%)"])
def test_non_delta_annotations_do_not_create_percentage_or_speedup_facts(annotation):
    assert rules._CELL_DELTA.search("7.8 " + annotation) is None
    source = _benchmark_table("Result", "89.1% " + annotation)
    assert _numeric_unsupported(source, "比例为89.1%。") == []
    for claim in ("加速16倍。", "吞吐提升44.7%。", "TTFT降低89.1%。", "吞吐提升17%。"):
        assert _numeric_unsupported(source, claim) == ["effects_and_limits"]


@pytest.mark.parametrize(
    "cell",
    [
        "0 (not measured)",
        "0 (not run)",
        "0 (failed)",
        "0 (unrun)",
        "0 (未运行)",
        "0 (not measured) (+44.7%)",
    ],
)
def test_unrun_cells_cannot_become_zero_latency_or_a_delta(cell):
    source = _benchmark_table("TTFT (s)", cell)
    assert _numeric_unsupported(source, "TTFT为0秒。") == ["effects_and_limits"]
    assert _numeric_unsupported(source, "TTFT增加44.7%。") == ["effects_and_limits"]


def test_signed_annotations_do_not_change_ordered_pairs_or_importtime_runs():
    source = "| Metric | Before | After |\n|---|---|---|\n| TPOT (ms) | 22.6 | 19.6 (−13.3%) |"
    pairs = rules._pairs(source, ReportProfile())
    assert [(p.before.value, p.after.value, p.before.unit, p.metric) for p in pairs] == [
        (Decimal("22.6"), Decimal("19.6"), "ms", "tpot")
    ]
    runs = "| importtime CPU ms | main | this PR |\n|---|---|---|\n| config | 4987 / 4705 / 4395 | 4364 / 4071 / 3864 |"
    assert len([n for row in rules._table_cells(runs, ReportProfile()) for _, n, _ in row]) == 6
    assert rules._pairs(runs, ReportProfile()) == []
    assert rules._pairs("100 | 80", ReportProfile()) == []


def test_caption_units_and_comparison_metrics_do_not_label_configuration_counts():
    source = (
        "**p90 interactivity (tok/s/user)**\n"
        "| concurrency | window / interval | baseline | with both options |\n"
        "|---|---|---|---|\n| 44 | 64 / 33 | 11.94 | 17.28 (+44.7%) |"
    )
    assert (
        _numeric_unsupported(
            source, "p90 interactivity从11.94升至17.28 tok/s/user；p90 interactivity提升44.7%。"
        )
        == []
    )
    values = [
        (n.value, n.unit, metric)
        for row in rules._table_cells(source, ReportProfile())
        for _, n, metric in row
    ]
    assert values == [
        (Decimal("11.94"), "tok/s", "throughput"),
        (Decimal("17.28"), "tok/s", "throughput"),
        (Decimal("44.7"), "%", "throughput"),
    ]
    for value in ("44", "64", "33"):
        assert _numeric_unsupported(source, f"吞吐为{value} tok/s。") == ["effects_and_limits"]
    later = source + "\n\n" + _benchmark_table("with both options", "123.45")
    assert _numeric_unsupported(later, "吞吐为123.45 tok/s。") == ["effects_and_limits"]


def test_percentage_points_are_distinct_from_relative_percentages():
    source = _benchmark_table("server prefix-cache hit", "91.5% (+0.8pp)")
    for claim in (
        "前缀缓存命中率为91.5%。",
        "前缀缓存命中率增加0.8个百分点。",
        "prefix-cache hit +0.8pp",
    ):
        assert _numeric_unsupported(source, claim) == []
    for claim in (
        "前缀缓存命中率增加0.8%。",
        "前缀缓存命中率降低0.8个百分点。",
        "吞吐提升0.8pp。",
        "前缀缓存命中率增加0.9个百分点。",
    ):
        assert _numeric_unsupported(source, claim) == ["effects_and_limits"]


# Frozen excerpts from outputs/v2-benchmark-verify-r3/report.json. Keep these
# offline: later edits to a live PR must not change what this regression checks.
_R4_PR_REPLAY = {
    "20289": (
        "| Configuration | TPOT (ms) | ITL (ms) | Output throughput (tok/s) | Total throughput (tok/s) |\n"
        "|---|---|---|---|---|\n"
        "| Synchronous per-layer D2H (before) | 22.6 | 76.0 | 1310 | 22291 |\n"
        "| Delayed batch D2H | 21.2 (−6.2%) | 71.7 (−5.7%) | 1388 (+6.0%) | 23612 (+5.9%) |\n"
        "| + prolog_v3/mlapo re-enabled (total, this PR) | **19.6 (−13.3%)** | **67.8 (−10.8%)** | **1506 (+15.0%)** | **25626 (+15.0%)** |",
        [
            "TPOT从22.6降至19.6 ms；ITL从76.0降至67.8 ms；输出吞吐从1310升至1506 tok/s。",
            "TPOT降低13.3%；ITL降低10.8%；输出吞吐提升15.0%。",
            "TPOT为21.2 ms；ITL为71.7 ms；吞吐为1388 tok/s。",
        ],
        [
            "TPOT增加13.3%。",
            "ITL增加10.8%。",
            "输出吞吐降低15.0%。",
            "TPOT为19.7 ms。",
            "TTFT为19.6 ms。",
            "吞吐提升13.3%。",
        ],
    ),
    "20311": (
        "Each result cell is `mean TTFT (ms) / mean TPOT (ms) / output throughput (token/s)`.\n"
        "| Strategy | 8K→3 | 131K→1K |\n|---|---:|---:|\n"
        "| No PP / no SP | 2012.306 / 34.890 / 2.546 | 24424.973 / 11.933 / 54.135 |\n"
        "| PP + SP | 2020.963 / 40.841 / 2.501 | 13438.085 / 14.675 / 64.308 |\n"
        "Each cell is `TTFT improvement / TPOT improvement / output-throughput improvement`; lower TTFT/TPOT and higher throughput are positive, while a negative percentage indicates a regression.\n"
        "| Strategy | 8K→3 | 131K→1K |\n|---|---:|---:|\n"
        "| No PP / no SP | Baseline | Baseline |\n"
        "| SP only | +25.48% / +10.60% / +28.79% | +13.53% / +7.72% / +15.66% |\n"
        "| PP + SP | -0.43% / -17.06% / -1.77% | +44.98% / -22.98% / +18.79% |",
        [
            "TTFT为2012.306 ms；TPOT为34.890 ms；吞吐为2.546 tok/s。",
            "TTFT从24424.973降至13438.085 ms；TPOT从11.933升至14.675 ms；吞吐为64.308 tok/s。",
            "TTFT改善44.98%；TPOT增加22.98%；吞吐提升18.79%。",
            "TTFT改善25.48%；TPOT改善10.60%；吞吐提升28.79%。",
        ],
        [
            "TTFT恶化44.98%。",
            "TPOT降低22.98%。",
            "吞吐降低18.79%。",
            "TTFT为34.890 ms。",
            "TPOT为2.546 ms。",
            "TTFT改善44.99%。",
        ],
    ),
    "22045": (
        "Scenario | data_num | concurrency | TTFT/ms | TTFT Gain | TPOT/ms | TPOT Gain | E2EL/ms | E2EL Gain | output  tokens/s | Output Gain | Request Throughput (req/s) | Request Throughput Gain\n"
        "-- | -- | -- | -- | -- | -- | -- | -- | -- | -- | -- | -- | --|\n"
        "Baseline | 100 | 50 | 66431.5 | -- | 36 | -- | 138331 | -- | 591.991 | -- | 0.296 | --|\n"
        "SSM | 100 | 50 | 60502.7 | 0.91× | 35 | 0.97× | 130505.9 | 0.94× | 639.315 | 1.08× | 0.3197 | 1.08×|\n"
        "Accuracy test results:\n| Run Number | Accuracy (%) |\n| :---: | :---: |\n|Baseline | 84.91% |\n| replaySSM | 85.67% |",
        [
            "TTFT从66431.5降至60502.7 ms；TPOT从36降至35 ms；端到端时延从138331降至130505.9 ms。",
            "输出吞吐从591.991升至639.315 tokens/s；请求吞吐从0.296升至0.3197 req/s。",
            "准确率从84.91%升至85.67%。",
        ],
        [
            "TTFT为50 ms。",
            "TPOT为100 ms。",
            "TTFT为35 ms。",
            "吞吐为639.316 tokens/s。",
            "吞吐提升85.67%。",
            "TTFT降低8%。",
        ],
    ),
    "54625": (
        "| cache_aware_admission_window | p90 interactivity | tok/s/GPU | server prefix-cache hit |\n"
        "|---|---|---|---|\n| 0 | 12.56 | 7,983 | 90.7% |\n| 16 | 12.80 (+1.96%) | 8,339 (+4.47%) | 91.5% (+0.8pp) |\n"
        "### Across concurrency, deployed configuration\n"
        "| concurrency | window / interval | baseline p90 interactivity | with both options |\n"
        "|---|---|---|---|\n| 44 | 64 / 33 | 11.94 | 17.28 (+44.7%) |\n| 48 | 64 / 33 | 11.32 | 16.33 (+44.3%) |",
        [
            "p90 interactivity提升1.96%；吞吐从7983升至8339 tok/s/GPU；吞吐提升4.47%。",
            "前缀缓存命中率为91.5%；前缀缓存命中率增加0.8个百分点。",
            "两项同时启用时p90 interactivity提升44.7%和44.3%。",
        ],
        [
            "p90 interactivity降低44.7%。",
            "吞吐提升4.48%。",
            "吞吐为8338 tok/s。",
            "前缀缓存命中率增加0.8%。",
            "TTFT改善1.96%。",
        ],
    ),
    "54627": (
        "Interactivity is per-user output speed at the 90th percentile; higher is better.\n"
        "**p90 interactivity (tok/s/user)**\n"
        "| concurrency | baseline | with both options |\n|---|---|---|\n| 44 | 11.94 | 17.28 (+44.7%) |\n| 48 | 11.32 | 16.33 (+44.3%) |",
        [
            "p90 interactivity从11.94升至17.28 tok/s/user。",
            "p90 interactivity从11.32升至16.33 tok/s/user；p90 interactivity提升44.3%。",
            "p90 interactivity提升44.7%。",
        ],
        [
            "p90 interactivity降低44.7%。",
            "p90 interactivity为17.29 tok/s/user。",
            "吞吐为48 tok/s。",
            "TTFT降低44.3%。",
        ],
    ),
    "59209": (
        "| Workload | Starts/mode | Output tok/s, off / on | Mean client ITL (ms), off / on |\n"
        "|---|---:|---:|---:|\n"
        "| Single engine, one request at a time, 32k input / 512 output | 1 | 105.66 / 97.40 (−7.8%) | 4.06 / 4.54 |\n"
        "| 3P1D, fixed 128-request replay at 16 open roots | 3 | 781.89 / 1,079.63 (+38.1%) | 12.97 / 6.51 |\n"
        "Single-engine capacity sweep. Paired values are off / on.\n"
        "| Clients | Peak GPU KV % | Min host available GiB | Mean ITL (ms) | Mean TTFT (s) |\n"
        "|---:|---:|---:|---:|---:|\n| 32 | 59.15 / 56.23 | 622.9 / 396.0 | 10.42 / 12.65 | 3.98 / 4.99 |",
        [
            "吞吐从781.89升至1079.63 tok/s；吞吐提升38.1%；ITL从12.97降至6.51 ms。",
            "吞吐从105.66降至97.40 tok/s；吞吐降低7.8%。",
            "GPU KV占用为59.15%和56.23%；可用内存为622.9和396.0 GiB；TTFT为3.98和4.99秒。",
        ],
        [
            "吞吐降低38.1%。",
            "吞吐提升7.8%。",
            "吞吐为1079.64 tok/s。",
            "TTFT为12.97 ms。",
            "ITL为3.98 ms。",
            "可用内存为396.0 GB。",
        ],
    ),
}


@pytest.mark.parametrize(
    "pr_id,claim,supported",
    [
        (pr_id, claim, supported)
        for pr_id, (_, good, bad) in _R4_PR_REPLAY.items()
        for supported, claims in ((True, good), (False, bad))
        for claim in claims
    ],
)
def test_round4_real_pr_benchmark_replay(pr_id, claim, supported):
    assert _numeric_unsupported(_R4_PR_REPLAY[pr_id][0], claim) == (
        [] if supported else ["effects_and_limits"]
    )


@pytest.mark.parametrize(
    "invalid",
    [
        {},
        {"academicClassicQueries": [" "]},
        {"vllmRecentQueries": [42]},
        {"ascendQueries": "query"},
        {"ascendQueries": ["x" * 513]},
        {"ascendQueries": [f"query-{index}" for index in range(21)]},
        {"ascendQueries": ["query"], "requiresAscendAnalysis": "true"},
        {"ascendQueries": ["query"], "invented": True},
    ],
)
def test_query_plan_rejects_invalid_decomposition(invalid):
    with pytest.raises(ValidationError):
        QueryPlan.model_validate(invalid)


def test_query_plan_total_budget_and_independent_defaults():
    groups = (
        "academic_classic_queries",
        "academic_recent_queries",
        "vllm_historical_queries",
        "vllm_recent_queries",
        "ascend_queries",
    )
    with pytest.raises(ValidationError, match="at most 80"):
        QueryPlan(**{group: [f"query-{index}" for index in range(20)] for group in groups})
    first = QueryPlan(ascend_queries=["a"])
    second = QueryPlan(ascend_queries=["b"])
    first.sub_questions.append("why")
    assert second.sub_questions == []


def test_accepted_venue_queries_alias_deduplication_and_budget():
    plan = QueryPlan(acceptedVenueQueries=[" OSDI 2024 ", "osdi  2024", "ASPLOS 2025"])
    assert plan.accepted_venue_queries == ["OSDI 2024", "ASPLOS 2025"]
    assert plan.model_dump(by_alias=True)["acceptedVenueQueries"] == plan.accepted_venue_queries
    assert QueryPlan.model_validate_json(plan.model_dump_json(by_alias=True)) == plan
    assert QueryPlan.model_validate(plan.model_dump()) == plan
    groups = ("academic_classic_queries", "academic_recent_queries", "vllm_historical_queries")
    queries = {group: [f"query-{index}" for index in range(20)] for group in groups}
    queries["accepted_venue_queries"] = [f"venue-{index}" for index in range(20)]
    assert len(QueryPlan(**queries).accepted_venue_queries) == 20  # Exactly 80 queries.
    with pytest.raises(ValidationError, match="at most 80"):
        QueryPlan(**queries, ascend_queries=["one more"])
    with pytest.raises(ValidationError):
        QueryPlan(accepted_venue_queries=[f"venue-{index}" for index in range(21)])
    with pytest.raises(ValidationError):
        QueryPlan(acceptedVenueQueries=[" "])
    first, second = QueryPlan(ascend_queries=["a"]), QueryPlan(ascend_queries=["b"])
    first.accepted_venue_queries.append("OSDI")
    assert second.accepted_venue_queries == []


def test_design_points_synthesize_only_missing_concrete_design():
    points = [
        DesignPoint(title="分块", challengeAddressed="长请求阻塞", mechanism="按预算拆分工作"),
        DesignPoint(title="调度", challenge_addressed="短请求等待", mechanism="交错执行长短请求"),
    ]
    expected = (
        "1. 分块（针对长请求阻塞）：按预算拆分工作\n2. 调度（针对短请求等待）：交错执行长短请求"
    )
    for kwargs in ({}, {"concrete_design": " \n "}):
        method = PaperMethod(key_idea="按预算共享资源", design_points=points, **kwargs)
        assert method.concrete_design == expected
        encoded = method.model_dump(by_alias=True)
        assert encoded["designPoints"][0]["challengeAddressed"] == "长请求阻塞"
        assert PaperMethod.model_validate(encoded) == method
    supplied = PaperMethod(key_idea="机制", concrete_design="已有设计", design_points=points)
    assert supplied.concrete_design == "已有设计"
    legacy = PaperMethod(key_idea="机制", concrete_design="已有设计")
    assert legacy.design_points == [] and legacy.concrete_design == "已有设计"
    assert PaperMethod(key_idea="草稿").concrete_design == ""
    legacy.design_points.append(points[0])
    assert PaperMethod(key_idea="另一个草稿").design_points == []


@pytest.mark.parametrize("tier", ["ccf_a", "top_venue", "peer_reviewed", "preprint", "unknown"])
@pytest.mark.parametrize("status", ["accepted", "preprint"])
def test_paper_venue_fields_and_optional_relations_roundtrip(mixed_report, tier, status):
    payload = mixed_report.paper_cards[0].model_dump(by_alias=True)
    for key in ("vllmRelation", "ascendRelevance"):
        payload.pop(key)
    payload.update(venueName="OSDI 2024", venueTier=tier, publicationStatus=status)
    payload["effectsAndLimits"]["engineeringApplicability"] = (
        "vLLM 调度可复用；Ascend 需验证通信开销。"
    )
    card = PaperReadingCard.model_validate(payload)
    assert (card.venue_name, card.venue_tier, card.publication_status) == (
        "OSDI 2024",
        tier,
        status,
    )
    assert card.vllm_relation == card.ascend_relevance == ""
    assert (
        card.effects_and_limits.engineering_applicability
        == payload["effectsAndLimits"]["engineeringApplicability"]
    )
    assert PaperReadingCard.model_validate_json(card.model_dump_json(by_alias=True)) == card
    assert PaperReadingCard.model_validate(card.model_dump()) == card
    legacy = mixed_report.paper_cards[0]
    assert (legacy.venue_name, legacy.venue_tier, legacy.publication_status) == (
        "",
        "unknown",
        "preprint",
    )
    assert legacy.vllm_relation and legacy.ascend_relevance
    assert legacy.effects_and_limits.engineering_applicability == ""


@pytest.mark.parametrize(
    "field,value", [("venue_tier", "ccf_b"), ("publication_status", "submitted")]
)
def test_paper_venue_literals_reject_unknown_values(mixed_report, field, value):
    with pytest.raises(ValidationError, match=field):
        PaperReadingCard.model_validate(mixed_report.paper_cards[0].model_dump() | {field: value})


@pytest.mark.parametrize(
    "title,expected",
    [
        ("**长 prefill 独占迭代**", "长 prefill 独占迭代"),
        ("  **长 prefill** 独占**迭代**  ", "长 prefill 独占迭代"),
        ("**长 prefill 独占迭代", "长 prefill 独占迭代"),
        ("长 prefill 独占迭代**", "长 prefill 独占迭代"),
        ("***长 prefill 独占迭代", "长 prefill 独占迭代"),
        ("长 prefill 独占迭代***", "长 prefill 独占迭代"),
        ("*长 prefill 独占迭代*", "*长 prefill 独占迭代*"),
        ("2 * 3", "2 * 3"),
        ("**2 * 3**", "2 * 3"),
    ],
)
def test_bottleneck_title_strips_only_markdown_bold(title, expected):
    card = BottleneckCard(index=1, title=title, summary="...")
    assert card.title == expected
    assert BottleneckCard.model_validate(card.model_dump(by_alias=True)).title == expected


def test_v25_visual_models_and_coverage_aliases(mixed_report):
    card = BottleneckCard(index=1, title="排队", summary="长请求阻塞短请求。")
    with pytest.raises(ValidationError):
        BottleneckCard(index=0, title="排队", summary="无效序号")
    category = TaxonomyCategory.model_validate(
        mixed_report.background_and_taxonomy.taxonomy_overview[0].model_dump(by_alias=True)
        | {
            "coreIdeaSummary": "分块交错执行。",
            "vllmAscendStatus": "OSDI 2024 论文；vLLM 已支持，Ascend 待验证。",
        }
    )
    background = BackgroundAndTaxonomy(
        problemFraming="降低等待", bottleneckCards=[card], taxonomyOverview=[category]
    )
    assert background.bottleneck_analysis == ""
    assert background.taxonomy_overview[0].core_idea_summary == "分块交错执行。"
    assert background.taxonomy_overview[0].vllm_ascend_status
    assert BackgroundAndTaxonomy.model_validate(background.model_dump(by_alias=True)) == background
    chapter_payload = mixed_report.route_chapters[0].model_dump(by_alias=True)
    chapter_payload.pop("comparativeNarrative")
    chapter = RouteChapter.model_validate(
        chapter_payload | {"briefLead": "分块可减少等待，需验证调度成本。"}
    )
    assert chapter.comparative_narrative == "" and chapter.brief_lead
    assert RouteChapter.model_validate(chapter.model_dump(by_alias=True)) == chapter
    summary = ExecutiveSummary(directAnswer="优先验证分块调度。", keyTakeaways=[])
    assert summary.decision_matrix == []
    assert ExecutiveSummary.model_validate(summary.model_dump(by_alias=True)) == summary
    coverage = RetrievalCoverageSummary(acceptedVenuePapers=4, ccfAPapersRead=2)
    assert coverage.accepted_venue_papers == 4 and coverage.ccf_a_papers_read == 2
    assert coverage.model_dump(by_alias=True)["ccfAPapersRead"] == 2
    assert RetrievalCoverageSummary.model_validate(coverage.model_dump(by_alias=True)) == coverage
    assert (
        RetrievalCoverageSummary().accepted_venue_papers
        == RetrievalCoverageSummary().ccf_a_papers_read
        == 0
    )
    for field in ("accepted_venue_papers", "ccf_a_papers_read"):
        with pytest.raises(ValidationError):
            RetrievalCoverageSummary(**{field: -1})
    effects = PaperEffectsAndLimits(
        performanceSummary="改善等待", experimentalConditions="固定负载", limitations="待复现"
    )
    assert effects.engineering_applicability == ""


@pytest.mark.parametrize("mechanism_field", ["core_idea_summary", "core_mechanism"])
def test_empty_decision_matrix_uses_substantive_taxonomy(mixed_report, mechanism_field):
    mixed_report.executive_summary.decision_matrix = []
    for category in mixed_report.background_and_taxonomy.taxonomy_overview:
        category.core_idea_summary = category.core_mechanism = "TBD"
        setattr(category, mechanism_field, "按预算交错执行长短请求。")
    assert evaluate_delivery_gate(mixed_report).passed
    assert evaluate_delivery_gate(serialize_report_v2(mixed_report)).passed


@pytest.mark.parametrize("missing", ["name", "problem", "mechanism", "categories", "answer"])
def test_empty_matrix_requires_complete_taxonomy_and_direct_answer(mixed_report, missing):
    mixed_report.executive_summary.decision_matrix = []
    category = mixed_report.background_and_taxonomy.taxonomy_overview[-1]
    if missing == "name":
        category.name = "TBD"
    elif missing == "problem":
        category.problem_addressed = " "
    elif missing == "mechanism":
        category.core_mechanism, category.core_idea_summary = "TBD", "..."
    elif missing == "categories":
        mixed_report.background_and_taxonomy.taxonomy_overview = []
    else:
        mixed_report.executive_summary.direct_answer = "TBD"
    assert "direct_answer_present" in evaluate_delivery_gate(mixed_report).failures


@pytest.mark.parametrize("field", ["route_name", "method_name", "key_gain", "limitation"])
def test_provided_matrix_cannot_hide_incomplete_rows_behind_taxonomy(mixed_report, field):
    setattr(mixed_report.executive_summary.decision_matrix[-1], field, "TBD")
    assert "direct_answer_present" in evaluate_delivery_gate(mixed_report).failures


def test_brief_lead_and_engineering_applicability_satisfy_delivery(mixed_report):
    for chapter in mixed_report.route_chapters:
        chapter.comparative_narrative = "TBD"
        chapter.brief_lead = "用资源预算控制长短请求的交错执行。"
    for card in mixed_report.paper_cards:
        card.ascend_relevance = "TBD"
        card.effects_and_limits.engineering_applicability = (
            "vLLM 调度机制可迁移，Ascend 算子效率需复测。"
        )
    assert evaluate_delivery_gate(mixed_report).passed
    mixed_report.route_chapters[-1].brief_lead = "TBD"
    mixed_report.paper_cards[-1].effects_and_limits.engineering_applicability = "TBD"
    assert {"route_chapters_coverage", "ascend_coverage_when_requested"} <= set(
        evaluate_delivery_gate(mixed_report).failures
    )


def test_legacy_projection_prefers_brief_lead_and_core_idea(mixed_report):
    first, second = mixed_report.route_chapters
    first.brief_lead = "简短导语。"
    first.bottleneck_solved = first.tradeoff_summary = first.vllm_ascend_summary = ""
    category = mixed_report.background_and_taxonomy.taxonomy_overview[0]
    category.core_idea_summary = "按预算交错执行。"
    projected = apply_v2_to_legacy_report({}, mixed_report)
    assert projected["sections"][0]["paragraphs"] == ["简短导语。"]
    assert projected["sections"][1]["paragraphs"] == [
        second.bottleneck_solved,
        second.comparative_narrative,
        second.tradeoff_summary,
        second.vllm_ascend_summary,
    ]
    assert projected["taxonomy"][0]["approach"] == category.core_idea_summary
    assert (
        projected["taxonomy"][1]["approach"]
        == mixed_report.background_and_taxonomy.taxonomy_overview[1].core_mechanism
    )
    first.comparative_narrative = ""
    assert apply_v2_to_legacy_report({}, mixed_report)["sections"][0]["paragraphs"] == [
        "简短导语。"
    ]


@pytest.mark.parametrize(
    "detail",
    [
        "Algorithm 1",
        "算法 2",
        "3.2K 行 Python",
        "2万行代码",
        "120 lines of C++",
        "3.2K lines of CUDA",
        "nanoGPT",
        "xformers",
        "FlashAttention v2",
        "FlashInfer",
        "NCCL",
        "CudaMemcpy",
        "cudaMemcpyAsync",
        "vLLM fork",
    ],
)
@pytest.mark.parametrize("field", ["concrete_design", "title", "challenge_addressed", "mechanism"])
def test_design_abstraction_flags_implementation_details(detail, field):
    point = dict(title="分块", challenge_addressed="等待", mechanism="按预算共享资源")
    concrete = "按资源预算交错执行工作。"
    if field == "concrete_design":
        concrete = detail
    else:
        point[field] = detail
    issues = audit_paper_design_abstraction("按预算共享资源", concrete, [DesignPoint(**point)])
    assert issues and any(field in issue for issue in issues)
    assert all("experimental_conditions or engineering_applicability" in issue for issue in issues)


def test_design_abstraction_lengths_and_clean_designs():
    point = DesignPoint(
        title="分块", challenge_addressed="长请求阻塞", mechanism="按预算交错执行请求"
    )
    assert (
        audit_paper_design_abstraction(" " + "想" * 160 + " ", "按预算共享资源。", [point] * 3)
        == []
    )
    issues = audit_paper_design_abstraction("想" * 161, "按预算共享资源。", [point] * 4)
    assert len(issues) == 2 and "key_idea" in issues[0] and "design_points" in issues[1]
    assert (
        audit_paper_design_abstraction(
            "分离执行阶段。", "分别安排 prefill 和 decode 的资源，减少相互等待。"
        )
        == []
    )
    assert (
        audit_paper_design_abstraction(
            "机制", "nanoGPTish xformers_extra FlashInferPlus myNCCL CudaMemcpyHelper"
        )
        == []
    )


@pytest.mark.parametrize("length", [0, 85, 86])
def test_engineering_applicability_uses_the_shared_85_character_limit(length):
    assert MAX_ENGINEERING_APPLICABILITY_CHARS == 85
    issues = audit_paper_design_abstraction(
        "按预算共享资源",
        "按预算交错执行请求。",
        engineering_applicability="  " + "适" * length + "  ",
    )
    assert issues == (
        ["engineering_applicability: condense to 1–2 sentences (<= 85 chars)"]
        if length > 85
        else []
    )


def test_engineering_applicability_preserves_existing_audit_calls_and_findings():
    point = DesignPoint(title="分块", challenge_addressed="等待", mechanism="按预算共享资源")
    assert audit_paper_design_abstraction("机制", "按预算共享资源") == []
    assert audit_paper_design_abstraction("机制", "按预算共享资源", [point]) == []
    original = audit_paper_design_abstraction("想" * 161, "Algorithm 1", [point] * 4)
    assert len(original) == 3
    assert (
        audit_paper_design_abstraction(
            "想" * 161, "Algorithm 1", [point] * 4, engineering_applicability=""
        )
        == original
    )
    with_limit = audit_paper_design_abstraction(
        "想" * 161, "Algorithm 1", [point] * 4, engineering_applicability="适" * 86
    )
    assert [
        issue for issue in with_limit if not issue.startswith("engineering_applicability:")
    ] == original
    assert len(with_limit) == len(original) + 1


@pytest.mark.parametrize(
    "noise",
    [
        "vllm_ascend/worker/v2/model_runner.py",
        "rocm_flash_attn.py",
        "csrc/cache/kernel.cu",
        "src/scheduler.hpp",
        "tests/test_model.py",
        "python/ops.cc",
        "vllm/worker.h",
        "_make_cached_request_data",
        "execute_model",
        "flash_attn_varlen_func",
        "apply_prefill_as_decode_mask",
        "prepare_padding_mask",
        "sample_tokens",
        "cache_aware_admission_window",
        "prefill_schedule_interval",
        "foo_bar()",
        "BatchExpansionTop1Scorer",
        "NPUModelRunner",
        "KVCacheBlockManager",
        "PrefillDecodeBatchScheduler",
        "ModelRunnerV2",
        "SparseKVOffloadManager",
        "PrefillDecodeScheduler",
        "CacheManager",
        "@github_user",
        "@contributor-1",
        "新增 462 行、删除 127 行",
        "+462/-127",
        "+462, -127",
    ],
)
@pytest.mark.parametrize("field", ["problem", "optimization"])
def test_pr_macro_readability_flags_code_noise(noise, field):
    fields = {"problem": "长请求阻塞短请求。", "optimization": "按预算分块，交错执行请求。"}
    fields[field] += noise
    issues = audit_pr_macro_readability(**fields)
    assert issues and all(issue.startswith(field + ":") for issue in issues)


@pytest.mark.parametrize(
    "prose",
    [
        "连续批处理混合 prefill/decode 中 KV cache 复用。",
        "PagedAttention、ChunkedPrefill 和 FlashAttention 改善 DeepSeek 在 Ascend 910B 与 vLLM 的执行。",
        "DeepSeekV3、DeepSeekR1 和 DeepSeekMoE 使用 PagedAttentionV2 与 Ascend 910B。",
        "FlashAttentionV2 FlashAttentionV3 ChunkedPrefillV1",
        "TensorRTLLM FlashMLA FlashInfer MindIE SGLang MegatronLM",
        "MindStudio OpenAlex DistServe Splitwise NanoFlow Sarathi Mooncake HiSparse LoongServe",
        "版本 v0.1.py 与 v2.0.cpp；联系 a@b.com 或 dev.name@example.org。",
        "Generic kv_cache and end_to_end terminology in vllm_ascend.",
    ],
)
def test_pr_macro_readability_accepts_public_names_and_plain_prose(prose):
    assert audit_pr_macro_readability(prose, prose) == []


@pytest.mark.parametrize(
    "effects",
    [
        "max_model_len=4096、max_num_seqs=8、max_num_batched_tokens=8192、temperature=0、seed=0、max_tokens=128",
        "block_size=16、gpu_memory_utilization=0.9",
        "temperature=0、seed=0、max_tokens=128",
        "temperature=0、seed=0、topk=10",
        "max_model_len、max_num_seqs、max_num_batched_tokens 固定。",
        "block_size、head_dim、max_tokens",
    ],
)
def test_pr_effects_macro_readability_flags_dense_configuration(effects):
    issues = audit_pr_macro_readability(
        "长请求阻塞短请求。", "按预算分块执行。", effects_text=effects
    )
    assert len(issues) == 1 and issues[0].startswith("effects:")
    assert "plain language" in issues[0]


@pytest.mark.parametrize(
    "effects",
    [
        "TP=2 时 +3.3%、TP=4 时 +3.8%",
        "head_dim=128",
        "batch_size 1",
        "num_speculative_tokens=7",
        "c=16，QPS=16，TP=2",
        "kv_cache、vllm_ascend、end_to_end，FP8、BF16、ROCm、CUDA Graph",
        "kv_cache=enabled、vllm_ascend=enabled、end_to_end=true",
        "temperature=0、seed=0",
        "block_size、head_dim",
        "head_dim=128、kv_cache、vllm_ascend、end_to_end",
        "batch_size 1 下固定并发 16，输入 1024 词元，输出 128 词元。",
    ],
)
def test_pr_effects_macro_readability_accepts_benchmark_conditions(effects):
    assert (
        audit_pr_macro_readability("长请求阻塞短请求。", "按预算分块执行。", effects_text=effects)
        == []
    )


def test_pr_effects_macro_readability_preserves_existing_two_argument_diagnostics():
    problem = "vllm_ascend/worker/v2/model_runner.py 中调度阻塞。"
    optimization = "调整 execute_model 和 NPUModelRunner。"
    original = audit_pr_macro_readability(problem, optimization)
    assert original
    assert audit_pr_macro_readability(problem, optimization, effects_text="") == original
    assert (
        audit_pr_macro_readability(problem, optimization, effects_text="TP=2 时 +3.3%") == original
    )
    extended = audit_pr_macro_readability(
        problem, optimization, "block_size=16、max_model_len=4096"
    )
    assert extended[:-1] == original and extended[-1].startswith("effects:")


def test_paper_card_three_sections_provenance_and_strict_types(mixed_report):
    card = mixed_report.paper_cards[0]
    payload = card.model_dump()
    assert set(payload["problem"]) == {"scenario", "existing_gap", "impact"}
    assert set(payload["method"]) == {"key_idea", "concrete_design", "design_points"}
    assert set(payload["effects_and_limits"]) == {
        "performance_summary",
        "experimental_conditions",
        "limitations",
        "engineering_applicability",
    }
    assert card.read_depth == "fulltext"
    assert card.evidence_refs[0].block_id == "B003"
    assert not validate_card_prose(card)
    for field, value in (
        ("read_depth", "skimmed"),
        ("citation_count", -1),
        ("citation_count", "10"),
    ):
        with pytest.raises(ValidationError):
            PaperReadingCard.model_validate(payload | {field: value})
    with pytest.raises(ValidationError):
        PaperReadingCard.model_validate(payload | {"method": "flat legacy method"})
    payload["problem"].pop("impact")
    with pytest.raises(ValidationError):
        PaperReadingCard.model_validate(payload)


def test_pr_card_structure_and_legacy_projection(mixed_report):
    card = mixed_report.pr_cards[1]
    assert card.vllm_status == "open_pr" and card.ascend_applicability == "ascend_pr_available"
    assert not card.is_placeholder
    legacy = card.to_legacy_pr_progress()
    assert set(legacy) == {
        "sourceId",
        "sourceIds",
        "title",
        "url",
        "repository",
        "number",
        "problem",
        "optimization",
        "effects_and_limits",
        "evidenceLevel",
        "status",
        "vllmStatus",
        "ascendApplicability",
        "ascendEvidence",
        "hardwareDependency",
        "routeId",
        "isPlaceholder",
    }
    assert legacy["sourceId"] == card.pr_id and legacy["sourceIds"] == [card.pr_id]
    assert legacy["effects_and_limits"] == card.effects_and_limits_text
    assert "实验条件：" in card.effects_and_limits_text and "局限：" in card.effects_and_limits_text
    assert legacy["status"] == "reviewed"
    for field, value in (("vllm_status", "closed"), ("ascend_applicability", "yes"), ("number", 0)):
        with pytest.raises(ValidationError):
            PRProgressCard.model_validate(card.model_dump() | {field: value})


@pytest.mark.parametrize(
    "text",
    [
        "当前保留PR原始标题与作者说明",
        "原有问题待核查",
        "尚未完成独立核查",
        "作者说明摘录 Document timestamp 2026-11-24",
        "",
        "  ",
        "TBD",
        "...",
        "placeholder",
    ],
)
def test_pr_placeholder_is_auto_marked(mixed_report, text):
    card = PRProgressCard.model_validate(mixed_report.pr_cards[0].model_dump() | {"problem": text})
    assert card.is_placeholder
    assert card.to_legacy_pr_progress()["isPlaceholder"] is True
    assert card.to_legacy_pr_progress()["status"] == "metadata_only"
    assert is_placeholder_pr_text("specific problem", text, "specific result")


def test_empty_structured_effects_and_explicit_placeholder_are_preserved(mixed_report):
    payload = mixed_report.pr_cards[0].model_dump()
    payload["effects_and_limits"]["result_summary"] = ""
    assert PRProgressCard.model_validate(payload).is_placeholder
    assert PRProgressCard.model_validate(
        mixed_report.pr_cards[0].model_dump() | {"is_placeholder": True}
    ).is_placeholder
    assert not is_placeholder_pr_text(
        "等待过长", "设置 token 预算", "未报告性能数据；需固定负载复测。"
    )


def test_full_report_roundtrip_and_gate_components(mixed_report):
    assert mixed_report.delivery_gate.passed
    assert mixed_report.delivery_gate.failures == []
    assert mixed_report.delivery_gate.route_count == 2
    assert mixed_report.delivery_gate.fulltext_paper_count == 2
    assert mixed_report.delivery_gate.shell_pr_ratio == 0
    assert len(mixed_report.delivery_gate.checks) == 7
    encoded = serialize_report_v2(mixed_report)
    assert encoded["schemaVersion"] == REPORT_SCHEMA_VERSION == "research-report-v2"
    assert REPORT_CONTRACT_REVISION == 3
    assert encoded["paperCards"][0]["effectsAndLimits"]["experimentalConditions"]
    assert "effects_and_limits" not in encoded["prCards"][0]
    assert ResearchReportV2.model_validate(json.loads(json.dumps(encoded))) == mixed_report
    assert ResearchReportV2.model_validate(mixed_report.model_dump()) == mixed_report
    components = {
        key: value
        for key, value in encoded.items()
        if key not in {"query", "deliveryGate", "schemaVersion"}
    }
    assert evaluate_delivery_gate(components) == mixed_report.delivery_gate
    assert evaluate_delivery_gate(mixed_report.model_dump()) == mixed_report.delivery_gate
    assert not DeliveryGate().passed
    with pytest.raises(ValidationError):
        ResearchReportV2.model_validate(encoded | {"schemaVersion": "research-report-v1"})
    with pytest.raises(ValidationError):
        RetrievalCoverageSummary(fulltext_read_count=-1)


@pytest.mark.parametrize(
    "failure",
    [
        "direct_answer_present",
        "empty_overviews",
        "route_count",
        "dangling_paper",
        "dangling_pr",
        "missing_narrative",
        "duplicate_route",
        "orphan_card",
        "duplicate_source",
        "bad_card_route",
        "bad_taxonomy_source",
        "bad_roadmap_route",
        "anti_pseudo_taxonomy",
        "shell_pr_ratio_within_limit",
        "fulltext_paper_depth",
        "ascend_coverage_when_requested",
        "empty_ascend_evidence",
    ],
)
def test_delivery_gate_rejects_incomplete_reports(mixed_report, failure):
    report = mixed_report.model_copy(deep=True)
    expected = failure
    if failure == "direct_answer_present":
        report.executive_summary.direct_answer = "TBD"
    elif failure == "empty_overviews":
        report.executive_summary.decision_matrix = []
        report.background_and_taxonomy.taxonomy_overview = []
        expected = "direct_answer_present"
    elif failure == "route_count":
        report.route_chapters.pop()
    elif failure == "dangling_paper":
        report.route_chapters[0].paper_ids = ["not-a-paper"]
    elif failure == "dangling_pr":
        report.route_chapters[0].pr_ids = [report.paper_cards[0].paper_id]
    elif failure == "missing_narrative":
        report.route_chapters[0].comparative_narrative = " "
    elif failure == "duplicate_route":
        report.route_chapters[1].route_id = report.route_chapters[0].route_id
    elif failure == "orphan_card":
        report.route_chapters[0].paper_ids = []
    elif failure == "duplicate_source":
        report.paper_cards.append(report.paper_cards[0])
    elif failure == "bad_card_route":
        report.pr_cards[0].route_id = "missing"
    elif failure == "bad_taxonomy_source":
        report.background_and_taxonomy.taxonomy_overview[0].source_ids = ["missing"]
    elif failure == "bad_roadmap_route":
        report.engineering_roadmap.open_gaps[0].route_id = "missing"
    elif failure == "anti_pseudo_taxonomy":
        for category, card in zip(
            report.background_and_taxonomy.taxonomy_overview, report.pr_cards
        ):
            category.source_ids = [card.pr_id]
    elif failure == "shell_pr_ratio_within_limit":
        # Mutations can bypass model validators; the gate must recompute detection.
        report.pr_cards[0].problem = "原有问题待核查"
        assert not report.pr_cards[0].is_placeholder
    elif failure == "fulltext_paper_depth":
        for card in report.paper_cards:
            card.read_depth = "abstract_only"
        report.appendices.retrieval_coverage_summary.fulltext_read_count = 100
    elif failure == "ascend_coverage_when_requested":
        report.engineering_roadmap = EngineeringRoadmap()
    elif failure == "empty_ascend_evidence":
        report.pr_cards[0].ascend_evidence = ""
        expected = "ascend_coverage_when_requested"
    if failure in {
        "route_count",
        "dangling_paper",
        "dangling_pr",
        "missing_narrative",
        "duplicate_route",
        "orphan_card",
        "duplicate_source",
        "bad_card_route",
        "bad_taxonomy_source",
        "bad_roadmap_route",
    }:
        expected = "route_chapters_coverage"
    gate = evaluate_delivery_gate(report)
    assert not gate.passed and expected in gate.failures
    assert [item.name for item in gate.checks if not item.passed] == gate.failures
    assert mixed_report.delivery_gate.passed  # Input and previously computed gate were not mutated.


@pytest.mark.parametrize(
    "prose",
    [
        "根据 B003 可见改善。",
        "证据 B003–B004 显示等待下降。",
        "B003 GPU 证据仍然泄漏了内部编号。",
        "表格 |---|---| 原样输出。",
        "> This is a raw quote dump.",
        '{"quoteExcerpt": "raw excerpt"}',
        "参考 B003",
        "见 B003–B004",
        "证据 B012 表明",
        "查看 B099",
        "查看 B0001",
        "详见 block B104",
        "block: B100",
        "BLOCKS # B104",
        "块：B120",
        "原文块 B200 结论",
        "原文块B200",
        "段落块 B300",
    ],
)
def test_prose_aliases_tables_and_quote_metadata_fail_delivery(mixed_report, prose):
    assert audit_prose_cleanliness(prose)
    mixed_report.paper_cards[0].method.key_idea = prose
    assert validate_card_prose(mixed_report.paper_cards[0])
    gate = evaluate_delivery_gate(mixed_report)
    assert "prose_cleanliness" in gate.failures


@pytest.mark.parametrize(
    "prose",
    [
        "B100",
        "B200",
        "B300",
        "B200/B300",
        "B100/B200",
        "GB200",
        "NVIDIA B200",
        "在B200/B300上实测",
        "在B100和B200集群部署",
        "H100/B200/B300",
        "在B200/B300上实测吞吐提升",
        "B100/B200与GB200集群",
        "NVIDIA B200 GPU",
        "B300单卡延迟下降",
        "B100加速卡",
        "batch_B003",
    ],
)
def test_hardware_models_and_external_keys_pass_cleanliness(mixed_report, prose):
    assert not audit_prose_cleanliness(prose)
    mixed_report.paper_cards[0].method.key_idea = prose
    assert evaluate_delivery_gate(mixed_report).passed


def test_quote_excerpt_is_allowed_only_in_provenance(mixed_report):
    card = mixed_report.paper_cards[0]
    card.evidence_refs[0].quote_excerpt += " B003 |---|"
    assert not validate_card_prose(card)
    assert evaluate_delivery_gate(mixed_report).passed
    card.effects_and_limits.performance_summary += " " + card.evidence_refs[0].quote_excerpt
    issues = validate_card_prose(card)
    assert any("raw evidence quote" in issue for issue in issues)
    assert "prose_cleanliness" in evaluate_delivery_gate(mixed_report).failures
    assert not audit_prose_cleanliness(
        "B200 GPU uses 3B parameters; batch_B003 is an external key."
    )


def test_cleanliness_checks_all_user_facing_sections(mixed_report):
    mixed_report.engineering_roadmap.open_gaps[0].action_or_blocker = "查看 B003"
    assert "prose_cleanliness" in evaluate_delivery_gate(mixed_report).failures


def test_single_source_exception_and_no_paper_corpus(mixed_report):
    report = mixed_report
    report.paper_cards = []
    report.pr_cards = report.pr_cards[:1]
    report.appendices.unread_paper_index = []
    report.route_chapters = report.route_chapters[:1]
    report.route_chapters[0].paper_ids = []
    source_ids = [report.pr_cards[0].pr_id]
    report.background_and_taxonomy.taxonomy_overview = (
        report.background_and_taxonomy.taxonomy_overview[:1]
    )
    report.background_and_taxonomy.taxonomy_overview[0].source_ids = source_ids
    report.executive_summary.decision_matrix = report.executive_summary.decision_matrix[:1]
    report.executive_summary.decision_matrix[0].source_ids = source_ids
    report.engineering_roadmap.needs_porting_or_validation = (
        report.engineering_roadmap.needs_porting_or_validation[:1]
    )
    report.engineering_roadmap.needs_porting_or_validation[0].source_ids = source_ids
    report.engineering_roadmap.open_gaps[0].source_ids = source_ids
    gate = evaluate_delivery_gate(report)
    assert gate.passed and gate.route_count == 1 and gate.fulltext_paper_count == 0


def test_unread_papers_cannot_bypass_fulltext_gate(mixed_report):
    mixed_report.paper_cards = []
    gate = evaluate_delivery_gate(mixed_report)
    assert "fulltext_paper_depth" in gate.failures


def test_gate_thresholds_and_explicit_options(mixed_report):
    assert evaluate_delivery_gate(mixed_report).shell_pr_ratio == 0.0
    mixed_report.pr_cards[0].is_placeholder = True
    assert evaluate_delivery_gate(mixed_report).shell_pr_ratio == 0.5
    assert (
        "shell_pr_ratio_within_limit"
        in evaluate_delivery_gate(mixed_report, max_shell_pr_ratio=0.49).failures
    )
    assert evaluate_delivery_gate(mixed_report, max_shell_pr_ratio=0.5).passed
    mixed_report.pr_cards[0].is_placeholder = False
    mixed_report.executive_summary.direct_answer = ""
    mixed_report.background_and_taxonomy.taxonomy_overview[0].source_ids = [
        mixed_report.pr_cards[0].pr_id
    ]
    mixed_report.route_chapters[0].pr_ids = ["missing"]
    for card in mixed_report.paper_cards:
        card.read_depth = "abstract_only"
    assert evaluate_delivery_gate(
        mixed_report,
        require_non_empty_direct_answer=False,
        forbid_single_pr_taxonomy=False,
        require_route_integrity=False,
        min_fulltext_papers=0,
    ).passed
    for kwargs in ({"min_routes": -1}, {"max_shell_pr_ratio": 1.1}, {"min_fulltext_papers": -1}):
        with pytest.raises(ValueError):
            evaluate_delivery_gate(mixed_report, **kwargs)


def test_retrieval_pr_counts_are_optional_and_roundtrip():
    summary = RetrievalCoverageSummary()
    assert summary.direct_pr_total is None and summary.dropped_shell_pr_count is None
    summary = RetrievalCoverageSummary(direct_pr_total=6, dropped_shell_pr_count=4)
    encoded = summary.model_dump(by_alias=True)
    assert encoded["directPrTotal"] == 6 and encoded["droppedShellPrCount"] == 4
    assert RetrievalCoverageSummary.model_validate(encoded) == summary


@pytest.mark.parametrize(
    "source", ["kwargs", "snake_case_mapping", "camel_case_mapping", "appendix"]
)
@pytest.mark.parametrize("dropped_shells", [0, 4])
def test_shell_ratio_includes_explicit_dropped_pr_counts(mixed_report, source, dropped_shells):
    counts = {"direct_pr_total": 6, "dropped_shell_pr_count": dropped_shells}
    report = mixed_report
    kwargs = {}
    if source == "kwargs":
        kwargs = counts
    elif source == "snake_case_mapping":
        report = mixed_report.model_dump() | counts
    elif source == "camel_case_mapping":
        report = serialize_report_v2(mixed_report) | {
            "directPrTotal": 6,
            "droppedShellPrCount": dropped_shells,
        }
    else:
        mixed_report.appendices.retrieval_coverage_summary = RetrievalCoverageSummary(**counts)
    gate = evaluate_delivery_gate(report, **kwargs)
    assert gate.shell_pr_ratio == pytest.approx(dropped_shells / 6)
    check = next(item for item in gate.checks if item.name == "shell_pr_ratio_within_limit")
    assert check.passed is (dropped_shells == 0)
    assert gate.passed is (dropped_shells == 0)
    assert f"{dropped_shells}/6 placeholder PR cards" in check.detail
    assert f"surviving=0/2, dropped={dropped_shells}" in check.detail
    assert ("shell_pr_ratio_within_limit" in gate.failures) is (dropped_shells > 0)


@pytest.mark.parametrize("source", ["kwargs", "mapping", "appendix"])
def test_direct_pr_total_infers_missing_dropped_shell_count(mixed_report, source):
    report = mixed_report
    kwargs = {}
    if source == "kwargs":
        kwargs = {"direct_pr_total": 6}
    elif source == "mapping":
        report = serialize_report_v2(mixed_report) | {"directPrTotal": 6}
    else:
        mixed_report.appendices.retrieval_coverage_summary.direct_pr_total = 6
    gate = evaluate_delivery_gate(report, **kwargs)
    assert gate.shell_pr_ratio == pytest.approx(4 / 6)
    assert "shell_pr_ratio_within_limit" in gate.failures


@pytest.mark.parametrize("progress_key", ["prProgress", "pr_progress"])
def test_pr_progress_counts_only_unseen_direct_shells(mixed_report, progress_key):
    base = mixed_report.pr_cards[0].to_legacy_pr_progress()
    base.pop("sourceId")
    dropped = [
        base | {id_key: f"dropped-{index}", "relevance": "direct"} | changes
        for index, (id_key, changes) in enumerate(
            [
                ("sourceId", {"status": "unreviewed"}),
                ("prId", {"isPlaceholder": True}),
                ("pr_id", {"is_placeholder": True}),
                ("id", {"problem": "placeholder"}),
            ]
        )
    ]
    progress = [
        *[
            card.to_legacy_pr_progress()
            | {"relevance": "direct", "status": "unreviewed", "isPlaceholder": True}
            for card in mixed_report.pr_cards
        ],
        *dropped,
        base | {"sourceId": "related-pr", "relevance": "related", "status": "unreviewed"},
    ]
    report = serialize_report_v2(mixed_report) | {progress_key: progress}
    gate = evaluate_delivery_gate(report)
    assert gate.shell_pr_ratio == pytest.approx(4 / 6)
    assert "shell_pr_ratio_within_limit" in gate.failures


@pytest.mark.parametrize("structured_effects", [False, True])
def test_reviewed_unseen_direct_pr_is_not_a_dropped_shell(mixed_report, structured_effects):
    card = mixed_report.pr_cards[0]
    entry = card.to_legacy_pr_progress() | {"sourceId": "reviewed-pr", "relevance": "direct"}
    if structured_effects:
        entry.pop("effects_and_limits")
        entry["effectsAndLimits"] = card.effects_and_limits.model_dump(by_alias=True)
    report = serialize_report_v2(mixed_report) | {"prProgress": [entry]}
    gate = evaluate_delivery_gate(report)
    assert gate.shell_pr_ratio == 0.0 and gate.passed
    check = next(item for item in gate.checks if item.name == "shell_pr_ratio_within_limit")
    assert "0/3 placeholder PR cards" in check.detail


@pytest.mark.parametrize("coverage_key", ["prCoverage", "pr_coverage"])
@pytest.mark.parametrize(
    "coverage",
    [
        {"direct": 6, "summarized": 2, "pending": 4},
        {"direct": 6, "summarized": 2, "pending": 1},
        {"direct": 6, "summarized": 5, "pending": 4},
        {"direct": 6, "summarized": 2},
        {"direct": 6, "pending": 4},
        {"direct": 6},
        {"pending": 4},
    ],
)
def test_pr_coverage_supplies_fallback_shell_counts(mixed_report, coverage_key, coverage):
    report = serialize_report_v2(mixed_report) | {coverage_key: coverage}
    gate = evaluate_delivery_gate(report)
    assert gate.shell_pr_ratio == pytest.approx(4 / 6)
    assert "shell_pr_ratio_within_limit" in gate.failures


def test_pr_count_sources_follow_priority_and_preserve_explicit_zero(mixed_report):
    mixed_report.appendices.retrieval_coverage_summary = RetrievalCoverageSummary(
        direct_pr_total=8, dropped_shell_pr_count=6
    )
    report = serialize_report_v2(mixed_report) | {
        "direct_pr_total": None,
        "directPrTotal": 6,
        "dropped_shell_pr_count": None,
        "droppedShellPrCount": 4,
        "prProgress": [{"sourceId": "dropped-pr", "relevance": "direct", "status": "unreviewed"}],
        "prCoverage": {"direct": 10, "summarized": 2, "pending": 8},
    }
    gate = evaluate_delivery_gate(report, direct_pr_total=6, dropped_shell_pr_count=0)
    assert gate.shell_pr_ratio == 0.0 and gate.passed
    assert evaluate_delivery_gate(report).shell_pr_ratio == pytest.approx(4 / 6)
    report.pop("directPrTotal")
    report.pop("droppedShellPrCount")
    assert evaluate_delivery_gate(report).shell_pr_ratio == pytest.approx(6 / 8)
    report["appendices"]["retrievalCoverageSummary"] = {}
    assert evaluate_delivery_gate(report).shell_pr_ratio == pytest.approx(1 / 3)
    report["prProgress"] = [
        {"sourceId": card.pr_id, "relevance": "direct", "status": "reviewed"}
        for card in mixed_report.pr_cards
    ]
    assert evaluate_delivery_gate(report).shell_pr_ratio == 0.0
    report["prProgress"] = []
    assert evaluate_delivery_gate(report).shell_pr_ratio == pytest.approx(8 / 10)
    report.pop("prProgress")
    assert evaluate_delivery_gate(report).shell_pr_ratio == pytest.approx(8 / 10)


@pytest.mark.parametrize("source", ["kwargs", "mapping", "appendix"])
@pytest.mark.parametrize("field", ["direct_pr_total", "dropped_shell_pr_count"])
@pytest.mark.parametrize("value", [-1, True, False])
def test_pr_counts_reject_negative_and_boolean_values(mixed_report, source, field, value):
    with pytest.raises(ValueError, match=field):
        if source == "kwargs":
            evaluate_delivery_gate(mixed_report, **{field: value})
        elif source == "mapping":
            evaluate_delivery_gate(mixed_report.model_dump() | {field: value})
        else:
            RetrievalCoverageSummary(**{field: value})


def test_shell_ratio_stays_bounded_with_underreported_direct_total(mixed_report):
    for card in mixed_report.pr_cards:
        card.is_placeholder = True
    gate = evaluate_delivery_gate(mixed_report, direct_pr_total=1, dropped_shell_pr_count=4)
    assert gate.shell_pr_ratio == 1.0
    assert "shell_pr_ratio_within_limit" in gate.failures


def test_legacy_embedding_preserves_inventory_and_renderer_contract(mixed_report):
    from sage_vllm_daily.topics.reports import reader_analysis, reader_pr_entries

    base = {
        "version": "legacy-v1",
        "title": mixed_report.query,
        "papers": [
            {"id": card.paper_id, "title": card.title, "publishedAt": "2024-01-01"}
            for card in mixed_report.paper_cards
        ],
        "pullRequests": [
            {
                "id": card.pr_id,
                "title": card.title,
                "repository": card.repository,
                "number": card.number,
                "eventAt": "2026-11-23",
                "event": "updated",
                "state": card.state,
                "summary": card.optimization,
            }
            for card in mixed_report.pr_cards
        ],
        "references": [],
        "review": {"status": "approved"},
        "researchSynthesis": {"status": "approved"},
        "generation": {"capturedAt": "fixture"},
        "abstract": "old",
        "sections": [],
        "taxonomy": [],
        "prProgress": [],
        "gaps": [],
    }
    original = deepcopy(base)
    merged = apply_v2_to_legacy_report(base, mixed_report)
    assert base == original
    for key in serialize_report_v2(mixed_report):
        assert merged[key] == serialize_report_v2(mixed_report)[key]
    assert merged["abstract"] == mixed_report.executive_summary.direct_answer
    assert merged["synthesisStatus"] == "generated"
    assert len(reader_analysis(merged)["sections"]) == 2
    assert len(reader_analysis(merged)["taxonomy"]) == 2
    assert len(reader_pr_entries(merged)) == 2
    assert (
        merged["gaps"][0]["validation"]
        == mixed_report.engineering_roadmap.open_gaps[0].action_or_blocker
    )
    assert {"id", "title", "observation", "question", "validation", "sourceIds"} == set(
        merged["gaps"][0]
    )
    merged["papers"][0]["title"] = "changed"
    assert base == original
    assert "quote_excerpt" not in json.dumps(merged["sections"])
    mixed_report.delivery_gate = DeliveryGate(passed=False)
    failed = apply_v2_to_legacy_report(base, mixed_report)
    assert failed["synthesisStatus"] == "needs_review" and failed["deliveryGate"]["passed"] is False


@pytest.mark.parametrize(
    "pr,paper,synthesis,gate,expected,cacheable",
    [
        ("approved", "approved", "approved", True, "approved", True),
        ("approved", "approved", "needs_review", True, "needs_review", False),
        ("approved", "approved", "unavailable", None, "needs_review", False),
        ("approved", "approved", "approved", False, "needs_review", False),
        ("approved", "needs_review", "approved", True, "needs_review", False),
        (None, None, "approved", None, "approved", True),
        (None, None, None, True, "approved", True),
        (None, None, None, False, "needs_review", False),
        (None, "needs_review", None, None, "needs_review", False),
        (None, "approved", "needs_review", True, "needs_review", False),
        (None, "approved", "approved", False, "needs_review", False),
        ("needs_review", "approved", "approved", True, "needs_review", False),
        (None, None, None, None, None, True),
        ("approved", None, None, None, "approved", True),
        (None, "approved", None, None, None, True),
    ],
)
def test_storage_review_aggregation_cacheability_and_legacy(
    tmp_path,
    pr,
    paper,
    synthesis,
    gate,
    expected,
    cacheable,
):
    store = ResearchStore(tmp_path)
    first, _ = store.enqueue("mixed prefill decode", 30, fingerprint="fixture")
    assert store.claim_next()["id"] == first["id"]
    payload = {"synthesisStatus": "generated", "coverage": {"sources": [{"status": "complete"}]}}
    for key, status in (("review", pr), ("paperReview", paper), ("researchSynthesis", synthesis)):
        if status is not None:
            payload[key] = {"status": status}
    if gate is not None:
        payload["deliveryGate"] = {"passed": gate}
    store.complete(first["id"], payload, "<p>report</p>")
    restarted = ResearchStore(tmp_path)
    metadata = restarted.get(first["id"])
    assert metadata["reviewStatus"] == expected
    assert metadata["prReviewStatus"] == pr and metadata["paperReviewStatus"] == paper
    assert metadata["synthesisReviewStatus"] == synthesis
    assert metadata["deliveryGatePassed"] is gate
    assert restarted.list_jobs()[0] == metadata
    with sqlite3.connect(store.path) as connection:
        assert bool(connection.execute("SELECT cacheable FROM jobs").fetchone()[0]) is cacheable
    second, reused = restarted.enqueue("mixed prefill decode", 30, fingerprint="fixture")
    assert reused is cacheable and second["cached"] is cacheable
    assert (first["id"] == second["id"]) is cacheable


def test_api_payload_preserves_false_and_omits_absent_gate_fields():
    pytest.importorskip("fastapi")
    from sage_vllm_daily.topics.api import _payload

    job = {"id": "fixture", "status": "complete", "query": "mixed batch", "days": 30}
    assert "synthesisReviewStatus" not in _payload(job)
    assert "deliveryGatePassed" not in _payload(job)
    payload = _payload(job | {"synthesisReviewStatus": "needs_review", "deliveryGatePassed": False})
    assert (
        payload["synthesisReviewStatus"] == "needs_review"
        and payload["deliveryGatePassed"] is False
    )
    assert "report" in payload


def test_api_cache_version_includes_contract_values():
    pytest.importorskip("fastapi")
    from sage_vllm_daily.topics import api

    # Evaluate the actual digest input without reloading api.app or changing globals.
    assignment = next(
        node
        for node in ast.parse(inspect.getsource(api)).body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "CACHE_VERSION" for target in node.targets
        )
    )
    payload = eval(
        compile(ast.Expression(assignment.value.args[0]), "<cache-contract>", "eval"), vars(api)
    )
    assert payload["reportSchemaVersion"] == REPORT_SCHEMA_VERSION
    assert payload["reportContractRevision"] == REPORT_CONTRACT_REVISION == 3
    assert api.CACHE_VERSION == api.digest(payload)
    assert api.CACHE_VERSION != api.digest(payload | {"reportSchemaVersion": "future-schema"})
    assert api.CACHE_VERSION != api.digest(payload | {"reportContractRevision": 2})


def test_model_identity_keeps_legacy_keys_and_fingerprints_explicit_slots(monkeypatch):
    pytest.importorskip("fastapi")
    from sage_vllm_daily.topics import api

    for key in (
        "RESEARCH_MODEL",
        "RESEARCH_REVIEW_MODEL",
        *V2_ENV_KEYS,
        "RESEARCH_FAST_REASONING_EFFORT",
        "RESEARCH_READER_REASONING_EFFORT",
        "RESEARCH_WRITER_REASONING_EFFORT",
        "RESEARCH_REVIEW_REASONING_EFFORT",
        "RESEARCH_WRITER_FALLBACK_MODEL",
        "RESEARCH_WRITER_MAX_TOKENS",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RESEARCH_MODEL_BACKEND", "opencode-go")
    routing = SimpleNamespace(
        writer=SimpleNamespace(
            model="writer-default", resolved_base_url="https://example.test", thinking=True
        ),
        review=SimpleNamespace(model="review-default"),
        identity=lambda: {
            "writer": {"model": "writer-default"},
            "review": {"model": "review-default"},
        },
    )
    monkeypatch.setattr(api.ResearchModelRouting, "from_env", lambda backend: routing)
    original = api._model_identity()
    assert original == {
        "backend": "opencode-go",
        "model": "writer-default",
        "reviewModel": "review-default",
        "baseUrl": "https://example.test",
        "thinking": True,
        "routing": routing.identity(),
    }
    monkeypatch.setenv("RESEARCH_FAST_MODEL", "fast-model")
    monkeypatch.setenv("RESEARCH_READER_MODEL", "reader-model")
    monkeypatch.setenv("RESEARCH_WRITER_MODEL", " ")
    monkeypatch.setenv("RESEARCH_DAILY_CORPUS_DIR", "/fixture/corpus")
    updated = api._model_identity()
    assert {key: updated[key] for key in original} == original
    assert updated["v2Routing"] == {
        "RESEARCH_FAST_MODEL": "fast-model",
        "RESEARCH_READER_MODEL": "reader-model",
        "RESEARCH_DAILY_CORPUS_DIR": "/fixture/corpus",
    }
    assert api.digest(updated) != api.digest(original)
    monkeypatch.setenv("RESEARCH_WRITER_MODEL", "writer-override")
    monkeypatch.setenv("RESEARCH_WRITER_REASONING_EFFORT", "high")
    monkeypatch.setenv("RESEARCH_WRITER_FALLBACK_MODEL", "writer-fallback")
    writer_updated = api._model_identity()
    assert {key: writer_updated[key] for key in original} == original
    assert writer_updated["v2Routing"] == updated["v2Routing"] | {
        "RESEARCH_WRITER_MODEL": "writer-override",
        "RESEARCH_WRITER_REASONING_EFFORT": "high",
        "RESEARCH_WRITER_FALLBACK_MODEL": "writer-fallback",
    }
    assert api.digest(writer_updated) != api.digest(updated)


@pytest.mark.parametrize("unknown", [False, True])
def test_server_config_accepts_all_model_slots_and_rejects_unknown_keys(
    tmp_path, monkeypatch, unknown
):
    server_path = Path(__file__).resolve().parents[1] / "scripts" / "run_research_server.py"
    server = runpy.run_path(str(server_path))
    required = {*V2_ENV_KEYS, "RESEARCH_MODEL", "RESEARCH_REVIEW_MODEL"}
    assert required <= server["CONFIG_KEYS"]
    config = {key: "fixture-model" for key in required}
    config.update(RESEARCH_DATA_DIR=str(tmp_path), OPENCODE_GO_API_KEY="fixture-only")
    if unknown:
        config["RESEARCH_UNKNOWN_SETTING"] = "reject-me"
    path = tmp_path / "server.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    calls = []
    environment = {"PATH": "fixture-path"}
    fake_os = SimpleNamespace(
        name="nt",
        environ=environment,
        umask=lambda value: None,
        execv=lambda executable, arguments: calls.append((executable, arguments)),
    )
    main_globals = server["main"].__globals__
    monkeypatch.setitem(main_globals, "os", fake_os)
    monkeypatch.setitem(main_globals, "sys", SimpleNamespace(executable="python", platform="win32"))
    monkeypatch.setattr("sys.argv", [str(server_path), "--config", str(path)])
    if unknown:
        with pytest.raises(SystemExit) as error:
            server["main"]()
        assert error.value.code == 2 and not calls
    else:
        server["main"]()
        assert all(environment[key] == config[key] for key in required)
        assert len(calls) == 1 and "uvicorn" in calls[0][1]


@pytest.mark.parametrize("hardware", ["8×Ascend 910B", "8 x Ascend 910B"])
def test_full_pr_vllm_ascend_13979_offline_replay(hardware):
    from sage_vllm_daily.topics.verification import unsupported_numeric_fields

    source = {"id": "pr-vllm-ascend-13979", "summary": _SOURCE_13979}
    progress = {
        "problem": "草稿生成反复进行 TP 通信，增加等待。",
        "optimization": "在每个 TP rank 复制轻量 Markov head，以少量计算换取更少通信。",
        "effects_and_limits": (
            f"作者在 {hardware}、TP=8、DeepSeek-V4-Flash-DSpark-w4a8-test 上，"
            "随机负载 500 请求、并发 6，输出吞吐 175.11→178.70 tok/s (+2.05%)；"
            "接受率从 19.19% 降至 18.75%。结果限于本次测试。"
        ),
    }
    original = deepcopy(progress)
    assert unsupported_numeric_fields(progress, source) == []
    assert progress == original
    facts = list(numeric_evidence._source_facts(_SOURCE_13979))
    acceptance = [fact for fact in facts if fact.metric == "acceptance" and fact.number.unit == "%"]
    assert {(fact.number.value, fact.direction) for fact in acceptance} == {
        (Decimal("19.19"), -1),
        (Decimal("18.75"), -1),
    }
    assert not any(fact.number.unit == "x" for fact in facts)
    for fabricated in (
        "8× 加速",
        "8x speedup",
        "8倍加速",
        "25.0% 接受率",
        "接受率从 19.19% 升至 18.75%",
        "吞吐降低 2.05%",
        "吞吐为 178.71 tok/s",
    ):
        invalid = progress | {"effects_and_limits": fabricated}
        assert unsupported_numeric_fields(invalid, source) == ["effects_and_limits"]


# Complete frozen PR summary from outputs/v2-benchmark-verify-r4/report.json.
# Inline so offline replay never depends on generated output files or live GitHub.
_SOURCE_13979 = (
    "### What this PR does / why we need it?\n"
    "This PR ports the optimization from [vLLM #49731](https://github.com/vllm-project/vllm/pull/49731) to vLLM-Ascend.\n"
    "The main idea is to **replicate the lightweight DSpark Markov head computation on each TP rank instead of sharding it across ranks**, reducing the communication overhead in the Markov head path.\n"
    "I tested this change on **8 x Ascend 910B**, using **DeepSeek-V4-Flash-DSpark-w4a8-test** with **TP=8**.\n"
    "In a random benchmark with 500 requests, the output token throughput improved from **175.11 tok/s** to **178.70 tok/s**, which is about **+2.05%**. The speculative decoding acceptance rate was slightly lower in this run.\n"
    "I also collected MindStudio profiles before and after the change. The Markov head path shows a clear latency reduction after removing the related TP communication.\n"
    "---\n"
    "## Related PRs\n"
    "### vLLM #49731\n"
    "[vLLM #49731](https://github.com/vllm-project/vllm/pull/49731) is the upstream PR that this PR mainly follows.\n"
    "It replicates the DSpark Markov embedding and projection across TP ranks, avoiding an all-reduce and a full-vocabulary gather for every draft position.\n"
    "The upstream benchmark reported:\n"
    "- TP=2: **+3.3%**\n"
    "- TP=4: **+3.8%**\n"
    "### vLLM-Ascend #13358\n"
    "[vLLM-Ascend #13358](https://github.com/vllm-project/vllm-ascend/pull/13358) synced the upstream `disable_tp` interface into vLLM-Ascend.\n"
    "However, it mainly provides compatibility with the upstream interface. The DSpark Markov head itself is still not switched to the replicated implementation, so the optimization from vLLM #49731 is not actually enabled on Ascend.\n"
    "### vLLM-Ascend #13724\n"
    "[vLLM-Ascend #13724](https://github.com/vllm-project/vllm-ascend/pull/13724) also tries to reduce communication overhead in the DSpark Markov head, but takes a different approach.\n"
    "#13724 keeps the Markov head vocabulary sharded across TP ranks. `compute_logits` and `markov_bias` operate on local vocabulary logits, and `greedy_sample` reduces the local top-1 results across TP ranks.\n"
    "This PR instead follows the upstream #49731 approach: since the Markov head itself is relatively lightweight, its computation is replicated on each TP rank to directly avoid the corresponding TP communication.\n"
    "Both approaches aim to reduce communication overhead, but from different directions.\n"
    "---\n"
    "## Why this optimization helps\n"
    "The Markov head computation is relatively lightweight compared with the main model forward.\n"
    "For this kind of small computation, the benefit of tensor parallelism can be smaller than the communication overhead introduced by tensor parallelism itself.\n"
    "For the DSpark Markov head, TP sharding introduces communication repeatedly during draft token generation. Since multiple speculative tokens are generated sequentially, this communication is repeated for every draft position.\n"
    "Because the Markov head is small, using a small amount of additional computation and memory on every TP rank to remove these communication operations is a reasonable trade-off.\n"
    "In short:\n"
    "> A small amount of redundant computation and memory is exchanged for less TP communication.\n"
    "This is also the [REDACTED] behind upstream vLLM #49731.\n"
    "---\n"
    "## Benchmark\n"
    "### Environment\n"
    "- Hardware: **8 x Ascend 910B**\n"
    "- Model: **DeepSeek-V4-Flash-DSpark-w4a8-test**\n"
    "- Tensor Parallel Size: **8**\n"
    "- Data Parallel Size: **1**\n"
    "- Speculative decoding method: **DSpark**\n"
    "- Number of speculative tokens: **7**\n"
    "- Draft sampling: **greedy**\n"
    "- Benchmark: random benchmark\n"
    "- Number of prompts: **500**\n"
    "- Max concurrency: **6**\n"
    "- Warmup: one relatively long request before the benchmark\n"
    "### Server command\n"
    "### Result summary\n"
    "| Version | TP | Output token throughput (tok/s) | Improvement |\n"
    "| --- | ---: | ---: | ---: |\n"
    "| Before | 8 | 175.11 | - |\n"
    "| After | 8 | 178.70 | **+2.05%** |\n"
    "The random benchmark has relatively large randomness in speculative decoding acceptance rate, so the acceptance rate from this workload should not be treated as a very meaningful model-quality metric.\n"
    "In this test, the acceptance rate changed from **19.19%** to **18.75%**, while output token throughput increased by **2.05%**.\n"
    "This means the throughput improvement was still observed even with a slightly lower speculative acceptance rate in this run.\n"
    "For reference, upstream vLLM #49731 reported **+3.3% with TP=2** and **+3.8% with TP=4** on its Qwen3-14B DSpark benchmark.\n"
    "### Raw result before\n"
    "```text\n"
    "============ Serving Benchmark Result ============\n"
    "Successful requests:                     500\n"
    "Failed requests:                         0\n"
    "Maximum request concurrency:             6\n"
    "Benchmark duration (s):                  999.38\n"
    "Total input tokens:                      25002000\n"
    "Total generated tokens:                  175000\n"
    "Request throughput (req/s):              0.50\n"
    "Output token throughput (tok/s):         175.11\n"
    "Peak output token throughput (tok/s):    133.00\n"
    "Peak concurrent requests:                9.00\n"
    "Total token throughput (tok/s):          25192.64\n"
    "---------------Time to First Token----------------\n"
    "Mean TTFT (ms):                          1585.20\n"
    "Median TTFT (ms):                        1185.48\n"
    "P50 TTFT (ms):                           1185.48\n"
    "P95 TTFT (ms):                           2309.79\n"
    "P99 TTFT (ms):                           14904.88\n"
    "-----Time per Output Token (excl. 1st token)------\n"
    "Mean TPOT (ms):                          29.53\n"
    "Median TPOT (ms):                        28.78\n"
    "P50 TPOT (ms):                           28.78\n"
    "P95 TPOT (ms):                           51.83\n"
    "P99 TPOT (ms):                           62.69\n"
    "---------------Inter-token Latency----------------\n"
    "Mean ITL (ms):                           69.65\n"
    "Median ITL (ms):                         49.99\n"
    "P50 ITL (ms):                            49.99\n"
    "P95 ITL (ms):                            61.53\n"
    "P99 ITL (ms):                            708.67\n"
    "----------------End-to-end Latency----------------\n"
    "Mean E2EL (ms):                          11890.94\n"
    "Median E2EL (ms):                        11389.11\n"
    "[…]\n"
    "```\n"
    "### Raw result after\n"
    "[…]"
)


def _round10_ascend_check(report, **kwargs):
    return next(
        c
        for c in evaluate_delivery_gate(report, **kwargs).checks
        if c.name == "ascend_coverage_when_requested"
    )


@pytest.mark.parametrize(
    "disclosure",
    [
        "缺少已读全文与成卡论文证据，需补充验证。",
        "论文尚未成卡，当前没有实测证据。",
        "Missing read evidence; benchmark validation is not yet available.",
        "Unread paper; no fulltext card or benchmark evidence.",
    ],
)
def test_round10_empty_source_open_gap_discloses_missing_evidence(mixed_report, disclosure):
    gap = mixed_report.engineering_roadmap.open_gaps[0]
    gap.source_ids = []
    gap.title = "待补齐的研究证据"
    gap.rationale = disclosure
    gap.action_or_blocker = "补读全文并核对原始实验后，再进行设备验证。"
    assert _round10_ascend_check(mixed_report).passed


@pytest.mark.parametrize("require_integrity", [True, False])
@pytest.mark.parametrize("source_ids", [[], ["dangling-source"]])
def test_round10_open_gap_cannot_hide_claims_or_dangling_ids(
    mixed_report, require_integrity, source_ids
):
    gap = mixed_report.engineering_roadmap.open_gaps[0]
    gap.source_ids = source_ids
    gap.title = "已完成设备性能优化"
    gap.rationale = "该方案已在设备上实现吞吐翻倍。"
    gap.action_or_blocker = "直接部署并扩大服务规模。"
    assert not _round10_ascend_check(mixed_report, require_route_integrity=require_integrity).passed


@pytest.mark.parametrize(
    "group", ["ready_for_ascend", "needs_porting_or_validation", "hardware_blocked"]
)
@pytest.mark.parametrize("source_ids", [[], ["dangling-source"]])
def test_round10_evidence_backed_roadmap_groups_require_valid_sources(
    mixed_report, group, source_ids
):
    roadmap = mixed_report.engineering_roadmap
    item = roadmap.needs_porting_or_validation[0].model_copy(deep=True)
    item.source_ids = source_ids
    item.rationale = "缺少实测验证，需进一步核对硬件支持。"
    getattr(roadmap, group).append(item)
    assert not _round10_ascend_check(mixed_report, require_route_integrity=False).passed


@pytest.mark.parametrize("field", ["rationale", "action_or_blocker"])
def test_round10_open_gaps_still_require_substantive_explanation_and_action(mixed_report, field):
    gap = mixed_report.engineering_roadmap.open_gaps[0]
    gap.title = "缺少全文证据"
    gap.source_ids = []
    setattr(gap, field, "")
    assert not _round10_ascend_check(mixed_report).passed


def test_round10_cards_need_at_least_one_cited_roadmap_item(mixed_report):
    roadmap = mixed_report.engineering_roadmap
    roadmap.ready_for_ascend = []
    roadmap.needs_porting_or_validation = []
    roadmap.hardware_blocked = []
    gap = roadmap.open_gaps[0]
    gap.source_ids = []
    gap.rationale = "缺少已读论文证据，需要补读全文。"
    assert not _round10_ascend_check(mixed_report).passed
    # A report without read cards can still honestly expose an evidence gap.
    mixed_report.paper_cards = []
    mixed_report.pr_cards = []
    assert _round10_ascend_check(mixed_report, require_route_integrity=False).passed
    roadmap.open_gaps = []
    assert not _round10_ascend_check(mixed_report, require_route_integrity=False).passed


def test_round10_open_gaps_remain_part_of_route_integrity(mixed_report):
    gap = mixed_report.engineering_roadmap.open_gaps[0]
    gap.source_ids = []
    gap.rationale = "缺少已读全文证据，需要补读验证。"
    gap.route_id = "nonexistent-route"
    gate = evaluate_delivery_gate(mixed_report)
    assert _round10_ascend_check(mixed_report).passed
    assert "route_chapters_coverage" in gate.failures


def test_round10_read_only_r9_gate_preserves_honest_shell_failure():
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r9/report.json"
    if not path.is_file():
        pytest.skip("R9 offline report is not present in this checkout")
    report = json.loads(path.read_text(encoding="utf-8"))
    original = deepcopy(report)
    v2 = ResearchReportV2.model_validate(
        {
            field.alias: report[field.alias]
            for field in ResearchReportV2.model_fields.values()
            if field.alias in report
        }
    )
    assert v2.report_contract_revision is None and v2.audience is None
    assert v2.appendices.retrieval_coverage_summary.checking_mode is None
    gate = evaluate_delivery_gate(report)
    assert len(gate.checks) == 7
    assert "exhaustive_coverage_complete" not in {check.name for check in gate.checks}
    assert len(evaluate_delivery_gate(v2).checks) == 7
    assert next(c for c in gate.checks if c.name == "ascend_coverage_when_requested").passed
    assert "shell_pr_ratio_within_limit" in gate.failures
    assert report == original


@pytest.fixture
def tiered_full_report(mixed_report):
    report = mixed_report
    report.report_contract_revision = 3
    report.audience = "agent"
    report.appendices.secondary_papers = [
        SecondaryPaperItem(
            paper_id="paper-secondary",
            arxiv_id="2601.10001",
            title="Fixture secondary scheduling paper",
            venue_or_year="2026 (fixture)",
            venue_name="Fixture venue",
            venue_tier="peer_reviewed",
            publication_status="accepted",
            citation_count=0,
            route_id="chunking",
            url="https://example.test/secondary-paper",
            check_scope="abstract",
            check_status="verified",
            relevance_reason="The abstract discusses scheduling under mixed workloads.",
            light_summary="The paper proposes adjusting the prefill budget to reduce decode waits.",
            evidence_refs=[
                EvidenceRef(
                    ref_id="ref-secondary-paper",
                    source_id="paper-secondary",
                    section="Abstract",
                    quote_excerpt="Fixture abstract evidence: admission budgets vary with queued decode work.",
                )
            ],
        )
    ]
    report.appendices.secondary_prs = [
        SecondaryPRItem(
            pr_id="pr-secondary",
            repository="vllm-project/vllm",
            number=70001,
            title="Fixture secondary scheduling change",
            url="https://example.test/secondary-pr",
            state="closed",
            merged_at="2026-11-23T00:00:00Z",
            route_id="chunking",
            vllm_status="merged_recent",
            ascend_applicability="portable_framework",
            ascend_evidence="The scheduling interface also exists on Ascend.",
            hardware_dependency="Device kernels still need separate validation.",
            check_scope="pr_body",
            check_status="verified",
            relevance_reason="The PR body describes scheduling budget changes.",
            light_summary="The PR adjusts request admission while retaining the existing device path.",
            evidence_refs=[
                EvidenceRef(
                    ref_id="ref-secondary-pr",
                    source_id="pr-secondary",
                    section="PR body",
                    quote_excerpt="Fixture PR evidence: the admission policy changes independently of device kernels.",
                )
            ],
        )
    ]
    report.appendices.excluded_papers = [
        ExcludedEvidenceItem(
            source_id="paper-excluded",
            source_type="paper",
            title="Fixture unrelated paper",
            url="https://example.test/excluded-paper",
            reason_code="out_of_scope",
            reason="The paper concerns model training rather than inference scheduling.",
        )
    ]
    report.appendices.excluded_prs = [
        ExcludedEvidenceItem(
            source_id="pr-excluded",
            source_type="pr",
            title="Fixture unrelated PR",
            url="https://example.test/excluded-pr",
            repository="vllm-project/vllm",
            number=70002,
            reason_code="out_of_scope",
            reason="The PR only updates packaging documentation.",
        )
    ]
    report.appendices.verification_issues = [
        VerificationIssueItem(
            source_id="paper-issue",
            source_type="paper",
            stage="fulltext_reader",
            reason="The full text could not be retrieved.",
            retryable=True,
        ),
        VerificationIssueItem(
            source_id="pr-issue",
            source_type="pr",
            stage="pr_reader",
            reason="The PR body could not be retrieved.",
        ),
        VerificationIssueItem(
            source_id="synthesis-issue",
            source_type="synthesis",
            stage="comparison_writer",
            reason="An optional cross-device comparison remains unavailable.",
        ),
    ]
    report.appendices.retrieval_coverage_summary = RetrievalCoverageSummary.model_validate(
        report.appendices.retrieval_coverage_summary.model_dump()
        | {
            "checking_mode": "tiered_full",
            "uncapped_mode": True,
            "verification_complete": True,
            "paper_candidates_total": 5,
            "core_papers_total": 3,
            "core_papers_read": 2,
            "secondary_papers_total": 1,
            "secondary_papers_verified": 1,
            "excluded_papers_count": 1,
            "pr_candidates_total": 5,
            "core_prs_total": 3,
            "core_prs_carded": 2,
            "secondary_prs_total": 1,
            "secondary_prs_verified": 1,
            "excluded_prs_count": 1,
            "budget_seconds_allocated": 1800.0,
            "budget_seconds_used": 900.5,
            "max_graph_steps_allocated": 500,
            "max_graph_steps_used": 180,
            "stop_reason": "completed",
        }
    )
    return report


def _v26_coverage_check(report):
    return next(
        check
        for check in evaluate_delivery_gate(report).checks
        if check.name == "exhaustive_coverage_complete"
    )


@pytest.mark.parametrize(
    "alias, values",
    [
        (ReportAudience, ("human", "agent")),
        (CheckingMode, ("tiered_full", "legacy")),
        (PaperCheckScope, ("abstract", "fulltext_excerpt", "metadata")),
        (PRCheckScope, ("pr_body", "metadata")),
        (CheckStatus, ("verified", "unchecked_limit")),
        (ExcludedSourceType, ("paper", "pr")),
        (VerificationIssueSourceType, ("paper", "pr", "synthesis")),
    ],
)
def test_v26_exported_literal_contracts(alias, values):
    assert get_args(alias) == values


@pytest.mark.parametrize(
    "collection, model, expected_aliases",
    [
        (
            "secondary_papers",
            SecondaryPaperItem,
            {
                "paperId": "paper-secondary",
                "arxivId": "2601.10001",
                "venueOrYear": "2026 (fixture)",
                "venueName": "Fixture venue",
                "venueTier": "peer_reviewed",
                "publicationStatus": "accepted",
                "citationCount": 0,
                "routeId": "chunking",
                "checkScope": "abstract",
                "checkStatus": "verified",
                "relevanceReason": "The abstract discusses scheduling under mixed workloads.",
                "lightSummary": "The paper proposes adjusting the prefill budget to reduce decode waits.",
            },
        ),
        (
            "secondary_prs",
            SecondaryPRItem,
            {
                "prId": "pr-secondary",
                "mergedAt": "2026-11-23T00:00:00Z",
                "routeId": "chunking",
                "vllmStatus": "merged_recent",
                "ascendApplicability": "portable_framework",
                "ascendEvidence": "The scheduling interface also exists on Ascend.",
                "hardwareDependency": "Device kernels still need separate validation.",
                "checkScope": "pr_body",
                "checkStatus": "verified",
                "relevanceReason": "The PR body describes scheduling budget changes.",
                "lightSummary": "The PR adjusts request admission while retaining the existing device path.",
            },
        ),
        (
            "excluded_papers",
            ExcludedEvidenceItem,
            {
                "sourceId": "paper-excluded",
                "sourceType": "paper",
                "reasonCode": "out_of_scope",
                "reason": "The paper concerns model training rather than inference scheduling.",
            },
        ),
        (
            "excluded_prs",
            ExcludedEvidenceItem,
            {
                "sourceId": "pr-excluded",
                "sourceType": "pr",
                "repository": "vllm-project/vllm",
                "number": 70002,
                "reasonCode": "out_of_scope",
            },
        ),
        (
            "verification_issues",
            VerificationIssueItem,
            {
                "sourceId": "paper-issue",
                "sourceType": "paper",
                "stage": "fulltext_reader",
                "retryable": True,
            },
        ),
    ],
)
def test_v26_appendix_items_roundtrip(tiered_full_report, collection, model, expected_aliases):
    items = getattr(tiered_full_report.appendices, collection)
    encoded = items[0].model_dump(mode="json", by_alias=True)
    assert {key: encoded[key] for key in expected_aliases} == expected_aliases
    if collection.startswith("secondary_"):
        assert encoded["evidenceRefs"][0]["sourceId"]
    for item in items:
        assert model.model_validate(item.model_dump()) == item
        assert model.model_validate(item.model_dump(by_alias=True)) == item
        assert model.model_validate_json(item.model_dump_json(by_alias=True)) == item
        assert model.model_validate_json(item.model_dump_json()) == item


@pytest.mark.parametrize(
    "field, alias, value",
    [
        ("checking_mode", "checkingMode", "tiered_full"),
        ("uncapped_mode", "uncappedMode", True),
        ("verification_complete", "verificationComplete", False),
        ("paper_candidates_total", "paperCandidatesTotal", 10),
        ("core_papers_total", "corePapersTotal", 3),
        ("core_papers_read", "corePapersRead", 2),
        ("secondary_papers_total", "secondaryPapersTotal", 5),
        ("secondary_papers_verified", "secondaryPapersVerified", 4),
        ("excluded_papers_count", "excludedPapersCount", 2),
        ("pr_candidates_total", "prCandidatesTotal", 100),
        ("core_prs_total", "corePrsTotal", 20),
        ("core_prs_carded", "corePrsCarded", 19),
        ("secondary_prs_total", "secondaryPrsTotal", 70),
        ("secondary_prs_verified", "secondaryPrsVerified", 69),
        ("excluded_prs_count", "excludedPrsCount", 10),
        ("budget_seconds_allocated", "budgetSecondsAllocated", 1800.0),
        ("budget_seconds_used", "budgetSecondsUsed", 900.5),
        ("max_graph_steps_allocated", "maxGraphStepsAllocated", 500),
        ("max_graph_steps_used", "maxGraphStepsUsed", 300),
        ("stop_reason", "stopReason", "hard_time_limit"),
    ],
)
def test_v26_coverage_fields_are_optional_and_roundtrip(field, alias, value):
    assert getattr(RetrievalCoverageSummary(), field) is None
    summary = RetrievalCoverageSummary.model_validate({field: value})
    assert summary.model_dump(by_alias=True)[alias] == value
    assert RetrievalCoverageSummary.model_validate({alias: value}) == summary
    assert RetrievalCoverageSummary.model_validate(summary.model_dump()) == summary
    assert (
        RetrievalCoverageSummary.model_validate_json(summary.model_dump_json(by_alias=True))
        == summary
    )


@pytest.mark.parametrize(
    "field",
    [
        "paper_candidates_total",
        "core_papers_total",
        "core_papers_read",
        "secondary_papers_total",
        "secondary_papers_verified",
        "excluded_papers_count",
        "pr_candidates_total",
        "core_prs_total",
        "core_prs_carded",
        "secondary_prs_total",
        "secondary_prs_verified",
        "excluded_prs_count",
        "budget_seconds_allocated",
        "budget_seconds_used",
        "max_graph_steps_allocated",
        "max_graph_steps_used",
    ],
)
@pytest.mark.parametrize("invalid", [-1, True, "1"])
def test_v26_coverage_numbers_are_strict_and_nonnegative(field, invalid):
    with pytest.raises(ValidationError, match=field):
        RetrievalCoverageSummary.model_validate({field: invalid})
    assert getattr(RetrievalCoverageSummary.model_validate({field: 0}), field) == 0


def test_v26_minimal_defaults_and_independent_appendix_lists():
    paper = SecondaryPaperItem(paper_id="paper-minimal", title="Paper", light_summary="Summary")
    pr = SecondaryPRItem(
        pr_id="pr-minimal",
        repository="vllm-project/vllm",
        number=1,
        title="PR",
        light_summary="Summary",
    )
    excluded = ExcludedEvidenceItem(
        source_id="excluded",
        source_type="paper",
        title="Paper",
        reason_code="irrelevant",
        reason="Unrelated topic",
    )
    issue = VerificationIssueItem(
        source_id="issue", source_type="paper", stage="reader", reason="Unavailable"
    )
    assert paper.check_scope == "abstract" and paper.check_status == "verified"
    assert paper.venue_or_year == paper.venue_name == paper.relevance_reason == ""
    assert paper.venue_tier == "unknown" and paper.publication_status == "preprint"
    assert paper.arxiv_id is paper.citation_count is paper.route_id is paper.url is None
    assert pr.check_scope == "pr_body" and pr.check_status == "verified"
    assert pr.state == "open" and pr.relevance_reason == ""
    assert pr.url is pr.merged_at is pr.route_id is None
    assert (
        pr.vllm_status
        is pr.ascend_applicability
        is pr.ascend_evidence
        is pr.hardware_dependency
        is None
    )
    assert excluded.url is excluded.repository is excluded.number is None
    assert not issue.retryable
    assert paper.evidence_refs == pr.evidence_refs == []
    assert paper.evidence_refs is not pr.evidence_refs
    first, second = ReportAppendices(), ReportAppendices()
    for field in (
        "unread_paper_index",
        "evidence_catalog",
        "secondary_papers",
        "secondary_prs",
        "excluded_papers",
        "excluded_prs",
        "verification_issues",
    ):
        assert getattr(first, field) == getattr(second, field) == []
        assert getattr(first, field) is not getattr(second, field)


@pytest.mark.parametrize(
    "collection, field, invalid",
    [
        ("secondary_papers", "citation_count", -1),
        ("secondary_papers", "citation_count", True),
        ("secondary_papers", "check_scope", "pr_body"),
        ("secondary_papers", "check_status", "pending"),
        ("secondary_papers", "title", 1),
        ("secondary_prs", "number", 0),
        ("secondary_prs", "number", "1"),
        ("secondary_prs", "check_scope", "abstract"),
        ("secondary_prs", "check_status", "pending"),
        ("secondary_prs", "vllm_status", "merged"),
        ("secondary_prs", "ascend_applicability", "native"),
        ("excluded_papers", "number", 0),
        ("excluded_papers", "source_type", "synthesis"),
        ("verification_issues", "source_type", "unknown"),
        ("verification_issues", "retryable", "true"),
    ],
)
def test_v26_appendix_models_reject_invalid_fields(tiered_full_report, collection, field, invalid):
    item = getattr(tiered_full_report.appendices, collection)[0]
    with pytest.raises(ValidationError, match=field):
        type(item).model_validate(item.model_dump() | {field: invalid})


def test_v26_models_forbid_extra_fields_and_require_light_summaries(tiered_full_report):
    appendices = tiered_full_report.appendices
    for model in (
        tiered_full_report,
        appendices,
        appendices.retrieval_coverage_summary,
        appendices.secondary_papers[0],
        appendices.secondary_prs[0],
        appendices.excluded_papers[0],
        appendices.verification_issues[0],
    ):
        with pytest.raises(ValidationError, match="extra_forbidden"):
            type(model).model_validate(model.model_dump() | {"unexpected": "field"})
    for item in [*appendices.secondary_papers, *appendices.secondary_prs]:
        payload = item.model_dump()
        del payload["light_summary"]
        with pytest.raises(ValidationError, match="lightSummary"):
            type(item).model_validate(payload)


@pytest.mark.parametrize("audience", ["human", "agent"])
def test_v26_report_roundtrip_and_legacy_projection(tiered_full_report, audience):
    report = tiered_full_report
    report.audience = audience
    encoded = serialize_report_v2(report)
    assert encoded["reportContractRevision"] == 3
    assert encoded["audience"] == audience
    assert ResearchReportV2.model_validate(encoded) == report
    assert ResearchReportV2.model_validate(report.model_dump()) == report
    assert ResearchReportV2.model_validate_json(json.dumps(encoded)) == report
    base = {"inventory": ["fixture"]}
    projected = apply_v2_to_legacy_report(base, report)
    assert projected["reportContractRevision"] == 3 and projected["audience"] == audience
    assert json.loads(json.dumps(projected))["appendices"] == encoded["appendices"]
    assert base == {"inventory": ["fixture"]}
    assert evaluate_delivery_gate(encoded) == evaluate_delivery_gate(report.model_dump())


@pytest.mark.parametrize(
    "field, invalid",
    [
        ("report_contract_revision", 0),
        ("report_contract_revision", True),
        ("report_contract_revision", "3"),
        ("audience", "bot"),
        ("audience", 1),
    ],
)
def test_v26_report_and_gate_validate_metadata(mixed_report, field, invalid):
    payload = mixed_report.model_dump() | {field: invalid}
    with pytest.raises(ValidationError, match=field):
        ResearchReportV2.model_validate(payload)
    with pytest.raises(ValidationError, match=field):
        evaluate_delivery_gate(payload)


@pytest.mark.parametrize("mode", [None, "legacy"])
def test_v26_legacy_modes_keep_exactly_seven_checks(tiered_full_report, mode):
    report = tiered_full_report
    coverage = report.appendices.retrieval_coverage_summary
    coverage.checking_mode = mode
    coverage.verification_complete = False
    coverage.stop_reason = "hard_time_limit"
    report.appendices.secondary_papers[0].check_status = "unchecked_limit"
    report.appendices.secondary_prs[0].light_summary = "TBD"
    gate = evaluate_delivery_gate(report)
    assert len(gate.checks) == 7
    assert "exhaustive_coverage_complete" not in {check.name for check in gate.checks}
    assert gate == report.delivery_gate


def test_v26_tiered_full_adds_an_eighth_check_without_mutating_report(tiered_full_report):
    report = tiered_full_report
    original = report.model_dump()
    gate = evaluate_delivery_gate(report)
    assert gate.passed and gate.failures == []
    assert len(gate.checks) == 8
    assert gate.checks[-1].name == "exhaustive_coverage_complete"
    assert gate.checks[:-1] == report.delivery_gate.checks
    assert gate == evaluate_delivery_gate(serialize_report_v2(report))
    assert gate == evaluate_delivery_gate(report.model_dump())
    assert report.model_dump() == original


@pytest.mark.parametrize(
    "field, value", [("verification_complete", False), ("stop_reason", "hard_time_limit")]
)
def test_v26_incomplete_verification_or_hard_timeout_fails(tiered_full_report, field, value):
    setattr(tiered_full_report.appendices.retrieval_coverage_summary, field, value)
    assert not _v26_coverage_check(tiered_full_report).passed
    assert "exhaustive_coverage_complete" in evaluate_delivery_gate(tiered_full_report).failures


@pytest.mark.parametrize("collection", ["secondary_papers", "secondary_prs"])
@pytest.mark.parametrize(
    "field, value",
    [
        ("check_status", "unchecked_limit"),
        ("light_summary", ""),
        ("light_summary", " "),
        ("light_summary", "TBD"),
        ("light_summary", "placeholder summary"),
    ],
)
def test_v26_secondary_items_require_verified_substantive_summaries(
    tiered_full_report, collection, field, value
):
    setattr(getattr(tiered_full_report.appendices, collection)[0], field, value)
    assert not _v26_coverage_check(tiered_full_report).passed


@pytest.mark.parametrize(
    "collection", ["secondary_papers", "secondary_prs", "excluded_papers", "excluded_prs"]
)
def test_v26_appendix_lists_reject_duplicate_ids(tiered_full_report, collection):
    items = getattr(tiered_full_report.appendices, collection)
    items.append(items[0].model_copy(deep=True))
    assert not _v26_coverage_check(tiered_full_report).passed


@pytest.mark.parametrize(
    "collection, id_field",
    [
        ("secondary_papers", "paper_id"),
        ("secondary_prs", "pr_id"),
        ("excluded_papers", "source_id"),
        ("excluded_prs", "source_id"),
    ],
)
@pytest.mark.parametrize("core_type", ["paper", "pr"])
def test_v26_core_ids_cannot_be_demoted_to_secondary_or_excluded(
    tiered_full_report, collection, id_field, core_type
):
    report = tiered_full_report
    source_id = report.paper_cards[0].paper_id if core_type == "paper" else report.pr_cards[0].pr_id
    setattr(getattr(report.appendices, collection)[0], id_field, source_id)
    assert not _v26_coverage_check(report).passed


@pytest.mark.parametrize(
    "secondary, id_field", [("secondary_papers", "paper_id"), ("secondary_prs", "pr_id")]
)
@pytest.mark.parametrize("excluded", ["excluded_papers", "excluded_prs"])
def test_v26_secondary_and_excluded_ids_must_be_disjoint(
    tiered_full_report, secondary, id_field, excluded
):
    source_id = getattr(getattr(tiered_full_report.appendices, secondary)[0], id_field)
    getattr(tiered_full_report.appendices, excluded)[0].source_id = source_id
    assert not _v26_coverage_check(tiered_full_report).passed


@pytest.mark.parametrize("kind", ["papers", "prs"])
@pytest.mark.parametrize("shortfall", ["list", "verified_count"])
def test_v26_secondary_totals_require_items_and_verified_counts(
    tiered_full_report, kind, shortfall
):
    coverage = tiered_full_report.appendices.retrieval_coverage_summary
    if shortfall == "list":
        setattr(coverage, f"secondary_{kind}_total", 2)
        setattr(coverage, f"secondary_{kind}_verified", 2)
    else:
        setattr(coverage, f"secondary_{kind}_verified", 0)
    assert not _v26_coverage_check(tiered_full_report).passed


@pytest.mark.parametrize("kind", ["paper", "pr"])
@pytest.mark.parametrize(
    "accounting", ["missing", "synthesis", "other_type", "duplicate", "already_carded"]
)
def test_v26_core_totals_require_cards_or_unique_matching_issues(
    tiered_full_report, kind, accounting
):
    report = tiered_full_report
    issues = report.appendices.verification_issues
    issue = next(item for item in issues if item.source_type == kind)
    issues.remove(issue)
    if accounting == "duplicate":
        issues.extend([issue, issue.model_copy(deep=True)])
        setattr(
            report.appendices.retrieval_coverage_summary,
            f"core_{'papers' if kind == 'paper' else 'prs'}_total",
            4,
        )
    elif accounting == "already_carded":
        issue.source_id = (
            report.paper_cards[0].paper_id if kind == "paper" else report.pr_cards[0].pr_id
        )
        issues.append(issue)
    elif accounting != "missing":
        issue.source_type = (
            "synthesis" if accounting == "synthesis" else ("pr" if kind == "paper" else "paper")
        )
        issues.append(issue)
    assert not _v26_coverage_check(report).passed


def test_v26_optional_totals_and_verification_flags_remain_optional(tiered_full_report):
    coverage = tiered_full_report.appendices.retrieval_coverage_summary
    coverage.verification_complete = None
    coverage.stop_reason = None
    coverage.core_papers_total = coverage.core_prs_total = None
    coverage.secondary_papers_total = coverage.secondary_prs_total = None
    coverage.secondary_papers_verified = coverage.secondary_prs_verified = 0
    tiered_full_report.appendices.verification_issues = []
    assert _v26_coverage_check(tiered_full_report).passed
    coverage.secondary_papers_total = coverage.secondary_prs_total = 1
    coverage.secondary_papers_verified = coverage.secondary_prs_verified = None
    assert _v26_coverage_check(tiered_full_report).passed


@pytest.mark.parametrize(
    "collection, id_field, chapter_field",
    [
        ("secondary_papers", "paper_id", "paper_ids"),
        ("secondary_prs", "pr_id", "pr_ids"),
        ("excluded_papers", "source_id", "paper_ids"),
        ("excluded_prs", "source_id", "pr_ids"),
    ],
)
@pytest.mark.parametrize("target", ["route", "roadmap", "taxonomy", "matrix"])
def test_v26_appendix_sources_cannot_be_cited_in_main_report(
    tiered_full_report, collection, id_field, chapter_field, target
):
    report = tiered_full_report
    source_id = getattr(getattr(report.appendices, collection)[0], id_field)
    if target == "route":
        getattr(report.route_chapters[0], chapter_field).append(source_id)
    elif target == "roadmap":
        report.engineering_roadmap.open_gaps[0].source_ids.append(source_id)
    elif target == "taxonomy":
        report.background_and_taxonomy.taxonomy_overview[0].source_ids.append(source_id)
    else:
        report.executive_summary.decision_matrix[0].source_ids.append(source_id)
    gate = evaluate_delivery_gate(report)
    assert "route_chapters_coverage" in gate.failures
    assert _v26_coverage_check(report).passed


@pytest.mark.parametrize("secondary_count", [1, 50, 105])
@pytest.mark.parametrize("dropped_shells", [0, 2])
def test_v26_secondary_prs_never_dilute_core_shell_ratio(
    tiered_full_report, secondary_count, dropped_shells
):
    report = tiered_full_report
    report.pr_cards[0].is_placeholder = True
    coverage = report.appendices.retrieval_coverage_summary
    coverage.direct_pr_total = len(report.pr_cards) + dropped_shells
    coverage.dropped_shell_pr_count = dropped_shells
    before = evaluate_delivery_gate(report)
    template = report.appendices.secondary_prs[0]
    report.appendices.secondary_prs = [
        template.model_copy(update={"pr_id": f"pr-secondary-{index}"}, deep=True)
        for index in range(secondary_count)
    ]
    coverage.secondary_prs_total = coverage.secondary_prs_verified = secondary_count
    after = evaluate_delivery_gate(report)
    assert (
        before.shell_pr_ratio == after.shell_pr_ratio == (1 + dropped_shells) / (2 + dropped_shells)
    )
    assert "shell_pr_ratio_within_limit" in after.failures
    assert _v26_coverage_check(report).passed


@pytest.mark.parametrize("collection", ["secondary_papers", "secondary_prs"])
def test_v26_secondary_evidence_quotes_are_checked_for_prose_leaks(tiered_full_report, collection):
    report = tiered_full_report
    item = getattr(report.appendices, collection)[0]
    assert not audit_prose_cleanliness(item, evidence_refs=item.evidence_refs)
    assert evaluate_delivery_gate(report).passed
    item.light_summary = item.evidence_refs[0].quote_excerpt
    issues = audit_prose_cleanliness(report, evidence_refs=item.evidence_refs)
    assert any(f"{collection}[0].light_summary: raw evidence quote" in issue for issue in issues)
    assert "prose_cleanliness" in evaluate_delivery_gate(report).failures


@pytest.mark.parametrize(
    "collection, field",
    [
        ("secondary_papers", "relevance_reason"),
        ("secondary_prs", "relevance_reason"),
        ("excluded_papers", "reason"),
        ("excluded_prs", "reason"),
        ("verification_issues", "reason"),
    ],
)
def test_v26_appendix_explanations_remain_prose_checked(tiered_full_report, collection, field):
    setattr(getattr(tiered_full_report.appendices, collection)[0], field, "> Raw quote dump.")
    assert "prose_cleanliness" in evaluate_delivery_gate(tiered_full_report).failures


def test_v26_metadata_is_exempt_from_prose_checks(tiered_full_report):
    paper = tiered_full_report.appendices.secondary_papers[0]
    pr = tiered_full_report.appendices.secondary_prs[0]
    paper.check_status = pr.check_status = "unchecked_limit"
    assert not audit_prose_cleanliness(tiered_full_report)
    assert not audit_prose_cleanliness(serialize_report_v2(tiered_full_report))
    assert not audit_prose_cleanliness(
        {
            key: "> Code metadata B003 |---|"
            for key in (
                "check_scope",
                "checkScope",
                "check_status",
                "checkStatus",
                "reason_code",
                "reasonCode",
                "stop_reason",
                "stopReason",
                "checking_mode",
                "checkingMode",
                "audience",
                "report_contract_revision",
                "reportContractRevision",
                "stage",
                "retryable",
            )
        }
    )


@pytest.fixture
def four_bucket_report(tiered_full_report):
    report = tiered_full_report
    report.appendices.unread_paper_index = []
    report.appendices.verification_issues = []
    report.appendices.merged_items = [
        MergedCompanionItem(
            source_id="paper-merged",
            source_type="paper",
            title="Fixture companion scheduling paper",
            url="https://example.test/merged-paper",
            relation_note="The paper studies the same scheduling mechanism as the host paper.",
            merged_into=report.paper_cards[0].paper_id,
        ),
        MergedCompanionItem(
            source_id="pr-merged",
            source_type="pr",
            title="Fixture companion scheduling PR",
            url="https://example.test/merged-pr",
            repository="vllm-project/vllm",
            number=71001,
            relation_note="The PR refines the request admission policy described by the host PR.",
            merged_into=report.pr_cards[0].pr_id,
        ),
    ]
    for card, item in zip(
        [report.paper_cards[0], report.pr_cards[0]], report.appendices.merged_items, strict=True
    ):
        card.merged_companions = [item.model_copy(deep=True)]
    for item in [*report.appendices.secondary_papers, *report.appendices.secondary_prs]:
        item.triage_decision = "supplement"
    for item in [*report.appendices.excluded_papers, *report.appendices.excluded_prs]:
        item.reason_code = "deterministic_prefilter"
    coverage = report.appendices.retrieval_coverage_summary
    coverage.core_papers_total = len(report.paper_cards)
    coverage.core_prs_total = len(report.pr_cards)
    coverage.pr_window_days = 7
    coverage.pr_historical_backfill_used = False
    coverage.paper_prefiltered_count = coverage.pr_prefiltered_count = 1
    coverage.merged_papers_count = coverage.merged_prs_count = 1
    return report


def _v261_merged_items(report, location):
    return {
        "appendix": report.appendices.merged_items,
        "paper_card": report.paper_cards[0].merged_companions,
        "pr_card": report.pr_cards[0].merged_companions,
    }[location]


@pytest.mark.parametrize("fixture_name", ["mixed_report", "tiered_full_report"])
@pytest.mark.parametrize("by_alias", [False, True])
def test_v261_accepts_v25_and_v26_payloads_without_new_fields(request, fixture_name, by_alias):
    report = request.getfixturevalue(fixture_name)
    payload = report.model_dump(by_alias=by_alias, exclude_defaults=True)
    cards = (
        payload["paperCards" if by_alias else "paper_cards"]
        + payload["prCards" if by_alias else "pr_cards"]
    )
    assert all(("mergedCompanions" if by_alias else "merged_companions") not in c for c in cards)
    assert ("mergedItems" if by_alias else "merged_items") not in payload["appendices"]
    restored = ResearchReportV2.model_validate(payload)
    assert REPORT_CONTRACT_REVISION == 3
    assert restored == report
    assert evaluate_delivery_gate(payload) == evaluate_delivery_gate(report)
    assert restored.appendices.merged_items == []
    assert all(card.merged_companions == [] for card in [*restored.paper_cards, *restored.pr_cards])
    coverage = restored.appendices.retrieval_coverage_summary
    for field in (
        "pr_window_days",
        "pr_historical_backfill_used",
        "paper_prefiltered_count",
        "pr_prefiltered_count",
        "merged_papers_count",
        "merged_prs_count",
    ):
        assert getattr(coverage, field) is None
    for item in [*restored.appendices.secondary_papers, *restored.appendices.secondary_prs]:
        assert item.triage_decision is item.impact is item.support is item.novelty is None


def test_v261_literal_contracts():
    assert get_args(SecondaryTriageDecision) == ("supplement", "related")
    assert get_args(MergedSourceType) == ("paper", "pr")


@pytest.mark.parametrize("source_type", ["paper", "pr"])
def test_v261_merged_companion_roundtrip_and_optional_defaults(source_type):
    snake = {
        "source_id": "companion",
        "source_type": source_type,
        "title": "Companion source",
        "url": "https://example.test/companion",
        "repository": "vllm-project/vllm",
        "number": 1,
        "relation_note": "This source refines the host scheduling mechanism.",
        "merged_into": "host",
    }
    camel = {
        "sourceId": "companion",
        "sourceType": source_type,
        "title": "Companion source",
        "url": "https://example.test/companion",
        "repository": "vllm-project/vllm",
        "number": 1,
        "relationNote": "This source refines the host scheduling mechanism.",
        "mergedInto": "host",
    }
    item = MergedCompanionItem.model_validate(snake)
    assert item.model_dump() == snake
    assert item.model_dump(mode="json", by_alias=True) == camel
    assert MergedCompanionItem.model_validate(camel) == item
    for payload in (snake, camel):
        assert MergedCompanionItem.model_validate_json(json.dumps(payload)) == item
    minimal = MergedCompanionItem.model_validate(
        {key: value for key, value in snake.items() if key not in {"url", "repository", "number"}}
    )
    assert minimal.url is minimal.repository is minimal.number is None


@pytest.mark.parametrize(
    "location, field, alias",
    [
        ("paper_cards", "merged_companions", "mergedCompanions"),
        ("pr_cards", "merged_companions", "mergedCompanions"),
        ("appendices", "merged_items", "mergedItems"),
    ],
)
def test_v261_nested_merged_lists_roundtrip(four_bucket_report, location, field, alias):
    report = four_bucket_report
    container = getattr(report, location)
    if isinstance(container, list):
        container = container[0]
    items = getattr(container, field)
    assert container.model_dump(by_alias=True)[alias] == [
        item.model_dump(by_alias=True) for item in items
    ]
    for by_alias in (False, True):
        assert type(container).model_validate(container.model_dump(by_alias=by_alias)) == container
        assert (
            type(container).model_validate_json(container.model_dump_json(by_alias=by_alias))
            == container
        )
        assert ResearchReportV2.model_validate(report.model_dump(by_alias=by_alias)) == report
    assert ResearchReportV2.model_validate(serialize_report_v2(report)) == report


@pytest.mark.parametrize("collection", ["paper_cards", "pr_cards"])
def test_v261_merged_lists_have_independent_defaults(mixed_report, collection):
    cards = getattr(mixed_report, collection)
    assert cards[0].merged_companions == cards[1].merged_companions == []
    assert cards[0].merged_companions is not cards[1].merged_companions
    first, second = ReportAppendices(), ReportAppendices()
    assert first.merged_items == second.merged_items == []
    assert first.merged_items is not second.merged_items


@pytest.mark.parametrize("collection", ["secondary_papers", "secondary_prs"])
@pytest.mark.parametrize("decision", [None, "supplement", "related"])
def test_v261_secondary_funnel_metadata_roundtrip(tiered_full_report, collection, decision):
    original = getattr(tiered_full_report.appendices, collection)[0]
    metadata = {
        "triage_decision": decision,
        "impact": "Reduces scheduling waits.",
        "support": "The source describes the admission policy.",
        "novelty": "Adds a complementary workload setting.",
    }
    item = type(original).model_validate(original.model_dump() | metadata)
    expected = {
        "triageDecision" if key == "triage_decision" else key: value
        for key, value in metadata.items()
    }
    encoded = item.model_dump(by_alias=True)
    assert {key: encoded[key] for key in expected} == expected
    for by_alias in (False, True):
        assert type(item).model_validate(item.model_dump(by_alias=by_alias)) == item
        assert type(item).model_validate_json(item.model_dump_json(by_alias=by_alias)) == item


@pytest.mark.parametrize(
    "field, alias, value",
    [
        ("pr_window_days", "prWindowDays", 7),
        ("pr_historical_backfill_used", "prHistoricalBackfillUsed", False),
        ("pr_historical_backfill_used", "prHistoricalBackfillUsed", True),
        ("paper_prefiltered_count", "paperPrefilteredCount", 0),
        ("pr_prefiltered_count", "prPrefilteredCount", 2),
        ("merged_papers_count", "mergedPapersCount", 3),
        ("merged_prs_count", "mergedPrsCount", 4),
    ],
)
def test_v261_coverage_fields_are_optional_and_roundtrip(field, alias, value):
    assert getattr(RetrievalCoverageSummary(), field) is None
    summary = RetrievalCoverageSummary.model_validate({field: value})
    assert summary.model_dump(by_alias=True)[alias] == value
    assert RetrievalCoverageSummary.model_validate({alias: value}) == summary
    for by_alias in (False, True):
        assert (
            RetrievalCoverageSummary.model_validate(summary.model_dump(by_alias=by_alias))
            == summary
        )
        assert (
            RetrievalCoverageSummary.model_validate_json(summary.model_dump_json(by_alias=by_alias))
            == summary
        )
    assert getattr(RetrievalCoverageSummary.model_validate({alias: None}), field) is None


@pytest.mark.parametrize(
    "field",
    [
        "pr_window_days",
        "paper_prefiltered_count",
        "pr_prefiltered_count",
        "merged_papers_count",
        "merged_prs_count",
    ],
)
@pytest.mark.parametrize("invalid", [-1, True, "1"])
def test_v261_coverage_counts_reject_invalid_values(field, invalid):
    with pytest.raises(ValidationError, match=field):
        RetrievalCoverageSummary.model_validate({field: invalid})
    minimum = 1 if field == "pr_window_days" else 0
    assert getattr(RetrievalCoverageSummary.model_validate({field: minimum}), field) == minimum


def test_v261_pr_window_rejects_zero_and_backfill_requires_boolean():
    with pytest.raises(ValidationError, match="pr_window_days"):
        RetrievalCoverageSummary(pr_window_days=0)
    for invalid in (-1, 0, 1, "false"):
        with pytest.raises(ValidationError, match="pr_historical_backfill_used"):
            RetrievalCoverageSummary(pr_historical_backfill_used=invalid)


@pytest.mark.parametrize("collection", ["secondary_papers", "secondary_prs"])
@pytest.mark.parametrize("invalid", ["include", "merge", "ledger", "unknown", 1])
def test_v261_secondary_triage_rejects_invalid_literals(tiered_full_report, collection, invalid):
    item = getattr(tiered_full_report.appendices, collection)[0]
    with pytest.raises(ValidationError, match="triage_decision"):
        type(item).model_validate(item.model_dump() | {"triage_decision": invalid})
    with pytest.raises(ValidationError, match="triageDecision"):
        type(item).model_validate(item.model_dump(by_alias=True) | {"triageDecision": invalid})


@pytest.mark.parametrize(
    "field, invalid",
    [
        ("source_type", "synthesis"),
        ("number", -1),
        ("number", 0),
        ("number", True),
        ("number", "1"),
    ],
)
def test_v261_merged_companion_rejects_invalid_fields(four_bucket_report, field, invalid):
    item = four_bucket_report.appendices.merged_items[0]
    with pytest.raises(ValidationError, match=field):
        MergedCompanionItem.model_validate(item.model_dump() | {field: invalid})


@pytest.mark.parametrize(
    "field", ["source_id", "source_type", "title", "relation_note", "merged_into"]
)
def test_v261_merged_companion_requires_identity_and_relation(four_bucket_report, field):
    payload = four_bucket_report.appendices.merged_items[0].model_dump()
    del payload[field]
    with pytest.raises(ValidationError, match="missing"):
        MergedCompanionItem.model_validate(payload)


def test_v261_merged_companion_forbids_extra_fields(four_bucket_report):
    payload = four_bucket_report.appendices.merged_items[0].model_dump()
    with pytest.raises(ValidationError, match="extra_forbidden"):
        MergedCompanionItem.model_validate(payload | {"unexpected": "field"})


@pytest.mark.parametrize("by_alias", [False, True])
@pytest.mark.parametrize("triage_key", ["triageDecision", "triage_decision"])
@pytest.mark.parametrize("merge_is_shell", [False, True])
def test_v261_four_buckets_pass_without_inflating_shell_ratio(
    four_bucket_report, by_alias, triage_key, merge_is_shell
):
    report = four_bucket_report
    original = report.model_dump()
    payload = report.model_dump(by_alias=by_alias)
    payload["prProgress"] = [
        report.pr_cards[0].to_legacy_pr_progress()
        | {
            "sourceId": "pr-merged",
            "relevance": "direct",
            "status": "metadata_only" if merge_is_shell else "reviewed",
            triage_key: "merge",
        }
    ]
    gate = evaluate_delivery_gate(payload)
    assert gate.passed and gate.failures == []
    assert gate == evaluate_delivery_gate(report)
    assert len(gate.checks) == 8 and gate.route_count == 2
    assert gate.shell_pr_ratio == 0.0
    shell_check = next(
        check for check in gate.checks if check.name == "shell_pr_ratio_within_limit"
    )
    assert "0/2 placeholder PR cards" in shell_check.detail
    assert report.model_dump() == original


@pytest.mark.parametrize("storage", ["both", "cards", "appendix"])
@pytest.mark.parametrize("declared_count", [None, 0, 1])
def test_v261_merged_sources_count_once_from_cards_or_appendix(
    four_bucket_report, storage, declared_count
):
    report = four_bucket_report
    if storage == "cards":
        report.appendices.merged_items = []
    elif storage == "appendix":
        for card in [*report.paper_cards, *report.pr_cards]:
            card.merged_companions = []
    coverage = report.appendices.retrieval_coverage_summary
    coverage.merged_papers_count = coverage.merged_prs_count = declared_count
    assert evaluate_delivery_gate(report).passed


@pytest.mark.parametrize("location", ["appendix", "paper_card", "pr_card"])
def test_v261_dangling_merge_hosts_fail(four_bucket_report, location):
    _v261_merged_items(four_bucket_report, location)[0].merged_into = "missing-core"
    check = _v26_coverage_check(four_bucket_report)
    assert not check.passed and "missing core cards" in check.detail
    assert "exhaustive_coverage_complete" in evaluate_delivery_gate(four_bucket_report).failures


@pytest.mark.parametrize("collection", ["paper_cards", "pr_cards"])
def test_v261_companions_must_name_their_actual_host(four_bucket_report, collection):
    card = getattr(four_bucket_report, collection)[0]
    card.merged_companions[0].merged_into = four_bucket_report.paper_cards[1].paper_id
    check = _v26_coverage_check(four_bucket_report)
    assert not check.passed and "must name their host card" in check.detail


@pytest.mark.parametrize("location", ["appendix", "paper_card", "pr_card"])
@pytest.mark.parametrize("relation_note", ["", " ", "TBD", "placeholder relation", "---"])
def test_v261_merge_relations_must_be_substantive(four_bucket_report, location, relation_note):
    _v261_merged_items(four_bucket_report, location)[0].relation_note = relation_note
    check = _v26_coverage_check(four_bucket_report)
    assert not check.passed and "substantive relation notes" in check.detail


@pytest.mark.parametrize("location", ["appendix", "paper_card", "pr_card"])
@pytest.mark.parametrize(
    "bucket",
    ["core_paper", "core_pr", "secondary_paper", "secondary_pr", "excluded_paper", "excluded_pr"],
)
def test_v261_merged_ids_must_be_disjoint_from_other_buckets(four_bucket_report, location, bucket):
    report = four_bucket_report
    source_id = {
        "core_paper": report.paper_cards[0].paper_id,
        "core_pr": report.pr_cards[0].pr_id,
        "secondary_paper": report.appendices.secondary_papers[0].paper_id,
        "secondary_pr": report.appendices.secondary_prs[0].pr_id,
        "excluded_paper": report.appendices.excluded_papers[0].source_id,
        "excluded_pr": report.appendices.excluded_prs[0].source_id,
    }[bucket]
    _v261_merged_items(report, location)[0].source_id = source_id
    check = _v26_coverage_check(report)
    assert not check.passed and "must be disjoint" in check.detail


@pytest.mark.parametrize("location", ["appendix", "paper_card", "pr_card"])
def test_v261_merged_lists_reject_internal_duplicates(four_bucket_report, location):
    items = _v261_merged_items(four_bucket_report, location)
    items.append(items[0].model_copy(deep=True))
    check = _v26_coverage_check(four_bucket_report)
    assert not check.passed and "duplicate" in check.detail


@pytest.mark.parametrize("field", ["merged_papers_count", "merged_prs_count"])
def test_v261_declared_merge_totals_require_enough_unique_sources(four_bucket_report, field):
    # Each source appears twice, once on its host and once in the appendix.
    setattr(four_bucket_report.appendices.retrieval_coverage_summary, field, 2)
    check = _v26_coverage_check(four_bucket_report)
    assert not check.passed and "declared merged coverage is incomplete" in check.detail


@pytest.mark.parametrize("item_count", [1, 50])
def test_v261_merge_and_ledger_never_dilute_shell_ratio_or_require_routes(
    four_bucket_report, item_count
):
    report = four_bucket_report
    report.pr_cards[0].is_placeholder = True
    template = report.appendices.merged_items[1]
    merged_prs = [
        template.model_copy(update={"source_id": f"merged-pr-{index}"}, deep=True)
        for index in range(item_count)
    ]
    report.pr_cards[0].merged_companions = [item.model_copy(deep=True) for item in merged_prs]
    report.appendices.merged_items = [report.appendices.merged_items[0], *merged_prs]
    excluded = report.appendices.excluded_prs[0]
    report.appendices.excluded_prs = [
        excluded.model_copy(update={"source_id": f"ledger-pr-{index}"}, deep=True)
        for index in range(item_count)
    ]
    coverage = report.appendices.retrieval_coverage_summary
    coverage.merged_prs_count = coverage.excluded_prs_count = item_count
    coverage.pr_prefiltered_count = item_count
    coverage.pr_candidates_total = 3 + 2 * item_count
    gate = evaluate_delivery_gate(report)
    assert gate.shell_pr_ratio == 0.5
    assert gate.failures == ["shell_pr_ratio_within_limit"]
    assert _v26_coverage_check(report).passed


def test_v261_funnel_identifiers_are_exempt_from_prose_checks():
    assert not audit_prose_cleanliness(
        {
            key: "> Code metadata B003 |---|"
            for key in (
                "source_id",
                "sourceId",
                "merged_into",
                "mergedInto",
                "triage_decision",
                "triageDecision",
            )
        }
    )


@pytest.mark.parametrize(
    "target, field",
    [
        ("paper_problem", "impact"),
        ("merged_item", "relation_note"),
        ("secondary_paper", "impact"),
        ("secondary_paper", "support"),
        ("secondary_paper", "novelty"),
        ("secondary_pr", "impact"),
        ("secondary_pr", "support"),
        ("secondary_pr", "novelty"),
    ],
)
def test_v261_narrative_funnel_fields_remain_prose_checked(four_bucket_report, target, field):
    report = four_bucket_report
    item = {
        "paper_problem": report.paper_cards[0].problem,
        "merged_item": report.appendices.merged_items[0],
        "secondary_paper": report.appendices.secondary_papers[0],
        "secondary_pr": report.appendices.secondary_prs[0],
    }[target]
    setattr(item, field, "> Raw quote dump.")
    for by_alias in (False, True):
        payload = report.model_dump(by_alias=by_alias)
        assert audit_prose_cleanliness(payload)
        assert "prose_cleanliness" in evaluate_delivery_gate(payload).failures
