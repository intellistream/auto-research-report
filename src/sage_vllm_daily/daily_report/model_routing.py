"""Run-scoped, bounded Flash/Kimi routing without changing evidence checks."""

import copy
import hashlib
import json
import math
import os
import re
import stat
from dataclasses import asdict, is_dataclass
from pathlib import Path
from uuid import uuid4

from sage_vllm_daily.agents.harness import (
    HarnessError,
    LLMResponse,
    _InvalidFinalJSON,
)
from sage_vllm_daily.daily_report.generation import ModelGenerator, ReportModelUnavailable

_WRITING = {"reader_entry", "reader_edit", "reader_single"}
_SUMMARY = {"summary", "summary_day", "summary_day_structured"}
_POLICY = "flash-kimi-priority-v1"
MAX_DAILY_KIMI_CALLS = 12
_STATE_LIMIT = 64 * 1024
RECOVERY_SCHEMA = "priority-plan-recovery/0.1"
_SELECTION_ERRORS = frozenset(
    {
        "invalid_json",
        "invalid_top_level_keys",
        "too_many_subjects",
        "invalid_row_keys",
        "unknown_subject_id",
        "duplicate_subject_id",
        "invalid_reason",
        "candidate_invalid",
        "selector_failed",
    }
)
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


class _SelectionInvalid(ValueError):
    def __init__(self, code):
        assert code in _SELECTION_ERRORS
        self.error_code = code
        super().__init__(code)


def _regular_bytes(path):
    """Read bounded bytes without resolving away a link in any path component."""
    path = Path(path).expanduser().absolute()

    def check():
        for part in (path, *path.parents):
            info = part.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("priority_plan_recovery_symlink")
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _STATE_LIMIT:
            raise ValueError("priority_plan_recovery_file_invalid")
        return info

    before = check()
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        raw = stream.read(_STATE_LIMIT + 1)
    after = check()

    def signature(s):
        # Windows stat() and fstat() differ in ctime semantics; inode, device,
        # size and nanosecond mtime identify the opened bytes on both platforms.
        return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)

    if (
        len(raw) > _STATE_LIMIT
        or signature(before) != signature(opened)
        or signature(before) != signature(after)
    ):
        raise ValueError("priority_plan_recovery_file_changed")
    return raw


def read_priority_plan_recovery(path, checksum, *, day):
    if not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum):
        raise ValueError("priority_plan_recovery_sha256_required")
    raw = _regular_bytes(path)
    if hashlib.sha256(raw).hexdigest() != checksum:
        raise ValueError("priority_plan_recovery_sha256_mismatch")

    def unique_pairs(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("priority_plan_recovery_duplicate_key")
            value[key] = item
        return value

    value = json.loads(raw, object_pairs_hook=unique_pairs)
    if (
        not isinstance(value, dict)
        or set(value)
        != {
            "schema_version",
            "day",
            "input_hash",
            "failed_state_sha256",
            "approver",
            "reason",
            "selected",
        }
        or value["schema_version"] != RECOVERY_SCHEMA
        or day is None
        or value["day"] != str(day)
        or any(
            not isinstance(value[k], str) or not re.fullmatch(r"[0-9a-f]{64}", value[k])
            for k in ("input_hash", "failed_state_sha256")
        )
        or any(
            not isinstance(value[k], str) or not value[k].strip() or len(value[k]) > limit
            for k, limit in (("approver", 120), ("reason", 240))
        )
    ):
        raise ValueError("priority_plan_recovery_invalid")
    return value


def _hash(value):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _short(value, limit):
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False) if value is not None else ""
    return value[:limit]


def _settings(value):
    return asdict(value) if is_dataclass(value) else vars(value)


def _safe_priority_failure(state):
    """Only explicit pre-send or measured rejection receipts permit fallback."""
    if not isinstance(state, dict) or state.get("retry_safe") is not True:
        return False
    if state.get("stage") == "not_sent":
        return state.get("usage") == "none" and "http_status" not in state
    amount = state.get("amount_usd")
    status = state.get("http_status")
    return (
        state.get("stage") == "server_rejected"
        and state.get("usage") == "known"
        and type(status) is int
        and (status == 429 or 500 <= status < 600)
        and state.get("billing_source") in {"go", "go-plus", "go-teams"}
        and type(amount) in (int, float)
        and math.isfinite(amount)
        and amount >= 0
    )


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
        self._summary_preview = False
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
        if (
            plan is not None
            and "error_code" in plan
            and (
                not isinstance(plan["error_code"], str)
                or plan["error_code"] not in _SELECTION_ERRORS
            )
        ):
            raise RuntimeError("hybrid_state_plan_error_code_invalid")
        if (
            plan is not None
            and "priority_selection_skipped" in plan
            and (
                plan["priority_selection_skipped"] is not True
                or plan["status"] != "selection_failed"
                or plan.get("error_code") != "selector_failed"
                or plan.get("selected") != []
                or not _safe_priority_failure(plan.get("delivery_state"))
                or plan.get("error_type")
                not in {
                    "HarnessError",
                    "ModelRateLimited",
                    "ModelTransportError",
                    "ReportModelUnavailable",
                }
            )
        ):
            raise RuntimeError("hybrid_state_plan_skip_invalid")
        if plan is not None and "recovery" in plan:
            audit = plan["recovery"]
            if (
                not isinstance(audit, dict)
                or set(audit)
                != {
                    "schema_version",
                    "recovery_sha256",
                    "failed_state_sha256",
                    "approver",
                    "reason",
                }
                or audit["schema_version"] != RECOVERY_SCHEMA
                or not all(valid_hash(audit[k]) for k in ("recovery_sha256", "failed_state_sha256"))
                or any(
                    not isinstance(audit[k], str) or not audit[k].strip() or len(audit[k]) > limit
                    for k, limit in (("approver", 120), ("reason", 240))
                )
                or plan["status"] != "selected"
            ):
                raise RuntimeError("hybrid_state_plan_recovery_invalid")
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
        if pending is not None:
            self._save_state()

    def prepare(
        self, cards, *, day=None, priority_plan_recovery=None, priority_plan_recovery_sha256=None
    ):
        """Select from the already curated report cards, exactly once per run."""
        cards = list(cards)
        input_hash = _hash(cards)
        if (priority_plan_recovery is None) != (priority_plan_recovery_sha256 is None):
            raise ValueError("priority_plan_recovery_path_and_sha256_required")
        if priority_plan_recovery is not None:
            return self._recover_plan(
                cards, input_hash, day, priority_plan_recovery, priority_plan_recovery_sha256
            )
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
                if self.priority_plan[
                    "status"
                ] == "selection_failed" and not self.priority_plan.get(
                    "priority_selection_skipped"
                ):
                    raise HarnessError("hybrid_priority_selection_failed")
                return self.priority_plan
        if (
            self._saved_plan is not None
            and self._saved_plan["input_hash"] == input_hash
            and self._saved_plan["status"] == "selection_failed"
        ):
            if self._saved_plan.get("priority_selection_skipped"):
                self.priority_plan = copy.deepcopy(self._saved_plan)
                self._priority_ids.clear()
                return self.priority_plan
            raise HarnessError("hybrid_priority_selection_failed")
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
                raise _SelectionInvalid("candidate_invalid")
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
                    raise _SelectionInvalid("candidate_invalid")
                subject_id = event.get("subject_id") or event.get("event_id") or card.get("card_id")
                if not isinstance(subject_id, str) or not subject_id or subject_id in valid_ids:
                    raise _SelectionInvalid("candidate_invalid")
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
                    current = self._state.read("state.json")
                    self._state.write(
                        "state.json", {**current, "priority_plan": self.priority_plan}
                    )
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
                raise _SelectionInvalid("invalid_top_level_keys")
            selected = reply["selected"]
            self._validate_selected(selected, valid_ids)
            plan["selected"] = copy.deepcopy(selected)
            plan["status"] = "selected"
            self._priority_ids = {row["subject_id"] for row in selected}
            self._save_state()
            return plan
        except (ValueError, TypeError, HarnessError, ReportModelUnavailable) as error:
            state = getattr(error, "delivery_state", None)
            transient = _safe_priority_failure(state) and getattr(error, "retry_safe", True) is True
            code = (
                error.error_code
                if isinstance(error, _SelectionInvalid)
                else "invalid_json"
                if isinstance(error, (json.JSONDecodeError, _InvalidFinalJSON))
                else "selector_failed"
                if isinstance(error, (HarnessError, ReportModelUnavailable))
                else "candidate_invalid"
            )
            plan.update(
                status="selection_failed",
                error_type="ValueError" if isinstance(error, ValueError) else type(error).__name__,
                error_code=code,
            )
            if isinstance(state, dict):
                plan["delivery_state"] = copy.deepcopy(state)
            self.fallbacks.append({"stage": "hybrid-priority", "reason": "selection_failed"})
            if transient:
                plan["priority_selection_skipped"] = True
                self._priority_ids.clear()
                self.fallbacks[-1]["reason"] = "priority_selection_skipped"
            self._save_state()
            if transient:
                return plan
            raise HarnessError("hybrid_priority_selection_failed") from error

    def _validate_selected(self, selected, valid_ids):
        if not isinstance(selected, list) or len(selected) > self.priority_limit:
            raise _SelectionInvalid("too_many_subjects")
        seen = set()
        for row in selected:
            if not isinstance(row, dict) or set(row) != {"subject_id", "reason"}:
                raise _SelectionInvalid("invalid_row_keys")
            subject_id, reason = row["subject_id"], row["reason"]
            if (
                not isinstance(subject_id, str)
                or subject_id not in valid_ids
                or len(subject_id) > 2048
            ):
                raise _SelectionInvalid("unknown_subject_id")
            if subject_id in seen:
                raise _SelectionInvalid("duplicate_subject_id")
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 240:
                raise _SelectionInvalid("invalid_reason")
            seen.add(subject_id)

    def _recover_plan(self, cards, input_hash, day, path, checksum):
        recovery = read_priority_plan_recovery(path, checksum, day=day)
        if self._state is None:
            raise ValueError("priority_plan_recovery_requires_persisted_failure")
        raw = _regular_bytes(self._state.directory / "state.json")
        state = json.loads(raw)
        saved = state.get("priority_plan")
        if (
            not isinstance(saved, dict)
            or saved != (self.priority_plan or self._saved_plan)
            or recovery["input_hash"] != input_hash
            or saved.get("input_hash") != input_hash
        ):
            raise ValueError("priority_plan_recovery_input_mismatch")
        # Reuse an already applied audit, including after downstream writing. Never
        # reapply it or require the old failure bytes to match the now-selected state.
        audit = {
            key: recovery[key]
            for key in ("schema_version", "failed_state_sha256", "approver", "reason")
        }
        audit["recovery_sha256"] = checksum
        repeated = (
            saved.get("status") == "selected"
            and saved.get("recovery") == audit
            and saved.get("selected") == recovery["selected"]
        )
        if not repeated and (
            saved.get("status") != "selection_failed"
            or hashlib.sha256(raw).hexdigest() != recovery["failed_state_sha256"]
        ):
            raise ValueError("priority_plan_recovery_failed_state_mismatch")
        if (
            saved.get("priority_limit") != self.priority_limit
            or saved.get("reserve_summary_calls") != self._reserved_summary
            or saved.get("max_deep_calls")
            not in {self.max_deep_calls, 6 if self.max_deep_calls == 12 else self.max_deep_calls}
        ):
            raise ValueError("priority_plan_recovery_budget_mismatch")
        valid_ids = set()
        if len(cards) > 64:
            raise _SelectionInvalid("candidate_invalid")
        for card in cards:
            event = card.get("event") if isinstance(card, dict) else None
            sid = (
                (event.get("subject_id") or event.get("event_id") or card.get("card_id"))
                if isinstance(event, dict)
                else None
            )
            if (
                isinstance(card, dict)
                and isinstance(card.get("origin"), dict)
                and not (isinstance(event, dict) and event.get("subject_id"))
            ):
                sid = card.get("card_id")
            if not isinstance(sid, str) or not sid or sid in valid_ids:
                raise _SelectionInvalid("candidate_invalid")
            valid_ids.add(sid)
        if saved.get("candidates") != len(cards):
            raise ValueError("priority_plan_recovery_candidates_mismatch")
        self._validate_selected(recovery["selected"], valid_ids)
        plan = copy.deepcopy(saved)
        plan.update(
            status="selected",
            selected=copy.deepcopy(recovery["selected"]),
            recovery=audit,
            max_deep_calls=self.max_deep_calls,
        )
        # Validate all inputs again before the sole write; every existing ledger
        # field comes from the exact failed snapshot, with no counter reset.
        if (
            read_priority_plan_recovery(path, checksum, day=day) != recovery
            or _regular_bytes(self._state.directory / "state.json") != raw
        ):
            raise ValueError("priority_plan_recovery_inputs_changed")
        if not repeated or plan != saved:
            self._state.write("state.json", {**state, "priority_plan": plan})
        self.priority_plan = plan
        self._saved_plan = copy.deepcopy(plan)
        self._priority_ids = {row["subject_id"] for row in plan["selected"]}
        return plan

    def prepare_summary(self, *, preview):
        """Keep the date's deep synthesis reserve for a publishable draft."""
        self._summary_preview = preview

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
            (prompt in _SUMMARY and not self._summary_preview)
            or (prompt in _WRITING and subject_id is not None)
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
        reason = (
            "flash_summary_preview"
            if request.prompt in _SUMMARY and self._summary_preview
            else "flash_standard"
        )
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
