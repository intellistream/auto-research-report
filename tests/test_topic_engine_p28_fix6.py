"""Fix6's non-destructive syntax contract, with offline end-to-end receipts."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from sage_vllm_daily.topics import research_synthesis as synthesis
from sage_vllm_daily.topics.verification import Deadline

PREVIOUS = "延迟下降 20%。"
NOTICE = "待人工复核。"
GOLD = json.loads(
    (Path(__file__).parent / "fixtures/topic_engine_p28_fix4_cases.json").read_text(
        encoding="utf-8"
    )
)
# Explicit oracle: these include both genuine actions and nominal phrases.
# A word's presence must never decide which unsplit Chinese sentence to delete.
AMBIGUOUS = [
    "基于追踪日志合并算子。",
    "针对设备约束切分任务。",
    "基于上述设置优化部署。",
    "针对异步调度参数。",
    "基于最新测量结果。",
    "基于上述实验设置。",
    "基于多设备测量记录。",
    "围绕低延迟服务流程。",
    "结合线上请求特征。",
    "基于测量日志调整粒度。",
    "针对尾部延迟压缩批次。",
    "围绕存储瓶颈拆分流水线。",
    "结合请求分布调配线程。",
    "基于追踪数据裁剪依赖。",
    "针对设备差异迁移任务。",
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
    "针对混合流量场景。",
    "此外，基于上述实验设置。",
    "基于提高吞吐量的实验设置。",
    "基于缓存优化提高吞吐量。",
    "针对长上下文重构缓存。",
    "围绕多节点场景改进调度。",
    "结合上述策略简化部署。",
    "基于上述设置加速推理。",
    "针对多节点场景实现隔离。",
    "结合上述机制支持扩展。",
    "基于上述设置完成调度。",
    "针对长上下文扩展缓存。",
    "围绕多节点场景调整配置。",
    "结合上述策略压缩显存。",
    "针对不同负载隔离任务。",
    "基于上述策略调度请求。",
    "结合上述策略复用缓存。",
    "基于上述设置减少同步。",
    "针对长上下文降低开销。",
    "围绕多节点场景提升吞吐。",
    "结合上述策略缓解拥塞。",
    "基于上述设置编排部署。",
    "针对长上下文校准配置。",
    "围绕多节点场景裁剪策略。",
    "结合上述策略重排部署。",
    "基于上述设置优化系统的部署流程。",
]
ENGLISH_NOMINALS = [
    "Under the measured workload, the latency distribution.",
    "After prefill, the allocation footprint.",
    "Under mixed batches, an execution profile.",
    "During migration, the transfer duration.",
    "With multiple tenants, the scheduling policy.",
    "For concurrent requests, a latency histogram.",
    "For long contexts, the memory overhead.",
    "With high concurrency, a scheduling policy.",
    "During decoding, the cache configuration.",
    "Under bursty traffic, the queueing behavior.",
    "In the evaluated cluster, its resource utilization.",
    "Under the measured workload, their interoperability.",
    "With bursty traffic, our cache occupancy.",
    "During inference, this policy complexity.",
]
FRAGMENTS = list(
    dict.fromkeys(
        [
            *(text for text in GOLD["fragments"] if text not in AMBIGUOUS),
            *ENGLISH_NOMINALS,
            "关于自适应批处理策略。",
            "关于混合精度执行方式。",
            "关于另一种全新调度架构。",
            "就该部署而言。",
            "在缓存启用后。",
            "在缓存开启时。",
            "该系统在集群中。",
            "延迟在测量窗口内。",
            "Under contention, the requests can",
            "During execution, the allocations still",
            "基于实测结果，吞吐量仍",
            "基于追踪日志合并算子",
            "针对设备约束切分任务，",
            "结合实验发现（",
        ]
    )
)
COMPLETE = list(
    dict.fromkeys(
        [
            *(text for text in GOLD["complete"] if text not in AMBIGUOUS),
            "Under the tested workload, latency stabilizes.",
            "Under elevated contention, requests accumulate.",
            "During sustained decoding, allocations fluctuate.",
            "For asynchronous dispatch, execution overlaps.",
            "With concurrent clients, waiting times diverge.",
            "Under uneven arrivals, queues oscillate.",
            "After cache eviction, throughput rebounds.",
            "Under the tested workload, throughput increases.",
            "作者指出“该方法提高吞吐量”。",
            "实验发现（延迟下降）。",
            "基于上述设置，吞吐量提高。",
            "Under the measured workload, the latency drops.",
            "Under heavy load, the queue drains.",
            "During decoding, the cache warms.",
            "With bursty traffic, the throughput stabilizes.",
            "Under contention, the requests accumulate.",
            "During execution, the allocations fluctuate.",
            "基于实测结果，吞吐量提高。",
            "针对多卡场景，队列长度下降。",
            "Under contention, these requests accumulate.",
            "During execution, those allocations fluctuate.",
            "With concurrent clients, their waiting times diverge.",
            "Under uneven arrivals, our queues oscillate.",
            "With overlapping kernels, the executions overlap.",
            "During migration, these transfers stall.",
            "Under contention, their workers compete.",
            "After rescheduling, our requests progress.",
            "Under steady load, the waiting times diverge.",
            "For long contexts, the memory usage grows.",
            "Under contention, the requests are delayed.",
            "During execution, their allocations can fluctuate.",
            "During decoding, the scheduler adapts.",
            "Under bursty traffic, the cache rebalances itself.",
            "With high concurrency, the scheduler self-calibrates.",
            "Under a varied workload, the deployment reconfigures itself.",
            "Under steady load, latency converges.",
            "After a traffic change, throughput plateaus.",
        ]
    )
)


def retained(text, path="abstract", *, previous=PREVIOUS):
    body = {
        "abstract": previous + text if path == "abstract" else "摘要仍需复核。",
        "sections": [{"paragraphs": [previous + text], "sourceIds": ["p"]}],
    }
    warning = {
        "path": path,
        "claim": "另一条已撤回结果",
        "context": "另一条已撤回结果",
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    return synthesis._retain_draft(body, [warning])


def receipts(body, text):
    return [
        row for row in body["needsReview"] if row.get("claim") == text and row.get("diagnosticCode")
    ]


@pytest.mark.parametrize("text", COMPLETE)
def test_clear_complete_sentences_stay_without_a_fragment_receipt(text):
    assert synthesis._clause_state(text, previous=PREVIOUS) == "complete"
    assert synthesis._orphaned_sentence(text, previous=PREVIOUS) is False
    body = retained(text)
    assert body["abstract"] == PREVIOUS + text + NOTICE
    assert receipts(body, text) == []


@pytest.mark.parametrize("text", FRAGMENTS)
def test_definite_fragments_leave_the_body_with_an_exact_original_receipt(text):
    assert synthesis._clause_state(text, previous=PREVIOUS) == "fragment"
    assert synthesis._orphaned_sentence(text, previous=PREVIOUS) is True
    body = retained(text)
    assert body["abstract"] == PREVIOUS + NOTICE
    assert receipts(body, text) == [
        {
            "path": "abstract",
            "field": "abstract",
            "sourceIds": ["p"],
            "reasonCode": "semantic_fragment_unverified",
            "diagnosticCode": "dangling_clause_isolated",
            "claim": text,
            "reason": "dependent_or_incomplete_sentence_removed",
        }
    ]


@pytest.mark.parametrize("path", ["abstract", "sections.0.paragraphs.0"])
@pytest.mark.parametrize("text", AMBIGUOUS)
def test_unsplit_chinese_boundaries_keep_the_body_and_require_original_text_review(text, path):
    assert synthesis._clause_state(text, previous=PREVIOUS) == "ambiguous"
    assert synthesis._orphaned_sentence(text, previous=PREVIOUS) is False
    body = retained(text, path)
    assert synthesis._get_text(body, path) == PREVIOUS + text + (
        NOTICE if path == "abstract" else ""
    )
    assert receipts(body, text) == [
        {
            "path": path,
            "field": path,
            "sourceIds": ["p"],
            "reasonCode": "semantic_fragment_unverified",
            "diagnosticCode": "ambiguous_clause_needs_review",
            "claim": text,
            "reason": "unsegmented_clause_retained_pending_review",
        }
    ]


@pytest.mark.parametrize("determiner", ["", "the ", "these ", "those ", "their ", "our "])
@pytest.mark.parametrize(
    "subject,predicate",
    [
        ("requests", "accumulate"),
        ("allocations", "fluctuate"),
        ("waiting times", "diverge"),
        ("queues", "oscillate"),
    ],
)
def test_plural_agreement_does_not_depend_on_a_determiner(determiner, subject, predicate):
    text = f"Under contention, {determiner}{subject} {predicate}."
    assert synthesis._clause_state(text, previous=PREVIOUS) == "complete"
    assert retained(text)["abstract"] == PREVIOUS + text + NOTICE
    assert not receipts(retained(text), text)


@pytest.mark.parametrize("text", AMBIGUOUS[:9])
def test_review_receipts_remain_pending_through_paraphrase(text):
    body = retained(text)
    revised = deepcopy(body)
    revised.pop("needsReview")
    revised["abstract"] = "改写后的语义仍需独立审阅。"
    carried = synthesis._retain_unresolved_semantic_warnings(revised, body)
    receipt = receipts(carried, text)
    assert len(receipt) == 1
    assert receipt[0]["relocationStatus"] == "matched"
    assert text in synthesis._get_text(carried, receipt[0]["path"])
    assert receipt[0]["diagnosticCode"] == "ambiguous_clause_needs_review"


@pytest.mark.parametrize("text", AMBIGUOUS[:9])
def test_unsplit_text_is_not_used_as_an_approved_premise(text):
    body = retained(text + "并降低开销。")
    assert body["abstract"] == PREVIOUS + text + NOTICE
    assert receipts(body, text)[0]["diagnosticCode"] == "ambiguous_clause_needs_review"
    assert receipts(body, "并降低开销。")[0]["diagnosticCode"] == "dangling_clause_isolated"


def test_ambiguous_residue_never_resurrects_the_rejected_numeric_clause():
    text = "基于追踪日志合并算子，吞吐量提高 999%。"
    warning = {
        "path": "abstract",
        "claim": "吞吐量提高 999%",
        "context": text,
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    body = synthesis._retain_draft({"abstract": PREVIOUS + text}, [warning])
    assert body["abstract"] == PREVIOUS + "基于追踪日志合并算子。" + NOTICE
    assert "999" not in body["abstract"]
    assert receipts(body, text)[0]["diagnosticCode"] == "ambiguous_clause_needs_review"


def test_repeated_retention_keeps_one_unresolved_receipt_and_one_notice():
    text = "针对异步调度参数。"
    body = retained(text)
    warning = {
        "path": "abstract",
        "claim": "另一条已撤回结果",
        "context": "另一条已撤回结果",
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    assert synthesis._retain_draft(deepcopy(body), [warning]) == body


@pytest.mark.parametrize(
    "text", ["基于追踪日志合并算子。", "针对异步调度参数。", "基于最新测量结果。"]
)
def test_a_positive_review_cannot_silently_approve_retained_ambiguous_prose(text, monkeypatch):
    paper = {"id": "p", "summary": "Latency decreased by 20%."}
    reading = {
        "sourceId": "p",
        "readDepth": "abstract_only",
        "relevance": "direct",
        "readStatus": "read",
        "excerpts": [
            {"field": "summary", "start": 0, "end": len(paper["summary"]), "text": paper["summary"]}
        ],
        "limitations": ["离线摘要证据，未复现。"],
    }
    candidate = retained(text)
    candidate.update(abstractSourceIds=["p"], researchQuestions=["证据边界是什么？"])
    candidate["sections"] = [
        {"title": "证据边界", "paragraphs": ["仅限作者给定条件。"], "sourceIds": ["p"]}
    ]
    candidate = synthesis.ResearchDraft.model_validate(candidate).model_dump()
    payload = {
        "approved": True,
        "questionAssessments": [
            {
                "questionId": "q1",
                "verdict": "supported",
                "reason": "离线正向审阅回执。",
                "sourceIds": ["p"],
                "sectionIndexes": [0],
            }
        ],
        "requirementAssessments": [],
        "issues": [],
    }
    calls = []

    def offline_review(role, prompt, context, schema, budget, **kwargs):
        assert role == "review" and schema is synthesis.ResearchReview
        calls.append(role)
        return schema.model_validate(payload)

    monkeypatch.setattr(synthesis, "run_structured", offline_review)
    result = synthesis.review_research(
        {"questions": [{"id": "q1", "text": "证据边界是什么？"}], "requestedOutputs": []},
        candidate,
        [reading],
        [paper],
        [],
        object(),
        Deadline(1800),
    )
    assert calls == ["review"]
    assert result["approved"] is False and result["status"] == "needs_revision"
    assert result["questionAssessments"] == payload["questionAssessments"]
    assert any(row["kind"] == "unsupported_claim" for row in result["issues"])
    assert text in candidate["abstract"]
    assert receipts(candidate, text)[0]["diagnosticCode"] == "ambiguous_clause_needs_review"
