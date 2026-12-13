"""Unregistered on-disk days are read-only; all worker launches are offline stubs."""

import copy
import hashlib
import json
import os
import stat
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_daily_report_deployment import scheduler

ROOT = Path(__file__).resolve().parents[1]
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
    if not os.path.lexists(path):
        return None
    metadata = path.lstat()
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
        pytest.skip(f"Symlinks unavailable; mocked lexists has separate coverage: {error}")
    assert os.path.lexists(day_path)
    if target_kind == "dangling":
        assert not day_path.exists()
    before = snapshot(target)
    lexists = Mock(wraps=os.path.lexists)
    monkeypatch.setattr(scheduler.os.path, "lexists", lexists)
    assert_readonly_refusal(controller, DAY, no_worker)
    lexists.assert_any_call(day_path)
    assert snapshot(target) == before


def test_lexists_is_used_even_when_exists_is_false(controller, history, no_worker, monkeypatch):
    day_path = controller.root / "days" / DAY
    assert not day_path.exists()
    real_lexists = os.path.lexists
    lexists = Mock(side_effect=lambda path: Path(path) == day_path or real_lexists(path))
    monkeypatch.setattr(scheduler.os.path, "lexists", lexists)
    before = snapshot(controller.state_path)
    assert controller.run_once(date.fromisoformat(DAY), now=NOW) == refusal(DAY, controller)
    lexists.assert_any_call(day_path)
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
