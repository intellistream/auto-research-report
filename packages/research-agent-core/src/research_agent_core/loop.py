"""Synchronous, bounded tool loop with explicit send admission and injected I/O.

Adapters call request.begin_send() immediately before network I/O and must enforce
its fence on every send. A successful emit_event return means durable ACK. Before
that admission, a trusted transport rejection can be not_sent; after it, only a
receipt can resolve the debt. Exceptions never prove not_sent. Callbacks must have
their own bounded I/O timeouts; a synchronous loop cannot preempt blocked Python.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from .contracts import (
    CONTRACT_VERSION,
    BillingCall,
    BillingState,
    BudgetState,
    Contract,
    ExecutionStatus,
    FailoverReason,
    ItemStatus,
    RunEnvelope,
    RunEvent,
    SettlementStatus,
    ToolCall,
    ToolEffect,
    ToolResult,
    ToolSpec,
    _integer,
    _machine_id,
    _require,
    advance_budget,
    record_call_outcome,
    validate_sequence,
)


@dataclass(frozen=True, kw_only=True)
class ModelRoute(Contract):
    reserved_units: int = 1
    provider: str | None = None
    failover_reason: FailoverReason | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        # Reuse the frozen accounting contract, including provider/reason validation.
        BillingCall(call_id="route", state=BillingState.SENT_UNKNOWN, **self.to_dict())


@dataclass(frozen=True, kw_only=True)
class LoopPolicy(Contract):
    max_tools_per_turn: int = 4
    approved_effects: tuple[ToolEffect, ...] = ()
    copy_targets: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        _integer(self.max_tools_per_turn, "max_tools_per_turn", 1)
        for target in self.copy_targets:
            _machine_id(target, "copy target")


@dataclass(frozen=True, kw_only=True)
class Verification(Contract):
    passed: bool
    issues: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class ModelReply(Contract):
    billing: BillingCall
    tool_calls: tuple[ToolCall, ...] = ()
    output_ref: str | None = None
    output_hash: str | None = None
    needs_follow_up: bool = False

    def __post_init__(self) -> None:
        super().__post_init__()
        for name in ("output_ref", "output_hash"):
            if getattr(self, name) is not None:
                _machine_id(getattr(self, name), name)


@dataclass(frozen=True, kw_only=True)
class LoopTurn(Contract):
    reply: ModelReply
    tool_results: tuple[ToolResult, ...] = ()
    verification: Verification | None = None


@dataclass(frozen=True, kw_only=True)
class ModelRequest:
    """Private in-memory context; never put history or arguments into event diagnostics."""

    run: RunEnvelope
    stage_id: str
    input_ref: str | None
    call_id: str
    route: ModelRoute
    step: int
    history: tuple[LoopTurn, ...]
    begin_send: Callable[[], None]


@dataclass(frozen=True, kw_only=True)
class LoopResult(Contract):
    execution_status: ExecutionStatus
    budget: BudgetState
    turns: tuple[LoopTurn, ...]
    events: tuple[RunEvent, ...]
    error_code: str | None = None
    output_ref: str | None = None
    output_hash: str | None = None

    @property
    def settlement_status(self) -> SettlementStatus:
        return self.budget.settlement_status


class _Stop(Exception):
    def __init__(self, code: str, status: ExecutionStatus = ExecutionStatus.FAILED):
        self.code, self.status = code, status


@dataclass
class _Admission:
    started: bool = False
    active: bool = True


def run_tool_loop(
    envelope: RunEnvelope,
    budget: BudgetState,
    tool_specs: Mapping[str, ToolSpec],
    *,
    call_model: Callable[[ModelRequest], ModelReply],
    execute_tool: Callable[[ToolSpec, ToolCall], ToolResult],
    is_cancelled: Callable[[], bool],
    emit_event: Callable[[RunEvent], None],
    run_verifier: Callable[[ModelReply], Verification] | None = None,
    clock: Callable[[], float] = time.time,
    route: ModelRoute = ModelRoute(),
    fallback_route: ModelRoute | None = None,
    policy: LoopPolicy = LoopPolicy(),
    get_copy_hash: Callable[[str], str] | None = None,
    stage_id: str = "turn",
    input_ref: str | None = None,
    start_seq: int = 0,
    attempt: int = 1,
    fence: int = 1,
) -> LoopResult:
    """Run one bounded turn/stage; return debt even when I/O or a journal fails.

    Policy/grants are supplied by the trusted host, never model arguments. Copy
    hash checking is a preflight: execute_tool must also enforce CAS atomically.
    The fallback is host-configured and only reachable after pre-send trusted
    not_sent. Its reason cannot be inferred from exception names or lease expiry.
    """
    _machine_id(stage_id, "stage_id")
    for name in ("run_id", "workflow_version", "input_hash"):
        _machine_id(getattr(envelope, name), name)
    _integer(start_seq, "start_seq")
    _integer(attempt, "attempt", 1)
    _integer(fence, "fence", 1)
    specs = dict(tool_specs)
    _require(all(key == spec.name for key, spec in specs.items()), "tool allowlist key mismatch")
    budget = replace(
        budget,
        max_steps=min(budget.max_steps, envelope.max_steps),
        max_sends=min(budget.max_sends, envelope.max_sends),
        deadline_epoch_s=min(budget.deadline_epoch_s, envelope.deadline_epoch_s),
    )
    turns: list[LoopTurn] = []
    events: list[RunEvent] = []
    seen_states: set[str] = set()
    seen_tool_ids: set[str] = set()
    journal_failed = False
    boundary_stop = None
    if route.provider is None and budget.provider is not None:
        route = replace(route, provider=budget.provider, failover_reason=budget.failover_reason)
    selected_route = route

    def check_boundary() -> None:
        nonlocal boundary_stop
        if boundary_stop is not None:
            raise boundary_stop
        try:
            if is_cancelled():
                raise _Stop("cancelled", ExecutionStatus.CANCELLED)
            if clock() >= budget.deadline_epoch_s:
                raise _Stop("deadline_exceeded")
        except _Stop as stop:
            boundary_stop = stop
            raise
        except Exception:
            boundary_stop = _Stop("fence_check_failed")
            raise boundary_stop from None

    def emit(kind: str, *, code: str | None = None, payload_ref: str | None = None) -> None:
        nonlocal journal_failed
        if journal_failed:
            raise _Stop("event_emit_failed")
        event = RunEvent(
            schema_version=CONTRACT_VERSION,
            run_id=envelope.run_id,
            turn_or_stage_id=stage_id,
            seq=start_seq + len(events) + 1,
            attempt=attempt,
            fence=fence,
            event_type=kind,
            at=datetime.fromtimestamp(clock(), timezone.utc).isoformat(),
            payload_ref=payload_ref,
            diagnostic={"reason_code": code} if code else {},
            provider=selected_route.provider,
            failover_reason=selected_route.failover_reason,
        )
        validate_sequence((*events, event))
        try:
            emit_event(event)
        except Exception:
            journal_failed = True
            raise _Stop("event_emit_failed") from None
        events.append(event)

    def record(call: BillingCall, *, at: float | None = None) -> None:
        nonlocal budget
        budget = record_call_outcome(
            budget, **call.to_dict(), now_epoch_s=clock() if at is None else at
        )

    def finish(status: ExecutionStatus, code: str | None = None) -> LoopResult:
        if not journal_failed:
            try:
                emit("terminal", code=code)
            except Exception:
                status, code = ExecutionStatus.FAILED, "event_emit_failed"
        last = turns[-1].reply if turns else None
        return LoopResult(
            execution_status=status,
            budget=budget,
            turns=tuple(turns),
            events=tuple(events),
            error_code=code,
            output_ref=last.output_ref if last else None,
            output_hash=last.output_hash if last else None,
        )

    def denial(call: ToolCall, code: str) -> ToolResult:
        return ToolResult(
            call_id=call.call_id,
            name=call.name,
            status=ItemStatus.FAILED,
            preview="",
            error_code=code,
        )

    try:
        if budget.settlement_status is SettlementStatus.PENDING:
            raise _Stop("unsettled_call")
        emit("stage_started")
        while True:
            check_boundary()
            if budget.steps >= budget.max_steps:
                raise _Stop("max_steps")
            if budget.attempts >= budget.max_sends:
                raise _Stop("max_sends")
            if budget.known_cost_units + selected_route.reserved_units > budget.max_cost_units:
                raise _Stop("wallet_exceeded")
            budget = advance_budget(budget, steps=1, now_epoch_s=clock())
            identity = f"{envelope.run_id}:{stage_id}:{budget.attempts + 1}"
            call_id = "model-" + hashlib.sha256(identity.encode()).hexdigest()[:32]
            intent = BillingCall(
                call_id=call_id, state=BillingState.SENT_UNKNOWN, **selected_route.to_dict()
            )
            # Intent is a durable recovery marker, not evidence that I/O has started.
            emit("model_send_intent", code="sent_unknown")
            check_boundary()
            admission = _Admission()
            attempt_at = clock()

            def begin_send(admission=admission, intent=intent) -> None:
                check_boundary()
                if not admission.active or admission.started:
                    raise _Stop("duplicate_send_admission")
                record(intent)
                admission.started = True
                emit("model_send_authorized", code="sent_unknown")
                check_boundary()

            request = ModelRequest(
                run=envelope,
                stage_id=stage_id,
                input_ref=input_ref,
                call_id=call_id,
                route=selected_route,
                step=budget.steps,
                history=tuple(turns),
                begin_send=begin_send,
            )
            try:
                reply = call_model(request)
                _require(isinstance(reply, ModelReply), "expected ModelReply")
                reply = ModelReply.from_dict(reply.to_dict())
            except _Stop:
                raise
            except Exception:
                if not admission.started:
                    record(intent, at=attempt_at)
                raise _Stop("model_call_failed") from None
            finally:
                admission.active = False
            bill = reply.billing
            if (
                bill.call_id != call_id
                or bill.reserved_units != intent.reserved_units
                or bill.provider != intent.provider
                or bill.failover_reason != intent.failover_reason
            ):
                if not admission.started:
                    record(intent, at=attempt_at)
                raise _Stop("billing_identity_mismatch")
            if bill.state is BillingState.NOT_SENT:
                if admission.started:
                    raise _Stop("not_sent_after_admission")
                record(bill, at=attempt_at)
                emit("model_not_sent", code="trusted_not_sent")
                check_boundary()
                if fallback_route is not None and selected_route == route:
                    _require(
                        fallback_route.provider == "opencode_fallback", "fallback must be explicit"
                    )
                    selected_route = fallback_route
                    emit("provider_failover", code="trusted_not_sent")
                    continue
                raise _Stop("trusted_not_sent")
            if not admission.started:
                record(intent, at=attempt_at)
                # Preserve authentic receipts even if a transport violated admission.
                if bill.state is BillingState.SETTLED:
                    record(bill)
                raise _Stop("model_send_unfenced")
            if bill.state is BillingState.SENT_UNKNOWN:
                check_boundary()
                raise _Stop("sent_unknown")
            try:
                record(bill)
            except ValueError:
                raise _Stop("invalid_receipt") from None
            emit("model_settled", payload_ref=reply.output_ref)
            check_boundary()
            if len(reply.tool_calls) > policy.max_tools_per_turn:
                raise _Stop("max_tools_per_turn")
            state = {
                "output": reply.output_hash or reply.output_ref,
                "tools": [
                    {
                        "name": call.name,
                        "arguments": call.to_dict()["arguments"],
                        "scope": call.permission_scope,
                    }
                    for call in reply.tool_calls
                ],
            }
            state_hash = hashlib.sha256(
                json.dumps(state, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()
            if state_hash in seen_states:
                raise _Stop("no_progress")
            seen_states.add(state_hash)
            results = []
            for call in reply.tool_calls:
                check_boundary()
                if budget.tools >= budget.max_tools:
                    raise _Stop("max_tools")
                budget = advance_budget(budget, tools=1, now_epoch_s=clock())
                spec = specs.get(call.name)
                code = None
                if call.call_id in seen_tool_ids:
                    code = "duplicate_tool_call"
                elif spec is None:
                    code = "tool_not_allowlisted"
                elif (
                    call.permission_scope != spec.permission_scope
                    or spec.permission_scope != envelope.scope_ref
                ):
                    code = "permission_denied"
                elif (
                    spec.effect in (ToolEffect.PAID, ToolEffect.SIDE_EFFECT)
                    and spec.effect not in policy.approved_effects
                ):
                    code = "approval_required"
                elif spec.effect is ToolEffect.PATCH_COPY:
                    target, expected_hash = (
                        call.arguments.get("target_ref"),
                        call.arguments.get("expected_hash"),
                    )
                    if (
                        target not in policy.copy_targets
                        or not isinstance(expected_hash, str)
                        or not expected_hash
                        or get_copy_hash is None
                    ):
                        code = "copy_scope_denied"
                    else:
                        try:
                            if get_copy_hash(target) != expected_hash:
                                code = "cas_mismatch"
                        except Exception:
                            code = "cas_check_failed"
                seen_tool_ids.add(call.call_id)
                if code:
                    result = denial(call, code)
                else:
                    check_boundary()
                    emit("tool_started")
                    check_boundary()
                    try:
                        result = execute_tool(spec, call)
                        result = ToolResult.from_dict(result.to_dict())
                        if result.call_id != call.call_id or result.name != call.name:
                            result = denial(call, "tool_result_mismatch")
                    except Exception:
                        result = denial(call, "tool_execution_failed")
                    check_boundary()
                results.append(result)
                emit(
                    "tool_result",
                    code="tool_ok" if result.status is ItemStatus.OK else "tool_failed",
                )
                check_boundary()
            verification = None
            if not reply.tool_calls and not reply.needs_follow_up and run_verifier is not None:
                check_boundary()
                try:
                    verification = run_verifier(reply)
                    verification = Verification.from_dict(verification.to_dict())
                except Exception:
                    raise _Stop("verifier_failed") from None
                check_boundary()
                emit(
                    "verification",
                    code="verified" if verification.passed else "verification_rejected",
                )
            turns.append(
                LoopTurn(reply=reply, tool_results=tuple(results), verification=verification)
            )
            check_boundary()
            if (
                reply.tool_calls
                or reply.needs_follow_up
                or (verification is not None and not verification.passed)
            ):
                continue
            return finish(ExecutionStatus.COMPLETED)
    except _Stop as stop:
        return finish(stop.status, stop.code)
    except Exception:
        # Domain exceptions and their possibly private messages never become diagnostics.
        return finish(ExecutionStatus.FAILED, "loop_callback_failed")
