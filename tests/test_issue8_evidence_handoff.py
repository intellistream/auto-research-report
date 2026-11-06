"""Issue #8: initial-evidence handoff and the AnalyzeEvents → Review boundary.

The graphs here use the production operators (`AnalyzeEvents`, `ExplodeCards`) in
a real `LocalEnvironment`; only the model agent is injected.
"""

import hashlib
import json

import pytest
from sage.foundation import BatchFunction, FlatMapFunction, MapFunction, SinkFunction
from sage.runtime import LocalEnvironment, StopSignal

from sage_vllm_daily.contracts.stages import EvidenceAttachment, EvidenceGap, PreparedInput
from sage_vllm_daily.schemas import (
    Analysis,
    EvidenceCard,
    EvidenceItem,
    LoopGuardConfig,
)


def guard():
    return LoopGuardConfig(
        max_tokens_per_card=16384,
        max_tool_calls_per_card=16,
        max_seconds_per_card=120,
    )


def item(event, text, *, kind="issue_comment", suffix="1"):
    material_id = f"github:pull:{event.repository}:{event.pr_number}:{kind}:{suffix}"
    return EvidenceItem(
        item_id=material_id,
        source_type=kind,
        locator=f"https://github.com/{event.repository}/pull/{event.pr_number}#{kind}-{suffix}",
        text=text,
        retrieved_at=event.observed_at,
        retrieved_round=0,
    )


def attachment(event, text, **kwargs):
    evidence = item(event, text, **kwargs)
    return EvidenceAttachment(
        event_id=event.event_id,
        record_id=f"github:pull:{event.repository}:{event.pr_number}",
        material_id=evidence.item_id,
        response_id="github:response:000001",
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        item=evidence,
    )


def batch_for(snapshot, events, attachments=(), *, gaps=(), body_semantics="single_material"):
    prepared = PreparedInput(
        snapshot=snapshot,
        events=events,
        evidence=list(attachments),
        evidence_gaps=list(gaps),
        body_semantics=body_semantics,
    )
    return prepared.apply_to({})


class Source(BatchFunction):
    def __init__(self, batch):
        super().__init__()
        self.batch = batch

    def execute(self):
        batch, self.batch = self.batch, None
        return batch if batch is not None else StopSignal("done")


class Collect(SinkFunction):
    def __init__(self, results):
        super().__init__()
        self.results = results

    def execute(self, value):
        self.results.append(value)


class Recorder:
    """Stands in for ResearchAgent: records what the operator actually handed over."""

    def __init__(self, config, budget, trace):
        self.seen = []
        self.fallbacks = []

    def analyze(self, event, evidence=(), *, body_fallback=True):
        self.seen.append((event.event_id, [entry.item_id for entry in evidence]))
        self.fallbacks.append(body_fallback)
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
                evidence_quotes=["m"],
                relevance_reason="r",
            ),
            analysis_source="fixture",
            evidence_items=[entry.model_copy(deep=True) for entry in evidence],
        )


def run_graph(batch, recorder):
    results = []
    env = LocalEnvironment("issue8-evidence")
    try:
        env.from_batch(Source, batch).map(_Analyze, recorder).map(_Explode).sink(Collect, results)
        env.submit(autostop=True)
    finally:
        env.close()
    # FlatMapFunction emits a list per batch; the sink sees that list.
    return [message for group in results for message in group]


class _Analyze(MapFunction):
    def __init__(self, recorder):
        super().__init__()
        self.recorder = recorder

    def execute(self, batch):
        from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents

        recorder = self.recorder
        return AnalyzeEvents(
            None,
            None,
            guard(),
            agent_factory=lambda config, budget, trace: recorder,
        ).execute(batch)


class _Explode(FlatMapFunction):
    def execute(self, batch):
        from sage_vllm_daily.operators.analysis.explode import ExplodeCards

        return ExplodeCards("run", guard()).execute(batch)


def test_selected_evidence_reaches_analysis_and_survives_review_handoff(snapshot):
    events = snapshot.events[:2]
    attachments = [attachment(events[0], "measured 12.5 tok/s"), attachment(events[1], "note")]
    batch = batch_for(snapshot, events, attachments)
    recorder = Recorder(None, None, None)

    messages = run_graph(batch, recorder)

    assert recorder.seen == [
        (events[0].event_id, [attachments[0].material_id]),
        (events[1].event_id, [attachments[1].material_id]),
    ]
    cards = [message.card for message in messages]
    assert [card.evidence_items[0].item_id for card in cards] == [
        attachments[0].material_id,
        attachments[1].material_id,
    ]
    # Review receives exactly the validated material: no synthesized body item.
    assert all(len(card.evidence_items) == 1 for card in cards)
    assert all(card.evidence_items[0].text != card.event.body for card in cards)
    # Cards reach Review unreviewed (round 0) with their evidence intact.
    assert all(message.card.round == 0 for message in messages)
    assert all(message.card.final_status == "pending" for message in messages)


def test_without_evidence_the_compatibility_body_item_is_kept(snapshot):
    """Old snapshots keep working; this path is explicitly a compatibility fallback."""
    events = snapshot.events[:1]
    recorder = Recorder(None, None, None)

    messages = run_graph(batch_for(snapshot, events), recorder)

    assert recorder.seen == [(events[0].event_id, [])]
    card = messages[0].card
    assert [entry.item_id for entry in card.evidence_items] == [f"{card.card_id}:body"]
    assert card.evidence_items[0].locator.endswith("#body")


def record_id(event):
    return f"github:pull:{event.repository}:{event.pr_number}"


def test_declared_gap_suppresses_the_flattened_body(snapshot):
    """A gap event must reach Review empty, not carrying the compatibility digest."""
    event = snapshot.events[0]
    gap = EvidenceGap(
        event_id=event.event_id,
        record_id=record_id(event),
        reason="no_materials",
        cause="Record has no archived material",
    )
    recorder = Recorder(None, None, None)

    messages = run_graph(
        batch_for(snapshot, [event], gaps=[gap], body_semantics="flattened_summary"), recorder
    )

    assert recorder.seen == [(event.event_id, [])]
    assert recorder.fallbacks == [False]
    card = messages[0].card
    assert card.evidence_items == [], "ExplodeCards must not re-fabricate #body"
    assert messages[0].context.batch["evidence_gaps"][0].reason == "no_materials"


def test_gap_contract_rejects_inconsistent_claims(snapshot):
    events = snapshot.events[:2]
    event = events[0]
    missing = EvidenceGap(event_id=event.event_id, reason="no_materials", cause="none")

    with pytest.raises(ValueError, match="unselected event"):
        PreparedInput(
            snapshot=snapshot,
            events=events,
            evidence_gaps=[missing.model_copy(update={"event_id": snapshot.events[-1].event_id})],
        )
    with pytest.raises(ValueError, match="One evidence gap per event"):
        PreparedInput(snapshot=snapshot, events=events, evidence_gaps=[missing, missing])
    with pytest.raises(ValueError, match="at least one entry"):
        PreparedInput(
            snapshot=snapshot,
            events=events,
            evidence_gaps=[missing.model_copy(update={"reason": "material_excluded"})],
        )
    # A budget gap may list what it dropped; a "nothing archived" gap may not.
    PreparedInput(
        snapshot=snapshot,
        events=events,
        evidence_gaps=[
            EvidenceGap(
                event_id=event.event_id,
                reason="char_budget",
                cause="none",
                excluded=[{"material_id": "m", "cause": "c"}],
            )
        ],
    )
    with pytest.raises(ValueError, match="Only excluded materials"):
        PreparedInput(
            snapshot=snapshot,
            events=events,
            evidence_gaps=[
                EvidenceGap(
                    event_id=event.event_id,
                    reason="no_materials",
                    cause="none",
                    excluded=[{"material_id": "m", "cause": "c"}],
                )
            ],
        )
    with pytest.raises(ValueError, match="cannot claim it is missing"):
        PreparedInput(
            snapshot=snapshot,
            events=events,
            evidence=[attachment(event, "text")],
            evidence_gaps=[missing],
        )


def test_gap_survives_serialisation_and_the_failure_checkpoint(snapshot):
    event = snapshot.events[0]
    gap = EvidenceGap(
        event_id=event.event_id,
        record_id=record_id(event),
        reason="material_excluded",
        cause="No archived material is admissible as initial evidence",
        excluded=[{"material_id": f"{record_id(event)}:pr_body:1", "cause": "Empty material"}],
    )
    prepared = PreparedInput(snapshot=snapshot, events=[event], evidence_gaps=[gap])
    restored = PreparedInput.model_validate_json(prepared.model_dump_json())
    assert restored.evidence_gaps == [gap]

    from sage_vllm_daily.contracts.stages import AnalysisCheckpoint

    checkpoint = AnalysisCheckpoint(
        **restored.model_dump(),
        cards=[],
        failures=[{"event_id": event.event_id, "error_type": "RuntimeError"}],
    )
    assert checkpoint.evidence_gaps == [gap]


def test_duplicate_locator_for_one_event_is_rejected(snapshot):
    event = snapshot.events[0]
    first = attachment(event, "same text")
    second = first.model_copy(
        update={"material_id": "other", "item": first.item.model_copy(update={"item_id": "other"})}
    )
    with pytest.raises(ValueError, match="Duplicate evidence locator"):
        PreparedInput(snapshot=snapshot, events=[event], evidence=[first, second])


def test_cross_event_and_conflicting_identity_are_rejected(snapshot):
    events = snapshot.events[:2]
    stray = attachment(snapshot.events[-1], "not selected")
    with pytest.raises(ValueError, match="unselected event"):
        PreparedInput(snapshot=snapshot, events=events, evidence=[stray])

    first = attachment(events[0], "alpha")
    conflicting = first.model_copy(
        update={
            "event_id": events[1].event_id,
            "sha256": hashlib.sha256(b"beta").hexdigest(),
            "item": first.item.model_copy(update={"text": "beta"}),
        }
    )
    with pytest.raises(ValueError, match="different evidence text"):
        PreparedInput(snapshot=snapshot, events=events, evidence=[first, conflicting])


def test_attachment_digest_and_round_are_enforced(snapshot):
    event = snapshot.events[0]
    good = attachment(event, "text")
    with pytest.raises(ValueError, match="digest"):
        EvidenceAttachment(**{**good.model_dump(), "sha256": "0" * 64})
    with pytest.raises(ValueError, match="round 0"):
        EvidenceAttachment(
            **{
                **good.model_dump(),
                "item": good.item.model_copy(update={"retrieved_round": 1}).model_dump(),
            }
        )


def test_partial_collection_cannot_enter_analysis(snapshot):
    event = snapshot.events[0]
    with pytest.raises(ValueError, match="incomplete"):
        PreparedInput(
            snapshot=snapshot.model_copy(update={"collection_complete": False}),
            events=[event],
            evidence=[attachment(event, "text")],
        )


def test_analysis_failure_checkpoint_keeps_evidence(snapshot, tmp_path):
    from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents

    events = snapshot.events[:2]
    attachments = [attachment(events[0], "ok"), attachment(events[1], "boom")]

    class Failing(Recorder):
        def analyze(self, event, evidence=(), *, body_fallback=True):
            if event.event_id == events[1].event_id:
                raise RuntimeError("model failed")
            return super().analyze(event, evidence)

    path = tmp_path / "analysis-checkpoint.json"
    node = AnalyzeEvents(
        None,
        None,
        guard(),
        checkpoint_path=path,
        agent_factory=lambda config, budget, trace: Failing(config, budget, trace),
    )
    with pytest.raises(RuntimeError, match="checkpoint"):
        node.execute(batch_for(snapshot, events, attachments))

    checkpoint = json.loads(path.read_text(encoding="utf-8"))
    assert checkpoint["status"] == "failed"
    assert [failure["event_id"] for failure in checkpoint["failures"]] == [events[1].event_id]
    assert [entry["material_id"] for entry in checkpoint["evidence"]] == [
        attachments[0].material_id,
        attachments[1].material_id,
    ]


def test_archived_material_keeps_identity_through_the_handoff(tmp_path):
    from test_github_retrieval import NOW, collect

    from sage_vllm_daily.operators.search._initial_evidence import evidence_attachments
    from sage_vllm_daily.retrieval.storage import snapshot_v1

    bundle = collect(tmp_path)
    event = next(entry for entry in bundle.events if entry.event_type == "merged")
    comment = next(entry for entry in bundle.materials if entry.kind == "issue_comment")
    attachments = evidence_attachments(
        bundle,
        {event.event_id: [comment.material_id]},
        as_of=NOW,
        max_chars=500,
        max_total_chars=5000,
    )
    assert len(attachments) == 1
    attachment_ = attachments[0]
    assert attachment_.material_id == comment.material_id
    assert attachment_.record_id == comment.record_id
    assert attachment_.response_id == comment.response_id
    assert attachment_.item.text == comment.content

    snapshot = snapshot_v1(bundle)
    selected = next(entry for entry in snapshot.events if entry.event_id == event.event_id)
    prepared = PreparedInput(snapshot=snapshot, events=[selected], evidence=attachments)
    index = prepared.evidence_index()
    assert [entry.item_id for entry in index[event.event_id]] == [comment.material_id]

    recorder = Recorder(None, None, None)
    messages = run_graph(prepared.apply_to({}), recorder)
    assert messages[0].card.evidence_items[0].locator == str(comment.url)


def _analysis():
    return Analysis(
        relevant=True,
        category="kernel",
        problem="p",
        mechanism="m",
        evidence_level="proposal",
        performance_summary=None,
        limitations=[],
        evidence_quotes=["m"],
        relevance_reason="r",
    )


def test_fixture_analysis_retains_handed_off_evidence(snapshot):
    from sage_vllm_daily.contracts.stages import AnalyzedBatch
    from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents

    event = snapshot.events[0]
    source = attachment(event, "verified source text")
    batch = batch_for(snapshot, [event], [source], body_semantics="flattened_summary")
    result = AnalyzeEvents({event.event_id: _analysis().model_dump()}, None, guard()).execute(batch)

    analyzed = AnalyzedBatch.from_batch(result)
    assert analyzed.cards[0].evidence_items == [source.item]
    assert analyzed.evidence == [source]


def test_analysis_rejects_agent_changes_to_initial_evidence(snapshot):
    from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents, InitialAnalysisFailed

    event = snapshot.events[0]
    source = attachment(event, "verified source text")
    batch = batch_for(snapshot, [event], [source])

    class Altering(Recorder):
        def analyze(self, event, evidence=(), *, body_fallback=True):
            card = super().analyze(event, evidence, body_fallback=body_fallback)
            card.evidence_items[0].text = "changed by agent"
            return card

    node = AnalyzeEvents(
        None,
        None,
        guard(),
        agent_factory=lambda config, budget, trace: Altering(config, budget, trace),
    )
    with pytest.raises(InitialAnalysisFailed) as raised:
        node.execute(batch)

    assert raised.value.checkpoint.failures[0].error_type == "ValueError"
    assert raised.value.checkpoint.evidence == [source]


def test_research_agent_uses_supplied_evidence_without_duplicating_body(snapshot):
    from sage_vllm_daily.agents.research import ResearchAgent
    from sage_vllm_daily.config import ModelConfig

    event = snapshot.events[0]
    supplied = item(event, "measured 12.5 tok/s")
    agent = ResearchAgent(ModelConfig("https://fixture.invalid/v1", "fixture"))
    seen = []

    def fake_run(card_id, round, system, payload, schema, *, budget):
        assert "body" not in payload["event"]
        seen.extend(entry["item_id"] for entry in payload["evidence"])
        return _analysis()

    agent._run = fake_run
    card = agent.analyze(event, [supplied])

    assert seen == [supplied.item_id]
    assert [entry.item_id for entry in card.evidence_items] == [supplied.item_id]
    assert all(entry.locator != event.url for entry in card.evidence_items)


def test_flattened_body_does_not_bypass_empty_evidence(snapshot):
    from sage_vllm_daily.agents.research import ResearchAgent
    from sage_vllm_daily.config import ModelConfig

    event = snapshot.events[0]
    agent = ResearchAgent(ModelConfig("https://fixture.invalid/v1", "fixture"))

    def fake_run(card_id, round, system, payload, schema, *, budget):
        assert "body" not in payload["event"]
        assert payload["evidence"] == []
        return _analysis()

    agent._run = fake_run
    assert agent.analyze(event, body_fallback=False).evidence_items == []


def test_research_agent_keeps_body_fallback_for_legacy_callers(snapshot):
    from sage_vllm_daily.agents.research import ResearchAgent
    from sage_vllm_daily.config import ModelConfig

    event = snapshot.events[0]
    agent = ResearchAgent(ModelConfig("https://fixture.invalid/v1", "fixture"))
    seen = []

    def fake_run(card_id, round, system, payload, schema, *, budget):
        seen.extend(entry["item_id"] for entry in payload["evidence"])
        return _analysis()

    agent._run = fake_run
    card = agent.analyze(event)

    assert seen == [f"{event.event_id}:body"]
    assert card.evidence_items[0].item_id == f"{event.event_id}:body"


def test_prefix_is_completed_through_the_review_graph(snapshot, card_graph_runner):
    """Cross-operator: the review loop replaces a prefix with the full observation."""
    from test_review_graph import RoundsReviewer, ScriptedResearcher

    from sage_vllm_daily.agents import Budget
    from sage_vllm_daily.schemas import EvidenceCard, SearchOutcome

    event = snapshot.events[0]
    full = "measured 12.5 tok/s at 32 concurrent requests"
    prefix = EvidenceItem(
        item_id=(
            f"github:pull:{event.repository}:{event.pr_number}:issue_comment:8:"
            + hashlib.sha256(full.encode("utf-8")).hexdigest()
        ),
        source_type="issue_comment",
        locator=f"https://github.com/{event.repository}/pull/{event.pr_number}#issuecomment-8",
        text="measured 12.5 ",
        retrieved_at=event.observed_at,
        retrieved_round=0,
        truncated=True,
    )
    card = EvidenceCard(
        event=event,
        analysis=_analysis(),
        analysis_source="fixture",
        evidence_items=[prefix],
    )

    class CompletingSearcher:
        def search(self, card, issues, round):
            item = prefix.model_copy(
                update={"text": full, "truncated": False, "retrieved_round": round}
            )
            outcomes = [
                SearchOutcome(issue_id=issue.issue_id, found=True, new_item_ids=[item.item_id])
                for issue in issues
            ]
            return [item], outcomes

    batch = card_graph_runner(
        {
            "cards": [card],
            "budgets": {card.card_id: Budget.from_config(card.card_id, guard(), clock=lambda: 0.0)},
        },
        guard(),
        reviewer=RoundsReviewer(rounds=2, search=True),
        searcher=CompletingSearcher(),
        researcher=ScriptedResearcher(),
    )

    kept = batch["cards"][0].evidence_items
    assert [item.item_id for item in kept] == [prefix.item_id], "identity survives the upgrade"
    assert kept[0].text == full
    assert kept[0].truncated is False
    assert batch["review_log"][0]["added_evidence"][0]["text"] == full
