from datetime import datetime

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.analysis.explode import ExplodeCards
from sage_vllm_daily.operators.report.collect import CollectCards
from sage_vllm_daily.operators.review.research import ResearchAgentNode
from sage_vllm_daily.operators.review.review import ReviewAgentNode
from sage_vllm_daily.operators.review.routing import MergeRework, ReworkCards, TerminalCards
from sage_vllm_daily.operators.review.search import SearchAgentNode
from sage_vllm_daily.runtime.card import CardGraphResources
from sage_vllm_daily.schemas import (
    LoopGuardConfig,
)


def build_card_review_graph(
    env,
    batches,
    run_id: str,
    guard: LoopGuardConfig,
    *,
    demo=False,
    no_review=False,
    config: ModelConfig | None = None,
    as_of: datetime | None = None,
    resources: CardGraphResources,
    profile=None,
    targeted_rework=False,
    defer_reader_rework=False,
    before_first_review_hook=None,
    rule_applicability=None,
    terminal_reuse=None,
):
    """Return a batch stream with the same contract consumed by RenderDraft."""
    future = env.from_future("card_rework")
    cards = batches.flatmap(ExplodeCards, run_id, guard, demo, no_review, terminal_reuse)
    merged = cards.filter(ReworkCards).connect(future).map(MergeRework, guard)
    reviewed = merged.map(
        ReviewAgentNode,
        guard,
        demo,
        config,
        as_of,
        resources,
        profile=profile,
        targeted_rework=targeted_rework,
        defer_reader_rework=defer_reader_rework,
        before_first_review_hook=before_first_review_hook,
        rule_applicability=rule_applicability,
    )
    terminal = reviewed.filter(TerminalCards)
    (
        reviewed.filter(ReworkCards)
        .map(
            SearchAgentNode, guard, demo, config, as_of, resources, targeted_rework=targeted_rework
        )
        .map(
            ResearchAgentNode,
            guard,
            demo,
            config,
            as_of,
            resources,
            targeted_rework=targeted_rework,
        )
        .fill_future(future)
    )
    return terminal.connect(cards.filter(TerminalCards)).map(CollectCards)
