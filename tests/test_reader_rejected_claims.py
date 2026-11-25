import json

import pytest

from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader_delivery import (
    ReaderReviewProtocol,
    bind_reader_review,
    display_passages,
    rejected_reader_claims,
    replay_reader_review,
    review_passages,
)

SOURCES = {
    "body": (
        "The changed backend uses a per-group table. The supported single-card mode is unchanged.\n\n"
        "| Configuration | Accuracy |\n| --- | --- |\n| two engines | 0.97 |\n| four engines | 0.98 |\n\n"
        "On the four-engine run, local table allocation was confirmed."
    )
}
FIELDS = {
    "title_zh": "按引擎组分配缓存表",
    "problem": "每个引擎独占一份完整缓存表，会挤占显存。",
    "optimization": "同组引擎分别持有自己的表分片，按请求读取对应分片。",
    "effects_and_limits": "缓存表按组分配，准确率不变。",
}


def verdict(fields, note=""):
    effect = next(
        ref
        for ref, row in display_passages(fields)[0].items()
        if row["field"] == "effects_and_limits"
    )
    return {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields}
        | {
            "effects_and_limits": {"ok": not note, "note": note, "citations": ["p2"]},
        },
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": "缓存表按组分配。",
                "display_refs": [effect],
                "citations": ["p1"],
            }
        ],
    }


@pytest.fixture
def rejected():
    catalog = review_passages(SOURCES)[1]
    reply = verdict(FIELDS, "“准确率不变”缺少同配置基线，不能把两个引擎数的实测当作前后对照。")
    previous = bind_reader_review(reply, FIELDS, SOURCES, catalog=catalog)
    return {"receipt": previous, "final": FIELDS}


@pytest.mark.parametrize("disposition", ["removed", "corrected"])
def test_repeated_assertion_is_not_cleared_by_a_new_approval(rejected, disposition):
    new = {**FIELDS, "effects_and_limits": "实测每组分配一份缓存表，准确率 不变。"}
    reply = verdict(new)
    reply["prior_claim_reviews"] = {
        "r1": {"disposition": disposition, "display_ref": "d4", "citations": ["p2"]}
    }
    previous = rejected_reader_claims(rejected, SOURCES)
    result = bind_reader_review(
        reply, new, SOURCES, catalog=review_passages(SOURCES)[1], prior_claims=previous
    )
    assert result["status"] == "needs_revision"
    assert result["prior_claim_reviews"]["r1"]["disposition"] == "retained"
    assert result["rejected_claims"] == list(previous)


def test_reviewer_binds_a_paraphrase_or_a_supported_replacement(rejected):
    previous = rejected_reader_claims(rejected, SOURCES)
    assert previous[0]["quote"] == "准确率不变"
    assert not rejected_reader_claims(rejected, {"body": SOURCES["body"] + "New record."})
    catalog = review_passages(SOURCES)[1]
    for effect, state, status in (
        ("改动前后模型答对的比例一致。", "retained", "needs_revision"),
        ("四引擎的实际运行确认了缓存表在组内分配。", "corrected", "verified"),
        ("每个引擎只保留自己的分片，显存占用随组内引擎数分摊。", "removed", "verified"),
    ):
        new = {**FIELDS, "effects_and_limits": effect}
        reply = verdict(new)
        reply["prior_claim_reviews"] = {
            "r1": {"disposition": state, "display_ref": "d4", "citations": ["p3"]}
        }
        result = bind_reader_review(reply, new, SOURCES, catalog=catalog, prior_claims=previous)
        assert result["status"] == status
        replay_reader_review(result, new, SOURCES)
        if status == "verified":
            assert rejected_reader_claims({"receipt": result, "final": new}, SOURCES) == previous


def test_unanswered_prior_claim_cannot_be_bypassed_by_field_approval(rejected):
    with pytest.raises(ReaderReviewProtocol, match="prior_claims_missing"):
        bind_reader_review(
            verdict(FIELDS),
            FIELDS,
            SOURCES,
            catalog=review_passages(SOURCES)[1],
            prior_claims=rejected_reader_claims(rejected, SOURCES),
        )


def test_native_resume_rechecks_the_prior_claim_in_the_same_review(monkeypatch, rejected):
    generator = ModelGenerator(None)
    new = {**FIELDS, "effects_and_limits": "四引擎的运行确认缓存表按组分配。"}
    prompts = []

    def generate(prompt, payload, identity, **options):
        prompts.append(prompt)
        assert payload["prior_claims"]["r1"]["source_refs"] == ["p2"]
        assert payload["prior_claims"]["r1"]["quote"] == "准确率不变"
        reply = verdict(new)
        reply["prior_claim_reviews"] = {"r1": {"disposition": "removed"}}
        return json.dumps(reply, ensure_ascii=False)

    monkeypatch.setattr(generator, "_generate", generate)
    fields, receipt = generator.resume_reader_review("case", new, SOURCES, rejected)
    assert prompts == ["reader_delivery_review"]
    assert fields == new and receipt["status"] == "verified"


def test_localized_second_repair_keeps_effect_after_the_method_is_returned(monkeypatch, rejected):
    generator = ModelGenerator(None)
    fixed_effect = "四引擎的运行确认缓存表按组分配。"
    fixed_method = "同组引擎各自持有表的分片，单卡运行仍走原路径。"
    stages = []

    def generate(prompt, payload, identity, **options):
        stage = identity.rsplit(":", 1)[-1]
        stages.append(stage)
        if stage == "repair":
            assert payload["requested"] == ["effects_and_limits"]
            return json.dumps({"effects_and_limits": fixed_effect})
        if stage == "repair-scope":
            assert payload["requested"] == ["optimization"]
            assert payload["approved"]["effects_and_limits"] == fixed_effect
            assert "不要把核对意见里的源码变量" in options["correction"]
            return json.dumps({"optimization": fixed_method})
        current = payload["fields"]
        reply = verdict(current)
        if stage == "initial":
            reply["prior_claim_reviews"] = {"r1": {"disposition": "retained", "display_ref": "d4"}}
        else:
            assert current["effects_and_limits"] == fixed_effect
            reply["prior_claim_reviews"] = {"r1": {"disposition": "removed"}}
        if stage == "recheck":
            reply["fields"]["optimization"] = {
                "ok": False,
                "note": "保留单卡条件。",
                "citations": ["p1"],
            }
        if stage == "scope-recheck":
            assert current["optimization"] == fixed_method
        return json.dumps(reply, ensure_ascii=False)

    monkeypatch.setattr(generator, "_generate", generate)
    fields, receipt = generator.resume_reader_review("case", FIELDS, SOURCES, rejected)
    assert receipt["status"] == "verified"
    assert fields["optimization"] == fixed_method and fields["effects_and_limits"] == fixed_effect
    assert stages == ["initial", "repair", "recheck", "repair-scope", "scope-recheck"]
