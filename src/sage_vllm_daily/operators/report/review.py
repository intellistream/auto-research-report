from sage.foundation import MapFunction

from sage_vllm_daily.analysis_coverage import failure_notes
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
            collection_notes=batch["snapshot"].collection_notes
            + failure_notes(batch.get("analysis_failures", [])),
            profile=self.profile,
        )
        if "writing_audit" in batch:
            from sage_vllm_daily.daily_report.production import enforce_writing_handoff

            enforce_writing_handoff(reference, batch["cards"], batch["writing_audit"])
            if any(r["status"] == "failed" for r in batch["writing_audit"]):
                # A writer failure is terminal for this batch; a report composer cannot repair it.
                batch["report_structured"] = reference
                batch["report_review"] = "escalated"
                batch["report_review_reason"] = "writing_failures"
                batch["report_review_issues"] = [
                    {"code": "writing_failures", "message": "正文生成失败，相关条目已转入待核实。"}
                ]
                batch["report_review_log"] = []
                batch["report"] = render_structured_report(
                    reference, escalated=True, escalate_reason="writing_failures"
                )
                return batch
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
        if batch.get("analysis_failures"):
            batch["report_review"] = "escalated"
            batch["report_review_reason"] = "initial_analysis_failures"
            batch["report_review_issues"].append(
                {
                    "code": "initial_analysis_failures",
                    "message": failure_notes(batch["analysis_failures"])[0],
                }
            )
            # Review composition must not erase the explicit coverage limitation.
            for note in failure_notes(batch["analysis_failures"]):
                if note not in result.report.collection_notes:
                    result.report.collection_notes.append(note)
        if "writing_audit" in batch:
            from sage_vllm_daily.daily_report.production import enforce_writing_handoff

            enforce_writing_handoff(result.report, batch["cards"], batch["writing_audit"])
        batch["report"] = render_structured_report(
            result.report,
            escalated=batch["report_review"] == "escalated",
            issues=verdict.issues,
            escalate_reason=batch["report_review_reason"],
        )
        return batch
