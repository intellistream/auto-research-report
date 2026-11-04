"""A reading view may change layout, never model assertions or their constraints."""

import importlib
from types import SimpleNamespace

import pytest
from test_editorial_contracts import source_item

from sage_vllm_daily.contracts.editorial import EditorialDocument, EditorialField
from sage_vllm_daily.contracts.editorial_claims import ClaimProposal
from sage_vllm_daily.editorial.claims import bind_claim, render_claims
from sage_vllm_daily.editorial.sources import catalog_from_items


def result_for(text, *, subject, action, body, fields=("method",), reviewer=False):
    item = source_item(text)
    if reviewer:
        item.source_type = "review_comment"
    catalog = catalog_from_items([item])
    block = catalog.blocks[0]
    claims = [
        bind_claim(
            f"{field}.1",
            field,
            ClaimProposal(source_id=block.source_id, subject=subject, action=action, text=body),
            catalog,
            {block.source_id},
        )
        for field in fields
    ]
    document = EditorialDocument(
        revision=1, fields={c.target_field: render_claims([c]) for c in claims}
    )
    document.fields["measurement"] = EditorialField(
        text="作者报告：Latency 8→9 ms。", source_ids=[block.source_id]
    )
    return SimpleNamespace(title="测试条目", document=document, claims=claims, catalog=catalog)


def present(result):
    return importlib.import_module("sage_vllm_daily.editorial.presentation").reading_view(result)


def test_chinese_conjunction_preserves_all_three_conditions_and_exact_body():
    result = result_for(
        "For workers>1, offload=true, and shared=false, validation passes.",
        subject="validation",
        action="passes",
        body="当前验证会通过。",
        fields=("delivery",),
        reviewer=True,
    )
    before = result.document.model_dump_json()
    view = present(result)
    assert (
        "workers>1" in view.markdown
        and "offload=true" in view.markdown
        and "shared=false" in view.markdown
    )
    assert "且" in view.markdown and "审阅者指出" in view.markdown
    assert "当前验证会通过。" in view.markdown
    assert "作者报告：Latency 8→9 ms。" in view.markdown
    assert result.document.model_dump_json() == before
    assert view.audit["model_text_changed"] is False
    assert view.audit["fixed_fields_unchanged"] is True


def test_unresolved_context_remains_visible_once_and_has_local_references():
    source = "The old path runs alone when batching is disabled. The new path packs images."
    result = result_for(
        source,
        subject="The new path",
        action="packs images",
        body="新路径打包图片。",
        fields=("headline", "method"),
    )
    assert all(c.premise_status == "unresolved" for c in result.claims)
    view = present(result)
    assert view.markdown.count("来源上下文 C1") == 1
    assert view.markdown.count("见 C1") == 2
    assert source in view.markdown
    assert "关系待核验" in view.markdown
    assert view.audit["verbatim_context_blocks"] == 1
    assert view.audit["preserved_claim_ids"] == ["headline.1", "method.1"]


def test_nonconjunction_conditions_are_not_translated_into_and():
    result = result_for(
        "If shared=true or workers=1, validation passes.",
        subject="validation",
        action="passes",
        body="验证会通过。",
    )
    view = present(result)
    assert "shared=true or workers=1" in view.markdown
    assert "在 `shared=true` 且 `workers=1`" not in view.markdown


def test_document_claim_drift_cannot_silently_discard_existing_text():
    result = result_for(
        "The worker reads rows.", subject="worker", action="reads", body="工作线程读取行。"
    )
    result.document.fields["method"].text += "另一条尚未绑定的解释。"
    with pytest.raises(ValueError, match="document"):
        present(result)


def test_tampered_premise_cannot_disappear_in_reading_view():
    result = result_for(
        "For workers>1 and shared=false, validation passes.",
        subject="validation",
        action="passes",
        body="验证会通过。",
    )
    result.claims[0].premises = []
    with pytest.raises(ValueError, match="binding"):
        present(result)
