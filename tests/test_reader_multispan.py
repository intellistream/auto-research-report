"""Independent same-archive spans; no offset guessing or false source claims."""

import copy

import pytest

from sage_vllm_daily.daily_report.publication import (
    DiagnosticCategory,
    decide_publication,
    receipt_from_native,
)
from sage_vllm_daily.daily_report.reader import reader_source_hash
from sage_vllm_daily.daily_report.reader_delivery import (
    ReaderReviewProtocol,
    bind_reader_review,
    display_passages,
    reanchor_evidence,
    replay_reader_review,
    review_passages,
)


def pr67353():
    # Actual final prose and d5/d7 positions from the C0 local capture. The
    # archive below reconstructs the described facts; it is not the full live
    # archive, which is deliberately reserved for C3's frozen replay.
    fields = {
        "title_zh": "按处理后尺寸计算编码器画像项数以消除显存溢出",
        "problem": "启动画像按声明单项长度整除编码器预算来复制处理后占位项。当处理后占位项小于声明长度（如图像尺寸提示）时，画像项数偏少，而调度器仍用真实项填满整个编码器预算，开启可扩展 KV 缓存后超出画像的编码器工作可能显存溢出。",
        "optimization": "改为把处理后占位项的嵌入交给批量上限计算，按处理后尺寸在编码器预算、最大序列数和单提示上限内确定画像项数；无嵌入的占位项沿用原计数，调用方显式传入批量上限时不受影响。调度器未改动，超出提示的真实输入仍可能超出预留内存。",
        "effects_and_limits": "作者报告在单张 A100 40GB、开启可扩展 KV 缓存时，带图像尺寸提示的 Qwen2.5-VL-3B 画像项由 1 增至 25（16,150 个令牌），32 张并发图像在主版本两个引擎均显存溢出，本方案两个引擎均完成（约 1.75 秒）。该配置 KV 缓存由 845,824 降至 794,624 个令牌，8 张图像耗时基本不变；真实输入大于提示时仍可能超出预留内存。",
    }
    sources = {
        "pr67353:body": (
            "Use the processed dummy embeddings to determine profiling item counts. "
            "The scheduler is unchanged; real inputs larger than the hints can still exceed reserved memory.\n\n"
            "Single A100 40GB, expandable KV cache, Qwen2.5-VL-3B: profiling items 1 to 25 (16,150 tokens). "
            "32 concurrent images OOM on main in both engines; both engines complete with the PR in about 1.75 s.\n\n"
            "KV cache 845,824 to 794,624 tokens; 8 images have similar timings. "
            "Real inputs larger than the hints can still exceed reserved memory."
        )
    }
    _, catalog = review_passages(sources)
    reply = {
        "fields": {key: {"ok": True, "citations": list(catalog)} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": "在单张 A100 上，32 张图像由显存溢出变为完成。",
                "citations": ["p2"],
                "display_refs": ["d6"],
            },
            {
                "kind": "boundary",
                "present": True,
                "fact": "调度器未改动，真实输入超出提示时仍可能超过预留内存。",
                "citations": ["p1", "p3"],
                "display_refs": ["d5", "d7"],
                "display_bindings": [
                    {"display_ref": "d5", "citations": ["p1"]},
                    {"display_ref": "d7", "citations": ["p3"]},
                ],
            },
        ],
    }
    return fields, sources, catalog, reply


def test_pr67353_real_display_d5_d7_reconstructed_archive_passes_native_and_c1():
    fields, sources, catalog, reply = pr67353()
    _, display = display_passages(fields)
    assert display["d5"] == {"field": "optimization", "start": 83, "end": 109}
    assert display["d7"] == {"field": "effects_and_limits", "start": 122, "end": 187}
    native = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert native["status"] == "verified"
    assert native["key_facts"][1]["display_field"] is None
    assert native["key_facts"][1]["display_quote"] is None
    replay_reader_review(native, fields, sources, current_provenance_check=True)
    receipt = receipt_from_native(native, fields, sources)
    boundary = receipt.claim_checks[-1]
    assert isinstance(boundary.display, tuple) and len(boundary.display) == 2
    assert {a.field for a in boundary.display} == {"optimization", "effects_and_limits"}
    assert all(a.matches(fields) for a in boundary.display)
    assert all(a.matches(sources) for a in boundary.evidence)
    assert (
        decide_publication("github:pull:vllm-project/vllm:67353", receipt, fields, sources).status
        == "ready"
    )


@pytest.mark.parametrize("explicit_bindings", [True, False])
def test_same_field_noncontiguous_spans_are_independent(explicit_bindings):
    fields, sources, catalog, reply = pr67353()
    fields["effects_and_limits"] = (
        "实测32张图像完成。其他结果另行核对。真实输入超过提示仍可能显存溢出。"
    )
    reply["key_facts"][0]["display_refs"] = ["d6"]
    reply["key_facts"][1].update(display_refs=["d6", "d8"], display_bindings=[])
    if explicit_bindings:
        reply["key_facts"][1]["display_bindings"] = [
            {"display_ref": "d6", "citations": ["p2"]},
            {"display_ref": "d8", "citations": ["p3"]},
        ]
    else:
        reply["key_facts"][1]["citations"] = list(catalog)
    native = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert len(native["key_facts"][1]["display_anchors"]) == 2
    assert native["status"] == "verified"
    replay_reader_review(native, fields, sources, current_provenance_check=True)


@pytest.mark.parametrize(
    "fault",
    [
        "display_oob",
        "display_text",
        "display_empty",
        "duplicate",
        "reversed",
        "source_offset",
        "source_quote",
        "mixed_archive",
        "numeric",
        "hardware",
    ],
)
def test_forged_native_multi_span_receipts_are_rejected_and_never_ready(fault):
    fields, sources, catalog, reply = pr67353()
    native = bind_reader_review(reply, fields, sources, catalog=catalog)
    spans = native["key_facts"][1]["display_anchors"]
    if fault == "display_oob":
        spans[1]["end"] += 500
    elif fault == "display_text":
        spans[1]["quote"] = "伪造展示文字。"
    elif fault == "display_empty":
        spans[1]["quote"] = ""
    elif fault == "duplicate":
        spans.append(copy.deepcopy(spans[0]))
    elif fault == "reversed":
        spans.reverse()
    elif fault == "source_offset":
        spans[1]["citations"][0]["start"] += 1
    elif fault == "source_quote":
        spans[1]["citations"][0]["quote"] = "伪造原文。"
    elif fault == "mixed_archive":
        sources["foreign:body"] = sources["pr67353:body"]
        spans[1]["citations"][0]["source_id"] = "foreign:body"
    elif fault in {"numeric", "hardware"}:
        old = fields["effects_and_limits"]
        fields["effects_and_limits"] += (
            "实测耗时0.75秒。" if fault == "numeric" else "实测在B300上完成。"
        )
        spans[1].update(
            quote=fields["effects_and_limits"][122:], end=len(fields["effects_and_limits"])
        )
        assert old in fields["effects_and_limits"]
    # Re-signing the outer hash cannot bypass the per-span guards.
    native["fields_sha256"] = reader_source_hash(fields)
    native["source_sha256"] = reader_source_hash(sources)
    with pytest.raises((ValueError, KeyError)):
        replay_reader_review(native, fields, sources, current_provenance_check=True)
    try:
        receipt = receipt_from_native(native, fields, sources)
    except ValueError:
        return
    assert decide_publication("pr", receipt, fields, sources).status != "ready"


@pytest.mark.parametrize(
    "fault",
    [
        "swap_source",
        "forged_source",
        "invalid_source_offset",
        "wrong_number",
        "wrong_hardware",
        "duplicate_refs",
        "out_of_range",
    ],
)
def test_binding_rejects_invalid_model_selection(fault):
    fields, sources, catalog, reply = pr67353()
    if fault == "swap_source":
        sources["foreign"] = sources["pr67353:body"]
        catalog["p3"]["source_id"] = "foreign"
    elif fault == "forged_source":
        catalog["p3"]["quote"] = "Invented evidence"
    elif fault == "invalid_source_offset":
        catalog["p3"]["end"] += 1
    elif fault == "wrong_number":
        fields["effects_and_limits"] = fields["effects_and_limits"].replace("1.75", "0.75")
        reply["key_facts"][1].update(display_refs=["d5", "d6"], display_bindings=[])
        reply["key_facts"][1]["citations"] = ["p1", "p2"]
    elif fault == "wrong_hardware":
        fields["optimization"] = fields["optimization"].replace(
            "调度器未改动", "B300上的调度器未改动"
        )
    elif fault == "duplicate_refs":
        reply["key_facts"][1].update(display_refs=["d5", "d5"], display_bindings=[])
    elif fault == "out_of_range":
        reply["key_facts"][1].update(display_refs=["d5", "d999"], display_bindings=[])
    with pytest.raises(ReaderReviewProtocol):
        bind_reader_review(reply, fields, sources, catalog=catalog)


def test_deterministic_reanchor_unique_substring_fills_exact_offsets_in_native_review():
    fields, sources, catalog, reply = pr67353()
    expected = copy.deepcopy(catalog["p3"])
    catalog["p3"].pop("start")
    catalog["p3"].pop("end")
    native = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert native["key_facts"][1]["display_anchors"][1]["citations"] == [expected]
    assert "start" not in catalog["p3"]  # No mutation of the caller's archive.


@pytest.mark.parametrize(
    "text,quote,code",
    [
        ("other", "absent", "evidence_gap"),
        ("same same", "same", "binding"),
        ("aaa", "aa", "binding"),
        ("text", "", "evidence_gap"),
    ],
)
def test_reanchor_zero_multiple_overlapping_and_empty_matches_fail(text, quote, code):
    with pytest.raises(ReaderReviewProtocol, match="^" + code + "$"):
        reanchor_evidence({"source_id": "body", "quote": quote}, {"body": text})


@pytest.mark.parametrize(
    "change", [{"start": 99, "end": 100}, {"start": 0}, {"end": 4}, {"start": True, "end": 4}]
)
def test_reanchor_never_replaces_invalid_or_partial_explicit_offsets(change):
    with pytest.raises(ReaderReviewProtocol, match="binding"):
        reanchor_evidence({"source_id": "body", "quote": "text", **change}, {"body": "text"})


def test_direct_c1_multispan_cannot_mix_archives_or_duplicate_anchors():
    fields, sources, catalog, reply = pr67353()
    receipt = receipt_from_native(
        bind_reader_review(reply, fields, sources, catalog=catalog), fields, sources
    )
    fact = receipt.claim_checks[-1]
    duplicate = fact.model_copy(update={"display": (*fact.display, fact.display[0])})
    rejected = receipt.model_copy(update={"claim_checks": (*receipt.claim_checks[:-1], duplicate)})
    decision = decide_publication("pr", rejected, fields, sources)
    assert decision.status == "blocked" and DiagnosticCategory.BINDING in decision.categories


def test_direct_c1_rejects_reversed_display_anchors():
    fields, sources, catalog, reply = pr67353()
    receipt = receipt_from_native(
        bind_reader_review(reply, fields, sources, catalog=catalog), fields, sources
    )
    fact = receipt.claim_checks[-1]
    reversed_fact = fact.model_copy(update={"display": tuple(reversed(fact.display))})
    receipt = receipt.model_copy(
        update={"claim_checks": (*receipt.claim_checks[:-1], reversed_fact)}
    )
    decision = decide_publication("pr", receipt, fields, sources)
    assert decision.status == "blocked"
    assert DiagnosticCategory.BINDING in decision.categories


@pytest.mark.parametrize("fault", [None, "missing", "ambiguous"])
def test_native_adapter_reanchors_missing_source_offsets_without_guessing(fault):
    fields, sources, catalog, reply = pr67353()
    native = bind_reader_review(reply, fields, sources, catalog=catalog)
    before = copy.deepcopy(native)
    quote = native["fields"]["problem"]["citations"][0]["quote"]
    for row in native["fields"].values():
        for ref in row["citations"]:
            ref.pop("start", None)
            ref.pop("end", None)
    if fault == "missing":
        native["fields"]["problem"]["citations"][0]["quote"] = "Never archived"
    elif fault == "ambiguous":
        sources["pr67353:body"] += "\n\n" + quote
        native["source_sha256"] = reader_source_hash(sources)
    original = copy.deepcopy(native)
    receipt = receipt_from_native(native, fields, sources)
    assert native == original
    decision = decide_publication("pr", receipt, fields, sources)
    if fault is None:
        assert decision.status == "ready"
        assert (
            receipt.claim_checks[1].evidence[0].start
            == before["fields"]["problem"]["citations"][0]["start"]
        )
    else:
        assert decision.status != "ready"
        assert (
            DiagnosticCategory.EVIDENCE_GAP if fault == "missing" else DiagnosticCategory.BINDING
        ) in {d.category for d in receipt.diagnostics}
