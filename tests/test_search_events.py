"""Issue #8: SearchEvents selects the day's events and their eligible materials.

The graphs run the production operators inside a real `LocalEnvironment`; only the
model agent and the HTTP transport are offline substitutes.
"""

import json
from datetime import date, datetime, timezone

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


def collect(tmp_path, responder=None, *, budget=None, req=None):
    base = request() if req is None else req
    if budget is not None:
        base = base.model_copy(update={"budget": budget})
    with httpx.Client(transport=httpx.MockTransport(responder or timed_handler())) as client:
        return collect_github(
            base,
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
        "pull_requests": 1,
        "evidence": len(prepared.evidence),
        "events_without_evidence": [],
        "gap_reasons": {},
        "truncated_materials": 0,
        "omitted_materials": 0,
    }


def test_events_sharing_one_record_reuse_the_same_material_identity(tmp_path):
    prepared = PreparedInput.from_batch(search(collect(tmp_path)))
    assert len(prepared.events) >= 2, "opened and merged both fall inside the window"
    assert len(prepared.subjects) == 1, "one PR is one analysis/card unit"
    subject = prepared.subjects[0]
    assert {event.event_id for event in subject.activity_events} == {
        event.event_id for event in prepared.events
    }
    assert set(prepared.evidence_index()) == {subject.subject_id}


def test_prepared_input_rejects_activity_attached_to_another_pr(tmp_path):
    prepared = PreparedInput.from_batch(search(collect(tmp_path)))
    subject = prepared.subjects[0]
    forged = subject.model_copy(update={"pr_number": subject.pr_number + 1})
    forged = forged.model_copy(
        update={
            "subject_id": f"github:pull:{subject.repository}:{subject.pr_number + 1}",
            "url": f"https://github.com/{subject.repository}/pull/{subject.pr_number + 1}",
        }
    )
    with pytest.raises(ValueError, match="another pull request"):
        PreparedInput(**prepared.model_dump(exclude={"subjects"}), subjects=[forged])


def test_inline_review_survives_long_earlier_discussion(tmp_path):
    base = timed_handler(comments=False)

    def respond(req):
        if req.url.path.endswith("/comments"):
            inline = "/pulls/" in req.url.path
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 91 if inline else 90,
                        "body": "Reviewer: tested topology does not cover the new branch."
                        if inline
                        else "Automated summary. " * 300,
                        "html_url": f"https://github.com/{REPO}/pull/1#"
                        + ("discussion_r91" if inline else "issuecomment-90"),
                        "created_at": "2026-10-24T08:00:00Z" if inline else "2026-10-24T06:00:00Z",
                        "updated_at": "2026-10-24T08:00:00Z" if inline else "2026-10-24T06:00:00Z",
                    }
                ],
            )
        return base(req)

    batch = SearchEvents(collect(tmp_path, respond), DAY, 100, max_chars_per_event=1200).execute()
    prepared = PreparedInput.from_batch(batch)
    first = prepared.evidence_index()[prepared.subjects[0].subject_id]
    assert any(i.source_type == "review_comment" and "new branch" in i.text for i in first)
    assert any(i.source_type == "issue_comment" and i.truncated for i in first)


def test_event_without_eligible_material_is_kept_and_reported(tmp_path):
    # No comments, and commits are never initial evidence; an empty body is not either.
    bundle = collect(tmp_path, timed_handler(comments=False, body=""))
    batch = search(bundle)
    prepared = PreparedInput.from_batch(batch)

    assert prepared.events
    assert prepared.evidence == []
    assert batch["search"]["events_without_evidence"] == [prepared.subjects[0].subject_id]
    # The loss is structured, not just a log count: one gap per PR card with causes.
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
    plan = plan_evidence(orphan, [event.event_id], as_of=cutoff, max_chars=500, max_total_chars=500)
    assert plan.selections == {}
    assert [(gap.reason, gap.record_id) for gap in plan.gaps] == [
        ("record_missing", "github:pull:x:404")
    ]

    bare = bundle.model_copy(
        update={
            "records": [record.model_copy(update={"material_ids": []}) for record in bundle.records]
        }
    )
    plan = plan_evidence(bare, [event.event_id], as_of=cutoff, max_chars=500, max_total_chars=500)
    assert [gap.reason for gap in plan.gaps] == ["no_materials"]

    # A budget gap needs an admissible material to be missing *because of* the cap.
    eligible = collect(tmp_path / "eligible")
    plan = plan_evidence(
        eligible, [eligible.events[0].event_id], as_of=cutoff, max_chars=500, max_total_chars=1
    )
    assert [gap.reason for gap in plan.gaps] == ["char_budget"]
    assert "budget" in plan.gaps[0].cause


def test_char_budget_gap_does_not_fail_the_run(tmp_path):
    batch = SearchEvents(collect(tmp_path), DAY, 20, max_total_chars=5).execute()
    prepared = PreparedInput.from_batch(batch)

    assert prepared.events, "events stay in the batch so Review still sees them"
    assert prepared.evidence == []
    assert {gap.reason for gap in prepared.evidence_gaps} == {"char_budget"}
    assert batch["search"]["events_without_evidence"] == [prepared.subjects[0].subject_id]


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


def test_long_material_is_kept_as_a_flagged_prefix(tmp_path):
    long_body = "kernel latency " * 400
    bundle = collect(tmp_path, timed_handler(body=long_body))
    batch = SearchEvents(bundle, DAY, 20, max_chars_per_event=500).execute()
    prepared = PreparedInput.from_batch(batch)

    by_material = {material.material_id: material for material in bundle.materials}
    attached = [a for a in prepared.evidence if a.item.source_type == "pr_body"]
    assert attached, "the PR body must still be usable"
    for attachment in attached:
        assert attachment.truncated is True
        assert len(attachment.item.text) == 500
        assert attachment.item.text == by_material[attachment.material_id].content[:500]
    assert not prepared.evidence_gaps, "a prefix is evidence, not a gap"
    assert batch["search"]["truncated_materials"] == len(attached)


def test_short_material_is_attached_whole(tmp_path):
    prepared = PreparedInput.from_batch(search(collect(tmp_path)))
    assert prepared.evidence
    assert all(attachment.truncated is False for attachment in prepared.evidence)


def test_shared_material_keeps_one_prefix_across_events(tmp_path):
    batch = SearchEvents(
        collect(tmp_path, timed_handler(body="measured 12.5 tok/s " * 100)),
        DAY,
        20,
        max_chars_per_event=400,
    ).execute()
    prepared = PreparedInput.from_batch(batch)
    seen = {}
    for attachment in prepared.evidence:
        seen.setdefault(attachment.material_id, set()).add(attachment.item.text)
    assert seen, "events share their record's materials"
    assert all(len(texts) == 1 for texts in seen.values()), "one material, one text"


def test_budget_too_small_for_a_prefix_becomes_a_gap(tmp_path):
    batch = SearchEvents(collect(tmp_path), DAY, 20, max_chars_per_event=1).execute()
    prepared = PreparedInput.from_batch(batch)

    assert prepared.evidence == []
    assert {gap.reason for gap in prepared.evidence_gaps} == {"char_budget"}
    assert all(gap.excluded for gap in prepared.evidence_gaps)
    assert not any(attachment.truncated for attachment in prepared.evidence)


def test_diff_needs_its_head_commit_archived_in_the_window(tmp_path):
    from test_github_retrieval import files_handler, files_request

    from sage_vllm_daily.collectors.snapshot import daily_window
    from sage_vllm_daily.operators.search._initial_evidence import _material_problem

    bundle = collect(tmp_path, files_handler, req=files_request())
    diff = next(material for material in bundle.materials if material.kind == "code_diff")
    record = next(item for item in bundle.records if item.record_id == diff.record_id)
    by_id = {material.material_id: material for material in bundle.materials}
    cutoff = daily_window(DAY)[1]

    # The fixture's head commit is not among the archived commits, so the diff has no
    # honest date and is refused with a stated reason instead of being attributed.
    assert (
        _material_problem(diff, record, cutoff, by_id)
        == "Diff head commit is not archived at or before the cutoff"
    )
    prepared = PreparedInput.from_batch(search(bundle))
    assert all(item.item.source_type != "diff" for item in prepared.evidence)


def head_matching_files_handler():
    """A PR whose head equals an archived commit, so its diff can be dated."""
    import httpx

    def respond(req):
        path = req.url.path
        data = timed_pr(1)
        data["head"] = {"sha": "c" * 40}
        if path == "/search/issues":
            return httpx.Response(
                200, json={"total_count": 1, "incomplete_results": False, "items": [data]}
            )
        if path == f"/repos/{REPO}/pulls/1":
            return httpx.Response(200, json=data)
        if path.endswith("/pulls/1/files"):
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "csrc/attention.cpp",
                        "status": "modified",
                        "additions": 12,
                        "deletions": 3,
                        "patch": "@@ -10,2 +10,2 @@\n-old_path()\n+fast_path()",
                    }
                ],
            )
        if path.endswith("/commits"):
            return httpx.Response(
                200,
                json=[
                    dict(
                        sha="c" * 40,
                        html_url=f"https://github.com/{REPO}/commit/" + "c" * 40,
                        commit={
                            "message": "optimize",
                            "author": {"date": "2026-10-24T02:00:00Z"},
                            "committer": {"date": "2026-10-24T03:00:00Z"},
                        },
                    )
                ],
            )
        return timed_handler()(req)

    return respond


def test_diff_is_evidence_when_its_head_commit_is_archived_in_window(tmp_path):
    from test_github_retrieval import files_request

    bundle = collect(tmp_path, head_matching_files_handler(), req=files_request())
    prepared = PreparedInput.from_batch(search(bundle))

    diffs = [item for item in prepared.evidence if item.item.source_type == "diff"]
    assert diffs, "a diff bound to an in-window head commit is usable evidence"
    assert '"filename": "csrc/attention.cpp"' in diffs[0].item.text
    assert '"patch": "@@ -10,2 +10,2 @@\\n-old_path()\\n+fast_path()"' in diffs[0].item.text
    assert prepared.subjects[0].version.patch.files_with_patch == 1
    assert prepared.subjects[0].version.head_sha == "c" * 40
    assert not prepared.evidence_gaps
    # Prose stays ahead of the file list in the prompt.
    kinds = [item.item.source_type for item in prepared.evidence]
    assert kinds.index("diff") > 0
    invalid = prepared.model_dump(mode="json")
    invalid["subjects"][0]["version"]["patch"]["material_id"] = "a-different-version"
    with pytest.raises(ValueError, match="Evidence diff does not match the selected PR version"):
        PreparedInput.model_validate(invalid)


def test_missing_patch_is_recorded_without_inventing_code(tmp_path):
    from test_github_retrieval import files_request

    base = head_matching_files_handler()

    def respond(req):
        if req.url.path.endswith("/pulls/1/files"):
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "tests/data.bin",
                        "status": "modified",
                        "additions": 0,
                        "deletions": 0,
                    }
                ],
            )
        return base(req)

    prepared = PreparedInput.from_batch(search(collect(tmp_path, respond, req=files_request())))
    coverage = prepared.subjects[0].version.patch
    assert coverage.files_with_patch == 0
    assert coverage.unavailable == {"tests/data.bin": "binary_or_unavailable"}
    diff = next(item.item.text for item in prepared.evidence if item.item.source_type == "diff")
    assert '"patch_status": "binary_or_unavailable"' in diff
    assert '"patch":' not in diff


def test_pre_window_head_commit_can_prove_the_version_without_becoming_today_event(tmp_path):
    from test_github_retrieval import files_request

    base = head_matching_files_handler()

    def respond(req):
        if req.url.path.endswith("/commits"):
            return httpx.Response(
                200,
                json=[
                    {
                        "sha": "c" * 40,
                        "html_url": f"https://github.com/{REPO}/commit/" + "c" * 40,
                        "commit": {
                            "message": "earlier head",
                            "author": {"date": "2026-10-23T12:00:00Z"},
                            "committer": {"date": "2026-10-23T12:00:00Z"},
                        },
                    }
                ],
            )
        return base(req)

    prepared = PreparedInput.from_batch(search(collect(tmp_path, respond, req=files_request())))
    assert prepared.subjects[0].version.head_sha == "c" * 40
    assert all(
        event.event_type != "code_revision" for event in prepared.subjects[0].activity_events
    )
    assert any(item.item.source_type == "diff" for item in prepared.evidence)


def test_one_pr_selects_latest_version_without_creating_another_card(tmp_path):
    from test_github_retrieval import files_request

    from sage_vllm_daily.retrieval.contracts import Material, SourceEvent

    bundle = collect(tmp_path, head_matching_files_handler(), req=files_request())
    record = bundle.records[0]
    response_id = bundle.raw_responses[0].response_id
    captured = datetime(2026, 10, 26, tzinfo=timezone.utc)
    head = "d" * 40
    commit = Material.create(
        record_id=record.record_id,
        object_id=f"commit:{head}",
        kind="commit",
        url=f"https://github.com/{REPO}/commit/{head}",
        created_at=datetime(2026, 10, 24, 5, tzinfo=timezone.utc),
        updated_at=None,
        captured_at=captured,
        content="second optimization",
        response_id=response_id,
        locator="/commit/message",
        temporality="versioned_record",
    )
    diff = Material.create(
        record_id=record.record_id,
        object_id=f"files:{head}",
        kind="code_diff",
        url=f"https://github.com/{REPO}/pull/1/files",
        created_at=None,
        updated_at=None,
        captured_at=captured,
        content=json.dumps(
            {
                "base_sha": "c" * 40,
                "head_sha": head,
                "patch_scope": "github_files_api_fragments_may_be_truncated",
                "files": [
                    {
                        "filename": "csrc/kernel.cu",
                        "status": "modified",
                        "additions": 1,
                        "deletions": 1,
                        "patch_status": "available_fragment",
                        "patch": "@@ -7 +7 @@\n-sync();\n+fused();",
                    }
                ],
            },
            sort_keys=True,
        ),
        response_id=response_id,
        locator="/",
        temporality="versioned_record",
    )
    revision = SourceEvent(
        event_id=f"{record.record_id}:code_revision:{head}",
        record_id=record.record_id,
        event_type="code_revision",
        occurred_at=commit.created_at,
        date_membership="in_window",
        time_basis="commit.committer.date",
        response_id=response_id,
        locator="/commit/committer/date",
        material_ids=[commit.material_id],
        date_note="Synthetic archived revision for version-selection regression.",
    )
    bundle = bundle.model_copy(
        update={
            "materials": [*bundle.materials, commit, diff],
            "events": [*bundle.events, revision],
            "records": [
                record.model_copy(
                    update={
                        "material_ids": [*record.material_ids, commit.material_id, diff.material_id]
                    }
                )
            ],
        }
    )

    prepared = PreparedInput.from_batch(search(bundle))
    assert len(prepared.subjects) == 1
    subject = prepared.subjects[0]
    assert subject.version.head_sha == head
    assert subject.version.base_sha == "c" * 40
    assert any(event.version_relation == "selected_head" for event in subject.activity_events)
    diff_items = [item for item in prepared.evidence if item.item.source_type == "diff"]
    assert [item.material_id for item in diff_items] == [diff.material_id]
    assert any(
        entry.material_id != diff.material_id and "other than" in entry.cause
        for entry in prepared.omitted
    )


def test_diff_cannot_borrow_a_head_commit_from_another_record(tmp_path):
    from test_github_retrieval import files_request

    from sage_vllm_daily.collectors.snapshot import daily_window
    from sage_vllm_daily.operators.search._initial_evidence import _material_problem

    bundle = collect(tmp_path, head_matching_files_handler(), req=files_request())
    diff = next(material for material in bundle.materials if material.kind == "code_diff")
    record = next(entry for entry in bundle.records if entry.record_id == diff.record_id)
    by_id = {
        material.material_id: material.model_copy(update={"record_id": "other-record"})
        if material.kind == "commit"
        else material
        for material in bundle.materials
    }

    assert (
        _material_problem(diff, record, daily_window(DAY)[1], by_id)
        == "Diff head commit is not archived at or before the cutoff"
    )


def test_material_dropped_by_budget_is_recorded_as_omitted(tmp_path):
    """Some evidence is not complete evidence: the dropped comment must be named."""
    bundle = collect(tmp_path, timed_handler(body="k" * 900))
    batch = SearchEvents(bundle, DAY, 20, max_chars_per_event=910).execute()
    prepared = PreparedInput.from_batch(batch)

    assert prepared.evidence, "the PR body still fits"
    assert not prepared.evidence_gaps, "this is a partial loss, not a missing event"
    assert prepared.omitted, "the dropped comment must be accounted for"
    assert all(entry.event_id and entry.material_id for entry in prepared.omitted)
    assert any("budget" in entry.cause.lower() for entry in prepared.omitted)
    attached = {(item.event_id, item.material_id) for item in prepared.evidence}
    assert all((entry.event_id, entry.material_id) not in attached for entry in prepared.omitted)
    assert batch["search"]["omitted_materials"] == len(prepared.omitted)


def test_long_pr_keeps_late_benchmark_with_baseline_and_complete_rows(tmp_path):
    intro = "## Motivation\n\nRetain the CPU fallback.\n\n" + "Implementation notes. " * 200
    results = (
        "## Measured results\n\n4×GB200, main compared with CG + chunking.\n\n"
        "### Throughput\n\nFixed prompts, output tok/s.\n\n"
        "| Concurrency | main | CG |\n| --- | --- | --- |\n"
        "| 16 | 4842 | 4827 |\n| 256 | 6599 | 24215 |\n"
    )
    fenced_example = "~~~markdown\n## Benchmark\n\n| throughput | old | new |\n|---|---|---|\n| test | 1 | 9 |\n~~~\n\n"
    body = (intro + "\n\n" + fenced_example + results + "\n## Checklist\n\n").replace("\n", "\r\n")
    bundle = collect(tmp_path, timed_handler(comments=False, body=body))
    batch = SearchEvents(bundle, DAY, 20, max_chars_per_event=1000).execute()
    prepared = PreparedInput.from_batch(batch)
    (subject,) = prepared.subjects
    items = [
        attachment for attachment in prepared.evidence if attachment.event_id == subject.subject_id
    ]
    assert sum(len(a.item.text) for a in items) <= 1000
    assert any("Retain the CPU fallback." in a.item.text for a in items)
    (excerpt,) = (a for a in items if a.source_excerpt)
    assert results.replace("\n", "\r\n").strip() in excerpt.item.text
    span = excerpt.source_excerpt
    source = next(
        material for material in bundle.materials if material.material_id == span.material_id
    )
    assert excerpt.item.text == source.content[span.start : span.end]
    assert excerpt.response_id == source.response_id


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
        quote = evidence[0].text[:1] if evidence else ""
        return EvidenceCard(
            event=event,
            analysis=Analysis(
                relevant=bool(evidence),
                category="kernel",
                problem="p",
                mechanism="m",
                evidence_level="proposal",
                performance_summary=None,
                limitations=[],
                evidence_quotes=[quote] if quote else [],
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
    assert len(recorder.seen) == 1, "all report-window activity for one PR is analyzed once"
    assert all(items for _, items in recorder.seen), "the PR card has materials"
    cards = results[0]["cards"]
    assert len(cards) == 1
    assert len(cards[0].event.activity_events) == len(results[0]["events"])
    assert all(card.evidence_items for card in cards)


def test_pr_card_report_keeps_activity_and_analyzed_version(tmp_path):
    from test_github_retrieval import files_request

    from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
    from sage_vllm_daily.reporting import ReportProfile, entry_from_card
    from sage_vllm_daily.schemas import LoopGuardConfig

    batch = search(collect(tmp_path, head_matching_files_handler(), req=files_request()))
    subject = batch["subjects"][0]
    annotation = {
        subject.subject_id: {
            "relevant": True,
            "relevance_reason": "patch",
            "category": "kernel",
            "problem": "old path",
            "mechanism": "fast path",
            "evidence_level": "proposal",
            "performance_summary": None,
            "limitations": ["No measurement."],
            "evidence_quotes": ["fast_path()"],
        }
    }
    analyzed = AnalyzeEvents(
        annotation,
        None,
        LoopGuardConfig(
            max_tokens_per_card=100,
            max_tool_calls_per_card=1,
            max_seconds_per_card=1,
        ),
    ).execute(batch)
    pending = analyzed["cards"][0]
    pending_entry = entry_from_card(pending, highlight=False, profile=ReportProfile())
    assert "当日事件" in pending_entry.facts and "分析版本" in pending_entry.facts
    card = pending.model_copy(update={"review_status": "auto_passed", "final_status": "passed"})
    entry = entry_from_card(card, highlight=False, profile=ReportProfile())
    assert "当日事件" in entry.facts and "分析版本" in entry.facts
    assert subject.version.head_sha in entry.facts["分析版本"]
    assert "files_with_patch" in entry.facts["Patch覆盖"]
    assert entry.facts["Patch交付"] == "已交付归档 API 片段"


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


def stub_collector():
    """A collector with the same signature as `run_collection`'s seam."""

    def stub(request, root):
        return collect(root, req=request)

    return stub


def run_args(**overrides):
    from types import SimpleNamespace

    base = dict(collect=True, date=DAY, repository=None, keyword=None, category=None)
    base.update(overrides)
    return SimpleNamespace(**base)


def test_run_collect_builds_a_dated_request_from_the_report_day():
    from sage_vllm_daily.cli import collection_request_for_run

    request = collection_request_for_run(run_args(repository=[REPO], keyword=["KV cache"]))
    assert request.window == Window.for_day(DAY), "the window follows --date, not the caller"
    assert [source.source_type for source in request.sources] == ["github", "arxiv"]
    assert request.sources[0].repositories == [REPO]
    assert request.sources[0].archive_pull_files is True
    assert request.sources[1].queries == ['all:"KV cache"']


def test_run_collect_rejects_missing_or_stray_selectors():
    from sage_vllm_daily.cli import collection_request_for_run

    with pytest.raises(ValueError, match="requires --repository"):
        collection_request_for_run(run_args())
    with pytest.raises(ValueError, match="require --collect"):
        collection_request_for_run(run_args(collect=False, repository=[REPO]))
    with pytest.raises(ValueError, match="--category requires --keyword"):
        collection_request_for_run(run_args(category=["cs.DC"]))
    with pytest.raises(ValueError, match="require --collect"):
        collection_request_for_run(run_args(collect=False, query=['all:"attention"']))
    with pytest.raises(ValueError, match="use one"):
        collection_request_for_run(run_args(keyword=["attention"], query=['ti:"inference"']))


def test_run_collect_keeps_raw_arxiv_query_and_category():
    from sage_vllm_daily.cli import collection_request_for_run

    expressions = ['all:"attention"', '(ti:"large language models" AND abs:"accelerators")']
    source = collection_request_for_run(run_args(query=expressions, category=["cs.LG"])).sources[0]
    assert source.queries == expressions
    assert source.categories == ["cs.LG"]


def test_collect_mode_fails_fast_before_spending_the_collection(tmp_path, monkeypatch):
    from sage_vllm_daily.cli import collection_request_for_run
    from sage_vllm_daily.orchestration.daily import run_pipeline

    monkeypatch.delenv("LONGCAT_API_KEY", raising=False)
    monkeypatch.setenv("SAGE_DAILY_BACKEND", "longcat")
    root = tmp_path / "collections"
    with pytest.raises(ValueError, match="LONGCAT_API_KEY"):
        run_pipeline(
            None,
            DAY,
            tmp_path / "out",
            collection_request=collection_request_for_run(run_args(repository=[REPO])),
            collection_root=root,
            collector=stub_collector(),
        )
    assert not root.exists(), "no archive may be produced for a run that cannot analyze"


def test_collect_mode_reports_the_partial_archive_it_just_wrote(tmp_path, monkeypatch):
    from sage_vllm_daily.cli import collection_request_for_run
    from sage_vllm_daily.orchestration.daily import run_pipeline

    monkeypatch.setenv("LONGCAT_API_KEY", "test-key")
    monkeypatch.setenv("SAGE_DAILY_BACKEND", "longcat")
    root = tmp_path / "collections"
    with pytest.raises(ValueError, match="incomplete") as error:
        run_pipeline(
            None,
            DAY,
            tmp_path / "out",
            collection_request=collection_request_for_run(run_args(repository=[REPO])).model_copy(
                update={"budget": Budget(max_pages=1)}
            ),
            collection_root=root,
            collector=stub_collector(),
        )
    archives = list(root.glob(f"{DAY}/*"))
    assert len(archives) == 1
    assert str(archives[0]) in str(error.value), (
        "the operator must be told which archive to inspect"
    )


def test_complete_collection_reaches_analysis_and_reports_the_model_failure(tmp_path, monkeypatch):
    from sage_vllm_daily.cli import collection_request_for_run
    from sage_vllm_daily.operators.analysis.analyze import InitialAnalysisFailed
    from sage_vllm_daily.orchestration.daily import run_pipeline

    monkeypatch.setenv("LONGCAT_API_KEY", "test-key")
    monkeypatch.setenv("SAGE_DAILY_BACKEND", "longcat")
    # No model endpoint is reachable in tests, so analysis must fail closed while the
    # checkpoint keeps the selected events and their evidence.
    with pytest.raises((InitialAnalysisFailed, OSError, RuntimeError)) as error:
        run_pipeline(
            None,
            DAY,
            tmp_path / "out",
            collection_request=collection_request_for_run(run_args(repository=[REPO])),
            collection_root=tmp_path / "collections",
            collector=stub_collector(),
        )
    checkpoint = getattr(error.value, "checkpoint", None)
    assert checkpoint is not None, "collection and prepared input must have succeeded"
    assert checkpoint.events, "SearchEvents selected the day's events from the archive"


def test_intraday_cutoff_is_explicit_and_serialized(tmp_path):
    from datetime import datetime, timezone

    bundle = collect(tmp_path)
    cutoff = datetime(2026, 10, 24, 10, tzinfo=timezone.utc)
    batch = SearchEvents(bundle, DAY, as_of=cutoff).execute()
    prepared = PreparedInput.from_batch(batch)
    assert prepared.evidence_as_of == cutoff
    assert all(e.occurred_at <= cutoff for e in prepared.events)
    assert PreparedInput.model_validate_json(prepared.model_dump_json()).evidence_as_of == cutoff
    with pytest.raises(ValueError):
        SearchEvents(bundle, DAY, as_of=cutoff.replace(tzinfo=None))


def test_one_event_per_work_preserves_all_materials_and_audit(tmp_path):
    bundle = collect(tmp_path)
    original = SearchEvents(bundle, DAY).execute()
    collapsed = SearchEvents(bundle, DAY, max_events=1, one_event_per_work=True).execute()
    assert len(collapsed["events"]) == 1
    selected = collapsed["events"][0]
    assert selected == max(original["events"], key=lambda e: (e.occurred_at, e.event_id))
    assert collapsed["snapshot"] == original["snapshot"]
    assert set(collapsed["search"]["event_chains"][selected.event_id]) == {
        e.event_id for e in original["events"]
    }
    assert {a.material_id for a in collapsed["evidence"]} == {
        a.material_id for a in original["evidence"]
    }
    assert collapsed["search"]["raw_events"] == len(original["events"])
    small = SearchEvents(
        bundle, DAY, max_events=1, one_event_per_work=True, max_total_chars=1
    ).execute()
    assert small["search"]["max_total_chars"] == 8000
    assert not small["omitted"]
