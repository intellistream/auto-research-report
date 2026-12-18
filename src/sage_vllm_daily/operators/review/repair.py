"""Opt-in, item-isolated editorial repair; file/CAS/native validators are injected.

The shared core owns the ONLY model/tool loop. A native verification tool receipt
for the current copy and bundle, not a model's assertion, qualifies the candidate.
Two tool-producing model turns can exhaust that loop after successful verification;
the item may then be verified while the loop's real limit result remains in audit.
Nothing here writes original drafts, publishes, fetches new sources or selects
excluded articles. There is no item-count quota.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Protocol

from research_agent_core.contracts import (
    BillingCall,
    BillingState,
    BudgetState,
    Contract,
    ItemOutcome,
    ItemStatus,
    RunEnvelope,
    RunEvent,
    SettlementStatus,
    ToolCall,
    ToolEffect,
    ToolResult,
    ToolSpec,
)
from research_agent_core.loop import (
    LoopPolicy,
    ModelReply,
    ModelRequest,
    ModelRoute,
    run_tool_loop,
)
from sage.foundation import MapFunction

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}\Z")
_HASH = re.compile(r"[a-f0-9]{64}\Z")
_PROTECTED = {
    "id",
    "entry_id",
    "run_id",
    "scope_ref",
    "day",
    "date",
    "sources",
    "source_ids",
    "eligible",
    "selected",
}
USD_UNITS = 1_000_000
TOOL_NAMES = (
    "read_entry_draft",
    "read_source_evidence",
    "patch_entry_json",
    "run_verify_exports_and_inspect",
)


class RepairMode(StrEnum):
    OFF = "off"
    SHADOW = "shadow"
    CANDIDATE = "candidate"


class RepairAction(StrEnum):
    PASS_THROUGH = "pass_through"
    REPAIR_NEEDED = "repair_needed"


def _require(condition, code):
    if not condition:
        raise ValueError(code)


def _pointer(value):
    _require(
        isinstance(value, str) and value.startswith("/") and value != "/" and len(value) <= 256,
        "invalid_pointer",
    )
    _require(not re.search(r"~(?![01])|[\x00-\x1f]", value), "invalid_pointer")
    parts = value[1:].replace("~1", "/").replace("~0", "~").split("/")
    _require(all(part and part not in {".", ".."} for part in parts), "invalid_pointer")
    return parts


@dataclass(frozen=True, kw_only=True)
class RepairSource(Contract):
    source_id: str
    content_hash: str

    def __post_init__(self):
        super().__post_init__()
        _require(
            bool(_ID.fullmatch(self.source_id)) and bool(_HASH.fullmatch(self.content_hash)),
            "invalid_source",
        )


@dataclass(frozen=True, kw_only=True)
class RepairEntry(Contract):
    entry_id: str
    original_ref: str | None
    original_hash: str | None
    working_ref: str | None = None
    selected: bool = True
    expected_in_report: bool = True
    native_verified: bool = False
    score: float | None = None
    missing: bool = False
    validation_error: bool = False
    borderline: bool = False
    native_issues: tuple[str, ...] = ()
    failed_fields: tuple[str, ...] = ()
    sources: tuple[RepairSource, ...] = ()

    def __post_init__(self):
        super().__post_init__()
        for value in (self.entry_id, self.original_ref, self.working_ref, *self.native_issues):
            _require(value is None or bool(_ID.fullmatch(value)), "invalid_metadata")
        _require(
            self.original_hash is None or bool(_HASH.fullmatch(self.original_hash)), "invalid_hash"
        )
        _require(self.score is None or 0 <= self.score <= 1, "invalid_score")
        _require(len({s.source_id for s in self.sources}) == len(self.sources), "duplicate_source")
        for pointer in self.failed_fields:
            _require(not set(_pointer(pointer)) & _PROTECTED, "protected_field")


def route_entry(entry: RepairEntry) -> RepairAction:
    if not entry.selected or not entry.expected_in_report:
        return RepairAction.PASS_THROUGH
    if (
        entry.missing
        or entry.original_ref is None
        or entry.validation_error
        or entry.borderline
        or entry.native_issues
    ):
        return RepairAction.REPAIR_NEEDED
    return RepairAction.PASS_THROUGH


@dataclass(frozen=True)
class RepairLimits:
    max_rounds: int = 2
    max_sends: int = 2
    max_tools: int = 8
    max_seconds: float = 90
    repair_entry_cap_usd: float = 0.10
    repair_run_cap_usd: float = 2.00

    def __post_init__(self):
        for name, ceiling in (("max_rounds", 2), ("max_sends", 2), ("max_tools", 8)):
            value = getattr(self, name)
            _require(type(value) is int and value > 0, "invalid_limit")
            object.__setattr__(self, name, min(value, ceiling))
        for name, ceiling in (
            ("max_seconds", 90),
            ("repair_entry_cap_usd", 0.10),
            ("repair_run_cap_usd", 2.00),
        ):
            try:
                value = Decimal(str(getattr(self, name)))
                _require(value.is_finite() and value > 0, "invalid_limit")
            except InvalidOperation:
                raise ValueError("invalid_limit") from None
            object.__setattr__(self, name, float(min(value, Decimal(str(ceiling)))))

    @property
    def entry_units(self):
        return int(Decimal(str(self.repair_entry_cap_usd)) * USD_UNITS)

    @property
    def run_units(self):
        return int(Decimal(str(self.repair_run_cap_usd)) * USD_UNITS)


@dataclass(frozen=True, kw_only=True)
class FrozenTurn(Contract):
    """Already available model response content; replay has no model callback."""

    tool_calls: tuple[ToolCall, ...] = ()
    output_ref: str | None = None
    output_hash: str | None = None
    needs_follow_up: bool = False


class RepairBackend(Protocol):
    """Phase 2b boundary. Flags are trusted host assertions, not model arguments.

    candidate: enforce atomic CAS, apply_local_revision-equivalent preservation of
    accepted facts/conditions/measurements, immutable originals and revision history.
    shadow: a separate offline backend with ephemeral copies, no live tool calls.
    Tool verification must really invoke the native validators and return their
    exit code and the exact working_bundle_hash in ToolResult.content_hash.
    """

    isolated_copy: bool
    offline: bool

    def copy_hash(self, target_ref: str) -> str: ...
    def bundle_hash(self) -> str: ...
    def execute_tool(self, spec: ToolSpec, call: ToolCall) -> ToolResult: ...


@dataclass(frozen=True, kw_only=True)
class EditorChange(Contract):
    entry_id: str
    selected: bool
    mode: RepairMode
    action: RepairAction
    original_hash: str | None
    new_hash: str | None
    rounds: int
    tools: int
    providers: tuple[str, ...]
    call_ids: tuple[str, ...]
    billing_calls: tuple[BillingCall, ...]
    conclusion: ItemStatus
    reason_code: str
    loop_error_code: str | None = None


@dataclass(frozen=True)
class RepairItemResult:
    outcome: ItemOutcome
    audit: EditorChange
    budget: BudgetState | None = None


@dataclass(frozen=True)
class RepairBatchResult:
    items: tuple[RepairItemResult, ...]

    @property
    def pending_items(self):
        return tuple(
            item.outcome for item in self.items if item.outcome.status is not ItemStatus.OK
        )


def tool_specs(scope: str) -> dict[str, ToolSpec]:
    # Detailed validation below is authoritative; these schemas expose exact keys
    # to the model and to the next adapter without permitting shell/path arguments.
    required = {
        "read_entry_draft": ("entry_id", "expected_hash"),
        "read_source_evidence": ("source_id", "content_hash"),
        "patch_entry_json": ("entry_id", "target_ref", "expected_hash", "ops", "issue_ids"),
        "run_verify_exports_and_inspect": ("working_bundle_hash",),
    }
    optional = {"read_source_evidence": ("json_pointer", "page_range", "line_range", "cursor")}
    return {
        name: ToolSpec(
            name=name,
            input_schema={
                "type": "object",
                "required": list(keys),
                "properties": {key: {} for key in (*keys, *optional.get(name, ()))},
                "additionalProperties": False,
            },
            effect=ToolEffect.PATCH_COPY if name == "patch_entry_json" else ToolEffect.READ,
            permission_scope=scope,
            cancellable=True,
        )
        for name, keys in required.items()
    }


def _validate_call(entry, backend, spec, call):
    args = call.arguments
    schema = spec.input_schema
    _require(
        set(schema["required"]) <= set(args) <= set(schema["properties"]), "invalid_tool_arguments"
    )
    if call.name == "read_source_evidence":
        expected = {s.source_id: s.content_hash for s in entry.sources}
        _require(expected.get(args["source_id"]) == args["content_hash"], "source_scope_denied")
        ranges = set(args) & {"json_pointer", "page_range", "line_range"}
        _require(len(ranges) == 1, "invalid_source_range")
        if "json_pointer" in ranges:
            _pointer(args["json_pointer"])
        else:
            bounds = args[next(iter(ranges))]
            _require(
                isinstance(bounds, tuple)
                and len(bounds) == 2
                and all(type(n) is int for n in bounds)
                and 1 <= bounds[0] <= bounds[1],
                "invalid_source_range",
            )
        _require(
            "cursor" not in args
            or (isinstance(args["cursor"], str) and len(args["cursor"]) <= 256),
            "invalid_cursor",
        )
    elif call.name == "run_verify_exports_and_inspect":
        _require(args["working_bundle_hash"] == backend.bundle_hash(), "stale_bundle")
    else:
        _require(
            args["entry_id"] == entry.entry_id
            and args["expected_hash"] == backend.copy_hash(entry.working_ref),
            "entry_scope_or_hash_denied",
        )
        if call.name == "patch_entry_json":
            _require(args["target_ref"] == entry.working_ref, "copy_scope_denied")
            _require(
                isinstance(args["issue_ids"], tuple)
                and bool(args["issue_ids"])
                and set(args["issue_ids"]) <= set(entry.native_issues),
                "issue_scope_denied",
            )
            ops = args["ops"]
            _require(isinstance(ops, tuple) and bool(ops), "invalid_patch")
            paths = []
            for op in ops:
                _require(
                    isinstance(op, Mapping)
                    and set(op) == {"op", "path", "value"}
                    and op["op"] in {"add", "replace"},
                    "invalid_patch",
                )
                _require(
                    op["path"] in entry.failed_fields
                    and not set(_pointer(op["path"])) & _PROTECTED,
                    "patch_scope_denied",
                )
                paths.append(op["path"])
            _require(len(set(paths)) == len(paths), "duplicate_patch")


class ReviewRepairExecutor:
    """The one pure stage implementation; Map and restricted replay RPC delegate here.

    One instance belongs to one run. Each item has its own shared-core budget;
    unknown liabilities consume the run cap but do not poison another item's loop.
    Successful emit is a durable ACK; I/O timeouts and authoritative daily wallet
    enforcement belong to injected gateways. No live gateway exists by default.
    """

    def __init__(
        self,
        run: RunEnvelope,
        *,
        mode: RepairMode = RepairMode.OFF,
        limits: RepairLimits = RepairLimits(),
        backend_for: Callable[[RepairEntry, RepairMode], RepairBackend] | None = None,
        call_model: Callable[[ModelRequest], ModelReply] | None = None,
        route: ModelRoute = ModelRoute(reserved_units=100_000),
        frozen_turns: Mapping[str, tuple[FrozenTurn, ...]] | None = None,
        clock: Callable[[], float] = time.time,
        emit_event: Callable[[RunEvent], None] | None = None,
    ):
        self.run, self.mode, self.limits = run, RepairMode(mode), limits
        self.backend_for, self.model, self.route, self.clock = backend_for, call_model, route, clock
        self._emit = emit_event
        self.frozen_turns = {key: tuple(value) for key, value in (frozen_turns or {}).items()}
        _require(
            all(
                isinstance(turn, FrozenTurn)
                for turns in self.frozen_turns.values()
                for turn in turns
            ),
            "frozen_responses_required",
        )
        self._lock = threading.Lock()
        self._spent_units = self._seq = self._invalid = 0
        self._seen: dict[str, tuple[RepairEntry, RepairItemResult]] = {}

    @property
    def committed_units(self):
        return self._spent_units

    def execute(
        self,
        entries: Iterable[RepairEntry | Mapping],
        *,
        emit=None,
        is_cancelled=lambda: False,
    ) -> RepairBatchResult:
        return RepairBatchResult(
            tuple(
                self.execute_item(entry, emit=emit, is_cancelled=is_cancelled) for entry in entries
            )
        )

    def execute_item(self, value, *, emit=None, is_cancelled=lambda: False) -> RepairItemResult:
        with self._lock:
            try:
                entry = value if isinstance(value, RepairEntry) else RepairEntry.from_dict(value)
            except Exception:
                self._invalid += 1
                identifier = value.get("entry_id") if isinstance(value, Mapping) else None
                identifier = (
                    identifier
                    if isinstance(identifier, str) and _ID.fullmatch(identifier)
                    else f"invalid-{self._invalid}"
                )
                return self._result(
                    identifier,
                    None,
                    None,
                    RepairAction.PASS_THROUGH,
                    ItemStatus.PENDING,
                    "malformed_item",
                )
            if entry.entry_id in self._seen:
                previous, result = self._seen[entry.entry_id]
                if previous == entry:
                    return result  # never repeat an unknown or already-completed send
                return self._result(
                    entry.entry_id,
                    entry.original_hash,
                    entry.original_ref,
                    RepairAction.PASS_THROUGH,
                    ItemStatus.PENDING,
                    "entry_identity_changed",
                )
            try:
                result = self._execute(
                    entry, emit if emit is not None else self._emit, is_cancelled
                )
            except Exception:
                result = self._result(
                    entry.entry_id,
                    entry.original_hash,
                    entry.original_ref,
                    route_entry(entry),
                    ItemStatus.PENDING,
                    "repair_unavailable",
                )
            self._seen[entry.entry_id] = (entry, result)
            return result

    def _result(
        self,
        item_id,
        original_hash,
        artifact,
        action,
        status,
        code,
        *,
        new_hash=None,
        rounds=0,
        tools=0,
        budget=None,
        loop_code=None,
        selected=True,
    ):
        calls = budget.calls if budget else ()
        audit = EditorChange(
            entry_id=item_id,
            selected=selected,
            mode=self.mode,
            action=action,
            original_hash=original_hash,
            new_hash=new_hash if new_hash is not None else original_hash,
            rounds=rounds,
            tools=tools,
            providers=tuple(dict.fromkeys(c.provider for c in calls if c.provider)),
            call_ids=tuple(c.call_id for c in calls),
            billing_calls=calls,
            conclusion=status,
            reason_code=code,
            loop_error_code=loop_code,
        )
        return RepairItemResult(
            ItemOutcome(
                item_id=item_id,
                status=status,
                artifact_ref=artifact,
                diagnostic={"reason_code": code},
            ),
            audit,
            budget,
        )

    def _execute(self, entry, emit, is_cancelled):
        action = route_entry(entry)
        if self.mode is RepairMode.OFF or action is RepairAction.PASS_THROUGH:
            excluded = not entry.selected or not entry.expected_in_report
            safe = excluded or (entry.native_verified and action is RepairAction.PASS_THROUGH)
            return self._result(
                entry.entry_id,
                entry.original_hash,
                None if excluded else entry.original_ref,
                RepairAction.PASS_THROUGH,
                ItemStatus.OK if safe else ItemStatus.PENDING,
                "excluded_unchanged"
                if excluded
                else "passed_unchanged"
                if safe
                else "repair_disabled"
                if self.mode is RepairMode.OFF
                else "native_verification_missing",
                selected=not excluded,
            )
        if self.mode is RepairMode.CANDIDATE and emit is None:
            return self._result(
                entry.entry_id,
                entry.original_hash,
                entry.original_ref,
                action,
                ItemStatus.PENDING,
                "journal_required",
            )
        if emit is None:

            def emit(event):
                pass  # off/shadow have no paid transport

        try:
            _require(self.backend_for is not None, "backend_missing")
            _require(
                entry.working_ref is not None and entry.working_ref != entry.original_ref,
                "copy_required",
            )
            backend = self.backend_for(entry, self.mode)
            _require(backend.isolated_copy, "copy_required")
            _require(
                self.mode is not RepairMode.SHADOW or backend.offline, "offline_backend_required"
            )
            copy_hash = backend.copy_hash(entry.working_ref)
            _require(bool(_HASH.fullmatch(copy_hash)), "invalid_copy_hash")
            _require(
                entry.original_hash is None or copy_hash == entry.original_hash,
                "copy_baseline_mismatch",
            )
        except Exception:
            return self._result(
                entry.entry_id,
                entry.original_hash,
                entry.original_ref,
                action,
                ItemStatus.PENDING,
                "copy_unavailable",
            )
        route = (
            ModelRoute(reserved_units=1, provider="offline_replay")
            if self.mode is RepairMode.SHADOW
            else self.route
        )
        available = min(self.limits.entry_units, self.limits.run_units - self._spent_units)
        if available < route.reserved_units or available < 1:
            return self._result(
                entry.entry_id,
                entry.original_hash,
                entry.working_ref,
                action,
                ItemStatus.PENDING,
                "reservation_exceeds_cap",
                new_hash=copy_hash,
            )
        if self.mode is RepairMode.CANDIDATE and self.model is None:
            return self._result(
                entry.entry_id,
                entry.original_hash,
                entry.working_ref,
                action,
                ItemStatus.PENDING,
                "model_gateway_missing",
                new_hash=copy_hash,
            )
        turns = self.frozen_turns.get(entry.entry_id, ())
        if self.mode is RepairMode.SHADOW and not turns:
            return self._result(
                entry.entry_id,
                entry.original_hash,
                entry.working_ref,
                action,
                ItemStatus.PENDING,
                "frozen_response_missing",
                new_hash=copy_hash,
            )
        budget = BudgetState(
            max_sends=self.limits.max_sends,
            max_steps=self.limits.max_rounds,
            max_tools=self.limits.max_tools,
            deadline_epoch_s=min(self.run.deadline_epoch_s, self.clock() + self.limits.max_seconds),
            max_cost_units=available,
        )
        specs = tool_specs(self.run.scope_ref)
        patches, tools, verified, tool_error, no_progress = 0, 0, None, False, False
        last_safe = copy_hash
        seen_hashes, pending_tool_names = {copy_hash}, []

        def durable(event: RunEvent):
            nonlocal tool_error
            emit(event)
            self._seq = event.seq
            if event.event_type == "tool_result" and pending_tool_names:
                name = pending_tool_names.pop(0)
                if (
                    event.diagnostic.get("reason_code") == "tool_failed"
                    and name != "run_verify_exports_and_inspect"
                ):
                    tool_error = True

        def model(request):
            if self.mode is RepairMode.CANDIDATE:
                reply = self.model(request)
            else:
                if request.step > len(turns):
                    return ModelReply(
                        billing=BillingCall(
                            call_id=request.call_id,
                            state=BillingState.NOT_SENT,
                            reserved_units=request.route.reserved_units,
                            actual_units=0,
                            trusted_not_sent=True,
                            provider="offline_replay",
                        )
                    )
                frozen = turns[request.step - 1]
                request.begin_send()  # logical replay admission; never a live transport
                reply = ModelReply(
                    billing=BillingCall(
                        call_id=request.call_id,
                        state=BillingState.SETTLED,
                        reserved_units=request.route.reserved_units,
                        actual_units=0,
                        receipt_id="replay-" + request.call_id,
                        provider="offline_replay",
                    ),
                    **frozen.to_dict(),
                )
            pending_tool_names.extend(call.name for call in reply.tool_calls)
            return reply

        def execute(spec, call):
            nonlocal patches, tools, verified, tool_error, no_progress, last_safe
            tools += 1
            try:
                if call.name in {"patch_entry_json", "run_verify_exports_and_inspect"}:
                    verified = None  # a new edit/check invalidates every older receipt
                _validate_call(entry, backend, spec, call)
                validation_copy = (
                    backend.copy_hash(entry.working_ref)
                    if call.name == "run_verify_exports_and_inspect"
                    else None
                )
                if call.name == "patch_entry_json":
                    _require(patches < self.limits.max_rounds, "max_repair_rounds")
                    patches += 1
                result = ToolResult.from_dict(backend.execute_tool(spec, call).to_dict())
                _require(
                    result.call_id == call.call_id and result.name == call.name,
                    "tool_identity_mismatch",
                )
                if result.status is not ItemStatus.OK:
                    # Native verification rejection is feedback, not an I/O crash.
                    if call.name != "run_verify_exports_and_inspect":
                        tool_error = True
                elif call.name == "patch_entry_json":
                    updated = backend.copy_hash(entry.working_ref)
                    _require(bool(_HASH.fullmatch(updated)), "invalid_copy_hash")
                    last_safe = updated
                    if updated in seen_hashes:
                        no_progress = True
                        raise ValueError("no_progress")
                    seen_hashes.add(updated)
                elif call.name == "run_verify_exports_and_inspect":
                    current_copy = backend.copy_hash(entry.working_ref)
                    current_bundle = backend.bundle_hash()
                    _require(
                        result.exit_code == 0
                        and result.content_hash
                        == call.arguments["working_bundle_hash"]
                        == current_bundle
                        and validation_copy == current_copy,
                        "verification_receipt_mismatch",
                    )
                    verified = (current_copy, current_bundle)
                return result
            except Exception:
                tool_error = True
                return ToolResult(
                    call_id=call.call_id,
                    name=call.name,
                    status=ItemStatus.FAILED,
                    preview="",
                    error_code="repair_tool_rejected",
                )

        result = run_tool_loop(
            self.run,
            budget,
            specs,
            call_model=model,
            execute_tool=execute,
            is_cancelled=lambda: tool_error or is_cancelled(),
            emit_event=durable,
            clock=self.clock,
            route=route,
            policy=LoopPolicy(
                max_tools_per_turn=self.limits.max_tools, copy_targets=(entry.working_ref,)
            ),
            get_copy_hash=backend.copy_hash,
            stage_id="repair-" + hashlib.sha256(entry.entry_id.encode()).hexdigest()[:24],
            input_ref=entry.working_ref,
            start_seq=self._seq,
        )
        self._spent_units += result.budget.known_cost_units + result.budget.unknown_liability_units
        acceptable_stop = result.error_code in (None, "max_steps", "max_sends")
        receipt_current = False
        try:
            receipt_current = verified == (
                backend.copy_hash(entry.working_ref),
                backend.bundle_hash(),
            )
        except Exception:
            tool_error = True
        try:
            cancelled = is_cancelled()
        except Exception:
            cancelled = True
        ok = (
            acceptable_stop
            and receipt_current
            and not tool_error
            and result.settlement_status is not SettlementStatus.PENDING
            and not cancelled
        )
        code = (
            "verified_copy"
            if ok
            else "sent_unknown"
            if result.settlement_status is SettlementStatus.PENDING
            else "no_progress"
            if no_progress
            else "tool_failed"
            if tool_error
            else result.error_code or "verification_required"
        )
        return self._result(
            entry.entry_id,
            entry.original_hash,
            entry.working_ref,
            action,
            ItemStatus.OK if ok else ItemStatus.PENDING,
            code,
            new_hash=last_safe,
            rounds=patches,
            tools=max(tools, result.budget.tools),
            budget=result.budget,
            loop_code=result.error_code,
        )


class ReviewRepairOperator(MapFunction):
    """Standard SAGE wrapper; no duplicated routing, loops or billing logic."""

    def __init__(self, executor: ReviewRepairExecutor):
        super().__init__()
        self.executor = executor

    def execute(self, entries):
        return self.executor.execute(entries)


class RepairStageCapability:
    """Read-only SageStageRunner embedding for off/shadow public offline replays.

    Candidate editing is deliberately NOT mislabeled READ to bypass Phase 1g's
    admission. It can use ReviewRepairOperator on a dedicated SAGE execution lane;
    production stage/capability admission remains a Phase 2b/2c integration task.
    """

    def __init__(self, executor: ReviewRepairExecutor, entries: Mapping[str, object]):
        _require(
            executor.mode in (RepairMode.OFF, RepairMode.SHADOW),
            "candidate_requires_write_capability",
        )
        self.executor, self.entries = executor, dict(entries)
        self.results = {}

    def call(self, call):
        return self.call_fenced(call, lambda: None)

    def call_fenced(self, call, check):
        check()
        _require(
            set(call.arguments) == {"entry_id"} and call.arguments["entry_id"] in self.entries,
            "entry_scope_denied",
        )
        entry_id = call.arguments["entry_id"]

        def cancelled():
            try:
                check()
                return False
            except Exception:
                return True

        result = self.executor.execute_item(self.entries[entry_id], is_cancelled=cancelled)
        self.results[entry_id] = result
        check()
        return ToolResult(
            call_id=call.call_id,
            name=call.name,
            status=result.outcome.status,
            preview="",
            error_code=result.outcome.diagnostic["reason_code"]
            if result.outcome.status is not ItemStatus.OK
            else None,
            source_ref=result.outcome.artifact_ref,
        )
