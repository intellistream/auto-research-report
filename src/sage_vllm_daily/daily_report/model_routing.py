"""Run-scoped, bounded Flash/Kimi routing without changing evidence checks."""

import copy
import hashlib
import json
import os
from dataclasses import asdict, is_dataclass
from pathlib import Path
from uuid import uuid4

from sage_vllm_daily.agents.harness import HarnessError, LLMResponse
from sage_vllm_daily.daily_report.generation import ModelGenerator

_WRITING = {"reader_entry", "reader_edit", "reader_single"}
_SUMMARY = {"summary", "summary_day", "summary_day_structured"}
_POLICY = "flash-kimi-priority-v1"
MAX_DAILY_KIMI_CALLS = 12
_STATE_LIMIT = 64 * 1024
_ANALYSIS_FIELDS = {
    "relevant": 20,
    "relevance_reason": 120,
    "category": 80,
    "problem": 180,
    "mechanism": 220,
    "evidence_level": 60,
    "performance_summary": 180,
    "limitations": 180,
}


class HybridBudgetExhausted(RuntimeError):
    """A required deep-writing request exceeded its published run budget."""


class HybridDeepFailed(RuntimeError):
    """A required deep-writing stage already failed in this run."""


def _hash(value):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _short(value, limit):
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False) if value is not None else ""
    return value[:limit]


def _settings(value):
    return asdict(value) if is_dataclass(value) else vars(value)


class _DailyState:
    """Small atomic local files; callers provide one directory per report date."""

    def __init__(self, directory):
        self.directory = Path(directory).expanduser().absolute()
        self._check(self.directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        if not self.directory.is_dir():
            raise RuntimeError("hybrid_state_directory_invalid")

    @staticmethod
    def _check(path):
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise RuntimeError("hybrid_state_symlink_rejected")

    def read(self, name):
        self._check(self.directory)
        path = self.directory / name
        self._check(path)
        if not path.exists():
            return None
        if not path.is_file() or path.stat().st_size > _STATE_LIMIT:
            raise RuntimeError("hybrid_state_file_invalid_or_oversized")
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, UnicodeError) as error:
            raise RuntimeError("hybrid_state_json_invalid") from error
        if not isinstance(value, dict):
            raise RuntimeError("hybrid_state_json_invalid")
        return value

    def write(self, name, value, *, optional=False):
        data = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode(
            "utf-8"
        )
        if len(data) > _STATE_LIMIT:
            if optional:
                return False
            raise RuntimeError("hybrid_state_file_oversized")
        self._check(self.directory)
        destination = self.directory / name
        self._check(destination)
        temporary = self.directory / (".hybrid-" + uuid4().hex + ".tmp")
        try:
            with temporary.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
        return True

    def cached(self, key):
        value = self.read("response-" + key + ".json")
        if value is None:
            return None
        if (
            set(value) != {"version", "policy", "model", "request_hash", "content", "trace_index"}
            or value["version"] != 1
            or value["policy"] != _POLICY
            or value["model"] != "kimi-k3.1-pro"
            or value["request_hash"] != key
            or not isinstance(value["content"], str)
            or type(value["trace_index"]) is not int
            or value["trace_index"] < 0
        ):
            raise RuntimeError("hybrid_response_cache_invalid")
        return LLMResponse({"role": "assistant", "content": value["content"]}, value["trace_index"])

    def cache(self, key, response):
        return self.write(
            "response-" + key + ".json",
            {
                "version": 1,
                "policy": _POLICY,
                "model": "kimi-k3.1-pro",
                "request_hash": key,
                "content": response.message["content"],
                "trace_index": response.trace_index,
            },
            optional=True,
        )


class _RequestClient:
    def __init__(self, owner, client, prompt, payload, identity, role, subject_id=None):
        self.owner = owner
        self.client = client
        self.config = client.config
        self.prompt = prompt
        self.payload = payload
        self.identity = identity
        self.role = role
        self.subject_id = subject_id

    def complete(self, role, messages, budget, **kwargs):
        return self.owner._complete(self, role, messages, budget, **kwargs)


class HybridModelGenerator(ModelGenerator):
    """Use Flash for selection/review and reserve Kimi for selected writing.

    Optional repairs use Flash after the one-deep-repair or non-summary budget
    is spent. A required first draft/summary never silently falls back to Flash.
    By default state belongs to one run. state_dir shares a date's deep budget,
    exact final-response cache and plan across single-worker scheduler retries.
    """

    def __init__(
        self,
        flash_client,
        deep_client,
        *,
        priority_limit=3,
        max_deep_calls=6,
        state_dir=None,
    ):
        if type(priority_limit) is not int or not 0 <= priority_limit <= 3:
            raise ValueError("priority_limit must be between 0 and 3")
        if type(max_deep_calls) is not int or not 0 <= max_deep_calls <= MAX_DAILY_KIMI_CALLS:
            raise ValueError(f"max_deep_calls must be between 0 and {MAX_DAILY_KIMI_CALLS}")
        if deep_client.config.model != "kimi-k3.1-pro" or deep_client.config.thinking is not True:
            raise ValueError("Deep client requires kimi-k3.1-pro with thinking enabled")
        super().__init__(flash_client)
        self.deep_client = deep_client
        self.priority_limit = priority_limit
        self.max_deep_calls = max_deep_calls
        self.routes = []
        self.priority_plan = None
        self._priority_ids = set()
        self._cache = {}
        self._deep_calls = 0
        self._summary_calls = 0
        self._drafted = set()
        self._repaired = set()
        self._failed_subjects = set()
        self._summary_failed = False
        self._reserved_summary = min(2, max_deep_calls)
        self._completed_requests = set()
        self._failure_types = {}
        self._failures = []
        self._pending = None
        self._saved_plan = None
        self._state = _DailyState(state_dir) if state_dir is not None else None
        if self._state is not None:
            self._restore_state()

    def _save_state(self):
        if self._state is not None:
            self._state.write(
                "state.json",
                {
                    "version": 1,
                    "policy": _POLICY,
                    "model": self.deep_client.config.model,
                    "deep_calls": self._deep_calls,
                    "summary_calls": self._summary_calls,
                    "drafted": sorted(self._drafted),
                    "repaired": sorted(self._repaired),
                    "failed_subjects": sorted(self._failed_subjects),
                    "summary_failed": self._summary_failed,
                    "failure_types": self._failure_types,
                    "failures": self._failures,
                    "completed_requests": sorted(self._completed_requests),
                    "pending": self._pending,
                    "priority_plan": self.priority_plan or self._saved_plan,
                },
            )

    def _restore_state(self):
        state = self._state.read("state.json")
        if state is None:
            return

        def valid_hash(value):
            return (
                isinstance(value, str)
                and len(value) == 64
                and all(c in "0123456789abcdef" for c in value)
            )

        if (
            state.get("version") != 1
            or state.get("policy") != _POLICY
            or state.get("model") != self.deep_client.config.model
            or type(state.get("deep_calls")) is not int
            or not 0 <= state["deep_calls"] <= MAX_DAILY_KIMI_CALLS
            or type(state.get("summary_calls")) is not int
            or not 0 <= state["summary_calls"] <= min(2, state["deep_calls"])
            or type(state.get("summary_failed")) is not bool
        ):
            raise RuntimeError("hybrid_state_metadata_invalid")
        for field in ("drafted", "repaired", "failed_subjects", "completed_requests"):
            values = state.get(field)
            if (
                not isinstance(values, list)
                or len(values) > MAX_DAILY_KIMI_CALLS
                or any(
                    not isinstance(value, str) or not value or len(value) > 2048 for value in values
                )
                or len(set(values)) != len(values)
                or (
                    field == "completed_requests" and any(not valid_hash(value) for value in values)
                )
            ):
                raise RuntimeError("hybrid_state_counters_invalid")
        plan = state.get("priority_plan")
        if plan is not None and (
            not isinstance(plan, dict)
            or not valid_hash(plan.get("input_hash"))
            or plan.get("status") not in {"selected", "disabled", "selection_failed"}
        ):
            raise RuntimeError("hybrid_state_plan_invalid")
        failures = state.get("failure_types", {})
        if (
            not isinstance(failures, dict)
            or len(failures) > MAX_DAILY_KIMI_CALLS + 1
            or any(
                not isinstance(key, str) or not isinstance(value, str) or len(value) > 100
                for key, value in failures.items()
            )
        ):
            raise RuntimeError("hybrid_state_failures_invalid")
        failure_log = state.get("failures", [])
        if (
            not isinstance(failure_log, list)
            or len(failure_log) > MAX_DAILY_KIMI_CALLS
            or any(
                not isinstance(row, dict)
                or set(row) != {"request_hash", "subject_id", "stage", "error_type"}
                or not valid_hash(row["request_hash"])
                or row["stage"] not in {"priority_draft", "priority_repair", "global_summary"}
                or not isinstance(row["error_type"], str)
                or len(row["error_type"]) > 100
                or (row["subject_id"] is not None and not isinstance(row["subject_id"], str))
                for row in failure_log
            )
        ):
            raise RuntimeError("hybrid_state_failure_log_invalid")
        pending = state.get("pending")
        if pending is not None and (
            not isinstance(pending, dict)
            or set(pending) != {"request_hash", "summary", "subject_id", "stage"}
            or not valid_hash(pending.get("request_hash"))
            or type(pending.get("summary")) is not bool
            or (not pending["summary"] and not isinstance(pending.get("subject_id"), str))
            or pending.get("stage") not in {"priority_draft", "priority_repair", "global_summary"}
        ):
            raise RuntimeError("hybrid_state_pending_invalid")
        self._deep_calls, self._summary_calls = state["deep_calls"], state["summary_calls"]
        self._drafted, self._repaired = set(state["drafted"]), set(state["repaired"])
        # Failures stop their attempt, but a new attempt may use remaining daily
        # budget. The failure ledger and charged attempts are never cleared.
        self._failed_subjects = set()
        self._completed_requests = set(state["completed_requests"])
        self._summary_failed, self._failure_types = False, failures
        self._failures = failure_log
        self._saved_plan = plan
        if pending is not None:
            cached = self._state.cached(pending["request_hash"])
            if cached is not None:
                self._cache[pending["request_hash"]] = cached
                self._completed_requests.add(pending["request_hash"])
            else:
                self._failure_types["summary" if pending["summary"] else pending["subject_id"]] = (
                    "interrupted_request"
                )
                self._failures.append(
                    {
                        "request_hash": pending["request_hash"],
                        "subject_id": pending["subject_id"],
                        "stage": pending["stage"],
                        "error_type": "interrupted_request",
                    }
                )
                if pending["stage"] == "priority_draft":
                    self._drafted.discard(pending["subject_id"])
                elif pending["stage"] == "priority_repair":
                    self._repaired.discard(pending["subject_id"])
        self._save_state()

    def prepare(self, cards):
        """Select from the already curated report cards, exactly once per run."""
        cards = list(cards)
        input_hash = _hash(cards)
        if self.priority_plan is not None:
            if self.priority_plan["input_hash"] != input_hash:
                if self._state is None:
                    raise ValueError(
                        "A hybrid generator cannot be reused for different report inputs"
                    )
                self._saved_plan = self.priority_plan
                self.priority_plan = None
                self._priority_ids.clear()
            else:
                if self.priority_plan["status"] == "selection_failed":
                    raise HarnessError("hybrid_priority_selection_failed")
                return self.priority_plan
        if self._saved_plan is not None and self._saved_plan["input_hash"] != input_hash:
            # New sources permit a new plan, but never a new daily call budget.
            self._drafted.clear()
            self._repaired.clear()
        plan = {
            "version": 1,
            "input_hash": input_hash,
            "status": "disabled" if not self.priority_limit else "selecting",
            "priority_limit": self.priority_limit,
            "candidates": len(cards),
            "selected": [],
            "reserve_summary_calls": self._reserved_summary,
            "max_deep_calls": self.max_deep_calls,
        }
        self.priority_plan = plan
        candidates = []
        valid_ids = set()
        try:
            # Callers must pass report candidates, not an unfiltered retrieval dump.
            if len(cards) > 64:
                raise ValueError("Priority selection requires at most 64 curated report cards")
            for card in cards:
                event = card.get("event") if isinstance(card, dict) else None
                analysis = card.get("analysis") if isinstance(card, dict) else None
                if (
                    isinstance(card, dict)
                    and isinstance(card.get("origin"), dict)
                    and (not isinstance(event, dict) or not event.get("subject_id"))
                ):
                    # EvidenceCardV2 uses card_id for writer/checkpoint identities;
                    # its event describes progress, while origin describes the source.
                    sources = card.get("sources") or []
                    excerpt = "\n".join(
                        _short(source.get("content"), 300)
                        for source in sources[:2]
                        if isinstance(source, dict)
                    )
                    event = {
                        "subject_id": card.get("card_id"),
                        "subject_type": card["origin"].get("kind"),
                        "title": card.get("title"),
                        "body": excerpt,
                    }
                    analysis = {name: card[name] for name in _ANALYSIS_FIELDS if name in card}
                if not isinstance(event, dict):
                    raise ValueError("Priority candidate has no event or origin")
                subject_id = event.get("subject_id") or event.get("event_id") or card.get("card_id")
                if not isinstance(subject_id, str) or not subject_id or subject_id in valid_ids:
                    raise ValueError("Priority candidates require unique subject_id values")
                valid_ids.add(subject_id)
                analysis = analysis if isinstance(analysis, dict) else {}
                candidates.append(
                    {
                        "subject_id": subject_id,
                        "subject_type": _short(event.get("subject_type"), 40),
                        "title": _short(event.get("title"), 180),
                        "source_excerpt": _short(event.get("body"), 600),
                        "analysis_unverified": {
                            name: _short(analysis[name], limit)
                            for name, limit in _ANALYSIS_FIELDS.items()
                            if name in analysis
                        },
                        "final_status": _short(card.get("final_status"), 60),
                        "review_status": _short(card.get("review_status"), 60),
                    }
                )
            saved = self._saved_plan
            compatible_budget = saved is not None and (
                saved.get("max_deep_calls") == plan["max_deep_calls"]
                or (saved.get("max_deep_calls") == 6 and plan["max_deep_calls"] == 12)
            )
            if (
                saved is not None
                and compatible_budget
                and all(
                    saved.get(key) == plan[key]
                    for key in (
                        "input_hash",
                        "priority_limit",
                        "reserve_summary_calls",
                    )
                )
            ):
                if saved["status"] == "selection_failed":
                    raise HarnessError("hybrid_priority_selection_failed")
                self._validate_selected(saved.get("selected"), valid_ids)
                self.priority_plan = copy.deepcopy(saved)
                self._priority_ids = {row["subject_id"] for row in saved["selected"]}
                if saved["max_deep_calls"] != self.max_deep_calls:
                    # The authorized six-to-twelve increase changes only the cap.
                    # Reuse this input's actual allocation, charges and responses.
                    self.priority_plan["max_deep_calls"] = self.max_deep_calls
                    self._save_state()
                return self.priority_plan
            if not self.priority_limit or not candidates:
                plan["status"] = "disabled" if not self.priority_limit else "selected"
                self._save_state()
                return plan
            content = self._generate(
                "model_priority",
                {"selection_limit": self.priority_limit, "candidates": candidates},
                "hybrid-priority",
                require_json=True,
            )
            reply = json.loads(content)
            if not isinstance(reply, dict) or set(reply) != {"selected"}:
                raise ValueError("Priority reply must contain only selected")
            selected = reply["selected"]
            self._validate_selected(selected, valid_ids)
            plan["selected"] = copy.deepcopy(selected)
            plan["status"] = "selected"
            self._priority_ids = {row["subject_id"] for row in selected}
            self._save_state()
            return plan
        except (ValueError, TypeError, HarnessError) as error:
            plan.update(status="selection_failed", error_type=type(error).__name__)
            self.fallbacks.append({"stage": "hybrid-priority", "reason": "selection_failed"})
            self._save_state()
            raise HarnessError("hybrid_priority_selection_failed") from error

    def _validate_selected(self, selected, valid_ids):
        if not isinstance(selected, list) or len(selected) > self.priority_limit:
            raise ValueError("Too many priority subjects")
        seen = set()
        for row in selected:
            if not isinstance(row, dict) or set(row) != {"subject_id", "reason"}:
                raise ValueError("Priority rows require subject_id and reason")
            subject_id, reason = row["subject_id"], row["reason"]
            if (
                not isinstance(subject_id, str)
                or subject_id not in valid_ids
                or subject_id in seen
                or len(subject_id) > 2048
                or not isinstance(reason, str)
                or not reason.strip()
                or len(reason) > 240
            ):
                raise ValueError("Invalid priority subject or reason")
            seen.add(subject_id)

    def _request_client(self, prompt, payload, identity, role):
        if self.priority_plan is None and role != "review" and prompt in (_WRITING | _SUMMARY):
            raise HarnessError("hybrid_priority_plan_not_prepared")
        subject_id = next(
            (
                subject_id
                for subject_id in sorted(self._priority_ids, key=len, reverse=True)
                if identity == subject_id
                or identity.endswith(":" + subject_id)
                or (":" + subject_id + ":") in identity
            ),
            None,
        )
        deep = role != "review" and (
            prompt in _SUMMARY or (prompt in _WRITING and subject_id is not None)
        )
        return _RequestClient(
            self,
            self.deep_client if deep else self.client,
            prompt,
            payload,
            identity,
            role,
            subject_id,
        )

    def _cache_key(self, client, role, messages, kwargs):
        settings = getattr(client, "roles", {}).get(role)
        return _hash(
            {
                "policy": _POLICY,
                "config": _settings(client.config),
                "role": role,
                "role_settings": _settings(settings) if settings is not None else None,
                "messages": messages,
                "options": kwargs,
            }
        )

    def _record(self, request, client, reason, *, cache_hit=False, status="ok", **extra):
        record = {
            "prompt": request.prompt,
            "identity": request.identity,
            "model": client.config.model,
            "reason": reason,
            "cache_hit": cache_hit,
            "status": status,
            **extra,
        }
        if request.subject_id is not None:
            record["subject_id"] = request.subject_id
        self.routes.append(record)

    @staticmethod
    def _has_revision_feedback(payload):
        if not isinstance(payload, dict):
            return False
        if payload.get("review_feedback"):
            return True
        material = payload.get("material")
        return isinstance(material, dict) and any(
            isinstance(value, dict) and value.get("issue") for value in material.values()
        )

    def _complete(self, request, role, messages, budget, **kwargs):
        client = request.client
        key = self._cache_key(client, role, messages, kwargs)
        if client is self.deep_client and self._state is not None and key not in self._cache:
            cached = self._state.cached(key)
            if cached is not None:
                trace = getattr(client, "trace", None)
                if trace is not None and trace.contains_secret(cached.message["content"]):
                    raise RuntimeError("hybrid_response_cache_contains_credential")
                self._cache[key] = cached
        if key in self._cache:
            self._record(request, client, "identical_request", cache_hit=True, request_hash=key)
            return copy.deepcopy(self._cache[key])
        reason = "flash_standard"
        if client is self.deep_client:
            if key in self._completed_requests:
                self._record(
                    request, client, "cached_result_unavailable", status="failed", request_hash=key
                )
                raise HybridDeepFailed("deep_cached_result_unavailable: " + request.identity)
            summary = request.prompt in _SUMMARY
            subject_id = request.subject_id
            if (summary and self._summary_failed) or subject_id in self._failed_subjects:
                self._record(
                    request, client, "deep_model_failed", status="failed", request_hash=key
                )
                raise HybridDeepFailed("deep_model_failed: " + request.identity)
            draft = (
                not summary and request.prompt == "reader_entry" and subject_id not in self._drafted
            )
            repair = not summary and not draft
            non_summary_calls = self._deep_calls - self._summary_calls
            non_summary_limit = self.max_deep_calls - self._reserved_summary
            unwritten_priorities = len(self._priority_ids - self._drafted)
            if repair and (
                subject_id not in self._drafted
                or subject_id in self._repaired
                or not self._has_revision_feedback(request.payload)
                or non_summary_calls >= non_summary_limit
                or non_summary_limit - non_summary_calls <= unwritten_priorities
            ):
                client = self.client
                reason = (
                    "routine_repair_after_deep" if subject_id in self._drafted else "routine_repair"
                )
                key = self._cache_key(client, role, messages, kwargs)
                if key in self._cache:
                    self._record(request, client, reason, cache_hit=True, request_hash=key)
                    return copy.deepcopy(self._cache[key])
            else:
                exhausted = self._deep_calls >= self.max_deep_calls or (
                    self._summary_calls >= self._reserved_summary
                    if summary
                    else non_summary_calls >= non_summary_limit
                )
                if exhausted:
                    self._record(
                        request,
                        client,
                        "budget_exhausted",
                        status="budget_exhausted",
                        request_hash=key,
                    )
                    raise HybridBudgetExhausted("budget_exhausted: " + request.identity)
                self._deep_calls += 1
                if summary:
                    self._summary_calls += 1
                    reason = "global_summary"
                elif draft:
                    self._drafted.add(subject_id)
                    reason = "priority_draft"
                else:
                    self._repaired.add(subject_id)
                    reason = "priority_repair"
                self._pending = {
                    "request_hash": key,
                    "summary": summary,
                    "subject_id": subject_id,
                    "stage": reason,
                }
                self._save_state()
        try:
            # A transport-internal retry would evade the published daily cap.
            call_options = (
                {**kwargs, "retry_rate_limit": False} if client is self.deep_client else kwargs
            )
            response = client.complete(role, messages, budget, **call_options)
        except Exception as error:
            if client is self.deep_client:
                if request.prompt in _SUMMARY:
                    self._summary_failed = True
                else:
                    self._failed_subjects.add(request.subject_id)
                    if reason == "priority_draft":
                        self._drafted.discard(request.subject_id)
                    elif reason == "priority_repair":
                        self._repaired.discard(request.subject_id)
                self._failure_types[
                    "summary" if request.prompt in _SUMMARY else request.subject_id
                ] = type(error).__name__
                self._failures.append(
                    {
                        "request_hash": key,
                        "subject_id": request.subject_id,
                        "stage": reason,
                        "error_type": type(error).__name__,
                    }
                )
                self._pending = None
                self._save_state()
            self._record(
                request,
                client,
                reason,
                status="failed",
                error_type=type(error).__name__,
                request_hash=key,
            )
            if client is self.deep_client:
                # Base writing stages intentionally recover from HarnessError.
                # Required deep failures must terminate before those Flash repairs.
                raise HybridDeepFailed("deep_model_failed: " + request.identity) from error
            raise
        self._cache[key] = copy.deepcopy(response)
        if client is self.deep_client:
            if self._state is not None:
                trace = getattr(client, "trace", None)
                if trace is not None and trace.contains_secret(response.message["content"]):
                    raise RuntimeError("hybrid_response_contains_credential")
                self._state.cache(key, response)
            self._completed_requests.add(key)
            self._pending = None
            self._save_state()
        self._record(request, client, reason, request_hash=key)
        return response
