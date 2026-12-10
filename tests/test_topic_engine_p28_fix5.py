"""Audit4 tri-state syntax routing; all fixtures and callbacks are offline."""

import json
from copy import deepcopy
from pathlib import Path

import pytest
import test_topic_engine_p28_fix4 as fix4
import test_topic_engine_p28_fix6 as fix6
import test_topic_research_synthesis as fixture

from sage_vllm_daily.topics import research_synthesis as synthesis

PREVIOUS = "延迟下降 20%。"
GOLD = json.loads(
    (Path(__file__).parent / "fixtures/topic_engine_p28_fix4_cases.json").read_text(
        encoding="utf-8"
    )
)
AMBIGUOUS = [
    "Under the measured workload, the latency distribution.",
    "基于最新测量结果。",
    "基于多卡实验数据。",
    "针对高并发长上下文配置。",
    "围绕动态批处理方案。",
    "结合异构节点负载特征。",
    "基于最新观测日志。",
    "针对新型体系结构。",
    "围绕跨机传输边界。",
    "结合不同设备的性能画像。",
    "基于动态编排方案。",
    "结合自适应调度架构。",
    "For long contexts, the memory overhead.",
    "With high concurrency, a scheduling policy.",
    "During decoding, the cache configuration.",
    "Under bursty traffic, the queueing behavior.",
    "In the evaluated cluster, its resource utilization.",
    "Under the measured workload, their interoperability.",
    "With bursty traffic, our cache occupancy.",
    "During inference, this policy complexity.",
    "基于最新测量结果，缓存一致性方案。",
]
FRAGMENTS = [
    "关于自适应批处理策略。",
    "关于长上下文场景。",
    "关于新型架构。",
    "关于实验方法。",
    "关于故障分析。",
    "关于因果机制。",
    "关于部署问题。",
    "关于系统优化。",
    "此外，实验表明；",
    "同时，结果表明：",
    "上述两项指标在集群上。",
    "但在多节点下仍",
    "吞吐量能够",
    "对于多节点部署而言。",
    "就该部署而言。",
    "在较高并发条件下。",
    "在缓存启用后。",
    "此外，",
    "因此，",
    "实验发现（",
    "作者指出“",
    "Under the tested workload",
    "The experiments show that",
    "However, the system still",
]
NEW_COMPLETE = [
    "基于测量日志调整粒度。",
    "针对尾部延迟压缩批次。",
    "围绕存储瓶颈拆分流水线。",
    "结合请求分布调配线程。",
    "基于追踪数据裁剪依赖。",
    "针对设备差异迁移任务。",
    "基于最新测量结果，吞吐量提高 20%。",
    "关于自适应批处理策略，该方法减少排队。",
    "基于前述结果，缓存占用减少。",
    "Under a varied workload, requests accumulate.",
    "With high concurrency, allocations fluctuate.",
    "During decoding, execution overlaps.",
    "For long contexts, waiting times diverge.",
    "Under uneven arrivals, queues oscillate.",
    "After cache eviction, throughput rebounds.",
    "Under the tested workload, the latency drops.",
    "Under bursty traffic, the cache warms.",
    "During decoding, the scheduler adapts.",
    "With high concurrency, the queue drains.",
    "For long contexts, the throughput stabilizes.",
    "With high concurrency, the memory usage grows.",
    "In the evaluated setup, latency remains unchanged.",
    "Under the tested workload, the scheduler can adapt.",
]
COMPLETE = list(
    dict.fromkeys(
        [
            *GOLD["complete"],
            *fix4.CHINESE_COMPLETE,
            *NEW_COMPLETE,
            *[f"Under the tested workload, latency {verb}." for verb in fix4.OPEN_VERBS],
        ]
    )
)
# Fix6 preserves all unsplit Chinese boundaries and requires review, including
# apparent action-object sentences. Definite English noun phrases are fragments.
FRAGMENTS += [text for text in AMBIGUOUS if text in fix6.ENGLISH_NOMINALS]
AMBIGUOUS = list(
    dict.fromkeys(
        [
            *(text for text in AMBIGUOUS if text not in fix6.ENGLISH_NOMINALS),
            *(text for text in COMPLETE if text in fix6.AMBIGUOUS),
        ]
    )
)
COMPLETE = [text for text in COMPLETE if text not in fix6.AMBIGUOUS]


def retain(text):
    return synthesis._retain_draft(
        {"abstract": PREVIOUS + text},
        [
            {
                "path": "abstract",
                "claim": "另一个已撤回结果",
                "context": "另一个已撤回结果",
                "sourceIds": ["p"],
                "reasonCode": "numeric_binding_unverified",
            }
        ],
    )


@pytest.mark.parametrize("text", AMBIGUOUS)
def test_ambiguous_nominal_phrases_are_not_complete_claims(text):
    assert synthesis._clause_state(text, previous=PREVIOUS) == "ambiguous"
    assert not synthesis._orphaned_sentence(text, previous=PREVIOUS)


@pytest.mark.parametrize("text", FRAGMENTS)
def test_definite_fragments_have_an_explicit_state(text):
    assert synthesis._clause_state(text, previous=PREVIOUS) == "fragment"
    assert synthesis._orphaned_sentence(text, previous=PREVIOUS)


@pytest.mark.parametrize(
    "text,state,code",
    [
        *[(text, "ambiguous", "ambiguous_clause_needs_review") for text in AMBIGUOUS],
        *[(text, "fragment", "dangling_clause_isolated") for text in FRAGMENTS],
    ],
)
def test_three_state_routing_preserves_original_text_and_structured_receipts(text, state, code):
    body = retain(text)
    assert body["abstract"] == PREVIOUS + (text if state == "ambiguous" else "") + "待人工复核。"
    receipt = next(row for row in body["needsReview"] if row.get("claim") == text)
    assert receipt["path"] == receipt["field"] == "abstract"
    assert receipt["sourceIds"] == ["p"]
    assert receipt["reasonCode"] == "semantic_fragment_unverified"
    assert receipt["diagnosticCode"] == code
    assert synthesis._clause_state(text, previous=PREVIOUS) == state
    assert body["abstract"].count("待人工复核。") == 1


@pytest.mark.parametrize("text", COMPLETE)
def test_complete_statements_are_never_quarantined(text):
    assert synthesis._clause_state(text, previous=PREVIOUS) == "complete"
    assert not synthesis._orphaned_sentence(text, previous=PREVIOUS)
    body = retain(text)
    assert body["abstract"] == PREVIOUS + text + "待人工复核。"
    assert not any(row.get("claim") == text for row in body["needsReview"])


@pytest.mark.parametrize("text", GOLD["fragments"])
def test_all_prior_incomplete_controls_keep_the_current_routing_and_original_receipt(text):
    ambiguous = text in fix6.AMBIGUOUS
    assert synthesis._clause_state(text, previous=PREVIOUS) == (
        "ambiguous" if ambiguous else "fragment"
    )
    assert synthesis._orphaned_sentence(text, previous=PREVIOUS) is not ambiguous
    body = retain(text)
    assert body["abstract"] == PREVIOUS + (text if ambiguous else "") + "待人工复核。"
    assert any(
        row.get("claim") == text
        and row.get("diagnosticCode")
        == ("ambiguous_clause_needs_review" if ambiguous else "dangling_clause_isolated")
        for row in body["needsReview"]
    )


@pytest.mark.parametrize("text", AMBIGUOUS[:6])
def test_ambiguous_predecessor_cannot_supply_a_connective_conclusion(text):
    body = retain(text + "并降低开销。")
    assert body["abstract"] == PREVIOUS + text + "待人工复核。"
    isolated = [row for row in body["needsReview"] if row.get("diagnosticCode")]
    assert {row["diagnosticCode"] for row in isolated} == {
        "ambiguous_clause_needs_review",
        "dangling_clause_isolated",
    }


def test_new_receipts_survive_strict_draft_validation_and_revision():
    paper = {"id": "p", "summary": "Latency decreased by 20%."}
    text = AMBIGUOUS[0]
    draft = {
        "abstract": PREVIOUS + text,
        "abstractSourceIds": ["p"],
        "researchQuestions": ["测量边界是什么？"],
        "sections": [
            {"title": "证据边界", "paragraphs": ["仅限原文给定条件。"], "sourceIds": ["p"]}
        ],
        "taxonomy": [],
        "gaps": [],
    }
    body = synthesis._retain_draft(
        draft,
        [
            {
                "path": "abstract",
                "claim": "另一条撤回结果",
                "context": "另一条撤回结果",
                "sourceIds": ["p"],
                "reasonCode": "numeric_binding_unverified",
            }
        ],
    )
    validated = synthesis.ResearchDraft.model_validate(body).model_dump()
    assert synthesis.validate_research_bindings(
        validated, [fixture.reading(paper)], [paper], allow_local=True
    )
    current = deepcopy(validated)
    current.pop("needsReview")
    current["abstract"] = "时延改善仅限作者给定条件。"
    carried = synthesis._retain_unresolved_semantic_warnings(current, validated)
    receipt = next(
        row
        for row in carried["needsReview"]
        if row.get("diagnosticCode") == "ambiguous_clause_needs_review"
    )
    assert receipt["claim"] == text and receipt["relocationStatus"] == "unlocated"


def test_syntax_completeness_does_not_resurrect_a_rejected_numeric_result():
    text = "基于上述设置，吞吐量提高 999%。"
    warning = {
        "path": "abstract",
        "claim": "吞吐量提高 999%",
        "context": text,
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    body = synthesis._retain_draft({"abstract": PREVIOUS + text}, [warning])
    assert "999" not in body["abstract"]
    assert any("999" in row["claim"] for row in body["needsReview"])


def test_an_english_period_before_chinese_prose_is_a_real_sentence_boundary():
    ambiguous = fix6.ENGLISH_NOMINALS[0]
    following = "该方法仍需独立验证。"
    body = retain(ambiguous + following)
    assert body["abstract"] == PREVIOUS + following + "待人工复核。"
    assert any(row.get("claim") == ambiguous for row in body["needsReview"])


@pytest.mark.parametrize(
    "text", ["latency is 20.5 ms.", "tensor.shape remains unchanged.", "`命名空间.方法` 保持不变。"]
)
def test_sentence_boundaries_preserve_decimals_and_literal_identifiers(text):
    assert [text[start:stop] for start, _, stop in synthesis._text_spans(text)] == [text]
