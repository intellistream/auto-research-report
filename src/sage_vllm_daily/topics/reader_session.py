"""Single-action research reading; the caller owns every feedback edge.

No method drives a model/tool loop. Each HTTP attempt and each tool execution
returns control to the SAGE graph, sharing the existing evidence guards.
"""

import json
from copy import deepcopy
from time import monotonic, sleep
from typing import Literal

import httpx
from pydantic import ValidationError

from sage_vllm_daily.agents.harness import (
    AgentHarness,
    BudgetExceeded,
    HarnessError,
    ModelRateLimited,
    StepLimitExceeded,
    _hash,
    _json,
    _ToolsUnsupported,
    safe_validation_details,
)
from sage_vllm_daily.agents.tools import ToolError, untrusted_source
from sage_vllm_daily.config import research_review_model

from .research_agent import (
    AGENT_VERSION,
    MAX_READER_ATTEMPTS,
    READER_PROMPT,
    READER_REVIEW_PROMPT,
    READER_REVISION_PROMPT,
    EvidenceReader,
    ReaderReview,
    ResearchRevision,
    ResearchSynthesis,
    evidence_text,
)
from .verification import CitationError, ResearchDeadline, failure_diagnostic

ReaderAction = Literal[
    "prepare_reader_attempt",
    "draft_research",
    "read_evidence",
    "validate_research",
    "review_research",
    "route_research",
    "revise_research",
    "wait_model",
    "finish_research",
]
MAX_DRAFT_STEPS = 5
MAX_RATE_LIMIT_RETRIES = 2
_JSON_TOOLS = (
    '\nTo request a tool return only {"tool": "registered_name", "args": {...}}. '
    'Otherwise return the final JSON. If final JSON has a "tool" field, wrap it '
    'as {"final": {...}}. Available tools: '
)
_ERRORS = (HarnessError, CitationError, ValueError, httpx.HTTPError, ResearchDeadline, ToolError)


class ReaderSession:
    """One bounded reader session, advanced only by ``step(action)``.

    ``finish_research`` is the terminal action. It publishes an accepted draft
    and sets ``done``; repeated finish calls are harmless. A rejected draft
    stays private. The caller must not close the borrowed model transport.
    """

    def __init__(self, query, coverage, sources, model, deadline, progress=None):
        self.query, self.coverage = query, coverage
        self.sources = list(sources)
        self.model, self.deadline, self.progress = model, deadline, progress
        self.next_action: ReaderAction = "prepare_reader_attempt"
        self.done = False
        self.result = {}
        self.receipt = {
            "version": AGENT_VERSION,
            "status": "unavailable",
            "attempts": [],
            "readSourceIds": [],
            "reads": [],
            "evidenceScope": "captured-author-descriptions-and-abstracts",
        }
        self._payload = {
            "query": query,
            "coverage": coverage,
            "sourceCatalog": [
                {key: source[key] for key in ("id", "title", "evidenceLevel")}
                | {"preview": source["summary"][:400]}
                | {
                    "period": source.get("period"),
                    "publishedAt": source.get("publishedAt"),
                    "accessLevel": source.get("readingCard", {}).get(
                        "accessLevel", "abstract_or_author_description"
                    ),
                }
                for source in self.sources
            ],
        }
        self._harness = AgentHarness(model, max_retries=0) if model is not None else None
        self._reviewer = self._review_harness = None
        self._reader = None
        self._reads, self._read_ids = [], set()
        self._reader_read_offset = 0
        self._record = None
        self._draft = self._response = self._review = None
        self._validated = self._approved = self._fatal = False
        self._continuation = None
        self._budget = None
        self._messages = []
        self._pending_calls = []
        self._response_kind = "draft"
        self._draft_steps = 0
        self._native = False
        self._review_budget = self._review_messages = None
        self._revision_active = False
        self._rate_limit_retries = 0
        self._retry_action = self._wait_budget = self._rate_limit_record = None
        self._wait_until = 0.0

    def step(self, action: ReaderAction) -> ReaderAction:
        if action != self.next_action:
            raise ValueError("Reader action does not match the pending action")
        method = getattr(self, "_" + action, None)
        if action not in ReaderAction.__args__ or method is None:
            raise ValueError("Unknown reader action")
        try:
            if action not in {"route_research", "finish_research"}:
                self.deadline.check()
            following = method()
        except ModelRateLimited as error:
            following = self._rate_limited(error, action)
        except _ERRORS as error:
            self._fail(error, action)
            following = "route_research"
        finally:
            self._sync_reads()
        self.next_action = following
        return following

    def abort(self, reason):
        """Stop without publishing; keep already completed evidence receipts."""
        self._fatal, self._approved = True, False
        self.result = {}
        safe_reason = str(reason)[:120]
        if self.model is not None:
            safe_reason = self.model.trace.clean(safe_reason)
        self.receipt["stopReason"] = safe_reason
        if self._retry_action is not None:
            self._rate_limit_record["status"] = "aborted"
        if self.receipt["status"] == "approved":
            self.receipt["status"] = "unavailable"
        self._sync_reads()
        self.next_action = "finish_research"
        return self.next_action

    def _begin_attempt(self):
        self._record = {"attempt": len(self.receipt["attempts"]) + 1, "status": "unavailable"}
        self.receipt["attempts"].append(self._record)
        self._review = None
        self._validated = False
        self._continuation = None
        self._review_budget = self._review_messages = None
        self._revision_active = False
        if self.progress:
            self.progress("synthesizing")

    def _prepare_reader_attempt(self):
        if not self.sources or self.model is None:
            if not self.sources:
                self.receipt["status"] = "insufficient_evidence"
            return "finish_research"
        if len(self.receipt["attempts"]) >= MAX_READER_ATTEMPTS:
            return "finish_research"
        if self._reviewer is None:
            reviewer_model = research_review_model(self.model.config)
            self._reviewer = self.model.with_role_model("review", reviewer_model)
            self._review_harness = AgentHarness(self._reviewer, max_retries=0)
            self.receipt["reviewModel"] = reviewer_model
        self._begin_attempt()
        self._reader = EvidenceReader(self.sources)
        self._reader_read_offset = 0
        self._draft_steps = 0
        self._pending_calls = []
        self._budget = self.deadline.budget("research-reader", 85, 100000)
        self._messages = self._harness._messages(
            READER_PROMPT,
            untrusted_source(json.dumps(self._payload, ensure_ascii=False), "research-task"),
            ResearchSynthesis,
            self._budget,
        )
        self._native = self.model.config.supports_native_tools
        if not self._native:
            self._json_tools()
        return "draft_research"

    def _json_tools(self):
        self._messages[0]["content"] += _JSON_TOOLS + json.dumps(
            self._reader.tools.definitions(), ensure_ascii=False
        )

    def _draft_research(self):
        if self._draft_steps >= MAX_DRAFT_STEPS:
            self.model.trace.record(
                kind="guard",
                role="research",
                card_id=self._budget.card_id,
                round=self._budget.round,
                request_hash=_hash(self._messages),
                tool=None,
                args=None,
                tokens=0,
                elapsed_seconds=0,
                model=None,
                status="step_limit",
            )
            raise StepLimitExceeded("Research reader exhausted its model steps")
        self._draft_steps += 1
        try:
            response = self.model.complete(
                "research",
                self._messages,
                self._budget,
                tools=self._reader.tools.definitions() if self._native else None,
                retry_rate_limit=False,
            )
        except _ToolsUnsupported:
            self._native = False
            self._json_tools()
            self._record["capabilityFallback"] = True
            self._continuation = "draft_research"
            return "route_research"
        message = response.message
        calls = message.get("tool_calls")
        if calls:
            pending = [
                {
                    "id": call["id"],
                    "name": call["function"]["name"],
                    "args": _json(call["function"]["arguments"]),
                    "native": True,
                }
                for call in calls
            ]
        else:
            content = _json(message["content"])
            if isinstance(content, dict) and "tool" in content:
                if (
                    set(content) != {"tool", "args"}
                    or not isinstance(content["tool"], str)
                    or not isinstance(content["args"], dict)
                ):
                    raise HarnessError("Invalid JSON tool request")
                pending = [
                    {"id": None, "name": content["tool"], "args": content["args"], "native": False}
                ]
            else:
                if isinstance(content, dict) and set(content) == {"final"}:
                    response.message["content"] = json.dumps(content["final"], ensure_ascii=False)
                self._response, self._response_kind = response, "draft"
                return "validate_research"
        # Refuse the whole batch before reading any part of an invalid batch.
        for call in pending:
            try:
                self._reader.tools.validate(call["name"], call["args"])
            except ToolError:
                self.model.trace.status(response.trace_index, "tool_rejected")
                raise
        self._messages.append(message)
        self._pending_calls = pending
        return "read_evidence"

    def _read_evidence(self):
        call = self._pending_calls.pop(0)
        output = self._harness._tool(
            "research", call["name"], call["args"], self._reader.tools, self._budget
        )
        if call["native"]:
            self._messages.append({"role": "tool", "tool_call_id": call["id"], "content": output})
        else:
            self._messages.append({"role": "user", "content": output})
        return "read_evidence" if self._pending_calls else "draft_research"

    def _validate_research(self):
        schema = ResearchRevision if self._response_kind == "revision" else ResearchSynthesis
        parsed = self._harness._validate(self._response, schema, self._messages, 0)
        if self._response_kind == "revision":
            try:
                self._draft = ResearchSynthesis.model_validate(
                    {**self._draft, **parsed.model_dump(exclude_none=True)}
                ).model_dump()
            except ValidationError as error:
                raise HarnessError(
                    "Research revision failed schema validation",
                    details=self.model.trace.clean(safe_validation_details(error)),
                ) from None
        else:
            self._draft = parsed.model_dump()
        self._reader.validate(self._draft)
        self._budget.check()
        self._validated = True
        return "review_research"

    def _evidence(self):
        return [
            source
            if not source.get("readingCard")
            else {
                "id": source_id,
                "title": source["title"],
                "summary": evidence_text(source),
                "period": source.get("period"),
                "evidenceLevel": source["evidenceLevel"],
                "accessLevel": source.get("readingCard", {}).get("accessLevel"),
                "visualLimitations": source.get("fullText", {}).get("visualLimitations", []),
            }
            for source_id in sorted(self._reader.read_ids)
            for source in [self._reader.sources[source_id]]
        ]

    def _review_research(self):
        if not self._validated:
            raise HarnessError("Unvalidated research cannot enter independent review")
        if self._review_budget is None:
            if self.progress:
                self.progress("reviewing")
            self._review_budget = self.deadline.budget("research-reader-review", 35, 100000)
            self._review_messages = self._review_harness._messages(
                READER_REVIEW_PROMPT,
                untrusted_source(
                    json.dumps(
                        {
                            "query": self.query,
                            "candidate": self._draft,
                            "evidence": self._evidence(),
                        },
                        ensure_ascii=False,
                    ),
                    "reader-review",
                ),
                ReaderReview,
                self._review_budget,
            )
        budget, messages = self._review_budget, self._review_messages
        response = self._reviewer.complete("review", messages, budget, retry_rate_limit=False)
        self._review = self._review_harness._validate(
            response, ReaderReview, messages, 0
        ).model_dump()
        budget.check()
        self._record["review"] = self._review
        return "route_research"

    def _route_research(self):
        if self._fatal:
            return "finish_research"
        if self._continuation:
            following, self._continuation = self._continuation, None
            return following
        if self._review is not None and self._validated:
            gates = (
                "evidenceSupported",
                "mechanismExplained",
                "transferActionable",
                "readingPrioritized",
            )
            self._approved = (
                self._review["approved"]
                and all(self._review[key] for key in gates)
                and not self._review["issues"]
            )
            status = "approved" if self._approved else "needs_review"
            self._record["status"] = self.receipt["status"] = status
            if self._approved:
                return "finish_research"
            self._payload["reviewIssues"] = self._review
        self._payload["previousDraft"] = self._draft
        if len(self.receipt["attempts"]) >= MAX_READER_ATTEMPTS or self.deadline.remaining < 12:
            self.receipt["stopReason"] = (
                "attempt_limit"
                if len(self.receipt["attempts"]) >= MAX_READER_ATTEMPTS
                else "deadline"
            )
            return "finish_research"
        return "revise_research" if self._draft is not None else "prepare_reader_attempt"

    def _revise_research(self):
        if not self._revision_active:
            self._begin_attempt()
            self._budget = self.deadline.budget("research-reader-revision", 65, 100000)
            payload = {
                **self._payload,
                "previousDraft": self._draft,
                "evidence": self._evidence(),
                "evidenceSpans": [
                    {"id": span_id, "sourceId": source_id, "startsWith": text[:80]}
                    for span_id, (source_id, text) in self._reader.spans.items()
                ],
            }
            self._messages = self._harness._messages(
                READER_REVISION_PROMPT,
                untrusted_source(json.dumps(payload, ensure_ascii=False), "research-revision"),
                ResearchRevision,
                self._budget,
            )
            self._revision_active = True
        self._response = self.model.complete(
            "research", self._messages, self._budget, retry_rate_limit=False
        )
        self._revision_active = False
        self._response_kind = "revision"
        return "validate_research"

    def _rate_limited(self, error, action):
        """Route an HTTP retry without creating another semantic attempt."""
        delay = error.retry_after
        if type(delay) is not int or delay < 0:
            delay = 2
        record = {
            "action": action,
            "retryAfterSeconds": delay,
            "retry": self._rate_limit_retries + 1,
            "status": "waiting",
        }
        self.receipt.setdefault("modelRateLimits", []).append(record)
        self.receipt["waitReason"] = "model_rate_limited"
        self._rate_limit_record = record
        budget = self._review_budget if action == "review_research" else self._budget
        reason = None
        if self._rate_limit_retries >= MAX_RATE_LIMIT_RETRIES:
            reason = "rate_limit_exhausted"
        elif action == "draft_research" and self._draft_steps >= MAX_DRAFT_STEPS:
            reason = "step_limit"
        elif delay >= self.deadline.remaining:
            reason = "rate_limit_deadline"
        elif budget is None or delay >= budget.remaining_seconds:
            reason = "rate_limit_budget"
        if reason:
            record["status"] = reason
            self.receipt["stopReason"] = reason
            self._fatal = True
            self._continuation = None
        else:
            self._rate_limit_retries += 1
            self._retry_action = action
            self._wait_budget = budget
            self._wait_until = monotonic() + delay
            self._continuation = "wait_model"
            self.receipt["waitRemainingSeconds"] = float(delay)
        self.receipt["rateLimitRetries"] = self._rate_limit_retries
        if self._record is not None:
            self._record["diagnostic"] = {
                **failure_diagnostic(error, "research_synthesis", attempt=self._record["attempt"]),
                "code": "model_rate_limited",
                "action": action,
            }
        return "route_research"

    def _wait_model(self):
        """Wait at most five seconds, then yield the remaining wait to SAGE."""
        self._wait_budget.check()
        remaining = max(0.0, self._wait_until - monotonic())
        if remaining:
            sleep(min(5.0, remaining))
        self.deadline.check()
        self._wait_budget.check()
        remaining = max(0.0, self._wait_until - monotonic())
        self.receipt["waitRemainingSeconds"] = round(remaining, 3)
        if remaining:
            return "wait_model"
        action, self._retry_action = self._retry_action, None
        self._rate_limit_record["status"] = "retrying"
        return action

    def _finish_research(self):
        if self.done:
            return "finish_research"
        if self._approved and not self._fatal:
            self.result = deepcopy(self._draft)
            for index, section in enumerate(self.result["sections"], 1):
                section["id"] = f"research-finding-{index}"
            self.receipt["evidenceUses"] = self.result.pop("evidenceUses")
            self.receipt["readSourceIds"] = sorted(self._reader.read_ids)
        self.done = True
        return "finish_research"

    def _sync_reads(self):
        if self._reader is None:
            return
        added = self._reader.reads[self._reader_read_offset :]
        self._reads.extend(added)
        self._read_ids.update(row["sourceId"] for row in added)
        self._reader_read_offset = len(self._reader.reads)
        self.receipt["reads"] = deepcopy(self._reads)
        if not self.done:
            self.receipt["readSourceIds"] = sorted(self._read_ids)

    def _fail(self, error, action):
        self._revision_active = False
        if action == "wait_model" and self._rate_limit_record is not None:
            self._rate_limit_record["status"] = "expired"
        if self._record is not None:
            self._record["diagnostic"] = failure_diagnostic(
                error, "research_synthesis", attempt=self._record["attempt"]
            )
            self._record["diagnostic"]["action"] = action
            self._payload["validationCorrectionDetails"] = self._record["diagnostic"].get(
                "validation", []
            )
        self._continuation = None
        self._review = None
        self._validated = False
        self._payload["validationCorrection"] = (
            "返回完整且符合给定结构的JSON；只引用工具实际读到的材料，使用真实spanId。"
            "按具体审查反馈修订正文字段，保留有据内容。"
        )
        if isinstance(error, CitationError):
            binding_error = self.model.trace.clean(str(error))
            self._payload["bindingError"] = binding_error
            if self._record is not None:
                self._record["bindingError"] = binding_error
        if isinstance(error, (BudgetExceeded, ResearchDeadline, StepLimitExceeded)):
            self._fatal = True
            self.receipt["stopReason"] = (
                "step_limit"
                if isinstance(error, StepLimitExceeded)
                else "deadline"
                if isinstance(error, ResearchDeadline)
                else "budget_exceeded"
            )
        if self._record is None:
            self._fatal = True
            self.receipt["diagnostic"] = failure_diagnostic(error, "prepare_reader_attempt")
