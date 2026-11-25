import json

import pytest

from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader_delivery import (
    ReaderReviewProtocol,
    bind_reader_review,
    display_passages,
    headline_action_clauses,
    replay_reader_review,
    review_passages,
)

SOURCES = {
    "body": (
        "The reader uses larger tiles for the lookup on large batches.\n\n"
        "Each engine in a group now holds a table shard. The single-engine path is unchanged.\n\n"
        "The four-engine test confirmed that each engine could read other shards in its group."
    )
}
FIELDS = {
    "title_zh": "扩大查找分块并跨引擎拆分缓存表",
    "problem": "大批次查找需要重复调度小分块，各引擎还会分别保存完整的缓存表。",
    "optimization": "大批次用更大的查找分块。",
    "effects_and_limits": "四引擎测试确认各引擎能读取同组其他分片。",
}


def reply_for(fields, disposition, *, second_refs=()):
    effect = next(
        key
        for key, row in display_passages(fields)[0].items()
        if row["field"] == "effects_and_limits"
    )
    return {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": fields["effects_and_limits"],
                "display_refs": [effect],
                "citations": ["p3"],
            }
        ],
        "headline_action_reviews": {
            "a1": {"disposition": "covered", "method_refs": ["m1"], "citations": ["p1"]},
            "a2": {
                "disposition": disposition,
                "method_refs": list(second_refs),
                "citations": ["p2"],
            },
        },
    }


@pytest.mark.parametrize(
    ("disposition", "rejected"),
    [
        ("missing", "optimization"),
        ("unsupported", "title_zh"),
    ],
)
def test_headline_review_routes_a_missing_action_or_unsupported_scope(disposition, rejected):
    clauses = headline_action_clauses(FIELDS["title_zh"])
    receipt = bind_reader_review(
        reply_for(FIELDS, disposition),
        FIELDS,
        SOURCES,
        catalog=review_passages(SOURCES)[1],
        headline_clauses=clauses,
    )
    assert receipt["status"] == "needs_revision"
    assert {key for key, row in receipt["fields"].items() if not row["ok"]} == {rejected}
    assert "跨引擎拆分缓存表" in receipt["fields"][rejected]["note"]
    assert receipt["headline_action_reviews"]["a2"]["citations"][0]["quote"] in SOURCES["body"]
    replay_reader_review(receipt, FIELDS, SOURCES, headline_actions=True)


@pytest.mark.parametrize("ref", ["p2", "m1"])
def test_headline_review_requires_distinct_method_anchors(ref):
    clauses = headline_action_clauses(FIELDS["title_zh"])
    reply = reply_for(FIELDS, "covered", second_refs=[ref])
    with pytest.raises(ReaderReviewProtocol, match="reader_review_headline_"):
        bind_reader_review(
            reply, FIELDS, SOURCES, catalog=review_passages(SOURCES)[1], headline_clauses=clauses
        )


def test_headline_review_repairs_the_method_without_rewriting_other_fields(monkeypatch):
    generator = ModelGenerator(None)
    generator.reader_headline_actions = True
    second_action = "同组各引擎各持一片，查找时读持有该行的引擎"
    repaired = FIELDS["optimization"] + second_action + "。"
    prompts = []

    def generate(prompt, payload, identity, **options):
        prompts.append(prompt)
        if prompt == "reader_edit":
            assert payload["requested"] == ["optimization"]
            assert payload["approved"]["title_zh"] == FIELDS["title_zh"]
            assert any(
                "now holds a table shard" in quote
                for quote in payload["material"]["optimization"]["excerpts"]
            )
            return json.dumps({"optimization": repaired})
        assert payload["headline_actions"] == {"a1": "扩大查找分块", "a2": "跨引擎拆分缓存表"}
        if payload["fields"]["optimization"] == repaired:
            return json.dumps(reply_for(payload["fields"], "covered", second_refs=["m2", "m3"]))
        return json.dumps(reply_for(payload["fields"], "missing"))

    monkeypatch.setattr(generator, "_generate", generate)
    fields, receipt = generator.audit_reader_entry("card", FIELDS, SOURCES)
    assert prompts == ["reader_delivery_review", "reader_edit", "reader_delivery_review"]
    assert fields == {**FIELDS, "optimization": repaired}
    assert receipt["status"] == "verified"
    replay_reader_review(receipt, fields, SOURCES, headline_actions=True)
    del receipt["headline_action_reviews"]
    with pytest.raises(ValueError, match="missing a headline action"):
        replay_reader_review(receipt, fields, SOURCES, headline_actions=True)


def test_simple_purpose_title_needs_no_headline_action_receipt():
    assert not headline_action_clauses("合并解码查询投影权重以省去逐层吸收矩阵乘")
