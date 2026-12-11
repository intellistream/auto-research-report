"""Coordinator-approved conditional tri-state contract and all Audit3 probes."""

import pytest
from test_topic_engine_p29_fix2 import REMOVED, WARNING

from sage_vllm_daily.topics import research_synthesis as synthesis

AUDIT3_COMPLETE = [
    "If the queue is empty then the worker sleeps.",
    "如果队列为空则工作线程进入休眠。",
    "If retries fail then the request is rejected.",
    "若重试失败那么请求被拒绝。",
    "If memory is exhausted then stop.",
    "如果规则允许则调度器恢复接收请求。",
    "When memory is exhausted admission stops.",
]
AUDIT3_FRAGMENT = [
    "If memory is exhausted then.",
    "如果缓存已满则。",
    "若队列为空或超时。",
    "If the queue is empty then the.",
    "如果队列为空则该。",
    "If the queue is empty.",
    "如果规则允许。",
    "若调度策略遵守规则。",
    "If a flag is named `then`.",
    "如果变量名为`则`。",
]


def retain(sentence):
    return synthesis._retain_draft({"abstract": REMOVED + sentence}, [WARNING])


@pytest.mark.parametrize("sentence", AUDIT3_COMPLETE)
def test_all_seven_audit3_complete_probes_remain_in_reader_prose(sentence):
    assert synthesis._clause_state(sentence) in {"complete", "ambiguous"}
    assert sentence in retain(sentence)["abstract"]


@pytest.mark.parametrize("sentence", AUDIT3_FRAGMENT)
def test_all_ten_audit3_fragment_probes_are_quarantined(sentence):
    assert synthesis._clause_state(sentence) == "fragment"
    assert sentence not in retain(sentence)["abstract"]


COMPOUNDS = "规则 原则 法则 准则 细则 守则 否则 总则 通则 附则 分则 定则 实则 成就 就业 就绪 方便 便捷 即便 顺便 正则 便于 便利 就地 就近".split()


@pytest.mark.parametrize("word", COMPOUNDS)
def test_compound_characters_are_never_inline_result_boundaries(word):
    assert synthesis._inline_condition_result(f"如果{word}允许") is None
    assert (
        synthesis._inline_condition_result(f"如果{word}允许则调度器恢复接收请求")
        == "调度器恢复接收请求"
    )


ENGLISH_FUNCTION_WORDS = "the a an this that these those my our its of to for with and or your their his her on in at by from under without then".split()
CHINESE_FUNCTION_WORDS = list("该此这那其之的了着过并且或及和与而但则就便") + [
    "那么",
    "并且",
    "以及",
]


@pytest.mark.parametrize("word", ENGLISH_FUNCTION_WORDS)
def test_english_function_word_only_results_are_fragments(word):
    sentence = f"If the queue is empty then {word}."
    assert synthesis._clause_state(sentence) == "fragment"
    assert sentence not in retain(sentence)["abstract"]


@pytest.mark.parametrize("word", CHINESE_FUNCTION_WORDS)
def test_chinese_function_word_only_results_are_fragments(word):
    sentence = f"如果队列为空则{word}。"
    assert synthesis._clause_state(sentence) == "fragment"
    assert sentence not in retain(sentence)["abstract"]


@pytest.mark.parametrize(
    "sentence",
    [
        "When memory is exhausted admission stops.",
        "If memory is exhausted stop.",
        "If the cache blocks admission resumes.",
        "If the cache misses stop.",
        "If the queue empties pause.",
        "When the scheduler realigns workers regroup.",
        "If requests fail workers are stopped.",
        "When queues drain admission is paused.",
        "If the scheduler reroutes requests workers may resume.",
        "If 缓存已满 admission stops.",
        "如果规则允许调度器恢复接收请求。",
        "如果缓存耗尽调度器暂缓接纳。",
        "若新缓存边界变化执行器重排请求。",
        "如果缓存为空系统记录了。",
        "指出 CPU 若不进行 blocking D2H sync调度器暂停接收请求。",
    ],
)
def test_unmarked_clause_boundary_uncertainty_is_non_destructive(sentence):
    assert synthesis._clause_state(sentence) == "ambiguous"
    result = retain(sentence)
    assert sentence in result["abstract"]
    assert any(
        w.get("claim") == sentence and w.get("diagnosticCode") == "ambiguous_clause_needs_review"
        for w in result["needsReview"]
    )


@pytest.mark.parametrize(
    "sentence",
    [
        "When memory is exhausted.",
        "While the executor replays the DecodeOnly graph;",
        "When graph capture completes;",
        "如果缓存已满。",
        "如果掩码尚未就绪。",
        "在图捕获完成时；",
        "如果系统在负载下。",
        "如果在负载下。",
        "若在图捕获完成时；",
        "指出 CPU 若不进行 blocking D2H sync。",
        "GPU 若未执行 CUDA graph。",
        "作者指出缓存若未发起 blocking H2D copy。",
        "PR 作者称，在启用 PIECEWISE、FULL_DECODE_ONLY 或 encoder ACLGraphs 时，具体取决于 batch sizes、层数以及 MoE/MLA workspace。",
    ],
)
def test_positive_single_condition_evidence_stays_fragmentary(sentence):
    assert synthesis._clause_state(sentence) == "fragment"
    assert sentence not in retain(sentence)["abstract"]


@pytest.mark.parametrize("boundary", ["则", "，", ""])
def test_subject_before_condition_preserves_explicit_and_unmarked_main_clauses(boundary):
    sentence = f"指出 CPU 若不进行 blocking D2H sync{boundary}调度器暂停接收请求。"
    assert synthesis._clause_state(sentence) in {"complete", "ambiguous"}
    assert sentence in retain(sentence)["abstract"]
