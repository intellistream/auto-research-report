from datetime import timedelta

import pytest
from test_github_retrieval import NOW, collect

from sage_vllm_daily.operators.search._initial_evidence import initial_evidence


def test_maps_selected_archived_comment_with_material_identity(tmp_path):
    bundle = collect(tmp_path)
    event = next(e for e in bundle.events if e.event_type == "merged")
    comment = next(m for m in bundle.materials if m.kind == "issue_comment")
    items = initial_evidence(
        bundle, event.event_id, [comment.material_id], as_of=NOW, max_chars=500
    )
    assert len(items) == 1
    assert items[0].item_id == comment.material_id
    assert items[0].locator == str(comment.url)
    assert items[0].text == comment.content
    assert items[0].retrieved_at == comment.captured_at and items[0].retrieved_round == 0


def test_rejects_unknown_duplicate_unavailable_and_late_material(tmp_path):
    bundle = collect(tmp_path)
    event = next(e for e in bundle.events if e.event_type == "merged")
    comment = next(m for m in bundle.materials if m.kind == "issue_comment")
    for ids, as_of, limit in [
        (["missing"], NOW, 500),
        ([comment.material_id, comment.material_id], NOW, 500),
        ([comment.material_id], NOW, 1),
        ([comment.material_id], comment.updated_at - timedelta(seconds=1), 500),
        ([comment.material_id], comment.captured_at + timedelta(seconds=1), 500),
    ]:
        with pytest.raises(ValueError):
            initial_evidence(bundle, event.event_id, ids, as_of=as_of, max_chars=limit)
    with pytest.raises(ValueError):
        initial_evidence(bundle, "unknown", [], as_of=NOW, max_chars=500)


def test_rejects_partial_collection_and_wrong_record(tmp_path):
    bundle = collect(tmp_path)
    event = next(e for e in bundle.events if e.event_type == "merged")
    comment = next(m for m in bundle.materials if m.kind == "issue_comment")
    with pytest.raises(ValueError, match="Incomplete"):
        initial_evidence(
            bundle.model_copy(update={"status": "partial"}),
            event.event_id,
            [comment.material_id],
            as_of=NOW,
            max_chars=500,
        )
    other = comment.model_copy(update={"record_id": "github:pull:vllm-project/vllm:99"})
    altered = bundle.model_copy(
        update={"materials": [other if m == comment else m for m in bundle.materials]}
    )
    with pytest.raises(ValueError, match="different record"):
        initial_evidence(altered, event.event_id, [comment.material_id], as_of=NOW, max_chars=500)


def test_selected_evidence_reaches_research_and_card(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from sage_vllm_daily.agents.research import ResearchAgent
    from sage_vllm_daily.retrieval.storage import snapshot_v1
    from sage_vllm_daily.schemas import Analysis

    bundle = collect(tmp_path)
    event = next(e for e in bundle.events if e.event_type == "merged")
    comment = next(m for m in bundle.materials if m.kind == "issue_comment")
    raw = next(e for e in snapshot_v1(bundle).events if e.event_id == event.event_id)
    evidence = initial_evidence(
        bundle, event.event_id, [comment.material_id], as_of=NOW, max_chars=500
    )
    agent = ResearchAgent(SimpleNamespace(model="fixture"))
    seen = []

    def fake_run(card_id, round, system, payload, schema):
        seen.extend(payload["evidence"])
        return Analysis(
            relevant=True,
            relevance_reason="kernel",
            category="kernel",
            problem="问题",
            mechanism="机制",
            evidence_level="microbenchmark",
            performance_summary=None,
            limitations=["没有数值"],
            evidence_quotes=[comment.content],
        )

    monkeypatch.setattr(agent, "_run", fake_run)
    card = agent.analyze(raw, evidence)
    assert any(item["item_id"] == comment.material_id for item in seen)
    assert card.evidence_items[-1] == evidence[0]
    assert card.analysis.evidence_quotes == [comment.content]


def test_archived_comments_pass_through_sage_runtime(tmp_path):
    from sage.foundation import BatchFunction, MapFunction, SinkFunction
    from sage.runtime import LocalEnvironment, StopSignal

    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

    staging = tmp_path / "staging"
    bundle = collect(staging)
    archive = save_collection(bundle, staging, tmp_path / "archive")
    replayed = replay_collection(archive)
    event = next(e for e in replayed.events if e.event_type == "merged")
    comment = next(m for m in replayed.materials if m.kind == "issue_comment")
    results = []

    class Source(BatchFunction):
        def __init__(self):
            super().__init__()
            self.done = False

        def execute(self):
            if self.done:
                return StopSignal("done")
            self.done = True
            return replayed

    class Attach(MapFunction):
        def execute(self, incoming):
            return initial_evidence(
                incoming, event.event_id, [comment.material_id], as_of=NOW, max_chars=500
            )

    class Sink(SinkFunction):
        def execute(self, items):
            results.extend(items)

    env = LocalEnvironment("initial-evidence-test")
    try:
        env.from_batch(Source).map(Attach).sink(Sink)
        env.submit(autostop=True)
    finally:
        env.close()
    assert [item.item_id for item in results] == [comment.material_id]
    assert results[0].text == comment.content
