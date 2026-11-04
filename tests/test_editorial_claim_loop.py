"""Atomic review/repair must preserve source scope and unrelated accepted claims."""

import importlib
import importlib.util

import pytest
from test_editorial_contracts import source_item

from sage_vllm_daily.editorial.sources import catalog_from_items


def api():
    assert importlib.util.find_spec("sage_vllm_daily.agents.editorial_claims"), "claim loop missing"
    return importlib.import_module("sage_vllm_daily.agents.editorial_claims")


def material():
    author = source_item("The worker reads rows from host memory.")
    review = source_item(
        "For workers>2, cache_enabled=true, and shared_pool=false, this validation passes.",
        item_id="review",
    )
    review.source_type = "review_comment"
    return catalog_from_items([author, review])


class Calls:
    def __init__(self, *, no_progress=False, missing_review=False):
        self.calls = []
        self.no_progress, self.missing_review = no_progress, missing_review

    def __call__(self, task, blocks, schema, **data):
        self.calls.append((task, data))
        if task in {"opening", "boundaries"}:
            block = blocks[0]
            proposal = dict(
                source_id=block.source_id,
                subject="worker" if task == "opening" else "validation",
                action="reads" if task == "opening" else "passes",
                outcome=None,
                text="工作线程从主机读取行。" if task == "opening" else "验证总能通过。",
            )
            return {
                field: [proposal] if field in {"method", "delivery"} else None
                for field in data["fields"]
            }
        if task == "claim_review":
            return {
                "reviews": [
                    dict(
                        claim_id=c["claim_id"],
                        comparisons=[
                            dict(
                                segment_id=segment["segment_id"],
                                source_object=c["subject"],
                                text_object=segment["text"],
                                object_relation="same",
                                scope="expanded" if "总能" in segment["text"] else "retained",
                                result="supported",
                            )
                            for segment in c["segments"]
                        ],
                        verdict="unsupported" if "总能" in c["text"] else "supported",
                        issue_code="scope_expanded" if "总能" in c["text"] else "none",
                        reason="超出前提" if "总能" in c["text"] else "来源支持",
                    )
                    for c in data["claims"]
                ][: 0 if self.missing_review else None]
            }
        if task == "claim_patch":
            return {"text": "验证总能通过。" if self.no_progress else "当前验证会通过。"}
        raise AssertionError(task)


def run(calls, **kwargs):
    cat = material()
    return api().run_claim_loop(
        calls, cat, [cat.blocks[0]], [cat.blocks[1]], requirements=[], max_repairs=1, **kwargs
    )


def test_only_failed_assertion_is_repaired_and_original_scope_survives():
    calls = Calls()
    result = run(calls)
    assert not result.issues
    assert "工作线程从主机读取行" in result.fields["method"].text
    assert "shared_pool=false" in result.fields["delivery"].text
    assert "总能" not in result.fields["delivery"].text
    assert len([x for x in calls.calls if x[0] == "claim_patch"]) == 1
    assert result.reviews[-1]["status"] == "repaired_supported"


def test_noop_repair_is_withheld_without_rewriting_good_claim():
    result = run(Calls(no_progress=True))
    assert "method" in result.fields and "delivery" not in result.fields
    assert result.issues and result.reviews[-1]["status"] == "withheld"


def test_missing_review_ids_cannot_implicitly_approve_claims():
    result = run(Calls(missing_review=True))
    assert not result.fields
    assert any(i.code == "claim_review_failed" for i in result.issues)


class GroundingCalls(Calls):
    def __init__(self, *, change_source=False):
        super().__init__()
        self.change_source = change_source

    def __call__(self, task, blocks, schema, **data):
        if task == "claim_ground":
            self.calls.append((task, data))
            assert len(blocks) == 1
            proposal = dict(data["proposal"], action="reads")
            if self.change_source:
                proposal["source_id"] = "other-source"
            return {"proposal": proposal}
        result = super().__call__(task, blocks, schema, **data)
        if task == "opening":
            result["method"][0]["action"] = "reads all rows"
        return result


def test_initial_grounding_repair_stays_source_local_and_uses_shared_budget():
    calls = GroundingCalls()
    result = run(calls)
    assert "method" in result.fields
    assert "delivery" not in result.fields  # grounding consumed the sole repair
    assert [t for t, _ in calls.calls].count("claim_ground") == 1
    assert not any(t == "claim_patch" for t, _ in calls.calls)
    record = next(r for r in result.reviews if r["status"] == "grounded")
    assert record["proposal"]["action"] == "reads all rows"
    assert record["grounded"]["proposal"]["action"] == "reads"
    assert not any(i.code == "claim_binding_failed" for i in result.issues)


def test_initial_grounding_cannot_switch_sources():
    calls = GroundingCalls(change_source=True)
    result = run(calls)
    assert "method" not in result.fields
    assert any(i.code == "claim_binding_failed" for i in result.issues)
    record = next(r for r in result.reviews if r["status"] == "invalid_binding")
    assert record["proposed_grounding"]["source_id"] == "other-source"


def test_ineligible_sources_never_enter_any_model_call():
    cat = material()
    cat.blocks[0].truncated = True
    calls = Calls()
    result = api().run_claim_loop(
        calls,
        cat,
        [cat.blocks[0]],
        [],
        requirements=[],
        scope_blocks=cat.blocks,
    )
    assert not result.claims
    assert not calls.calls


class SegmentCalls(Calls):
    def __init__(self, mode):
        super().__init__()
        self.mode = mode

    def __call__(self, task, blocks, schema, **data):
        response = super().__call__(task, blocks, schema, **data)
        if task == "opening":
            response["method"][0]["text"] = "线程读取行，调用 V4.1 的 CUDA 图。"
        if task == "claim_review":
            method = next(r for r in response["reviews"] if r["claim_id"] == "method.1")
            other = next(r for r in response["reviews"] if r["claim_id"] == "delivery.1")
            # Keep a separately valid claim in the same batch to detect collateral rejection.
            other.update(verdict="supported", issue_code="none")
            for comparison in other["comparisons"]:
                comparison["scope"] = "retained"
            if self.mode == "second_changed":
                method["comparisons"][1]["object_relation"] = "changed"
            elif self.mode == "missing_segment":
                method["comparisons"].pop()
            elif self.mode == "duplicate_segment":
                method["comparisons"][1] = dict(method["comparisons"][0])
            elif self.mode == "foreign_excerpt":
                method["comparisons"][1]["text_object"] = "线程读取行"
            elif self.mode == "bad_source":
                method["comparisons"][0]["source_object"] = "not in the source"
            elif self.mode == "bad_issue":
                method["issue_code"] = "mechanism_changed"
        if task == "boundaries":
            response["delivery"][0]["text"] = "此时校验通过。"
        return response


@pytest.mark.parametrize(
    "mode",
    [
        "second_changed",
        "missing_segment",
        "duplicate_segment",
        "foreign_excerpt",
        "bad_source",
        "bad_issue",
    ],
)
def test_invalid_segment_review_withholds_only_its_claim(mode):
    result = run(SegmentCalls(mode))
    assert "method" not in result.fields
    assert "delivery" in result.fields
    record = next(r for r in result.reviews if r["claim_id"] == "method.1")
    assert record["status"] == "withheld"
    assert record["review"]["verdict"] == "supported"
    assert any(i.code == "claim_review_invalid" for i in result.issues)


def test_segmenter_is_bounded_punctuation_not_an_english_sentence_parser():
    text = "保留 V4.1 路径，比例 0.5 不拆;下一段,再下一段；完成。真的？是!不切 e.g. 缩写"
    segments = api().claim_segments(text)
    assert [s["text"] for s in segments] == [
        "保留 V4.1 路径",
        "比例 0.5 不拆",
        "下一段",
        "再下一段",
        "完成",
        "真的",
        "是",
        "不切 e.g. 缩写",
    ]
    assert [s["segment_id"] for s in segments] == [f"s{n}" for n in range(1, 9)]


def test_review_source_excerpt_format_differences_resolve_to_literal_span():
    cat = material()
    cat.blocks[0].text = "The worker reads `host`   rows."

    class FormattingCalls(Calls):
        def __call__(self, task, blocks, schema, **data):
            response = super().__call__(task, blocks, schema, **data)
            if task == "claim_review":
                response["reviews"][0]["comparisons"][0]["source_object"] = "reads host rows"
            return response

    result = api().run_claim_loop(
        FormattingCalls(),
        cat,
        [cat.blocks[0]],
        [],
        requirements=[],
        max_repairs=0,
    )
    assert "method" in result.fields
    assert not result.issues
    assert result.reviews[0]["review"]["comparisons"][0]["source_object"] == "reads host rows"
    assert (
        result.reviews[0]["validated_review"]["comparisons"][0]["source_object"]
        == "reads `host`   rows"
    )


def test_bad_second_segment_can_be_repaired_then_all_new_segments_are_reviewed():
    class RepairCalls(Calls):
        def __call__(self, task, blocks, schema, **data):
            if task == "claim_patch":
                self.calls.append((task, data))
                return {"text": "线程读取主机内存中的行。"}
            response = super().__call__(task, blocks, schema, **data)
            if task == "opening":
                response["method"][0]["text"] = "线程读取行，调用 V4.1 的 CUDA 图。"
            if task == "boundaries":
                response["delivery"][0]["text"] = "当前配置的校验会通过。"
            if task == "claim_review":
                for opinion in response["reviews"]:
                    if len(opinion["comparisons"]) == 2:
                        opinion["comparisons"][1]["object_relation"] = "changed"
                        opinion.update(verdict="unsupported", issue_code="mechanism_changed")
            return response

    calls = RepairCalls()
    result = run(calls)
    assert not result.issues
    assert "CUDA" not in result.fields["method"].text
    assert "当前配置的校验会通过" in result.fields["delivery"].text
    record = next(r for r in result.reviews if r["claim_id"] == "method.1")
    assert record["status"] == "repaired_supported"
    assert len(record["review"]["comparisons"]) == 2
    assert len(record["validated_after_review"]["comparisons"]) == 1
    assert [task for task, _ in calls.calls].count("claim_patch") == 1


@pytest.mark.parametrize("mode", ["duplicate", "extra", "missing"])
def test_cross_claim_id_errors_still_withhold_the_whole_batch(mode):
    class WrongIDs(Calls):
        def __call__(self, task, blocks, schema, **data):
            response = super().__call__(task, blocks, schema, **data)
            if task == "claim_review":
                reviews = response["reviews"]
                if mode == "duplicate":
                    reviews[1] = dict(reviews[0])
                elif mode == "extra":
                    reviews.append(dict(reviews[0], claim_id="unrequested"))
                else:
                    reviews.pop()
            return response

    result = run(WrongIDs())
    assert not result.fields
    assert len(result.reviews) == 2
    assert {issue.code for issue in result.issues} == {"claim_review_failed"}
