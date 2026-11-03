"""The real editorial path binds experiments before drafting or accepting repairs."""

import importlib
import importlib.util
import json

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.schemas import EvidenceItem


def agent_module():
    name = "sage_vllm_daily.agents.editorial"
    assert importlib.util.find_spec(name), "The bounded editorial path is missing"
    return importlib.import_module(name)


def items():
    return [
        EvidenceItem(
            item_id="pr",
            source_type="pr_body",
            locator="https://example.invalid/pr",
            text="New lookup keeps data on host.\nRequires Model Runner V2, FP8. Disabled by default.\nGPU Z9, TP3, FP8:\nLatency: 8 ms → 10 ms",
            retrieved_at="2026-11-02T00:00:00Z",
            retrieved_round=0,
        ),
        EvidenceItem(
            item_id="review",
            source_type="review_comment",
            locator="https://example.invalid/review",
            text="Please add a test; this is a recommendation, not implemented.",
            retrieved_at="2026-11-02T00:00:00Z",
            retrieved_round=0,
        ),
    ]


class ScriptedHarness:
    def __init__(self, invalid=False):
        self.calls = []
        self.invalid = invalid

    def run_structured(self, role, system, user, schema, budget):
        data = json.loads(user)
        self.calls.append(data)
        sources = data["sources"]
        if data["task"] == "extract":
            if self.invalid:
                return schema.model_validate({"experiments": [], "gaps": ["No usable pair"]})
            head = next(k for k, v in sources.items() if "GPU Z9" in v)
            row = next(k for k, v in sources.items() if "Latency:" in v)

            def bound(v):
                return {"value": v, "evidence": [{"source_id": head, "quote": sources[head]}]}

            entry = {
                "evidence": [{"source_id": head, "quote": sources[head]}],
                "hardware": bound("GPU Z9"),
                "parallelism": bound("TP3"),
                "precision": bound("FP8"),
                "model": None,
                "workload": None,
                "protocol": None,
                "metrics": [
                    {
                        "metric_id": "lat",
                        "name": "Latency",
                        "kind": "comparison",
                        "baseline": "8",
                        "candidate": "10",
                        "unit": "ms",
                        "scope": "unspecified",
                        "evidence": [{"source_id": row, "quote": sources[row]}],
                    }
                ],
            }
            if data.get("locked_metrics"):
                entry.pop("metrics")
            return schema.model_validate({"experiments": [entry], "gaps": []})
        if data["task"] == "claim_review":
            return schema.model_validate(
                {
                    "reviews": [
                        dict(
                            claim_id=c["claim_id"],
                            comparisons=[
                                dict(
                                    segment_id=segment["segment_id"],
                                    source_object=c["subject"],
                                    text_object=segment["text"],
                                    object_relation="same",
                                    scope="retained",
                                    result="supported",
                                )
                                for segment in c["segments"]
                            ],
                            verdict="supported",
                            issue_code="none",
                            reason="scripted structural test",
                        )
                        for c in data["claims"]
                    ]
                }
            )
        sid = next(iter(sources))
        field = {
            "text": "引用存在，但遗漏必须写出的条件。",
            "source_id": sid,
            "subject": sources[sid].split()[0],
            "action": sources[sid].split()[-1],
            "outcome": None,
        }
        return schema.model_validate({k: [field] for k in data["fields"]})


def test_bound_measurements_and_scope_survive_incomplete_prose():
    mod = agent_module()
    h = ScriptedHarness()
    agent = mod.EditorialAgent(h, Budget("case", max_tokens=30000, max_tool_calls=0))
    result = agent.write("case", "A synthetic source", items())
    text = result.document.fields["measurement"].text
    assert all(x in text for x in ("GPU Z9", "TP3", "FP8", "8→10 ms"))
    assert result.review_status == "needs_review" and result.structural_pass
    assert "Please add" not in json.dumps(next(c for c in h.calls if c["task"] == "opening"))
    assert "Model Runner V2, FP8" in result.document.fields["scope"].text
    assert "默认关闭" in result.document.fields["scope"].text
    assert not any(c.get("target") == "scope" for c in h.calls)


def test_failed_extraction_cannot_be_replaced_by_plausible_prose():
    mod = agent_module()
    h = ScriptedHarness(invalid=True)
    result = mod.EditorialAgent(h, Budget("case", max_tokens=30000, max_tool_calls=0)).write(
        "case", "Source", items()
    )
    assert not result.experiments and not result.structural_pass
    assert all(c["task"] == "extract" for c in h.calls)
    assert result.document.fields == {}


def test_model_does_not_see_another_experiment_group():
    mod = agent_module()
    h = ScriptedHarness(invalid=True)
    source = items()[0].model_copy(
        update={"text": "GPU A:\nTime: 8 ms → 10 ms\nGPU B:\nTime: 20 ms → 30 ms"}
    )
    mod.EditorialAgent(h, Budget("case", max_tokens=30000, max_tool_calls=0)).write(
        "case", "Source", [source]
    )
    calls = [c for c in h.calls if c["task"] == "extract"]
    assert len(calls) == 2
    assert all(not ("GPU A" in str(c) and "GPU B" in str(c)) for c in calls)


def test_code_examples_and_device_transfer_arrows_do_not_trigger_extraction():
    mod = agent_module()
    h = ScriptedHarness(invalid=True)
    source = items()[0].model_copy(
        update={
            "text": (
                "## Tests\nChecks no GPU<->CPU sync.\n```text\nLatency: 3 ms → 8 ms\n```\n"
                "## Measurements\nGPU A:\nTime: 8 ms → 10 ms"
            )
        }
    )
    mod.EditorialAgent(h, Budget("case", max_tokens=30000, max_tool_calls=0)).write(
        "case", "Source", [source]
    )
    assert len(h.calls) == 1
    assert "GPU<->CPU" not in str(h.calls[0])
    assert "3 ms" not in str(h.calls[0])


def test_compiled_table_complements_locked_prose_measurements():
    mod = agent_module()
    h = ScriptedHarness()
    source = items()[0].model_copy(
        update={
            "text": (
                "GPU Z9, TP3, FP8:\nLatency: 8 ms → 10 ms\n"
                "| Metric | Before (GiB) | After (GiB) |\n|---|---|---|\n| Memory |12|6|"
            )
        }
    )
    result = mod.EditorialAgent(h, Budget("case", max_tokens=30000, max_tool_calls=0)).write(
        "case", "Source", [source]
    )
    assert not any(i.code == "uncovered_measurements" for i in result.issues)
    assert len(result.tables.tables) == 1
    measurement = result.document.fields["measurement"].text
    assert "8→10 ms" in measurement and "12" in measurement and "6" in measurement


def test_mixed_author_and_review_inputs_keep_source_identity():
    mod = agent_module()
    h = ScriptedHarness()
    mod.EditorialAgent(h, Budget("case", max_tokens=30000, max_tool_calls=0)).write(
        "case", "Source", items()
    )
    mixed = next(c for c in h.calls if c["task"] == "boundaries")
    assert set(mixed["source_metadata"]) == set(mixed["sources"])
    review = next(k for k, v in mixed["sources"].items() if "Please add" in v)
    assert mixed["source_metadata"][review]["source_type"] == "review_comment"
    origin = mixed["source_metadata"][review]["origin"]
    assert mixed["source_origins"][origin]["locator"].endswith("/review")


def test_fixed_validation_preserves_author_only_source_boundary():
    mod = agent_module()
    h = ScriptedHarness()
    evidence = items()
    evidence[0] = evidence[0].model_copy(
        update={"text": evidence[0].text + "\nCorrectness: 3 prompts"}
    )
    result = mod.EditorialAgent(h, Budget("case", max_tokens=30000, max_tool_calls=0)).write(
        "case", "Source", evidence
    )
    assert not any(
        c.get("target") == "validation" or "validation" in c.get("fields", []) for c in h.calls
    )
    field = result.document.fields["validation"]
    assert "3 条提示词" in field.text and "Please add" not in field.text
    assert all(result.catalog.by_id()[sid].source_type == "pr_body" for sid in field.source_ids)


def test_unbound_ancestor_context_is_a_gap_not_a_success():
    mod = agent_module()

    class UnknownContext(ScriptedHarness):
        def run_structured(self, role, system, user, schema, budget):
            data = json.loads(user)
            if data["task"] != "extract":
                return super().run_structured(role, system, user, schema, budget)
            self.calls.append(data)
            first = next(iter(data["sources"]))
            return schema.model_validate(
                {
                    "experiments": [
                        {
                            "evidence": [{"source_id": first, "quote": data["sources"][first]}],
                            **{
                                k: None
                                for k in (
                                    "hardware",
                                    "model",
                                    "parallelism",
                                    "precision",
                                    "workload",
                                    "protocol",
                                )
                            },
                        }
                    ],
                    "gaps": [],
                }
            )

    h = UnknownContext()
    source = items()[0].model_copy(
        update={"text": "## GPU Z9, TP3, FP8\n### Benchmark\nLatency: 5 ms → 3 ms"}
    )
    result = mod.EditorialAgent(h, Budget("case", max_tokens=30000, max_tool_calls=0)).write(
        "case", "Source", [source]
    )
    assert result.experiments
    assert not result.structural_pass
    assert any(i.code == "inherited_context_unbound" for i in result.issues)
