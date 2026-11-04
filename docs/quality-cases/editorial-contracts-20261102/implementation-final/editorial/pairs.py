"""Conservative reader for explicit, same-unit `name: value → value` rows."""

import re

from sage_vllm_daily.contracts.editorial import ComparisonMetric, DeltaMetric, SourceRef
from sage_vllm_daily.editorial.validation import SCOPE

NUMBER = r"[+-]?\d+(?:\.\d+)?"
UNIT = r"[A-Za-z%][A-Za-z0-9/%]*"
PAIR = re.compile(
    rf"^\s*(?:-\s*)?(?P<name>[^:：|]+)[:：]\s*(?P<before>{NUMBER})\s*(?P<unit>{UNIT})\s*(?:→|->)\s*(?P<after>{NUMBER})\s*(?P=unit)(?=\s|,|，|$)"
)


def explicit_pairs(blocks):
    result = []
    for block in blocks:
        if block.truncated or "|" in block.text:
            continue
        match = PAIR.match(block.text)
        if match is None:
            continue
        scope = next((k for k, v in SCOPE.items() if re.search(v, block.text, re.I)), "unspecified")
        result.append(
            ComparisonMetric(
                metric_id=f"row-{block.line_start}",
                name=match["name"].strip(),
                kind="comparison",
                baseline=match["before"],
                candidate=match["after"],
                unit=match["unit"],
                scope=scope,
                evidence=[SourceRef(source_id=block.source_id, quote=block.text)],
            )
        )
    return result


def explicit_metrics(blocks):
    result = explicit_pairs(blocks)
    for block in blocks:
        if block.truncated or "|" in block.text or re.search(r"→|->", block.text):
            continue
        match = re.match(
            rf"^\s*(?P<value>{NUMBER})\s*(?P<unit>[KMGT]i?B(?:/card|/GPU|/device)?)\s+(?P<action>released|freed|saved)\b",
            block.text,
            re.I,
        )
        if match is not None:
            scope = next(
                (k for k, v in SCOPE.items() if re.search(v, block.text, re.I)), "unspecified"
            )
            result.append(
                DeltaMetric(
                    metric_id=f"row-{block.line_start}",
                    name=match["action"],
                    kind="reported_delta",
                    value=match["value"],
                    unit=match["unit"],
                    scope=scope,
                    evidence=[SourceRef(source_id=block.source_id, quote=block.text)],
                )
            )
    return result
