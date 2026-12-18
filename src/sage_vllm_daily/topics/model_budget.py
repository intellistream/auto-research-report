"""Per-query attempts and opt-in stage routing on the caller's transport."""

import json
import os
import time
from copy import deepcopy
from dataclasses import dataclass, replace

from sage_vllm_daily.agents.harness import (
    BudgetExceeded,
    HarnessError,
    LLMClient,
    ModelRequestError,
    ModelTransportError,
)
from sage_vllm_daily.agents.tools import untrusted_source

READING_STAGE_TOKENS = 320000


@dataclass(frozen=True)
class ResearchContextOptions:
    """Opt-in input admission, independent of output and wallet reservations.

    The default byte envelope retains Item 153's research envelope. Hosts with
    smaller HTTP limits must pass their own limit; a token window is not bytes.
    No optional core import occurs in legacy mode.
    """

    mode: str | None = None
    request_bytes_limit: int = 1024 * 1024
    context_window_tokens: int = 128000
    safety_margin_tokens: int = 1024

    def __post_init__(self):
        mode = (
            os.environ.get("SAGE_RESEARCH_CONTEXT_MODE", "legacy")
            if self.mode is None
            else self.mode
        )
        if type(mode) is not str or mode not in {"legacy", "core"}:
            raise ValueError("research_context_mode must be legacy or core")
        object.__setattr__(self, "mode", mode)
        for name in ("request_bytes_limit", "context_window_tokens", "safety_margin_tokens"):
            value = getattr(self, name)
            if type(value) is not int or value < (0 if name == "safety_margin_tokens" else 1):
                raise ValueError("Invalid research context limit")


class ModelRequestRejected(ModelRequestError):
    """Trusted local refusal; contains neither draft text nor provider secrets."""

    usage_state = "none"
    retry_safe = False

    def __init__(self, reason):
        self.reason = reason
        super().__init__(
            {
                "exception_type": "ModelRequestRejected",
                "message": "local model request rejected",
                "phase": "request_validation",
                "send_started": False,
                "body_started": False,
                "frames": [],
            }
        )


def _research_wire(client, role, messages, budget, kwargs):
    """Mirror LLMClient's fixed inline protocol, using its actual JSON encoder.

    Differential tests pin provider controls and stage routing to LLMClient.
    Unknown clients/options fail closed instead of guessing their wire format.
    Nothing here calls before_llm, a reservation hook, or a send operation.
    """
    while isinstance(client, CountedModel):
        client = client.client
    if type(client) is not LLMClient or set(kwargs) - {
        "tools",
        "require_json",
        "retry_rate_limit",
        "deadline",
        "research_stage",
        "retry_transport",
    }:
        raise ModelRequestRejected("unsupported_context_transport")
    settings = client.roles[role]
    config = client.config
    stage = kwargs.get("research_stage")
    if stage is not None:
        config = client.research_stage_policy.model_config(config, stage)
    payload = {
        "model": config.model if stage else settings.model or config.model,
        "messages": messages,
        "max_tokens": min(
            config.max_tokens if stage else settings.max_tokens or config.max_tokens,
            budget.max_tokens - budget.tokens,
        ),
        "temperature": settings.temperature,
        "top_p": settings.top_p,
        "stream": False,
    }
    if config.provider == "gennova_9470":
        payload["max_tokens"] = min(payload["max_tokens"], 8192)
        del payload["top_p"]
    if client.config.provider == "longcat":
        payload["thinking"] = {"type": "enabled" if client.config.thinking else "disabled"}
        payload["temperature"] = 1.0 if client.config.thinking else 0.7
    elif client._opencode_session:
        if config.model.startswith("kimi-"):
            payload["reasoning_effort"] = config.reasoning_effort or "high"
            del payload["temperature"], payload["top_p"]
        else:
            payload["reasoning_effort"] = (
                config.reasoning_effort if stage else "high" if config.thinking else "none"
            )
    else:
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    if kwargs.get("tools"):
        payload.update(tools=kwargs["tools"], tool_choice="auto")
    elif settings.json_object and client.config.provider not in {"longcat", "gennova_9470"}:
        payload["response_format"] = {"type": "json_object"}
    request = client._client.build_request("POST", "https://context.invalid", json=payload)
    wire = request.content
    if json.loads(wire) != payload:
        raise ModelRequestRejected("unsupported_context_transport")
    return payload, wire


def _repair_targets(payload):
    """Return validated local targets, or None to prohibit every omission.

    Ambiguity in ANY row dominates all other located issues. Source locators
    must resolve to one evidence row and every chapter citing that source;
    booleans, stale indexes, unknown IDs and malformed containers are not hints.
    """

    def require(condition):
        if not condition:
            raise ValueError("ambiguous repair locator")

    try:
        draft = payload.get("previousDraft")
        review = payload.get("review")
        review = {} if review is None else review
        require(type(draft) is dict and type(review) is dict)
        sections, readings = draft.get("sections", []), payload.get("readings", [])
        require(type(sections) is list and type(readings) is list)
        evidence_counts = {}
        for reading in readings:
            identity = reading["sourceId"]
            require(type(identity) is str and bool(identity.strip()))
            evidence_counts[identity] = evidence_counts.get(identity, 0) + 1

        def checked_sources(value):
            require(type(value) is list)
            require(all(type(identity) is str and bool(identity.strip()) for identity in value))
            require(len(set(value)) == len(value))
            require(all(evidence_counts.get(identity) == 1 for identity in value))
            return set(value)

        source_sections = {}
        section_sources = []
        for index, section in enumerate(sections):
            refs = checked_sources(section["sourceIds"])
            require(bool(refs))
            section_sources.append(refs)
            for identity in refs:
                source_sections.setdefault(identity, set()).add(index)

        rows = []
        for container, key, assessment in (
            (payload, "bindingWarnings", False),
            (draft, "needsReview", False),
            (review, "issues", False),
            (review, "questionAssessments", True),
            (review, "requirementAssessments", True),
        ):
            entries = container.get(key, [])
            require(type(entries) is list)
            rows.extend((row, assessment) for row in entries)

        targets, source_ids = set(), set()
        for row, assessment in rows:
            require(type(row) is dict)
            indexes = row.get("sectionIndexes", [])
            require(type(indexes) is list)
            require(all(type(index) is int and 0 <= index < len(sections) for index in indexes))
            require(len(set(indexes)) == len(indexes))
            refs = checked_sources(row.get("sourceIds", []))
            require(all(identity in source_sections for identity in refs))
            if assessment and row.get("verdict") == "supported":
                continue
            located = set(indexes)
            for identity in refs:
                located.update(source_sections[identity])
            if not assessment and "path" in row:
                # Path-only binding warnings are legitimate local locators, but
                # stale/malformed paths cannot be rescued by another good row.
                path = row["path"]
                require(type(path) is str and bool(path))
                parts, value = path.split("."), draft
                for part in parts:
                    if isinstance(value, dict):
                        value = value[part]
                    else:
                        require(type(value) is list and part.isascii() and part.isdecimal())
                        value = value[int(part)]
                if len(parts) >= 2 and parts[0] == "sections":
                    located.add(int(parts[1]))
            require(bool(located))
            targets.update(located)
            source_ids.update(refs)
            for index in located:
                source_ids.update(section_sources[index])
        return targets, source_ids
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return None, set()


def _context_packet(payload, core, cap):
    """Preview only background; exact target evidence and pending items survive.

    Preview offsets/hashes describe the serialized payload field, never pretend
    to be new offsets or verification receipts about the original source file.
    The complete caller-owned draft/readings remain untouched for validation.
    """
    packet = deepcopy(payload)
    targets, source_ids = _repair_targets(payload)
    if targets is None:
        return packet
    draft = packet.get("previousDraft") or {}
    previews = []

    def preview(value, path):
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        result = core.truncate_tool_output(text, cap, cap, f"context:{path}", "lines:1")
        previews.append(path)
        return {"contextPreview": result.to_dict(), "offsetScope": "serialized_payload_field"}

    outline = [
        {"path": f"sections.{index}", "title": section["title"], "sourceIds": section["sourceIds"]}
        for index, section in enumerate(draft.get("sections", []))
    ]
    # Without an explicit section target, retain the entire draft and evidence.
    # An ambiguous review must be refused if the remaining background cannot fit.
    if targets:
        for index, section in enumerate(draft.get("sections", [])):
            if index not in targets:
                section["paragraphs"] = preview(
                    section["paragraphs"], f"previousDraft.sections.{index}.paragraphs"
                )
        for index, reading in enumerate(packet.get("readings", [])):
            if reading["sourceId"] not in source_ids:
                packet["readings"][index] = {
                    "sourceId": reading["sourceId"],
                    "readDepth": reading["readDepth"],
                    "relevance": reading["relevance"],
                    "limitations": reading.get("limitations", []),
                    "evidenceOmitted": True,
                    **preview(reading, f"readings.{index}"),
                }
    if packet.get("prAnalysis"):
        packet["prAnalysis"] = preview(packet["prAnalysis"], "prAnalysis")
    packet["contextPacket"] = {
        "draftOutline": outline,
        "previewFields": previews,
        "boundary": "Background previews are incomplete data, not evidence for quantitative claims. "
        "Use only unchanged target excerpts and their complete sentence conditions; "
        "preserve pending issues, withdrawn claims and limited evidence boundaries.",
    }
    return packet


class ResearchContextModel:
    """One pre-send adapter for synthesis/revision/local repair, with no paid loop."""

    def __init__(self, client, payload, label, options):
        self.client, self.payload, self.label, self.options = client, payload, label, options
        self.measurements = []
        self._unknown = None
        try:
            from research_agent_core import context
        except ImportError:
            raise ModelRequestRejected("research_context_core_unavailable") from None
        self.core = context

    def __getattr__(self, name):
        return getattr(self.client, name)

    def _measure(self, role, messages, budget, kwargs):
        payload, wire = _research_wire(self.client, role, messages, budget, kwargs)
        plan = self.core.ContextPlan(
            context_window_tokens=self.options.context_window_tokens,
            output_reserve_tokens=payload["max_tokens"],
            safety_margin_tokens=self.options.safety_margin_tokens,
            request_bytes_limit=self.options.request_bytes_limit,
            history_revision=0,
            selected_ranges=(),
            omitted_ranges=(),
            coverage={},
        )
        # The shared strict protocol does not accept vendor transport controls.
        # Expand their complete inline JSON as instructions for conservative
        # token accounting, while checking the ACTUAL HTTPX body byte length.
        controls = {
            key: value
            for key, value in payload.items()
            if key
            not in {"model", "messages", "max_tokens", "temperature", "top_p", "stream", "tools"}
        }
        normalized = {key: value for key, value in payload.items() if key not in controls}
        if controls:
            normalized["instructions"] = json.dumps(controls, ensure_ascii=False)
        measured = self.core.measure_context(messages, normalized, plan)
        return replace(
            measured,
            serialized_utf8_bytes=len(wire),
            fits_bytes=len(wire) <= self.options.request_bytes_limit,
        )

    def _preflight(self, role, messages, budget, kwargs):
        try:
            measured = self._measure(role, messages, budget, kwargs)
            if measured.admitted:
                self.measurements.append(measured)
                return messages
            if self.payload.get("previousDraft") is not None:
                if _repair_targets(self.payload)[0] is None:
                    raise ModelRequestRejected(measured.error_code)
                for cap in (4096, 2048, 1024, 512):
                    packet = _context_packet(self.payload, self.core, cap)
                    prepared = deepcopy(messages)
                    prepared[1]["content"] = untrusted_source(
                        untrusted_source(json.dumps(packet, ensure_ascii=False), self.label),
                        budget.card_id,
                    )
                    measured = self._measure(role, prepared, budget, kwargs)
                    if measured.admitted:
                        self.measurements.append(measured)
                        return prepared
            raise ModelRequestRejected(measured.error_code)
        except ModelRequestRejected:
            raise
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            raise ModelRequestRejected("unsupported_research_context") from None

    def complete(self, role, messages, budget, **kwargs):
        if self._unknown is not None:
            raise self._unknown
        try:
            if isinstance(self.client, CountedModel):
                return self.client.complete(
                    role, messages, budget, _research_context_preflight=self._preflight, **kwargs
                )
            prepared = self._preflight(role, messages, budget, kwargs)
            return self.client.complete(role, prepared, budget, **kwargs)
        except ModelTransportError as error:
            if (getattr(error, "delivery_state", None) or {}).get(
                "stage"
            ) == "sent_unknown" or not error.retry_safe:
                self._unknown = error
            raise


def research_context_model(client, payload, label, options):
    return (
        client
        if options.mode == "legacy"
        else ResearchContextModel(client, payload, label, options)
    )


def transport_retry_reserve(messages, max_output_tokens, *, attempts=1):
    """Estimate admission for the remaining sends, never report it as measured usage.

    Ordinary prose is estimated at four ASCII characters or one Unicode
    character per token, plus framing. A definitely unsent failure consumes no
    response reservation: admission needs one send, not two full payloads.
    """
    serialized = json.dumps(messages, ensure_ascii=False)
    ascii_chars = sum(character.isascii() for character in serialized)
    unicode_chars = len(serialized) - ascii_chars
    estimated_input = (ascii_chars + 3) // 4 + unicode_chars + 1024
    return attempts * (estimated_input + max_output_tokens)


class ModelAttemptLimit(HarnessError):
    pass


def research_stage(card_id):
    if card_id in {
        "topic-research-synthesis",
        "topic-research-revision",
        "topic-research-local-repair",
    }:
        return "synthesis"
    if card_id == "topic-research-review":
        return "review"
    if card_id.startswith("topic-evidence-reading"):
        return "reading"
    return "planning"


class CountedModel:
    def __init__(self, client, deadline, progress=None, *, max_attempts=None):
        self.client = client
        self.deadline = deadline
        self.progress = progress
        self.stage_policy = getattr(client, "research_stage_policy", None)
        if max_attempts is None:
            max_attempts = (
                client.max_attempts
                if isinstance(client, CountedModel)
                else self.stage_policy.max_attempts
                if self.stage_policy
                else 10
            )
        if type(max_attempts) is not int or not 1 <= max_attempts <= 64:
            raise ValueError("Topic model attempt limit must be between 1 and 64")
        self.max_attempts = max_attempts
        if (
            self.stage_policy
            and max_attempts
            < self.stage_policy.reading_reserve
            + self.stage_policy.synthesis_reserve
            + self.stage_policy.review_reserve
        ):
            raise ValueError("Topic attempt budget cannot cover final-stage reserves")
        self.attempts = []
        self.blocked = False
        self.stop_reason = None
        self.trace_started = len(getattr(getattr(client, "trace", None), "records", []))

    def __getattr__(self, name):
        return getattr(self.client, name)

    def complete(self, role, messages, budget, *, retry_transport=True, **kwargs):
        for attempt in range(2):
            try:
                return self._complete(role, messages, budget, **kwargs)
            except ModelTransportError as error:
                if (
                    kwargs.get("_research_context_preflight")
                    and (getattr(error, "delivery_state", None) or {}).get("stage")
                    == "sent_unknown"
                ):
                    raise
                delay = 0.25
                output = (
                    self.stage_policy.route(research_stage(budget.card_id)).max_tokens
                    if self.stage_policy
                    else self.client.config.max_tokens
                )
                # Only failures known to be safe can reach a second send.
                reserve = transport_retry_reserve(messages, output)
                remaining = min(budget.remaining_seconds, self.deadline.remaining)
                if kwargs.get("deadline") is not None:
                    remaining = min(remaining, kwargs["deadline"] - time.monotonic())
                if (
                    attempt
                    or not error.retry_safe
                    or not retry_transport
                    or remaining <= delay + 1
                    or budget.max_tokens - budget.tokens < reserve
                    or len(self.attempts) >= self.max_attempts
                ):
                    raise
                time.sleep(delay)

    def _complete(self, role, messages, budget, **kwargs):
        context_preflight = kwargs.pop("_research_context_preflight", None)
        if self.progress:
            self.progress()
        self.deadline.check()
        if self.blocked or len(self.attempts) >= self.max_attempts:
            self.blocked = True
            self.stop_reason = self.stop_reason or "model_call_limit"
            raise ModelAttemptLimit("Topic model attempt limit reached")
        stage = research_stage(budget.card_id)
        budget.preserve_completed = True
        if self.stage_policy:
            reserved = {
                "reading": self.stage_policy.reading_reserve,
                "synthesis": self.stage_policy.synthesis_reserve,
                "review": self.stage_policy.review_reserve,
            }
            remaining_reserve = sum(
                max(0, count - sum(row.get("researchStage") == name for row in self.attempts))
                for name, count in reserved.items()
                if name != stage
            )
            if len(self.attempts) >= self.max_attempts - remaining_reserve:
                raise ModelAttemptLimit("Topic calls reserved for final synthesis and review")
        # Role-specific prompts are independent; their model must stay approved.
        settings = self.client.roles[role]
        if settings.model not in (None, self.client.config.model):
            raise HarnessError("Topic roles must use the caller's configured model")
        if self.stage_policy:
            route = self.stage_policy.route(stage)
            # The opted-in policy supplies larger stage limits, still bounded by
            # the shared deadline. A partially used Budget keeps its consumption.
            child = getattr(budget, "stage", None) is not None
            budget.check()
            budget.max_seconds = (
                min(budget.max_seconds, route.timeout_seconds) if child else route.timeout_seconds
            )
            stage_tokens = (
                max(route.stage_tokens, READING_STAGE_TOKENS)
                if stage == "reading"
                else route.stage_tokens
            )
            budget.max_tokens = (
                min(budget.max_tokens, stage_tokens, budget.token_share) if child else stage_tokens
            )
            kwargs["research_stage"] = stage
        budget.max_seconds = min(
            budget.max_seconds, budget.used["seconds"] + self.deadline.remaining
        )
        parent = getattr(budget, "stage", None)
        if parent is not None:
            budget.max_seconds = min(
                budget.max_seconds, budget.used["seconds"] + parent.remaining_seconds
            )
            budget.max_tokens = min(
                budget.max_tokens, budget.tokens + max(0, parent.max_tokens - parent.tokens)
            )
        if context_preflight is not None:
            messages = context_preflight(role, messages, budget, kwargs)
        budget.before_llm()
        record = {"stage": budget.card_id, "role": role, "status": "failed", "researchStage": stage}
        self.attempts.append(record)
        try:
            # LLMClient's internal 429 retry would otherwise evade this counter.
            kwargs["retry_rate_limit"] = False
            request_deadline = min(
                self.deadline.expires, time.monotonic() + budget.remaining_seconds
            )
            if kwargs.get("deadline") is not None:
                request_deadline = min(request_deadline, kwargs["deadline"])
            kwargs["deadline"] = request_deadline
            if isinstance(self.client, CountedModel):
                # Job and query wrappers share one transport retry allowance.
                kwargs["retry_transport"] = False
                if context_preflight is not None:
                    kwargs["_research_context_preflight"] = context_preflight
            result = self.client.complete(role, messages, budget, **kwargs)
            record["status"] = "complete"
            return result
        except BudgetExceeded as error:
            # A card's tokens/timeout do not exhaust this query's attempts or
            # deadline. Retain the local failure and let later stages proceed.
            record.update(status="budget_exhausted", resource=error.resource)
            raise
        except ModelRequestError:
            record.update(status="request_rejected")
            raise
        except ModelTransportError as error:
            record.update(status=error.code, usage_unknown=True)
            raise
        finally:
            if self.progress:
                self.progress()
            self.deadline.check()
