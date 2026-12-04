"""Bounded numeric metadata diagnoses actual rejected candidates without saving prose."""

import copy
import hashlib
import json
import tracemalloc

import pytest
from test_paper_evidence_refresh import paper_with_search_evidence
from test_research_agent import agent_for

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.agents.harness import Trace
from sage_vllm_daily.agents.research import (
    InitialNumericError,
    _numeric_set_diagnostic,
    _record_initial_numeric_gap,
)

SOURCE = "The scheduler prepares cached data before execution. Experiments report 50% fewer waits."
PRIVATE = "PRIVATE_DRAFT_SENTINEL_DO_NOT_PERSIST"


def mechanism(value):
    return f"Key idea：提前准备缓存。\nDesign：\n1. 减少等待{value}%。{PRIVATE}"


def initial(value):
    return {
        "relevant": True,
        "relevance_reason": "优化生成请求的执行准备。",
        "category": "kv_cache",
        "problem": "请求需要等待缓存准备。",
        "mechanism": mechanism(value),
        "evidence_level": "none",
        "performance_summary": None,
        "limitations": [],
        "evidence_quotes": [SOURCE],
    }


def run_initial(outputs):
    card, _ = paper_with_search_evidence()
    item = card.evidence_items[0].model_copy(update={"text": SOURCE, "retrieved_round": 0})
    budget = Budget(card.card_id, max_tokens=10000, max_seconds=120)
    agent, requests = agent_for(outputs[0], sequence=outputs, budget=budget)
    return agent, requests, card.event, item, budget


def gap_records(agent):
    return [row for row in agent.trace.records if row.get("kind") == "initial_numeric_gap"]


def test_each_failed_numeric_candidate_records_its_own_gap_with_the_same_two_repairs():
    outputs = [initial("99"), {"mechanism": mechanism("88")}, {"mechanism": mechanism("77")}]
    agent, requests, event, item, budget = run_initial(outputs)
    with pytest.raises(InitialNumericError):
        agent.analyze(event, [item], body_fallback=False)
    records = gap_records(agent)
    assert [row["stage"] for row in records] == ["initial", "repair_1", "repair_2"]
    assert [row["fields"]["mechanism"]["missing"]["values"] for row in records] == [
        ["99"],
        ["88"],
        ["77"],
    ]
    assert all(row["status"] == "mismatch" for row in records)
    assert all(row["fields"]["mechanism"]["scope"] == "evidence_plus_title" for row in records)
    assert len(requests) == 3 and budget.tokens == 60
    assert all(
        row["fields"]["mechanism"]["supported"] == records[0]["fields"]["mechanism"]["supported"]
        for row in records
    )
    assert PRIVATE not in agent.trace.to_jsonl() and SOURCE not in agent.trace.to_jsonl()
    final = [row for row in agent.trace.records if row.get("kind") == "initial_numeric_repair"]
    assert final[-1]["status"] == "rejected" and final[-1]["unresolved_fields"] == ["mechanism"]


def test_successful_repair_keeps_the_original_field_writeback_and_budget():
    agent, requests, event, item, budget = run_initial(
        [initial("99"), {"mechanism": mechanism("50")}]
    )
    result = agent.analyze(event, [item], body_fallback=False)
    assert result.analysis.mechanism == mechanism("50")
    assert len(requests) == 2 and budget.tokens == 40
    records = gap_records(agent)
    assert records[-1]["stage"] == "repair_1" and records[-1]["status"] == "supported"
    assert records[-1]["fields"]["mechanism"]["missing"]["count"] == 0


def test_already_supported_numbers_make_no_new_diagnostic_or_repair_request():
    agent, requests, event, item, budget = run_initial([initial("50")])
    assert agent.analyze(event, [item], body_fallback=False).analysis.mechanism == mechanism("50")
    assert not gap_records(agent) and len(requests) == 1 and budget.tokens == 20


def test_diagnostic_keeps_the_distinct_source_scope_without_mutating_any_input():
    trace = Trace()
    candidates = {"mechanism": "使用99次", "performance_summary": "等待减少99%"}
    supported, measurements = {"99"}, {"50"}
    before = copy.deepcopy((candidates, supported, measurements))
    _record_initial_numeric_gap(
        trace,
        stage="initial",
        card_id="arxiv:2610.00001@v1",
        round=0,
        candidates=candidates,
        supported=supported,
        measurements=measurements,
        paper=True,
    )
    row = trace.records[0]
    assert row["fields"]["mechanism"]["missing"]["count"] == 0
    assert row["fields"]["mechanism"]["scope"] == "evidence_plus_title"
    assert row["fields"]["performance_summary"]["scope"] == "non_diff_evidence"
    assert row["fields"]["performance_summary"]["missing"]["values"] == ["99"]
    assert (
        row["fields"]["performance_summary"]["supported"]["sha256"]
        == _numeric_set_diagnostic(measurements)["sha256"]
    )
    assert (candidates, supported, measurements) == before


def test_invalid_long_or_noncanonical_tokens_are_hashed_but_never_rendered():
    huge = "9" * 100000
    values = {str(i) for i in range(1, 21)} | {huge, "NaN", "1e3", PRIVATE}
    summary = _numeric_set_diagnostic(values, include_values=True)
    assert summary["count"] == len(values)
    assert len(summary["values"]) == 8 and all(len(value) <= 32 for value in summary["values"])
    assert summary["omitted_count"] == len(values) - 8
    serialized = json.dumps(summary)
    assert all(value not in serialized for value in (huge, "NaN", "1e3", PRIVATE))
    assert _numeric_set_diagnostic(set(reversed(sorted(values))))["sha256"] == summary["sha256"]


def test_set_hash_streams_a_huge_token_without_another_full_encoded_copy():
    huge = "9" * 1000000
    tracemalloc.start()
    try:
        result = _numeric_set_diagnostic({huge, "2"}, include_values=True)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 256000 and result["values"] == ["2"]
    assert result["count"] == 2 and result["omitted_count"] == 1


def test_private_or_long_fields_and_sources_do_not_enter_trace_and_sources_are_bounded():
    card, _ = paper_with_search_evidence()
    raw_text = "PRIVATE_SOURCE_TEXT " * 1000
    items = tuple(
        card.evidence_items[0].model_copy(
            update={
                "item_id": "PRIVATE SOURCE ID " * 1000 if i == 0 else "arxiv:" + "a" * 100 + str(i),
                "text": raw_text,
            }
        )
        for i in range(12)
    )
    trace = Trace()
    _record_initial_numeric_gap(
        trace,
        stage="repair_1",
        card_id="PRIVATE CARD TEXT",
        round=0,
        candidates={"PRIVATE FIELD " * 1000: PRIVATE, "mechanism": "使用99次。" + PRIVATE},
        supported=set(),
        measurements=set(),
        evidence_items=items,
    )
    serialized = trace.to_jsonl()
    assert all(
        secret not in serialized
        for secret in (PRIVATE, raw_text, "PRIVATE FIELD", "PRIVATE SOURCE", "PRIVATE CARD")
    )
    evidence = trace.records[0]["evidence"]
    assert (
        evidence["count"] == 12 and len(evidence["items"]) == 8 and evidence["omitted_count"] == 4
    )
    assert "item_id_prefix" not in evidence["items"][0]
    assert evidence["items"][0]["text_sha256"] == hashlib.sha256(raw_text.encode()).hexdigest()
    assert all(len(item.get("item_id_prefix", "")) <= 80 for item in evidence["items"])
    assert all(item["item_id_truncated"] for item in evidence["items"][1:])


def test_registered_numeric_secret_is_not_rendered_after_canonicalization():
    trace = Trace(secrets=("1000",))
    _record_initial_numeric_gap(
        trace,
        stage="initial",
        card_id="arxiv:2610.00001@v1",
        round=0,
        candidates={"mechanism": "使用1000次。"},
        supported=set(),
        measurements=set(),
    )
    missing = trace.records[0]["fields"]["mechanism"]["missing"]
    assert missing["count"] == 1 and missing["values"] == [] and missing["omitted_count"] == 1
    assert "1E+3" not in trace.to_jsonl() and "1000" not in trace.to_jsonl()


def test_unknown_stage_or_only_unknown_fields_do_not_create_arbitrary_trace_data():
    trace = Trace()
    for stage, candidates in [(PRIVATE, {"mechanism": PRIVATE}), ("initial", {PRIVATE: "99次"})]:
        _record_initial_numeric_gap(
            trace,
            stage=stage,
            card_id="subject",
            round=0,
            candidates=candidates,
            supported=set(),
            measurements=set(),
        )
    assert trace.records == []
