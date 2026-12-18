"""Immutable v1 DTOs and deterministic guards; no transport, storage or model runtime.

External material in tool arguments/results is data, never an instruction channel.
Wallet units are integers in a caller-defined fixed unit, not tokens or HTTP bytes.
"""

from __future__ import annotations

import math
import re
import types
from collections.abc import Callable, Iterable, Mapping
from dataclasses import MISSING, dataclass, field, fields, replace
from datetime import datetime
from enum import StrEnum
from functools import lru_cache
from types import MappingProxyType
from typing import Literal, Protocol, Self, Union, get_args, get_origin, get_type_hints

CONTRACT_VERSION = "1.0"
MAX_PREVIEW_BYTES = 12_000
JSONValue = Union[
    None,
    bool,
    int,
    float,
    str,
    Mapping[str, "JSONValue"],
    tuple["JSONValue", ...],
    list["JSONValue"],
]
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_SAFE_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,96}\Z")
_MACHINE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}\Z")
_SENSITIVE = (
    "authorization",
    "apikey",
    "token",
    "secret",
    "cookie",
    "rawbody",
    "privatetext",
    "password",
    "credential",
)
_DIAGNOSTIC_TYPES = {
    "error_code": str,
    "reason_code": str,
    "validator_code": str,
    "stage_id": str,
    "item_id": str,
    "retryable": bool,
    "count": int,
    "attempt": int,
    "exit_code": int,
    "elapsed_ms": float,
    "omitted_count": int,
}


class TrackKind(StrEnum):
    DAILY_REPORT = "daily_report"
    PERSONAL_AGENT = "personal_agent"
    DEEP_RESEARCH = "deep_research"
    RESEARCH_SKILL = "research_skill"
    MACHINE_TOOL_8776 = "machine_tool_8776"


class RunnerBackend(StrEnum):
    PYTHON_DIRECT = "python_direct"
    SAGE_ISOLATED = "sage_isolated"


class ToolEffect(StrEnum):
    READ = "read"
    PATCH_COPY = "patch_copy"
    PAID = "paid"
    SIDE_EFFECT = "side_effect"


class ExecutionStatus(StrEnum):
    ACCEPTED = "accepted"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class SettlementStatus(StrEnum):
    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    SETTLED = "settled"


class BillingState(StrEnum):
    NOT_SENT = "not_sent"
    SETTLED = "settled"
    SENT_UNKNOWN = "sent_unknown"


class FailoverReason(StrEnum):
    HTTP_429 = "http_429"
    HTTP_AUTH_REJECTED = "http_auth_rejected"
    HTTP_NOT_FOUND = "http_not_found"
    HTTP_5XX_BEFORE_BODY = "http_5xx_before_body"
    CONNECTION_NOT_SENT = "connection_not_sent"
    PRIMARY_CIRCUIT_OPEN = "primary_circuit_open"
    OUTPUT_LIMIT_EXCEEDED = "output_limit_exceeded"


class ItemStatus(StrEnum):
    OK = "ok"
    PENDING = "pending"
    FAILED = "failed"


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _nonempty(*values: str) -> None:
    _require(all(value.strip() for value in values), "required string is empty")


def _machine_id(value: str, name: str) -> None:
    """Bound metadata shape; this cannot identify secrets disguised as valid IDs."""
    _require(
        isinstance(value, str) and _MACHINE_ID.fullmatch(value) is not None,
        f"{name} must be a 1-96 character ASCII machine ID",
    )


def _integer(value: int, name: str, minimum: int = 0) -> None:
    _require(type(value) is int and value >= minimum, f"{name} must be an integer >= {minimum}")


def _number(value: float, name: str, minimum: float = 0) -> None:
    _require(
        type(value) in (int, float) and math.isfinite(value) and value >= minimum, f"invalid {name}"
    )


def _no_credentials(value: object) -> None:
    """Reject sensitive field names only; this does not sanitize string contents."""
    if isinstance(value, Mapping):
        for key, child in value.items():
            _require(isinstance(key, str), "JSON keys must be strings")
            normalized = re.sub(r"[^a-z0-9]", "", key.lower())
            metering_count = key in {"input_tokens", "output_tokens"} and (
                child is None or type(child) is int
            )
            _require(
                metering_count or not any(word in normalized for word in _SENSITIVE),
                "credential/private key forbidden",
            )
            _no_credentials(child)
    elif isinstance(value, (tuple, list)):
        for child in value:
            _no_credentials(child)


def _freeze_json(value: object) -> JSONValue:
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float:
        _require(math.isfinite(value), "JSON number must be finite")
        return value
    if isinstance(value, Mapping):
        _require(all(type(key) is str for key in value), "JSON keys must be strings")
        return MappingProxyType({key: _freeze_json(child) for key, child in value.items()})
    if isinstance(value, (tuple, list)):
        return tuple(_freeze_json(child) for child in value)
    raise ValueError("value is not JSON data")


def _diagnostic(value: Mapping[str, JSONValue]) -> None:
    _no_credentials(value)
    for key, child in value.items():
        _require(key in _DIAGNOSTIC_TYPES, "diagnostic key is not allowlisted")
        expected = _DIAGNOSTIC_TYPES[key]
        if expected is float:
            _number(child, key)
        else:
            _require(type(child) is expected, "diagnostic value has wrong type")
        if expected is str:
            _require(
                _SAFE_LABEL.fullmatch(child) is not None,
                "diagnostic must be a safe label, not body text",
            )


def _routing(provider: str | None, failover_reason: FailoverReason | None) -> None:
    if provider is not None:
        _machine_id(provider, "provider")
    if failover_reason is not None:
        _require(
            provider == "opencode_fallback", "failover reason requires explicit fallback provider"
        )
    if provider == "opencode_fallback":
        _require(failover_reason is not None, "fallback requires allowlisted reason")


@lru_cache(maxsize=None)
def _hints(cls: type) -> dict:
    return get_type_hints(cls)


def _decode(hint: object, value: object) -> object:
    origin, args = get_origin(hint), get_args(hint)
    if origin in (Union, types.UnionType):
        for alternative in args:
            try:
                return _decode(alternative, value)
            except (ValueError, TypeError):
                pass
        raise ValueError("value does not match union")
    if origin is Literal:
        _require(
            any(type(value) is type(item) and value == item for item in args), "invalid literal"
        )
        return value
    if origin is tuple:
        _require(isinstance(value, (list, tuple)), "expected sequence")
        return tuple(_decode(args[0], child) for child in value)
    if origin is Mapping:
        _require(isinstance(value, Mapping), "expected JSON object")
        return _freeze_json(value)
    if hint is type(None):
        _require(value is None, "expected null")
    elif isinstance(hint, type) and issubclass(hint, StrEnum):
        _require(isinstance(value, (str, hint)), "expected enum string")
        return hint(value)
    elif isinstance(hint, type) and issubclass(hint, Contract):
        return value if isinstance(value, hint) else hint.from_dict(value)
    elif hint is float:
        _number(value, "number", minimum=-math.inf)
        return float(value)
    else:
        _require(type(value) is hint, f"expected {hint}")
    return value


def _encode(value: object) -> JSONValue:
    if isinstance(value, Contract):
        return value.to_dict()
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, Mapping):
        return {key: _encode(child) for key, child in value.items()}
    if isinstance(value, tuple):
        return [_encode(child) for child in value]
    return value


@dataclass(frozen=True, kw_only=True)
class Contract:
    """All constructors validate; nested JSON is copied and frozen, including schemas."""

    def __post_init__(self) -> None:
        for item in fields(self):
            object.__setattr__(
                self, item.name, _decode(_hints(type(self))[item.name], getattr(self, item.name))
            )

    def to_dict(self) -> dict[str, JSONValue]:
        return {item.name: _encode(getattr(self, item.name)) for item in fields(self)}

    @classmethod
    def from_dict(cls, value: Mapping[str, JSONValue]) -> Self:
        _require(isinstance(value, Mapping), "contract must be an object")
        names = {item.name for item in fields(cls)}
        _require(set(value) <= names, "unknown contract fields")
        required = {
            item.name
            for item in fields(cls)
            if item.default is MISSING and item.default_factory is MISSING
        }
        _require(required <= set(value), "missing contract fields")
        return cls(**value)


@dataclass(frozen=True, kw_only=True)
class RunEnvelope(Contract):
    contract_version: str
    run_id: str
    track: TrackKind
    scope_ref: str
    workflow_version: str
    backend: RunnerBackend
    source_commit: str
    input_hash: str
    deadline_epoch_s: float
    max_steps: int
    max_sends: int

    def __post_init__(self) -> None:
        super().__post_init__()
        _require(self.contract_version == CONTRACT_VERSION, "unsupported contract version")
        _nonempty(
            self.run_id, self.scope_ref, self.workflow_version, self.source_commit, self.input_hash
        )
        _number(self.deadline_epoch_s, "deadline_epoch_s", minimum=1)
        _integer(self.max_steps, "max_steps", 1)
        _integer(self.max_sends, "max_sends", 1)


def validate_run_continuation(original: RunEnvelope, candidate: RunEnvelope) -> None:
    """Adapters must call at a run boundary; no mid-run backend/budget substitution."""
    _require(original == candidate, "run envelope is frozen for its lifetime")


@dataclass(frozen=True, kw_only=True)
class EvidenceRange(Contract):
    source_ref: str
    range_spec: str
    content_hash: str

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.source_ref, self.range_spec, self.content_hash)


@dataclass(frozen=True, kw_only=True)
class ToolSpec(Contract):
    name: str
    input_schema: Mapping[str, JSONValue]
    effect: ToolEffect
    permission_scope: str
    cancellable: bool

    def __post_init__(self) -> None:
        super().__post_init__()
        _require(_NAME.fullmatch(self.name) is not None, "invalid fixed tool name")
        _nonempty(self.permission_scope)
        _require(self.input_schema.get("type") == "object", "tool schema must describe an object")


@dataclass(frozen=True, kw_only=True)
class ToolCall(Contract):
    call_id: str
    name: str
    arguments: Mapping[str, JSONValue]
    permission_scope: str

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.call_id, self.permission_scope)
        _require(_NAME.fullmatch(self.name) is not None, "invalid fixed tool name")


@dataclass(frozen=True, kw_only=True)
class ToolResult(Contract):
    call_id: str
    name: str
    status: ItemStatus
    preview: str
    error_code: str | None = None
    source_ref: str | None = None
    range_spec: str | None = None
    content_hash: str | None = None
    next_cursor: str | None = None
    exit_code: int | None = None
    validator_issues: tuple[str, ...] = ()
    data_only: Literal[True] = True

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.call_id)
        _require(_NAME.fullmatch(self.name) is not None, "invalid fixed tool name")
        _require(
            len(self.preview.encode("utf-8")) <= MAX_PREVIEW_BYTES,
            "preview exceeds UTF-8 byte bound",
        )
        if self.error_code is not None:
            _require(_SAFE_LABEL.fullmatch(self.error_code) is not None, "invalid error_code")


@dataclass(frozen=True, kw_only=True)
class ContextPlan(Contract):
    context_window_tokens: int
    output_reserve_tokens: int
    safety_margin_tokens: int
    request_bytes_limit: int
    history_revision: int
    selected_ranges: tuple[EvidenceRange, ...]
    omitted_ranges: tuple[EvidenceRange, ...]
    coverage: Mapping[str, JSONValue]

    def __post_init__(self) -> None:
        super().__post_init__()
        _integer(self.context_window_tokens, "context_window_tokens", 1)
        _integer(self.output_reserve_tokens, "output_reserve_tokens", 1)
        _integer(self.safety_margin_tokens, "safety_margin_tokens")
        _integer(self.request_bytes_limit, "request_bytes_limit", 1)
        _integer(self.history_revision, "history_revision")
        _require(
            self.output_reserve_tokens + self.safety_margin_tokens < self.context_window_tokens,
            "no input token capacity",
        )
        _require(
            set(self.coverage) <= {"covered", "sent", "cited", "verified"},
            "unknown coverage dimension",
        )
        for key, value in self.coverage.items():
            _number(value, key)
            _require(value <= 1, "coverage must be a fraction")


@dataclass(frozen=True, kw_only=True)
class BillingCall(Contract):
    call_id: str
    state: BillingState
    reserved_units: int
    actual_units: int | None = None
    receipt_id: str | None = None
    trusted_not_sent: bool = False
    provider: str | None = None
    failover_reason: FailoverReason | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_nusd: int | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        _machine_id(self.call_id, "call_id")
        if self.receipt_id is not None:
            _machine_id(self.receipt_id, "receipt_id")
        _integer(self.reserved_units, "reserved_units", 1)
        _routing(self.provider, self.failover_reason)
        for name in ("input_tokens", "output_tokens", "cost_nusd"):
            if getattr(self, name) is not None:
                _integer(getattr(self, name), name)
        if self.state is BillingState.NOT_SENT:
            _require(
                self.trusted_not_sent and self.actual_units == 0 and self.receipt_id is None,
                "not_sent requires trusted proof and zero actual units",
            )
            _require(
                self.cost_nusd in (None, 0)
                and self.input_tokens in (None, 0)
                and self.output_tokens in (None, 0),
                "not_sent cannot carry consumed usage",
            )
        elif self.state is BillingState.SENT_UNKNOWN:
            _require(
                self.actual_units is None and self.receipt_id is None and not self.trusted_not_sent,
                "unknown liability cannot be cleared without receipt",
            )
            _require(self.cost_nusd is None, "unknown send cannot claim zero cash cost")
        else:
            _require(
                self.receipt_id is not None,
                "settled requires real receipt_id",
            )
            if self.provider == "gennova-9470":
                _require(
                    self.input_tokens is not None and self.output_tokens is not None,
                    "self-hosted settled receipt requires real token usage",
                )
                _require(self.cost_nusd in (None, 0), "self-hosted external cash policy is zero")
                if self.actual_units is not None:
                    _integer(self.actual_units, "actual_units")
            else:
                _integer(self.actual_units, "actual_units")
            _require(not self.trusted_not_sent, "settled is not a not_sent proof")


@dataclass(frozen=True, kw_only=True)
class BudgetState(Contract):
    max_sends: int
    max_steps: int
    max_tools: int
    deadline_epoch_s: float
    max_cost_units: int
    calls: tuple[BillingCall, ...] = ()
    attempts: int = 0
    steps: int = 0
    tools: int = 0
    provider: str | None = None
    failover_reason: FailoverReason | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        for name in ("max_sends", "max_steps", "max_tools", "max_cost_units"):
            _integer(getattr(self, name), name, 1)
        _number(self.deadline_epoch_s, "deadline_epoch_s", minimum=1)
        for name in ("attempts", "steps", "tools"):
            _integer(getattr(self, name), name)
        _require(
            self.attempts == len(self.calls) <= self.max_sends,
            "attempt budget inconsistent or exceeded",
        )
        _require(
            len({call.call_id for call in self.calls}) == len(self.calls),
            "duplicate billing call_id",
        )
        _require(
            self.steps <= self.max_steps and self.tools <= self.max_tools,
            "step/tool budget exceeded",
        )
        receipts = [call.receipt_id for call in self.calls if call.receipt_id is not None]
        _require(len(set(receipts)) == len(receipts), "receipt_id reused across calls")
        _routing(self.provider, self.failover_reason)
        # An authentic receipt may expose an overrun. Preserve that debt; block future sends.

    @property
    def known_cost_units(self) -> int:
        return sum(
            call.actual_units or 0 for call in self.calls if call.state is BillingState.SETTLED
        )

    @property
    def unknown_liability_units(self) -> int:
        return sum(
            call.reserved_units for call in self.calls if call.state is BillingState.SENT_UNKNOWN
        )

    @property
    def settlement_status(self) -> SettlementStatus:
        if any(call.state is BillingState.SENT_UNKNOWN for call in self.calls):
            return SettlementStatus.PENDING
        return SettlementStatus.SETTLED if self.calls else SettlementStatus.NOT_REQUIRED


def record_call_outcome(
    budget: BudgetState,
    *,
    call_id: str,
    state: BillingState,
    reserved_units: int,
    actual_units: int | None = None,
    receipt_id: str | None = None,
    trusted_not_sent: bool = False,
    provider: str | None = None,
    failover_reason: FailoverReason | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cost_nusd: int | None = None,
    now_epoch_s: float,
) -> BudgetState:
    """Record send intent *before* I/O, then settle by verified provider receipt.

    The transport, not an exception classifier, supplies trusted_not_sent/receipt_id.
    A duplicate identical receipt is idempotent; changed terminal records are rejected.
    Unknown debt blocks every additional send. Settlement is allowed past a deadline.
    """
    _number(now_epoch_s, "now_epoch_s")
    provider = provider if provider is not None else budget.provider
    if failover_reason is None and provider == budget.provider:
        failover_reason = budget.failover_reason
    call = BillingCall(
        call_id=call_id,
        state=state,
        reserved_units=reserved_units,
        actual_units=actual_units,
        receipt_id=receipt_id,
        trusted_not_sent=trusted_not_sent,
        provider=provider,
        failover_reason=failover_reason,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_nusd=cost_nusd,
    )
    previous = next((item for item in budget.calls if item.call_id == call_id), None)
    if previous is not None:
        if previous == call:
            return budget
        _require(
            previous.state is BillingState.SENT_UNKNOWN and call.state is BillingState.SETTLED,
            "only a receipt may resolve sent_unknown; terminal calls cannot change",
        )
        _require(previous.reserved_units == call.reserved_units, "reservation changed")
        _require(
            previous.provider == call.provider and previous.failover_reason == call.failover_reason,
            "provider identity changed for an existing call",
        )
        calls = tuple(call if item.call_id == call_id else item for item in budget.calls)
        return replace(budget, calls=calls)
    _require(now_epoch_s < budget.deadline_epoch_s, "send deadline exceeded")
    _require(
        not any(item.state is BillingState.SENT_UNKNOWN for item in budget.calls),
        "unresolved sent_unknown blocks new attempts",
    )
    _require(
        budget.known_cost_units + reserved_units <= budget.max_cost_units,
        "wallet reservation exceeded",
    )
    _require(
        call.state is not BillingState.SETTLED,
        "persist sent_unknown intent before settling a new call",
    )
    return replace(
        budget,
        calls=budget.calls + (call,),
        attempts=budget.attempts + 1,
        provider=call.provider,
        failover_reason=call.failover_reason,
    )


def advance_budget(
    budget: BudgetState, *, steps: int = 0, tools: int = 0, now_epoch_s: float
) -> BudgetState:
    _integer(steps, "steps")
    _integer(tools, "tools")
    _number(now_epoch_s, "now_epoch_s")
    _require(now_epoch_s < budget.deadline_epoch_s, "execution deadline exceeded")
    return replace(budget, steps=budget.steps + steps, tools=budget.tools + tools)


@dataclass(frozen=True, kw_only=True)
class RunEvent(Contract):
    schema_version: str
    run_id: str
    turn_or_stage_id: str
    seq: int
    attempt: int
    fence: int
    event_type: str
    at: str
    payload_ref: str | None
    diagnostic: Mapping[str, JSONValue] = field(default_factory=dict)
    provider: str | None = None
    failover_reason: FailoverReason | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        _require(self.schema_version == CONTRACT_VERSION, "unsupported event schema")
        _nonempty(self.run_id, self.turn_or_stage_id, self.event_type)
        for name in ("seq", "attempt", "fence"):
            _integer(getattr(self, name), name, 1)
        timestamp = datetime.fromisoformat(self.at.replace("Z", "+00:00"))
        _require(timestamp.utcoffset() is not None, "event at must include timezone")
        _diagnostic(self.diagnostic)
        _routing(self.provider, self.failover_reason)


def validate_sequence(events: Iterable[RunEvent]) -> None:
    """One run per journal. Gaps are allowed; duplicates/reordering/stale owners are not."""
    previous = None
    for event in events:
        _require(isinstance(event, RunEvent), "expected RunEvent")
        if previous is not None:
            _require(event.run_id == previous.run_id, "mixed run event sequence")
            _require(event.seq > previous.seq, "event seq must strictly increase")
            _require(event.fence >= previous.fence, "event fence regressed")
        previous = event


@dataclass(frozen=True, kw_only=True)
class Checkpoint(Contract):
    contract_version: str
    run_id: str
    workflow_version: str
    backend: RunnerBackend
    input_hash: str
    completed_steps: tuple[str, ...]
    artifact_revision: int
    billing_call_ids: tuple[str, ...]
    last_durable_seq: int
    owner_epoch: int
    billing_calls: tuple[BillingCall, ...] = ()
    diagnostic: Mapping[str, JSONValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        super().__post_init__()
        _require(self.contract_version == CONTRACT_VERSION, "unsupported checkpoint version")
        for name in ("run_id", "workflow_version", "input_hash"):
            _machine_id(getattr(self, name), name)
        for step_id in self.completed_steps:
            _machine_id(step_id, "completed_steps")
        for call_id in self.billing_call_ids:
            _machine_id(call_id, "billing_call_ids")
        for name in ("artifact_revision", "last_durable_seq"):
            _integer(getattr(self, name), name)
        _integer(self.owner_epoch, "owner_epoch", 1)
        _require(
            len(set(self.completed_steps)) == len(self.completed_steps), "duplicate completed step"
        )
        _require(
            len(set(self.billing_call_ids)) == len(self.billing_call_ids),
            "duplicate billing call id",
        )
        _require(
            tuple(call.call_id for call in self.billing_calls) == self.billing_call_ids,
            "checkpoint must carry every billing record, in order",
        )
        _no_credentials(self.to_dict())
        _diagnostic(self.diagnostic)


def validate_resume(checkpoint: Checkpoint, envelope: RunEnvelope) -> None:
    """Automatic resume is fail-closed until *all* unknown paid calls reconcile."""
    # Revalidate persisted/legacy objects, including nested receipts, at the boundary.
    checkpoint = Checkpoint.from_dict(checkpoint.to_dict())
    for name in ("contract_version", "run_id", "workflow_version", "backend", "input_hash"):
        _require(getattr(checkpoint, name) == getattr(envelope, name), f"resume {name} mismatch")
    _require(
        not any(call.state is BillingState.SENT_UNKNOWN for call in checkpoint.billing_calls),
        "unsettled paid call cannot be replayed",
    )


@dataclass(frozen=True, kw_only=True)
class ItemOutcome(Contract):
    item_id: str
    status: ItemStatus
    artifact_ref: str | None = None
    diagnostic: Mapping[str, JSONValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.item_id)
        _diagnostic(self.diagnostic)


@dataclass(frozen=True, kw_only=True)
class StageEnvelope(Contract):
    run: RunEnvelope
    stage_id: str
    attempt: int
    fence: int
    input_ref: str
    capability_names: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.stage_id, self.input_ref)
        _integer(self.attempt, "attempt", 1)
        _integer(self.fence, "fence", 1)
        _require(
            len(set(self.capability_names)) == len(self.capability_names), "duplicate capability"
        )
        _require(
            all(_NAME.fullmatch(name) for name in self.capability_names), "invalid capability name"
        )


@dataclass(frozen=True, kw_only=True)
class StageOutcome(Contract):
    run_id: str
    stage_id: str
    execution_status: ExecutionStatus
    settlement_status: SettlementStatus
    items: tuple[ItemOutcome, ...]
    checkpoint: Checkpoint | None = None
    diagnostic: Mapping[str, JSONValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.run_id, self.stage_id)
        _require(
            len({item.item_id for item in self.items}) == len(self.items), "duplicate outcome item"
        )
        _diagnostic(self.diagnostic)
        if self.checkpoint is not None:
            _require(self.checkpoint.run_id == self.run_id, "checkpoint belongs to another run")
            if any(
                call.state is BillingState.SENT_UNKNOWN for call in self.checkpoint.billing_calls
            ):
                _require(
                    self.settlement_status is SettlementStatus.PENDING,
                    "unknown debt requires pending settlement",
                )


class Capability(Protocol):
    """Restricted tool interface; never a raw DB connection or arbitrary function lookup."""

    def call(self, call: ToolCall) -> ToolResult: ...


class Cancellation(Protocol):
    def is_cancelled(self) -> bool: ...


class StageRunner(Protocol):
    def run(
        self,
        envelope: StageEnvelope,
        capabilities: Mapping[str, Capability],
        emit: Callable[[RunEvent], None],
        cancellation: Cancellation,
    ) -> StageOutcome: ...


@dataclass(frozen=True, kw_only=True)
class ChatBenchmarkCase(Contract):
    case_id: str
    input_ref: str
    input_hash: str
    workflow_version: str
    public_materials_only: Literal[True] = True

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.case_id, self.input_ref, self.input_hash, self.workflow_version)


@dataclass(frozen=True, kw_only=True)
class ChatBenchmarkMeasurement(Contract):
    case_id: str
    sample_id: str
    backend: RunnerBackend
    ttft_ms: float
    dispatch_overhead_ms: float
    total_ms: float
    rss_mib: float
    delta_rss_mib: float
    cancel_post_2s_sends: int
    parity_hash: str

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.case_id, self.sample_id, self.parity_hash)
        for name in ("ttft_ms", "dispatch_overhead_ms", "rss_mib", "delta_rss_mib"):
            _number(getattr(self, name), name)
        _number(self.total_ms, "total_ms", minimum=0.000001)
        _require(
            self.ttft_ms <= self.total_ms and self.dispatch_overhead_ms <= self.total_ms,
            "measurement timing exceeds total",
        )
        _integer(self.cancel_post_2s_sends, "cancel_post_2s_sends")


@dataclass(frozen=True, kw_only=True)
class ChatBenchmarkGateResult(Contract):
    passed: bool
    violations: tuple[str, ...]
    sample_pairs: int
    p95_extra_dispatch_ms: float
    p95_extra_dispatch_ratio: float
    max_extra_rss_mib: float
    max_rss_mib: float


def evaluate_sage_chat_gate(
    measurements: Iterable[ChatBenchmarkMeasurement],
) -> ChatBenchmarkGateResult:
    """Nearest-rank P95 over paired (case_id, sample_id) public-material trials.

    Extra dispatch is max(0, B.dispatch-A.dispatch); its fraction uses A.total.
    Extra RSS is conservatively max(B.delta_rss, B.rss-A.rss, 0). Inclusive limits
    are 500ms / 10% / 256MiB / 1024MiB. TTFT is measured, not a substitute for
    dispatch latency. This gate evaluates measurements, not statistical adequacy.
    """
    pairs = {}
    violations = set()
    for measurement in measurements:
        key = (measurement.case_id, measurement.sample_id)
        pair = pairs.setdefault(key, {})
        _require(measurement.backend not in pair, "duplicate backend sample")
        pair[measurement.backend] = measurement
    _require(bool(pairs), "benchmark requires paired samples")
    extras, ratios, memory, rss = [], [], [], []
    for pair in pairs.values():
        _require(set(pair) == set(RunnerBackend), "each sample requires both backends")
        direct, sage = pair[RunnerBackend.PYTHON_DIRECT], pair[RunnerBackend.SAGE_ISOLATED]
        extra = max(0.0, sage.dispatch_overhead_ms - direct.dispatch_overhead_ms)
        extras.append(extra)
        ratios.append(extra / direct.total_ms)
        memory.append(max(0.0, sage.delta_rss_mib, sage.rss_mib - direct.rss_mib))
        rss.extend((sage.rss_mib, direct.rss_mib))
        if sage.parity_hash != direct.parity_hash:
            violations.add("semantic_parity")
        if sage.cancel_post_2s_sends or direct.cancel_post_2s_sends:
            violations.add("cancel_post_2s_sends")
    p95_ms = sorted(extras)[math.ceil(0.95 * len(extras)) - 1]
    p95_ratio = sorted(ratios)[math.ceil(0.95 * len(ratios)) - 1]
    for failed, name in (
        (p95_ms > 500, "dispatch_p95_ms"),
        (p95_ratio > 0.10, "dispatch_p95_ratio"),
        (max(memory) > 256, "extra_rss_mib"),
        (max(rss) > 1024, "run_rss_mib"),
    ):
        if failed:
            violations.add(name)
    return ChatBenchmarkGateResult(
        passed=not violations,
        violations=tuple(sorted(violations)),
        sample_pairs=len(pairs),
        p95_extra_dispatch_ms=p95_ms,
        p95_extra_dispatch_ratio=p95_ratio,
        max_extra_rss_mib=max(memory),
        max_rss_mib=max(rss),
    )
