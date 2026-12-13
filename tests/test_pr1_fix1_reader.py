"""Quantity, receipt, whole-block and current-inventory acceptance regressions."""

import copy
import hashlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
import test_coverage_arxiv_announcements as paper_fixtures
import test_reader_publication as fixtures
from pydantic import HttpUrl
from test_pr1_fix1_scheduler import ROOT, gate, read
from test_pr1_fix1_scheduler import native_run as native_run_fixture
from test_production_daily_report import DAY
from test_reader_projection_nonblocking import seal

from sage_vllm_daily.contracts.paper_screening import delivery_result, disposition_table
from sage_vllm_daily.contracts.reader_sources import select_paper_reader_blocks
from sage_vllm_daily.daily_report.checkpoint_assembly import assemble_from_checkpoint
from sage_vllm_daily.daily_report.draft_delivery import require_written_drafts
from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader import (
    _paper_reader_sources,
    compress_reader_candidate,
    reader_field_assessment,
    reader_source_hash,
)
from sage_vllm_daily.orchestration.daily_report import run_daily_report
from sage_vllm_daily.schemas import EvidenceItem

card, pipeline = fixtures.card, fixtures.pipeline
native_run = native_run_fixture


@pytest.mark.parametrize(
    "text",
    [
        "整体吞吐提升了三倍。",
        "整体吞吐提升了 3 倍。",
        "启用外部缓存的八卡测试可以复用已有缓存块。",
        "启用外部缓存的 8 卡测试可以复用已有缓存块。",
        "接收端在二百毫秒内复用已有缓存块。",
        "接收端在 200 毫秒内复用已有缓存块。",
        "整体吞吐提升了百分之三十。",
        "整体吞吐提升了 30%。",
    ],
)
def test_unsupported_chinese_and_arabic_quantities_are_equal_hard_risks(text):
    result = reader_field_assessment("effects_and_limits", text, fixtures.SOURCES.values())
    assert result["content_usable"] and result["fact_risks"]


@pytest.mark.parametrize(
    "text,source",
    [
        ("整体吞吐变为原来的三倍。", "Throughput becomes 3x the original throughput."),
        ("整体吞吐变为原来的 3 倍。", "Throughput becomes 3x the original throughput."),
        ("启用外部缓存的八卡测试可以复用缓存块。", "On 8 GPUs, external cache reuses blocks."),
        ("启用外部缓存的 8 卡测试可以复用缓存块。", "On 8 GPUs, external cache reuses blocks."),
        ("接收端在零点二秒内复用缓存块。", "Reuse takes 200 ms."),
        ("接收端在 0.2 秒内复用缓存块。", "Reuse takes 200 ms."),
        ("在二点五万词元上测试缓存复用。", "Tested with 25k tokens."),
        ("吞吐提升了百分之三十。", "Throughput improved by 30%."),
        ("吞吐提升了三成。", "Throughput improved by 30%."),
        ("接收端耗时约 1.2 毫秒，仍受网络条件限制。", "The measured latency is 1.234 ms."),
        ("第二步继续复用已有缓存块。", fixtures.SOURCES["body"]),
        ("第 2 步继续复用已有缓存块。", fixtures.SOURCES["body"]),
    ],
)
def test_supported_quantity_conversion_rounding_and_nonmeasurement_labels(text, source):
    assert not reader_field_assessment("effects_and_limits", text, [source])["fact_risks"]


@pytest.mark.parametrize("text", ["接收端耗时二百秒。", "接收端耗时 200 秒。"])
def test_equal_literals_do_not_hide_wrong_measurement_units(text):
    assert reader_field_assessment("effects_and_limits", text, ["Measured latency is 200 ms."])[
        "fact_risks"
    ]


@pytest.mark.parametrize("diagnostic", ["fact_conflict", "number_mismatch", "overclaim"])
def test_confirmed_current_conflicts_do_not_count_written_in_run_resume_or_assembly(
    pipeline, tmp_path, diagnostic
):
    source, archive, cards, generator = pipeline(20)
    for current in cards:
        current.event.provenance = "github"
        current.event.url = HttpUrl(
            f"https://github.com/{current.event.repository}/pull/{current.event.pr_number}"
        )
    source.write_text(
        "".join(current.model_dump_json() + "\n" for current in cards), encoding="utf-8"
    )
    inventory_path = source.with_name("pr-inventory.json")
    inventory = read(inventory_path)
    inventory["cards_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    inventory_path.write_text(json.dumps(inventory), encoding="utf-8")
    bad = cards[-1].card_id

    class Conflict(generator):
        def audit_reader_entry(self, card_id, fields, sources):
            final, receipt = super().audit_reader_entry(card_id, fields, sources)
            if card_id == bad:
                receipt["status"] = "needs_revision"
                receipt["fields"]["effects_and_limits"].update(
                    ok=False, diagnostic_code=diagnostic, note="设备、方向或数字与来源矛盾"
                )
            return final, receipt

    first = run_daily_report(
        source,
        tmp_path / "first",
        Conflict(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
    )
    second = run_daily_report(
        source,
        tmp_path / "resume",
        Conflict(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
        reader_checkpoint=first,
    )
    assembled = assemble_from_checkpoint(first, tmp_path / "assembled", day=DAY)
    for output in (first, second, assembled):
        manifest, report = read(output / "manifest.json"), read(output / "report.json")
        assert manifest["written_cards"] == 19 and manifest["expected_cards"] == 20
        assert bad not in report["numbers"]
        assert bad not in manifest["automation_readiness"]["written_item_ids"]
        assert bad in {row["card_id"] for row in manifest["review_checklist"]}
        assert read(output / "reader-entries.json")[bad]["fields"] == fixtures.FIELDS_VALUE


@pytest.mark.parametrize(
    "text",
    [
        "需要修改 core/worker/sample.py 中的缓存逻辑。",
        "原始错误为 ImportError: missing symbol。",
        "原始错误为 ImportError('missing symbol')。",
        "Traceback (most recent call last): 缓存初始化失败。",
    ],
)
def test_paths_and_raw_errors_are_hard_in_both_writers_and_all_exports(pipeline, tmp_path, text):
    fields = {**fixtures.FIELDS_VALUE, "optimization": text}
    sources = {"body": fixtures.SOURCES["body"] + " " + text}
    assessment = reader_field_assessment("optimization", text, sources.values())
    assert assessment["fact_risks"]

    class Offline(ModelGenerator):
        def __init__(self):
            self.fallbacks = []

        def _generate(self, *args, **kwargs):
            return json.dumps(fields)

        def _fact_check(self, identity, claims, *args, **kwargs):
            return set(claims)

    for method in ("draft_reader_entry", "write_reader_entry"):
        result = getattr(Offline(), method)("subject", sources)
        assert "optimization" not in result
    source, archive, cards, generator = pipeline(2)
    bad = cards[-1].card_id

    class Writer(generator):
        def write_reader_entry(self, card_id, sources):
            return fields if card_id == bad else fixtures.FIELDS_VALUE

    output = run_daily_report(
        source,
        tmp_path / "output",
        Writer(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
    )
    report = read(output / "report.json")
    assert bad not in report["numbers"]
    assert read(output / "reader-entries.json")[bad]["assessment"]["optimization"]["fact_risks"]
    checklist = read(output / "review-checklist.json")
    assert bad in {row["card_id"] for row in checklist}
    with ZipFile(output / "report.docx") as archive:
        word = "".join(ET.fromstring(archive.read("word/document.xml")).itertext())
    for prose in (
        (output / "report.md").read_text("utf-8"),
        word,
        json.dumps(report, ensure_ascii=False),
    ):
        assert text not in prose


@pytest.mark.parametrize(
    "text",
    [
        "处理 core/worker/sample.py 的导入。",
        "原始错误为 ImportError: missing symbol。",
        "reader_model_unavailable",
    ],
)
def test_legacy_checkpoint_without_assessments_cannot_retain_raw_diagnostics(
    native_run, tmp_path, text
):
    run = native_run(20)
    bad = run.ids[-1]
    entries, deliveries = (
        read(run.folder / "reader-entries.json"),
        read(run.folder / "reader-delivery.json"),
    )
    entries[bad]["fields"]["optimization"] = text
    deliveries[bad]["final"]["optimization"] = text
    entries[bad].pop("assessment", None)
    deliveries[bad].pop("assessment", None)
    deliveries[bad]["receipt"] = None
    for name, value in (("reader-entries.json", entries), ("reader-delivery.json", deliveries)):
        (run.folder / name).write_text(json.dumps(value), encoding="utf-8")
    seal(run.folder, read(run.folder / "manifest.json"))
    output = assemble_from_checkpoint(run.folder, tmp_path / "assembled", day=DAY)
    manifest, report = read(output / "manifest.json"), read(output / "report.json")
    assert manifest["written_cards"] == 19 and manifest["expected_cards"] == 20
    assert bad not in report["numbers"]
    row = next(row for row in manifest["review_checklist"] if row["card_id"] == bad)
    assert "hard_content" in row["categories"]
    assert read(output / "reader-entries.json")[bad]["fields"]["optimization"] == text


def native_sources(card):
    return _paper_reader_sources(
        SimpleNamespace(
            event=SimpleNamespace(
                arxiv_id=card["event"]["arxiv_id"], version=card["event"]["version"]
            ),
            evidence_items=[
                EvidenceItem(
                    **{
                        "retrieved_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
                        "retrieved_round": 0,
                        **row,
                    }
                )
                for row in card["evidence_items"]
            ],
        )
    )


@pytest.mark.parametrize(
    "case", ["equal", "over", "first_big_small", "42008", "all_over", "wrong_version"]
)
def test_native_and_real_paper_coverage_share_whole_block_selection(tmp_path, monkeypatch, case):
    if case == "all_over":
        item = paper_fixtures.item()
        item["abstract"] = "cache " * 6000
        monkeypatch.setattr(paper_fixtures, "item", lambda: item)
    _, collection, cards, report, deliveries = paper_fixtures.paper_fixture(tmp_path)
    card, record = cards[0], collection["records"][0]
    original = native_sources(card) if case != "all_over" else None
    if case != "all_over":
        huge = dict(
            item_id="whole-table",
            source_type="arxiv_table",
            locator="https://arxiv.org/html/2611.00001v1#table",
            text="Table 1\n" + "a | 100 | 200\n" * 3000,
        )
        assert len(huge["text"]) == 42008
        if case in {"equal", "over"}:
            size = (
                32000
                - sum(len(key) + len(value) for key, value in original.items())
                - len(huge["item_id"] + " | " + huge["locator"])
            )
            huge["text"] = "x" * (size + (case == "over"))
        if case == "wrong_version":
            huge["locator"] = huge["locator"].replace("v1", "v2")
        if case == "first_big_small":
            card["evidence_items"].insert(0, huge)
            card["evidence_items"].append(
                dict(
                    item_id="small",
                    source_type="arxiv_section",
                    locator="https://arxiv.org/html/2611.00001v1#small",
                    text="Cache blocks are reused.",
                )
            )
        else:
            card["evidence_items"].append(huge)
    if case in {"all_over", "wrong_version"}:
        with pytest.raises(ValueError):
            native_sources(card)
        with pytest.raises(ValueError):
            gate["_paper_sources"](card, record, abstract_locator=card["event"]["url"])
        with pytest.raises(ValueError):
            gate["_paper_coverage"](collection, report, cards, deliveries, {})
        return
    sources = native_sources(card)
    selected = select_paper_reader_blocks(
        card["evidence_items"], card["event"]["arxiv_id"], card["event"]["version"]
    )
    assert selected == gate["select_paper_reader_blocks"](
        card["evidence_items"], card["event"]["arxiv_id"], card["event"]["version"]
    )
    assert selected["omitted_blocks"] == sources.omitted_blocks
    deployed = gate["_paper_sources"](card, record, abstract_locator=card["event"]["url"])
    assert list(sources.items()) == list(deployed.items())
    assert reader_source_hash(sources) == gate["_reader_hash"](deployed)
    if case == "equal":
        assert sum(len(key) + len(value) for key, value in sources.items()) == 32000
        assert not sources.omitted_blocks
    else:
        assert sources.omitted_blocks[0]["characters"] == len(huge["text"])
        assert huge["text"] not in sources.values()
    if case == "first_big_small":
        assert list(sources) == [*original, "small | https://arxiv.org/html/2611.00001v1#small"]
    receipt = next(iter(deliveries.values()))["receipt"]
    receipt["source_sha256"] = receipt["paper_relations"]["source_sha256"] = reader_source_hash(
        sources
    )
    assert (
        gate["_paper_coverage"](collection, report, cards, deliveries, {})["paper_counts"][
            "included"
        ]
        == 1
    )


def test_42008_table_passes_real_deployment_acceptance_for_verified_paper(native_run):
    from test_daily_report_deployment import scheduler

    run = native_run(20, mixed=True)
    assert run.failure is None
    path = run.folder / "cards.jsonl"
    cards = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
    paper = next(card for card in cards if card["event"].get("subject_type") == "arxiv_paper")
    before = native_sources(paper)
    paper["evidence_items"].insert(
        1,
        {
            **paper["evidence_items"][0],
            "item_id": "whole-table",
            "source_type": "arxiv_table",
            "locator": "https://arxiv.org/html/2610.00001v1#table",
            "text": "Table 1\n" + "a | 100 | 200\n" * 3000,
        },
    )
    # native_sources also supports full archived EvidenceItem dictionaries.
    from sage_vllm_daily.schemas import EvidenceCard

    selected = _paper_reader_sources(EvidenceCard.model_validate(paper))
    assert selected == before and selected.omitted_blocks[0]["characters"] == 42008
    path.write_text("".join(json.dumps(card) + "\n" for card in cards), encoding="utf-8")
    seal(run.folder, read(run.folder / "manifest.json"))
    result = scheduler.check_program_output(
        run.output, DAY.isoformat(), run.root, generator_src=ROOT / "src"
    )
    assert (
        result["entries"] == 20
        and result["candidate_coverage_proof"]["paper_counts"]["included"] == 1
    )


def test_failed_identity_ownership_and_lane_totals_are_conserved():
    selected = {
        "eligible_card_ids": ["arxiv:keep", "arxiv:pending"],
        "selected_card_ids": ["arxiv:keep"],
        "pending_card_ids": ["arxiv:pending"],
        "excluded_card_ids": [],
    }
    for failed in (["unknown"], ["arxiv:unknown"]):
        with pytest.raises(ValueError, match="failed_scope_unknown"):
            disposition_table(["pr"], selected, ["pr"], failed_ids=failed)
    unscreened = disposition_table(["pr"], selected, ["pr"], failed_ids=["arxiv:pending"])
    assert unscreened["counts"]["unselected_failed"] == 1
    assert not next(row for row in unscreened["items"] if row["item_id"] == "arxiv:pending")[
        "expected"
    ]
    table = disposition_table(
        ["pr"], selected, ["pr", "arxiv:keep"], failed_ids=["pr", "arxiv:keep"]
    )
    counts = table["counts"]
    assert counts["expected"] == counts["engineering_expected"] + counts["paper_expected"] == 2
    assert counts["total"] == counts["engineering"] + counts["papers"] == 2
    assert (
        counts["writing_pending"]
        == counts["engineering_pending"] + counts["paper_writing_pending"]
        == 0
    )
    assert delivery_result(table)["written_coverage"]["decided"] == 2
    manifest = {}
    require_written_drafts(
        manifest,
        {
            "expected_item_ids": ["pr"],
            "written_item_ids": ["pr"],
            "decided": 1,
            "total": 1,
            "decided_ratio": 1.0,
            "minimum_ratio": 0.85,
            "can_continue": True,
        },
        selection={
            "eligible_card_ids": ["arxiv:one", "arxiv:two"],
            "selected_card_ids": ["arxiv:one", "arxiv:two"],
            "excluded_card_ids": [],
            "pending_card_ids": [],
        },
    )
    assert manifest["expected_cards"] == manifest["automation_readiness"]["total"] == 3
    assert manifest["completion_ratio"] == manifest["written_coverage"]["decided_ratio"] == 1 / 3
    assert (
        manifest["disposition_table"]["counts"]["writing_pending"]
        == manifest["disposition_table"]["counts"]["paper_writing_pending"]
        == 2
    )


def test_compression_rejects_reordered_referents_and_moved_citations():
    fields = {
        **fixtures.FIELDS_VALUE,
        "effects_and_limits": "对照组使用本地缓存。实验组使用外部缓存。前者更慢。",
    }
    sources = {"source": "对照组使用本地缓存。实验组使用外部缓存。前者更慢。"}
    calls = []

    def swapped(value):
        calls.append(copy.deepcopy(value))
        return {**value, "effects_and_limits": "实验组使用外部缓存。对照组使用本地缓存。前者更慢。"}

    assert compress_reader_candidate(fields, sources, swapped) == fields
    assert len(calls) == 1
    cited = {
        **fields,
        "effects_and_limits": "对照组使用本地缓存[原文]。实验组使用外部缓存。前者更慢。",
    }
    assert (
        compress_reader_candidate(
            cited,
            sources,
            lambda value: {
                **value,
                "effects_and_limits": "对照组使用本地缓存。实验组使用外部缓存[原文]。前者更慢。",
            },
        )
        == cited
    )
