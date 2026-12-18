"""Real reader/native pipeline convergence, opt-in editorial copies only."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest
import test_reader_publication as public_fixture
from research_agent_core.contracts import BillingCall, BillingState
from research_agent_core.loop import ModelReply, ModelRoute

from sage_vllm_daily.daily_report.reader import reader_source_hash
from sage_vllm_daily.editorial.repair_tools import CheckResult
from sage_vllm_daily.orchestration import daily_report as wiring
from sage_vllm_daily.orchestration.daily import run_pipeline

card = public_fixture.card
pipeline = public_fixture.pipeline
GOOD = {
    **public_fixture.FIELDS_VALUE,
    "problem": "发送端重复传输已经保存的缓存块，造成了多余的传输。",
}
BAD = {"problem": "这项修改可以让推理性能提升999倍。"}


@pytest.fixture(autouse=True)
def no_editorial_runtime_leaks():
    from sage.runtime.job_manager import JobManager

    manager = JobManager()
    jobs, deleted = set(manager.jobs), set(manager.deleted_jobs)
    threads = threading.active_count()
    yield
    assert set(manager.jobs) == jobs and set(manager.deleted_jobs) == deleted
    assert threading.active_count() == threads


def run(source, archive, generator, destination, direct, **kwargs):
    fonts = [
        Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc",
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/System/Library/Fonts/STHeiti Light.ttc"),
    ]
    font = next((path for path in fonts if path.is_file()), None)
    assert font is not None, "offline wiring tests require an available CJK font"
    return wiring.run_daily_report(
        source,
        destination,
        generator(),
        day=public_fixture.DAY,
        source_collection_path=archive,
        direct_reader_writing=direct,
        verify_reader=True,
        font_files=[font],
        **kwargs,
    )


def readonly_inspect(directory, *, timeout_seconds):
    assert 0 < timeout_seconds <= 90
    assert (directory / "report.md").is_file()
    assert (directory / "report.docx").is_file()
    return CheckResult(0)


def options(cards, *, targets=None, model=None, inspect=readonly_inspect):
    targets = targets or {cards[0].card_id: ("problem",)}

    def reviewed(card):
        receipt = public_fixture.native_review(GOOD)
        receipt["upstream_resolutions"] = public_fixture.resolutions(card)
        receipt["upstream_history_hash"] = public_fixture.upstream_history_hash(card)
        return receipt

    return wiring.RepairDeliveryOptions(
        targets=targets,
        frozen_edits={cid: (BAD, {"problem": GOOD["problem"]}) for cid in targets},
        reviews={card.card_id: {reader_source_hash(GOOD): reviewed(card)} for card in cards},
        route=ModelRoute(reserved_units=1, provider="offline_fixture"),
        call_model=model,
        inspect=inspect,
    )


class OfflineGateway:
    def __init__(self, unknown=()):
        self.unknown, self.sent = set(unknown), []

    def __call__(self, request, *, timeout_seconds, context):
        assert 0 < timeout_seconds <= 90
        request.begin_send()
        cid = context["card_id"]
        self.sent.append((cid, request.step))
        if cid in self.unknown:
            return ModelReply(
                billing=BillingCall(
                    call_id=request.call_id,
                    state=BillingState.SENT_UNKNOWN,
                    reserved_units=1,
                    provider="offline_fixture",
                )
            )
        return ModelReply(
            billing=BillingCall(
                call_id=request.call_id,
                state=BillingState.SETTLED,
                reserved_units=1,
                actual_units=1,
                provider="offline_fixture",
                receipt_id="receipt-" + request.call_id,
            ),
            **context["replay_turns"][request.step - 1].to_dict(),
        )


@pytest.mark.parametrize("direct", [False, True])
def test_default_off_is_byte_identical_and_never_creates_workspace(
    pipeline, tmp_path, monkeypatch, direct
):
    source, archive, cards, generator = pipeline()

    def prohibited(*args, **kwargs):
        raise AssertionError("off must never enter editorial orchestration")

    monkeypatch.setattr(wiring, "_editorial_delivery", prohibited)
    # Existing ZIP/manifest timestamps are normalized, not discarded from comparison.
    monkeypatch.setattr(time, "time", lambda: 1800000000.0)
    monkeypatch.setattr(time, "monotonic", lambda: 10.0)
    baseline = run(source, archive, generator, tmp_path / "default", direct)
    explicit = run(source, archive, generator, tmp_path / "off", direct, repair_mode="off")
    first = {p.name: p.read_bytes() for p in baseline.iterdir() if p.is_file()}
    second = {p.name: p.read_bytes() for p in explicit.iterdir() if p.is_file()}
    assert first == second
    assert not (baseline / "editorial").exists() and not (explicit / "editorial").exists()


@pytest.mark.parametrize("direct", [False, True])
def test_shadow_uses_one_real_sage_operator_and_keeps_baseline(
    pipeline, tmp_path, monkeypatch, direct
):
    source, archive, cards, generator = pipeline()
    original = wiring._editorial_delivery
    observed = []

    def record(*args, **kwargs):
        path = args[2]
        observed.append((path / "report.json").read_bytes())
        return original(*args, **kwargs)

    monkeypatch.setattr(wiring, "_editorial_delivery", record)
    gateway = OfflineGateway()
    destination = run(
        source,
        archive,
        generator,
        tmp_path / "shadow",
        direct,
        repair_mode="shadow",
        repair_options=options(cards, model=gateway),
    )
    manifest = json.loads((destination / "manifest.json").read_bytes())
    summary = manifest["editorial_repair"]
    assert summary.get("operator_runs") == 1, summary
    assert len(observed) == 1 and (destination / "report.json").read_bytes() == observed[0]
    workspace = destination / summary["workspace"]
    results = json.loads((workspace / "item-results.json").read_bytes())
    assert [row["outcome"]["status"] for row in results] == ["ok"]
    assert not gateway.sent
    assert summary["candidate"] is None and summary["final_checks"] == "passed"
    assert (workspace / "original/report.json").read_bytes() == observed[0]
    assert len((workspace / "EDITOR-CHANGES.jsonl").read_text().splitlines()) == 2
    assert not json.loads((workspace / "pending_items.json").read_bytes())
    assert (workspace / "exports/final/report.docx").is_file()
    assert not (workspace / "candidate").exists()


@pytest.mark.parametrize("direct", [False, True])
def test_candidate_isolates_malformed_unknown_and_healthy_items(pipeline, tmp_path, direct):
    source, archive, cards, generator = pipeline(count=4)
    gateway = OfflineGateway(unknown={cards[1].card_id})
    targets = {
        cards[0].card_id: ("problem",),
        cards[1].card_id: ("problem",),
        cards[2].card_id: None,
    }
    configured = options(cards, targets=targets, model=gateway)
    destination = run(
        source,
        archive,
        generator,
        tmp_path / "candidate",
        direct,
        repair_mode="candidate",
        repair_options=configured,
    )
    summary = json.loads((destination / "manifest.json").read_bytes())["editorial_repair"]
    assert summary.get("operator_runs") == 1, summary
    assert summary["pending"] == 2 and summary["candidate"]
    workspace = destination / summary["workspace"]
    assert (workspace / "original/report.json").read_bytes() == (
        destination / "report.json"
    ).read_bytes()
    candidate = json.loads((destination / summary["candidate"] / "report.json").read_bytes())
    included = {
        entry["card"]["card_id"]
        for chapter in candidate["chapters"]
        for group in chapter["groups"]
        for entry in group["entries"]
    }
    assert included == {cards[0].card_id, cards[3].card_id}
    assert gateway.sent == [(cards[0].card_id, 1), (cards[0].card_id, 2), (cards[1].card_id, 1)]
    pending = json.loads((workspace / "pending_items.json").read_bytes())
    assert len(pending) == 2
    results = json.loads((workspace / "item-results.json").read_bytes())
    unknown = [
        row for row in results if row["outcome"]["diagnostic"]["reason_code"] == "sent_unknown"
    ]
    assert len(unknown) == 1 and unknown[0]["audit"]["billing_calls"][0]["state"] == "sent_unknown"
    assert not summary["publication_ready"] and summary["human_signoff_required"]
    assert (workspace / "MODEL-EVENTS.jsonl").read_text()


@pytest.mark.parametrize("final_only", [False, True])
def test_candidate_inspector_tampering_blocks_delivery(pipeline, tmp_path, final_only):
    source, archive, cards, generator = pipeline()
    inspected = []

    def tamper(directory, *, timeout_seconds):
        inspected.append(directory)
        if not final_only or directory.name == "final":
            (directory / "report.md").write_text("tampered")
        return CheckResult(0)

    destination = run(
        source,
        archive,
        generator,
        tmp_path / "blocked",
        True,
        repair_mode="candidate",
        repair_options=options(cards, model=OfflineGateway(), inspect=tamper),
    )
    summary = json.loads((destination / "manifest.json").read_bytes())["editorial_repair"]
    assert summary.get("operator_runs") == 1, summary
    assert not summary["candidate"]
    workspace = destination / summary["workspace"]
    assert not (workspace / "candidate").exists()
    assert json.loads((workspace / "pending_items.json").read_bytes())
    rows = json.loads((workspace / "item-results.json").read_bytes())
    assert rows[0]["outcome"]["status"] == rows[0]["audit"]["conclusion"] == "pending"
    if final_only:
        assert summary["final_checks"] == "failed" and inspected[-1].name == "final"
    assert (workspace / "original/report.json").read_bytes() == (
        destination / "report.json"
    ).read_bytes()


def test_candidate_requires_explicit_readonly_inspector(pipeline, tmp_path):
    source, archive, cards, generator = pipeline()
    destination = run(
        source,
        archive,
        generator,
        tmp_path / "no-inspect",
        True,
        repair_mode="candidate",
        repair_options=options(cards, model=OfflineGateway(), inspect=None),
    )
    summary = json.loads((destination / "manifest.json").read_bytes())["editorial_repair"]
    assert summary["pending"] == 1 and summary["candidate"] is None


def test_native_receipt_for_old_fields_cannot_qualify_candidate(pipeline, tmp_path):
    source, archive, cards, generator = pipeline()
    configured = options(cards, model=OfflineGateway())
    configured = wiring.replace(configured, reviews={})
    destination = run(
        source,
        archive,
        generator,
        tmp_path / "stale",
        True,
        repair_mode="candidate",
        repair_options=configured,
    )
    summary = json.loads((destination / "manifest.json").read_bytes())["editorial_repair"]
    assert summary["pending"] == 1 and summary["candidate"] is None


def test_clear_candidate_has_zero_additional_model_calls(pipeline, tmp_path):
    source, archive, cards, generator = pipeline()
    gateway = OfflineGateway()
    destination = run(
        source,
        archive,
        generator,
        tmp_path / "clear",
        True,
        repair_mode="candidate",
        repair_options=wiring.RepairDeliveryOptions(call_model=gateway, inspect=readonly_inspect),
    )
    summary = json.loads((destination / "manifest.json").read_bytes())["editorial_repair"]
    assert not gateway.sent and summary["pending"] == 0 and summary["candidate"]
    workspace = destination / summary["workspace"]
    assert not (workspace / "EDITOR-CHANGES.jsonl").read_bytes()


@pytest.mark.parametrize("mode", ["invalid", "OFF", None, ""])
def test_invalid_mode_rejected_before_output_or_models(tmp_path, mode):
    with pytest.raises(ValueError, match="repair_mode"):
        wiring.run_daily_report(tmp_path / "missing", tmp_path / "out", object(), repair_mode=mode)
    assert not (tmp_path / "out").exists()
    with pytest.raises(ValueError, match="repair_mode"):
        run_pipeline(
            None, public_fixture.DAY, tmp_path / "pipeline", daily_report=True, repair_mode=mode
        )


def test_repair_timeouts_are_explicit_and_bounded():
    with pytest.raises(ValueError, match="timeout"):
        wiring.RepairDeliveryOptions(io_timeout_seconds=91)
