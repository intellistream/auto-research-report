"""Source-authorized applicability of one generic paper measurement rule.

This is not a relevance verdict. The same native critic must independently
support the current false claim; the original gate still decides the outcome.
"""

import json
import re
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from threading import RLock
from urllib.parse import unquote, urlsplit

from sage_vllm_daily.agents.paper_policy import PAPER_RELEVANCE_POLICY
from sage_vllm_daily.review.rules import performance_signal
from sage_vllm_daily.schemas import EvidenceCard, EvidenceItem, ReviewIssue, ReviewVerdict

SCHEMA = "paper-rule-applicability/1"
_PREFIX = "证据含性能测量："


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value):
    return sha256(_canonical(value).encode()).hexdigest()


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _sticky(card):
    return any(
        issue.field == "relevance"
        and (note := card.revision_notes.get(issue.issue_id)) is not None
        and note.status == "cannot_fix"
        for previous in card.review_history
        for issue in previous.issues
    )


def _official(item, identifier, *, fulltext=False):
    if (
        not isinstance(item, EvidenceItem)
        or item.truncated
        or item.item_id.startswith("arxiv_unavailable:")
    ):
        return False
    allowed = (
        {"arxiv_section", "arxiv_table"}
        if fulltext
        else {"arxiv_abstract", "arxiv_section", "arxiv_table"}
    )
    url = urlsplit(item.locator)
    kind, separator, paper = unquote(url.path).removeprefix("/").partition("/")
    return (
        item.source_type in allowed
        and bool(item.text.strip())
        and separator
        and url.scheme in {"http", "https"}
        and url.netloc in {"arxiv.org", "www.arxiv.org"}
        and not url.username
        and not url.password
        and not url.query
        and kind in ({"html", "pdf"} if fulltext else {"abs", "html", "pdf"})
        and paper.removesuffix(".pdf") == identifier
    )


def _matches(item, reference):
    return (
        item is not None
        and item.item_id == reference["item_id"]
        and item.locator == reference["locator"]
        and sha256(item.text.encode()).hexdigest() == reference["text_sha256"]
    )


def _generic(issue, entry, card_id):
    return (
        issue.card_id == card_id
        and issue.source == "rule"
        and issue.field == "relevance"
        and issue.issue_type == "unsupported"
        and issue.target == "research"
        and issue.severity == "blocker"
        and issue.fingerprint == entry["rule_fingerprint"]
        and issue.issue_id == "rule-" + entry["rule_fingerprint"]
        and issue.claim == entry["claim"]
    )


def _input_hash(card, round):
    from sage_vllm_daily.review.loop import _clean_review_input

    view = _clean_review_input(card)
    view.round = round
    return _digest(view.model_dump(mode="json"))


def _real_native(reviewer):
    from sage_vllm_daily.review.llm_reviewer import LLMReviewer
    from sage_vllm_daily.runtime.card import _BudgetReviewer

    return type(reviewer) is _BudgetReviewer and type(reviewer.reviewer) is LLMReviewer


class PaperRuleApplicability:
    @classmethod
    def from_authorization(
        cls,
        authorization,
        *,
        parent_cards_sha256,
        parent_report_manifest_sha256,
        pending_cards,
        parent_line_sha256,
        log_path,
        source_items=None,
    ):
        """Validate human seed against actual original pending cards before review.

        The source-review owner verifies the parent files and raw source proofs.
        New source_items are separate from the original parent, never relabelled
        as old evidence. The native call must cite them again at review time.
        """
        required = {
            "schema_version",
            "reviewer",
            "reviewed_at",
            "paper_policy_sha256",
            "parent_cards_sha256",
            "parent_report_manifest_sha256",
            "entries",
        }
        _require(
            isinstance(authorization, dict) and set(authorization) == required,
            "Invalid paper applicability authorization",
        )
        auth = deepcopy(authorization)
        _require(
            auth["schema_version"] == SCHEMA
            and isinstance(auth["reviewer"], str)
            and auth["reviewer"].strip(),
            "Missing human applicability author",
        )
        _require(isinstance(auth["reviewed_at"], str), "Invalid applicability review date")
        stamp = datetime.fromisoformat(auth["reviewed_at"].replace("Z", "+00:00"))
        _require(stamp.utcoffset() is not None, "Applicability review date needs a timezone")
        _require(
            _sha(parent_cards_sha256)
            and _sha(parent_report_manifest_sha256)
            and auth["parent_cards_sha256"] == parent_cards_sha256
            and auth["parent_report_manifest_sha256"] == parent_report_manifest_sha256
            and auth["paper_policy_sha256"] == sha256(PAPER_RELEVANCE_POLICY.encode()).hexdigest(),
            "Applicability authorization belongs to another parent or paper policy",
        )
        _require(
            isinstance(auth["entries"], list) and bool(auth["entries"]), "No applicability entries"
        )
        entries = {}
        for entry in auth["entries"]:
            keys = {
                "card_id",
                "parent_line_sha256",
                "rule_fingerprint",
                "claim",
                "rationale",
                "signal_item",
                "fulltext_context",
            }
            _require(isinstance(entry, dict) and set(entry) == keys, "Invalid applicability entry")
            cid = entry["card_id"]
            _require(isinstance(cid, str), "Invalid applicability card identity")
            parent = pending_cards.get(cid)
            _require(
                cid not in entries
                and isinstance(parent, EvidenceCard)
                and parent.card_id == cid
                and hasattr(parent.event, "arxiv_id")
                and isinstance(parent.event.version, str)
                and parent.analysis.relevant is False
                and parent.review_status == "escalated"
                and parent.final_status == "escalated"
                and parent.review_history
                and parent.review_history[-1].decision == "escalate"
                and not _sticky(parent)
                and _sha(entry["parent_line_sha256"])
                and entry["parent_line_sha256"] == parent_line_sha256.get(cid),
                "Applicability requires the exact original false pending card",
            )
            _require(
                isinstance(entry["rationale"], str)
                and entry["rationale"].strip()
                and _sha(entry["rule_fingerprint"])
                and isinstance(entry["claim"], str)
                and entry["claim"].startswith(_PREFIX)
                and entry["rule_fingerprint"]
                == ReviewIssue.make_fingerprint("relevance", "unsupported", entry["claim"])
                and sum(_generic(issue, entry, cid) for issue in parent.review_history[-1].issues)
                == 1,
                "Applicability does not bind an original generic measurement issue",
            )
            signal, context = entry["signal_item"], entry["fulltext_context"]
            _require(
                isinstance(signal, dict)
                and set(signal) == {"item_id", "locator", "text_sha256"}
                and isinstance(context, dict)
                and set(context) == {"item_id", "locator", "text_sha256", "quote", "start", "end"}
                and all(
                    isinstance(ref[key], str) and ref[key].strip()
                    for ref in (signal, context)
                    for key in ("item_id", "locator")
                )
                and _sha(signal["text_sha256"])
                and _sha(context["text_sha256"])
                and signal["item_id"] != context["item_id"],
                "Signal and fulltext need distinct exact bindings",
            )
            old = {item.item_id: item for item in parent.evidence_items}
            identifier = parent.event.arxiv_id + parent.event.version
            item = old.get(signal["item_id"])
            _require(
                _matches(item, signal)
                and _official(item, identifier)
                and entry["claim"] == _PREFIX + (performance_signal(item.text) or ""),
                "Applicability signal differs from the original source",
            )
            available = dict(old)
            for extra in (source_items or {}).get(cid, []):
                _require(
                    isinstance(extra, EvidenceItem), "New source must be a native EvidenceItem"
                )
                _require(
                    extra.item_id not in available or extra == available[extra.item_id],
                    "New source rebinds an original item",
                )
                available[extra.item_id] = extra
            fulltext = available.get(context["item_id"])
            _require(
                _matches(fulltext, context)
                and _official(fulltext, identifier, fulltext=True)
                and type(context["start"]) is int
                and type(context["end"]) is int
                and isinstance(context["quote"], str)
                and context["quote"].strip()
                and 0 <= context["start"] < context["end"] <= len(fulltext.text)
                and fulltext.text[context["start"] : context["end"]] == context["quote"],
                "Applicability context needs exact same-version fulltext",
            )
            entries[cid] = {
                "entry": entry,
                "parent_event": parent.event.model_dump(mode="json"),
                "parent_sticky": _sticky(parent),
            }
        instance = cls()
        instance.authorization = auth
        instance._authorization_sha = _digest(auth)
        instance.entries = entries
        instance.log_path = Path(log_path)
        _require(
            not instance.log_path.exists() and not instance.log_path.is_symlink(),
            "Applicability log must be new",
        )
        instance._calls, instance._events = {}, {}
        instance._lock = RLock()
        instance._log_sha = None
        return instance

    def call_native(self, view, round, *, native_reviewer):
        """Invoke the actual critic once; resolve cannot accept an injected verdict."""
        before = _input_hash(view, round)
        verdict = native_reviewer.review(view, round)
        if (
            _real_native(native_reviewer)
            and isinstance(verdict, ReviewVerdict)
            and before == _input_hash(view, round)
        ):
            with self._lock:
                self._calls[id(verdict)] = {
                    "verdict": verdict,
                    "verdict_hash": _digest(verdict.model_dump(mode="json")),
                    "reviewer": native_reviewer,
                    "inner": native_reviewer.reviewer,
                    "input_hash": before,
                    "round": round,
                }
        return verdict

    def resolve(self, card, verdict, rules, *, native_reviewer):
        with self._lock:
            call = self._calls.pop(id(verdict), None)
        authorized = self.entries.get(card.card_id)
        if not (
            call
            and authorized
            and _real_native(native_reviewer)
            and _digest(self.authorization) == self._authorization_sha
            and call["reviewer"] is native_reviewer
            and call["inner"] is native_reviewer.reviewer
            and call["verdict"] is verdict
            and call["verdict_hash"] == _digest(verdict.model_dump(mode="json"))
            and verdict.card_id == card.card_id
            and verdict.round == call["round"]
            and _input_hash(card, verdict.round) == call["input_hash"]
            and isinstance(card, EvidenceCard)
            and card.analysis.relevant is False
            and verdict.decision == "pass"
            and not _sticky(card)
            and card.event.model_dump(mode="json") == authorized["parent_event"]
        ):
            return rules
        entry = authorized["entry"]
        checks = [check for check in verdict.claim_checks if check.field == "relevance"]
        claim = _canonical({"relevant": False, "relevance_reason": card.analysis.relevance_reason})
        if not (len(checks) == 1 and checks[0].claim == claim and checks[0].verdict == "supported"):
            return rules
        items = {item.item_id: item for item in card.evidence_items}
        refs = checks[0].evidence_item_ids
        identifier = card.event.arxiv_id + card.event.version
        signal, context = entry["signal_item"], entry["fulltext_context"]
        if not (
            len(items) == len(card.evidence_items)
            and refs
            and len(refs) == len(set(refs))
            and {signal["item_id"], context["item_id"]} <= set(refs) <= items.keys()
            and all(_official(items[key], identifier) for key in refs)
            and _matches(items.get(signal["item_id"]), signal)
            and _matches(items.get(context["item_id"]), context)
            and _official(items[context["item_id"]], identifier, fulltext=True)
        ):
            return rules
        matches = [issue for issue in rules if _generic(issue, entry, card.card_id)]
        if len(matches) != 1:
            return rules
        removed = matches[0]
        kept = [issue for issue in rules if issue is not removed]
        event = {
            "schema_version": SCHEMA,
            "card_id": card.card_id,
            "round": verdict.round,
            "disposition": "exact_generic_measurement_rule_not_applicable",
            "authorization_canonical_sha256": _digest(self.authorization),
            "authorization": deepcopy(entry),
            "reviewer": self.authorization["reviewer"],
            "reviewed_at": self.authorization["reviewed_at"],
            "parent_cards_sha256": self.authorization["parent_cards_sha256"],
            "parent_report_manifest_sha256": self.authorization["parent_report_manifest_sha256"],
            "paper_policy_sha256": self.authorization["paper_policy_sha256"],
            "original_rule_issue": removed.model_dump(mode="json"),
            "actual_native_t7_claim_check": checks[0].model_dump(mode="json"),
            "actual_native_verdict": verdict.model_dump(mode="json"),
            "same_call_native_t7_context": True,
            "review_input_sha256": call["input_hash"],
            "native_generic_rule_applicability_changed": True,
            "expert_relevance_or_verdict_written": False,
        }
        with self._lock:
            self._events[id(card), verdict.round] = (
                event,
                verdict.model_copy(deep=True),
                deepcopy(kept),
            )
        return kept

    def record_result(self, card, result):
        with self._lock:
            pending = self._events.pop((id(card), result.round), None)
            if pending is None:
                return
            event, actual_verdict, kept = pending
            from sage_vllm_daily.review.loop import _gate

            _require(
                result == _gate(card, actual_verdict, kept),
                "Applicability audit differs from the original gate",
            )
            event["resulting_original_gate_verdict"] = result.model_dump(mode="json")
            event["module_sha256"] = sha256(Path(__file__).read_bytes()).hexdigest()
            if self._log_sha is not None:
                _require(
                    not self.log_path.is_symlink()
                    and sha256(self.log_path.read_bytes()).hexdigest() == self._log_sha,
                    "Applicability log changed between events",
                )
            with self.log_path.open(
                "x" if self._log_sha is None else "a", encoding="utf-8"
            ) as stream:
                stream.write(json.dumps(event, ensure_ascii=False) + "\n")
            self._log_sha = sha256(self.log_path.read_bytes()).hexdigest()
