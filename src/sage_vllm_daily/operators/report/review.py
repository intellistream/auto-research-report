from sage.foundation import MapFunction

from sage_vllm_daily.reporting import (
    ReportProfile,
    compose_report,
    render_structured_report,
)
from sage_vllm_daily.review.report_loop import (
    ReportComposer,
    ReportReviewer,
    run_report_review_loop,
)
from sage_vllm_daily.schemas import LoopGuardConfig


class ReportReviewLoopOperator(MapFunction):
    def __init__(
        self,
        guard: LoopGuardConfig,
        reviewer: ReportReviewer | None = None,
        composer: ReportComposer | None = None,
        profile: ReportProfile | None = None,
    ):
        super().__init__()
        self.guard, self.reviewer, self.composer = guard, reviewer, composer
        self.profile = profile or ReportProfile()

    def execute(self, batch):
        draft = batch["report_structured"]
        reference = compose_report(
            draft.day,
            batch["cards"],
            synthetic=draft.synthetic,
            collection_complete=batch["snapshot"].collection_complete,
            collection_notes=batch["snapshot"].collection_notes,
            profile=self.profile,
        )
        result = run_report_review_loop(
            draft,
            batch["cards"],
            self.guard,
            reviewer=self.reviewer,
            composer=self.composer,
            profile=self.profile,
            reference=reference,
        )
        verdict = result.history[-1]
        batch["report_structured"] = result.report
        batch["report_review"] = result.status
        batch["report_review_issues"] = [issue.model_dump(mode="json") for issue in verdict.issues]
        batch["report_review_reason"] = verdict.escalate_reason
        batch["report_review_log"] = result.review_log
        batch["report"] = render_structured_report(
            result.report,
            escalated=result.status == "escalated",
            issues=verdict.issues,
            escalate_reason=verdict.escalate_reason,
        )
        return batch
