"""Real reader/native pipeline convergence, opt-in editorial copies only."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest
import test_reader_publication as public_fixture
from research_agent_core.contracts import BillingCall, BillingState
from research_agent_core.loop import ModelReply, ModelRoute

from sage_vllm_daily.daily_report.generation import ReplayGenerator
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
    from sage.runtime.local_backend import get_local_runtime_backend

    # Other file-affine CI tests may leave an idle upstream actor executor.
    # Drain that test harness before measuring this run's lifecycle.
    get_local_runtime_backend().stop()
    manager = JobManager()
    jobs, deleted = set(manager.jobs), set(manager.deleted_jobs)
    threads = threading.active_count()
    yield
    assert set(manager.jobs) == jobs and set(manager.deleted_jobs) == deleted
    assert threading.active_count() == threads


def cjk_fonts():
    fonts = [
        Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc",
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/System/Library/Fonts/STHeiti Light.ttc"),
    ]
    font = next((path for path in fonts if path.is_file()), None)
    assert font is not None, "offline wiring tests require an available CJK font"
    return [font]


def run(source, archive, generator, destination, direct, **kwargs):
    return wiring.run_daily_report(
        source,
        destination,
        generator(),
        day=public_fixture.DAY,
        source_collection_path=archive,
        direct_reader_writing=direct,
        verify_reader=True,
        font_files=cjk_fonts(),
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
    assert len((workspace / "EDITOR-CHANGES.jsonl").read_text(encoding="utf-8").splitlines()) == 2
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
    assert (workspace / "MODEL-EVENTS.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize("final_only", [False, True])
def test_candidate_inspector_tampering_blocks_delivery(pipeline, tmp_path, final_only):
    source, archive, cards, generator = pipeline()
    inspected = []

    def tamper(directory, *, timeout_seconds):
        inspected.append(directory)
        if not final_only or directory.name == "final":
            (directory / "report.md").write_text("tampered", encoding="utf-8", newline="\n")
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


def assert_editorial_manifest(directory):
    manifest = json.loads((directory / "manifest.json").read_bytes())
    assert manifest["schema_version"] == "daily-report-run/0.1"
    assert manifest["day"] == manifest["report_date"] == public_fixture.DAY.isoformat()
    assert manifest["status"] == "complete_with_pending"
    assert (
        manifest["synthetic"] is json.loads((directory / "report.json").read_bytes())["synthetic"]
    )
    assert manifest["candidate_editorial"] and manifest["human_signoff_required"]
    assert manifest["publication_ready"] is False
    files = {
        p.relative_to(directory).as_posix(): p
        for p in directory.rglob("*")
        if p.is_file() and p.name != "manifest.json"
    }
    assert set(manifest["artifacts"]) == set(manifest["artifact_bytes"]) == set(files)
    for name, path in files.items():
        assert manifest["artifacts"][name] == hashlib.sha256(path.read_bytes()).hexdigest()
        assert manifest["artifact_bytes"][name] == path.stat().st_size
    assert manifest["checks"]["markdown_word_text_sources_image"] == "passed"
    return manifest


def test_candidate_manifest_binds_all_current_exports(pipeline, tmp_path):
    source, archive, cards, generator = pipeline()
    inspected = []

    def inspect(directory, *, timeout_seconds):
        inspected.append(assert_editorial_manifest(directory))
        return CheckResult(0)

    destination = run(
        source,
        archive,
        generator,
        tmp_path / "manifest",
        True,
        repair_mode="candidate",
        repair_options=options(cards, model=OfflineGateway(), inspect=inspect),
    )
    summary = json.loads((destination / "manifest.json").read_bytes())["editorial_repair"]
    assert summary["pending"] == 0 and summary["candidate"]
    assert len(inspected) == 2
    final = assert_editorial_manifest(destination / summary["candidate"])
    baseline = json.loads((destination / "manifest.json").read_bytes())
    assert final["artifacts"]["report.json"] != baseline["artifacts"]["report.json"]


@pytest.mark.parametrize("final_only", [False, True])
def test_manifest_tampering_is_rejected(pipeline, tmp_path, final_only):
    source, archive, cards, generator = pipeline()

    def inspect(directory, *, timeout_seconds):
        assert_editorial_manifest(directory)
        if not final_only or directory.name == "final":
            path = directory / "manifest.json"
            data = json.loads(path.read_bytes())
            data["human_signoff_required"] = False
            path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
        return CheckResult(0)

    destination = run(
        source,
        archive,
        generator,
        tmp_path / "tampered-manifest",
        True,
        repair_mode="candidate",
        repair_options=options(cards, model=OfflineGateway(), inspect=inspect),
    )
    summary = json.loads((destination / "manifest.json").read_bytes())["editorial_repair"]
    assert summary["pending"] == 1 and summary["candidate"] is None


WEBSITE_IMPORTER = Path(
    os.environ.get(
        "SAGE_DAILY_WEBSITE_IMPORTER",
        "/Volumes/AI-SSD/Orca/private-review/daily-2026-12-17-ctx_98f4c99797d4.YRQYxL/tools/website-main-2a16f408/scripts/import-pipeline-report.py",
    )
)


@pytest.mark.skipif(
    not WEBSITE_IMPORTER.is_file() or not Path("/usr/bin/sandbox-exec").is_file(),
    reason="readonly website checkout and macOS network sandbox required",
)
def test_real_website_inspects_editorial_bundle_without_network(tmp_path):
    # Keep synthetic fixtures synthetic. This optional local gate uses an actual
    # transferred original report, never a synthetic report with its flag flipped.
    root = Path(
        os.environ.get(
            "SAGE_DAILY_REPAIR_OFFLINE_ARCHIVE", "/tmp/item158-phase3a-1216-1tfyaI/raw-copy"
        )
    )
    sources = sorted(root.glob("attempts/*/generate/2026-12-16/*/daily-report/report.json"))
    if len(sources) != 1:
        pytest.skip("a readonly transferred 2026-12-16 report copy is required")
    from sage_vllm_daily.contracts.daily_report import DailyReport

    report = DailyReport.model_validate_json(sources[0].read_bytes())
    assert report.synthetic is False
    directory = tmp_path / "real-website"
    directory.mkdir()
    wiring.export_editorial_report(report, directory, font_files=cjk_fonts())
    python = WEBSITE_IMPORTER.parents[2] / "official-inspect-venv/bin/python"
    assert python.is_file()
    before = {p.name: p.read_bytes() for p in directory.iterdir()}
    result = subprocess.run(
        [
            "/usr/bin/sandbox-exec",
            "-p",
            "(version 1) (allow default) (deny network*)",
            str(python),
            "-B",
            str(WEBSITE_IMPORTER),
            str(directory),
            "--inspect",
            "--expected-day",
            report.day.isoformat(),
        ],
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr.decode()
    assert before == {p.name: p.read_bytes() for p in directory.iterdir()}
    assert json.loads(result.stdout)["counts"] == {"upstream": 35, "ascend": 15, "papers": 15}
    print(
        json.dumps(
            {
                "official_argv": result.args,
                "exit_code": result.returncode,
                "result": json.loads(result.stdout),
            }
        )
    )


def archive_fixture(pipeline, tmp_path):
    source, archive, cards, generator = pipeline()
    baseline = run(source, archive, generator, tmp_path / "archive-baseline", True)
    root = tmp_path / "frozen-archive"
    root.mkdir()
    (root / "input.json").write_bytes((baseline / "input.json").read_bytes())
    (root / "cards.jsonl").write_bytes(source.read_bytes())
    return root, cards, baseline


def test_archive_bridge_reads_originals_and_grants_only_frozen_evidence(pipeline, tmp_path):
    root, cards, baseline = archive_fixture(pipeline, tmp_path)
    before = {p.name: (p.read_bytes(), p.stat().st_mode) for p in root.iterdir()}
    bridge = wiring.load_repair_archive_sources(root, input_path="input.json")
    assert len(bridge.originals) == 1 and bridge.verify_unchanged()
    assert bridge.sources[cards[0].card_id] == public_fixture.SOURCES
    ref = bridge.source_bindings[cards[0].card_id]["body"]
    assert ref["relative_path"] == "cards.jsonl"
    assert ref["sha256"] == hashlib.sha256((root / "cards.jsonl").read_bytes()).hexdigest()
    configured = wiring.RepairDeliveryOptions(
        archive_sources=bridge,
        targets={cards[0].card_id: ("problem",)},
        frozen_edits={cards[0].card_id: ({"problem": GOOD["problem"]},)},
        inspect=readonly_inspect,
    )
    # A frozen edit alone cannot create a missing semantic approval receipt.
    responses = json.loads((baseline / "responses.json").read_bytes())
    frozen = {
        key: responses[key] for key in ("schema_version", "input_sha256", "groups", "summary")
    }
    frozen["input_sha256"] = wiring.input_hash(
        wiring.DailyReportInput.model_validate_json((root / "input.json").read_bytes())
    )
    output = wiring.run_daily_report(
        root / "input.json",
        tmp_path / "archive-shadow",
        ReplayGenerator(frozen),
        repair_mode="shadow",
        repair_options=configured,
        font_files=cjk_fonts(),
    )
    summary = json.loads((output / "manifest.json").read_bytes())["editorial_repair"]
    assert summary["pending"] == 1 and summary["candidate"] is None
    workspace = output / summary["workspace"]
    assert len((workspace / "EDITOR-CHANGES.jsonl").read_text(encoding="utf-8").splitlines()) == 1
    bound = json.loads((workspace / "archive-source-bindings.json").read_bytes())
    assert bound["approval_receipts_loaded"] is False
    seed = next((workspace.parent / (summary["run_id"] + "-inputs")).glob("*.json"))
    assert json.loads(seed.read_bytes())["archive_ref"]["sha256"] == ref["sha256"]
    assert before == {p.name: (p.read_bytes(), p.stat().st_mode) for p in root.iterdir()}


@pytest.mark.parametrize("relative", ["../input.json", "/etc/passwd", "link/input.json"])
def test_archive_bridge_rejects_escaping_paths(pipeline, tmp_path, relative):
    root, _, _ = archive_fixture(pipeline, tmp_path)
    if relative.startswith("link/"):
        try:
            (root / "link").symlink_to(root, target_is_directory=True)
        except OSError as exc:
            if os.name == "nt" and exc.winerror == 1314:
                pytest.skip(
                    "Windows symlink creation requires Developer Mode or SeCreateSymbolicLink"
                )
            raise
    with pytest.raises(ValueError, match="archive.*denied"):
        wiring.load_repair_archive_sources(root, input_path=relative)


def test_archive_bridge_detects_source_mutation(pipeline, tmp_path):
    root, _, _ = archive_fixture(pipeline, tmp_path)
    bridge = wiring.load_repair_archive_sources(root, input_path="input.json")
    (root / "cards.jsonl").write_text("changed", encoding="utf-8", newline="\n")
    with pytest.raises(ValueError, match="archive source changed"):
        bridge.verify_unchanged()


def test_archive_source_issue_cannot_reuse_a_good_receipt(pipeline, tmp_path):
    root, cards, baseline = archive_fixture(pipeline, tmp_path)
    cid = cards[0].card_id
    bridge = wiring.load_repair_archive_sources(root, input_path="input.json")
    bridge = wiring.replace(bridge, issues={cid: "frozen_source_conflict"})
    responses = json.loads((baseline / "responses.json").read_bytes())
    frozen = {
        key: responses[key] for key in ("schema_version", "input_sha256", "groups", "summary")
    }
    frozen["input_sha256"] = wiring.input_hash(
        wiring.DailyReportInput.model_validate_json((root / "input.json").read_bytes())
    )
    receipt = responses["reader_delivery"][cid]["receipt"]
    configured = wiring.RepairDeliveryOptions(
        archive_sources=bridge,
        reviews={cid: {receipt["fields_sha256"]: receipt}},
        inspect=readonly_inspect,
    )
    output = wiring.run_daily_report(
        root / "input.json",
        tmp_path / "archive-conflict",
        ReplayGenerator(frozen),
        repair_mode="candidate",
        repair_options=configured,
        font_files=cjk_fonts(),
    )
    summary = json.loads((output / "manifest.json").read_bytes())["editorial_repair"]
    assert summary["pending"] == 1 and summary["candidate"] is None


def test_archive_materials_are_bound_to_collection_hash_and_cutoff(pipeline, tmp_path):
    from datetime import timedelta

    from sage_vllm_daily.retrieval.contracts import (
        CollectionBundle,
        GitHubMetadata,
        Material,
        RawResponse,
        RetrievalRequest,
        SourceRecord,
        Window,
    )

    root, cards, _ = archive_fixture(pipeline, tmp_path)
    card = cards[0].model_copy(deep=True)
    cid = f"github:pull:{card.event.repository}:{card.event.pr_number}"
    url = f"https://github.com/{card.event.repository}/pull/{card.event.pr_number}"
    card.event.event_id = cid
    (root / "cards.jsonl").write_text(card.model_dump_json() + "\n", encoding="utf-8", newline="\n")
    window = Window.for_day(public_fixture.DAY)
    captured = window.start + timedelta(hours=1)
    observed = window.end_exclusive + timedelta(seconds=1)
    content = "Public benchmark on Device A, batch 8; baseline unchanged; latency is not measured."
    material = Material.create(
        content=content,
        record_id=cid,
        object_id="body",
        kind="pr_body",
        url=url,
        captured_at=observed,
        created_at=captured,
        updated_at=captured,
        response_id="fixture-response",
        locator="/body",
    )
    record = SourceRecord(
        record_id=cid,
        source_type="github",
        canonical_url=url,
        title=card.event.title,
        content=content,
        observed_at=observed,
        material_ids=[material.material_id],
        metadata=GitHubMetadata(
            repository=card.event.repository,
            pr_number=card.event.pr_number,
            node_id="fixture-node",
            author=None,
            draft=False,
            status_observed="merged",
            head_sha="head",
            base_sha="base",
            created_at=captured,
            updated_at=captured,
            merged_at=captured,
            closed_at=captured,
            labels=[],
        ),
    )
    bundle = CollectionBundle(
        run_id="fixture",
        request=RetrievalRequest(window=window),
        started_at=observed,
        finished_at=observed,
        records=[record],
        materials=[material],
        raw_responses=[
            RawResponse(
                response_id="fixture-response",
                url=url,
                captured_at=observed,
                status_code=200,
            )
        ],
    )
    directory = root / "collections" / public_fixture.DAY.isoformat() / "frozen"
    directory.mkdir(parents=True)
    collection = bundle.model_dump_json().encode()
    materials = (material.model_dump_json() + "\n").encode()
    (directory / "collection.json").write_bytes(collection)
    (directory / "materials.jsonl").write_bytes(materials)
    manifest = {
        "files": {
            "collection.json": hashlib.sha256(collection).hexdigest(),
            "materials.jsonl": hashlib.sha256(materials).hexdigest(),
        }
    }
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8", newline="\n")
    bridge = wiring.load_repair_archive_sources(root, input_path="input.json")
    assert bridge.sources[cid][material.material_id] == content
    ref = bridge.source_bindings[cid][material.material_id]
    assert (
        ref["relative_path"].endswith("/collection.json")
        and ref["pointer"] == "/materials/0/content"
    )
    assert ref["sha256"] == hashlib.sha256(collection).hexdigest()
    manifest["files"]["collection.json"] = "0" * 64
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8", newline="\n")
    with pytest.raises(ValueError, match="collection hash mismatch"):
        wiring.load_repair_archive_sources(root, input_path="input.json")


def test_frozen_paper_sources_keep_version_and_never_follow_document_paths(pipeline, tmp_path):
    from test_reader_cited_sources import paper_card

    root, _, _ = archive_fixture(pipeline, tmp_path)
    text = (
        "The replay used Device A and eight concurrent requests; no end-to-end gain was measured."
    )
    card = paper_card({"results": text}, [("results", text)]).model_copy(
        update={"report_content": None}
    )
    (root / "cards.jsonl").write_text(card.model_dump_json() + "\n", encoding="utf-8", newline="\n")
    directory = (
        root / "model-routing/paper-screening" / public_fixture.DAY.isoformat() / "sources/frozen"
    )
    directory.mkdir(parents=True)
    snapshot = {
        "schema_version": "paper-screen-source-snapshot/1",
        "card_id": card.card_id,
        "title": card.event.title,
        "source_version": "v5",
        "items": [item.model_dump(mode="json") for item in card.evidence_items],
        "documents": [{"raw_ref": {"path": "/unavailable/remote/source.html", "sha256": "0" * 64}}],
    }
    path = directory / "fixed-source-test.json"
    path.write_text(json.dumps(snapshot), encoding="utf-8", newline="\n")
    before = path.read_bytes()
    bridge = wiring.load_repair_archive_sources(root, input_path="input.json")
    assert list(bridge.sources[card.card_id].values()) == [text]
    ref = next(iter(bridge.source_bindings[card.card_id].values()))
    assert ref["relative_path"] == path.relative_to(root).as_posix()
    assert ref["sha256"] == hashlib.sha256(before).hexdigest() and ref["pointer"] == "/items/0/text"
    assert path.read_bytes() == before and bridge.verify_unchanged()
    snapshot["source_version"] = "v4"
    path.write_text(json.dumps(snapshot), encoding="utf-8", newline="\n")
    with pytest.raises(ValueError, match="paper identity mismatch"):
        wiring.load_repair_archive_sources(root, input_path="input.json")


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
    assert (
        wiring.RepairDeliveryOptions({}, {}, {}, None, None, None, None, 7).io_timeout_seconds == 7
    )
    with pytest.raises(ValueError, match="timeout"):
        wiring.RepairDeliveryOptions(io_timeout_seconds=91)
