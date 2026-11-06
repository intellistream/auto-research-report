"""Explicit coverage notice for failed initial analyses, never synthetic Cards."""

from sage_vllm_daily.contracts.stages import AnalysisFailure


def failure_notes(failures):
    failures = [AnalysisFailure.model_validate(f) for f in failures]
    if not failures:
        return []
    return [
        "部分草稿：以下事件初始分析失败，未生成卡片，未进入正文，需单独重试："
        + "；".join(f"{f.event_id}（{f.stage}: {f.error_type}）" for f in failures)
    ]
