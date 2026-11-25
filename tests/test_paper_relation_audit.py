"""Independent review must cover whole fields and remain bound on checkpoint reuse."""

import copy
import json

import pytest
from test_paper_relation_review import CASES

from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader_delivery import review_passages
from sage_vllm_daily.daily_report.relation_audit import (
    DIMENSIONS,
    RelationAuditError,
    bind_relation_audit,
    validate_relation_audit,
)


def example():
    fields = {
        "optimization": "Preload KV before execution.",
        "effects_and_limits": "The complete system reduces waiting.",
    }
    sources = {"paper": "Preload KV before execution. The complete system reduces waiting."}
    _, catalog = review_passages(sources)
    reply = {
        key: {
            "verdict": "supported",
            "display_field": field,
            "source_quote": sources["paper"],
            "citations": ["p1"],
            "reason": "Full field supported by the supplied source.",
        }
        for key, field in DIMENSIONS.items()
    }
    return fields, sources, catalog, reply


@pytest.mark.parametrize("ending", ["故为 contradicted。", "结论=not_established"])
def test_relation_reason_rejects_its_own_passing_verdict(ending):
    fields, sources, catalog, reply = example()
    reply["comparison"]["reason"] = "稿件对调了两个系统的吞吐量，" + ending
    with pytest.raises(RelationAuditError, match="paper_relation_conflicting_verdict"):
        bind_relation_audit(reply, fields, sources, catalog)


def test_verdict_word_in_discussion_does_not_override_final_conclusion():
    fields, sources, catalog, reply = example()
    reply["comparison"]["reason"] = (
        "考虑过 contradicted，核对后两侧均指同一完整系统。结论=supported"
    )
    assert bind_relation_audit(reply, fields, sources, catalog)["status"] == "verified"


def test_absence_of_source_can_only_bind_an_abstention():
    fields, sources, catalog, reply = example()
    check = reply["sequence"]
    check.update(verdict="not_established", citations=[], source_quote="")
    receipt = bind_relation_audit(reply, fields, sources, catalog)
    assert validate_relation_audit(receipt, fields, sources)["status"] == "needs_revision"
    for verdict, quote in [("supported", ""), ("contradicted", ""), ("not_established", "draft")]:
        check.update(verdict=verdict, source_quote=quote)
        with pytest.raises(RelationAuditError, match="unknown_source_quote"):
            bind_relation_audit(reply, fields, sources, catalog)


def test_single_paragraph_group_is_unambiguous_but_a_multi_paragraph_group_is_not():
    fields, sources, catalog, reply = example()
    reply["comparison"]["citations"] = ["s1", "p1"]
    receipt = bind_relation_audit(reply, fields, sources, catalog)
    assert receipt["checks"]["comparison"]["citations"] == [catalog["p1"]]
    sources["paper"] += "\n\nA separate experiment."
    _, catalog = review_passages(sources)
    with pytest.raises(RelationAuditError, match="unknown_citation"):
        bind_relation_audit(reply, fields, sources, catalog)


@pytest.mark.parametrize(
    "mutation", ["missing_dimension", "partial_display", "unknown_citation", "invented_quote"]
)
def test_relation_audit_rejects_unbound_or_partial_reviews(mutation):
    fields, sources, catalog, reply = example()
    if mutation == "missing_dimension":
        del reply["comparison"]
    elif mutation == "partial_display":
        reply["sequence"]["display_field"] = "effects_and_limits"
    elif mutation == "unknown_citation":
        reply["attribution"]["citations"] = ["p99"]
    else:
        reply["comparison"]["source_quote"] = "Invented experimental measurement."
    with pytest.raises(ValueError):
        bind_relation_audit(reply, fields, sources, catalog)


@pytest.mark.parametrize("mutation", ["none", "fields", "sources", "anchor", "status"])
def test_relation_checkpoint_is_bound_to_exact_sources_and_fields(mutation):
    fields, sources, catalog, reply = example()
    receipt = bind_relation_audit(reply, fields, sources, catalog)
    if mutation == "fields":
        fields["effects_and_limits"] += " Rewritten."
    elif mutation == "sources":
        sources["paper"] += " A new revision."
    elif mutation == "anchor":
        receipt["checks"]["sequence"]["citations"][0]["start"] += 1
    elif mutation == "status":
        receipt["checks"]["sequence"]["verdict"] = "contradicted"
    if mutation == "none":
        assert validate_relation_audit(receipt, fields, sources)["status"] == "verified"
    else:
        with pytest.raises(ValueError):
            validate_relation_audit(receipt, fields, sources)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
@pytest.mark.parametrize("english", [False, True])
def test_known_errors_override_model_pass_with_separate_attribution(case, english, monkeypatch):
    fields = {"optimization": case["wrong_method"], "effects_and_limits": case["wrong_effect"]}
    target = {
        "gemm-softmax-order": "sequence",
        "system-result-local-method": "attribution",
        "simulator-comparison-parties": "comparison",
        "parallel-degree-versus-device-count": "sequence",
    }[case["id"]]
    if english:
        if case["id"] == "parallel-degree-versus-device-count":
            fields["optimization"] = (
                "When expert parallelism exceeds four GPUs, it adds tensor parallelism."
            )
        elif target == "sequence":
            fields["optimization"] = (
                "Next iteration's matrix multiplication overlaps the current iteration's softmax."
            )
        elif target == "attribution":
            fields["optimization"] = "Early rejection avoids wasted computation."
            fields["effects_and_limits"] = (
                "This early-rejection policy processes 75% more requests than vLLM."
            )
        else:
            fields["effects_and_limits"] = (
                "DistServe and vLLM differ in SLO attainment by less than two percentage points."
            )
    sources = {"paper": case["source"]}
    reply = {
        key: {
            "verdict": "supported",
            "display_field": field,
            "source_quote": case["source"],
            "citations": ["p1"],
            "reason": "Simulated false pass.",
        }
        for key, field in DIMENSIONS.items()
    }
    generator = ModelGenerator(None)
    calls = []

    def generate(prompt, payload, identity, **kwargs):
        calls.append((prompt, payload, kwargs))
        return json.dumps(copy.deepcopy(reply))

    monkeypatch.setattr(generator, "_generate", generate)
    receipt = generator.audit_paper_relations(case["id"], fields, sources)
    assert receipt["status"] == "needs_revision"
    assert receipt["checks"][target]["verdict"] == "contradicted"
    assert receipt["rule_overrides"][target]["model_verdict"] == "supported"
    assert validate_relation_audit(receipt, fields, sources) == receipt
    assert len(calls) == 1
    assert calls[0][0] == "reader_relations"
    assert calls[0][2]["role"] == "review"
    assert ("j+1" in calls[0][2]["correction"]) == (case["id"] == "gemm-softmax-order")


def test_invalid_model_json_is_a_safe_review_failure(monkeypatch):
    generator = ModelGenerator(None)
    monkeypatch.setattr(generator, "_generate", lambda *a, **k: "Not JSON; untrusted content")
    with pytest.raises(RelationAuditError, match="^paper_relation_invalid_response$"):
        generator.audit_paper_relations("paper", *example()[:2])


@pytest.mark.parametrize(
    "bad", [None, {"checks": None}, {"checks": ["sequence", "attribution", "comparison"]}]
)
def test_malformed_relation_checkpoint_is_rejected_as_invalid(bad):
    fields, sources, catalog, reply = example()
    receipt = bind_relation_audit(reply, fields, sources, catalog)
    if bad is None:
        receipt = None
    else:
        receipt.update(bad)
    with pytest.raises(ValueError):
        validate_relation_audit(receipt, fields, sources)
