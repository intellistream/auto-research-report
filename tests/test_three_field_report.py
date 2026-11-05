from types import SimpleNamespace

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
