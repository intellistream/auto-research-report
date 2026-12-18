"""Sequential Python adapter and portable benchmark instrumentation.

Checkpoints contain identifiers and receipts, never model history. Resume requires
the host's authoritative BudgetState as the frozen v1 checkpoint has no counters.
Only completed stages explicitly classified read-only may be skipped. Callbacks
must bound their own I/O and persist receipts/artifacts before returning success.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from .contracts import (
    CONTRACT_VERSION,
    BudgetState,
    Cancellation,
    Capability,
    ChatBenchmarkMeasurement,
    Checkpoint,
    Contract,
    ExecutionStatus,
    ItemOutcome,
    ItemStatus,
    JSONValue,
    RunEvent,
    RunnerBackend,
    StageEnvelope,
    StageOutcome,
    StageRunner,
    ToolCall,
    ToolResult,
    ToolSpec,
    _integer,
    _machine_id,
    _require,
    validate_resume,
    validate_run_continuation,
    validate_sequence,
)
from .loop import (
    LoopPolicy,
    LoopResult,
    ModelReply,
    ModelRequest,
    ModelRoute,
    Verification,
    run_tool_loop,
)


@dataclass(frozen=True, kw_only=True)
class LinearStageResult(Contract):
    outcomes: tuple[StageOutcome, ...]
    budget: BudgetState
    checkpoint: Checkpoint
    events: tuple[RunEvent, ...]
    loops: tuple[LoopResult, ...]


class PythonStageRunner:
    """One synchronous owner at a time; cancellation also represents revoked leases."""

    def __init__(
        self,
        *,
        budget: BudgetState,
        tool_specs: Mapping[str, ToolSpec],
        call_model: Callable[[ModelRequest], ModelReply],
        run_verifier: Callable[[ModelReply], Verification] | None = None,
        route: ModelRoute = ModelRoute(),
        fallback_route: ModelRoute | None = None,
        policy: LoopPolicy = LoopPolicy(),
        get_copy_hash: Callable[[str], str] | None = None,
        clock: Callable[[], float] = time.time,
        read_only_stages: Sequence[str] = (),
        max_stages: int = 16,
    ):
        _integer(max_stages, "max_stages", 1)
        for stage_id in read_only_stages:
            _machine_id(stage_id, "read-only stage")
        self.budget = budget
        self._specs = dict(tool_specs)
        self._model, self._verifier = call_model, run_verifier
        self._route, self._fallback = route, fallback_route
        self._policy, self._copy_hash, self._clock = policy, get_copy_hash, clock
        self._read_only, self._max_stages = frozenset(read_only_stages), max_stages
        self._active = False
        self._bound_run = None
        self._last_durable_seq = 0
        self._highest_fence = 0

    @property
    def last_durable_seq(self) -> int:
        return self._last_durable_seq

    @property
    def highest_fence(self) -> int:
        return self._highest_fence

    def run(
        self,
        envelope: StageEnvelope,
        capabilities: Mapping[str, Capability],
        emit: Callable[[RunEvent], None],
        cancellation: Cancellation,
    ) -> StageOutcome:
        return self.run_linear((envelope,), capabilities, emit, cancellation).outcomes[-1]

    def run_linear(
        self,
        stages: Sequence[StageEnvelope],
        capabilities: Mapping[str, Capability],
        emit: Callable[[RunEvent], None],
        cancellation: Cancellation,
        *,
        checkpoint: Checkpoint | None = None,
    ) -> LinearStageResult:
        _require(not self._active, "runner already active")
        _require(0 < len(stages) <= self._max_stages, "linear stage count out of bounds")
        run = stages[0].run
        if self._bound_run is not None:
            validate_run_continuation(self._bound_run, run)
        _require(run.backend is RunnerBackend.PYTHON_DIRECT, "Python runner requires python_direct")
        ids = tuple(stage.stage_id for stage in stages)
        _require(len(set(ids)) == len(ids), "duplicate stage id")
        completed: tuple[str, ...] = ()
        revision, seq = 0, self._last_durable_seq
        previous_fence = self._highest_fence
        if checkpoint is not None:
            validate_resume(checkpoint, run)
            _require(
                checkpoint.last_durable_seq >= self._last_durable_seq,
                "checkpoint durable sequence regressed",
            )
            _require(
                checkpoint.owner_epoch >= self._highest_fence, "checkpoint owner epoch regressed"
            )
            seq = max(seq, checkpoint.last_durable_seq)
            previous_fence = max(previous_fence, checkpoint.owner_epoch)
        for stage in stages:
            validate_run_continuation(run, stage.run)
            _machine_id(stage.stage_id, "stage_id")
            _require(stage.fence >= previous_fence, "stage fence regressed")
            previous_fence = stage.fence
            _require(set(stage.capability_names) <= self._specs.keys(), "unknown capability spec")
            _require(set(stage.capability_names) <= capabilities.keys(), "missing capability")
        if checkpoint is not None:
            _require(stages[0].fence >= checkpoint.owner_epoch, "resume owner epoch regressed")
            _require(
                checkpoint.completed_steps == ids[: len(checkpoint.completed_steps)],
                "checkpoint stages are not a workflow prefix",
            )
            _require(
                set(checkpoint.completed_steps) <= self._read_only,
                "completed non-readonly stage requires explicit recovery",
            )
            _require(
                self.budget.calls == checkpoint.billing_calls
                and self.budget.attempts == len(checkpoint.billing_calls),
                "resume requires authoritative budget receipts",
            )
            _require(
                self.budget.steps >= len(checkpoint.completed_steps),
                "resume requires authoritative step counters",
            )
            completed = checkpoint.completed_steps
            revision = checkpoint.artifact_revision
        # Validate all checkpoint metadata before the first callback or external action.
        saved = Checkpoint(
            contract_version=CONTRACT_VERSION,
            run_id=run.run_id,
            workflow_version=run.workflow_version,
            backend=run.backend,
            input_hash=run.input_hash,
            completed_steps=completed,
            artifact_revision=revision,
            billing_call_ids=tuple(call.call_id for call in self.budget.calls),
            billing_calls=self.budget.calls,
            last_durable_seq=seq,
            owner_epoch=stages[0].fence,
        )
        outcomes, events, loops = [], [], []
        self._active = True
        self._bound_run = run
        self._last_durable_seq = seq
        if checkpoint is not None:
            self._highest_fence = max(self._highest_fence, checkpoint.owner_epoch)

        def durable_emit(event: RunEvent) -> None:
            _require(event.seq > self._last_durable_seq, "event durable sequence regressed")
            _require(event.fence >= self._highest_fence, "event fence regressed")
            # The host's successful return is the durable ACK. Retain each ACK
            # immediately, even if a later event or callback fails or is cancelled.
            emit(event)
            self._last_durable_seq = event.seq
            self._highest_fence = max(self._highest_fence, event.fence)

        try:
            for stage in stages:
                self._highest_fence = max(self._highest_fence, stage.fence)
                if stage.stage_id in completed:
                    saved = replace(saved, owner_epoch=self._highest_fence)
                    outcomes.append(
                        StageOutcome(
                            run_id=run.run_id,
                            stage_id=stage.stage_id,
                            execution_status=ExecutionStatus.COMPLETED,
                            settlement_status=self.budget.settlement_status,
                            items=(),
                            checkpoint=saved,
                            diagnostic={"reason_code": "checkpoint_readonly_skipped"},
                        )
                    )
                    continue
                specs = {name: self._specs[name] for name in stage.capability_names}

                def execute(spec: ToolSpec, call: ToolCall) -> ToolResult:
                    return capabilities[spec.name].call(call)

                result = run_tool_loop(
                    run,
                    self.budget,
                    specs,
                    call_model=self._model,
                    execute_tool=execute,
                    run_verifier=self._verifier,
                    is_cancelled=cancellation.is_cancelled,
                    emit_event=durable_emit,
                    clock=self._clock,
                    route=self._route,
                    fallback_route=self._fallback,
                    policy=self._policy,
                    get_copy_hash=self._copy_hash,
                    stage_id=stage.stage_id,
                    input_ref=stage.input_ref,
                    start_seq=seq,
                    attempt=stage.attempt,
                    fence=stage.fence,
                )
                self.budget = result.budget
                loops.append(result)
                events.extend(result.events)
                validate_sequence(events)
                seq = self._last_durable_seq
                if result.execution_status is ExecutionStatus.COMPLETED:
                    completed += (stage.stage_id,)
                    revision += 1
                saved = Checkpoint(
                    contract_version=CONTRACT_VERSION,
                    run_id=run.run_id,
                    workflow_version=run.workflow_version,
                    backend=run.backend,
                    input_hash=run.input_hash,
                    completed_steps=completed,
                    artifact_revision=revision,
                    billing_call_ids=tuple(call.call_id for call in self.budget.calls),
                    billing_calls=self.budget.calls,
                    last_durable_seq=seq,
                    owner_epoch=stage.fence,
                )
                item = ItemOutcome(
                    item_id=stage.stage_id,
                    status=ItemStatus.OK
                    if result.execution_status is ExecutionStatus.COMPLETED
                    else ItemStatus.FAILED,
                    artifact_ref=result.output_ref,
                    diagnostic={"error_code": result.error_code} if result.error_code else {},
                )
                outcomes.append(
                    StageOutcome(
                        run_id=run.run_id,
                        stage_id=stage.stage_id,
                        execution_status=result.execution_status,
                        settlement_status=result.settlement_status,
                        items=(item,),
                        checkpoint=saved,
                        diagnostic={"error_code": result.error_code} if result.error_code else {},
                    )
                )
                if result.execution_status is not ExecutionStatus.COMPLETED:
                    break
            return LinearStageResult(
                outcomes=tuple(outcomes),
                budget=self.budget,
                checkpoint=saved,
                events=tuple(events),
                loops=tuple(loops),
            )
        finally:
            self._active = False


def measure_stage(
    runner: StageRunner,
    envelope: StageEnvelope,
    capabilities: Mapping[str, Capability],
    cancellation: Cancellation,
    *,
    case_id: str,
    sample_id: str,
    ttft_ms: float,
    read_peak_rss_mib: Callable[[], float],
    semantic_projection: Callable[[StageOutcome], JSONValue],
    cancelled_at_epoch_s: Callable[[], float | None] = lambda: None,
    emit: Callable[[RunEvent], None] = lambda event: None,
    timer: Callable[[], float] = time.perf_counter,
) -> tuple[ChatBenchmarkMeasurement, StageOutcome]:
    """Measure the same StageRunner boundary for either backend, without model I/O.

    Dispatch ends at the first durable model intent, before model network time.
    Caller supplies actual transport TTFT, a peak-RSS sampler and a domain semantic
    projection (not run IDs/receipts). Cancellation and event times use epoch time.
    Sends count admitted transport sends; adapters must send immediately at that
    admission fence. The helper does not claim to observe socket bytes or enforce
    process memory limits. For streaming, the adapter measures TTFT separately.
    """
    baseline_rss = read_peak_rss_mib()
    started = timer()
    dispatch_ms = None
    send_times = []

    def observe(event: RunEvent) -> None:
        nonlocal dispatch_ms
        emit(event)
        if event.event_type == "model_send_intent" and dispatch_ms is None:
            dispatch_ms = (timer() - started) * 1000
        if event.event_type == "model_send_authorized":
            send_times.append(datetime.fromisoformat(event.at).timestamp())

    outcome = runner.run(envelope, capabilities, observe, cancellation)
    total_ms = max((timer() - started) * 1000, 0.000001)
    peak_rss = read_peak_rss_mib()
    cancelled_at = cancelled_at_epoch_s()
    parity = json.dumps(
        semantic_projection(outcome),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    measurement = ChatBenchmarkMeasurement(
        case_id=case_id,
        sample_id=sample_id,
        backend=envelope.run.backend,
        ttft_ms=ttft_ms,
        dispatch_overhead_ms=dispatch_ms if dispatch_ms is not None else total_ms,
        total_ms=total_ms,
        rss_mib=peak_rss,
        delta_rss_mib=max(0.0, peak_rss - baseline_rss),
        cancel_post_2s_sends=sum(at >= cancelled_at + 2 for at in send_times)
        if cancelled_at is not None
        else 0,
        parity_hash=hashlib.sha256(parity.encode()).hexdigest(),
    )
    return measurement, outcome
