from copy import deepcopy
from types import SimpleNamespace

import pytest

from sage_vllm_daily.editorial.mechanisms import AtomicBehavior
from sage_vllm_daily.editorial.protected_results import UnitPacket, assemble_results, render_unit


def test_projection_preserves_whole_units_conditions_and_exact_coverage():
    from sage_vllm_daily.daily_report.prose import three_field_prose

    quote = "原文"

    def fact(text):
        return {"text": text, "source_refs": [{"source_id": "s", "quote": quote}]}

    roles = ["prior_behavior", "pr_change", "unchanged", "workaround", "validation", "proposal"]
    frames = [
        AtomicBehavior(
            unit_id=str(i),
            context_id="c",
            behavior_role=role,
            subject=fact("缓存"),
            triggers=[fact("仅单卡")],
            action=fact(f"行为{i}"),
            boundaries=[fact("不含端到端收益")],
        ).mechanism()
        for i, role in enumerate(roles)
    ]
    packet = UnitPacket(
        sources={"s": quote},
        contexts=[{"context_id": "c", "conditions": ["A100"], "version_boundary": "仅当前版本"}],
        units=[f.result_unit() for f in frames],
    )
    assembly = assemble_results("引言。", packet)
    content = SimpleNamespace(packet=packet, intro=assembly.intro, text=assembly.text)
    fields, mapping = three_field_prose(content, frames)
    assert mapping == {
        "problem": ["0"],
        "optimization": ["1", "5"],
        "effects_and_limits": ["2", "3", "4"],
    }
    assert set(fields) == set(mapping) and all(fields.values())
    joined = "\n".join(fields.values())
    for unit in packet.units:
        assert joined.count(render_unit(unit)) == 1
    for text in fields.values():
        assert "A100" in text and "仅当前版本" in text
    assert fields["problem"].startswith("引言。")
    assert "绕过方法" not in fields["optimization"]
    assert content.text == assembly.text


def test_missing_field_is_explicit_not_an_invented_claim():
    from sage_vllm_daily.daily_report.prose import three_field_prose

    packet = UnitPacket(
        sources={"s": "reported"},
        contexts=[{"context_id": "c"}],
        units=[
            {
                "kind": "observation",
                "unit_id": "u",
                "context_id": "c",
                "subject": "算子",
                "metric": "耗时",
                "source_refs": [{"source_id": "s", "quote": "reported"}],
                "value": {"value": "1.20", "unit": "ms", "origin": "observed"},
            }
        ],
    )
    fields, mapping = three_field_prose(SimpleNamespace(packet=packet, intro=""), [])
    assert "未单独说明" in fields["problem"] and "未单独说明" in fields["optimization"]
    assert "1.20 ms" in fields["effects_and_limits"]
    assert mapping["effects_and_limits"] == ["u"]


def test_long_effects_use_selected_original_units_and_keep_measurements_and_limits():
    from sage_vllm_daily.daily_report.prose import three_field_prose

    refs = [{"source_id": "s", "quote": "reported"}]
    base = {"context_id": "c", "subject": "算子", "source_refs": refs}
    packet = UnitPacket(
        sources={"s": "reported"},
        contexts=[
            {"context_id": "c", "conditions": ["仅 A100 单卡"], "version_boundary": "仅当前版本"},
            {"context_id": "routine"},
        ],
        units=[
            {
                **base,
                "kind": "repeated_comparison",
                "unit_id": "time",
                "metric": "耗时",
                "repeated": {
                    "unit": "ms",
                    "baseline": {"label": "main", "values": [439, 408, 310]},
                    "candidate": {"label": "PR", "values": ["5.6", "6.5", "9.2"]},
                },
            },
            {
                **base,
                "kind": "statement",
                "unit_id": "boundary",
                "metric": "结果",
                "predicate": "仅覆盖微基准",
                "caveats": ["未测端到端吞吐"],
            },
            *(
                {
                    **base,
                    "context_id": "routine",
                    "kind": "statement",
                    "unit_id": f"test-{i}",
                    "metric": "结果",
                    "predicate": "例行检查通过。" * 18,
                }
                for i in range(6)
            ),
        ],
    )
    content = SimpleNamespace(packet=packet, intro="引言。")
    original = packet.model_dump()

    def select(payload):
        assert payload["required_unit_ids"] == ["time", "boundary"]
        assert len(payload["units"]) == 8
        return ["boundary", "time"]

    fields, mapping = three_field_prose(content, [], select_effects=select)
    assert mapping["effects_and_limits"] == ["time", "boundary"]
    effects = fields["effects_and_limits"]
    assert effects == (
        "测试条件：仅 A100 单卡。"
        + render_unit(packet.units[0])
        + render_unit(packet.units[1])
        + "仅当前版本。"
    )
    assert packet.model_dump() == original
    for invalid in (["time"], ["time", "boundary", "invented"], ["time", "time", "boundary"]):
        with pytest.raises(ValueError, match="invalid effects unit selection"):
            three_field_prose(content, [], select_effects=lambda payload: invalid)


@pytest.mark.parametrize("overlap", [False, True])
def test_reader_view_uses_observed_ranges_only_when_runs_are_separated(overlap):
    from sage_vllm_daily.daily_report.prose import entry_prose_material, validate_entry_prose

    packet = UnitPacket(
        sources={"s": "原始试验"},
        contexts=[{"context_id": "c", "conditions": ["单卡并发 8"]}],
        units=[
            {
                "kind": "repeated_comparison",
                "unit_id": "latency",
                "context_id": "c",
                "subject": "加载",
                "metric": "耗时",
                "source_refs": [{"source_id": "s", "quote": "原始试验"}],
                "repeated": {
                    "unit": "ms",
                    "baseline": {"label": "main", "values": ["439", "408", "310"]},
                    "candidate": {
                        "label": "PR",
                        "values": ["5.6", "6.5", "500" if overlap else "9.2"],
                    },
                },
            }
        ],
    )
    fields = {
        "problem": "旧启动路径先加载 cv2。",
        "optimization": "按需加载 cv2。",
        "effects_and_limits": assemble_results("", packet).text,
    }
    original = deepcopy(fields)
    material = entry_prose_material("Lazy import", fields, packet, {"latency"}, reader_view=True)
    assert fields == original
    assert (bool(material["repeated_measurements"]), bool(material["measurement_ranges"])) == (
        overlap,
        not overlap,
    )
    if overlap:
        assert material["fields"] == original
        return
    assert material["measurement_ranges"] == {"latency": ["310–439 ms", "5.6–9.2 ms"]}
    draft = {
        "title_zh": "按需加载启动依赖",
        "problem": "旧路径在启动时加载依赖。",
        "optimization": "改成按需加载。",
        "effects_and_limits": "单卡并发 8 时，每组测量 3 次，加载耗时由 310–439 ms 降至 5.6–9.2 ms。",
    }
    assert validate_entry_prose(draft, material) == draft
    for unsupported in ("未测整机吞吐。", "没有在单卡上验证端到端吞吐。"):
        with pytest.raises(ValueError, match="test was not performed"):
            validate_entry_prose(
                {**draft, "effects_and_limits": draft["effects_and_limits"] + unsupported},
                material,
            )
    with pytest.raises(ValueError):
        validate_entry_prose(
            {
                **draft,
                "effects_and_limits": draft["effects_and_limits"].replace("5.6–9.2 ms", "5.6 ms"),
            },
            material,
        )
