from datetime import date

import pytest

from sage_vllm_daily.collectors.arxiv_query import build_query_plan


def test_beijing_daily_window():
    plan = build_query_plan(
        date(2026, 10, 28),
        ("vLLM",),
        ("cs.DC", "cs.PF"),
    )

    assert len(plan) == 1
    query = plan[0]

    assert "submittedDate:[202610271600 TO 202610281559]" in query.expression
    assert "(cat:cs.DC OR cat:cs.PF)" in query.expression
    assert 'all:"vLLM"' in query.expression


def test_multiple_keywords_and_stable_ids():
    args = (
        date(2026, 10, 28),
        ("vLLM", "KV cache", "speculative decoding"),
    )
    first = build_query_plan(*args)
    second = build_query_plan(*args)

    assert len(first) == 3
    assert first == second
    assert len({q.query_id for q in first}) == 3


def test_pagination_parameters():
    query = build_query_plan(
        date(2026, 10, 28),
        ("LLM inference",),
    )[0]

    params = query.params(start=100)

    assert params["start"] == 100
    assert params["max_results"] == 100
    assert params["sortBy"] == "submittedDate"


def test_invalid_configuration():
    day = date(2026, 10, 28)

    with pytest.raises(ValueError):
        build_query_plan(day, ())

    with pytest.raises(ValueError):
        build_query_plan(day, ("vLLM", "vllm"))

    with pytest.raises(ValueError):
        build_query_plan(day, ("vLLM",), ("cs.DC OR cat:cs.LG",))

    with pytest.raises(ValueError):
        build_query_plan(day, ("vLLM",), page_size=0)
