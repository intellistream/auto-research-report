"""P0: the archive → review backfill identity chain, with no hand-made IDs.

Every item here comes from a real `CollectionBundle` or from the production
`lookup.github` client behind `httpx.MockTransport`. Nothing rewrites an `item_id`
to make two observations look alike, because that is exactly the bug this file
exists to catch: an archived item is identified by
``{record}:{object}:sha256(full content)`` while a lookup item is identified by
``github:sha256([kind, locator, text])``, so the two can never share an ID even
when they describe the same comment.
"""

import hashlib
import json
from datetime import datetime, timezone

import httpx
from test_search_agent import CONFIG, offline  # noqa: F401 - autouse fixture
from test_search_events import DAY, collect, timed_pr

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.agents.search import SearchAgent
from sage_vllm_daily.contracts.stages import PreparedInput
from sage_vllm_daily.operators.search.events import SearchEvents
from sage_vllm_daily.review.loop import CompositeReviewer
from sage_vllm_daily.schemas import Analysis, EvidenceCard, ReviewIssue

REPO = "vllm-project/vllm"
COMMENT_ID = 8
COMMENT_URL = f"https://github.com/{REPO}/pull/1#issuecomment-{COMMENT_ID}"
# Long enough that a small per-event budget keeps only a prefix of it.
FULL_COMMENT = (
    "Kernel latency measured 12.5 tok/s at 32 concurrent requests, "
    "with 41.2 GB peak memory and a 1.7x gain over the previous build. "
) * 40


def comment_row(body=FULL_COMMENT, *, updated="2026-10-24T07:30:00Z"):
    return dict(
        id=COMMENT_ID,
        body=body,
        html_url=COMMENT_URL,
        created_at="2026-10-24T07:00:00Z",
        updated_at=updated,
    )


def collection_with_long_comment(tmp_path, *, body=FULL_COMMENT):
    """A real bundle whose PR carries one comment longer than the budget."""

    def respond(req):
        if req.url.path == "/search/issues":
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "incomplete_results": False,
                    "items": [timed_pr(1, body="Kernel improvement")],
                },
            )
        tail = req.url.path.rsplit("/", 1)[1]
        if "/pulls/" in req.url.path and tail.isdigit():
            return httpx.Response(200, json=timed_pr(1, body="Kernel improvement"))
        if req.url.path.endswith("/comments"):
            return httpx.Response(200, json=[comment_row(body)])
        return httpx.Response(200, json=[])

    return collect(tmp_path, respond)


def archive_comment(bundle):
    """The archived comment material, exactly as the collection stored it."""
    materials = [material for material in bundle.materials if material.kind == "issue_comment"]
    assert len(materials) == 1
    return materials[0]


def github_api(row):
    """The production lookup hits this instead of api.github.com."""

    def respond(request):
        if request.url.path.endswith("/issues/1/comments"):
            return httpx.Response(200, json=[row])
        return httpx.Response(200, json=[])

    return respond


def first_round_card(bundle, *, max_chars):
    """Run the production SearchEvents and hand its items to a card."""
    batch = SearchEvents(bundle, DAY, 20, max_chars_per_event=max_chars).execute()
    prepared = PreparedInput.from_batch(batch)
    event = prepared.events[0]
    card = EvidenceCard(
        event=event,
        analysis=Analysis(
            relevant=True,
            category="kernel",
            problem="p",
            mechanism="m",
            evidence_level="proposal",
            performance_summary=None,
            limitations=[],
            evidence_quotes=["m"],
            relevance_reason="r",
        ),
        analysis_source="fixture",
        # One card is one event: a PR's other events reuse the same materials.
        evidence_items=[
            attachment.item
            for attachment in prepared.evidence
            if attachment.event_id == event.event_id
        ],
    )
    return prepared, card


def search_issue(card):
    return ReviewIssue(
        issue_id="gap",
        card_id=card.card_id,
        field="performance",
        claim="Missing throughput measurement",
        issue_type="evidence_gap",
        target="search",
        search_hint="source: issue_comment; find: throughput",
        severity="major",
        source="llm",
    )


def done_reply():
    """The deterministic route should finish first; this only ends a stray loop."""
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {"content": json.dumps({"done": True})},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        },
    )


def searcher_for(card, row):
    client = httpx.Client(transport=httpx.MockTransport(github_api(row)))
    return SearchAgent(
        CONFIG,
        budget=Budget(card.card_id),
        api_key="offline-test-credential",
        transport=httpx.MockTransport(lambda request: done_reply()),
        github_client=client,
        as_of=datetime(2026, 10, 24, 15, 59, 59, 999999, tzinfo=timezone.utc),
    )


def test_the_budget_really_keeps_only_a_prefix(tmp_path):
    """Guard the fixture itself: without a prefix there is nothing to complete."""
    bundle = collection_with_long_comment(tmp_path)
    material = archive_comment(bundle)
    prepared, card = first_round_card(bundle, max_chars=800)

    truncated = [item for item in card.evidence_items if item.locator == COMMENT_URL]
    assert truncated, "the archived comment must be handed to analysis"
    assert truncated[0].truncated is True
    assert len(truncated[0].text) < len(FULL_COMMENT)
    # The ID encodes the digest of the *whole* material, so it never matches the
    # prefix text: this is the identity/content mismatch the chain must respect.
    assert truncated[0].item_id == material.material_id
    assert truncated[0].item_id.endswith(material.sha256)


def test_a_lookup_observation_of_the_same_version_completes_the_prefix(tmp_path):
    """The core P0 regression: production lookup must be able to finish the item."""
    bundle = collection_with_long_comment(tmp_path)
    material = archive_comment(bundle)
    prepared, card = first_round_card(bundle, max_chars=800)
    prefix = next(item for item in card.evidence_items if item.locator == COMMENT_URL)

    items, outcomes = searcher_for(card, comment_row()).search(card, [search_issue(card)], 1)

    assert items, "the completed observation must be handed to the review loop"
    assert outcomes[0].found and outcomes[0].new_item_ids == [prefix.item_id]
    completed = items[0]
    assert completed.item_id == material.material_id, "archive identity must survive"
    assert completed.locator == COMMENT_URL
    assert completed.text == FULL_COMMENT
    assert completed.truncated is False
    # The point of keeping the archive ID: identity and content agree again.
    assert completed.item_id.endswith(hashlib.sha256(completed.text.encode()).hexdigest())
    assert completed.retrieved_round == 1


def test_an_edited_comment_is_refused_not_merged(tmp_path):
    """A later version is a different material, never a completion of this one."""
    bundle = collection_with_long_comment(tmp_path)
    prepared, card = first_round_card(bundle, max_chars=800)
    prefix = next(item for item in card.evidence_items if item.locator == COMMENT_URL)
    edited = FULL_COMMENT + " EDIT: the 1.7x figure was retracted."

    items, outcomes = searcher_for(card, comment_row(edited)).search(card, [search_issue(card)], 1)

    assert items == [], "an edited observation must not overwrite archived evidence"
    assert outcomes[0].new_item_ids == []
    kept = next(item for item in card.evidence_items if item.locator == COMMENT_URL)
    assert kept.text == prefix.text, "archived evidence stays byte-identical"


# --- cross-operator: the same chain through the production review graph ---------


class BackfillReviewer:
    """Round 1 asks only for the backfill; later rounds use the base verdict.

    A revision is deliberately not requested in the same round: research runs before
    search in this graph, so it would be handed the prefix. Asking for both would
    also end the loop as an oscillation, because an unchanged analysis hashes the
    same even when the evidence grew.
    """

    def __init__(self, rounds=2):
        self.rounds = rounds

    def review(self, card, round):
        verdict = CompositeReviewer().review(card, round)
        if round >= self.rounds:
            return verdict
        issue = ReviewIssue(
            issue_id="gap",
            card_id=card.card_id,
            field="performance",
            claim="Throughput needs a source",
            issue_type="evidence_gap",
            target="search",
            search_hint="source: issue_comment; find: throughput",
            severity="major",
            source="llm",
        )
        return verdict.model_copy(update={"decision": "revise", "issues": [issue]})


def _empty_rewrites():
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {"content": json.dumps({"rewrites": []})},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        },
    )


def test_the_graph_backfill_then_the_real_researcher_sees_the_full_text(
    tmp_path, card_graph_runner
):
    """SearchEvents → production review graph → SearchAgent → ResearchAgent.

    The backfill runs inside the graph. The revision is requested afterwards on the
    same card, with the production researcher, because research runs *before* search
    in this graph and an unchanged analysis would end the next round as an
    oscillation before a second revision could be asked for.
    """
    from test_review_graph import frozen_budget

    from sage_vllm_daily.agents.research import ResearchAgent
    from sage_vllm_daily.schemas import LoopGuardConfig

    bundle = collection_with_long_comment(tmp_path)
    material = archive_comment(bundle)
    _, card = first_round_card(bundle, max_chars=800)
    quote = "Kernel latency measured 12.5 tok/s"
    card = card.model_copy(
        update={"analysis": card.analysis.model_copy(update={"evidence_quotes": [quote]})}
    )
    prefix = next(item for item in card.evidence_items if item.locator == COMMENT_URL)
    assert quote in prefix.text and prefix.truncated is True

    guard = LoopGuardConfig(
        max_tokens_per_card=10000, max_tool_calls_per_card=16, max_seconds_per_card=60
    )
    batch = card_graph_runner(
        {"cards": [card], "budgets": {card.card_id: frozen_budget(card, guard)}},
        guard,
        reviewer=BackfillReviewer(),
        searcher=searcher_for(card, comment_row()),
        # The node builds its agent eagerly, so inject one instead of letting it
        # reach for a personal key. Round 1 asks only for search, so it is unused.
        researcher=ResearchAgent(
            CONFIG,
            api_key="offline-test-credential",
            transport=httpx.MockTransport(lambda request: _empty_rewrites()),
            budget=Budget(card.card_id, max_seconds=60),
        ),
    )

    final = batch["cards"][0]
    kept = next(item for item in final.evidence_items if item.locator == COMMENT_URL)
    assert kept.text == FULL_COMMENT, "the production graph completed the prefix"
    assert kept.item_id == material.material_id, "archive identity is unchanged"
    assert kept.truncated is False
    assert quote in kept.text, "the original citation is still verifiable"
    added = [
        entry["item_id"]
        for record in batch["review_log"]
        for entry in record.get("added_evidence", [])
    ]
    assert kept.item_id in added, "the loop records the completion as new evidence"

    payloads = []

    def revise_reply(request):
        # The payload travels inside the chat messages, so keep the whole body.
        payloads.append(request.content.decode("utf-8"))
        return _empty_rewrites()

    researcher = ResearchAgent(
        CONFIG,
        api_key="offline-test-credential",
        transport=httpx.MockTransport(revise_reply),
        budget=Budget(final.card_id, max_seconds=60),
    )
    issue = ReviewIssue(
        issue_id="limits",
        card_id=final.card_id,
        field="limitations",
        claim="Review concern",
        issue_type="unsupported",
        target="research",
        severity="major",
        source="llm",
    )
    researcher.revise(final, [issue], final.evidence_items)

    assert payloads, "the researcher must be asked to revise"
    assert any(FULL_COMMENT in body for body in payloads), (
        "the complete material reaches the revision input"
    )


def test_an_observation_after_the_cutoff_is_not_used(tmp_path):
    """A comment updated after the report cutoff describes a later state."""
    bundle = collection_with_long_comment(tmp_path)
    _, card = first_round_card(bundle, max_chars=800)
    late = comment_row(updated="2026-10-26T07:30:00Z")

    items, outcomes = searcher_for(card, late).search(card, [search_issue(card)], 1)

    assert items == [], "an observation past the cutoff must not complete the prefix"
    assert outcomes[0].new_item_ids == []
