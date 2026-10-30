"""Issue #8: SearchEvents selects the day's events and their eligible materials.

The graphs run the production operators inside a real `LocalEnvironment`; only the
model agent and the HTTP transport are offline substitutes.
"""

from datetime import date

import httpx
import pytest
from sage.foundation import MapFunction, SinkFunction
from sage.runtime import LocalEnvironment
from test_github_retrieval import NOW, REPO

from sage_vllm_daily.contracts.stages import PreparedInput
from sage_vllm_daily.operators.search.events import SearchEvents
from sage_vllm_daily.orchestration.search import build_collection_search_stage
from sage_vllm_daily.retrieval.contracts import (
    Budget,
    GitHubSource,
    RetrievalRequest,
    Window,
)
from sage_vllm_daily.retrieval.github import collect_github
from sage_vllm_daily.retrieval.storage import save_collection, snapshot_v1

DAY = date(2026, 10, 24)


def request():
    return RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=[REPO])],
        budget=Budget(),
    )


def timed_pr(number=1, *, body="Kernel improvement"):
    """A PR whose whole lifecycle sits inside the report window."""
    return dict(
        number=number,
        node_id=f"PR_{number}",
        title="Kernel improvement",
        body=body,
        html_url=f"https://github.com/{REPO}/pull/{number}",
        user={"login": "dev"},
        draft=False,
        state="closed",
        merged_at="2026-10-24T08:00:00Z",
        closed_at="2026-10-24T08:00:00Z",
        created_at="2026-10-24T01:00:00Z",
        updated_at="2026-10-24T09:00:00Z",
        labels=[],
        head={"sha": "a" * 40},
        base={"sha": "b" * 40},
    )


def timed_handler(*, prs=(1,), comments=True, body="Kernel improvement"):
    def respond(req):
        if req.url.path == "/search/issues":
            return httpx.Response(
                200,
                json={
                    "total_count": len(prs),
                    "incomplete_results": False,
                    "items": [timed_pr(number, body=body) for number in prs],
                },
            )
        tail = req.url.path.rsplit("/", 1)[1]
        if "/pulls/" in req.url.path and tail.isdigit():
            return httpx.Response(200, json=timed_pr(int(tail), body=body))
        if req.url.path.endswith("/comments"):
            if not comments:
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                json=[
                    dict(
                        id=8,
                        body="Measured kernel latency only.",
                        html_url=f"https://github.com/{REPO}/pull/1#issuecomment-8",
                        created_at="2026-10-24T07:00:00Z",
                        updated_at="2026-10-24T07:30:00Z",
                    )
                ],
            )
        return httpx.Response(200, json=[])

    return respond


def collect(tmp_path, responder=None, *, budget=None):
    with httpx.Client(transport=httpx.MockTransport(responder or timed_handler())) as client:
        return collect_github(
            request() if budget is None else request().model_copy(update={"budget": budget}),
            tmp_path,
            client=client,
            now=lambda: NOW,
            sleep=lambda _: None,
        )


def search(bundle, *, max_events=20):
    return SearchEvents(bundle, DAY, max_events).execute()


def test_selected_events_carry_only_eligible_materials(tmp_path):
    bundle = collect(tmp_path)
    batch = search(bundle)
    prepared = PreparedInput.from_batch(batch)

    # Selection re-sorts by occurrence time; membership must match the export.
    assert {event.event_id for event in prepared.events} == {
        event.event_id for event in snapshot_v1(bundle).events
    }
    kinds = {attachment.item.source_type for attachment in prepared.evidence}
    assert kinds == {"pr_body", "issue_comment"}
    assert all(
        attachment.item.item_id == attachment.material_id for attachment in prepared.evidence
    )
    by_material = {material.material_id: material for material in bundle.materials}
    assert all(
        attachment.item.text == by_material[attachment.material_id].content
        for attachment in prepared.evidence
    )
    assert all(
        attachment.item.locator == str(by_material[attachment.material_id].url)
        for attachment in prepared.evidence
    )
    assert batch["search"] == {
        "events": len(prepared.events),
        "evidence": len(prepared.evidence),
        "events_without_evidence": [],
        "gap_reasons": {},
    }


def test_events_sharing_one_record_reuse_the_same_material_identity(tmp_path):
    prepared = PreparedInput.from_batch(search(collect(tmp_path)))
    assert len(prepared.events) >= 2, "opened and merged both fall inside the window"

    by_event = prepared.evidence_index()
    identities = [set(entry.item_id for entry in items) for items in by_event.values()]
    assert set.intersection(*identities), "the same PR reuses its materials"


def test_event_without_eligible_material_is_kept_and_reported(tmp_path):
    # No comments, and commits are never initial evidence; an empty body is not either.
    bundle = collect(tmp_path, timed_handler(comments=False, body=""))
    batch = search(bundle)
    prepared = PreparedInput.from_batch(batch)

    assert prepared.events
    assert prepared.evidence == []
    assert batch["search"]["events_without_evidence"] == sorted(
        event.event_id for event in prepared.events
    )
    # The loss is structured, not just a log count: one gap per event with causes.
    assert {gap.reason for gap in prepared.evidence_gaps} == {"material_excluded"}
    assert all(gap.excluded for gap in prepared.evidence_gaps)
    assert all(
        gap.cause == "No archived material is admissible as initial evidence"
        for gap in prepared.evidence_gaps
    )
    assert batch["search"]["gap_reasons"] == {
        gap.event_id: "material_excluded" for gap in prepared.evidence_gaps
    }


def test_planner_reports_each_missing_cause(tmp_path):
    from sage_vllm_daily.collectors.snapshot import daily_window
    from sage_vllm_daily.operators.search._initial_evidence import plan_evidence

    bundle = collect(tmp_path, timed_handler(comments=False, body=""))
    event = bundle.events[0]
    cutoff = daily_window(DAY)[1]

    orphan = bundle.model_copy(
        update={"events": [event.model_copy(update={"record_id": "github:pull:x:404"})]}
    )
    selections, gaps = plan_evidence(
        orphan, [event.event_id], as_of=cutoff, max_chars=500, max_total_chars=500
    )
    assert selections == {}
    assert [(gap.reason, gap.record_id) for gap in gaps] == [
        ("record_missing", "github:pull:x:404")
    ]

    bare = bundle.model_copy(
        update={
            "records": [record.model_copy(update={"material_ids": []}) for record in bundle.records]
        }
    )
    _, gaps = plan_evidence(
        bare, [event.event_id], as_of=cutoff, max_chars=500, max_total_chars=500
    )
    assert [gap.reason for gap in gaps] == ["no_materials"]

    # A budget gap needs an admissible material to be missing *because of* the cap.
    eligible = collect(tmp_path / "eligible")
    _, gaps = plan_evidence(
        eligible, [eligible.events[0].event_id], as_of=cutoff, max_chars=500, max_total_chars=1
    )
    assert [gap.reason for gap in gaps] == ["char_budget"]
    assert "budget" in gaps[0].cause


def test_char_budget_gap_does_not_fail_the_run(tmp_path):
    batch = SearchEvents(collect(tmp_path), DAY, 20, max_total_chars=5).execute()
    prepared = PreparedInput.from_batch(batch)

    assert prepared.events, "events stay in the batch so Review still sees them"
    assert prepared.evidence == []
    assert {gap.reason for gap in prepared.evidence_gaps} == {"char_budget"}
    assert batch["search"]["events_without_evidence"] == sorted(
        event.event_id for event in prepared.events
    )


def test_gap_event_enters_analysis_without_the_flattened_body(tmp_path):
    recorder = Recorder()
    results = []
    env = LocalEnvironment("issue8-search-gap")
    try:
        bundle = collect(tmp_path, timed_handler(comments=False, body=""))
        stream = build_collection_search_stage(env, bundle, DAY)
        stream.map(_Analyze, recorder).sink(_Collect, results)
        env.submit(autostop=True)
    finally:
        env.close()

    assert recorder.seen and all(items == [] for _, items in recorder.seen)
    # snapshot_v1 flattens materials into body; that digest is not a PR body.
    assert all(fallback is False for fallback in recorder.fallbacks)
    assert results[0]["body_semantics"] == "flattened_summary"
    assert results[0]["evidence_gaps"]


def test_partial_collection_is_refused(tmp_path):
    partial = collect(tmp_path).model_copy(update={"status": "partial"})
    with pytest.raises(ValueError, match="incomplete"):
        search(partial)


def test_event_budget_is_enforced(tmp_path):
    with pytest.raises(ValueError, match="Event budget"):
        search(collect(tmp_path), max_events=1)


class _Analyze(MapFunction):
    def __init__(self, recorder):
        super().__init__()
        self.recorder = recorder

    def execute(self, batch):
        from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
        from sage_vllm_daily.schemas import LoopGuardConfig

        guard = LoopGuardConfig(
            max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
        )
        return AnalyzeEvents(
            None, None, guard, agent_factory=lambda config, budget, trace: self.recorder
        ).execute(batch)


class _Collect(SinkFunction):
    def __init__(self, results):
        super().__init__()
        self.results = results

    def execute(self, batch):
        self.results.append(batch)


class Recorder:
    def __init__(self, config=None, budget=None, trace=None):
        self.seen = []
        self.fallbacks = []

    def analyze(self, event, evidence=(), *, body_fallback=True):
        from sage_vllm_daily.schemas import Analysis, EvidenceCard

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


def test_collection_seam_feeds_analyze_events(tmp_path):
    """Production seam: SearchEvents → AnalyzeEvents inside one SAGE graph."""
    recorder = Recorder()
    results = []
    env = LocalEnvironment("issue8-search-events")
    try:
        stream = build_collection_search_stage(env, collect(tmp_path), DAY)
        stream.map(_Analyze, recorder).sink(_Collect, results)
        env.submit(autostop=True)
    finally:
        env.close()

    assert results and recorder.seen
    assert all(items for _, items in recorder.seen), "every event here has materials"
    cards = results[0]["cards"]
    assert all(card.evidence_items for card in cards)


def test_pipeline_requires_exactly_one_source(tmp_path):
    from sage_vllm_daily.orchestration.daily import run_pipeline

    with pytest.raises(ValueError, match="exactly one"):
        run_pipeline(None, DAY, tmp_path)
    with pytest.raises(ValueError, match="exactly one"):
        run_pipeline(tmp_path / "events.json", DAY, tmp_path, collection_path=tmp_path / "a")


def test_pipeline_refuses_partial_collection(tmp_path):
    from sage_vllm_daily.orchestration.daily import run_pipeline

    staging = tmp_path / "run"
    # One page is not enough for four search qualifiers, so the run is partial.
    partial = collect(staging, budget=Budget(max_pages=1))
    assert partial.status == "partial"
    archive = save_collection(partial, staging, tmp_path / "archive")
    with pytest.raises(ValueError, match="incomplete"):
        run_pipeline(None, DAY, tmp_path / "out", collection_path=archive)
