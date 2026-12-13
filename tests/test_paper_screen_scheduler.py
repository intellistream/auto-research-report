"""Synthetic scheduler boundaries only; no native paper decisions or model calls."""

import copy
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_daily_guidance_entrypoint import (
    DAY,
    retained,
    scheduler,
    write_json,
)
from test_daily_guidance_entrypoint import (
    controller as controller_fixture,
)

NOW = datetime(2000, 1, 2, tzinfo=timezone.utc)


@pytest.fixture
def controller(tmp_path):
    return controller_fixture.__wrapped__(tmp_path)


def audit(*, pending=False, day=DAY):
    # A mocked contract response for state-machine tests, never a native receipt.
    return {
        "schema_version": "paper-high-value-selection/1",
        "day": day,
        "mode": "recovery",
        "status": "pending" if pending else "complete",
        "eligible_card_ids": ["synthetic-paper"],
        "selected_card_ids": [] if pending else ["synthetic-paper"],
        "excluded_card_ids": [],
        "pending_card_ids": ["synthetic-paper"] if pending else [],
    }


def no_call(*args, **kwargs):
    raise AssertionError("No model, worker or report path may be invoked")


def save_retained(instance, record):
    instance.save(
        {"schema_version": 1, "generator_commit": scheduler.FROZEN_COMMIT, "days": {DAY: record}}
    )


def register_worker(instance, job_file):
    job = scheduler.read_json(job_file)
    active = {**job, "attempt_dir": str(job_file.parent)}
    save_retained(
        instance,
        {**active, "status": "running", "job_file": str(job_file), "attempts": [active.copy()]},
    )


def fake_worker(instance, monkeypatch):
    calls = []
    monkeypatch.setattr(scheduler, "private_environment", lambda path: {})
    monkeypatch.setattr(scheduler, "process_identity", lambda pid: None)
    monkeypatch.setattr(instance, "reconcile", lambda *args: None)
    monkeypatch.setattr(
        scheduler.subprocess,
        "Popen",
        lambda *args, **kwargs: calls.append((args, kwargs))
        or SimpleNamespace(pid=12345, wait=lambda: 0),
    )
    return calls


def finished_screen(instance, monkeypatch, *, pending=False, returncode=None, with_result=True):
    record, reader = retained(instance)
    before_resume = copy.deepcopy(record["resume"])
    attempt = instance.root / "days" / DAY / "attempts/attempt-0002"
    command, output, phase = instance._plan(DAY, record, attempt, None, paper_screen_only=True)
    selection = scheduler.paper_screen_output(command, instance.root, DAY)
    write_json(selection, audit(pending=pending))
    record.update(
        job_id="synthetic-screen-job",
        status="running",
        command=command,
        phase=phase,
        output_root=str(output),
        attempt_dir=str(attempt),
        started_at=scheduler.stamp(NOW - timedelta(hours=2)),
        paper_screen_only=True,
        paper_screen_selection_path=str(selection),
        paper_screen_input_sha256=scheduler.digest(Path(record["resume"]["cards"])),
        attempts=[{"command": command}],
        candidate={"stale": True},
    )
    if with_result:
        write_json(
            attempt / "result.json",
            {
                "job_id": record["job_id"],
                "day": DAY,
                "returncode": (2 if pending else 0) if returncode is None else returncode,
                "finished_at": scheduler.stamp(NOW),
            },
        )
    monkeypatch.setattr(
        scheduler,
        "validate_paper_selection",
        lambda path, cards, **kwargs: scheduler.read_json(path),
    )
    monkeypatch.setattr(scheduler, "candidate_paths", no_call)
    monkeypatch.setattr(scheduler, "check_program_output", no_call)
    monkeypatch.setattr(scheduler, "discover_resume", no_call)
    monkeypatch.setattr(scheduler, "process_alive", lambda *args: False)
    monkeypatch.setattr(scheduler, "is_locked", lambda *args: False)
    return record, reader, selection, before_resume


def test_screen_only_queues_original_assemble_without_report_or_resume_changes(
    controller, monkeypatch
):
    record, reader = retained(controller)
    initial = controller.root / "days" / DAY / "initial/analysis.json"
    write_json(initial, {"status": "complete"})
    record["resume"]["analysis_checkpoint"] = str(initial)
    original_resume = copy.deepcopy(record["resume"])
    save_retained(controller, record)
    before = {path: path.read_bytes() for path in (initial, *reader.iterdir())}
    calls = fake_worker(controller, monkeypatch)
    result = controller.run_once(
        date.fromisoformat(DAY), retry=True, paper_screen_only=True, now=NOW
    )
    job = scheduler.read_json(Path(result["job_file"]))
    assert len(calls) == 1 and job["command"][2] == "assemble-report"
    assert "--paper-screen-only" in job["command"]
    assert not {"--collect", "--analysis-checkpoint", "--source-review"}.intersection(
        job["command"]
    )
    assert job["paper_screen_input_sha256"] == scheduler.digest(reader / "cards.jsonl")
    assert (
        Path(job["paper_screen_selection_path"])
        .as_posix()
        .endswith("daily-report.paper-screen/selection.json")
    )
    assert result["resume"] == original_resume
    assert before == {path: path.read_bytes() for path in before}
    assert not Path(job["command"][job["command"].index("--output") + 1]).exists()


def evidence_packet(instance):
    source = instance.root / "supplement"
    source.mkdir(parents=True)
    for name, raw in (("paper.html", b"synthetic archived HTML"), ("http.json", b"[]")):
        (source / name).write_bytes(raw)
    files = {name: scheduler.digest(source / name) for name in ("paper.html", "http.json")}
    value = {
        "schema_version": "paper-screen-evidence/1",
        "source_files": {str(source / name): checksum for name, checksum in files.items()},
        "candidates": {
            "synthetic-paper": {
                "supplements": [
                    {
                        "source_root": str(source),
                        "source_files": files,
                        "source_spec": {
                            "body": "paper.html",
                            "http_receipts": "http.json",
                            "locators": ["S1"],
                        },
                    }
                ]
            }
        },
    }
    path = instance.root / "paper-evidence.json"
    write_json(path, value)
    return path, source, value


def test_screen_only_evidence_is_hash_bound_in_original_command_job_and_attempt(
    controller, monkeypatch
):
    record, _ = retained(controller)
    original = copy.deepcopy(record["resume"])
    save_retained(controller, record)
    path, _, _ = evidence_packet(controller)
    calls = fake_worker(controller, monkeypatch)
    result = controller.run_once(
        date.fromisoformat(DAY),
        retry=True,
        paper_screen_only=True,
        paper_screen_evidence=path,
        now=NOW,
    )
    job = scheduler.read_json(Path(result["job_file"]))
    assert len(calls) == 1 and result["resume"] == original
    for owner in (job, result, result["attempts"][-1]):
        assert owner["paper_screen_evidence"] == str(path)
        assert owner["paper_screen_evidence_sha256"] == scheduler.digest(path)
    command = job["command"]
    assert command[command.index("--paper-screen-evidence") + 1] == str(path)
    assert command[command.index("--paper-screen-evidence-sha256") + 1] == scheduler.digest(path)
    assert "--paper-screen-only" in command and "--source-review" not in command


@pytest.mark.parametrize(
    "change", ["not_only", "not_retry", "no_day", "source_review", "selection"]
)
def test_evidence_requires_explicit_dated_only_retry_before_state_or_worker(
    controller, monkeypatch, change
):
    options = {"retry": True, "paper_screen_only": True, "paper_screen_evidence": Path("unused")}
    requested = date.fromisoformat(DAY)
    if change == "not_only":
        options["paper_screen_only"] = False
    elif change == "not_retry":
        options["retry"] = False
    elif change == "no_day":
        requested = None
    elif change == "source_review":
        options["source_review"] = Path("unused")
    else:
        options["paper_selection_checkpoint"] = Path("unused")
    monkeypatch.setattr(scheduler.subprocess, "Popen", no_call)
    with pytest.raises(ValueError, match="explicit|screening-only|source-review|mutually"):
        controller.run_once(requested, now=NOW, **options)
    assert not controller.state_path.exists()


@pytest.mark.parametrize(
    "change", ["packet", "source", "outside", "unbound", "unbound_null", "escape", "wrong_day"]
)
def test_evidence_packet_and_all_supplement_files_are_immutable_scoped_inputs(
    controller, tmp_path, change
):
    path, source, value = evidence_packet(controller)
    checksum = scheduler.digest(path)
    if change == "packet":
        path.write_bytes(path.read_bytes() + b" ")
    elif change == "source":
        (source / "paper.html").write_bytes(b"changed")
    elif change == "outside":
        outside = tmp_path / "outside.html"
        outside.write_bytes(b"outside")
        value["source_files"][str(outside)] = scheduler.digest(outside)
    elif change in {"unbound", "unbound_null"}:
        value["source_files"].pop(str(source / "paper.html"))
        if change == "unbound_null":
            value["candidates"]["synthetic-paper"]["supplements"][0]["source_files"][
                "paper.html"
            ] = None
    elif change == "escape":
        value["candidates"]["synthetic-paper"]["supplements"][0]["source_files"]["../escape"] = (
            "0" * 64
        )
    else:
        value["day"] = "2000-01-02"
    if change not in {"packet", "source"}:
        write_json(path, value)
        checksum = scheduler.digest(path)
    with pytest.raises(ValueError, match="changed|outside|hash-bound|escapes|dated"):
        scheduler.check_paper_screen_evidence(path, controller.root, DAY, checksum)


def test_evidence_plan_requires_queued_checksum_and_rechecks_drift(controller):
    record, _ = retained(controller)
    path, _, _ = evidence_packet(controller)
    options = {"paper_screen_only": True, "paper_screen_evidence": path}
    with pytest.raises(ValueError, match="scheduled checksum"):
        controller._plan(DAY, record, controller.root / "attempt", None, **options)
    options["paper_screen_evidence_sha256"] = scheduler.digest(path)
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="evidence changed"):
        controller._plan(DAY, record, controller.root / "attempt", None, **options)


@pytest.mark.parametrize("change", ["packet", "source", "command", "missing_checksum"])
def test_worker_rechecks_evidence_before_generator_or_credentials(controller, monkeypatch, change):
    path, source, _ = evidence_packet(controller)
    checksum = scheduler.digest(path)
    command = [
        "python",
        "assemble-report",
        "--paper-screen-only",
        "--paper-screen-evidence",
        str(path),
        "--paper-screen-evidence-sha256",
        checksum,
    ]
    job = controller.root / "attempt/job.json"
    write_json(
        job,
        {
            "job_id": "synthetic-evidence-worker",
            "day": DAY,
            "data_dir": str(controller.root),
            "command": command,
            "paper_screen_evidence": str(path),
            "paper_screen_evidence_sha256": checksum,
        },
    )
    if change == "packet":
        path.write_bytes(path.read_bytes() + b" ")
    elif change == "source":
        (source / "paper.html").write_bytes(b"changed")
    else:
        value = scheduler.read_json(job)
        value["command"][-1] = None if change == "missing_checksum" else "0" * 64
        if change == "missing_checksum":
            value["paper_screen_evidence_sha256"] = None
        write_json(job, value)
    monkeypatch.setattr(scheduler.subprocess, "Popen", no_call)
    monkeypatch.setattr(scheduler, "private_environment", no_call)
    register_worker(controller, job)
    assert scheduler.run_worker(job) == 1
    result = scheduler.read_json(job.parent / "result.json")
    assert result["error_type"] == "ValueError"


@pytest.mark.parametrize(
    "options",
    [
        {"paper_screen_only": True},
        {"paper_selection_checkpoint": Path("unused")},
        {"retry": True, "paper_screen_only": True, "paper_selection_checkpoint": Path("unused")},
        {"retry": True, "paper_screen_only": True, "source_review": Path("unused")},
    ],
)
def test_explicit_retry_and_mutual_exclusion_fail_before_state_or_worker(
    controller, monkeypatch, options
):
    monkeypatch.setattr(scheduler.subprocess, "Popen", no_call)
    with pytest.raises(ValueError, match="explicit|mutually|source-review"):
        controller.run_once(date.fromisoformat(DAY), now=NOW, **options)
    assert not controller.state_path.exists()


def test_screen_only_requires_explicit_day_and_retained_original_inputs(controller, monkeypatch):
    monkeypatch.setattr(scheduler.subprocess, "Popen", no_call)
    with pytest.raises(ValueError, match="dated"):
        controller.run_once(retry=True, paper_screen_only=True, now=NOW)
    with pytest.raises(ValueError, match="retained Cards"):
        controller._plan(
            DAY, {"resume": {}}, controller.root / "attempt", None, paper_screen_only=True
        )
    record, _ = retained(controller)
    record["resume"].pop("reader_checkpoint")
    with pytest.raises(ValueError, match="retained Cards"):
        controller._plan(DAY, record, controller.root / "attempt", None, paper_screen_only=True)


@pytest.mark.parametrize("kind", ["outside", "directory", "missing", "symlink"])
def test_selection_input_must_be_regular_and_inside_data(controller, tmp_path, monkeypatch, kind):
    path = controller.root / "selection.json"
    if kind == "outside":
        path = tmp_path / "outside.json"
        write_json(path, audit())
    elif kind == "directory":
        path.mkdir(parents=True)
    elif kind == "symlink":
        target = controller.root / "target.json"
        write_json(target, audit())
        try:
            path.symlink_to(target)
        except OSError:
            pytest.skip("Symlinks unavailable")
    monkeypatch.setattr(scheduler.subprocess, "Popen", no_call)
    with pytest.raises(ValueError, match="regular|outside"):
        controller.run_once(
            date.fromisoformat(DAY), retry=True, paper_selection_checkpoint=path, now=NOW
        )
    assert not controller.state_path.exists()


def test_checkpoint_plan_binds_hash_and_validates_exact_retained_inputs(controller, monkeypatch):
    record, reader = retained(controller)
    selection = controller.root / "selection.json"
    write_json(selection, audit())
    calls = []

    def validate(path, cards, **kwargs):
        calls.append((path, cards, kwargs))
        return audit()

    monkeypatch.setattr(scheduler, "validate_paper_selection", validate)
    command, _, _ = controller._plan(
        DAY,
        record,
        controller.root / "attempt",
        None,
        paper_selection_checkpoint=selection,
        paper_selection_sha256=scheduler.digest(selection),
    )
    assert command[command.index("--paper-selection-checkpoint") + 1] == str(selection)
    assert command[command.index("--paper-selection-sha256") + 1] == scheduler.digest(selection)
    assert calls[0][1] == reader / "cards.jsonl"
    assert calls[0][2]["reader_checkpoint"] == reader
    assert calls[0][2]["generator_src"] == controller.config.source_dir / "src"
    with pytest.raises(ValueError, match="changed while planning"):
        controller._plan(
            DAY,
            record,
            controller.root / "attempt",
            None,
            paper_selection_checkpoint=selection,
            paper_selection_sha256="0" * 64,
        )
    monkeypatch.setattr(
        scheduler, "validate_paper_selection", lambda *args, **kwargs: audit(pending=True)
    )
    command, _, _ = controller._plan(
        DAY,
        record,
        controller.root / "attempt",
        None,
        paper_selection_checkpoint=selection,
        paper_selection_sha256=scheduler.digest(selection),
    )
    assert "--paper-selection-checkpoint" in command


def test_only_arxiv_normal_plans_enable_the_high_value_operator(controller):
    record, _ = retained(controller)
    command, _, _ = controller._plan(DAY, record, controller.root / "attempt", None)
    assert "--paper-high-value-screen" not in command
    controller.config = replace(controller.config, arxiv_inference=True)
    command, _, _ = controller._plan(DAY, record, controller.root / "attempt", None)
    assert command.count("--paper-high-value-screen") == 1
    command, _, _ = controller._plan(DAY, {"resume": {}}, controller.root / "attempt", None)
    assert command.count("--paper-high-value-screen") == 1
    (
        controller.root / "days" / DAY / "collections" / DAY / "collect-original/manifest.json"
    ).unlink()
    command, _, _ = controller._plan(DAY, {"resume": {}}, controller.root / "attempt", None)
    assert "--arxiv-inference" in command and command.count("--paper-high-value-screen") == 1


@pytest.mark.parametrize("pending", [False, True])
def test_complete_and_pending_selection_both_stop_before_candidate_paths(
    controller, monkeypatch, pending
):
    record, _, selection, original_resume = finished_screen(
        controller, monkeypatch, pending=pending
    )
    controller.reconcile(record, DAY, NOW)
    assert record["status"] == "review_blocked" and record["source_qa"] == "pending"
    assert "before assembly" in record["last_error"]
    assert not record.get("candidate") and not record.get("retry_after")
    assert {key: record["resume"][key] for key in original_resume} == original_resume
    assert record["resume"]["paper_selection_checkpoint"] == str(selection)
    assert record["resume"]["paper_selection_sha256"] == scheduler.digest(selection)
    assert record["attempts"][-1]["paper_selection_sha256"] == scheduler.digest(selection)
    controller.reconcile(record, DAY, NOW)
    assert record["status"] == "review_blocked"
    assert not (selection.parent.parent / "daily-report").exists()


def test_exit_status_conflict_and_changed_input_never_become_selection_ready(
    controller, monkeypatch
):
    record, _, _, _ = finished_screen(controller, monkeypatch, pending=True, returncode=0)
    controller.reconcile(record, DAY, NOW)
    assert record["status"] == "review_blocked" and "checks failed" in record["last_error"]
    assert "paper_selection_checkpoint" not in record["resume"]
    record, reader, _, _ = finished_screen(controller, monkeypatch)
    (reader / "cards.jsonl").write_text("changed original input", encoding="utf-8")
    controller.reconcile(record, DAY, NOW)
    assert record["status"] == "review_blocked" and "checks failed" in record["last_error"]


def test_interrupted_only_worker_can_retain_selection_but_never_ready_report(
    controller, monkeypatch
):
    record, _, _, _ = finished_screen(controller, monkeypatch, with_result=False)
    controller.reconcile(record, DAY, NOW)
    assert record["status"] == "review_blocked"
    assert record["last_exit_code"] is None and record["recovered_without_exit_receipt"] is True


def test_changed_selection_invalidates_its_review_checkpoint(controller, monkeypatch):
    record, _, selection, _ = finished_screen(controller, monkeypatch)
    controller.reconcile(record, DAY, NOW)
    write_json(selection, audit(pending=True))
    controller.reconcile(record, DAY, NOW)
    assert record["status"] == "review_blocked" and "archive changed" in record["last_error"]


def test_success_shortcut_compares_selection_hash(controller, monkeypatch):
    record, _ = retained(controller)
    selection = controller.root / "selection.json"
    write_json(selection, audit())
    record.update(status="review_ready", paper_selection_sha256=scheduler.digest(selection))
    save_retained(controller, record)
    calls = fake_worker(controller, monkeypatch)
    monkeypatch.setattr(scheduler, "validate_paper_selection", lambda *args, **kwargs: audit())
    first = controller.run_once(
        date.fromisoformat(DAY), retry=True, paper_selection_checkpoint=selection, now=NOW
    )
    assert first["status"] == "review_ready" and calls == []
    write_json(selection, {**audit(), "fixture_revision": 2})
    second = controller.run_once(
        date.fromisoformat(DAY), retry=True, paper_selection_checkpoint=selection, now=NOW
    )
    assert second["status"] == "running" and len(calls) == 1
    job = scheduler.read_json(Path(second["job_file"]))
    assert job["paper_selection_sha256"] == scheduler.digest(selection)


def test_same_selection_success_shortcut_revalidates_nested_archive_inputs(controller, monkeypatch):
    record, _ = retained(controller)
    selection = controller.root / "selection.json"
    write_json(selection, audit())
    record.update(status="review_ready", paper_selection_sha256=scheduler.digest(selection))
    save_retained(controller, record)
    calls = fake_worker(controller, monkeypatch)
    checked = []

    def changed_archive(*args, **kwargs):
        checked.append((args, kwargs))
        raise ValueError("Paper selection archive input changed")

    monkeypatch.setattr(scheduler, "validate_paper_selection", changed_archive)
    with pytest.raises(ValueError, match="archive input changed"):
        controller.run_once(
            date.fromisoformat(DAY), retry=True, paper_selection_checkpoint=selection, now=NOW
        )
    assert len(checked) == 1 and calls == []
    assert controller.load()["days"][DAY]["attempts"] == record["attempts"]


def test_success_shortcut_rejects_selection_change_during_archive_validation(
    controller, monkeypatch
):
    record, _ = retained(controller)
    selection = controller.root / "selection.json"
    write_json(selection, audit())
    record.update(status="review_ready", paper_selection_sha256=scheduler.digest(selection))
    save_retained(controller, record)
    calls = fake_worker(controller, monkeypatch)

    def changed_selection(*args, **kwargs):
        write_json(selection, {**audit(), "changed_during_validation": True})
        return audit()

    monkeypatch.setattr(scheduler, "validate_paper_selection", changed_selection)
    with pytest.raises(ValueError, match="changed while checking"):
        controller.run_once(
            date.fromisoformat(DAY), retry=True, paper_selection_checkpoint=selection, now=NOW
        )
    assert calls == []


def test_scheduler_cli_forwards_explicit_paper_recovery_options(monkeypatch, tmp_path, capsys):
    calls = []
    monkeypatch.setattr(scheduler.Config, "load", lambda path: object())
    monkeypatch.setattr(
        scheduler,
        "Scheduler",
        lambda config: SimpleNamespace(
            run_once=lambda *args, **kwargs: calls.append(kwargs) or {"status": "review_blocked"}
        ),
    )
    assert (
        scheduler.main(
            [
                "--config",
                str(tmp_path / "config"),
                "run-once",
                "--date",
                DAY,
                "--retry",
                "--paper-screen-only",
            ]
        )
        == 1
    )
    assert calls[-1]["paper_screen_only"] is True
    path = tmp_path / "selection.json"
    assert (
        scheduler.main(
            [
                "--config",
                str(tmp_path / "config"),
                "run-once",
                "--date",
                DAY,
                "--retry",
                "--paper-selection-checkpoint",
                str(path),
            ]
        )
        == 1
    )
    assert calls[-1]["paper_selection_checkpoint"] == path
    evidence = tmp_path / "evidence.json"
    assert (
        scheduler.main(
            [
                "--config",
                str(tmp_path / "config"),
                "run-once",
                "--date",
                DAY,
                "--retry",
                "--paper-screen-only",
                "--paper-screen-evidence",
                str(evidence),
            ]
        )
        == 1
    )
    assert calls[-1]["paper_screen_evidence"] == evidence
    assert calls[-1]["paper_screen_only"] is True
    assert "review_blocked" in capsys.readouterr().out


def test_selection_contract_uses_configured_stdlib_source_and_bounds_all_file_refs(controller):
    source = controller.config.source_dir / "src"
    contract = source / "sage_vllm_daily/contracts/paper_screening.py"
    contract.parent.mkdir(parents=True)
    contract.write_text(
        "import json\nfrom pathlib import Path\n"
        "def selection_references(path): return json.loads(Path(path).read_text())['files_sha256']\n"
        "def validate_selection(path, cards, **kwargs):\n"
        " assert kwargs['reader_checkpoint'] is None\n"
        " assert callable(kwargs['source_snapshot_replay'])\n"
        " return json.loads(Path(path).read_text())\n",
        encoding="utf-8",
    )
    record, reader = retained(controller)
    selection = controller.root / "selection.json"
    reference = reader / "cards.jsonl"
    value = {**audit(), "files_sha256": {str(reference): scheduler.digest(reference)}}
    inputs = controller.root / "inputs.json"
    write_json(inputs, {"reader_checkpoint_ref": {"path": str(reader)}})
    value["inputs_ref"] = {"path": str(inputs), "sha256": scheduler.digest(inputs)}
    write_json(selection, value)
    kwargs = {
        "day": DAY,
        "collection": reader,
        "reader_checkpoint": reader,
        "generator_src": source,
        "data_root": controller.root,
    }
    assert scheduler.validate_paper_selection(selection, reference, **kwargs) == value
    outside = controller.root.parent / "outside-evidence.json"
    write_json(outside, {})
    write_json(selection, {**value, "files_sha256": {str(outside): scheduler.digest(outside)}})
    with pytest.raises(ValueError, match="outside"):
        scheduler.validate_paper_selection(selection, reference, **kwargs)
    write_json(selection, {**value, "files_sha256": {str(reference): "0" * 64}})
    with pytest.raises(ValueError, match="archive input changed"):
        scheduler.validate_paper_selection(selection, reference, **kwargs)


def test_paper_selection_uses_active_source_replay_callback(controller, monkeypatch):
    source = controller.config.source_dir / "src"
    contract = source / "sage_vllm_daily/contracts/paper_screening.py"
    contract.parent.mkdir(parents=True)
    contract.write_text(
        "import json\nfrom pathlib import Path\n"
        "def selection_references(path): return json.loads(Path(path).read_text())['files_sha256']\n"
        "def validate_selection(path, cards, **kwargs):\n"
        " kwargs['source_snapshot_replay']({'snapshot':1}, {'candidate':2}, [b'raw'])\n"
        " return json.loads(Path(path).read_text())\n",
        encoding="utf-8",
    )
    record, reader = retained(controller)
    selection = controller.root / "selection.json"
    reference = reader / "cards.jsonl"
    value = {**audit(), "files_sha256": {str(reference): scheduler.digest(reference)}}
    inputs = controller.root / "inputs.json"
    write_json(inputs, {"reader_checkpoint_ref": {"path": str(reader)}})
    value["inputs_ref"] = {"path": str(inputs), "sha256": scheduler.digest(inputs)}
    write_json(selection, value)
    calls = []
    original_run_path = scheduler.runpy.run_path

    def loader(path):
        if Path(path).name == "coverage_gate.py":
            return {
                "paper_selection_source_replay": lambda active: (
                    lambda *args: calls.append((active, args))
                )
            }
        return original_run_path(path)

    monkeypatch.setattr(scheduler.runpy, "run_path", loader)
    assert (
        scheduler.validate_paper_selection(
            selection,
            reference,
            day=DAY,
            collection=reader,
            reader_checkpoint=reader,
            generator_src=source,
            data_root=controller.root,
        )
        == value
    )
    assert calls == [(source, ({"snapshot": 1}, {"candidate": 2}, [b"raw"]))]


def normal_pending(instance, monkeypatch):
    record, _ = retained(instance)
    attempt = instance.root / "days" / DAY / "attempts/attempt-normal"
    output = attempt / "generate"
    stage = output / DAY / "live-synthetic.paper-screen"
    parent = stage / "parent-cards.jsonl"
    parent.parent.mkdir(parents=True)
    parent.write_text('{"subject_id":"synthetic-paper"}\n', encoding="utf-8")
    inputs = stage / "inputs.json"
    write_json(
        inputs, {"parent_cards_ref": {"path": str(parent), "sha256": scheduler.digest(parent)}}
    )
    selection = stage / "selection.json"
    write_json(
        selection,
        {
            **audit(pending=True),
            "mode": "normal",
            "inputs_ref": {"path": str(inputs), "sha256": scheduler.digest(inputs)},
        },
    )
    record.update(
        status="running",
        job_id="synthetic-normal",
        command=[
            "python",
            "entrypoint.py",
            "run",
            "--paper-high-value-screen",
            "--output",
            str(output),
        ],
        output_root=str(output),
        attempt_dir=str(attempt),
        started_at=scheduler.stamp(NOW),
        attempts=[{}],
    )
    write_json(
        attempt / "result.json",
        {
            "job_id": record["job_id"],
            "day": DAY,
            "returncode": 2,
            "finished_at": scheduler.stamp(NOW),
        },
    )
    monkeypatch.setattr(
        scheduler,
        "validate_paper_selection",
        lambda path, cards, **kwargs: scheduler.read_json(path),
    )
    monkeypatch.setattr(scheduler, "candidate_paths", no_call)
    monkeypatch.setattr(scheduler, "check_program_output", no_call)
    monkeypatch.setattr(scheduler, "discover_resume", no_call)
    return record, selection, parent


def test_normal_pending_stops_before_analysis_and_preserves_previous_resume(
    controller, monkeypatch
):
    record, selection, _ = normal_pending(controller, monkeypatch)
    previous_resume = copy.deepcopy(record["resume"])
    controller.reconcile(record, DAY, NOW)
    assert record["status"] == "failed" and record["source_qa"] == "pending"
    assert record["resume"] == previous_resume
    assert record["paper_selection"]["mode"] == "normal"
    assert record["paper_selection"]["sha256"] == scheduler.digest(selection)
    assert record["legacy_pending_reuse"] is True
    assert "before analysis" in record["last_error"]
    assert "candidate" not in record and "retry_after" in record
    controller.reconcile(record, DAY, NOW)
    assert record["status"] == "failed"


@pytest.mark.parametrize("change", ["valid", "checksum", "resume"])
def test_legacy_pending_automatic_next_job_reuses_real_sealed_selection(
    controller, monkeypatch, change
):
    record, _, _ = resolved_normal(controller, monkeypatch)
    selection = Path(record["paper_selection"]["path"])
    original = copy.deepcopy(record["paper_selection"])
    before = {path: path.read_bytes() for path in selection.parent.rglob("*") if path.is_file()}
    record.update(
        status="failed",
        legacy_pending_reuse=True,
        command=["python", "entrypoint.py", "run", "--paper-high-value-screen"],
        attempts=[
            dict(
                paper_selection_output=original["path"],
                paper_selection_sha256=original["sha256"],
                paper_selection_status="pending",
                returncode=2,
            )
        ],
        last_exit_code=2,
        retry_after=scheduler.stamp(NOW - timedelta(seconds=1)),
    )
    if change == "checksum":
        record["paper_selection"]["sha256"] = "0" * 64
    elif change == "resume":
        record["resume"] = {"cards": "unrelated"}
    save_retained(controller, record)
    calls = fake_worker(controller, monkeypatch)
    # No new screening or source acquisition can occur while planning/reusing.
    import test_resolve_paper_screen_once as resolver

    monkeypatch.setattr(resolver.operator, "_screen", no_call)
    monkeypatch.setattr(resolver.operator, "LLMClient", no_call)
    result = controller.run_once(now=NOW + timedelta(seconds=901))
    if change == "valid":
        assert result["status"] == "running" and len(calls) == 1
        job = scheduler.read_json(Path(result["job_file"]))
        command = job["command"]
        assert command[command.index("--paper-selection-checkpoint") + 1] == str(selection)
        assert command[command.index("--paper-selection-sha256") + 1] == original["sha256"]
        assert "--collection" in command and "--collect" not in command
        assert job["paper_selection_pending_proof"] == original
        assert scheduler.read_json(selection)["pending_card_ids"] == original["pending_card_ids"]
    else:
        assert result["status"] == "review_blocked" and not calls
        assert f"run-once --date {DAY} --retry --paper-selection-checkpoint" in result["last_error"]
        assert "retry_after" not in result
    assert before == {path: path.read_bytes() for path in before}


@pytest.mark.parametrize(
    "kind",
    [
        "new",
        "new-invalid",
        "old-failed",
        "main-blocked",
        "main-explicit",
        "unrelated-attempt",
        "unrelated-command",
        "no-file",
        "no-proof",
        "malformed-proof",
    ],
)
def test_persisted_legacy_pending_versions_inherit_only_the_original_sealed_selection(
    controller, monkeypatch, kind
):
    record, _, _ = resolved_normal(controller, monkeypatch)
    controller.config = replace(controller.config, arxiv_inference=True)
    proof = copy.deepcopy(record["paper_selection"])
    record.update(
        status="review_blocked" if kind.startswith("main") else "failed",
        source_qa="pending",
        last_exit_code=2,
        command=["python", "entrypoint.py", "run", "--paper-high-value-screen"],
        attempts=[
            dict(
                paper_selection_output=proof["path"],
                paper_selection_sha256=proof["sha256"],
                paper_selection_status="pending",
                returncode=2,
            )
        ],
    )
    if not kind.startswith("main"):
        record["retry_after"] = scheduler.stamp(NOW - timedelta(seconds=1))
    if kind.startswith("new"):
        record["legacy_pending_reuse"] = True
    if kind == "new-invalid":
        record["paper_selection"]["sha256"] = "0" * 64
    elif kind == "unrelated-attempt":
        record["attempts"][-1]["paper_selection_output"] = "unrelated"
    elif kind == "unrelated-command":
        record["command"] = ["python", "entrypoint.py", "resolve-paper-screen-once"]
    elif kind == "no-file":
        Path(proof["path"]).unlink()
    elif kind == "no-proof":
        record.pop("paper_selection")
    elif kind == "malformed-proof":
        record["paper_selection"] = None
    save_retained(controller, record)
    before = controller.state_path.read_bytes()
    real_reconcile = controller.reconcile
    calls = fake_worker(controller, monkeypatch)
    monkeypatch.setattr(
        controller, "reconcile", lambda *args: None if calls else real_reconcile(*args)
    )
    # Planning is mechanical; any attempted fresh screening or acquisition fails.
    import test_resolve_paper_screen_once as resolver

    monkeypatch.setattr(resolver.operator, "_screen", no_call)
    monkeypatch.setattr(resolver.operator, "LLMClient", no_call)
    kwargs = (
        {"requested": date.fromisoformat(DAY), "retry": True} if kind == "main-explicit" else {}
    )
    result = controller.run_once(now=NOW + timedelta(seconds=901), **kwargs)
    if kind in {"new", "old-failed", "main-explicit"}:
        assert len(calls) == 1 and result["status"] == "running"
        job = scheduler.read_json(Path(result["job_file"]))
        command = job["command"]
        assert command[command.index("--paper-selection-checkpoint") + 1] == proof["path"]
        assert command[command.index("--paper-selection-sha256") + 1] == proof["sha256"]
        assert job["paper_selection_pending_proof"] == proof
        assert "--collection" in command and "--collect" not in command
    elif kind == "main-blocked":
        assert not calls and result["status"] == "not_due"
        assert controller.state_path.read_bytes() == before
    else:
        assert not calls and result["status"] == "review_blocked"
        assert "retry_after" not in result
        assert f"run-once --date {DAY} --retry --paper-selection-checkpoint" in result["last_error"]


def _broken_pending_record(controller, status, fault):
    selection = controller.root / "old-selection.json"
    write_json(selection, {"status": "pending", "day": DAY})
    proof = dict(
        mode="normal",
        status="pending",
        path=str(selection),
        sha256=scheduler.digest(selection),
        pending_card_ids=["arxiv:2610.00001@v1"],
    )
    record = dict(
        status=status,
        source_qa="pending",
        command=["python", "entrypoint.py", "run", "--paper-high-value-screen"],
        last_exit_code=2,
        resume={},
        paper_selection=proof,
        automatic_attempts=1,
        attempts=[
            dict(
                paper_selection_output=proof["path"],
                paper_selection_sha256=proof["sha256"],
                paper_selection_status="pending",
                returncode=2,
            )
        ],
    )
    if status == "failed":
        record["retry_after"] = scheduler.stamp(NOW - timedelta(seconds=1))
    if fault == "absent":
        record.pop("paper_selection")
    elif fault == "null":
        record["paper_selection"] = None
    elif fault == "not_dict":
        record["paper_selection"] = ["pending"]
    elif fault == "missing_status":
        proof.pop("status")
    elif fault == "missing_mode":
        proof.pop("mode")
    elif fault == "checksum":
        proof["sha256"] = record["attempts"][0]["paper_selection_sha256"] = "0" * 64
    elif fault == "command":
        record["command"] = ["python", "entrypoint.py", "resolve-paper-screen-once"]
    elif fault == "no_attempt":
        record.pop("attempts")
    elif fault == "bad_attempt":
        record["attempts"] = [None]
    elif fault == "bad_attempts":
        record["attempts"] = {"last": None}
    return record


@pytest.mark.parametrize("status", ["review_blocked", "failed"])
@pytest.mark.parametrize(
    "fault",
    [
        "absent",
        "null",
        "not_dict",
        "missing_status",
        "missing_mode",
        "checksum",
        "command",
        "no_attempt",
        "bad_attempt",
        "bad_attempts",
    ],
)
def test_bad_pending_evidence_is_blocked_before_any_launch(controller, monkeypatch, status, fault):
    save_retained(controller, _broken_pending_record(controller, status, fault))
    monkeypatch.setattr(scheduler.subprocess, "Popen", no_call)
    monkeypatch.setattr(scheduler, "private_environment", lambda path: {})
    options = (
        dict(requested=date.fromisoformat(DAY), retry=True) if status == "review_blocked" else {}
    )
    result = controller.run_once(now=NOW, **options)
    assert result["status"] == "review_blocked" and "retry_after" not in result
    assert f"run-once --date {DAY} --retry --paper-selection-checkpoint" in result["last_error"]
    assert controller.load()["days"][DAY]["last_error"] == result["last_error"]
    if fault == "checksum":
        assert "SHA-256" in result["last_error"] and "trusted archive" in result["last_error"]
        assert "binding in state.json" not in result["last_error"]


def test_null_pending_proof_does_not_block_another_due_day(controller, monkeypatch):
    other = (date.fromisoformat(DAY) + timedelta(days=1)).isoformat()
    state = controller.load()
    state["days"] = {
        DAY: _broken_pending_record(controller, "review_blocked", "null"),
        other: dict(
            status="failed", attempts=[], automatic_attempts=1, source_qa="pending", resume={}
        ),
    }
    controller.save(state)
    reconcile = controller.reconcile
    calls = fake_worker(controller, monkeypatch)
    monkeypatch.setattr(controller, "reconcile", lambda *args: None if calls else reconcile(*args))
    result = controller.run_once(now=NOW + timedelta(days=1))
    assert result["day"] == other and result["status"] == "running" and len(calls) == 1
    assert scheduler.read_json(Path(result["job_file"]))["day"] == other
    blocked = controller.load()["days"][DAY]
    assert blocked["status"] == "review_blocked" and "retry_after" not in blocked
    assert f"run-once --date {DAY} --retry --paper-selection-checkpoint" in blocked["last_error"]


def test_delivered_internal_partial_is_not_misclassified_as_legacy_preanalysis_stop(
    controller, monkeypatch
):
    record, _, _ = normal_pending(controller, monkeypatch)
    assert not controller._normal_paper_pending(
        record, DAY, NOW, returncode=0, finished_at=scheduler.stamp(NOW)
    )
    report = Path(record["output_root"]) / DAY / "live-completed" / "daily-report" / "manifest.json"
    write_json(report, {"status": "internal_partial"})
    assert not controller._normal_paper_pending(
        record, DAY, NOW, returncode=None, finished_at=scheduler.stamp(NOW)
    )


@pytest.mark.parametrize("change", ["complete", "wrong_day", "multiple", "empty"])
def test_only_exact_unique_pending_normal_stage_is_special(controller, monkeypatch, change):
    record, selection, _ = normal_pending(controller, monkeypatch)
    value = scheduler.read_json(selection)
    if change == "complete":
        value.update(status="complete", pending_card_ids=[])
    elif change == "wrong_day":
        value["day"] = "2000-01-02"
    elif change == "multiple":
        write_json(selection.parent.with_name("live-other.paper-screen") / "selection.json", value)
    else:
        selection.unlink()
    if change not in {"empty", "multiple"}:
        write_json(selection, value)
    assert not controller._normal_paper_pending(
        record, DAY, NOW, returncode=2, finished_at=scheduler.stamp(NOW)
    )


def test_normal_pending_parent_checksum_mismatch_requires_review(controller, monkeypatch):
    record, _, parent = normal_pending(controller, monkeypatch)
    parent.write_text("changed subject snapshot", encoding="utf-8")
    controller.reconcile(record, DAY, NOW)
    assert (
        record["status"] == "review_blocked" and "archive requires review" in record["last_error"]
    )


@pytest.mark.parametrize("retain", [True, False])
def test_isolated_scheduler_bridge_accepts_real_sage_sealed_selection(
    tmp_path, monkeypatch, retain
):
    # Exercise the real SAGE operator, LLMClient HTTP mock and pure stdlib
    # contract together. The external judgment is synthetic, not a D3 decision.
    import test_paper_publication_projection as projection

    if not retain:
        original = projection.paper_with_search_evidence

        def nonlexical_source_order(*args, **kwargs):
            card, issue = original(*args, **kwargs)
            card.evidence_items.reverse()
            return card, issue

        monkeypatch.setattr(projection, "paper_with_search_evidence", nonlexical_source_order)

    day, _, cards, collection, reader, selection = projection.sealed_selection(
        tmp_path, monkeypatch, retain=retain
    )
    before = {path: path.read_bytes() for path in reader.iterdir() if path.is_file()}
    result = scheduler.validate_paper_selection(
        selection,
        cards,
        day=str(day),
        collection=collection,
        # A later checkpoint must not replace the audit's original reader anchor.
        reader_checkpoint=tmp_path / "newer-reader",
        generator_src=Path(__file__).resolve().parents[1] / "src",
        data_root=tmp_path,
    )
    assert result["status"] == "complete"
    assert result["mode"] == "recovery"
    assert len(result["selected_card_ids"]) == int(retain)
    assert result["usage"]["attempt"]["requests"] == 1
    assert before == {path: path.read_bytes() for path in before}


def resolved_normal(instance, monkeypatch):
    import test_resolve_paper_screen_once as resolver

    instance.config = replace(instance.config, source_dir=Path(__file__).resolve().parents[1])
    old = resolver.original(
        instance.root, monkeypatch, count=3, prs=2, pending={2: "quote"}, day=DAY
    )
    resolver.model(monkeypatch)
    selection = resolver.resolve(old, instance.root)
    value = scheduler.read_json(old)
    proof = {
        "path": str(old),
        "sha256": scheduler.digest(old),
        "mode": "normal",
        "status": "pending",
        "pending_card_ids": value["pending_card_ids"],
    }
    archive = instance.root / "collection"
    monkeypatch.setattr(scheduler, "verified_collection", lambda *args: archive)
    record = {
        "resume": {},
        "paper_selection": proof,
        "status": "review_blocked",
        "attempts": [],
        "automatic_attempts": 1,
    }
    return record, selection, archive


@pytest.mark.parametrize("status", ["failed", "review_blocked"])
@pytest.mark.parametrize("fault", ["absent", "null", "not_dict", "missing_status", "missing_path"])
def test_cli_cannot_substitute_a_path_for_the_original_pending_proof(
    controller, monkeypatch, capsys, status, fault
):
    record, resolved, _ = resolved_normal(controller, monkeypatch)
    controller.config = replace(controller.config, arxiv_inference=True)
    original = copy.deepcopy(record["paper_selection"])
    record.update(
        status=status,
        last_exit_code=2,
        source_qa="pending",
        command=["python", "entrypoint.py", "run", "--paper-high-value-screen"],
        attempts=[
            dict(
                paper_selection_output=original["path"],
                paper_selection_sha256=original["sha256"],
                paper_selection_status="pending",
                returncode=2,
            )
        ],
    )
    if fault == "absent":
        record.pop("paper_selection")
    elif fault in {"null", "not_dict"}:
        record["paper_selection"] = None if fault == "null" else ["pending"]
    else:
        record["paper_selection"].pop(fault.removeprefix("missing_"))
    save_retained(controller, record)
    monkeypatch.setattr(scheduler.Config, "load", staticmethod(lambda path: controller.config))
    monkeypatch.setattr(scheduler, "utcnow", lambda: NOW + timedelta(seconds=905))
    calls = fake_worker(controller, monkeypatch)
    # main creates its own Scheduler. Simulate a worker that remains alive after dispatch.
    monkeypatch.setattr(scheduler, "process_alive", lambda pid, identity: pid == 12345)
    args = ["--config", str(controller.root / "config"), "run-once", "--date", DAY, "--retry"]
    capsys.readouterr()
    assert scheduler.main(args) == 1
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["status"] == "review_blocked" and not calls
    hint = blocked["last_error"]
    assert f"paper_selection binding in state.json for {DAY}" in hint
    assert "--paper-selection-checkpoint alone cannot replace it" in hint
    assert "trusted historical backup or sealed archive" in hint
    assert "keep this day blocked" in hint
    assert f"run-once --date {DAY} --retry --paper-selection-checkpoint <verified-path>" in hint
    for replacement in (original["path"], str(resolved)):
        assert scheduler.main([*args, "--paper-selection-checkpoint", replacement]) == 2
        error = json.loads(capsys.readouterr().err)
        assert error["status"] == "configuration_or_state_error" and error["error"] == hint
        assert not calls
    saved = controller.load()
    assert saved["days"][DAY].get("paper_selection") == record.get("paper_selection")
    saved["days"][DAY]["paper_selection"] = original
    controller.save(saved)
    assert scheduler.main([*args, "--paper-selection-checkpoint", str(resolved)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "running" and len(calls) == 1
    job = scheduler.read_json(Path(result["job_file"]))
    assert job["paper_selection_pending_proof"] == original
    assert job["paper_selection_checkpoint"] == str(resolved)
    assert job["paper_selection_sha256"] == scheduler.digest(resolved)
    assert "--collection" in job["command"] and "--collect" not in job["command"]


@pytest.mark.parametrize(
    "change",
    [
        "cards_only",
        "reader_only",
        "analysis_only",
        "missing_resume",
        "normal_reader",
        "no_proof",
        "proof_sha",
        "other_collection",
        "decided_row",
        "decided_numeric_type",
        "pending",
        "status",
        "parent_as_cards",
    ],
)
def test_normal_recovery_rejects_incomplete_or_unrelated_archives(controller, monkeypatch, change):
    record, selection, archive = resolved_normal(controller, monkeypatch)
    if change in {"cards_only", "reader_only", "analysis_only"}:
        record["resume"] = [
            {"cards": "unused"},
            {"reader_checkpoint": "unused"},
            {"analysis_checkpoint": "unused"},
        ][["cards_only", "reader_only", "analysis_only"].index(change)]
    elif change == "missing_resume":
        record.pop("resume")
    elif change == "no_proof":
        record.pop("paper_selection")
    elif change == "proof_sha":
        record["paper_selection"]["sha256"] = "0" * 64
    elif change == "other_collection":
        import shutil

        other = controller.root / "another-same-day-collection"
        shutil.copytree(archive, other)
        monkeypatch.setattr(scheduler, "verified_collection", lambda *args: other)
    else:
        value = scheduler.read_json(selection)
        if change in {"decided_row", "decided_numeric_type"}:
            if change == "decided_row":
                value["decisions"][0]["reason"] = "篡改原已裁决行。"
            else:
                value["decisions"][0]["usage"]["attempt"]["tokens"] = float(
                    value["decisions"][0]["usage"]["attempt"]["tokens"]
                )
            # Isolate inheritance from the independently tested complete validator.
            monkeypatch.setattr(
                scheduler,
                "validate_paper_selection",
                lambda path, *a, **kw: scheduler.read_json(path),
            )
        elif change == "pending":
            selection = Path(record["paper_selection"]["path"])
            value = scheduler.read_json(selection)
        elif change == "status":
            value["status"] = "pending"
        else:
            inputs_path = Path(value["inputs_ref"]["path"])
            inputs = scheduler.read_json(inputs_path)
            if change == "normal_reader":
                inputs["reader_checkpoint_ref"] = {"path": "old-reader", "files_sha256": {}}
                write_json(inputs_path, inputs)
                value["inputs_ref"]["sha256"] = scheduler.digest(inputs_path)
                value["files_sha256"][str(inputs_path)] = scheduler.digest(inputs_path)
            else:
                reader = controller.root / "old-reader"
                reader.mkdir()
                record["resume"] = {
                    "cards": inputs["parent_cards_ref"]["path"],
                    "reader_checkpoint": str(reader),
                }
        if change != "pending":
            write_json(selection, value)
    if change == "pending":
        command, _, _ = controller._plan(
            DAY,
            record,
            controller.root / "attempt",
            None,
            paper_selection_checkpoint=selection,
            paper_selection_sha256=scheduler.digest(selection),
        )
        assert "--paper-selection-checkpoint" in command
        return
    with pytest.raises(ValueError):
        controller._plan(
            DAY,
            record,
            controller.root / "attempt",
            None,
            paper_selection_checkpoint=selection,
            paper_selection_sha256=scheduler.digest(selection),
        )


def test_normal_job_persists_original_proof_and_successful_retry_uses_validated_parent(
    controller, monkeypatch
):
    record, selection, _ = resolved_normal(controller, monkeypatch)
    save_retained(controller, record)
    calls = fake_worker(controller, monkeypatch)
    result = controller.run_once(
        date.fromisoformat(DAY), retry=True, paper_selection_checkpoint=selection, now=NOW
    )
    job = scheduler.read_json(Path(result["job_file"]))
    assert len(calls) == 1 and job["command"][2] == "run"
    assert result["resume"] == {}
    for owner in (job, result, result["attempts"][-1]):
        assert owner["paper_selection_checkpoint"] == str(selection)
        assert owner["paper_selection_sha256"] == scheduler.digest(selection)
        assert owner["paper_selection_pending_proof"] == record["paper_selection"]
    result["status"] = "review_ready"
    save_retained(controller, result)
    monkeypatch.setattr(scheduler.subprocess, "Popen", no_call)
    repeated = controller.run_once(
        date.fromisoformat(DAY), retry=True, paper_selection_checkpoint=selection, now=NOW
    )
    assert repeated["status"] == "review_ready" and len(repeated["attempts"]) == 1


@pytest.mark.parametrize("stage", ["worker_start", "worker_finish", "reconcile"])
def test_queued_selection_replacement_is_rejected_at_every_boundary(controller, monkeypatch, stage):
    import io

    selection = controller.root / "selection.json"
    write_json(selection, {})
    checksum = scheduler.digest(selection)
    command = [
        "python",
        "run",
        "--paper-selection-checkpoint",
        str(selection),
        "--paper-selection-sha256",
        checksum,
    ]
    job_file = controller.root / "attempt/job.json"
    job = {
        "job_id": "queued-normal",
        "day": DAY,
        "data_dir": str(controller.root),
        "command": command,
        "paper_selection_checkpoint": str(selection),
        "paper_selection_sha256": checksum,
        "cwd": str(controller.config.source_dir),
        "env_file": str(controller.config.env_file),
        "max_log_bytes": 1000,
        "timeout": 30,
    }
    write_json(job_file, job)
    if stage == "worker_finish":

        def finish(**kwargs):
            selection.write_bytes(b"changed")
            return 0

        monkeypatch.setattr(scheduler, "private_environment", lambda _: {})
        monkeypatch.setattr(scheduler, "process_identity", lambda _: None)
        monkeypatch.setattr(
            scheduler.subprocess,
            "Popen",
            lambda *a, **kw: SimpleNamespace(pid=1234, stdout=io.BytesIO(), wait=finish),
        )
    else:
        selection.write_bytes(b"changed")
        monkeypatch.setattr(scheduler.subprocess, "Popen", no_call)
        monkeypatch.setattr(scheduler, "private_environment", no_call)
    if stage == "reconcile":
        write_json(
            job_file.parent / "result.json",
            {
                "job_id": job["job_id"],
                "day": DAY,
                "returncode": 0,
                "finished_at": scheduler.stamp(NOW),
            },
        )
        record = {
            **job,
            "status": "running",
            "attempt_dir": str(job_file.parent),
            "output_root": str(controller.root / "output"),
            "attempts": [{}],
        }
        monkeypatch.setattr(scheduler, "check_program_output", no_call)
        controller.reconcile(record, DAY, NOW)
        assert record["status"] == "review_blocked" and "selection changed" in record["last_error"]
    else:
        register_worker(controller, job_file)
        assert scheduler.run_worker(job_file) == 1
        assert scheduler.read_json(job_file.parent / "result.json")["error_type"] == "ValueError"


def test_parent_directory_symlink_is_rejected_even_inside_data_root(controller):
    target = controller.root / "real"
    write_json(target / "selection.json", {})
    link = controller.root / "alias"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="regular"):
        scheduler.persistent_file(link / "selection.json", controller.root)


def test_recovery_without_original_reader_ref_is_rejected(tmp_path, monkeypatch):
    from test_paper_publication_projection import sealed_selection

    day, _, cards, archive, _, selection = sealed_selection(tmp_path, monkeypatch)
    value = scheduler.read_json(selection)
    inputs_path = Path(value["inputs_ref"]["path"])
    inputs = scheduler.read_json(inputs_path)
    inputs["reader_checkpoint_ref"] = None
    write_json(inputs_path, inputs)
    value["inputs_ref"]["sha256"] = scheduler.digest(inputs_path)
    value["files_sha256"][str(inputs_path)] = scheduler.digest(inputs_path)
    write_json(selection, value)
    with pytest.raises(ValueError):
        scheduler.validate_paper_selection(
            selection,
            cards,
            day=str(day),
            collection=archive,
            reader_checkpoint=None,
            generator_src=Path(__file__).resolve().parents[1] / "src",
            data_root=tmp_path,
        )


def test_existing_cards_and_reader_complete_checkpoint_stays_on_original_assembly(
    tmp_path, monkeypatch
):
    from test_paper_publication_projection import sealed_selection

    day, _, cards, archive, reader, selection = sealed_selection(tmp_path, monkeypatch)
    before = {path: path.read_bytes() for path in reader.iterdir() if path.is_file()}
    instance = scheduler.Scheduler(
        scheduler.Config(
            tmp_path,
            Path(__file__).resolve().parents[1],
            tmp_path / "font.ttf",
            tmp_path / "secrets.json",
            ("python", "entrypoint.py"),
        )
    )
    monkeypatch.setattr(scheduler, "verified_collection", lambda *args: archive)
    monkeypatch.setattr(scheduler, "validate_normal_paper_recovery", no_call)
    record = {"resume": {"cards": str(cards), "reader_checkpoint": str(reader)}}
    command, _, phase = instance._plan(
        str(day),
        record,
        tmp_path / "attempt",
        None,
        paper_selection_checkpoint=selection,
        paper_selection_sha256=scheduler.digest(selection),
    )
    assert command[2] == "assemble-report" and phase == "assemble"
    assert "--analysis-checkpoint" not in command and "--collect" not in command
    assert scheduler.read_json(selection)["pending_card_ids"] == []
    assert before == {path: path.read_bytes() for path in before}
