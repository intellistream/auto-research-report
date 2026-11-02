"""Stage 1: one analysis identity per source version, and paper events without PR fields.

These tests drive the production operators offline. They assert the handoff contract
itself -- what a unit is, which events it covers, what a paper card may claim -- not
the aggregation policy (Stage 3) or the arXiv prompt (Stage 2).
"""

import json
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256

import pytest

from sage_vllm_daily.contracts.stages import (
    AnalyzedBatch,
    EvidenceAttachment,
    PreparedInput,
)
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents, InitialAnalysisFailed
from sage_vllm_daily.operators.analysis.explode import ExplodeCards
from sage_vllm_daily.reporting import ReportProfile, compose_report
from sage_vllm_daily.schemas import (
    Analysis,
    AnalysisUnit,
    EvidenceCard,
    EvidenceItem,
    LoopGuardConfig,
    PaperEvent,
    RawEvent,
    Snapshot,
)

DAY = date(2026, 10, 24)
REPO = "vllm-project/vllm"
GUARD = LoopGuardConfig(
    max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
)


def at(hour, minute=0):
    return datetime(2026, 10, 24, hour, minute, tzinfo=timezone.utc)


def pr_event(event_id, event_type, when, *, pr=1, body="Fused the attention kernel."):
    return RawEvent(
        event_id=event_id,
        repository=REPO,
        pr_number=pr,
        title="Fuse attention kernel",
        url=f"https://github.com/{REPO}/pull/{pr}",
        event_type=event_type,
        occurred_at=when,
        observed_at=when + timedelta(minutes=5),
        status="open",
        body=body,
        provenance="github",
    )


def paper_event(event_id, when, *, identifier="2407.08608", version="v2"):
    suffix = version or ""
    return PaperEvent(
        event_id=event_id,
        arxiv_id=identifier,
        version=version,
        title="Paged KV cache for serving",
        url=f"https://arxiv.org/abs/{identifier}{suffix}",
        event_type="first_submission",
        occurred_at=when,
        observed_at=when + timedelta(minutes=30),
        abstract="We present a paged KV cache that raises serving throughput.",
        provenance="arxiv",
    )


def unit(events, *, version, source_type="github", identity=None):
    first = events[0]
    if identity is None:
        identity = (
            first.arxiv_id
            if isinstance(first, PaperEvent)
            else f"{first.repository}#{first.pr_number}"
        )
    return AnalysisUnit.create(
        source_type=source_type,
        source_identity=identity,
        version_identity=version,
        event_ids=[event.event_id for event in events],
        title=first.title,
        url=str(first.url),
    )


def attachment(event, *, material_id="mat-1", text="Fused the attention kernel."):
    item = EvidenceItem(
        item_id=material_id,
        source_type="pr_body",
        locator=str(event.url),
        text=text,
        retrieved_at=event.observed_at,
        retrieved_round=0,
    )
    return EvidenceAttachment(
        event_id=event.event_id,
        record_id=f"record:{event.event_id}",
        material_id=material_id,
        sha256=sha256(text.encode("utf-8")).hexdigest(),
        item=item,
    )


def analysis(quote="Fused the attention kernel."):
    return Analysis(
        relevant=True,
        category="kernel",
        problem="Redundant materialization before attention.",
        mechanism="The diff removes one copy call.",
        evidence_level="proposal",
        performance_summary=None,
        limitations=[],
        evidence_quotes=[quote],
        relevance_reason="Kernel-level change.",
    )


def prepared(events, units=(), evidence=()):
    return PreparedInput(
        snapshot=Snapshot(collection_complete=True, events=list(events)),
        events=list(events),
        units=list(units),
        evidence=list(evidence),
    ).apply_to({})


def item(event, text="Fused the attention kernel.", material_id="mat-1"):
    return EvidenceItem(
        item_id=material_id,
        source_type="pr_body",
        locator=str(event.url),
        text=text,
        retrieved_at=event.observed_at,
        retrieved_round=0,
    )


def unit_card(unit, events, *, items=(), quote="Fused the attention kernel.", **changes):
    return EvidenceCard(
        unit=unit,
        events=list(events),
        analysis=analysis(quote),
        analysis_source="fixture",
        evidence_items=list(items),
        **changes,
    )


def run_analysis(batch, annotations, checkpoint_path=None):
    node = AnalyzeEvents(annotations, None, GUARD, checkpoint_path=checkpoint_path)
    return node.execute(batch)


# --- aggregation identity ---------------------------------------------------


def test_one_unit_keeps_every_event_of_the_same_pr_version():
    events = [
        pr_event("e-opened", "opened", at(1)),
        pr_event("e-updated", "updated", at(5)),
        pr_event("e-merged", "merged", at(9)),
    ]
    merged = unit(events, version="a" * 40)
    batch = prepared(events, units=[merged], evidence=[attachment(events[0])])

    result = run_analysis(batch, {merged.unit_id: analysis()})

    cards = result["cards"]
    assert len(cards) == 1, "one version of one PR is one analysis"
    card = cards[0]
    assert card.card_id == merged.unit_id
    assert [event.event_id for event in card.events] == [
        "e-opened",
        "e-updated",
        "e-merged",
    ], "no event may be dropped by aggregation"
    assert [event.event_type for event in card.events] == ["opened", "updated", "merged"]
    AnalyzedBatch.from_batch(result)


def test_two_code_versions_of_one_pr_stay_separate():
    first = [pr_event("e-v1", "updated", at(3))]
    second = [pr_event("e-v2", "updated", at(7))]
    v1, v2 = unit(first, version="a" * 40), unit(second, version="b" * 40)
    assert v1.unit_id != v2.unit_id

    batch = prepared(
        first + second, units=[v1, v2], evidence=[attachment(first[0]), attachment(second[0])]
    )
    result = run_analysis(
        batch,
        {
            v1.unit_id: analysis(),
            v2.unit_id: analysis("Fused the attention kernel."),
        },
    )

    cards = result["cards"]
    assert [card.card_id for card in cards] == [v1.unit_id, v2.unit_id]
    assert [event.event_id for event in cards[0].events] == ["e-v1"]
    assert [event.event_id for event in cards[1].events] == ["e-v2"]


def test_unknown_version_is_never_equated_with_a_known_one():
    event = pr_event("e-1", "updated", at(3))
    known = unit([event], version="a" * 40)
    unknown = unit([event], version=None)

    assert unknown.unit_id.endswith("@unknown")
    assert unknown.version_identity is None
    assert unknown.unit_id != known.unit_id, "an unpinned version must not borrow a pinned id"


def test_units_must_partition_the_selected_events():
    a = pr_event("e-a", "opened", at(1))
    b = pr_event("e-b", "updated", at(2), pr=2)
    merged = unit([a], version="a" * 40)

    with pytest.raises(ValueError, match="every selected event"):
        prepared([a, b], units=[merged])

    # The same event claimed by two versions is how a wrong merge would look.
    with pytest.raises(ValueError, match="more than one unit"):
        prepared([a], units=[merged, unit([a], version="b" * 40)])


def test_a_unit_cannot_claim_an_event_from_another_source():
    paper = paper_event("e-paper", at(2))
    forged = AnalysisUnit(
        unit_id=f"github:{REPO}#1@{'a' * 40}",
        source_type="github",
        source_identity=f"{REPO}#1",
        version_identity="a" * 40,
        event_ids=[paper.event_id],
        title="Fuse attention kernel",
        url=f"https://github.com/{REPO}/pull/1",
    )
    with pytest.raises(ValueError, match="github"):
        prepared([paper], units=[forged])


# --- papers ----------------------------------------------------------------


def test_a_paper_unit_carries_no_pull_request_fields():
    paper = paper_event("e-paper", at(2))
    papers = unit([paper], version="v2", source_type="arxiv", identity="2407.08608")
    batch = prepared(
        [paper],
        units=[papers],
        evidence=[attachment(paper, material_id="mat-paper", text=str(paper.abstract))],
    )

    result = run_analysis(batch, {papers.unit_id: analysis(str(paper.abstract))})

    card = result["cards"][0]
    assert card.unit.source_type == "arxiv"
    assert card.unit.source_identity == "2407.08608"
    assert not hasattr(card.events[0], "pr_number"), "a paper must not fake PR identity"
    assert not hasattr(card.events[0], "repository")


def test_paper_only_and_mixed_batches_are_legal():
    paper = paper_event("e-paper", at(2))
    gh = pr_event("e-gh", "opened", at(4))
    papers = unit([paper], version="v2", source_type="arxiv", identity="2407.08608")
    pulls = unit([gh], version="a" * 40)

    paper_only = prepared([paper], units=[papers])
    assert len(paper_only["events"]) == 1

    mixed = prepared([paper, gh], units=[papers, pulls])
    assert [event.source_type for event in mixed["events"]] == ["arxiv", "github"]


def test_a_paper_event_must_name_the_version_it_was_observed_at():
    with pytest.raises(ValueError, match="version"):
        PaperEvent(
            event_id="e",
            arxiv_id="2407.08608",
            version=None,
            title="t",
            url="https://arxiv.org/abs/2407.08608v2",
            event_type="first_submission",
            occurred_at=at(1),
            observed_at=at(2),
            abstract="a",
            provenance="arxiv",
        )


# --- failure, serialization, legacy ---------------------------------------


def test_analysis_failure_is_accounted_per_unit(tmp_path):
    first = [pr_event("e-1", "opened", at(1))]
    second = [pr_event("e-2", "updated", at(2), pr=2)]
    u1, u2 = unit(first, version="a" * 40), unit(second, version="b" * 40)
    batch = prepared(first + second, units=[u1, u2], evidence=[attachment(first[0])])
    path = tmp_path / "analysis.json"

    with pytest.raises(InitialAnalysisFailed) as failure:
        run_analysis(batch, {u1.unit_id: analysis()}, checkpoint_path=path)

    checkpoint = failure.value.checkpoint
    assert [card.card_id for card in checkpoint.cards] == [u1.unit_id]
    assert [item.event_id for item in checkpoint.failures] == [u2.unit_id]
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["status"] == "failed"
    assert saved["failures"][0]["event_id"] == u2.unit_id
    manifest = json.loads(path.with_name("manifest.json").read_text(encoding="utf-8"))
    assert manifest["failed_stage"] == "analysis"


def test_a_unit_card_round_trips_through_json():
    events = [pr_event("e-1", "opened", at(1)), pr_event("e-2", "merged", at(9))]
    merged = unit(events, version="a" * 40)
    card = unit_card(merged, events, items=[item(events[0])])

    restored = EvidenceCard.model_validate_json(card.model_dump_json())
    assert restored == card
    assert restored.card_id == merged.unit_id


def test_a_card_is_either_event_scoped_or_unit_scoped():
    event = pr_event("e-1", "opened", at(1))
    merged = unit([event], version="a" * 40)

    with pytest.raises(ValueError, match="exactly one"):
        EvidenceCard(analysis=analysis(), analysis_source="fixture")
    with pytest.raises(ValueError, match="exactly one"):
        EvidenceCard(event=event, unit=merged, analysis=analysis(), analysis_source="fixture")
    with pytest.raises(ValueError, match="unit.event_ids"):
        EvidenceCard(unit=merged, events=[], analysis=analysis(), analysis_source="fixture")


def test_legacy_snapshot_input_is_unchanged(examples, snapshot):
    annotations = json.loads((examples / "annotations.json").read_text(encoding="utf-8"))
    events = [event for event in snapshot.events if event.event_id in annotations][:1]
    batch = {
        "snapshot": snapshot,
        "events": events,
    }
    PreparedInput.from_batch(batch).apply_to(batch)

    result = run_analysis(batch, annotations)

    # One event, one card, and the card still names the event itself.
    assert result["cards"][0].card_id == events[0].event_id
    assert result["cards"][0].unit is None
    assert "units" not in batch or batch["units"] == []


# --- downstream ------------------------------------------------------------


def test_model_analysis_of_a_unit_is_refused_not_silently_degraded():
    event = pr_event("e-1", "opened", at(1))
    merged = unit([event], version="a" * 40)
    batch = prepared([event], units=[merged])

    node = AnalyzeEvents(None, object(), GUARD)
    with pytest.raises(ValueError, match="unit"):
        node.execute(batch)


def test_review_accepts_a_unit_card():
    events = [pr_event("e-1", "opened", at(1)), pr_event("e-2", "merged", at(9))]
    merged = unit(events, version="a" * 40)
    card = unit_card(merged, events, items=[item(events[0])])

    from sage_vllm_daily.review.rules import rule_review

    issues = rule_review(card, profile=ReportProfile())

    assert card.card_id == merged.unit_id
    assert all(issue.card_id == merged.unit_id for issue in issues)


def test_explode_keeps_a_unit_card_without_inventing_a_body_item():
    events = [pr_event("e-1", "opened", at(1)), pr_event("e-2", "merged", at(9))]
    merged = unit(events, version="a" * 40)
    card = unit_card(merged, events, items=[item(events[0])])
    batch = {
        "cards": [card],
        "events": events,
        "snapshot": Snapshot(collection_complete=True, events=events),
        "units": [merged],
        "body_semantics": "single_material",
    }

    message = ExplodeCards("run", GUARD).execute(batch)[0]

    # The card keeps exactly what it was handed: no synthesized "#body" item, because
    # a unit has no single verbatim body to fall back on.
    assert [entry.item_id for entry in message.card.evidence_items] == ["mat-1"]
    assert message.card.card_id == merged.unit_id


def test_report_lists_every_event_of_a_unit():
    events = [pr_event("e-1", "opened", at(1)), pr_event("e-2", "merged", at(9))]
    merged = unit(events, version="a" * 40)
    card = unit_card(
        merged, events, items=[item(events[0])], review_status="auto_passed", final_status="passed"
    )

    report = compose_report(
        DAY,
        [card],
        synthetic=False,
        collection_complete=True,
        collection_notes=[],
        profile=ReportProfile(),
    )

    rendered = json.dumps(report.model_dump(mode="json"), ensure_ascii=False)
    assert "opened" in rendered and "merged" in rendered, "the day's events must survive"
    assert merged.source_identity in rendered


def test_a_paper_card_reaches_the_publications_section():
    paper = paper_event("e-paper", at(2))
    papers = unit([paper], version="v2", source_type="arxiv", identity="2407.08608")
    card = unit_card(
        papers,
        [paper],
        items=[item(paper, text=str(paper.abstract), material_id="mat-paper")],
        quote=str(paper.abstract),
        review_status="auto_passed",
        final_status="passed",
    )

    from sage_vllm_daily.reporting import card_section

    assert card_section(card) == "publications"
