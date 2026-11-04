"""Issue #8 × main: the seams that only exist once both are in the same tree.

Each test here drives production operators over an archive built by the real
adapters and then replayed from disk, because the defects this file guards against
were invisible on either side alone:

* the evidence ordering table knew the PR kinds but not the paper kind;
* a v1 card could not carry a paper placement, because source kind was read from
  the v2-only `origin`;
* a compatibility tag added to `RawEvent` silently invalidated the protected prose
  of every already-published card.

Fixtures come from `test_arxiv_input_chain` so the archive semantics stay identical
to the chain tests instead of drifting into a second harness.
"""

import json

import pytest
from test_arxiv_input_chain import (
    DAY,
    REPO,
    analysis_payload,
    archived,
    collect,
    entry,
    feed,
    guard,
    paper_batch,
    search,
)

from sage_vllm_daily.contracts.card_content import report_input_digest
from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.contracts.stages import AnalysisCheckpoint
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents, InitialAnalysisFailed
from sage_vllm_daily.operators.report.render import RenderDraft
from sage_vllm_daily.operators.search._initial_evidence import (
    EVIDENCE_KINDS,
    _sort_key,
)
from sage_vllm_daily.reporting import ReportProfile
from sage_vllm_daily.schemas import (
    Analysis,
    EvidenceCard,
    PaperSubject,
    PullRequestSubject,
)


def github_batch(tmp_path):
    bundle = collect(tmp_path / "collection", github=True)
    return search(archived(bundle, tmp_path / "collection", tmp_path / "archive"))


def annotated(batch, quote):
    """Fixture annotations keyed by the identity the batch actually analyses."""
    return {item.event_id: analysis_payload(quote) for item in batch["subjects"] or batch["events"]}


def paper_card(tmp_path):
    batch = paper_batch(tmp_path)
    (subject,) = batch["subjects"]
    result = AnalyzeEvents({subject.subject_id: analysis_payload()}, None, guard()).execute(batch)
    return result, subject


# --- scenario 1: one pull request, many events, one card --------------------


def test_a_multi_event_pull_request_becomes_one_card_with_every_activity(tmp_path):
    batch = github_batch(tmp_path)
    (subject,) = batch["subjects"]

    assert isinstance(subject, PullRequestSubject)
    assert len(subject.activity_events) >= 2, "opened and merged are both in the window"
    assert [event.event_id for event in subject.activity_events] == [
        event.event_id for event in batch["events"]
    ], "the subject retains the activity that selected it, in order"
    assert subject.version.head_sha == "a" * 40
    assert subject.version.base_sha == "b" * 40
    assert subject.version.selection

    result = AnalyzeEvents(annotated(batch, "Fused the attention kernel."), None, guard()).execute(
        batch
    )

    (card,) = result["cards"]
    assert card.card_id == subject.subject_id
    assert card.event == subject
    assert len(card.event.activity_events) == len(batch["events"])


# --- scenario 2: papers stay independent and version-pinned -----------------


def test_two_papers_become_two_pinned_subjects(tmp_path):
    bundle = collect(
        tmp_path / "collection",
        arxiv_pages={
            0: feed(entry("2610.00001v1"), 2, 0),
            1: feed(entry("2610.00002v1", title="Another study"), 2, 1),
        },
    )
    batch = search(archived(bundle, tmp_path / "collection", tmp_path / "archive"))

    assert [subject.subject_id for subject in batch["subjects"]] == [
        "arxiv:2610.00001@v1",
        "arxiv:2610.00002@v1",
    ]
    assert all(isinstance(subject, PaperSubject) for subject in batch["subjects"])
    assert not hasattr(batch["subjects"][0], "pr_number"), "a paper never fakes PR identity"

    result = AnalyzeEvents(annotated(batch, "Abstract text"), None, guard()).execute(batch)
    assert [card.card_id for card in result["cards"]] == [
        subject.subject_id for subject in batch["subjects"]
    ]


# --- scenario 3: evidence and gaps survive the subject handoff --------------


def test_a_subject_gap_blocks_review_once_and_clears_only_with_same_pr_evidence():
    from sage_vllm_daily.contracts.stages import EvidenceGap
    from sage_vllm_daily.review.evidence_completeness import completeness

    subject = PullRequestSubject(
        subject_id=f"github:pull:{REPO}:1",
        repository=REPO,
        pr_number=1,
        title="Kernel improvement",
        url=f"https://github.com/{REPO}/pull/1",
        status="merged",
        observed_at="2026-10-22T00:00:00Z",
        body="Fused the attention kernel.",
        provenance="github",
        version=_merged_version(),
        activity_events=[_activity("github:pull:x:1:opened", "opened", "2026-10-21T01:00:00Z")],
    )
    card = EvidenceCard(
        event=subject,
        analysis=_analysis(),
        analysis_source="fixture",
        evidence_items=[_item("Fused the attention kernel.")],
    )
    batch = {
        "evidence_gaps": [
            EvidenceGap(event_id=subject.subject_id, reason="no_materials", cause="No material")
        ]
    }

    blocking, note = completeness(batch, card)

    assert blocking == "evidence:no_materials"
    assert note["gap"] == "no_materials", "a subject-level gap is reported once, not per activity"


# --- scenario 4 and 5: the ten-chapter report ---------------------------------


def test_the_ten_chapter_report_places_a_paper_card_in_the_papers_section(tmp_path):
    result, subject = paper_card(tmp_path)
    card = result["cards"][0].model_copy(
        update={
            "review_status": "auto_passed",
            "final_status": "passed",
            "report_section": ReportSectionAssignment(
                section_id="papers",
                reason="arXiv 论文",
                evidence_item_ids=[
                    card_item.item_id for card_item in result["cards"][0].evidence_items
                ],
                status="confirmed",
            ),
        }
    )
    result["cards"] = [card]

    rendered = RenderDraft(DAY, synthetic=False, profile=ReportProfile.inference()).execute(result)

    sections = {section.key: section for section in rendered["report_structured"].sections}
    assert "papers" in sections
    (entry_in_report,) = sections["papers"].entries
    assert entry_in_report.card_id == subject.subject_id
    assert entry_in_report.facts["标识"] == "2610.00001"
    assert entry_in_report.facts["版本"] == "v1"
    assert "摘要未给出实验条件" in entry_in_report.facts["限制"]
    assert "PR" not in json.dumps(entry_in_report.facts, ensure_ascii=False)
    assert "## 十 论文" in rendered["report"]


def test_a_failed_subject_never_becomes_a_card_and_stays_out_of_the_report(tmp_path):
    batch = paper_batch(tmp_path)
    (subject,) = batch["subjects"]

    with pytest.raises(InitialAnalysisFailed) as failed:
        AnalyzeEvents(
            {}, None, guard(), checkpoint_path=tmp_path / "failed" / "analysis.json"
        ).execute(batch)

    checkpoint = failed.value.checkpoint
    assert isinstance(checkpoint, AnalysisCheckpoint)
    assert checkpoint.cards == [], "a failed analysis produces no card to publish"
    (failure,) = checkpoint.failures
    assert failure.event_id == subject.subject_id


def test_an_escalated_subject_card_carries_no_verified_prose(tmp_path):
    result, subject = paper_card(tmp_path)
    escalated = result["cards"][0].model_copy(
        update={"review_status": "escalated", "final_status": "escalated"}
    )
    result["cards"] = [escalated]

    rendered = RenderDraft(DAY, synthetic=False, profile=ReportProfile.inference()).execute(result)

    report = rendered["report_structured"]
    sections = {section.key: section for section in report.sections}
    assert sections["papers"].entries == [], "an escalated card is not published as verified"
    (pending,) = report.pending_entries
    assert pending.card_id == subject.subject_id
    assert pending.body is None, "escalated cards never contribute verified prose"
    assert pending.status == "escalated"


# --- regressions for the three integration defects ---------------------------


def test_every_evidence_kind_has_an_order_group(tmp_path):
    """The ordering table must be total over the eligible kinds, not the PR subset."""
    bundle = collect(tmp_path / "collection", arxiv_pages={0: feed(entry(), 1, 0)})
    material = bundle.materials[0]

    for kind in EVIDENCE_KINDS:
        group, stamp, material_id = _sort_key(material.model_copy(update={"kind": kind}))
        assert isinstance(group, int)
        assert material_id == material.material_id


def test_a_paper_card_may_only_carry_the_paper_placement():
    """Source kind lives on the subject for v1 cards, not only on a v2 origin."""
    subject = PaperSubject(
        subject_id="arxiv:2610.00001@v1",
        arxiv_id="2610.00001",
        version="v1",
        title="KV cache study",
        url="https://arxiv.org/abs/2610.00001v1",
        observed_at="2026-10-21T02:00:00Z",
        provenance="arxiv",
        activity_events=[_paper_activity()],
    )
    items = [_item(subject.activity_events[0].abstract, source_type="arxiv_abstract")]

    placed = EvidenceCard(
        event=subject,
        analysis=_paper_analysis(),
        analysis_source="fixture",
        evidence_items=items,
        report_section=ReportSectionAssignment(
            section_id="papers",
            reason="arXiv",
            evidence_item_ids=[items[0].item_id],
            status="proposed",
        ),
    )
    assert placed.report_section.section_id == "papers"

    with pytest.raises(ValueError, match="source kind"):
        EvidenceCard(
            event=subject,
            analysis=_paper_analysis(),
            analysis_source="fixture",
            evidence_items=items,
            report_section=ReportSectionAssignment(
                section_id="request_scheduling",
                reason="属调度",
                evidence_item_ids=[items[0].item_id],
                status="proposed",
            ),
        )


def test_a_published_card_digest_ignores_the_compatibility_discriminator():
    """`source_type` was added after cards were published; hashing it orphans them."""
    event = {
        "event_id": "github:pull:x:1:opened",
        "repository": REPO,
        "pr_number": 1,
        "title": "Kernel improvement",
        "url": f"https://github.com/{REPO}/pull/1",
        "event_type": "opened",
        "occurred_at": "2026-10-21T01:00:00+00:00",
        "observed_at": "2026-10-21T09:00:00+00:00",
        "status": "open",
        "body": "Fused the attention kernel.",
        "provenance": "github",
    }
    analysis = _analysis().model_dump(mode="json")
    items = [_item("Fused the attention kernel.").model_dump(mode="json")]

    without_tag = {"event": event, "analysis": analysis, "evidence_items": items}
    with_tag = {
        "event": {**event, "source_type": "github"},
        "analysis": analysis,
        "evidence_items": items,
    }

    assert report_input_digest(with_tag) == report_input_digest(without_tag)


def test_a_paper_subject_uses_the_paper_classification_input(tmp_path):
    from sage_vllm_daily.agents.section import compact_section_input

    result, subject = paper_card(tmp_path)
    card = result["cards"][0]

    payload, _owners = compact_section_input(card.event, card.evidence_items)

    assert payload["source_kind"] == "paper", "a paper must not be placed by the PR taxonomy"


# --- helpers ----------------------------------------------------------------


def _analysis():
    return Analysis(
        relevant=True,
        relevance_reason="KV cache 的组织方式",
        category="kv_cache",
        problem="原先每次请求都重算。",
        mechanism="改为分页缓存复用。",
        evidence_level="proposal",
        performance_summary=None,
        limitations=["摘要未给出实验条件"],
        evidence_quotes=["Fused the attention kernel."],
    )


def _paper_analysis():
    return _analysis().model_copy(update={"evidence_quotes": ["Abstract text"]})


def _item(text, *, source_type="pr_body"):
    from sage_vllm_daily.schemas import EvidenceItem

    return EvidenceItem(
        item_id="mat-1",
        source_type=source_type,
        locator=f"https://github.com/{REPO}/pull/1",
        text=text,
        retrieved_at="2026-10-21T09:00:00Z",
        retrieved_round=0,
    )


def _merged_version():
    from sage_vllm_daily.schemas import PullRequestVersion

    return PullRequestVersion(
        base_sha="b" * 40,
        head_sha="a" * 40,
        selection="observed_record_without_patch",
    )


def _activity(event_id, event_type, occurred_at):
    from sage_vllm_daily.schemas import PullRequestActivity

    return PullRequestActivity(
        event_id=event_id,
        event_type=event_type,
        occurred_at=occurred_at,
        response_id="github:response:1",
        locator="/repos/x/pulls/1",
        time_basis="github.created_at",
        version_sha="a" * 40,
        version_relation="selected_head",
    )


def _paper_activity():
    from test_arxiv_input_chain import paper_event

    return paper_event("arxiv:2610.00001:first_submission", "2026-10-21T02:00:00+00:00")


def _paper_abstract():
    return "Abstract text"


def test_a_failed_analysis_manifest_separates_events_from_analyses(tmp_path):
    """A pull request is several events but one analysis; the manifest must say so.

    Before PR aggregation the two counts were interchangeable, so `successful_events`
    was harmless. With subjects they differ, and a manifest reading "2 selected, 0
    successful" is a silent loss report rather than a true one.
    """
    batch = github_batch(tmp_path)
    assert len(batch["events"]) > len(batch["subjects"]) == 1, (
        "the fixture must exercise several events folded into one analysis"
    )

    with pytest.raises(InitialAnalysisFailed):
        AnalyzeEvents(
            {}, None, guard(), checkpoint_path=tmp_path / "failed" / "analysis.json"
        ).execute(batch)

    manifest = json.loads((tmp_path / "failed" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "failed"
    assert manifest["selected_events"] == len(batch["events"])
    assert manifest["selected_analyses"] == len(batch["subjects"])
    assert manifest["successful_analyses"] == 0
    assert "successful_events" not in manifest, "the ambiguous name is gone, not aliased"
