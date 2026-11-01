"""Graph-only routing, aggregation, exception and reference parity contracts."""

import json
from datetime import date

import pytest

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.pipeline import run_pipeline
from sage_vllm_daily.review import graph
from sage_vllm_daily.review.fakes import FixtureSearcher, ScriptedResearcher, demo_agents
from sage_vllm_daily.review.loop import CompositeReviewer, run_review_loop
from sage_vllm_daily.schemas import (
    Analysis,
    EvidenceCard,
    EvidenceCardV2,
    EvidenceItem,
    LoopGuardConfig,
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


def test_backfilled_evidence_clears_the_initial_gap(card_graph_runner, card, guard):
    """A gap is about the handoff; evidence found during review grounds the card."""
    from sage_vllm_daily.contracts.stages import EvidenceGap

    gap = EvidenceGap(
        event_id=card.card_id,
        record_id="github:pull:example:1",
        reason="no_materials",
        cause="Record has no archived material",
    )
    backfilled = card.evidence_items[0].model_copy(
        update={
            "item_id": "review-added",
            "locator": "https://example.invalid/review/added",
            "retrieved_round": 1,
        }
    )
    raised = card.model_copy(update={"evidence_items": [*card.evidence_items, backfilled]})
    batch = card_graph_runner(
        {
            "cards": [raised],
            "budgets": {raised.card_id: frozen_budget(raised, guard)},
            "evidence": [],
            "evidence_gaps": [gap],
        },
        guard,
        reviewer=RoundsReviewer(rounds=1),
    )

    assert batch["cards"][0].final_status == "passed", "backfilled evidence grounds the card"
    note = batch["review_log"][-1]["evidence_completeness"]
    assert note["gap"] == "no_materials" and note["backfilled"] == 1


def test_omitted_materials_are_logged_without_blocking(card_graph_runner, card, guard):
    from sage_vllm_daily.contracts.stages import OmittedMaterial

    batch = card_graph_runner(
        {
            "cards": [card],
            "budgets": {card.card_id: frozen_budget(card, guard)},
            "evidence": [],
            "evidence_gaps": [],
            "omitted": [
                OmittedMaterial(
                    event_id=card.card_id,
                    material_id="material-2",
                    cause="Character budget left less than the minimum prefix",
                )
            ],
        },
        guard,
        reviewer=RoundsReviewer(rounds=1),
    )

    assert batch["cards"][0].final_status == "passed"
    assert batch["review_log"][-1]["evidence_completeness"]["omitted"] == 1
