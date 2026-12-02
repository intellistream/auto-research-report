"""Exercise routing after real report input validation and card selection, offline."""

import copy
import html
import json
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from sage_vllm_daily.agents.harness import LLMResponse, Trace
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.daily_report import GroupReply
from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.daily_report.model_routing import HybridModelGenerator
from sage_vllm_daily.orchestration.daily_report import run_daily_report
from sage_vllm_daily.schemas import Analysis, EvidenceCard, EvidenceItem

ROOT = Path(__file__).resolve().parents[1]
DAY = date(2026, 10, 24)
SUMMARY = "合成离线验证：正文保留交付材料中的问题、改动与适用边界，不代表真实性能结论。"


class OfflineClient:
    def __init__(self, *, deep=False):
        self.config = replace(
            ModelConfig.for_report("opencode-go"),
            model="kimi-k3.1-pro" if deep else "deepseek-v4.1-flash",
            thinking=deep,
        )
        self.trace = Trace()
        self.calls = []

    def complete(self, role, messages, budget, **kwargs):
        self.calls.append(copy.deepcopy(messages))
        if "selection_limit" in messages[-1]["content"]:
            wrapped = messages[-1]["content"]
            payload = json.loads(html.unescape(wrapped.split("\n", 1)[1].rsplit("\n", 1)[0]))
            content = json.dumps(
                {
                    "selected": [
                        {"subject_id": row["subject_id"], "reason": "已入正文且需要解释适用边界。"}
                        for row in payload["candidates"][: payload["selection_limit"]]
                    ]
                }
            )
        else:
            content = SUMMARY
        return LLMResponse({"role": "assistant", "content": content}, len(self.calls) - 1)


class OfflineReportGenerator:
    """Keep report/export contracts real; only model responses are deterministic."""

    def __init__(self):
        self.flash = OfflineClient()
        self.deep = OfflineClient(deep=True)
        self.router = HybridModelGenerator(self.flash, self.deep)
        self.prepared_inputs = None

    @property
    def priority_plan(self):
        return self.router.priority_plan

    @property
    def routes(self):
        return self.router.routes

    def prepare(self, cards):
        self.prepared_inputs = copy.deepcopy(cards)
        return self.router.prepare(cards)

    def group(self, chapter, cards):
        return GroupReply(
            intro="本节汇总已交付材料中的改动与适用范围。",
            groups=[]
            if chapter == "papers"
            else [
                {"title": "合成离线组稿验证", "card_ids": [card["card_id"] for card in cards]},
            ],
        )

    def summarize(self, entries):
        return self.router._generate(
            "summary_day",
            {"entries": entries},
            "daily-summary:compatibility",
            require_json=False,
        )


def raw_card(event, analysis):
    card = EvidenceCard(
        event=event,
        analysis=Analysis.model_validate(analysis),
        analysis_source="fixture",
        evidence_items=[
            EvidenceItem(
                item_id="body",
                source_type="pr_body",
                locator=str(event.url),
                text=event.body,
                retrieved_at=event.observed_at,
                retrieved_round=0,
            )
        ],
        final_status="passed",
        review_status="auto_passed",
        report_section=ReportSectionAssignment(
            section_id="request_scheduling",
            reason="合成离线测试定位。",
            evidence_item_ids=["body"],
            status="confirmed",
        ),
    )
    return card


@pytest.fixture
def legacy_card(snapshot, annotation):
    event = next(event for event in snapshot.events if event.event_id == "synthetic-kernel-1")
    return raw_card(event.model_copy(deep=True), annotation)


def run_cards(tmp_path, cards):
    source = tmp_path / "cards.jsonl"
    source.write_text("".join(card.model_dump_json() + "\n" for card in cards), encoding="utf-8")
    original_bytes = source.read_bytes()
    generator = OfflineReportGenerator()
    output = run_daily_report(
        source,
        tmp_path / "report",
        generator,
        day=DAY,
        synthetic=True,
        allow_legacy_analysis=True,
    )
    assert (output / "cards.jsonl").read_bytes() == original_bytes
    assert (output / "report.md").is_file()
    assert (output / "report.docx").is_file()
    assert json.loads((output / "manifest.json").read_bytes())["status"] != "failed"
    return generator, output


def test_typed_json_prepares_summary_only_and_reaches_kimi(tmp_path):
    generator = OfflineReportGenerator()
    output = run_daily_report(
        ROOT / "examples/daily-report/input.json",
        tmp_path / "typed-report",
        generator,
    )
    assert generator.prepared_inputs == []
    assert generator.priority_plan["status"] == "selected"
    assert generator.priority_plan["selected"] == []
    assert generator.flash.calls == []
    assert len(generator.deep.calls) == 1
    assert generator.routes[-1]["reason"] == "global_summary"
    assert (output / "report.md").is_file()
    assert (output / "report.docx").is_file()
    assert json.loads((output / "manifest.json").read_bytes())["status"] != "failed"


def test_legacy_raw_event_keeps_its_valid_card_identity(tmp_path, legacy_card):
    assert "subject_id" not in legacy_card.model_dump()["event"]
    generator, output = run_cards(tmp_path, [legacy_card])
    assert len(generator.prepared_inputs) == 1
    assert generator.prepared_inputs[0] == legacy_card.model_dump(mode="json")
    selected = generator.priority_plan["selected"]
    assert [row["subject_id"] for row in selected] == [legacy_card.card_id]
    routed = generator.router._request_client(
        "reader_entry",
        {},
        "reader-entry:" + legacy_card.card_id + ":draft",
        "research",
    )
    assert routed.client is generator.deep
    assert (
        json.loads((output / "input.json").read_bytes())["cards"][0]["card_id"]
        == legacy_card.card_id
    )


def test_excluded_cards_do_not_consume_priority_slots_or_the_candidate_limit(
    tmp_path,
    legacy_card,
    snapshot,
    examples,
):
    analyses = json.loads((examples / "annotations.json").read_text(encoding="utf-8"))
    doc_event = next(event for event in snapshot.events if event.event_id == "synthetic-doc-3")
    excluded = []
    for index in range(65):
        event = type(doc_event).model_validate(
            {
                **doc_event.model_dump(mode="json"),
                "event_id": f"excluded-doc-{index}",
                "pr_number": index + 100,
                "url": f"https://example.invalid/synthetic/vllm/{index + 100}",
            }
        )
        excluded.append(raw_card(event, analyses["synthetic-doc-3"]))
    generator, output = run_cards(tmp_path, [*excluded, legacy_card])
    assert len(generator.prepared_inputs) == 1
    assert generator.prepared_inputs[0]["event"]["event_id"] == legacy_card.card_id
    assert generator.priority_plan["candidates"] == 1
    assert [row["subject_id"] for row in generator.priority_plan["selected"]] == [
        legacy_card.card_id
    ]
    assert len(generator.flash.calls) == 1
    selection_text = generator.flash.calls[0][-1]["content"]
    assert "excluded-doc-" not in selection_text
    assert len((output / "cards.jsonl").read_text(encoding="utf-8").splitlines()) == 66
    report_input = json.loads((output / "input.json").read_bytes())
    assert [card["card_id"] for card in report_input["cards"]] == [legacy_card.card_id]
