import hashlib
import json
from copy import deepcopy
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from sage_vllm_daily.collectors.snapshot import select_events
from sage_vllm_daily.evidence import EvidenceCardV2 as BaseEvidenceCardV2
from sage_vllm_daily.schemas import (
    Analysis,
    ClaimCheck,
    Contract,
    EvidenceCard,
    EvidenceCardV2,
    EvidenceItem,
    LoopGuardConfig,
    RawEvent,
    ReviewIssue,
    ReviewState,
    ReviewVerdict,
    RevisionNote,
    SearchOutcome,
    card_content_hash,
)

REVIEW_EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "review"


def review_card_data():
    return json.loads((REVIEW_EXAMPLES / "correct.json").read_text(encoding="utf-8"))


def issue_data(**updates):
    return {
        "issue_id": "issue-1",
        "card_id": "synthetic-review-correct",
        "field": "performance",
        "claim": "Throughput improved by 20%.",
        "issue_type": "overclaim",
        "target": "research",
        "severity": "major",
        "source": "rule",
        **updates,
    }


def verdict_data(**updates):
    return {
        "card_id": "synthetic-review-correct",
        "round": 0,
        "decision": "revise",
        "issues": [issue_data()],
        "claim_checks": [],
        **updates,
    }


def budget_data(**updates):
    return {
        "max_tokens_per_card": 10000,
        "max_tool_calls_per_card": 20,
        "max_seconds_per_card": 120,
        **updates,
    }


def test_beijing_window_includes_start_excludes_end(snapshot):
    events = select_events(snapshot.events, date(2026, 10, 24))
    assert [event.pr_number for event in events] == [1, 2, 3]


def test_replayed_event_is_not_duplicated(snapshot):
    event = snapshot.events[0]
    assert select_events([event, event], date(2026, 10, 24)) == [event]


def test_conflicting_duplicate_fails(snapshot):
    event = snapshot.events[0]
    conflict = event.model_copy(update={"status": "merged"})
    with pytest.raises(ValueError, match="Conflicting"):
        select_events([event, conflict], date(2026, 10, 24))


def test_timezone_is_required(snapshot):
    data = snapshot.events[0].model_dump(mode="json")
    data["occurred_at"] = "2026-10-24T00:00:00"
    with pytest.raises(ValidationError):
        RawEvent.model_validate(data)


def test_real_event_cannot_point_at_another_pr(snapshot):
    data = snapshot.events[0].model_dump(mode="json")
    data.update(provenance="github", url="https://github.com/vllm-project/vllm/pull/99")
    with pytest.raises(ValidationError, match="PR URL"):
        RawEvent.model_validate(data)


def test_fabricated_quote_is_rejected(snapshot, annotation):
    annotation["evidence_quotes"] = ["Throughput improved by 99 percent."]
    with pytest.raises(ValidationError, match="verbatim"):
        EvidenceCard(
            event=snapshot.events[0], analysis=Analysis(**annotation), analysis_source="fixture"
        )


def test_relevant_card_requires_nonempty_evidence(annotation):
    annotation["evidence_quotes"] = ["  "]
    with pytest.raises(ValidationError, match="source quote"):
        Analysis(**annotation)


@pytest.mark.parametrize(
    "source_type",
    [
        "pr_body",
        "review_comment",
        "issue_comment",
        "diff",
        "arxiv_abstract",
        "arxiv_section",
        "arxiv_table",
    ],
)
def test_evidence_source_types_and_exact_text(source_type):
    data = review_card_data()["evidence_items"][0]
    data.update(source_type=source_type, text="  verbatim\nexcerpt  ")
    item = EvidenceItem.model_validate(data)
    assert item.text == data["text"]
    assert EvidenceItem.model_validate_json(item.model_dump_json()) == item


@pytest.mark.parametrize(
    "field,value",
    [
        ("retrieved_at", "2026-10-28T00:00:00"),
        ("retrieved_round", -1),
        ("retrieved_round", True),
        ("retrieved_round", 1.5),
        ("source_type", "blog"),
        ("item_id", ""),
        ("locator", "  "),
        ("text", "\n"),
    ],
)
def test_evidence_item_invalid_values(field, value):
    data = review_card_data()["evidence_items"][0]
    data[field] = value
    with pytest.raises(ValidationError):
        EvidenceItem.model_validate(data)


@pytest.mark.parametrize("target", ["research", "human", "search"])
def test_issue_routing_and_fingerprint_roundtrip(target):
    data = issue_data(
        target=target, search_hint="Find a serving benchmark" if target == "search" else None
    )
    issue = ReviewIssue.model_validate(data)
    assert issue.fingerprint == ReviewIssue.make_fingerprint(
        issue.field, issue.issue_type, issue.claim
    )
    assert ReviewIssue.model_validate_json(issue.model_dump_json()) == issue


@pytest.mark.parametrize("hint", [None, "", "  "])
def test_search_requires_nonblank_hint(hint):
    with pytest.raises(ValidationError):
        ReviewIssue.model_validate(issue_data(target="search", search_hint=hint))
    data = issue_data(target="search")
    with pytest.raises(ValidationError, match="search_hint"):
        ReviewIssue.model_validate(data)


def test_fingerprint_is_stable_and_does_not_hide_changed_numbers():
    fingerprint = ReviewIssue.make_fingerprint
    expected = hashlib.sha256(b'["performance","overclaim","throughput 20%"]').hexdigest()
    assert fingerprint("performance", "overclaim", "Throughput 20%") == expected
    assert fingerprint("performance", "overclaim", "  ＴＨＲＯＵＧＨＰＵＴ\n２０％  ") == expected
    for field, issue_type, claim in [
        ("mechanism", "overclaim", "throughput 20%"),
        ("performance", "number_mismatch", "throughput 20%"),
        ("performance", "overclaim", "throughput 30%"),
        ("performance", "overclaim", "throughput -20%"),
    ]:
        assert fingerprint(field, issue_type, claim) != expected
    first = ReviewIssue.model_validate(issue_data())
    second = ReviewIssue.model_validate(
        issue_data(issue_id="new-id", card_id="another-card", source="llm", severity="minor")
    )
    assert first.fingerprint == second.fingerprint


@pytest.mark.parametrize("fingerprint", ["bad", "", "0" * 64])
def test_supplied_fingerprint_must_match(fingerprint):
    with pytest.raises(ValidationError):
        ReviewIssue.model_validate(issue_data(fingerprint=fingerprint))


@pytest.mark.parametrize("severity", ["blocker", "major"])
def test_pass_rejects_blocking_issues(severity):
    with pytest.raises(ValidationError, match="blocker/major"):
        ReviewVerdict.model_validate(
            verdict_data(decision="pass", issues=[issue_data(severity=severity)])
        )


@pytest.mark.parametrize("issues", [[], [issue_data(severity="minor")]])
def test_pass_accepts_zero_or_minor_issues(issues):
    assert (
        ReviewVerdict.model_validate(verdict_data(decision="pass", issues=issues)).decision
        == "pass"
    )


@pytest.mark.parametrize("reason", [None, "", "\t"])
def test_escalate_requires_reason(reason):
    with pytest.raises(ValidationError):
        ReviewVerdict.model_validate(verdict_data(decision="escalate", escalate_reason=reason))


def test_budget_escalation_can_have_no_issues():
    verdict = ReviewVerdict.model_validate(
        verdict_data(decision="escalate", issues=[], escalate_reason="Token budget exhausted")
    )
    assert ReviewVerdict.model_validate_json(verdict.model_dump_json()) == verdict


@pytest.mark.parametrize(
    "change",
    [
        {"issues": [issue_data(card_id="other")]},
        {"issues": [issue_data(), issue_data()]},
        {"round": -1},
        {"round": True},
        {"decision": "approved"},
    ],
)
def test_invalid_verdict_identity_and_round(change):
    with pytest.raises(ValidationError):
        ReviewVerdict.model_validate(verdict_data(**change))


@pytest.mark.parametrize("verdict", ["supported", "partial", "unsupported"])
def test_claim_checks(verdict):
    data = dict(
        claim="20% lower latency",
        field="performance",
        verdict=verdict,
        evidence_item_ids=["excerpt"],
    )
    assert ClaimCheck.model_validate(data).verdict == verdict
    data["evidence_item_ids"] = []
    if verdict == "unsupported":
        assert ClaimCheck.model_validate(data).evidence_item_ids == []
        with pytest.raises(ValidationError, match="unsupported"):
            ReviewVerdict.model_validate(
                verdict_data(decision="pass", issues=[], claim_checks=[data])
            )
    else:
        with pytest.raises(ValidationError, match="evidence_item_ids"):
            ClaimCheck.model_validate(data)


@pytest.mark.parametrize("found,new_ids", [(False, []), (True, []), (True, ["new"])])
def test_search_found_is_distinct_from_new_evidence(found, new_ids):
    outcome = SearchOutcome(issue_id="issue-1", found=found, new_item_ids=new_ids)
    assert outcome.new_item_ids == new_ids


@pytest.mark.parametrize("found,new_ids", [(False, ["new"]), (True, ["new", "new"]), ("false", [])])
def test_inconsistent_search_outcome_fails(found, new_ids):
    with pytest.raises(ValidationError):
        SearchOutcome(issue_id="issue-1", found=found, new_item_ids=new_ids)


def test_guard_defaults_and_required_budgets():
    config = LoopGuardConfig(**budget_data())
    assert (config.max_rounds, config.no_progress_rounds) == (8, 2)
    assert LoopGuardConfig(
        **budget_data(max_rounds=1, no_progress_rounds=1, max_seconds_per_card=0.1)
    )
    for field in budget_data():
        data = budget_data()
        del data[field]
        with pytest.raises(ValidationError):
            LoopGuardConfig.model_validate(data)


@pytest.mark.parametrize("field", list(LoopGuardConfig.model_fields))
@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan")])
def test_guard_requires_positive_finite_limits(field, value):
    with pytest.raises(ValidationError):
        LoopGuardConfig(**budget_data(**{field: value}))


@pytest.mark.parametrize("status", ["fixed", "weakened", "removed", "cannot_fix"])
def test_revision_notes_require_explanations(status):
    assert RevisionNote(status=status, explanation="Retained only the measured kernel result.")
    with pytest.raises(ValidationError):
        RevisionNote(status=status, explanation=" ")


@pytest.mark.parametrize(
    "model,data",
    [
        (EvidenceItem, review_card_data()["evidence_items"][0]),
        (ReviewIssue, issue_data()),
        (ReviewVerdict, verdict_data()),
        (
            ClaimCheck,
            dict(
                claim="Unmeasured", field="performance", verdict="unsupported", evidence_item_ids=[]
            ),
        ),
        (SearchOutcome, dict(issue_id="i", found=False, new_item_ids=[])),
        (LoopGuardConfig, budget_data()),
        (RevisionNote, dict(status="fixed", explanation="Corrected")),
        (ReviewState, {}),
        (EvidenceCardV2, review_card_data()),
    ],
)
def test_loop_contracts_forbid_extra_fields(model, data):
    assert issubclass(model, Contract)
    with pytest.raises(ValidationError, match="extra_forbidden"):
        model.model_validate({**data, "unexpected": "must not be ignored"})


def test_old_v1_cards_parse_without_migration(snapshot, annotation):
    data = dict(
        event=snapshot.events[0].model_dump(mode="json"),
        analysis=annotation,
        analysis_source="fixture",
    )
    card = EvidenceCard.model_validate(data)
    assert card.card_id == card.event.event_id
    assert (
        card.round == 0 and card.final_status == "pending" and card.review_status == "needs_review"
    )
    assert card.evidence_items == card.review_history == [] and card.revision_notes == {}
    assert EvidenceCard.model_validate_json(card.model_dump_json()) == card
    other = EvidenceCard.model_validate(data)
    card.revision_notes["i"] = RevisionNote(status="fixed", explanation="Changed")
    assert other.revision_notes == {}


def test_old_v2_cards_keep_source_and_measurement_validation(examples):
    for path in (examples / "evidence").glob("*.json"):
        if path.name == "manifest.json":
            continue
        old = BaseEvidenceCardV2.model_validate_json(path.read_text(encoding="utf-8"))
        card = EvidenceCardV2.model_validate(old.model_dump(mode="json"))
        assert isinstance(card, BaseEvidenceCardV2)
        assert card.sources == old.sources and card.measurements == old.measurements
        assert card.round == 0 and card.review_history == [] and card.final_status == "pending"
        assert card_content_hash(old) == card_content_hash(card)
    data = review_card_data()
    data["sources"][0]["content"] += "tampering"
    with pytest.raises(ValidationError, match="sha256"):
        EvidenceCardV2.model_validate(data)
    data = review_card_data()
    data["problem"]["evidence_ids"] = ["missing"]
    with pytest.raises(ValidationError, match="Unknown evidence"):
        EvidenceCardV2.model_validate(data)


def test_v1_can_quote_newly_retrieved_evidence(snapshot, annotation):
    item = review_card_data()["evidence_items"][0]
    annotation["evidence_quotes"] = [item["text"]]
    card = EvidenceCard(
        event=snapshot.events[0],
        analysis=annotation,
        analysis_source="fixture",
        evidence_items=[item],
    )
    assert card.analysis.evidence_quotes == [item["text"]]


def test_review_history_and_revision_notes_roundtrip():
    data = review_card_data()
    data.update(
        round=1,
        review_history=[verdict_data(), verdict_data(round=1, decision="pass", issues=[])],
        revision_notes={
            "issue-1": dict(status="weakened", explanation="Restricted claim to microbenchmark.")
        },
        final_status="passed",
        review_status="auto_passed",
    )
    card = EvidenceCardV2.model_validate(data)
    assert EvidenceCardV2.model_validate_json(card.model_dump_json()) == card
    data.update(final_status="escalated", review_status="escalated")
    data["review_history"][-1] = verdict_data(
        round=1, decision="escalate", escalate_reason="Budget exhausted"
    )
    assert EvidenceCardV2.model_validate(data).final_status == "escalated"


@pytest.mark.parametrize(
    "failure",
    [
        "duplicate_item",
        "future_item",
        "wrong_card",
        "future_review",
        "repeated_round",
        "reverse_round",
        "unknown_item",
        "future_reference",
    ],
)
def test_review_history_rejects_invalid_references(failure):
    data = review_card_data()
    data["round"] = 1
    data["review_history"] = [verdict_data()]
    if failure == "duplicate_item":
        data["evidence_items"] *= 2
    elif failure == "future_item":
        data["evidence_items"][0]["retrieved_round"] = 2
    elif failure == "wrong_card":
        data["review_history"] = [verdict_data(card_id="other", issues=[])]
    elif failure == "future_review":
        data["review_history"][0]["round"] = 2
    elif failure in {"repeated_round", "reverse_round"}:
        data["review_history"] = [
            verdict_data(round=1),
            verdict_data(round=1 if failure == "repeated_round" else 0),
        ]
    else:
        data["review_history"][0]["claim_checks"] = [
            dict(
                claim="20% lower latency",
                field="performance",
                verdict="supported",
                evidence_item_ids=["missing" if failure == "unknown_item" else "excerpt"],
            )
        ]
        if failure == "future_reference":
            data["evidence_items"][0]["retrieved_round"] = 1
    with pytest.raises(ValidationError):
        EvidenceCardV2.model_validate(data)


def test_three_review_fixtures_encode_deliberate_semantic_errors():
    expected = json.loads((REVIEW_EXAMPLES / "expected-verdicts.json").read_text(encoding="utf-8"))
    assert set(expected) == {"correct", "overclaim", "number_mismatch"}
    cards = {}
    for name, verdict in expected.items():
        card = EvidenceCardV2.model_validate_json(
            (REVIEW_EXAMPLES / f"{name}.json").read_text(encoding="utf-8")
        )
        review = ReviewVerdict.model_validate(verdict)
        assert review.card_id == card.card_id
        assert card.review_status == "needs_review" and card.final_status == "pending"
        EvidenceCardV2.model_validate({**card.model_dump(mode="json"), "review_history": [verdict]})
        if name == "correct":
            assert review.decision == "pass" and not review.issues
            assert card.measurements[0].improvement_percent() == 20
        else:
            assert review.decision == "revise" and review.issues[0].issue_type == name
        cards[name] = card
    assert len({card.sources[0].sha256 for card in cards.values()}) == 1
    assert cards["overclaim"].effects[0].text == "End-to-end throughput improved by 20%."
    assert "End-to-end throughput was not measured." in cards["overclaim"].evidence_items[0].text
    assert cards["number_mismatch"].measurements[0].optimized == 70
    assert "optimized 80 us" in cards["number_mismatch"].evidence_items[0].text


def test_content_hash_excludes_loop_state_and_source_bookkeeping():
    card = EvidenceCardV2.model_validate(review_card_data())
    data = card.model_dump(mode="json")
    data.update(
        card_id="another-card",
        title="Another title",
        round=3,
        final_status="escalated",
        review_status="escalated",
        annotation_origin="llm",
    )
    data["evidence_items"][0]["retrieved_round"] = 2
    data["evidence_items"][0]["locator"] = "Section 4"
    data["revision_notes"] = {"i": dict(status="cannot_fix", explanation="Need data")}
    data["review_history"] = [
        verdict_data(
            card_id="another-card",
            round=3,
            decision="escalate",
            issues=[],
            escalate_reason="Budget",
        )
    ]
    data["measurements"][0]["measurement_id"] = "renumbered"
    assert card_content_hash(EvidenceCardV2.model_validate(data)) == card_content_hash(card)
    assert len(card_content_hash(card)) == 64
    assert card_content_hash(
        EvidenceCardV2.model_validate(dict(reversed(data.items())))
    ) == card_content_hash(card)


@pytest.mark.parametrize(
    "field",
    [
        "relevant",
        "relevance_reason",
        "category",
        "problem",
        "mechanism",
        "effects",
        "measurements",
        "limitations",
        "unknowns",
    ],
)
def test_content_hash_detects_v2_analysis_changes(field):
    card = EvidenceCardV2.model_validate(review_card_data())
    data = card.model_dump(mode="json")
    if field == "relevant":
        data[field] = False
    elif field == "category":
        data[field] = "memory"
    elif field == "problem":
        data[field]["text"] += " changed"
    elif field in {"mechanism", "effects"}:
        data[field][0]["text"] += " changed"
    elif field == "measurements":
        data[field][0]["conditions"]["workload"] = "2048 elements"
    elif field in {"limitations", "unknowns"}:
        data[field].append("Changed boundary")
    else:
        data[field] += " changed"
    assert card_content_hash(EvidenceCardV2.model_validate(data)) != card_content_hash(card)


def test_v1_content_hash_detects_revision_and_oscillation(snapshot, annotation):
    first = EvidenceCard(event=snapshot.events[0], analysis=annotation, analysis_source="fixture")
    data = first.model_dump(mode="json")
    data.update(round=1, model="another-model", analysis_source="llm")
    assert card_content_hash(EvidenceCard.model_validate(data)) == card_content_hash(first)
    original = deepcopy(data["analysis"])
    data["analysis"]["performance_summary"] = "Revised claim"
    assert card_content_hash(EvidenceCard.model_validate(data)) != card_content_hash(first)
    data.update(round=2, analysis=original)
    assert card_content_hash(EvidenceCard.model_validate(data)) == card_content_hash(first)
    with pytest.raises(TypeError, match="EvidenceCard"):
        card_content_hash({})
