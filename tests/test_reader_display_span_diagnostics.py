"""Rejected display spans expose only catalog positions, without weakening the gate."""

import copy
import json

import httpx
import pytest

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader import reader_source_hash
from sage_vllm_daily.daily_report.reader_delivery import (
    ReaderReviewProtocol,
    bind_reader_review,
    display_passages,
    replay_reader_review,
    review_passages,
)


def example():
    fields = {
        "title_zh": "恢复流水线并行启动",
        "problem": "部分模型在启动阶段失败。",
        "optimization": "统一传递各级提取的中间状态。",
        "effects_and_limits": "流水线并行度为二时，接受长度与单级运行基本一致。仅在本地两张卡验证。",
    }
    sources = {"body": "Two local GPUs. PP2 starts and has matching acceptance length."}
    _, catalog = review_passages(sources)
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": "PP2 接受长度与 PP1 基本一致。",
                "display_refs": ["d4"],
                "citations": ["p1"],
            },
            {
                "kind": "boundary",
                "present": True,
                "fact": "只做了本地两卡验证。",
                "display_refs": ["d5"],
                "citations": ["p1"],
            },
        ],
    }
    return fields, sources, catalog, reply


@pytest.mark.parametrize(
    "refs,kind", [(["d3", "d4"], "cross_field"), (["d5", "d4"], "reversed_order")]
)
def test_original_disjoint_rejection_keeps_code_and_trusted_positions(refs, kind):
    fields, sources, catalog, reply = example()
    reply["key_facts"][1]["display_refs"] = refs
    _, expected = display_passages(fields)
    with pytest.raises(
        ReaderReviewProtocol, match="^reader_review_disjoint_display_spans$"
    ) as raised:
        bind_reader_review(reply, fields, sources, catalog=catalog)
    details = raised.value.display_span_diagnostics
    assert details["key_fact_index"] == 1 and details["kind"] == "boundary"
    assert details["mismatch_types"] == [kind]
    assert details["selected"] == [{"ref": ref, **expected[ref]} for ref in refs]
    assert details["total_display_spans"] == len(expected)
    assert "fact" not in details and "quote" not in json.dumps(details)
    assert "接受长度" not in json.dumps(details, ensure_ascii=False)


def test_skipped_sentence_ids_are_bounded_and_full_count_is_explicit():
    fields, sources, catalog, reply = example()
    fields["effects_and_limits"] = "。".join(["PRIVATE_DISPLAY_SENTENCE"] * 20) + "。"
    _, display = display_passages(fields)
    effect_ids = [ref for ref, row in display.items() if row["field"] == "effects_and_limits"]
    reply["key_facts"][0]["display_refs"] = [effect_ids[0], effect_ids[-1]]
    with pytest.raises(ReaderReviewProtocol, match="disjoint_display_spans") as raised:
        bind_reader_review(reply, fields, sources, catalog=catalog)
    details = raised.value.display_span_diagnostics
    [gap] = details["mismatches"]
    assert details["mismatch_types"] == ["skipped_text"]
    assert gap["skipped_refs"] == effect_ids[1:9]
    assert gap["skipped_ref_count"] == 18 and gap["skipped_refs_truncated"] is True
    assert gap["gap_start"] == display[effect_ids[0]]["end"]
    assert gap["gap_end"] == display[effect_ids[-1]]["start"]
    assert "PRIVATE_DISPLAY_SENTENCE" not in json.dumps(details)


def test_single_and_adjacent_display_spans_keep_existing_acceptance():
    fields, sources, catalog, reply = example()
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["status"] == "verified"
    assert "display_span_diagnostics" not in receipt
    replay_reader_review(receipt, fields, sources)
    for separator in ("", "  ", "\n\t"):
        fields["effects_and_limits"] = "结果通过。" + separator + "仅本地验证。"
        reply["key_facts"][0]["display_refs"] = ["d4", "d5"]
        # Semantics still use the original review; this tests only that genuine
        # adjacent draft positions do not become a protocol rejection.
        checked = bind_reader_review(reply, fields, sources, catalog=catalog)
        assert "display_span_diagnostics" not in checked


@pytest.mark.parametrize("refs", [["d4", "d4"], ["d999999"], ["PRIVATE" * 1000]])
def test_unknown_or_duplicate_model_ids_do_not_enter_catalog_metadata(refs):
    fields, sources, catalog, reply = example()
    reply["key_facts"][0]["display_refs"] = refs
    with pytest.raises(
        ReaderReviewProtocol, match="^reader_review_unknown_display_span$"
    ) as raised:
        bind_reader_review(reply, fields, sources, catalog=catalog)
    assert not hasattr(raised.value, "display_span_diagnostics")
    assert "PRIVATE" not in str(raised.value)


def test_invalid_model_id_types_remain_schema_errors():
    fields, sources, catalog, reply = example()
    reply["key_facts"][0]["display_refs"] = [{"private": "not a reference"}]
    with pytest.raises(ValueError) as raised:
        bind_reader_review(reply, fields, sources, catalog=catalog)
    assert not hasattr(raised.value, "display_span_diagnostics")


def test_real_generator_retains_distinct_initial_retry_metadata_in_receipt_and_trace(tmp_path):
    fields, sources, _, original_reply = example()
    original_fields = copy.deepcopy(fields)
    calls = []
    replies = []
    for refs in (["d3", "d4"], ["d5", "d4"]):
        reply = copy.deepcopy(original_reply)
        reply["key_facts"][0]["display_refs"] = refs
        replies.append(reply)

    def network(request):
        calls.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(replies[len(calls) - 1])},
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    with LLMClient(
        ModelConfig("https://model.invalid/v1", "fake"),
        api_key="private-test-credential",
        transport=httpx.MockTransport(network),
    ) as client:
        generator = ModelGenerator(client)
        final, receipt = generator.audit_reader_entry("paper", fields, sources)
        assert final == fields == original_fields
        assert receipt["status"] == receipt["initial"]["status"] == "unverified"
        assert (
            receipt["reason"]
            == receipt["initial"]["reason"]
            == "reader_review_disjoint_display_spans"
        )
        assert (
            receipt["fields_sha256"]
            == receipt["initial"]["fields_sha256"]
            == reader_source_hash(fields)
        )
        assert receipt["display_span_diagnostics"]["mismatch_types"] == ["reversed_order"]
        assert receipt["initial"]["display_span_diagnostics"]["mismatch_types"] == ["cross_field"]
        records = [r for r in client.trace.records if r["kind"] == "reader_display_span_binding"]
        assert [r["stage"] for r in records] == ["initial", "protocol-retry"]
        assert (
            records[0]["display_span_diagnostics"] == receipt["initial"]["display_span_diagnostics"]
        )
        assert records[1]["display_span_diagnostics"] == receipt["display_span_diagnostics"]
        assert all(r["fields_sha256"] == reader_source_hash(fields) for r in records)
        # The ordinary trace writer persists metadata only, never the failed reply.
        path = tmp_path / "trace.jsonl"
        client.trace.write_jsonl(path)
        saved = path.read_text(encoding="utf8")
        assert "private-test-credential" not in saved
        assert "接受长度" not in saved and "only 9" not in saved
        assert "display_span_diagnostics" in saved
        assert sum(r.get("tokens", 0) for r in client.trace.records) == 30
    assert len(calls) == 2
    assert all(call["max_tokens"] == 1536 and "tools" not in call for call in calls)


def test_successful_real_review_keeps_receipt_and_trace_free_of_new_metadata():
    fields, sources, _, reply = example()
    with LLMClient(
        ModelConfig("https://model.invalid/v1", "fake"),
        api_key="private-test-credential",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": json.dumps(reply)}}
                    ],
                    "usage": {"total_tokens": 15},
                },
            )
        ),
    ) as client:
        final, receipt = ModelGenerator(client).audit_reader_entry("paper", fields, sources)
        assert final == fields and receipt["status"] == "verified"
        assert "display_span_diagnostics" not in receipt
        assert len(client.trace.records) == 1
