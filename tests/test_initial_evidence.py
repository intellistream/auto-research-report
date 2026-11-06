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
    from sage_vllm_daily.agents.research import ResearchAgent
    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.retrieval.storage import snapshot_v1
    from sage_vllm_daily.schemas import Analysis

    bundle = collect(tmp_path)
    event = next(e for e in bundle.events if e.event_type == "merged")
    comment = next(m for m in bundle.materials if m.kind == "issue_comment")
    raw = next(e for e in snapshot_v1(bundle).events if e.event_id == event.event_id)
    evidence = initial_evidence(
        bundle, event.event_id, [comment.material_id], as_of=NOW, max_chars=500
    )
    agent = ResearchAgent(ModelConfig("https://fixture.invalid/v1", "fixture"))
    seen = []

    def fake_run(card_id, round, system, payload, schema, *, budget):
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


def test_archive_entry_replays_before_mapping(tmp_path):
    from sage_vllm_daily.operators.search._initial_evidence import initial_evidence_from_archive
    from sage_vllm_daily.retrieval.storage import save_collection

    staging = tmp_path / "staging"
    original = collect(staging)
    event = next(e for e in original.events if e.event_type == "merged")
    comment = next(m for m in original.materials if m.kind == "issue_comment")
    archive = save_collection(original, staging, tmp_path / "archive")
    bundle, items = initial_evidence_from_archive(
        archive, event.event_id, [comment.material_id], as_of=NOW, max_chars=500
    )
    assert bundle == original
    assert items[0].item_id == comment.material_id
    assert next(m for m in bundle.materials if m.material_id == items[0].item_id) == comment

    artifact = archive / "collection.json"
    artifact.write_bytes(artifact.read_bytes() + b" ")
    with pytest.raises(ValueError, match="Artifact hash mismatch"):
        initial_evidence_from_archive(
            archive, event.event_id, [comment.material_id], as_of=NOW, max_chars=500
        )


def test_archive_entry_rejects_tampered_raw_bytes(tmp_path):
    from sage_vllm_daily.operators.search._initial_evidence import initial_evidence_from_archive
    from sage_vllm_daily.retrieval.storage import save_collection

    staging = tmp_path / "staging"
    bundle = collect(staging)
    event = next(e for e in bundle.events if e.event_type == "merged")
    comment = next(m for m in bundle.materials if m.kind == "issue_comment")
    archive = save_collection(bundle, staging, tmp_path / "archive")
    blob = next((archive / "raw" / "sha256").iterdir())
    blob.write_bytes(blob.read_bytes() + b" ")
    with pytest.raises(ValueError, match="Artifact hash mismatch"):
        initial_evidence_from_archive(
            archive, event.event_id, [comment.material_id], as_of=NOW, max_chars=500
        )


def test_archive_entry_rejects_forgery_even_with_updated_manifest(tmp_path):
    import hashlib
    import json

    from sage_vllm_daily.operators.search._initial_evidence import initial_evidence_from_archive
    from sage_vllm_daily.retrieval.storage import save_collection

    staging = tmp_path / "staging"
    bundle = collect(staging)
    event = next(e for e in bundle.events if e.event_type == "merged")
    comment = next(m for m in bundle.materials if m.kind == "issue_comment")
    archive = save_collection(bundle, staging, tmp_path / "archive")
    collection = archive / "collection.json"
    content = json.loads(collection.read_text(encoding="utf-8"))
    content["request"]["sources"][0]["repositories"] = ["vllm-project/vllm-ascend"]
    collection.write_text(json.dumps(content), encoding="utf-8")
    manifest_path = archive / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"]["collection.json"] = hashlib.sha256(collection.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="Request/split plan"):
        initial_evidence_from_archive(
            archive, event.event_id, [comment.material_id], as_of=NOW, max_chars=500
        )


def test_archive_entry_rejects_legacy_without_strict_replay(tmp_path):
    from sage_vllm_daily.operators.search._initial_evidence import initial_evidence_from_archive
    from sage_vllm_daily.retrieval.storage import save_collection

    staging = tmp_path / "staging"
    collected = collect(staging)
    bundle = collected.model_copy(update={"schema_version": "1.0", "source_outcomes": []})
    event = next(e for e in bundle.events if e.event_type == "merged")
    comment = next(m for m in bundle.materials if m.kind == "issue_comment")
    archive = save_collection(bundle, staging, tmp_path / "archive")
    with pytest.raises(ValueError, match="1.1"):
        initial_evidence_from_archive(
            archive, event.event_id, [comment.material_id], as_of=NOW, max_chars=500
        )


def test_pr_body_maps_exact_archived_content_and_source(tmp_path):
    import httpx
    from test_github_retrieval import REPO, handler, pr

    def responder(request):
        if request.url.path == f"/repos/{REPO}/pulls/1":
            data = pr()
            data["body"] = "Avoid redundant kernel copies."
            return httpx.Response(200, json=data)
        return handler(request)

    bundle = collect(tmp_path, responder)
    event = next(e for e in bundle.events if e.event_type == "merged")
    body = next(m for m in bundle.materials if m.kind == "pr_body")
    item = initial_evidence(bundle, event.event_id, [body.material_id], as_of=NOW, max_chars=500)[0]
    assert item.source_type == "pr_body"
    assert (item.item_id, item.locator, item.text, item.retrieved_at) == (
        body.material_id,
        str(body.url),
        body.content,
        body.captured_at,
    )
    assert body.locator == "/body" and body.response_id


def test_batch_replays_archive_once_and_enforces_total_budget(tmp_path, monkeypatch):
    from sage_vllm_daily.operators.search import _initial_evidence as adapter
    from sage_vllm_daily.retrieval.storage import save_collection

    staging = tmp_path / "staging"
    original = collect(staging)
    events = [e for e in original.events if e.event_type in {"opened", "merged"}]
    comment = next(m for m in original.materials if m.kind == "issue_comment")
    archive = save_collection(original, staging, tmp_path / "archive")
    selections = {event.event_id: [comment.material_id] for event in events}
    calls = []
    actual = adapter.replay_collection

    def counted(path):
        calls.append(path)
        return actual(path)

    monkeypatch.setattr(adapter, "replay_collection", counted)
    bundle, selected = adapter.initial_evidence_batch_from_archive(
        archive, selections, as_of=NOW, max_chars=500, max_total_chars=1000
    )
    assert len(calls) == 1 and bundle == original
    assert list(selected) == list(selections)
    assert all(items[0].item_id == comment.material_id for items in selected.values())
    with pytest.raises(ValueError, match="total"):
        adapter.initial_evidence_batch_from_archive(
            archive, selections, as_of=NOW, max_chars=500, max_total_chars=len(comment.content)
        )


def test_batch_rejects_incomplete_archive_even_without_selected_events(tmp_path):
    from test_github_retrieval import request

    from sage_vllm_daily.operators.search._initial_evidence import (
        initial_evidence_batch_from_archive,
    )
    from sage_vllm_daily.retrieval.storage import save_collection

    staging = tmp_path / "staging"
    incomplete = collect(staging, req=request(max_requests=1))
    assert incomplete.status != "complete"
    archive = save_collection(incomplete, staging, tmp_path / "archive")
    with pytest.raises(ValueError, match="Incomplete"):
        initial_evidence_batch_from_archive(
            archive, {}, as_of=NOW, max_chars=500, max_total_chars=1000
        )


def test_empty_pr_body_and_unverified_diff_are_not_evidence(tmp_path):
    bundle = collect(tmp_path)
    event = next(e for e in bundle.events if e.event_type == "merged")
    body = next(m for m in bundle.materials if m.kind == "pr_body")
    with pytest.raises(ValueError, match="Empty"):
        initial_evidence(bundle, event.event_id, [body.material_id], as_of=NOW, max_chars=500)
    forged = body.model_copy(update={"kind": "code_diff", "content": "@@ -1 +1 @@"})
    altered = bundle.model_copy(
        update={"materials": [forged if m == body else m for m in bundle.materials]}
    )
    with pytest.raises(ValueError, match="Diff content does not name its head commit"):
        initial_evidence(altered, event.event_id, [body.material_id], as_of=NOW, max_chars=500)


def test_pr_body_updated_after_cutoff_is_rejected(tmp_path):
    import httpx
    from test_github_retrieval import REPO, handler, pr

    def responder(request):
        if request.url.path == f"/repos/{REPO}/pulls/1":
            data = pr()
            data["body"] = "Author description."
            return httpx.Response(200, json=data)
        return handler(request)

    bundle = collect(tmp_path, responder)
    event = next(e for e in bundle.events if e.event_type == "merged")
    body = next(m for m in bundle.materials if m.kind == "pr_body")
    with pytest.raises(ValueError, match="cutoff"):
        initial_evidence(
            bundle,
            event.event_id,
            [body.material_id],
            as_of=body.updated_at - timedelta(seconds=1),
            max_chars=500,
        )


def test_batch_validates_unknown_event_and_empty_selection_limits(tmp_path):
    from datetime import datetime

    from sage_vllm_daily.operators.search._initial_evidence import (
        initial_evidence_batch_from_archive,
    )
    from sage_vllm_daily.retrieval.storage import save_collection

    staging = tmp_path / "staging"
    bundle = collect(staging)
    archive = save_collection(bundle, staging, tmp_path / "archive")
    with pytest.raises(ValueError, match="GitHub event"):
        initial_evidence_batch_from_archive(
            archive, {"unknown": []}, as_of=NOW, max_chars=500, max_total_chars=500
        )
    with pytest.raises(ValueError, match="timezone-aware"):
        initial_evidence_batch_from_archive(
            archive, {}, as_of=datetime(2026, 10, 26), max_chars=500, max_total_chars=500
        )
    with pytest.raises(ValueError, match="max_chars"):
        initial_evidence_batch_from_archive(
            archive, {}, as_of=NOW, max_chars=0, max_total_chars=500
        )
    _, result = initial_evidence_batch_from_archive(
        archive, {}, as_of=NOW, max_chars=500, max_total_chars=500
    )
    assert result == {}
