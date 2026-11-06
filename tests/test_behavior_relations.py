import copy

import pytest
import test_production_writer as fixtures

from sage_vllm_daily.editorial.mechanisms import MechanismUnit

card = fixtures.card
writing_client = fixtures.writing_client


@pytest.mark.parametrize("total_seconds,expected", [(300, 90), (45, 45)])
def test_writer_request_deadline_stays_within_total_budget(
    card, writing_client, monkeypatch, total_seconds, expected
):
    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.operators.report import write_content as writer

    captured = []

    def factory(config, **kwargs):
        captured.append(config)
        return writing_client

    monkeypatch.setattr(writer, "LLMClient", factory)
    original = ModelConfig("https://offline.invalid/v1", "fixture")
    result = writer.WriteReportCards(
        config=original, limits=writer.WritingLimits(max_seconds=total_seconds)
    ).execute({"cards": [fixtures.passed(card)]})
    assert result["writing_audit"][0]["status"] == "written"
    assert captured[0].timeout_seconds == expected
    assert original.timeout_seconds == 60


def test_review_reuse_requires_identical_evidence_and_accepted_group():
    from sage_vllm_daily.editorial.object_review import ObjectReview, reusable_groups

    groups = [
        {
            "target": "unit:a",
            "fields": {"text": "正确事实"},
            "source_refs": [{"source_id": "s1", "quote": "原文"}],
        }
    ]
    review = ObjectReview.model_validate(
        {
            "groups": [
                {
                    "target": "unit:a",
                    "unsupported_fields": [],
                    "reason": "支持",
                    "source_refs": groups[0]["source_refs"],
                }
            ],
            "coverage_complete": True,
            "coverage_reason": "已审核",
            "omissions": [],
        }
    )
    assert len(reusable_groups(review, groups, groups)) == 1
    changed = copy.deepcopy(groups)
    changed[0]["source_refs"][0]["quote"] = "另一个来源片段"
    assert reusable_groups(review, groups, changed) == []
    changed = copy.deepcopy(groups)
    changed[0]["fields"]["text"] = "改写后的事实"
    assert reusable_groups(review, groups, changed) == []
    review.groups[0].unsupported_fields = ["text"]
    assert reusable_groups(review, groups, groups) == []


def frame(role="pr_change"):
    def fact(text):
        return {"text": text, "source_refs": [{"source_id": "s1", "quote": text}]}

    return {
        "unit_id": "sparse",
        "context_id": "unit:sparse",
        "behavior_role": role,
        "subject": fact("稀疏索引器"),
        "triggers": [fact("启用 c8")],
        "before": None,
        "after": fact("推迟至首次 put 初始化"),
        "outcome": None,
        "boundaries": [],
    }


@pytest.mark.parametrize(
    "role,label",
    [
        ("pr_change", "本次修改"),
        ("unchanged", "保持不变"),
        ("workaround", "绕过方法"),
        ("existing_behavior", "既有行为"),
        ("validation", "验证行为"),
        ("proposal", "拟议修改"),
    ],
)
def test_behavior_role_controls_rendering_without_mislabelling(role, label):
    unit = MechanismUnit.model_validate(frame(role)).result_unit()
    assert label in unit.predicate
    assert "修改后" not in unit.predicate
    assert unit.conditions == ["启用 c8"]


def test_production_scopes_require_explicit_behavior_role():
    from sage_vllm_daily.editorial.reference_protocol import restore_scopes

    value = frame()
    value.pop("context_id")
    value.pop("behavior_role")
    with pytest.raises(ValueError, match="behavior_role_required"):
        restore_scopes({"mechanisms": [value]}, relations=True)


def test_compact_review_retains_second_clause_and_condition_targets():
    from sage_vllm_daily.editorial.object_review import ObjectReview, expand_review

    groups = [
        {
            "target": "unit:sparse",
            "fields": {
                "unit": "稀疏索引器；本次修改：推迟初始化；结果：压缩路径也被修改。",
                "subject": "稀疏索引器",
                "triggers": "启用 c8",
                "after": "推迟初始化",
                "outcome": "压缩路径也被修改",
                "behavior_role": "pr_change",
            },
        }
    ]
    review = ObjectReview.model_validate(
        {
            "groups": [
                {
                    "target": "unit:sparse",
                    "unsupported_fields": ["outcome", "triggers"],
                    "reason": "第二分句错配对象，c8 非 main 的触发条件。",
                    "source_refs": [{"source_id": "s1", "quote": "原文"}],
                }
            ],
            "coverage_complete": True,
            "coverage_reason": "无遗漏",
            "omissions": [],
        }
    )
    expanded = expand_review(review, groups)
    checks = {c["target"]: c["supported"] for c in expanded["checks"]}
    assert not checks["mechanism:sparse:outcome"]
    assert not checks["mechanism:sparse:triggers"]
    assert checks["mechanism:sparse:after"]
    assert checks["mechanism:sparse:behavior_role"]
    for fault in ("missing", "extra", "unknown_field", "duplicate"):
        bad = copy.deepcopy(review)
        if fault == "missing":
            bad.groups = []
        elif fault == "extra":
            bad.groups[0].target = "unit:foreign"
        elif fault == "unknown_field":
            bad.groups[0].unsupported_fields = ["invented"]
        else:
            bad.groups.append(copy.deepcopy(bad.groups[0]))
        with pytest.raises(ValueError, match="object_review"):
            expand_review(bad, groups)


def test_clause_verdicts_aggregate_without_hiding_second_clause():
    from sage_vllm_daily.editorial.object_review import ObjectReview, expand_review, review_chunks

    groups = [
        {
            "target": "unit:compressed",
            "fields": {
                "outcome[1]": "仍使用延迟初始化",
                "outcome[2]": "packed路径未受影响",
            },
        }
    ]
    response = ObjectReview.model_validate(
        {
            "groups": [
                {
                    "target": "unit:compressed",
                    "unsupported_fields": ["outcome[2]"],
                    "reason": "第二分句的对象不属于压缩模型",
                    "source_refs": [{"source_id": "s1", "quote": "原文"}],
                }
            ],
            "coverage_complete": True,
            "coverage_reason": "全部审核",
            "omissions": [],
        }
    )
    checks = expand_review(response, groups)["checks"]
    assert len(checks) == 1 and checks[0]["target"] == "mechanism:compressed:outcome"
    assert not checks[0]["supported"]
    many = [{"target": f"unit:{i}", "fields": {"text": str(i)}} for i in range(11)]
    chunks = review_chunks(many)
    assert [len(c) for c in chunks] == [4, 4, 3]
    assert sum(chunks, []) == many


def test_clause_focus_keeps_temporal_condition_in_full_sentence():
    from sage_vllm_daily.editorial.object_review import atomic_fields

    data = frame("existing_behavior")
    data["after"]["text"] = "自旧版本以来，压缩模型已延迟初始化"
    fields = atomic_fields(data)
    assert fields["action[2]"]["sentence"] == "自旧版本以来，压缩模型已延迟初始化"
    assert fields["action[2]"]["focus"] == "压缩模型已延迟初始化"
    assert fields["behavior_role"]["meaning"] == "既有行为"


def test_each_review_group_only_accepts_its_own_field_names():
    from sage_vllm_daily.editorial.object_review import object_schema

    schema = object_schema(
        [
            {"target": "unit:x", "fields": {"text": "原文"}},
            {"target": "unit:y", "fields": {"outcome[2]": "第二句"}},
        ]
    )
    response = {
        "groups": [
            {
                "target": "unit:x",
                "unsupported_fields": ["outcome[2]"],
                "reason": "字段错配",
                "source_refs": [{"source_id": "s1", "quote": "原文"}],
            },
            {
                "target": "unit:y",
                "unsupported_fields": [],
                "reason": "支持",
                "source_refs": [{"source_id": "s1", "quote": "原文"}],
            },
        ],
        "coverage_complete": True,
        "coverage_reason": "已审核",
        "omissions": [],
    }
    with pytest.raises(ValueError):
        schema.model_validate(response)


def test_production_extraction_requires_one_action_per_phase():
    from sage_vllm_daily.operators.report.write_content import extraction_schema

    schema = extraction_schema(
        {"prose": [{"text": "Sparse fails; deferral fixes it."}], "tables": {"tables": []}}
    )
    wire = schema.model_json_schema()
    assert wire["properties"]["qualitative_findings"]["maxItems"] == 0
    fields = wire["$defs"]["AtomicBehavior"]["properties"]
    assert "action" in fields
    assert not {"before", "after", "outcome"} & fields.keys()


def test_repair_cannot_change_accepted_first_clause():
    from sage_vllm_daily.editorial.local_repair import LocalRevision, apply_local_revision
    from sage_vllm_daily.editorial.protected_results import UnitPacket

    old = MechanismUnit.model_validate(frame())
    old.after.text = "首次 put 初始化；另一对象路径被改变"
    packet = UnitPacket(
        sources={"s1": "稀疏索引器 启用 c8 推迟至首次 put 初始化"},
        contexts=[{"context_id": old.context_id}],
        units=[old.result_unit()],
    )
    new = old.model_copy(deep=True)
    new.after.text = "构造时立即初始化；另一对象路径未改变"
    with pytest.raises(ValueError, match="accepted_clause"):
        apply_local_revision(
            "引言",
            packet,
            [old],
            ["mechanism:sparse:after"],
            LocalRevision(intro=None, units=[], mechanisms=[new]),
            frozen_clauses=[
                {"unit_id": "sparse", "field": "after", "index": 0, "text": "首次 put 初始化"}
            ],
        )


@pytest.mark.parametrize("field", ["triggers", "boundaries"])
def test_repair_can_correct_rejected_qualification_without_removing_it(field):
    from sage_vllm_daily.editorial.local_repair import LocalRevision, apply_local_revision
    from sage_vllm_daily.editorial.protected_results import UnitPacket

    old = MechanismUnit.model_validate(frame("workaround"))
    fact = old.subject.model_copy(deep=True)
    fact.text = "开启 c8"
    fact.source_refs[0].quote = "关闭 c8 可避开故障"
    setattr(old, field, [fact])
    packet = UnitPacket(
        sources={"s1": "稀疏索引器 启用 c8 推迟至首次 put 初始化；关闭 c8 可避开故障"},
        contexts=[{"context_id": old.context_id}],
        units=[old.result_unit()],
    )
    new = old.model_copy(deep=True)
    getattr(new, field)[0].text = "关闭 c8"
    failed = [f"mechanism:{old.unit_id}:{field}"]
    frozen = [f"mechanism:{old.unit_id}:after"]
    _, updated, frames = apply_local_revision(
        "引言",
        packet,
        [old],
        failed,
        LocalRevision(intro=None, units=[], mechanisms=[new]),
        frozen_targets=frozen,
    )
    assert getattr(frames[0], field)[0].text == "关闭 c8"
    assert frames[0].after == old.after
    assert updated.units[0] == frames[0].result_unit()

    # A rejected qualifier can be corrected, not silently removed.
    setattr(new, field, [])
    with pytest.raises(ValueError, match="patch_drops_qualification"):
        apply_local_revision(
            "引言",
            packet,
            [old],
            failed,
            LocalRevision(intro=None, units=[], mechanisms=[new]),
            frozen_targets=frozen,
        )


@pytest.mark.parametrize("last_batch_rejected", [False, True])
def test_production_checks_all_batches_before_publication(
    card, writing_client, monkeypatch, last_batch_rejected
):
    from sage_vllm_daily.operators.report.write_content import (
        WriteReportCards,
        WritingLimits,
        valid_writing_receipt,
    )

    original = fixtures.protocol_response
    batches = []

    def respond(payload):
        import json

        data = json.loads(payload["messages"][1]["content"])
        result = original(payload)
        if "comparisons" in result:
            sample = result["comparisons"][0]
            result["comparisons"] = [
                {**copy.deepcopy(sample), "unit_id": f"latency_{i}"} for i in range(5)
            ]
            result["contexts"][0]["version_boundary"] = None
        if "checks" in result:
            batches.append([g["target"] for g in data["required_groups"]])
            assert data["source"]["prose"], "Every batch keeps complete source context"
            if last_batch_rejected and len(batches) == 2:
                result["checks"][-1]["supported"] = False
                result["checks"][-1]["reason"] = "最后一个对象存在错误"
        return result

    monkeypatch.setattr(fixtures, "protocol_response", respond)
    result = WriteReportCards(client=writing_client, limits=WritingLimits(max_repairs=0)).execute(
        {"cards": [fixtures.passed(card)]}
    )
    receipt = result["writing_audit"][0]
    assert [len(b) for b in batches] == [4, 2]
    assert len(set(sum(batches, []))) == 6
    if last_batch_rejected:
        assert result["cards"][0].report_content is None
        assert receipt["error_code"] == "semantic_rejected"
    else:
        assert receipt["calls"] == 5
        assert valid_writing_receipt(result["cards"][0], receipt)
