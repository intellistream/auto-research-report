"""Pure sizing, source-indexed previews and deterministic context preparation.

Sizing/packet primitives below are extracted from website commit 98e702dc
evidence_packet.py and its tree_builder estimator. They are heuristics, not
tokenizers or invoices. JSON wire bytes, model-visible tokens and wallet units
remain independent. No model calls, storage, authorization or implicit sends.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from .contracts import (
    ContextPlan,
    Contract,
    EvidenceRange,
    JSONValue,
    _integer,
    _machine_id,
    _require,
)

FRAME_BYTES = 1024
FRAME_TOKENS = 1024
MAX_EXTRA = 9
_CJK = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af\u3040-\u30ff\uac00-\ud7af"
_UNITS = re.compile(
    rf"[{_CJK}]|[A-Za-z0-9_]+(?:[.\-:/][A-Za-z0-9_]+)*|[^\W\d_]+|[^\w\s]", re.UNICODE
)
_IS_CJK = re.compile(rf"[{_CJK}]\Z")
_SPAN_PRIVATE_FIELDS = {
    "start",
    "end",
    "textHash",
    "bbox",
    "revision",
    "truncated",
    "parseVersion",
    "locationId",
    "evidenceId",
}
# Only these controls and the validated inline fields below are supported.
_NON_CONTEXT_FIELDS = {
    "model",
    "max_tokens",
    "max_completion_tokens",
    "max_output_tokens",
    "temperature",
    "top_p",
    "stream",
    "stream_options",
    "store",
    "metadata",
}
_STANDARD_ROLES = {"system", "developer", "user", "assistant", "tool", "function"}
_INLINE_REQUEST_FIELDS = {"instructions", "tools", "functions"}
_TEXT_PART_FIELDS = {
    "text": "text",
    "input_text": "text",
    "output_text": "text",
    "refusal": "refusal",
}
_CHAT_MESSAGE_FIELDS = {
    "role",
    "content",
    "name",
    "tool_call_id",
    "tool_calls",
    "function_call",
    "refusal",
}
_FUNCTION_DEFINITION_FIELDS = {"name", "description", "parameters", "strict"}


def estimate_tokens(text: str) -> int:
    def unit_cost(unit: str) -> int:
        if _IS_CJK.fullmatch(unit):
            return 1
        if unit.isascii() and (unit[0].isalnum() or unit[0] == "_"):
            return max(1, math.ceil(len(unit) / 4))
        return max(1, len(unit))

    return sum(unit_cost(match.group()) for match in _UNITS.finditer(text))


def token_bound(text: str) -> int:
    return max(math.ceil(estimate_tokens(text) * 1.25), math.ceil(len(text) / 2))


def content_tokens(text: str) -> int:
    # The byte fallback is model-visible text, never HTTP-layer escaping.
    return max(token_bound(text), len(text.encode("utf-8")))


def message_tokens(messages: Sequence[Mapping[str, JSONValue]]) -> int:
    """Pinned text-only primitive; native protocol admission uses measure_context."""
    return FRAME_TOKENS + sum(content_tokens(message["content"]) for message in messages)


def context_fits(messages: Sequence[Mapping[str, JSONValue]], output: int, window: int) -> bool:
    return message_tokens(messages) + output <= window


def _json(text: JSONValue, *, ensure_ascii: bool = False) -> str:
    def mapping_value(value):
        if isinstance(value, Mapping):
            return dict(value)
        raise TypeError("payload contains a non-JSON value")

    return json.dumps(
        text,
        ensure_ascii=ensure_ascii,
        separators=(",", ":"),
        allow_nan=False,
        default=mapping_value,
    )


def serialize_payload(payload: JSONValue | bytes, *, ensure_ascii: bool = False) -> bytes:
    """Use these bytes for sending, or supply the actual pre-serialized UTF-8 body."""
    if isinstance(payload, bytes):
        payload.decode("utf-8")
        return payload
    return _json(payload, ensure_ascii=ensure_ascii).encode("utf-8")


def measure_payload_bytes(payload: JSONValue | bytes, *, ensure_ascii: bool = False) -> int:
    return len(serialize_payload(payload, ensure_ascii=ensure_ascii))


def size(obj: JSONValue) -> int:
    """Pinned evidence_packet.size compatibility for JSON values."""
    return measure_payload_bytes(obj)


def span_input(span: Mapping[str, JSONValue]) -> dict[str, JSONValue]:
    return {key: value for key, value in span.items() if key not in _SPAN_PRIVATE_FIELDS}


def encoded_span(span: Mapping[str, JSONValue]) -> str:
    return _json(span_input(span))


def input_cost(excerpts: Sequence[Mapping[str, JSONValue]]) -> tuple[int, int]:
    wire = tokens = 0
    for span in excerpts:
        if span["text"] and span["kind"] != "axis":
            raw = encoded_span(span)
            wire += size(raw) + 2
            tokens += content_tokens(raw) + 1
    return wire, tokens


def extra_reads(
    cost: tuple[int, int], query: str, window: int, request_bytes: int, output: int
) -> int:
    wire, tokens = cost
    question = json.dumps(query, ensure_ascii=False)
    wire_capacity = max(1, request_bytes - size(question) - 16000)
    token_capacity = max(1, window - output - content_tokens(question) - 16000)
    count = max(math.ceil(wire / wire_capacity), math.ceil(tokens / token_capacity))
    return min(MAX_EXTRA, max(0, count - 1))


def packet_capacities(
    messages: Sequence[Mapping[str, JSONValue]],
    *,
    window: int,
    output: int,
    request_bytes: int,
    legacy_frozen_window: int | None = None,
) -> tuple[int, int]:
    available = request_bytes - size(messages) - FRAME_BYTES
    remaining = window - output - message_tokens(messages)
    if legacy_frozen_window is not None:
        available = min(available, legacy_frozen_window - output - 2048 - size(messages))
    return available, remaining


def coverage(
    spans: Mapping[str, Mapping[str, JSONValue]],
    sent: Sequence[str],
    cited: Sequence[str] = (),
    verified: Sequence[str] = (),
) -> dict[str, JSONValue]:
    """Exact pinned page/block semantics; a directory scan is not model reading."""
    readable = {key for key, span in spans.items() if span["text"] and span["kind"] != "axis"}

    def pages(ids):
        return sorted({spans[key]["page"] for key in ids if spans[key]["page"]})

    return dict(
        scanned=pages(spans),
        sent=pages(set(sent) & readable),
        cited=pages(set(cited) & set(sent) & readable),
        verified=pages(set(verified) & readable),
        directoryOnly=sorted(set(pages(spans)) - set(pages(set(sent) & readable))),
        readableBlocks=len(readable),
        sentBlocks=len(readable & set(sent)),
        full=bool(readable) and readable <= set(sent),
    )


def coverage_fractions(
    spans: Mapping[str, Mapping[str, JSONValue]],
    *,
    covered: Sequence[str] = (),
    sent: Sequence[str] = (),
    cited: Sequence[str] = (),
    verified: Sequence[str] = (),
) -> dict[str, float]:
    """Explicit block sets, not scanned page counts or generated summary claims."""
    readable = {key for key, span in spans.items() if span["text"] and span["kind"] != "axis"}
    denominator = len(readable)
    groups = {
        "covered": set(covered),
        "sent": set(sent),
        "cited": set(cited) & set(sent),
        "verified": set(verified),
    }
    return {
        key: len(values & readable) / denominator if denominator else 0.0
        for key, values in groups.items()
    }


@dataclass(frozen=True, kw_only=True)
class ContextLimits(Contract):
    context_window_tokens: int
    output_reserve_tokens: int
    request_bytes_limit: int
    safety_margin_tokens: int = 0

    def __post_init__(self) -> None:
        super().__post_init__()
        ContextPlan(
            **self.to_dict(), history_revision=0, selected_ranges=(), omitted_ranges=(), coverage={}
        )


@dataclass(frozen=True, kw_only=True)
class PayloadMeasurement(Contract):
    estimated_tokens: int
    serialized_utf8_bytes: int
    fits_tokens: bool
    fits_bytes: bool

    def __post_init__(self) -> None:
        super().__post_init__()
        _integer(self.estimated_tokens, "estimated_tokens")
        _integer(self.serialized_utf8_bytes, "serialized_utf8_bytes")

    @property
    def admitted(self) -> bool:
        return self.fits_tokens and self.fits_bytes

    @property
    def error_code(self) -> str | None:
        return (
            "context_tokens_exceeded"
            if not self.fits_tokens
            else "request_bytes_exceeded"
            if not self.fits_bytes
            else None
        )


class ContextLimitError(ValueError):
    def __init__(self, measurement: PayloadMeasurement):
        self.measurement = measurement
        self.needs_pagination = True
        super().__init__(measurement.error_code)


def _protocol_object(
    value: JSONValue, allowed: set[str], required: set[str]
) -> Mapping[str, JSONValue]:
    _require(isinstance(value, Mapping), "unsupported_protocol_shape")
    _require(required <= value.keys() and value.keys() <= allowed, "unsupported_protocol_fields")
    return value


def _protocol_strings(value: Mapping[str, JSONValue], fields: set[str]) -> None:
    _require(
        all(isinstance(value[key], str) for key in fields if key in value),
        "unsupported_protocol_string",
    )


def _inline_content(value: JSONValue, *, nullable: bool = True) -> None:
    if isinstance(value, str) or (nullable and value is None):
        return
    _require(isinstance(value, list), "unsupported_inline_content")
    for part in value:
        _require(isinstance(part, Mapping), "unsupported_text_part")
        kind = part.get("type")
        _require(isinstance(kind, str) and kind in _TEXT_PART_FIELDS, "unsupported_text_part_type")
        field = _TEXT_PART_FIELDS[kind]
        _protocol_object(part, {"type", field}, {"type", field})
        _protocol_strings(part, {field})


def _inline_function_call(value: JSONValue) -> None:
    function = _protocol_object(value, {"name", "arguments"}, {"name", "arguments"})
    _protocol_strings(function, {"name", "arguments"})


def _inline_message(value: JSONValue, *, responses: bool) -> None:
    fields = {"role", "content", "type", "name"} if responses else _CHAT_MESSAGE_FIELDS
    message = _protocol_object(value, fields, {"role"})
    _require(
        isinstance(message["role"], str) and message["role"] in _STANDARD_ROLES,
        "unsupported_message_role",
    )
    if responses and "type" in message:
        _require(message["type"] == "message", "unsupported_response_item_type")
    _require(
        "content" in message
        or (not responses and bool(message.keys() & {"tool_calls", "function_call", "refusal"})),
        "missing_inline_content",
    )
    _inline_content(message.get("content"))
    _protocol_strings(message, {"name", "tool_call_id"})
    if "refusal" in message:
        _require(
            message["refusal"] is None or isinstance(message["refusal"], str),
            "unsupported_inline_refusal",
        )
    if "function_call" in message:
        _inline_function_call(message["function_call"])
    if "tool_calls" in message:
        _require(isinstance(message["tool_calls"], list), "unsupported_tool_calls")
        for call in message["tool_calls"]:
            call = _protocol_object(call, {"id", "type", "function"}, {"id", "type", "function"})
            _require(call["type"] == "function", "unsupported_tool_call_type")
            _protocol_strings(call, {"id"})
            _inline_function_call(call["function"])


def _inline_response_item(item: JSONValue) -> None:
    _require(isinstance(item, Mapping), "unsupported_response_item")
    kind = item.get("type")
    if kind is None or kind == "message":
        _inline_message(item, responses=True)
    elif kind == "function_call":
        call = _protocol_object(
            item,
            {"type", "name", "arguments", "call_id", "id", "status"},
            {"type", "name", "arguments", "call_id"},
        )
        _protocol_strings(call, {"name", "arguments", "call_id", "id", "status"})
    elif kind == "function_call_output":
        output = _protocol_object(
            item, {"type", "call_id", "output", "id", "status"}, {"type", "call_id", "output"}
        )
        _protocol_strings(output, {"call_id", "id", "status"})
        _inline_content(output["output"], nullable=False)
    else:
        raise ValueError("unsupported_response_item_type")


def _inline_function_definition(value: JSONValue) -> None:
    function = _protocol_object(value, _FUNCTION_DEFINITION_FIELDS, {"name"})
    _protocol_strings(function, {"name", "description"})
    if "parameters" in function:
        _require(isinstance(function["parameters"], Mapping), "unsupported_function_schema")
    if "strict" in function:
        _require(type(function["strict"]) is bool, "unsupported_function_strict")
    # Parameters are literal inline JSON schema, not input items to dereference.


def _inline_declarations(value: JSONValue, *, tools: bool) -> None:
    if value is None:
        return
    _require(isinstance(value, list), "unsupported_function_declarations")
    for declaration in value:
        _require(isinstance(declaration, Mapping), "unsupported_function_declaration")
        if tools and "type" in declaration:
            _require(declaration["type"] == "function", "unsupported_tool_type")
            if "function" in declaration:
                _protocol_object(declaration, {"type", "function"}, {"type", "function"})
                _inline_function_definition(declaration["function"])
            else:
                _inline_function_definition(
                    {key: item for key, item in declaration.items() if key != "type"}
                )
        else:
            _inline_function_definition(declaration)


def _request_fields(payload: Mapping[str, JSONValue], input_key: str) -> None:
    _require(
        payload.keys() <= _NON_CONTEXT_FIELDS | _INLINE_REQUEST_FIELDS | {input_key},
        "unsupported_request_fields",
    )
    if "instructions" in payload:
        _require(
            payload["instructions"] is None or isinstance(payload["instructions"], str),
            "unsupported_inline_instructions",
        )
    for field in ("tools", "functions"):
        if field in payload:
            _inline_declarations(payload[field], tools=field == "tools")
    for field, value in payload.items():
        if field in {"model"}:
            _require(isinstance(value, str), "unsupported_transport_field")
        elif field in {"max_tokens", "max_completion_tokens", "max_output_tokens"}:
            _integer(value, field, 1)
        elif field in {"temperature", "top_p"}:
            _require(type(value) in (int, float), "unsupported_transport_field")
        elif field in {"stream", "store"}:
            _require(type(value) is bool, "unsupported_transport_field")
        elif field == "metadata":
            _require(isinstance(value, Mapping), "unsupported_transport_metadata")
        elif field == "stream_options":
            options = _protocol_object(value, {"include_usage"}, set())
            _require(
                all(type(item) is bool for item in options.values()), "unsupported_stream_options"
            )


def _visible_value_tokens(value: JSONValue, *, depth: int = 0) -> int:
    """Count values only after protocol validation; schema/argument text is data.

    These are decoded model-visible values, not the HTTP body's escaped bytes.
    """
    _require(depth <= 64, "context_structure_too_deep")
    if value is None:
        return 0
    if isinstance(value, str):
        return content_tokens(value)
    if isinstance(value, Mapping):
        leaves = sum(
            content_tokens(key) + _visible_value_tokens(child, depth=depth + 1)
            for key, child in value.items()
        )
    elif isinstance(value, (tuple, list)):
        leaves = sum(_visible_value_tokens(child, depth=depth + 1) for child in value)
    else:
        return content_tokens(_json(value))
    return max(leaves, content_tokens(_json(value)))


def _native_message_tokens(messages: Sequence[Mapping[str, JSONValue]] | str) -> int:
    if isinstance(messages, str):
        return FRAME_TOKENS + content_tokens(messages)
    estimated = framing = 0
    for message in messages:
        _require(isinstance(message, Mapping), "unsupported_message_shape")
        for key, value in message.items():
            if key == "content":
                estimated += _visible_value_tokens(value)
            elif key == "role" and isinstance(value, str) and value in _STANDARD_ROLES:
                # The pinned allowance covers ordinary short transcripts. Long
                # runs of empty messages must still pay for visible framing.
                framing += content_tokens(_json({"role": value, "content": ""}))
            else:
                # Includes native tool/function arguments, names, IDs, Responses
                # outputs and unknown extension fields; none silently cost zero.
                estimated += _visible_value_tokens({key: value})
    return max(FRAME_TOKENS, framing) + estimated


def measure_context(
    messages: Sequence[Mapping[str, JSONValue]] | str,
    payload: JSONValue | bytes,
    plan: ContextPlan,
    *,
    ensure_ascii: bool = False,
) -> PayloadMeasurement:
    """Admit only explicit inline Chat/Responses text and function protocols.

    A trusted adapter must authorize and expand files, stored items, templates or
    other opaque context into checkable inline text first. IDs/URLs cannot prove
    its token bound. Unknown protocol fields fail closed; arguments and schemas
    remain literal data. `messages` may be a string for Responses `input` text.
    """
    body = serialize_payload(payload, ensure_ascii=ensure_ascii)

    def invalid_constant(value):
        raise ValueError("payload contains a non-finite JSON number")

    def unique_fields(pairs):
        _require(len({key for key, value in pairs}) == len(pairs), "duplicate_context_field")
        return dict(pairs)

    parsed = json.loads(body, parse_constant=invalid_constant, object_pairs_hook=unique_fields)
    input_key = None
    if isinstance(parsed, dict):
        inputs = [key for key in ("messages", "input") if key in parsed]
        _require(len(inputs) == 1, "unsupported_or_ambiguous_context_input")
        input_key = inputs[0]
        _request_fields(parsed, input_key)
        actual_messages = parsed[input_key]
    else:
        actual_messages = parsed if isinstance(parsed, list) else None
    expected = json.loads(_json(messages))
    if input_key == "input" and isinstance(actual_messages, str):
        _require(
            expected == actual_messages
            or expected == [{"role": "user", "content": actual_messages}],
            "payload_messages_mismatch",
        )
    else:
        _require(
            isinstance(actual_messages, list) and actual_messages == expected,
            "payload_messages_mismatch",
        )
        for item in actual_messages:
            if input_key == "input":
                _inline_response_item(item)
            else:
                _inline_message(item, responses=False)
    estimated = _native_message_tokens(actual_messages)
    if isinstance(parsed, dict):
        for key, value in parsed.items():
            if key == input_key or key in _NON_CONTEXT_FIELDS:
                continue
            estimated += _visible_value_tokens({key: value})
    return PayloadMeasurement(
        estimated_tokens=estimated,
        serialized_utf8_bytes=len(body),
        fits_tokens=estimated + plan.output_reserve_tokens + plan.safety_margin_tokens
        <= plan.context_window_tokens,
        fits_bytes=len(body) <= plan.request_bytes_limit,
    )


def build_context_plan(
    messages: Sequence[Mapping[str, JSONValue]] | str,
    payload: JSONValue | bytes,
    *,
    limits: ContextLimits,
    history_revision: int,
    selected_ranges: Sequence[EvidenceRange] = (),
    omitted_ranges: Sequence[EvidenceRange] = (),
    coverage: Mapping[str, JSONValue] | None = None,
    ensure_ascii: bool = False,
) -> ContextPlan:
    plan = ContextPlan(
        **limits.to_dict(),
        history_revision=history_revision,
        selected_ranges=tuple(selected_ranges),
        omitted_ranges=tuple(omitted_ranges),
        coverage=coverage or {},
    )
    measurement = measure_context(messages, payload, plan, ensure_ascii=ensure_ascii)
    if not measurement.admitted:
        raise ContextLimitError(measurement)
    return plan


@dataclass(frozen=True, kw_only=True)
class SourceRange(Contract):
    kind: Literal["page", "line"]
    start: int
    end: int

    def __post_init__(self) -> None:
        super().__post_init__()
        _integer(self.start, "range start", 1)
        _integer(self.end, "range end", self.start)

    @classmethod
    def parse(cls, value: SourceRange | str) -> SourceRange:
        if isinstance(value, cls):
            return value
        match = re.fullmatch(r"(pages|lines):(\d+)(?:-(\d+))?", value)
        _require(match is not None, "invalid source range")
        return cls(kind=match[1][:-1], start=int(match[2]), end=int(match[3] or match[2]))

    @property
    def spec(self) -> str:
        return f"{self.kind}s:{self.start}-{self.end}"


@dataclass(frozen=True, kw_only=True)
class SourceIndex(Contract):
    source_ref: str
    location: SourceRange
    units: tuple[str, ...]
    content_hash: str

    def __post_init__(self) -> None:
        super().__post_init__()
        _require(bool(self.source_ref.strip()), "empty source_ref")
        _require(
            len(self.units) == self.location.end - self.location.start + 1,
            "source unit count mismatch",
        )
        _require(
            self.content_hash == "sha256:" + hashlib.sha256(self.text.encode()).hexdigest(),
            "source hash mismatch",
        )

    @property
    def text(self) -> str:
        return "".join(self.units)


def index_source(text: str, source_ref: str, page_or_line_range: SourceRange | str) -> SourceIndex:
    location = SourceRange.parse(page_or_line_range)
    if location.kind == "line":
        units = text.splitlines(keepends=True) or [""]
    else:
        pieces = text.split("\f")
        units = [piece + ("\f" if i < len(pieces) - 1 else "") for i, piece in enumerate(pieces)]
    return SourceIndex(
        source_ref=source_ref,
        location=location,
        units=tuple(units),
        content_hash="sha256:" + hashlib.sha256(text.encode()).hexdigest(),
    )


@dataclass(frozen=True, kw_only=True)
class SourceFragment(Contract):
    unit: int
    start_char: int
    end_char: int
    text: str
    location: EvidenceRange

    def __post_init__(self) -> None:
        super().__post_init__()
        _integer(self.unit, "fragment unit", 1)
        _integer(self.start_char, "fragment start")
        _integer(self.end_char, "fragment end", self.start_char)
        _require(len(self.text) == self.end_char - self.start_char, "fragment length mismatch")


@dataclass(frozen=True, kw_only=True)
class ToolPreview(Contract):
    preview: str
    fragments: tuple[SourceFragment, ...]
    selected_ranges: tuple[EvidenceRange, ...]
    omitted_ranges: tuple[EvidenceRange, ...]
    total_bytes: int
    next_cursor: str | None
    estimated_tokens: int

    def __post_init__(self) -> None:
        super().__post_init__()
        _integer(self.total_bytes, "total_bytes")
        _require(
            self.estimated_tokens == content_tokens(self.preview), "preview token count mismatch"
        )


def _fragment(index: SourceIndex, unit: int, start: int, end: int) -> SourceFragment:
    text = index.units[unit - index.location.start]
    return SourceFragment(
        unit=unit,
        start_char=start,
        end_char=end,
        text=text[start:end],
        location=EvidenceRange(
            source_ref=index.source_ref,
            range_spec=f"{index.location.kind}s:{unit};chars:{start}-{end}",
            content_hash=index.content_hash,
        ),
    )


def _render(fragments: Sequence[SourceFragment]) -> str:
    # JSON input remains quoted source data in a valid fragment envelope, never a
    # falsely repaired/truncated source object. Offsets are assigned by code.
    return _json(
        {
            "format": "source_fragments",
            "fragments": [
                {"range": fragment.location.range_spec, "text": fragment.text}
                for fragment in fragments
            ],
        }
    )


def _cursor(index: SourceIndex, scope: SourceRange, unit: int, offset: int) -> str:
    data = [
        1,
        index.content_hash,
        hashlib.sha256(index.source_ref.encode()).hexdigest(),
        scope.kind,
        scope.start,
        scope.end,
        unit,
        offset,
    ]
    return "r1:" + base64.urlsafe_b64encode(_json(data).encode()).decode().rstrip("=")


def _decode_cursor(index: SourceIndex, cursor: str) -> tuple[SourceRange, int, int]:
    _require(cursor.startswith("r1:") and len(cursor) <= 2048, "invalid cursor")
    try:
        data = json.loads(
            base64.b64decode(
                cursor[3:] + "=" * (-len(cursor[3:]) % 4), altchars=b"-_", validate=True
            )
        )
    except (ValueError, UnicodeError):
        raise ValueError("invalid cursor") from None
    _require(isinstance(data, list) and len(data) == 8, "invalid cursor")
    version, digest, source, kind, first, last, unit, offset = data
    _require(
        type(version) is int
        and version == 1
        and digest == index.content_hash
        and source == hashlib.sha256(index.source_ref.encode()).hexdigest(),
        "stale or cross-source cursor",
    )
    scope = SourceRange(kind=kind, start=first, end=last)
    _integer(unit, "cursor unit", scope.start)
    _integer(offset, "cursor offset")
    _require(
        scope.kind == index.location.kind
        and index.location.start <= scope.start <= scope.end <= index.location.end
        and unit <= scope.end,
        "cursor scope mismatch",
    )
    _require(
        offset < len(index.units[unit - index.location.start]) or offset == 0,
        "cursor offset out of range",
    )
    return scope, unit, offset


def _fits_preview(text: str, max_bytes: int, max_tokens: int) -> bool:
    return len(text.encode()) <= max_bytes and content_tokens(text) <= max_tokens


def _preview(
    index: SourceIndex, scope: SourceRange, fragments: Sequence[SourceFragment], preview: str
) -> ToolPreview:
    omitted = []
    first_gap = None
    for unit in range(scope.start, scope.end + 1):
        end = len(index.units[unit - index.location.start])
        position = 0
        intervals = sorted(
            (fragment.start_char, fragment.end_char)
            for fragment in fragments
            if fragment.unit == unit
        )
        for left, right in intervals + [(end, end)]:
            if left > position:
                omitted.append(_fragment(index, unit, position, left).location)
                first_gap = first_gap or (unit, position)
            position = max(position, right)
    return ToolPreview(
        preview=preview,
        fragments=tuple(fragments),
        selected_ranges=tuple(fragment.location for fragment in fragments),
        omitted_ranges=tuple(omitted),
        total_bytes=len(index.text.encode()),
        next_cursor=_cursor(index, scope, *first_gap) if first_gap else None,
        estimated_tokens=content_tokens(preview),
    )


def truncate_tool_output(
    text: str,
    max_bytes: int,
    max_tokens: int,
    source_ref: str,
    page_or_line_range: SourceRange | str,
    *,
    hit_terms: Sequence[str] = (),
    max_fragments: int = 8,
) -> ToolPreview:
    _integer(max_bytes, "max_bytes", 1)
    _integer(max_tokens, "max_tokens", 1)
    _integer(max_fragments, "max_fragments", 2)
    index = index_source(text, source_ref, page_or_line_range)
    scope = index.location
    if _fits_preview(text, max_bytes, max_tokens):
        fragments = [
            _fragment(index, unit, 0, len(part))
            for unit, part in enumerate(index.units, scope.start)
        ]
        return _preview(index, scope, fragments, text)
    seeds = [(scope.start, 0, "head"), (scope.end, len(index.units[-1]), "tail")]
    for unit, part in enumerate(index.units, scope.start):
        for term in hit_terms:
            if term and (at := part.find(term)) >= 0 and len(seeds) < max_fragments:
                seeds.append((unit, at, "hit"))

    def fragments_at(cap):
        intervals = {}
        for unit, at, mode in seeds:
            length = len(index.units[unit - scope.start])
            start = (
                0
                if mode == "head"
                else max(0, length - cap)
                if mode == "tail"
                else min(max(0, at - cap // 2), max(0, length - cap))
            )
            intervals.setdefault(unit, []).append((start, min(length, start + cap)))
        result = []
        for unit, rows in sorted(intervals.items()):
            merged = []
            for left, right in sorted(rows):
                if merged and left <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(right, merged[-1][1]))
                else:
                    merged.append((left, right))
            result.extend(_fragment(index, unit, left, right) for left, right in merged)
        return result

    best = None
    low, high = 1, min(max(map(len, index.units)), max_bytes, max_tokens)
    while low <= high:
        middle = (low + high) // 2
        fragments = fragments_at(middle)
        preview = _render(fragments)
        if _fits_preview(preview, max_bytes, max_tokens):
            best = fragments, preview
            low = middle + 1
        else:
            high = middle - 1
    _require(best is not None, "preview_budget_too_small")
    return _preview(index, scope, *best)


def read_source_range(
    index: SourceIndex,
    *,
    max_bytes: int,
    max_tokens: int,
    page_or_line_range: SourceRange | str | None = None,
    cursor: str | None = None,
) -> ToolPreview:
    _integer(max_bytes, "max_bytes", 1)
    _integer(max_tokens, "max_tokens", 1)
    scope = (
        SourceRange.parse(page_or_line_range) if page_or_line_range is not None else index.location
    )
    if cursor is not None:
        saved_scope, unit, offset = _decode_cursor(index, cursor)
        _require(page_or_line_range is None or saved_scope == scope, "cursor scope mismatch")
        scope = saved_scope
    else:
        unit, offset = scope.start, 0
    _require(
        scope.kind == index.location.kind
        and index.location.start <= scope.start <= scope.end <= index.location.end,
        "source range outside index",
    )
    fragments = []
    next_position = None
    while unit <= scope.end:
        part = index.units[unit - index.location.start]
        complete = _fragment(index, unit, offset, len(part))
        if len(part) - offset <= min(max_bytes, max_tokens) and _fits_preview(
            _render([*fragments, complete]), max_bytes, max_tokens
        ):
            fragments.append(complete)
            unit, offset = unit + 1, 0
            continue
        best = None
        low, high = offset + 1, min(len(part), offset + min(max_bytes, max_tokens))
        while low <= high:
            middle = (low + high) // 2
            fragment = _fragment(index, unit, offset, middle)
            if _fits_preview(_render([*fragments, fragment]), max_bytes, max_tokens):
                best = fragment
                low = middle + 1
            else:
                high = middle - 1
        if best is not None:
            fragments.append(best)
            offset = best.end_char
        _require(bool(fragments), "preview_budget_too_small")
        next_position = (unit, offset)
        break
    result = _preview(index, scope, fragments, _render(fragments))
    # A sequential cursor advances past this packet, not back to already-read pages.
    return replace(
        result, next_cursor=_cursor(index, scope, *next_position) if next_position else None
    )


@dataclass(frozen=True, kw_only=True)
class HistoryEntry(Contract):
    entry_id: str
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    priority: int = 0
    protected: bool = False
    confirmed_facts: tuple[str, ...] = ()
    source_ranges: tuple[EvidenceRange, ...] = ()
    pending_actions: tuple[str, ...] = ()
    authorization_scope: str | None = None
    original_content_hash: str | None = None
    is_summary: bool = False

    def __post_init__(self) -> None:
        super().__post_init__()
        _machine_id(self.entry_id, "history entry_id")
        _integer(self.priority, "priority")
        if self.original_content_hash is not None:
            _require(
                re.fullmatch(r"sha256:[0-9a-f]{64}", self.original_content_hash) is not None,
                "invalid original content hash",
            )


def history_messages(entries: Sequence[HistoryEntry]) -> tuple[dict[str, JSONValue], ...]:
    """Deterministic visible text. Host adapters retain their native tool protocol."""
    messages = []
    for entry in entries:
        metadata = {
            key: value
            for key, value in entry.to_dict().items()
            if key
            in {
                "confirmed_facts",
                "source_ranges",
                "pending_actions",
                "authorization_scope",
                "original_content_hash",
            }
            and value
        }
        content = entry.content + ("\n" + _json(metadata) if metadata else "")
        messages.append({"role": entry.role, "content": content})
    return tuple(messages)


def _history_hash(entries: Sequence[HistoryEntry], coverage: Mapping[str, JSONValue]) -> str:
    raw = json.dumps(
        {"entries": [entry.to_dict() for entry in entries], "coverage": dict(coverage)},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True, kw_only=True)
class HistorySnapshot(Contract):
    history_revision: int
    input_hash: str
    entries: tuple[HistoryEntry, ...]
    coverage: Mapping[str, JSONValue]

    def __post_init__(self) -> None:
        super().__post_init__()
        _integer(self.history_revision, "history_revision")
        _require(
            len({entry.entry_id for entry in self.entries}) == len(self.entries),
            "duplicate history entry_id",
        )
        _require(
            self.input_hash == _history_hash(self.entries, self.coverage),
            "history input_hash mismatch",
        )
        ContextPlan(
            context_window_tokens=2,
            output_reserve_tokens=1,
            safety_margin_tokens=0,
            request_bytes_limit=1,
            history_revision=self.history_revision,
            selected_ranges=(),
            omitted_ranges=(),
            coverage=self.coverage,
        )


def make_history_snapshot(
    entries: Sequence[HistoryEntry],
    *,
    history_revision: int,
    coverage: Mapping[str, JSONValue] | None = None,
) -> HistorySnapshot:
    evidence_coverage = coverage or {}
    return HistorySnapshot(
        history_revision=history_revision,
        input_hash=_history_hash(entries, evidence_coverage),
        entries=tuple(entries),
        coverage=evidence_coverage,
    )


@dataclass(frozen=True, kw_only=True)
class CompactionPolicy(Contract):
    shrink_preview_ratio: float = 0.70
    compact_ratio: float = 0.85
    target_ratio: float = 0.55
    preview_tokens: int = 512

    def __post_init__(self) -> None:
        super().__post_init__()
        _require(
            0 < self.target_ratio < self.shrink_preview_ratio < self.compact_ratio < 1,
            "invalid compaction ratios",
        )
        _integer(self.preview_tokens, "preview_tokens", 1)


@dataclass(frozen=True, kw_only=True)
class CompactionResult(Contract):
    history_revision: int
    input_hash: str
    entries: tuple[HistoryEntry, ...]
    plan: ContextPlan
    measurement: PayloadMeasurement
    original_estimated_tokens: int
    actions: tuple[Literal["shrink_previews", "compact_history"], ...]
    target_met: bool

    def __post_init__(self) -> None:
        super().__post_init__()
        _integer(self.history_revision, "history_revision")
        _integer(self.original_estimated_tokens, "original_estimated_tokens")
        _require(
            self.plan.history_revision == self.history_revision, "compaction revision mismatch"
        )

    @property
    def needs_pagination(self) -> bool:
        return not self.measurement.admitted

    @property
    def coverage(self) -> Mapping[str, JSONValue]:
        return self.plan.coverage


def _mandatory(entry: HistoryEntry) -> bool:
    return (
        entry.role in {"system", "user"}
        or entry.protected
        or bool(entry.authorization_scope)
        or bool(entry.pending_actions)
    )


def _shorten(entry: HistoryEntry, cap: int) -> HistoryEntry:
    if content_tokens(entry.content) <= cap:
        return entry
    try:
        clipped = truncate_tool_output(
            entry.content,
            cap,
            cap,
            "history:" + entry.entry_id,
            SourceRange(kind="line", start=1, end=len(entry.content.splitlines()) or 1),
        ).preview
    except ValueError:
        clipped = ""
    return replace(
        entry,
        content=clipped,
        original_content_hash=entry.original_content_hash
        or "sha256:" + hashlib.sha256(entry.content.encode()).hexdigest(),
    )


def _payload(
    entries: Sequence[HistoryEntry], template: Mapping[str, JSONValue] | None
) -> dict[str, JSONValue]:
    _require(
        template is None or "messages" not in template, "payload_template must not contain messages"
    )
    return dict(template or {}) | {"messages": history_messages(entries)}


def _unique_ranges(entries: Sequence[HistoryEntry]) -> tuple[EvidenceRange, ...]:
    return tuple(dict.fromkeys(location for entry in entries for location in entry.source_ranges))


def compact_history(
    snapshot: HistorySnapshot,
    *,
    limits: ContextLimits,
    policy: CompactionPolicy = CompactionPolicy(),
    payload_template: Mapping[str, JSONValue] | None = None,
    ensure_ascii: bool = False,
) -> CompactionResult:
    """Preserve all user/system/protected/scope/pending entries verbatim.

    Facts are host-confirmed structured fields, never inferred from old prose.
    Raw history remains in its owner store; hashes/IDs refer back to that history.
    If mandatory text/anchors cannot fit, return an explicit pagination decision.
    """
    snapshot = HistorySnapshot.from_dict(snapshot.to_dict())
    original = snapshot.entries
    capacity = (
        limits.context_window_tokens - limits.output_reserve_tokens - limits.safety_margin_tokens
    )
    empty_plan = ContextPlan(
        **limits.to_dict(),
        history_revision=snapshot.history_revision,
        selected_ranges=(),
        omitted_ranges=(),
        coverage=snapshot.coverage,
    )

    def measure(entries):
        messages = history_messages(entries)
        return measure_context(
            messages, _payload(entries, payload_template), empty_plan, ensure_ascii=ensure_ascii
        )

    original_tokens = measure(original).estimated_tokens
    original_ratio = original_tokens / capacity
    candidate = original
    actions = []
    if original_ratio >= policy.shrink_preview_ratio:
        shrunk = list(original)
        for index in sorted(range(len(original)), key=lambda i: (original[i].priority, i)):
            entry = original[index]
            if entry.role == "tool" and not _mandatory(entry):
                shrunk[index] = _shorten(entry, policy.preview_tokens)
        candidate = tuple(shrunk)
        if candidate != original:
            actions.append("shrink_previews")
    if original_ratio >= policy.compact_ratio:
        optional = [entry for entry in original if not _mandatory(entry)]
        if optional:
            summary_id = "summary-" + snapshot.input_hash.removeprefix("sha256:")[:24]
            _require(
                summary_id not in {entry.entry_id for entry in original}, "summary id collision"
            )
            summary = HistoryEntry(
                entry_id=summary_id,
                role="assistant",
                is_summary=True,
                content="确定性历史索引；未确认内容不作为事实。\n"
                + _json(
                    {
                        "history_refs": [
                            {
                                "entry_id": entry.entry_id,
                                "content_hash": entry.original_content_hash
                                or "sha256:" + hashlib.sha256(entry.content.encode()).hexdigest(),
                            }
                            for entry in optional
                        ]
                    }
                ),
                confirmed_facts=tuple(
                    dict.fromkeys(fact for entry in optional for fact in entry.confirmed_facts)
                ),
                source_ranges=_unique_ranges(optional),
            )

            def compose(selected):
                result, inserted = [], False
                for entry in original:
                    if _mandatory(entry):
                        result.append(entry)
                    else:
                        if not inserted:
                            result.append(summary)
                            inserted = True
                        if entry.entry_id in selected:
                            result.append(selected[entry.entry_id])
                return tuple(result)

            selected = {}
            target = math.floor(capacity * policy.target_ratio)
            positions = {entry.entry_id: index for index, entry in enumerate(original)}
            fill_candidates = (
                sorted(
                    optional,
                    key=lambda entry: (entry.priority, positions[entry.entry_id]),
                    reverse=True,
                )
                if measure(compose({})).estimated_tokens < target
                else ()
            )
            for entry in fill_candidates:
                retained = replace(entry, confirmed_facts=(), source_ranges=())
                proposed = selected | {entry.entry_id: retained}
                if measure(compose(proposed)).estimated_tokens <= target:
                    selected = proposed
                    continue
                low, high, best = 1, min(len(entry.content.encode()), target), None
                while low <= high:
                    middle = (low + high) // 2
                    shortened = _shorten(retained, middle)
                    proposed = selected | {entry.entry_id: shortened}
                    if measure(compose(proposed)).estimated_tokens <= target:
                        best = shortened
                        low = middle + 1
                    else:
                        high = middle - 1
                if best is not None and best.content:
                    selected[entry.entry_id] = best
            candidate = compose(selected)
            actions.append("compact_history")
    original_by_id = {entry.entry_id: entry for entry in original}
    visible = tuple(
        location
        for entry in candidate
        if not entry.is_summary
        and entry.content
        and entry.entry_id in original_by_id
        and original_by_id[entry.entry_id].original_content_hash is None
        and original_by_id[entry.entry_id].content == entry.content
        for location in original_by_id[entry.entry_id].source_ranges
    )
    all_ranges = _unique_ranges(original)
    plan = replace(
        empty_plan,
        selected_ranges=tuple(dict.fromkeys(visible)),
        omitted_ranges=tuple(location for location in all_ranges if location not in visible),
    )
    measurement = measure(candidate)
    target_met = (
        "compact_history" not in actions
        or abs(measurement.estimated_tokens / capacity - policy.target_ratio) <= 0.05
    )
    return CompactionResult(
        history_revision=snapshot.history_revision,
        input_hash=snapshot.input_hash,
        entries=candidate,
        plan=plan,
        measurement=measurement,
        original_estimated_tokens=original_tokens,
        actions=tuple(actions),
        target_met=target_met,
    )


def install_compaction(
    current: HistorySnapshot, result: CompactionResult
) -> HistorySnapshot | None:
    """Pure CAS decision. The host must atomically persist this revision/hash check."""
    if (
        current.history_revision != result.history_revision
        or current.input_hash != result.input_hash
    ):
        return None
    if not result.measurement.admitted:
        return None
    _require(current.coverage == result.coverage, "compaction cannot change evidence coverage")
    by_id = {entry.entry_id: entry for entry in result.entries}
    _require(
        all(by_id.get(entry.entry_id) == entry for entry in current.entries if _mandatory(entry)),
        "protected history changed",
    )
    _require(
        set(_unique_ranges(current.entries)) <= set(_unique_ranges(result.entries)),
        "citation anchor lost",
    )
    old_facts = {fact for entry in current.entries for fact in entry.confirmed_facts}
    _require(
        old_facts <= {fact for entry in result.entries for fact in entry.confirmed_facts},
        "confirmed fact lost",
    )
    if result.entries == current.entries:
        return current
    return make_history_snapshot(
        result.entries, history_revision=current.history_revision + 1, coverage=current.coverage
    )


@dataclass(frozen=True, kw_only=True)
class VerifiedExcerpt(Contract):
    """Host-attested evidence; actual source verification is the adapter's duty."""

    location: EvidenceRange
    text: str
    verified: Literal[True] = True


@dataclass(frozen=True, kw_only=True)
class RevisionContext(Contract):
    payload: Mapping[str, JSONValue]
    plan: ContextPlan
    measurement: PayloadMeasurement
    original_draft_hash: str

    @property
    def needs_pagination(self) -> bool:
        return not self.measurement.admitted


def prepare_revision_context(
    *,
    draft: SourceIndex,
    section_range: SourceRange | str,
    verified_evidence: Sequence[VerifiedExcerpt],
    draft_outline: str,
    constraints: Sequence[str],
    system_instructions: str,
    latest_goal: str,
    authorization_scope: str,
    limits: ContextLimits,
    history_revision: int,
    coverage: Mapping[str, JSONValue],
    payload_template: Mapping[str, JSONValue] | None = None,
    ensure_ascii: bool = False,
) -> RevisionContext:
    section = SourceRange.parse(section_range)
    _require(
        section.kind == draft.location.kind
        and draft.location.start <= section.start <= section.end <= draft.location.end,
        "revision section outside draft",
    )
    fragments = [
        _fragment(draft, unit, 0, len(draft.units[unit - draft.location.start]))
        for unit in range(section.start, section.end + 1)
    ]
    details = {
        "latest_goal": latest_goal,
        "authorization_scope": authorization_scope,
        "current_section": "".join(fragment.text for fragment in fragments),
        "verified_evidence": [excerpt.to_dict() for excerpt in verified_evidence],
        "full_draft_ref": {
            "source_ref": draft.source_ref,
            "range_spec": draft.location.spec,
            "content_hash": draft.content_hash,
        },
        "draft_outline": draft_outline,
        "constraints": list(constraints),
    }
    _require(
        payload_template is None or "messages" not in payload_template,
        "payload_template must not contain messages",
    )
    messages = (
        {"role": "system", "content": system_instructions},
        {"role": "user", "content": _json(details)},
    )
    payload = dict(payload_template or {}) | {"messages": messages}
    selected = tuple(fragment.location for fragment in fragments) + tuple(
        excerpt.location for excerpt in verified_evidence
    )
    omitted = tuple(
        _fragment(draft, unit, 0, len(draft.units[unit - draft.location.start])).location
        for unit in range(draft.location.start, draft.location.end + 1)
        if unit < section.start or unit > section.end
    )
    plan = ContextPlan(
        **limits.to_dict(),
        history_revision=history_revision,
        selected_ranges=selected,
        omitted_ranges=omitted,
        coverage=coverage,
    )
    return RevisionContext(
        payload=payload,
        plan=plan,
        measurement=measure_context(messages, payload, plan, ensure_ascii=ensure_ascii),
        original_draft_hash=draft.content_hash,
    )
