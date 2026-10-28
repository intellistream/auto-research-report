"""Deterministic offline agents. Fixture text is data, never executable script."""

from copy import deepcopy

from sage_vllm_daily.agents.harness import Budget
from sage_vllm_daily.review.loop import Card
from sage_vllm_daily.review.profile import ReportProfile
from sage_vllm_daily.review.rules import rule_review
from sage_vllm_daily.schemas import EvidenceCard, EvidenceItem, ReviewIssue, SearchOutcome


class ScriptedResearcher:
    """Apply one nested field patch per revision, or intentionally never fix.

    Dictionaries merge recursively; lists replace entire fields. An exhausted
    script is a no-op. cycle=True repeats patches to exercise oscillation.
    """

    def __init__(self, script: list[dict] | None = None, *, never_fix=False, cycle=False):
        self.script = deepcopy(script or [])
        self.never_fix = never_fix
        self.cycle = cycle
        self.calls = 0

    def revise(self, card: Card, issues: list[ReviewIssue], evidence: list[EvidenceItem]) -> Card:
        index = self.calls
        self.calls += 1
        if self.never_fix or not self.script or (index >= len(self.script) and not self.cycle):
            return card.model_copy(deep=True)
        patch = self.script[index % len(self.script)]
        data = card.model_dump()

        def merge(target, update):
            for key, value in update.items():
                if isinstance(value, dict) and isinstance(target.get(key), dict):
                    merge(target[key], value)
                else:
                    target[key] = deepcopy(value)

        merge(data, patch)
        data["evidence_items"] = [item.model_dump() for item in evidence]
        return type(card).model_validate(data)


class FixtureSearcher:
    """Exact search_hint lookup; an absent hint or never_find returns no evidence."""

    def __init__(
        self,
        fixtures: dict[str, list[EvidenceItem]] | None = None,
        *,
        never_find=False,
        budget: Budget | None = None,
    ):
        self.fixtures = deepcopy(fixtures or {})
        self.never_find = never_find
        self.budget = budget
        self.calls = 0

    def search(
        self, card: Card, issues: list[ReviewIssue], round: int
    ) -> tuple[list[EvidenceItem], list[SearchOutcome]]:
        items, outcomes = [], []
        known = {item.locator for item in card.evidence_items}
        for issue in issues:
            if self.budget is not None:
                self.budget.before_tool()
            self.calls += 1
            found = [] if self.never_find else self.fixtures.get(issue.search_hint, [])
            copies = [
                item.model_copy(update={"retrieved_round": round}, deep=True) for item in found
            ]
            items.extend(copies)
            outcomes.append(
                SearchOutcome(
                    issue_id=issue.issue_id,
                    found=bool(found),
                    new_item_ids=list(
                        dict.fromkeys(item.item_id for item in copies if item.locator not in known)
                    ),
                )
            )
        return items, outcomes


def demo_agents(
    card: EvidenceCard, budget: Budget
) -> tuple[EvidenceCard, FixtureSearcher, ScriptedResearcher]:
    """Only the two shipped synthetic IDs receive the deliberate demo scenarios."""
    card = card.model_copy(deep=True)
    if card.event.provenance != "synthetic":
        raise ValueError("Demo agents require synthetic input")
    if card.card_id == "synthetic-kernel-1":
        text = (
            "SYNTHETIC supplementary fixture, not a real benchmark. "
            "Hardware: synthetic GPU. Model: synthetic model. "
            "Workload: synthetic workload. Baseline revision: fixture-before."
        )
        item = EvidenceItem(
            item_id="demo-benchmark-conditions",
            source_type="diff",
            locator=str(card.event.url) + "#synthetic-benchmark-conditions",
            text=text,
            retrieved_at=card.event.observed_at,
            retrieved_round=0,
        )
        hints = {
            issue.search_hint: [item]
            for issue in rule_review(card, profile=ReportProfile())
            if issue.target == "search"
        }
        if not hints:
            # Full source gaps now route directly to research. The scripted
            # demo still cites this canned supplement, so attach it before
            # review when no search step will supply it.
            card.evidence_items.append(item)
        patch = {
            "analysis": {
                "limitations": card.analysis.limitations + [text],
                "evidence_quotes": card.analysis.evidence_quotes + [text],
            }
        }
        return card, FixtureSearcher(hints, budget=budget), ScriptedResearcher([patch])
    if card.card_id == "synthetic-ascend-2":
        # Deliberately unsupported synthetic draft; never enters the main report.
        card.analysis.performance_summary = "Ascend 吞吐提升99%。"
    return card, FixtureSearcher(never_find=True, budget=budget), ScriptedResearcher(never_fix=True)
