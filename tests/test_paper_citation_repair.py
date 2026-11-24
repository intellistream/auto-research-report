import json

from sage_vllm_daily.daily_report.generation import ModelGenerator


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
    good = {"result": {**bad["result"], "citations": ["p1", "p2"]}, "boundary": None}
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append(payload)
        assert prompt == "reader_evidence_plan"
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
