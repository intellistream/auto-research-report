from datetime import date

from sage.foundation import MapFunction

from sage_vllm_daily.analysis_coverage import failure_notes
from sage_vllm_daily.contracts.stages import RenderedBatch, ReviewedBatch
from sage_vllm_daily.reporting import (
    ReportProfile,
    compose_report,
    render_structured_report,
)


class RenderDraft(MapFunction):
    def __init__(self, day: date, synthetic: bool, profile: ReportProfile | None = None):
        super().__init__()
        self.day = day
        self.synthetic = synthetic
        self.profile = profile or ReportProfile()

    def execute(self, batch):
        ReviewedBatch.from_batch(batch)
        batch["report_structured"] = compose_report(
            self.day,
            batch["cards"],
            synthetic=self.synthetic,
            collection_complete=batch["snapshot"].collection_complete,
            collection_notes=batch["snapshot"].collection_notes
            + failure_notes(batch.get("analysis_failures", [])),
            profile=self.profile,
        )
        if "writing_audit" in batch:
            from sage_vllm_daily.daily_report.production import enforce_writing_handoff

            enforce_writing_handoff(
                batch["report_structured"], batch["cards"], batch["writing_audit"]
            )
        batch["report"] = render_structured_report(batch["report_structured"])
        return RenderedBatch.from_batch(batch).apply_to(batch)
