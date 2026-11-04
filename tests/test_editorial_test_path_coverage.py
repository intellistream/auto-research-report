"""A closed test-path obligation cannot be satisfied by copied source prefixes."""

import json
from pathlib import Path

import pytest
from test_editorial_contracts import source_item

from sage_vllm_daily.contracts.editorial import (
    CoverageRequirement,
    EditorialDocument,
    EditorialField,
)
from sage_vllm_daily.contracts.editorial_claims import BoundClaim, ClaimProposal
from sage_vllm_daily.editorial.claims import bind_claim
from sage_vllm_daily.editorial.requirements import prose_requirements
from sage_vllm_daily.editorial.sources import catalog_from_items
from sage_vllm_daily.editorial.validation import validate_document
from sage_vllm_daily.schemas import EvidenceItem


@pytest.fixture
def real_catalog():
    path = (
        Path(__file__).parents[1]
        / "docs/quality-cases/editorial-facts-tables-20261102/a7-input.json"
    )
    items = json.loads(path.read_text(encoding="utf-8"))["evidence_items"]
    item = next(v for v in items if "tests reconstruct the permutation" in v["text"])
    return catalog_from_items([EvidenceItem.model_validate(item)])


def requirements(catalog):
    return [r for r in prose_requirements(catalog) if r.test_path is not None]


def claim(catalog, text, *, source_id=None):
    block = catalog.blocks[0]
    return bind_claim(
        "attribution.1",
        "attribution",
        ClaimProposal(
            source_id=source_id or block.source_id,
            subject="tests",
            action="reconstruct",
            outcome=None,
            text=text,
        ),
        catalog,
        catalog.by_id(),
    )


def report(catalog, texts, *, field_text=None, claims_override=None):
    claims = [claim(catalog, text) for text in texts]
    doc = EditorialDocument(
        revision=1,
        fields={
            "attribution": EditorialField(
                text=field_text or "\n".join(c.rendered_text for c in claims),
                source_ids=[catalog.blocks[0].source_id],
            )
        },
    )
    return validate_document(
        doc,
        requirements(catalog),
        catalog,
        accepted_claims=claims if claims_override is None else claims_override,
    )


def test_real_source_creates_a_separate_source_bound_test_path_obligation(real_catalog):
    reqs = requirements(real_catalog)
    assert len(reqs) == 1
    req = reqs[0]
    assert req.target_field == "attribution"
    assert req.evidence[0].source_id == "6872c784c93b91123f0f:L1"
    assert req.test_path.function == "init_ascend_model_parallel()"
    assert req.test_path.object_text == "permutation"
    assert "reconstruct the permutation independently" in req.test_path.actual_path_quote
    assert "未调用" in req.description and "测试" in req.description


def test_real_omission_fails_even_when_automatic_prefix_contains_the_entire_source(real_catalog):
    r = report(real_catalog, ["ETP 等于 TP，因此该分支未被执行。"])
    assert any(i.code == "missing_test_path_coverage" for i in r.issues)
    assert not r.structural_pass
    assert r.semantic_status == "needs_semantic_review"


def test_real_fact_in_accepted_proposal_is_covered_but_never_semantically_approved(real_catalog):
    r = report(
        real_catalog,
        ["新增测试独立重建排列，未调用 `init_ascend_model_parallel()`。"],
    )
    assert r.structural_pass
    assert r.semantic_status == "needs_semantic_review"


@pytest.mark.parametrize(
    "text",
    [
        "新增测试独立重建排列，调用 `init_ascend_model_parallel()`。",
        "新增测试独立重建排列，涉及 `init_ascend_model_parallel()`。",
        "新增测试独立重建排列，并非未调用 `init_ascend_model_parallel()`。",
        "新增测试独立重建排列，不是没有调用 `init_ascend_model_parallel()`。",
        "新增测试独立重建排列，未调用 `different_function()`。",
        "新增测试未独立重建排列，未调用 `init_ascend_model_parallel()`。",
        "未调用 `init_ascend_model_parallel()`。",
        "建议新增测试独立重建排列，未调用 `init_ascend_model_parallel()`。",
        "新增测试独立重建排列，未调用 `init_ascend_model_parallel()`，实际调用了它。",
    ],
)
def test_function_mention_or_negation_flip_is_not_coverage(real_catalog, text):
    assert not report(real_catalog, [text]).structural_pass


def test_rendered_english_or_chinese_prefix_cannot_substitute_for_accepted_proposal(real_catalog):
    good = "新增测试独立重建排列，未调用 `init_ascend_model_parallel()`。"
    assert not report(real_catalog, ["ETP 等于 TP。"], field_text=good).structural_pass
    assert not report(real_catalog, [good], claims_override=[]).structural_pass


def test_another_sources_identical_claim_does_not_satisfy_obligation(real_catalog):
    original = real_catalog.blocks[0]
    other = original.model_copy(update={"source_id": "other:L1", "item_id": "other"})
    catalog = real_catalog.model_copy(update={"blocks": [original, other]})
    good = "新增测试独立重建排列，未调用 `init_ascend_model_parallel()`。"
    foreign = claim(catalog, good, source_id="other:L1")
    assert not report(real_catalog, [good], claims_override=[foreign]).structural_pass


def test_generic_renamed_function_and_object_are_not_a7_specific():
    item = source_item(
        "The tests reconstruct the layout independently rather than invoking `mesh.build_groups()`.",
        item_id="renamed",
    )
    item.source_type = "review_comment"
    cat = catalog_from_items([item])
    req = requirements(cat)[0]
    assert req.test_path.function == "mesh.build_groups()"
    assert report(cat, ["测试自行重建布局；没有直接调用 `mesh.build_groups()`。"]).structural_pass
    assert not report(cat, ["测试自行重建排列；没有调用 `mesh.build_groups()`。"]).structural_pass


@pytest.mark.parametrize(
    "text",
    [
        "Please add tests that reconstruct the permutation independently rather than invoking `f()`.",
        "The tests might reconstruct the permutation independently rather than invoking `f()`.",
        "If enabled, the tests reconstruct the permutation independently rather than invoking `f()`.",
        "The tests do not reconstruct the permutation independently rather than invoking `f()`.",
    ],
)
def test_recognizer_does_not_recast_suggestions_or_guards_as_observations(text):
    item = source_item(text)
    item.source_type = "review_comment"
    assert requirements(catalog_from_items([item])) == []


@pytest.mark.parametrize("source_type,truncated", [("pr_body", False), ("review_comment", True)])
def test_only_complete_reviewer_observations_create_test_path_obligations(source_type, truncated):
    item = source_item(
        "The tests reconstruct the permutation independently rather than invoking `f()`."
    )
    item.source_type = source_type
    item.truncated = truncated
    assert requirements(catalog_from_items([item])) == []


def test_test_path_metadata_cannot_supply_unanchored_object_aliases(real_catalog):
    req = requirements(real_catalog)[0]
    req.test_path.object_forms.append("无关对象")
    accepted = claim(
        real_catalog, "新增测试独立重建无关对象，未调用 `init_ascend_model_parallel()`。"
    )
    doc = EditorialDocument(
        revision=1,
        fields={
            "attribution": EditorialField(
                text=accepted.rendered_text, source_ids=[accepted.source.source_id]
            )
        },
    )
    result = validate_document(doc, [req], real_catalog, accepted_claims=[accepted])
    assert any(i.code == "invalid_requirement" for i in result.issues)


def test_legacy_requirements_default_to_ordinary_coverage():
    req = CoverageRequirement(
        requirement_id="old",
        target_field="scope",
        description="legacy",
        evidence=[{"source_id": "source", "quote": "TP=1"}],
        required_text=["TP=1"],
    )
    assert req.test_path is None


def test_claim_target_is_part_of_coverage_identity(real_catalog):
    good = "新增测试独立重建排列，未调用 `init_ascend_model_parallel()`。"
    accepted = claim(real_catalog, good)
    wrong_field = BoundClaim.model_validate({**accepted.model_dump(), "target_field": "delivery"})
    assert not report(real_catalog, [good], claims_override=[wrong_field]).structural_pass


@pytest.mark.parametrize("complete", [True, False])
def test_agent_passes_source_bound_obligation_to_writer_and_accepted_claims_to_validation(complete):
    from test_editorial_agent import ScriptedHarness, agent_module, items

    from sage_vllm_daily.agents import Budget

    class TestPathHarness(ScriptedHarness):
        def run_structured(self, role, system, user, schema, budget):
            data = json.loads(user)
            if data["task"] != "boundaries":
                return super().run_structured(role, system, user, schema, budget)
            self.calls.append(data)
            obligation = next(r["test_path"] for r in data["required"] if r.get("test_path"))
            # The existing source encoder must translate the nested binding to
            # the writer's local source alias, not expose an unusable global ID.
            assert obligation["source_id"] in data["sources"]
            return schema.model_validate(
                {
                    "delivery": None,
                    "attribution": [
                        {
                            "source_id": obligation["source_id"],
                            "subject": "tests",
                            "action": "reconstruct",
                            "outcome": None,
                            "text": (
                                "测试独立重建排列，未调用 `build_groups()`。"
                                if complete
                                else "测试独立重建排列。"
                            ),
                        }
                    ],
                }
            )

    sources = items()
    sources[
        1
    ].text = (
        "The tests reconstruct the permutation independently rather than invoking `build_groups()`."
    )
    harness = TestPathHarness()
    result = (
        agent_module()
        .EditorialAgent(harness, Budget("test-path", max_tokens=30000, max_tool_calls=0))
        .write("test-path", "Test observation", sources)
    )
    assert any(c.target_field == "attribution" for c in result.claims)
    assert any(i.code == "missing_test_path_coverage" for i in result.issues) is not complete
    assert result.structural_pass is complete
    assert result.semantic_status == "needs_semantic_review"
    assert not any(c["task"] in {"claim_patch", "claim_ground"} for c in harness.calls)
