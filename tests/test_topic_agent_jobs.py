"""Offline acceptance using real children; no paid model or network calls."""

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from sage_vllm_daily.topics import agent_jobs, agent_storage
from sage_vllm_daily.topics.agent_app import JOBS_URL, create_agent_app
from sage_vllm_daily.topics.agent_auth import AgentKeyRegistry
from sage_vllm_daily.topics.agent_jobs import (
    AgentInstanceLock,
    AgentResearchWorker,
    build_child_environment,
)
from sage_vllm_daily.topics.agent_markdown import build_agent_report_json, render_agent_markdown
from sage_vllm_daily.topics.agent_storage import AgentResearchStore

TOKEN = "bTXRhv6DPt-qc8BxzR2uS_9ElNwV5GfJ3mK0aC7Y"
OWNER = "offline-team"
SOURCE = "60af2d27281ef23466c8c78beec1b95d2635bbc3"
REPORT = {
    "title": "离线研究交付",
    "quality": {
        "status": "insufficient",
        "bodyProduced": True,
        "reasonCodes": ["abstract_only"],
        "futureField": {"raw": [None, False, "保留原值"]},
    },
    "abstract": "仅摘要阅读 [source:paper-1]",
    "papers": [{"id": "paper-1", "title": "Offline paper"}],
    "references": [{"id": "paper-1", "url": "https://example.org/paper"}],
    "evidenceReadings": [{"sourceId": "paper-1", "readDepth": "abstract_only"}],
    "unknownField": {"preserved": [1, False, None, "原文\ud800"]},
}

# This is a genuine separate interpreter using the same file protocol as the
# default child. A receipt must arrive before each simulated model dispatch.
STUB = r"""
import json
import os
import signal
import sys
import time
from pathlib import Path
assert sys.argv[1] == '--child'
directory = Path(sys.argv[2])
payload = json.loads((directory / 'input.json').read_text('utf-8'))
query = payload['query']
assert payload['protocol'] == 1
assert 'AGENT_RESEARCH_API_KEYS' not in os.environ
assert 'UNRELATED_API_KEY' not in os.environ
assert 'OPENAI_API_KEY' not in os.environ
assert 'AWS_SECRET_ACCESS_KEY' not in os.environ
assert 'ORCA_API_TOKEN' not in os.environ
assert 'PYTHONSTARTUP' not in os.environ
def atomic(name, value):
    temporary = directory / (name + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=True), encoding='utf-8')
    os.replace(temporary, directory / name)
atomic('pid.json', {'pid': os.getpid()})
sequence = 0
def progress(stage, used):
    global sequence
    sequence += 1
    atomic(f'progress-{sequence:06d}.json', {'sequence': sequence, 'stage': stage, 'model_attempts_used': used})
    while True:
        try:
            if json.loads((directory / f'ack-{sequence:06d}.json').read_text('utf-8'))['sequence'] == sequence:
                return
        except (FileNotFoundError, PermissionError):
            pass
        time.sleep(0.005)
if 'hang' in query:
    if os.name != 'nt':
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    progress('searching', 1)
    while True:
        time.sleep(10)
progress('searching', 1)
if query == 'crash':
    print('Traceback private query and API secret', file=sys.stderr, flush=True)
    sys.exit(23)
if query == 'missing output':
    sys.exit(0)
if query == 'corrupt output':
    (directory / 'result.json').write_text('{not JSON', encoding='utf-8')
    sys.exit(0)
if query == 'duplicate output':
    (directory / 'result.json').write_text('{"status":"complete","status":"failed"}', encoding='utf-8')
    sys.exit(0)
if query == 'bad progress':
    atomic('progress-000002.json', {'sequence': 2, 'stage': 'private_query_and_secret', 'model_attempts_used': 1})
    while True:
        time.sleep(10)
if query == 'decreasing count':
    progress('searching', 0)
if query == 'budget overflow':
    progress('synthesizing', payload['model_attempts_per_job'] + 1)
if query == 'structured failure':
    atomic('result.json', {'status': 'failed', 'error_code': 'model_unavailable',
                          'retryable': True, 'model_attempts_used': 1})
    sys.exit(0)
if query == 'unsafe error':
    atomic('result.json', {'status': 'failed', 'error_code': 'secret query Traceback',
                          'retryable': True, 'model_attempts_used': 1})
    sys.exit(0)
time.sleep(0.12)
progress('synthesizing', 1)
progress('synthesizing', 2)
report = json.loads(REPORT_JSON)
if query == 'invalid report':
    report = []
if query == 'nonfinite report':
    report['unknownField'] = float('nan')
atomic('result.json', {'status': 'complete', 'report': report, 'model_attempts_used': 2})
"""


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for name in os.environ:
        if name.startswith("AGENT_RESEARCH_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("SAGE_DAILY_BACKEND", "opencode-go")
    monkeypatch.setenv("AGENT_RESEARCH_API_KEYS", json.dumps({OWNER: TOKEN}))
    for name in ("UNRELATED_API_KEY", "OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY", "ORCA_API_TOKEN"):
        monkeypatch.setenv(name, "private-sentinel-secret")
    # A forwarding regression must fail an assertion, not execute arbitrary code.
    monkeypatch.setenv("PYTHONSTARTUP", "private-sentinel-startup")


@pytest.fixture
def stub(tmp_path):
    script = tmp_path / "offline_child.py"
    script.write_text("REPORT_JSON = " + repr(json.dumps(REPORT)) + "\n" + STUB, encoding="utf-8")
    return [sys.executable, str(script)]


@pytest.fixture
def store(tmp_path):
    return AgentResearchStore(tmp_path / "data")


@pytest.fixture
def processes(monkeypatch):
    original = subprocess.Popen
    spawned = []

    class RecordingPopen(original):
        # Windows TerminateProcess cannot be ignored by a child. Suppressing
        # this one signal simulates that condition; kill and wait remain real.
        ignore_terminate = False

        def __init__(self, *args, **kwargs):
            self.events = []
            super().__init__(*args, **kwargs)
            spawned.append(self)

        def terminate(self):
            self.events.append("terminate")
            if not self.ignore_terminate:
                return super().terminate()

        def kill(self):
            self.events.append("kill")
            return super().kill()

        def wait(self, *args, **kwargs):
            code = super().wait(*args, **kwargs)
            self.events.append("reaped")
            return code

    monkeypatch.setattr(agent_jobs.subprocess, "Popen", RecordingPopen)
    return spawned, RecordingPopen


def wait_for(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("Offline child did not reach the expected state")


def submit(store, query="normal research"):
    return store.submit_job(
        query, owner_key_id=OWNER, model_signature="offline", allow_cache=False
    ).job


def saved(store, job):
    return store.get_job(job["id"], owner_key_id=OWNER)


def terminal(store, job):
    return wait_for(
        lambda: (
            value if (value := saved(store, job))["status"] in {"complete", "failed"} else None
        )
    )


def worker(store, stub, **kwargs):
    return AgentResearchWorker(
        store,
        child_command=stub,
        source_commit=SOURCE,
        terminate_grace=0.15,
        poll_seconds=0.01,
        **{"max_seconds": 5, **kwargs},
    )


def test_http_store_real_child_round_trip_preserves_bytes_quality_and_accounting(
    store, stub, processes
):
    spawned, _ = processes
    executor = worker(store, stub)
    auth = AgentKeyRegistry({OWNER: TOKEN})
    app = create_agent_app(store=store, auth=auth, worker=executor, max_seconds=5)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as client:
        response = client.post(JOBS_URL, json={"query": "normal research"}, headers=headers)
        assert response.status_code == 202
        url, job_id = response.json()["statusUrl"], response.json()["id"]
        executor.notify()
        running = wait_for(
            lambda: (
                value
                if (value := client.get(url, headers=headers).json())["stage"] == "searching"
                else None
            )
        )
        assert running["status"] == "running"
        assert store.get_job(job_id, owner_key_id=OWNER)["modelAttemptsUsed"] == 1
        final = wait_for(
            lambda: (
                value
                if (value := client.get(url, headers=headers).json())["status"] == "complete"
                else None
            )
        )
        assert final["quality"] == REPORT["quality"]
        assert final["sourceCommit"] == SOURCE
        assert final["limits"] == {"maxSeconds": 5, "maxModelAttempts": 10}
        metadata = {"job_id": job_id, "source_commit": SOURCE}
        expected_json = json.dumps(
            build_agent_report_json(REPORT, **metadata),
            ensure_ascii=True,
            sort_keys=True,
            allow_nan=False,
        ).encode()
        expected_md = render_agent_markdown(
            REPORT, **metadata, report_json_url=url + "/report.json"
        ).encode()
        for fmt, expected in (("md", expected_md), ("json", expected_json)):
            artifact = client.get(url + "/report." + fmt, headers=headers)
            assert artifact.status_code == 200
            assert (
                artifact.content
                == expected
                == store.read_report_artifact(job_id, owner_key_id=OWNER, fmt=fmt)
            )
            artifact.content.decode("utf-8")
        job = store.get_job(job_id, owner_key_id=OWNER)
        assert job["stageHistory"] == ["running", "searching", "synthesizing"]
        assert job["modelAttemptsUsed"] == 2
        usage = store.get_usage(owner_key_id=OWNER, utc_date=job["utcDate"])
        assert usage["modelAttemptsUsed"] == 2
        assert len(spawned) == 1 and spawned[0].poll() == 0
        assert "normal research" not in " ".join(spawned[0].args)
        assert TOKEN not in " ".join(spawned[0].args)
        assert not Path(spawned[0].args[-1]).exists()
    assert not executor.thread.is_alive()


def test_hard_timeout_kills_reaps_once_and_runs_next_job(store, stub, processes, monkeypatch):
    spawned, process_type = processes
    process_type.ignore_terminate = True
    calls = []
    fail = store.fail_job

    def record_failure(*args, **kwargs):
        calls.append((args, kwargs))
        # Only the hanging child needs the short deadline. Restore the helper's
        # normal budget for the next child's Windows startup and durable I/O.
        executor.max_seconds = 5
        return fail(*args, **kwargs)

    monkeypatch.setattr(store, "fail_job", record_failure)
    first, following = submit(store, "hang forever"), submit(store, "following research")
    executor = worker(store, stub, max_seconds=0.8)
    executor.start()
    try:
        failed = terminal(store, first)
        assert (failed["status"], failed["errorCode"], failed["retryable"]) == (
            "failed",
            "worker_timeout",
            True,
        )
        assert failed["modelAttemptsUsed"] == 1
        completed = terminal(store, following)
        assert completed["status"] == "complete", completed
        assert len(spawned) == 2
        assert spawned[0].poll() is not None
        assert spawned[0].events[:2] == ["terminate", "kill"]
        assert "reaped" in spawned[0].events
        assert len(calls) == 1 and calls[0][0] == (first["id"],)
        assert executor.thread.is_alive()
    finally:
        executor.stop()


@pytest.mark.parametrize(
    "query,code",
    [
        ("crash", "execution_failed"),
        ("missing output", "invalid_report"),
        ("corrupt output", "invalid_report"),
        ("duplicate output", "invalid_report"),
        ("invalid report", "invalid_report"),
        ("nonfinite report", "invalid_report"),
        ("bad progress", "invalid_report"),
        ("decreasing count", "invalid_report"),
        ("budget overflow", "model_budget_exceeded"),
        ("structured failure", "model_unavailable"),
        ("unsafe error", "execution_failed"),
    ],
)
def test_child_failure_is_safe_not_retried_and_queue_continues(
    store, stub, processes, caplog, query, code
):
    spawned, _ = processes
    first, following = submit(store, query), submit(store, "following research")
    executor = worker(store, stub)
    executor.start()
    try:
        failed = terminal(store, first)
        assert failed["status"] == "failed" and failed["errorCode"] == code
        assert failed["modelAttemptsUsed"] <= first["modelAttemptsReserved"]
        assert terminal(store, following)["status"] == "complete"
        assert len(spawned) == 2
        assert all(process.poll() is not None for process in spawned)
        assert "private_query_and_secret" not in json.dumps(failed)
        assert "secret query Traceback" not in json.dumps(failed)
        assert TOKEN not in caplog.text and "Traceback" not in caplog.text
        assert "private query" not in caplog.text
    finally:
        executor.stop()


def test_stop_interrupts_reaps_releases_lock_and_leaves_queue_alone(store, stub, processes):
    spawned, process_type = processes
    process_type.ignore_terminate = True
    first, following = submit(store, "hang until stop"), submit(store, "following research")
    executor = worker(store, stub)
    executor.start()
    try:
        wait_for(lambda: saved(store, first)["modelAttemptsUsed"] == 1)
        pid_file = Path(spawned[0].args[-1]) / "pid.json"
        assert json.loads(pid_file.read_text("utf-8"))["pid"] == spawned[0].pid
        started = time.monotonic()
        executor.stop()
        assert time.monotonic() - started < 3
        failed = saved(store, first)
        assert failed["errorCode"] == "worker_interrupted" and failed["retryable"] is True
        assert failed["modelAttemptsUsed"] == 1
        assert saved(store, following)["status"] == "queued"
        assert not executor.thread.is_alive()
        assert len(spawned) == 1 and spawned[0].poll() is not None
        assert spawned[0].events[:2] == ["terminate", "kill"]
        assert "reaped" in spawned[0].events
        with AgentInstanceLock(store.data_dir):
            pass
    finally:
        executor.stop()


def test_watchdog_enforces_process_deadline_even_when_accounting_is_blocked(
    store, stub, processes, monkeypatch
):
    spawned, _ = processes
    entered, release = Event(), Event()
    record = store.record_model_attempts

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return record(*args, **kwargs)

    monkeypatch.setattr(store, "record_model_attempts", blocked)
    job = submit(store, "hang blocked accounting")
    executor = worker(store, stub, max_seconds=0.5)
    executor.start()
    try:
        assert entered.wait(3)
        wait_for(lambda: spawned[0].poll() is not None, timeout=2)
        assert saved(store, job)["status"] == "running"
        release.set()
        assert terminal(store, job)["errorCode"] == "worker_timeout"
    finally:
        release.set()
        executor.stop()


def test_second_worker_is_rejected_without_releasing_first_lock(store, stub):
    first, second = worker(store, stub), worker(store, stub)
    first.start()
    try:
        with pytest.raises(RuntimeError, match="already in use"):
            second.start()
        second.stop()
        with pytest.raises(RuntimeError, match="already in use"):
            AgentInstanceLock(store.data_dir).acquire()
        assert first.thread.is_alive()
    finally:
        first.stop()
    with AgentInstanceLock(store.data_dir):
        pass


def test_second_app_in_real_process_cannot_recover_first_running_job(store, stub):
    job = submit(store, "hang first application")
    executor = worker(store, stub, max_seconds=15)
    app = create_agent_app(
        store=store, auth=AgentKeyRegistry({OWNER: TOKEN}), worker=executor, max_seconds=15
    )
    code = """
from fastapi.testclient import TestClient
from sage_vllm_daily.topics.agent_app import create_app_from_env
try:
    with TestClient(create_app_from_env()):
        raise AssertionError('second application started')
except RuntimeError as error:
    assert str(error) == 'Agent data directory is already in use'
"""
    with TestClient(app):
        wait_for(lambda: saved(store, job)["modelAttemptsUsed"] == 1)
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=10,
            env={**os.environ, "AGENT_RESEARCH_DATA_DIR": str(store.data_dir)},
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert saved(store, job)["status"] == "running"
        assert executor.process.poll() is None
    assert saved(store, job)["errorCode"] == "worker_interrupted"


def test_instance_lock_excludes_real_process_and_is_released_after_crash(tmp_path):
    marker = tmp_path / "locked"
    code = """
import sys
import time
from pathlib import Path
from sage_vllm_daily.topics.agent_jobs import AgentInstanceLock
with AgentInstanceLock(sys.argv[1]):
    Path(sys.argv[2]).write_text('locked')
    time.sleep(60)
"""
    executable = sys._base_executable if os.name == "nt" else sys.executable
    child = subprocess.Popen(
        [executable, "-c", code, str(tmp_path), str(marker)], env=build_child_environment()
    )
    try:
        wait_for(marker.exists)
        with pytest.raises(RuntimeError, match="already in use"):
            AgentInstanceLock(tmp_path).acquire()
    finally:
        child.kill()
        child.wait(timeout=5)
    with AgentInstanceLock(tmp_path):
        pass


@pytest.mark.parametrize(
    "backend,allowed_key,other_key",
    [
        ("opencode-go", "OPENCODE_GO_API_KEY", "LONGCAT_API_KEY"),
        ("longcat", "LONGCAT_API_KEY", "OPENCODE_GO_API_KEY"),
    ],
)
def test_selected_model_environment_is_allowlisted_in_real_child(
    tmp_path, backend, allowed_key, other_key, monkeypatch
):
    monkeypatch.setenv("SAGE_DAILY_BACKEND", backend)
    monkeypatch.setenv(allowed_key, "selected-model-sentinel")
    monkeypatch.setenv(other_key, "unselected-model-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "research-source-sentinel")
    code = """
import os
import sys
assert os.environ[sys.argv[1]] == 'selected-model-sentinel'
assert sys.argv[2] not in os.environ
assert os.environ['GITHUB_TOKEN'] == 'research-source-sentinel'
for name in ('AGENT_RESEARCH_API_KEYS', 'UNRELATED_API_KEY', 'OPENAI_API_KEY',
             'AWS_SECRET_ACCESS_KEY', 'ORCA_API_TOKEN', 'PYTHONSTARTUP'):
    assert name not in os.environ
"""
    result = subprocess.run(
        [sys.executable, "-c", code, allowed_key, other_key],
        env=build_child_environment(),
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_default_module_child_maps_missing_model_key_without_network(store, monkeypatch):
    for name in ("OPENCODE_GO_API_KEY", "LONGCAT_API_KEY", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    job = submit(store)
    executor = AgentResearchWorker(store, max_seconds=10, terminate_grace=0.15)
    executor.start()
    try:
        failed = terminal(store, job)
        assert failed["errorCode"] == "model_unavailable"
        assert failed["modelAttemptsUsed"] == 0
    finally:
        executor.stop()


@pytest.mark.parametrize(
    "query,expected", [("model success", "complete"), ("model overflow", "model_budget_exceeded")]
)
@pytest.mark.parametrize("budget", [2, 10])
def test_default_child_runner_forwards_deadline_enforces_attempt_budget_and_counts_failed_calls(
    tmp_path, query, expected, budget
):
    # Patch only the expensive dependencies inside the real child; execute the
    # production run_child_job, CountedModel, progress and CLI protocol intact.
    script = tmp_path / "model_child.py"
    script.write_text(
        """
import sys
from types import SimpleNamespace
import sage_vllm_daily.agents.harness as harness
import sage_vllm_daily.topics.query as query_module
from sage_vllm_daily.topics.model_budget import ModelAttemptLimit
from sage_vllm_daily.topics.agent_jobs import main
class FakeClient:
    closed = False
    def __init__(self, config):
        self.config = config
        self.roles = {'research': SimpleNamespace(model=None)}
        self.trace = SimpleNamespace(records=[])
        self.calls = 0
    def complete(self, *args, **kwargs):
        assert kwargs['retry_rate_limit'] is False
        self.calls += 1
        if self.calls == 1:
            raise harness.HarnessError('private model exception and secret')
        return 'offline answer'
    def close(self):
        FakeClient.closed = True
def fake_query(query, *, days, model, max_seconds, progress):
    assert max_seconds == 5.5 and days == 30
    assert model.max_attempts in (2, 10)
    progress('synthesizing')
    for attempt in range(11):
        budget = harness.Budget('offline', max_seconds=5, max_tokens=10)
        try:
            model.complete('research', [], budget)
        except ModelAttemptLimit:
            if query == 'model overflow':
                raise
            break
        except harness.HarnessError:
            pass
    return {'title': 'offline', 'quality': {'status': 'insufficient'},
            'observedAttempts': model.client.calls}
harness.LLMClient = FakeClient
query_module.run_query = fake_query
result = main()
assert FakeClient.closed
assert 'sage_vllm_daily.topics.api' not in sys.modules
raise SystemExit(result)
""",
        encoding="utf-8",
    )
    store = AgentResearchStore(tmp_path / "budget-data", model_attempts_per_job=budget)
    job = submit(store, query)
    executor = worker(store, [sys.executable, str(script)], max_seconds=5.5)
    executor.start()
    try:
        final = terminal(store, job)
        assert final["modelAttemptsUsed"] == budget
        if expected == "complete":
            assert final["status"] == "complete"
            assert (
                json.loads(store.read_report_artifact(job["id"], owner_key_id=OWNER, fmt="json"))[
                    "observedAttempts"
                ]
                == budget
            )
        else:
            assert final["status"] == "failed" and final["errorCode"] == expected
    finally:
        executor.stop()


@pytest.mark.parametrize("limit", [0, -1, True, float("nan"), float("inf"), 720.01])
def test_execution_deadline_rejects_invalid_or_over_hard_limit(store, limit):
    with pytest.raises(ValueError, match="Invalid Agent execution limit"):
        AgentResearchWorker(store, max_seconds=limit)


def test_start_stop_idempotence_and_explicit_wakeup(store, stub):
    executor = worker(store, stub)
    executor.start()
    try:
        original_thread = executor.thread
        executor.start()
        assert executor.thread is original_thread
        job = submit(store)
        executor.notify()
        assert terminal(store, job)["status"] == "complete"
    finally:
        executor.stop()
    executor.stop()


def test_launch_exception_is_closed_and_next_job_runs(store, stub, monkeypatch):
    first, following = submit(store, "launch failure"), submit(store, "following research")
    original = agent_jobs.subprocess.Popen

    def popen(*args, **kwargs):
        monkeypatch.setattr(agent_jobs.subprocess, "Popen", original)
        raise OSError("private query secret Traceback")

    monkeypatch.setattr(agent_jobs.subprocess, "Popen", popen)
    executor = worker(store, stub)
    executor.start()
    try:
        assert terminal(store, first)["errorCode"] == "execution_failed"
        assert terminal(store, following)["status"] == "complete"
    finally:
        executor.stop()


def test_watchdog_start_failure_reaps_real_child_and_queue_continues(
    store, stub, processes, monkeypatch
):
    spawned, _ = processes
    first, following = submit(store, "watchdog failure"), submit(store, "following research")
    original = agent_jobs.Timer

    class BrokenTimer(original):
        def start(self):
            monkeypatch.setattr(agent_jobs, "Timer", original)
            raise RuntimeError("private scheduling failure")

    monkeypatch.setattr(agent_jobs, "Timer", BrokenTimer)
    executor = worker(store, stub)
    executor.start()
    try:
        assert terminal(store, first)["errorCode"] == "execution_failed"
        assert terminal(store, following)["status"] == "complete"
        assert len(spawned) == 2 and all(process.poll() is not None for process in spawned)
        assert "reaped" in spawned[0].events
    finally:
        executor.stop()


@pytest.mark.parametrize("limit", [4096, 16_000_000])
def test_ipc_json_preserves_exact_size_limits_and_duplicate_key_rejection(tmp_path, limit):
    path = tmp_path / "message.json"
    path.write_bytes(b'{"value":"' + b"x" * (limit - 12) + b'"}')
    assert len(path.read_bytes()) == limit
    assert len(agent_jobs._read_json(path, limit=limit, directory=tmp_path)["value"]) == limit - 12
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="Invalid Agent child message"):
        agent_jobs._read_json(path, limit=limit, directory=tmp_path)
    path.write_bytes(b'{"value":1,"value":2}')
    with pytest.raises(ValueError, match="Invalid Agent child message"):
        agent_jobs._read_json(path, limit=limit, directory=tmp_path)


@pytest.mark.parametrize("message", [b"[]", b"true", b"null", b"1"])
def test_ipc_json_requires_an_object(tmp_path, message):
    path = tmp_path / "message.json"
    path.write_bytes(message)
    with pytest.raises(ValueError, match="Invalid Agent child message"):
        agent_jobs._read_json(path, directory=tmp_path)


@pytest.mark.parametrize("traversal", [False, True])
def test_ipc_json_rejects_paths_outside_expected_job_directory(tmp_path, traversal):
    directory = tmp_path / "job"
    directory.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret":"outside"}', encoding="utf-8")
    path = directory / ".." / outside.name if traversal else outside
    with pytest.raises(ValueError, match="Invalid Agent private file"):
        agent_jobs._read_json(path, directory=directory)


@pytest.mark.parametrize("outside", [False, True])
@pytest.mark.parametrize("link_directory", [False, True])
def test_ipc_json_rejects_real_symlinks(tmp_path, outside, link_directory):
    directory = tmp_path / "job"
    directory.mkdir()
    target = (tmp_path if outside else directory) / "target"
    target.mkdir()
    (target / "message.json").write_text('{"secret":"linked"}', encoding="utf-8")
    link = directory / "link"
    link.symlink_to(target if link_directory else target / "message.json", link_directory)
    path = link / "message.json" if link_directory else link
    with pytest.raises(ValueError, match="Invalid Agent private file"):
        agent_jobs._read_json(path, directory=directory)


def test_ipc_json_rejects_a_directory_instead_of_a_file(tmp_path):
    path = tmp_path / "message.json"
    path.mkdir()
    with pytest.raises(ValueError, match="Invalid Agent private file"):
        agent_jobs._read_json(path, directory=tmp_path)


def test_ipc_json_rejects_junctions_or_directory_links(tmp_path):
    directory = tmp_path / "job"
    directory.mkdir()
    target = directory / "target"
    target.mkdir()
    (target / "message.json").write_text("{}", encoding="utf-8")
    link = directory / "link"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
        assert not link.is_symlink()
    else:
        link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="Invalid Agent private file"):
        agent_jobs._read_json(link / "message.json", directory=directory)


def test_ipc_json_rejects_a_file_replaced_with_a_link_during_open(tmp_path, monkeypatch):
    directory = tmp_path / "job"
    directory.mkdir()
    path = directory / "message.json"
    path.write_text("{}", encoding="utf-8")
    outside = tmp_path / "secret.json"
    outside.write_text('{"secret":"external contents"}', encoding="utf-8")
    original = os.open

    def open_file(name, flags, *, dir_fd=None):
        if Path(name).name == path.name:
            path.unlink()
            path.symlink_to(outside)
        return original(name, flags, dir_fd=dir_fd)

    monkeypatch.setattr(agent_storage.os, "open", open_file)
    with pytest.raises((ValueError, OSError)):
        agent_jobs._read_json(path, directory=directory)


@pytest.mark.parametrize("kind", ["fifo", "socket", "device", "symlink", "reparse"])
def test_ipc_json_rejects_lstat_special_files_before_opening(tmp_path, monkeypatch, kind):
    path = tmp_path / "message.json"
    path.write_text("{}", encoding="utf-8")
    original = Path.lstat
    modes = {
        "fifo": stat.S_IFIFO,
        "socket": stat.S_IFSOCK,
        "device": stat.S_IFCHR,
        "symlink": stat.S_IFLNK,
        "reparse": stat.S_IFREG,
    }

    def lstat(candidate, *args, **kwargs):
        if candidate == path:
            return SimpleNamespace(
                st_mode=modes[kind], st_file_attributes=0x400 if kind == "reparse" else 0
            )
        return original(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    # Cover the independent lstat check even if is_symlink cannot identify it.
    monkeypatch.setattr(Path, "is_symlink", lambda _: False)
    with pytest.raises(ValueError, match="Invalid Agent private file"):
        agent_jobs._read_json(path, directory=tmp_path)


@pytest.mark.parametrize("change", ["identity", "type", "reparse"])
def test_ipc_json_rejects_changed_or_special_open_descriptors(tmp_path, monkeypatch, change):
    path = tmp_path / "message.json"
    path.write_text("{}", encoding="utf-8")
    original = os.fstat
    descriptors = []

    def fstat(descriptor):
        info = original(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return info
        descriptors.append(descriptor)
        return SimpleNamespace(
            st_mode=stat.S_IFIFO if change == "type" else info.st_mode,
            st_dev=info.st_dev,
            st_ino=info.st_ino + (change == "identity"),
            st_file_attributes=0x400 if change == "reparse" else 0,
        )

    monkeypatch.setattr(agent_storage.os, "fstat", fstat)
    with pytest.raises(ValueError, match="Invalid Agent private file"):
        agent_jobs._read_json(path, directory=tmp_path)
    assert descriptors
    with pytest.raises(OSError):
        original(descriptors[-1])  # Rejected descriptors are closed too.


def test_ipc_json_posix_open_pins_directories_and_uses_nofollow(tmp_path, monkeypatch):
    directory = tmp_path / "nested"
    directory.mkdir()
    path = directory / "message.json"
    path.write_text("{}", encoding="utf-8")
    directory_flag, nofollow_flag = 0x10000000, 0x20000000
    handles, calls, closed = {}, [], []

    def open_file(name, flags, *, dir_fd=None):
        assert flags & nofollow_flag
        candidate = Path(name) if dir_fd is None else handles[dir_fd] / name
        calls.append((candidate, dir_fd))
        if flags & directory_flag:
            descriptor = -len(handles) - 1
            handles[descriptor] = candidate
            return descriptor
        return os.open(candidate, os.O_RDONLY | getattr(os, "O_BINARY", 0))

    def close(descriptor):
        closed.append(descriptor)
        if descriptor not in handles:
            os.close(descriptor)

    # An OS adapter exercises the POSIX branch even on Windows, where the
    # native os.open API lacks O_NOFOLLOW and directory descriptor support.
    monkeypatch.setattr(
        agent_storage,
        "os",
        SimpleNamespace(
            name="posix",
            path=os.path,
            O_RDONLY=os.O_RDONLY,
            O_DIRECTORY=directory_flag,
            O_NOFOLLOW=nofollow_flag,
            open=open_file,
            close=close,
            fstat=lambda fd: handles[fd].lstat() if fd in handles else os.fstat(fd),
            fdopen=os.fdopen,
        ),
    )
    assert agent_jobs._read_json(path, directory=tmp_path) == {}
    assert calls == [(tmp_path, None), (directory, -1), (path, -2)]
    assert set(handles).issubset(closed)
    assert len(closed) == 3
