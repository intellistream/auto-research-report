import pytest

from sage_vllm_daily.topics.operation_evidence import direction_conflicts


def conflicts(source, candidate):
    return direction_conflicts({"optimization": candidate}, {"summary": source})


def test_query_direction_reversal_preserves_the_actual_conflicting_evidence():
    source = "Quantize the full MLA query with a shared per-token/head descale."
    result = conflicts(source, "对全MLA查询做共享per-token/head去量化并散射FP8 staging行。")
    assert len(result) == 1
    assert result[0]["field"] == "optimization"
    assert result[0]["object"] == "query"
    assert result[0]["sourceOperation"] == "quantize"
    assert result[0]["candidateOperation"] == "dequantize"
    assert result[0]["sourceQuote"] in source


@pytest.mark.parametrize(
    ("source", "candidate"),
    [
        ("Quantize the full MLA query with a shared descale.", "对全MLA查询做量化。"),
        ("Dequantize the query.", "对查询做去量化。"),
        ("Quantize the query. Dequantize the query for attention.", "对查询做去量化。"),
        ("Use shared query descales.", "对查询做去量化。"),
        ("Quantize the weights.", "对查询做去量化。"),
        ("Do not quantize the query.", "对查询做去量化。"),
        ("Quantize the query.", "查询无需去量化。"),
        ("Quantize the query.", "查询未进行去量化。"),
        ("不需要对查询进行量化。", "对查询做去量化。"),
        ("Quantize the query.", "无需对查询进行去量化。"),
        ("Quantize the query.", "The query should not be dequantized."),
        ("Non-quantized query storage.", "对查询做去量化。"),
    ],
)
def test_ambiguous_unmentioned_distinct_or_negated_operations_do_not_claim_a_conflict(
    source, candidate
):
    assert conflicts(source, candidate) == []


@pytest.mark.parametrize(
    ("source", "candidate", "tensor"),
    [
        ("Dequantize the weights into floating storage.", "将权重量化到低精度。", "weights"),
        ("Quantise the query.", "Dequantize the query.", "query"),
        ("Quantize the KV cache.", "对KV缓存做反量化。", "kv_cache"),
        ("Query dequantization uses the supplied scale.", "查询进行量化。", "query"),
        ("Not only quantize the query but scatter the rows.", "查询进行去量化。", "query"),
    ],
)
def test_bidirectional_and_bilingual_checks_bind_the_same_tensor(source, candidate, tensor):
    result = conflicts(source, candidate)
    assert len(result) == 1
    assert result[0]["object"] == tensor


def test_other_tensor_operation_does_not_hide_a_clear_query_contradiction():
    source = "Quantize the query. Dequantize the weights."
    assert conflicts(source, "对查询进行去量化。")[0]["object"] == "query"


def test_only_conflicting_fields_are_selected_for_revision():
    result = direction_conflicts(
        {
            "problem": "查询需要量化。",
            "optimization": "查询采用去量化。",
            "effects_and_limits": "具体测试仍待运行。",
        },
        {"summary": "Quantize the query."},
    )
    assert [row["field"] for row in result] == ["optimization"]
