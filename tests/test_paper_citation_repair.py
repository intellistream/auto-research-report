import json

import pytest

from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader_delivery import (
    bind_reader_citation_repair,
    reader_evidence_number_gaps,
    review_passages,
)


def test_hardware_gap_supplies_exact_candidates_and_retries_only_plan(monkeypatch):
    generator = ModelGenerator(None)
    sources = {
        "table": "Kernel latency was 24 ms.",
        "settings": "The GPU was H100 with 80 GB memory.",
    }
    bad = {
        "result": {"scope": "component", "fact": "H100 80GB上耗时24毫秒。", "citations": ["p1"]},
        "boundary": None,
    }
    good = {"repairs": [{"kind": "result", "citations": ["p2"]}]}
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append(payload)
        assert prompt == ("reader_evidence_plan" if len(calls) == 1 else "reader_citation_repair")
        if len(calls) == 2:
            assert payload["citation_repair_candidates"]["p2"]["quote"] == sources["settings"]
            assert payload["previous_plan"] == bad
            return json.dumps(good)
        return json.dumps(bad)

    monkeypatch.setattr(generator, "_generate", generate)
    result = generator.plan_reader_evidence("paper", sources)
    assert len(calls) == 2
    assert result["key_facts"][0]["fact"] == bad["result"]["fact"]
    assert {r["source_id"] for r in result["key_facts"][0]["citations"]} == set(sources)


@pytest.mark.parametrize(
    "bad_patch", ["rewrite", "other_fact", "duplicate", "unknown", "still_missing", "empty"]
)
def test_local_citation_patch_cannot_mutate_facts_or_skip_binding(bad_patch):
    sources = {"results": "Runtime was 24 ms.", "settings": "The GPU was H100 with 80 GB memory."}
    _, catalog = review_passages(sources)
    plan = {
        "result": {"scope": "component", "fact": "H100 80GB上耗时24毫秒。", "citations": ["p1"]},
        "boundary": None,
    }
    patch = {"kind": "result", "citations": ["p1", "p2"]}
    if bad_patch == "rewrite":
        patch["fact"] = "24毫秒。"
    elif bad_patch == "other_fact":
        patch["kind"] = "boundary"
    elif bad_patch == "unknown":
        patch["citations"] = ["p99"]
    elif bad_patch == "still_missing":
        patch["citations"] = ["p1"]
    elif bad_patch == "empty":
        patch["citations"] = []
    patches = [patch, patch] if bad_patch == "duplicate" else [patch]
    with pytest.raises(ValueError):
        bind_reader_citation_repair({"repairs": patches}, plan, sources, catalog=catalog)
    assert plan["result"]["citations"] == ["p1"]


def test_citation_patch_preserves_boundary_and_deduplicates_selected_refs():
    sources = {
        "table": "Runtime was 24 ms.",
        "settings": "The GPU had 80 GB memory.",
        "boundary": "It requires CUDA.",
    }
    _, catalog = review_passages(sources)
    plan = {
        "result": {"scope": "component", "fact": "80GB上耗时24毫秒。", "citations": ["p1"]},
        "boundary": {"scope": "behavior", "fact": "需要CUDA。", "citations": ["p3"]},
    }
    receipt = bind_reader_citation_repair(
        {"repairs": [{"kind": "result", "citations": ["p2", "p2", "p1"]}]},
        plan,
        sources,
        catalog=catalog,
    )
    assert [r["source_id"] for r in receipt["key_facts"][0]["citations"]] == ["table", "settings"]
    assert receipt["key_facts"][1]["fact"] == plan["boundary"]["fact"]
    assert receipt["key_facts"][1]["citations"] == [catalog["p3"]]


def test_citation_patch_keeps_the_eight_reference_budget():
    sources = {"paper": "\n\n".join(["No hardware details here."] * 8 + ["GPU memory is 80 GB."])}
    _, catalog = review_passages(sources)
    plan = {
        "result": {
            "scope": "component",
            "fact": "显存80GB。",
            "citations": [f"p{i}" for i in range(1, 9)],
        },
        "boundary": None,
    }
    with pytest.raises(ValueError, match="reader_citation_repair_budget"):
        bind_reader_citation_repair(
            {"repairs": [{"kind": "result", "citations": ["p9"]}]}, plan, sources, catalog=catalog
        )


def test_repair_hints_cover_rare_missing_settings_after_many_common_matches():
    sources = {
        "results": "Runtime was 24 ms.",
        **{f"noise{i}": "Another experiment uses 80 bytes." for i in range(8)},
        "settings": "The accelerator was H100 with 80 GB memory and 120 processors.",
    }
    _, catalog = review_passages(sources)
    plan = {
        "result": {
            "scope": "component",
            "fact": "H100上使用80GB和120个处理器，耗时24毫秒。",
            "citations": ["p1"],
        },
        "boundary": None,
    }
    gap = reader_evidence_number_gaps(plan, sources, catalog=catalog)[0]
    assert gap["candidate_citations"][0] == "p10"
    assert gap["candidate_number_matches"]["p10"] == ["100", "120", "80"]
    assert gap["candidate_number_matches"]["p2"] == ["80"]
    assert "unhinted_numbers" not in gap
    assert len(gap["candidate_citations"]) <= 5


def test_repair_hints_cover_distinct_values_instead_of_five_identical_matches():
    sources = {
        "results": "Runtime was 24 ms.",
        **{f"noise{i}": "Capacity is 80 bytes." for i in range(8)},
        "settings": "The workload uses 120 sequences.",
    }
    _, catalog = review_passages(sources)
    plan = {
        "result": {
            "scope": "component",
            "fact": "容量80，序列数120，耗时24毫秒。",
            "citations": ["p1"],
        },
        "boundary": None,
    }
    gap = reader_evidence_number_gaps(plan, sources, catalog=catalog)[0]
    assert "p10" in gap["candidate_citations"][:2]
    assert "unhinted_numbers" not in gap


def test_repair_hints_prefer_named_hardware_and_report_uncovered_values():
    sources = {
        "results": "H100 runtime was 24 ms.",
        **{f"noise{i}": "Object cache capacity is 80 bytes." for i in range(8)},
        "settings": "H100 memory capacity is 80 GB.",
    }
    _, catalog = review_passages(sources)
    plan = {
        "result": {
            "scope": "component",
            "fact": "H100 使用80GB显存，耗时24毫秒，负载999。",
            "citations": ["p1"],
        },
        "boundary": None,
    }
    gap = reader_evidence_number_gaps(plan, sources, catalog=catalog)[0]
    assert gap["candidate_citations"][0] == "p10"
    assert gap["unhinted_numbers"] == ["999"]
