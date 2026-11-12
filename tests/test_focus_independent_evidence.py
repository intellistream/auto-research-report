import hashlib
import json

import pytest

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.search import focus
from sage_vllm_daily.operators.search.focus_evidence import (
    EvidenceReply,
    compile_decision,
    trial_increment,
)
from sage_vllm_daily.retrieval.contracts import ScreenCitation, ShortlistDecision

OLD = "Each rank used to transfer every output element."
NEW = "Project each output on its own rank before the collective."
BASE = "Startup hung after the encoder profile run."
RESULT = "The same model starts and serves image requests."
CONDITIONS = "Run on two H20 cards with image inputs."
MEASURED = "For the measured configuration, mean request latency fell from 20.0 ms to 10.0 ms."


def prepared(parts):
    body = "\n\n".join(text for _, text in parts)
    citations = {}
    excerpts = []
    for label, text in parts:
        citation = ScreenCitation(
            segment_id=label,
            quote=text,
            start=body.index(text),
            end=body.index(text) + len(text),
            sha256=hashlib.sha256(text.encode()).hexdigest(),
            response_id="response",
            source_field="/body",
        )
        citations[label] = citation
        excerpts.append(focus._scope_excerpt({"id": label, "text": text}, citation, body))
    return body, {"id": "p1", "source_excerpts": excerpts}, citations


def anchor(key, quote):
    return {"id": key, "quote": quote}


def mechanism(key="e1"):
    return {
        "path": "compute",
        "reason": "先投影再通信，缩小跨卡传输量。",
        "old_work": anchor(key, OLD),
        "changed_path": anchor(key, NEW),
    }


def trial(kind, key, baseline, result):
    return {
        "kind": kind,
        "reason": "同一模型的观察结果支持该条件下的运行变化。",
        "baseline": anchor(key, baseline),
        "result": anchor(key, result),
        "conditions": anchor(key, CONDITIONS),
    }


@pytest.mark.parametrize("scope", ["measured before the final cache refactor", "dummy weights"])
def test_scoped_trial_never_erases_the_current_mechanism(scope):
    _, candidate, sources = prepared(
        [
            ("e1", f"## Current code\n\n{OLD}\n{NEW}"),
            ("e2", f"## Trial\n\n{CONDITIONS} Setup: {scope}.\n\n{MEASURED}"),
        ]
    )
    record = {
        "id": "p1",
        "mechanism": mechanism(),
        "trial": trial(
            "deployment_tradeoff",
            "e2",
            "from 20.0 ms",
            "to 10.0 ms",
        ),
    }
    route, item, audit = compile_decision(record, candidate, sources, focus.check_reason)
    assert route == "focus" and item["evidence"] == ["e1"] and item["category"] == "resource"
    assert audit["mechanism"]["status"] == "eligible" and audit["trial"]["status"] == "limited"
    assert audit["trial"]["anchors"]["result"]["source_field"] == "/body"
    assert (
        compile_decision(record | {"mechanism": None}, candidate, sources, focus.check_reason)[0]
        == "reserve"
    )


def test_observed_workload_recovery_can_pass_without_capacity_or_speed_change():
    _, candidate, sources = prepared([("e1", f"{CONDITIONS}\n{BASE}\n{RESULT}")])
    route, item, audit = compile_decision(
        {"id": "p1", "mechanism": None, "trial": trial("workload_recovery", "e1", BASE, RESULT)},
        candidate,
        sources,
        focus.check_reason,
    )
    assert route == "focus" and item["category"] == "workload"
    assert audit["trial"]["status"] == "eligible"


def test_deployment_requires_a_paired_measurement_and_retains_bound_scope():
    _, candidate, sources = prepared([("e1", f"{CONDITIONS}\n\n{MEASURED}")])
    test = trial("deployment_tradeoff", "e1", "from 20.0 ms", "to 10.0 ms")
    route, item, _ = compile_decision(
        {"id": "p1", "mechanism": None, "trial": test}, candidate, sources, focus.check_reason
    )
    assert route == "focus" and item["category"] == "deployment"
    assert item["comparisons"] == [
        {"kind": "matched", "baseline": "from 20.0 ms", "conditions": CONDITIONS}
    ]
    test["baseline"] = anchor("e1", CONDITIONS)
    with pytest.raises(ValueError, match="同一比较句"):
        compile_decision(
            {"id": "p1", "mechanism": None, "trial": test}, candidate, sources, focus.check_reason
        )


def test_invalid_observation_does_not_block_a_valid_mechanism():
    _, candidate, sources = prepared(
        [
            ("e1", f"{OLD}\n{NEW}"),
            ("e2", f"{CONDITIONS}\n{BASE}\n{RESULT}"),
        ]
    )
    candidate["source_excerpts"][1]["source_role"] = "code_diff"
    route, item, audit = compile_decision(
        {
            "id": "p1",
            "mechanism": mechanism(),
            "trial": trial("workload_recovery", "e2", BASE, RESULT),
        },
        candidate,
        sources,
        focus.check_reason,
    )
    assert route == "focus" and item["evidence"] == ["e1"]
    assert audit["trial"]["status"] == "invalid"


def test_code_diff_has_to_identify_a_runtime_file_to_support_a_mechanism():
    _, candidate, sources = prepared([("e1", f"{OLD}\n{NEW}")])
    excerpt = candidate["source_excerpts"][0]
    excerpt["source_role"] = "code_diff"
    reply = {"id": "p1", "mechanism": mechanism(), "trial": None}
    excerpt["patch_path"] = "tests/model_executor/test_a2a.py"
    with pytest.raises(ValueError, match="实际推理路径"):
        compile_decision(reply, candidate, sources, focus.check_reason)
    excerpt["patch_path"] = "vllm/model_executor/layers/a2a.py"
    route, _, audit = compile_decision(reply, candidate, sources, focus.check_reason)
    assert route == "focus"
    assert audit["mechanism"]["anchors"]["old_work"]["patch_path"] == excerpt["patch_path"]


def test_long_fixture_row_limits_an_outcome_in_the_same_row_only():
    dummy_baseline = "Synthetic startup hung during the test."
    dummy_result = "Synthetic startup completed under the same test."
    native_baseline = "Real model hung after the encoder profile run."
    native_result = "Real model now serves image requests."
    comparison = (
        "| Setup | Base | PR |\n|---|---|---|\n"
        f"| dummy weights, {'input ' * 75} | {dummy_baseline} | {dummy_result} |\n"
        f"| {CONDITIONS} | {native_baseline} | {native_result} |\n"
    )
    _, candidate, sources = prepared([("e1", comparison)])
    fixture = trial("workload_recovery", "e1", dummy_baseline, dummy_result)
    fixture["conditions"] = anchor("e1", "dummy weights")
    route, _, audit = compile_decision(
        {"id": "p1", "mechanism": None, "trial": fixture}, candidate, sources, focus.check_reason
    )
    assert route == "reserve" and audit["trial"]["limits"] == ["fixture_weights"]
    native = trial("workload_recovery", "e1", native_baseline, native_result)
    assert (
        compile_decision(
            {"id": "p1", "mechanism": None, "trial": native}, candidate, sources, focus.check_reason
        )[0]
        == "focus"
    )


def test_limited_current_trial_can_bind_an_increment_for_the_mechanism():
    _, candidate, sources = prepared(
        [
            ("e1", f"{OLD}\n{NEW}"),
            ("e2", f"{CONDITIONS}\n\n{MEASURED}"),
        ]
    )
    item = {
        "id": "p1",
        "mechanism": mechanism(),
        "trial": trial(
            "limited",
            "e2",
            "from 20.0 ms",
            "to 10.0 ms",
        ),
    }
    route, decision, audit = compile_decision(item, candidate, sources, focus.check_reason)
    assert route == "focus" and decision["evidence"] == ["e1"]
    result = audit["trial"]["anchors"]["result"]
    prior = {
        "increment_evidence": ["e2"],
        "evidence": {
            "response_id": result["response_id"],
            "source_field": result["source_field"],
            "start": result["start"],
            "end": result["end"],
        },
    }
    assert trial_increment(prior, audit["trial"])[0] == "e2"
    assert trial_increment(prior, audit["trial"] | {"limits": ["earlier_revision"]}) is None
    assert (
        trial_increment(
            prior | {"evidence": prior["evidence"] | {"end": result["end"] + 1}}, audit["trial"]
        )
        is None
    )


def test_final_focus_reuses_split_audit_and_keeps_selection_receipt(tmp_path, monkeypatch):
    body, _, citations = prepared([("e1", f"{OLD}\n{NEW}")])
    record = "github:pull:vllm-project/vllm:42"
    decision = ShortlistDecision(
        status="selected",
        reason="需要细读",
        citations=list(citations.values()),
        input_sha256="0" * 64,
    )
    calls = []

    def ask(config, payload, correction, trace):
        calls.append(payload)
        assert focus._response_schema(payload) is EvidenceReply
        return EvidenceReply(decisions=[{"id": "p1", "mechanism": mechanism(), "trial": None}])

    monkeypatch.setattr(focus, "_ask", ask)
    for _ in range(2):
        result, _ = focus.focus_shortlist(
            [{"record_id": record, "title": "Move projection"}],
            {record: decision},
            ModelConfig("https://example.com", "test"),
            tmp_path,
            read_source=lambda *_: body,
            separate_focus_evidence=True,
        )
        assert result[record].status == "selected" and result[record].citations == list(
            citations.values()
        )
    assert len(calls) == 1
    audit = json.loads((tmp_path / "shortlist-focus.json").read_bytes())["batches"][0]["reply"][
        "evidence_audit"
    ]
    assert audit["p1"]["mechanism"]["status"] == "eligible"
