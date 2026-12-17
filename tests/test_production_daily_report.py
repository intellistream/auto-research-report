"""Real production contracts and graph feeding the grouped report exporter, offline."""

import hashlib
import json
from datetime import date, timedelta
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
import test_card_report_content as content_fixtures
import test_production_writer as writer_fixtures

from sage_vllm_daily.contracts.daily_report import GroupReply
from sage_vllm_daily.contracts.report_sections import (
    SECTION_POLICY_REVISION,
    ReportSectionAssignment,
    SectionVerification,
    section_input_digest,
)
from sage_vllm_daily.daily_report.adapter import adapt_cards
from sage_vllm_daily.daily_report.assembly import assemble
from sage_vllm_daily.daily_report.production import SECTION_CHAPTER, production_input
from sage_vllm_daily.editorial.card_output import assemble_report_card
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report
from sage_vllm_daily.pipeline import run_pipeline

card = content_fixtures.card
packet = content_fixtures.packet
writing_client = writer_fixtures.writing_client

DAY = date(2026, 10, 24)


class Generator:
    def __init__(self):
        self.payloads = []

    def polish_title(self, card_id, material):
        assert material["title_only"]
        return {"title_zh": "合成条目中文标题"}

    def group(self, chapter, cards):
        self.payloads.extend(cards)
        return GroupReply(
            intro="合成测试导语。",
            groups=[]
            if chapter == "papers"
            else [{"title": "合成分组", "card_ids": [c["card_id"] for c in cards]}],
        )

    def summarize(self, entries):
        self.payloads.extend(entries)
        return "合成测试归纳，不是真实性能结果。"


def legacy_input(*args, **kwargs):
    return production_input(*args, allow_legacy_analysis=True, **kwargs)


def test_atomic_checkpoint_retries_a_transient_windows_sharing_error(tmp_path, monkeypatch):
    from pathlib import Path

    from sage_vllm_daily.orchestration.daily_report import write_json

    target = tmp_path / "checkpoint.json"
    target.write_text("{}", encoding="utf-8")
    replace = Path.replace
    attempts = []

    def replace_after_reader_closes(path, destination):
        attempts.append(destination)
        if len(attempts) == 1:
            error = PermissionError("sharing violation")
            error.winerror = 32
            raise error
        return replace(path, destination)

    monkeypatch.setattr(Path, "replace", replace_after_reader_closes)
    write_json(target, {"verified": 3})
    assert attempts == [target, target]
    assert json.loads(target.read_bytes()) == {"verified": 3}
    assert list(tmp_path.iterdir()) == [target]


def test_reader_checkpoint_reuses_only_unchanged_source_bound_receipts(card, tmp_path, monkeypatch):
    from types import SimpleNamespace

    import httpx

    from sage_vllm_daily.agents.harness import LLMClient
    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.daily_report.generation import ModelGenerator, ReplayGenerator
    from sage_vllm_daily.daily_report.reader import reader_source_hash
    from sage_vllm_daily.daily_report.reader_delivery import bind_reader_review, review_passages
    from sage_vllm_daily.retrieval.contracts import Window

    source_text = "Only missing cache blocks are sent, and existing blocks are reused."
    card.evidence_items[0].text = source_text
    source = tmp_path / "cards.jsonl"
    source.write_text(card.model_dump_json() + "\n", encoding="utf-8")
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "manifest.json").write_text("{}", encoding="utf-8")
    collection = SimpleNamespace(
        request=SimpleNamespace(
            window=Window.for_day(DAY), sources=[SimpleNamespace(source_type="github")]
        ),
        records=[],
        materials=[],
    )
    monkeypatch.setattr("sage_vllm_daily.retrieval.storage.replay_collection", lambda _: collection)
    fields = {
        "title_zh": "只传输缺失的缓存块",
        "problem": "每轮会反复传输已经保存的缓存块。",
        "optimization": "发送端只传输接收端缺失的缓存块。",
        "effects_and_limits": "接收端可以直接复用已有缓存块。",
    }

    class ReaderGenerator(Generator):
        reader_projection = reader_view = plain_chinese = True

        def __init__(self):
            super().__init__()
            self.written = self.reviewed = 0
            self.resumed_fields = None

        def write_reader_entry(self, card_id, sources):
            self.written += 1
            return fields

        def draft_reader_entry(self, card_id, sources, *, existing):
            self.resumed_fields = existing
            return {**existing, "optimization": fields["optimization"]}

        def audit_reader_entry(self, card_id, draft, sources):
            self.reviewed += 1
            _, catalog = review_passages(sources)
            receipt = bind_reader_review(
                {
                    "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
                    "key_facts": [
                        {
                            "kind": "result",
                            "present": True,
                            "fact": "接收端可以复用已有块。",
                            "citations": ["p1"],
                            "display_quote": fields["effects_and_limits"],
                        }
                    ],
                },
                fields,
                sources,
                catalog=catalog,
            )
            return fields, receipt

    first = ReaderGenerator()
    previous = run_daily_report(
        source,
        tmp_path / "first",
        first,
        day=DAY,
        source_collection_path=archive,
        compact_report=True,
    )
    assert first.written == first.reviewed == 1
    assert not (previous / "report-layout.json").exists()
    second = ReaderGenerator()
    resumed = run_daily_report(
        source,
        tmp_path / "resumed",
        second,
        day=DAY,
        source_collection_path=archive,
        reader_checkpoint=previous,
    )
    assert second.written == second.reviewed == 0
    manifest = json.loads((resumed / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["reader_reused_drafts"] == manifest["reader_reused_reviews"] == 1
    assert manifest["reader_delivery"]["verified"] == 1
    cached = json.loads((previous / "reader-delivery.json").read_text(encoding="utf-8"))
    record = next(iter(cached.values()))
    record["receipt"]["fields"]["problem"]["citations"][0]["end"] -= 1
    (previous / "reader-delivery.json").write_text(json.dumps(cached), encoding="utf-8")
    calls = []

    def overloaded(request):
        calls.append(request.content)
        return httpx.Response(429, headers={"Retry-After": "0"})

    interrupted = tmp_path / "interrupted"
    config = ModelConfig.for_report("opencode-go")
    with LLMClient(
        config, transport=httpx.MockTransport(overloaded), api_key="offline-go-key"
    ) as client:
        with pytest.raises(DailyReportFailed, match="reader_projection"):
            run_daily_report(
                source,
                interrupted,
                ModelGenerator(client),
                day=DAY,
                source_collection_path=archive,
                reader_checkpoint=previous,
            )
    assert len(calls) == 2 and calls[0] == calls[1]
    interruption = json.loads((interrupted / "manifest.json").read_text(encoding="utf-8"))
    assert interruption["error_code"] == "model_rate_limited"
    assert interruption["retry_after_seconds"] == 0
    assert not (interrupted / "report.docx").exists()
    assert json.loads((interrupted / "reader-delivery.json").read_text(encoding="utf-8")) == cached

    invalidated = ReaderGenerator()
    run_daily_report(
        source,
        tmp_path / "invalidated",
        invalidated,
        day=DAY,
        source_collection_path=archive,
        reader_checkpoint=interrupted,
    )
    assert invalidated.written == 0 and invalidated.reviewed == 1
    entry_file = previous / "reader-entries.json"
    entries = json.loads(entry_file.read_text(encoding="utf-8"))
    next(iter(entries.values()))["fields"].pop("optimization")
    entry_file.write_text(json.dumps(entries), encoding="utf-8")
    partial = ReaderGenerator()
    repaired = run_daily_report(
        source,
        tmp_path / "repaired",
        partial,
        day=DAY,
        source_collection_path=archive,
        reader_checkpoint=previous,
    )
    assert partial.resumed_fields == {
        key: value for key, value in fields.items() if key != "optimization"
    }
    assert partial.written == 0 and partial.reviewed == 1
    assert json.loads((repaired / "manifest.json").read_bytes())["reader_reused_fields"] == 3
    card.evidence_items[0].text += " Only one receiver was tested."
    source.write_text(card.model_dump_json() + "\n", encoding="utf-8")
    changed = ReaderGenerator()
    run_daily_report(
        source,
        tmp_path / "changed",
        changed,
        day=DAY,
        source_collection_path=archive,
        reader_checkpoint=previous,
    )
    assert changed.written == changed.reviewed == 1

    passed(card)
    source.write_text(card.model_dump_json() + "\n", encoding="utf-8")
    with pytest.raises(DailyReportFailed, match="input"):
        run_daily_report(
            source,
            tmp_path / "unbound-direct",
            ReaderGenerator(),
            day=DAY,
            source_collection_path=archive,
            direct_reader_writing=True,
        )
    source.with_name("pr-inventory.json").write_text(
        json.dumps(
            {
                "day": DAY.isoformat(),
                "cards_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "collection_manifest_sha256": hashlib.sha256(
                    (archive / "manifest.json").read_bytes()
                ).hexdigest(),
                "collection_complete": True,
                "analysis_failures": [],
                "candidates": [
                    {
                        "repository": card.event.repository,
                        "pr_number": card.event.pr_number,
                        "title": card.event.title,
                        "event_id": card.card_id,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    direct = ReaderGenerator()
    directory = run_daily_report(
        source,
        tmp_path / "direct",
        direct,
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
    )
    manifest = json.loads((directory / "manifest.json").read_bytes())
    assert manifest["handoff_mode"] == "source_bound_reader"
    assert (
        manifest["candidate_coverage"]["included"] == manifest["reader_delivery"]["verified"] == 1
    )
    assert manifest["semantic_quality"] == "reader_overview_needs_review"
    assert manifest["status"] == "complete_with_pending"
    assert direct.written == direct.reviewed == 1
    assert (directory / "report.docx").is_file()

    card.review_status, card.final_status = "needs_review", "pending"
    card.report_section = None
    source.write_text(card.model_dump_json() + "\n", encoding="utf-8")
    inventory = source.with_name("pr-inventory.json")
    saved = json.loads(inventory.read_bytes())
    saved["cards_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    inventory.write_text(json.dumps(saved), encoding="utf-8")
    recovered = ReaderGenerator()
    recovered.reader_summary_review = [
        {
            "text": "合成测试归纳，不是真实性能结果。",
            "source_ids": ["s1"],
        }
    ]

    def confirmed_location(card_id, title, sources, *, candidate):
        assert card_id == card.card_id
        return {
            "source_sha256": reader_source_hash(sources),
            "section_id": "pd_cache_handoff",
            "source_id": next(iter(sources)),
            "quote": source_text,
            "reason": "原文说明缓存块交接。",
        }

    monkeypatch.setattr(recovered, "confirm_reader_section", confirmed_location, raising=False)
    directory = run_daily_report(
        source,
        tmp_path / "recovered-direct",
        recovered,
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
    )
    manifest = json.loads((directory / "manifest.json").read_bytes())
    assert manifest["upstream_pending_cards"] == 1
    assert manifest["candidate_coverage"] == {
        "total": 1,
        "included": 1,
        "pending": 0,
        "excluded": 0,
    }
    assert manifest["status"] == "completed_program_checks"
    assert manifest["reader_placements_verified"] == 1 and manifest["provisional_locations"] == 0
    normalized = json.loads((directory / "normalized-cards.json").read_bytes())
    assert normalized[0]["content"]["chapter"] == "pd_transfer"
    assert normalized[0]["content"]["diagram_nodes"] == ["pd_transfer"]
    assert normalized[0]["content"]["location_basis"] == "reader_verified"
    receipt = json.loads((directory / "reader-delivery.json").read_bytes())[card.card_id][
        "placement"
    ]
    assert receipt["quote"] == source_text
    verified_checkpoint = directory
    assert (
        json.loads((directory / "input.json").read_bytes())["pr_outcomes"][0]["status"] == "pending"
    )
    assert (
        json.loads((directory / "candidate-outcomes.json").read_bytes())[0]["status"] == "included"
    )

    subset = ReaderGenerator()
    subset.reader_summary_review = recovered.reader_summary_review
    subset.fallbacks = [{"stage": "daily-summary:bound", "reason": "summary_verified_subset"}]
    monkeypatch.setattr(subset, "confirm_reader_section", confirmed_location, raising=False)
    directory = run_daily_report(
        source,
        tmp_path / "verified-overview-subset",
        subset,
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
    )
    manifest = json.loads((directory / "manifest.json").read_bytes())
    assert manifest["candidate_coverage"]["pending"] == 0
    assert manifest["checks"]["reader_overview_theme_sentences"] == "passed"
    assert manifest["semantic_quality"] == "reader_overview_needs_review"
    assert manifest["status"] == "complete_with_pending"
    assert (directory / "report.docx").is_file()

    unresolved = ReaderGenerator()
    unresolved.reader_summary_review = recovered.reader_summary_review
    monkeypatch.setattr(
        unresolved, "confirm_reader_section", lambda *_args, **_kwargs: None, raising=False
    )
    original = run_daily_report(
        source,
        tmp_path / "unresolved-location",
        unresolved,
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
    )
    response = json.loads((original / "responses.json").read_bytes())
    replay = run_daily_report(
        source,
        tmp_path / "replay-unresolved-location",
        ReplayGenerator(response),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
    )
    for checked in (original, replay):
        manifest = json.loads((checked / "manifest.json").read_bytes())
        assert manifest["status"] == "complete_with_pending"
        assert manifest["semantic_quality"] in {
            "reader_locations_need_review",
            "reader_overview_needs_review",
        }
        assert manifest["provisional_locations"] == 1

    def reject(card_id, draft, sources):
        return draft, {"status": "needs_revision"}

    incomplete = ReaderGenerator()
    monkeypatch.setattr(incomplete, "audit_reader_entry", reject)
    checkpoint_file = verified_checkpoint / "reader-delivery.json"
    checkpoint = json.loads(checkpoint_file.read_bytes())
    checkpoint[card.card_id]["receipt"]["status"] = "needs_revision"
    checkpoint_file.write_text(json.dumps(checkpoint), encoding="utf-8")
    directory = tmp_path / "incomplete-direct"
    run_daily_report(
        source,
        directory,
        incomplete,
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
        reader_checkpoint=verified_checkpoint,
    )
    manifest = json.loads((directory / "manifest.json").read_bytes())
    assert manifest["status"] == "complete_with_pending"
    assert manifest["completion_ratio"] == 1
    assert (
        json.loads((directory / "reader-delivery.json").read_bytes())[card.card_id]["placement"]
        == receipt
    )
    assert (directory / "candidate-outcomes.json").is_file()
    assert (directory / "report.docx").exists()


def passed(card, section="request_scheduling"):
    card.review_status, card.final_status = "auto_passed", "passed"
    card.report_section = ReportSectionAssignment(
        section_id=section, reason="合成测试定位", evidence_item_ids=["body"], status="confirmed"
    )
    return card


def export(tmp_path, cards, generator=None, *, writing_audit=None, legacy=True):
    source = tmp_path / "cards.jsonl"
    source.write_text("".join(c.model_dump_json() + "\n" for c in cards), encoding="utf-8")
    return run_daily_report(
        source,
        tmp_path / "report",
        generator or Generator(),
        day=DAY,
        synthetic=True,
        writing_audit=writing_audit,
        allow_legacy_analysis=legacy,
    )


def test_assembled_body_survives_both_exports_and_generation(card, packet, tmp_path):
    card = passed(assemble_report_card(card, intro="保留完整正文。", packet=packet))
    original = card.model_dump(mode="json")
    generator = Generator()
    out = export(tmp_path, [card], generator)
    body = card.report_content.text
    from sage_vllm_daily.daily_report.render import escape

    assert "\n\n".join(escape(p) for p in body.split("\n\n")) in (out / "report.md").read_text(
        encoding="utf-8"
    )
    with ZipFile(out / "report.docx") as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
        texts = [
            "".join(p.itertext())
            for p in root.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p")
        ]
        assert body.replace("\n", "") in "".join(texts)
    assert all(p["body"] == body and "problem" not in p for p in generator.payloads)
    saved = json.loads((out / "cards.jsonl").read_text(encoding="utf-8"))
    assert saved == original
    assert (
        json.loads((out / "normalized-cards.json").read_text(encoding="utf-8"))[0]["content"][
            "chapter"
        ]
        == "scheduling"
    )


@pytest.mark.parametrize(
    "section,chapter", [(s, c) for s, c in SECTION_CHAPTER.items() if s != "papers"]
)
def test_taxonomy_and_conservative_diagram_mapping(card, section, chapter):
    batch, selection = legacy_input([passed(card, section)], DAY, synthetic=True)
    content = adapt_cards(batch)[0].content
    assert content.chapter == chapter
    assert content.diagram_nodes == [chapter]
    assert content.body_source == "analysis_projection"
    assert card.analysis.problem in content.body
    assert "分析方式" not in content.body


@pytest.mark.parametrize("mode", ["proposed", "stale", "unreviewed"])
def test_pending_not_promoted_and_visible(card, tmp_path, mode):
    passed(card)
    if mode == "proposed":
        card.report_section.status = "proposed"
    elif mode == "stale":
        card.report_section.verification = SectionVerification(
            policy_revision=SECTION_POLICY_REVISION,
            model="test",
            input_digest=section_input_digest(card, card.report_section),
        )
        card.analysis.mechanism += " changed"
    else:
        card.review_status, card.final_status = "needs_review", "pending"
    out = export(tmp_path, [card])
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "no_cards" and manifest["pending_cards"] == 1
    assert manifest["semantic_quality"] == "not_assessed"
    assert card.card_id in (out / "diagnostics.json").read_text(encoding="utf-8")
    assert card.card_id not in (out / "report.md").read_text(encoding="utf-8")
    assert json.loads((out / "pending.json").read_text(encoding="utf-8"))[0]["unresolved"]


def test_merged_inventory_keeps_all_outcomes_in_strict_word(card, tmp_path, writing_client):
    from pydantic import HttpUrl

    from sage_vllm_daily.operators.report.write_content import WriteReportCards

    passed(card)
    uncertain = card.model_copy(deep=True)
    uncertain.report_section.status = "proposed"
    uncertain.event.event_id = "uncertain-event"
    uncertain.event.pr_number += 3
    uncertain.event.url = HttpUrl(
        f"https://github.com/{uncertain.event.repository}/pull/{uncertain.event.pr_number}"
    )
    uncertain.analysis.problem = "本条现有的问题说明。"
    uncertain.analysis.mechanism = "本条现有的改动说明。"
    batch = WriteReportCards(client=writing_client).execute({"cards": [card, uncertain]})
    assert batch["writing_audit"][0]["status"] == "written"
    source = tmp_path / "cards.jsonl"
    source.write_text("".join(c.model_dump_json() + "\n" for c in batch["cards"]), encoding="utf-8")
    (tmp_path / "writing-audit.json").write_text(
        json.dumps(batch["writing_audit"]), encoding="utf-8"
    )
    candidates = [
        {
            "repository": card.event.repository,
            "pr_number": card.event.pr_number,
            "title": card.event.title,
            "event_id": card.card_id,
        },
        {
            "repository": uncertain.event.repository,
            "pr_number": uncertain.event.pr_number,
            "title": "未确认栏目",
            "event_id": uncertain.card_id,
        },
        {
            "repository": card.event.repository,
            "pr_number": card.event.pr_number + 1,
            "title": "prefill 内核切分",
            "event_id": "failed-event",
        },
        {
            "repository": card.event.repository,
            "pr_number": card.event.pr_number + 2,
            "title": "文档变更",
            "exclusion_reason": "仅调整文档",
        },
    ]
    inventory = tmp_path / "pr-inventory.json"
    inventory.write_text(
        json.dumps(
            {
                "day": DAY.isoformat(),
                "cards_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "collection_complete": False,
                "collection_notes": ["详情采集有缺口"],
                "analysis_failures": [{"event_id": "failed-event", "error_type": "HarnessError"}],
                "candidates": candidates,
            }
        ),
        encoding="utf-8",
    )
    generator = Generator()
    output = run_daily_report(source, tmp_path / "report", generator, day=DAY, synthetic=True)
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["candidate_coverage"] == {
        "total": 4,
        "included": 1,
        "pending": 2,
        "excluded": 1,
    }
    assert manifest["pending_cards"] == 2
    assert manifest["status"] == "complete_with_pending"
    assert (output / inventory.name).read_bytes() == inventory.read_bytes()
    assert "部分详情采集失败" in (output / "report.md").read_text("utf-8")
    diagnostics = json.loads((output / "diagnostics.json").read_text("utf-8"))
    assert diagnostics["collection_notes"] == ["详情采集有缺口"]
    with ZipFile(output / "report.docx") as archive:
        tree = ET.fromstring(archive.read("word/document.xml"))
        w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        paragraphs = ["".join(t.text or "" for t in p.iter(w + "t")) for p in tree.iter(w + "p")]
    text = "".join(paragraphs)
    assert "需人工核查" not in paragraphs
    assert "HarnessError" not in text
    assert "合入候选 4 项" not in text
    assert "本条现有的问题说明。" in text and "本条现有的改动说明。" in text
    assert sum(p.endswith("需要人工核查。") for p in paragraphs) == 2
    report = json.loads((output / "report.json").read_text("utf-8"))
    chapters = {c["key"]: c for c in report["chapters"]}
    (schedule,) = chapters["scheduling"]["groups"]
    assert len(schedule["entries"]) == 2
    assert any(
        e["card"]["needs_review"]
        for e in schedule["entries"]
        if e["card"]["card_id"] == uncertain.card_id
    )
    assert (
        chapters["prefill"]["groups"][0]["entries"][0]["card"]["content"]["title_zh"]
        == "prefill 内核切分"
    )
    assert "本条现有的问题说明。" in json.dumps(
        [row for row in generator.payloads if "chapter" in row], ensure_ascii=False
    )
    assert "文档变更" not in text
    content = batch["cards"][0].report_content
    assert all(content.text[s.start : s.end] in text for s in content.spans)
    source.write_bytes(source.read_bytes() + b"\n")
    with pytest.raises(DailyReportFailed, match="at input"):
        run_daily_report(source, tmp_path / "stale", Generator(), day=DAY, synthetic=True)


def test_event_dedup_and_conflicts(card):
    passed(card)
    later = card.model_copy(deep=True)
    later.event.event_id = "later-event"
    later.event.occurred_at += timedelta(minutes=1)
    batch, selection = legacy_input([card, later], DAY)
    assert len(batch.cards) == 1 and batch.cards[0]["card_id"] == later.card_id
    assert selection.event_chains[later.card_id] == [card.card_id, later.card_id]
    later.report_section.section_id = "decode"
    batch, selection = legacy_input([card, later], DAY)
    assert not batch.cards and len(selection.pending_entries) == 2


def test_generation_failure_preserves_upstream_cards(card, tmp_path):
    class Broken(Generator):
        def group(self, *args):
            raise RuntimeError("model unavailable")

    with pytest.raises(DailyReportFailed):
        export(tmp_path, [passed(card)], Broken())
    assert (tmp_path / "report/cards.jsonl").is_file()
    assert (
        json.loads((tmp_path / "report/manifest.json").read_text(encoding="utf-8"))["status"]
        == "failed"
    )


@pytest.mark.parametrize(
    "fail_generation,initial_failures",
    [(False, None), (True, None), (False, "some"), (False, "all")],
)
def test_single_production_graph_to_word(
    examples, tmp_path, monkeypatch, fail_generation, initial_failures, writing_client
):
    from sage_vllm_daily.operators.analysis import explode

    original_demo = explode.demo_agents

    def classified_demo(card, budget):
        prepared, searcher, researcher = original_demo(card, budget)
        if prepared.analysis.relevant:
            prepared.report_section = ReportSectionAssignment(
                section_id="request_scheduling",
                reason="合成测试定位",
                status="confirmed",
                evidence_item_ids=[prepared.evidence_items[0].item_id],
            )
        return prepared, searcher, researcher

    monkeypatch.setattr(explode, "demo_agents", classified_demo)
    from sage_vllm_daily.operators.review.review import ReviewAgentNode

    original_step = ReviewAgentNode.step

    def verified_fixture_step(self, message):
        assignment = message.card.report_section
        if assignment is not None:
            assignment.status = "confirmed"
            assignment.verification = SectionVerification(
                policy_revision=SECTION_POLICY_REVISION,
                model="synthetic-classifier",
                input_digest=section_input_digest(message.card, assignment),
            )
        return original_step(self, message)

    monkeypatch.setattr(ReviewAgentNode, "step", verified_fixture_step)
    annotations_path = examples / "annotations.json"
    failed_ids = []
    if initial_failures:
        annotations = json.loads(annotations_path.read_text(encoding="utf-8"))
        failed_ids = list(annotations) if initial_failures == "all" else [list(annotations)[1]]
        for event_id in failed_ids:
            annotations.pop(event_id)
        annotations_path = tmp_path / "partial-annotations.json"
        annotations_path.write_text(json.dumps(annotations), encoding="utf-8")
    generator = Generator()
    if fail_generation:

        def fail(*args):
            raise RuntimeError("synthetic generation failure")

        generator.group = fail
        with pytest.raises(DailyReportFailed):
            run_pipeline(
                examples / "events.json",
                DAY,
                tmp_path / "runs",
                annotations_path=annotations_path,
                continue_analysis_failures=bool(initial_failures),
                synthetic=True,
                daily_report=True,
                daily_report_generator=generator,
                writing_client=writing_client,
            )
        saved = next((tmp_path / "runs").glob("*/*/cards.jsonl"))
        assert saved.read_text(encoding="utf-8")
        root = json.loads((saved.parent / "manifest.json").read_text(encoding="utf-8"))
        assert root["status"] == "daily_report_failed"
        assert (saved.parent / "daily-report/manifest.json").is_file()
        return
    out = run_pipeline(
        examples / "events.json",
        DAY,
        tmp_path / "runs",
        annotations_path=annotations_path,
        continue_analysis_failures=bool(initial_failures),
        synthetic=True,
        daily_report=True,
        daily_report_generator=generator,
        writing_client=writing_client,
    )
    assert (out / "cards.jsonl").is_file()
    result = json.loads((out / "daily-report-result.json").read_bytes())
    assert (
        result["parent_manifest"]["sha256"]
        == hashlib.sha256((out / "manifest.json").read_bytes()).hexdigest()
    )
    assert (
        result["report_manifest"]["sha256"]
        == hashlib.sha256((out / "daily-report/manifest.json").read_bytes()).hexdigest()
    )
    assert result["publication_ready"] is False
    assert "daily_report_status" not in json.loads((out / "manifest.json").read_bytes())
    from sage_vllm_daily.operators.report.write_content import valid_writing_receipt
    from sage_vllm_daily.schemas import EvidenceCard

    saved_cards = [
        EvidenceCard.model_validate_json(line)
        for line in (out / "cards.jsonl").read_text("utf-8").splitlines()
    ]
    receipts = json.loads((out / "writing-audit.json").read_text("utf-8"))
    written = [c for c in saved_cards if c.report_content is not None]
    assert len(writing_client.requests) == 4 * len(written)
    for c in written:
        assert valid_writing_receipt(c, next(r for r in receipts if r["card_id"] == c.card_id))
        with ZipFile(out / "daily-report/report.docx") as archive:
            document = ET.fromstring(archive.read("word/document.xml"))
            text = "".join(document.itertext())
            assert all(label in text for label in ("问题：", "优化方法：", "效果与边界："))
            assert c.report_content.intro in text
            for span in c.report_content.spans:
                assert c.report_content.text[span.start : span.end] in text
    if initial_failures != "all":
        assert written
        kernel = next(c for c in written if c.card_id == "synthetic-kernel-1")
        assert "100 us" in kernel.report_content.text and "80 us" in kernel.report_content.text
        assert "孤立微基准" in kernel.report_content.text
        assert "未提供端到端吞吐、真实模型负载或Ascend结果。" in kernel.report_content.text
    report_value = json.loads((out / "daily-report/report.json").read_text("utf-8"))
    report_entries = [
        entry
        for ch in report_value["chapters"]
        for group in ch["groups"]
        for entry in group["entries"]
    ]
    diagram_numbers = [
        number for values in report_value["diagram_numbers"].values() for number in values
    ]
    verified_numbers = [
        entry["number"] for entry in report_entries if entry["card"]["source_type"] != "paper"
    ]
    assert sorted(diagram_numbers) == sorted(verified_numbers)
    assert len(diagram_numbers) == len(set(diagram_numbers))
    assert all(
        entry["card"]["content"]["title_status"] in {"reused", "generated"}
        for entry in report_entries
    )
    assert (out / "daily-report/report.md").is_file()
    assert (out / "daily-report/report.docx").is_file()
    manifest = json.loads((out / "daily-report/manifest.json").read_text(encoding="utf-8"))
    assert (
        manifest["selected_cards"] > 0
        if initial_failures != "all"
        else manifest["selected_cards"] == 0
    )
    assert manifest["status"] == "partial_draft"
    report_md = (out / "daily-report/report.md").read_text(encoding="utf-8")
    assert manifest["pending_cards"] > 0
    assert report_md.count("需要人工核查。") == manifest["pending_cards"]
    if initial_failures:
        assert report_md.count("首次分析未完成，暂缺问题说明。") == len(failed_ids)
        assert "现有材料尚不足以概括原有问题。" not in report_md
        root = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        assert root["status"] == "partial_draft" and root["report_review"] == "escalated"
        assert {f["event_id"] for f in root["analysis_failures"]} == set(failed_ids)
        for event_id in failed_ids:
            assert event_id in (out / "report.json").read_text(encoding="utf-8")
            assert event_id in (out / "daily-report/diagnostics.json").read_text(encoding="utf-8")
            assert event_id in (out / "daily-report/report.json").read_text(encoding="utf-8")
        assert (out / "analysis-failures.json").read_bytes() == (
            out / "daily-report/analysis-failures.json"
        ).read_bytes()
        checkpoint = out.with_name(out.name + ".failed") / "analysis.json"
        assert checkpoint.is_file() and checkpoint.with_suffix(".trace.jsonl").is_file()
        assert (out / "search.json").is_file()
        cards = [
            json.loads(line)
            for line in (out / "cards.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert not set(failed_ids) & {c["event"]["event_id"] for c in cards}
        assert (out / "cards.jsonl").read_bytes() == (out / "daily-report/cards.jsonl").read_bytes()


@pytest.mark.parametrize("unsupported_latency", [1, 777])
def test_fixed_pr_keeps_supported_prose_through_word(
    snapshot, tmp_path, monkeypatch, unsupported_latency
):
    from html import unescape

    import httpx
    from pydantic import HttpUrl

    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.operators.review.review import ReviewAgentNode
    from sage_vllm_daily.review.loop import CompositeReviewer

    event = snapshot.events[0].model_copy(
        update={
            "repository": "vllm-project/vllm-ascend",
            "event_id": "synthetic-ascend-sampling",
            "url": HttpUrl("https://example.invalid/synthetic/vllm-ascend/1"),
            "title": "Fix 310P sampling import",
            "body": "Two files, sample.py and sampler.py, import an unavailable name on Ascend 310P. "
            "Use the available sampling function so the module can load. Existing CI passed.",
        }
    )
    fixed = tmp_path / "fixed-pr.json"
    fixed.write_text(snapshot.model_copy(update={"events": [event]}).model_dump_json(), "utf-8")
    fields = {
        "problem": "昇腾 310P 的 sample.py 和 sampler.py 引用了不存在的函数，采样模块无法加载。",
        "optimization": "更正两个文件对 old_sampler 的引用，改用可用的采样函数。",
        "effects_and_limits": "作者说明现有测试通过。",
    }
    plain = {
        "problem": "昇腾 310P 的采样模块引用了一个不存在的函数，导致模块无法加载。",
        "optimization": "更正两个文件的引用，改用实际可用的采样函数。",
    }
    title = "修复昇腾 310P 采样模块导入错误"
    placement = {
        "primary_change": "修正采样函数的导入",
        "primary_span_id": "s1",
        "context_only": "仅有现有测试的验证说明",
        "reason": "直接修改常规生成中的采样模块",
        "evidence_span_ids": ["s1"],
    }
    latency = f"延迟降低 {unsupported_latency} 毫秒。"
    stages = []

    def respond(self, request):
        wrapped = json.loads(request.content)["messages"][1]["content"]
        payload = json.loads(unescape(wrapped.split("\n", 1)[1].rsplit("\n", 1)[0]))
        if "source_spans" in payload:
            output = {
                **placement,
                **({"supported": False} if "candidate" in payload else {"section_id": "decode"}),
            }
        elif "event" in payload and "fields" in payload:
            assert payload["fields"] == {"performance_summary": latency}
            stages.append("numeric_repair")
            output = {"performance_summary": latency}
        elif "event" in payload:
            output = {
                "relevant": True,
                "relevance_reason": "修复采样模块加载错误。",
                "category": "kernel",
                "problem": fields["problem"],
                "mechanism": fields["optimization"],
                "evidence_level": "correctness_only",
                "performance_summary": latency,
                "limitations": [fields["effects_and_limits"]],
                "evidence_span_ids": ["s1"],
                "evidence_quotes": [],
            }
        elif "untranslated_terms" in payload:
            assert payload["needs_review"]
            if "plain_chinese_repair" in stages:
                assert set(payload["fields"]) == {"optimization"}
                stages.append("plain_chinese_retry")
                output = {"optimization": plain["optimization"]}
            else:
                assert set(payload["fields"]) == set(plain)
                stages.append("plain_chinese_repair")
                output = plain if unsupported_latency == 1 else {"problem": plain["problem"]}
        elif "draft" in payload:
            assert all(payload["draft"][field] == text for field, text in plain.items())
            output = {key: {"ok": True, "reason": "忠实于底稿"} for key in payload["draft"]}
        elif set(payload) == {"sources"}:
            output = {
                "facts": [{"fact": plain["problem"], "source_id": next(iter(payload["sources"]))}]
            }
        elif "claims" in payload:
            output = {
                key: {
                    "source_fact": "来源事实",
                    "claim_fact": "草稿事实",
                    "ok": True,
                    "source_ids": [next(iter(payload["sources"]))],
                }
                for key in payload["claims"]
            }
        elif "fields" in payload:
            output = {"title_zh": title, **fields}
        elif "entries" in payload:
            output = "采样模块修正了导入路径，避免加载时找不到对应函数。"
        else:
            assert [row["card_id"] for row in payload["cards"]] == [event.event_id]
            output = {
                "intro": "本章关注采样模块的导入错误。",
                "groups": [{"title": "修复采样模块导入", "card_ids": [event.event_id]}],
            }
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": output if isinstance(output, str) else json.dumps(output)
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            },
        )

    monkeypatch.setenv("LONGCAT_API_KEY", "offline-fixture")
    config = ModelConfig("https://fixture.invalid/v1", "LongCat-fixture", provider="longcat")
    monkeypatch.setattr(ModelConfig, "for_report", lambda backend: config)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    monkeypatch.setattr(
        ReviewAgentNode, "make_agent", lambda self, message: CompositeReviewer(profile=self.profile)
    )
    out = run_pipeline(
        fixed, DAY, tmp_path / "runs", synthetic=True, daily_report=True, max_review_rounds=1
    )

    expected_stages = ["numeric_repair", "plain_chinese_repair"]
    if unsupported_latency == 777:
        expected_stages.append("plain_chinese_retry")
    assert stages == expected_stages
    saved = json.loads((out / "cards.jsonl").read_text("utf-8"))
    assert saved["analysis"]["mechanism"] == fields["optimization"]
    assert saved["analysis"]["performance_summary"] is None
    report = out / "daily-report"
    manifest = json.loads((report / "manifest.json").read_text("utf-8"))
    assert manifest["analysis_failures"] == 0 and manifest["pending_cards"] == 1
    with ZipFile(report / "report.docx") as archive:
        word = "".join(ET.fromstring(archive.read("word/document.xml")).itertext())
    for text in (word, (report / "report.md").read_text("utf-8")):
        assert all(phrase in text for phrase in (*plain.values(), f"A1 {title}", "Decode 常规生成"))
        assert text.count("需要人工核查。") == 1
        assert "现有材料尚不足" not in text and "中文说明尚未整理完成" not in text
        assert latency not in text


def test_pending_effect_review_is_not_rewritten_as_missing_material(card):
    from sage_vllm_daily.schemas import ReviewIssue, ReviewVerdict

    passed(card)
    card.review_status, card.final_status = "escalated", "escalated"
    card.review_history = [
        ReviewVerdict(
            card_id=card.card_id,
            round=0,
            decision="escalate",
            escalate_reason="测试条件需核对",
            claim_checks=[],
            issues=[
                ReviewIssue(
                    issue_id="effect-review",
                    card_id=card.card_id,
                    field="conditions",
                    claim="实验条件尚未核实",
                    issue_type="condition_missing",
                    target="human",
                    severity="major",
                    source="rule",
                )
            ],
        )
    ]
    batch, _ = production_input(
        [card],
        DAY,
        synthetic=True,
        reader_view=True,
        plain_chinese=True,
        polish_entry=lambda _id, _material: {"effects_and_limits": "现有材料未提供测量数据。"},
    )
    (entry,) = batch.pending_cards
    assert entry.content.effects_and_limits == "现有结果与适用条件仍待核对。"
    assert entry.needs_review


@pytest.mark.parametrize("retain_source_term", [False, True])
def test_pending_source_correction_reaches_word_and_replays_without_changing_card(
    card, tmp_path, retain_source_term
):
    from sage_vllm_daily.daily_report.generation import ReplayGenerator

    passed(card, "resource_reclaim")
    card.review_status, card.final_status = "escalated", "escalated"
    card.analysis.problem = "已经转存的块先被淘汰。"
    card.evidence_items[0].text = "The CPU-held blocks outlive the blocks not held by the CPU."
    corrected = "已经转存的块保留更久，尚未转存的块先被淘汰。"
    if retain_source_term:
        card.evidence_items[0].text += " Block release uses free_blocks."
        corrected += "释放操作通过 free_blocks 执行。"
    original = card.model_dump(mode="json")

    class SourceGenerator(Generator):
        reader_view = True
        plain_chinese = True

        def polish_entry(self, _id, _material):
            return None

        def ground_pending(self, _id, fields, sources):
            assert fields["problem"] == card.analysis.problem
            assert card.evidence_items[0].text in sources
            return {"problem": corrected}

    out = export(tmp_path, [card], SourceGenerator(), legacy=False)
    assert json.loads((out / "cards.jsonl").read_text("utf-8")) == original
    assert card.model_dump(mode="json") == original
    responses = json.loads((out / "responses.json").read_text("utf-8"))
    assert responses["pending_prose"][card.card_id] == {"problem": corrected}
    replay = run_daily_report(
        tmp_path / "cards.jsonl",
        tmp_path / "replay",
        ReplayGenerator(responses),
        day=DAY,
        synthetic=True,
    )
    assert (out / "report.md").read_bytes() == (replay / "report.md").read_bytes()
    for output in (out, replay):
        with ZipFile(output / "report.docx") as archive:
            word = "".join(ET.fromstring(archive.read("word/document.xml")).itertext())
        assert corrected in word and card.analysis.problem not in word
        assert word.count("需要人工核查。") == 1


def test_body_is_plain_prose_with_paragraph_boundaries(card):
    from sage_vllm_daily.daily_report.render import escape, markdown, word_blocks

    body = '<img src="x">\n# heading\n[x](https://example.invalid) *emphasis* `code`\n\n第二段。'
    batch, _ = legacy_input([passed(card)], DAY)
    batch.cards[0]["display_content"]["body"] = body
    report = assemble(batch, Generator())
    output = markdown(report)
    assert "\n\n".join(escape(p) for p in body.split("\n\n")) in output
    assert "<img" not in output and "\n# heading" not in output
    assert report.chapters[1].groups[0].entries[0].card.content.body == body
    paragraphs = [b.text for b in word_blocks(report)]
    assert all(p in paragraphs for p in body.split("\n\n"))


def test_production_paper_has_no_execution_diagram_position(examples):
    from sage_vllm_daily.schemas import EvidenceCardV2

    paper = EvidenceCardV2.model_validate_json(
        (examples / "review/correct.json").read_text(encoding="utf-8")
    )
    paper.review_status, paper.final_status = "auto_passed", "passed"
    paper.report_section = ReportSectionAssignment(
        section_id="papers", reason="论文实体", evidence_item_ids=["excerpt"], status="confirmed"
    )
    batch, _ = legacy_input([paper], DAY, synthetic=True)
    content = adapt_cards(batch)[0].content
    assert content.chapter == "papers" and content.diagram_nodes == []


def test_v2_measurement_projection_preserves_business_facts_without_internal_ids(examples):
    from sage_vllm_daily.schemas import EvidenceCardV2

    paper = EvidenceCardV2.model_validate_json(
        (examples / "review/correct.json").read_text(encoding="utf-8")
    )
    paper.review_status, paper.final_status = "auto_passed", "passed"
    paper.report_section = ReportSectionAssignment(
        section_id="papers", reason="论文实体", evidence_item_ids=["excerpt"], status="confirmed"
    )
    original = paper.model_dump(mode="json")
    batch, _ = legacy_input([paper], DAY, synthetic=True)
    content = adapt_cards(batch)[0].content
    measurement = paper.measurements[0]
    assert "measurement_id" not in content.body and "evidence_ids" not in content.body
    assert "excerpt" not in content.body
    for key in (
        "metric",
        "unit",
        "level",
        "direction",
        "baseline",
        "optimized",
        "comparison",
        "attribution",
        "statistic",
    ):
        assert str(getattr(measurement, key)) in content.body
    for value in measurement.conditions.model_dump().values():
        assert str(value) in content.body
    for limitation in measurement.limitations + paper.limitations:
        assert limitation in content.body
    assert "基线版本：fixture-before" in content.body
    assert "候选版本：fixture-after" in content.body
    assert paper.model_dump(mode="json") == original
    assert batch.cards[0]["measurements"] == original["measurements"]


def test_measurement_projection_does_not_round_or_recalculate_ratios():
    from decimal import Decimal

    from sage_vllm_daily.daily_report.production import measurement_prose
    from sage_vllm_daily.evidence import Measurement

    measurement = Measurement(
        measurement_id="internal-measurement",
        metric="throughput",
        unit="tokens/s",
        level="end_to_end",
        direction="higher",
        comparison="reported_ratio",
        ratio_min=Decimal("1.23456789012345678900"),
        ratio_max=Decimal("2.00000000000000000001"),
        attribution="combined",
        statistic="reported range",
        conditions=dict.fromkeys(
            (
                "hardware",
                "model",
                "precision",
                "parallelism",
                "workload",
                "baseline_revision",
                "candidate_revision",
                "repetitions",
            )
        ),
        evidence_ids=["internal-evidence"],
        limitations=["Combined changes; no isolated attribution."],
    )
    text = measurement_prose([measurement])
    assert "1.23456789012345678900" in text and "2.00000000000000000001" in text
    assert "internal-measurement" not in text and "internal-evidence" not in text
    assert "combined" in text and "Combined changes; no isolated attribution." in text
    assert "硬件：未提供" in text and "基线值：未提供" in text


@pytest.mark.parametrize("pending", [False, True])
def test_known_synthetic_provenance_cannot_be_erased_by_default_flag(card, tmp_path, pending):
    passed(card)
    if pending:
        card.report_section.status = "proposed"
    source = tmp_path / "cards.jsonl"
    source.write_text(card.model_dump_json() + "\n", encoding="utf-8")
    out = run_daily_report(
        source, tmp_path / "report", Generator(), day=DAY, allow_legacy_analysis=True
    )
    for filename in ("input.json", "report.json", "manifest.json"):
        assert json.loads((out / filename).read_text(encoding="utf-8"))["synthetic"] is True
    assert "合成测试材料" in (out / "report.md").read_text(encoding="utf-8")


def test_mixed_provenance_marks_entire_report_and_real_only_stays_real(card):
    from pydantic import HttpUrl

    synthetic_card = passed(card)
    real_card = synthetic_card.model_copy(deep=True)
    real_card.event.event_id = "real-event"
    real_card.event.provenance = "github"
    real_card.event.pr_number += 1
    real_card.event.url = HttpUrl(
        f"https://github.com/{real_card.event.repository}/pull/{real_card.event.pr_number}"
    )
    batch, selection = legacy_input([real_card], DAY)
    assert batch.synthetic is False and selection.synthetic is False
    synthetic_card.report_section.status = "proposed"
    batch, selection = legacy_input([real_card, synthetic_card], DAY)
    assert batch.synthetic is True and selection.synthetic is True
    assert len(batch.cards) == 1
    assert len(selection.pending_entries) == 1


@pytest.mark.parametrize(
    "mode", ["missing", "stale", "forged", "duplicate", "unknown", "body_only"]
)
def test_strict_handoff_fails_before_generation(card, writing_client, tmp_path, mode):
    from sage_vllm_daily.operators.report.write_content import WriteReportCards

    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    cards, audit = batch["cards"], batch["writing_audit"]
    if mode in {"missing", "body_only"}:
        audit = []
        if mode == "missing":
            cards[0].report_content = None
    elif mode == "stale":
        audit[0]["input_digest"] = "0" * 64
    elif mode == "forged":
        audit[0]["semantic_review"]["checks"][0]["supported"] = False
    elif mode == "duplicate":
        audit.append(audit[0].copy())
    else:
        audit[0]["card_id"] = "unknown-card"
    generator = Generator()
    with pytest.raises(DailyReportFailed):
        export(tmp_path, cards, generator, writing_audit=audit, legacy=False)
    assert not generator.payloads
    manifest = json.loads((tmp_path / "report/manifest.json").read_text("utf-8"))
    assert manifest["status"] == "failed" and manifest["stage"] == "input"
    assert manifest["error_code"]
    assert not (tmp_path / "report/report.docx").exists()


@pytest.mark.parametrize("mixed", [True, False])
def test_writer_failure_included_as_draft_with_diagnostics_and_raw_bytes(
    card, writing_client, tmp_path, mixed
):
    from pydantic import HttpUrl

    from sage_vllm_daily.operators.report.write_content import WriteReportCards

    good = passed(card)
    failed = good.model_copy(deep=True)
    failed.event.event_id = "failed-writer-identity"
    failed.event.pr_number += 1
    failed.event.url = HttpUrl(
        f"https://github.com/{failed.event.repository}/pull/{failed.event.pr_number}"
    )
    failed.evidence_items[0].truncated = True
    batch = WriteReportCards(client=writing_client).execute(
        {"cards": ([good] if mixed else []) + [failed]}
    )
    assert batch["writing_audit"][-1]["status"] == "failed"
    original = [c.model_dump(mode="json") for c in batch["cards"]]
    out = export(tmp_path, batch["cards"], writing_audit=batch["writing_audit"], legacy=False)
    manifest = json.loads((out / "manifest.json").read_text("utf-8"))
    assert manifest["writing_failures"] == 1 and manifest["pending_cards"] == 1
    assert manifest["status"] == "partial_draft"
    assert manifest["selected_cards"] == int(mixed)
    assert (tmp_path / "cards.jsonl").read_bytes() == (out / "cards.jsonl").read_bytes()
    assert [c.model_dump(mode="json") for c in batch["cards"]] == original
    assert failed.card_id in (out / "diagnostics.json").read_text("utf-8")
    checklist = json.loads((out / "review-checklist.json").read_bytes())
    assert failed.card_id in {row["card_id"] for row in checklist}
    with ZipFile(out / "report.docx") as archive:
        text = "".join(ET.fromstring(archive.read("word/document.xml")).itertext())
        assert failed.card_id not in text and "truncated_primary_evidence" not in text
        assert "部分条目仍待复核。" in text
        assert "正文生成失败" not in text and "需要人工核查。" in text
        if mixed:
            content = batch["cards"][0].report_content
            assert content.intro in text
            assert all(content.text[s.start : s.end] in text for s in content.spans)
            assert all(label in text for label in ("问题：", "优化方法：", "效果与边界："))


def test_failed_receipt_never_reuses_existing_body(card, writing_client):
    from sage_vllm_daily.operators.report.write_content import WriteReportCards

    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    receipt = batch["writing_audit"][0]
    receipt.update(status="failed", error_code="semantic_rejected")
    delivered, selected = production_input(batch["cards"], DAY, writing_audit=[receipt])
    assert not delivered.cards
    assert selected.pending_entries[0].body is None
    assert batch["cards"][0].report_content is not None


@pytest.mark.parametrize("subject", [False, True], ids=["paper-event", "paper-subject"])
def test_polished_paper_uses_three_fields_without_pr_merge_status(card, writing_client, subject):
    from sage_vllm_daily.operators.report.write_content import WriteReportCards
    from sage_vllm_daily.schemas import EvidenceCard, PaperEvent, PaperSubject

    activity = PaperEvent(
        event_id="arxiv:2610.00001:first_submission",
        arxiv_id="2610.00001",
        version="v1",
        title="Synthetic kernel paper",
        url="https://arxiv.org/abs/2610.00001v1",
        event_type="first_submission",
        occurred_at=card.event.occurred_at,
        observed_at=card.event.observed_at,
        abstract=card.evidence_items[0].text,
        provenance="synthetic",
    )
    card.event = (
        PaperSubject(
            subject_id="arxiv:2610.00001@v1",
            arxiv_id=activity.arxiv_id,
            version=activity.version,
            title=activity.title,
            url=activity.url,
            observed_at=activity.observed_at,
            provenance="synthetic",
            activity_events=[activity],
        )
        if subject
        else activity
    )
    card.evidence_items[0].source_type = "arxiv_abstract"
    card.evidence_items[0].locator = str(activity.url)
    card.analysis.mechanism = "Key idea：复用缓冲区。\nDesign：\n1. 减少重复拷贝。"
    card = EvidenceCard.model_validate(card.model_dump(mode="json"))
    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card, "papers")]})
    assert batch["writing_audit"][0]["status"] == "written", [
        (attempt["stage"], attempt.get("validation_errors"), attempt.get("error_type"))
        for attempt in batch["writing_audit"][0]["attempts"]
    ]
    original = batch["cards"][0].model_dump(mode="json")
    delivered, _ = production_input(
        batch["cards"],
        DAY,
        writing_audit=batch["writing_audit"],
        reader_view=True,
        polish_entry=lambda _id, material: {
            "problem": material["fields"]["problem"].replace("\n", "")
        },
    )
    content = delivered.cards[0]["display_content"]
    assert content["chapter"] == "papers"
    assert all(content[key] for key in ("problem", "optimization", "effects_and_limits"))
    assert "已合入" not in content["effects_and_limits"]
    assert batch["cards"][0].model_dump(mode="json") == original


def test_adjacent_receipt_discovery_and_cli_default(card, writing_client, tmp_path):
    import argparse

    from sage_vllm_daily.daily_report.cli import add_command
    from sage_vllm_daily.operators.report.write_content import WriteReportCards

    parser = argparse.ArgumentParser()
    add_command(parser.add_subparsers(dest="command"))
    base = ["assemble-report", "--input", "cards.jsonl", "--output", "out", "--model"]
    assert not parser.parse_args(base).allow_legacy_analysis
    assert parser.parse_args(base + ["--allow-legacy-analysis"]).allow_legacy_analysis
    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    (tmp_path / "writing-audit.json").write_text(
        json.dumps(batch["writing_audit"]), encoding="utf-8"
    )
    out = export(tmp_path, batch["cards"], legacy=False)
    assert json.loads((out / "manifest.json").read_text("utf-8"))["handoff_mode"] == "strict_writer"


def test_root_review_cannot_repair_writer_failure_into_body(card, writing_client):
    from types import SimpleNamespace

    from sage_vllm_daily.operators.report.review import ReportReviewLoopOperator
    from sage_vllm_daily.operators.report.write_content import WriteReportCards
    from sage_vllm_daily.reporting import ReportProfile, compose_report
    from sage_vllm_daily.schemas import LoopGuardConfig

    card = passed(card)
    card.evidence_items[0].truncated = True
    batch = WriteReportCards(client=writing_client).execute({"cards": [card]})
    profile = ReportProfile.inference()
    batch["report_structured"] = compose_report(
        DAY, batch["cards"], synthetic=True, profile=profile
    )
    batch["snapshot"] = SimpleNamespace(collection_complete=True, collection_notes=[])

    class ForbiddenComposer:
        def revise(self, *args, **kwargs):
            raise AssertionError("Writer failure must not invoke report repair")

    result = ReportReviewLoopOperator(
        LoopGuardConfig(
            max_tokens_per_card=1000, max_tool_calls_per_card=1, max_seconds_per_card=10
        ),
        composer=ForbiddenComposer(),
        profile=profile,
    ).execute(batch)
    assert result["report_review"] == "escalated"
    assert result["report_review_reason"] == "writing_failures"
    assert not any(s.entries for s in result["report_structured"].sections)
    assert result["report_structured"].pending_entries[0].body is None
    assert result["cards"][0].final_status == "passed"


@pytest.mark.parametrize(
    "complete,expected,excluded",
    [(False, "采集不完整。", "采集完整性未确认。"), (None, "采集完整性未确认。", "采集不完整。")],
)
def test_coverage_distinguishes_incomplete_from_unknown(complete, expected, excluded):
    batch, _ = production_input([], DAY, collection_complete=complete)
    assert expected in batch.coverage_notice
    assert excluded not in batch.coverage_notice


def test_invalid_receipt_preserves_early_diagnostics(card, writing_client, tmp_path):
    from sage_vllm_daily.operators.report.write_content import WriteReportCards

    batch = WriteReportCards(client=writing_client).execute({"cards": [passed(card)]})
    batch["writing_audit"][0]["input_digest"] = "stale"
    source = tmp_path / "cards.jsonl"
    source.write_text(batch["cards"][0].model_dump_json() + "\n", encoding="utf-8")
    (tmp_path / "writing-audit.json").write_text(
        json.dumps(batch["writing_audit"]), encoding="utf-8"
    )
    generator = Generator()
    notes = ["Technical source boundary: deliberately retained in diagnostics."]
    failures = [{"event_id": "initial-failure-identity", "error_type": "TimeoutError"}]
    with pytest.raises(DailyReportFailed):
        run_daily_report(
            source,
            tmp_path / "report",
            generator,
            day=DAY,
            collection_notes=notes,
            analysis_failures=failures,
        )
    diagnostics = json.loads((tmp_path / "report/diagnostics.json").read_text("utf-8"))
    assert diagnostics["collection_notes"] == notes
    assert diagnostics["analysis_failures"] == failures
    assert diagnostics["writing_audit"] == batch["writing_audit"]
    assert diagnostics["source_input_path"] == str(source.resolve())
    assert diagnostics["selection"] is None
    assert notes[0] in (tmp_path / "report/diagnostics.md").read_text("utf-8")
    assert not generator.payloads
    assert not (tmp_path / "report/report.docx").exists()


@pytest.mark.parametrize("notice", [None, "已有的输入范围说明。"])
def test_legacy_typed_input_discloses_initial_failure_count(examples, tmp_path, notice):
    value = json.loads((examples / "daily-report/input.json").read_text("utf-8"))
    value["coverage_notice"] = notice
    # Exercise the valid legacy envelope that permits a missing notice.
    value["synthetic"] = False
    source = tmp_path / "input.json"
    source.write_text(json.dumps(value), encoding="utf-8")
    failures = [
        {"event_id": "failed-initial-private-a", "error_type": "TimeoutError"},
        {"event_id": "failed-initial-private-b", "error_type": "ValueError"},
    ]
    out = run_daily_report(source, tmp_path / "report", Generator(), analysis_failures=failures)
    manifest = json.loads((out / "manifest.json").read_text("utf-8"))
    assert manifest["status"] == "partial_draft"
    assert manifest["analysis_failures"] == 2
    md = (out / "report.md").read_text("utf-8")
    with ZipFile(out / "report.docx") as archive:
        word = "".join(ET.fromstring(archive.read("word/document.xml")).itertext())
    for text in (md, word):
        assert "初始分析失败 2 项" in text
        if notice:
            assert notice in text
        for failure in failures:
            assert failure["event_id"] not in text
            assert failure["error_type"] not in text
    diagnostics = json.loads((out / "diagnostics.json").read_text("utf-8"))
    assert diagnostics["analysis_failures"] == failures


@pytest.mark.parametrize("pending", [False, True])
def test_complete_collection_keeps_scope_notes_only_in_diagnostics(
    card, writing_client, tmp_path, pending
):
    from sage_vllm_daily.operators.report.write_content import WriteReportCards

    passed(card)
    if pending:
        card.report_section.status = "proposed"
    written = WriteReportCards(client=writing_client).execute({"cards": [card]})
    original = written["cards"][0].model_dump(mode="json")
    source = tmp_path / "cards.jsonl"
    source.write_text(written["cards"][0].model_dump_json() + "\n", encoding="utf-8")
    notes = ["仅覆盖指定的历史PR样本，不代表当日全量更新。", "取材时间与报告日期以归档快照为准。"]
    out = run_daily_report(
        source,
        tmp_path / "report",
        Generator(),
        day=DAY,
        writing_audit=written["writing_audit"],
        collection_complete=True,
        collection_notes=notes,
    )
    report = json.loads((out / "report.json").read_text("utf-8"))
    md = (out / "report.md").read_text("utf-8")
    with ZipFile(out / "report.docx") as archive:
        word = "".join(ET.fromstring(archive.read("word/document.xml")).itertext())
    assert json.loads((out / "diagnostics.json").read_text("utf-8"))["collection_notes"] == notes
    for note in notes:
        assert note not in (report["coverage_notice"] or "") and note not in md and note not in word
    assert written["cards"][0].model_dump(mode="json") == original
    entries = [
        entry
        for chapter in report["chapters"]
        for group in chapter["groups"]
        for entry in group["entries"]
    ]
    assert len(entries) == 1 and entries[0]["card"].get("needs_review", False) == pending


def test_body_selection_changes_body_membership_not_candidate_coverage(
    card, tmp_path, writing_client
):
    from pydantic import HttpUrl

    from sage_vllm_daily.operators.report.write_content import WriteReportCards

    cards = []
    dispositions = ["include", "merge", "supplement", "ledger"]
    for offset, action in enumerate(dispositions):
        clone = passed(card.model_copy(deep=True))
        clone.event.event_id = action
        clone.event.pr_number += offset
        clone.event.url = HttpUrl(
            f"https://github.com/{clone.event.repository}/pull/{clone.event.pr_number}"
        )
        cards.append(clone)
    batch = WriteReportCards(client=writing_client).execute({"cards": cards})
    assert all(row["status"] == "written" for row in batch["writing_audit"])
    source = tmp_path / "cards.jsonl"
    source.write_text("".join(c.model_dump_json() + "\n" for c in batch["cards"]), encoding="utf-8")
    candidates = [
        {
            "repository": c.event.repository,
            "pr_number": c.event.pr_number,
            "title": c.event.title,
            "event_id": c.card_id,
        }
        for c in cards
    ]

    class BodyGenerator(Generator):
        def judge_body(self, phase, payload):
            if phase == "body-evidence":
                return {
                    "decisions": [
                        {
                            "id": row["id"],
                            "action": "consider",
                            "reason": "已有运行行为证据。",
                            "claim": "在调度场景下限制待加载的请求数，测试验证了分配边界。",
                            "evidence": [row["evidence"][0]["id"]],
                        }
                        for row in payload
                    ]
                }
            assert {row["id"] for row in payload["catalog"]} == set(dispositions)
            return {
                "decisions": [
                    {
                        "id": card_id,
                        "action": card_id,
                        "reason": "正文取舍。",
                        "target": "include" if card_id == "merge" else "",
                    }
                    for card_id in payload["decide_ids"]
                ]
            }

    generator = BodyGenerator()
    output = run_daily_report(
        source,
        tmp_path / "selected-report",
        generator,
        day=DAY,
        synthetic=True,
        writing_audit=batch["writing_audit"],
        pr_candidates=candidates,
        select_report_body=True,
    )
    report = json.loads((output / "report.json").read_text("utf-8"))
    assert report["numbers"].keys() == {"include", "supplement"}
    entries = [
        entry
        for chapter in report["chapters"]
        for group in chapter["groups"]
        for entry in group["entries"]
    ]
    entries_by_card = {entry["card"]["card_id"]: entry["card"] for entry in entries}
    assert len(entries_by_card["include"]["content"]["source_links"]) == 2
    assert entries_by_card["supplement"]["needs_review"]
    outcomes = json.loads((output / "candidate-outcomes.json").read_text("utf-8"))
    assert [row["body_disposition"] for row in outcomes] == dispositions
    assert [row["status"] for row in outcomes] == ["included", "excluded", "pending", "excluded"]
    assert outcomes[1]["body_target_card_id"] == "include"
    plan = json.loads((output / "body-selection.json").read_text("utf-8"))
    cited = next(row for row in plan["decisions"] if row["id"] == "include")["evidence"][0]
    evidence = next(
        item.text for item in cards[0].evidence_items if item.item_id == cited["source_id"]
    )
    assert evidence[cited["start"] : cited["end"]] == cited["text"]
