"""Serial Agent execution in disposable, bounded research subprocesses.

Each child receives only input.json in a private directory. It atomically
publishes numbered progress/ack files after durable parent accounting,
then atomically publishes result.json. No request or credential is put in
argv, stdout, stderr or exception logs. Research imports stay in the child.
"""

import argparse
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from threading import Event, Lock, RLock, Thread, Timer

from sage_vllm_daily import __version__

from .agent_storage import AgentResearchStore, _read_private_file
from .agent_wallet import BUDGET_KEYS, WalletError, budget_enabled

MAX_SECONDS = 720
DEFAULT_SOURCE_COMMIT = f"auto-research-report/{__version__}"
_STAGES = frozenset(
    {
        "running",
        "searching",
        "synthesizing",
        "reviewing",
        "revising",
        "reading_evidence",
        "synthesizing_research",
        "reviewing_research",
        "revising_research",
        "supplementing_1",
        "supplementing_2",
    }
)
_CHILD_ERRORS = frozenset(
    {
        "worker_timeout",
        "execution_failed",
        "invalid_report",
        "model_budget_exceeded",
        "model_unavailable",
        "research_failed",
    }
)
_SYSTEM_ENV = frozenset(
    {
        "SYSTEMROOT",
        "WINDIR",
        "PATH",
        "PATHEXT",
        "COMSPEC",
        "TEMP",
        "TMP",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    }
)
_RESEARCH_ENV = frozenset(
    {
        "SAGE_DAILY_BACKEND",
        "SAGE_DAILY_BASE_URL",
        "SAGE_DAILY_MODEL",
        "SAGE_DAILY_MODEL_PROXY",
        "LONGCAT_THINKING",
        "LONGCAT_NATIVE_TOOLS",
        "GITHUB_TOKEN",
    }
)


def _seconds(value, *, maximum=None):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("Invalid Agent execution limit")
    if maximum is not None and value > maximum:
        raise ValueError("Invalid Agent execution limit")
    return float(value)


def build_child_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Allow only system, research and the selected provider's credentials.

    In particular, never inherit AGENT_RESEARCH_API_KEYS, unrelated service
    tokens, Python startup overrides or arbitrary caller-supplied PYTHONPATH.
    """
    source = os.environ if environ is None else environ
    backend = source.get("SAGE_DAILY_BACKEND", "opencode-go")
    model_key = {"opencode-go": "OPENCODE_GO_API_KEY", "longcat": "LONGCAT_API_KEY"}.get(backend)
    allowed = _SYSTEM_ENV | _RESEARCH_ENV | {model_key}
    result = {key: value for key, value in source.items() if key.upper() in allowed}
    if budget_enabled(source):
        # New execution uses only the pinned Go route, without environment proxies
        # or primary/fallback credentials from any other service.
        system = _SYSTEM_ENV - {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
        result = {
            key: value
            for key, value in source.items()
            if key in system | {"OPENCODE_GO_API_KEY", "GITHUB_TOKEN"}
        }
        result.update({key: source[key] for key in BUDGET_KEYS if key in source})
        for key in ("AGENT_RESEARCH_DATA_DIR", "AGENT_RESEARCH_BUDGET_ENABLED"):
            if key in source:
                result[key] = source[key]
        result["SAGE_DAILY_BACKEND"] = "opencode-go"
        result.pop("LONGCAT_API_KEY", None)
    result.pop("AGENT_RESEARCH_API_KEYS", None)
    # Resolve our own package instead of inheriting unrelated import paths.
    result["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
    result["PYTHONNOUSERSITE"] = "1"
    result["PYTHONIOENCODING"] = "utf-8"
    if os.name == "nt":
        # Run the real interpreter rather than Windows' venv redirector. Keep
        # its venv packages while making Popen.pid the actual research PID.
        result["__PYVENV_LAUNCHER__"] = sys.executable
    return result


class AgentInstanceLock:
    """An OS-owned directory lock, also released on abrupt process exit."""

    def __init__(self, directory):
        self.directory = Path(directory).expanduser().resolve()
        self.stream = None

    def acquire(self):
        if self.stream is not None:
            return
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(self.directory / ".agent-instance.lock", os.O_RDWR | os.O_CREAT, 0o600)
        stream = os.fdopen(descriptor, "r+b")
        try:
            if os.name == "nt":
                import msvcrt

                if stream.seek(0, os.SEEK_END) == 0:
                    stream.write(b"0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            stream.close()
            raise RuntimeError("Agent data directory is already in use") from None
        self.stream = stream

    def release(self):
        if self.stream is None:
            return
        try:
            self.stream.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
        finally:
            self.stream.close()
            self.stream = None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_):
        self.release()


def _atomic_json(path: Path, value):
    data = json.dumps(value, ensure_ascii=True, allow_nan=False).encode("utf-8")
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=".message-")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Invalid Agent child message")
        result[key] = value
    return result


def _read_json(path, limit=4096, *, directory):
    data = _read_private_file(path, directory=directory, limit=limit)
    if len(data) > limit:
        raise ValueError("Invalid Agent child message")
    result = json.loads(data, object_pairs_hook=_unique_fields)
    if not isinstance(result, dict):
        raise ValueError("Invalid Agent child message")
    return result


class _JobFailure(Exception):
    def __init__(self, code, retryable=True):
        self.code, self.retryable = code, retryable
        super().__init__(code)


class AgentResearchWorker:
    def __init__(
        self,
        store: AgentResearchStore,
        *,
        max_seconds=600,
        source_commit=DEFAULT_SOURCE_COMMIT,
        child_command: Sequence[str] | None = None,
        poll_seconds=0.05,
        terminate_grace=3,
        webhook_dispatcher=None,
    ):
        self.store = store
        self.webhook_dispatcher = webhook_dispatcher
        self.max_seconds = _seconds(max_seconds, maximum=MAX_SECONDS)
        self.poll_seconds = _seconds(poll_seconds, maximum=1)
        self.terminate_grace = _seconds(terminate_grace, maximum=5)
        if not isinstance(source_commit, str) or not source_commit.strip():
            raise ValueError("Agent source commit is required")
        self.source_commit = source_commit
        if child_command is not None and (
            isinstance(child_command, (str, bytes))
            or not child_command
            or any(not isinstance(arg, str) or not arg for arg in child_command)
        ):
            raise ValueError("Invalid Agent child command")
        self.child_command = (
            list(child_command)
            if child_command is not None
            else [sys.executable, "-m", "sage_vllm_daily.topics.agent_jobs"]
        )
        if (
            os.name == "nt"
            and Path(self.child_command[0]).resolve() == Path(sys.executable).resolve()
        ):
            self.child_command[0] = sys._base_executable
        self.instance_lock = AgentInstanceLock(store.data_dir)
        self.stopping, self.wake = Event(), Event()
        self.thread = None
        self.process = None
        self._state_lock = RLock()
        self._termination_lock = Lock()

    def acquire_instance_lock(self):
        """Lifespan calls this before recovery can mutate any running job."""
        with self._state_lock:
            self.instance_lock.acquire()

    def start(self):
        with self._state_lock:
            if self.thread is not None and self.thread.is_alive():
                return
            self.acquire_instance_lock()
            self.stopping.clear()
            self.wake.clear()
            self.thread = Thread(target=self._run, name="agent-research-worker", daemon=True)
            try:
                self.thread.start()
            except Exception:
                self.instance_lock.release()
                raise RuntimeError("Agent worker failed to start") from None

    def notify(self):
        self.wake.set()

    def ready(self):
        return self.thread is not None and self.thread.is_alive() and not self.stopping.is_set()

    def _terminate(self, process):
        with self._termination_lock:
            if process.poll() is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=self.terminate_grace)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            else:
                process.wait(timeout=5)

    def stop(self):
        self.stopping.set()
        self.wake.set()
        with self._state_lock:
            process, thread = self.process, self.thread
        if process is not None:
            self._terminate(process)
        if thread is not None:
            thread.join(timeout=self.terminate_grace + 7)
            if thread.is_alive():
                # Never release ownership while its controller is still alive.
                raise RuntimeError("Agent worker did not stop within its shutdown deadline")
        with self._state_lock:
            self.instance_lock.release()

    def _run(self):
        try:
            while not self.stopping.is_set():
                self.wake.clear()
                try:
                    job = self.store.claim_next()
                    if job is not None:
                        self._process(job)
                        continue
                except Exception:
                    # No traceback, exception text, request or credentials.
                    # A transient store failure must not kill the controller.
                    pass
                self.wake.wait(self.poll_seconds)
        finally:
            with self._state_lock:
                self.instance_lock.release()

    def _attempts(self, job, state, used):
        if type(used) is not int or used < state["used"]:
            raise _JobFailure("invalid_report", False)
        if used > job["modelAttemptsReserved"]:
            self._attempts(job, state, job["modelAttemptsReserved"])
            raise _JobFailure("model_budget_exceeded", False)
        if used > state["used"]:
            self.store.record_model_attempts(
                job["id"], owner_key_id=job["ownerKeyId"], model_attempts_used=used
            )
            state["used"] = used

    def _progress(self, directory, job, state):
        expected = state["sequence"] + 1
        try:
            value = _read_json(directory / f"progress-{expected:06d}.json", directory=directory)
        except FileNotFoundError:
            return
        except PermissionError:
            if os.name == "nt":
                # Windows can briefly deny open while a new file is renamed.
                # The next bounded controller poll observes the published file.
                return
            raise
        except (ValueError, UnicodeError):
            raise _JobFailure("invalid_report", False) from None
        sequence, stage = value.get("sequence"), value.get("stage")
        if type(sequence) is not int or sequence < 1:
            raise _JobFailure("invalid_report", False)
        if sequence != expected or not isinstance(stage, str) or stage not in _STAGES:
            raise _JobFailure("invalid_report", False)
        self._attempts(job, state, value.get("model_attempts_used"))
        if stage != state["stage"]:
            self.store.update_stage(job["id"], stage, owner_key_id=job["ownerKeyId"])
            state["stage"] = stage
        state["sequence"] = sequence
        # The child cannot dispatch a model call before this durable receipt.
        # Every message has a new filename: no reader can prevent replacement
        # of an existing file on Windows, and no pending event is overwritten.
        _atomic_json(directory / f"ack-{sequence:06d}.json", {"sequence": sequence})

    def _execute(self, directory, job, state):
        _atomic_json(
            directory / "input.json",
            {
                "protocol": 1,
                "query": job["query"],
                "days": job["days"],
                "max_seconds": self.max_seconds,
                "model_attempts_per_job": job["modelAttemptsReserved"],
                **(
                    {"owner_key_id": job["ownerKeyId"], "job_id": job["id"]}
                    if budget_enabled()
                    else {}
                ),
            },
        )
        timed_out = Event()
        started = time.monotonic()
        with self._state_lock:
            if self.stopping.is_set():
                raise _JobFailure("worker_interrupted")
            process = subprocess.Popen(
                [*self.child_command, "--child", str(directory)],
                cwd=directory,
                env=build_child_environment(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
            )
            self.process = process

        def timeout():
            timed_out.set()
            try:
                self._terminate(process)
            except Exception:
                # The controller also reaps in finally; never emit a timer
                # thread traceback containing private subprocess metadata.
                pass

        # Keep the hard process deadline even if a SQLite write blocks the
        # controller. This watchdog never touches the database or job state.
        watchdog = Timer(max(0, self.max_seconds - (time.monotonic() - started)), timeout)
        watchdog.daemon = True
        watchdog_started = False
        try:
            watchdog.start()
            watchdog_started = True
            while True:
                if self.stopping.is_set():
                    raise _JobFailure("worker_interrupted")
                if timed_out.is_set() or time.monotonic() - started >= self.max_seconds:
                    raise _JobFailure("worker_timeout")
                self._progress(directory, job, state)
                # Accounting can block while the independent watchdog fires.
                # Its deliberate termination must stay a timeout, not a crash.
                if self.stopping.is_set():
                    raise _JobFailure("worker_interrupted")
                if timed_out.is_set() or time.monotonic() - started >= self.max_seconds:
                    raise _JobFailure("worker_timeout")
                if process.poll() is not None:
                    process.wait(timeout=5)
                    self._progress(directory, job, state)
                    if process.returncode != 0:
                        raise _JobFailure("execution_failed")
                    break
                remaining = max(0, self.max_seconds - (time.monotonic() - started))
                self.stopping.wait(min(self.poll_seconds, remaining))
        finally:
            watchdog.cancel()
            self._terminate(process)
            if watchdog_started:
                watchdog.join(timeout=self.terminate_grace + 6)
            with self._state_lock:
                self.process = None
        if self.stopping.is_set():
            raise _JobFailure("worker_interrupted")
        if timed_out.is_set() or time.monotonic() - started >= self.max_seconds:
            raise _JobFailure("worker_timeout")
        try:
            result = _read_json(directory / "result.json", limit=16_000_000, directory=directory)
        except (OSError, ValueError, UnicodeError):
            raise _JobFailure("invalid_report", False) from None
        self._attempts(job, state, result.get("model_attempts_used"))
        if result.get("status") == "failed":
            code, retryable = result.get("error_code"), result.get("retryable")
            if (
                not isinstance(code, str)
                or code not in _CHILD_ERRORS
                or type(retryable) is not bool
            ):
                raise _JobFailure("execution_failed")
            raise _JobFailure(code, retryable)
        if result.get("status") != "complete" or not isinstance(result.get("report"), dict):
            raise _JobFailure("invalid_report", False)
        return result["report"]

    def _process(self, job):
        state = {"used": job["modelAttemptsUsed"], "sequence": 0, "stage": "running"}
        failure = None
        try:
            with tempfile.TemporaryDirectory(prefix="agent-job-") as folder:
                report = self._execute(Path(folder), job, state)
            if self.stopping.is_set():
                raise _JobFailure("worker_interrupted")
            try:
                self.store.complete_job(
                    job["id"],
                    report,
                    owner_key_id=job["ownerKeyId"],
                    source_commit=self.source_commit,
                    model_attempts_used=state["used"],
                )
            except (TypeError, ValueError):
                raise _JobFailure("invalid_report", False) from None
            except OSError:
                raise _JobFailure("artifact_write_failed") from None
        except _JobFailure as error:
            failure = error
        except Exception:
            failure = _JobFailure("execution_failed")
        if failure is not None:
            self.store.fail_job(
                job["id"],
                owner_key_id=job["ownerKeyId"],
                error_code=failure.code,
                retryable=failure.retryable and not budget_enabled(),
                model_attempts_used=state["used"],
            )
        if self.webhook_dispatcher is not None:
            try:
                self.webhook_dispatcher.notify()
            except Exception:
                # Terminal state + outbox are already committed; polling will
                # recover delivery without ever rerunning the research job.
                pass


def run_child_job(
    query,
    *,
    days=30,
    max_seconds=600,
    model_attempts_per_job=10,
    progress=None,
    owner_key_id=None,
    job_id=None,
):
    """Run only research and return its original report and actual attempts.

    CountedModel enforces the requested budget, including failed calls, and
    disables the transport's hidden 429 retry. run_query has its own outer
    guard; the inner guard permits a smaller per-Agent reservation.
    """
    max_seconds = _seconds(max_seconds, maximum=MAX_SECONDS)
    if type(model_attempts_per_job) is not int or model_attempts_per_job <= 0:
        raise ValueError("Invalid Agent model attempt limit")
    if budget_enabled():
        from sage_vllm_daily.agents.harness import BudgetExceeded, HarnessError

        from .agent_execution import run_agent_query
        from .model_budget import ModelAttemptLimit
        from .verification import ResearchDeadline

        try:
            return run_agent_query(
                query,
                days=days,
                max_seconds=max_seconds,
                model_attempts_per_job=model_attempts_per_job,
                progress=progress,
                owner_key_id=owner_key_id,
                job_id=job_id,
            )
        except (WalletError, ModelAttemptLimit, BudgetExceeded):
            raise _JobFailure("model_budget_exceeded", False) from None
        except ResearchDeadline:
            raise _JobFailure("worker_timeout", False) from None
        except (HarnessError, ValueError):
            raise _JobFailure("model_unavailable", False) from None
    # Deliberately lazy: neither app import nor worker startup loads research.
    from dataclasses import replace

    from sage_vllm_daily.agents.harness import BudgetExceeded, HarnessError, LLMClient
    from sage_vllm_daily.config import ModelConfig

    from .model_budget import CountedModel, ModelAttemptLimit
    from .query import run_query
    from .verification import Deadline, ResearchDeadline

    used, stage = 0, "searching"

    def notify(new_stage):
        nonlocal stage
        stage = new_stage
        if progress is not None:
            progress(stage, used)

    try:
        client = LLMClient(replace(ModelConfig.for_report(), timeout_seconds=65, max_tokens=5000))
    except ValueError:
        raise _JobFailure("model_unavailable") from None

    class ReportingClient:
        def __getattr__(self, name):
            return getattr(client, name)

        def complete(self, *args, **kwargs):
            nonlocal used
            used += 1
            if progress is not None:
                progress(stage, used)
            kwargs["retry_rate_limit"] = False
            return client.complete(*args, **kwargs)

    try:
        model = CountedModel(
            ReportingClient(), Deadline(max_seconds), max_attempts=model_attempts_per_job
        )
        report = run_query(query, days=days, model=model, max_seconds=max_seconds, progress=notify)
        return {"status": "complete", "report": report, "model_attempts_used": used}
    except (ModelAttemptLimit, BudgetExceeded):
        raise _JobFailure("model_budget_exceeded", False) from None
    except ResearchDeadline:
        raise _JobFailure("worker_timeout") from None
    except HarnessError:
        raise _JobFailure("model_unavailable") from None
    finally:
        client.close()


class _ChildProgress:
    def __init__(self, directory):
        self.directory = directory
        self.sequence, self.used, self.last = 0, 0, None

    def __call__(self, stage, used):
        if (stage, used) == self.last:
            return
        self.sequence += 1
        self.used = used
        _atomic_json(
            self.directory / f"progress-{self.sequence:06d}.json",
            {"sequence": self.sequence, "stage": stage, "model_attempts_used": used},
        )
        while True:
            try:
                if (
                    _read_json(
                        self.directory / f"ack-{self.sequence:06d}.json", directory=self.directory
                    ).get("sequence")
                    == self.sequence
                ):
                    break
            except FileNotFoundError:
                pass
            except PermissionError:
                if os.name != "nt":
                    raise
            time.sleep(0.01)
        self.last = stage, used


def _child_main(directory):
    progress = _ChildProgress(directory)
    try:
        payload = _read_json(directory / "input.json", directory=directory)
        if payload.pop("protocol", None) != 1:
            raise ValueError("Invalid Agent child protocol")
        result = run_child_job(**payload, progress=progress)
    except _JobFailure as error:
        result = {
            "status": "failed",
            "error_code": error.code,
            "retryable": error.retryable,
            "model_attempts_used": progress.used,
        }
    except Exception:
        result = {
            "status": "failed",
            "error_code": "research_failed",
            "retryable": True,
            "model_attempts_used": progress.used,
        }
    try:
        _atomic_json(directory / "result.json", result)
    except Exception:
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description="Private Agent research child")
    parser.add_argument("--child", type=Path, required=True)
    args = parser.parse_args()
    return _child_main(args.child)


if __name__ == "__main__":
    raise SystemExit(main())
