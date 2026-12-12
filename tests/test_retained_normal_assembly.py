"""Pre-Reader failure uses native terminal Cards and the original normal decision."""

import json
import sys
from pathlib import Path

import pytest
from test_daily_hybrid_routing import FakeClient
from test_paper_failure_resume import DAY, Reader, fixture_run, recovery_plan, seal_terminal, write
from test_priority_plan_recovery import recovery_file, sha

from sage_vllm_daily import cli
from sage_vllm_daily.agents.harness import Trace
from sage_vllm_daily.contracts.paper_screening import validate_retained_normal_binding
from sage_vllm_daily.daily_report.model_routing import HybridModelGenerator
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report


class OfflineHybrid(Reader, HybridModelGenerator):
    """Real routing/state, source-bound Reader contracts, synthetic external prose."""

    def __init__(self, directory, *, invalid=False):
        flash = FakeClient(
            selected=[{"subject_id": "unknown", "reason": "invalid"}] if invalid else []
        )
        HybridModelGenerator.__init__(
            self, flash, FakeClient(deep=True), state_dir=directory, max_deep_calls=12
        )
        self.client.trace = Trace()
        Reader.__init__(self)

    def write_reader_entry(self, card_id, sources, *, existing=None):
        return self.draft_reader_entry(card_id, sources, existing=existing, evidence=self.plan)

    def audit_reader_entry(self, card_id, fields, sources, *, evidence=None, prior_claims=()):
        return Reader.audit_reader_entry(
            self, card_id, fields, sources, evidence=self.plan, prior_claims=prior_claims
        )


def retained_run(tmp_path, monkeypatch, *, count=2, prs=2, failed_count=0):
    root = (
        tmp_path
        / "days"
        / str(DAY)
        / "attempts/attempt-0004/generate"
        / str(DAY)
        / "live-49e7cc9c163a"
    )
    run = fixture_run(
        tmp_path, monkeypatch, count=count, prs=prs, failed_count=failed_count, native_root=root
    )
    seal_terminal(run)
    _, _, _, record, instance = recovery_plan(run, tmp_path)
    manifest = json.loads((root / "manifest.json").read_bytes())
    manifest.update(
        run_id="49e7cc9c163a",
        collection_run_id=json.loads((run.archive / "manifest.json").read_bytes())["run_id"],
    )
    proof_path = root / "initial-terminal-reuse.json"
    write(
        proof_path,
        {
            "schema_version": "initial-terminal-reuse/1",
            "day": str(DAY),
            "current_cards_sha256": sha(run.path.read_bytes()),
        },
    )
    manifest["initial_terminal_reuse"] = {
        "schema_version": "initial-terminal-reuse/1",
        "proof_file": proof_path.name,
        "proof_sha256": sha(proof_path.read_bytes()),
        "reused_cards": 0,
    }
    write(root / "manifest.json", manifest)
    (root / "daily-report/manifest.json").unlink()
    (root / "daily-report").rmdir()
    state_dir = tmp_path / "days" / str(DAY) / "model-routing"
    first = OfflineHybrid(state_dir, invalid=True)
    with pytest.raises(DailyReportFailed) as error:
        run_daily_report(
            run.path,
            root / "daily-report",
            first,
            day=DAY,
            source_collection_path=run.archive,
            direct_reader_writing=True,
            paper_selection_checkpoint=run.selection,
            paper_selection_sha256=sha(run.selection.read_bytes()),
        )
    assert error.value.stage == "model_routing"
    assert not (root / "daily-report/reader-entries.json").exists()
    assert not (root / "daily-report/reader-delivery.json").exists()
    record["resume"]["cards"] = str(run.path)
    run.record, run.instance, run.state_dir = record, instance, state_dir
    run.state_path = state_dir / "state.json"
    run.first = first
    return run


def plan(run, tmp_path, **kwargs):
    return run.instance._plan(
        str(DAY),
        run.record,
        tmp_path / "attempt-0005",
        None,
        paper_selection_checkpoint=run.selection,
        paper_selection_sha256=sha(run.selection.read_bytes()),
        **kwargs,
    )


def invoke(monkeypatch, command):
    monkeypatch.setattr(sys, "argv", ["sage-daily", *command[2:]])
    return cli.main()


def test_62_terminal_cards_normal_selection_and_offline_priority_recovery_export(
    tmp_path, monkeypatch
):
    from sage_vllm_daily.daily_report import cli as report_cli
    from sage_vllm_daily.orchestration import paper_screening

    run = retained_run(tmp_path, monkeypatch, count=31, prs=31)
    assert len(run.cards) == 62 and not run.failures
    assert len(run.first.client.calls) == 1
    assert run.first.priority_plan["candidates"] == 31
    locked = OfflineHybrid(run.state_dir)
    before_failure = run.state_path.read_bytes()
    with pytest.raises(DailyReportFailed) as error:
        run_daily_report(
            run.path,
            tmp_path / "still-locked",
            locked,
            day=DAY,
            source_collection_path=run.archive,
            direct_reader_writing=True,
            paper_selection_checkpoint=run.selection,
            paper_selection_sha256=sha(run.selection.read_bytes()),
            retained_cards_recovery=True,
        )
    assert error.value.stage == "model_routing" and not locked.client.calls
    assert run.state_path.read_bytes() == before_failure
    state = json.loads(run.state_path.read_bytes())
    recovery, checksum, _ = recovery_file(
        tmp_path / "approved-priority.json", run.state_path, state, selected=[]
    )
    command, _, phase = plan(
        run, tmp_path, priority_plan_recovery=recovery, priority_plan_recovery_sha256=checksum
    )
    assert phase == "assemble" and command[2] == "assemble-report"
    assert "--reader-checkpoint" not in command
    for flag, value in (
        ("--paper-selection-checkpoint", str(run.selection)),
        ("--paper-selection-sha256", sha(run.selection.read_bytes())),
        ("--priority-plan-recovery", str(recovery)),
        ("--priority-plan-recovery-sha256", checksum),
    ):
        assert command[command.index(flag) + 1] == value

    def forbidden(*args, **kwargs):
        pytest.fail("Completed selection must never trigger paper screening")

    monkeypatch.setattr(paper_screening, "screen_cards", forbidden)
    monkeypatch.setattr(report_cli, "personal_api_key", lambda config: "offline-test")
    second = OfflineHybrid(run.state_dir)
    monkeypatch.setattr(report_cli, "report_generator", lambda *args, **kwargs: second)
    # The real deployment entrypoint supplies this shared daily state directory.
    command += ["--model-state-dir", str(run.state_dir)]
    font_index = command.index("--font-file")
    del command[font_index : font_index + 2]
    assert invoke(monkeypatch, command) == 0
    destination = Path(command[command.index("--output") + 1])
    result = json.loads((destination / "manifest.json").read_bytes())
    assert result["status"] == "complete_with_pending"
    assert result["semantic_quality"] == "reader_overview_needs_review"
    assert result["stage"] == "export_checks"
    assert result["handoff_mode"] == "source_bound_reader"
    assert result["reader_delivery"]["verified"] == 62
    assert result["checks"]["paper_high_value_selection"] == "passed"
    for name in ("report.md", "flow.png", "report.docx"):
        assert (destination / name).stat().st_size > 0
    assert not second.client.calls and not second.deep_client.calls
    assert (
        json.loads(run.state_path.read_bytes())["priority_plan"]["recovery"]["recovery_sha256"]
        == checksum
    )


@pytest.mark.parametrize(
    "fault",
    [
        "cards",
        "selection_sha",
        "pending",
        "manifest",
        "job",
        "foreign",
        "day",
        "collection",
        "job_selection_sha",
        "job_command",
        "inventory",
        "terminal",
        "proof",
    ],
)
def test_retained_normal_binding_rejects_tampering_in_scheduler_and_cli(
    tmp_path, monkeypatch, fault
):
    run = retained_run(tmp_path, monkeypatch)
    cards, checksum, collection, day = run.path, sha(run.selection.read_bytes()), run.archive, DAY
    if fault == "cards":
        cards.write_bytes(cards.read_bytes() + b"\n")
    elif fault == "selection_sha":
        checksum = "0" * 64
    elif fault == "pending":
        value = json.loads(run.selection.read_bytes())
        value["status"] = "pending"
        write(run.selection, value)
        checksum = sha(run.selection.read_bytes())
    elif fault in {"manifest", "job"}:
        (
            run.root / "manifest.json" if fault == "manifest" else run.root.parents[2] / "job.json"
        ).unlink()
    elif fault == "foreign":
        cards = tmp_path / "foreign/cards.jsonl"
        cards.parent.mkdir()
        cards.write_bytes(run.path.read_bytes())
    elif fault == "day":
        day = DAY.replace(day=6)
    elif fault == "collection":
        collection = tmp_path / "other-collection"
        write(collection / "manifest.json", {"run_id": "foreign"})
        from test_daily_guidance_entrypoint import scheduler

        monkeypatch.setattr(scheduler, "verified_collection", lambda *args: collection)
    elif fault.startswith("job_"):
        job_path = run.root.parents[2] / "job.json"
        value = json.loads(job_path.read_bytes())
        if fault == "job_selection_sha":
            value["paper_selection_sha256"] = "0" * 64
        else:
            value["command"][value["command"].index("--collection") + 1] = str(tmp_path / "foreign")
        write(job_path, value)
    elif fault == "inventory":
        value = json.loads((run.root / "pr-inventory.json").read_bytes())
        value["cards_sha256"] = "0" * 64
        write(run.root / "pr-inventory.json", value)
    elif fault == "terminal":
        value = [json.loads(line) for line in cards.read_bytes().splitlines() if line.strip()]
        value[0]["final_status"] = "pending"
        cards.write_text("\n".join(json.dumps(row) for row in value), encoding="utf-8")
    elif fault == "proof":
        proof_path = run.root / "initial-terminal-reuse.json"
        proof_path.write_bytes(proof_path.read_bytes() + b"\n")
    before = run.state_path.read_bytes()
    with pytest.raises((ValueError, OSError)):
        validate_retained_normal_binding(
            cards, run.selection, day=day, collection_path=collection, selection_sha256=checksum
        )
    run.record["resume"]["cards"] = str(cards)
    with pytest.raises((ValueError, OSError)):
        run.instance._plan(
            str(day),
            run.record,
            tmp_path / "attempt-0005",
            None,
            paper_selection_checkpoint=run.selection,
            paper_selection_sha256=checksum,
        )
    # CLI must reach the same binding gate even if scheduler planning is bypassed.
    generator = OfflineHybrid(run.state_dir)
    with pytest.raises(DailyReportFailed) as error:
        run_daily_report(
            cards,
            tmp_path / "rejected-report",
            generator,
            day=day,
            source_collection_path=collection,
            direct_reader_writing=True,
            paper_selection_checkpoint=run.selection,
            paper_selection_sha256=checksum,
            retained_cards_recovery=True,
        )
    assert error.value.stage == "input"
    assert run.state_path.read_bytes() == before and not generator.client.calls
    from sage_vllm_daily.daily_report import cli as report_cli

    monkeypatch.setattr(report_cli, "personal_api_key", lambda config: "offline-test")
    monkeypatch.setattr(report_cli, "report_generator", lambda *args, **kwargs: generator)
    command = [
        "python",
        "entrypoint.py",
        "assemble-report",
        "--date",
        str(day),
        "--input",
        str(cards),
        "--source-collection",
        str(collection),
        "--output",
        str(tmp_path / "rejected-cli"),
        "--model",
        "--backend",
        "opencode-go",
        "--direct-reader-writing",
        "--paper-selection-checkpoint",
        str(run.selection),
        "--paper-selection-sha256",
        checksum,
    ]
    assert invoke(monkeypatch, command) == 2
    assert run.state_path.read_bytes() == before and not generator.client.calls


@pytest.mark.parametrize("with_unrelated_reader", [False, True])
def test_cli_missing_retained_manifest_rejected_before_priority_recovery(
    tmp_path, monkeypatch, with_unrelated_reader
):
    from sage_vllm_daily.contracts.paper_screening import reader_checkpoint_valid
    from sage_vllm_daily.daily_report import cli as report_cli

    run = retained_run(tmp_path, monkeypatch, count=1, prs=1)
    before = run.state_path.read_bytes()
    state = json.loads(before)
    assert state["priority_plan"]["status"] == "selection_failed"
    recovery, checksum, _ = recovery_file(
        tmp_path / "approved-priority.json", run.state_path, state, selected=[]
    )
    (run.root / "manifest.json").unlink()
    output = tmp_path / "rejected-cli"
    command = [
        "python",
        "entrypoint.py",
        "assemble-report",
        "--date",
        str(DAY),
        "--input",
        str(run.path),
        "--source-collection",
        str(run.archive),
        "--output",
        str(output),
        "--model",
        "--backend",
        "opencode-go",
        "--direct-reader-writing",
        "--paper-selection-checkpoint",
        str(run.selection),
        "--paper-selection-sha256",
        sha(run.selection.read_bytes()),
        "--priority-plan-recovery",
        str(recovery),
        "--priority-plan-recovery-sha256",
        checksum,
        "--model-state-dir",
        str(run.state_dir),
    ]
    if with_unrelated_reader:
        reader = tmp_path / "foreign-reader"
        fields = {
            key: "Synthetic text"
            for key in ("title_zh", "problem", "optimization", "effects_and_limits")
        }
        write(
            reader / "reader-entries.json",
            {"not-an-active-card": {"fields": fields, "source_sha256": "a" * 64}},
        )
        write(
            reader / "reader-delivery.json",
            {"not-an-active-card": {"receipt": {"source_sha256": "a" * 64}}},
        )
        assert reader_checkpoint_valid(reader)
        command += ["--reader-checkpoint", str(reader)]
    generator = OfflineHybrid(run.state_dir)
    monkeypatch.setattr(report_cli, "personal_api_key", lambda config: "offline-test")
    monkeypatch.setattr(report_cli, "report_generator", lambda *args, **kwargs: generator)

    assert invoke(monkeypatch, command) == 2
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["status"] == "failed" and manifest["stage"] == "input"
    assert run.state_path.read_bytes() == before
    assert json.loads(run.state_path.read_bytes())["priority_plan"]["status"] == "selection_failed"
    assert not generator.client.calls and not generator.deep_client.calls


def partial_reader_run(tmp_path, monkeypatch):
    """Let the real pipeline persist one verified receipt and an interrupted paper."""
    from sage_vllm_daily.contracts.paper_screening import reader_checkpoint_valid

    class InterruptedReader(OfflineHybrid):
        def draft_reader_entry(self, *args, **kwargs):
            if self.called:
                raise ValueError("Offline interruption after one valid entry")
            return super().draft_reader_entry(*args, **kwargs)

    run = retained_run(tmp_path, monkeypatch, count=1, prs=1)
    monkeypatch.setenv("SAGE_DAILY_MIN_COMPLETION_RATIO", "0.5")
    run.locked_state = run.state_path.read_bytes()
    reader = run.root / "daily-report"
    reader.rename(run.root / "pre-reader-failure")
    recovery, checksum, _ = recovery_file(
        tmp_path / "approved-priority.json",
        run.state_path,
        json.loads(run.locked_state),
        selected=[],
    )
    run_daily_report(
        run.path,
        reader,
        InterruptedReader(run.state_dir),
        day=DAY,
        source_collection_path=run.archive,
        direct_reader_writing=True,
        paper_selection_checkpoint=run.selection,
        paper_selection_sha256=sha(run.selection.read_bytes()),
        priority_plan_recovery=recovery,
        priority_plan_recovery_sha256=checksum,
    )
    manifest = json.loads((reader / "manifest.json").read_bytes())
    assert manifest["status"] == "internal_partial" and manifest["stage"] == "export_checks"
    assert manifest["delivery_result"]["state"] == "partial_draft"
    deliveries = json.loads((reader / "reader-delivery.json").read_bytes())
    assert len(run.cards) == 2
    assert sum(row["receipt"]["status"] == "verified" for row in deliveries.values()) == 1
    assert reader_checkpoint_valid(reader)
    run.reader = reader
    return run


def reader_assembly_command(run, output, reader):
    return [
        "python",
        "entrypoint.py",
        "assemble-report",
        "--date",
        str(DAY),
        "--input",
        str(run.path),
        "--source-collection",
        str(run.archive),
        "--output",
        str(output),
        "--model",
        "--backend",
        "opencode-go",
        "--direct-reader-writing",
        "--paper-selection-checkpoint",
        str(run.selection),
        "--paper-selection-sha256",
        sha(run.selection.read_bytes()),
        "--model-state-dir",
        str(run.state_dir),
        "--reader-checkpoint",
        str(reader),
    ]


@pytest.mark.parametrize("prior_status", ["partial_draft", "complete_with_pending", "failed"])
def test_cli_retained_normal_reuses_genuine_partial_reader(tmp_path, monkeypatch, prior_status):
    from sage_vllm_daily.daily_report import cli as report_cli

    run = partial_reader_run(tmp_path, monkeypatch)
    if prior_status != "complete_with_pending":
        manifest = json.loads((run.reader / "manifest.json").read_bytes())
        manifest.update(status=prior_status)
        if prior_status == "failed":
            manifest.update(stage="reader_projection", error_type="ValueError")
        write(run.reader / "manifest.json", manifest)
    before = run.state_path.read_bytes()
    output = tmp_path / "resumed-cli"
    generator = OfflineHybrid(run.state_dir)
    monkeypatch.setattr(report_cli, "personal_api_key", lambda config: "offline-test")
    monkeypatch.setattr(report_cli, "report_generator", lambda *args, **kwargs: generator)

    assert invoke(monkeypatch, reader_assembly_command(run, output, run.reader)) == 0
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["stage"] == "export_checks"
    assert manifest["reader_reused_drafts"] == manifest["reader_reused_reviews"] == 1
    assert manifest["reader_delivery"]["verified"] == 2
    assert len(generator.called) == 1
    assert run.state_path.read_bytes() == before
    assert not generator.client.calls and not generator.deep_client.calls


@pytest.mark.parametrize(
    "fault",
    [
        "unrelated",
        "source_hash",
        "unverified",
        "receipt_fields",
        "receipt_provenance",
        "manifest",
        "job",
        "inventory",
        "initial_missing",
        "initial_incomplete",
        "initial_running",
        "analysis_receipts",
        "report_manifest",
        "report_stage",
        "no_reader",
    ],
)
def test_cli_partial_reader_requires_current_verified_sources_before_priority_recovery(
    tmp_path, monkeypatch, fault
):
    from sage_vllm_daily.contracts.paper_screening import reader_checkpoint_valid
    from sage_vllm_daily.daily_report import cli as report_cli

    run = partial_reader_run(tmp_path, monkeypatch)
    reader = tmp_path / "reader-copy"
    entries = json.loads((run.reader / "reader-entries.json").read_bytes())
    deliveries = json.loads((run.reader / "reader-delivery.json").read_bytes())
    cid = next(cid for cid, row in deliveries.items() if row["receipt"]["status"] == "verified")
    entries, deliveries = {cid: entries[cid]}, {cid: deliveries[cid]}
    if fault == "unrelated":
        entries = {"not-an-active-card": entries[cid]}
        deliveries = {"not-an-active-card": deliveries[cid]}
    elif fault == "source_hash":
        entries[cid]["source_sha256"] = deliveries[cid]["receipt"]["source_sha256"] = "a" * 64
    elif fault == "unverified":
        deliveries[cid]["receipt"]["status"] = "needs_revision"
    elif fault == "receipt_fields":
        deliveries[cid]["final"]["problem"] += " Changed prose."
    elif fault == "receipt_provenance":
        deliveries[cid]["receipt"]["key_facts"][0]["citations"][0]["source_id"] = "foreign-source"
    elif fault in {"manifest", "job", "inventory", "initial_missing", "analysis_receipts"}:
        paths = {
            "manifest": run.root / "manifest.json",
            "job": run.root.parents[2] / "job.json",
            "inventory": run.root / "pr-inventory.json",
            "initial_missing": run.checkpoint,
            "analysis_receipts": run.root / "analysis-receipts.json",
        }
        paths[fault].unlink()
    elif fault in {"initial_incomplete", "initial_running"}:
        initial = json.loads(run.checkpoint.read_bytes())
        if fault == "initial_running":
            initial["status"] = "running"
        else:
            initial["analysis_receipts"] = []
        write(run.checkpoint, initial)
    elif fault == "report_manifest":
        (run.reader / "manifest.json").unlink()
    elif fault == "report_stage":
        manifest = json.loads((run.reader / "manifest.json").read_bytes())
        manifest.update(status="failed", stage="input")
        write(run.reader / "manifest.json", manifest)
    write(reader / "reader-entries.json", entries)
    write(reader / "reader-delivery.json", deliveries)
    # This passes the structural precheck, including the unrelated active-looking receipt.
    assert reader_checkpoint_valid(reader)
    run.state_path.write_bytes(run.locked_state)
    before = run.state_path.read_bytes()
    recovery, checksum, _ = recovery_file(
        tmp_path / "retry-priority.json", run.state_path, json.loads(before), selected=[]
    )
    output = tmp_path / "rejected-partial-cli"
    command = reader_assembly_command(run, output, reader)
    if fault == "no_reader":
        del command[-2:]
    command += [
        "--priority-plan-recovery",
        str(recovery),
        "--priority-plan-recovery-sha256",
        checksum,
    ]
    generator = OfflineHybrid(run.state_dir)
    monkeypatch.setattr(report_cli, "personal_api_key", lambda config: "offline-test")
    monkeypatch.setattr(report_cli, "report_generator", lambda *args, **kwargs: generator)

    assert invoke(monkeypatch, command) == 2
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["status"] == "failed" and manifest["stage"] == "input"
    assert run.state_path.read_bytes() == before
    assert not generator.called and not generator.client.calls and not generator.deep_client.calls


@pytest.mark.parametrize("products", ["missing", "empty", "invalid", "valid"])
def test_scheduler_only_forwards_real_reader_products(tmp_path, monkeypatch, products):
    run = retained_run(tmp_path, monkeypatch)
    reader = run.root / "daily-report"
    if products != "missing":
        fields = {
            key: "离线正文" for key in ("title_zh", "problem", "optimization", "effects_and_limits")
        }
        entry = {"synthetic": {"fields": fields, "source_sha256": "a" * 64}}
        delivery = {"synthetic": {"receipt": {"source_sha256": "a" * 64}}}
        write(reader / "reader-entries.json", {} if products == "empty" else entry)
        write(reader / "reader-delivery.json", delivery if products == "valid" else {})
    command, _, phase = run.instance._plan(str(DAY), run.record, tmp_path / "attempt-0005", None)
    assert phase == "assemble"
    assert ("--reader-checkpoint" in command) == (products == "valid")
