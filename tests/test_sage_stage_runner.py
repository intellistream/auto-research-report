"""Real isage 0.3.2.4 offline regressions; no fake LocalEnvironment."""

from __future__ import annotations

import gc
import importlib.metadata
import json
import os
import signal
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace

import pytest
from research_agent_core.contracts import (
    CONTRACT_VERSION,
    ExecutionStatus,
    ItemOutcome,
    ItemStatus,
    RunEnvelope,
    RunnerBackend,
    SettlementStatus,
    StageEnvelope,
    ToolCall,
    ToolEffect,
    ToolResult,
    ToolSpec,
    TrackKind,
    evaluate_sage_chat_gate,
    validate_sequence,
)

from sage_vllm_daily.runtime.stage_runner import (
    RunnerBusy,
    SageStageRunner,
    StageAbort,
    StageItem,
    StagePlan,
    _aggregate,
    _Channel,
    _execute_sage,
    _NeverCancelled,
    _rss_mib,
    _SerialStage,
    run_offline_chat_benchmark,
)


def fixture(ids=("a", "b"), **options):
    spec = ToolSpec(
        name="public_read",
        input_schema={"type": "object"},
        effect=ToolEffect.READ,
        permission_scope="public",
        cancellable=True,
    )
    plan = StagePlan(
        "public:fixture",
        tuple(ids),
        ("left", "right", "empty"),
        tuple(
            StageItem(
                i,
                "left" if n % 2 == 0 else "right",
                (
                    ToolCall(
                        call_id=i, name=spec.name, arguments={"id": i}, permission_scope="public"
                    ),
                ),
            )
            for n, i in enumerate(ids)
        ),
    )
    envelope = StageEnvelope(
        run=RunEnvelope(
            contract_version=CONTRACT_VERSION,
            run_id="offline-stage",
            track=TrackKind.PERSONAL_AGENT,
            scope_ref="public",
            workflow_version="offline-v1",
            backend=RunnerBackend.SAGE_ISOLATED,
            source_commit="0c3be103",
            input_hash="public-v1",
            deadline_epoch_s=time.time() + 60,
            max_steps=max(len(ids), 1),
            max_sends=1,
        ),
        stage_id="public_stage",
        attempt=1,
        fence=1,
        input_ref=plan.input_ref,
        capability_names=(spec.name,),
    )
    runner = SageStageRunner(plan, {spec.name: spec}, **options)
    return envelope, plan, spec, runner


class Read:
    def call(self, call):
        return ToolResult(
            call_id=call.call_id,
            name=call.name,
            status=ItemStatus.OK,
            preview="synthetic public evidence",
            source_ref="public:" + call.call_id,
        )


def run(runner, envelope, capability=None, cancellation=None, emit=None):
    return runner.run(
        envelope,
        {"public_read": capability or Read()},
        emit or (lambda event: None),
        cancellation or _NeverCancelled(),
    )


def assert_reaped(metrics):
    assert metrics.reaped
    assert metrics.child_exitcode is not None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x100000, False, metrics.child_pid)
        if handle:
            try:
                assert kernel.WaitForSingleObject(handle, 0) == 0
            finally:
                kernel.CloseHandle(handle)
        else:
            assert ctypes.get_last_error() == 87  # process no longer exists
        return
    with pytest.raises(ProcessLookupError):
        os.kill(metrics.child_pid, 0)


def test_real_version_linear_tagged_dual_exit_and_empty_shard():
    assert importlib.metadata.version("isage") == "0.3.2.4"
    envelope, _, _, runner = fixture(tuple(f"item-{i}" for i in range(20)))
    events = []
    result = run(runner, envelope, emit=events.append)
    assert result.execution_status is ExecutionStatus.COMPLETED
    assert {item.item_id for item in result.items} == set(runner.plan.expected_ids)
    assert all(i.status is ItemStatus.OK for i in result.items)
    validate_sequence(events)
    assert events[-1].event_type == "stage.completed"
    assert_reaped(runner.last_metrics)
    assert runner.last_metrics.jobs_remaining == 0
    assert runner.last_metrics.resources_closed >= 4
    assert runner.last_metrics.max_operator_concurrency == 1
    empty_envelope, _, _, empty_runner = fixture(())
    assert run(empty_runner, empty_envelope).execution_status is ExecutionStatus.COMPLETED


@pytest.mark.parametrize(
    "topology",
    [
        ("source", "map", "sink", "sink"),
        ("source", "map", "map", "sink"),
        ("source", "map", "source", "sink"),
    ],
)
def test_reject_unsafe_topology_before_start(topology):
    envelope, plan, spec, _ = fixture()
    runner = SageStageRunner(replace(plan, topology=topology), {spec.name: spec})
    with pytest.raises(ValueError, match="only source"):
        run(runner, envelope)
    assert runner.last_metrics.child_pid is None


def test_manifest_missing_duplicate_rejected_and_aggregate_not_completed():
    envelope, plan, spec, _ = fixture()
    for invalid in (
        replace(plan, items=plan.items[:1]),
        replace(plan, items=plan.items + plan.items[:1]),
        replace(plan, expected_ids=("a", "a")),
    ):
        with pytest.raises(ValueError, match="manifest"):
            run(SageStageRunner(invalid, {spec.name: spec}), envelope)
    a = ItemOutcome(item_id="a", status=ItemStatus.OK)
    for items in ([a], [a, a], [a, ItemOutcome(item_id="extra", status=ItemStatus.OK)]):
        result = _aggregate(envelope, plan, items)
        assert result.execution_status is ExecutionStatus.FAILED
        assert result.diagnostic["error_code"] == "manifest_mismatch"


def test_malformed_item_isolated_and_safe_diagnostic():
    class Malformed(Read):
        def call(self, call):
            if call.call_id == "a":
                raise ValueError("PRIVATE_TEXT_CANARY bearer secret-body")
            return super().call(call)

    envelope, _, _, runner = fixture()
    events = []
    outcome = run(runner, envelope, Malformed(), emit=events.append)
    assert [i.status for i in outcome.items] == [ItemStatus.FAILED, ItemStatus.OK]
    assert outcome.execution_status is ExecutionStatus.FAILED
    assert "PRIVATE_TEXT_CANARY" not in json.dumps(outcome.to_dict()) + str(events)


@pytest.mark.parametrize("code", ["authorization_denied", "budget_exceeded", "sent_unknown"])
def test_fatal_boundary_stops_batch_without_forging_completion(code):
    seen = []

    class Fatal:
        def call(self, call):
            seen.append(call.call_id)
            raise StageAbort(code)

    envelope, _, _, runner = fixture()
    outcome = run(runner, envelope, Fatal())
    assert outcome.execution_status is ExecutionStatus.FAILED
    assert outcome.diagnostic["error_code"] == code
    assert seen == ["a"]
    assert outcome.settlement_status is (
        SettlementStatus.PENDING if code == "sent_unknown" else SettlementStatus.NOT_REQUIRED
    )
    assert_reaped(runner.last_metrics)


def test_framework_error_is_failed_and_all_resources_closed(monkeypatch):
    from sage.runtime.environments import LocalEnvironment
    from sage.runtime.job_manager import JobManager

    envelope, plan, _, _ = fixture()
    before_jobs, before_deleted = set(JobManager().jobs), set(JobManager().deleted_jobs)
    original = LocalEnvironment.submit

    def crash(self, **kwargs):
        original(self, **kwargs)
        raise RuntimeError("private framework body")

    monkeypatch.setattr(LocalEnvironment, "submit", crash)
    outcome, stats = _execute_sage(envelope, plan, lambda: None, Read().call, lambda item: None)
    assert outcome.execution_status is ExecutionStatus.FAILED
    assert outcome.diagnostic["error_code"] == "framework_error"
    assert stats["jobs_remaining"] == 0
    assert stats["resources_closed"] >= 4
    assert set(JobManager().jobs) == before_jobs
    assert set(JobManager().deleted_jobs) == before_deleted
    assert not JobManager().deleted_jobs


@pytest.mark.parametrize("revoke", [False, True])
def test_cancel_or_lease_revocation_reaps_child_and_drains_host_before_terminal(revoke):
    envelope, _, _, runner = fixture(grace_seconds=0.03)
    cancel = threading.Event()
    entered, release = threading.Event(), threading.Event()
    epoch = [1]
    runner.lease_epoch = lambda: epoch[0]
    sends = []

    class Token:
        def is_cancelled(self):
            return cancel.is_set()

    class BlockedRead:
        def call_fenced(self, call, check):
            entered.set()
            assert release.wait(5)
            check()  # real action/send boundary after simulated uninterruptible I/O
            sends.append(time.perf_counter())
            return Read().call(call)

    terminal_metrics = []

    def emit(event):
        if event.event_type == "stage.cancelled":
            terminal_metrics.append(runner.last_metrics)

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(run, runner, envelope, BlockedRead(), Token(), emit)
        assert entered.wait(10)
        if revoke:
            epoch[0] += 1
        else:
            cancel.set()
        time.sleep(0.15)
        assert not future.done()  # no terminal/slot release until host drain
        with pytest.raises(RunnerBusy):
            run(runner, envelope)
        assert not terminal_metrics
        release.set()
        outcome = future.result(timeout=5)
    assert outcome.execution_status is ExecutionStatus.CANCELLED
    assert outcome.diagnostic["error_code"] == ("lease_revoked" if revoke else "cancelled")
    assert sends == []
    assert len(terminal_metrics) == 1
    assert_reaped(terminal_metrics[0])


@pytest.mark.skipif(os.name == "nt", reason="SIGSTOP/SIGKILL escalation is POSIX-only")
def test_real_child_unresponsive_terminate_kill_reap(monkeypatch):
    import subprocess

    envelope, _, _, runner = fixture(grace_seconds=0.02)
    actual_popen = subprocess.Popen
    processes = []

    def capture(*args, **kwargs):
        command = list(args[0])
        command[3] = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); " + command[3]
        process = actual_popen(command, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", capture)
    entered, release, cancel = threading.Event(), threading.Event(), threading.Event()

    class Token:
        def is_cancelled(self):
            return cancel.is_set()

    class Block(Read):
        def call_fenced(self, call, check):
            entered.set()
            release.wait(5)
            check()
            return super().call(call)

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(run, runner, envelope, Block(), Token())
        try:
            assert entered.wait(10)
            os.kill(processes[0].pid, signal.SIGSTOP)  # real isage child stops scheduling
            cancel.set()
            time.sleep(0.2)
        finally:
            cancel.set()
            release.set()
        assert future.result(timeout=5).execution_status is ExecutionStatus.CANCELLED
    assert runner.last_metrics.terminated and runner.last_metrics.killed
    assert runner.last_metrics.child_exitcode == -signal.SIGKILL
    assert runner.last_metrics.cancel_to_reap_ms < 2000
    assert_reaped(runner.last_metrics)


def test_deadline_and_callback_failure_never_completed_and_admission_reusable():
    envelope, _, _, runner = fixture()
    expired = replace(envelope, run=replace(envelope.run, deadline_epoch_s=time.time() - 1))
    assert run(runner, expired).execution_status is ExecutionStatus.FAILED

    def broken(event):
        raise OSError("journal unavailable")

    assert run(runner, envelope, emit=broken).execution_status is ExecutionStatus.FAILED
    assert run(runner, envelope).execution_status is ExecutionStatus.COMPLETED


def test_actual_sage_parallelism_one_wrapper_never_reenters():
    from sage.foundation import MapFunction
    from sage.runtime.local_backend import get_local_runtime_backend

    envelope, plan, _, _ = fixture(("a",))
    serial = _SerialStage(plan, lambda: None, Read().call, lambda item: time.sleep(0.01))

    class Wrapper(MapFunction):
        def execute(self, data):
            return serial.execute(data)

    adapter = get_local_runtime_backend()
    handle = adapter.create(Wrapper, actor_config={"parallelism": 1})
    try:
        futures = [handle.get_method("execute").async_call(envelope) for _ in range(20)]
        assert all(f.result() for f in futures)
    finally:
        adapter.stop()
    assert serial.max_active == 1
    assert serial.active == 0


def test_owned_cleanup_preserves_a_preceding_environments_jobs():
    from sage.foundation import SinkFunction
    from sage.runtime.environments import LocalEnvironment
    from sage.runtime.local_backend import get_local_runtime_backend

    class Sink(SinkFunction):
        def execute(self, value):
            pass

    env = LocalEnvironment("preceding_test_environment")
    manager = env.jobmanager
    initial = set(manager.jobs)
    try:
        env.from_batch(["public"]).sink(Sink)
        env.submit(autostop=True)
        env.close()  # upstream deliberately retains the preceding test's job
        jobs, deleted = set(manager.jobs), set(manager.deleted_jobs)
        envelope, plan, _, _ = fixture()
        outcome, stats = _execute_sage(envelope, plan, lambda: None, Read().call, lambda item: None)
        assert outcome.execution_status is ExecutionStatus.COMPLETED
        assert stats["jobs_remaining"] == 0
        assert set(manager.jobs) == jobs and set(manager.deleted_jobs) == deleted
    finally:
        env.close()
        for identifier in set(manager.jobs) - initial:
            manager.delete_job(identifier, force=True)
            manager.deleted_jobs.pop(identifier, None)
        get_local_runtime_backend().stop()


def test_unwrapped_real_sage_branch_loss_and_close_retains_job():
    """Upstream baseline: prove why the wrapper refuses a two-sink graph."""
    from sage.foundation import SinkFunction
    from sage.runtime.environments import LocalEnvironment
    from sage.runtime.local_backend import get_local_runtime_backend

    left, right = [], []

    class Collect(SinkFunction):
        def __init__(self, output):
            super().__init__()
            self.output = output

        def execute(self, item):
            self.output.append(item)

    env = LocalEnvironment("unwrapped_branch_fixture")
    manager = env.jobmanager
    before_jobs = set(manager.jobs)
    try:
        source = env.from_batch(["public-a", "public-b"])
        source.sink(Collect, left)
        source.sink(Collect, right)
        env.submit(autostop=True)
        job_id = env.env_uuid
        assert left == ["public-a", "public-b"]
        assert right == []  # real 0.3.2.4 branch loss, no mock compiler
        env.close()
        assert job_id in manager.jobs  # env.close alone is insufficient
    finally:
        env.close()
        for job_id in set(manager.jobs) - before_jobs:
            manager.delete_job(job_id, force=True)
            manager.deleted_jobs.pop(job_id, None)
        get_local_runtime_backend().stop()


def test_real_stop_status_is_not_thread_exit_proof(monkeypatch):
    from sage.foundation import MapFunction, SinkFunction, SourceFunction
    from sage.runtime.environments import LocalEnvironment
    from sage.runtime.local_backend import get_local_runtime_backend

    entered, release = threading.Event(), threading.Event()

    class Source(SourceFunction):
        def execute(self):
            return "public"

    class Block(MapFunction):
        def execute(self, item):
            entered.set()
            release.wait(5)
            return item

    class Sink(SinkFunction):
        def execute(self, item):
            pass

    env = LocalEnvironment("unwrapped_stop_fixture")
    manager = env.jobmanager
    try:
        env.from_source(Source).map(Block).sink(Sink)
        env.submit(autostop=False)
        job_id = env.env_uuid
        handle = manager.jobs[job_id].handle
        assert entered.wait(5)
        original = type(handle).stop
        # Shorten only the stop timeout; execute the real stop and pause code.
        monkeypatch.setattr(type(handle), "stop", lambda self: original(self, timeout=0.01))
        env.stop()
        status = manager.get_job_status(job_id)
        assert status["status"] == "stopped"
        assert status["running"] is True
    finally:
        release.set()
        for thread in handle._threads:
            thread.join(timeout=5)
        env.close()
        manager.delete_job(job_id, force=True)
        manager.deleted_jobs.pop(job_id, None)
        get_local_runtime_backend().stop()


def test_admission_is_bounded_no_queue_and_error_releases_slot():
    envelope, _, _, runner = fixture(max_in_flight=2)
    entered = threading.Semaphore(0)
    release = threading.Event()

    class Slow(Read):
        def call(self, call):
            entered.release()
            assert release.wait(10)
            raise ValueError("bad item")

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(run, runner, envelope, Slow()) for _ in range(2)]
        assert entered.acquire(timeout=10) and entered.acquire(timeout=10)
        for _ in range(20):
            with pytest.raises(RunnerBusy):
                run(runner, envelope)
        release.set()
        assert all(f.result(timeout=10).execution_status is ExecutionStatus.FAILED for f in futures)
    assert run(runner, envelope).execution_status is ExecutionStatus.COMPLETED


def test_cleanup_20_isolated_runs_and_100_in_process_runs():
    from sage.runtime.job_manager import JobManager
    from sage.runtime.local_backend import get_local_runtime_backend

    get_local_runtime_backend().stop()
    envelope, plan, _, runner = fixture(("a",))
    before = threading.active_count()
    before_jobs, before_deleted = set(JobManager().jobs), set(JobManager().deleted_jobs)
    process_metrics = []
    for _ in range(20):
        assert run(runner, envelope).execution_status is ExecutionStatus.COMPLETED
        metrics = runner.last_metrics
        assert_reaped(metrics)
        assert metrics.jobs_remaining == 0
        assert metrics.threads_after == metrics.threads_before
        process_metrics.append(metrics.rss_mib)
    assert threading.active_count() == before
    peaks = []
    for _ in range(100):
        outcome, stats = _execute_sage(envelope, plan, lambda: None, Read().call, lambda item: None)
        assert outcome.execution_status is ExecutionStatus.COMPLETED
        assert stats["jobs_remaining"] == 0
        assert stats["threads_after"] == before
        assert set(JobManager().jobs) == before_jobs
        assert set(JobManager().deleted_jobs) == before_deleted
        gc.collect()
        peaks.append(_rss_mib())
    assert max(peaks[-20:]) - max(peaks[20:40]) < 32
    assert max(process_metrics) - min(process_metrics) < 64
    print(
        "LIFECYCLE",
        json.dumps(
            {
                "isolated_runs": 20,
                "inprocess_runs": 100,
                "rss_min_mib": min(process_metrics),
                "rss_max_mib": max(process_metrics),
                "inprocess_peak_growth_mib": peaks[-1] - peaks[20],
                "threads_baseline": before,
                "threads_final": threading.active_count(),
                "jobs_remaining": len(JobManager().jobs),
            }
        ),
    )


def test_ipc_bounded_json_and_reject_paid_capability():
    host, child = socket.socketpair()
    try:
        with pytest.raises(ValueError, match="frame limit"):
            _Channel(host).send({"data": "x" * 262144})
        with pytest.raises(TypeError):
            _Channel(host).send({"data": object()})
        with pytest.raises(ValueError, match="credential"):
            _Channel(host).send({"arguments": {"api_key": "canary"}})
    finally:
        host.close()
        child.close()
    envelope, plan, spec, _ = fixture()
    with pytest.raises(ValueError, match="effect"):
        run(SageStageRunner(plan, {spec.name: replace(spec, effect=ToolEffect.PAID)}), envelope)


def test_real_public_benchmark_pairs_and_honest_gate():
    probe = run_offline_chat_benchmark(samples=20)
    assert len(probe.measurements) == 40
    gate = evaluate_sage_chat_gate(probe.measurements)
    assert gate.sample_pairs == 20
    assert "semantic_parity" not in gate.violations
    assert "cancel_post_2s_sends" not in gate.violations
    assert probe.cancel_post_2s_sends == 0
    assert probe.cancellation_reaped
    assert probe.cancel_to_reap_ms < 2000
    assert len(probe.child_metrics) == 20
    assert all(count >= 1 for count in probe.cancel_sends_before.values())
    assert all(count == 0 for count in probe.cancel_sends_after.values())
    assert all(m.rss_mib > 0 for m in probe.measurements)
    print(
        "BENCHMARK",
        json.dumps(
            {
                "probe": {
                    **asdict(probe),
                    "measurements": [m.to_dict() for m in probe.measurements],
                },
                "gate": gate.to_dict(),
            }
        ),
    )
