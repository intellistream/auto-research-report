"""Paper-only reader writing retains the approval and independent review gates."""

import json
from types import SimpleNamespace

import pytest
from test_paper_evidence_refresh import paper_with_search_evidence
from test_production_daily_report import Generator

from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader_delivery import bind_reader_review, review_passages
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report
from sage_vllm_daily.retrieval.contracts import Window


class PaperGenerator(Generator, ModelGenerator):
    def __init__(self, *, verified=True):
        Generator.__init__(self)
        self.fallbacks = []
        self.reader_summary_review = None
        self.source_bound_overview = False
        self.verified = verified
        self.order = []
        self.plan = {"synthetic": "source-bound plan sentinel"}

    def write_reader_entry(self, *args, **kwargs):
        pytest.fail("Paper writing must use the shared evidence plan before drafting")

    def summarize_reader(self, entries):
        return self.summarize(entries)

    def plan_reader_evidence(self, card_id, sources):
        self.order.append("plan")
        return self.plan

    def draft_reader_entry(self, card_id, sources, *, existing=None, evidence=None):
        self.order.append("draft")
        assert evidence is self.plan
        return {
            "title_zh": "提前搬运缓存以减少请求等待",
            "problem": "请求执行前需要等待缓存搬运，增加了响应时间。",
            "optimization": "调度器在请求执行之前提前搬运缓存。",
            "effects_and_limits": "论文在 H100 和合成请求回放中报告时延为 100 ms，对照为 200 ms。",
        }

    def audit_reader_entry(self, card_id, fields, sources, *, evidence=None, prior_claims=()):
        self.order.append("audit")
        assert evidence is self.plan
        if not self.verified:
            return fields, {"status": "needs_revision", "reason": "synthetic rejection"}
        _, catalog = review_passages(sources)
        receipt = bind_reader_review(
            {
                "fields": {key: {"ok": True, "citations": list(catalog)} for key in fields},
                "key_facts": [
                    {
                        "kind": "result",
                        "present": True,
                        "fact": "实验报告时延对照。",
                        "citations": list(catalog),
                        "display_quote": fields["effects_and_limits"],
                    }
                ],
            },
            fields,
            sources,
            catalog=catalog,
        )
        return fields, receipt


@pytest.mark.parametrize(
    "approved,verified,plan_failure",
    [(True, True, False), (True, False, False), (False, True, False), (True, True, True)],
)
def test_direct_paper_reader_requires_approval_and_verified_prose(
    tmp_path, monkeypatch, approved, verified, plan_failure
):
    paper, _ = paper_with_search_evidence()
    if approved:
        paper.final_status, paper.review_status = "passed", "auto_passed"
    paper.report_section = ReportSectionAssignment(
        section_id="papers", reason="论文来源", evidence_item_ids=["abstract"], status="confirmed"
    )
    day = paper.event.occurred_at.date()
    source = tmp_path / "cards.jsonl"
    source.write_text(paper.model_dump_json() + "\n", encoding="utf-8")
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "manifest.json").write_text("{}", encoding="utf-8")
    collection = SimpleNamespace(
        request=SimpleNamespace(window=Window.for_day(day)), records=[], materials=[]
    )
    monkeypatch.setattr("sage_vllm_daily.retrieval.storage.replay_collection", lambda _: collection)
    generator = PaperGenerator(verified=verified)
    if plan_failure:

        def fail_plan(*args):
            from sage_vllm_daily.daily_report.reader_delivery import ReaderReviewProtocol

            generator.order.append("plan")
            raise ReaderReviewProtocol("reader_evidence_unanchored_number")

        generator.plan_reader_evidence = fail_plan
    output = tmp_path / "report"

    def run():
        return run_daily_report(
            source,
            output,
            generator,
            day=day,
            source_collection_path=archive,
            collection_complete=True,
            direct_reader_writing=True,
        )

    if plan_failure:
        with pytest.raises(DailyReportFailed):
            run()
        saved = json.loads((output / "manifest.json").read_bytes())
        assert saved["review_status"] == "needs_review"
        assert saved["error_code"] == "reader_evidence_unanchored_number"
        assert saved["next_action"] == "repair_evidence_plan"
        assert generator.order == ["plan"]
        assert not (output / "report.docx").exists()
    elif approved and verified:
        run()
        assert generator.order == ["plan", "draft", "audit"]
        manifest = json.loads((output / "manifest.json").read_bytes())
        assert manifest["handoff_mode"] == "paper_source_bound_reader"
        assert manifest["reader_delivery"]["verified"] == 1
        assert (output / "report.docx").is_file()
        assert not source.with_name("pr-inventory.json").exists()
        cached = PaperGenerator()
        run_daily_report(
            source,
            tmp_path / "reused",
            cached,
            day=day,
            source_collection_path=archive,
            collection_complete=True,
            direct_reader_writing=True,
            reader_checkpoint=output,
        )
        assert cached.order == []
    else:
        with pytest.raises(DailyReportFailed, match="reader_projection" if approved else "input"):
            run()
        assert generator.order == (["plan", "draft", "audit"] if approved else [])
        assert not (output / "report.docx").exists()
        if approved:
            entries_path = output / "reader-entries.json"
            entries = json.loads(entries_path.read_bytes())
            entries[paper.card_id]["fields"].pop("optimization")
            entries_path.write_text(json.dumps(entries), encoding="utf-8")
            retried = PaperGenerator()
            run_daily_report(
                source,
                tmp_path / "retried",
                retried,
                day=day,
                source_collection_path=archive,
                collection_complete=True,
                direct_reader_writing=True,
                reader_checkpoint=output,
            )
            assert retried.order == ["plan", "draft", "audit"]
