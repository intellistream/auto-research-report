"""Unregistered on-disk days are read-only; all worker launches are offline stubs."""

import copy
import errno
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import threading
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_daily_report_deployment import scheduler

ROOT = Path(__file__).resolve().parents[1]
REAL_POPEN = subprocess.Popen
DAY = "2026-12-11"
NOW = datetime(2026, 12, 13, 7, 5, tzinfo=scheduler.BEIJING)
LATER = datetime(2026, 12, 15, 7, 5, tzinfo=scheduler.BEIJING)
ORPHANS = [f"2026-12-{day:02d}" for day in range(9, 13)]


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def write(path, raw=b"retained offline artifact\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


def snapshot(path):
    """Compare names, bytes, inode and mtime without following symlinks or using atime."""
    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        return None
    result = {
        "metadata": (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_mode,
            metadata.st_size,
            metadata.st_mtime_ns,
        )
    }
    if stat.S_ISLNK(metadata.st_mode):
        result["target"] = os.readlink(path)
    elif stat.S_ISDIR(metadata.st_mode):
        result["entries"] = {child.name: snapshot(child) for child in sorted(path.iterdir())}
    else:
        raw = path.read_bytes()
        result.update(raw=raw, sha256=sha(raw))
    return result


@pytest.fixture
def controller(tmp_path):
    source = tmp_path / "generator"
    source.mkdir()
    font = tmp_path / "font.ttf"
    font.write_bytes(b"offline font stub")
    # No credential file exists: an orphan refusal must precede credential access.
    config = scheduler.Config(
        tmp_path / "data",
        source,
        font,
        tmp_path / "absent-environment.json",
        (sys.executable, "-c", "raise SystemExit('unexpected generator launch')"),
    )
    return scheduler.Scheduler(config)


@pytest.fixture
def history(controller):
    records = {}
    current = scheduler.FIRST_DAY
    while current <= date(2026, 12, 8):
        key = current.isoformat()
        directory = controller.root / "days" / key / "report"
        write(directory / "sentinel.txt", key.encode())
        records[key] = {
            "status": "published",
            "attempts": [{"job_id": f"history-{key}", "tokens": 123}],
            "automatic_attempts": 1,
            "source_qa": "verified",
            "resume": {},
            "candidate": {
                "report_dir": str(directory),
                "artifacts": {"sentinel.txt": sha(key.encode())},
            },
            "budget": {"deep_calls": 4, "summary_calls": 1, "tokens": 123},
        }
        current += timedelta(days=1)
    state = {
        "schema_version": 1,
        "generator_commit": scheduler.FROZEN_COMMIT,
        "days": records,
        "budget": {"tokens": 16 * 123},
        "updated_at": "2026-12-09T00:01:02+00:00",
    }
    # Noncanonical bytes detect even an otherwise equivalent atomic save.
    controller.state_path.write_bytes(json.dumps(state, indent=3).encode() + b"\n\n")
    assert len(records) == 16
    return copy.deepcopy(state)


@pytest.fixture
def no_worker(controller, monkeypatch):
    popen = Mock(side_effect=AssertionError("No worker may start for an orphan day"))
    monkeypatch.setattr(scheduler.subprocess, "Popen", popen)
    monkeypatch.setattr(controller, "_plan", Mock(side_effect=AssertionError("No planning")))
    monkeypatch.setattr(
        scheduler, "private_environment", Mock(side_effect=AssertionError("No credentials"))
    )
    return popen


def refusal(day, controller):
    return {
        "day": day,
        "status": "unregistered_disk_artifacts",
        "action": "refused",
        "reason": "day_path_exists_without_state_record",
        "day_dir": str(controller.root / "days" / day),
        "source_qa": "pending",
    }


def assert_readonly_refusal(controller, day, popen, *, retry=False):
    day_path = controller.root / "days" / day
    before = snapshot(day_path), snapshot(controller.state_path)
    result = controller.run_once(date.fromisoformat(day), now=NOW, retry=retry)
    assert result == refusal(day, controller)
    assert (snapshot(day_path), snapshot(controller.state_path)) == before
    popen.assert_not_called()
    controller._plan.assert_not_called()
    scheduler.private_environment.assert_not_called()
    return result


@pytest.mark.parametrize("retry", [False, True])
def test_orphan_attempt_preserves_all_bytes_and_sixteen_history_days(
    controller, history, no_worker, retry
):
    day_path = controller.root / "days" / DAY
    for name in ("job", "started", "result"):
        write(day_path / "attempts/attempt-0001/run" / f"{name}.json", b'{"old":true}\n')
    before = snapshot(controller.root / "days")
    assert_readonly_refusal(controller, DAY, no_worker, retry=retry)
    assert snapshot(controller.root / "days") == before
    assert controller.load() == history
    assert not (day_path / "attempts/attempt-0002").exists()


@pytest.mark.parametrize("entry", ["report", "plan", "collections", "recovery", "arbitrary"])
def test_orphan_non_attempt_artifacts_are_equally_protected(controller, history, no_worker, entry):
    day = "2026-12-12"
    day_path = controller.root / "days" / day
    write(day_path / entry / "sentinel.txt")
    assert_readonly_refusal(controller, day, no_worker)
    assert not (day_path / "attempts").exists()


@pytest.mark.parametrize("shape", ["empty", "hidden", "file"])
def test_any_existing_day_path_is_refused(controller, history, no_worker, shape):
    day_path = controller.root / "days" / DAY
    if shape == "file":
        write(day_path)
    else:
        day_path.mkdir()
        if shape == "hidden":
            write(day_path / ".marker")
    assert_readonly_refusal(controller, DAY, no_worker)


@pytest.mark.parametrize("target_kind", ["directory", "file", "dangling"])
def test_symlink_day_never_follows_or_changes_its_target(
    controller, history, no_worker, target_kind, tmp_path, monkeypatch
):
    target = tmp_path / "external-target"
    if target_kind == "directory":
        write(target / "sentinel.txt")
    elif target_kind == "file":
        write(target)
    day_path = controller.root / "days" / DAY
    try:
        day_path.symlink_to(target, target_is_directory=target_kind != "file")
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"Symlinks unavailable: {error}")
    assert stat.S_ISLNK(os.lstat(day_path).st_mode)
    if target_kind == "dangling":
        assert not day_path.exists()
    before = snapshot(target)
    lstat = Mock(wraps=os.lstat)
    monkeypatch.setattr(scheduler.os, "lstat", lstat)
    assert_readonly_refusal(controller, DAY, no_worker)
    lstat.assert_any_call(day_path)
    assert snapshot(target) == before


def test_lstat_is_used_even_when_exists_is_false(controller, history, no_worker, monkeypatch):
    day_path = controller.root / "days" / DAY
    assert not day_path.exists()
    existing = os.lstat(controller.root / "days/2026-12-08")
    real_lstat = os.lstat
    lstat = Mock(
        side_effect=lambda path, *a, **k: existing
        if Path(path) == day_path
        else real_lstat(path, *a, **k)
    )
    monkeypatch.setattr(scheduler.os, "lstat", lstat)
    before = snapshot(controller.state_path)
    assert controller.run_once(date.fromisoformat(DAY), now=NOW) == refusal(DAY, controller)
    lstat.assert_any_call(day_path)
    assert snapshot(controller.state_path) == before
    assert not day_path.exists()
    no_worker.assert_not_called()


def fake_worker(monkeypatch):
    popen = Mock(return_value=SimpleNamespace(pid=4242, wait=lambda: 0))
    monkeypatch.setattr(scheduler.subprocess, "Popen", popen)
    monkeypatch.setattr(scheduler, "private_environment", lambda path: {})
    monkeypatch.setattr(scheduler, "process_identity", lambda pid: None)
    monkeypatch.setattr(scheduler, "process_alive", lambda pid, identity=None: pid == 4242)
    return popen


def create_orphans(controller):
    for day in ORPHANS:
        write(controller.root / "days" / day / "report/sentinel.txt", day.encode())
    return {day: snapshot(controller.root / "days" / day) for day in ORPHANS}


@pytest.mark.parametrize("explicit", [False, True], ids=["automatic", "explicit"])
def test_new_due_day_starts_without_backfilling_or_changing_orphan_days(
    controller, history, monkeypatch, explicit
):
    orphans = create_orphans(controller)
    historical_paths = {day: snapshot(controller.root / "days" / day) for day in history["days"]}
    popen = fake_worker(monkeypatch)
    day = "2026-12-14" if explicit else "2026-12-13"
    requested = date.fromisoformat(day) if explicit else None
    result = controller.run_once(requested, now=LATER)
    assert result["day"] == day and result["status"] == "running"
    assert len(result["attempts"]) == 1 and result["automatic_attempts"] == 1
    attempt = controller.root / "days" / day / "attempts/attempt-0001"
    assert Path(result["job_file"]) == attempt / "job.json"
    assert list(attempt.parent.iterdir()) == [attempt]
    job = scheduler.read_json(attempt / "job.json")
    assert job["day"] == day and job["command"][job["command"].index("--date") + 1] == day
    popen.assert_called_once()
    state = controller.load()
    assert set(state["days"]) == set(history["days"]) | {day}
    assert {key: state["days"][key] for key in history["days"]} == history["days"]
    assert state["budget"] == history["budget"] and state["updated_at"] == history["updated_at"]
    for key, before in {**orphans, **historical_paths}.items():
        assert snapshot(controller.root / "days" / key) == before
    if explicit:
        assert "skipped_days" not in result
        assert not (controller.root / "days/2026-12-13").exists()
    else:
        assert result["skipped_days"] == [refusal(key, controller) for key in ORPHANS]
        assert "skipped_days" not in state["days"][day]


def test_automatic_window_containing_only_orphans_refuses_without_saving(
    controller, history, no_worker
):
    create_orphans(controller)
    before = snapshot(controller.root / "days"), snapshot(controller.state_path)
    result = controller.run_once(now=NOW)
    assert result == {
        **refusal(ORPHANS[0], controller),
        "skipped_days": [refusal(day, controller) for day in ORPHANS],
    }
    assert (snapshot(controller.root / "days"), snapshot(controller.state_path)) == before
    assert controller.load() == history
    no_worker.assert_not_called()
    controller._plan.assert_not_called()


@pytest.mark.parametrize(
    "status,retry,automatic_attempts,starts",
    [
        ("running", False, 1, False),
        ("review_ready", False, 1, False),
        ("published", True, 1, False),
        ("review_blocked", False, 1, False),
        ("review_blocked", True, 1, True),
        ("failed", False, 3, False),
        ("failed", False, 1, True),
        ("failed", True, 3, True),
    ],
)
def test_registered_day_keeps_existing_reconcile_and_retry_lifecycle(
    controller, history, monkeypatch, status, retry, automatic_attempts, starts
):
    attempt = controller.root / "days" / DAY / "attempts/attempt-0001"
    write(attempt / "sentinel.txt")
    record = copy.deepcopy(history["days"]["2026-12-08"])
    record.update(
        status=status,
        attempts=[{"job_id": "registered"}],
        automatic_attempts=automatic_attempts,
        job_id="registered",
        attempt_dir=str(attempt),
        output_root=str(attempt / "generate"),
        worker_pid=4242,
        started_at=scheduler.stamp(NOW),
        retry_after=scheduler.stamp(NOW - timedelta(seconds=1)),
    )
    state = copy.deepcopy(history)
    state["days"][DAY] = record
    controller.save(state)
    before = snapshot(attempt), snapshot(controller.state_path)
    popen = fake_worker(monkeypatch)
    # The guard must not even inspect the registered date's disk path.
    guard = Mock(side_effect=AssertionError("Registered dates bypass the orphan guard"))
    monkeypatch.setattr(controller, "_unregistered_disk_day", guard)
    result = controller.run_once(date.fromisoformat(DAY), retry=retry, now=NOW)
    guard.assert_not_called()
    assert snapshot(attempt) == before[0]
    if starts:
        popen.assert_called_once()
        assert result["status"] == "running" and len(result["attempts"]) == 2
        assert Path(result["attempt_dir"]).name == "attempt-0002"
        assert result["automatic_attempts"] == automatic_attempts + (not retry)
    else:
        popen.assert_not_called()
        assert result == {"day": DAY, **record}
        assert snapshot(controller.state_path) == before[1]


def cli_config(controller, tmp_path):
    config = controller.config
    path = tmp_path / "scheduler.json"
    path.write_text(
        json.dumps(
            {
                "data_dir": str(config.data_dir),
                "source_dir": str(config.source_dir),
                "font_file": str(config.font_file),
                "env_file": str(config.env_file),
                "generator_command": list(config.generator_command),
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("cold", [False, True], ids=["existing-state", "missing-state"])
def test_real_isolated_cli_outputs_refusal_json_and_exit_one(controller, history, tmp_path, cold):
    if cold:
        controller.state_path.unlink()
    day_path = controller.root / "days" / DAY
    for name in ("job", "started", "result"):
        write(day_path / "attempts/attempt-0001/run" / f"{name}.json", b"{}\n")
    config = cli_config(controller, tmp_path)
    before = snapshot(day_path), snapshot(controller.state_path)
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(ROOT / "deploy/daily-report/scheduler.py"),
            "--config",
            str(config),
            "run-once",
            "--date",
            DAY,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        env=scheduler.generator_environment({}),
    )
    assert result.returncode == 1 and result.stderr == ""
    assert json.loads(result.stdout) == refusal(DAY, controller)
    assert (snapshot(day_path), snapshot(controller.state_path)) == before


def test_cold_start_orphan_does_not_create_state(controller, no_worker):
    write(controller.root / "days" / DAY / "report/sentinel.txt")
    assert_readonly_refusal(controller, DAY, no_worker)
    assert not controller.state_path.exists()


def test_orphan_does_not_suppress_or_add_to_other_days_legitimate_reconcile_save(
    controller, history, no_worker, monkeypatch
):
    day_path = controller.root / "days" / DAY
    write(day_path / "report/sentinel.txt")
    changed = "2026-12-08"
    write(controller.root / "days" / changed / "report/sentinel.txt", b"changed candidate")
    before = snapshot(day_path)
    save = Mock(wraps=controller.save)
    monkeypatch.setattr(controller, "save", save)
    assert controller.run_once(date.fromisoformat(DAY), now=NOW) == refusal(DAY, controller)
    save.assert_called_once()
    state = controller.load()
    assert set(state["days"]) == set(history["days"])
    assert state["days"][changed]["status"] == "review_blocked"
    assert state["budget"] == history["budget"]
    for key in history["days"].keys() - {changed}:
        assert state["days"][key] == history["days"][key]
    assert snapshot(day_path) == before
    no_worker.assert_not_called()


@pytest.mark.parametrize("invalid", ["../2026-12-11", "2026-12-11/../12", "2026-02-30"])
def test_cli_rejects_invalid_or_traversing_dates_before_loading_state(
    controller, history, no_worker, tmp_path, invalid
):
    config = cli_config(controller, tmp_path)
    before = snapshot(controller.root / "days"), snapshot(controller.state_path)
    with pytest.raises(SystemExit) as error:
        scheduler.main(["--config", str(config), "run-once", "--date", invalid])
    assert error.value.code == 2
    assert (snapshot(controller.root / "days"), snapshot(controller.state_path)) == before
    no_worker.assert_not_called()


@pytest.fixture
def operations(controller, monkeypatch):
    calls = {
        "credentials": Mock(return_value={}),
        "plan": Mock(wraps=controller._plan),
        "popen": Mock(
            return_value=SimpleNamespace(pid=4242, stdout=io.BytesIO(), wait=lambda **kw: 0)
        ),
        "save": Mock(wraps=controller.save),
    }
    monkeypatch.setattr(scheduler, "private_environment", calls["credentials"])
    monkeypatch.setattr(controller, "_plan", calls["plan"])
    monkeypatch.setattr(scheduler.subprocess, "Popen", calls["popen"])
    monkeypatch.setattr(controller, "save", calls["save"])
    monkeypatch.setattr(scheduler, "process_identity", lambda pid: None)
    monkeypatch.setattr(scheduler, "process_alive", lambda pid, identity=None: pid == 4242)
    return calls


def assert_operations(calls, expected, request):
    actual = {name: operation.call_count for name, operation in calls.items()}
    assert list(actual.values()) == list(expected)
    request.node.user_properties.append(("call_counts", json.dumps(actual, sort_keys=True)))


def empty_state(controller, start=DAY):
    controller.config = replace(controller.config, start_date=date.fromisoformat(start))
    state = {"schema_version": 1, "generator_commit": scheduler.FROZEN_COMMIT, "days": {}}
    write(controller.state_path, json.dumps(state, indent=3).encode() + b"\n\n")


def external_archive(day_path, observed, *, report=False):
    """An actual second thread completes the external archive before we resume."""
    done = threading.Event()
    errors = []

    def writer():
        try:
            if report:
                write(day_path / "report/old.txt", b"external report\n")
            else:
                for name in ("job", "started", "result"):
                    write(day_path / "attempts/attempt-0001/run" / f"{name}.json", b"old\n")
            observed["snapshot"] = snapshot(day_path)
        except Exception as error:
            errors.append(error)
        finally:
            done.set()

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    assert done.wait(10), "External archive thread did not finish"
    thread.join(10)
    assert not thread.is_alive() and not errors, errors


@pytest.mark.parametrize("automatic", [False, True], ids=["explicit", "automatic"])
@pytest.mark.parametrize("stage", ["mkdir", "credentials", "plan"])
def test_threaded_archive_races_refuse_without_numbering_or_state_writes(
    controller, operations, monkeypatch, request, automatic, stage
):
    empty_state(controller)
    day_path = controller.root / "days" / DAY
    observed = {}
    before = snapshot(controller.state_path)
    if stage == "mkdir":
        real_mkdir = os.mkdir
        fired = False

        def mkdir(path, *args, **kwargs):
            nonlocal fired
            if Path(path) == day_path and not fired:
                fired = True
                external_archive(day_path, observed)
            return real_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(scheduler.os, "mkdir", mkdir)
    elif stage == "credentials":
        operations["credentials"].side_effect = lambda _: external_archive(day_path, observed) or {}
    else:
        real_plan = operations["plan"]._mock_wraps

        def plan(*args, **kwargs):
            result = real_plan(*args, **kwargs)
            external_archive(day_path, observed, report=True)
            return result

        operations["plan"].side_effect = plan
    result = controller.run_once(
        None if automatic else date.fromisoformat(DAY), now=NOW - timedelta(days=1)
    )
    assert result["status"] == "unregistered_disk_artifacts" and result["day"] == DAY
    if automatic:
        assert result["skipped_days"] == [refusal(DAY, controller)]
    assert snapshot(day_path) == observed["snapshot"]
    assert snapshot(controller.state_path) == before
    assert not (day_path / "attempts/attempt-0002").exists()
    assert_operations(operations, (stage != "mkdir", stage == "plan", 0, 0), request)


@pytest.mark.parametrize("stage", ["mkdir", "credentials", "plan"])
def test_automatic_races_keep_all_skips_and_advance_the_next_due_day(
    controller, operations, monkeypatch, request, stage
):
    empty_state(controller, "2026-12-10")
    days_root = controller.root / "days"
    write(days_root / "2026-12-10/report/old.txt")
    old_ten = snapshot(days_root / "2026-12-10")
    day_path = days_root / DAY
    observed = {}
    if stage == "mkdir":
        real_mkdir = os.mkdir
        fired = False

        def mkdir(path, *args, **kwargs):
            nonlocal fired
            if Path(path) == day_path and not fired:
                fired = True
                external_archive(day_path, observed)
            return real_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(scheduler.os, "mkdir", mkdir)
    elif stage == "credentials":

        def credentials(_):
            if not observed:
                external_archive(day_path, observed)
            return {}

        operations["credentials"].side_effect = credentials
    else:
        real_plan = operations["plan"]._mock_wraps

        def plan(day, *args, **kwargs):
            result = real_plan(day, *args, **kwargs)
            if day == DAY:
                external_archive(day_path, observed, report=True)
            return result

        operations["plan"].side_effect = plan
    result = controller.run_once(now=NOW)
    assert result["day"] == "2026-12-12" and result["status"] == "running"
    assert result["skipped_days"] == [refusal(day, controller) for day in ("2026-12-10", DAY)]
    assert set(controller.load()["days"]) == {"2026-12-12"}
    assert "skipped_days" not in controller.state_path.read_text(encoding="utf-8")
    assert snapshot(day_path) == observed["snapshot"]
    assert snapshot(days_root / "2026-12-10") == old_ten
    assert not (day_path / "attempts/attempt-0002").exists()
    assert_operations(operations, (1 + (stage != "mkdir"), 1 + (stage == "plan"), 1, 3), request)


@pytest.mark.parametrize("entry", ["attempts", "attempt-0001", "job.json"])
def test_unregistered_attempt_and_job_creation_are_exclusive(
    controller, operations, monkeypatch, request, entry
):
    empty_state(controller)
    day_path = controller.root / "days" / DAY
    before = snapshot(controller.state_path)
    observed = {}
    if entry == "job.json":
        real_job = scheduler._exclusive_job

        def exclusive_job(path, job):
            write(path, b"external job must not be overwritten\n")
            observed["snapshot"] = snapshot(day_path)
            return real_job(path, job)

        monkeypatch.setattr(scheduler, "_exclusive_job", exclusive_job)
    else:
        real_mkdir = os.mkdir
        target = day_path / "attempts"
        if entry == "attempt-0001":
            target /= entry
        fired = False

        def mkdir(path, *args, **kwargs):
            nonlocal fired
            if Path(path) == target and not fired:
                fired = True
                external_archive(day_path, observed)
            return real_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(scheduler.os, "mkdir", mkdir)
    assert controller.run_once(date.fromisoformat(DAY), now=NOW) == refusal(DAY, controller)
    assert snapshot(controller.state_path) == before
    assert snapshot(day_path) == observed["snapshot"]
    assert not (day_path / "attempts/attempt-0002").exists()
    assert_operations(operations, (1, 1, 0, 0), request)


@pytest.mark.parametrize(
    "stage", ["credentials", "font", "lock", "plan", "attempts", "attempt-0001"]
)
def test_failed_new_day_preflight_removes_only_owned_empty_directories_and_can_retry(
    controller, operations, monkeypatch, request, stage
):
    empty_state(controller)
    days_root = controller.root / "days"
    day_path = days_root / DAY
    before = snapshot(controller.state_path)
    with monkeypatch.context() as patch:
        if stage == "credentials":
            operations["credentials"].side_effect = ValueError(
                "offline credential preflight failed"
            )
        elif stage == "font":
            controller.config.font_file.unlink()
        elif stage == "lock":
            patch.setattr(scheduler, "is_locked", lambda path: True)
        elif stage == "plan":
            operations["plan"].side_effect = ValueError("offline plan preflight failed")
        else:
            real_mkdir = os.mkdir
            target = day_path / "attempts"
            if stage == "attempt-0001":
                target /= stage

            def mkdir(path, *args, **kwargs):
                if Path(path) == target:
                    raise PermissionError(errno.EACCES, "offline directory preflight failed")
                return real_mkdir(path, *args, **kwargs)

            patch.setattr(scheduler.os, "mkdir", mkdir)
        with pytest.raises((ValueError, OSError, scheduler.Busy)):
            controller.run_once(date.fromisoformat(DAY), now=NOW)
    assert snapshot(controller.state_path) == before
    assert not os.path.lexists(day_path) and not os.path.lexists(days_root)
    assert_operations(operations, (1, stage in {"plan", "attempts", "attempt-0001"}, 0, 0), request)
    operations["credentials"].side_effect = None
    operations["plan"].side_effect = None
    if stage == "font":
        write(controller.config.font_file, b"offline font restored")
    for operation in operations.values():
        operation.reset_mock()
    result = controller.run_once(date.fromisoformat(DAY), now=NOW)
    assert result["status"] == "running" and len(result["attempts"]) == 1
    assert_operations(operations, (1, 1, 1, 3), request)


@pytest.mark.parametrize("replacement", ["empty-directory", "contents", "symlink"])
def test_rollback_never_removes_replaced_or_populated_directories(
    controller, operations, tmp_path, request, replacement
):
    empty_state(controller)
    day_path = controller.root / "days" / DAY
    outside = tmp_path / "outside"
    write(outside / "sentinel.txt")
    outside_before = snapshot(outside)
    observed = {}

    def credentials(_):
        if replacement == "empty-directory":
            alternative = day_path.with_name("replacement")
            os.mkdir(alternative)
            os.rmdir(day_path)
            os.rename(alternative, day_path)
        elif replacement == "contents":
            write(day_path / "external.txt")
        else:
            os.rmdir(day_path)
            day_path.symlink_to(outside, target_is_directory=True)
        observed["snapshot"] = snapshot(day_path)
        raise ValueError("preflight interrupted after external change")

    operations["credentials"].side_effect = credentials
    with pytest.raises(ValueError, match="interrupted"):
        controller.run_once(date.fromisoformat(DAY), now=NOW)
    assert snapshot(day_path) == observed["snapshot"]
    assert snapshot(outside) == outside_before
    assert DAY not in controller.load()["days"]
    assert_operations(operations, (1, 0, 0, 0), request)


@pytest.mark.parametrize("error_number", [errno.EACCES, errno.EIO, errno.ENOTDIR, errno.ELOOP])
def test_day_lstat_errors_abort_before_credentials_plan_spawn_or_save(
    controller, history, operations, monkeypatch, request, capsys, tmp_path, error_number
):
    day_path = controller.root / "days" / DAY
    write(day_path / "attempts/attempt-0001/run/job.json")
    # Even an unrelated legitimate reconcile change must not be saved on this error.
    write(controller.root / "days/2026-12-08/report/sentinel.txt", b"changed candidate")
    before = snapshot(day_path), snapshot(controller.state_path)
    config = cli_config(controller, tmp_path)
    real_lstat = os.lstat
    remaining = 1

    def lstat(path, *args, **kwargs):
        nonlocal remaining
        if Path(path) == day_path and remaining:
            remaining -= 1
            raise OSError(error_number, "offline metadata failure")
        return real_lstat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(scheduler.os, "lstat", lstat)
        with pytest.raises(OSError) as error:
            controller.run_once(date.fromisoformat(DAY), retry=True, now=NOW)
        assert error.value.errno == error_number
        remaining = 1
        assert scheduler.main(["--config", str(config), "run-once", "--date", DAY]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert json.loads(output.err)["status"] == "configuration_or_state_error"
    assert (snapshot(day_path), snapshot(controller.state_path)) == before
    assert_operations(operations, (0, 0, 0, 0), request)


@pytest.mark.parametrize(
    "shape", ["file", "symlink", "junction", "mock-junction", "reparse", "escape", "EACCES", "EIO"]
)
def test_invalid_days_parent_aborts_before_any_dispatch_or_state_save(
    controller, operations, monkeypatch, request, capsys, tmp_path, shape
):
    empty_state(controller)
    days_root = controller.root / "days"
    outside = tmp_path / "outside"
    write(outside / "sentinel.txt")
    outside_before = snapshot(outside)
    if shape == "file":
        write(days_root)
    elif shape == "symlink":
        days_root.symlink_to(outside, target_is_directory=True)
    elif shape == "junction":
        if os.name != "nt":
            pytest.skip("Windows junction; platform-independent detection is separately tested")
        import _winapi

        _winapi.CreateJunction(str(outside), str(days_root))
    else:
        days_root.mkdir()
    before_state = snapshot(controller.state_path)
    before_parent = os.lstat(days_root)
    config = cli_config(controller, tmp_path)
    real_lstat, real_resolve = os.lstat, Path.resolve
    with monkeypatch.context() as patch:
        if shape == "mock-junction":
            real_junction = getattr(os.path, "isjunction", lambda path: False)
            patch.setattr(
                scheduler.os.path,
                "isjunction",
                lambda path: Path(path) == days_root or real_junction(path),
                raising=False,
            )
        elif shape in {"reparse", "EACCES", "EIO"}:

            def lstat(path, *args, **kwargs):
                if Path(path) == days_root:
                    if shape != "reparse":
                        raise OSError(getattr(errno, shape), "offline parent metadata failure")
                    return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
                return real_lstat(path, *args, **kwargs)

            patch.setattr(scheduler.os, "lstat", lstat)
        elif shape == "escape":
            patch.setattr(
                Path,
                "resolve",
                lambda path, *a, **k: outside if path == days_root else real_resolve(path, *a, **k),
            )
        with pytest.raises((OSError, ValueError)):
            controller.run_once(date.fromisoformat(DAY), now=NOW)
        assert scheduler.main(["--config", str(config), "run-once", "--date", DAY]) == 2
    output = capsys.readouterr()
    assert output.out == "" and json.loads(output.err)["status"] == "configuration_or_state_error"
    assert snapshot(controller.state_path) == before_state
    assert os.lstat(days_root) == before_parent
    assert snapshot(outside) == outside_before
    assert_operations(operations, (0, 0, 0, 0), request)


def test_cold_days_parent_is_only_created_atomically_when_claiming_a_new_day(
    controller, operations, monkeypatch, request
):
    empty_state(controller)
    days_root = controller.root / "days"
    assert controller._unregistered_disk_day(DAY) is None
    assert not days_root.exists()
    real_mkdir = Path.mkdir

    def no_recursive_days_mkdir(path, *args, **kwargs):
        if path == days_root or days_root in path.parents:
            pytest.fail("New date paths must use single-level exclusive os.mkdir")
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", no_recursive_days_mkdir)
    assert controller.run_once(date.fromisoformat(DAY), now=NOW)["status"] == "running"
    assert_operations(operations, (1, 1, 1, 3), request)


def test_days_parent_race_is_revalidated_before_claiming_the_date(
    controller, operations, monkeypatch, request, tmp_path
):
    empty_state(controller)
    days_root = controller.root / "days"
    outside = tmp_path / "outside"
    write(outside / "sentinel.txt")
    before = snapshot(outside), snapshot(controller.state_path)
    real_mkdir = os.mkdir
    fired = False

    def mkdir(path, *args, **kwargs):
        nonlocal fired
        if Path(path) == days_root and not fired:
            fired = True
            days_root.symlink_to(outside, target_is_directory=True)
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(scheduler.os, "mkdir", mkdir)
    with pytest.raises(ValueError, match="real"):
        controller.run_once(date.fromisoformat(DAY), now=NOW)
    assert (snapshot(outside), snapshot(controller.state_path)) == before
    assert_operations(operations, (0, 0, 0, 0), request)


def test_newly_claimed_day_is_checked_before_any_credential_read(
    controller, operations, monkeypatch, request
):
    empty_state(controller)
    day_path = controller.root / "days" / DAY
    before = snapshot(controller.state_path)
    real_mkdir = os.mkdir
    observed = {}
    fired = False

    def mkdir(path, *args, **kwargs):
        nonlocal fired
        result = real_mkdir(path, *args, **kwargs)
        if Path(path) == day_path and not fired:
            fired = True
            external_archive(day_path, observed)
        return result

    monkeypatch.setattr(scheduler.os, "mkdir", mkdir)
    assert controller.run_once(date.fromisoformat(DAY), now=NOW) == refusal(DAY, controller)
    assert snapshot(day_path) == observed["snapshot"]
    assert snapshot(controller.state_path) == before
    assert_operations(operations, (0, 0, 0, 0), request)


def test_parent_replacement_after_day_mkdir_is_caught_before_credentials(
    controller, operations, monkeypatch, request, tmp_path
):
    empty_state(controller)
    days_root = controller.root / "days"
    day_path = days_root / DAY
    outside = tmp_path / "outside"
    write(outside / DAY / "sentinel.txt")
    before = snapshot(outside), snapshot(controller.state_path)
    real_mkdir = os.mkdir
    fired = False

    def mkdir(path, *args, **kwargs):
        nonlocal fired
        result = real_mkdir(path, *args, **kwargs)
        if Path(path) == day_path and not fired:
            fired = True
            preserved = controller.root / "externally-moved-days"
            assert preserved.parent == days_root.parent == controller.root
            os.rename(days_root, preserved)
            days_root.symlink_to(outside, target_is_directory=True)
        return result

    monkeypatch.setattr(scheduler.os, "mkdir", mkdir)
    with pytest.raises(ValueError, match="real"):
        controller.run_once(date.fromisoformat(DAY), now=NOW)
    assert (snapshot(outside), snapshot(controller.state_path)) == before
    assert_operations(operations, (0, 0, 0, 0), request)


@pytest.fixture
def native_job(controller, operations):
    empty_state(controller)
    result = controller.run_once(date.fromisoformat(DAY), now=NOW)
    assert result["status"] == "running"
    for operation in operations.values():
        operation.reset_mock()
    return Path(result["job_file"])


def detach_worker(controller, job_file, shape):
    state = controller.load()
    record = state["days"][DAY]
    if shape == "absent-state":
        controller.state_path.unlink()
        return
    if shape == "invalid-state":
        write(controller.state_path, b"not JSON\n")
        return
    if shape == "missing-day":
        state["days"].pop(DAY)
    elif shape in {"review_ready", "review_blocked", "published", "failed"}:
        record["status"] = shape
    elif shape == "job-id":
        record["job_id"] = "different-active-job"
    elif shape == "job-file":
        record["job_file"] = str(job_file.with_name("different-job.json"))
        write(Path(record["job_file"]), b"{}\n")
    elif shape == "attempt-dir":
        record["attempt_dir"] = str(controller.root / "different-attempt")
    elif shape == "active-id":
        record["attempts"][-1]["job_id"] = "different-attempt-job"
    elif shape == "command":
        record["command"] = ["different-command"]
    elif shape == "finished-attempt":
        record["attempts"][-1]["finished_at"] = scheduler.stamp(NOW)
    elif shape in {"started.json", "generator.log", "result.json"}:
        write(job_file.parent / shape, b"original execution receipt must remain intact\n")
    elif shape == "result-link":
        (job_file.parent / "result.json").symlink_to(job_file.parent / "absent-result-target")
    elif shape == "complete-receipts":
        record["attempts"][-1].update(finished_at=scheduler.stamp(NOW), returncode=0)
        for name in ("started.json", "generator.log", "result.json"):
            write(job_file.parent / name, b"preserved completed native job receipt\n")
    else:
        raise AssertionError(shape)
    write(controller.state_path, json.dumps(state, indent=3).encode() + b"\n\n")


@pytest.mark.parametrize(
    "shape",
    [
        "absent-state",
        "invalid-state",
        "missing-day",
        "review_ready",
        "review_blocked",
        "published",
        "failed",
        "job-id",
        "job-file",
        "attempt-dir",
        "active-id",
        "command",
        "finished-attempt",
        "started.json",
        "generator.log",
        "result.json",
        "result-link",
        "complete-receipts",
    ],
)
def test_internal_worker_rejects_unclaimed_or_replayed_native_jobs_without_any_receipt_write(
    controller, operations, native_job, monkeypatch, request, shape
):
    detach_worker(controller, native_job, shape)
    before = snapshot(native_job.parent), snapshot(controller.state_path)
    real_lock = scheduler.file_lock
    acquired = []

    def no_state_lock(path):
        acquired.append(path)
        assert path.name != "state.lock", "A worker must never wait on its parent's state lock"
        return real_lock(path)

    monkeypatch.setattr(scheduler, "file_lock", no_state_lock)
    assert scheduler.main(["--internal-worker", str(native_job)]) != 0
    assert acquired == [controller.root / "generator.lock"]
    assert (snapshot(native_job.parent), snapshot(controller.state_path)) == before
    assert_operations(operations, (0, 0, 0, 0), request)


@pytest.mark.parametrize("stale_previous_finish", [False, True])
def test_internal_worker_claims_current_running_job_while_parent_holds_state_lock(
    controller, operations, native_job, request, stale_previous_finish
):
    if stale_previous_finish:
        state = controller.load()
        state["days"][DAY]["finished_at"] = "2026-12-10T01:00:00+00:00"
        write(controller.state_path, json.dumps(state).encode())
    before = snapshot(controller.state_path)
    with scheduler.file_lock(controller.root / "state.lock"):
        assert scheduler.main(["--internal-worker", str(native_job)]) == 0
    assert snapshot(controller.state_path) == before
    assert scheduler.read_json(native_job.parent / "result.json")["returncode"] == 0
    assert (native_job.parent / "started.json").is_file()
    assert (native_job.parent / "generator.log").is_file()
    assert_operations(operations, (1, 0, 1, 0), request)


@pytest.mark.parametrize("shape", ["absent-state", "missing-day", "complete-receipts"])
def test_real_internal_worker_cli_rejects_native_job_replay_offline(
    controller, operations, native_job, monkeypatch, request, shape
):
    detach_worker(controller, native_job, shape)
    before = snapshot(native_job.parent), snapshot(controller.state_path)
    # Only this test CLI process is real; its generator remains an inert local
    # command and its environment file does not exist, even on a regression.
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", REAL_POPEN)
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(ROOT / "deploy/daily-report/scheduler.py"),
                "--internal-worker",
                str(native_job),
            ],
            capture_output=True,
            timeout=30,
            env=scheduler.generator_environment({}),
        )
        assert result.returncode != 0, (result.stdout, result.stderr)
    assert (snapshot(native_job.parent), snapshot(controller.state_path)) == before
    assert_operations(operations, (0, 0, 0, 0), request)
