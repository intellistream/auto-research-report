"""One merged pull request is one analysis unit, however busy its day was.

Issue #32 asks for two things that are easy to confuse. Discovery is merged-only, so a
pull request enters the day's corpus only through its merge. And once it is in, all of
that day's activity — the merge itself, comments, reviews, review comments — belongs to
*one* subject, one card and one report entry, not one per event.

The boundary table for `merged_at` lives in `test_issue32_merged_window.py`; this file
is about the aggregation identity and its consumers.
"""

from datetime import date, datetime, timezone

import httpx
import pytest

from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
from sage_vllm_daily.operators.search.events import SearchEvents
from sage_vllm_daily.reporting import compose_report
from sage_vllm_daily.retrieval.contracts import Budget, GitHubSource, RetrievalRequest, Window
from sage_vllm_daily.retrieval.github import collect_github
from sage_vllm_daily.schemas import LoopGuardConfig

DAY = date(2026, 10, 24)
REPO = "vllm-project/vllm"
OTHER = "vllm-project/vllm-ascend"
NOW = datetime(2026, 10, 26, tzinfo=timezone.utc)


def pull(number, repository=REPO, *, merged_at="2026-10-24T08:00:00Z"):
    return {
        "number": number,
        "node_id": f"PR_{number}",
        "title": f"Fused paged attention epilogue #{number}",
        "body": "One kernel launch instead of two.",
        "html_url": f"https://github.com/{repository}/pull/{number}",
        "user": {"login": "dev"},
        "draft": False,
        "state": "closed",
        "merged_at": merged_at,
        "closed_at": merged_at,
        "created_at": "2026-10-23T20:00:00Z",
        "updated_at": "2026-10-25T00:00:00Z",
        "labels": [],
        "head": {"sha": "a" * 40},
        "base": {"sha": "b" * 40},
    }


def day_responder(numbers=(7,), repository=REPO):
    """One PR with four same-day activities: merge, comment, review, review comment."""

    def respond(request):
        path = request.url.path
        if path == "/search/issues":
            return httpx.Response(
                200,
                json={
                    "total_count": len(numbers),
                    "incomplete_results": False,
                    "items": [pull(number, repository) for number in numbers],
                },
            )
        for number in numbers:
            pr = pull(number, repository)
            if path == f"/repos/{repository}/pulls/{number}":
                return httpx.Response(200, json=pr)
            if path.endswith(f"/issues/{number}/comments"):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 81,
                            "body": "Benchmark on MI300X attached.",
                            "html_url": pr["html_url"] + "#issuecomment-81",
                            "created_at": "2026-10-24T05:00:00Z",
                            "updated_at": "2026-10-24T05:00:00Z",
                        }
                    ],
                )
            if path.endswith(f"/pulls/{number}/reviews"):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 82,
                            "body": "Latency numbers look right.",
                            "html_url": pr["html_url"] + "#pullrequestreview-82",
                            "submitted_at": "2026-10-24T06:00:00Z",
                            "created_at": "2026-10-24T06:00:00Z",
                            "updated_at": "2026-10-24T06:00:00Z",
                        }
                    ],
                )
            if path.endswith(f"/pulls/{number}/comments"):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 83,
                            "body": "Prefetch depth 2 is enough.",
                            "html_url": pr["html_url"] + "#discussion_r83",
                            "created_at": "2026-10-24T07:00:00Z",
                            "updated_at": "2026-10-24T07:00:00Z",
                        }
                    ],
                )
            if path.endswith(f"/pulls/{number}/commits"):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "sha": "c" * 40,
                            "html_url": f"https://github.com/{repository}/commit/" + "c" * 40,
                            "commit": {
                                "message": "fuse the epilogue",
                                "author": {"date": "2026-10-24T03:00:00Z"},
                                "committer": {"date": "2026-10-24T03:00:00Z"},
                            },
                        }
                    ],
                )
        return httpx.Response(200, json=[])

    return respond


def collected(tmp_path, *, repositories=(REPO,), numbers=(7,), discovery_scope="activity"):
    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=list(repositories), discovery_scope=discovery_scope)],
        budget=Budget(),
    )
    with httpx.Client(transport=httpx.MockTransport(day_responder(numbers))) as client:
        return collect_github(
            request, tmp_path, client=client, now=lambda: NOW, sleep=lambda _: None
        )


def analysis(quotes):
    return {
        "relevant": True,
        "relevance_reason": "融合注意力后续 kernel，减少一次 launch。",
        "category": "kernel",
        "problem": "两次 kernel launch 之间存在空泡。",
        "mechanism": "把 epilogue 融合进同一个 kernel。",
        "evidence_level": "proposal",
        "performance_summary": None,
        "limitations": ["只有 MICRO 条件，没有端到端测量"],
        "evidence_quotes": list(quotes),
    }


def searched(collection, **kwargs):
    """Run the real search operator and return its batch (a dict, not a contract)."""
    return SearchEvents(collection, DAY, **kwargs).execute()


def analysed(batch):
    guard = LoopGuardConfig(
        max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
    )
    quotes = [attachment.item.text for attachment in batch["evidence"]]
    annotations = {subject.subject_id: analysis(quotes) for subject in batch["subjects"]}
    return AnalyzeEvents(annotations, None, guard).execute(batch)


def test_one_pull_request_with_four_activities_is_one_subject(tmp_path):
    collection = collected(tmp_path)
    batch = searched(collection, max_events=20)

    assert len(batch["subjects"]) == 1, "one pull request is one analysis unit"
    subject = batch["subjects"][0]
    assert subject.subject_id == f"github:pull:{REPO}:7"
    assert [activity.event_type for activity in subject.activity_events] == [
        "opened",
        "issue_comment",
        "review",
        "review_comment",
        "merged",
    ], "every in-window activity belongs to the same subject, in time order"


def test_merged_daily_retains_all_same_day_activities_on_one_card(tmp_path):
    """The production merge-only path must not silently become a merge-only card."""
    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection, snapshot_v1

    collection = collected(tmp_path / "run", discovery_scope="merged")
    in_window = {
        event.event_type for event in collection.events if event.date_membership == "in_window"
    }
    assert in_window == {
        "opened",
        "issue_comment",
        "review",
        "review_comment",
        "merged",
    }
    # The persisted v1 inventory still has one merge event per PR.
    assert [event.event_type for event in snapshot_v1(collection).events] == ["merged"]
    saved = save_collection(collection, tmp_path / "run", tmp_path / "archive")
    for source in (collection, replay_collection(saved)):
        for collapse in (False, True):
            batch = searched(
                source, max_events=1, one_event_per_work=collapse, max_total_chars=1000
            )
            if collapse:
                assert batch["search"]["max_total_chars"] == 8000
            assert len(batch["snapshot"].events) == len(batch["events"]) == 5
            assert len(batch["subjects"]) == 1
            subject = batch["subjects"][0]
            assert [event.event_type for event in subject.activity_events] == [
                "opened",
                "issue_comment",
                "review",
                "review_comment",
                "merged",
            ]
            assert {event.event_id for event in subject.activity_events} == {
                event.event_id for event in batch["events"]
            }
            cards = analysed(batch)["cards"]
            assert len(cards) == 1 and cards[0].card_id == subject.subject_id
            report = compose_report(DAY, cards, synthetic=True)
            entries = [entry for section in report.sections for entry in section.entries]
            assert [entry.card_id for entry in entries] == [subject.subject_id]


def test_merged_daily_budget_counts_pr_subjects_not_raw_activities(tmp_path):
    collection = collected(tmp_path, numbers=(7, 8), discovery_scope="merged")
    batch = searched(collection, max_events=2)
    assert len(batch["subjects"]) == 2
    assert len(batch["events"]) == 10
    assert all(len(subject.activity_events) == 5 for subject in batch["subjects"])
    with pytest.raises(ValueError, match="PR budget exceeded"):
        searched(collection, max_events=1)


def test_merged_daily_intraday_cutoff_requires_actual_merge(tmp_path):
    collection = collected(tmp_path, discovery_scope="merged")
    cutoff = datetime(2026, 10, 24, 7, 30, tzinfo=timezone.utc)
    batch = searched(collection, max_events=1, as_of=cutoff)
    assert batch["events"] == [] and batch["subjects"] == []
    assert len(batch["snapshot"].events) == 5


def test_every_selected_event_belongs_to_exactly_one_subject(tmp_path):
    collection = collected(tmp_path)
    batch = searched(collection, max_events=20)

    seen = [event.event_id for subject in batch["subjects"] for event in subject.activity_events]
    assert len(seen) == len(set(seen)), "no event may be duplicated across subjects"
    selected = {event.event_id for event in batch["events"]}
    assert set(seen) <= selected, "aggregation may not invent events"


def test_the_activity_order_is_deterministic(tmp_path):
    collection = collected(tmp_path)
    first = searched(collection, max_events=20)
    second = searched(collection, max_events=20)

    assert [s.subject_id for s in first["subjects"]] == [s.subject_id for s in second["subjects"]]
    for left, right in zip(first["subjects"], second["subjects"], strict=True):
        assert [(a.event_id, a.occurred_at) for a in left.activity_events] == [
            (a.event_id, a.occurred_at) for a in right.activity_events
        ]
        assert left.activity_events == sorted(
            left.activity_events, key=lambda item: (item.occurred_at, item.event_id)
        )


def test_analysis_is_called_once_and_yields_one_card(tmp_path):
    collection = collected(tmp_path)
    batch = searched(collection, max_events=20)
    result = analysed(batch)

    cards = result["cards"]
    assert len(cards) == 1, "four events, one card"
    assert cards[0].card_id == batch["subjects"][0].subject_id
    assert len({card.card_id for card in cards}) == len(batch["subjects"])


def test_the_report_has_one_entry_for_the_pull_request(tmp_path):
    collection = collected(tmp_path)
    batch = searched(collection, max_events=20)
    cards = analysed(batch)["cards"]

    report = compose_report(DAY, cards, synthetic=True)
    entries = [entry for section in report.sections for entry in section.entries]
    assert [entry.card_id for entry in entries] == [cards[0].card_id]
    assert report.pending_entries == []
    # ... and the same single entry is what the Markdown renders.
    assert report.sections
    assert "Fused paged attention epilogue #7" in str(report.model_dump())


def test_the_same_number_in_two_repositories_stays_two_subjects(tmp_path):
    """Grouping is repository + number; the number alone is not an identity."""
    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=[REPO, OTHER])],
        budget=Budget(),
    )

    def respond(req):
        if req.url.path == "/search/issues":
            repository = (
                "vllm-project/vllm" if "vllm-project/vllm is:pr" in req.url.params["q"] else OTHER
            )
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "incomplete_results": False,
                    "items": [pull(7, repository)],
                },
            )
        return day_responder((7,), OTHER if req.url.path.startswith(f"/repos/{OTHER}") else REPO)(
            req
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        collection = collect_github(
            request, tmp_path, client=client, now=lambda: NOW, sleep=lambda _: None
        )
    batch = searched(collection, max_events=20)

    assert {subject.subject_id for subject in batch["subjects"]} == {
        f"github:pull:{REPO}:7",
        f"github:pull:{OTHER}:7",
    }
    assert all(subject.pr_number == 7 for subject in batch["subjects"])


def test_a_replayed_archive_yields_the_same_subjects(tmp_path):
    """Save, replay from disk, and aggregate again: identical units, identical order."""
    from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

    collection = collected(tmp_path / "run")
    saved = save_collection(collection, tmp_path / "run", tmp_path / "archive")
    first = searched(replay_collection(saved), max_events=20)

    second = searched(collection, max_events=20)
    assert [s.subject_id for s in first["subjects"]] == [s.subject_id for s in second["subjects"]]
    for left, right in zip(first["subjects"], second["subjects"], strict=True):
        assert left.model_dump() == right.model_dump()


def test_an_incomplete_collection_cannot_be_analysed(tmp_path):
    """A partial collection may not masquerade as a complete report day."""
    collection = collected(tmp_path)
    partial = collection.model_copy(update={"status": "partial"})
    with pytest.raises(ValueError, match="incomplete"):
        SearchEvents(partial, DAY, max_events=20).execute()


def test_a_snapshot_handoff_still_analyses_per_event(snapshot, examples):
    """`run --input` keeps the per-event contract; only collection input aggregates."""
    import json

    from sage_vllm_daily.contracts.stages import PreparedInput

    annotations = json.loads((examples / "annotations.json").read_text(encoding="utf-8"))
    events = [event for event in snapshot.events if event.event_id in annotations][:2]
    assert len(events) == 2

    batch = PreparedInput(snapshot=snapshot, events=events).apply_to({})
    guard = LoopGuardConfig(
        max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
    )
    cards = AnalyzeEvents(
        {event.event_id: annotations[event.event_id] for event in events}, None, guard
    ).execute(batch)["cards"]

    assert [card.card_id for card in cards] == [event.event_id for event in events]
    assert len(cards) == 2, "legacy input stays one card per event"
