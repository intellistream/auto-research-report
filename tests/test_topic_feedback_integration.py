"""Real V2 SAGE feedback: supplement, repair, independent review and bounded retry."""

import html
import json
from collections import Counter
from threading import Event, Lock
from types import SimpleNamespace

import httpx
import pytest
from test_topic_agent_integration import OfflineQuery, assert_native_runtime
from test_topic_agent_integration import offline_environment as offline_environment

from sage_vllm_daily.topics import query, reader_session, research_agent
from sage_vllm_daily.topics.feedback_controller import (
    READER_ACTIONS,
    ResearchController,
    _merge_retrieval_coverage,
)
from sage_vllm_daily.topics.report_schema import RetrievalCoverageSummary
from sage_vllm_daily.topics.reports import html_report
from sage_vllm_daily.topics.verification import Deadline, ResearchDeadline


def _v26_controller(seconds=720, **kwargs):
    deadline = Deadline(seconds, hard_limit_seconds=5400 if seconds >= 720 else seconds)
    workflow = SimpleNamespace(
        query="资源复用",
        coverage={},
        model=None,
        papers=[],
        evidence=[],
        pull_requests=[],
        deadline=Deadline(seconds),
        progress=None,
        checks=[],
        rounds=[],
        diagnostics=[],
    )
    controller = ResearchController(workflow, [], deadline, **kwargs)
    return controller


def test_v26_controller_coverage_merge_is_type_safe_and_conservative():
    merged = _merge_retrieval_coverage(
        RetrievalCoverageSummary(
            checking_mode="tiered_full",
            verification_complete=True,
            uncapped_mode=False,
            notes=["first"],
            stop_reason="other",
            core_prs_total=45,
        ),
        {
            "verificationComplete": False,
            "uncappedMode": True,
            "notes": ["first", "second"],
            "stopReason": "hard_time_limit",
            "corePrsTotal": 40,
        },
        {"stop_reason": "cancelled"},
    )
    assert merged["checking_mode"] == "tiered_full"
    assert merged["verification_complete"] is False and merged["uncapped_mode"] is True
    assert merged["core_prs_total"] == 45 and merged["notes"] == ["first", "second"]
    assert merged["stop_reason"] == "cancelled"


@pytest.mark.parametrize("reverse", [False, True])
def test_v261_controller_merges_all_six_coverage_fields(reverse):
    summaries = [
        RetrievalCoverageSummary(
            pr_window_days=7,
            pr_historical_backfill_used=False,
            paper_prefiltered_count=0,
            pr_prefiltered_count=2,
            merged_papers_count=1,
            merged_prs_count=0,
        ),
        dict(
            prWindowDays=30,
            prHistoricalBackfillUsed=True,
            paperPrefilteredCount=3,
            prPrefilteredCount=0,
            mergedPapersCount=0,
            mergedPrsCount=4,
        ),
    ]
    if reverse:
        summaries.reverse()
    result = _merge_retrieval_coverage(*summaries)
    expected = dict(
        pr_window_days=30,
        pr_historical_backfill_used=True,
        paper_prefiltered_count=3,
        pr_prefiltered_count=2,
        merged_papers_count=1,
        merged_prs_count=4,
    )
    assert {name: result[name] for name in expected} == expected
    assert type(result["pr_historical_backfill_used"]) is bool
    assert all(
        type(result[name]) is int for name in expected if name != "pr_historical_backfill_used"
    )


@pytest.mark.parametrize(
    "owner,attribute",
    [("workflow", "merged_items"), ("paper", "merged_papers"), ("pr", "merged_prs")],
)
def test_v261_controller_prepare_combine_mounts_companions_and_excludes_shells(owner, attribute):
    from test_topic_reader_session import QUERY, _v26_reader, draft

    from sage_vllm_daily.topics.report_schema import ReportAppendices, ResearchReportV2

    controller = _v26_controller()
    original = _v26_reader(1)
    controller.workflow.query = QUERY
    controller.paper = SimpleNamespace(paper_cards=[])
    controller.pr.pr_cards = original.pr_cards
    primary_id = original.pr_cards[0].pr_id
    first = dict(
        source_id="owner-companion",
        source_type="pr",
        title="Owner companion",
        merged_into=primary_id,
        relation_note="该材料补充主卡机制。",
    )
    second = {**first, "source_id": "card-companion"}
    setattr(getattr(controller, owner), attribute, [first, first])
    original.pr_cards[0].merged_companions = ReportAppendices.model_validate(
        {"merged_items": [second, second]}
    ).merged_items
    fields = dict(
        checking_mode="tiered_full",
        verification_complete=True,
        pr_window_days=30,
        pr_historical_backfill_used=False,
        paper_prefiltered_count=0,
        pr_prefiltered_count=0,
        merged_papers_count=0,
        merged_prs_count=2,
    )
    controller.workflow.retrieval_coverage_summary = RetrievalCoverageSummary(**fields)
    controller.paper.retrieval_coverage_summary = {"prHistoricalBackfillUsed": True}
    controller.pr.result = {}
    assert controller._prepare_research() == "draft_research"
    reader = controller.reader
    assert [item.source_id for item in reader.merged_items] == [first["source_id"]]
    expected = {**fields, "pr_historical_backfill_used": True}
    assert {name: getattr(reader.retrieval_coverage_summary, name) for name in expected} == expected
    reader._adopt(research_agent.V2SynthesisDraft.model_validate(draft([primary_id])))
    # A late owner update and a card-only item must both survive final combination.
    late = {**first, "source_id": "late-companion"}
    controller.workflow.merged_items = [first, late]
    progress = [
        {
            "sourceId": item["source_id"],
            "relevance": "direct",
            "cardStatus": "pending",
            "triageDecision": "merge",
        }
        for item in (first, second, late)
    ]
    combined = controller._combine(
        {"prProgress": progress, "prCoverage": {"direct": 4, "pending": 3, "summarized": 1}}, {}
    )
    report = ResearchReportV2.model_validate(combined["reportV2"])
    identities = {first["source_id"], second["source_id"], late["source_id"]}
    assert {item.source_id for item in report.appendices.merged_items} == identities
    assert {item.source_id for item in report.pr_cards[0].merged_companions} == identities
    assert len(report.pr_cards[0].merged_companions) == 3
    assert {
        name: getattr(report.appendices.retrieval_coverage_summary, name) for name in expected
    } == expected
    assert combined["deliveryGate"]["shellPrRatio"] == 0
    assert report.appendices.retrieval_coverage_summary.direct_pr_total == 1
    assert all(
        row["evidenceLevel"] == "merged_companion"
        for row in combined["references"]
        if row["id"] in identities
    )


def test_v26_controller_dynamic_pr_budget_graph_steps_and_fixed_limit():
    events = []
    controller = _v26_controller(on_progress=events.append)
    controller.paper = SimpleNamespace(
        step=lambda action: "collect_evidence",
        paper_cards=[],
        coverage={},
        review_receipt={},
        retrieval_coverage=RetrievalCoverageSummary(
            core_papers_total=25,
            core_prs_total=45,
            secondary_papers_total=50,
            checking_mode="tiered_full",
        ),
    )
    assert controller.step("finish_papers") == "collect_evidence"
    assert controller.workflow.deadline.seconds > 216
    assert controller.deadline.seconds > 720 and 160 < controller.max_graph_steps <= 2048
    assert controller.workflow.deadline.expires < controller.deadline.expires
    assert events[-1]["papersCoreTotal"] == 25 and events[-1]["prsCoreTotal"] == 45
    assert controller.snapshot()["budgetSeconds"] == controller.deadline.seconds
    fixed = _v26_controller(10)
    fixed.workflow.retrieval_coverage_summary = controller.paper.retrieval_coverage
    fixed._sync_dynamic_budgets_and_progress()
    assert fixed.deadline.seconds == 10
    legacy = ResearchController(fixed.workflow, [], Deadline(720))
    assert legacy.deadline.seconds == legacy.deadline.hard_limit_seconds == 720


@pytest.mark.parametrize("with_workflow_lock", [True, False])
def test_v26_finish_pr_progress_stays_monotonic_and_syncs_workflow(with_workflow_lock):
    events = []
    controller = _v26_controller(on_progress=events.append)
    workflow = controller.workflow
    workflow._progress_state = {
        "prsCoreDone": 80,
        "prsCoreTotal": 337,
        "papersCoreDone": 0,
        "papersCoreTotal": 0,
        "stage": "draft_pr",
        "seq": 17,
    }
    if with_workflow_lock:
        workflow._progress_lock = Lock()
    original_keys = set(workflow._progress_state)
    assert controller.pr.pr_cards == []

    controller.last_action = "finish_pr"
    before = len(events)
    controller._sync_dynamic_budgets_and_progress()
    assert len(events) == before + 1
    assert events[-1]["stage"] == "finish_pr"
    for values in (
        events[-1],
        controller._counts,
        controller.progress_reporter._event,
        workflow._progress_state,
    ):
        assert values["prsCoreDone"] == 80
        assert values["prsCoreTotal"] == 337

    controller.pr.pr_cards = [{"prId": f"pr-{index}"} for index in range(81)]
    workflow.paper_cards = [{"paperId": f"paper-{index}"} for index in range(12)]
    controller._sync_dynamic_budgets_and_progress()
    controller.pr.pr_cards = []
    workflow.paper_cards = []
    controller._sync_dynamic_budgets_and_progress()
    assert len(events) == before + 3
    for values in (
        events[-1],
        controller._counts,
        controller.progress_reporter._event,
        workflow._progress_state,
    ):
        assert values["prsCoreDone"] == 81
        assert values["prsCoreTotal"] == 337
        assert values["papersCoreDone"] == values["papersCoreTotal"] == 12
    for previous, current in zip(events, events[1:]):
        assert all(current[key] >= previous[key] for key in controller._counts)
    assert set(workflow._progress_state) == original_keys
    assert workflow._progress_state["stage"] == "draft_pr"
    assert workflow._progress_state["seq"] == 17


@pytest.mark.parametrize("source", ["controller", "reporter", "workflow"])
def test_v26_progress_merges_all_counter_sources_and_keeps_totals(source):
    controller = _v26_controller()
    workflow = controller.workflow
    workflow._progress_lock = Lock()
    workflow._progress_state = dict.fromkeys(controller._counts, 0)
    counts = {key: index for index, key in enumerate(controller._counts, start=1)}
    if source == "controller":
        controller._counts.update(counts)
    elif source == "reporter":
        with controller.progress_reporter._lock:
            controller.progress_reporter._event.update(counts)
    else:
        with workflow._progress_lock:
            workflow._progress_state.update(counts)
    expected = dict(counts)
    for prefix in ("papers", "prs"):
        for tier in ("Core", "Secondary"):
            expected[prefix + tier + "Total"] = max(
                counts[prefix + tier + "Total"], counts[prefix + tier + "Done"]
            )

    controller._sync_dynamic_budgets_and_progress()
    for values in (
        controller._counts,
        controller.progress_reporter._event,
        workflow._progress_state,
    ):
        assert {key: values[key] for key in expected} == expected


@pytest.mark.parametrize("invalid", [None, True, False, 99.5, "100"])
def test_v26_progress_ignores_non_integer_counters(invalid):
    controller = _v26_controller()
    invalid_counts = dict.fromkeys(controller._counts, invalid)
    controller._counts.update(invalid_counts)
    with controller.progress_reporter._lock:
        controller.progress_reporter._event.update(invalid_counts)
    controller.workflow._progress_lock = Lock()
    controller.workflow._progress_state = dict(invalid_counts)

    controller._sync_dynamic_budgets_and_progress()
    for values in (
        controller._counts,
        controller.progress_reporter._event,
        controller.workflow._progress_state,
    ):
        assert all(values[key] == 0 and type(values[key]) is int for key in invalid_counts)


@pytest.mark.parametrize(
    "carded,cards,decisions,drafts", [(7, 2, 3, 4), (1, 7, 3, 4), (1, 2, 7, 4), (1, 2, 3, 7)]
)
def test_v26_pr_core_done_includes_staged_evidence(carded, cards, decisions, drafts):
    controller = _v26_controller()
    controller.workflow.retrieval_coverage_summary = RetrievalCoverageSummary(
        core_prs_carded=carded
    )
    controller.pr.pr_cards = [{"prId": f"pr-{index}"} for index in range(cards)]
    controller.pr._v2_drafts = [{"prId": f"draft-{index}"} for index in range(drafts)]
    controller.workflow.pr_decisions = [
        {"relevance": "direct", "cardStatus": ("ok", "deferred", "unreviewed")[index % 3]}
        for index in range(decisions)
    ] + [
        {"relevance": "direct", "cardStatus": "pending"},
        {"relevance": "related", "cardStatus": "ok"},
        {"relevance": "unrelated", "cardStatus": "deferred"},
    ]

    controller._sync_dynamic_budgets_and_progress()
    assert controller._counts["prsCoreDone"] == 7
    assert controller._counts["prsCoreTotal"] >= 7


def test_v26_uncapped_pr_search_budget_before_triage_and_after_counts_arrive():
    controller = _v26_controller()
    controller.workflow.retrieval_coverage_summary = RetrievalCoverageSummary(uncapped_mode=True)
    controller.paper = SimpleNamespace(step=lambda action: "collect_evidence", coverage={})

    assert controller.step("finish_papers") == "collect_evidence"
    pr_deadline = controller.workflow.deadline
    assert controller._counts["prsCoreTotal"] == 0
    assert pr_deadline.remaining > 90
    assert pr_deadline.hard_limit_seconds > pr_deadline.seconds
    previous_expiry = pr_deadline.expires
    previous_root_seconds = controller.deadline.seconds

    controller.workflow.retrieval_coverage_summary.core_prs_total = 90
    controller.last_action = "assess_evidence"
    controller._sync_dynamic_budgets_and_progress()
    assert controller.deadline.seconds > previous_root_seconds
    assert pr_deadline.expires > previous_expiry
    assert pr_deadline.expires < controller.deadline.expires
    assert controller.deadline.seconds <= controller._explicit_max_seconds


def test_v26_fixed_legacy_pr_search_keeps_stage_and_root_limits():
    controller = _v26_controller()
    controller.deadline = Deadline(720)
    controller._explicit_max_seconds = 720
    controller.workflow.uncapped = False
    controller.paper = SimpleNamespace(step=lambda action: "collect_evidence", coverage={})
    controller.step("finish_papers")
    assert 0 < controller.workflow.deadline.remaining <= 90
    assert controller.deadline.seconds == controller.deadline.hard_limit_seconds == 720


@pytest.mark.parametrize("seconds", [1e-9, 1e-6, 60, 720, 3600, 5400])
@pytest.mark.parametrize("checking_mode", [None, "tiered_full"])
def test_v26_timeout_stop_reason_respects_explicit_budget(seconds, checking_mode):
    controller = _v26_controller(seconds)
    controller.deadline = Deadline(seconds)
    controller._explicit_max_seconds = seconds
    controller.workflow.retrieval_coverage_summary = RetrievalCoverageSummary(
        checking_mode=checking_mode
    )
    expected = (
        "hard_time_limit" if checking_mode == "tiered_full" and seconds >= 3600 else "deadline"
    )
    assert controller._timeout_stop_reason() == expected


def test_v26_timeout_reason_accepts_stage_deadline():
    controller = _v26_controller(4200)
    controller.workflow.deadline = Deadline(1200, hard_limit_seconds=1200)
    controller.workflow.retrieval_coverage_summary = RetrievalCoverageSummary(
        checking_mode="tiered_full"
    )

    assert controller._timeout_stop_reason(controller.workflow.deadline) == "deadline"
    assert controller._timeout_stop_reason(controller.deadline) == "hard_time_limit"
    assert controller._timeout_stop_reason() == "hard_time_limit"
    controller._explicit_max_seconds = 1200
    assert controller._timeout_stop_reason(controller.deadline) == "deadline"


@pytest.mark.parametrize("entry", ["guard", "collect_evidence"])
@pytest.mark.parametrize("global_expired", [False, True], ids=["pr_stage", "global"])
def test_v26_pr_timeout_uses_expired_deadline(entry, global_expired):
    controller = _v26_controller(4200)
    workflow = controller.workflow
    workflow.v2_enabled = True
    workflow.deadline = Deadline(1200, hard_limit_seconds=1200)
    workflow.deadline.expires = 0
    workflow.retrieval_coverage_summary = RetrievalCoverageSummary(
        checking_mode="tiered_full", verification_complete=True
    )
    if global_expired:
        controller.deadline.expires = 0
    original_expiry = controller.deadline.expires

    if entry == "guard":
        controller.next_action = "draft_pr"
        assert controller.guard("draft_pr") == "finish_pr"
    else:

        def timed_out(terms):
            raise ResearchDeadline("PR search timed out")

        workflow.collect = timed_out
        assert controller.step("collect_evidence") == "finish_pr"

    reason = "hard_time_limit" if global_expired else "deadline"
    assert controller.pr.stop_reason == workflow.stop_reason == reason
    assert workflow.retrieval_coverage_summary.stop_reason == reason
    assert workflow.retrieval_coverage_summary.verification_complete is False
    assert controller._stop_reason == (reason if global_expired else None)
    assert controller.deadline.expires == original_expiry
    if not global_expired:
        assert controller.deadline.remaining > 4000
        assert controller.guard("prepare_research") == "prepare_research"


@pytest.mark.parametrize(
    "previous,reason,expected",
    [
        (None, "deadline", "deadline"),
        ("deadline", "hard_time_limit", "hard_time_limit"),
        ("hard_time_limit", "deadline", "hard_time_limit"),
        ("cancelled", "deadline", "cancelled"),
        ("cancelled", "hard_time_limit", "cancelled"),
    ],
)
def test_v26_incomplete_timeout_keeps_stronger_stop_reason(previous, reason, expected):
    controller = _v26_controller()
    controller.workflow.retrieval_coverage_summary = RetrievalCoverageSummary(
        checking_mode="tiered_full", verification_complete=True, stop_reason=previous
    )

    controller._mark_incomplete_timeout(reason)
    summary = controller.workflow.retrieval_coverage_summary
    assert summary.verification_complete is False
    assert summary.stop_reason == expected


@pytest.mark.parametrize("entry", ["guard", "collect_evidence", "prepare_research"])
@pytest.mark.parametrize("seconds,reason", [(60, "deadline"), (3600, "hard_time_limit")])
def test_v26_timeout_entry_points_block_incomplete_verification(entry, seconds, reason):
    from test_topic_reader_session import _v26_reader

    def reader_factory(*args, **kwargs):
        session = reader_session.ReaderSession(*args, **kwargs)
        # Model the candidate already assembled when the timeout is observed.
        session.v2_report = session._assemble(
            {
                "executiveSummary": {"directAnswer": "", "keyTakeaways": []},
                "backgroundAndTaxonomy": {"problemFraming": "", "taxonomyOverview": []},
                "routeChapters": [],
                "engineeringRoadmap": {},
            }
        )
        return session

    controller = _v26_controller(seconds, reader_factory=reader_factory)
    controller.pr.pr_cards = _v26_reader(3).pr_cards
    controller.workflow.retrieval_coverage_summary = RetrievalCoverageSummary(
        checking_mode="tiered_full", verification_complete=True, core_prs_total=3
    )
    controller.deadline.expires = 0
    controller.next_action = "prepare_research"

    if entry == "guard":
        action = controller.guard("prepare_research")
    elif entry == "collect_evidence":

        def timed_out(terms):
            raise ResearchDeadline("PR search timed out")

        controller.workflow.collect = timed_out
        assert controller.step("collect_evidence") == "finish_pr"
        # Cards are already supplied; exercise the interrupted reader assembly.
        action = controller.step("prepare_research")
    else:
        action = controller.step("prepare_research")
    while action != "complete":
        action = controller.step(action)
        action = controller.guard(action)

    summary = controller.result["reportV2"]["appendices"]["retrievalCoverageSummary"]
    assert summary["stopReason"] == reason
    assert summary["verificationComplete"] is False
    assert controller.result["synthesisStatus"] == "needs_review"


@pytest.mark.parametrize("reason", ["cancelled", "hard_time_limit"])
def test_v26_controller_interruption_delivers_all_collected_evidence(reason):
    from test_topic_reader_session import _v26_reader

    cancel = Event()
    controller = _v26_controller(
        3600 if reason == "hard_time_limit" else 720, cancel_event=cancel, channel="agent"
    )
    controller.pr.pr_cards = _v26_reader(3).pr_cards
    controller.workflow.retrieval_coverage_summary = RetrievalCoverageSummary(
        checking_mode="tiered_full", verification_complete=True, core_prs_total=3
    )
    controller.workflow.secondary_prs = [
        {
            "prId": "secondary-workspace",
            "repository": "synthetic/project",
            "number": 99,
            "title": "Workspace note",
            "lightSummary": "补充说明工作区生命周期边界。",
        }
    ]
    controller.workflow.excluded_prs = [
        {
            "sourceId": "excluded-workspace",
            "sourceType": "pr",
            "title": "Unrelated note",
            "reasonCode": "unrelated",
            "reason": "与资源管理无关。",
        }
    ]
    controller.workflow.verification_issues = [
        {
            "sourceId": "failed-workspace",
            "sourceType": "pr",
            "stage": "review_pr",
            "reason": "未完成核验。",
        }
    ]
    controller.next_action = "prepare_research"
    if reason == "cancelled":
        cancel.set()
        action = controller.guard("prepare_research")
    else:
        controller.deadline.expires = 0
        action = controller.guard("prepare_research")
    while action != "complete":
        action = controller.step(action)
        action = controller.guard(action)
    result = controller.result
    appendix = result["reportV2"]["appendices"]
    assert result["reportV2"]["audience"] == "agent"
    assert len(result["reportV2"]["prCards"]) == 3
    assert (
        len(appendix["secondaryPrs"])
        == len(appendix["excludedPrs"])
        == len(appendix["verificationIssues"])
        == 1
    )
    assert appendix["retrievalCoverageSummary"]["stopReason"] == reason
    assert appendix["retrievalCoverageSummary"]["verificationComplete"] is False
    assert result["synthesisStatus"] == "needs_review"
    assert {row["id"] for row in result["references"]} >= {
        "secondary-workspace",
        "excluded-workspace",
        "failed-workspace",
    }
    assert controller.reader._index_cache is controller.index_cache
    assert controller.reader.progress_reporter is controller.progress_reporter


def test_v26_structured_progress_spans_paper_pr_reader(offline_query):
    events = []
    report = offline_query.run(channel="agent", on_progress=events.append)
    assert report["reportV2"]["audience"] == "agent"
    stages = {event["stage"] for event in events}
    assert {"finish_papers", "finish_pr", "draft_research", "finish_research"} <= stages
    assert all("papersCoreDone" in event and "prsSecondaryDone" in event for event in events)
    assert all(event["seq"] > 0 for event in events)
    assert any(event["papersCoreDone"] == 3 and event["prsCoreDone"] == 2 for event in events)


def coverage(kind, rows, terms, repository=None):
    return {
        "source": kind,
        "status": "complete",
        "returned": len(rows),
        "note": "Frozen evidence.",
        "queries": [{"query": term, "status": "complete", "returned": len(rows)} for term in terms],
        **({"repository": repository} if repository else {}),
    }


def task(payload):
    text = payload["messages"][1]["content"]
    for _ in range(4):
        text = html.unescape(text)
    return json.JSONDecoder().raw_decode(text[text.index("{") :])[0]


def reply(content=None, *, read_ids=None):
    message = {"role": "assistant", "content": None}
    if read_ids is not None:
        message["tool_calls"] = [
            {
                "id": "read-" + read_ids[0],
                "type": "function",
                "function": {
                    "name": "read_sources",
                    "arguments": json.dumps({"sourceIds": read_ids}),
                },
            }
        ]
    else:
        message["content"] = json.dumps(content, ensure_ascii=False)
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": message,
                    "finish_reason": "tool_calls" if read_ids is not None else "stop",
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 25, "total_tokens": 75},
        },
    )


@pytest.fixture
def offline_query(monkeypatch):
    return OfflineQuery(monkeypatch)


@pytest.fixture(autouse=True)
def prohibit_wrapped_business_loops(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Feedback must be dispatched by real SAGE nodes, never a wrapped Python loop")

    monkeypatch.setattr(query._ResearchWorkflow, "run", forbidden)
    monkeypatch.setattr(query._ResearchWorkflow, "run_collected", forbidden)
    monkeypatch.setattr(research_agent, "synthesize_research", forbidden)
    monkeypatch.setattr(query, "synthesize_research", forbidden, raising=False)


def test_query_native_feedback_supplements_and_revises_paper_pr_and_research(
    offline_query, monkeypatch
):
    monkeypatch.setattr(query._ResearchWorkflow, "polish_mode", "always", raising=False)
    case = offline_query
    case.supplement_prs = case.supplement_papers = True
    case.reject_pr_once = case.reject_paper_once = case.reject_synthesis_once = True
    report = case.run()
    runtime = assert_native_runtime(report)
    visits = runtime["visits"]
    for node in (
        "PlanSupplement",
        "FetchSupplement",
        "PlanPaperSupplement",
        "FetchPaperSupplement",
    ):
        assert visits[node] == 1
    assert visits["TriagePapers"] == visits["AssessPaperCoverage"] == 2
    assert visits["AssemblePaperCard"] == visits["RevisePaperCard"] == 1
    assert visits["ReviewPaperCard"] == visits["RoutePaperCard"] == 2
    assert visits["ReviewPR"] == visits["RoutePR"] == 2
    assert visits["PreparePRRevision"] == visits["RevisePR"] == 1
    assert visits["DraftResearch"] == visits["PolishResearch"] == 1
    assert visits["ReviewResearch"] == visits["RouteResearch"] == 2
    assert visits["ReviseResearch"] == visits["FinishResearch"] == 1
    transitions = {(row["from"], row["to"], row["node"]) for row in runtime["transitions"]}
    assert {
        ("assess_evidence", "plan_supplement", "AssessEvidence"),
        ("plan_supplement", "fetch_supplement", "PlanSupplement"),
        ("fetch_supplement", "assess_evidence", "FetchSupplement"),
        ("route_pr", "prepare_pr_revision", "RoutePR"),
        ("prepare_pr_revision", "revise_pr", "PreparePRRevision"),
        ("revise_pr", "review_pr", "RevisePR"),
        ("assess_paper_coverage", "plan_paper_supplement", "AssessPaperCoverage"),
        ("plan_paper_supplement", "fetch_paper_supplement", "PlanPaperSupplement"),
        ("fetch_paper_supplement", "triage_papers", "FetchPaperSupplement"),
        ("assemble_paper_card", "review_paper_card", "AssemblePaperCard"),
        ("route_paper_card", "revise_paper_card", "RoutePaperCard"),
        ("revise_paper_card", "review_paper_card", "RevisePaperCard"),
    } <= transitions
    research_path = [
        row["from"]
        for row in runtime["transitions"]
        if row["from"] in READER_ACTIONS - {"prepare_research"}
    ]
    assert research_path == [
        "draft_research",
        "polish_research",
        "review_research",
        "route_research",
        "revise_research",
        "review_research",
        "route_research",
        "finish_research",
    ]
    assert runtime["transitions"][-1]["to"] == "complete"
    assert not {"DraftPaperFinding", "ReadPaperChunk", "ReadEvidence"} & set(runtime["nodes"])

    assert report["researchProcess"]["supplementRounds"][0]["addedSourceIds"] == [
        "pr-vllm-1",
        "pr-vllm-2",
    ]
    assert len(report["researchProcess"]["supplementRounds"]) == 1
    assert report["review"]["revisionRounds"] == 1
    assert case.pr_reviews == {"pr-vllm-1": 2, "pr-vllm-2": 1}
    assert report["review"]["checks"][1]["reusedPRIds"] == ["pr-vllm-2"]
    pr_revision = next(call["data"] for call in case.model_calls if call["stage"] == "revise_pr")
    assert pr_revision["expectedPRIds"] == ["pr-vllm-1"]
    assert any("pr-vllm-1" in issue["sourceIds"] for issue in pr_revision["reviewIssues"])
    assert "永久保留" in pr_revision["previousCards"][0]["optimization"]
    assert all("永久保留" not in row["optimization"] for row in report["prProgress"])
    assert all(row["status"] == "reviewed" for row in report["prProgress"])
    assert report["prCoverage"]["summarized"] == 2
    searches = [
        request.url.params["q"]
        for request in case.source_calls
        if request.url.path == "/search/issues"
    ]
    # Parallel retrieval may reorder planned queries, empty-result fallbacks and supplements.
    assert Counter(
        (
            "historical" if "is:merged" in expression else "recent",
            expression.partition(" is:public ")[2].partition(" in:title,body")[0],
        )
        for expression in searches
    ) == Counter(
        [
            ("recent", '"kv cache"'),
            ("recent", '"kv cache" metadata'),
            ("recent", "kv cache"),
            ("historical", '"kv cache"'),
            ("historical", '"kv cache" workspace'),
            ("historical", "kv cache"),
            ("recent", "workspace reuse"),
            ("historical", "workspace reuse"),
        ]
    )

    checks = report["paperReview"]["checks"]
    assert len(checks) == 5 and {row["reviewType"] for row in checks} == {"deterministic"}
    # The reader now rejects an empty card before the separate review action.
    rejected = [
        row for row in report["paperCoverage"]["diagnostics"] if row["code"] == "empty_section"
    ]
    assert len(rejected) == 1 and rejected[0]["sourceId"] == case.papers[0]["id"]
    assert rejected[0]["field"] == "ascend_relevance" and rejected[0]["issues"]
    assert all(row["approved"] for row in checks)
    assert {row["sourceId"] for row in checks if row["revision"] == 1} == {
        p["id"] for p in case.papers
    }
    assert report["paperReview"]["jsonValidCount"] == 4
    assert report["paperReview"]["cardsAcceptedCount"] == 3
    assert case.paper_reads == {
        case.papers[0]["id"]: 2,
        case.papers[1]["id"]: 1,
        case.papers[2]["id"]: 1,
    }
    revised_papers = [
        call["data"]
        for call in case.model_calls
        if call["stage"] == "paper_card" and call["data"]["issues"]
    ]
    assert len(revised_papers) == 1
    assert revised_papers[0]["paper"]["paper_id"] == case.papers[0]["id"]
    assert report["paperReview"]["status"] == "approved"
    assert report["paperReview"]["fullTextReadCount"] == 3
    supplement = report["paperCoverage"]["supplementRounds"][0]
    assert supplement["mode"] == "recent_recovery"
    assert len(supplement["queries"]) == 3
    assert all(row["period"] == "recent" and row["returned"] == 2 for row in supplement["queries"])

    revision = next(call["data"] for call in case.model_calls if call["stage"] == "revise_research")
    assert any(issue["reason"] == case.feedback for issue in revision["reviewIssues"])
    assert revision["failedDeliveryGateChecks"] == revision["validationIssues"] == []
    assert report["abstract"] == case.revised_answer
    assert report["review"]["status"] == report["researchSynthesis"]["status"] == "approved"
    assert report["deliveryGate"]["passed"] is True and report["synthesisStatus"] == "generated"
    assert len(report["researchSynthesis"]["attempts"]) == 2
    expected_ids = sorted([p["id"] for p in case.papers] + ["pr-vllm-1", "pr-vllm-2"])
    assert report["researchSynthesis"]["readSourceIds"] == expected_ids
    assert [row["sourceId"] for row in report["researchSynthesis"]["reads"]] == expected_ids
    draft_transition = next(
        row for row in runtime["transitions"] if row["from"] == "draft_research"
    )
    assert draft_transition["state"]["readSourceIds"] == expected_ids
    assert draft_transition["state"]["readerAttempt"] == 1
    assert runtime["transitions"][-1]["state"]["readerAttempt"] == 2
    assert runtime["transitions"][-1]["state"]["deliveryGatePassed"] is True
    assert case.requests["revise_pr"] == case.requests["revise_research"] == 1
    assert not any(record["kind"] == "tool" for record in case.trace)
    document = html_report(report)
    assert report["abstract"] in document
    assert all(row["url"] in document for row in report["references"])


def test_query_tiny_deadline_finishes_graph_once_without_starting_model_work(offline_query):
    case = offline_query
    report = case.run(max_seconds=0.000001)
    assert case.source_calls == case.model_calls == case.trace == []
    assert report["researchSynthesis"]["status"] != "approved"
    assert report["retrievalCoverageSummary"]["verificationComplete"] is False
    assert report["retrievalCoverageSummary"]["stopReason"] == "deadline"
    runtime = report["researchProcess"]["runtime"]
    if runtime["status"] == "deadline":
        # A deadline exhausted before graph submission must not start any work.
        assert not runtime.get("nodes")
        return
    runtime = assert_native_runtime(report)
    assert "CollectEvidence" not in runtime["nodes"] and "DraftResearch" not in runtime["nodes"]
    assert runtime["visits"]["FinishPapers"] == runtime["visits"]["FinishPR"] == 1
    assert runtime["visits"]["FinishResearch"] == 1
    assert any(row["node"] == "GuardAction" for row in runtime["transitions"])


@pytest.mark.parametrize("rate_action", ["draft_research", "review_research", "revise_research"])
def test_field_repair_and_rate_limit_wait_are_real_sage_nodes(
    monkeypatch, offline_query, rate_action
):
    monkeypatch.setattr(query._ResearchWorkflow, "polish_mode", "always", raising=False)
    case = offline_query
    case.repair_pr, case.rate_action = True, rate_action
    case.reject_synthesis_once = rate_action == "revise_research"
    clock, sleeps = [0.0], []

    def advance(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(reader_session, "monotonic", lambda: clock[0])
    monkeypatch.setattr(reader_session, "sleep", advance)
    report = case.run()
    runtime = assert_native_runtime(report)
    visits = runtime["visits"]
    assert visits["RepairPRFields"] == 1
    assert case.requests["draft_pr"] == case.requests["repair_pr_fields"] == 1
    repair = next(call["data"] for call in case.model_calls if call["stage"] == "repair_pr_fields")
    assert repair["expectedPRIds"] == ["pr-vllm-1"]
    assert repair["previousCards"][0]["optimization"] == ""
    assert repair["previousCards"][0]["is_placeholder"] is True
    assert repair["reviewIssues"]
    assert all(
        issue["stage"] == "pr_card_validation"
        and issue["code"] == "placeholder_prose"
        and issue["sourceIds"] == ["pr-vllm-1"]
        for issue in repair["reviewIssues"]
    )
    assert case.requests["revise_pr"] == 0
    assert visits["ReviewPR"] == 1 and case.requests["review_pr"] == 2
    assert case.pr_reviews == {"pr-vllm-1": 1, "pr-vllm-2": 1}
    assert all(not card["isPlaceholder"] and card["optimization"] for card in report["prCards"])
    assert visits["WaitModel"] == 1 and sleeps == [1.0]
    assert visits["DraftResearch"] == (2 if rate_action == "draft_research" else 1)
    assert visits["PolishResearch"] == 1
    assert visits["ReviewResearch"] == (1 if rate_action == "draft_research" else 2)
    assert visits.get("ReviseResearch", 0) == (2 if rate_action == "revise_research" else 0)
    assert len(report["researchSynthesis"]["attempts"]) == (
        2 if rate_action == "revise_research" else 1
    )
    assert case.requests[rate_action] == 2, "The retry must leave and re-enter its SAGE node"
    limits = report["researchSynthesis"]["modelRateLimits"]
    assert report["researchSynthesis"]["rateLimitRetries"] == len(limits) == 1
    assert limits[0] == {
        "action": rate_action,
        "retryAfterSeconds": 1,
        "retry": 1,
        "status": "retrying",
    }
    assert "waitReason" not in report["researchSynthesis"]
    assert report["researchSynthesis"]["waitRemainingSeconds"] == 0
    records = [record for record in case.trace if record["kind"] == "llm"]
    assert sum(record.get("http_status") == 429 for record in records) == 1
    transitions = [(row["from"], row["to"]) for row in runtime["transitions"]]
    assert ("draft_pr", "repair_pr_fields") in transitions
    assert ("repair_pr_fields", "review_pr") in transitions
    assert (rate_action, "wait_model") in transitions
    assert ("wait_model", rate_action) in transitions
    actions = [row["from"] for row in runtime["transitions"] if row["node"] != "GuardAction"]
    waiting = actions.index("wait_model")
    assert actions[waiting - 1 : waiting + 2] == [rate_action, "wait_model", rate_action]
    by_action = Counter(call["stage"] for call in case.model_calls)
    for action, node in (
        ("draft_research", "DraftResearch"),
        ("review_research", "ReviewResearch"),
        ("revise_research", "ReviseResearch"),
    ):
        assert by_action[action] == visits.get(node, 0)
    assert report["review"]["status"] == report["researchSynthesis"]["status"] == "approved"
    assert report["deliveryGate"]["passed"] is True and report["synthesisStatus"] == "generated"
    expected_ids = sorted([p["id"] for p in case.papers] + ["pr-vllm-1", "pr-vllm-2"])
    assert [row["sourceId"] for row in report["researchSynthesis"]["reads"]] == expected_ids
    assert {row["id"] for row in report["references"]} == set(expected_ids) | {
        ref["refId"] for ref in report["reportV2"]["appendices"]["evidenceCatalog"]
    }
