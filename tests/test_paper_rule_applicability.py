"""Synthetic offline contracts, not evidence of a real model's semantic accuracy."""

import html
import json
import socket
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256

import httpx
import pytest

from sage_vllm_daily.agents import Budget, LLMClient
from sage_vllm_daily.agents.paper_policy import PAPER_RELEVANCE_POLICY
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.review.llm_reviewer import LLMReviewer
from sage_vllm_daily.review.loop import CompositeReviewer, _clean_review_input, _gate
from sage_vllm_daily.review.policy_applicability import SCHEMA, PaperRuleApplicability
from sage_vllm_daily.review.profile import ReportProfile
from sage_vllm_daily.review.rules import rule_review as native_rule_review
from sage_vllm_daily.runtime.card import _BudgetReviewer
from sage_vllm_daily.schemas import (
    Analysis,
    ClaimCheck,
    EvidenceCard,
    EvidenceItem,
    PaperEvent,
    ReviewIssue,
    ReviewVerdict,
    RevisionNote,
)


def rule_review(card):
    return native_rule_review(card, profile=ReportProfile())


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *args: pytest.fail("network"))


@pytest.fixture
def sample(tmp_path):
    stamp = datetime(2025, 12, 3, tzinfo=timezone.utc)
    signal = EvidenceItem(
        item_id="abstract-signal",
        source_type="arxiv_abstract",
        locator="https://arxiv.org/abs/2512.12345v1",
        text="SYNTHETIC: ANN query latency is 12 ms on fixed vector queries.",
        retrieved_at=stamp,
        retrieved_round=0,
    )
    context = EvidenceItem(
        item_id="scope-context",
        source_type="arxiv_section",
        locator="https://arxiv.org/html/2512.12345v1#S1",
        text="SYNTHETIC: The task is disk-backed nearest-neighbor retrieval; it performs no token generation.",
        retrieved_at=stamp,
        retrieved_round=1,
    )
    parent = EvidenceCard(
        event=PaperEvent(
            event_id="arxiv:2512.12345@v1",
            arxiv_id="2512.12345",
            version="v1",
            title="SYNTHETIC standalone retrieval scope fixture",
            url=signal.locator,
            event_type="first_submission",
            occurred_at=stamp,
            observed_at=stamp,
            abstract=signal.text,
            provenance="synthetic",
        ),
        analysis=Analysis(
            relevant=False,
            relevance_reason="Standalone vector retrieval, without token generation.",
            category="other",
            problem="",
            mechanism="",
            performance_summary=None,
            evidence_level="none",
            limitations=[],
            evidence_quotes=[],
        ),
        analysis_source="fixture",
        evidence_items=[signal],
        round=1,
    )
    issues = rule_review(parent)
    assert len(issues) == 1 and issues[0].claim.startswith("证据含性能测量：")
    parent.review_history = [
        ReviewVerdict(
            card_id=parent.card_id,
            round=1,
            decision="escalate",
            issues=issues,
            claim_checks=[],
            escalate_reason="SYNTHETIC unresolved relevance rule",
        )
    ]
    parent.review_status = parent.final_status = "escalated"
    current = _clean_review_input(parent)
    current.evidence_items.append(context)
    line_sha, cards_sha, manifest_sha = "a" * 64, "b" * 64, "c" * 64

    def ref(item):
        return {
            "item_id": item.item_id,
            "locator": item.locator,
            "text_sha256": sha256(item.text.encode()).hexdigest(),
        }

    entry = {
        "card_id": parent.card_id,
        "parent_line_sha256": line_sha,
        "rule_fingerprint": issues[0].fingerprint,
        "claim": issues[0].claim,
        "rationale": "SYNTHETIC human source finding: standalone retrieval scope.",
        "signal_item": ref(signal),
        "fulltext_context": {
            **ref(context),
            "quote": context.text,
            "start": 0,
            "end": len(context.text),
        },
    }
    auth = {
        "schema_version": SCHEMA,
        "reviewer": "SYNTHETIC human fixture",
        "reviewed_at": stamp.isoformat(),
        "paper_policy_sha256": sha256(PAPER_RELEVANCE_POLICY.encode()).hexdigest(),
        "parent_cards_sha256": cards_sha,
        "parent_report_manifest_sha256": manifest_sha,
        "entries": [entry],
    }
    return dict(
        parent=parent,
        current=current,
        context=context,
        auth=auth,
        kwargs=dict(
            parent_cards_sha256=cards_sha,
            parent_report_manifest_sha256=manifest_sha,
            pending_cards={parent.card_id: parent},
            parent_line_sha256={parent.card_id: line_sha},
            source_items={parent.card_id: [context]},
            log_path=tmp_path / "applicability.jsonl",
        ),
    )


def build(sample):
    return PaperRuleApplicability.from_authorization(sample["auth"], **sample["kwargs"])


def critic(sample, *, refs=None, supported=True):
    requests = []
    refs = refs if refs is not None else ["abstract-signal", "scope-context"]

    def handler(request):
        raw = json.loads(request.content)
        user = raw["messages"][1]["content"]
        payload = json.loads(html.unescape(user.split("\n", 1)[1].rsplit("\n", 1)[0]))
        requests.append(payload)
        assert [unit["unit_id"] for unit in payload["units"]] == ["relevance"]
        unit = {
            "unit_id": "relevance",
            "verdict": "supported" if supported else "unsupported",
            "evidence_item_ids": refs,
            "limitation_quote": None,
            "problem": None
            if supported
            else dict(
                issue_type="unsupported",
                target="research",
                severity="major",
                search_hint=None,
                reason="SYNTHETIC semantic disagreement",
            ),
        }
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": json.dumps({"units": [unit]})}, "finish_reason": "stop"}
                ],
                "usage": {"total_tokens": 10},
            },
        )

    client = LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="synthetic"),
        transport=httpx.MockTransport(handler),
        api_key="offline-placeholder",
    )
    budget = Budget(sample["current"].card_id, round=1)
    return client, _BudgetReviewer(LLMReviewer(client), budget), requests


def run(sample, applicability, **kwargs):
    client, reviewer, requests = critic(sample, **kwargs)
    with client:
        result = CompositeReviewer(reviewer, rule_applicability=applicability).review(
            sample["current"], 1
        )
    return result, reviewer, requests


def test_same_actual_native_call_cites_separate_signal_and_new_fulltext(sample):
    before = {key: deepcopy(sample[key]) for key in ("parent", "current", "auth")}
    applicability = build(sample)
    result, reviewer, requests = run(sample, applicability)
    assert result.decision == "pass" and result.issues == []
    assert len(requests) == 1 and reviewer.budget.tokens == 10 and reviewer.budget.tool_calls == 0
    assert requests[0]["units"][0]["content"] == dict(
        relevant=False, relevance_reason=sample["current"].analysis.relevance_reason
    )
    assert {item["item_id"] for item in requests[0]["evidence_items"]} == {
        "abstract-signal",
        "scope-context",
    }
    for key, original in before.items():
        assert sample[key] == original
    event = json.loads(sample["kwargs"]["log_path"].read_text("utf-8"))
    assert event["original_rule_issue"] == sample["parent"].review_history[-1].issues[0].model_dump(
        mode="json"
    )
    assert event["actual_native_t7_claim_check"] == result.claim_checks[0].model_dump(mode="json")
    assert event["resulting_original_gate_verdict"] == result.model_dump(mode="json")
    assert event["same_call_native_t7_context"] is True
    assert event["expert_relevance_or_verdict_written"] is False


def test_default_none_keeps_original_rule_and_gate(sample):
    result, _, _ = run(sample, None)
    assert result.decision == "revise" and result.issues == rule_review(sample["current"])
    assert not sample["kwargs"]["log_path"].exists()


@pytest.mark.parametrize("refs", [["abstract-signal"], ["scope-context"]])
def test_same_call_must_cite_both_signal_and_fulltext(sample, refs):
    result, _, _ = run(sample, build(sample), refs=refs)
    assert result.decision == "revise" and result.issues == rule_review(sample["current"])
    assert not sample["kwargs"]["log_path"].exists()


def test_actual_semantic_disagreement_is_never_overridden(sample):
    result, _, _ = run(sample, build(sample), supported=False)
    assert result.decision == "revise"
    assert {issue.source for issue in result.issues} == {"llm", "rule"}
    assert not sample["kwargs"]["log_path"].exists()


def test_new_sticky_cannot_fix_is_not_hidden_by_clean_native_input(sample):
    applicability = build(sample)
    issue = sample["parent"].review_history[-1].issues[0]
    sample["current"].review_history = deepcopy(sample["parent"].review_history)
    sample["current"].revision_notes[issue.issue_id] = RevisionNote(
        status="cannot_fix", explanation="SYNTHETIC unresolved later relevance failure"
    )
    result, _, _ = run(sample, applicability)
    assert result.decision == "revise" and result.issues == rule_review(sample["current"])
    assert not sample["kwargs"]["log_path"].exists()


def test_other_rules_still_go_through_the_original_gate(sample, monkeypatch):
    rules = rule_review(sample["current"])
    extra = ReviewIssue(
        issue_id="independent-blocker",
        card_id=sample["current"].card_id,
        field="format",
        claim="SYNTHETIC independent failure",
        issue_type="format",
        severity="major",
        target="research",
        source="rule",
    )
    monkeypatch.setattr("sage_vllm_daily.review.loop.rule_review", lambda *a, **k: rules + [extra])
    result, _, _ = run(sample, build(sample))
    assert (
        result.decision == "revise"
        and len(result.issues) == 1
        and result.issues[0].claim == extra.claim
    )
    event = json.loads(sample["kwargs"]["log_path"].read_text("utf-8"))
    assert event["resulting_original_gate_verdict"] == result.model_dump(mode="json")


def test_new_measurement_fingerprint_is_not_implicitly_authorized(sample):
    sample["current"].evidence_items.append(
        sample["context"].model_copy(
            update={
                "item_id": "another-signal",
                "text": "SYNTHETIC: ANN query latency is 48 ms on another vector workload.",
            }
        )
    )
    rules = rule_review(sample["current"])
    assert len(rules) == 2
    result, _, _ = run(sample, build(sample))
    assert result.decision == "revise" and len(result.issues) == 1
    assert result.issues[0].fingerprint != sample["auth"]["entries"][0]["rule_fingerprint"]


def test_rule_only_and_fake_reviewer_cannot_claim_native_support(sample):
    applicability = build(sample)
    assert (
        CompositeReviewer(rule_applicability=applicability).review(sample["current"], 1).decision
        == "revise"
    )

    class FakeReviewer:
        def review(self, card, round):
            return ReviewVerdict(
                card_id=card.card_id,
                round=round,
                decision="pass",
                issues=[],
                claim_checks=[
                    ClaimCheck(
                        field="relevance",
                        claim=json.dumps(
                            {"relevant": False, "relevance_reason": card.analysis.relevance_reason},
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                        verdict="supported",
                        evidence_item_ids=["abstract-signal", "scope-context"],
                    )
                ],
            )

    result = CompositeReviewer(FakeReviewer(), rule_applicability=applicability).review(
        sample["current"], 1
    )
    assert result.decision == "revise" and not sample["kwargs"]["log_path"].exists()


@pytest.mark.parametrize(
    "mutation",
    [
        "no_call",
        "copied_verdict",
        "changed_claim",
        "changed_source",
        "changed_authorization",
        "other_reviewer",
    ],
)
def test_exact_call_identity_and_unchanged_input_are_required(sample, mutation):
    applicability = build(sample)
    client, reviewer, _ = critic(sample)
    with client:
        view = _clean_review_input(sample["current"])
        verdict = (
            reviewer.review(view, 1)
            if mutation == "no_call"
            else applicability.call_native(view, 1, native_reviewer=reviewer)
        )
    if mutation == "copied_verdict":
        verdict = verdict.model_copy(deep=True)
    elif mutation == "changed_claim":
        sample["current"].analysis.relevance_reason += " altered"
    elif mutation == "changed_source":
        sample["current"].evidence_items[-1].text += " altered"
    elif mutation == "changed_authorization":
        applicability.authorization["reviewer"] = "Changed author"
    elif mutation == "other_reviewer":
        reviewer = _BudgetReviewer(reviewer.reviewer, reviewer.budget)
    rules = rule_review(sample["current"])
    assert (
        applicability.resolve(sample["current"], verdict, rules, native_reviewer=reviewer) == rules
    )
    assert not sample["kwargs"]["log_path"].exists()


def test_actual_call_receipt_is_one_use_and_record_must_equal_original_gate(sample):
    applicability = build(sample)
    client, reviewer, _ = critic(sample)
    rules = rule_review(sample["current"])
    with client:
        verdict = applicability.call_native(
            _clean_review_input(sample["current"]), 1, native_reviewer=reviewer
        )
    kept = applicability.resolve(sample["current"], verdict, rules, native_reviewer=reviewer)
    assert kept == []
    assert (
        applicability.resolve(sample["current"], verdict, rules, native_reviewer=reviewer) == rules
    )
    fake = verdict.model_copy(update={"decision": "revise"})
    with pytest.raises(ValueError, match="original gate"):
        applicability.record_result(sample["current"], fake)
    assert not sample["kwargs"]["log_path"].exists()


@pytest.mark.parametrize(
    "mutation",
    [
        "parent_sha",
        "manifest_sha",
        "policy_sha",
        "line_sha",
        "unknown_card",
        "true_parent",
        "already_passed",
        "no_original_issue",
        "sticky",
        "bad_fingerprint",
        "signal_not_parent",
        "context_not_supplied",
        "context_abstract",
        "same_item",
        "wrong_version",
        "unofficial_host",
        "unofficial_port",
        "double_slash_path",
        "query_url",
        "truncated_signal",
        "truncated_context",
        "text_sha",
        "quote",
        "coordinates",
        "source_rebind",
        "unknown_field",
        "naive_time",
        "bad_time_type",
    ],
)
def test_authorization_failures_write_nothing(sample, mutation):
    entry = sample["auth"]["entries"][0]
    parent, context = sample["parent"], sample["context"]
    if mutation == "parent_sha":
        sample["auth"]["parent_cards_sha256"] = "d" * 64
    elif mutation == "manifest_sha":
        sample["auth"]["parent_report_manifest_sha256"] = "d" * 64
    elif mutation == "policy_sha":
        sample["auth"]["paper_policy_sha256"] = "d" * 64
    elif mutation == "line_sha":
        entry["parent_line_sha256"] = "d" * 64
    elif mutation == "unknown_card":
        entry["card_id"] = "unknown"
    elif mutation == "true_parent":
        parent.analysis.relevant = True
    elif mutation == "already_passed":
        parent.review_status, parent.final_status = "auto_passed", "passed"
    elif mutation == "no_original_issue":
        parent.review_history[-1].issues = []
    elif mutation == "sticky":
        parent.revision_notes[parent.review_history[-1].issues[0].issue_id] = RevisionNote(
            status="cannot_fix", explanation="SYNTHETIC unresolved sticky finding"
        )
    elif mutation == "bad_fingerprint":
        entry["rule_fingerprint"] = "d" * 64
    elif mutation == "signal_not_parent":
        parent.evidence_items = []
    elif mutation == "context_not_supplied":
        sample["kwargs"].pop("source_items")
    elif mutation == "context_abstract":
        context.source_type = "arxiv_abstract"
    elif mutation == "same_item":
        entry["fulltext_context"]["item_id"] = entry["signal_item"]["item_id"]
    elif mutation in {
        "wrong_version",
        "unofficial_host",
        "unofficial_port",
        "double_slash_path",
        "query_url",
    }:
        context.locator = (
            context.locator.replace("v1", "v2")
            if mutation == "wrong_version"
            else context.locator.replace("arxiv.org", "example.invalid")
            if mutation == "unofficial_host"
            else context.locator.replace("arxiv.org", "arxiv.org:1234")
            if mutation == "unofficial_port"
            else context.locator.replace("/html/", "//html/")
            if mutation == "double_slash_path"
            else context.locator.replace("#S1", "?unsafe=1#S1")
        )
        entry["fulltext_context"]["locator"] = context.locator
    elif mutation == "truncated_signal":
        parent.evidence_items[0].truncated = True
    elif mutation == "truncated_context":
        context.truncated = True
    elif mutation == "text_sha":
        entry["fulltext_context"]["text_sha256"] = "d" * 64
    elif mutation == "quote":
        entry["fulltext_context"]["quote"] = "not an actual quote"
    elif mutation == "coordinates":
        entry["fulltext_context"]["start"] = -1
    elif mutation == "source_rebind":
        sample["kwargs"]["source_items"][parent.card_id].append(
            parent.evidence_items[0].model_copy(update={"text": "changed source"})
        )
    elif mutation == "unknown_field":
        entry["override"] = True
    elif mutation == "naive_time":
        sample["auth"]["reviewed_at"] = "2025-12-03T01:00:00"
    elif mutation == "bad_time_type":
        sample["auth"]["reviewed_at"] = None
    with pytest.raises(ValueError):
        build(sample)
    assert not sample["kwargs"]["log_path"].exists()


def test_log_cannot_overwrite_or_silently_accept_external_changes(sample):
    path = sample["kwargs"]["log_path"]
    path.write_text("original\n", "utf-8")
    with pytest.raises(ValueError, match="must be new"):
        build(sample)
    path.unlink()
    applicability = build(sample)
    first, _, _ = run(sample, applicability)
    assert first.decision == "pass"
    path.write_text("external change\n", "utf-8")
    with pytest.raises(ValueError, match="log changed"):
        run(sample, applicability)
    assert path.read_text("utf-8") == "external change\n"


def test_gate_decision_is_not_written_by_applicability(sample):
    applicability = build(sample)
    client, reviewer, _ = critic(sample)
    with client:
        verdict = applicability.call_native(
            _clean_review_input(sample["current"]), 1, native_reviewer=reviewer
        )
    kept = applicability.resolve(
        sample["current"], verdict, rule_review(sample["current"]), native_reviewer=reviewer
    )
    assert not sample["kwargs"]["log_path"].exists()
    result = _gate(sample["current"], verdict, kept)
    applicability.record_result(sample["current"], result)
    assert json.loads(sample["kwargs"]["log_path"].read_text("utf-8"))[
        "resulting_original_gate_verdict"
    ] == result.model_dump(mode="json")
