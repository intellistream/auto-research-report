"""Atomic prose stays attached to one complete source and its explicit guards."""

import importlib
import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_editorial_contracts import source_item

from sage_vllm_daily.agents.harness import Trace
from sage_vllm_daily.contracts.editorial import SourceRef
from sage_vllm_daily.editorial.sources import catalog_from_items
from sage_vllm_daily.schemas import EvidenceItem

CASES = Path(__file__).resolve().parents[1] / "docs/quality-cases/editorial-facts-tables-20261102"


def test_atomic_claim_modules_exist():
    for name in ("sage_vllm_daily.contracts.editorial_claims", "sage_vllm_daily.editorial.claims"):
        assert importlib.util.find_spec(name), "source-bound atomic claims are not implemented"


@pytest.fixture
def api():
    names = ["sage_vllm_daily.contracts.editorial_claims", "sage_vllm_daily.editorial.claims"]
    for name in names:
        assert importlib.util.find_spec(name), "source-bound atomic claims are not implemented"
    return tuple(importlib.import_module(name) for name in names)


def archived_catalog(case):
    data = json.loads((CASES / case / "input.json").read_text(encoding="utf-8"))
    return catalog_from_items(
        [EvidenceItem.model_validate(item) for item in data["evidence_items"]]
    )


def proposal(contracts, block, **changes):
    data = dict(
        source_id=block.source_id,
        subject="validation",
        action="passes",
        outcome=None,
        text="此配置下校验仍会通过。",
    )
    data.update(changes)
    return contracts.ClaimProposal(**data)


def bind(api, cat, block=None, field="method", **changes):
    contracts, claims = api
    block = block or cat.blocks[0]
    return claims.bind_claim(
        "claim-1", field, proposal(contracts, block, **changes), cat, {block.source_id}
    )


def test_archived_trigger_keeps_omitted_boolean_and_not_documented_contract(api):
    cat = archived_catalog("a7-run3")
    block = next(b for b in cat.blocks if "although the documented contract" in b.text)
    bound = bind(
        api, cat, block, field="delivery", text="DP>1 且 cpu_offload=true 时校验仍会通过。"
    )
    assert bound.source == SourceRef(source_id=block.source_id, quote=block.text)
    assert bound.source_type == "review_comment"
    assert bound.premise_status == "explicit_conjunction"
    assert len(bound.premises) == 1
    guards = " ".join(p.quote for p in bound.premises)
    assert "`DP>1`, `cpu_offload=true`, and `dp_shared_memory=false`" in guards
    assert "DP=PP=PCP=DCP=1" not in guards
    assert "dp_shared_memory=false" in bound.rendered_text
    assert "审阅者" in bound.rendered_text
    assert bound.semantic_status == "needs_semantic_review"
    assert bound.limitations


@pytest.mark.parametrize(
    "suffix",
    [
        "only if offload is enabled.",
        ", unless shared buffers are in use.",
        "; when offload is disabled, validation fails.",
    ],
)
def test_guard_suffix_cannot_disappear_after_recognized_prefix(api, suffix):
    text = "For workers>1 and shared=false, validation passes " + suffix
    cat = catalog_from_items([source_item(text)])
    bound = bind(api, cat)
    assert bound.premise_status == "unresolved"
    assert bound.premises[0].quote == text


def test_format_only_anchor_changes_resolve_back_to_exact_source(api):
    cat = catalog_from_items(
        [
            source_item(
                "The NPU gathers rows via a   masked kernel; changes `shared_pool` to `true`."
            )
        ]
    )
    bound = bind(
        api,
        cat,
        subject="The NPU",
        action="gathers rows via a masked kernel",
        outcome="changes shared_pool to true",
    )
    assert bound.proposal.action == "gathers rows via a   masked kernel"
    assert bound.proposal.outcome == "changes `shared_pool` to `true`"
    with pytest.raises(ValueError):
        bind(api, cat, subject="The NPU", action="gathers all rows")


def test_guard_from_old_path_is_not_attached_as_new_path_precondition(api):
    text = "The old path launches kernels per image, even when inputs arrive together. The new path batches images."
    cat = catalog_from_items([source_item(text)])
    bound = bind(api, cat, subject="The new path", action="batches images")
    assert bound.premise_status == "unresolved"
    assert bound.premises[0].quote == text
    assert "来源上下文" in bound.rendered_text


def test_shared_verb_does_not_join_different_subjects_to_a_guard(api):
    text = "For packed=false, the old path uses one kernel per image. The new path uses batched kernels."
    cat = catalog_from_items([source_item(text)])
    bound = bind(api, cat, subject="The new path", action="uses", outcome="batched kernels")
    assert bound.premise_status == "unresolved"
    assert bound.premises[0].quote == text


@pytest.mark.parametrize(
    "text",
    [
        "延迟降低30%。",
        "吞吐提升1.2倍。",
        "峰值增加约0.4到0.5 GB。",
        "可减少10ms延迟。",
        "可节省2GiB显存。",
    ],
)
def test_measurements_cannot_bypass_fixed_experiment_rendering(api, text):
    cat = catalog_from_items([source_item("The worker batches inputs; speedup is 1.2x.")])
    with pytest.raises(ValueError, match="measurement"):
        bind(api, cat, subject="worker", action="batches", text=text)


@pytest.mark.parametrize(
    "guard",
    [
        "workers >= 4, cache_enabled = false, and shared_buffer = true",
        "`workers` > `7` and `cache_enabled` == `True` and `shared_buffer` = `False`",
        "ratio < -0.5 and rate >= 1e-3",
        "`parallel.dp>3`, `offload=true`, and `shared=false`",
    ],
)
def test_generic_numeric_boolean_and_whitespace_guards_are_preserved(api, guard):
    cat = catalog_from_items([source_item(f"For {guard}, validation passes.")])
    bound = bind(api, cat)
    assert bound.premise_status == "explicit_conjunction"
    assert guard in bound.premises[0].quote
    assert guard in bound.rendered_text


def test_natural_scope_cannot_disappear_from_archived_claim(api):
    cat = archived_catalog("a7-run3")
    block = next(b for b in cat.blocks if "For the validated Qwen PLE configuration" in b.text)
    bound = bind(
        api,
        cat,
        block,
        field="attribution",
        subject="this branch",
        action="is never exercised",
        text="这条生产分支从未被执行。",
    )
    assert bound.premise_status == "literal_scope"
    assert "For the validated Qwen PLE configuration" in bound.rendered_text
    assert "ETP == TP" in bound.rendered_text
    assert all(p.quote in block.text and p.source_id == block.source_id for p in bound.premises)


@pytest.mark.parametrize(
    "text",
    [
        "For workers > 1 or cache_enabled = true, validation passes.",
        "Unless workers > 1 and cache_enabled = true, validation passes.",
        "If not (workers > 1 and cache_enabled = true), validation passes.",
        "For workers > 1, cache_enabled = true, validation passes.",
        "Bei workers > 1 und cache_enabled = true, validation passes.",
        "For workers > 1, or cache_enabled = true, validation passes.",
        "For workers > 1, unless cache_enabled = true, validation passes.",
        "For workers > 1 and cache_enabled = true, except when shared = false, validation passes.",
        "For workers > 1, maybe cache_enabled = true, validation passes.",
    ],
)
def test_unresolved_logic_retains_literal_clause_without_claiming_conjunction(api, text):
    cat = catalog_from_items([source_item(text)])
    bound = bind(api, cat)
    assert bound.premise_status == "unresolved"
    assert bound.premises == [SourceRef(source_id=cat.blocks[0].source_id, quote=text)]
    assert text in bound.rendered_text
    assert bound.semantic_status == "needs_semantic_review"


@pytest.mark.parametrize("name", ["subject", "action", "outcome"])
def test_fabricated_atomic_anchor_is_rejected(api, name):
    cat = catalog_from_items([source_item("validation passes and returns true.")])
    with pytest.raises(ValueError, match=name):
        bind(api, cat, **{name: "not present in the source"})


def test_anchors_cannot_be_joined_across_source_units(api):
    cat = catalog_from_items([source_item("validation checks inputs.\nThe next stage passes.")])
    with pytest.raises(ValueError, match="action"):
        bind(api, cat)


@pytest.mark.parametrize("field", ["headline", "location", "problem", "method"])
def test_reviewer_cannot_be_used_as_author_source(api, field):
    item = source_item("validation passes.").model_copy(update={"source_type": "review_comment"})
    cat = catalog_from_items([item])
    with pytest.raises(ValueError, match="author"):
        bind(api, cat, field=field)


@pytest.mark.parametrize("field", ["delivery", "attribution"])
def test_author_cannot_be_presented_as_reviewer(api, field):
    cat = catalog_from_items([source_item("validation passes.")])
    with pytest.raises(ValueError, match="reviewer"):
        bind(api, cat, field=field)


@pytest.mark.parametrize(
    "text,truncated,source_type",
    [
        ("validation passes.", True, "pr_body"),
        ("```python\nvalidation passes.\n```", False, "pr_body"),
        ("~~~text\nvalidation passes.\n~~~", False, "pr_body"),
        ("validation passes.", False, "diff"),
        ("validation passes.", False, "issue_comment"),
        ("| validation | passes |", False, "pr_body"),
    ],
)
def test_ineligible_units_cannot_be_bound(api, text, truncated, source_type):
    item = source_item(text).model_copy(update={"truncated": truncated, "source_type": source_type})
    cat = catalog_from_items([item])
    block = next(b for b in cat.blocks if "validation" in b.text)
    with pytest.raises(ValueError, match="eligible"):
        bind(api, cat, block)


def test_fence_state_does_not_leak_to_another_source_item(api):
    cat = catalog_from_items(
        [source_item("```\nunfinished code"), source_item("validation passes.", "other")]
    )
    bound = bind(api, cat, cat.blocks[-1], field="method")
    assert "作者" in bound.rendered_text


@pytest.mark.parametrize("foreign", [False, True])
def test_source_id_must_be_in_catalog_and_allowed_set(api, foreign):
    contracts, claims = api
    cat = catalog_from_items([source_item("validation passes.")])
    value = proposal(contracts, cat.blocks[0])
    if foreign:
        value.source_id = "attacker-controlled-source"
    with pytest.raises(ValueError, match="source"):
        claims.bind_claim(
            "claim", "delivery", value, cat, set() if not foreign else {value.source_id}
        )


@pytest.mark.parametrize(
    "extra",
    [
        {"premises": []},
        {"source": {"source_id": "fake", "quote": "fake"}},
        {"source_type": "pr_body"},
        {"target_field": "method"},
    ],
)
def test_model_cannot_supply_program_owned_binding(api, extra):
    contracts, _ = api
    cat = catalog_from_items([source_item("validation passes.")])
    with pytest.raises(ValidationError):
        proposal(contracts, cat.blocks[0], **extra)


@pytest.mark.parametrize("text", ["", "no Chinese translation", "中" * 351])
def test_proposal_requires_bounded_chinese_rendering(api, text):
    contracts, _ = api
    cat = catalog_from_items([source_item("validation passes.")])
    with pytest.raises(ValidationError):
        proposal(contracts, cat.blocks[0], text=text)


def test_render_keeps_claims_separate_with_program_attribution_and_deduplicated_ids(api):
    _, claims = api
    cat = catalog_from_items([source_item("validation passes. validation returns true.")])
    first = bind(api, cat)
    second = claims.bind_claim(
        "claim-2",
        "method",
        first.proposal.model_copy(update={"action": "returns true", "text": "校验返回真。"}),
        cat,
        {cat.blocks[0].source_id},
    )
    rendered = claims.render_claims([first, second])
    assert rendered.text.splitlines() == [first.rendered_text, second.rendered_text]
    assert rendered.source_ids == [cat.blocks[0].source_id]
    assert rendered.text.count("作者") == 2


def test_render_rejects_cross_field_or_empty_claims(api):
    _, claims = api
    cat = catalog_from_items([source_item("validation passes.")])
    with pytest.raises(ValueError):
        claims.render_claims([])
    with pytest.raises(ValueError, match="field"):
        claims.render_claims([bind(api, cat), bind(api, cat, field="headline")])


def test_text_replacement_preserves_source_field_and_complete_premises(api):
    _, claims = api
    cat = catalog_from_items([source_item("For workers>2 and shared=false, validation passes.")])
    original = bind(api, cat)
    replacement = original.proposal.model_copy(update={"text": "校验没有阻止这一配置。"})
    updated = claims.replace_claim_text(original, replacement, cat, {cat.blocks[0].source_id})
    assert updated.proposal.text == replacement.text
    for name in ("claim_id", "target_field", "source", "source_type", "premises", "premise_status"):
        assert getattr(updated, name) == getattr(original, name)
    assert "shared=false" in updated.rendered_text
    assert original.proposal.text != replacement.text


@pytest.mark.parametrize(
    "changed",
    [
        {"source_id": "other"},
        {"subject": "passes"},
        {"action": "validation"},
        {"outcome": "passes"},
    ],
)
def test_text_replacement_cannot_reassign_atomic_identity(api, changed):
    _, claims = api
    cat = catalog_from_items([source_item("validation passes.")])
    original = bind(api, cat)
    with pytest.raises(ValueError, match="identity"):
        claims.replace_claim_text(
            original, original.proposal.model_copy(update=changed), cat, {cat.blocks[0].source_id}
        )


def test_tampered_program_owned_premises_cannot_survive_replacement(api):
    _, claims = api
    cat = catalog_from_items([source_item("For workers>2 and shared=false, validation passes.")])
    original = bind(api, cat)
    tampered = original.model_copy(update={"premises": []})
    with pytest.raises(ValueError, match="binding"):
        claims.replace_claim_text(tampered, original.proposal, cat, {cat.blocks[0].source_id})


def test_transfer_source_and_trace_round_trip_keep_semantic_review_required(api):
    contracts, claims = api
    cat = archived_catalog("transfer-run3")
    block = next(b for b in cat.blocks if "Packing applies only" in b.text)
    bound = bind(
        api,
        cat,
        block,
        field="method",
        subject="Packing",
        action="applies only to FlashAttention with two or more images",
        text="打包适用于 FlashAttention 且每次调用至少有两张图片的情况。",
    )
    clean = Trace().clean(bound.model_dump(mode="json"))
    restored = contracts.BoundClaim.model_validate_json(json.dumps(clean))
    assert restored == bound
    assert restored.source.quote == block.text
    assert restored.semantic_status == "needs_semantic_review"
    assert claims.render_claims([restored]).source_ids == [block.source_id]


def test_source_only_guards_are_not_reused_between_claims(api):
    _, claims = api
    cat = catalog_from_items(
        [
            source_item(
                "For workers>2 and shared=false, validation passes.\nFor workers=1 and shared=true, validation passes."
            )
        ]
    )
    first = bind(api, cat, cat.blocks[0])
    second = claims.bind_claim(
        "claim-2", "method", proposal(api[0], cat.blocks[1]), cat, {b.source_id for b in cat.blocks}
    )
    assert "shared=false" in first.rendered_text and "shared=true" not in first.rendered_text
    assert "shared=true" in second.rendered_text and "shared=false" not in second.rendered_text


def test_unknown_guard_is_not_discarded_beside_a_known_guard(api):
    text = "For workers>2 and shared=false, validation passes. Bei cache_enabled=true, validation passes."
    cat = catalog_from_items([source_item(text)])
    bound = bind(api, cat)
    assert bound.premise_status == "unresolved"
    assert "Bei cache_enabled=true" in bound.rendered_text


def test_invalid_bypassed_proposal_is_revalidated_at_binding(api):
    contracts, claims = api
    cat = catalog_from_items([source_item("validation passes.")])
    invalid = proposal(contracts, cat.blocks[0]).model_copy(update={"text": "中" * 351})
    with pytest.raises(ValidationError):
        claims.bind_claim("claim", "method", invalid, cat, {cat.blocks[0].source_id})


def test_text_replacement_rejects_catalog_quote_rebinding(api):
    _, claims = api
    cat = catalog_from_items([source_item("For workers>2 and shared=false, validation passes.")])
    original = bind(api, cat)
    changed_block = cat.blocks[0].model_copy(
        update={"text": "validation passes without the original condition."}
    )
    changed_catalog = cat.model_copy(update={"blocks": [changed_block]})
    with pytest.raises(ValueError, match="binding"):
        claims.replace_claim_text(
            original, original.proposal, changed_catalog, {cat.blocks[0].source_id}
        )


def test_render_rejects_duplicate_claim_identity(api):
    _, claims = api
    cat = catalog_from_items([source_item("validation passes.")])
    bound = bind(api, cat)
    with pytest.raises(ValueError, match="duplicate"):
        claims.render_claims([bound, bound])


@pytest.mark.parametrize(
    "reference",
    [
        {"source_id": "outside-source", "quote": "For workers>2 and shared=false"},
        {"source_id": None, "quote": "For workers>99 and shared=true"},
    ],
)
def test_bound_contract_rejects_foreign_or_fabricated_premise_refs(api, reference):
    contracts, _ = api
    cat = catalog_from_items([source_item("For workers>2 and shared=false, validation passes.")])
    bound = bind(api, cat)
    data = bound.model_dump()
    reference["source_id"] = reference["source_id"] or bound.source.source_id
    data["premises"] = [reference]
    with pytest.raises(ValidationError, match="premise"):
        contracts.BoundClaim.model_validate(data)


def test_bound_contract_rejects_mismatched_source_identity(api):
    contracts, _ = api
    cat = catalog_from_items([source_item("validation passes.")])
    bound = bind(api, cat)
    data = bound.model_dump()
    data["source"]["source_id"] = "outside-source"
    with pytest.raises(ValidationError, match="source"):
        contracts.BoundClaim.model_validate(data)


def test_distinct_conditional_scenarios_cannot_be_merged_as_one_conjunction(api):
    text = "For workers>1 and shared=false, validation passes. For workers=1 and shared=true, validation fails."
    cat = catalog_from_items([source_item(text)])
    bound = bind(api, cat)
    assert bound.premise_status == "unresolved"
    assert bound.premises == [SourceRef(source_id=cat.blocks[0].source_id, quote=text)]
