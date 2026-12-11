"""Audit2: no-comma conditional results use the same three-state guard."""

import pytest
from test_topic_engine_p29_fix2 import REMOVED, WARNING

from sage_vllm_daily.topics import research_synthesis as synthesis


@pytest.mark.parametrize(
    "sentence",
    [
        "If memory is exhausted then admission stops.",
        "如果缓存已满则调度器暂停接收请求。",
        "若队列为空则工作线程等待。",
        "When queues are empty then workers pause.",
        "如果缓存已满就调度器暂停接收请求。",
        "若掩码已就绪那么执行器开始重放。",
        "若队列为空便工作线程等待。",
        "仅当掩码已就绪才会开始重放。",
        "只要缓存已满就会暂停接收请求。",
        "Only if masks are ready then the executor starts replay.",
        "If bind(mask, state) succeeds then workers replay.",
        "如果 bind(mask, state) 成功则执行器重放。",
        'If the label is "then" then admission stops.',
        "如果日志写有“则停止”那么调度器记录状态。",
        "If the `then` label exists then the scheduler records it.",
    ],
)
def test_no_comma_complete_conditions_keep_their_result(sentence):
    assert synthesis._clause_state(sentence) in {"complete", "ambiguous"}
    for prefix in ("", REMOVED):
        result = synthesis._retain_draft({"abstract": prefix + sentence}, [WARNING])
        assert sentence in result["abstract"]
        assert not any(
            w.get("claim") == sentence and w.get("diagnosticCode") == "dangling_clause_isolated"
            for w in result["needsReview"]
        )


@pytest.mark.parametrize(
    "sentence",
    [
        "If memory is exhausted then their cache blocks.",
        "If memory is exhausted then stop.",
        "若缓存已满则基于缓存布局。",
    ],
)
def test_uncertain_inline_results_stay_with_an_ambiguity_receipt(sentence):
    assert synthesis._clause_state(sentence) == "ambiguous"
    result = synthesis._retain_draft({"abstract": REMOVED + sentence}, [WARNING])
    assert sentence in result["abstract"]
    assert any(
        w.get("diagnosticCode") == "ambiguous_clause_needs_review" for w in result["needsReview"]
    )


@pytest.mark.parametrize(
    "sentence",
    [
        "If memory is exhausted then.",
        "如果缓存已满则。",
        "If memory is exhausted then under load.",
        "如果缓存已满就系统在负载下。",
        'If the label is "then admission stops".',
        "如果标签是“则调度器暂停接收请求”。",
        "If memory ) is exhausted then admission stops.",
        "如果缓存）已满则调度器暂停接收请求。",
    ],
)
def test_missing_results_or_quoted_connectors_do_not_supply_a_main_clause(sentence):
    result = synthesis._retain_draft({"abstract": REMOVED + sentence}, [WARNING])
    assert sentence.strip("。.") not in result["abstract"]
    assert any(w.get("diagnosticCode") == "dangling_clause_isolated" for w in result["needsReview"])
