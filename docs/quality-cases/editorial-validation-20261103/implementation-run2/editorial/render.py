"""Render bound measurements without asking a model to remember their conditions.

The renderer proves preservation, not that the author's measurements are true.
"""

from decimal import Decimal

from sage_vllm_daily.contracts.editorial import CoverageRequirement, EditorialField
from sage_vllm_daily.editorial.validation import validate_experiment


def number(value: Decimal) -> str:
    return format(value.normalize(), "f")


def render_experiment(experiment, catalog):
    report = validate_experiment(experiment, catalog)
    if not report.structural_pass:
        raise ValueError("Cannot render an invalid experiment")
    requirements = []
    refs = list(experiment.evidence)
    conditions = []
    for key in ("hardware", "model", "parallelism", "precision", "workload", "protocol"):
        bound = getattr(experiment, key)
        if bound is None:
            continue
        conditions.append(bound.value)
        refs.extend(bound.evidence)
        requirements.append(
            CoverageRequirement(
                requirement_id=f"{experiment.experiment_id}:condition:{key}",
                target_field="measurement",
                description=f"保留该实验的 {key}",
                evidence=bound.evidence,
                required_text=[line for line in bound.value.splitlines() if line.strip()],
            )
        )
    metrics = []
    for metric in experiment.metrics:
        unit = metric.unit
        if metric.kind == "comparison":
            values = [number(metric.baseline), number(metric.candidate)]
            text = f"{metric.name} {values[0]}→{values[1]} {unit}"
            if metric.baseline != 0:
                change = (metric.candidate - metric.baseline) / abs(metric.baseline) * 100
                text += f"（变化 {change:+.1f}%，按前后值计算）"
        else:
            values = [number(metric.value)]
            if metric.kind == "ratio":
                text = f"{metric.name}为基线的{values[0]}倍"
            elif metric.kind == "reported_delta":
                text = f"{metric.name}：变化量 {values[0]} {unit}（未提供前后值）"
            else:
                text = f"{metric.name}：{values[0]} {unit}（单次观测值）"
        text += {"per_device": "（每卡）", "whole_system": "（整机）", "unspecified": ""}[
            metric.scope
        ]
        metrics.append(text)
        refs.extend(metric.evidence)
        # Numeric checks are a necessary guard only. Unit/scope binding is checked
        # in validate_experiment; translated presentation remains reviewable.
        requirements.append(
            CoverageRequirement(
                requirement_id=f"{experiment.experiment_id}:metric:{metric.metric_id}",
                target_field="measurement",
                description="保留绑定本行的指标数值",
                evidence=metric.evidence,
                required_text=values,
            )
        )
    context = "、".join(dict.fromkeys(conditions))
    text = "作者报告" + (f"，在{context}条件下：" if context else "：")
    text += "；".join(metrics) + "。"
    return EditorialField(
        text=text, source_ids=list(dict.fromkeys(r.source_id for r in refs))
    ), requirements


def render_document(title, document, catalog, *, field_notes=None):
    labels = {
        "location": "定位",
        "problem": "问题",
        "method": "方法",
        "measurement": "实验结果",
        "interpretation": "结果解读",
        "scope": "适用范围",
        "delivery": "交付状态",
        "attribution": "归因边界",
        "validation": "正确性检查",
    }
    headline = document.fields.get("headline")
    field_notes = field_notes or {}
    lines = [
        f"# {headline.text if headline else title}",
        "",
        "> 待语义评阅；程序检查通过不等于事实已核实。",
        "",
    ]
    by_id = catalog.by_id()
    cited = {}

    def citations(field):
        marks = []
        for source_id in dict.fromkeys(field.source_ids):
            if source_id not in by_id:
                raise ValueError("Cannot render an unknown source")
            label = cited.setdefault(source_id, f"s{len(cited) + 1}")
            marks.append(f"[^{label}]")
        return "".join(marks)

    if headline:
        lines.extend(["标题依据：" + citations(headline), ""])
        if field_notes.get("headline"):
            lines.extend([field_notes["headline"], ""])
    for key, label in labels.items():
        field = document.fields.get(key)
        if field:
            lines.extend([f"**{label}：**{field.text} {citations(field)}", ""])
            if field_notes.get(key):
                lines.extend([field_notes[key], ""])
    for source_id, label in cited.items():
        block = by_id[source_id]
        lines.extend(
            [
                f"[^{label}]: [{block.source_type}]({block.locator})，原文第 {block.line_start} 行。",
                "",
                "    > " + block.text.replace("\n", "\n    > "),
                "",
            ]
        )
    return "\n".join(lines)
