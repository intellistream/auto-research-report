"""Current titles, explicit taxonomy upgrades and one verified diagram location.

All sources/responses are synthetic. These checks make no semantic-quality claim.
"""

import copy
import json
from collections import Counter
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
import test_card_report_content as content_fixtures
import test_production_writer as writer_fixtures
from test_production_daily_report import Generator, passed

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.agents.section import SectionClassifier, _Approval, _Proposal
from sage_vllm_daily.contracts.daily_report import DailyReport, DailyReportInput, ReportContent
from sage_vllm_daily.contracts.report_sections import (
    SECTION_POLICY_REVISION,
    ReportSectionAssignment,
    SectionVerification,
    classification_rules,
    section_input_digest,
    valid_section_verification,
)
from sage_vllm_daily.daily_report.adapter import adapt_cards
from sage_vllm_daily.daily_report.assembly import CHAPTERS, ReportCheckFailed, assemble
from sage_vllm_daily.daily_report.generation import ModelGenerator, ReplayGenerator
from sage_vllm_daily.daily_report.production import production_input
from sage_vllm_daily.daily_report.render import markdown
from sage_vllm_daily.daily_report.titles import TITLE_UNAVAILABLE, finalize_title, prepare_batch
from sage_vllm_daily.operators.report.write_content import WriteReportCards
from sage_vllm_daily.orchestration.daily_report import run_daily_report
from sage_vllm_daily.reporting import ReportProfile, compose_report

card = content_fixtures.card
writing_client = writer_fixtures.writing_client
DAY = date(2026, 10, 24)


def content(title="Fix streaming response", **changes):
    return ReportContent.model_validate(
        {
            "chapter": "output_return",
            "title_zh": title,
            "problem": "流式响应发生重复通知。",
            "optimization": "合并同轮通知。",
            "effects_and_limits": "仅为合成测试，未报告性能测量。",
            "source_links": [{"label": "合成来源", "url": "https://example.invalid/source"}],
            "diagram_nodes": ["output_return"],
            **changes,
        }
    )


@pytest.mark.parametrize("title", ["修复流式响应通知", "复用 KV 缓存"])
def test_valid_chinese_is_used_without_a_title_model(title):
    def forbidden(*args):
        pytest.fail("a completed Chinese title must be reused")

    result = finalize_title(content(title), "one", "English original", forbidden)
    assert result.title_zh == title and result.original_title == "English original"
    assert result.title_status == "reused" and result.title_error is None


@pytest.mark.parametrize(
    "reply",
    [
        None,
        {"title_zh": "Still English"},
        {"title_zh": "提高吞吐99倍"},
        {"title_zh": "中文标题", "body": "不应重写"},
    ],
)
def test_failed_title_is_never_an_english_success(reply):
    before = content()
    result = finalize_title(before, "one", polish_title=lambda *args: reply)
    assert result.title_zh == TITLE_UNAVAILABLE
    assert result.title_status == "failed" and result.title_error
    assert result.original_title == before.title_zh
    assert result.problem == before.problem and result.optimization == before.optimization
    assert finalize_title(result, "one").title_status == "failed"


def test_exception_is_safe_and_original_title_is_independent():
    def fail(*args):
        raise RuntimeError("private model response")

    result = finalize_title(content(), "one", polish_title=fail)
    assert result.title_error == "title_generation_failed"
    assert "private" not in result.model_dump_json()


@pytest.mark.parametrize("reject", [False, True])
def test_title_only_reuses_generator_validation_and_review_without_body_rewrite(reject):
    calls = []

    class Model(ModelGenerator):
        def _generate(self, prompt, payload, identity, **kwargs):
            calls.append((prompt, payload, kwargs))
            if prompt == "prose_review":
                assert payload["draft"].keys() == {"title_zh"}
                return json.dumps({"title_zh": {"ok": not reject, "reason": "合成核对"}})
            assert payload["title_only"]
            return json.dumps({"title_zh": "合并流式响应通知"})

    model = Model(None)
    result = finalize_title(content(), "one", polish_title=model.polish_title)
    assert len(calls) == 2
    assert result.title_status == ("failed" if reject else "generated")
    assert result.problem == content().problem
    assert calls[-1][2]["role"] == "review"


@pytest.mark.parametrize("mode", ["none", "partial", "rejected_title", "existing_chinese"])
def test_strict_handoff_completes_only_missing_title_and_preserves_card(card, writing_client, mode):
    passed(card, "output_return")
    card.event.title = (
        "已有合格中文标题" if mode == "existing_chinese" else "Fix streaming response"
    )
    written = WriteReportCards(client=writing_client).execute({"cards": [card]})
    source = written["cards"][0]
    original = source.model_dump(mode="json")
    seen = []

    def prose(card_id, material):
        if mode == "none":
            return None
        return {
            "problem": material["fields"]["problem"].replace("\n", " "),
            **({"title_zh": "Rewrite English"} if mode == "rejected_title" else {}),
        }

    def title(card_id, material):
        seen.append(material)
        assert material["title_only"]
        return {"title_zh": "修复流式响应"}

    class PartialModel(ModelGenerator):
        def _generate(self, prompt, payload, identity, **kwargs):
            if prompt == "prose_review":
                return json.dumps(
                    {key: {"ok": True, "reason": "合成核对"} for key in payload["draft"]}
                )
            return json.dumps(
                {
                    "title_zh": "Rejected English title",
                    **{key: value.replace("\n", " ") for key, value in payload["fields"].items()},
                }
            )

    polish = PartialModel(None).polish_entry if mode == "rejected_title" else prose
    batch, _ = production_input(
        written["cards"],
        DAY,
        writing_audit=written["writing_audit"],
        polish_entry=polish,
        polish_title=title,
        reader_view=True,
    )
    result = adapt_cards(batch)[0].content
    assert result.title_zh == ("已有合格中文标题" if mode == "existing_chinese" else "修复流式响应")
    assert len(seen) == (0 if mode == "existing_chinese" else 1)
    assert result.diagram_nodes == ["output_return"]
    assert source.model_dump(mode="json") == original


def test_legacy_body_mode_uses_title_only_without_touching_body(card):
    card.event.title = "Fix response delivery"
    passed(card, "output_return")
    original = card.model_dump()
    batch, _ = production_input(
        [card],
        DAY,
        allow_legacy_analysis=True,
        polish_title=lambda *args: {"title_zh": "修复响应交付"},
    )
    display = adapt_cards(batch)[0].content
    assert display.title_zh == "修复响应交付" and display.body is not None
    assert card.model_dump() == original


@pytest.mark.parametrize("section", ["output_return", "resource_reclaim"])
def test_inventory_and_standalone_use_one_new_location(card, writing_client, tmp_path, section):
    card.event.title = "Change delivery and cleanup"
    passed(card, section)
    written = WriteReportCards(client=writing_client).execute({"cards": [card]})
    candidate = {
        "repository": card.event.repository,
        "pr_number": card.event.pr_number,
        "title": card.event.title,
        "event_id": card.card_id,
    }
    pending = {
        **candidate,
        "pr_number": card.event.pr_number + 1,
        "title": "Fix unknown pending response",
        "event_id": "pending-source",
    }
    for inventory in (None, [candidate, pending]):
        generator = Generator()
        source = tmp_path / ("inventory.jsonl" if inventory else "standalone.jsonl")
        source.write_text(written["cards"][0].model_dump_json() + "\n", encoding="utf-8")
        out = run_daily_report(
            source,
            tmp_path / ("inventory" if inventory else "standalone"),
            generator,
            day=DAY,
            writing_audit=written["writing_audit"],
            pr_candidates=inventory,
        )
        report = DailyReport.model_validate_json((out / "report.json").read_text(encoding="utf-8"))
        entries = [e for ch in report.chapters for g in ch.groups for e in g.entries]
        confirmed = next(e for e in entries if not e.card.needs_review)
        counts = Counter(number for values in report.diagram_numbers.values() for number in values)
        assert counts == {confirmed.number: 1}
        assert report.diagram_numbers[section] == [confirmed.number]
        assert all(not e.card.content.diagram_nodes for e in entries if e.card.needs_review)
        assert all(e.card.content.title_status in {"generated", "reused"} for e in entries)
        md = (out / "report.md").read_text(encoding="utf-8")
        with ZipFile(out / "report.docx") as archive:
            text = "".join(ET.fromstring(archive.read("word/document.xml")).itertext())
        for e in entries:
            assert e.card.content.title_zh in md and e.card.content.title_zh in text
            assert e.card.content.original_title != e.card.content.title_zh
        assert "九 输出返回与状态更新" in md and "十 资源回收与缓存保留" in md and "十一 论文" in md
        summary_titles = {row["title"] for row in generator.payloads if "chapter" in row}
        assert summary_titles == {
            e.card.content.title_zh for e in entries if not e.card.needs_review
        }
        title_audit = json.loads((out / "titles.json").read_text(encoding="utf-8"))
        assert len(title_audit) == len(entries) and all(
            row["status"] == "generated" for row in title_audit
        )


def test_title_failure_stays_partial_even_when_inventory_is_fully_included(
    card, writing_client, tmp_path
):
    passed(card)
    card.event.title = "Fix response"
    written = WriteReportCards(client=writing_client).execute({"cards": [card]})
    source = tmp_path / "cards.jsonl"
    source.write_text(written["cards"][0].model_dump_json() + "\n", encoding="utf-8")

    class NoTitle(Generator):
        def polish_title(self, *args):
            return None

    out = run_daily_report(
        source,
        tmp_path / "report",
        NoTitle(),
        day=DAY,
        writing_audit=written["writing_audit"],
        pr_candidates=[
            {
                "repository": card.event.repository,
                "pr_number": card.event.pr_number,
                "title": card.event.title,
                "event_id": card.card_id,
            }
        ],
    )
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["candidate_coverage"]["included"] == 1
    assert manifest["title_failures"] == 1 and manifest["status"] == "partial_draft"
    assert manifest["checks"]["chinese_titles"] == "incomplete"
    assert TITLE_UNAVAILABLE in (out / "report.md").read_text(encoding="utf-8")
    assert written["cards"][0].final_status == "passed"


def legacy_assignment(card):
    return ReportSectionAssignment(
        taxonomy_version="inference-v1",
        section_id="output_reclamation",
        reason="历史合并分类",
        evidence_item_ids=["body"],
        status="confirmed",
    )


def test_old_combined_card_is_readable_but_never_implicitly_upgraded(card):
    passed(card)
    card.report_section = legacy_assignment(card)
    card.report_section.verification = SectionVerification(
        policy_revision="stage-role-v4",
        model="old",
        input_digest=section_input_digest(card, card.report_section),
    )
    before = card.model_dump()
    assert valid_section_verification(card)
    historical = compose_report(
        DAY,
        [card],
        synthetic=True,
        profile=ReportProfile.inference(taxonomy_version="inference-v1"),
    )
    assert any(s.key == "output_reclamation" and s.entries for s in historical.sections)
    current = compose_report(DAY, [card], synthetic=True, profile=ReportProfile.inference())
    assert not any(s.entries for s in current.sections)
    assert "升级" in "".join(current.pending_entries[0].unresolved)
    assert card.model_dump() == before
    with pytest.raises(ValueError, match="taxonomy"):
        ReportSectionAssignment(
            section_id="output_reclamation", reason="fake", evidence_item_ids=["body"]
        )


@pytest.mark.parametrize(
    "section,supported",
    [("output_return", True), ("resource_reclaim", True), (None, False), ("output_return", False)],
)
def test_explicit_upstream_upgrade_reproposes_and_checks_new_evidence(card, section, supported):
    passed(card)
    card.report_section = legacy_assignment(card)
    before = card.model_dump()
    calls = []

    class Upgrade(SectionClassifier):
        def _run(self, payload, *, verify=False):
            calls.append(copy.deepcopy(payload))
            span = payload["source_spans"][0]["span_id"]
            common = dict(
                primary_change="合成主要职责",
                primary_span_id=span if section else None,
                context_only="无",
                reason="合成来源依据",
                evidence_span_ids=[span] if section else [],
            )
            if verify:
                assert payload["candidate"]["section_id"] == section
                return _Approval(supported=supported, **common)
            assert "candidate" not in payload
            return _Proposal(section_id=section, **common)

    result = Upgrade(SimpleNamespace(model="offline"), budget=Budget(card.card_id)).verify(card)
    assert len(calls) == (1 if section is None else 2)
    assert result.report_section.taxonomy_version == "inference-v2"
    assert result.report_section.previous_assignment == before["report_section"]
    assert valid_section_verification(result) == supported
    assert result.report_content == card.report_content and result.analysis == card.analysis
    assert result.final_status == card.final_status and card.model_dump() == before
    if supported:
        assert result.report_section.verification.policy_revision == SECTION_POLICY_REVISION


def test_legacy_display_input_and_report_read_without_fabricated_current_placement():
    value = json.loads(Path("examples/daily-report/input.json").read_text(encoding="utf-8"))
    value["schema_version"] = "daily-report-input/0.1"
    for raw in value["cards"]:
        if raw["report_content"]["chapter"] in {"output_return", "resource_reclaim"}:
            raw["report_content"]["chapter"] = "output"
    old = DailyReportInput.model_validate(value)
    assert any(c.content.chapter == "output" for c in adapt_cards(old))
    with pytest.raises(ReportCheckFailed, match="legacy_section_upgrade_required"):
        prepare_batch(old)
    value["cards"] = [raw for raw in value["cards"] if raw["report_content"]["chapter"] != "output"]
    unchanged = prepare_batch(DailyReportInput.model_validate(value))
    assert unchanged.schema_version == "daily-report-input/0.2"
    assert all(
        c.content.diagram_nodes == ([] if c.source_type == "paper" else [c.content.chapter])
        for c in adapt_cards(unchanged)
    )
    replies = json.loads(Path("examples/daily-report/responses.json").read_text(encoding="utf-8"))
    report = assemble(unchanged, ReplayGenerator(replies))
    historical = report.model_dump(mode="json")
    historical["schema_version"] = "daily-report/0.3"
    historical["chapters"] = historical["chapters"][:6] + [
        {"key": "output", "title": "九 输出返回与资源回收", "intro": "", "groups": []},
        {**historical["chapters"][-1], "title": "十 论文"},
    ]
    assert "## 十 论文" in markdown(DailyReport.model_validate(historical))


def test_rules_and_order_bind_to_the_two_primary_responsibilities():
    rules = classification_rules()
    assert "按主要改动职责单选" in rules and "证据不足返回null" in rules
    assert list(CHAPTERS)[-3:] == ["output_return", "resource_reclaim", "papers"]
    assert "输出流式返回及请求结束释放归output_reclamation" not in rules


def test_current_schema_snapshot_matches_source():
    assert (
        json.loads(Path("schemas/report-section-v2.schema.json").read_text(encoding="utf-8"))
        == ReportSectionAssignment.model_json_schema()
    )


def test_updating_old_id_and_version_cannot_reuse_a_historical_receipt(card):
    passed(card)
    card.report_section = legacy_assignment(card)
    card.report_section.verification = SectionVerification(
        policy_revision="stage-role-v4",
        model="old",
        input_digest=section_input_digest(card, card.report_section),
    )
    card.report_section.taxonomy_version = "inference-v2"
    card.report_section.section_id = "output_return"
    assert not valid_section_verification(card)
    report = compose_report(DAY, [card], synthetic=True, profile=ReportProfile.inference())
    assert report.pending_entries and not any(section.entries for section in report.sections)


def test_typed_display_projection_cannot_disguise_legacy_source_classification():
    value = json.loads(Path("examples/daily-report/input.json").read_text(encoding="utf-8"))
    raw = next(raw for raw in value["cards"] if raw["report_content"]["chapter"] == "output_return")
    raw["report_section"] = {
        "taxonomy_version": "inference-v1",
        "section_id": "output_reclamation",
        "status": "confirmed",
    }
    batch = DailyReportInput.model_validate(value)
    with pytest.raises(ValueError, match="current confirmed"):
        adapt_cards(batch)
    with pytest.raises(ReportCheckFailed, match="legacy_section_upgrade_required"):
        prepare_batch(batch)


@pytest.mark.parametrize("success", [True, False])
def test_independent_typed_input_translates_titles_and_replays_exactly(tmp_path, success):
    value = json.loads(Path("examples/daily-report/input.json").read_text(encoding="utf-8"))
    raw = next(raw for raw in value["cards"] if raw.get("event", {}).get("event_id") == "o-1")
    raw["event"]["title"] = "Fix streaming delivery"
    raw["report_content"]["title_zh"] = "Fix streaming delivery"
    raw["report_content"].pop("title_status")
    raw["report_content"].pop("original_title")
    source = tmp_path / "input.json"
    source.write_text(json.dumps(value), encoding="utf-8")
    original_bytes = source.read_bytes()

    class TitleModel(Generator):
        def polish_title(self, *args):
            return {"title_zh": "修复流式交付"} if success else None

    out = run_daily_report(source, tmp_path / "first", TitleModel())
    normalized = json.loads((out / "normalized-cards.json").read_text(encoding="utf-8"))
    projected = next(row["content"] for row in normalized if row["card_id"] == "o-1")
    assert projected["original_title"] == "Fix streaming delivery"
    assert projected["title_status"] == ("generated" if success else "failed")
    assert projected["optimization"] == raw["report_content"]["optimization"]
    assert source.read_bytes() == original_bytes
    if success:
        replay = ReplayGenerator(json.loads((out / "responses.json").read_text(encoding="utf-8")))
        second = run_daily_report(source, tmp_path / "second", replay)
        assert (out / "report.json").read_bytes() == (second / "report.json").read_bytes()
        assert (out / "report.md").read_bytes() == (second / "report.md").read_bytes()
    else:
        assert (
            json.loads((out / "manifest.json").read_text(encoding="utf-8"))["title_failures"] == 1
        )
