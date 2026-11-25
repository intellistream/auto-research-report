"""A mathematical complexity term must not become a fabricated measurement count."""

import pytest
from test_paper_evidence_refresh import paper_with_search_evidence
from test_research_agent import agent_for, issue, rewrite

from sage_vllm_daily.agents.research import _numbers

SOURCE = "A linear additive-attention block computes a single attention vector per head and avoids quadratic complexity. The generator combines this block with convolution layers. Experiments show lower inference overhead."
METHOD = "Key idea：利用线性加性注意力避免二次复杂度。\nDesign：\n1. 每个注意力头计算单个注意力向量。\n2. 在生成器中结合注意力块和卷积层。"


@pytest.mark.parametrize("term", ["二次复杂度", "二次时间复杂度", "三次空间复杂度"])
def test_polynomial_degree_is_not_a_count_but_performance_numbers_remain(term):
    assert _numbers(term) == set()
    assert _numbers(term + "；测量二次；优化三次；耗时99.5毫秒。") == {"2", "3", "99.5"}
    assert _numbers("2次复杂度") == {"2"}


def test_initial_paper_accepts_quadratic_term_without_numeric_repair():
    card, _ = paper_with_search_evidence()
    evidence = card.evidence_items[0].model_copy(update={"text": SOURCE})
    response = {
        "relevant": True,
        "relevance_reason": "直接优化生成模型推理中的注意力计算。",
        "category": "kernel",
        "problem": "现有注意力计算的复杂度增加了推理成本。",
        "mechanism": METHOD,
        "evidence_level": "microbenchmark",
        "performance_summary": "摘要报告推理开销降低。",
        "limitations": ["当前只有摘要证据。"],
        "evidence_quotes": [SOURCE],
    }
    agent, requests = agent_for(response)
    result = agent.analyze(card.event, [evidence], body_fallback=False)
    assert result.analysis.mechanism == METHOD
    assert len(requests) == 1
    assert not any(r.get("kind") == "initial_numeric_repair" for r in agent.trace.records)


@pytest.mark.parametrize("extra", ["", "性能提升99%。", "执行二次测量。"])
def test_revision_keeps_real_numeric_claims_checked(extra):
    card, _ = paper_with_search_evidence()
    evidence = card.evidence_items[0].model_copy(update={"text": SOURCE})
    card.evidence_items = [evidence]
    card.analysis.evidence_quotes = [SOURCE]
    response = {"rewrites": [rewrite(card, text=METHOD + extra)]}
    agent, requests = agent_for(response)
    result = agent.revise(card, [issue(card, "mechanism")], [evidence])
    assert len(requests) == 1
    if extra:
        assert result.revision_notes["issue"].status == "cannot_fix"
        assert result.analysis.mechanism == card.analysis.mechanism
    else:
        assert result.analysis.mechanism == METHOD
        assert result.revision_notes["issue"].status == "fixed"
