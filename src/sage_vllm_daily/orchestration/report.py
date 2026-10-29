from sage_vllm_daily.operators.report.render import RenderDraft
from sage_vllm_daily.operators.report.review import ReportReviewLoopOperator


def build_report_stage(
    batches, day, synthetic, guard, *, reviewer=None, composer=None, profile=None
):
    return batches.map(RenderDraft, day, synthetic, profile).map(
        ReportReviewLoopOperator, guard, reviewer, composer, profile
    )
