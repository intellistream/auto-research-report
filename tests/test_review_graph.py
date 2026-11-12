"""Graph-only routing, aggregation, exception and reference parity contracts."""

import hashlib
import json
from datetime import date, datetime, timezone

import pytest

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.contracts.report_sections import (
    SECTION_POLICY_REVISION,
    ReportSectionAssignment,
    SectionVerification,
    section_input_digest,
)
from sage_vllm_daily.contracts.stages import EvidenceAttachment
from sage_vllm_daily.pipeline import run_pipeline
from sage_vllm_daily.review import graph
from sage_vllm_daily.review.evidence_completeness import completeness
from sage_vllm_daily.review.fakes import FixtureSearcher, ScriptedResearcher, demo_agents
from sage_vllm_daily.review.loop import CompositeReviewer, run_review_loop
from sage_vllm_daily.schemas import (
    Analysis,
    EvidenceCard,
    EvidenceCardV2,
    EvidenceItem,
    LoopGuardConfig,
    PullRequestSubject,
    ReviewIssue,
)


@pytest.fixture
def guard():
    return LoopGuardConfig(
        max_tokens_per_card=1000, max_tool_calls_per_card=16, max_seconds_per_card=60
    )


@pytest.fixture
def card(examples):
    return EvidenceCardV2.model_validate_json((examples / "review/correct.json").read_text("utf-8"))


def frozen_budget(card, guard):
    return Budget.from_config(card.card_id, guard, clock=lambda: 0.0)


class RoundsReviewer:
    def __init__(self, rounds=3, search=False):
        self.rounds, self.search = rounds, search

    def review(self, card, round):
        verdict = CompositeReviewer().review(card, round)
        if round < self.rounds and card.card_id != "fast":
            verdict = verdict.model_copy(
                update={
                    "decision": "revise",
                    "issues": [
                        ReviewIssue(
                            issue_id="retry",
                            card_id=card.card_id,
                            field="limitations",
                            claim=f"Review concern {round}",
                            issue_type="evidence_gap" if self.search else "unsupported",
                            target="search" if self.search else "research",
                            search_hint="benchmark" if self.search else None,
                            severity="major",
                            source="llm",
                        )
                    ],
                }
            )
        return verdict


def run_card(card_graph_runner, card, guard, **agents):
    agents.setdefault("reviewer", CompositeReviewer())
    agents.setdefault("searcher", FixtureSearcher())
    agents.setdefault("researcher", ScriptedResearcher())
    return card_graph_runner(
        {"cards": [card], "budgets": {card.card_id: frozen_budget(card, guard)}}, guard, **agents
    )


def test_multiple_revisions_then_pass(card_graph_runner, card, guard):
    researcher = ScriptedResearcher(
        [
            {"limitations": card.limitations + ["First revision"]},
            {"limitations": card.limitations + ["Second revision"]},
        ]
    )
    searcher = FixtureSearcher()
    batch = run_card(
        card_graph_runner,
        card,
        guard,
        reviewer=RoundsReviewer(),
        researcher=researcher,
        searcher=searcher,
    )
    assert [record["verdict"]["decision"] for record in batch["review_log"]] == [
        "revise",
        "revise",
        "pass",
    ]
    assert researcher.calls == 2 and searcher.calls == 0


@pytest.mark.parametrize("stage", ["review", "search", "revise"])
@pytest.mark.parametrize("invalid_result", [False, True])
def test_node_exception_is_terminal(card_graph_runner, card, guard, stage, invalid_result):
    class Broken:
        def close(self):
            pass

        def __getattr__(self, name):
            def fail(*args):
                if invalid_result:
                    return None
                raise RuntimeError("sensitive-exception-text")

            return fail

    agents = dict(
        reviewer=RoundsReviewer(search=True),
        searcher=FixtureSearcher(),
        researcher=ScriptedResearcher(),
    )
    agents[{"review": "reviewer", "search": "searcher", "revise": "researcher"}[stage]] = Broken()
    batch = run_card(card_graph_runner, card, guard, **agents)
    result = batch["cards"][0]
    assert result.final_status == "escalated" and result.round == 1
    assert batch["review_log"][-1]["guard"] == "node_error"
    assert "sensitive-exception-text" not in json.dumps(batch["review_log"])
    assert "sensitive-exception-text" not in batch["trace"].to_jsonl()
    reference_log = []
    expected = run_review_loop(
        card, **agents, guard=guard, budget=frozen_budget(card, guard), review_log=reference_log
    )
    assert result == expected
    assert batch["review_log"] == reference_log


@pytest.mark.parametrize(
    "node", [graph.ReviewAgentNode, graph.SearchAgentNode, graph.ResearchAgentNode]
)
def test_lazy_initialization_exception_is_terminal(
    card_graph_runner, card, guard, monkeypatch, node
):
    def broken(self, message):
        raise RuntimeError("cannot construct agent")

    monkeypatch.setattr(node, "make_agent", broken)
    agents = dict(
        reviewer=RoundsReviewer(search=True),
        searcher=FixtureSearcher(),
        researcher=ScriptedResearcher(),
    )
    del agents[
        {
            graph.ReviewAgentNode: "reviewer",
            graph.SearchAgentNode: "searcher",
            graph.ResearchAgentNode: "researcher",
        }[node]
    ]
    result = card_graph_runner({"cards": [card]}, guard, **agents)
    assert result["cards"][0].final_status == "escalated"
    assert node.__name__ in result["review_log"][-1]["verdict"]["escalate_reason"]


def test_invalid_search_evidence_rolls_back_and_escalates(card_graph_runner, card, guard):
    class Invalid(FixtureSearcher):
        def search(self, card, issues, round):
            items, outcomes = super().search(card, issues, round)
            item = card.evidence_items[0].model_copy(
                update={"locator": "new", "item_id": "bad", "text": ""}
            )
            return [item], outcomes

    batch = run_card(
        card_graph_runner, card, guard, reviewer=RoundsReviewer(search=True), searcher=Invalid()
    )
    result = batch["cards"][0]
    assert result.final_status == "escalated"
    assert result.evidence_items == card.evidence_items
    assert batch["review_log"][-1]["added_evidence"] == []


def test_merge_absolute_guard(card, guard):
    context = graph.CardBatch("run", {"trace": graph.GraphTrace()}, (card.card_id,))
    message = graph.CardMessage(
        "run", card, frozen_budget(card, guard), context, round=guard.max_rounds + 2
    )
    assert graph.MergeRework(guard).execute(message) is message
    assert message.status == "escalated"
    assert message.review_log[-1]["guard"] == "guard_bug"
    assert context.batch["trace"].records[-1]["node"] == "MergeRework"


def test_targeted_search_stops_on_duplicate_evidence(card, guard):
    class GapReviewer(RoundsReviewer):
        def review(self, card, round):
            verdict = super().review(card, round)
            check = next(row for row in verdict.claim_checks if row.field == "mechanism")
            issue = verdict.issues[0].model_dump()
            issue.update(field=check.field, claim=check.claim)
            issue.pop("fingerprint")
            verdict.claim_checks = [
                row.model_copy(update={"verdict": "unsupported", "evidence_item_ids": []})
                if row == check
                else row
                for row in verdict.claim_checks
            ]
            verdict.issues = [ReviewIssue.model_validate(issue)]
            return verdict

    context = graph.CardBatch("run", {"trace": graph.GraphTrace()}, (card.card_id,))
    message = graph.CardMessage("run", card, frozen_budget(card, guard), context)
    message = graph.ReviewAgentNode(
        guard,
        agent=GapReviewer(search=True),
        targeted_rework=True,
    ).execute(message)
    assert message.status == "in_loop", message.verdict
    search = FixtureSearcher({"benchmark": card.evidence_items})
    result = graph.SearchAgentNode(guard, agent=search, targeted_rework=True).execute(message)
    assert search.calls == 1
    assert result.status == "escalated"
    assert result.review_log[-1]["guard"] == "no_new_evidence"


def test_targeted_review_stops_when_repair_has_no_anchor(card, guard):
    context = graph.CardBatch("run", {"trace": graph.GraphTrace()}, (card.card_id,))
    message = graph.CardMessage("run", card, frozen_budget(card, guard), context)
    result = graph.ReviewAgentNode(guard, agent=RoundsReviewer(), targeted_rework=True).execute(
        message
    )
    assert result.status == "escalated"
    assert result.review_log[-1]["guard"] == "unanchored_repair"


@pytest.mark.parametrize("edit", [True, False])
def test_targeted_review_allows_one_anchored_repair(card, guard, edit):
    class AnchoredReviewer(RoundsReviewer):
        def review(self, card, round):
            verdict = super().review(card, round)
            check = next(row for row in verdict.claim_checks if row.field == "mechanism")
            issue = verdict.issues[0].model_dump()
            issue.update(field=check.field, claim=check.claim)
            issue.pop("fingerprint")
            return verdict.model_copy(update={"issues": [ReviewIssue.model_validate(issue)]})

    context = graph.CardBatch("run", {"trace": graph.GraphTrace()}, (card.card_id,))
    message = graph.CardMessage("run", card, frozen_budget(card, guard), context)
    reviewer = graph.ReviewAgentNode(guard, agent=AnchoredReviewer(), targeted_rework=True)
    updated = [row.model_dump() | {"text": row.text + " More precise."} for row in card.mechanism]
    researcher = ScriptedResearcher([{"mechanism": updated}] if edit else [])
    assert reviewer.execute(message).status == "in_loop", message.verdict
    message = graph.ResearchAgentNode(guard, agent=researcher, targeted_rework=True).execute(
        message
    )
    result = reviewer.execute(message)
    assert researcher.calls == 1
    assert result.status == "escalated" and result.round == (2 if edit else 1)
    assert result.review_log[-1]["guard"] == ("max_rounds" if edit else "no_progress")


@pytest.mark.parametrize("route", ["defer", "default", "search", "truncated", "unconfirmed"])
def test_reader_handoff_defers_only_archive_backed_rework(card_graph_runner, guard, route):
    card_id = "github:pull:vllm-project/vllm:42"
    url = "https://github.com/vllm-project/vllm/pull/42"
    time = datetime(2026, 11, 4, 6, tzinfo=timezone.utc)
    source = "Reuse the loaded buffer to avoid another read from host memory."
    items = [
        EvidenceItem(
            item_id=f"{card_id}:{kind}",
            source_type=kind,
            locator=f"{url}#{kind}",
            text=text,
            retrieved_at=time,
            retrieved_round=0,
            truncated=truncated,
        )
        for kind, text, truncated in (
            ("pr_body", source, False),
            ("diff", "+reuse_loaded_buffer()", route == "truncated"),
        )
    ]
    subject = PullRequestSubject(
        subject_id=card_id,
        repository="vllm-project/vllm",
        pr_number=42,
        title="Reuse the buffer",
        url=url,
        status="merged",
        observed_at=time,
        body=source,
        provenance="github",
        version={
            "base_sha": "base",
            "head_sha": "head",
            "selection": "latest_admissible_archived_diff",
            "patch": {"material_id": items[1].item_id, "total_files": 1, "files_with_patch": 1},
        },
        activity_events=[
            {
                "event_id": f"{card_id}:merged",
                "event_type": "merged",
                "occurred_at": time,
                "response_id": "archive:1",
                "locator": "/merged_at",
                "time_basis": "merged_at",
            }
        ],
    )
    card = EvidenceCard(
        event=subject,
        analysis_source="llm",
        evidence_items=items,
        analysis=Analysis(
            relevant=True,
            category="memory",
            problem="The original path reads the buffer twice.",
            mechanism="Reuse the loaded buffer.",
            performance_summary="Avoid another read from host memory.",
            evidence_level="correctness_only",
            evidence_quotes=[source],
            limitations=["Only the shared path."],
        ),
        report_section=ReportSectionAssignment(
            section_id="startup_model_prep",
            reason="Shared buffer at startup.",
            evidence_item_ids=[items[0].item_id],
            status="proposed" if route == "unconfirmed" else "confirmed",
        ),
    )
    if route != "unconfirmed":
        card.report_section.verification = SectionVerification(
            policy_revision=SECTION_POLICY_REVISION,
            model="fixture",
            input_digest=section_input_digest(card, card.report_section),
        )
    attachments = [
        EvidenceAttachment(
            event_id=card_id,
            record_id=card_id,
            material_id=item.item_id,
            response_id=f"archive:{index}",
            sha256=hashlib.sha256(item.text.encode()).hexdigest(),
            item=item,
            truncated=item.truncated,
        )
        for index, item in enumerate(items, 2)
    ]

    class AnchoredReviewer:
        calls = 0

        def review(self, current, round):
            self.calls += 1
            verdict = CompositeReviewer().review(current, round)
            issue = ReviewIssue(
                issue_id="repair",
                card_id=card_id,
                field="conditions" if route == "search" else "performance",
                claim=current.analysis.performance_summary,
                issue_type="condition_missing",
                target="search" if route == "search" else "research",
                search_hint="paired run conditions" if route == "search" else None,
                severity="major",
                source="llm",
            )
            return verdict.model_copy(update={"decision": "revise", "issues": [issue]})

    reviewer, searcher, researcher = AnchoredReviewer(), FixtureSearcher(), ScriptedResearcher()
    batch = card_graph_runner(
        {"cards": [card], "evidence": attachments},
        guard,
        reviewer=reviewer,
        searcher=searcher,
        researcher=researcher,
        targeted_rework=True,
        defer_reader_rework=route != "default",
    )
    assert reviewer.calls == 1
    assert batch["cards"][0].final_status == "escalated"
    assert batch["cards"][0].evidence_items == items
    assert batch["review_log"][0]["review_verdict"]["decision"] == "revise"
    assert (batch["review_log"][-1]["guard"] == "source_bound_reader_rework") == (route == "defer")
    assert searcher.calls == (route == "search")
    assert researcher.calls == (route in {"default", "truncated", "unconfirmed"})


@pytest.mark.parametrize("options", [{}, {"no_review": True}, {"select_report_body": True}])
def test_reader_rework_requires_direct_audited_pipeline(tmp_path, options):
    with pytest.raises(ValueError, match="Reader rework deferral requires"):
        run_pipeline(
            None,
            date(2026, 11, 4),
            tmp_path,
            daily_report=True,
            direct_reader_writing=bool(options),
            defer_reader_rework=True,
            **options,
        )


def test_guard_bug_exits_real_feedback_graph(card_graph_runner, card, guard, monkeypatch):
    revise = graph.ResearchAgentNode.step

    def broken_increment(self, message):
        message = revise(self, message)
        message.round = guard.max_rounds + 2
        return message

    monkeypatch.setattr(graph.ResearchAgentNode, "step", broken_increment)
    result = run_card(
        card_graph_runner,
        card,
        guard,
        reviewer=RoundsReviewer(),
        researcher=ScriptedResearcher([{"limitations": card.limitations + ["Revised"]}]),
    )
    assert result["cards"][0].final_status == "escalated"
    assert [record["round"] for record in result["review_log"]] == [1, guard.max_rounds + 2]
    assert result["review_log"][-1]["guard"] == "guard_bug"
    assert sum(r["node"] == "ReviewAgentNode" for r in result["trace"].records) == 1


def test_zero_cards_emits_one_batch(card_graph_runner, guard):
    batch = {"cards": [], "untouched": object()}
    result = card_graph_runner(batch, guard, demo=True)
    assert result is batch and result["review_log"] == []


def test_zero_cards_full_pipeline(snapshot, examples, tmp_path):
    source = tmp_path / "empty.json"
    source.write_text(
        snapshot.model_copy(update={"events": []}).model_dump_json(), encoding="utf-8"
    )
    output = run_pipeline(
        source,
        date(2026, 10, 24),
        tmp_path / "outputs",
        synthetic=True,
        annotations_path=examples / "annotations.json",
    )
    manifest = json.loads((output / "manifest.json").read_text("utf-8"))
    assert manifest["selected_events"] == manifest["relevant_cards"] == 0
    assert (output / "cards.jsonl").read_text("utf-8") == ""
    assert (output / "review_log.jsonl").read_text("utf-8") == ""


def test_out_of_order_completion_retains_event_and_log_order(card_graph_runner, card, guard):
    slow = card.model_copy(update={"card_id": "slow"}, deep=True)
    fast = card.model_copy(update={"card_id": "fast"}, deep=True)
    irrelevant = card.model_copy(update={"card_id": "irrelevant", "relevant": False}, deep=True)
    batch = card_graph_runner(
        {"cards": [slow, fast, irrelevant]},
        guard,
        reviewer=RoundsReviewer(),
        searcher=FixtureSearcher(),
        researcher=ScriptedResearcher(
            [{"limitations": ["Revision 1"]}, {"limitations": ["Revision 2"]}]
        ),
    )
    assert [c.card_id for c in batch["cards"]] == ["slow", "fast", "irrelevant"]
    assert [r["card_id"] for r in batch["review_log"]] == [
        "slow",
        "slow",
        "slow",
        "fast",
        "irrelevant",
        "irrelevant",
    ]
    completions = [r["card_id"] for r in batch["trace"].records if r["status"] == "passed"]
    assert completions == ["fast", "slow"]
    assert batch["cards"][-1].final_status == "escalated"


@pytest.mark.parametrize("completed", [False, True])
def test_duplicate_terminal_is_error(card, guard, completed):
    ids = (card.card_id,) if completed else (card.card_id, "other")
    context = graph.CardBatch("run", {}, ids)
    message = graph.CardMessage("run", card, frozen_budget(card, guard), context, status="passed")
    collector = graph.CollectCards()
    collector.execute(message)
    with pytest.raises(ValueError, match="[Dd]uplicate"):
        collector.execute(message)


@pytest.mark.parametrize("filename", ["correct", "overclaim", "number_mismatch"])
def test_t1_reference_log_exact_parity(examples, card_graph_runner, guard, filename):
    card = EvidenceCardV2.model_validate_json(
        (examples / "review" / f"{filename}.json").read_text("utf-8")
    )
    reference_log = []
    expected = run_review_loop(
        card,
        CompositeReviewer(),
        FixtureSearcher(),
        ScriptedResearcher(),
        guard,
        frozen_budget(card, guard),
        review_log=reference_log,
    )
    result = card_graph_runner(
        {"cards": [card], "budgets": {card.card_id: frozen_budget(card, guard)}},
        guard,
        reviewer=CompositeReviewer(),
        searcher=FixtureSearcher(),
        researcher=ScriptedResearcher(),
    )
    assert result["cards"][0] == expected
    assert result["review_log"] == reference_log


def test_demo_reference_log_exact_parity(snapshot, examples, card_graph_runner, guard):
    from sage_vllm_daily.collectors.snapshot import select_events

    annotations = json.loads((examples / "annotations.json").read_text("utf-8"))
    cards = [
        EvidenceCard(
            event=event,
            analysis=Analysis.model_validate(annotations[event.event_id]),
            analysis_source="fixture",
        )
        for event in select_events(snapshot.events, date(2026, 10, 24))
    ]
    reference_log, expected = [], []
    for card in cards:
        prepared = card.model_copy(deep=True)
        prepared.evidence_items = [
            EvidenceItem(
                item_id=f"{card.card_id}:body",
                source_type="pr_body",
                locator=str(card.event.url) + "#body",
                text=card.event.body,
                retrieved_at=card.event.observed_at,
                retrieved_round=0,
            )
        ]
        budget = frozen_budget(card, guard)
        prepared, searcher, researcher = demo_agents(prepared, budget)
        expected.append(
            run_review_loop(
                prepared,
                CompositeReviewer(),
                searcher,
                researcher,
                guard,
                budget,
                review_log=reference_log,
            )
        )
    result = card_graph_runner(
        {"cards": cards, "budgets": {c.card_id: frozen_budget(c, guard) for c in cards}},
        guard,
        demo=True,
    )
    assert result["cards"] == expected
    assert result["review_log"] == reference_log


def test_resources_close_all_nodes_even_if_one_close_fails():
    resources = graph.CardGraphResources()
    closed = []

    class Resource:
        def __init__(self, fail):
            self.fail = fail

        def close(self):
            closed.append(self.fail)
            if self.fail:
                raise RuntimeError("close failed")

    resources.nodes.extend([Resource(True), Resource(False)])
    with pytest.raises(RuntimeError, match="cleanup"):
        resources.close()
    assert closed == [True, False] and resources.nodes == []


def attachment_marked(card, *, truncated):
    """One handoff attachment carrying the truncation flag the operator reads."""
    import hashlib
    from datetime import datetime, timezone

    from sage_vllm_daily.contracts.stages import EvidenceAttachment
    from sage_vllm_daily.schemas import EvidenceItem

    text = "measured 12.5 tok/s"
    return EvidenceAttachment(
        event_id=card.card_id,
        record_id="github:pull:example:1",
        material_id="material-1",
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        item=EvidenceItem(
            item_id="material-1",
            source_type="pr_body",
            locator="https://example.invalid/1",
            text=text,
            retrieved_at=datetime(2026, 10, 24, tzinfo=timezone.utc),
            retrieved_round=0,
            truncated=truncated,
        ),
        truncated=truncated,
    )


def test_missing_initial_evidence_blocks_an_automatic_pass(card_graph_runner, card, guard):
    from sage_vllm_daily.contracts.stages import EvidenceGap

    gap = EvidenceGap(
        event_id=card.card_id,
        record_id="github:pull:example:1",
        reason="no_materials",
        cause="Record has no archived material",
    )
    batch = card_graph_runner(
        {
            "cards": [card],
            "budgets": {card.card_id: frozen_budget(card, guard)},
            "evidence": [],
            "evidence_gaps": [gap],
        },
        guard,
        reviewer=RoundsReviewer(rounds=1),
    )

    final = batch["cards"][0]
    assert final.final_status == "escalated", "an ungrounded card must reach human review"
    assert batch["review_log"][-1]["guard"] == "evidence"
    assert "no_materials" in batch["review_log"][-1]["verdict"]["escalate_reason"]
    assert batch["review_log"][-1]["evidence_completeness"] == {
        "gap": "no_materials",
        "truncated": 0,
        "omitted": 0,
        "backfilled": 0,
    }


def test_truncated_evidence_is_recorded_without_blocking(card_graph_runner, card, guard):
    batch = card_graph_runner(
        {
            "cards": [card],
            "budgets": {card.card_id: frozen_budget(card, guard)},
            "evidence": [attachment_marked(card, truncated=True)],
            "evidence_gaps": [],
        },
        guard,
        reviewer=RoundsReviewer(rounds=1),
    )

    assert batch["cards"][0].final_status == "passed", "a usable prefix may still pass"
    assert batch["review_log"][-1]["evidence_completeness"] == {
        "gap": None,
        "truncated": 1,
        "omitted": 0,
        "backfilled": 0,
    }


@pytest.fixture
def pr_card(snapshot):
    """A card whose event really is a pull request, so attribution is decidable."""
    import hashlib

    event = snapshot.events[0]
    text = "verified source text"
    return EvidenceCard(
        event=event,
        analysis=Analysis(
            relevant=True,
            category="kernel",
            problem="p",
            mechanism="m",
            evidence_level="proposal",
            performance_summary=None,
            limitations=[],
            evidence_quotes=[text],
            relevance_reason="r",
        ),
        analysis_source="fixture",
        evidence_items=[
            EvidenceItem(
                item_id=f"github:pull:{event.repository}:{event.pr_number}:issue_comment:1:"
                + hashlib.sha256(text.encode()).hexdigest(),
                source_type="issue_comment",
                locator=f"https://github.com/{event.repository}/pull/{event.pr_number}"
                "#issuecomment-1",
                text=text,
                retrieved_at=event.observed_at,
                retrieved_round=0,
            )
        ],
    )


def _pr(card):
    """The card's pull request: v2 keeps it on the origin, v1 on the event."""
    origin = getattr(card, "origin", None)
    if getattr(origin, "kind", None) == "github_pr":
        return origin.repository, origin.pr_number
    return card.event.repository, card.event.pr_number


def _gap_batch(card, **extra):
    from sage_vllm_daily.contracts.stages import EvidenceGap

    gap = EvidenceGap(
        event_id=card.card_id,
        record_id="github:pull:example:1",
        reason="no_materials",
        cause="Record has no archived material",
    )
    return {"evidence_gaps": [gap], "evidence": [], "omitted": [], **extra}


def _backfilled(card, *, locator, item_id="review-added"):
    return card.evidence_items[0].model_copy(
        update={"item_id": item_id, "locator": locator, "retrieved_round": 1}
    )


def test_a_gap_without_added_evidence_keeps_blocking(pr_card):
    blocked, note = completeness(_gap_batch(pr_card), pr_card)

    assert blocked == "evidence:no_materials"
    assert note == {"gap": "no_materials", "truncated": 0, "omitted": 0, "backfilled": 0}


def test_evidence_from_elsewhere_does_not_clear_the_gap(pr_card):
    raised = pr_card.model_copy(
        update={
            "evidence_items": [
                *pr_card.evidence_items,
                _backfilled(pr_card, locator="https://example.invalid/other"),
            ]
        }
    )
    blocked, note = completeness(_gap_batch(raised), raised)

    assert blocked == "evidence:no_materials", "an unattributable locator proves nothing"
    assert note["backfilled"] == 0


def test_evidence_from_another_pull_request_does_not_clear_the_gap(pr_card):
    repository, number = _pr(pr_card)
    raised = pr_card.model_copy(
        update={
            "evidence_items": [
                *pr_card.evidence_items,
                _backfilled(
                    pr_card,
                    locator=f"https://github.com/{repository}/pull/{number + 1}#issuecomment-7",
                ),
            ]
        }
    )
    blocked, note = completeness(_gap_batch(raised), raised)

    assert blocked == "evidence:no_materials", "another PR is another event's evidence"
    assert note["backfilled"] == 0


def test_evidence_from_the_reported_pull_request_clears_the_gap(pr_card):
    repository, number = _pr(pr_card)
    raised = pr_card.model_copy(
        update={
            "evidence_items": [
                *pr_card.evidence_items,
                _backfilled(
                    pr_card,
                    locator=f"https://github.com/{repository}/pull/{number}#issuecomment-42",
                ),
            ]
        }
    )
    blocked, note = completeness(_gap_batch(raised), raised)

    assert blocked is None, "evidence from the same PR grounds the card"
    assert note["backfilled"] == 1


def test_an_item_from_the_handoff_alone_never_clears_a_gap(pr_card):
    """Round-0 evidence is what the gap is about; only a later round can close it."""
    blocked, note = completeness(_gap_batch(pr_card), pr_card)

    assert blocked is not None
    assert note["backfilled"] == 0
