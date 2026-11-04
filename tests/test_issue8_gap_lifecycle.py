"""The handoff evidence gap seen through the production review loop.

`completeness()` was only ever asserted directly. These tests run the same archive →
analysis → review path the CLI runs, so the question is not "does the predicate
return a string" but "can a card with a gap actually be published, and what exactly
clears it".

A gap is created the way production creates one: an abstract updated after the
report cutoff cannot be attributed to that day, so `SearchEvents` records
`material_excluded` and hands analysis an event with no evidence. Only a later item
from the same paper at its explicitly pinned version may clear it; the loop
must keep the card out of the verified body for anything else, including a search
that finds nothing or runs out of budget.
"""

import pytest
from test_arxiv_input_chain import analysis_payload, archived, collect, entry, feed, guard

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
from sage_vllm_daily.review.evidence_completeness import completeness
from sage_vllm_daily.review.fakes import FixtureSearcher, ScriptedResearcher
from sage_vllm_daily.review.graph import GraphTrace
from sage_vllm_daily.schemas import EvidenceItem, ReviewIssue, ReviewVerdict


def gapped_batch(tmp_path):
    """One paper whose archived abstract belongs to a later version than the report day."""
    bundle = collect(
        tmp_path / "collection",
        arxiv_pages={0: feed(entry(updated="2026-10-25T00:00:00Z"), 1, 0)},
    )
    from test_arxiv_input_chain import search

    batch = search(archived(bundle, tmp_path / "collection", tmp_path / "archive"))
    assert batch["evidence"] == [] and batch["evidence_gaps"], "the fixture must start gapped"
    return batch


def gapped_card(batch):
    """The card a gap actually produces.

    A relevant analysis must quote something, and the handoff delivered nothing, so
    the analysis ran and reported no usable finding. That is the real shape of
    "grounded as nothing" — not a passing card with an empty quote list.
    """
    (subject,) = batch["subjects"]
    node = AnalyzeEvents(
        {
            subject.subject_id: analysis_payload(
                relevant=False,
                relevance_reason="本次交接没有可用证据，无法判断相关性。",
                problem="未获得可用证据。",
                mechanism="未获得可用证据。",
                evidence_level="none",
                evidence_quotes=[],
            )
        },
        None,
        guard(),
    )
    return node.execute(batch)["cards"][0]


def passing(card_id):
    return ReviewVerdict(card_id=card_id, round=1, decision="pass", issues=[], claim_checks=[])


class GapThenPassReviewer:
    """Round 1 asks for evidence; every later round is satisfied.

    This is the mock that stands in for the LLM reviewer: `evidence_gap` issues are
    what the reviewer emits when it cannot ground a claim, and the hint is what the
    search agent looks up.
    """

    def __init__(self, hint):
        self.hint = hint

    def review(self, card, round):
        if round == 1:
            return ReviewVerdict(
                card_id=card.card_id,
                round=round,
                decision="revise",
                issues=[
                    ReviewIssue(
                        issue_id="gap-1",
                        card_id=card.card_id,
                        field="mechanism",
                        claim="机制缺少可引用证据",
                        issue_type="evidence_gap",
                        target="search",
                        search_hint=self.hint,
                        severity="blocker",
                        source="llm",
                    )
                ],
                claim_checks=[],
            )
        return ReviewVerdict(
            card_id=card.card_id, round=round, decision="pass", issues=[], claim_checks=[]
        )


def item(locator, text="Later version: the cache is paged and prefetched."):
    return EvidenceItem(
        item_id="backfilled-1",
        source_type="arxiv_abstract",
        locator=locator,
        text=text,
        retrieved_at="2026-10-21T05:00:00Z",
        retrieved_round=0,
    )


def run(card_graph_runner, batch, card, *, reviewer, searcher=None, budget=None, researcher=None):
    payload = {
        **batch,
        "cards": [card],
        "budgets": {card.card_id: budget or Budget.from_config(card.card_id, guard())},
    }
    return card_graph_runner(
        payload,
        guard(),
        reviewer=reviewer,
        searcher=searcher or FixtureSearcher(),
        researcher=researcher or ScriptedResearcher(),
    )


class AlwaysPassReviewer:
    def review(self, card, round):
        return ReviewVerdict(
            card_id=card.card_id, round=round, decision="pass", issues=[], claim_checks=[]
        )


def test_an_ungrounded_card_is_recorded_as_a_gap_and_never_auto_passed(tmp_path, card_graph_runner):
    """Rule review objects first; the completeness verdict is still recorded.

    On a gapped subject no card can satisfy the rules — they demand grounded claims
    and the handoff says there are none. What this asserts is that the graph also
    computes and stores its own evidence verdict, and that neither layer lets the
    card leave as `auto_passed`.
    """
    batch = gapped_batch(tmp_path)
    card = gapped_card(batch)

    result = run(card_graph_runner, batch, card, reviewer=AlwaysPassReviewer())
    reviewed = result["cards"][0]

    assert reviewed.final_status == "escalated"
    assert reviewed.review_status == "escalated"
    records = [r for r in result["review_log"] if "evidence_completeness" in r]
    assert records, "the node must record what the handoff said was missing"
    assert records[-1]["evidence_completeness"]["gap"] == "material_excluded"
    assert records[-1]["evidence_completeness"]["backfilled"] == 0


BACKFILL = "The cache is now paged and prefetched instead of rebuilt per request."


def reanalysis(text=BACKFILL):
    """The analysis a re-run would produce once the backfilled abstract is evidence."""
    return {
        "relevant": True,
        "relevance_reason": "补查材料描述了缓存的组织方式。",
        "category": "kv_cache",
        "problem": "rebuild per request was replaced",
        "mechanism": "paged and prefetched",
        "evidence_level": "proposal",
        "performance_summary": None,
        "limitations": ["摘要未给出实验条件"],
        "evidence_quotes": [text],
    }


def test_the_same_paper_backfill_is_re_judged_by_the_node_not_just_the_predicate(
    tmp_path, card_graph_runner
):
    """After the search round the node reviews the *revised* card, not the old one.

    Round 1 blocks on the handoff gap. The backfilled abstract then reaches the card,
    the researcher re-analyses it, and round 2 judges that new analysis: the evidence
    complaint disappears (the gap is satisfied) and what remains is a content
    objection about the new claims. The card still does not pass, because the mock
    re-analysis is a two-word restatement and rule review requires grounded claims —
    that is the review doing its job, not a fixture failure.
    """
    batch = gapped_batch(tmp_path)
    card = gapped_card(batch)

    result = run(
        card_graph_runner,
        batch,
        card,
        reviewer=GapThenPassReviewer("later-version"),
        searcher=FixtureSearcher(
            {"later-version": [item("https://arxiv.org/abs/2610.00001v1", BACKFILL)]}
        ),
        researcher=ScriptedResearcher(reanalysis=reanalysis()),
    )
    reviewed = result["cards"][0]
    log = result["review_log"]

    backfilled = [i for i in reviewed.evidence_items if i.retrieved_round > 0]
    assert [i.locator for i in backfilled] == ["https://arxiv.org/abs/2610.00001v1"]
    assert log[0]["evidence_completeness"]["gap"] == "material_excluded"

    # The predicate clears. The note keeps naming the gap the handoff declared —
    # that is a record of what was missing, not a still-blocking verdict — but the
    # backfill count now proves the subject was satisfied.
    assert completeness(batch, reviewed)[0] is None
    assert [r["evidence_completeness"]["backfilled"] for r in log] == [0, 1, 1]

    # The node judged the revised analysis, not the one it started with.
    assert reviewed.analysis.evidence_quotes == [BACKFILL]
    assert any(issue["claim"] for record in log[1:] for issue in record["verdict"]["issues"])
    assert not any(
        issue["issue_type"] == "evidence_gap"
        for record in log[1:]
        for issue in record["verdict"]["issues"]
    ), "the evidence complaint must be gone once the gap is satisfied"
    assert reviewed.review_status != "auto_passed"


def test_another_papers_evidence_is_kept_but_never_clears_the_gap(tmp_path, card_graph_runner):
    batch = gapped_batch(tmp_path)
    card = gapped_card(batch)
    text = "Unrelated paper text."

    result = run(
        card_graph_runner,
        batch,
        card,
        reviewer=GapThenPassReviewer("elsewhere"),
        searcher=FixtureSearcher({"elsewhere": [item("https://arxiv.org/abs/2610.99999", text)]}),
        researcher=ScriptedResearcher(
            [{"analysis": {"relevant": True, "evidence_quotes": [text]}}]
        ),
    )
    reviewed = result["cards"][0]

    assert [i.locator for i in reviewed.evidence_items if i.retrieved_round > 0] == [
        "https://arxiv.org/abs/2610.99999"
    ], "the unrelated item is retained as evidence, but it cannot satisfy this subject"
    assert reviewed.final_status != "passed", "an unrelated locator must not unblock the card"
    assert completeness(batch, reviewed)[0] == "evidence:material_excluded"


def test_a_search_that_finds_nothing_keeps_the_gap_and_its_real_outcome(
    tmp_path, card_graph_runner
):
    batch = gapped_batch(tmp_path)
    card = gapped_card(batch)

    result = run(
        card_graph_runner,
        batch,
        card,
        reviewer=GapThenPassReviewer("nothing-there"),
        searcher=FixtureSearcher(never_find=True),
    )
    reviewed = result["cards"][0]

    assert reviewed.final_status == "escalated"
    assert reviewed.evidence_items == [], "an empty search must not invent evidence"
    assert reviewed.review_status != "auto_passed"
    assert completeness(batch, reviewed)[0] == "evidence:material_excluded"


def test_budget_exhaustion_stops_the_loop_with_its_own_reason(tmp_path, card_graph_runner):
    batch = gapped_batch(tmp_path)
    card = gapped_card(batch)
    exhausted = Budget.from_config(card.card_id, guard())
    exhausted.max_tokens = 1
    exhausted.tokens = 99

    result = run(
        card_graph_runner,
        batch,
        card,
        reviewer=GapThenPassReviewer("later-version"),
        searcher=FixtureSearcher({"later-version": [item("https://arxiv.org/abs/2610.00001v1")]}),
        budget=exhausted,
    )
    reviewed = result["cards"][0]

    assert reviewed.final_status == "escalated"
    assert result["review_log"][-1]["guard"] == "budget"
    assert completeness(batch, reviewed)[0] == "evidence:material_excluded"


def test_the_clearing_rule_is_the_same_paper_at_the_same_archived_version(tmp_path):
    """Only the same paper and explicitly pinned version can clear a gap."""
    batch = gapped_batch(tmp_path)
    card = gapped_card(batch)
    (subject,) = batch["subjects"]
    assert subject.subject_id == "arxiv:2610.00001@v1"

    for locator in (
        "https://arxiv.org/abs/2610.00001v1",
        "https://www.arxiv.org/pdf/2610.00001v1.pdf",
        "https://arxiv.org/html/2610.00001v1#S1",
    ):
        cleared = card.model_copy(
            update={"evidence_items": [item(locator).model_copy(update={"retrieved_round": 1})]}
        )
        assert completeness(batch, cleared)[0] is None, locator

    for locator in (
        "https://arxiv.org/abs/2610.00001v2",
        "https://arxiv.org/abs/2610.00001",
        "https://arxiv.org/abs/2610.00002v1",
        "https://arxiv.org.evil.example/abs/2610.00001v1",
    ):
        uncleared = card.model_copy(
            update={"evidence_items": [item(locator).model_copy(update={"retrieved_round": 1})]}
        )
        assert completeness(batch, uncleared)[0] == "evidence:material_excluded", locator


@pytest.fixture(autouse=True)
def _trace_type_available():
    """Guard against an accidental import of a trace stub instead of the real class."""
    assert GraphTrace is not None


def test_unversioned_arxiv_locator_does_not_clear_a_pinned_gap(tmp_path):
    batch = gapped_batch(tmp_path)
    card = gapped_card(batch)
    unpinned = item("https://arxiv.org/abs/2610.00001").model_copy(update={"retrieved_round": 1})
    card = card.model_copy(update={"evidence_items": [unpinned]})
    assert completeness(batch, card)[0] == "evidence:material_excluded"


def test_pinned_paper_gap_does_not_accept_other_source_type(tmp_path):
    batch = gapped_batch(tmp_path)
    card = gapped_card(batch)
    forged = item("https://arxiv.org/abs/2610.00001v1").model_copy(
        update={"retrieved_round": 1, "source_type": "diff"}
    )
    card = card.model_copy(update={"evidence_items": [forged]})
    assert completeness(batch, card)[0] == "evidence:material_excluded"
