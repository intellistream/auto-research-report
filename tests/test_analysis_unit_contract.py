"""Unified analysis-subject contract: PRs and papers share one card shape."""

from datetime import datetime, timezone
from hashlib import sha256

import pytest
from pydantic import ValidationError

from sage_vllm_daily.contracts.stages import (
    AnalysisCheckpoint,
    AnalysisFailure,
    AnalyzedBatch,
    EvidenceAttachment,
    PreparedInput,
)
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
from sage_vllm_daily.reporting import ReportProfile, card_section, entry_from_card
from sage_vllm_daily.schemas import (
    Analysis,
    EvidenceCard,
    EvidenceItem,
    LoopGuardConfig,
    PaperEvent,
    PaperSubject,
    PullRequestActivity,
    PullRequestSubject,
    PullRequestVersion,
    RawEvent,
    Snapshot,
)

REPO = "vllm-project/vllm"
GUARD = LoopGuardConfig(
    max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
)


def at(hour):
    return datetime(2026, 10, 24, hour, tzinfo=timezone.utc)


def pr_event(event_id="github:pull:vllm-project/vllm:1:opened"):
    return RawEvent(
        event_id=event_id,
        repository=REPO,
        pr_number=1,
        title="Fuse attention kernel",
        url=f"https://github.com/{REPO}/pull/1",
        event_type="opened",
        occurred_at=at(1),
        observed_at=at(2),
        status="open",
        body="Fused the attention kernel.",
        provenance="github",
    )


def pr_subject(event=None):
    event = event or pr_event()
    return PullRequestSubject(
        subject_id=f"github:pull:{REPO}:1",
        repository=REPO,
        pr_number=1,
        title=event.title,
        url=event.url,
        status=event.status,
        observed_at=event.observed_at,
        body=event.body,
        provenance="github",
        version=PullRequestVersion(
            base_sha="a" * 40,
            head_sha="b" * 40,
            selection="observed_record_without_patch",
        ),
        activity_events=[
            PullRequestActivity(
                event_id=event.event_id,
                event_type="opened",
                occurred_at=event.occurred_at,
                response_id="response:pr",
                locator=str(event.url),
                time_basis="created_at",
            )
        ],
    )


def paper_event(event_id="arxiv:2407.08608:v2:first_submission", *, version="v2"):
    return PaperEvent(
        event_id=event_id,
        arxiv_id="2407.08608",
        version=version,
        title="Paged KV cache for serving",
        url=f"https://arxiv.org/abs/2407.08608{version or ''}",
        event_type="first_submission",
        occurred_at=at(3),
        observed_at=at(4),
        abstract="We present a paged KV cache that raises serving throughput.",
        provenance="arxiv",
    )


def paper_subject(events=None):
    events = list(events or [paper_event()])
    return PaperSubject(
        subject_id="arxiv:2407.08608@v2",
        arxiv_id="2407.08608",
        version="v2",
        title=events[0].title,
        url=events[0].url,
        observed_at=max(event.observed_at for event in events),
        provenance="arxiv",
        activity_events=events,
    )


def evidence(subject_id, text, *, source_type, locator, material_id):
    item = EvidenceItem(
        item_id=material_id,
        source_type=source_type,
        locator=locator,
        text=text,
        retrieved_at=at(5),
        retrieved_round=0,
    )
    return EvidenceAttachment(
        event_id=subject_id,
        record_id="record:1",
        material_id=material_id,
        sha256=sha256(text.encode()).hexdigest(),
        item=item,
    )


def analysis(quote):
    return Analysis(
        relevant=True,
        relevance_reason="Relevant systems work.",
        category="kernel",
        problem="Redundant work.",
        mechanism="The implementation removes it.",
        evidence_level="proposal",
        performance_summary=None,
        limitations=[],
        evidence_quotes=[quote],
    )


def test_paper_subject_requires_one_identifier_and_version():
    event = paper_event()
    subject = paper_subject([event])
    assert subject.event_id == "arxiv:2407.08608@v2"
    with pytest.raises(ValidationError, match="identifier and version"):
        PaperSubject.model_validate({**subject.model_dump(), "subject_id": "arxiv:2407.08608@v1"})
    with pytest.raises(ValidationError, match="must match"):
        paper_subject([paper_event(version="v1")])


def test_mixed_subjects_partition_selected_events_without_duplicate_models():
    pull_event, paper = pr_event(), paper_event()
    prepared = PreparedInput(
        snapshot=Snapshot(collection_complete=True, events=[pull_event, paper]),
        events=[pull_event, paper],
        subjects=[pr_subject(pull_event), paper_subject([paper])],
    )
    assert [item.event_id for item in prepared.analysis_inputs()] == [
        f"github:pull:{REPO}:1",
        "arxiv:2407.08608@v2",
    ]
    assert not hasattr(prepared, "units")


def test_subjects_must_account_for_every_event_once():
    pull_event, paper = pr_event(), paper_event()
    with pytest.raises(ValidationError, match="account for every selected event"):
        PreparedInput(
            snapshot=Snapshot(collection_complete=True, events=[pull_event, paper]),
            events=[pull_event, paper],
            subjects=[pr_subject(pull_event)],
        )


def test_analysis_cards_use_the_subject_identity_and_exact_handoff():
    pull_event, paper = pr_event(), paper_event()
    pull, publication = pr_subject(pull_event), paper_subject([paper])
    pull_text = "Fused the attention kernel."
    paper_text = paper.abstract
    prepared = PreparedInput(
        snapshot=Snapshot(collection_complete=True, events=[pull_event, paper]),
        events=[pull_event, paper],
        subjects=[pull, publication],
        evidence=[
            evidence(
                pull.subject_id,
                pull_text,
                source_type="pr_body",
                locator=str(pull.url),
                material_id="material:pr",
            ),
            evidence(
                publication.subject_id,
                paper_text,
                source_type="arxiv_abstract",
                locator=str(publication.url),
                material_id="material:paper",
            ),
        ],
        body_semantics="flattened_summary",
    ).apply_to({})
    result = AnalyzeEvents(
        {
            pull.subject_id: analysis(pull_text).model_dump(),
            publication.subject_id: analysis(paper_text).model_dump(),
        },
        None,
        GUARD,
    ).execute(prepared)
    batch = AnalyzedBatch.from_batch(result)
    assert [card.event for card in batch.cards] == [pull, publication]
    assert [card.card_id for card in batch.cards] == [pull.subject_id, publication.subject_id]


def test_subject_card_cannot_quote_unhanded_metadata_text():
    subject = paper_subject()
    with pytest.raises(ValidationError, match="evidence quote"):
        EvidenceCard(
            event=subject,
            analysis=analysis(subject.activity_events[0].abstract),
            analysis_source="fixture",
        )


def test_checkpoint_accounts_for_subjects_not_each_activity():
    pull_event, paper = pr_event(), paper_event()
    pull, publication = pr_subject(pull_event), paper_subject([paper])
    prepared = PreparedInput(
        snapshot=Snapshot(collection_complete=True, events=[pull_event, paper]),
        events=[pull_event, paper],
        subjects=[pull, publication],
    )
    checkpoint = AnalysisCheckpoint(
        **prepared.model_dump(),
        cards=[],
        failures=[
            AnalysisFailure(event_id=pull.subject_id, error_type="ValueError"),
            AnalysisFailure(event_id=publication.subject_id, error_type="ValueError"),
        ],
    )
    assert len(checkpoint.failures) == 2


def test_report_preserves_paper_version_and_routes_to_publications():
    subject = paper_subject()
    text = subject.activity_events[0].abstract
    card = EvidenceCard(
        event=subject,
        analysis=analysis(text),
        analysis_source="fixture",
        evidence_items=[
            EvidenceItem(
                item_id="material:paper",
                source_type="arxiv_abstract",
                locator=str(subject.url),
                text=text,
                retrieved_at=at(5),
                retrieved_round=0,
            )
        ],
        review_status="auto_passed",
        final_status="passed",
    )
    assert card_section(card) == "publications"
    entry = entry_from_card(card, highlight=False, profile=ReportProfile())
    assert entry.facts["标识"] == "2407.08608"
    assert entry.facts["版本"] == "v2"


def test_legacy_raw_event_snapshot_and_card_remain_valid():
    event = pr_event()
    prepared = PreparedInput(
        snapshot=Snapshot(collection_complete=True, events=[event]),
        events=[event],
    )
    card = EvidenceCard(event=event, analysis=analysis(event.body), analysis_source="fixture")
    batch = AnalyzedBatch(**prepared.model_dump(), cards=[card])
    assert batch.analysis_inputs() == [event]
