"""Bounded, process-isolated SAGE stages (isage 0.3.2.4).

Only JSON DTOs cross the socket. Capabilities, credentials and storage handles stay
in the host. This is a lifecycle boundary, not an OS security sandbox. The v1
adapter permits read capabilities only; paid sends still belong to the existing
authoritative budget transport, not to this runner.

A stage is one envelope -> one locked Map -> one sink. Tagged shards are data,
never native branches. Host admission is bounded with no waiting submission queue.
The child must be reaped AND any host capability drained before releasing a slot.
Importing this module does not import SAGE into the host/control plane.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import select
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path

from research_agent_core.contracts import (
    CONTRACT_VERSION,
    Cancellation,
    Capability,
    ChatBenchmarkMeasurement,
    ExecutionStatus,
    ItemOutcome,
    ItemStatus,
    RunEvent,
    RunnerBackend,
    SettlementStatus,
    StageEnvelope,
    StageOutcome,
    ToolCall,
    ToolEffect,
    ToolResult,
    ToolSpec,
)

_FRAME_LIMIT = 256 * 1024
_TOPOLOGY = ("source", "map", "sink")
_WINDOWS = os.name == "nt"


def _credential_free(value):
    """Reject credential-shaped fields; trusted gateways still own data redaction."""
    if isinstance(value, Mapping):
        for key, child in value.items():
            normalized = key.lower().replace("_", "").replace("-", "")
            if any(
                word in normalized
                for word in (
                    "authorization",
                    "apikey",
                    "token",
                    "secret",
                    "password",
                    "credential",
                    "cookie",
                    "dbhandle",
                )
            ):
                raise ValueError("credential field cannot cross stage IPC")
            _credential_free(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _credential_free(child)


class StageAbort(Exception):
    """A trusted adapter's fatal boundary rejection, never an item-local error."""

    def __init__(self, code: str = "boundary_rejected") -> None:
        # Diagnostic validation prevents arbitrary exception/body text escaping.
        ItemOutcome(item_id="boundary", status=ItemStatus.FAILED, diagnostic={"error_code": code})
        self.code = code
        super().__init__(code)


class RunnerBusy(RuntimeError):
    """Admission capacity exhausted; nothing was queued or started."""


@dataclass(frozen=True)
class StageItem:
    item_id: str
    label: str
    calls: tuple[ToolCall, ...]

    def to_dict(self) -> dict:
        return {
            "item_id": self.item_id,
            "label": self.label,
            "calls": [call.to_dict() for call in self.calls],
        }


@dataclass(frozen=True)
class StagePlan:
    """Trusted, bounded input manifest. Empty tagged shards are explicit labels."""

    input_ref: str
    expected_ids: tuple[str, ...]
    labels: tuple[str, ...]
    items: tuple[StageItem, ...]
    topology: tuple[str, ...] = _TOPOLOGY

    def validate(self, envelope: StageEnvelope, specs: Mapping[str, ToolSpec]) -> None:
        if self.topology != _TOPOLOGY:
            raise ValueError("only source -> map -> sink is permitted")
        if self.input_ref != envelope.input_ref:
            raise ValueError("input manifest mismatch")
        if len(set(self.labels)) != len(self.labels) or not self.labels:
            raise ValueError("invalid shard labels")
        ids = [item.item_id for item in self.items]
        if (
            len(set(ids)) != len(ids)
            or len(set(self.expected_ids)) != len(self.expected_ids)
            or set(ids) != set(self.expected_ids)
        ):
            raise ValueError("missing or duplicate manifest item")
        calls = [call for item in self.items for call in item.calls]
        if len({call.call_id for call in calls}) != len(calls):
            raise ValueError("duplicate call id")
        if len(calls) > envelope.run.max_steps:
            raise ValueError("stage step budget exceeded")
        for item in self.items:
            if not item.item_id or item.label not in self.labels:
                raise ValueError("invalid tagged item")
            for call in item.calls:
                spec = specs.get(call.name)
                if (
                    call.name not in envelope.capability_names
                    or spec is None
                    or spec.effect is not ToolEffect.READ
                    or call.permission_scope != spec.permission_scope
                    or call.permission_scope != envelope.run.scope_ref
                ):
                    raise ValueError("capability, scope or effect not permitted")

    def to_dict(self) -> dict:
        return {
            "input_ref": self.input_ref,
            "expected_ids": self.expected_ids,
            "labels": self.labels,
            "items": [item.to_dict() for item in self.items],
            "topology": self.topology,
        }

    @classmethod
    def from_dict(cls, value: dict) -> StagePlan:
        return cls(
            input_ref=value["input_ref"],
            expected_ids=tuple(value["expected_ids"]),
            labels=tuple(value["labels"]),
            items=tuple(
                StageItem(
                    item["item_id"],
                    item["label"],
                    tuple(ToolCall.from_dict(c) for c in item["calls"]),
                )
                for item in value["items"]
            ),
            topology=tuple(value["topology"]),
        )


@dataclass(frozen=True)
class StageMetrics:
    dispatch_overhead_ms: float = 0.0
    total_ms: float = 0.0
    ttft_ms: float = 0.0
    rss_mib: float = 0.0
    delta_rss_mib: float = 0.0
    child_pid: int | None = None
    child_exitcode: int | None = None
    reaped: bool = False
    terminated: bool = False
    killed: bool = False
    cancel_to_reap_ms: float | None = None
    jobs_remaining: int | None = None
    threads_before: int | None = None
    threads_after: int | None = None
    resources_closed: int = 0
    max_operator_concurrency: int = 0


def _rss_mib() -> float:
    """Process peak RSS, not instantaneous RSS; no /proc dependency."""
    if _WINDOWS:
        import ctypes
        from ctypes import wintypes

        class ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        query = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
        query.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCounters), wintypes.DWORD)
        query.restype = wintypes.BOOL
        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        if not query(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        return counters.PeakWorkingSetSize / (1024 * 1024)
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024 if sys.platform == "darwin" else 1024)


class _Channel:
    """Length-prefixed, bounded JSON; no pickle or arbitrary object decoding."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.buffer = bytearray()

    def send(self, message: dict) -> None:
        _credential_free(message)
        data = json.dumps(message, separators=(",", ":"), allow_nan=False).encode()
        if len(data) > _FRAME_LIMIT:
            raise ValueError("IPC frame limit exceeded")
        self.sock.sendall(struct.pack("!I", len(data)) + data)

    def receive(self, timeout: float = 0.01) -> dict | None:
        if len(self.buffer) >= 4:
            size = struct.unpack("!I", self.buffer[:4])[0]
            if size > _FRAME_LIMIT:
                raise ValueError("IPC frame limit exceeded")
            if len(self.buffer) >= size + 4:
                data = bytes(self.buffer[4 : size + 4])
                del self.buffer[: size + 4]
                value = json.loads(data)
                if not isinstance(value, dict):
                    raise ValueError("expected JSON object")
                return value
        if select.select([self.sock], [], [], timeout)[0]:
            data = self.sock.recv(65536)
            if not data:
                raise EOFError("child channel closed")
            self.buffer.extend(data)
            return self.receive(0)
        return None


def _aggregate(
    envelope: StageEnvelope, plan: StagePlan, items: list[ItemOutcome], code=""
) -> StageOutcome:
    ids = [item.item_id for item in items]
    if len(ids) != len(set(ids)) or set(ids) != set(plan.expected_ids):
        code = code or "manifest_mismatch"
        by_id = {item.item_id: item for item in items if item.item_id in plan.expected_ids}
        items = [
            by_id.get(
                i,
                ItemOutcome(
                    item_id=i, status=ItemStatus.PENDING, diagnostic={"error_code": "missing_item"}
                ),
            )
            for i in plan.expected_ids
        ]
    status = ExecutionStatus.COMPLETED
    if code or any(item.status is not ItemStatus.OK for item in items):
        status = ExecutionStatus.FAILED
    return StageOutcome(
        run_id=envelope.run.run_id,
        stage_id=envelope.stage_id,
        execution_status=status,
        settlement_status=SettlementStatus.PENDING
        if code == "sent_unknown"
        else SettlementStatus.NOT_REQUIRED,
        items=tuple(items),
        diagnostic={"error_code": code} if code else {},
    )


class _SerialStage:
    """One instance cannot reenter even through SAGE's 8-thread local adapter."""

    def __init__(self, plan, check, invoke, on_item) -> None:
        self.plan, self.check, self.invoke, self.on_item = plan, check, invoke, on_item
        self.lock = threading.Lock()
        self.active = self.max_active = 0
        self.closed = False

    def execute(self, envelope: StageEnvelope) -> list[ItemOutcome]:
        with self.lock:
            self.check()  # operator entry
            self.active += 1
            self.max_active = max(self.active, self.max_active)
            try:
                result = []
                for item in self.plan.items:
                    self.check()  # each item, including empty/no-op items
                    artifact = None
                    status, diagnostic = ItemStatus.OK, {}
                    try:
                        for call in item.calls:
                            self.check()  # immediately before capability/send action
                            answer = self.invoke(call)
                            self.check()  # tool completion/output fence
                            if answer.call_id != call.call_id or answer.name != call.name:
                                raise StageAbort("tool_identity_mismatch")
                            if answer.error_code in {
                                "authorization_denied",
                                "budget_exceeded",
                                "cancelled",
                                "sent_unknown",
                            }:
                                raise StageAbort(answer.error_code)
                            status = answer.status
                            artifact = answer.source_ref
                            if status is not ItemStatus.OK:
                                diagnostic = {"error_code": answer.error_code or "item_rejected"}
                                break
                    except StageAbort:
                        raise
                    except Exception:
                        # No raw exception strings, prompts or previews in diagnostics.
                        status, diagnostic = ItemStatus.FAILED, {"error_code": "item_error"}
                    outcome = ItemOutcome(
                        item_id=item.item_id,
                        status=status,
                        artifact_ref=artifact,
                        diagnostic=diagnostic,
                    )
                    self.on_item(outcome)
                    result.append(outcome)
                return result
            finally:
                self.active -= 1

    def close(self) -> None:
        self.closed = True


def _execute_sage(envelope, plan, check, invoke, on_item) -> tuple[StageOutcome, dict]:
    """Child-only runtime; also exposed privately for offline lifecycle regression."""
    from sage.foundation import BatchFunction, MapFunction, SinkFunction
    from sage.runtime.environments import LocalEnvironment
    from sage.runtime.local_backend import get_local_runtime_backend

    if version("isage") != "0.3.2.4":
        raise StageAbort("unsupported_isage_version")
    threads_before = threading.active_count()
    registered = []
    output = []
    serial = _SerialStage(plan, check, invoke, on_item)
    registered.append(serial)

    class Source(BatchFunction):
        def __init__(self):
            super().__init__()
            self.done = False
            registered.append(self)

        def execute(self):
            if self.done:
                return None
            self.done = True
            check()
            return envelope

        def close(self):
            self.done = True

    class StageMap(MapFunction):
        def __init__(self):
            super().__init__()
            registered.append(self)

        def execute(self, data):
            return serial.execute(data)

        def close(self):
            pass

    class Sink(SinkFunction):
        def __init__(self):
            super().__init__()
            registered.append(self)

        def execute(self, data):
            check()
            output.extend(data)

        def close(self):
            pass

    env = LocalEnvironment("isolated_stage")
    manager = env.jobmanager
    before_jobs = set(manager.jobs)
    code = ""
    cleanup_errors = 0
    try:
        env.from_batch(Source).map(StageMap, parallelism=1).sink(Sink)
        # No graph supplied by the caller; these are the ONLY three nodes.
        if tuple(type(node).__name__ for node in env.pipeline) != (
            "BatchTransformation",
            "MapTransformation",
            "SinkTransformation",
        ):
            raise StageAbort("unsafe_topology")
        env.submit(autostop=True)
    except StageAbort:
        raise
    except Exception:
        code = "framework_error"
    finally:
        for entry in reversed(registered):
            try:
                entry.close()
            except Exception:
                cleanup_errors += 1
        # env.close() clears its UUID, so preserve job identity BEFORE closing it.
        owned_jobs = set(manager.jobs) - before_jobs
        try:
            env.close()
        except Exception:
            cleanup_errors += 1
        for job_id in owned_jobs:
            try:
                manager.delete_job(job_id, force=True)
                manager.deleted_jobs.pop(job_id, None)  # tombstones also grow globally
            except Exception:
                cleanup_errors += 1
        try:
            get_local_runtime_backend().stop()  # waits for the actor executor to drain
        except Exception:
            cleanup_errors += 1
    if cleanup_errors:
        code = "cleanup_error"
    stats = {
        "jobs_remaining": len(set(manager.jobs) - before_jobs),
        "threads_before": threads_before,
        "threads_after": threading.active_count(),
        "resources_closed": len(registered) - cleanup_errors,
        "max_operator_concurrency": serial.max_active,
    }
    return _aggregate(envelope, plan, output, code), stats


def _child_main(fd: int | None = None) -> None:
    baseline = _rss_mib()
    if fd is None:
        # Windows has no pass_fds. Duplicate only this socket into the exact
        # child PID and send its bounded opaque descriptor over private stdin.
        shared = sys.stdin.buffer.readline(8193)
        if len(shared) > 8192 or not shared.endswith(b"\n"):
            raise ValueError("invalid socket descriptor")
        child_socket = socket.fromshare(base64.b64decode(shared.strip(), validate=True))
    else:
        child_socket = socket.socket(fileno=fd)
    child_socket.settimeout(1.0)
    channel = _Channel(child_socket)

    def rpc(kind, **data):
        channel.send({"kind": kind, **data})
        while (reply := channel.receive(0.05)) is None:
            pass
        if reply["kind"] == "cancel":
            raise StageAbort("cancelled")
        if reply["kind"] == "abort":
            raise StageAbort(reply["code"])
        return reply

    try:
        while (initial := channel.receive(0.05)) is None:
            pass
        envelope = StageEnvelope.from_dict(initial["envelope"])
        plan = StagePlan.from_dict(initial["plan"])

        def check():
            reply = rpc("guard", fence=envelope.fence)
            if reply["fence"] != envelope.fence:
                raise StageAbort("lease_revoked")

        def invoke(call):
            return ToolResult.from_dict(
                rpc("call", call=call.to_dict(), fence=envelope.fence)["result"]
            )

        outcome, stats = _execute_sage(
            envelope,
            plan,
            check,
            invoke,
            lambda item: channel.send({"kind": "item", "item": item.to_dict()}),
        )
        channel.send(
            {
                "kind": "result",
                "outcome": outcome.to_dict(),
                "stats": stats,
                "rss_mib": _rss_mib(),
                "delta_rss_mib": max(0.0, _rss_mib() - baseline),
            }
        )
    except StageAbort as exc:
        channel.send(
            {
                "kind": "abort",
                "code": exc.code,
                "rss_mib": _rss_mib(),
                "delta_rss_mib": max(0.0, _rss_mib() - baseline),
            }
        )
    except Exception:
        channel.send(
            {
                "kind": "abort",
                "code": "framework_error",
                "rss_mib": _rss_mib(),
                "delta_rss_mib": max(0.0, _rss_mib() - baseline),
            }
        )
    finally:
        channel.sock.close()


class SageStageRunner:
    """StageRunner protocol adapter; one fresh interpreter and environment per run.

    Capabilities run behind a host JSON broker. A capability may implement
    ``call_fenced(call, check)`` to recheck the same cancellation/epoch at its real
    I/O boundary. Ordinary read ``call`` is supported but MUST have finite I/O
    timeouts: Python cannot forcibly stop its thread, so cancellation drains it
    before returning. No execution slot is released while that thread is alive.
    ``emit`` is synchronous and must acknowledge persistence or raise.
    """

    def __init__(
        self,
        plan: StagePlan,
        tool_specs: Mapping[str, ToolSpec],
        *,
        max_in_flight: int = 1,
        max_items: int = 1024,
        grace_seconds: float = 0.2,
        lease_epoch: Callable[[], int] | None = None,
        sequence_start: int = 0,
    ):
        if (
            max_in_flight < 1
            or max_items < 1
            or not math.isfinite(grace_seconds)
            or grace_seconds < 0
            or sequence_start < 0
        ):
            raise ValueError("invalid runner limits")
        if len(plan.items) > max_items:
            raise ValueError("bounded stage input exceeded")
        self.plan, self.tool_specs = plan, dict(tool_specs)
        self.grace_seconds, self.lease_epoch = grace_seconds, lease_epoch
        self.sequence_start = sequence_start
        self._slots = threading.BoundedSemaphore(max_in_flight)
        self.last_metrics = StageMetrics()

    def run(
        self,
        envelope: StageEnvelope,
        capabilities: Mapping[str, Capability],
        emit: Callable[[RunEvent], None],
        cancellation: Cancellation,
    ) -> StageOutcome:
        if envelope.run.backend is not RunnerBackend.SAGE_ISOLATED:
            raise ValueError("run backend is frozen; expected sage_isolated")
        self.plan.validate(envelope, self.tool_specs)
        if not all(c.name in capabilities for i in self.plan.items for c in i.calls):
            raise ValueError("missing capability")
        if not self._slots.acquire(blocking=False):
            raise RunnerBusy("stage admission full")
        started = time.perf_counter()
        process = None
        channel = None
        pool = None
        active: Future | None = None
        active_call: ToolCall | None = None
        canceled_at = None
        reaped_at = None
        stopped = threading.Event()
        items = []
        dispatch = first_item = None
        response = None
        code = ""
        terminated = killed = False
        seq = self.sequence_start

        def check():
            if stopped.is_set() or cancellation.is_cancelled():
                raise StageAbort("cancelled")
            if self.lease_epoch is not None and self.lease_epoch() != envelope.fence:
                raise StageAbort("lease_revoked")
            if time.time() >= envelope.run.deadline_epoch_s:
                raise StageAbort("deadline_exceeded")

        def event(kind, diagnostic=None):
            nonlocal seq
            seq += 1
            emit(
                RunEvent(
                    schema_version=CONTRACT_VERSION,
                    run_id=envelope.run.run_id,
                    turn_or_stage_id=envelope.stage_id,
                    seq=seq,
                    attempt=envelope.attempt,
                    fence=envelope.fence,
                    event_type=kind,
                    at=datetime.now(timezone.utc).isoformat(),
                    payload_ref=None,
                    diagnostic=diagnostic or {},
                )
            )

        def invoke(call):
            check()  # host authority: revalidate before actual capability dispatch
            capability = capabilities[call.name]
            fenced = getattr(capability, "call_fenced", None)
            if fenced is not None:
                return fenced(call, check)
            return capability.call(call)

        try:
            check()
            event("stage.accepted")
            # No inherited secret environment, CWD, stdin, DB handles or pickle.
            import research_agent_core.contracts as contracts

            source_path = str(Path(__file__).resolve().parents[2])
            core_path = str(Path(contracts.__file__).resolve().parents[1])
            with tempfile.TemporaryDirectory(prefix="sage-stage-") as child_home:
                host, child = socket.socketpair(socket.AF_INET) if _WINDOWS else socket.socketpair()
                host.settimeout(1.0)
                channel = _Channel(host)
                try:
                    command = [
                        sys.executable,
                        "-B",
                        "-c",
                        "from sage_vllm_daily.runtime.stage_runner import _child_main; "
                        + (
                            "_child_main()"
                            if _WINDOWS
                            else "import sys; _child_main(int(sys.argv[1]))"
                        ),
                    ]
                    descriptor_options = {}
                    child_env = {
                        "PATH": os.defpath,
                        "PYTHONPATH": os.pathsep.join((source_path, core_path)),
                        "HOME": child_home,
                        "TMPDIR": child_home,
                        "PYTHONDONTWRITEBYTECODE": "1",
                    }
                    if _WINDOWS:
                        child_env.update(TEMP=child_home, TMP=child_home)
                        for name in ("SystemRoot", "WINDIR", "SystemDrive"):
                            if name in os.environ:
                                child_env[name] = os.environ[name]
                    else:
                        command.append(str(child.fileno()))
                        descriptor_options["pass_fds"] = (child.fileno(),)
                    process = subprocess.Popen(
                        command,
                        **descriptor_options,
                        stdin=subprocess.PIPE if _WINDOWS else subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        cwd=child_home,
                        env=child_env,
                    )
                    if _WINDOWS:
                        try:
                            process.stdin.write(base64.b64encode(child.share(process.pid)) + b"\n")
                            process.stdin.flush()
                        finally:
                            process.stdin.close()
                finally:
                    child.close()
                channel.send({"envelope": envelope.to_dict(), "plan": self.plan.to_dict()})
                pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stage_capability")
                allowed = {c.call_id: c for i in self.plan.items for c in i.calls}
                seen_calls = set()
                while True:
                    try:
                        check()
                    except StageAbort as exc:
                        if canceled_at is None:
                            code = exc.code
                            canceled_at = time.perf_counter()
                            stopped.set()  # fence first, signal second
                            channel.send({"kind": "cancel"})
                    if (
                        canceled_at is not None
                        and time.perf_counter() - canceled_at >= self.grace_seconds
                    ):
                        if process.poll() is None:
                            process.terminate()
                            terminated = True
                        break
                    if active is not None and active.done():
                        try:
                            result = active.result()
                            if not isinstance(result, ToolResult):
                                raise TypeError("expected ToolResult")
                            if canceled_at is None:
                                channel.send({"kind": "reply", "result": result.to_dict()})
                        except StageAbort as exc:
                            code = exc.code
                            channel.send({"kind": "abort", "code": code})
                        except PermissionError:
                            code = "authorization_denied"
                            channel.send({"kind": "abort", "code": code})
                        except Exception:
                            # Ordinary malformed item is isolated by the Map.
                            assert active_call is not None
                            channel.send(
                                {
                                    "kind": "reply",
                                    "result": ToolResult(
                                        call_id=active_call.call_id,
                                        name=active_call.name,
                                        status=ItemStatus.FAILED,
                                        preview="",
                                        error_code="item_error",
                                    ).to_dict(),
                                }
                            )
                        active = None
                    try:
                        message = channel.receive()
                    except EOFError:
                        break
                    if message is None:
                        if process.poll() is not None:
                            break
                        continue
                    kind = message["kind"]
                    if kind in {"guard", "call"}:
                        if dispatch is None:
                            dispatch = time.perf_counter()
                            event("stage.running")
                        if canceled_at is not None:
                            continue
                        if message["fence"] != envelope.fence:
                            raise StageAbort("lease_revoked")
                        if kind == "guard":
                            channel.send({"kind": "reply", "fence": envelope.fence})
                        else:
                            active_call = ToolCall.from_dict(message["call"])
                            if (
                                active is not None
                                or allowed.get(active_call.call_id) != active_call
                                or active_call.call_id in seen_calls
                            ):
                                raise StageAbort("unexpected_tool_call")
                            seen_calls.add(active_call.call_id)
                            active = pool.submit(invoke, active_call)
                    elif kind == "item":
                        check()
                        items.append(ItemOutcome.from_dict(message["item"]))
                        if first_item is None:
                            first_item = time.perf_counter()
                        event("stage.item", {"count": len(items)})
                    elif kind == "result":
                        response = message
                        break
                    elif kind == "abort":
                        code = message["code"]
                        response = message
                        break
                    else:
                        raise StageAbort("invalid_ipc_message")
                # A result or SAGE's 'stopped' is never proof of process exit.
                if process.poll() is None:
                    try:
                        process.wait(timeout=self.grace_seconds)
                    except subprocess.TimeoutExpired:
                        process.terminate()
                        terminated = True
                try:
                    process.wait(timeout=max(self.grace_seconds, 0.05))
                except subprocess.TimeoutExpired:
                    process.kill()
                    killed = True
                    process.wait()
                reaped_at = time.perf_counter()
        except StageAbort as exc:
            code = exc.code
        except Exception:
            code = "supervisor_error"
        finally:
            stopped.set()
            if process is not None and process.poll() is None:
                process.terminate()
                terminated = True
                try:
                    process.wait(timeout=max(self.grace_seconds, 0.05))
                except subprocess.TimeoutExpired:
                    process.kill()
                    killed = True
                    process.wait()
            if process is not None and reaped_at is None:
                reaped_at = time.perf_counter()
            if channel is not None:
                channel.sock.close()
            if pool is not None:
                pool.shutdown(wait=True, cancel_futures=True)  # drain, never detach host work
            # Metrics are published only after wait/reap and host capability drain.
            ended = time.perf_counter()
            stats = response.get("stats", {}) if response else {}
            metrics = StageMetrics(
                dispatch_overhead_ms=((dispatch or ended) - started) * 1000,
                total_ms=(ended - started) * 1000,
                ttft_ms=((first_item or ended) - started) * 1000,
                rss_mib=response.get("rss_mib", 0.0) if response else 0.0,
                delta_rss_mib=response.get("delta_rss_mib", 0.0) if response else 0.0,
                child_pid=process.pid if process else None,
                child_exitcode=process.returncode if process else None,
                reaped=process is not None and process.returncode is not None,
                terminated=terminated,
                killed=killed,
                cancel_to_reap_ms=(reaped_at - canceled_at) * 1000
                if canceled_at is not None and reaped_at is not None
                else None,
                **stats,
            )
            self.last_metrics = metrics
            self._slots.release()
        if process is not None and process.returncode != 0 and not code:
            code = "child_exit_error"
        # stopped is set by cleanup; inspect the external authority separately.
        if cancellation.is_cancelled():
            code = "cancelled"
        elif self.lease_epoch is not None and self.lease_epoch() != envelope.fence:
            code = "lease_revoked"
        elif time.time() >= envelope.run.deadline_epoch_s:
            code = "deadline_exceeded"
        if response is not None and not code:
            outcome = StageOutcome.from_dict(response["outcome"])
            verified = _aggregate(
                envelope, self.plan, items, outcome.diagnostic.get("error_code", "")
            )
            if outcome != verified:
                outcome = _aggregate(envelope, self.plan, items, "manifest_mismatch")
        else:
            outcome = _aggregate(envelope, self.plan, items, code or "missing_result")
        if code in {"cancelled", "lease_revoked"}:
            outcome = StageOutcome(
                run_id=outcome.run_id,
                stage_id=outcome.stage_id,
                execution_status=ExecutionStatus.CANCELLED,
                settlement_status=outcome.settlement_status,
                items=outcome.items,
                diagnostic={"error_code": code},
            )
        try:
            event("stage." + outcome.execution_status.value, dict(outcome.diagnostic))
        except Exception:
            outcome = _aggregate(envelope, self.plan, list(outcome.items), "event_write_failed")
        self.last_metrics = replace(metrics, total_ms=(time.perf_counter() - started) * 1000)
        return outcome


@dataclass
class _NeverCancelled:
    def is_cancelled(self):
        return False


@dataclass
class _PublicCapability:
    """Fixed synthetic public evidence, used identically by both offline schemes."""

    def call(self, call):
        text = {
            "retrieve": "Public fixture: a KV cache reuses attention keys and values.",
            "answer": "Reusing KV tensors avoids recomputing the prompt at each generated token.",
        }[call.arguments["operation"]]
        digest = hashlib.sha256(text.encode()).hexdigest()
        return ToolResult(
            call_id=call.call_id,
            name=call.name,
            status=ItemStatus.OK,
            preview=text,
            source_ref="sha256:" + digest,
            content_hash=digest,
        )


@dataclass
class BenchmarkProbe:
    measurements: tuple[ChatBenchmarkMeasurement, ...]
    cancellation_reaped: bool
    cancellation_total_ms: float
    cancel_post_2s_sends: int
    cancel_to_reap_ms: float | None
    child_metrics: tuple[StageMetrics, ...]
    cancel_sends_before: dict[str, int]
    cancel_sends_after: dict[str, int]
    platform: str = field(default_factory=lambda: sys.platform)


def run_offline_chat_benchmark(samples: int = 20) -> BenchmarkProbe:
    """Honest cold-interpreter microbenchmark; no model/network calls or padding.

    These tiny public stages may FAIL the <=10% dispatch gate. Compare that result
    as measured rather than adding synthetic sleeps to manufacture a pass.
    Cancellation exercises actual fenced capability actions for >2s on both paths.
    """
    from research_agent_core.contracts import RunEnvelope, TrackKind

    if samples < 1:
        raise ValueError("at least one paired sample is required")
    spec = ToolSpec(
        name="public_fixture",
        input_schema={"type": "object"},
        effect=ToolEffect.READ,
        permission_scope="public",
        cancellable=True,
    )
    plan = StagePlan(
        "public:kv",
        ("retrieve", "answer"),
        ("search", "answer"),
        tuple(
            StageItem(
                op,
                label,
                (
                    ToolCall(
                        call_id=op,
                        name=spec.name,
                        arguments={"operation": op},
                        permission_scope="public",
                    ),
                ),
            )
            for op, label in (("retrieve", "search"), ("answer", "answer"))
        ),
    )
    capabilities = {spec.name: _PublicCapability()}
    measurements, child_metrics = [], []
    for sample in range(samples):
        env = StageEnvelope(
            run=RunEnvelope(
                contract_version=CONTRACT_VERSION,
                run_id=f"public-{sample}",
                track=TrackKind.PERSONAL_AGENT,
                scope_ref="public",
                workflow_version="public-kv-v1",
                backend=RunnerBackend.SAGE_ISOLATED,
                source_commit="offline",
                input_hash="public-kv-v1",
                deadline_epoch_s=time.time() + 30,
                max_steps=2,
                max_sends=1,
            ),
            stage_id="public_chat",
            attempt=1,
            fence=1,
            input_ref=plan.input_ref,
            capability_names=(spec.name,),
        )
        before = _rss_mib()
        start = time.perf_counter()
        first_output = []
        serial = _SerialStage(
            plan,
            lambda: None,
            capabilities[spec.name].call,
            lambda item: first_output.append(time.perf_counter()),
        )
        dispatched = time.perf_counter()
        direct = _aggregate(env, plan, serial.execute(env))
        end = time.perf_counter()
        direct_metrics = StageMetrics(
            dispatch_overhead_ms=(dispatched - start) * 1000,
            total_ms=(end - start) * 1000,
            ttft_ms=(first_output[0] - start) * 1000,
            rss_mib=_rss_mib(),
            delta_rss_mib=max(0.0, _rss_mib() - before),
        )
        runner = SageStageRunner(plan, {spec.name: spec})
        isolated = runner.run(env, capabilities, lambda event: None, _NeverCancelled())
        child_metrics.append(runner.last_metrics)
        # Conservative per-run summed process peaks (host + new child), not an
        # assertion of simultaneous instantaneous RSS. Starting the interpreter
        # is itself extra memory: do not count only the child's post-import delta.
        combined = replace(
            runner.last_metrics,
            rss_mib=_rss_mib() + runner.last_metrics.rss_mib,
            delta_rss_mib=max(0.0, _rss_mib() - before) + runner.last_metrics.rss_mib,
        )
        for backend, outcome, metrics in (
            (RunnerBackend.PYTHON_DIRECT, direct, direct_metrics),
            (RunnerBackend.SAGE_ISOLATED, isolated, combined),
        ):
            semantic = {
                "execution": outcome.execution_status.value,
                "settlement": outcome.settlement_status.value,
                "items": [i.to_dict() for i in outcome.items],
                "diagnostic": dict(outcome.diagnostic),
            }
            parity = hashlib.sha256(json.dumps(semantic, sort_keys=True).encode()).hexdigest()
            measurements.append(
                ChatBenchmarkMeasurement(
                    case_id="public_kv",
                    sample_id=str(sample),
                    backend=backend,
                    ttft_ms=metrics.ttft_ms,
                    dispatch_overhead_ms=metrics.dispatch_overhead_ms,
                    total_ms=metrics.total_ms,
                    rss_mib=metrics.rss_mib,
                    delta_rss_mib=metrics.delta_rss_mib,
                    cancel_post_2s_sends=0,
                    parity_hash=parity,
                )
            )
    # Each backend gets a real >2s cancellation exercise, not a fabricated zero.
    post_counts, before_counts, after_counts = {}, {}, {}
    reaped, cancellation_ms, reap_ms = False, 0.0, None
    for backend in RunnerBackend:
        cancel = threading.Event()
        entered = threading.Event()
        sends = []

        class CancellationToken:
            def is_cancelled(self):
                return cancel.is_set()

        class CancelProbe:
            def call_fenced(self, call, check):
                check()
                sends.append(time.perf_counter())
                entered.set()
                for _ in range(225):
                    time.sleep(0.01)
                    try:
                        check()
                    except StageAbort:
                        continue
                    sends.append(time.perf_counter())
                check()
                return capabilities[spec.name].call(call)

        def direct_probe():
            def check():
                if cancel.is_set():
                    raise StageAbort("cancelled")

            try:
                _SerialStage(
                    plan,
                    check,
                    lambda call: CancelProbe().call_fenced(call, check),
                    lambda item: None,
                ).execute(env)
            except StageAbort:
                pass

        runner = SageStageRunner(plan, {spec.name: spec}, grace_seconds=0.05)
        with ThreadPoolExecutor(max_workers=1) as executor:
            if backend is RunnerBackend.SAGE_ISOLATED:
                future = executor.submit(
                    runner.run,
                    env,
                    {spec.name: CancelProbe()},
                    lambda event: None,
                    CancellationToken(),
                )
            else:
                future = executor.submit(direct_probe)
            if not entered.wait(10):
                cancel.set()
                raise RuntimeError("cancellation probe did not start")
            canceled = time.perf_counter()
            cancel.set()
            future.result(timeout=10)
        post_counts[backend] = sum(at > canceled + 2 for at in sends)
        before_counts[backend.value] = sum(at <= canceled for at in sends)
        after_counts[backend.value] = sum(at > canceled for at in sends)
        if backend is RunnerBackend.SAGE_ISOLATED:
            reaped = runner.last_metrics.reaped
            cancellation_ms = (time.perf_counter() - canceled) * 1000
            reap_ms = runner.last_metrics.cancel_to_reap_ms
    measurements = tuple(
        replace(m, cancel_post_2s_sends=post_counts[m.backend]) for m in measurements
    )
    return BenchmarkProbe(
        measurements,
        reaped,
        cancellation_ms,
        max(post_counts.values()),
        reap_ms,
        tuple(child_metrics),
        before_counts,
        after_counts,
    )
