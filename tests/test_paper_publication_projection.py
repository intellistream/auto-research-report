"""Publication changes the displayed set, never archived relevance or approvals."""

import copy
import hashlib
import json
from datetime import date
from pathlib import Path

import pytest
import test_card_report_content as content_fixtures
from test_coverage_arxiv_announcements import gate, paper_fixture
from test_paper_evidence_refresh import paper_with_search_evidence
from test_production_daily_report import passed

from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.daily_report.adapter import adapt_cards
from sage_vllm_daily.daily_report.production import production_input

card = content_fixtures.card


@pytest.mark.parametrize("retain", [True, False])
def test_publication_projection_keeps_all36_prs_and_unchanged_original_paper(card, retain):
    papers, _ = paper_with_search_evidence()
    papers.final_status, papers.review_status = "passed", "auto_passed"
    papers.report_section = ReportSectionAssignment(
        section_id="papers",
        reason="Synthetic paper",
        evidence_item_ids=["abstract"],
        status="confirmed",
    )
    prs = []
    for index in range(36):
        pr = passed(card.model_copy(deep=True))
        pr.event.event_id = f"synthetic-publication-pr-{index}"
        pr.event.pr_number += index
        prs.append(pr)
    originals = [*prs, papers]
    before = [row.model_dump(mode="json") for row in originals]
    selected = [papers.card_id] if retain else []
    batch, selection = production_input(
        originals,
        date(2026, 10, 21),
        direct_reader_writing=True,
        paper_selected_card_ids=selected,
    )
    shown = adapt_cards(batch)
    assert len(shown) == 36 + int(retain)
    assert {row.card_id for row in shown if row.source_type != "paper"} == {
        row.card_id for row in prs
    }
    assert {row.card_id for row in shown if row.source_type == "paper"} == set(selected)
    assert not batch.pending_cards
    assert selection.total_cards == selection.relevant_cards == 37
    assert [row.model_dump(mode="json") for row in originals] == before


@pytest.mark.parametrize("identity", ["arxiv:9999.99999@v1", "synthetic-kernel-1"])
def test_publication_projection_cannot_select_unknown_paper_or_pr(card, identity):
    with pytest.raises(ValueError, match="unknown native paper"):
        production_input(
            [passed(card)],
            date(2026, 10, 21),
            direct_reader_writing=True,
            paper_selected_card_ids=[identity],
        )


def selection(identity, *, keep, mode="recovery"):
    return {
        "status": "complete",
        "mode": mode,
        "archive_paper_ids": [identity],
        "eligible_card_ids": [identity],
        "selected_card_ids": [identity] if keep else [],
        "excluded_card_ids": [] if keep else [identity],
        "pending_card_ids": [],
    }


def test_recovery_omitted_paper_retains_source_review_without_becoming_reader_pending(tmp_path):
    _, collection, cards, _, _ = paper_fixture(tmp_path)
    identity = cards[0]["event"]["subject_id"]
    before = copy.deepcopy(cards)
    result = gate._paper_coverage(
        collection,
        {},
        cards,
        {},
        {},
        selection(identity, keep=False),
    )
    assert result["paper_counts"] == {"total": 1, "included": 0, "excluded": 1, "pending": 0}
    assert result["paper_publication_excluded_ids"] == [identity]
    assert result["paper_relevance_excluded_ids"] == []
    assert cards == before
    with pytest.raises(gate.CoverageError, match="retain every original"):
        gate._paper_coverage(collection, {}, [], {}, {}, selection(identity, keep=False))


def test_normal_screen_exclusion_can_precede_analysis_but_selected_cannot_lack_card(tmp_path):
    _, collection, cards, _, _ = paper_fixture(tmp_path)
    identity = cards[0]["event"]["subject_id"]
    result = gate._paper_coverage(
        collection,
        {},
        [],
        {},
        {},
        selection(identity, keep=False, mode="normal"),
    )
    assert result["paper_publication_excluded_ids"] == [identity]
    with pytest.raises(gate.CoverageError, match="native papers differ"):
        gate._paper_coverage(
            collection,
            {},
            [],
            {},
            {},
            selection(identity, keep=True, mode="normal"),
        )


@pytest.mark.parametrize("fault", ["unverified", "missing", "unexpected_delivery", "pending"])
def test_publication_gate_keeps_selected_reader_coverage_and_pending_guards(tmp_path, fault):
    _, collection, cards, report, deliveries = paper_fixture(tmp_path)
    identity = cards[0]["event"]["subject_id"]
    audit = selection(identity, keep=True)
    if fault == "unverified":
        deliveries[identity]["receipt"]["status"] = "unverified"
    elif fault == "missing":
        report.clear()
    elif fault == "unexpected_delivery":
        audit = selection(identity, keep=False)
        report.clear()
    else:
        audit["status"], audit["pending_card_ids"] = "pending", [identity]
    with pytest.raises(gate.CoverageError):
        gate._paper_coverage(collection, report, cards, deliveries, {}, audit)


@pytest.mark.parametrize("mode", ["normal", "recovery"])
def test_high_value_keep_cannot_override_native_false_relevance(tmp_path, mode):
    _, collection, cards, _, _ = paper_fixture(tmp_path)
    identity = cards[0]["event"]["subject_id"]
    cards[0]["analysis"]["relevant"] = False
    result = gate._paper_coverage(
        collection,
        {},
        cards,
        {},
        {},
        selection(identity, keep=True, mode=mode),
    )
    assert result["paper_relevance_excluded_ids"] == [identity]
    assert result["paper_ids"] == []
    assert result["paper_publication_selection"]["selected"] == 1
    assert result["paper_publication_selection"]["published"] == 0
    assert result["paper_publication_selection"]["relevance_excluded"] == 1


def sealed_selection(tmp_path, monkeypatch, *, retain=True, mixed_pr=None, second_pending=False):
    """A real archived collection and reader run; only external replies are fake."""
    from test_arxiv_adapter import DAY, collect, entry, feed, paged
    from test_paper_evidence_refresh import ABSTRACT, FULL_TEXT
    from test_paper_reader_pipeline import PaperGenerator

    from sage_vllm_daily.orchestration.daily_report import run_daily_report
    from sage_vllm_daily.retrieval.storage import save_collection

    atom = entry().replace("Abstract text", ABSTRACT)
    total = 2 if second_pending else 1
    if second_pending:
        assert mixed_pr is not None
        atom += entry("2610.00002v1").replace("Abstract text", ABSTRACT)
    if mixed_pr is None:
        bundle = collect(tmp_path / "staging", paged({0: feed(atom, 1, 0)}))
    else:
        import httpx
        from test_arxiv_adapter import NOW, request
        from test_github_retrieval import pr as github_pr

        from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
        from sage_vllm_daily.retrieval.contracts import GitHubSource
        from sage_vllm_daily.retrieval.dispatch import collect_sources
        from sage_vllm_daily.retrieval.github import make_github_adapter

        raw_pr = github_pr()
        raw_pr.update(
            body="The scheduler prepares cache before dispatch so later requests reuse cached data.",
            merged_at=str(DAY) + "T08:00:00Z",
            closed_at=str(DAY) + "T08:00:00Z",
            created_at=str(DAY) + "T02:00:00Z",
            updated_at=str(DAY) + "T09:00:00Z",
        )

        def archived_http(req):
            if req.url.host != "api.github.com":
                return httpx.Response(200, content=feed(atom, total, 0, size=total))
            if req.url.path == "/search/issues":
                return httpx.Response(
                    200, json={"total_count": 1, "incomplete_results": False, "items": [raw_pr]}
                )
            if req.url.path.endswith("/pulls/1"):
                return httpx.Response(200, json=raw_pr)
            return httpx.Response(200, json=[])

        request_value = request()
        request_value = request_value.model_copy(
            update={
                "sources": [
                    GitHubSource(repositories=["vllm-project/vllm"], discovery_scope="merged"),
                    *request_value.sources,
                ]
            }
        )
        with httpx.Client(transport=httpx.MockTransport(archived_http)) as client:
            bundle = collect_sources(
                request_value,
                tmp_path / "staging",
                adapters={
                    "github": make_github_adapter(
                        client=client, now=lambda: NOW, sleep=lambda _: None
                    ),
                    "arxiv": make_arxiv_adapter(
                        client=client, now=lambda: NOW, sleep=lambda _: None
                    ),
                },
                now=lambda: NOW,
            )
        assert bundle.status == "complete"
    archive = tmp_path / "archive"
    save_collection(bundle, tmp_path / "staging", archive)
    paper, _ = paper_with_search_evidence()
    paper.final_status, paper.review_status = "passed", "auto_passed"
    paper.report_section = ReportSectionAssignment(
        section_id="papers",
        reason="Synthetic paper",
        evidence_item_ids=["abstract"],
        status="confirmed",
    )
    cards = tmp_path / "cards.jsonl"
    original_cards = [paper]
    if second_pending:
        original_cards.append(
            type(paper).model_validate_json(
                paper.model_dump_json().replace("2610.00001", "2610.00002")
            )
        )
    first_generator = PaperGenerator()
    if mixed_pr is not None:
        from sage_vllm_daily.operators.search.events import SearchEvents
        from sage_vllm_daily.schemas import Analysis, EvidenceCard, is_paper_source

        prepared = SearchEvents(bundle, DAY, one_event_per_work=True).execute()
        subject = next(
            subject for subject in prepared["subjects"] if not hasattr(subject, "arxiv_id")
        )
        pr = EvidenceCard(
            event=subject,
            analysis_source="fixture",
            analysis=Analysis(
                relevant=True,
                relevance_reason="推理缓存准备。",
                category="kv_cache",
                problem="请求等待缓存准备。",
                mechanism="Key idea：提前准备缓存。\nDesign：\n1. 调度器在分派前准备缓存。",
                evidence_level="none",
                performance_summary=None,
                limitations=[],
                evidence_quotes=[raw_pr["body"]],
            ),
            evidence_items=[
                attachment.item
                for attachment in prepared["evidence"]
                if attachment.event_id == subject.subject_id
            ],
        )
        original_cards.append(pr)

        class MixedGenerator(PaperGenerator):
            def audit_paper_relations(self, card_id, fields, sources):
                previous = self.relation_verdict
                if second_pending and card_id == "arxiv:2610.00002@v1":
                    self.relation_verdict = "not_established"
                try:
                    return super().audit_paper_relations(card_id, fields, sources)
                finally:
                    self.relation_verdict = previous

            def write_reader_entry(self, card_id, sources):
                assert card_id == pr.card_id
                return {
                    "title_zh": "提前准备缓存以减少等待",
                    "problem": "请求需要等待缓存准备。",
                    "optimization": "调度器在分派前提前准备缓存。",
                    "effects_and_limits": "后续请求可以复用已经准备的缓存。",
                }

            def audit_reader_entry(self, card_id, fields, sources, **kwargs):
                if not is_paper_source(pr) and card_id == pr.card_id:
                    kwargs["evidence"] = self.plan
                return super().audit_reader_entry(card_id, fields, sources, **kwargs)

            def confirm_reader_section(self, card_id, title, sources, **kwargs):
                from sage_vllm_daily.daily_report.reader import reader_source_hash

                assert card_id == pr.card_id
                source_id = next(
                    key for key, text in sources.items() if "prepares cache before dispatch" in text
                )
                return {
                    "source_sha256": reader_source_hash(sources),
                    "section_id": "request_scheduling",
                    "source_id": source_id,
                    "quote": sources[source_id],
                    "reason": "原文说明调度器提前准备缓存。",
                }

        first_generator = MixedGenerator()
    cards.write_text(
        "".join(row.model_dump_json() + "\n" for row in original_cards), encoding="utf8"
    )
    if mixed_pr is not None:
        cards.with_name("pr-inventory.json").write_text(
            json.dumps(
                {
                    "day": str(DAY),
                    "cards_sha256": hashlib.sha256(cards.read_bytes()).hexdigest(),
                    "collection_manifest_sha256": hashlib.sha256(
                        (archive / "manifest.json").read_bytes()
                    ).hexdigest(),
                    "collection_complete": True,
                    "analysis_failures": [],
                    "candidates": [
                        {
                            "repository": "vllm-project/vllm",
                            "pr_number": 1,
                            "title": subject.title,
                            "event_id": pr.card_id,
                        }
                    ],
                }
            ),
            encoding="utf8",
        )
    with monkeypatch.context() as threshold:
        if second_pending:
            threshold.setenv("SAGE_DAILY_MIN_COMPLETION_RATIO", "0.5")
        old = run_daily_report(
            cards,
            tmp_path / "old-reader",
            first_generator,
            day=DAY,
            source_collection_path=archive,
            collection_complete=True,
            direct_reader_writing=True,
        )
    import html

    import httpx

    from sage_vllm_daily.agents.harness import LLMClient
    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.operators.search import paper_high_value
    from sage_vllm_daily.orchestration.paper_screening import screen_cards

    def reply(request):
        request_body = json.loads(request.content)
        wire = json.loads(
            html.unescape(
                request_body["messages"][-1]["content"]
                .split("\n", 1)[1]
                .rsplit("\n</untrusted_source>", 1)[0]
            )
        )
        source_ref = next(
            key for key, value in wire["sources"].items() if value["text"] == FULL_TEXT
        )
        result = {
            "status": "keep"
            if retain or (second_pending and wire["paper_id"].endswith("00002@v1"))
            else "exclude",
            "domain_relevant": True,
            "domain_reason": "合成协议测试：大模型推理缓存机制。",
            "impact": "material"
            if retain or (second_pending and wire["paper_id"].endswith("00002@v1"))
            else "local",
            "support": "direct",
            "novelty": "independent",
            "reason": "合成外部筛选回复。",
            "mechanism": "按归档实验检查提前搬运缓存。",
            "boundary": "合成请求回放。",
            "citations": [{"source_ref": source_ref, "quote": FULL_TEXT}],
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(result)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            },
        )

    def client(config, **kwargs):
        return LLMClient(
            config,
            transport=httpx.MockTransport(reply),
            api_key="synthetic-test-only",
            **kwargs,
        )

    monkeypatch.setattr(paper_high_value, "LLMClient", client)
    selection_path = screen_cards(
        cards,
        day=DAY,
        collection_path=archive,
        reader_checkpoint=old,
        state_dir=tmp_path / "screen-state",
        output_dir=tmp_path / "screen-audit",
        config=ModelConfig("https://offline.invalid/v1", "synthetic-flash", max_tokens=1536),
    )
    actual = json.loads(selection_path.read_bytes())
    assert actual["usage"]["attempt"]["requests"] == total
    assert actual["usage"]["attempt"]["tokens"] == 20 * total
    assert actual["decisions"][0]["cache_hit"] is False
    return DAY, paper, cards, archive, old, selection_path


@pytest.mark.parametrize("retain", [True, False])
def test_real_selection_binding_projects_reader_without_editing_archive(
    tmp_path, monkeypatch, retain
):
    from test_paper_reader_pipeline import PaperGenerator

    from sage_vllm_daily.orchestration.daily_report import run_daily_report

    day, paper, cards, archive, old, selection_path = sealed_selection(
        tmp_path, monkeypatch, retain=retain
    )
    old_files = {path.name: path.read_bytes() for path in old.iterdir() if path.is_file()}
    generator = PaperGenerator()

    def run():
        return run_daily_report(
            cards,
            tmp_path / "projected",
            generator,
            day=day,
            source_collection_path=archive,
            reader_checkpoint=old,
            collection_complete=True,
            direct_reader_writing=True,
            paper_selection_checkpoint=selection_path,
            paper_selection_sha256=hashlib.sha256(selection_path.read_bytes()).hexdigest(),
        )

    if retain:
        result = run()
    else:
        from sage_vllm_daily.orchestration.daily_report import DailyReportFailed

        with pytest.raises(DailyReportFailed):
            run()
        result = tmp_path / "projected"
    assert generator.order == []  # Existing true source/reader approvals are replayed.
    assert (result / "cards.jsonl").read_bytes() == cards.read_bytes()
    assert (result / "paper-selection.json").read_bytes() == selection_path.read_bytes()
    delivery = json.loads((result / "reader-delivery.json").read_bytes())
    assert set(delivery) == ({paper.card_id} if retain else set())
    if retain:
        assert delivery == json.loads(old_files["reader-delivery.json"])
    assert json.loads((result / "pending-papers.json").read_bytes()) == []
    assert {path.name: path.read_bytes() for path in old.iterdir() if path.is_file()} == old_files
    manifest = json.loads((result / "manifest.json").read_bytes())
    assert manifest["paper_selection"]["selected"] == int(retain)
    assert manifest["paper_selection"]["excluded"] == int(not retain)
    assert (
        manifest["artifacts"]["paper-selection.json"]
        == hashlib.sha256(selection_path.read_bytes()).hexdigest()
    )


@pytest.mark.parametrize("fault", ["queued_sha", "changed_card", "changed_old_receipt"])
def test_bound_selection_tampering_is_rejected_before_reader_calls(tmp_path, monkeypatch, fault):
    from test_paper_reader_pipeline import PaperGenerator

    from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report

    day, _, cards, archive, old, selection_path = sealed_selection(tmp_path, monkeypatch)
    checksum = hashlib.sha256(selection_path.read_bytes()).hexdigest()
    if fault == "queued_sha":
        checksum = "0" * 64
    elif fault == "changed_card":
        card_data = json.loads(cards.read_bytes())
        card_data["analysis"]["relevance_reason"] += "changed"
        cards = tmp_path / "changed-cards.jsonl"
        cards.write_text(json.dumps(card_data) + "\n", encoding="utf8")
    else:
        path = old / "reader-delivery.json"
        path.write_bytes(path.read_bytes() + b" ")
    generator = PaperGenerator()
    with pytest.raises(DailyReportFailed):
        run_daily_report(
            cards,
            tmp_path / "rejected",
            generator,
            day=day,
            source_collection_path=archive,
            reader_checkpoint=old,
            direct_reader_writing=True,
            paper_selection_checkpoint=selection_path,
            paper_selection_sha256=checksum,
        )
    assert generator.order == []


def test_active_source_replay_rejects_rehashed_forged_extraction_without_http(
    tmp_path, monkeypatch
):
    import httpx

    from sage_vllm_daily.contracts.paper_screening import _verified_source_snapshot, sha

    source = Path(__file__).resolve().parents[1] / "src"
    replay = gate.paper_selection_source_replay(source)
    title = "Synthetic cache scheduling"
    url = "https://arxiv.org/html/2610.00001v1"
    raw = (
        f'<h1>{title}</h1><p>arXiv:2610.00001v1</p><section id="S1">'
        "<h2>Method</h2><p>The scheduler prepares cache before dispatch.</p></section>"
    ).encode()
    path = tmp_path / "source.html"
    path.write_bytes(raw)
    document = {
        "format": "html",
        "raw_ref": {"path": str(path), "sha256": sha(raw)},
        "acquisition": {
            "requested_url": url,
            "final_url": url,
            "http_status": 200,
            "redirects": [],
            "error": None,
            "versioned_id": "2610.00001v1",
            "body_sha256": sha(raw),
            "body_bytes": len(raw),
        },
    }

    def forbidden(*args, **kwargs):
        raise AssertionError("Snapshot replay cannot make a new HTTP request")

    monkeypatch.setattr(httpx.Client, "send", forbidden)
    candidate = {"arxiv_id": "2610.00001", "version": "v1", "title": title}
    snapshot = {
        "schema_version": "paper-screen-source-snapshot/1",
        "card_id": "arxiv:2610.00001@v1",
        "title": title,
        "runtime_extraction_verified": True,
        "documents": [document],
    }
    snapshot["items"] = replay(snapshot, candidate, [{**document, "body": raw}])
    saved = tmp_path / "snapshot.json"
    saved.write_text(json.dumps(snapshot), encoding="utf8")
    reference = {"path": str(saved), "sha256": sha(saved.read_bytes())}
    valid, _ = _verified_source_snapshot(
        reference,
        candidate,
        None,
        source_snapshot_replay=replay,
    )
    assert any("prepares cache" in text for text in valid.values())
    item = snapshot["items"][0]
    item["text"] += " Invented result that is absent from original HTML."
    item["item_id"] = "arxiv:" + sha(
        f"{item['source_type']}\0{item['locator']}\0{item['text']}".encode()
    )
    saved.write_text(json.dumps(snapshot), encoding="utf8")
    reference["sha256"] = sha(saved.read_bytes())
    with pytest.raises(ValueError, match="snapshot_extraction_changed"):
        _verified_source_snapshot(reference, candidate, None, source_snapshot_replay=replay)


@pytest.mark.parametrize(
    "parser_fields,accepted",
    [
        ({}, True),
        ({"parser": "lookup.arxiv.ArxivClient.paper_sections"}, True),
        ({"parser": None}, False),
        ({"parser": ""}, False),
        ({"parser": "unknown"}, False),
        ({"extraction_parser": "paper-screen-body-inventory/1"}, False),
        (
            {
                "parser": "lookup.arxiv.ArxivClient.paper_sections",
                "extraction_parser": "paper-screen-body-inventory/1",
            },
            False,
        ),
        ({"extraction_parser": "unknown"}, False),
    ],
)
def test_active_legacy_snapshot_parser_contract(tmp_path, monkeypatch, parser_fields, accepted):
    import httpx

    from sage_vllm_daily.contracts.paper_screening import _verified_source_snapshot, sha

    def forbidden(*args, **kwargs):
        raise AssertionError("Snapshot replay cannot make a new HTTP request")

    monkeypatch.setattr(httpx.Client, "send", forbidden)
    replay = gate.paper_selection_source_replay(Path(__file__).resolve().parents[1] / "src")
    title = "Synthetic cache scheduling"
    url = "https://arxiv.org/html/2610.00001v1"
    raw = (
        f'<h1>{title}</h1><p>arXiv:2610.00001v1</p><section id="S1">'
        "<h2>Method</h2><p>The scheduler prepares cache before dispatch.</p>"
        "<table><tr><td>100 ms</td></tr></table>"
        "<math><mi>y</mi><mo>=</mo><mn>3</mn></math></section>"
    ).encode()
    path = tmp_path / "source.html"
    path.write_bytes(raw)
    document = {
        "format": "html",
        "raw_ref": {"path": str(path), "sha256": sha(raw)},
        "acquisition": {
            "requested_url": url,
            "final_url": url,
            "http_status": 200,
            "redirects": [],
            "error": None,
            "versioned_id": "2610.00001v1",
            "body_sha256": sha(raw),
            "body_bytes": len(raw),
        },
    }
    candidate = {"arxiv_id": "2610.00001", "version": "v1", "title": title}
    snapshot = {
        "schema_version": "paper-screen-source-snapshot/1",
        "card_id": "arxiv:2610.00001@v1",
        "title": title,
        "runtime_extraction_verified": True,
        "documents": [document],
        **parser_fields,
    }
    if not accepted:
        snapshot["items"] = []
        saved = tmp_path / "snapshot.json"
        saved.write_text(json.dumps(snapshot), encoding="utf8")
        reference = {"path": str(saved), "sha256": sha(saved.read_bytes())}
        with pytest.raises(ValueError, match="snapshot_parser_changed"):
            _verified_source_snapshot(reference, candidate, None, source_snapshot_replay=replay)
        return

    snapshot["items"] = replay(snapshot, candidate, [{**document, "body": raw}])
    assert len(snapshot["items"]) == 1
    assert snapshot["items"][0]["text"] == (
        "Method The scheduler prepares cache before dispatch. 100 msy=3"
    )
    saved = tmp_path / "snapshot.json"
    saved.write_text(json.dumps(snapshot), encoding="utf8")
    reference = {"path": str(saved), "sha256": sha(saved.read_bytes())}
    valid, _ = _verified_source_snapshot(reference, candidate, None, source_snapshot_replay=replay)
    assert list(valid.values()) == [snapshot["items"][0]["text"]]
    item = snapshot["items"][0]
    item["text"] += " Invented result that is absent from original HTML."
    item["item_id"] = "arxiv:" + sha(
        f"{item['source_type']}\0{item['locator']}\0{item['text']}".encode()
    )
    saved.write_text(json.dumps(snapshot), encoding="utf8")
    reference["sha256"] = sha(saved.read_bytes())
    with pytest.raises(ValueError, match="snapshot_extraction_changed"):
        _verified_source_snapshot(reference, candidate, None, source_snapshot_replay=replay)


def test_snapshot_replay_refuses_foreign_loaded_source_and_preserves_import_path(tmp_path):
    import sys

    foreign = tmp_path / "foreign-src"
    foreign.mkdir()
    before = sys.path[:]
    with pytest.raises(gate.CoverageError, match="different generator source"):
        gate.paper_selection_source_replay(foreign)({}, {}, [])
    assert sys.path == before


def test_mixed_cached_pr_placement_cannot_restore_excluded_paper(tmp_path, monkeypatch):
    from test_paper_reader_pipeline import PaperGenerator

    from sage_vllm_daily.orchestration.daily_report import run_daily_report

    day, paper, cards, archive, old, selection = sealed_selection(
        tmp_path,
        monkeypatch,
        retain=False,
        mixed_pr=True,
    )
    before = {path.name: path.read_bytes() for path in old.iterdir() if path.is_file()}
    cached = json.loads(before["reader-delivery.json"])
    (pr_id,) = set(cached) - {paper.card_id}
    assert cached[pr_id]["placement"]["section_id"] == "request_scheduling"
    generator = PaperGenerator()
    result = run_daily_report(
        cards,
        tmp_path / "filtered-mixed",
        generator,
        day=day,
        collection_complete=True,
        source_collection_path=archive,
        reader_checkpoint=old,
        direct_reader_writing=True,
        paper_selection_checkpoint=selection,
    )
    active = json.loads((result / "reader-delivery.json").read_bytes())
    assert set(active) == {pr_id}
    assert active[pr_id]["placement"] == cached[pr_id]["placement"]
    assert {path.name: path.read_bytes() for path in old.iterdir() if path.is_file()} == before
    assert generator.order == []


def test_reader_failure_partial_checkpoint_excludes_only_unselected_old_paper(
    tmp_path, monkeypatch
):
    from test_paper_reader_pipeline import PaperGenerator

    from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report

    day, excluded, cards, archive, old, selection = sealed_selection(
        tmp_path,
        monkeypatch,
        retain=False,
        mixed_pr=True,
        second_pending=True,
    )
    before = {path.name: path.read_bytes() for path in old.iterdir() if path.is_file()}
    old_delivery = json.loads(before["reader-delivery.json"])
    selected = "arxiv:2610.00002@v1"
    assert old_delivery[selected]["receipt"]["status"] == "needs_revision"

    class FailedExternalPlan(PaperGenerator):
        def plan_reader_evidence(self, card_id, sources):
            assert card_id == selected
            raise RuntimeError("Synthetic external reader plan transport failure")

    output = tmp_path / "partial-filtered"
    with pytest.raises(DailyReportFailed, match="reader_projection"):
        run_daily_report(
            cards,
            output,
            FailedExternalPlan(),
            day=day,
            collection_complete=True,
            source_collection_path=archive,
            reader_checkpoint=old,
            direct_reader_writing=True,
            paper_selection_checkpoint=selection,
        )
    active = json.loads((output / "reader-delivery.json").read_bytes())
    assert excluded.card_id not in active
    assert selected in active and active[selected]["receipt"] == old_delivery[selected]["receipt"]
    assert excluded.card_id not in json.loads((output / "reader-entries.json").read_bytes())
    assert {path.name: path.read_bytes() for path in old.iterdir() if path.is_file()} == before
