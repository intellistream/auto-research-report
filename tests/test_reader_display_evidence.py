"""Single spans and field claims cannot bypass source quantity/device checks."""

import copy

import pytest
from test_reader_multispan import pr67353
from test_reader_publication import FIELDS_VALUE, native_review

from sage_vllm_daily.daily_report.publication import (
    DiagnosticCategory,
    decide_publication,
    receipt_from_native,
)
from sage_vllm_daily.daily_report.reader import reader_source_hash
from sage_vllm_daily.daily_report.reader_delivery import (
    ReaderReviewProtocol,
    bind_reader_review,
    replay_reader_review,
    review_passages,
)


def single_span():
    fields, sources, _, reply = pr67353()
    sources["pr67353:body"] = sources["pr67353:body"].replace("about 1.75 s", "1.753 / 1.755 s")
    _, catalog = review_passages(sources)
    fact = reply["key_facts"][0]
    fact.pop("display_refs")
    fact["display_quote"] = fields["effects_and_limits"].split("。", 1)[0] + "。"
    fact["fact"] = "在单张 A100 上，32 张图像在约 1.75 秒内完成。"
    return fields, sources, catalog, reply


@pytest.mark.parametrize("bindings", [False, True])
def test_single_span_rounding_from_1753_and_1755_seconds_is_supported(bindings):
    fields, sources, catalog, reply = single_span()
    if bindings:
        reply["key_facts"][0]["display_bindings"] = [{"display_ref": "d6", "citations": ["p2"]}]
    native = bind_reader_review(reply, fields, sources, catalog=catalog)
    replay_reader_review(native, fields, sources, current_provenance_check=True)
    receipt = receipt_from_native(native, fields, sources)
    assert decide_publication("pr", receipt, fields, sources).status == "ready"


@pytest.mark.parametrize(
    "before,after,code", [("1.75", "0.75", "number_mismatch"), ("A100", "B300", "fact_conflict")]
)
@pytest.mark.parametrize("location", ["display", "field", "fact"])
def test_binding_rejects_single_span_or_field_tampering(before, after, code, location):
    fields, sources, catalog, reply = single_span()
    fact = reply["key_facts"][0]
    if location == "field":
        fields["optimization"] += f"实测在{after}上完成。" if before == "A100" else "耗时0.75秒。"
    elif location == "fact":
        fact["fact"] = fact["fact"].replace(before, after)
    else:
        fields["effects_and_limits"] = fields["effects_and_limits"].replace(before, after)
        fact["display_quote"] = fact["display_quote"].replace(before, after)
        fact["fact"] = fact["fact"].replace(before, after)
    with pytest.raises(ReaderReviewProtocol, match="^" + code + "$"):
        bind_reader_review(reply, fields, sources, catalog=catalog)


@pytest.mark.parametrize("hardware", [False, True])
@pytest.mark.parametrize("location", ["display", "field", "fact"])
def test_replay_and_direct_publication_reject_rehashed_single_span(hardware, location):
    fields, sources, catalog, reply = single_span()
    native = bind_reader_review(reply, fields, sources, catalog=catalog)
    before, after = ("A100", "B300") if hardware else ("1.75", "0.75")
    fact = native["key_facts"][0]
    if location == "field":
        fields["optimization"] += "实测在B300上完成。" if hardware else "耗时0.75秒。"
    elif location == "fact":
        fact["fact"] = fact["fact"].replace(before, after)
    else:
        fields["effects_and_limits"] = fields["effects_and_limits"].replace(before, after)
        fact["display_quote"] = fact["display_quote"].replace(before, after)
        fact["fact"] = fact["fact"].replace(before, after)
    native["fields_sha256"] = reader_source_hash(fields)
    with pytest.raises(ReaderReviewProtocol, match="fact_conflict|number_mismatch"):
        replay_reader_review(native, fields, sources, current_provenance_check=True)
    receipt = receipt_from_native(native, fields, sources)
    assert decide_publication("pr", receipt, fields, sources).status == "expert_required"
    # Exercise C1 directly without relying on native adapter diagnostics.
    receipt = receipt.model_copy(update={"diagnostics": ()})
    decision = decide_publication("pr", receipt, fields, sources)
    assert decision.status == "expert_required"
    assert DiagnosticCategory.FACT_CONFLICT in decision.categories


def test_single_span_gb10_cannot_be_replaced_by_another_device_with_same_number():
    fields, sources, _, reply = pr67353()
    fields = {k: text.replace("A100", "GB10") for k, text in fields.items()}
    sources = {k: text.replace("A100", "GB10") for k, text in sources.items()}
    reply["key_facts"][0]["fact"] = reply["key_facts"][0]["fact"].replace("A100", "GB10")
    _, catalog = review_passages(sources)
    native = bind_reader_review(reply, fields, sources, catalog=catalog)
    forged = copy.deepcopy(native)
    # Isolate the single result path; no unrelated boundary offsets are stale.
    forged["key_facts"] = forged["key_facts"][:1]
    fields["effects_and_limits"] = fields["effects_and_limits"].replace("GB10", "B10")
    forged["key_facts"][0]["display_quote"] = forged["key_facts"][0]["display_quote"].replace(
        "GB10", "B10"
    )
    forged["fields_sha256"] = reader_source_hash(fields)
    with pytest.raises(ReaderReviewProtocol, match="fact_conflict"):
        replay_reader_review(forged, fields, sources, current_provenance_check=True)
    decision = decide_publication(
        "pr", receipt_from_native(forged, fields, sources), fields, sources
    )
    assert decision.status == "expert_required"


@pytest.mark.parametrize("hardware", [False, True])
def test_uncited_archive_cannot_supply_a_tampered_single_span(hardware):
    fields, sources, _, reply = single_span()
    before, after = ("A100", "B300") if hardware else ("1.75", "0.75")
    # Keep the original references; an unrelated packet with the desired
    # device/value cannot lend support to the cited PR archive.
    sources["uncited:body"] = "Single B300 completes in 0.75 s."
    _, catalog = review_passages(sources)
    fields["effects_and_limits"] = fields["effects_and_limits"].replace(before, after)
    reply["key_facts"][0]["display_quote"] = reply["key_facts"][0]["display_quote"].replace(
        before, after
    )
    with pytest.raises(ReaderReviewProtocol, match="fact_conflict|number_mismatch"):
        bind_reader_review(reply, fields, sources, catalog=catalog)


def test_single_span_device_at_source_sentence_end_remains_supported():
    fields, sources, _, reply = single_span()
    fields = {key: value.replace("A100", "H100") for key, value in fields.items()}
    reply["key_facts"][0]["fact"] = reply["key_facts"][0]["fact"].replace("A100", "H100")
    reply["key_facts"][0]["display_quote"] = reply["key_facts"][0]["display_quote"].replace(
        "A100", "H100"
    )
    sources = {
        key: value.replace("Single A100 40GB,", "Evaluation on H100. 40GB,")
        for key, value in sources.items()
    }
    _, catalog = review_passages(sources)
    native = bind_reader_review(reply, fields, sources, catalog=catalog)
    replay_reader_review(native, fields, sources, current_provenance_check=True)
    assert (
        decide_publication(
            "pr", receipt_from_native(native, fields, sources), fields, sources
        ).status
        == "ready"
    )


@pytest.mark.parametrize("forged_count", ["七台", "七卡"])
def test_chinese_hardware_counts_cannot_bypass_quantity_guards(forged_count):
    fields = {**FIELDS_VALUE, "effects_and_limits": "在两台DGX Spark上完成验证。"}
    sources = {"body": "Two DGX Spark systems complete the validation."}
    native = native_review(fields, sources)
    fields["effects_and_limits"] = fields["effects_and_limits"].replace("两台", forged_count)
    _, catalog = review_passages(sources)
    reply = {
        "fields": {field: {"ok": True, "citations": ["p1"]} for field in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": "系统完成验证。",
                "display_quote": fields["effects_and_limits"],
                "citations": ["p1"],
            }
        ],
    }
    with pytest.raises(ReaderReviewProtocol, match="number_mismatch"):
        bind_reader_review(reply, fields, sources, catalog=catalog)
    native["key_facts"][0]["display_quote"] = fields["effects_and_limits"]
    native["fields_sha256"] = reader_source_hash(fields)
    with pytest.raises(ReaderReviewProtocol, match="number_mismatch"):
        replay_reader_review(native, fields, sources, current_provenance_check=True)
    receipt = receipt_from_native(native, fields, sources).model_copy(update={"diagnostics": ()})
    assert decide_publication("pr", receipt, fields, sources).status == "expert_required"
