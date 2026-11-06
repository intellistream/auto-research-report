"""Protected slots preserve per-value identities, context, and source bindings."""

from copy import deepcopy
from decimal import Decimal

import pytest
from pydantic import ValidationError

from sage_vllm_daily.editorial.protected_results import (
    ResultValue,
    UnitPacket,
    assemble_results,
    verify_assembly,
)


def value(number, origin="observed", unit="ms", operands=None):
    return dict(value=number, unit=unit, origin=origin, operands=operands or [])


def packet_data():
    return {
        "sources": {"source": "latency 20.0 + 14.6 = 34.6; candidate 21.9"},
        "contexts": [
            {"context_id": "normal", "conditions": ["同一批次"], "version_boundary": "合并前后版本"}
        ],
        "units": [
            {
                "kind": "comparison",
                "unit_id": "latency",
                "context_id": "normal",
                "subject": "融合算子",
                "metric": "耗时",
                "baseline": {
                    "label": "旧方案",
                    "value": value("34.6", "calculated", operands=[value("20.0"), value("14.6")]),
                },
                "candidate": {"label": "新方案", "value": value("21.9")},
                "source_refs": [{"source_id": "source", "quote": "candidate 21.9"}],
                "caveats": ["不代表端到端收益"],
            }
        ],
    }


def test_value_identity_and_input_preservation():
    packet = UnitPacket.model_validate(packet_data())
    before = deepcopy(packet.model_dump())
    rendered = assemble_results("背景介绍", packet)
    assert "34.6 ms（由20.0 ms+14.6 ms相加）" in rendered.text
    assert "新方案的21.9 ms；不代表端到端收益" in rendered.text
    assert "21.9 ms（由" not in rendered.text
    assert "source" not in rendered.text
    assert packet.model_dump() == before
    assert rendered == assemble_results("背景介绍", packet)
    assert verify_assembly(rendered, packet)
    span = rendered.spans[0]
    assert rendered.text[span.start : span.end].startswith("融合算子")
    assert span.source_refs[0].source_id == "source"


@pytest.mark.parametrize(
    "change",
    [
        {"value": "NaN"},
        {"value": "Infinity"},
        {"value": "35"},
        {"operands": []},
        {"operands": [value("20"), value("14.6", unit="s")]},
    ],
)
def test_invalid_sum_or_nonfinite_rejected(change):
    data = value("34.6", "calculated", operands=[value("20"), value("14.6")])
    data.update(change)
    with pytest.raises(ValidationError):
        ResultValue.model_validate(data)


def test_observed_values_cannot_carry_calculation():
    with pytest.raises(ValidationError):
        ResultValue.model_validate(value("3", operands=[value("1"), value("2")]))


def test_amplified_and_estimated_results_have_separate_contexts():
    data = packet_data()
    data["contexts"] = [
        {"context_id": "amplified", "conditions": ["放大测试规模"]},
        {"context_id": "normal", "conditions": ["实际模型规模"]},
    ]
    source_refs = data["units"][0]["source_refs"]
    data["units"] = [
        dict(
            kind="observation",
            unit_id="large",
            context_id="amplified",
            subject="算子",
            metric="加速比",
            value=value("20.3", unit="倍"),
            source_refs=source_refs,
        ),
        dict(
            kind="observation",
            unit_id="small",
            context_id="normal",
            subject="算子",
            metric="加速比",
            value=value("2", "author_estimate", unit="倍"),
            source_refs=source_refs,
            caveats=["尚待实测"],
        ),
    ]
    text = assemble_results("", UnitPacket.model_validate(data)).text
    assert "测试条件：放大测试规模。算子的加速比为20.3 倍。" in text
    assert "测试条件：实际模型规模。算子的加速比为2 倍（作者估算）；尚待实测。" in text
    assert text.count("作者估算") == 1


def test_statement_subjects_cannot_exchange_attributes():
    data = packet_data()
    refs = data["units"][0]["source_refs"]
    data["units"] = [
        dict(
            kind="statement",
            unit_id=str(i),
            context_id="normal",
            subject=subject,
            metric="正确性",
            predicate=predicate,
            source_refs=refs,
        )
        for i, (subject, predicate) in enumerate(
            [
                ("残差", "与参考实现完全一致"),
                ("scale", "与参考实现完全一致"),
                ("FP8 输出", "存在量化差异"),
            ]
        )
    ]
    packet = UnitPacket.model_validate(data)
    assembly = assemble_results("", packet)
    assert "残差的正确性：与参考实现完全一致" in assembly.text
    assert "FP8 输出的正确性：存在量化差异" in assembly.text
    assert assembly.text.count("同一批次") == 1
    changed = assembly.model_copy(deep=True)
    changed.text = changed.text.replace("FP8 输出", "残差")
    assert not verify_assembly(changed, packet)
    changed = assembly.model_copy(deep=True)
    changed.spans.reverse()
    assert not verify_assembly(changed, packet)
    mutated = packet.model_copy(deep=True)
    mutated.units.reverse()
    assert not verify_assembly(assembly, mutated)


@pytest.mark.parametrize(
    "alteration", ["unknown", "nonverbatim", "empty", "no_sources", "context", "duplicate"]
)
def test_source_and_context_integrity(alteration):
    data = packet_data()
    unit = data["units"][0]
    if alteration == "unknown":
        unit["source_refs"][0]["source_id"] = "absent"
    elif alteration == "nonverbatim":
        unit["source_refs"][0]["quote"] = "fabrication"
    elif alteration == "empty":
        unit["source_refs"] = []
    elif alteration == "no_sources":
        data["sources"] = {}
    elif alteration == "context":
        unit["context_id"] = "absent"
    else:
        data["units"].append(deepcopy(unit))
    with pytest.raises(ValidationError):
        UnitPacket.model_validate(data)


@pytest.mark.parametrize("field", ["text", "packet_digest", "intro_digest"])
def test_ledger_tampering_rejected(field):
    packet = UnitPacket.model_validate(packet_data())
    assembly = assemble_results("intro", packet)
    setattr(assembly, field, getattr(assembly, field) + "tamper")
    assert not verify_assembly(assembly, packet)


def test_revalidates_nested_mutations_and_keeps_writer_out_of_result_slot():
    packet = UnitPacket.model_validate(packet_data())
    assembly = assemble_results("模型可写的介绍", packet)
    assert assembly.text.startswith("模型可写的介绍\n\n")
    changed = packet.model_copy(deep=True)
    changed.units[0].candidate.value.value = Decimal("Infinity")
    assert not verify_assembly(assembly, changed)
    with pytest.raises(ValidationError):
        assemble_results("intro", changed)


def test_version_boundary_is_separate_from_conditions_and_unit_span():
    data = packet_data()
    data["contexts"][0]["conditions"] = ["同一批次。", "关闭缓存；"]
    data["contexts"][0]["version_boundary"] = "后续修改不计入这些数字。"
    data["units"][0]["caveats"] = ["不代表端到端收益。"]
    packet = UnitPacket.model_validate(data)
    result = assemble_results("", packet)
    assert result.text.startswith("测试条件：同一批次；关闭缓存。融合算子")
    assert result.text.endswith("不代表端到端收益。后续修改不计入这些数字。")
    assert "。。" not in result.text
    span = result.spans[0]
    assert "后续修改" not in result.text[span.start : span.end]
    assert verify_assembly(result, packet)


def test_empty_statement_context_and_result_metric_are_unadorned():
    data = packet_data()
    data["contexts"] = [{"context_id": "normal"}]
    data["units"] = [
        dict(
            kind="statement",
            unit_id="serialization",
            context_id="normal",
            subject="序列化",
            metric="结果",
            predicate="从两次减少到一次。",
            source_refs=data["units"][0]["source_refs"],
        )
    ]
    result = assemble_results("", UnitPacket.model_validate(data))
    assert result.text == "序列化：从两次减少到一次。"


@pytest.mark.parametrize("number", ["1e1000000000", "1e-1000000000", "9" * 129])
def test_numeric_resource_bound_precedes_arithmetic_and_render(number):
    from sage_vllm_daily.editorial.protected_results import ResultValue, _number

    with pytest.raises(ValidationError, match="numeric_render_bound"):
        ResultValue(value=number, unit="us", origin="observed")
    with pytest.raises(ValueError, match="numeric_render_bound"):
        _number(Decimal(number))
    with pytest.raises(ValidationError, match="numeric_render_bound"):
        ResultValue(
            value="2",
            unit="us",
            origin="calculated",
            operands=[
                {"value": number, "unit": "us", "origin": "observed"},
                {"value": "1", "unit": "us", "origin": "observed"},
            ],
        )
