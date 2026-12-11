"""Audit1 M1/M2 counterexamples and open variants, entirely offline."""

import pytest
from test_topic_engine_p29 import GOLD, POSITIVE

from sage_vllm_daily.topics import evidence_reading as reader
from sage_vllm_daily.topics import query, query_plan
from sage_vllm_daily.topics import research_synthesis as synthesis
from sage_vllm_daily.topics.paper_scope import paper_scope_rejection

PLAN = {"originalQuery": "LLM inference serving optimization", "concepts": []}
REMOVED = "作者报告吞吐提升 999%。"
WARNING = {
    "path": "abstract",
    "claim": REMOVED.strip("。"),
    "context": REMOVED,
    "sourceIds": ["p"],
    "reasonCode": "numeric_binding_unverified",
}

COMPLETE_PAIRS = [
    ("如果缓存已满，调度器暂停接收请求。", "If the cache is full, the scheduler pauses admission."),
    ("若队列持续增长，服务暂停接纳新任务。", "If the queue grows, the service pauses admission."),
    (
        "只要缓冲区可用，解码器继续执行。",
        "As long as the buffer is available, the decoder continues execution.",
    ),
    (
        "仅当掩码已就绪，执行器重放计算图。",
        "Only if the mask is ready, the executor replays the graph.",
    ),
    (
        "如果缓存已满，或队列已满，调度器暂停接收请求。",
        "If the cache is full, or the queue is full, the scheduler pauses admission.",
    ),
    (
        "如果缓存已满，调度器暂停接收请求，或者把请求转交备用节点。",
        "If the cache is full, the scheduler pauses admission, or hands requests to a backup.",
    ),
    (
        "在缓存已满时，调度器记录当前计时。",
        "When the cache is full, the scheduler records the current time.",
    ),
    (
        "当图捕获完成时，执行器开始重放。",
        "When graph capture completes, the executor starts replay.",
    ),
    (
        "如果缓存已满，调度器在日志中登记计时。",
        "If the cache is full, the scheduler records timing in the log.",
    ),
    (
        "如果缓存已满，系统调用 bind(mask, state) 记录配置。",
        "If the cache is full, the system calls bind(mask, state) to record configuration.",
    ),
    (
        "如果缓存已满，调度器暂缓接纳，审阅者保留独立日志。",
        "If the cache is full, the scheduler pauses admission, and the reviewer keeps an independent log.",
    ),
    ("如果队列满了，便转交备用服务。", "If the queue fills, requests move to a backup service."),
]


@pytest.mark.parametrize("chinese,english", COMPLETE_PAIRS)
def test_complete_conditional_pairs_survive_with_and_without_withdrawal(chinese, english):
    for sentence in (chinese, english):
        assert synthesis._clause_state(sentence) in {"complete", "ambiguous"}
        for prefix in ("", REMOVED):
            result = synthesis._retain_draft({"abstract": prefix + sentence}, [WARNING])
            assert sentence in result["abstract"]
            assert not any(
                w.get("claim") == sentence and w.get("diagnosticCode") == "dangling_clause_isolated"
                for w in result["needsReview"]
            )


@pytest.mark.parametrize(
    "chinese,english",
    [
        ("如果缓存已满。", "If the cache is full."),
        ("若缓存已满，或队列持续增长。", "If the cache is full, or the queue keeps growing."),
        ("如果缓存已满，并且图尚未就绪。", "If the cache is full, and the graph is not ready."),
        ("在图捕获完成时；", "When graph capture completes;"),
        (
            "其 bind() 在单 token DecodeOnly 重放时；",
            "While the executor replays the DecodeOnly graph;",
        ),
        (
            "在 Atlas 平台上，eager step 的 token 数 M 不被 TP 整除时；",
            "When the token count is not divisible by TP, or the queue is full;",
        ),
    ],
)
def test_condition_only_remnants_are_isolated_symmetrically(chinese, english):
    for sentence in (chinese, english):
        result = synthesis._retain_draft({"abstract": REMOVED + sentence}, [WARNING])
        assert sentence.strip("。.;；") not in result["abstract"]
        assert any(
            w.get("diagnosticCode") == "dangling_clause_isolated" for w in result["needsReview"]
        )


NEGATIVE = [
    (
        "LLM inference for knowledge base question answering",
        "We retrieve knowledge triples and evaluate answer accuracy.",
        "paper_outside_inference_systems",
    ),
    (
        "Graph retrieval for enterprise assistants",
        "We answer user queries using knowledge triples and evaluate response quality.",
        "paper_outside_inference_systems",
    ),
    (
        "Language model retrieval over knowledge graphs",
        "Our method retrieves graph facts and measures answer accuracy.",
        "paper_outside_inference_systems",
    ),
    (
        "Learning a better policy for language models",
        "We update gradients and rewards to improve the policy.",
        "paper_training_only",
    ),
    (
        "Optimizing language model policies",
        "Our method updates gradients and policy parameters to minimize policy loss.",
        "paper_training_only",
    ),
    (
        "Graph-based retrieval augmented generation for knowledge base question answering",
        "Our method retrieves knowledge triples to answer user questions; we evaluate answer accuracy.",
        "paper_outside_inference_systems",
    ),
    (
        "Question answering over RDF triples",
        "We retrieve knowledge base facts and evaluate answer accuracy.",
        "paper_outside_inference_systems",
    ),
    (
        "A graph retriever for enterprise assistants",
        "Our method performs KBQA by retrieving knowledge triples to answer natural language questions.",
        "paper_outside_inference_systems",
    ),
    (
        "Answering queries over a knowledge graph",
        "Our approach traverses knowledge triples to answer natural language questions.",
        "paper_outside_inference_systems",
    ),
    (
        "知识库三元组检索问答",
        "本文从知识库检索三元组并评估问答准确率。",
        "paper_outside_inference_systems",
    ),
    (
        "GPU-accelerated knowledge base question answering",
        "Our method retrieves triples for answer accuracy. CUDA graphs are only a measurement environment.",
        "paper_outside_inference_systems",
    ),
    (
        "Optimizing policy learning for language models",
        "We optimize reward and gradient updates during reinforcement learning training.",
        "paper_training_only",
    ),
    (
        "Policy gradient improvements for language models",
        "We optimize reward and policy updates during reinforcement learning.",
        "paper_training_only",
    ),
    (
        "Learning longer responses",
        "We improve GRPO optimizer steps for policy learning and reward maximization.",
        "paper_training_only",
    ),
    (
        "Scaling language model adaptation",
        "We present a fine-tuning scheduler that accelerates gradient updates.",
        "paper_training_only",
    ),
    ("语言模型策略优化", "我们优化强化学习训练中的奖励和策略梯度更新。", "paper_training_only"),
    (
        "Reward-guided learning for language models",
        "We optimize gradient updates during reinforcement learning training using GPU inference profiling.",
        "paper_training_only",
    ),
    (
        "Optimizing policy learning using inference telemetry",
        "We optimize reward and gradient updates during reinforcement learning training.",
        "paper_training_only",
    ),
]


@pytest.mark.parametrize("title,abstract,reason", NEGATIVE)
def test_training_and_kbqa_objectives_never_enter_candidates_or_reading(title, abstract, reason):
    paper = {
        "id": "negative",
        "title": title,
        "abstract": abstract,
        "categories": ["cs.LG"],
        "publishedAt": "2026-12-01T00:00:00Z",
    }
    assert paper_scope_rejection(paper, PLAN) == reason
    assert not query._rank_papers([paper], query_plan.build_query_plan(PLAN["originalQuery"]))
    assert not reader._select_sources([paper], [], PLAN, [])


INFERENCE = [
    (
        "LLM inference runtime for knowledge base question answering",
        "We reduce inference latency and kernel launch overhead.",
    ),
    ("GPU kernels for post-training quantization", "We accelerate LLM inference."),
    (
        "Post–training weight-only quantization kernels",
        "We accelerate LLM inference and KV cache execution.",
    ),
    (
        "Training-free LLM inference kernels",
        "We improve inference without training model parameters.",
    ),
    (
        "RL rollout serving for LLMs",
        "We optimize rollout serving latency while GRPO training consumes the generated samples.",
    ),
    (
        "Serving rollouts for policy learning",
        "We reduce LLM inference latency during reinforcement learning training.",
    ),
    (
        "Joint LLM training and inference co-serving",
        "We jointly optimize training and inference throughput.",
    ),
    (
        "LLM inference and fine-tuning co-serving",
        "We optimize GPU kernel execution and KV cache management for inference.",
    ),
    (
        "A unified execution engine",
        "We jointly optimize training throughput and LLM inference latency with a shared scheduler.",
    ),
    (
        "MoE routing for LLM inference",
        "We optimize expert dispatch and token routing. Training gradients are outside our scope.",
    ),
    (
        "GPU kernels for MoE inference routing",
        "We reduce inference dispatch latency using reward-derived policies from training.",
    ),
    (
        "CUDA graph capture for LLM inference",
        "We reduce kernel launch overhead through capture and replay.",
    ),
    (
        "ACL graph replay for LLM serving",
        "We optimize mask and buffer binding for DecodeOnly execution.",
    ),
    (
        "KV cache management for knowledge base question answering",
        "We optimize LLM serving latency, not answer accuracy, using a multi-tenant cache.",
    ),
]


@pytest.mark.parametrize("title,abstract", INFERENCE)
def test_inference_targets_and_genuine_joint_objectives_stay_in_scope(title, abstract):
    paper = {
        "id": "positive",
        "title": title,
        "abstract": abstract,
        "categories": ["cs.LG"],
        "publishedAt": "2026-12-01T00:00:00Z",
    }
    assert paper_scope_rejection(paper, PLAN) is None
    assert reader._select_sources([paper], [], PLAN, [])


@pytest.mark.parametrize("name", POSITIVE)
def test_actual_inference_boundaries_stay_outside_training_and_kbqa_exclusions(name):
    paper = next(
        p
        for p in GOLD["papers"]
        if name.casefold() in (p["title"] + " " + p.get("abstract", "")).casefold()
    )
    assert paper_scope_rejection(paper, PLAN) is None
    assert reader._select_sources([paper], [], PLAN, [])
