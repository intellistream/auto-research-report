"""Place checked units in the report's three fields without rewriting facts."""

from sage_vllm_daily.editorial.mechanisms import validate_mechanisms
from sage_vllm_daily.editorial.protected_results import UnitPacket, assemble_results


def three_field_prose(content, mechanisms):
    validate_mechanisms(mechanisms, content.packet)
    roles = {frame.unit_id: frame.behavior_role for frame in mechanisms}
    buckets = {"problem": [], "optimization": [], "effects_and_limits": []}
    for unit in content.packet.units:
        role = roles.get(unit.unit_id)
        field = (
            "problem"
            if role == "prior_behavior"
            else "optimization"
            if role in {"pr_change", "proposal", "legacy_change"}
            else "effects_and_limits"
        )
        buckets[field].append(unit)
    missing = {
        "problem": "当前已核对材料未单独说明原有问题。",
        "optimization": "当前已核对材料未单独说明本次优化方法。",
        "effects_and_limits": "当前已核对材料未单独说明效果与适用边界。",
    }
    fields, mapping = {}, {}
    for field, units in buckets.items():
        intro = content.intro if field == "problem" else ""
        if units:
            ids = {unit.context_id for unit in units}
            packet = UnitPacket(
                sources=content.packet.sources,
                contexts=[c for c in content.packet.contexts if c.context_id in ids],
                units=units,
            )
            # Copy complete units with their original context and version boundary.
            # Workarounds and unchanged behavior never become the PR's actual edit.
            fields[field] = assemble_results(intro, packet).text
        else:
            fields[field] = "\n\n".join(filter(None, [intro, missing[field]]))
        mapping[field] = [u.unit_id for u in units]
    return fields, mapping
