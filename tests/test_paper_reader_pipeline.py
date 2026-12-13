"""Paper-only reader writing retains the approval and independent review gates."""

import hashlib
import json
from types import SimpleNamespace

import pytest
import test_card_report_content as content_fixtures
from test_paper_evidence_refresh import paper_with_search_evidence
from test_production_daily_report import Generator, passed

from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.daily_report.generation import ModelGenerator, ReplayGenerator
from sage_vllm_daily.daily_report.reader_delivery import bind_reader_review, review_passages
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report
from sage_vllm_daily.retrieval.contracts import ArxivSource, Window

card = content_fixtures.card


class PaperGenerator(Generator, ModelGenerator):
    def __init__(self, *, verified=True, relation_verdict="supported"):
        Generator.__init__(self)
        self.fallbacks = []
        self.reader_summary_review = None
        self.source_bound_overview = False
        self.verified = verified
        self.relation_verdict = relation_verdict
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

    def audit_paper_relations(self, card_id, fields, sources):
        from sage_vllm_daily.daily_report.relation_audit import DIMENSIONS, bind_relation_audit

        self.order.append("relations")
        if self.relation_verdict == "invalid":
            from sage_vllm_daily.daily_report.relation_audit import RelationAuditError

            raise RelationAuditError("paper_relation_invalid_response")
        _, catalog = review_passages(sources)
        reply = {
            key: {
                "verdict": self.relation_verdict,
                "display_field": field,
                "source_quote": next(iter(catalog.values()))["quote"],
                "citations": [next(iter(catalog))],
                "reason": "Synthetic checked relationship",
            }
            for key, field in DIMENSIONS.items()
        }
        return bind_relation_audit(reply, fields, sources, catalog)


@pytest.mark.parametrize(
    "approved,verified,plan_failure,relation_verdict",
    [
        (True, True, False, "supported"),
        (True, False, False, "supported"),
        (False, True, False, "supported"),
        (True, True, True, "supported"),
        (True, True, False, "contradicted"),
        (True, True, False, "not_established"),
        (True, True, False, "invalid"),
        (True, True, False, "missing_field"),
    ],
)
def test_direct_paper_reader_requires_approval_and_verified_prose(
    tmp_path, monkeypatch, approved, verified, plan_failure, relation_verdict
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
        request=SimpleNamespace(
            window=Window.for_day(day), sources=[ArxivSource(queries=['all:"KV cache"'])]
        ),
        status="complete",
        records=[
            SimpleNamespace(
                source_type="arxiv",
                metadata=SimpleNamespace(identifier="2610.00001", version="v1"),
                record_id="arxiv:2610.00001",
            )
        ],
        materials=[],
    )
    monkeypatch.setattr("sage_vllm_daily.retrieval.storage.replay_collection", lambda _: collection)
    generator = PaperGenerator(verified=verified, relation_verdict=relation_verdict)
    if relation_verdict == "missing_field":
        complete_draft = generator.draft_reader_entry

        def partial_draft(*args, **kwargs):
            draft = complete_draft(*args, **kwargs)
            draft.pop("effects_and_limits")
            return draft

        generator.draft_reader_entry = partial_draft
    elif plan_failure:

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

    if relation_verdict == "missing_field":
        with pytest.raises(DailyReportFailed, match="reader_projection"):
            run()
        saved = json.loads((output / "manifest.json").read_bytes())
        assert saved["error_code"] == "report_completion_below_minimum"
        assert saved["completion_ratio"] == 0
        assert not (output / "report.docx").exists()
    elif plan_failure:
        with pytest.raises(DailyReportFailed):
            run()
        saved = json.loads((output / "manifest.json").read_bytes())
        assert saved["review_status"] == "needs_review"
        assert saved["error_code"] == "report_completion_below_minimum"
        assert "reader_evidence_unanchored_number" in json.dumps(saved["review_checklist"])
        assert generator.order == ["plan"]
        assert not (output / "report.docx").exists()
    elif approved and verified and relation_verdict == "contradicted":
        with pytest.raises(DailyReportFailed, match="reader_projection"):
            run()
        saved = json.loads((output / "manifest.json").read_bytes())
        assert saved["error_code"] == "report_completion_below_minimum"
        assert saved["written_cards"] == 0 and saved["expected_cards"] == 1
        assert saved["artifact_valid"] is saved["publication_ready"] is False
        assert not (output / "report.docx").exists()
        reviews = json.loads((output / "reader-delivery.json").read_bytes())
        assert reviews[paper.card_id]["receipt"]["paper_relations"]["status"] == "needs_revision"
        assert generator.order == ["plan", "draft", "audit", "relations"]
    elif approved and verified and relation_verdict != "supported":
        run()
        saved = json.loads((output / "manifest.json").read_bytes())
        assert saved["review_status"] == "needs_review"
        assert saved["status"] == "complete_with_pending"
        assert generator.order == ["plan", "draft", "audit", "relations"]
        assert (output / "report.docx").exists()
        if relation_verdict != "invalid":
            reviews = json.loads((output / "reader-delivery.json").read_bytes())
            assert reviews[paper.card_id]["receipt"]["status"] == "needs_revision"
            assert (
                reviews[paper.card_id]["receipt"]["paper_relations"]["status"] == "needs_revision"
            )
    elif approved and verified:
        run()
        assert generator.order == ["plan", "draft", "audit", "relations"]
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
        frozen = json.loads((output / "responses.json").read_bytes())
        del frozen["reader_delivery"][paper.card_id]["receipt"]["paper_relations"]
        with pytest.raises(DailyReportFailed):
            run_daily_report(
                source,
                tmp_path / "legacy-replay",
                ReplayGenerator(frozen),
                day=day,
                source_collection_path=archive,
                collection_complete=True,
                direct_reader_writing=True,
            )
        failed = json.loads((tmp_path / "legacy-replay" / "manifest.json").read_bytes())
        assert failed["error_type"] == "ValueError"
        assert "paper_relation_missing_receipt" in json.dumps(failed["review_checklist"])
        # Old verified receipts predate this gate and must undergo the new audit.
        checkpoint = output / "reader-delivery.json"
        reviews = json.loads(checkpoint.read_bytes())
        del reviews[paper.card_id]["receipt"]["paper_relations"]
        checkpoint.write_text(json.dumps(reviews), encoding="utf-8")
        refreshed = PaperGenerator()
        run_daily_report(
            source,
            tmp_path / "refreshed",
            refreshed,
            day=day,
            source_collection_path=archive,
            collection_complete=True,
            direct_reader_writing=True,
            reader_checkpoint=output,
        )
        assert refreshed.order == ["plan", "audit", "relations"]
    elif not approved:
        with pytest.raises(DailyReportFailed):
            run()
        manifest = json.loads((output / "manifest.json").read_bytes())
        assert manifest["status"] == "failed"
        assert manifest["pending_papers"] == 1
        assert manifest["selected_cards"] == 0
        assert generator.order == []
        [pending] = json.loads((output / "pending-papers.json").read_bytes())
        assert pending["card_id"] == paper.card_id
        assert pending["needs_review"]
        assert not (output / "report.docx").exists()
    else:
        run()
        assert generator.order == ["plan", "draft", "audit"]
        assert (output / "report.docx").exists()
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
        assert retried.order == ["plan", "draft", "audit", "relations"]


def test_empty_paper_collection_enters_production_report(tmp_path, monkeypatch):
    from test_arxiv_adapter import DAY, collect, feed, paged

    from sage_vllm_daily.orchestration.daily import run_pipeline
    from sage_vllm_daily.retrieval.storage import save_collection

    staging = tmp_path / "staging"
    bundle = collect(staging, paged({0: feed("", 0, 0)}))
    archive = save_collection(bundle, staging, tmp_path / "archive")
    monkeypatch.setenv("LONGCAT_API_KEY", "fixture-key")
    generator = PaperGenerator()
    with pytest.raises(DailyReportFailed):
        run_pipeline(
            None,
            DAY,
            tmp_path / "output",
            collection_path=archive,
            backend="longcat",
            daily_report=True,
            direct_reader_writing=True,
            daily_report_generator=generator,
        )
    manifests = list((tmp_path / "output").rglob("daily-report/manifest.json"))
    assert len(manifests) == 1
    manifest = json.loads(manifests[0].read_bytes())
    assert manifest["status"] == "failed" and manifest["error_code"] == "no_valid_material"
    assert not generator.order
    assert not manifests[0].with_name("report.docx").exists()


def test_mixed_inventory_keeps_paper_failure_out_of_pr_ledger():
    from test_production_daily_report import DAY

    from sage_vllm_daily.contracts.stages import AnalysisFailure
    from sage_vllm_daily.daily_report import adapter
    from sage_vllm_daily.daily_report.production import production_input

    paper, _ = paper_with_search_evidence()
    event = paper.event.activity_events[0]
    failure = AnalysisFailure(event_id=paper.card_id, error_type="missing_as_of_material")
    batch, _ = production_input(
        [],
        DAY,
        direct_reader_writing=True,
        pr_candidates=[],
        analysis_failures=[failure],
        failed_events=[(paper.card_id, event)],
    )
    assert batch.pr_outcomes == []
    [pending] = batch.pending_cards
    assert (pending.card_id, pending.work_id) == (paper.card_id, "paper:2610.00001v1")
    assert pending.content.source_links[0].url == str(event.url)
    assert pending.content.chapter == "papers"
    assert adapter.adapt_cards(batch) == []


@pytest.mark.parametrize("arxiv_limited", [False, True])
def test_mixed_collection_accepts_pr_detail_failure_only_if_arxiv_completed(
    tmp_path, arxiv_limited
):
    import httpx
    from test_arxiv_adapter import NOW, entry, feed
    from test_search_events import DAY, request, timed_handler

    from sage_vllm_daily.operators.search.events import SearchEvents
    from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
    from sage_vllm_daily.retrieval.contracts import RetryPolicy
    from sage_vllm_daily.retrieval.dispatch import collect_sources
    from sage_vllm_daily.retrieval.github import make_github_adapter

    req = request()
    req.sources[0].discovery_scope = "merged"
    req.sources.append(ArxivSource(queries=['all:"KV cache"']))
    req.retry = RetryPolicy(max_attempts=1)
    pr_handler = timed_handler()

    def github(request):
        if request.url.path == "/search/issues":
            return pr_handler(request)
        return httpx.Response(404, json={"message": "not found"})

    def arxiv(_):
        if arxiv_limited:
            return httpx.Response(429)
        return httpx.Response(
            200,
            content=feed(entry(published=DAY.isoformat() + "T02:00:00Z"), 1, 0),
        )

    with (
        httpx.Client(transport=httpx.MockTransport(github)) as github_client,
        httpx.Client(transport=httpx.MockTransport(arxiv)) as arxiv_client,
    ):
        bundle = collect_sources(
            req,
            tmp_path,
            adapters={
                "github": make_github_adapter(client=github_client, now=lambda: NOW),
                "arxiv": make_arxiv_adapter(
                    client=arxiv_client, now=lambda: NOW, sleep=lambda _: None
                ),
            },
            now=lambda: NOW,
        )
    assert bundle.status != "complete"
    if arxiv_limited:
        assert not bundle.complete_merge_discovery
        with pytest.raises(ValueError, match="incomplete"):
            SearchEvents(bundle, DAY).execute()
    else:
        assert bundle.complete_merge_discovery
        batch = SearchEvents(bundle, DAY).execute()
        assert [subject.subject_id for subject in batch["subjects"]] == ["arxiv:2610.00001@v1"]


@pytest.mark.parametrize("mode", ["protocol", "missing_field", "rejected"])
def test_mixed_reader_delivers_verified_pr_with_failed_paper_pending(
    tmp_path, monkeypatch, card, mode
):
    from sage_vllm_daily.daily_report.reader_delivery import ReaderReviewProtocol
    from sage_vllm_daily.retrieval.contracts import GitHubSource

    paper, _ = paper_with_search_evidence()
    paper.final_status, paper.review_status = "passed", "auto_passed"
    paper.report_section = ReportSectionAssignment(
        section_id="papers", reason="论文来源", evidence_item_ids=["abstract"], status="confirmed"
    )
    day = paper.event.occurred_at.date()
    pr = passed(card)
    pr.evidence_items[
        0
    ].text = "Only missing cache blocks are sent, and existing blocks are reused."
    fields = {
        "title_zh": "只传输缺失的缓存块",
        "problem": "每轮会反复传输已经保存的缓存块。",
        "optimization": "发送端只传输接收端缺失的缓存块。",
        "effects_and_limits": "接收端可以直接复用已有缓存块。",
    }

    class MixedGenerator(PaperGenerator):
        def prepare(self, candidates):
            assert [candidate["event"]["event_id"] for candidate in candidates] == [pr.card_id]
            self.priority_plan = {}
            self.routes = []

        def plan_reader_evidence(self, card_id, sources):
            if mode == "protocol":
                raise ReaderReviewProtocol("reader_evidence_unanchored_number")
            return super().plan_reader_evidence(card_id, sources)

        def draft_reader_entry(self, card_id, sources, **kwargs):
            draft = super().draft_reader_entry(card_id, sources, **kwargs)
            if mode == "missing_field":
                del draft["effects_and_limits"]
            return draft

        def write_reader_entry(self, card_id, sources):
            assert card_id == pr.card_id
            return fields

        def audit_reader_entry(self, card_id, draft, sources, **kwargs):
            if card_id == paper.card_id:
                return super().audit_reader_entry(card_id, draft, sources, **kwargs)
            _, catalog = review_passages(sources)
            receipt = bind_reader_review(
                {
                    "fields": {key: {"ok": True, "citations": list(catalog)} for key in draft},
                    "key_facts": [
                        {
                            "kind": "result",
                            "present": True,
                            "fact": "接收端可以复用已有缓存块。",
                            "citations": list(catalog),
                            "display_quote": draft["effects_and_limits"],
                        }
                    ],
                },
                draft,
                sources,
                catalog=catalog,
            )
            return draft, receipt

    source = tmp_path / "cards.jsonl"
    source.write_text("\n".join(card.model_dump_json() for card in (paper, pr)) + "\n", "utf8")
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "manifest.json").write_text("{}", encoding="utf-8")
    collection = SimpleNamespace(
        request=SimpleNamespace(
            window=Window.for_day(day),
            sources=[
                GitHubSource(discovery_scope="merged"),
                ArxivSource(queries=['all:"KV cache"']),
            ],
        ),
        status="complete",
        records=[
            SimpleNamespace(
                source_type="arxiv",
                metadata=SimpleNamespace(
                    identifier=paper.event.arxiv_id, version=paper.event.version
                ),
                record_id=f"arxiv:{paper.event.arxiv_id}",
            )
        ],
        materials=[],
    )
    monkeypatch.setattr("sage_vllm_daily.retrieval.storage.replay_collection", lambda _: collection)
    (tmp_path / "pr-inventory.json").write_text(
        json.dumps(
            {
                "day": day.isoformat(),
                "cards_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "collection_manifest_sha256": hashlib.sha256(
                    (archive / "manifest.json").read_bytes()
                ).hexdigest(),
                "collection_complete": True,
                "analysis_failures": [],
                "candidates": [
                    {
                        "repository": pr.event.repository,
                        "pr_number": pr.event.pr_number,
                        "title": pr.event.title,
                        "event_id": pr.card_id,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    options = dict(day=day, source_collection_path=archive, direct_reader_writing=True)
    monkeypatch.setenv("SAGE_DAILY_MIN_COMPLETION_RATIO", "0.5")
    output = run_daily_report(
        source, tmp_path / "report", MixedGenerator(verified=mode != "rejected"), **options
    )
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["pending_papers"] == 1
    assert manifest["pending_cards"] == 1
    assert manifest["selected_cards"] == (2 if mode == "rejected" else 1)
    assert manifest["reader_delivery"]["verified"] == 1
    pr_rows = json.loads((output / "candidate-outcomes.json").read_bytes())
    assert [item["status"] for item in pr_rows] == ["included"]
    diagnostics = json.loads((output / "diagnostics.json").read_bytes())
    assert paper.card_id in diagnostics["reader_pending_papers"]
    assert (output / "report.docx").is_file()
    report = json.loads((output / "report.json").read_bytes())
    assert pr.card_id in report["numbers"]
    assert (paper.card_id in report["numbers"]) == (mode == "rejected")
    if mode == "protocol":
        replay = ReplayGenerator(json.loads((output / "responses.json").read_bytes()))
        rerun = run_daily_report(source, tmp_path / "replay", replay, **options)
        assert (rerun / "report.json").read_bytes() == (output / "report.json").read_bytes()
