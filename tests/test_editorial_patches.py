import importlib

import pytest
from test_editorial_contracts import ref, source_item


def test_editorial_patch_module_exists():
    assert importlib.util.find_spec("sage_vllm_daily.contracts.editorial"), (
        "contracts needed for patches"
    )


@pytest.fixture
def setup():
    from sage_vllm_daily.contracts.editorial import (
        CoverageRequirement,
        EditorialDocument,
        EditorialField,
        ScopedPatch,
    )
    from sage_vllm_daily.editorial.patches import apply_patch, document_digest
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_document

    catalog = catalog_from_items([source_item("Nova Z2, TP6, FP16:\nThroughput: 280 tok/s")])
    source_id = catalog.blocks[0].source_id
    document = EditorialDocument(
        revision=3,
        fields={
            "effect": EditorialField(text="Nova Z2, FP16", source_ids=[source_id]),
            "method": EditorialField(text="unchanged bytes\n保留", source_ids=[source_id]),
        },
    )
    requirement = CoverageRequirement(
        requirement_id="conditions",
        target_field="effect",
        description="conditions",
        evidence=[ref(catalog.blocks[0])],
        required_text=["TP6", "FP16"],
    )
    issues = validate_document(document, [requirement], catalog).issues
    patch = ScopedPatch(
        expected_digest=document_digest(document),
        target_field="effect",
        replacement=EditorialField(text="Nova Z2, TP6, FP16", source_ids=[source_id]),
        issue_ids=[issues[0].issue_id],
    )
    return document, patch, [requirement], catalog, issues, apply_patch


def test_patch_closes_structural_issue_preserves_other_fields(setup):
    document, patch, requirements, catalog, issues, apply_patch = setup
    result = apply_patch(document, patch, requirements, catalog, issues)
    assert result.revision == 4
    assert result.fields["effect"].text == "Nova Z2, TP6, FP16"
    assert result.fields["method"].model_dump() == document.fields["method"].model_dump()
    assert document.revision == 3
    assert "TP6" not in document.fields["effect"].text


@pytest.mark.parametrize(
    "failure",
    [
        "stale",
        "no_op",
        "spacing",
        "citation_only",
        "unknown_source",
        "unknown_issue",
        "missing_condition",
        "regression",
        "wrong_target",
    ],
)
def test_patch_rejects_invalid_progress(setup, failure):
    document, patch, requirements, catalog, issues, apply_patch = setup
    if failure == "stale":
        document.revision += 1
    elif failure == "no_op":
        patch.replacement = document.fields["effect"].model_copy(deep=True)
    elif failure == "spacing":
        patch.replacement.text = "  Nova Z2,  FP16 \n"
    elif failure == "citation_only":
        patch.replacement.text = document.fields["effect"].text
        patch.replacement.source_ids.append(catalog.blocks[1].source_id)
    elif failure == "unknown_source":
        patch.replacement.source_ids.append("invented")
    elif failure == "unknown_issue":
        patch.issue_ids = ["unknown"]
    elif failure == "missing_condition":
        patch.replacement.text = "Nova Z2, FP16; edited"
    elif failure == "regression":
        patch.replacement.text = "Nova Z2, TP6"
    elif failure == "wrong_target":
        patch.target_field = "method"
    with pytest.raises(ValueError):
        apply_patch(document, patch, requirements, catalog, issues)


def test_requirement_cannot_be_fabricated_despite_existing_source_id(setup):
    from sage_vllm_daily.editorial.validation import validate_document

    document, _, requirements, catalog, _, _ = setup
    requirements[0].required_text = ["TP96"]
    document.fields["effect"].text += " TP96"
    assert not validate_document(document, requirements, catalog).structural_pass


def test_citation_without_condition_never_satisfies_coverage(setup):
    _, _, _, _, issues, _ = setup
    assert len(issues) == 1
    assert issues[0].code == "missing_coverage"


def test_semantic_issue_cannot_be_closed_by_structural_patch(setup):
    from sage_vllm_daily.contracts.editorial import EditorialIssue

    document, patch, requirements, catalog, issues, apply_patch = setup
    semantic = EditorialIssue(
        issue_id="semantic",
        target_field="effect",
        code="semantic_review",
        message="check whether larger cache is a resource benefit",
    )
    patch.issue_ids = [semantic.issue_id]
    with pytest.raises(ValueError, match="structural"):
        apply_patch(document, patch, requirements, catalog, issues + [semantic])


def test_condition_token_does_not_match_different_parallelism(setup):
    from sage_vllm_daily.editorial.validation import validate_document

    document, _, requirements, catalog, _, _ = setup
    document.fields["effect"].text += " TP64"
    assert not validate_document(document, requirements, catalog).structural_pass


@pytest.mark.parametrize(
    "source, rendered, token",
    [
        ("Latency: 3.18s → 3.32s", "延迟3.18→3.32 s", "3.18"),
        ("Memory: 52.40 GiB", "内存52.4 GiB", "52.4"),
    ],
)
def test_numeric_coverage_accepts_adjacent_unit_and_decimal_equivalence(source, rendered, token):
    from sage_vllm_daily.contracts.editorial import (
        CoverageRequirement,
        EditorialDocument,
        EditorialField,
    )
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_document

    catalog = catalog_from_items([source_item(source)])
    requirement = CoverageRequirement(
        requirement_id="number",
        target_field="measurement",
        description="preserve measured number",
        evidence=[ref(catalog.blocks[0])],
        required_text=[token],
    )
    document = EditorialDocument(
        revision=0,
        fields={
            "measurement": EditorialField(text=rendered, source_ids=[catalog.blocks[0].source_id])
        },
    )
    assert validate_document(document, [requirement], catalog).structural_pass


def test_program_authored_translation_keeps_english_source_anchor():
    from sage_vllm_daily.contracts.editorial import (
        CoverageRequirement,
        EditorialDocument,
        EditorialField,
    )
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.editorial.validation import validate_document

    catalog = catalog_from_items([source_item("Offload is disabled by default; TP3 required")])
    requirement = CoverageRequirement(
        requirement_id="default",
        target_field="scope",
        description="default and configuration",
        evidence=[ref(catalog.blocks[0])],
        required_text=["disabled by default", "TP3"],
        accepted_forms={"disabled by default": ["默认关闭", "默认禁用"]},
    )
    document = EditorialDocument(
        revision=0,
        fields={
            "scope": EditorialField(text="默认关闭；TP3", source_ids=[catalog.blocks[0].source_id])
        },
    )
    assert validate_document(document, [requirement], catalog).structural_pass
    document.fields["scope"].text = "默认关闭；TP32"
    assert not validate_document(document, [requirement], catalog).structural_pass


def test_translation_alias_cannot_introduce_unknown_requirement():
    from pydantic import ValidationError

    from sage_vllm_daily.contracts.editorial import CoverageRequirement

    with pytest.raises(ValidationError):
        CoverageRequirement(
            requirement_id="default",
            target_field="scope",
            description="default",
            evidence=[{"source_id": "source", "quote": "disabled by default"}],
            required_text=["disabled by default"],
            accepted_forms={"TP3": ["three-way"]},
        )
