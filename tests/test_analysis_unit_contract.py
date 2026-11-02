"""Stage 1.1: the analysis-unit contract must not claim what the handoff cannot prove.

Three questions are separated on purpose:

* a legal version ID (a commit SHA, an arXiv ``vN``);
* proven membership of an event in that version;
* a guess that two events are the same version.

Only the second may justify merging events into one analysis, and Stage 1 can only
prove it for arXiv: a ``PaperEvent`` carries its version, and the URL must agree.
No GitHub event that reaches this handoff carries a version at all -- ``RawEvent``
has no such field, and the archived ``code_revision`` events (which do carry the
commit SHA in their ID) are dropped upstream because their date membership is
``uncertain``. So a GitHub unit may not claim a version here; the witness (the
archived head commit) belongs to the Stage 3 grouping boundary.

These tests drive the production operators offline.
"""

import json
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256

import pytest

from sage_vllm_daily.contracts.stages import (
    AnalysisCheckpoint,
    AnalyzedBatch,
    EvidenceAttachment,
    PreparedInput,
)
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents, InitialAnalysisFailed
from sage_vllm_daily.operators.analysis.explode import ExplodeCards
from sage_vllm_daily.reporting import ReportProfile, card_section, compose_report, entry_from_card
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


def paper_event(event_id, when, *, identifier="2407.08608", version="v2", kind="first_submission"):
    return PaperEvent(
        event_id=event_id,
        arxiv_id=identifier,
        version=version,
        title="Paged KV cache for serving",
        url=f"https://arxiv.org/abs/{identifier}{version or ''}",
        event_type=kind,
        occurred_at=when,
        observed_at=when + timedelta(minutes=30),
        abstract="We present a paged KV cache that raises serving throughput.",
        provenance="arxiv",
    )


def unit(events, *, version=None, source_type="github", identity=None):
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
        source_type="arxiv_abstract" if isinstance(event, PaperEvent) else "pr_body",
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


def item(event, text, material_id="mat-1"):
    return EvidenceItem(
        item_id=material_id,
        source_type="arxiv_abstract" if isinstance(event, PaperEvent) else "pr_body",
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


# --- Task 1: what a GitHub unit may claim ---------------------------------


def test_a_github_unit_cannot_claim_a_version_the_handoff_cannot_prove():
    """No GitHub event reaching analysis carries a version, so a unit may not assert one."""
    event = pr_event("github:pull:vllm-project/vllm:1:opened", "opened", at(1))

    with pytest.raises(ValueError, match="version"):
        AnalysisUnit.create(
            source_type="github",
            source_identity=f"{REPO}#1",
            version_identity="a" * 40,
            event_ids=[event.event_id],
            title=event.title,
            url=str(event.url),
        )


def test_a_github_unit_without_a_version_names_its_single_event():
    """Without a proof, one event is one analysis -- and the id says which event."""
    first = pr_event("github:pull:vllm-project/vllm:1:opened", "opened", at(1))
    second = pr_event("github:pull:vllm-project/vllm:1:merged", "merged", at(9))

    opened, merged = unit([first]), unit([second])

    assert opened.unit_id.endswith(f"@unknown:{first.event_id}")
    assert opened.unit_id != merged.unit_id, "two unproven analyses must not collide"
    assert opened.version_identity is None and merged.version_identity is None


def test_unproven_events_of_one_pull_request_do_not_share_a_unit():
    first = pr_event("github:pull:vllm-project/vllm:1:opened", "opened", at(1))
    second = pr_event("github:pull:vllm-project/vllm:1:merged", "merged", at(9))

    with pytest.raises(ValueError, match="version"):
        unit([first, second])


def test_two_unproven_analyses_of_one_pull_request_are_both_representable():
    """The old shape produced one colliding unit id, so the second could not exist."""
    first = pr_event("github:pull:vllm-project/vllm:1:opened", "opened", at(1))
    second = pr_event("github:pull:vllm-project/vllm:1:merged", "merged", at(9))
    first_unit, second_unit = unit([first]), unit([second])

    batch = prepared(
        [first, second],
        units=[first_unit, second_unit],
        evidence=[attachment(first), attachment(second)],
    )
    result = run_analysis(batch, {first_unit.unit_id: analysis(), second_unit.unit_id: analysis()})

    assert [card.card_id for card in result["cards"]] == [
        first_unit.unit_id,
        second_unit.unit_id,
    ]
    assert [[event.event_id for event in card.events] for card in result["cards"]] == [
        [first.event_id],
        [second.event_id],
    ]


# --- versions that a source can actually prove ----------------------------


def test_an_arxiv_version_must_match_every_event_in_the_unit():
    first = paper_event("paper:v2:submitted", at(1))
    second = paper_event("paper:v2:updated", at(3), kind="version_update")
    same = unit([first, second], version="v2", source_type="arxiv")

    batch = prepared([first, second], units=[same])
    assert batch["units"][0].event_ids == [first.event_id, second.event_id]

    other = paper_event("paper:v3:updated", at(5), version="v3", kind="version_update")
    with pytest.raises(ValueError, match="v3"):
        prepared([first, other], units=[unit([first, other], version="v2", source_type="arxiv")])


def test_two_arxiv_versions_of_one_paper_stay_separate():
    v2 = paper_event("paper:v2", at(1))
    v3 = paper_event("paper:v3", at(5), version="v3", kind="version_update")
    u2 = unit([v2], version="v2", source_type="arxiv")
    u3 = unit([v3], version="v3", source_type="arxiv")

    assert u2.unit_id != u3.unit_id
    assert u2.unit_id.endswith("@v2") and u3.unit_id.endswith("@v3")


# --- Task 3: handoff consistency -----------------------------------------


def test_a_unit_url_must_be_the_url_its_events_reported():
    event = pr_event("github:pull:vllm-project/vllm:1:opened", "opened", at(1))
    elsewhere = AnalysisUnit.create(
        source_type="github",
        source_identity=f"{REPO}#1",
        version_identity=None,
        event_ids=[event.event_id],
        title=event.title,
        url=f"https://github.com/{REPO}/pull/2",
    )

    with pytest.raises(ValueError, match="URL"):
        prepared([event], units=[elsewhere])


def test_a_card_cannot_resend_an_event_with_a_modified_time():
    event = pr_event("github:pull:vllm-project/vllm:1:opened", "opened", at(1))
    merged = unit([event])
    # Still a legal RawEvent (it precedes observation); only the handoff disagrees.
    card = unit_card(
        merged,
        [event.model_copy(update={"occurred_at": at(0)})],
        items=[item(event, event.body)],
    )
    batch = prepared([event], units=[merged], evidence=[attachment(event)])
    batch["cards"] = [card]

    with pytest.raises(ValueError, match="event"):
        AnalyzedBatch.from_batch(batch)


def test_a_card_cannot_change_the_title_or_body_of_a_handed_off_event():
    event = pr_event("github:pull:vllm-project/vllm:1:opened", "opened", at(1))
    merged = unit([event])
    tampered = event.model_copy(update={"title": "Something else", "body": "Other text."})
    card = unit_card(merged, [tampered], items=[item(tampered, "Other text.")], quote="Other text.")
    batch = prepared([event], units=[merged], evidence=[attachment(event)])
    batch["cards"] = [card]

    with pytest.raises(ValueError, match="event"):
        AnalyzedBatch.from_batch(batch)


def test_a_checkpoint_cannot_carry_a_card_whose_events_differ_from_the_handoff():
    first = pr_event("github:pull:vllm-project/vllm:1:opened", "opened", at(1))
    second = pr_event("github:pull:vllm-project/vllm:2:opened", "opened", at(2), pr=2)
    u1, u2 = unit([first]), unit([second])
    batch = prepared([first, second], units=[u1, u2], evidence=[attachment(first)])
    # Fail the second unit; the checkpoint keeps the first card and must still
    # agree with the input it was built from.
    with pytest.raises(InitialAnalysisFailed) as failure:
        run_analysis(batch, {u1.unit_id: analysis()})
    checkpoint = failure.value.checkpoint

    tampered = unit_card(
        u1,
        [first.model_copy(update={"status": "merged"})],
        items=[item(first, first.body)],
    )
    with pytest.raises(ValueError, match="event"):
        AnalysisCheckpoint(
            **{key: getattr(checkpoint, key) for key in PreparedInput.model_fields},
            cards=[tampered],
            failures=checkpoint.failures,
        )


# --- remaining contract behaviour ----------------------------------------


def test_the_fixture_path_builds_one_card_per_unit():
    paper = paper_event("paper:v2:submitted", at(1))
    second = paper_event("paper:v2:updated", at(3), kind="version_update")
    papers = unit([paper, second], version="v2", source_type="arxiv")
    batch = prepared(
        [paper, second],
        units=[papers],
        evidence=[attachment(paper, material_id="mat-paper", text=str(paper.abstract))],
    )

    result = run_analysis(batch, {papers.unit_id: analysis(str(paper.abstract))})

    card = result["cards"][0]
    assert card.card_id == papers.unit_id
    assert [event.event_id for event in card.events] == [paper.event_id, second.event_id]


def test_units_must_partition_the_selected_events():
    first = pr_event("github:pull:vllm-project/vllm:1:opened", "opened", at(1))
    other = pr_event("github:pull:vllm-project/vllm:2:opened", "opened", at(2), pr=2)

    with pytest.raises(ValueError, match="every selected event"):
        prepared([first, other], units=[unit([first])])

    paper = paper_event("paper:v2", at(3))
    two_versions = [
        unit([paper], version="v2", source_type="arxiv"),
        AnalysisUnit.create(
            source_type="arxiv",
            source_identity="2407.08608",
            version_identity="v3",
            event_ids=[paper.event_id],
            title=paper.title,
            url="https://arxiv.org/abs/2407.08608v3",
        ),
    ]
    with pytest.raises(ValueError, match="more than one unit"):
        prepared([paper], units=two_versions)


def test_a_unit_cannot_claim_an_event_from_another_source():
    paper = paper_event("paper:v2", at(2))
    forged = AnalysisUnit(
        unit_id=f"github:{REPO}#1@unknown:{paper.event_id}",
        source_type="github",
        source_identity=f"{REPO}#1",
        version_identity=None,
        event_ids=[paper.event_id],
        title="Fuse attention kernel",
        url=f"https://github.com/{REPO}/pull/1",
    )
    with pytest.raises(ValueError, match="github"):
        prepared([paper], units=[forged])


def test_a_paper_unit_carries_no_pull_request_fields():
    paper = paper_event("paper:v2", at(2))
    papers = unit([paper], version="v2", source_type="arxiv")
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
    paper = paper_event("paper:v2", at(2))
    gh = pr_event("github:pull:vllm-project/vllm:1:opened", "opened", at(4))
    papers = unit([paper], version="v2", source_type="arxiv")
    pulls = unit([gh])

    assert len(prepared([paper], units=[papers])["events"]) == 1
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


def test_analysis_failure_is_accounted_per_unit(tmp_path):
    first = pr_event("github:pull:vllm-project/vllm:1:opened", "opened", at(1))
    second = pr_event("github:pull:vllm-project/vllm:2:opened", "opened", at(2), pr=2)
    u1, u2 = unit([first]), unit([second])
    batch = prepared([first, second], units=[u1, u2], evidence=[attachment(first)])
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
    paper = paper_event("paper:v2", at(1))
    papers = unit([paper], version="v2", source_type="arxiv")
    card = unit_card(
        papers, [paper], items=[item(paper, str(paper.abstract))], quote=paper.abstract
    )

    restored = EvidenceCard.model_validate_json(card.model_dump_json())

    assert restored == card
    assert restored.card_id == papers.unit_id


def test_a_card_is_either_event_scoped_or_unit_scoped():
    event = pr_event("github:pull:vllm-project/vllm:1:opened", "opened", at(1))
    merged = unit([event])

    with pytest.raises(ValueError, match="exactly one"):
        EvidenceCard(analysis=analysis(), analysis_source="fixture")
    with pytest.raises(ValueError, match="exactly one"):
        EvidenceCard(event=event, unit=merged, analysis=analysis(), analysis_source="fixture")
    with pytest.raises(ValueError, match="unit.event_ids"):
        EvidenceCard(unit=merged, events=[], analysis=analysis(), analysis_source="fixture")


def test_legacy_snapshot_input_is_unchanged(examples, snapshot):
    annotations = json.loads((examples / "annotations.json").read_text(encoding="utf-8"))
    events = [event for event in snapshot.events if event.event_id in annotations][:1]
    batch = {"snapshot": snapshot, "events": events}
    PreparedInput.from_batch(batch).apply_to(batch)

    result = run_analysis(batch, annotations)

    assert result["cards"][0].card_id == events[0].event_id
    assert result["cards"][0].unit is None


def test_model_analysis_of_a_unit_is_refused_not_silently_degraded():
    event = pr_event("github:pull:vllm-project/vllm:1:opened", "opened", at(1))
    merged = unit([event])
    batch = prepared([event], units=[merged])

    node = AnalyzeEvents(None, object(), GUARD)
    with pytest.raises(ValueError, match="unit"):
        node.execute(batch)


def test_review_accepts_a_unit_card():
    paper = paper_event("paper:v2", at(1))
    papers = unit([paper], version="v2", source_type="arxiv")
    card = unit_card(
        papers, [paper], items=[item(paper, str(paper.abstract))], quote=paper.abstract
    )

    from sage_vllm_daily.review.rules import rule_review

    issues = rule_review(card, profile=ReportProfile())

    assert card.card_id == papers.unit_id
    assert all(issue.card_id == papers.unit_id for issue in issues)


def test_explode_keeps_a_unit_card_without_inventing_a_body_item():
    paper = paper_event("paper:v2", at(1))
    papers = unit([paper], version="v2", source_type="arxiv")
    card = unit_card(
        papers, [paper], items=[item(paper, str(paper.abstract))], quote=paper.abstract
    )
    batch = {
        "cards": [card],
        "events": [paper],
        "snapshot": Snapshot(collection_complete=True, events=[paper]),
        "units": [papers],
        "body_semantics": "single_material",
    }

    message = ExplodeCards("run", GUARD).execute(batch)[0]

    assert [entry.item_id for entry in message.card.evidence_items] == ["mat-1"]
    assert message.card.card_id == papers.unit_id


def test_report_lists_every_event_of_a_unit():
    paper = paper_event("paper:v2:submitted", at(1))
    updated = paper_event("paper:v2:updated", at(3), kind="version_update")
    papers = unit([paper, updated], version="v2", source_type="arxiv")
    card = unit_card(
        papers,
        [paper, updated],
        items=[item(paper, str(paper.abstract))],
        quote=paper.abstract,
        review_status="auto_passed",
        final_status="passed",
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
    assert "first_submission" in rendered and "version_update" in rendered
    assert papers.source_identity in rendered


def test_an_escalated_unit_card_keeps_its_source_version_and_events():
    """The card keeps identity; only the report projection drops detail (Report's call)."""
    paper = paper_event("paper:v2", at(1))
    papers = unit([paper], version="v2", source_type="arxiv")
    card = unit_card(
        papers,
        [paper],
        items=[item(paper, str(paper.abstract))],
        quote=paper.abstract,
        review_status="escalated",
        final_status="escalated",
    )

    entry = entry_from_card(card, highlight=False, profile=ReportProfile())

    assert card.unit.version_identity == "v2"
    assert [event.event_id for event in card.events] == [paper.event_id]
    assert entry.card_id == papers.unit_id
    assert entry.source_url == str(paper.url)
    assert card_section(card) == "publications"


def test_a_checkpoint_card_must_match_the_declared_unit_exactly():
    """Same unit_id is not enough: a card may not restate a unit with another title."""
    first = pr_event("github:pull:vllm-project/vllm:1:opened", "opened", at(1))
    second = pr_event("github:pull:vllm-project/vllm:2:opened", "opened", at(2), pr=2)
    u1, u2 = unit([first]), unit([second])
    batch = prepared([first, second], units=[u1, u2], evidence=[attachment(first)])
    with pytest.raises(InitialAnalysisFailed) as failure:
        run_analysis(batch, {u1.unit_id: analysis()})
    checkpoint = failure.value.checkpoint

    restated = unit_card(
        u1.model_copy(update={"title": "Another title"}),
        [first],
        items=[item(first, first.body)],
    )
    with pytest.raises(ValueError, match="unit"):
        AnalysisCheckpoint(
            **{key: getattr(checkpoint, key) for key in PreparedInput.model_fields},
            cards=[restated],
            failures=checkpoint.failures,
        )
