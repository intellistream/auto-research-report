"""Offline HTML/PDF regressions for V2 reports and the legacy reader."""

import json
import os
import re
from copy import deepcopy
from html import escape, unescape
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree.ElementTree import Element, SubElement

import pytest

from sage_vllm_daily.topics.pdf import DEFAULT_CJK_FONT_PATHS, render_pdf, resolve_cjk_font
from sage_vllm_daily.topics.report_schema import (
    ResearchReportV2,
    apply_v2_to_legacy_report,
    evaluate_delivery_gate,
    serialize_report_v2,
)
from sage_vllm_daily.topics.reports import (
    _compact_excerpt,
    _is_v2_payload,
    _normalize_v2,
    _v2_context,
    _v2_is_v25_overview,
    _v2_pr_hardware_label,
    extract_v2_report,
    html_report,
    is_v2_report,
    reader_inventory_reason,
    reader_paper_coverage,
    reader_paper_details,
    reader_pr_coverage,
    reader_pr_entries,
    reader_pr_groups,
    sanitize_evidence_quote,
    sanitize_prose,
)

CHAPTERS = (
    ("exec-summary", "核心结论与一页决策速览"),
    ("background-taxonomy", "问题背景与技术路线分类体系"),
    ("route-chapters", "分技术路线深度解析"),
    ("engineering-roadmap", "vLLM 与 Ascend 工程落地路线图与开放缺口"),
    ("appendices", "可折叠附录与溯源目录"),
)
ASCEND_BADGES = (
    ("ascend_native", "原生支持", "green"),
    ("ascend_pr_available", "已有昇腾 PR", "green"),
    ("portable_framework", "框架通用·可迁移", "blue"),
    ("cuda_specific_needs_port", "CUDA 绑定·需移植", "orange"),
    ("unverified", "待验证", "gray"),
)
CHECK_LABELS = {
    "direct_answer_present": "直接回答与速查表完整",
    "route_chapters_coverage": "技术路线与来源绑定完整",
    "anti_pseudo_taxonomy": "反伪分类体系检查",
    "shell_pr_ratio_within_limit": "空壳 PR 比例上限",
    "fulltext_paper_depth": "全文精读论文深度",
    "prose_cleanliness": "正文洁净度（无断表/无内码）",
    "ascend_coverage_when_requested": "Ascend 适用性分析覆盖",
}
PAPER_FIELDS = (
    "场景",
    "已有 Gap",
    "影响",
    "Key idea",
    "具体 Design",
    "性能结果",
    "实验条件",
    "适用限制",
)
PR_FIELDS = ("性能与验证结果", "实验条件", "适用限制", "Ascend 适用性依据")
SHELL_TITLE = "SHELL-PLACEHOLDER-ONLY-IN-ARCHIVE"
CLEAN_QUOTE = "固定请求序列下，分块调度缩短了 decode 等待；该结论仅适用于文中测试配置。"
LONG_QUOTE = " ".join(
    f"Measured case {index} uses a fixed arrival trace and reports only synthetic benchmark data."
    for index in range(8)
)
BROKEN_TABLE = "| B | tokens | CuTe DSL |\n| --- | --- |\n| B003鈥揃004 | 128 | fused |"
RAW_ABSTRACT = (
    "An unread abstract about continuous batching and Ascend benchmark conditions. " * 20
)[:900]
LEGACY_ABSTRACT = (
    "Unreviewed English abstract covering prefill decode scheduling and KV transfers. " * 30
)[:1500]
ROUND2_ABSTRACT = " ".join(
    f"Abstract sentence {index} describes a measured scheduling workload with fixed arrival times."
    for index in range(30)
)[:1600]
MACHINE_BLOCK_ID = "arxiv:2401.09670:html:b002"


class HTMLTree(HTMLParser):
    """Use only the stdlib to check real nesting, attributes and visible text."""

    def __init__(self, document):
        super().__init__(convert_charrefs=True)
        self.root = Element("document")
        self.stack = [self.root]
        self.feed(document)
        self.close()
        assert len(self.stack) == 1

    def handle_starttag(self, tag, attrs):
        node = SubElement(self.stack[-1], tag, {key: value or "" for key, value in attrs})
        if tag not in {"meta", "br", "hr", "link", "img", "input", "wbr"}:
            self.stack.append(node)

    def handle_endtag(self, tag):
        assert self.stack[-1].tag == tag
        self.stack.pop()

    def handle_data(self, data):
        node = self.stack[-1]
        if len(node):
            node[-1].tail = (node[-1].tail or "") + data
        else:
            node.text = (node.text or "") + data


def visible(node):
    assert node is not None
    return "".join(node.itertext())


def compact(text):
    """Ignore line wrapping inserted by a PDF text extractor."""
    return re.sub(r"\s+", "", text)


def assert_balanced_brackets(text):
    for opener, closer in (("（", "）"), ("(", ")"), ("【", "】"), ("[", "]")):
        assert text.count(opener) == text.count(closer), (opener, closer, text)


@pytest.mark.parametrize("limit", [-5, 0])
def test_compact_excerpt_nonpositive_limits_are_empty(limit):
    assert _compact_excerpt("（说明）", limit) == ""


@pytest.mark.parametrize("text", ["", "完整（说明）与[标记]", "未闭合（但无需截断"])
def test_compact_excerpt_short_text_is_unchanged(text):
    assert _compact_excerpt(text, len(text)) == text
    assert _compact_excerpt(text, len(text) + 5) == text


@pytest.mark.parametrize("opener,closer", [("（", "）"), ("(", ")"), ("【", "】"), ("[", "]")])
def test_compact_excerpt_backtracks_before_trailing_brackets(opener, closer):
    prefix = "直接降低高负载下 decode 验证开销"
    text = prefix + "， " + opener + "有效批大小" + "持续增加" * 20 + closer
    limit = len(prefix) + 9
    result = _compact_excerpt(text, limit)
    assert result == prefix + "…"
    assert len(result) <= limit
    assert_balanced_brackets(result)


@pytest.mark.parametrize(
    "prefix,fragment,suffix",
    [
        ("动态投机解码直接降低高负载下 decode 验证开销", "（有效批大小", "持续增加" * 20 + "）"),
        (
            "The experiments used two DGX-A100 servers",
            " (Microsoft Azure",
            ", 2024b) and a fixed workload with detailed hardware measurements.",
        ),
    ],
)
def test_compact_excerpt_backtracks_round8_parenthetical_fragments(prefix, fragment, suffix):
    limit = len(prefix + fragment) + 1
    result = _compact_excerpt(prefix + fragment + suffix, limit)
    assert result == prefix + "…"
    assert len(result) <= limit
    assert_balanced_brackets(result)


@pytest.mark.parametrize("prefix", ["", "A"])
@pytest.mark.parametrize("opener,closer", [("（", "）"), ("(", ")"), ("【", "】"), ("[", "]")])
def test_compact_excerpt_closes_leading_or_early_brackets(prefix, opener, closer):
    text = prefix + opener + "非常长的说明内容" * 20 + closer
    result = _compact_excerpt(text, 24)
    assert result.startswith(prefix + opener + "非常长")
    assert result.endswith("…" + closer)
    assert 12 <= len(result) <= 24
    assert opener + "…" + closer not in result
    assert_balanced_brackets(result)


@pytest.mark.parametrize("inner_open,inner_close", [("（", "）"), ("[", "]")])
def test_compact_excerpt_drops_trailing_inner_bracket_and_closes_outer(inner_open, inner_close):
    prefix = "前缀（外层说明，" + "补充信息" * 4
    text = prefix + inner_open + "内层很长很长" * 20 + inner_close + "）"
    limit = len(prefix) + 7
    result = _compact_excerpt(text, limit)
    assert result == prefix + "…）"
    assert len(result) <= limit
    assert_balanced_brackets(result)


@pytest.mark.parametrize("openers,closers", [("（（", "））"), ("（[", "]）"), ("[【(", ")】]")])
def test_compact_excerpt_closes_nested_early_brackets_in_lifo_order(openers, closers):
    result = _compact_excerpt(openers + "非常长的说明内容" * 20 + closers, 24)
    assert result.startswith(openers + "非常长")
    assert result.endswith("…" + closers)
    assert 12 <= len(result) <= 24
    assert_balanced_brackets(result)


def test_compact_excerpt_matches_nearest_opener_of_the_same_type():
    text = "[（" + "说明" * 4 + "]" + "更多内容" * 20 + "）"
    result = _compact_excerpt(text, 18)
    assert result.startswith("[（" + "说明" * 4 + "]")
    assert result.endswith("…）")
    assert len(result) <= 18
    assert_balanced_brackets(result)


def test_compact_excerpt_ignores_stray_closing_brackets():
    result = _compact_excerpt(")（" + "说明内容" * 20 + "）", 16)
    assert result.startswith(")（说明")
    assert result.endswith("…）")
    assert result.count("（") == result.count("）") == 1
    assert len(result) <= 16


@pytest.mark.parametrize("opener,closer", [("（", "）"), ("(", ")"), ("【", "】"), ("[", "]")])
def test_compact_excerpt_preserves_closed_brackets_before_a_later_fragment(opener, closer):
    prefix = "已有说明（完整内容）和标记[已核验]，后续结论清晰"
    text = prefix + opener + "额外说明内容" * 20 + closer
    limit = len(prefix) + 10
    result = _compact_excerpt(text, limit)
    assert result == prefix + "…"
    assert len(result) <= limit
    assert_balanced_brackets(result)


@pytest.mark.parametrize("limit", [1, 2, 3, 4])
@pytest.mark.parametrize(
    "text",
    [
        "（非常长的说明）",
        "(very long explanation)",
        "【非常长的说明】",
        "[very long explanation]",
        "（[【(非常长的嵌套说明)】]）",
        "（（（（说明））））",
        "前缀（非常长的说明）",
        "（，说明很长）",
        "（说）后续内容很长",
    ],
)
def test_compact_excerpt_tiny_limits_never_leave_unclosed_or_empty_brackets(text, limit):
    result = _compact_excerpt(text, limit)
    assert len(result) <= limit
    assert_balanced_brackets(result)
    for opener, closer in (("（", "）"), ("(", ")"), ("【", "】"), ("[", "]")):
        assert opener + "…" + closer not in result


def test_compact_excerpt_keeps_latin_word_boundary_backtrack():
    prefix = "A measured baseline reports throughput improvements"
    result = _compact_excerpt(
        prefix + " benchmarking results under fixed arrivals.", len(prefix) + 6
    )
    assert result == prefix + "…"


@pytest.mark.parametrize("punctuation", [" ,;，；、:-", "："])
def test_compact_excerpt_strips_trailing_punctuation_before_ellipsis(punctuation):
    prefix = "保留完整且有意义的说明内容"
    result = _compact_excerpt(prefix + punctuation + "后续内容" * 10, len(prefix + punctuation) + 1)
    assert result == prefix + "…"


def input_shapes(report):
    projected = apply_v2_to_legacy_report({"title": report.query}, report)
    # Compare shapes with identical metadata; review-status precedence is tested separately.
    projected.pop("synthesisStatus", None)
    return [
        report,
        serialize_report_v2(report),
        projected,
        {"title": report.query, "reportV2": serialize_report_v2(report)},
        report.model_dump(mode="json"),
    ]


@pytest.fixture(scope="module")
def rich_report():
    """Synthetic domain examples, deliberately including dirty provenance and a shell."""
    routes = [
        {"route_id": "chunked", "title": "分块预填充与连续批处理", "paper_ids": [], "pr_ids": []},
        {"route_id": "disaggregated", "title": "预填充与解码分离", "paper_ids": [], "pr_ids": []},
        {"route_id": "fused", "title": "融合执行与算子重叠", "paper_ids": [], "pr_ids": []},
    ]
    papers, prs, matrix = [], [], []
    for index, name in enumerate(
        (
            "Sarathi-style scheduling",
            "DistServe-style execution",
            "POD-style overlap",
            "Continuous batching survey",
        )
    ):
        route = routes[index % 3]
        paper_id = f"paper-{index}"
        papers.append(
            {
                "paper_id": paper_id,
                "arxiv_id": f"2611.{index + 100:05d}",
                "title": name,
                "venue_or_year": "Synthetic benchmark / 2026",
                "citation_count": index * 7,
                "authors": ["Fixture Author", "Benchmark Author"],
                "read_depth": "abstract_only" if index == 3 else "fulltext",
                "route_id": route["route_id"],
                "vllm_relation": "比较 vLLM 的 token budget 与 continuous batching 调度路径。",
                "ascend_relevance": "需在 Ascend NPU 上分别测量调度与算子收益。",
                "problem": {
                    "scenario": "混合 prefill/decode 请求同时到达，参考 B100 GPU / B200 GPUs / B300 accelerators。",
                    "existing_gap": "长 prefill 占用批次，decode 请求需要等待资源。",
                    "impact": "尾时延上升并降低稳定到达率下的吞吐。",
                },
                "method": {
                    "key_idea": f"路线 {index + 1} 分离等待时间与执行开销。",
                    "concrete_design": "固定 token budget，逐步扫描 chunk size 并记录调度时间。",
                },
                "effects_and_limits": {
                    "performance_summary": "合成负载下等待时间下降约 12%，不能外推为端到端吞吐提升。",
                    "experimental_conditions": "同一模型、相同请求序列、固定到达率与输入输出长度。",
                    "limitations": "未验证跨 NPU 型号和多机 KV 传输的稳定性。",
                },
                "evidence_refs": [
                    {
                        "ref_id": f"paper-ref-{index}",
                        "source_id": paper_id,
                        "section": "4. Evaluation",
                        "quote_excerpt": LONG_QUOTE if index == 0 else CLEAN_QUOTE,
                        "metrics": ["decode wait -12%"] if index == 0 else [],
                        "block_id": "B003" if index == 0 else None,
                    }
                ],
            }
        )
        route["paper_ids"].append(paper_id)
    statuses = ("merged_core", "merged_recent", "open_pr", "rfc_or_draft")
    for index, state in enumerate(statuses):
        route = routes[index % 3]
        pr_id = f"pr-{index}"
        prs.append(
            {
                "pr_id": pr_id,
                "repository": "vllm-project/vllm",
                "number": 31000 + index,
                "title": f"Continuous batching benchmark change {index}",
                "state": "merged" if index < 2 else "open",
                "merged_at": "2026-11-23T08:00:00Z" if index < 2 else None,
                "problem": "混合批次内的 prefill 会延长 decode 的排队时间。",
                "optimization": "按 token budget 限制预填充块并独立记录 decode 等待。",
                "effects_and_limits": {
                    "result_summary": "固定测试序列验证了调度行为；性能收益仍需跨设备复测。",
                    "experimental_conditions": "固定模型、batch size、输入输出长度与请求到达率。",
                    "limitations": "当前数据不能代表所有 Ascend 型号的吞吐表现。",
                },
                "vllm_status": state,
                "ascend_applicability": ASCEND_BADGES[index][0],
                "ascend_evidence": "已有调度接口映射；CUDA 专属内核仍需要独立移植验证。",
                "hardware_dependency": "NPU 算子支持与 KV 传输带宽。",
                "route_id": route["route_id"],
                "evidence_refs": [
                    {
                        "ref_id": f"pr-ref-{index}",
                        "source_id": pr_id,
                        "section": "Benchmark conditions",
                        "quote_excerpt": CLEAN_QUOTE,
                        "metrics": [],
                    }
                ],
            }
        )
        route["pr_ids"].append(pr_id)
    shell = deepcopy(prs[-1])
    shell.update(
        pr_id="pr-shell",
        number=31999,
        title=SHELL_TITLE,
        problem="原有问题待核查",
        optimization="当前保留 PR 原始标题与作者说明",
        ascend_applicability="unverified",
        evidence_refs=[],
    )
    prs.append(shell)
    routes[0]["pr_ids"].append("pr-shell")
    for index, (applicability, _, _) in enumerate(ASCEND_BADGES):
        route = routes[index % 3]
        matrix.append(
            {
                "route_id": route["route_id"],
                "route_name": route["title"],
                "method_name": f"调度方案 {index + 1}",
                "source_type": "paper_and_pr",
                "source_ids": [route["paper_ids"][0], route["pr_ids"][0]],
                "vllm_status": statuses[index % 4],
                "ascend_applicability": applicability,
                "key_gain": "固定负载下降低 decode 等待。",
                "limitation": "受算子、通信与设备条件约束。",
            }
        )
    for route in routes:
        route.update(
            bottleneck_solved="控制混合批次中的资源竞争与调度开销。",
            comparative_narrative="论文机制与工程实现应分别验证，证据见 [paper-ref-0] 和 [pr-ref-0]。",
            tradeoff_summary="decode 等待下降可能引入更多调度和 KV 传输开销。",
            vllm_ascend_summary="框架调度可迁移，Ascend 性能需要固定负载复测。",
        )
    roadmap = {}
    for index, key in enumerate(
        ("ready_for_ascend", "needs_porting_or_validation", "hardware_blocked", "open_gaps")
    ):
        route = routes[index % 3]
        roadmap[key] = [
            {
                "title": f"工程行动 {index + 1}",
                "route_id": route["route_id"],
                "source_ids": [route["paper_ids"][0], route["pr_ids"][0]],
                "rationale": "调度路径与设备执行能力需要分别评估。",
                "action_or_blocker": "固定到达率和模型，测量 decode wait、TTFT 与吞吐。",
            }
        ]
    report = ResearchReportV2(
        query="Mixed prefill/decode continuous batching：vLLM 与 Ascend 基准调研",
        query_plan={
            "academic_classic_queries": ["chunked prefill", "disaggregated serving"],
            "ascend_queries": ["vllm ascend continuous batching"],
            "requires_ascend_analysis": True,
            "target_hardware": ["Ascend NPU"],
        },
        executive_summary={
            "direct_answer": "优先验证分块调度，再比较分离执行与融合算子。\n主要包括以下三点：",
            "key_takeaways": [
                "调度收益必须附带请求分布。",
                "Ascend 可迁移性不等于性能已经验证。",
                "分别报告排队与执行时间。",
            ],
            "decision_matrix": matrix,
        },
        background_and_taxonomy={
            "problem_framing": "同时降低 decode 等待与 mixed batch 开销。",
            "bottleneck_analysis": "prefill 消耗算力，decode 更受带宽与调度时间影响。",
            "taxonomy_overview": [
                {
                    "route_id": route["route_id"],
                    "name": route["title"],
                    "core_mechanism": route["title"],
                    "problem_addressed": "prefill/decode 资源竞争。",
                    "tradeoff": "等待时间、通信成本与算子效率之间的权衡。",
                    "source_ids": [route["paper_ids"][0], route["pr_ids"][0]],
                }
                for route in routes
            ],
        },
        route_chapters=routes,
        paper_cards=papers,
        pr_cards=prs,
        engineering_roadmap=roadmap,
        appendices={
            "unread_paper_index": [
                {
                    "paper_id": f"unread-{index}",
                    "arxiv_id": f"2501.{index + 200:05d}",
                    "title": f"Background batching candidate {index}",
                    "venue_or_year": "2025 / preprint",
                    "citation_count": index,
                    "period": "background",
                    "one_line_note": RAW_ABSTRACT
                    if index == 0
                    else "背景线索，需阅读全文后比较调度边界。",
                }
                for index in range(12)
            ],
            "evidence_catalog": [
                {
                    "ref_id": "clean-ref",
                    "source_id": "paper-1",
                    "section": "Conclusion",
                    "quote_excerpt": CLEAN_QUOTE,
                },
                {
                    "ref_id": "dirty-ref",
                    "source_id": "paper-0",
                    "section": "Broken table",
                    "quote_excerpt": BROKEN_TABLE,
                },
            ],
            "retrieval_coverage_summary": {
                "academic_classic_fetched": 12,
                "academic_recent_fetched": 4,
                "vllm_historical_fetched": 2,
                "vllm_recent_fetched": 3,
                "ascend_fetched": 4,
                "daily_corpus_hits": 6,
                "fulltext_read_count": 3,
                "notes": ["补查记录见各次查询回执。", "补查记录见各次查询回执。"],
            },
        },
    )
    # This illustrative fixture explicitly allows one archived shell out of five PRs.
    report.delivery_gate = evaluate_delivery_gate(report, max_shell_pr_ratio=0.25)
    assert report.delivery_gate.passed
    return report


@pytest.fixture(scope="module")
def full_scale_report(rich_report):
    """A complete four-route report with six fulltext cards and eight substantive PRs."""
    data = rich_report.model_dump(mode="json")
    routes = data["route_chapters"]
    routes.append(
        dict(
            routes[0],
            route_id="kv-transfer",
            title="KV 缓存管理与异步传输",
            paper_ids=[],
            pr_ids=[],
        )
    )
    papers, prs = [], []
    for index in range(6):
        paper = deepcopy(data["paper_cards"][index % 3])
        paper.update(
            paper_id=f"scale-paper-{index}",
            arxiv_id=f"2611.{index + 500:05d}",
            title=f"Full-scale {paper['title']} {index + 1}",
            read_depth="fulltext",
            route_id=routes[index % 4]["route_id"],
        )
        paper["evidence_refs"][0].update(
            ref_id=f"scale-paper-ref-{index}", source_id=paper["paper_id"]
        )
        papers.append(paper)
    for index in range(8):
        pr = deepcopy(data["pr_cards"][index % 4])
        pr.update(
            pr_id=f"scale-pr-{index}",
            number=32000 + index,
            title=f"Full-scale scheduler implementation {index + 1}",
            route_id=routes[index % 4]["route_id"],
            ascend_applicability=ASCEND_BADGES[index % 5][0],
        )
        pr["evidence_refs"][0].update(ref_id=f"scale-pr-ref-{index}", source_id=pr["pr_id"])
        prs.append(pr)
    for index, route in enumerate(routes):
        route.update(
            paper_ids=[
                paper["paper_id"] for paper in papers if paper["route_id"] == route["route_id"]
            ],
            pr_ids=[pr["pr_id"] for pr in prs if pr["route_id"] == route["route_id"]],
            comparative_narrative=(
                f"比较论文机制与工程实现，证据见 [scale-paper-ref-{index}] 和 [scale-pr-ref-{index}]。"
            ),
        )
    data["paper_cards"], data["pr_cards"] = papers, prs
    data["executive_summary"]["direct_answer"] = (
        "分别比较分块调度、分离执行、算子融合与 KV 缓存传输，在相同负载下验证 Ascend 适用性。"
    )
    matrix_template = data["executive_summary"]["decision_matrix"][0]
    taxonomy_template = data["background_and_taxonomy"]["taxonomy_overview"][0]
    data["executive_summary"]["decision_matrix"] = [
        dict(
            matrix_template,
            route_id=route["route_id"],
            route_name=route["title"],
            method_name=f"规模测试方案 {index + 1}",
            source_ids=[route["paper_ids"][0], route["pr_ids"][0]],
            ascend_applicability=ASCEND_BADGES[index][0],
        )
        for index, route in enumerate(routes)
    ]
    data["background_and_taxonomy"]["taxonomy_overview"] = [
        dict(
            taxonomy_template,
            route_id=route["route_id"],
            name=route["title"],
            core_mechanism=route["title"],
            source_ids=[route["paper_ids"][0], route["pr_ids"][0]],
        )
        for route in routes
    ]
    for route, items in zip(routes, data["engineering_roadmap"].values(), strict=True):
        items[0].update(
            route_id=route["route_id"], source_ids=[route["paper_ids"][0], route["pr_ids"][0]]
        )
    unread_template = data["appendices"]["unread_paper_index"][0]
    data["appendices"]["unread_paper_index"] = [
        dict(
            unread_template,
            paper_id=f"scale-unread-{index}",
            arxiv_id=f"2501.{index + 700:05d}",
            title=f"Full-scale unread candidate {index + 1}",
        )
        for index in range(15)
    ]
    data["appendices"]["evidence_catalog"] = []
    data["appendices"]["retrieval_coverage_summary"].update(
        academic_classic_fetched=15,
        academic_recent_fetched=6,
        vllm_historical_fetched=4,
        vllm_recent_fetched=4,
        fulltext_read_count=6,
    )
    report = ResearchReportV2.model_validate(data)
    report.delivery_gate = evaluate_delivery_gate(report, min_routes=4, min_fulltext_papers=6)
    assert report.delivery_gate.passed
    return report


@pytest.fixture(scope="module")
def large_appendix_report(full_scale_report):
    """Six papers, eight core PRs and the Round 3 appendix workload, all offline."""
    report = serialize_report_v2(full_scale_report)
    cards = [*report["paperCards"], *report["prCards"]]
    templates = [deepcopy(card["evidenceRefs"][0]) for card in cards]
    for card in cards:
        card["evidenceRefs"] = []
    catalog = []
    for index in range(46):
        card = cards[index % len(cards)]
        ref = dict(
            templates[index % len(cards)],
            refId=templates[index]["refId"] if index < len(cards) else f"budget-ref-{index}",
            sourceId=card.get("paperId") or card["prId"],
            quoteExcerpt=f"Measured workload {index:02d}: {LONG_QUOTE}"[:240],
            metrics=["decode wait -12%", "rate 8/s"] if index % 2 == 0 else [],
        )
        card["evidenceRefs"].append(ref)
        catalog.append(ref)
    report["appendices"]["evidenceCatalog"] = catalog
    unread = report["appendices"]["unreadPaperIndex"][:11]
    for index, item in enumerate(unread):
        item["oneLineNote"] = (
            " ".join(f"候选边界 {step} 需要阅读全文后核对调度条件" for step in range(12))[:200]
            if index == 0
            else "候选相关性需阅读全文后复核。"
        )
    report["appendices"]["unreadPaperIndex"] = unread
    report["pendingPrAppendix"] = [
        {
            "id": f"budget-archive-{index}",
            "repo": "vllm-project/vllm",
            "number": 43000 + index,
            "title": f"Archived scheduler candidate {index}",
            "state": "open",
            "relevance": "related",
            "reason": " ".join(
                f"条件 {step}：仅作为接口背景，尚需固定模型与到达率复测" for step in range(12)
            )[:200],
        }
        for index in range(37)
    ]
    report["deliveryGate"]["checks"] = [
        {"name": name, "passed": True, "detail": "离线合成用例的来源与负载条件完整。"}
        for name in [*CHECK_LABELS, "offline_source_coverage"]
    ]
    return report


@pytest.fixture
def v2(rich_report):
    return rich_report.model_copy(deep=True)


@pytest.fixture(scope="module")
def cjk_font():
    pytest.importorskip("reportlab")
    try:
        path = resolve_cjk_font()
    except Exception as exc:
        pytest.skip(f"A CJK TrueType font loadable by ReportLab is required: {exc}")
    if path is None:
        pytest.skip("A CJK TrueType font is required for PDF rendering")
    return path


@pytest.fixture
def font_registration(monkeypatch):
    ttfonts = pytest.importorskip("reportlab.pdfbase.ttfonts")
    pdfmetrics = pytest.importorskip("reportlab.pdfbase.pdfmetrics")
    constructor, register = Mock(), Mock()
    monkeypatch.setattr(ttfonts, "TTFont", constructor)
    monkeypatch.setattr(pdfmetrics, "registerFont", register)
    return constructor, register


@pytest.fixture
def capture_pdf(monkeypatch, tmp_path, cjk_font):
    from reportlab.platypus import BaseDocTemplate, SimpleDocTemplate

    def capture(report):
        result = []

        def build(self, story, *args, **kwargs):
            result.extend(story)

        monkeypatch.setattr(BaseDocTemplate, "build", build)
        monkeypatch.setattr(SimpleDocTemplate, "build", build)
        render_pdf(report, tmp_path / "captured.pdf", font_path=cjk_font)
        paragraphs = []

        def walk(item):
            if isinstance(item, (list, tuple)):
                for child in item:
                    walk(child)
            elif hasattr(item, "_cellvalues"):
                walk(item._cellvalues)
            elif hasattr(item, "text"):
                paragraphs.append(item.text)

        walk(result)
        return result, paragraphs

    return capture


@pytest.fixture(scope="module")
def v2_pdf(rich_report, tmp_path_factory, cjk_font):
    reader_class = pytest.importorskip("pypdf").PdfReader
    path = tmp_path_factory.mktemp("v2-rendering") / "sample.pdf"
    before = rich_report.model_dump(mode="json")
    assert render_pdf(rich_report, path, font_path=cjk_font) == path
    assert rich_report.model_dump(mode="json") == before
    reader = reader_class(path)
    return path, reader, "\n".join(page.extract_text() for page in reader.pages)


def test_fixture_covers_sources_states_and_gate(rich_report):
    assert len(rich_report.route_chapters) == 3
    assert len(rich_report.paper_cards) == 4
    assert {card.read_depth for card in rich_report.paper_cards} == {"fulltext", "abstract_only"}
    assert {card.vllm_status for card in rich_report.pr_cards} == {
        "merged_core",
        "merged_recent",
        "open_pr",
        "rfc_or_draft",
    }
    assert {card.ascend_applicability for card in rich_report.pr_cards} == {
        row[0] for row in ASCEND_BADGES
    }
    assert rich_report.pr_cards[-1].is_placeholder
    assert len(rich_report.appendices.unread_paper_index) == 12 and len(RAW_ABSTRACT) == 900
    assert rich_report.delivery_gate.fulltext_paper_count == 3
    assert rich_report.delivery_gate.route_count == 3
    assert rich_report.delivery_gate.shell_pr_ratio == 0.2
    assert evaluate_delivery_gate(rich_report).failures == ["shell_pr_ratio_within_limit"]


def test_full_scale_v2_html_keeps_every_route_card_badge_and_unread_paper(full_scale_report):
    before = full_scale_report.model_dump(mode="json")
    document = html_report(full_scale_report)
    tree = HTMLTree(document).root
    assert tree.find("html/head") is not None and tree.find("html/body") is not None
    assert not tree.findall(".//script") and not re.search(r"<script\b", document, re.I)
    chapter = tree.find(".//section[@id='route-chapters']")
    assert len(chapter.findall("section[@class='route']")) == 4
    assert len(chapter.findall(".//article[@class='reading-card paper-card']")) == 6
    assert len(chapter.findall(".//article[@class='reading-card pr-card']")) == 8
    assert full_scale_report.delivery_gate.fulltext_paper_count == 6
    for route in full_scale_report.route_chapters:
        section = chapter.find(f"section[@id='route-{route.route_id}']")
        assert route.title in visible(section.find("header/h3"))
        for paper in full_scale_report.paper_cards:
            if paper.route_id == route.route_id:
                assert visible(section).count(paper.title) == 1 and paper.read_depth == "fulltext"
        for pr in full_scale_report.pr_cards:
            if pr.route_id == route.route_id:
                assert visible(section).count(pr.title) == 1 and f"#{pr.number}" in visible(section)
    prs = chapter.findall(".//article[@class='reading-card pr-card']")
    for _, label, color in ASCEND_BADGES:
        assert any(
            visible(badge) == label
            for card in prs
            for badge in card.findall(f"header/div/span[@class='pill {color}']")
        )
    appendix = tree.find(".//section[@id='appendices']/details")
    assert len(appendix.findall(".//tbody/tr")) == 15
    for paper in full_scale_report.appendices.unread_paper_index:
        assert paper.title in visible(appendix)
    assert RAW_ABSTRACT not in document
    assert full_scale_report.model_dump(mode="json") == before


def test_full_scale_v2_real_pdf_is_compact_and_complete(full_scale_report, tmp_path, cjk_font):
    reader_class = pytest.importorskip("pypdf").PdfReader
    before = full_scale_report.model_dump(mode="json")
    path = render_pdf(full_scale_report, tmp_path / "full-scale-v2.pdf", font_path=cjk_font)
    assert path.read_bytes().startswith(b"%PDF-")
    reader = reader_class(path)
    assert 6 <= len(reader.pages) <= 22
    text = compact("\n".join(page.extract_text() for page in reader.pages))
    for value in (
        *(heading for _, heading in CHAPTERS),
        *(route.title for route in full_scale_report.route_chapters),
        *(paper.title for paper in full_scale_report.paper_cards),
        *(f"#{pr.number}" for pr in full_scale_report.pr_cards),
        *(label for _, label, _ in ASCEND_BADGES),
        *(paper.title for paper in full_scale_report.appendices.unread_paper_index),
    ):
        assert compact(value) in text
    assert compact(RAW_ABSTRACT) not in text
    assert full_scale_report.model_dump(mode="json") == before


def test_html_five_chapter_order_header_navigation_and_summary(rich_report):
    document = html_report(rich_report)
    tree = HTMLTree(document).root
    sheet = tree.find(".//article[@class='sheet']")
    assert [node.get("id") for node in sheet.findall("section")] == [key for key, _ in CHAPTERS]
    for index, (key, label) in enumerate(CHAPTERS, 1):
        assert visible(sheet.find(f"section[@id='{key}']/h2")) == f"{index}. {label}"
    hero = sheet.find("header[@class='hero']")
    assert visible(hero.find("h1")) == rich_report.query
    meta = visible(hero.find("div[@class='meta-strip']"))
    assert all(
        value in meta
        for value in ("精读论文 4 篇（全文 3 篇）", "核心 PR 4 条", "技术路线 3 条", "交付门禁通过")
    )
    toc = sheet.find("nav[@class='toc']")
    assert [link.get("href") for link in toc.findall("ol/li/a")] == [
        f"#{key}" for key, _ in CHAPTERS
    ]
    assert {link.get("href") for link in toc.findall("div/a")} == {
        f"#route-{route.route_id}" for route in rich_report.route_chapters
    }
    summary = sheet.find("section[@id='exec-summary']")
    assert rich_report.executive_summary.direct_answer.splitlines()[0] in visible(
        summary.find("div[@class='callout']")
    )
    assert "主要包括以下三点：" in visible(summary)
    assert [
        visible(node) for node in summary.findall(".//ul[@class='takeaways']/li")
    ] == rich_report.executive_summary.key_takeaways
    table = summary.find(".//table[@class='decision-table']")
    assert len(table.findall("thead/tr/th")) == 6
    assert len(table.findall("tbody/tr")) == 5
    for row, (_, label, color) in zip(table.findall("tbody/tr"), ASCEND_BADGES, strict=True):
        badge = row.findall("td")[3].find("span")
        assert visible(badge) == label and badge.get("class") == f"pill {color}"
    assert not tree.findall(".//section[@class='unrouted']")


@pytest.mark.parametrize(
    ("value", "label", "color", "ink", "tint"),
    [
        ("paper_prototype", "论文原型", "indigo", "#4338ca", "#eef2ff"),
        ("not_verified_in_vllm", "vLLM 未核验", "gray", "#475569", "#f1f5f9"),
    ],
)
def test_paper_vllm_status_badges_render_from_dicts(
    v2, value, label, color, ink, tint, capture_pdf
):
    report = serialize_report_v2(v2)
    report["executiveSummary"]["decisionMatrix"][0].update(
        vllmStatus=value, sourceType="paper", sourceIds=[report["paperCards"][0]["paperId"]]
    )
    report["prCards"][0]["vllmStatus"] = value
    before = deepcopy(report)
    tree = HTMLTree(html_report(report)).root
    row = tree.find(".//table[@class='decision-table']/tbody/tr")
    assert any(visible(node) == label for node in row.findall(f".//span[@class='pill {color}']"))
    card = tree.find(".//article[@class='reading-card pr-card']")
    assert any(visible(node) == label for node in card.findall(f".//span[@class='pill {color}']"))
    css = visible(tree.find(".//style"))
    assert f".{color}{{color:{ink};background:{tint}}}" in css
    _, paragraphs = capture_pdf(report)
    assert sum(f'<font color="{ink}">[{label}]</font>' in text for text in paragraphs) == 2
    assert report == before


@pytest.mark.parametrize(
    "title_kind", ["same", "contains", "normalized", "empty_query", "distinct"]
)
def test_hero_subtitle_only_adds_a_distinct_query(v2, title_kind, capture_pdf):
    report = serialize_report_v2(v2)
    query = report["query"]
    title = f"{query} · 研究调研报告"
    if title_kind == "same":
        title = query
    elif title_kind == "normalized":
        normalized_query = re.sub(r"\W", "", query).upper()
        title = f"{normalized_query} · 研究调研报告"
    elif title_kind == "empty_query":
        report["query"], title = "", "研究调研报告"
    elif title_kind == "distinct":
        title = "Ascend 工程进展"
    report["title"] = title
    hero = HTMLTree(html_report(report)).root.find(".//header[@class='hero']")
    assert visible(hero.find("h1")) == title
    subtitle = hero.find("p[@class='subtitle']")
    if title_kind == "distinct":
        assert visible(subtitle) == query
    else:
        assert subtitle is None
    story, _ = capture_pdf(report)
    pdf_subtitles = [
        item.text
        for item in story
        if getattr(getattr(item, "style", None), "name", None) == "V2Meta" and item.text == query
    ]
    assert pdf_subtitles == ([query] if title_kind == "distinct" else [])


def test_html_background_routes_cards_roadmap_and_appendices(rich_report):
    tree = HTMLTree(html_report(rich_report)).root
    background = tree.find(".//section[@id='background-taxonomy']")
    assert rich_report.background_and_taxonomy.problem_framing in visible(background)
    assert rich_report.background_and_taxonomy.bottleneck_analysis in visible(background)
    assert len(background.findall(".//table[@class='taxonomy-table']/tbody/tr")) == 3
    routes = tree.find(".//section[@id='route-chapters']")
    for route in rich_report.route_chapters:
        section = routes.find(f"section[@id='route-{route.route_id}']")
        assert route.title in visible(section.find("header/h3"))
        lead = section.find("div[@class='route-lead']")
        assert route.tradeoff_summary in visible(lead)
        assert route.vllm_ascend_summary in visible(lead)
        assert section.find(".//a[@href='#ev-paper-ref-0']") is not None
        assert section.find(".//a[@href='#ev-pr-ref-0']") is not None
    papers = routes.findall(".//article[@class='reading-card paper-card']")
    prs = routes.findall(".//article[@class='reading-card pr-card']")
    assert len(papers) == len(prs) == 4
    for card in papers:
        assert [node.get("class") for node in card] == [
            "card-header",
            "card-body",
            "card-footer",
        ]
        assert [visible(node) for node in card.findall(".//dt")] == [
            *(field for field in PAPER_FIELDS if field != "Key idea"),
            "vLLM / Ascend 适用性",
        ]
        assert len(card.findall("div[@class='card-body']")) == 1
        assert len(card.findall(".//dl[@class='field-grid']")) == 3
        assert card.find("div[@class='card-ribbon']") is None
        assert visible(card.find(".//div[@class='key-idea-box']/strong")) == "Key Idea"
        assert "vLLM / Ascend 适用性" in visible(card.findall(".//section")[-1])
    for card, (_, label, color) in zip(
        prs, (ASCEND_BADGES[0], ASCEND_BADGES[3], ASCEND_BADGES[1], ASCEND_BADGES[2]), strict=True
    ):
        assert card.find(f"header/div/span[@class='pill {color}']") is not None
        assert label in visible(card.find("header"))
        assert [visible(node) for node in card.findall(".//dt")] == list(PR_FIELDS)
        sections = card.findall("div[@class='card-body']/section")
        assert len(sections) == 3
        assert sections[0].find("dl").attrib == sections[1].find("dl").attrib == {}
        assert sections[2].find("dl").get("class") == "field-grid"
    for card in [*papers, *prs]:
        footer = card.find("footer[@class='card-footer']")
        assert visible(footer).startswith("溯源：")
        assert footer.find("a").get("href").startswith("#ev-")
        assert CLEAN_QUOTE not in visible(card) and LONG_QUOTE[:200] not in visible(card)
    roadmap = tree.find(".//section[@id='engineering-roadmap']")
    panels = roadmap.findall("div/section")
    assert len(panels) == 4
    assert [visible(panel.find("h3")) for panel in panels] == [
        "已有 Ascend 实现（有条件试用）",
        "需移植或性能验证",
        "受硬件限制暂不适用",
        "值得跟进的研究与工程缺口",
    ]
    assert all(f"工程行动 {index}" in visible(roadmap) for index in range(1, 5))
    appendices = tree.find(".//section[@id='appendices']")
    assert all(node.tag == "h2" or node.tag == "details" for node in appendices)
    details = appendices.findall("details[@class='appendix-block']")
    assert len(details) == 4 and all("open" not in node.attrib for node in details)
    assert [visible(node.find("summary")) for node in details] == [
        "附录 A：泛读 / 背景候选文献索引（12 篇）",
        "附录 B：证据引文溯源目录（10 条）",
        "附录 C：归档 / 低优先级或待补充 PR 索引（1 条）",
        "附录 D：检索覆盖与交付门禁核查详情",
    ]
    assert CLEAN_QUOTE in visible(details[1])
    assert SHELL_TITLE not in visible(routes) and SHELL_TITLE in visible(details[2])
    assert RAW_ABSTRACT not in visible(details[0])
    assert all(
        len(visible(row.findall("td")[-1])) <= 180 for row in details[0].findall(".//tbody/tr")
    )


def test_html_editorial_colors_and_responsive_field_grids(rich_report):
    tree = HTMLTree(html_report(rich_report)).root
    css = re.sub(r"\s+", "", visible(tree.find(".//style")))
    callout = re.search(r"\.callout\{([^}]+)\}", css)[1]
    assert all(
        value in callout
        for value in (
            "border-left:4pxsolid#0f766e",
            "background:#f0fdfa",
            "border:1pxsolid#ccfbf1",
            "border-left-width:4px",
        )
    )
    assert "border-left:4pxsolid#2563eb" in css
    assert ".card-ribbon" not in css
    assert "background:#eef2ff;border-left:3pxsolid#4f46e5" in css
    assert "display:grid;grid-template-columns:7.5rem1fr;gap:6px14px" in css
    mobile = css.split("@media(max-width:680px)")[1].split("@page")[0]
    assert ".card-sectiondl.field-grid{grid-template-columns:1fr}" in mobile
    assert ".card-header,.card-body,.card-footer{padding-left:14px;padding-right:14px}" in mobile


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("主要包括以下三点：", "主要包括以下三点："),
        ("如下：", "如下："),
        ("- 保留正常列表项", "- 保留正常列表项"),
        ("无。无。\n1.\n1.", "无。无。\n1.\n1."),
        ("补查记录见各次查询回执。补查记录见各次查询回执。", "补查记录见各次查询回执。"),
        ("保留说明。\n如下：\n[B003]：", "保留说明。\n如下："),
        ("[] () （）", ""),
        ("正文 [ ] ( ) （ ） 保留：", "正文 保留："),
        ("- [B003]：", ""),
        ("B003–B004", ""),
        ("B003—B004", ""),
        ("B003-B004", ""),
        ("B003至B004", ""),
        ("B003鈥揃004", ""),
        ("B100 GPU / B200 GPUs / B300 accelerators", "B100 GPU / B200 GPUs / B300 accelerators"),
        ("B100", "B100"),
        ("B200", "B200"),
        ("B300", "B300"),
        ("B200/B300", "B200/B300"),
        ("B100/B200", "B100/B200"),
        ("在 B200 上", "在 B200 上"),
        ("在B200上", "在B200上"),
        ("GB200", "GB200"),
        ("batch_B003 is an external key.", "batch_B003 is an external key."),
        ("**长 prefill 独占迭代**", "长 prefill 独占迭代"),
        ("**prefill** 与 **decode**", "prefill 与 decode"),
        ("**2 * 3、a*b、3.7×、8×Ascend**", "2 * 3、a*b、3.7×、8×Ascend"),
        ("3.7脳、8脳Ascend、2 * 3、a*b", "3.7脳、8脳Ascend、2 * 3、a*b"),
        ("*单星*", "*单星*"),
        ("**未闭合", "**未闭合"),
        ("** 前导留白**", "** 前导留白**"),
        ("**尾部留白 **", "**尾部留白 **"),
        ("**跨行\n内容**", "**跨行\n内容**"),
        (BROKEN_TABLE, ""),
        (None, ""),
    ],
)
def test_sanitize_prose_preserves_clean_text_and_removes_only_debris(value, expected):
    assert sanitize_prose(value) == expected


@pytest.mark.parametrize("alias", ["B001", "B003", "B003鈥揃004", "B012-B015", "B104"])
def test_sanitize_prose_preserves_gpu_models_beside_internal_aliases(alias):
    text = f"在 B200/B300 与 B100 上测试，参考 {alias}。"
    assert sanitize_prose(text) == "在 B200/B300 与 B100 上测试，参考。"


def test_html_has_no_active_content_or_external_assets(rich_report):
    document = html_report(rich_report)
    tree = HTMLTree(document).root
    assert not re.search(r"<script\b", document, re.I)
    assert not re.search(
        r"<link\s|@import|url\(\s*['\"]?https?://|src=['\"]https?://|data:", document, re.I
    )
    for node in tree.iter():
        assert not any(name.lower().startswith("on") for name in node.attrib)
        if node.tag == "a" and node.get("target") == "_blank":
            assert node.get("rel") == "noopener noreferrer"
    assert "| B | tokens | CuTe DSL |" not in document and "| --- | --- |" not in document
    assert "B003" not in document and "鈥揃" not in document
    assert LONG_QUOTE[:400] not in document
    for hardware in ("B100 GPU", "B200 GPUs", "B300 accelerators"):
        assert hardware in document
    assert document.count("补查记录见各次查询回执。") == 1


@pytest.mark.parametrize("payload", ["<script>alert(1)</script>", "<img src=x onerror=alert(1)>"])
def test_xss_is_literal_text_in_both_renderers(v2, payload, capture_pdf):
    v2.executive_summary.direct_answer = payload
    v2.paper_cards[0].problem.scenario = payload
    v2.pr_cards[0].title = payload
    v2.appendices.evidence_catalog[0].quote_excerpt = payload
    document = html_report(v2)
    assert payload not in document and escape(payload) in document
    tree = HTMLTree(document).root
    assert not tree.findall(".//script") and not tree.findall(".//img")
    assert all(not name.startswith("on") for node in tree.iter() for name in node.attrib)
    _, paragraphs = capture_pdf(v2)
    markup = "\n".join(paragraphs)
    assert payload not in markup and escape(payload) in markup


@pytest.mark.parametrize(
    "url", ["javascript:alert(1)", "data:text/html,hi", "https://user:pass@example.com"]
)
@pytest.mark.parametrize("location", ["paper", "pr", "unread", "evidence"])
def test_unsafe_urls_are_rejected_in_both_renderers(v2, url, location, tmp_path, cjk_font):
    report = serialize_report_v2(v2)
    targets = {
        "paper": (report["paperCards"][0], "url"),
        "pr": (report["prCards"][0], "url"),
        "unread": (report["appendices"]["unreadPaperIndex"][0], "url"),
        "evidence": (report["appendices"]["evidenceCatalog"][0], "sourceUrl"),
    }
    target, field = targets[location]
    target[field] = url
    before = deepcopy(report)
    error = r"^reference\.url: expected public HTTP\(S\) source$"
    with pytest.raises(ValueError, match=error):
        html_report(report)
    with pytest.raises(ValueError, match=error):
        render_pdf(report, tmp_path / "unsafe.pdf", font_path=cjk_font)
    assert report == before and not (tmp_path / "unsafe.pdf").exists()


@pytest.mark.parametrize(
    "shape",
    range(5),
    ids=["model", "serialized", "legacy-embedded", "reportV2-envelope", "snake-case"],
)
def test_input_shapes_render_identically_without_mutation(v2, shape, capture_pdf):
    report = input_shapes(v2)[shape]
    before = deepcopy(report)
    assert html_report(report) == html_report(v2)
    _, actual = capture_pdf(report)
    _, expected = capture_pdf(v2)
    assert actual == expected and report == before


def test_acronym_field_names_and_nested_report_v2_envelope(v2, capture_pdf):
    report = {"title": v2.query, "reportV2": serialize_report_v2(v2)}
    for card in report["reportV2"]["prCards"]:
        card["prID"] = card.pop("prId")
    before = deepcopy(report)
    assert html_report(report) == html_report(v2)
    assert capture_pdf(report)[1] == capture_pdf(v2)[1]
    assert report == before


@pytest.mark.parametrize(
    ("gate", "badge", "value", "ratio"),
    [
        ({"passed": True, "shellPrRatio": 0}, "交付门禁通过", "通过", "0.0%"),
        (
            {
                "passed": False,
                "failures": ["direct_answer_present", "fulltext_paper_depth"],
                "checks": [
                    {"name": "direct_answer_present", "passed": False, "detail": "缺少直接结论。"}
                ],
                "shellPrRatio": 1 / 6,
            },
            "待复核（2 项未通过）",
            "未通过",
            "16.7%",
        ),
        ({}, "门禁未评估", "未通过", "0.0%"),
    ],
)
def test_delivery_gate_states_and_readable_metrics(v2, gate, badge, value, ratio, capture_pdf):
    report = serialize_report_v2(v2)
    report["deliveryGate"] = gate
    tree = HTMLTree(html_report(report)).root
    assert badge in visible(tree.find(".//header[@class='hero']"))
    appendix = tree.find(".//section[@id='appendices']")
    rows = [list(map(visible, row.findall("td"))) for row in appendix.findall(".//tbody/tr")]
    assert ["通过", value] in rows and ["占位 PR 比例", ratio] in rows
    _, paragraphs = capture_pdf(report)
    text = "\n".join(paragraphs)
    assert badge in text and ratio in text and value in text
    assert "True" not in text and "False" not in text
    assert "0.16666666666666666" not in text


def test_delivery_check_labels_are_chinese_and_keep_machine_names(rich_report, capture_pdf):
    document = html_report(rich_report)
    _, paragraphs = capture_pdf(rich_report)
    pdf = "\n".join(paragraphs)
    for name, label in CHECK_LABELS.items():
        assert f"{label} ({name})" in document
        assert f"{label} ({name})" in pdf
    tree = HTMLTree(document).root
    assert all(
        "True" not in visible(node) and "False" not in visible(node)
        for node in tree.findall(".//td")
    )


def test_empty_tables_and_optional_route_boxes_are_graceful(v2, capture_pdf):
    report = serialize_report_v2(v2)
    report["executiveSummary"]["decisionMatrix"] = []
    report["backgroundAndTaxonomy"]["taxonomyOverview"] = []
    report["appendices"]["unreadPaperIndex"] = []
    report["appendices"]["evidenceCatalog"] = []
    report["deliveryGate"] = {}
    for card in [*report["paperCards"], *report["prCards"]]:
        card["evidenceRefs"] = []
    for route in report["routeChapters"]:
        route.update(tradeoffSummary=" \n ", comparativeNarrative="", vllmAscendSummary="")
    tree = HTMLTree(html_report(report)).root
    assert (
        len(
            [
                node
                for node in tree.findall(".//p[@class='muted']")
                if visible(node) == "本次暂无条目。"
            ]
        )
        == 4
    )
    assert all(table.findall("tbody/tr") for table in tree.findall(".//table"))
    assert not tree.findall(".//div[@class='tradeoff']") and not tree.findall(
        ".//div[@class='integration']"
    )
    _, paragraphs = capture_pdf(report)
    assert paragraphs.count("本次暂无条目。") == 4
    assert "权衡与选型要点" not in paragraphs
    assert not any("vLLM / Ascend 落地速评：" in text for text in paragraphs)


@pytest.mark.parametrize("no_routes", [False, True])
def test_unrouted_core_sources_remain_visible_and_shells_stay_archived(v2, no_routes, capture_pdf):
    report = serialize_report_v2(v2)
    if no_routes:
        report["routeChapters"] = []
    else:
        report["routeChapters"][0]["paperIds"].remove("paper-0")
        report["routeChapters"][0]["prIds"].remove("pr-0")
    tree = HTMLTree(html_report(report)).root
    chapter = tree.find(".//section[@id='route-chapters']")
    fallback = chapter.find("section[@class='unrouted']")
    assert fallback is chapter[-1]
    assert visible(fallback.find("h3")) == "其他未归类核心来源"
    assert v2.paper_cards[0].title in visible(fallback) and v2.pr_cards[0].title in visible(
        fallback
    )
    assert SHELL_TITLE not in visible(chapter)
    assert visible(chapter).count(v2.paper_cards[0].title) == 1
    assert len(chapter.findall(".//article[@class='reading-card paper-card']")) == 4
    assert len(chapter.findall(".//article[@class='reading-card pr-card']")) == 4
    _, paragraphs = capture_pdf(report)
    start = paragraphs.index("3. 分技术路线深度解析")
    end = paragraphs.index("4. vLLM 与 Ascend 工程落地路线图与开放缺口")
    core = "\n".join(paragraphs[start:end])
    assert "其他未归类核心来源" in core
    assert all(card.title in core for card in v2.paper_cards)
    assert all(card.title in core for card in v2.pr_cards[:-1])
    assert SHELL_TITLE not in core


def test_pdf_omits_dangling_breaks_separators_and_empty_metadata(v2, capture_pdf):
    report = serialize_report_v2(v2)
    for row in report["executiveSummary"]["decisionMatrix"]:
        row["sourceIds"] = []
    for card in report["prCards"]:
        card.update(hardwareDependency="", state="", mergedAt=None)
    for ref in report["appendices"]["evidenceCatalog"]:
        ref.update(metrics=[], section="")
    for card in [*report["paperCards"], *report["prCards"]]:
        for ref in card["evidenceRefs"]:
            ref.update(metrics=[], section="")
    for quadrant in report["engineeringRoadmap"].values():
        for item in quadrant:
            item["sourceIds"] = []
    _, paragraphs = capture_pdf(report)
    for paragraph in paragraphs:
        assert not re.search(r"<br\s*/>\s*(?:</font>)?\s*$", paragraph)
        assert not re.search(r"(?:^|<br\s*/>)\s*·|·\s*(?:<br\s*/>|$)", paragraph)


def test_pdf_editorial_summary_is_teal_and_papers_are_blue(rich_report, capture_pdf):
    from reportlab.lib.colors import HexColor

    story, _ = capture_pdf(rich_report)
    panels = [item for item in story if hasattr(item, "_cellvalues")]
    summary = next(item for item in panels if item._cellvalues[0][0].text == "核心结论")
    paper = next(
        item for item in panels if rich_report.paper_cards[0].title in item._cellvalues[0][0].text
    )
    assert summary._bkgrndcmds[0][-1] == HexColor("#f0fdfa")
    assert paper._bkgrndcmds[0][-1] == HexColor("#eff6ff")
    assert any(
        command[0] == "LINEBEFORE" and command[4] == HexColor("#0f766e")
        for command in summary._linecmds
    )


@pytest.mark.parametrize("card_type", ["paperCards", "prCards"])
@pytest.mark.parametrize("long_section", [False, True])
def test_pdf_card_provenance_is_part_of_the_last_subsection(
    v2, card_type, long_section, capture_pdf
):
    report = serialize_report_v2(v2)
    card = report[card_type][0]
    if long_section:
        card["effectsAndLimits"]["limitations"] = " ".join(
            f"Case {index}: Fixed arrivals require repeat measurements of decode delay."
            for index in range(50)
        )
    story, _ = capture_pdf(report)
    panel = next(
        item
        for item in story
        if hasattr(item, "_cellvalues") and card["title"] in item._cellvalues[0][0].text
    )
    rows = [row[0] for row in panel._cellvalues]
    assert len(rows) == (6 if card_type == "paperCards" else 4)
    assert [index for index, row in enumerate(rows) if "溯源：" in row.text] == [len(rows) - 1]
    effects = rows[-2] if card_type == "paperCards" else rows[-1]
    assert effects.getPlainText().startswith("3. 效果与边界")
    if card_type == "paperCards":
        assert "性能结果" in effects.text and "溯源：" not in effects.text
        assert rows[-1].getPlainText().startswith("实验条件")
    assert f"溯源：[{card['evidenceRefs'][0]['refId']}]" in rows[-1].getPlainText()
    assert panel.splitByRow == 1
    if long_section:
        assert rows[-1].wrap(panel._colWidths[0] - 18, 842)[1] > 200


def test_pdf_appendix_limits_preserve_full_html_details(large_appendix_report, capture_pdf):
    report = large_appendix_report
    before = deepcopy(report)
    details = HTMLTree(html_report(report)).root.findall(".//section[@id='appendices']/details")
    assert all("open" not in node.attrib for node in details)
    story, _ = capture_pdf(report)
    tables = {
        item._cellvalues[0][0].getPlainText(): item
        for item in story
        if hasattr(item, "_cellvalues")
    }
    evidence = tables["引文编号"]._cellvalues[1:]
    assert len(evidence) == 46
    html_quotes = details[1].findall(".//div[@class='evidence-quote']")
    for row, html_quote, ref in zip(
        evidence, html_quotes, report["appendices"]["evidenceCatalog"], strict=True
    ):
        quote = row[-1].getPlainText().split(" · ", 1)[0]
        assert len(ref["quoteExcerpt"]) == 240
        assert 0 < len(quote) <= 140 and quote.endswith("…")
        assert quote.startswith(ref["quoteExcerpt"][:80])
        assert 140 < len(visible(html_quote)) <= 260
        assert "<br" not in row[-1].text
        assert "<br" not in row[1].text
        if ref["metrics"]:
            assert '<font color="#64748b">decode wait -12% · rate 8/s</font>' in row[-1].text
        assert (row[-1].style.fontSize, row[-1].style.leading) == (7.2, 9.6)
    archive = tables["PR"]._cellvalues[1:]
    html_archive = details[2].findall(".//tbody/tr")
    assert len(archive) == 37
    for row, html_row, source in zip(
        archive, html_archive, report["pendingPrAppendix"], strict=True
    ):
        state, reason = row[-1].getPlainText().split(" — ", 1)
        assert state == "开放" and 0 < len(reason) <= 90 and reason.endswith("…")
        assert len(source["reason"]) == 200 and source["reason"] in visible(html_row)
        assert "<br" not in row[-1].text
    unread = tables["编号"]._cellvalues[1:]
    assert len(unread) == 11
    assert all(0 < len(row[-1].getPlainText()) <= 120 for row in unread)
    html_unread = details[0].findall(".//tbody/tr")
    assert 120 < len(visible(html_unread[0].findall("td")[-1])) <= 180
    assert all(len(visible(row.findall("td")[-1])) <= 180 for row in html_unread)
    assert len(tables["检查项"]._cellvalues[1:]) == 8
    assert report == before


def test_large_v2_pdf_stays_within_total_and_appendix_page_budgets(
    large_appendix_report, tmp_path, cjk_font
):
    reader_class = pytest.importorskip("pypdf").PdfReader
    report = large_appendix_report
    before = deepcopy(report)
    path = render_pdf(report, tmp_path / "large-appendices.pdf", font_path=cjk_font)
    reader = reader_class(path)
    assert len(reader.pages) <= 21
    pages = [compact(page.extract_text()) for page in reader.pages]
    # Appendices can share the last body page; allow up to 5 extra pages across
    # wider Linux CJK fonts (e.g. wqy-zenhei.ttc) while keeping total pages <= 21.
    last_body_title = compact(report["engineeringRoadmap"]["openGaps"][-1]["title"])
    body_end = max(index for index, text in enumerate(pages) if last_body_title in text)
    assert len(pages) - body_end - 1 <= 5
    text = "".join(pages)
    for card in [*report["paperCards"], *report["prCards"]]:
        assert compact(card["title"]) in text
    for ref in report["appendices"]["evidenceCatalog"]:
        assert compact(ref["refId"]) in text
    for source in report["pendingPrAppendix"]:
        assert compact(f"#{source['number']}") in text
    assert report == before


def test_real_pdf_is_compact_complete_and_keeps_provenance_out_of_cards(v2_pdf, rich_report):
    path, reader, text = v2_pdf
    assert path.read_bytes().startswith(b"%PDF-") and path.stat().st_size > 5000
    assert 2 <= len(reader.pages) <= 18
    normalized = compact(text)
    for _, heading in CHAPTERS:
        assert compact(heading) in normalized
    for takeaway in rich_report.executive_summary.key_takeaways:
        assert compact(takeaway) in normalized
    for label in (
        *(field if field != "Key idea" else "Key Idea" for field in PAPER_FIELDS),
        *PR_FIELDS,
        *(row[1] for row in ASCEND_BADGES),
        "工程行动 1",
        "附录 A",
        "附录 B",
        "附录 C",
        "附录 D",
    ):
        assert compact(label) in normalized
    # The TOC repeats chapter titles, so use their last occurrence for body slicing.
    start = text.rfind("3. 分技术路线深度解析")
    end = text.rfind("4. vLLM 与 Ascend")
    assert 0 <= start < end
    chapter = text[start:end]
    assert SHELL_TITLE not in chapter and compact(SHELL_TITLE) in normalized
    assert compact(CLEAN_QUOTE) not in compact(chapter)
    assert compact(CLEAN_QUOTE) in compact(text[text.rfind("附录 B") :])
    assert "[paper-ref-0]" in chapter and "[pr-ref-0]" in chapter
    assert compact(LONG_QUOTE[:400]) not in normalized and compact(RAW_ABSTRACT) not in normalized
    assert "B003" not in text and "鈥揃" not in text
    assert "| B | tokens | CuTe DSL |" not in text and "| --- | --- |" not in text
    assert "主要包括以下三点：" in normalized
    assert "True" not in text and "False" not in text
    assert "20.0%" in text and "补查记录见各次查询回执。" in normalized


@pytest.mark.parametrize("payload", ["<script>alert(1)</script>", "<img src=x onerror=alert(1)>"])
def test_real_pdf_displays_xss_payload_as_plain_text(v2, payload, tmp_path, cjk_font):
    reader_class = pytest.importorskip("pypdf").PdfReader
    v2.executive_summary.direct_answer = payload
    path = render_pdf(v2, tmp_path / "literal.pdf", font_path=cjk_font)
    reader = reader_class(path)
    assert compact(payload) in compact("\n".join(page.extract_text() for page in reader.pages))
    assert "/JavaScript" not in reader.trailer["/Root"].get("/Names", {})


def test_oversized_paper_card_splits_and_preserves_its_tail(v2, tmp_path, cjk_font):
    reader_class = pytest.importorskip("pypdf").PdfReader
    paper = v2.paper_cards[0].model_dump(mode="json")
    tail = "LONG-CARD-FINAL-TAIL-7834"
    paper["effects_and_limits"]["limitations"] = (
        " ".join(f"Case {index}: 固定到达率下比较等待时间与 KV 传输开销。" for index in range(250))
        + " "
        + tail
    )
    paper["evidence_refs"] = []
    report = {
        "schemaVersion": "research-report-v2",
        "query": "Oversized paper card",
        "routeChapters": [],
        "paperCards": [paper],
    }
    path = render_pdf(report, tmp_path / "long-card.pdf", font_path=cjk_font)
    reader = reader_class(path)
    assert len(reader.pages) >= 3
    pages = [compact(page.extract_text()) for page in reader.pages]
    assert compact(tail) in "".join(pages)
    card_final_page = next(index for index, text in enumerate(pages) if compact(tail) in text)
    assert card_final_page >= 2
    assert compact("Case 249:") in pages[card_final_page]


def test_missing_cjk_font_has_a_clear_error(tmp_path, monkeypatch):
    pytest.importorskip("reportlab")
    monkeypatch.delenv("TOPIC_PDF_FONT", raising=False)
    monkeypatch.setattr(Path, "is_file", lambda self: False)
    for font in (None, tmp_path / "missing-font.ttf"):
        with pytest.raises(ValueError, match="^Chinese PDF font missing"):
            render_pdf({}, tmp_path / "missing.pdf", font_path=font)


@pytest.fixture
def v25_report(rich_report):
    report = serialize_report_v2(rich_report)
    report["executiveSummary"]["decisionMatrix"] = []
    background = report["backgroundAndTaxonomy"]
    background["bottleneckCards"] = [
        {
            "index": index,
            "title": f"瓶颈 {index}：资源争用",
            "summary": f"第 {index} 类瓶颈来自计算、带宽和请求调度之间的竞争，需要分开衡量等待与执行。",
        }
        for index in range(1, 5)
    ]
    for row in background["taxonomyOverview"]:
        row.update(
            coreIdeaSummary="以受预算约束的小块拆分长任务。",
            vllmAscendStatus="vLLM 已提供调度接口；Ascend 需要验证算子与传输性能。",
        )
    for index, route in enumerate(report["routeChapters"], 1):
        route.update(
            briefLead=f"路线 {index} 先降低排队开销，再验证设备上的实际收益。",
            comparativeNarrative=" ".join(f"UNUSED-LONG-NARRATIVE-{i}" for i in range(600)),
        )
    for card, tier, venue in zip(
        report["paperCards"],
        ("ccf_a", "top_venue", "peer_reviewed", "preprint"),
        ("OSDI 2024", "MLSys 2025", "Systems Journal 2025", ""),
        strict=True,
    ):
        card.update(
            venueTier=tier,
            venueName=venue,
            publicationStatus="preprint" if tier == "preprint" else "accepted",
        )
        card["method"]["designPoints"] = [
            {
                "title": f"预算设计 {index}",
                "challengeAddressed": f"避免第 {index} 类长请求阻塞",
                "mechanism": f"设计 {index} 通过固定预算拆分工作，并独立观测排队与执行时间。",
            }
            for index in range(1, 4)
        ]
        card["effectsAndLimits"]["engineeringApplicability"] = (
            "可映射到 vLLM 调度接口，Ascend 仍需实测。"
        )
    report["appendices"]["evidenceCatalog"][0]["quoteExcerpt"] = (
        "Use `token_budget` with ``chunk_size`` and a stray ` marker."
    )
    report["appendices"]["retrievalCoverageSummary"].update(
        acceptedVenuePapers=17, ccfAPapersRead=1
    )
    # Exercise the current schema and its aliases, before adding envelope-only metadata.
    report = serialize_report_v2(ResearchReportV2.model_validate(report))
    report.update(asOf="2026-11-24", researchSynthesis={"status": "approved"})
    return report


@pytest.mark.parametrize("decision_matrix", [[], [{"route_name": "legacy"}]])
@pytest.mark.parametrize("field", ["core_idea_summary", "vllm_ascend_status"])
@pytest.mark.parametrize("value", ["", " \n ", "TODO", "有效的机制总结"])
def test_v25_overview_detection_requires_substantive_taxonomy(decision_matrix, field, value):
    data = {
        "executive_summary": {"decision_matrix": decision_matrix},
        "background_and_taxonomy": {"taxonomy_overview": [{field: value}]},
    }
    assert _v2_is_v25_overview(data) == (not decision_matrix or value == "有效的机制总结")


@pytest.mark.parametrize("keep_old_matrix", [False, True])
def test_v25_single_master_overview_and_typography(
    v25_report, rich_report, keep_old_matrix, capture_pdf
):
    from reportlab.lib.colors import HexColor

    if keep_old_matrix:
        v25_report["executiveSummary"]["decisionMatrix"] = serialize_report_v2(rich_report)[
            "executiveSummary"
        ]["decisionMatrix"]
    before = deepcopy(v25_report)
    tree = HTMLTree(html_report(v25_report)).root
    assert visible(tree.find(".//section[@id='exec-summary']/h2")) == "1. 核心结论"
    background = tree.find(".//section[@id='background-taxonomy']")
    assert visible(background.find("h2")) == "2. 核心瓶颈与技术路线总览"
    assert "技术路线总览对比表" in visible(background)
    assert "核心决策矩阵" not in visible(tree)
    assert not tree.findall(".//table[@class='decision-table']")
    table = background.find(".//table[@class='taxonomy-table']")
    headers = [
        "技术路线",
        "核心思路（怎么做的）",
        "解决的关键瓶颈",
        "主要代价与边界",
        "代表论文与 vLLM/Ascend 落地",
    ]
    assert list(map(visible, table.findall("thead/tr/th"))) == headers
    for node, row in zip(
        table.findall("tbody/tr"),
        v25_report["backgroundAndTaxonomy"]["taxonomyOverview"],
        strict=True,
    ):
        cells = node.findall("td")
        assert len(cells) == 5 and visible(cells[1]) == row["coreIdeaSummary"]
        assert row["vllmAscendStatus"] in visible(cells[4])
        assert cells[4].find(".//a[@target='_blank']") is not None
    story, paragraphs = capture_pdf(v25_report)
    assert "核心决策矩阵" not in "\n".join(paragraphs)
    master = next(
        item
        for item in story
        if hasattr(item, "_cellvalues")
        and len(item._cellvalues[0]) == 5
        and item._cellvalues[0][0].getPlainText() == "技术路线"
    )
    assert master.repeatRows == 1
    assert master._colWidths == pytest.approx(
        [sum(master._colWidths) * n / 100 for n in (15, 23, 19, 19, 24)]
    )
    assert master._bkgrndcmds[0][-1] == HexColor("#1e293b")
    assert all('color="#ffffff"' in cell.text for cell in master._cellvalues[0])
    assert all(
        (cell.style.fontSize, cell.style.leading) == (8.4, 12.2)
        for row in master._cellvalues
        for cell in row
    )
    body = next(
        item for item in story if getattr(getattr(item, "style", None), "name", None) == "V2Body"
    )
    assert (body.style.fontSize, body.style.leading) == (9.8, 14.8)
    assert v25_report == before


@pytest.mark.parametrize("count", [3, 4])
def test_v25_bottleneck_grid_has_paired_pdf_cells(v25_report, count, capture_pdf):
    from reportlab.lib.colors import HexColor

    v25_report["backgroundAndTaxonomy"]["bottleneckCards"] = v25_report["backgroundAndTaxonomy"][
        "bottleneckCards"
    ][:count]
    tree = HTMLTree(html_report(v25_report)).root
    grid = tree.find(".//div[@class='bottleneck-grid']")
    cards = grid.findall("article[@class='bottleneck-card']")
    assert len(cards) == count
    assert [visible(card.find("header/span")) for card in cards] == [
        f"{n:02d}" for n in range(1, count + 1)
    ]
    assert v25_report["backgroundAndTaxonomy"]["bottleneckAnalysis"] not in visible(tree)
    css = compact(visible(tree.find(".//style")))
    assert ".bottleneck-grid{display:grid;grid-template-columns:1fr1fr" in css
    assert ".bottleneck-grid" in css.split("@media(max-width:680px)")[1]
    story, _ = capture_pdf(v25_report)
    pairs = [
        item
        for item in story
        if hasattr(item, "_cellvalues") and len(item._colWidths) == 3 and item._colWidths[1] == 12
    ]
    assert len(pairs) == 2
    for pair in pairs:
        assert pair._colWidths[0] == pair._colWidths[2]
        assert len(pair._cellvalues) == 1
    accents = ("#4338ca", "#0d9488", "#d97706", "#2563eb")
    bars = [command for pair in pairs for command in pair._linecmds if command[0] == "LINEABOVE"]
    assert [command[4] for command in bars] == [HexColor(color) for color in accents[:count]]
    assert all(command[3] == 2.5 for command in bars)
    if count == 3:
        assert pairs[-1]._cellvalues[0][2] == ""
        assert all(command[1] == command[2] == (0, 0) for command in pairs[-1]._linecmds)
        assert all(command[1] == command[2] == (0, 0) for command in pairs[-1]._bkgrndcmds)


def test_v25_aliases_and_input_shapes_remain_detached(v25_report, capture_pdf):
    v25_report.pop("asOf")
    v25_report.pop("researchSynthesis")
    model = ResearchReportV2.model_validate(v25_report)
    expected_html = html_report(model)
    expected_pdf = capture_pdf(model)[1]
    for report in input_shapes(model):
        before = deepcopy(report)
        context = _v2_context(report)
        coverage = context["data"]["appendices"]["retrieval_coverage_summary"]
        assert coverage["ccf_a_papers_read"] == 1 and coverage["accepted_venue_papers"] == 17
        assert html_report(report) == expected_html
        assert capture_pdf(report)[1] == expected_pdf and report == before


@pytest.mark.parametrize("modern_fields", [False, True])
def test_v25_taxonomy_and_bottleneck_prose_fallbacks(v25_report, modern_fields, capture_pdf):
    background = v25_report["backgroundAndTaxonomy"]
    background["bottleneckCards"] = []
    for row in background["taxonomyOverview"]:
        row["coreIdeaSummary"] = " \n "
        if not modern_fields:
            row["vllmAscendStatus"] = ""
    tree = HTMLTree(html_report(v25_report)).root
    assert not tree.findall(".//div[@class='bottleneck-grid']")
    assert background["bottleneckAnalysis"] in visible(tree)
    table = tree.find(".//table[@class='taxonomy-table']")
    assert visible(table.findall("thead/tr/th")[1]) == (
        "核心思路（怎么做的）" if modern_fields else "核心机制"
    )
    assert (
        visible(table.find("tbody/tr").findall("td")[1])
        == background["taxonomyOverview"][0]["coreMechanism"]
    )
    _, paragraphs = capture_pdf(v25_report)
    assert background["bottleneckAnalysis"] in paragraphs
    assert "核心决策矩阵" not in "\n".join(paragraphs)


@pytest.mark.parametrize("brief", ["一句话导语。", " \n "])
def test_v25_route_lead_prefers_brief_and_omits_redundant_tradeoff(v25_report, brief, capture_pdf):
    route = v25_report["routeChapters"][0]
    route.update(
        briefLead=brief,
        comparativeNarrative="长比较段落仅在没有导语时出现。",
        tradeoffSummary=brief,
    )
    expected = brief.strip() or route["comparativeNarrative"]
    tree = HTMLTree(html_report(v25_report)).root
    section = tree.find(f".//section[@id='route-{route['routeId']}']")
    lead = section.find("div[@class='route-lead']")
    assert visible(lead).count(expected) == 1
    assert "权衡与选型要点" not in visible(lead)
    assert "含 1 篇 CCF-A" in visible(section.find("header"))
    if brief.strip():
        assert route["comparativeNarrative"] not in visible(section)
    _, paragraphs = capture_pdf(v25_report)
    markup = "\n".join(paragraphs)
    assert expected in markup and "UNUSED-LONG-NARRATIVE" not in markup
    if brief.strip():
        assert route["comparativeNarrative"] not in markup


def test_v25_paper_hierarchy_venues_designs_and_applicability(v25_report, capture_pdf):
    tree = HTMLTree(html_report(v25_report)).root
    cards = tree.findall(".//article[@class='reading-card paper-card']")
    tiers = {
        "ccf_a": ("gold", "CCF-A · OSDI 2024"),
        "top_venue": ("indigo", "顶会录用 · MLSys 2025"),
        "peer_reviewed": ("teal", "正式录用 · Systems Journal 2025"),
        "preprint": ("gray", "arXiv 预印本"),
    }
    story, paragraphs = capture_pdf(v25_report)
    markup = "\n".join(paragraphs)
    assert "card-ribbon" not in html_report(v25_report)
    assert "vLLM 关联：" not in markup and "Ascend 相关性：" not in markup
    assert "<b>" not in markup
    for source in v25_report["paperCards"]:
        card = next(card for card in cards if source["title"] in visible(card.find("header/h4")))
        color, label = tiers[source["venueTier"]]
        assert any(
            visible(node) == label
            for node in card.findall(f"header/div/span[@class='pill {color}']")
        )
        sections = card.findall("div/section")
        assert [visible(section.find("h4")) for section in sections] == [
            "1. 研究问题",
            "2. 优化方法",
            "3. 效果与边界",
        ]
        assert visible(sections[1].find("div[@class='key-idea-box']/strong")) == "Key Idea"
        assert source["method"]["keyIdea"] in visible(sections[1])
        designs = sections[1].findall("div[@class='design-list']/div[@class='design-item']")
        assert len(designs) == 3 and "具体 Design" not in visible(sections[1])
        for index, (node, point) in enumerate(
            zip(designs, source["method"]["designPoints"], strict=True), 1
        ):
            assert f"Design {index}" in visible(node)
            assert f"【{point['title']}】" in visible(node)
            assert f"解决挑战：{point['challengeAddressed']}" in visible(node)
            assert point["mechanism"] in visible(node) and point["mechanism"] in markup
        assert visible(card).count("vLLM / Ascend 适用性") == 1
        assert source["effectsAndLimits"]["engineeringApplicability"] in visible(sections[2])
        assert source["vllmRelation"] not in visible(card)
        panel = next(
            item
            for item in story
            if hasattr(item, "_cellvalues")
            and len(item._colWidths) == 1
            and source["title"] in item._cellvalues[0][0].text
        )
        rows = [row[0] for row in panel._cellvalues]
        assert rows[1].getPlainText().startswith("1. 研究问题")
        assert rows[-2].getPlainText().startswith("3. 效果与边界")
        assert "性能结果" in rows[-2].text and "溯源：" not in rows[-2].text
        assert rows[-1].getPlainText().startswith("实验条件")
        assert "vLLM / Ascend 适用性" in rows[-1].text and "溯源：" in rows[-1].text
        assert (rows[0].style.fontSize, rows[0].style.leading) == (10.6, 15.0)
        assert (rows[1].style.fontSize, rows[1].style.leading) == (9.4, 14.2)
        assert (rows[2].style.fontSize, rows[2].style.leading) == (9.6, 14.5)
        assert len(rows) == 8 and label in rows[0].getPlainText()


@pytest.mark.parametrize(
    "tier,label",
    [
        ("ccf_a", "CCF-A 顶会"),
        ("top_venue", "顶会录用"),
        ("peer_reviewed", "正式录用"),
        ("preprint", "arXiv 预印本"),
        ("unknown", ""),
    ],
)
def test_v25_venue_without_name_and_legacy_card_fallback(v25_report, tier, label, capture_pdf):
    source = v25_report["paperCards"][0]
    source.update(
        venueTier=tier,
        venueName="",
        vllmRelation="调度关联：" + "固定预算" * 15,
        ascendRelevance="设备边界：" + "独立验证" * 15,
    )
    source["method"]["designPoints"] = []
    source["effectsAndLimits"]["engineeringApplicability"] = ""
    tree = HTMLTree(html_report(v25_report)).root
    card = tree.find(".//article[@class='reading-card paper-card']")
    assert source["venueOrYear"] in visible(card.find("header"))
    if label:
        assert label in visible(card.find("header"))
    else:
        assert not card.findall("header/div/span[@class='pill gold']")
        assert "顶会录用" not in visible(card.find("header"))
    assert not card.findall(".//div[@class='design-list']")
    assert source["method"]["concreteDesign"] in visible(card)
    tail = card.findall("div/section")[-1].findall("dl/dd")[-1]
    assert len(visible(tail)) <= 120 and "调度关联" in visible(tail) and "设备边界" in visible(tail)
    assert visible(tail).endswith("…")
    _, paragraphs = capture_pdf(v25_report)
    assert visible(tail) in "\n".join(paragraphs)


@pytest.mark.parametrize(
    "status,passed,label,color",
    [
        ("approved", False, "内容审查通过", "green"),
        ("generated", True, "内容审查通过", "green"),
        ("generated", False, "内容待复核", "orange"),
        ("needs_review", True, "内容待复核", "orange"),
        ("unavailable", False, "审查未完成", "gray"),
    ],
)
@pytest.mark.parametrize("location", ["data", "envelope", "snake_envelope"])
def test_v25_content_review_badge_and_envelope_precedence(
    v25_report, status, passed, label, color, location, capture_pdf
):
    v25_report["deliveryGate"]["passed"] = passed
    if location == "data":
        v25_report["researchSynthesis"] = {"status": status}
        report = v25_report
    elif location == "envelope":
        report = {"reportV2": v25_report, "synthesisStatus": status}
    else:
        report = {"report_v2": v25_report, "research_synthesis": {"status": status}}
    before = deepcopy(report)
    hero = HTMLTree(html_report(report)).root.find(".//header[@class='hero']")
    assert any(
        visible(badge) == label for badge in hero.findall(f"div/span[@class='pill {color}']")
    )
    assert ("交付门禁通过" if passed else "待复核") in visible(hero)
    assert "精读论文 4 篇（全文 3 篇，含 1 篇 CCF-A 顶会/顶刊）" in visible(hero)
    assert "生成于 2026-11-24" in visible(hero)
    _, paragraphs = capture_pdf(report)
    assert label in "\n".join(paragraphs) and report == before


@pytest.mark.parametrize("unknown,all_fulltext", [(False, False), (False, True), (True, False)])
def test_v25_hero_ccf_count_uses_cards_or_unknown_tier_coverage(
    v25_report, unknown, all_fulltext, capture_pdf
):
    v25_report["appendices"]["retrievalCoverageSummary"]["ccfAPapersRead"] = 2
    for card in v25_report["paperCards"]:
        if unknown:
            card["venueTier"] = "unknown"
        if all_fulltext:
            card["readDepth"] = "fulltext"
    expected = f"精读论文 4 篇（{'' if all_fulltext else '全文 3 篇，'}含 {2 if unknown else 1} 篇 CCF-A 顶会/顶刊）"
    assert expected in html_report(v25_report)
    assert expected in "\n".join(capture_pdf(v25_report)[1])


def test_v25_appendices_backticks_coverage_and_csp(v25_report, capture_pdf):
    document = html_report(v25_report)
    tree = HTMLTree(document).root
    appendix = tree.find(".//section[@id='appendices']")
    quotes = appendix.findall(".//div[@class='evidence-quote']")
    assert all("`" not in visible(quote) for quote in quotes)
    assert "Use token_budget with chunk_size and a stray marker." in visible(appendix)
    rows = [list(map(visible, row.findall("td"))) for row in appendix.findall(".//tbody/tr")]
    assert ["顶会录用检索", "17"] in rows and ["CCF-A 精读数", "1"] in rows
    assert "已有 Ascend 实现（有条件试用）" in document
    test_html_has_no_active_content_or_external_assets(v25_report)
    _, paragraphs = capture_pdf(v25_report)
    markup = "\n".join(paragraphs)
    assert "`" not in markup and "顶会录用检索" in markup and "CCF-A 精读数" in markup
    assert "已有 Ascend 实现（有条件试用）" in markup


@pytest.mark.parametrize("count", [3, 4])
def test_v25_real_pdf_complete_and_bottlenecks_are_side_by_side(
    v25_report, count, tmp_path, cjk_font
):
    reader_class = pytest.importorskip("pypdf").PdfReader
    cards = v25_report["backgroundAndTaxonomy"]["bottleneckCards"][:count]
    v25_report["backgroundAndTaxonomy"]["bottleneckCards"] = cards
    before = deepcopy(v25_report)
    path = render_pdf(v25_report, tmp_path / f"v25-{count}.pdf", font_path=cjk_font)
    reader = reader_class(path)
    pages = [compact(page.extract_text()) for page in reader.pages]
    text = "".join(pages)
    assert "核心决策矩阵" not in text and "UNUSED-LONG-NARRATIVE" not in text
    for value in (
        "1. 核心结论",
        "2. 核心瓶颈与技术路线总览",
        "技术路线总览对比表",
        "含 1 篇 CCF-A 顶会/顶刊",
        "内容审查通过",
        "CCF-A · OSDI 2024",
        "顶会录用 · MLSys 2025",
        "正式录用 · Systems Journal 2025",
        "arXiv 预印本",
        "Design 1",
        "Design 2",
        "Design 3",
        "Key Idea",
        "vLLM / Ascend 适用性",
        "顶会录用检索",
        "CCF-A 精读数",
    ):
        assert compact(value) in text
    assert "`" not in text
    positions = {}
    for page_index, page in enumerate(reader.pages):

        def visit(fragment, cm, tm, font, size):
            for card in cards:
                if compact(card["title"]) in compact(fragment):
                    positions[card["index"]] = (
                        page_index,
                        tm[4] * cm[0] + tm[5] * cm[2] + cm[4],
                        tm[4] * cm[1] + tm[5] * cm[3] + cm[5],
                    )

        page.extract_text(visitor_text=visit)
        for annotation in page.get("/Annots", []):
            action = annotation.get_object().get("/A", {})
            if action:
                assert action["/S"] == "/URI" and action["/URI"].startswith(("https://", "http://"))
    assert len(positions) == count
    for left in range(1, count, 2):
        left_page, left_x, left_y = positions[left]
        right_page, right_x, right_y = positions[left + 1]
        assert left_page == right_page and left_y == pytest.approx(right_y, abs=1)
        assert right_x - left_x > 200
    assert v25_report == before


def test_v25_long_design_blocks_split_and_keep_tail_provenance(v25_report, tmp_path, cjk_font):
    reader_class = pytest.importorskip("pypdf").PdfReader
    card = v25_report["paperCards"][0]
    for index, point in enumerate(card["method"]["designPoints"], 1):
        point["mechanism"] = (
            " ".join(f"Case {index}-{n}: 固定负载下比较调度等待与执行时间。" for n in range(180))
            + f" DESIGN-{index}-FINAL-TAIL"
        )
    report = {
        "schemaVersion": "research-report-v2",
        "query": "Long design pagination",
        "paperCards": [card],
    }
    path = render_pdf(report, tmp_path / "v25-long-design.pdf", font_path=cjk_font)
    pages = [compact(page.extract_text()) for page in reader_class(path).pages]
    text = "".join(pages)
    for index in range(1, 4):
        assert f"DESIGN-{index}-FINAL-TAIL" in text
    ref = compact(f"溯源：[{card['evidenceRefs'][0]['refId']}]")
    footer_page = next(page for page in pages if ref in page)
    assert "实验条件" in footer_page
    assert compact(card["effectsAndLimits"]["engineeringApplicability"]) in footer_page


@pytest.mark.parametrize(
    "field",
    [
        "title",
        "summary",
        "coreIdeaSummary",
        "vllmAscendStatus",
        "briefLead",
        "venueName",
        "challengeAddressed",
        "mechanism",
        "engineeringApplicability",
    ],
)
def test_v25_new_fields_escape_active_markup(v25_report, field, capture_pdf):
    payload = '<img src="https://example.com/a" onerror="alert(1)"><script>alert(2)</script>'
    background, paper = v25_report["backgroundAndTaxonomy"], v25_report["paperCards"][0]
    targets = {
        "title": background["bottleneckCards"][0],
        "summary": background["bottleneckCards"][0],
        "coreIdeaSummary": background["taxonomyOverview"][0],
        "vllmAscendStatus": background["taxonomyOverview"][0],
        "briefLead": v25_report["routeChapters"][0],
        "venueName": paper,
        "challengeAddressed": paper["method"]["designPoints"][0],
        "mechanism": paper["method"]["designPoints"][0],
        "engineeringApplicability": paper["effectsAndLimits"],
    }
    targets[field][field] = payload
    before = deepcopy(v25_report)
    document = html_report(v25_report)
    tree = HTMLTree(document).root
    assert payload not in document and escape(payload) in document
    assert not tree.findall(".//script") and not tree.findall(".//img")
    assert all(not name.lower().startswith("on") for node in tree.iter() for name in node.attrib)
    assert escape(payload) in "\n".join(capture_pdf(v25_report)[1])
    assert v25_report == before


@pytest.mark.parametrize(
    ("font_path", "expected"),
    [("explicit.ttf", "explicit.ttf"), (None, "environment.ttf"), ("", "environment.ttf")],
)
def test_resolve_cjk_font_honors_argument_and_environment(
    font_path, expected, monkeypatch, font_registration
):
    constructor, register = font_registration
    monkeypatch.setenv("TOPIC_PDF_FONT", "environment.ttf")
    monkeypatch.setattr(Path, "is_file", lambda self: True)
    assert resolve_cjk_font(font_path) == Path(expected)
    constructor.assert_called_once_with("TopicCJK", str(Path(expected)))
    register.assert_called_once_with(constructor.return_value)


@pytest.mark.parametrize("environment", [None, ""])
def test_resolve_cjk_font_discovers_rhel_zenhei(environment, monkeypatch, font_registration):
    constructor, register = font_registration
    if environment is None:
        monkeypatch.delenv("TOPIC_PDF_FONT", raising=False)
    else:
        monkeypatch.setenv("TOPIC_PDF_FONT", environment)
    font_path = Path("/usr/share/fonts/wqy-zenhei/wqy-zenhei.ttc")
    monkeypatch.setattr(Path, "is_file", lambda self: self == font_path)
    assert resolve_cjk_font() == font_path
    constructor.assert_called_once_with("TopicCJK", str(font_path), subfontIndex=0)
    register.assert_called_once_with(constructor.return_value)


@pytest.mark.parametrize("source", ["argument", "environment"])
def test_resolve_cjk_font_rejects_missing_configured_font(source, monkeypatch, font_registration):
    constructor, register = font_registration
    missing = Path("missing.ttf")
    monkeypatch.setenv(
        "TOPIC_PDF_FONT", "environment.ttf" if source == "argument" else str(missing)
    )
    monkeypatch.setattr(Path, "is_file", lambda self: self != missing)
    font_path = missing if source == "argument" else None
    with pytest.raises(
        ValueError,
        match=r"^Chinese PDF font missing; set TOPIC_PDF_FONT to a CJK TrueType font$",
    ):
        resolve_cjk_font(font_path)
    constructor.assert_not_called()
    register.assert_not_called()


@pytest.mark.parametrize("loadable_fallback", [True, False])
def test_resolve_cjk_font_skips_unloadable_default_fonts(
    loadable_fallback, monkeypatch, font_registration
):
    from reportlab.pdfbase.ttfonts import TTFError

    constructor, register = font_registration
    monkeypatch.delenv("TOPIC_PDF_FONT", raising=False)
    candidates = [Path(path) for path in DEFAULT_CJK_FONT_PATHS[:2]]
    monkeypatch.setattr(Path, "is_file", lambda self: self in candidates)
    constructor.side_effect = [
        TTFError("Unsupported font format"),
        constructor.return_value if loadable_fallback else TTFError("Unsupported font format"),
    ]
    if loadable_fallback:
        assert resolve_cjk_font() == candidates[1]
        register.assert_called_once_with(constructor.return_value)
    else:
        with pytest.raises(
            ValueError,
            match=r"^Chinese PDF font missing; set TOPIC_PDF_FONT to a CJK TrueType font$",
        ):
            resolve_cjk_font()
        register.assert_not_called()
    assert constructor.call_count == 2


@pytest.mark.parametrize(
    ("suffix", "kwargs"),
    [(".ttc", {"subfontIndex": 0}), (".TTC", {"subfontIndex": 0}), (".ttf", {})],
)
def test_render_pdf_selects_ttc_subfont_only_for_collections(
    suffix, kwargs, monkeypatch, font_registration
):
    constructor, register = font_registration
    font_path = Path(f"font{suffix}")
    monkeypatch.setattr(Path, "is_file", lambda self: self == font_path)
    report = {"schemaVersion": "research-report-v2"}
    path = Path("report.pdf")
    render_v2 = Mock(return_value=path)
    monkeypatch.setattr("sage_vllm_daily.topics.pdf._render_pdf_v2", render_v2)
    assert render_pdf(report, path, font_path=font_path) == path
    constructor.assert_called_once_with("TopicCJK", str(font_path), **kwargs)
    register.assert_called_once_with(constructor.return_value)
    render_v2.assert_called_once_with(report, path, "TopicCJK")


def test_real_ttc_pdf_keeps_readable_cjk_text(v2, tmp_path):
    pytest.importorskip("reportlab")
    reader_class = pytest.importorskip("pypdf").PdfReader
    for candidate in (os.environ.get("TOPIC_PDF_FONT", ""), *DEFAULT_CJK_FONT_PATHS):
        if Path(candidate).suffix.lower() != ".ttc" or not Path(candidate).is_file():
            continue
        try:
            font_path = resolve_cjk_font(candidate)
        except Exception:
            continue
        break
    else:
        pytest.skip("A CJK TrueType collection loadable by ReportLab is required")
    path = render_pdf(v2, tmp_path / "ttc.pdf", font_path=font_path)
    assert path.read_bytes().startswith(b"%PDF-")
    reader = reader_class(path)
    text = compact("\n".join(page.extract_text() for page in reader.pages))
    assert compact(CHAPTERS[0][1]) in text
    assert compact(v2.executive_summary.direct_answer) in text


@pytest.fixture
def legacy_report():
    return {
        "title": "Legacy mixed batching 调研",
        "asOf": "2026-11-24",
        "version": "legacy-fixture",
        "coverage": {"startDate": "2026-11-01", "endDate": "2026-11-24", "sources": []},
        "synthesisStatus": "generated",
        "references": [],
        "gaps": [],
        "papers": [
            {
                "id": "legacy-read",
                "title": "Legacy reviewed scheduling paper",
                "url": "https://arxiv.org/abs/2601.00001",
                "publishedAt": "2026-01-01",
                "summary": "A reviewed scheduling study.",
                "period": "background",
                "fullText": {
                    "status": "available",
                    "url": "https://arxiv.org/pdf/2601.00001",
                    "blocks": [],
                },
                "readingCard": {
                    "status": "approved",
                    "accessLevel": "full_text_read",
                    "problem": "混合批次延长等待。",
                    "method": "限制单批次 token budget。",
                    "support": [{"field": "method", "quote": BROKEN_TABLE}],
                    "findings": [{"claim": "收益受配置约束。", "quote": BROKEN_TABLE}],
                },
            }
        ],
        "pullRequests": [
            {
                "id": "legacy-pr",
                "title": "Legacy scheduler change",
                "repository": "vllm-project/vllm",
                "number": 30000,
                "url": "https://github.com/vllm-project/vllm/pull/30000",
                "state": "merged",
                "event": "merged",
                "eventAt": "2026-11-23",
                "summary": "Record waiting time.",
            }
        ],
    }


@pytest.fixture
def classic_report(legacy_report):
    """Legacy OpenAlex results mix recent papers with year-only or undated classics."""
    legacy_report["papers"] = [
        {
            "id": f"{period}-{index}",
            "title": f"{period.title()} scheduling study {index + 1}",
            "url": f"https://arxiv.org/abs/{'2611' if period == 'recent' else '2401'}.{index + 800:05d}",
            "publishedAt": "2026-11-20" if period == "recent" else "2024-01-01",
            "period": period,
            "summary": "Synthetic paper about chunked prefill and decode waiting time.",
        }
        for period, count in (("recent", 3), ("classic", 5))
        for index in range(count)
    ]
    classics = legacy_report["papers"][3:]
    classics[1]["publishedAt"] = "2024"
    classics[2].pop("publishedAt")
    classics[3]["publishedAt"] = None
    classics[4]["publishedAt"] = ""
    legacy_report["paperCoverage"] = {
        "status": "complete",
        "recent": {"fetched": 3, "accepted": 3},
        "classic": {"fetched": 5, "accepted": 5},
        "queries": [
            {"source": "arXiv", "period": "recent", "query": "continuous batching"},
            {"source": "OpenAlex", "period": "classic", "query": "Sarathi chunked prefill"},
        ],
    }
    return legacy_report


def test_legacy_classic_papers_and_openalex_queries_stay_in_background_group(classic_report):
    before = deepcopy(classic_report)
    document = html_report(classic_report)
    tree = HTMLTree(document).root
    recent = tree.find(".//section[@id='papers-group']")
    background = tree.find(".//section[@id='background-papers-group']")
    assert len(recent.findall("section[@class='paper']")) == 3
    assert len(background.findall("section[@class='paper']")) == 5
    assert visible(background.find("h3")) == "经典与背景（早于本期，不计近期进展）"
    assert {visible(node) for node in background.findall("section/h4/a")} == {
        paper["title"] for paper in classic_report["papers"] if paper["period"] == "classic"
    }
    assert "本次没有纳入经典与背景论文。" not in document
    assert "经典与背景：获取 5 篇 · 纳入 5 篇" in document
    assert "经典与背景检索式：[OpenAlex] Sarathi chunked prefill" in document
    assert "近期论文检索式：[OpenAlex] Sarathi chunked prefill" not in document
    assert (
        visible(background.find("section[@id='source-classic-1']/p"))
        == "首次提交于 2024 · 预印本摘要"
    )
    for index in (2, 3, 4):
        assert visible(background.find(f"section[@id='source-classic-{index}']/p")) == "预印本摘要"
    assert classic_report == before


def test_legacy_classic_papers_and_openalex_queries_survive_real_pdf(
    classic_report, tmp_path, cjk_font
):
    reader_class = pytest.importorskip("pypdf").PdfReader
    before = deepcopy(classic_report)
    path = render_pdf(classic_report, tmp_path / "legacy-classic.pdf", font_path=cjk_font)
    reader = reader_class(path)
    text = compact("\n".join(page.extract_text() for page in reader.pages))
    heading = compact("经典与背景（早于本期，不计近期进展）")
    assert heading in text and compact("本次没有纳入经典与背景论文。") not in text
    background = text.split(heading, 1)[1].split("ResearchGap", 1)[0]
    for paper in classic_report["papers"]:
        if paper["period"] == "classic":
            assert compact(paper["title"]) in background
        else:
            assert compact(paper["title"]) in text and compact(paper["title"]) not in background
    assert compact("经典与背景检索式：[OpenAlex] Sarathi chunked prefill") in text
    assert compact("近期论文检索式：[OpenAlex] Sarathi chunked prefill") not in text
    assert compact("经典与背景：获取 5 篇 · 纳入 5 篇") in text
    assert "首次提交于2024·预印本摘要" in background
    assert classic_report == before


@pytest.mark.parametrize(
    ("period", "group", "label"),
    [
        ("classic", "background-papers-group", "经典与背景"),
        (" CLASSIC ", "background-papers-group", "经典与背景"),
        (" Background ", "background-papers-group", "经典与背景"),
        ("recent", "papers-group", "近期论文"),
        (" RECENT ", "papers-group", "近期论文"),
        (None, "papers-group", "近期论文"),
        ("", "papers-group", "近期论文"),
        ("other", "papers-group", "近期论文"),
    ],
)
def test_paper_periods_use_consistent_groups_and_query_labels(legacy_report, period, group, label):
    paper = legacy_report["papers"][0]
    paper["period"] = period
    legacy_report["paperCoverage"] = {
        "queries": [{"period": period, "expression": "chunked prefill"}]
    }
    tree = HTMLTree(html_report(legacy_report)).root
    section = tree.find(f".//section[@id='{group}']")
    assert [visible(node) for node in section.findall("section/h4/a")] == [paper["title"]]
    assert reader_paper_coverage(legacy_report) == [f"{label}检索式：chunked prefill"]


@pytest.mark.parametrize(
    ("background", "expected"),
    [(None, "获取 5 篇"), ([], "获取 5 篇"), ({}, ""), ({"fetched": 8}, "获取 8 篇")],
)
def test_background_coverage_prefers_existing_counts_without_double_counting(background, expected):
    report = {"paperCoverage": {"background": background, "classic": {"fetched": 5}}}
    assert reader_paper_coverage(report) == ["经典与背景：" + expected]


@pytest.mark.parametrize(
    ("published_at", "day"),
    [
        ("2026-11-23", "2026-11-23"),
        ("2026-11-23T23:30:00Z", "2026-11-24"),
        (" 2024 ", "2024"),
        (None, None),
        ("", None),
        ("  ", None),
        ("2024-05", None),
        ("2024-02-30", None),
        ("not-a-date", None),
    ],
)
def test_paper_metadata_handles_iso_dates_years_and_missing_or_partial_dates(
    legacy_report, published_at, day
):
    paper = legacy_report["papers"][0]
    paper.update(
        publishedAt=published_at, authors=[{"name": "Fixture Author"}], evidenceLevel="来源摘要"
    )
    tree = HTMLTree(html_report(legacy_report)).root
    metadata = visible(tree.find(".//section[@class='paper']/p[@class='meta']"))
    expected = "作者 Fixture Author · 来源摘要"
    assert metadata == (f"首次提交于 {day} · " if day else "") + expected


def test_legacy_layout_and_reading_quotes_stay_compatible(legacy_report, capture_pdf):
    before = deepcopy(legacy_report)
    document = html_report(legacy_report)
    assert document.index('id="pull-requests"') < document.index('id="papers"')
    assert 'class="hero"' not in document and 'id="exec-summary"' not in document
    assert "Legacy reviewed scheduling paper" in document
    assert "| B | tokens | CuTe DSL |" not in document and "| --- | --- |" not in document
    assert "B003" not in document
    _, paragraphs = capture_pdf(legacy_report)
    assert paragraphs.index("PR 进展") < paragraphs.index("相关论文")
    assert all(
        "| B | tokens | CuTe DSL |" not in text
        and "| --- | --- |" not in text
        and "B003" not in text
        for text in paragraphs
    )
    assert legacy_report == before


def test_legacy_unread_abstracts_remain_compact_in_real_exports(legacy_report, tmp_path, cjk_font):
    reader_class = pytest.importorskip("pypdf").PdfReader
    for index in range(15):
        legacy_report["papers"].append(
            {
                "id": f"legacy-unread-{index}",
                "title": f"Unread scheduling paper {index}",
                "url": f"https://arxiv.org/abs/2501.{index + 500:05d}",
                "publishedAt": "2025-01-01",
                "period": "background",
                "summary": LEGACY_ABSTRACT,
            }
        )
    before = deepcopy(legacy_report)
    document = html_report(legacy_report)
    assert len(LEGACY_ABSTRACT) == 1500 and LEGACY_ABSTRACT not in document
    tree = HTMLTree(document).root
    summaries = tree.findall(".//section[@class='paper']/details/p")
    assert len(summaries) == 16 and all(len(visible(node)) <= 280 for node in summaries)
    path = render_pdf(legacy_report, tmp_path / "legacy-compact.pdf", font_path=cjk_font)
    reader = reader_class(path)
    text = "\n".join(page.extract_text() for page in reader.pages)
    assert len(reader.pages) <= 8
    assert compact(LEGACY_ABSTRACT) not in compact(text)
    assert all(compact(f"Unread scheduling paper {index}") in compact(text) for index in range(15))
    assert legacy_report == before


@pytest.mark.parametrize(
    "url", ["javascript:alert(1)", "data:text/html,hi", "https://user:pass@example.com"]
)
def test_legacy_urls_remain_safe(legacy_report, url, tmp_path, cjk_font):
    legacy_report["papers"][0]["fullText"]["url"] = url
    with pytest.raises(ValueError, match=r"^reference\.url: expected public HTTP\(S\) source$"):
        html_report(legacy_report)
    with pytest.raises(ValueError, match=r"^reference\.url: expected public HTTP\(S\) source$"):
        render_pdf(legacy_report, tmp_path / "legacy-unsafe.pdf", font_path=cjk_font)


@pytest.fixture
def round2_pr_report(legacy_report):
    """Two cards plus the full classification ledger, without a prCoverage shortcut."""
    template = legacy_report["pullRequests"][0]
    legacy_report.update(
        papers=[], pullRequests=[], prProgress=[], prDecisions=[], pendingPrAppendix=[]
    )
    for index, relevance in enumerate(
        ["direct"] * 9 + ["related"] * 6 + ["excluded"] + ["pending"] * 28
    ):
        number = 40000 + index
        source = dict(
            template,
            id=f"round2-pr-{number}",
            number=number,
            title=f"Round 2 scheduler change {number}",
            url=f"https://github.com/vllm-project/vllm/pull/{number}",
        )
        legacy_report["pullRequests"].append(source)
        reason = {
            "direct": f"直接改变缓存恢复路径，候选 {number}。",
            "related": f"仅提供调度接口的相关背景，候选 {number}。",
            "excluded": "仅修改无关的日志格式。",
            "pending": "超出本轮深读预算，保留候选元数据。",
        }[relevance]
        card_status = "ok" if index < 2 else "failed" if relevance == "direct" else "deferred"
        card_reason = (
            "缺少实验条件，工程卡片校验未通过。"
            if card_status == "failed"
            else "本轮最多深读 16 条 PR。"
            if relevance == "pending"
            else ""
        )
        decision = {
            "sourceId" if index % 2 else "id": source["id"],
            "relevance": relevance,
            "reason": reason,
            "cardStatus": card_status,
            "cardReason": card_reason,
        }
        legacy_report["prDecisions"].append(decision)
        if index < 2:
            legacy_report["prProgress"].append(
                {
                    "sourceId": source["id"],
                    "status": "reviewed",
                    "problem": f"混合批次等待过长，卡片 {number}。",
                    "optimization": "限制单批次的 token budget。",
                    "effects_and_limits": "固定请求序列下通过验证，尚无跨设备结论。",
                }
            )
        else:
            legacy_report["pendingPrAppendix"].append(
                {
                    "id" if index % 2 else "sourceId": source["id"],
                    "repo" if index % 2 else "repository": source["repository"],
                    "number": number,
                    "title": source["title"],
                    "url": source["url"],
                    "relevance": relevance,
                    "reason": reason,
                    "cardStatus": card_status,
                    "cardReason": card_reason,
                }
            )
    # Exercise per-field fallbacks, not just presence of the two ledger keys.
    legacy_report["prDecisions"][2].pop("cardReason")
    legacy_report["prDecisions"][9].pop("reason")
    return legacy_report


def test_round2_pr_ledger_groups_and_html_preserve_all_classifications(round2_pr_report):
    before = deepcopy(round2_pr_report)
    groups = reader_pr_groups(round2_pr_report)
    assert {key: len(rows) for key, rows in groups.items()} == {
        "direct": 2,
        "failed_direct": 7,
        "related": 6,
        "excluded": 1,
        "pending": 28,
    }
    assert all(row[2]["_hasProgressCard"] for row in groups["direct"])
    assert all(not row[2]["_hasProgressCard"] for row in groups["failed_direct"])
    assert all(
        row[2] is not original
        for row in reader_pr_entries(round2_pr_report)
        for original in round2_pr_report["prProgress"]
    )
    coverage = reader_pr_coverage(groups)
    assert coverage == (
        "本次获取 44 条 PR 候选，已筛选 16 条。"
        "直接相关 9 条（已成卡 2 条，校验失败待修 7 条），"
        "相关背景 6 条，已排除 1 条，待筛选 28 条。"
    )
    document = html_report(round2_pr_report)
    section = HTMLTree(document).root.find(".//section[@id='pull-requests']")
    main = section.findall("section[@class='pr-entry']")
    assert len(main) == 2 and len(section.findall("section/dl/dt")) == 6
    assert all(
        source["title"] in visible(main[index])
        for index, source in enumerate(round2_pr_report["pullRequests"][:2])
    )
    inventories = section.findall("details[@class='pr-inventory']")
    assert [visible(node.find("summary")) for node in inventories] == [
        "校验失败待修 PR（7 条）",
        "相关背景 PR（6 条）",
        "已排除 PR（1 条）",
        "待筛选 PR（28 条）",
    ]
    assert all("open" not in node.attrib for node in inventories)
    assert [len(node.findall("section")) for node in inventories] == [7, 6, 1, 28]
    assert "缺少实验条件，工程卡片校验未通过；" in visible(inventories[0])
    assert "仅提供调度接口的相关背景，候选 40009。" in visible(inventories[1])
    assert "超出本轮深读预算，保留候选元数据；" in visible(inventories[3])
    assert "本轮最多深读 16 条 PR。" in visible(inventories[3])
    assert coverage in document
    assert "尚未完成相关性筛选" not in document and "本次尚未形成该项总结" not in document
    assert all(source["title"] in document for source in round2_pr_report["pullRequests"])
    assert round2_pr_report == before


@pytest.mark.parametrize("ledger", ["prDecisions", "pendingPrAppendix"])
def test_pr_ledger_alone_triggers_classification_and_missing_cards_are_failed(
    round2_pr_report, ledger
):
    other = "pendingPrAppendix" if ledger == "prDecisions" else "prDecisions"
    round2_pr_report.pop(other)
    round2_pr_report["prProgress"][0].update(
        relevance="direct", relevanceReason="保留已记录的卡片理由。", cardStatus="ok"
    )
    round2_pr_report["prProgress"][1].update(relevance="direct", status="metadata_only")
    for row in round2_pr_report[ledger]:
        if (row.get("sourceId") or row.get("id")) == "round2-pr-40002":
            row.pop("cardStatus")
    groups = reader_pr_groups(round2_pr_report)
    assert groups is not None and len(groups["direct"]) == 2
    assert len(groups["failed_direct"]) == 7
    assert groups["direct"][0][2]["relevanceReason"] == "保留已记录的卡片理由。"
    assert "已成卡 1 条，校验失败待修 7 条，待总结 1 条" in reader_pr_coverage(groups)


def test_pr_failed_progress_card_is_archived_and_legacy_coverage_text_stays_exact(round2_pr_report):
    round2_pr_report["prProgress"][1]["cardStatus"] = "failed"
    groups = reader_pr_groups(round2_pr_report)
    assert len(groups["direct"]) == 1 and len(groups["failed_direct"]) == 8
    round2_pr_report["pullRequests"] = round2_pr_report["pullRequests"][:2]
    round2_pr_report["prProgress"][1].update(status="metadata_only", cardStatus="ok")
    groups = reader_pr_groups(round2_pr_report)
    assert reader_pr_coverage(groups) == (
        "本次获取 2 条 PR 候选，已筛选 2 条。"
        "直接相关 2 条（已总结 1 条，待总结 1 条），"
        "相关背景 0 条，已排除 0 条，待筛选 0 条。"
    )


@pytest.mark.parametrize("relevance", ["failed_direct", "related", "excluded", "pending"])
def test_inventory_reasons_are_bounded_and_preserve_failure_or_budget_details(relevance):
    reason = "已记录的关联判断。" + "".join(
        f"候选 {index} 与缓存恢复路径有关。" for index in range(40)
    )
    card_reason = "校验或预算说明。" + "".join(
        f"条件 {index} 说明卡片暂缓原因。" for index in range(40)
    )
    result = reader_inventory_reason({"reason": reason, "cardReason": card_reason}, relevance)
    assert len(result) <= 220 and "已记录的关联判断。" in result
    assert "尚未完成相关性筛选" not in result
    if relevance in {"failed_direct", "pending"}:
        assert "校验或预算说明。" in result
        assert (
            reader_inventory_reason(
                {"relevanceReason": card_reason, "cardReason": card_reason}, relevance
            ).count("校验或预算说明。")
            == 1
        )
    assert reader_inventory_reason({}, "pending") == "尚未完成相关性筛选，需要人工核查。"
    assert reader_inventory_reason({}, "failed_direct") == (
        "直接相关，但工程卡片校验未通过，待补充核查。"
    )


def test_round2_pr_pdf_inventory_uses_one_top_level_meta_paragraph_per_candidate(
    round2_pr_report, capture_pdf
):
    before = deepcopy(round2_pr_report)
    story, paragraphs = capture_pdf(round2_pr_report)
    document = "\n".join(paragraphs)
    assert "直接相关 9 条（已成卡 2 条，校验失败待修 7 条）" in document
    assert "校验失败待修 PR（7 条）" in document
    assert "尚未完成相关性筛选" not in document and "本次尚未形成该项总结" not in document
    main = document.split("PR 进展", 1)[1].split("校验失败待修 PR", 1)[0]
    assert len(re.findall(r"(?m)^问题\s", main)) == 2
    assert len(re.findall(r"(?m)^优化方法\s", main)) == 2
    for source in round2_pr_report["pullRequests"][2:]:
        matches = [item for item in story if source["title"] in getattr(item, "text", "")]
        assert len(matches) == 1
        paragraph = matches[0]
        assert paragraph.style.name == "ReaderMeta"
        assert f"{source['repository']} #{source['number']} · {source['title']}" in paragraph.text
        assert f'<link href="{source["url"]}"' in paragraph.text
        assert len(paragraph.getPlainText().split(" — ", 1)[1]) <= 120
        assert source["title"] not in main
    assert "超出本轮深读预算，保留候选元数据；" in document
    assert "本轮最多深读 16 条 PR。" in document
    assert round2_pr_report == before


def test_round2_pr_real_pdf_keeps_all_44_candidates_within_four_pages(
    round2_pr_report, tmp_path, cjk_font
):
    reader_class = pytest.importorskip("pypdf").PdfReader
    path = render_pdf(round2_pr_report, tmp_path / "round2-ledger.pdf", font_path=cjk_font)
    reader = reader_class(path)
    assert len(reader.pages) <= 4
    text = compact("\n".join(page.extract_text() for page in reader.pages))
    assert compact("尚未完成相关性筛选") not in text
    assert compact("直接相关 9 条（已成卡 2 条，校验失败待修 7 条）") in text
    for source in round2_pr_report["pullRequests"]:
        assert compact(source["title"]) in text


@pytest.mark.parametrize("envelope", [False, True])
def test_v2_archive_reads_round2_decisions_and_appendix_reasons(
    round2_pr_report, rich_report, envelope, capture_pdf
):
    v2 = serialize_report_v2(rich_report)
    if envelope:
        report = dict(round2_pr_report, reportV2=v2)
    else:
        report = dict(
            v2,
            **{
                key: round2_pr_report[key]
                for key in ("pullRequests", "prProgress", "prDecisions", "pendingPrAppendix")
            },
        )
    before = deepcopy(report)
    tree = HTMLTree(html_report(report)).root
    archive = next(
        node
        for node in tree.findall(".//details")
        if visible(node.find("summary")).startswith("附录 C")
    )
    assert "open" not in archive.attrib
    assert len(archive.findall(".//tbody/tr")) == 43  # Existing shell plus 42 ledger entries.
    text = visible(archive)
    for source in round2_pr_report["pullRequests"][2:]:
        assert source["title"] in text
    for source in round2_pr_report["pullRequests"][:2]:
        assert source["title"] not in text
    reasons = (
        "校验失败待修",
        "缺少实验条件，工程卡片校验未通过；",
        "直接改变缓存恢复路径，候选 40002。",
        "仅提供调度接口的相关背景，候选 40009。",
        "仅修改无关的日志格式。",
        "超出本轮深读预算，保留候选元数据；",
        "本轮最多深读 16 条 PR。",
    )
    story, paragraphs = capture_pdf(report)
    pdf_text = "\n".join(paragraphs)
    assert all(reason in text and reason in pdf_text for reason in reasons)
    pdf_archive = next(
        item
        for item in story
        if hasattr(item, "_cellvalues") and getattr(item._cellvalues[0][0], "text", "") == "PR"
    )
    pdf_archive_text = "\n".join(
        cell.getPlainText() for row in pdf_archive._cellvalues[1:] for cell in row
    )
    assert "。；" not in text and "。；" not in pdf_archive_text
    assert all("。；" not in item["archive_reason"] for item in _v2_context(report)["archive"])
    assert "尚未完成相关性筛选" not in text
    assert report == before


@pytest.mark.parametrize("appendix_only", [False, True])
def test_v2_archive_keeps_appendix_only_sources_and_updates_existing_shell_reason(
    rich_report, appendix_only, capture_pdf
):
    report = serialize_report_v2(rich_report)
    shell = rich_report.pr_cards[-1]
    sources = [
        {
            "id": shell.pr_id,
            "repo": shell.repository,
            "number": shell.number,
            "title": shell.title,
            "relevance": "direct",
            "cardReason": "工程卡片缺少验证条件。",
        },
        {
            "sourceId": "appendix-background",
            "repo": "vllm-project/vllm",
            "number": 42000,
            "title": "Appendix-only background PR",
            "relevance": "related",
            "reason": "仅作为外围接口背景。",
        },
    ]
    report["pendingPrAppendix"] = sources
    report["prDecisions"] = [
        {
            "sourceId": shell.pr_id,
            "relevance": "direct",
            "cardStatus": "failed",
            "reason": "直接修改调度路径。",
        }
    ]
    if not appendix_only:
        report["pullRequests"] = [
            dict(source, id=source.get("id") or source["sourceId"], repository=source["repo"])
            for source in sources
        ]
    before = deepcopy(report)
    tree = HTMLTree(html_report(report)).root
    archive = next(
        node
        for node in tree.findall(".//details")
        if visible(node.find("summary")).startswith("附录 C")
    )
    text = visible(archive)
    assert len(archive.findall(".//tbody/tr")) == 2 and text.count(shell.title) == 1
    assert "内容待补充，未纳入核心 PR" not in text
    reasons = (
        "校验失败待修",
        "工程卡片缺少验证条件；",
        "直接修改调度路径。",
        "仅作为外围接口背景。",
    )
    _, paragraphs = capture_pdf(report)
    assert all(reason in text and reason in "\n".join(paragraphs) for reason in reasons)
    assert report == before


@pytest.fixture
def round2_paper_report(legacy_report):
    paper = legacy_report["papers"][0]
    paper["summary"] = ROUND2_ABSTRACT
    paper["fullText"]["blocks"] = [{"id": MACHINE_BLOCK_ID, "page": 2, "section": "4. Evaluation"}]
    paper["readingCard"].update(
        support=[{"field": "problem", "blockId": MACHINE_BLOCK_ID, "quote": LONG_QUOTE}],
        findings=[{"claim": "旧式结果说明。", "blockId": MACHINE_BLOCK_ID, "quote": LONG_QUOTE}],
    )
    paper["readingCardV2"] = {
        "problem": {
            "scenario": "长短请求混合到达。",
            "existingGap": "长预填充阻塞解码。",
            "impact": "尾时延随请求长度增加。",
        },
        "method": {
            "keyIdea": "将预填充拆为受预算约束的小块。",
            "concreteDesign": "固定 token budget 并扫描 chunk size。",
        },
        "effectsAndLimits": {
            "performanceSummary": "固定负载下解码等待下降。",
            "experimentalConditions": "相同模型与请求序列。",
            "limitations": "尚无跨设备实测。",
        },
        "vllmRelation": "对应 vLLM 的分块调度路径。",
        "ascendRelevance": "需要在 Ascend 上复测。",
        "evidenceRefs": [
            {
                "refId": "r2-eval",
                "section": "4. Evaluation",
                "quoteExcerpt": LONG_QUOTE,
                "blockId": MACHINE_BLOCK_ID,
            },
            {
                "refId": "r2-method",
                "section": "3. Method",
                "quoteExcerpt": CLEAN_QUOTE,
                "blockId": "arxiv:2401.09670:pdf:b003",
            },
        ],
    }
    return legacy_report


def test_legacy_fallback_uses_v2_chinese_rows_and_collapsed_clean_provenance(round2_paper_report):
    before = deepcopy(round2_paper_report)
    paper = round2_paper_report["papers"][0]
    assert len(paper["summary"]) == 1600
    details = reader_paper_details(paper)
    assert [label for label, _ in details["rows"]] == [
        "研究问题",
        "优化方法",
        "效果与边界",
        "vLLM / Ascend 关联",
    ]
    rows = "\n".join(text for _, text in details["rows"])
    assert all(label + "：" in rows for label in (*PAPER_FIELDS, "vLLM 关联", "Ascend 相关性"))
    assert LONG_QUOTE[:100] not in rows and CLEAN_QUOTE not in rows
    assert len(details["provenance"]) == 2
    assert all(set(ref) == {"ref_id", "section", "quote"} for ref in details["provenance"])
    assert all(len(ref["quote"]) <= 200 for ref in details["provenance"])
    assert details["suppressPdfSummary"] and len(details["summary"]) <= 240
    document = html_report(round2_paper_report)
    node = HTMLTree(document).root.find(".//section[@class='paper']")
    summary = node.find("details")
    assert visible(summary.find("summary")) == "英文原摘要（已精读，节选）"
    assert "open" not in summary.attrib and len(visible(summary.find("p"))) <= 240
    provenance = node.find("details[@class='paper-provenance']")
    assert "open" not in provenance.attrib
    assert visible(provenance.find("summary")) == "原文溯源（2 条）"
    assert "[r2-eval] 4. Evaluation" in visible(provenance)
    assert "[r2-method] 3. Method" in visible(provenance)
    assert sanitize_evidence_quote(LONG_QUOTE, 200) in visible(provenance)
    assert CLEAN_QUOTE in visible(provenance) and CLEAN_QUOTE not in visible(node.find("dl"))
    assert all(label + "：" in visible(node.find("dl")) for label in PAPER_FIELDS)
    assert ROUND2_ABSTRACT not in document and LONG_QUOTE not in document
    assert "arxiv:2401.09670:" not in document
    assert round2_paper_report == before


def test_legacy_fallback_v2_pdf_keeps_chinese_fields_and_one_compact_provenance_line(
    round2_paper_report, capture_pdf
):
    before = deepcopy(round2_paper_report)
    story, paragraphs = capture_pdf(round2_paper_report)
    document = "\n".join(paragraphs)
    assert all(label + "：" in document for label in PAPER_FIELDS)
    assert "vLLM 关联：对应 vLLM 的分块调度路径。" in document
    assert "Ascend 相关性：需要在 Ascend 上复测。" in document
    assert "Abstract sentence 0" not in document and "论文摘要" not in document
    assert "arxiv:2401.09670:" not in document
    assert LONG_QUOTE[:100] not in document and CLEAN_QUOTE not in document
    refs = [item for item in story if getattr(item, "text", "").startswith("溯源：")]
    assert len(refs) == 1 and refs[0].style.name == "ReaderMeta"
    assert refs[0].text == "溯源：[r2-eval] 4. Evaluation · [r2-method] 3. Method"
    assert round2_paper_report == before


@pytest.fixture
def legacy_machine_paper_report(round2_paper_report):
    paper = round2_paper_report["papers"][0]
    paper.pop("readingCardV2")
    anchor = {"blockId": MACHINE_BLOCK_ID, "quote": LONG_QUOTE}
    paper["readingCard"].update(
        support=[dict(anchor, field="problem"), dict(anchor, field="method")],
        findings=[
            dict(anchor, claim="保留作者结果，但不重复引文。"),
            {
                "claim": "保留另一条结果。",
                "field": "method",
                "blockId": MACHINE_BLOCK_ID,
                "quote": "This quote is explicitly bound to the method.",
            },
        ],
    )
    return round2_paper_report


def test_pure_legacy_machine_anchors_are_human_readable_bound_and_deduplicated(
    legacy_machine_paper_report,
):
    before = deepcopy(legacy_machine_paper_report)
    paper = legacy_machine_paper_report["papers"][0]
    details = reader_paper_details(paper)
    rows = "\n".join(text for _, text in details["rows"])
    quote = sanitize_evidence_quote(LONG_QUOTE, 220)
    assert len(quote) <= 220 and rows.count(quote) == 1
    assert "第 2 页 · 4. Evaluation" in rows and "arxiv:2401.09670:" not in rows
    bound_quote = "This quote is explicitly bound to the method."
    assert rows.count(bound_quote) == 1
    assert bound_quote in dict(details["rows"])["方法"]
    assert all(bound_quote not in text for label, text in details["rows"] if label == "作者结果")
    assert details["provenance"] == [] and details["suppressPdfSummary"]
    document = html_report(legacy_machine_paper_report)
    summary = HTMLTree(document).root.find(".//section[@class='paper']/details")
    assert "open" not in summary.attrib
    assert visible(summary.find("summary")) == "英文原摘要（已精读，节选）"
    assert len(visible(summary.find("p"))) <= 240
    assert document.count(quote) == 1 and document.count(bound_quote) == 1
    assert "arxiv:2401.09670:" not in document
    assert ROUND2_ABSTRACT not in document and LONG_QUOTE not in document
    assert legacy_machine_paper_report == before


def test_pure_legacy_pdf_suppresses_approved_abstract_and_repeated_machine_anchor_quotes(
    legacy_machine_paper_report, capture_pdf
):
    before = deepcopy(legacy_machine_paper_report)
    _, paragraphs = capture_pdf(legacy_machine_paper_report)
    document = "\n".join(paragraphs)
    assert "Abstract sentence 0" not in document and "论文摘要" not in document
    assert "arxiv:2401.09670:" not in document
    assert "第 2 页 · 4. Evaluation" in document
    assert document.count(sanitize_evidence_quote(LONG_QUOTE, 220)) == 1
    assert document.count("This quote is explicitly bound to the method.") == 1
    assert legacy_machine_paper_report == before


@pytest.mark.parametrize("v2_card", [False, True])
@pytest.mark.parametrize("length", [42, 280, 281])
def test_approved_summary_compaction_starts_only_above_legacy_threshold(
    round2_paper_report, v2_card, length, capture_pdf
):
    paper = round2_paper_report["papers"][0]
    if not v2_card:
        paper.pop("readingCardV2")
    paper["summary"] = ROUND2_ABSTRACT[:length]
    details = reader_paper_details(paper)
    _, paragraphs = capture_pdf(round2_paper_report)
    if length <= 280:
        assert details["summary"] == paper["summary"] and not details["suppressPdfSummary"]
        assert any(paper["summary"] in text for text in paragraphs)
    else:
        assert len(details["summary"]) <= 240 and details["suppressPdfSummary"]
        assert all("Abstract sentence 0" not in text for text in paragraphs)


def test_v25_bottleneck_bold_is_unwrapped_without_changing_multiplication(v25_report, capture_pdf):
    card = v25_report["backgroundAndTaxonomy"]["bottleneckCards"][0]
    card.update(
        title="**长 prefill 独占迭代**", summary="2 * 3、a*b、3.7×、8×Ascend、3.7脳、8脳Ascend"
    )
    before = deepcopy(v25_report)
    document = html_report(v25_report)
    node = HTMLTree(document).root.find(".//article[@class='bottleneck-card']")
    assert visible(node.find("header/h4")) == "长 prefill 独占迭代"
    assert card["summary"] in visible(node)
    _, paragraphs = capture_pdf(v25_report)
    markup = "\n".join(paragraphs)
    assert "长 prefill 独占迭代" in markup and card["summary"] in markup
    assert "**" not in document and "**" not in markup
    assert v25_report == before


@pytest.mark.parametrize(
    "tier,venue,venue_or_year,redundant",
    [
        ("ccf_a", "ASPLOS 2025", "ASPLOS 2025", True),
        ("ccf_a", "ISCA 2024", "ISCA 2024", True),
        ("ccf_a", "ICML 2026", "ICML 2026", True),
        ("ccf_a", "ASPLOS 2025", "asplos-2025", True),
        ("ccf_a", "ASPLOS 2025", "2026", False),
        ("ccf_a", "ASPLOS 2025", "---", False),
        ("top_venue", "MLSys 2025", "MLSys 2025", True),
        ("peer_reviewed", "Systems Journal 2025", "Systems Journal 2025", True),
        ("preprint", "", "arXiv 2026", False),
        ("unknown", "ASPLOS 2025", "ASPLOS 2025", False),
    ],
)
def test_v25_paper_headers_deduplicate_badge_venues_and_keep_years(
    v25_report, tier, venue, venue_or_year, redundant, capture_pdf
):
    source = v25_report["paperCards"][0]
    source.update(venueTier=tier, venueName=venue, venueOrYear=venue_or_year, citationCount=121)
    tree = HTMLTree(html_report(v25_report)).root
    header = tree.find(".//article[@class='reading-card paper-card']/header")
    metadata = [visible(node) for node in header.findall("div/span")]
    assert (venue_or_year not in metadata) == redundant
    story, _ = capture_pdf(v25_report)
    pdf_header = next(
        item._cellvalues[0][0].getPlainText()
        for item in story
        if hasattr(item, "_cellvalues")
        and len(item._colWidths) == 1
        and source["title"] in item._cellvalues[0][0].text
    )
    for text in (visible(header), pdf_header):
        assert "引用 121" in text
        if redundant:
            assert text.count(venue) == 1
            assert f"{venue} · {venue_or_year}" not in text
        else:
            assert venue_or_year in text
    if tier == "ccf_a":
        assert metadata[0] == f"CCF-A · {venue}"
        assert pdf_header.count(f"[CCF-A · {venue}]") == 1
    elif tier == "preprint":
        assert "arXiv 预印本" in metadata and "arXiv 2026" in pdf_header


@pytest.mark.parametrize("relevance", ["pending", "failed_direct"])
@pytest.mark.parametrize("ending", ["。", "；", ";", "， ", "。；"])
def test_inventory_reason_joins_sentences_with_one_separator(relevance, ending):
    reason = "超出本轮深读预算，保留候选元数据"
    card_reason = "本轮最多深读 16 条 PR"
    result = reader_inventory_reason(
        {"reason": reason + ending, "cardReason": "； " + card_reason + "。"}, relevance
    )
    if relevance == "pending":
        assert result == f"{reason}；{card_reason}。"
    else:
        final_ending = "；" if ending == "。；" else ending.strip()
        assert result == f"校验失败待修；{card_reason}；{reason}{final_ending}"
    assert not re.search(r"[。；;]\s*[；;]", result)


@pytest.mark.parametrize("relevance", ["pending", "failed_direct", "related", "excluded"])
def test_inventory_reason_cleans_existing_double_punctuation(relevance):
    result = reader_inventory_reason({"reason": "首段。；中段; ；尾段。"}, relevance)
    expected = "首段；中段；尾段。"
    assert result == ("校验失败待修；" if relevance == "failed_direct" else "") + expected


@pytest.mark.parametrize("relevance", ["pending", "failed_direct"])
def test_inventory_reason_keeps_round8_brackets_balanced_when_joining_parts(relevance):
    prefix = "动态投机解码（Dynamic SD）" + "直接降低高负载下 decode 验证开销" * 3
    reason = prefix + "（有效批大小" + "持续增加" * 40 + "）。"
    card_reason = "（" + "本轮深读预算与卡片校验仍需核查" * 20 + "）"
    result = reader_inventory_reason({"reason": reason, "cardReason": card_reason}, relevance)
    assert "动态投机解码（Dynamic SD）" in result
    assert "（有效批大小…" not in result
    assert prefix + "…" in result
    assert ("…）；" if relevance == "failed_direct" else "…；（") in result
    assert len(result) <= 220
    assert_balanced_brackets(result)


@pytest.mark.parametrize("empty_appendix", [False, True])
def test_pdf_chapter_breaks_precede_headings_and_keep_appendix_a_attached(
    v25_report, empty_appendix, capture_pdf
):
    from reportlab.platypus import CondPageBreak

    if empty_appendix:
        v25_report["appendices"]["unreadPaperIndex"] = []
    story, _ = capture_pdf(v25_report)
    headings = [
        (index, item)
        for index, item in enumerate(story)
        if getattr(getattr(item, "style", None), "name", "") == "V2Heading"
    ]
    assert len(headings) == 5
    for index, heading in headings[1:]:
        assert isinstance(story[index - 1], CondPageBreak)
        assert story[index - 1].height == 175
        assert heading.getKeepWithNext()
    index, heading = headings[-1]
    assert heading.getPlainText().startswith("5. 可折叠附录与溯源目录")
    assert story[index + 1].getPlainText().startswith("附录 A")


@pytest.mark.parametrize("has_results", [False, True])
@pytest.mark.parametrize(
    "extra_field", [None, "experimentalConditions", "limitations", "engineeringApplicability"]
)
def test_pdf_paper_results_can_flow_before_boundaries_with_provenance_in_tail(
    v25_report, has_results, extra_field, capture_pdf
):
    card = v25_report["paperCards"][0]
    card.update(vllmRelation="", ascendRelevance="")
    effects = dict.fromkeys(card["effectsAndLimits"], "")
    effects["performanceSummary"] = "吞吐提升 3.7×，使用 8×Ascend。" if has_results else ""
    if extra_field:
        effects[extra_field] = "固定负载，需要进一步验证设备边界。"
    card["effectsAndLimits"] = effects
    story, _ = capture_pdf(v25_report)
    panel = next(
        item
        for item in story
        if hasattr(item, "_cellvalues")
        and len(item._colWidths) == 1
        and card["title"] in item._cellvalues[0][0].text
    )
    rows = [row[0].getPlainText() for row in panel._cellvalues]
    effect_index = next(index for index, row in enumerate(rows) if row.startswith("3. 效果与边界"))
    assert len(rows) - effect_index == (2 if has_results and extra_field else 1)
    assert "溯源：" in rows[-1] and all("溯源：" not in row for row in rows[:-1])
    if has_results and extra_field:
        assert effects["performanceSummary"] in rows[-2]
        assert effects[extra_field] not in rows[-2] and effects[extra_field] in rows[-1]
        assert not panel._cellvalues[-1][0].text.startswith("<br/>")
        assert panel.splitInRow == 0


@pytest.mark.parametrize("ledger", ["prDecisions", "pendingPrAppendix", "both"])
@pytest.mark.parametrize("failed_direct", [0, 2, 5])
def test_v2_gate_distinguishes_failed_direct_prs_from_source_shells(
    v25_report, ledger, failed_direct, capture_pdf
):
    report = v25_report
    sources = [
        {
            "id": f"failed-benchmark-pr-{index}",
            "repository": "vllm-project/vllm",
            "number": 49000 + index,
            "title": f"Measured benchmark PR {index}",
            "url": f"https://github.com/vllm-project/vllm/pull/{49000 + index}",
            "relevance": "direct",
            "cardStatus": "failed",
            "cardReason": "已有真实基准，卡片缺少完整实验条件。",
        }
        for index in range(failed_direct)
    ]
    report["pullRequests"] = sources
    if ledger in {"prDecisions", "both"}:
        report["prDecisions"] = deepcopy(sources)
    if ledger in {"pendingPrAppendix", "both"}:
        report["pendingPrAppendix"] = deepcopy(sources)
    detail = "3/5 placeholder PR cards (surviving=0/2, dropped=3); limit 15%."
    report["deliveryGate"] = {
        "passed": False,
        "shellPrRatio": 0.6,
        "checks": [{"name": "shell_pr_ratio_within_limit", "passed": False, "detail": detail}],
    }
    before = deepcopy(report)
    tree = HTMLTree(html_report(report)).root
    appendix = next(
        node
        for node in tree.findall(".//details")
        if visible(node.find("summary")).startswith("附录 D")
    )
    _, paragraphs = capture_pdf(report)
    pdf = "\n".join(paragraphs)
    label = "未成卡 / 占位 PR 比例" if failed_direct else "占位 PR 比例"
    for text in (visible(appendix), pdf):
        assert label in text and "60.0%" in text and detail in text
        if failed_direct:
            assert f"含校验失败待修 PR {min(failed_direct, 3)} 条" in text
            assert f"来源占位空壳 PR {max(0, 3 - failed_direct)} 条" in text
        else:
            assert "未成卡 / 占位 PR 比例" not in text
            assert "来源占位空壳 PR" not in text
    assert report == before


def test_round5_real_report_read_only_replay_has_clean_prose_headers_and_chapter5(
    tmp_path, cjk_font
):
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r5/report.json"
    if not path.is_file():
        pytest.skip("The local Round 5 report is optional in clean CI checkouts")
    reader_class = pytest.importorskip("pypdf").PdfReader
    original = path.read_bytes()
    report = json.loads(original)
    before = deepcopy(report)
    document = html_report(report)
    pdf_path = render_pdf(report, tmp_path / "round5-polished.pdf", font_path=cjk_font)
    pages = [compact(page.extract_text()) for page in reader_class(pdf_path).pages]
    pdf = "\n".join(pages)
    for text in (document, pdf):
        assert "**" not in text
        assert "。；" not in text and "銆傦紱" not in text
        for venue in ("ASPLOS 2025", "ISCA 2024", "ICML 2026"):
            assert compact(f"[CCF-A · {venue}] · {venue}") not in compact(text)
    tree = HTMLTree(document).root
    for header in tree.findall(".//article[@class='reading-card paper-card']/header"):
        for venue in ("ASPLOS 2025", "ISCA 2024", "ICML 2026"):
            assert visible(header).count(venue) <= 1
    # The chapter index repeats the label; check all occurrences in the report body.
    chapter_pages = [
        page
        for page in pages
        if compact("5. 可折叠附录与溯源目录") in page and "章节索引" not in page
    ]
    assert chapter_pages and all(compact("附录 A") in page for page in chapter_pages)
    appendix_d = pdf.rsplit(compact("附录 D"), 1)[-1]
    assert compact("校验失败待修 PR 4 条") in appendix_d
    assert compact("来源占位空壳 PR 0 条") in appendix_d
    assert compact("未成卡 / 占位 PR 比例") in appendix_d
    assert report == before and path.read_bytes() == original


@pytest.mark.parametrize(
    "raw,label",
    [
        (None, ""),
        (" \n ", ""),
        ("Ascend NPU / CANN", "Ascend NPU / CANN"),
        ("CUDA / NVIDIA 后端", "CUDA / NVIDIA 后端"),
        ("AMD ROCm / HIP 后端", "AMD ROCm / HIP 后端"),
        ("框架调度 / 配置层", "框架调度 / 配置层"),
        ("硬件依赖待核验", "硬件依赖待核验"),
        ("NPU 算子支持与 KV 传输带宽。", "NPU 算子支持与 KV 传输带宽。"),
        (
            "AMD ROCm/HIP 硬件专用后端：rocm；同时涉及框架配置或执行接口："
            "vllm/config/scheduler.py, vllm/v1/core/sched/scheduler.py",
            "AMD ROCm / HIP 后端 · 框架调度 / 配置层",
        ),
        (
            "CUDA/NVIDIA 后端线索：CUDA, FlashInfer, cuda；AMD ROCm/HIP 硬件专用后端："
            "tests/v1/attention/test_gdn_aiter_flydsl.py, vllm/_aiter_ops.py, "
            "ROCm, AITER, rocm, aiter, gfx950, ROCM",
            "CUDA / NVIDIA 后端 · AMD ROCm / HIP 后端",
        ),
        (
            "CUDA/NVIDIA 后端线索：cudagraph, FlashInfer, cuda_graph, Cudagraph, CUDA Graph, CUDAGraph",
            "CUDA / NVIDIA 后端",
        ),
        ("cudagraph, Cudagraph, CUDAGraph", "CUDA / NVIDIA 后端"),
        ("Ascend NPU / CANN / vllm-ascend；CANN", "Ascend NPU / CANN"),
        ("CANN; CANN", "Ascend NPU / CANN"),
        (
            "尚未取得足以确定硬件依赖的改动证据；需核验设备后端、算子与运行时。",
            "硬件依赖待核验",
        ),
        ("无法确定设备后端", "硬件依赖待核验"),
        ("设备支持待验证", "硬件依赖待核验"),
        ("自定义加速器；src/device/op.py, csrc/kernel.cu", "自定义加速器"),
        (
            "框架配置或执行接口：scheduler；AMD ROCm, CUDA, Ascend NPU, CANN",
            "Ascend NPU / CANN · CUDA / NVIDIA 后端 · AMD ROCm / HIP 后端 · 框架调度 / 配置层",
        ),
    ],
)
def test_v2_pr_hardware_labels_are_clean_shared_and_read_only(v25_report, raw, label, capture_pdf):
    card = v25_report["prCards"][0]
    card["hardwareDependency"] = raw
    before = deepcopy(v25_report)
    assert _v2_pr_hardware_label({"hardware_dependency": raw}) == label
    tree = HTMLTree(html_report(v25_report)).root
    header = next(
        node
        for node in tree.findall(".//article[@class='reading-card pr-card']/header")
        if visible(node.find("h4")) == card["title"]
    )
    if label:
        assert label in [visible(pill) for pill in header.findall("div/span")]
    story, _ = capture_pdf(v25_report)
    pdf_header = next(
        item._cellvalues[0][0].getPlainText()
        for item in story
        if hasattr(item, "_cellvalues")
        and len(item._colWidths) == 1
        and card["title"] in item._cellvalues[0][0].text
    )
    for text in (visible(header), pdf_header):
        assert label in text
        assert not re.search(r"\.(?:py|cu|cuh|cpp|cc|h|hpp)(?![A-Za-z0-9_])", text, re.I)
        assert not re.search(r"cudagraph|cuda_graph|FlashInfer|_aiter_ops|test_gdn_", text, re.I)
        assert "CANN; CANN" not in text and "CANN；CANN" not in text
    assert v25_report == before


@pytest.mark.parametrize("extension", ["py", "cu", "cuh", "cpp", "cc", "h", "hpp", "CPP"])
def test_v2_pr_hardware_fallback_strips_paths_symbols_and_bounds_prose(extension):
    raw = f"自定义加速器；src/device/unknown_ops.{extension}, device_kernel"
    assert _v2_pr_hardware_label({"hardware_dependency": raw}) == "自定义加速器"
    label = _v2_pr_hardware_label(
        {"hardware_dependency": "自定义加速器需要逐项验证通信和执行开销，" * 4}
    )
    assert len(label) <= 36 and label.startswith("自定义加速器") and label.endswith("…")


@pytest.mark.parametrize(
    "literal,label",
    [
        ("paper_prototype", "论文原型"),
        ("not_verified_in_vllm", "vLLM 未核验"),
        ("ascend_native", "昇腾原生支持"),
        ("ascend_pr_available", "已有昇腾 PR"),
        ("portable_framework", "框架通用可迁移"),
        ("cuda_specific_needs_port", "CUDA 绑定需移植"),
    ],
)
def test_sanitize_prose_localizes_enum_literals_without_changing_identifiers_or_urls(
    literal, label
):
    assert sanitize_prose(f"方法：{literal}；证据待补。") == f"方法：{label}；证据待补。"
    identifiers = f"my_{literal}_v2 {literal}_suffix prefix_{literal} 0{literal} {literal}2"
    assert sanitize_prose(identifiers) == identifiers
    url = f"https://example.org/{literal}?status={literal}#{literal}"
    assert sanitize_prose(f"{url} 状态：{literal}。") == f"{url} 状态：{label}。"


def test_v2_narrative_enum_fallback_keeps_structured_status_badges(v25_report, capture_pdf):
    literals = "paper_prototype not_verified_in_vllm ascend_native ascend_pr_available portable_framework cuda_specific_needs_port"
    labels = (
        "论文原型",
        "vLLM 未核验",
        "昇腾原生支持",
        "已有昇腾 PR",
        "框架通用可迁移",
        "CUDA 绑定需移植",
    )
    v25_report["executiveSummary"]["directAnswer"] = literals
    v25_report["prCards"][0].update(
        vllmStatus="paper_prototype", ascendApplicability="ascend_native"
    )
    before = deepcopy(v25_report)
    document = html_report(v25_report)
    header = HTMLTree(document).root.find(".//article[@class='reading-card pr-card']/header")
    assert visible(header.find("div/span[@class='pill indigo']")) == "论文原型"
    assert visible(header.find("div/span[@class='pill green']")) == "原生支持"
    _, paragraphs = capture_pdf(v25_report)
    for text in (document, "\n".join(paragraphs)):
        assert all(literal not in text for literal in literals.split())
        assert all(label in text for label in labels)
    assert v25_report == before


@pytest.mark.parametrize("modern", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_pdf_overview_titles_allow_table_splitting_and_keep_empty_notices(
    rich_report, v25_report, modern, empty, capture_pdf
):
    from reportlab.platypus import CondPageBreak, Table

    report = v25_report if modern else serialize_report_v2(rich_report)
    if empty:
        report["backgroundAndTaxonomy"]["taxonomyOverview"] = []
    story, _ = capture_pdf(report)
    headings = ["技术路线总览对比表" if modern else "技术路线对比矩阵"]
    if not modern:
        headings.append("核心决策矩阵")
    for label in headings:
        matches = [
            (index, item)
            for index, item in enumerate(story)
            if getattr(getattr(item, "style", None), "name", "") == "V2Entry"
            and item.getPlainText() == label
        ]
        assert len(matches) == 1
        index, title = matches[0]
        if empty and label != "核心决策矩阵":
            assert title.getKeepWithNext()
            assert story[index + 1].getPlainText() == "本次暂无条目。"
        else:
            assert isinstance(story[index - 1], CondPageBreak)
            assert not title.getKeepWithNext()
            assert isinstance(story[index + 1], Table)
            assert story[index + 1].repeatRows == 1 and story[index + 1].splitByRow == 1


def test_round6_real_report_read_only_replay_starts_overview_on_page2_and_cleans_headers(
    tmp_path, cjk_font
):
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r6/report.json"
    if not path.is_file():
        pytest.skip("The local Round 6 report is optional in clean CI checkouts")
    reader_class = pytest.importorskip("pypdf").PdfReader
    original = path.read_bytes()
    report = json.loads(original)
    before = deepcopy(report)
    context = _v2_context(report)
    document = html_report(report)
    tree = HTMLTree(document).root
    headers = tree.findall(".//article[@class='reading-card pr-card']/header[@class='card-header']")
    assert len(headers) == len(context["prs"]) > 0
    for header in headers:
        assert not re.search(r"\.(?:py|cu|cuh|cpp|cc|h|hpp)(?![A-Za-z0-9_])", visible(header), re.I)
    assert "CCF-A 顶会/顶刊" in visible(tree.find(".//header[@class='hero']"))
    pdf_path = render_pdf(report, tmp_path / "round6-polished.pdf", font_path=cjk_font)
    pdf_headers = []

    def collect_header(text, cm, tm, font, size):
        # Card headers share V2CardHead's 10.6 pt font; body evidence keeps its paths.
        if abs(size - 10.6) < 0.01:
            pdf_headers.append(text)

    pages = [
        compact(page.extract_text(visitor_text=collect_header))
        for page in reader_class(pdf_path).pages
    ]
    bottleneck_page = next(index for index, page in enumerate(pages) if "核心瓶颈分析" in page)
    overview_page = next(index for index, page in enumerate(pages) if "技术路线总览对比表" in page)
    assert overview_page == bottleneck_page == 1
    overview_text = pages[overview_page].split("技术路线总览对比表", 1)[-1]
    first_row = context["data"]["background_and_taxonomy"]["taxonomy_overview"][0]
    assert (
        compact(first_row.get("name") or context["routes"][first_row["route_id"]]["title"])
        in overview_text
    )
    header_text = compact("".join(pdf_headers))
    assert all(f"#{card['number']}" in header_text for card in context["prs"].values())
    assert not re.search(r"\.(?:py|cu|cuh|cpp|cc|h|hpp)(?![A-Za-z0-9_])", header_text, re.I)
    for text in (document, "\n".join(pages)):
        assert all(
            literal not in text
            for literal in ("paper_prototype", "not_verified_in_vllm", "ascend_native")
        )
    assert compact("CCF-A 顶会/顶刊") in pages[0]
    assert report == before and path.read_bytes() == original


def test_v25_normal_overview_and_appendix_tables_disable_in_row_splitting(v25_report, capture_pdf):
    from reportlab.platypus import Paragraph, Table

    story, _ = capture_pdf(v25_report)
    tables = [
        item
        for item in story
        if isinstance(item, Table)
        and isinstance(item._cellvalues[0][0], Paragraph)
        and item._cellvalues[0][0].style.name in {"V2Cell", "V2Appendix"}
    ]
    assert {item._cellvalues[0][0].style.name for item in tables} == {"V2Cell", "V2Appendix"}
    assert any(item._cellvalues[0][0].getPlainText() == "技术路线" for item in tables)
    for item in tables:
        assert item.repeatRows == 1 and item.splitByRow == 1
        assert item.splitInRow == 0


@pytest.mark.parametrize("table_kind", ["overview", "appendix"])
def test_v25_oversized_table_row_splits_and_preserves_its_tail(
    v25_report, table_kind, monkeypatch, tmp_path, cjk_font
):
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import BaseDocTemplate, Paragraph, Table

    reader_class = pytest.importorskip("pypdf").PdfReader
    head, tail = "TABLE-ROW-LINE-000", "OVERSIZED-TABLE-TAIL-7381"
    content = "\n".join([*(f"TABLE-ROW-LINE-{index:03d}" for index in range(240)), tail])
    if table_kind == "overview":
        v25_report["backgroundAndTaxonomy"]["taxonomyOverview"][0]["coreIdeaSummary"] = content
        header = "技术路线"
    else:
        v25_report["appendices"]["unreadPaperIndex"][0]["title"] = content
        header = "编号"

    story = []

    def capture(self, flowables, *args, **kwargs):
        story.extend(flowables)

    path = tmp_path / f"oversized-{table_kind}.pdf"
    with monkeypatch.context() as patch:
        patch.setattr(BaseDocTemplate, "build", capture)
        render_pdf(v25_report, path, font_path=cjk_font)
    table = next(
        item
        for item in story
        if isinstance(item, Table)
        and isinstance(item._cellvalues[0][0], Paragraph)
        and item._cellvalues[0][0].getPlainText() == header
    )
    table.wrap(sum(table._colWidths), A4[1])
    assert table._rowHeights[1] > A4[1] - 105 - table._rowHeights[0]
    assert table.repeatRows == 1 and table.splitByRow == 1 and table.splitInRow == 1

    render_pdf(v25_report, path, font_path=cjk_font)
    pages = [compact(page.extract_text()) for page in reader_class(path).pages]
    assert tail in "".join(pages)
    assert next(index for index, page in enumerate(pages) if head in page) < next(
        index for index, page in enumerate(pages) if tail in page
    )


def test_round7_real_report_read_only_replay_has_one_overview_header_per_page(tmp_path, cjk_font):
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r7/report.json"
    if not path.is_file():
        pytest.skip("The local Round 7 report is optional in clean CI checkouts")
    reader_class = pytest.importorskip("pypdf").PdfReader
    original = path.read_bytes()
    report = json.loads(original)
    before = deepcopy(report)
    context = _v2_context(report)
    pdf_path = render_pdf(report, tmp_path / "round7-single-header.pdf", font_path=cjk_font)
    pages = [compact(page.extract_text()) for page in reader_class(pdf_path).pages]
    assert 3 <= len(pages) <= 26
    header = compact("技术路线核心思路（怎么做的）解决的关键瓶颈")
    assert all(page.count(header) <= 1 for page in pages)
    assert pages[1].count(header) == pages[2].count(header) == 1
    overview = "技术路线总览对比表"
    assert next(index for index, page in enumerate(pages) if overview in page) == 1
    assert next(index for index, page in enumerate(pages) if "核心瓶颈分析" in page) == 1
    overview_text = pages[1].split(overview, 1)[-1]
    # Keep substantial table content beside the bottleneck analysis on Page 2.
    for row in context["data"]["background_and_taxonomy"]["taxonomy_overview"][:2]:
        assert (
            compact(row.get("name") or context["routes"][row["route_id"]]["title"]) in overview_text
        )
    assert report == before and path.read_bytes() == original


def test_round8_real_report_read_only_replay_has_balanced_brackets(tmp_path, cjk_font):
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r8/report.json"
    if not path.is_file():
        pytest.skip("The local Round 8 report is optional in clean CI checkouts")
    reader_class = pytest.importorskip("pypdf").PdfReader
    original = path.read_bytes()
    report = json.loads(original)
    before = deepcopy(report)
    document = html_report(report)
    without_styles = re.sub(r"<style\b[^>]*>.*?</style>", "", document, flags=re.I | re.S)
    html_text = unescape(re.sub(r"<[^>]+>", "", without_styles))
    pdf_path = render_pdf(report, tmp_path / "round8-balanced.pdf", font_path=cjk_font)
    pdf_text = "\n".join(page.extract_text() for page in reader_class(pdf_path).pages)
    for text in (html_text, pdf_text):
        assert_balanced_brackets(text)
        for fragment in ("（有效批大小…", "（Dynamic SD…", "(Microsoft Azure…"):
            assert compact(fragment) not in compact(text)
    assert report == before and path.read_bytes() == original


def test_v25_appendix_d_groups_full_section_with_single_cond_page_break(v25_report, capture_pdf):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.platypus import CondPageBreak, Frame, Paragraph, Table

    story, _ = capture_pdf(v25_report)
    matches = [
        index
        for index, item in enumerate(story)
        if isinstance(item, Paragraph)
        and item.style.name == "V2Entry"
        and item.getPlainText() == "附录 D：检索覆盖与交付门禁核查详情"
    ]
    assert len(matches) == 1
    index = matches[0]
    page_break = story[index - 1]
    assert isinstance(page_break, CondPageBreak)
    assert 220 <= page_break.height <= A4[1] - 106
    assert not any(isinstance(item, CondPageBreak) for item in story[index:])
    assert isinstance(story[index + 1], Table)
    assert all(
        isinstance(item._cellvalues[0][0], Paragraph)
        for item in story[index:]
        if isinstance(item, Table)
    )
    width = A4[0] - 84
    stub_height = sum(
        item.wrap(width, A4[1])[1] + item.getSpaceBefore() + item.getSpaceAfter()
        for item in story[index : index + 2]
    )
    assert page_break.height > stub_height

    # Measure consumption with ReportLab itself, including mid-page spacing.
    frame = Frame(0, 0, width, A4[1], leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    frame._atTop = False
    start_y = frame._y
    canvas = Canvas(BytesIO())
    for item in deepcopy(story[index:]):
        assert frame.add(item, canvas)
    assert page_break.height == pytest.approx(start_y - frame._y)

    gate_badge = next(
        item
        for item in story[index:]
        if isinstance(item, Paragraph) and item.style.name == "V2Meta"
    )
    assert gate_badge.getKeepWithNext()
    checks = next(
        item for item in story[index:] if isinstance(item, Table) and len(item._colWidths) == 3
    )
    assert checks._colWidths == pytest.approx([width * part / 100 for part in (34, 11, 55)])


def test_v25_appendix_d_never_splits_heading_from_gate_table_when_tail_space_is_tight(
    v25_report, tmp_path, cjk_font
):
    reader_class = pytest.importorskip("pypdf").PdfReader
    saw_tail_break = False
    for count in (12, 16, 20, 24, 28, 32):
        report = deepcopy(v25_report)
        rows = [
            {
                "id": f"archive-tail-{index:02d}",
                "repository": "vllm-project/vllm",
                "number": 59000 + index,
                "title": f"ARCHIVE-TAIL-{index:02d}",
                "relevance": "pending",
                "reason": "保留候选元数据，等待下一轮核查。",
            }
            for index in range(count)
        ]
        report.setdefault("pendingPrAppendix", []).extend(rows)
        report.setdefault("prDecisions", []).extend(deepcopy(rows))
        path = render_pdf(report, tmp_path / f"appendix-d-tail-{count}.pdf", font_path=cjk_font)
        pages = [compact(page.extract_text()) for page in reader_class(path).pages]
        heading_pages, coverage_pages, checks_pages = [
            [index for index, page in enumerate(pages) if compact(marker) in page]
            for marker in ("附录 D：检索覆盖与交付门禁核查详情", "经典学术", "检查项")
        ]
        assert len(heading_pages) == 1, count
        assert heading_pages == coverage_pages == checks_pages, count
        appendix_d_page = heading_pages[0]
        archive_tail_pages = [
            index for index, page in enumerate(pages) if f"ARCHIVE-TAIL-{count - 1:02d}" in page
        ]
        assert len(archive_tail_pages) == 1, count
        assert archive_tail_pages[0] <= appendix_d_page, count
        if archive_tail_pages[0] == appendix_d_page - 1 and appendix_d_page == len(pages) - 1:
            saw_tail_break = True
    assert saw_tail_break, "The sweep must move all of Appendix D after Appendix C's last page"


def test_v25_oversized_appendix_d_clamps_cond_page_break_and_splits_cleanly(
    v25_report, tmp_path, cjk_font, capture_pdf
):
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import BaseDocTemplate, CondPageBreak, Paragraph

    reader_class = pytest.importorskip("pypdf").PdfReader
    v25_report["deliveryGate"]["checks"] = [
        {
            "name": f"CHECK-{index:02d}",
            "passed": True,
            "detail": f"Synthetic gate check {index:02d}.",
        }
        for index in range(45)
    ]
    real_build = BaseDocTemplate.build
    story, _ = capture_pdf(v25_report)
    index = next(
        index
        for index, item in enumerate(story)
        if isinstance(item, Paragraph)
        and item.style.name == "V2Entry"
        and item.getPlainText() == "附录 D：检索覆盖与交付门禁核查详情"
    )
    assert isinstance(story[index - 1], CondPageBreak)
    assert 100 < story[index - 1].height <= A4[1] - 106
    assert sum(item.wrap(A4[0] - 84, A4[1])[1] for item in story[index:]) > A4[1] - 106
    # capture_pdf patches build until teardown; restore it for the real export.
    with patch.object(BaseDocTemplate, "build", real_build):
        path = render_pdf(v25_report, tmp_path / "appendix-d-oversized.pdf", font_path=cjk_font)
    pages = [compact(page.extract_text()) for page in reader_class(path).pages]
    heading_pages, coverage_pages, first_check_pages = [
        [index for index, page in enumerate(pages) if compact(marker) in page]
        for marker in ("附录 D：检索覆盖与交付门禁核查详情", "经典学术", "CHECK-00")
    ]
    assert len(heading_pages) == 1
    assert heading_pages == coverage_pages == first_check_pages
    last_check_pages = [index for index, page in enumerate(pages) if "CHECK-44" in page]
    assert len(last_check_pages) == 1
    assert first_check_pages[0] < last_check_pages[0]


def test_round9_real_report_read_only_replay_keeps_appendix_d_together(tmp_path, cjk_font):
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r9/report.json"
    if not path.is_file():
        pytest.skip("The local Round 9 report is optional in clean CI checkouts")
    reader_class = pytest.importorskip("pypdf").PdfReader
    original = path.read_bytes()
    report = json.loads(original)
    before = deepcopy(report)
    pdf_path = render_pdf(report, tmp_path / "round9-appendix-d.pdf", font_path=cjk_font)
    pages = [compact(page.extract_text()) for page in reader_class(pdf_path).pages]
    assert len(pages) <= 28
    for marker in ("附录 D：检索覆盖与交付门禁核查详情", "经典学术", "检查项"):
        assert [index for index, page in enumerate(pages) if compact(marker) in page] == [
            len(pages) - 1
        ]
    assert_balanced_brackets("\n".join(pages))
    assert report == before and path.read_bytes() == original


# V2.6.1 contracts reuse the typed, deterministic Markdown fixture factory.
@pytest.fixture(scope="module")
def v26_report_factory():
    from test_markdown_report import make_v26_report

    return make_v26_report


@pytest.fixture
def v26_report(v26_report_factory):
    return v26_report_factory()


@pytest.fixture(scope="module")
def v26_uncapped_report(v26_report_factory):
    return v26_report_factory(
        core_papers=15,
        core_prs=25,
        secondary_papers=30,
        secondary_prs=30,
        excluded_papers=150,
        excluded_prs=150,
        routes=8,
    )


def assert_v26_static_html(document, root):
    """Synthetic sources have no external URLs, so every link must resolve locally."""
    assert not re.search(r"<script\b|\b(?:https?|javascript|file|data):|@import\b", document, re.I)
    assert not re.search(r"<link\b|<iframe\b|<object\b|<embed\b|url\(", document, re.I)
    ids = {node.get("id") for node in root.iter() if node.get("id")}
    for node in root.iter():
        assert not any(name.lower().startswith("on") for name in node.attrib)
        assert "src" not in node.attrib
        if node.tag == "a":
            href = node.get("href", "")
            assert href.startswith("#") and href[1:] in ids, href


def v26_html_appendices(root):
    appendix = root.find(".//section[@id='appendices']")
    assert appendix is not None
    blocks = appendix.findall("details")
    assert len(blocks) == 4
    for letter, block in zip("ABCD", blocks, strict=True):
        assert visible(block.find("summary")).startswith(f"附录 {letter}：")
        assert block.get("class") == "appendix-block" and "open" not in block.attrib
    assert len(list(appendix.iter("details"))) == 4
    assert all("open" not in node.attrib for node in appendix.iter("details"))
    return blocks


def assert_v26_html_inventories(root, report):
    """Check compact supplements, core-only provenance and JSON-only excluded rows."""
    blocks = v26_html_appendices(root)
    appendix = report.appendices
    for block, items, headers in (
        (blocks[0], appendix.secondary_papers, ["编号 / 标题", "出处 / 路线", "一句话要点"]),
        (blocks[2], appendix.secondary_prs, ["PR", "标题 / 状态", "一句话要点"]),
    ):
        table = block.find("div/table")
        assert table is not None
        assert [visible(cell) for cell in table.findall("thead/tr/th")] == headers
        rows = table.findall("tbody/tr")
        assert len(rows) == len(items)
        for row, item in zip(rows, items, strict=True):
            assert len(row) == 3
            row_text = visible(row)
            assert item.title in row_text
            summary = visible(row[2])
            assert 0 < len(summary) <= 180
            assert item.light_summary.startswith(summary.removesuffix("…"))
            if len(item.light_summary) > 180:
                assert summary.endswith("…") and item.light_summary not in row_text
            assert item.relevance_reason not in row_text
            assert not row.findall(".//a[@class='ref-chip']")
            assert item.triage_decision == "supplement"
            if hasattr(item, "paper_id"):
                assert item.paper_id in visible(row[0])
                assert item.venue_or_year in visible(row[1])
            else:
                assert visible(row[0]) == f"{item.repository}#{item.number}"
                assert "开放" in visible(row[1])
    text = visible(root.find(".//body"))
    for item in [*appendix.excluded_papers, *appendix.excluded_prs]:
        assert item.source_id not in text and item.title not in text
    for block, count, unit in (
        (blocks[0], len(appendix.excluded_papers), "篇"),
        (blocks[2], len(appendix.excluded_prs), "条"),
    ):
        assert not block.findall("details")
        assert f"初筛排除 {count} {unit}" in visible(block)
        assert "完整排除台账见同任务 report.json" in visible(block)
    core_refs = {
        ref.ref_id for card in [*report.paper_cards, *report.pr_cards] for ref in card.evidence_refs
    }
    rows = blocks[1].findall(".//tbody/tr")
    assert {visible(row[0]) for row in rows} == core_refs
    assert len(rows) == len(core_refs)
    for item in [*appendix.secondary_papers, *appendix.secondary_prs]:
        for ref in item.evidence_refs:
            assert ref.ref_id not in visible(blocks[1])
            assert ref.quote_excerpt.split(":", 1)[0] not in text
    for card in [*report.paper_cards, *report.pr_cards]:
        rendered = [
            node
            for node in root.findall(".//article")
            if node.get("class", "").startswith("reading-card ")
            and visible(node.find("header/h4")) == card.title
        ]
        assert len(rendered) == 1
        footer = rendered[0].find("footer")
        assert footer is not None
        assert ("同类合并项：" in visible(footer)) is bool(card.merged_companions)
        for item in card.merged_companions:
            label = f"{item.repository}#{item.number}" if item.source_type == "pr" else item.title
            assert visible(footer).count(label) == 1
            assert item.relation_note in visible(footer)
    for issue in appendix.verification_issues:
        block = blocks[0 if issue.source_type == "paper" else 2]
        rows = [row for row in block.findall(".//tbody/tr") if visible(row[0]) == issue.source_id]
        assert len(rows) == 1
        assert [visible(cell) for cell in rows[0]] == [
            issue.source_id,
            issue.stage,
            "是" if issue.retryable else "否",
            issue.reason,
        ]
    assert "超过本轮深读预算" not in text
    hero = root.find(".//header[@class='hero']")
    assert hero is not None
    checked = len(appendix.secondary_papers) + len(appendix.secondary_prs)
    assert f"次要已检 {checked} 项" in [visible(pill) for pill in hero.iter("span")]
    return blocks


def v26_html_metrics(block):
    return {
        visible(row[0]): visible(row[1]) for row in block.findall(".//tbody/tr") if len(row) == 2
    }


@pytest.mark.parametrize("enveloped", [False, True])
def test_v26_typed_html_has_five_chapters_slim_appendices_and_static_csp(v26_report, enveloped):
    assert isinstance(v26_report, ResearchReportV2)
    assert v26_report.report_contract_revision == 3 and v26_report.audience == "agent"
    assert v26_report.delivery_gate.passed
    assert any(
        check.name == "exhaustive_coverage_complete" and check.passed
        for check in v26_report.delivery_gate.checks
    )
    report = (
        {
            "jobId": "html-v26-job",
            "days": 30,
            "audience": "agent",
            "reportV2": serialize_report_v2(v26_report),
        }
        if enveloped
        else v26_report
    )
    before = deepcopy(report)
    document = html_report(report)
    root = HTMLTree(document).root
    assert_v26_static_html(document, root)
    chapters = root.findall(".//article[@class='sheet']/section")
    assert [node.get("id") for node in chapters] == [
        "summary",
        "taxonomy",
        "routes",
        "roadmap",
        "appendices",
    ]
    assert [visible(node.find("h2")).split(".", 1)[0] for node in chapters] == [
        "1",
        "2",
        "3",
        "4",
        "5",
    ]
    blocks = assert_v26_html_inventories(root, v26_report)
    css = compact("".join(visible(style) for style in root.iter("style")))
    assert "@mediaprint{details,details[open]{display:block}" in css
    assert "details::details-content{content-visibility:visible}" in css
    assert "details>:not(summary){display:block}" in css
    assert v26_html_metrics(blocks[3]) == {
        "经典学术": "20",
        "近期学术": "7",
        "顶会录用检索": "2",
        "CCF-A 精读数": "0",
        "vLLM 历史": "0",
        "vLLM 近期": "21",
        "Ascend": "11",
        "日报语料命中": "13",
        "全文精读数": "3",
        "核查模式": "tiered_full",
        "全量无上限模式": "是",
        "核查是否完整": "是",
        "PR 时间窗（天）": "30",
        "PR 历史补检": "否",
        "论文候选总数": "20",
        "论文预筛排除数": "5",
        "核心入选论文数": "4",
        "核心论文已读数": "3",
        "同类合并论文数": "2",
        "次要参考论文数": "3",
        "次要论文已核查数": "3",
        "初筛排除论文数": "6",
        "PR 候选总数": "21",
        "PR 预筛排除数": "7",
        "核心入选 PR 数": "5",
        "核心 PR 已成卡数": "4",
        "同类合并 PR 数": "2",
        "次要参考 PR 数": "3",
        "次要 PR 已核查数": "3",
        "初筛排除 PR 数": "4",
        "分配预算（秒）": "900.0",
        "已用预算（秒）": "123.5",
        "分配图步骤数": "400",
        "已用图步骤数": "125",
        "停止原因": "all_candidates_verified",
        "通过": "通过",
        "未成卡 / 占位 PR 比例": "0.0%",
        "路线数": "2",
    }
    gate_text = visible(blocks[3])
    assert "弹性预算与停止原因" in gate_text
    assert "分层全量核查完整性 (exhaustive_coverage_complete)" in gate_text
    for check in v26_report.delivery_gate.checks:
        assert check.name in gate_text
    assert_balanced_brackets(visible(root.find(".//body")))
    assert html_report(report) == document and report == before


def test_v26_html_omitted_metrics_use_inventory_counts_or_unrecorded_state(v26_report):
    report = serialize_report_v2(v26_report)
    coverage = report["appendices"]["retrievalCoverageSummary"]
    omitted = {
        "uncappedMode": "全量无上限模式",
        "verificationComplete": "核查是否完整",
        "prWindowDays": "PR 时间窗（天）",
        "prHistoricalBackfillUsed": "PR 历史补检",
        "paperCandidatesTotal": "论文候选总数",
        "corePapersRead": "核心论文已读数",
        "secondaryPapersVerified": "次要论文已核查数",
        "prCandidatesTotal": "PR 候选总数",
        "corePrsCarded": "核心 PR 已成卡数",
        "secondaryPrsVerified": "次要 PR 已核查数",
        "budgetSecondsUsed": "已用预算（秒）",
        "maxGraphStepsUsed": "已用图步骤数",
        "stopReason": "停止原因",
    }
    fallback = {
        "paperPrefilteredCount": ("论文预筛排除数", "0"),
        "prPrefilteredCount": ("PR 预筛排除数", "0"),
        "corePapersTotal": ("核心入选论文数", "3"),
        "corePrsTotal": ("核心入选 PR 数", "4"),
        "mergedPapersCount": ("同类合并论文数", "2"),
        "mergedPrsCount": ("同类合并 PR 数", "2"),
        "secondaryPapersTotal": ("次要参考论文数", "3"),
        "secondaryPrsTotal": ("次要参考 PR 数", "3"),
        "excludedPapersCount": ("初筛排除论文数", "6"),
        "excludedPrsCount": ("初筛排除 PR 数", "4"),
    }
    for key in (*omitted, *fallback):
        coverage.pop(key)
    before = deepcopy(report)
    root = HTMLTree(html_report(report)).root
    metrics = v26_html_metrics(v26_html_appendices(root)[3])
    for label in omitted.values():
        assert metrics[label] == "未记录"
    for label, value in fallback.values():
        assert metrics[label] == value
    assert metrics["CCF-A 精读数"] == "0"
    assert metrics["分配预算（秒）"] == "900.0"
    assert report == before


@pytest.mark.parametrize(
    ("collection", "field", "block_index"),
    [
        ("secondaryPapers", "lightSummary", 0),
        ("secondaryPrs", "lightSummary", 2),
        ("excludedPapers", "reason", 0),
        ("excludedPrs", "reason", 2),
        ("verificationIssues", "reason", 0),
    ],
)
@pytest.mark.parametrize("payload", ["<script>alert(1)</script>", "<img src=x onerror=alert(1)>"])
def test_v26_html_appendix_prose_escapes_active_markup(
    v26_report, collection, field, block_index, payload
):
    report = serialize_report_v2(v26_report)
    report["appendices"][collection][0][field] = payload
    before = deepcopy(report)
    document = html_report(report)
    root = HTMLTree(document).root
    assert_v26_static_html(document, root)
    if collection.startswith("excluded"):
        assert payload not in visible(root) and escape(payload, quote=True) not in document
    else:
        assert payload in visible(v26_html_appendices(root)[block_index])
        assert escape(payload, quote=True) in document
    assert report == before


@pytest.mark.parametrize("hard_stop", [False, True])
def test_v26_html_displays_verification_state_and_exhaustive_gate(v26_report, hard_stop):
    coverage = v26_report.appendices.retrieval_coverage_summary
    if hard_stop:
        coverage.verification_complete = False
        coverage.stop_reason = "hard_time_limit"
        v26_report.delivery_gate = evaluate_delivery_gate(v26_report)
    before = v26_report.model_dump(mode="json")
    root = HTMLTree(html_report(v26_report)).root
    appendix_d = v26_html_appendices(root)[3]
    metrics = v26_html_metrics(appendix_d)
    assert metrics["核查是否完整"] == ("否" if hard_stop else "是")
    assert metrics["停止原因"] == ("hard_time_limit" if hard_stop else "all_candidates_verified")
    checks = [
        row
        for row in appendix_d.findall(".//tbody/tr")
        if "exhaustive_coverage_complete" in visible(row[0])
    ]
    assert len(checks) == 1
    assert visible(checks[0][0]) == "分层全量核查完整性 (exhaustive_coverage_complete)"
    assert visible(checks[0][1]) == ("未通过" if hard_stop else "通过")
    assert v26_report.model_dump(mode="json") == before


def test_v26_uncapped_html_keeps_40_core_60_supplements_and_omits_300_exclusions(
    v26_uncapped_report,
):
    report = v26_uncapped_report
    before = report.model_dump(mode="json")
    document = html_report(report)
    root = HTMLTree(document).root
    assert_v26_static_html(document, root)
    assert_v26_html_inventories(root, report)
    for css_class, cards, count in (
        ("reading-card paper-card", report.paper_cards, 15),
        ("reading-card pr-card", report.pr_cards, 25),
    ):
        rendered_cards = root.findall(f".//article[@class='{css_class}']")
        assert len(rendered_cards) == len(cards) == count
        card_text = "\n".join(visible(card) for card in rendered_cards)
        for card in cards:
            assert card.title in card_text
    text = visible(root.find(".//body"))
    assert len(report.route_chapters) == 8
    for route in report.route_chapters:
        assert route.title in text
    assert "-TAIL-END." not in visible(v26_html_appendices(root)[0])
    assert "-TAIL-END." not in visible(v26_html_appendices(root)[2])
    for item in [*report.appendices.excluded_papers, *report.appendices.excluded_prs]:
        assert item.source_id not in document and item.title not in document
    for opener, closer in (("（", "）"), ("(", ")"), ("【", "】"), ("[", "]")):
        assert opener in text and closer in text
    assert_balanced_brackets(text)
    assert report.model_dump(mode="json") == before


def assert_v26_pdf_exclusions(text, report):
    """No excluded identity may escape the JSON-only ledger, regardless of size."""
    text = compact(text)
    appendix = report.appendices
    for item in [*appendix.excluded_papers, *appendix.excluded_prs]:
        assert compact(item.source_id) not in text and compact(item.title) not in text
    assert f"初筛排除{len(appendix.excluded_papers)}篇" in text
    assert f"初筛排除{len(appendix.excluded_prs)}条" in text
    assert "预筛排除5篇" in text and "预筛排除7条" in text
    assert "完整排除台账见同任务report.json" in text
    assert "合计前40条" not in text and "PDF展示前" not in text


@pytest.mark.parametrize(
    ("paper_total", "pr_total"),
    [
        (6, 4),
        (20, 20),
        (5, 50),
        (50, 5),
        (100, 100),
        (0, 200),
        (200, 0),
    ],
)
def test_v26_pdf_only_summarizes_small_large_and_asymmetric_exclusion_ledgers(
    v26_report_factory, paper_total, pr_total, tmp_path, cjk_font
):
    reader_class = pytest.importorskip("pypdf").PdfReader
    report = v26_report_factory(
        core_papers=2,
        core_prs=2,
        secondary_papers=0,
        secondary_prs=0,
        excluded_papers=paper_total,
        excluded_prs=pr_total,
    )
    before = report.model_dump(mode="json")
    path = tmp_path / f"v26-exclusions-{paper_total}-{pr_total}.pdf"
    assert render_pdf(report, path, font_path=cjk_font) == path
    reader = reader_class(path)
    assert reader.pages
    text = "\n".join(page.extract_text() for page in reader.pages)
    assert_v26_pdf_exclusions(text, report)
    assert_balanced_brackets(text)
    assert report.model_dump(mode="json") == before


def v261_pdf_appendix_sections(story):
    from reportlab.platypus import Paragraph

    indices = [
        next(
            index
            for index, item in enumerate(story)
            if isinstance(item, Paragraph) and item.getPlainText().startswith(f"附录 {letter}：")
        )
        for letter in "ABCD"
    ]
    return {
        letter: story[start:end]
        for letter, start, end in zip("ABCD", indices, [*indices[1:], len(story)], strict=True)
    }


def assert_v261_pdf_story(story, report):
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import CondPageBreak, Paragraph, Table

    tables = [item for item in story if isinstance(item, Table)]
    # Measuring Appendix D must leave every original cell ready for build().
    assert tables and all(
        isinstance(cell, Paragraph) for table in tables for row in table._cellvalues for cell in row
    )
    sections = v261_pdf_appendix_sections(story)
    appendix = report.appendices
    for letter, items, headers in (
        ("A", appendix.secondary_papers, ["编号 / 标题", "出处 / 路线", "一句话要点"]),
        ("C", appendix.secondary_prs, ["PR", "标题 / 状态", "一句话要点"]),
    ):
        table = next(item for item in sections[letter] if isinstance(item, Table))
        assert [cell.getPlainText() for cell in table._cellvalues[0]] == headers
        assert table.repeatRows == table.splitByRow == 1
        assert len(table._cellvalues) == len(items) + 1
        for row, item in zip(table._cellvalues[1:], items, strict=True):
            assert len(row) == 3
            cells = [cell.getPlainText() for cell in row]
            assert item.title in " ".join(cells)
            assert item.light_summary.startswith(cells[2].removesuffix("…"))
            assert 0 < len(cells[2]) <= 180
            assert item.triage_decision == "supplement"
            if hasattr(item, "paper_id"):
                assert item.paper_id in cells[0] and item.venue_or_year in cells[1]
            else:
                assert cells[0] == f"{item.repository}#{item.number}" and "开放" in cells[1]
        section_text = " ".join(
            cell.getPlainText()
            for table in sections[letter]
            if isinstance(table, Table)
            for row in table._cellvalues
            for cell in row
        )
        for issue in appendix.verification_issues:
            if issue.source_type == ("paper" if letter == "A" else "pr"):
                assert issue.source_id in section_text
                assert issue.stage in section_text and issue.reason in section_text

    provenance = next(item for item in sections["B"] if isinstance(item, Table))
    core_refs = {
        ref.ref_id for card in [*report.paper_cards, *report.pr_cards] for ref in card.evidence_refs
    }
    assert len(provenance._cellvalues) == len(core_refs) + 1
    assert {row[0].getPlainText() for row in provenance._cellvalues[1:]} == core_refs
    provenance_text = " ".join(
        cell.getPlainText() for row in provenance._cellvalues for cell in row
    )
    for item in [*appendix.secondary_papers, *appendix.secondary_prs]:
        for ref in item.evidence_refs:
            assert ref.ref_id not in provenance_text
            assert ref.quote_excerpt.split(":", 1)[0] not in provenance_text

    for card in [*report.paper_cards, *report.pr_cards]:
        matches = [
            table for table in tables if card.title in table._cellvalues[0][0].getPlainText()
        ]
        assert len(matches) == 1
        tail = " ".join(cell.getPlainText() for row in matches[0]._cellvalues[1:] for cell in row)
        assert ("同类合并项：" in tail) is bool(card.merged_companions)
        for item in card.merged_companions:
            label = f"{item.repository}#{item.number}" if item.source_type == "pr" else item.title
            assert tail.count(label) == 1 and item.relation_note in tail

    heading = sections["D"][0]
    assert heading.getPlainText() == "附录 D：两级漏斗覆盖、弹性预算与交付门禁核查详情"
    index = story.index(heading)
    page_break = story[index - 1]
    assert isinstance(page_break, CondPageBreak)
    assert 0 < page_break.height <= A4[1] - 106
    assert [item for item in story[index - 1 :] if isinstance(item, CondPageBreak)] == [page_break]
    grid = sections["D"][1]
    assert isinstance(grid, Table)
    assert [cell.getPlainText() for cell in grid._cellvalues[0]] == ["指标", "数值", "指标", "数值"]
    assert all(len(row) == 4 for row in grid._cellvalues)
    assert grid._colWidths == pytest.approx(
        [(A4[0] - 84) * part / 100 for part in (28, 22, 28, 22)]
    )
    metrics = {
        row[column].getPlainText(): row[column + 1].getPlainText()
        for row in grid._cellvalues[1:]
        for column in (0, 2)
        if row[column].getPlainText()
    }
    coverage = appendix.retrieval_coverage_summary
    assert metrics == {
        "经典学术": str(coverage.academic_classic_fetched),
        "近期学术": "7",
        "顶会录用检索": "2",
        "CCF-A 精读数": "0",
        "vLLM 历史": "0",
        "vLLM 近期": str(coverage.vllm_recent_fetched),
        "Ascend": "11",
        "日报语料命中": "13",
        "全文精读数": str(len(report.paper_cards)),
        "核查模式": "tiered_full",
        "全量无上限模式": "是",
        "核查是否完整": "是",
        "PR 时间窗（天）": "30",
        "PR 历史补检": "否",
        "论文候选总数": str(coverage.paper_candidates_total),
        "论文预筛排除数": "5",
        "核心入选论文数": str(coverage.core_papers_total),
        "核心论文已读数": str(len(report.paper_cards)),
        "同类合并论文数": "2",
        "次要参考论文数": str(len(appendix.secondary_papers)),
        "次要论文已核查数": str(len(appendix.secondary_papers)),
        "初筛排除论文数": str(len(appendix.excluded_papers)),
        "PR 候选总数": str(coverage.pr_candidates_total),
        "PR 预筛排除数": "7",
        "核心入选 PR 数": str(coverage.core_prs_total),
        "核心 PR 已成卡数": str(len(report.pr_cards)),
        "同类合并 PR 数": "2",
        "次要参考 PR 数": str(len(appendix.secondary_prs)),
        "次要 PR 已核查数": str(len(appendix.secondary_prs)),
        "初筛排除 PR 数": str(len(appendix.excluded_prs)),
        "分配预算（秒）": "900.0",
        "已用预算（秒）": "123.5",
        "分配图步骤数": "400",
        "已用图步骤数": "125",
        "停止原因": "all_candidates_verified",
    }
    checks = next(
        item
        for item in sections["D"]
        if isinstance(item, Table) and item._cellvalues[0][0].getPlainText() == "检查项"
    )
    assert len(checks._colWidths) == 3
    for check in report.delivery_gate.checks:
        assert any(check.name in row[0].getPlainText() for row in checks._cellvalues[1:])
    assert any(
        isinstance(item, Paragraph) and "report.json" in item.getPlainText()
        for item in sections["D"]
    )
    return sections


def test_v26_uncapped_pdf_splits_toc_and_keeps_compact_supplements_without_excluded_rows(
    v26_uncapped_report, capture_pdf, tmp_path, cjk_font
):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.platypus import BaseDocTemplate, LongTable, SimpleDocTemplate, Table

    reader_class = pytest.importorskip("pypdf").PdfReader
    report = v26_uncapped_report
    before = report.model_dump(mode="json")
    real_base_build, real_simple_build = BaseDocTemplate.build, SimpleDocTemplate.build
    story, _ = capture_pdf(report)
    sections = assert_v261_pdf_story(story, report)
    tables = [item for item in story if isinstance(item, Table)]
    toc = next(
        table for table in tables if table._cellvalues[0][0].getPlainText() == "章节索引 / 路线速览"
    )
    assert len(toc._colWidths) == 1
    assert toc.repeatRows == toc.splitByRow == 1
    route_rows = [
        row for row in toc._cellvalues[1:] if re.match(r"^3\.\d+ ", row[0].getPlainText())
    ]
    assert len(route_rows) == len(report.route_chapters) == 8
    assert len(toc._cellvalues) == 1 + 5 + 8
    for row, route in zip(route_rows, report.route_chapters, strict=True):
        assert route.title in row[0].getPlainText()
    # Force a short frame so eight routes exercise actual ReportLab row splitting.
    measured_toc = deepcopy(toc)
    canvas = Canvas(BytesIO())
    measured_toc.wrapOn(canvas, A4[0] - 84, A4[1])
    pieces = measured_toc.splitOn(canvas, A4[0] - 84, 180)
    assert len(pieces) == 2
    split_rows = [
        " ".join(
            paragraph.getPlainText()
            for paragraph in (row[0] if isinstance(row[0], (tuple, list)) else [row[0]])
        )
        for piece in pieces
        for row in piece._cellvalues[1:]
    ]
    for route in report.route_chapters:
        assert sum(route.title in row for row in split_rows) == 1
    assert all(hasattr(row[0], "getPlainText") for row in toc._cellvalues)
    provenance = next(item for item in sections["B"] if isinstance(item, Table))
    assert isinstance(provenance, LongTable) and len(provenance._cellvalues) == 41
    assert provenance.repeatRows == provenance.splitByRow == 1

    # Restore real export after capture_pdf's pre-build inspection.
    with (
        patch.object(BaseDocTemplate, "build", real_base_build),
        patch.object(SimpleDocTemplate, "build", real_simple_build),
    ):
        path = render_pdf(report, tmp_path / "v261-uncapped.pdf", font_path=cjk_font)
    reader = reader_class(path)
    text = "\n".join(page.extract_text() for page in reader.pages)
    extracted = compact(text)
    for cards, count in ((report.paper_cards, 15), (report.pr_cards, 25)):
        assert len(cards) == count
        for card in cards:
            assert compact(card.title) in extracted
    for items in (report.appendices.secondary_papers, report.appendices.secondary_prs):
        assert len(items) == 30
        for item in items:
            assert compact(item.title) in extracted
            assert compact(item.light_summary[:100]) in extracted
            assert compact(item.light_summary) not in extracted
    assert "SECONDARY-PAPER-00-TAIL-END." not in extracted
    assert "SECONDARY-PR-29-TAIL-END." not in extracted
    assert_v26_pdf_exclusions(text, report)
    for item in [*report.appendices.secondary_papers, *report.appendices.secondary_prs]:
        for ref in item.evidence_refs:
            assert compact(ref.quote_excerpt.split(":", 1)[0]) not in extracted
    for check in report.delivery_gate.checks:
        assert check.name in extracted
    for opener, closer in (("（", "）"), ("(", ")"), ("【", "】"), ("[", "]")):
        assert opener in text and closer in text
    assert_balanced_brackets(text)
    assert report.model_dump(mode="json") == before


def test_v261_realistic_pdf_page_budget_and_html_slimness(capture_pdf, tmp_path, cjk_font):
    from reportlab.platypus import BaseDocTemplate, SimpleDocTemplate
    from test_markdown_report import make_v261_realistic_report

    reader_class = pytest.importorskip("pypdf").PdfReader
    report = make_v261_realistic_report()
    before = report.model_dump(mode="json")
    appendix = report.appendices
    assert len(report.paper_cards) == 6 and len(report.pr_cards) == 8
    assert len(appendix.merged_items) == 4
    assert len(appendix.secondary_papers) + len(appendix.secondary_prs) == 15
    assert len(appendix.excluded_papers) + len(appendix.excluded_prs) == 200
    assert sum(len(card.evidence_refs) for card in [*report.paper_cards, *report.pr_cards]) == 24
    assert (
        sum(
            len(item.evidence_refs)
            for item in [*appendix.secondary_papers, *appendix.secondary_prs]
        )
        == 40
    )
    document = html_report(report)
    root = HTMLTree(document).root
    assert len(document) <= 150_000
    assert_v26_static_html(document, root)
    blocks = assert_v26_html_inventories(root, report)
    assert len(blocks[1].findall(".//tbody/tr")) == 24
    for item in [*appendix.excluded_papers, *appendix.excluded_prs]:
        assert item.source_id not in document and item.title not in document
    for item in [*appendix.secondary_papers, *appendix.secondary_prs]:
        for ref in item.evidence_refs:
            assert ref.quote_excerpt.split(":", 1)[0] not in document
    assert_balanced_brackets(visible(root.find(".//body")))

    real_base_build, real_simple_build = BaseDocTemplate.build, SimpleDocTemplate.build
    story, _ = capture_pdf(report)
    assert_v261_pdf_story(story, report)
    with (
        patch.object(BaseDocTemplate, "build", real_base_build),
        patch.object(SimpleDocTemplate, "build", real_simple_build),
    ):
        path = render_pdf(report, tmp_path / "v261-realistic.pdf", font_path=cjk_font)
    reader = reader_class(path)
    assert 6 <= len(reader.pages) <= 28
    text = "\n".join(page.extract_text() for page in reader.pages)
    extracted = compact(text)
    assert_v26_pdf_exclusions(text, report)
    for card in [*report.paper_cards, *report.pr_cards]:
        assert compact(card.title) in extracted
    for item in [*appendix.secondary_papers, *appendix.secondary_prs]:
        assert compact(item.title) in extracted
        for ref in item.evidence_refs:
            assert compact(ref.quote_excerpt.split(":", 1)[0]) not in extracted
    assert "同类合并项：" in extracted
    assert "核心证据引文溯源目录" in extracted and "report.json" in extracted
    assert_balanced_brackets(text)
    assert report.model_dump(mode="json") == before


def test_v261_supplementary_rows_keep_safe_links_in_html_and_pdf(v26_report, capture_pdf):
    from reportlab.platypus import Table

    paper = v26_report.appendices.secondary_papers[0]
    pr = v26_report.appendices.secondary_prs[0]
    paper.url = "https://example.test/supplementary-paper"
    pr.url = "https://example.test/supplementary-pr"
    before = v26_report.model_dump(mode="json")
    document = html_report(v26_report)
    root = HTMLTree(document).root
    blocks = assert_v26_html_inventories(root, v26_report)
    story, _ = capture_pdf(v26_report)
    sections = assert_v261_pdf_story(story, v26_report)
    for block, letter, item in ((blocks[0], "A", paper), (blocks[2], "C", pr)):
        rows = block.findall("div/table/tbody/tr")
        anchors = rows[0].findall(".//a")
        assert len(anchors) == 1
        assert anchors[0].get("href") == item.url
        assert anchors[0].get("target") == "_blank"
        assert set(anchors[0].get("rel").split()) == {"noopener", "noreferrer"}
        table = next(flowable for flowable in sections[letter] if isinstance(flowable, Table))
        assert sum(f'<link href="{item.url}"' in cell.text for cell in table._cellvalues[1]) == 1
    assert not root.findall(".//script")
    assert all(not key.lower().startswith("on") for node in root.iter() for key in node.attrib)
    assert_balanced_brackets(visible(root.find(".//body")))
    assert v26_report.model_dump(mode="json") == before


def test_v261_secondary_ref_namespace_cannot_poison_core_html_or_pdf(v26_report, capture_pdf):
    from reportlab.platypus import Table

    report = serialize_report_v2(v26_report)
    appendix = report["appendices"]
    core = report["paperCards"][0]["evidenceRefs"][0]
    poison = dict(
        appendix["secondaryPapers"][0]["evidenceRefs"][0],
        refId=core["refId"],
        quoteExcerpt="SECONDARY-NAMESPACE-POISON must never replace core provenance.",
        sourceUrl="https://example.test/secondary-poison",
    )
    appendix["evidenceCatalog"].insert(0, poison)
    appendix["secondaryPapers"][0]["evidenceRefs"].append(deepcopy(poison))
    before = deepcopy(report)
    document = html_report(report)
    root = HTMLTree(document).root
    provenance = v26_html_appendices(root)[1]
    target = provenance.find(f".//tr[@id='ev-{core['refId']}']")
    assert target is not None
    marker = core["quoteExcerpt"].split(":", 1)[0]
    assert marker in visible(target)
    assert core["sourceId"] in visible(target)
    assert "SECONDARY-NAMESPACE-POISON" not in document
    assert "https://example.test/secondary-poison" not in document
    assert not root.findall(".//script")
    assert all(not key.lower().startswith("on") for node in root.iter() for key in node.attrib)
    for item in appendix["secondaryPapers"] + appendix["secondaryPrs"]:
        for ref in item["evidenceRefs"]:
            if ref["refId"] != core["refId"]:
                assert ref["refId"] not in visible(provenance)
    story, _ = capture_pdf(report)
    section = v261_pdf_appendix_sections(story)["B"]
    table = next(item for item in section if isinstance(item, Table))
    target_rows = [row for row in table._cellvalues[1:] if row[0].getPlainText() == core["refId"]]
    assert len(target_rows) == 1
    assert marker in target_rows[0][2].getPlainText()
    assert "SECONDARY-NAMESPACE-POISON" not in " ".join(
        cell.getPlainText() for row in table._cellvalues for cell in row
    )
    assert "secondary-poison" not in " ".join(
        cell.text for row in table._cellvalues for cell in row
    )
    assert report == before


def test_v26_detection_keeps_v25_and_historical_rendering_branches(v25_report, rich_report):
    v25_before = deepcopy(v25_report)
    rich_before = rich_report.model_dump(mode="json")
    assert _v2_context(v25_report)["is_v26"] is False
    assert _v2_context(rich_report)["is_v26"] is False
    assert v25_report == v25_before
    assert rich_report.model_dump(mode="json") == rich_before


@pytest.mark.parametrize(
    ("payload", "nested_key"),
    [
        (payload, nested_key)
        for nested_key in (None, "reportV2", "report_v2")
        for payload in [
            None,
            "invalid",
            [],
            {},
            {"schemaVersion": "research-report-v2"},
            {"executiveSummary": {}, "routeChapters": []},
            {"executiveSummary": None, "routeChapters": []},
            {"executiveSummary": None, "routeChapters": "bad"},
            {"executiveSummary": {"directAnswer": "x"}},
            {"executiveSummary": {"directAnswer": "x"}, "routeChapters": "bad"},
            {"executive_summary": {}, "route_chapters": []},
            {"executiveSummary": {"unrelated": "x"}, "routeChapters": []},
            {"routeChapters": [{"routeId": "draft-route"}]},
        ]
        if nested_key is not None or payload != {"schemaVersion": "research-report-v2"}
    ]
    + [
        (
            {"schemaVersion": "research-report-v2", "secondaryPapers": [{"paperId": "secondary"}]},
            None,
        ),
        ({"schemaVersion": "research-report-v2", "executiveSummary": None}, None),
    ],
)
def test_invalid_partial_v2_payloads_are_rejected(payload, nested_key):
    report = {nested_key: payload} if nested_key else payload
    before = deepcopy(report)
    assert _is_v2_payload(payload) is False
    assert is_v2_report(report) is False
    assert extract_v2_report(report) is None
    assert report == before


@pytest.mark.parametrize("snake_case", [False, True])
@pytest.mark.parametrize(
    "core",
    [
        {},
        {"paperCards": [{"paperId": "draft-paper"}]},
        {"routeChapters": [], "paperCards": [{"paperId": "draft-paper"}]},
    ],
)
def test_schema_tagged_standalone_minimal_v2_drafts(core, snake_case):
    report = {"schemaVersion": "research-report-v2", **core}
    if snake_case:
        report = _normalize_v2(report)
    before = deepcopy(report)
    assert _is_v2_payload(report) is False
    assert is_v2_report(report) is True
    assert extract_v2_report(report) == _normalize_v2(report)
    assert report == before


@pytest.mark.parametrize("snake_case", [False, True])
@pytest.mark.parametrize(
    "core",
    [
        {"routeChapters": [{"routeId": "draft-route"}]},
        {"paperCards": [{"paperId": "draft-paper"}]},
        {"prCards": [{"prId": "draft-pr"}]},
        {"executiveSummary": {"directAnswer": "Draft answer"}},
        {"executiveSummary": {"keyTakeaways": ["Draft takeaway"]}},
        {"executiveSummary": {"decisionMatrix": [{"routeId": "draft-route"}]}},
    ],
)
def test_minimal_v2_drafts_require_substantive_core_content(core, snake_case):
    report = {"executiveSummary": {}, "routeChapters": [], **core}
    if snake_case:
        report = _normalize_v2(report)
    before = deepcopy(report)
    assert _is_v2_payload(report) is True
    assert is_v2_report(report) is True
    assert extract_v2_report(report) == _normalize_v2(report)
    assert report == before


def test_v2_detection_accepts_existing_rendering_fixtures(v2, rich_report, v25_report, v26_report):
    for report in (v2, rich_report, v25_report, v26_report):
        before = deepcopy(report)
        empty_routes = _normalize_v2(report)
        empty_routes["route_chapters"] = []
        serialized = serialize_report_v2(report) if isinstance(report, ResearchReportV2) else report
        for payload in (report, serialized, empty_routes):
            assert _is_v2_payload(payload) is True
            assert is_v2_report(payload) is True
            assert extract_v2_report(payload) is not None
        assert report == before


@pytest.mark.parametrize("reverse_fields", [False, True])
@pytest.mark.parametrize(
    ("camel_state", "snake_state", "expected"),
    [
        ("valid", "valid", "camel answer"),
        ("valid", "empty", "camel answer"),
        ("valid", "null", "camel answer"),
        ("empty", "valid", "snake answer"),
        ("partial", "valid", "snake answer"),
        ("null", "valid", "snake answer"),
        ("invalid", "valid", "snake answer"),
        ("empty", "partial", None),
    ],
)
def test_nested_v2_aliases_select_valid_payload_deterministically(
    camel_state, snake_state, expected, reverse_fields
):
    invalid = {
        "empty": {},
        "partial": {"schemaVersion": "research-report-v2"},
        "null": None,
        "invalid": "bad",
    }
    report = {
        key: {"executiveSummary": {"directAnswer": answer}, "routeChapters": []}
        if state == "valid"
        else invalid[state]
        for key, state, answer in (
            ("reportV2", camel_state, "camel answer"),
            ("report_v2", snake_state, "snake answer"),
        )
    }
    if reverse_fields:
        report = dict(reversed(report.items()))
    # Invalid nested payloads must not be mistaken for this outer V2-like draft.
    report.update(executiveSummary={"directAnswer": "outer answer"}, routeChapters=[])
    before = deepcopy(report)
    assert is_v2_report(report) is (expected is not None)
    data = extract_v2_report(report)
    if expected is None:
        assert data is None
    else:
        assert data["executive_summary"]["direct_answer"] == expected
        assert expected in html_report(report)
        data["executive_summary"]["direct_answer"] = "Detached mutation"
    assert report == before


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"schemaVersion": "research-report-v2"},
        {"executiveSummary": {}, "routeChapters": []},
        {"executiveSummary": None, "routeChapters": "bad"},
        {"executiveSummary": {"directAnswer": "x"}},
    ],
)
def test_invalid_nested_v2_preserves_legacy_html(legacy_report, payload):
    expected = html_report(legacy_report)
    report = {**deepcopy(legacy_report), "reportV2": payload}
    before = deepcopy(report)
    assert html_report(report) == expected
    assert report == before


@pytest.mark.parametrize("camel_value", [30, None, "bad"])
def test_normalize_v2_camel_aliases_win_regardless_of_insertion_order(camel_value):
    fields = {"requestedDays": camel_value, "requested_days": 14}
    expected = {"requested_days": camel_value}
    for report in (fields, dict(reversed(fields.items()))):
        before = deepcopy(report)
        assert _normalize_v2(report) == expected
        assert report == before
    nested = {"reportV2": fields, "report_v2": {"requestedDays": 7}}
    for report in (nested, dict(reversed(nested.items()))):
        before = deepcopy(report)
        assert _normalize_v2(report) == {"report_v2": expected}
        assert report == before
