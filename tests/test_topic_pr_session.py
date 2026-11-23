"""PR feedback is scheduled one explicit SAGE action at a time."""

import json
from copy import deepcopy

import httpx
import pytest
from test_topic_pr_repair import assessment, draft, source, workflow

from sage_vllm_daily.agents.harness import HarnessError, LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import query
from sage_vllm_daily.topics.pr_session import PRSession
from sage_vllm_daily.topics.verification import Deadline


def run_steps(session):
    actions = []
    action = session.next_action
    while action != "prepare_research":
        assert len(actions) < 40, "PR feedback failed to reach its bounded handoff"
        actions.append(action)
        action = session.step(action)
    return actions


def review_for(candidate, rejected=(), *, missing=False, queries=()):
    ids = [row["sourceId"] for row in candidate.get("prDecisions", [])]
    return {
        "approved": not any(source_id in rejected for source_id in ids),
        "issues": [
            {
                "kind": "missing_evidence" if missing else "unsupported_claim",
                "claim": source_id,
                "reason": "缺少相应缓存交接条件。",
                "sourceIds": [source_id],
            }
            for source_id in ids
            if source_id in rejected
        ],
        "supplementQueries": list(queries),
        "gapAssessments": [
            {
                "gapId": row["id"],
                "verdict": "supported",
                "reason": "支持限定问题。",
                "sourceIds": row["sourceIds"],
            }
            for row in candidate.get("gaps", [])
        ],
        "prAssessments": [assessment(source_id, source_id not in rejected) for source_id in ids],
    }


def state_for(sources):
    state = workflow(sources)
    state.coverage["searchTerms"] = ["KV cache"]
    return state


def forbid_hidden_supplement(monkeypatch, state):
    monkeypatch.setattr(
        state,
        "_supplement",
        lambda *args: pytest.fail("Supplement feedback must use separate graph actions"),
    )


def source_coverage(kind, rows, terms, repository=None):
    return {
        "source": kind,
        "status": "complete",
        "returned": len(rows),
        "note": "offline session evidence",
        "queries": [{"query": term, "status": "complete", "returned": len(rows)} for term in terms],
        **({"repository": repository} if repository else {}),
    }


def mock_fetch(monkeypatch, sources, papers=()):
    monkeypatch.setattr(
        query,
        "_search_papers",
        lambda client, terms, *args: (
            deepcopy(list(papers)),
            source_coverage("arXiv", papers, terms),
        ),
    )
    monkeypatch.setattr(
        query,
        "_search_prs",
        lambda client, repository, terms, *args: (
            deepcopy(sources),
            source_coverage("GitHub", sources, terms, repository),
        ),
    )


def test_initial_missing_evidence_separates_assessment_planning_and_fetch(monkeypatch):
    state = state_for([])
    forbid_hidden_supplement(monkeypatch, state)
    session = PRSession(state)
    planned, written = [], []
    monkeypatch.setattr(
        query, "plan_supplement", lambda *args: planned.append(True) or ["cache migration"]
    )
    mock_fetch(monkeypatch, [source(701)])

    def write(*args, **kwargs):
        written.append(kwargs["repair_fields"])
        return draft([source(701)])

    monkeypatch.setattr(query, "_synthesize", write)
    monkeypatch.setattr(
        query, "review_candidate", lambda _query, candidate, *args: review_for(candidate)
    )
    assert session.step("assess_evidence") == "plan_supplement"
    assert not planned and not state.rounds and not written
    assert session.step("plan_supplement") == "fetch_supplement"
    assert planned == [True] and not state.rounds and not written
    assert session.step("fetch_supplement") == "assess_evidence"
    assert len(state.rounds) == 1 and not written
    assert run_steps(session) == [
        "assess_evidence",
        "draft_pr",
        "review_pr",
        "route_pr",
        "finish_pr",
    ]
    assert written == [False]
    assert state.review_status == "approved"
    assert session.result["prProgress"][0]["sourceId"] == "pr-vllm-701"


def test_missing_review_evidence_fetches_before_revision_and_freezes_existing_sources(monkeypatch):
    sources = [source(701), source(702)]
    state = state_for(sources)
    forbid_hidden_supplement(monkeypatch, state)
    writes, reviews = [], []
    monkeypatch.setattr(query, "_synthesize", lambda *args, **kwargs: draft(sources))

    def review(_query, candidate, *args):
        reviews.append(True)
        return review_for(
            candidate,
            rejected=[sources[1]["id"]] if len(reviews) == 1 else (),
            missing=True,
            queries=["cache buffers"] if len(reviews) == 1 else (),
        )

    def revise(_query, _coverage, selected, _model, _deadline, **kwargs):
        assert kwargs["repair_fields"] is False
        writes.append([row["id"] for row in selected])
        return draft([row for row in selected if row.get("repository")])

    monkeypatch.setattr(query, "review_candidate", review)
    monkeypatch.setattr(query, "_write_batch", revise)
    monkeypatch.setattr(
        query,
        "plan_supplement",
        lambda *args: pytest.fail("Valid reviewer terms do not need an extra planning call"),
    )
    changed = {
        **sources[1],
        "summary": "A later response must not replace the captured author description.",
    }
    mock_fetch(monkeypatch, [changed, source(703)])
    session = PRSession(state)
    assert run_steps(session) == [
        "assess_evidence",
        "draft_pr",
        "review_pr",
        "route_pr",
        "plan_supplement",
        "fetch_supplement",
        "prepare_pr_revision",
        "revise_pr",
        "review_pr",
        "route_pr",
        "finish_pr",
    ]
    assert len(state.rounds) == state.revision_rounds == 1
    assert len(state.checks) == 2 and state.review_status == "approved"
    assert len(writes) == 1 and set(writes[0]) == {sources[1]["id"], "pr-vllm-703"}
    assert (
        next(row for row in state.evidence if row["id"] == sources[1]["id"])["summary"]
        == sources[1]["summary"]
    )
    assert {row["sourceId"] for row in session.result["prProgress"]} == {
        "pr-vllm-701",
        "pr-vllm-702",
        "pr-vllm-703",
    }


def test_supplement_limit_is_two_explicit_fetch_actions(monkeypatch):
    state = state_for([])
    forbid_hidden_supplement(monkeypatch, state)
    terms = iter(["cache migration", "cache eviction"])
    monkeypatch.setattr(query, "plan_supplement", lambda *args: [next(terms)])
    monkeypatch.setattr(
        state, "_draft", lambda **kwargs: pytest.fail("No evidence must not enter drafting")
    )
    mock_fetch(monkeypatch, [])
    session = PRSession(state)
    actions = run_steps(session)
    assert actions.count("plan_supplement") == actions.count("fetch_supplement") == 2
    assert len(state.rounds) == query.MAX_SUPPLEMENT_ROUNDS == 2
    assert session.result is None and state.review_status == "insufficient_evidence"


def test_two_revision_limit_keeps_signed_neighbors_and_reuses_review_receipts(monkeypatch):
    sources = [source(701), source(702)]
    state = state_for(sources)
    forbid_hidden_supplement(monkeypatch, state)
    revisions = []
    monkeypatch.setattr(query, "_synthesize", lambda *args, **kwargs: draft(sources))
    monkeypatch.setattr(
        query,
        "review_candidate",
        lambda _query, candidate, *args: review_for(candidate, rejected=[sources[1]["id"]]),
    )

    def revise(candidate, review, issues, **kwargs):
        revisions.append(kwargs["repair_fields"])
        assert any(issue["kind"] == "unsupported_claim" for issue in issues)
        return deepcopy(candidate)

    monkeypatch.setattr(state, "_revise", revise)
    session = PRSession(state)
    actions = run_steps(session)
    assert actions.count("revise_pr") == state.revision_rounds == query.MAX_PR_REVISIONS == 2
    assert revisions == [False, False]
    assert len(state.checks) == 3 and state.checks[1]["reusedPRIds"] == [sources[0]["id"]]
    assert [row["sourceId"] for row in session.result["prProgress"]] == [sources[0]["id"]]
    assert session.result["pendingPRIds"] == [sources[1]["id"]]


@pytest.mark.parametrize("failure", ["deadline", "review_unavailable", "external_abort"])
def test_abort_defers_publication_to_finish_and_keeps_latest_signed_material(monkeypatch, failure):
    sources = [source(701), source(702)]
    state = state_for(sources)
    monkeypatch.setattr(query, "_synthesize", lambda *args, **kwargs: draft(sources))
    reviewed = review_for(draft(sources), rejected=[sources[1]["id"]])
    monkeypatch.setattr(query, "review_candidate", lambda *args: deepcopy(reviewed))
    session = PRSession(state)
    for action in ("assess_evidence", "draft_pr", "review_pr", "route_pr"):
        session.step(action)
    published = []
    original_publish = state._publish_supported

    def publish(*args):
        published.append(True)
        return original_publish(*args)

    monkeypatch.setattr(state, "_publish_supported", publish)
    if failure == "deadline":
        state.deadline.expires = 0
        assert session.step("prepare_pr_revision") == "finish_pr"
    elif failure == "review_unavailable":
        session.step("prepare_pr_revision")
        monkeypatch.setattr(state, "_revise", lambda *args, **kwargs: deepcopy(session.candidate))
        session.step("revise_pr")
        monkeypatch.setattr(
            query,
            "review_candidate",
            lambda *args: (_ for _ in ()).throw(HarnessError("offline review failure")),
        )
        assert session.step("review_pr") == "finish_pr"
    else:
        assert session.abort("external_abort") == "finish_pr"
    assert session.result is None and not published
    assert session.step("finish_pr") == "prepare_research"
    assert published == [True]
    assert [row["sourceId"] for row in session.result["prProgress"]] == [sources[0]["id"]]
    assert state.stop_reason == failure


def test_revision_ranking_retains_previously_cited_material(monkeypatch):
    sources = [source(701)]
    old_paper = {
        "id": "paper-old",
        "title": "KV cache old",
        "summary": "Captured evidence about limited cache conditions.",
        "publishedAt": "2026-11-20T03:00:00Z",
        "evidenceLevel": "arXiv abstract",
    }
    new_paper = {**old_paper, "id": "paper-new"}
    state = state_for(sources)
    state.papers = [old_paper]
    candidate = draft(sources)
    candidate["gaps"] = [
        {
            "id": "gap-old",
            "title": "较长上下文",
            "observation": "仅有当前长度。",
            "question": "长度变化如何影响结果？",
            "validation": "固定配置对照长度。",
            "sourceIds": [old_paper["id"]],
        }
    ]
    monkeypatch.setattr(query, "_synthesize", lambda *args, **kwargs: deepcopy(candidate))
    monkeypatch.setattr(
        query,
        "review_candidate",
        lambda _query, current, *args: review_for(
            current, rejected=[sources[0]["id"]], missing=True, queries=["cache buffers"]
        ),
    )
    monkeypatch.setattr(
        query,
        "_synthesis_sources",
        lambda _coverage, _papers, _prs, preferred=(): [
            new_paper if preferred else old_paper,
            *sources,
        ],
    )
    mock_fetch(monkeypatch, sources, papers=[new_paper])
    session = PRSession(state)
    for action in (
        "assess_evidence",
        "draft_pr",
        "review_pr",
        "route_pr",
        "plan_supplement",
        "fetch_supplement",
        "prepare_pr_revision",
    ):
        session.step(action)
    assert session.next_action == "revise_pr"
    assert {row["id"] for row in state.evidence} == {
        old_paper["id"],
        new_paper["id"],
        sources[0]["id"],
    }
    assert (
        next(row for row in state.evidence if row["id"] == old_paper["id"])["summary"]
        == old_paper["summary"]
    )


def test_numeric_field_correction_is_deferred_out_of_draft_when_disabled(monkeypatch):
    sources = [source(701)]
    row = {
        **draft(sources)["prProgress"][0],
        "relevance": "direct",
        "reason": "改变缓存传输。",
        "effects_and_limits": "作者报告时延20 ms。",
    }
    monkeypatch.setattr(
        query,
        "_repair_pr_fields",
        lambda *args, **kwargs: pytest.fail(
            "Numeric repair must run through the review/revision graph"
        ),
    )
    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="offline-pr"),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"content": json.dumps({"prDecisions": [row], "gaps": []})},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"total_tokens": 100},
                },
            )
        ),
        api_key="offline-key",
    ) as model:
        result = query._write_batch("KV cache", {}, sources, model, Deadline(), repair_fields=False)
    assert query._unavailable_pr_fields(result["prProgress"][0]) == ["effects_and_limits"]
    assert any(row["code"] == "numeric_claim_unbound" for row in result["_localRepairs"])


def test_invalid_or_out_of_order_actions_do_not_run_work():
    session = PRSession(state_for([source(701)]))
    with pytest.raises(ValueError):
        session.step("revise_pr")
    with pytest.raises(ValueError):
        session.step("shell")


@pytest.mark.parametrize("repair_outcome", ["numeric", "qualitative"])
def test_numeric_placeholder_uses_separate_single_call_repair_actions(monkeypatch, repair_outcome):
    sources = [source(701)]
    state = state_for(sources)
    calls, active_action = [], []
    original_repair = query._repair_pr_fields

    def repair_once(*args, **kwargs):
        assert active_action[-1] == "repair_pr_fields"
        assert kwargs["retry_qualitative"] is False
        return original_repair(*args, **kwargs)

    monkeypatch.setattr(query, "_repair_pr_fields", repair_once)
    monkeypatch.setattr(
        query, "review_candidate", lambda _query, candidate, *args: review_for(candidate)
    )

    def respond(request):
        system = json.loads(request.content)["messages"][0]["content"]
        is_repair = query.PR_FIELD_REPAIR_PROMPT in system
        qualitative = "数值修复仍未通过" in system
        calls.append(
            "qualitative_repair" if qualitative else "numeric_repair" if is_repair else "draft"
        )
        effect = (
            "作者完成了单负载时延测量；其他负载尚未覆盖。"
            if qualitative
            else "作者报告单负载时延10 ms，其他负载尚未测量。"
            if is_repair and repair_outcome == "numeric"
            else "作者报告时延20 ms。"
        )
        row = {
            **draft(sources)["prProgress"][0],
            "relevance": "direct",
            "reason": "改变缓存元数据传输。",
            "effects_and_limits": effect,
        }
        result = (
            {"prProgress": [{key: row[key] for key in ("sourceId", *query.PROSE_FIELDS)}]}
            if is_repair
            else {"prDecisions": [row], "gaps": []}
        )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": json.dumps(result)},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"total_tokens": 100},
            },
        )

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="offline-pr"),
        transport=httpx.MockTransport(respond),
        api_key="offline-key",
    ) as model:
        state.model = model
        session = PRSession(state)
        actions, action = [], session.next_action
        while action != "prepare_research":
            active_action.append(action)
            before = len(calls)
            actions.append(action)
            following = session.step(action)
            if action == "repair_pr_fields":
                assert len(calls) - before == 1
            if action == "draft_pr":
                assert following == "repair_pr_fields" and calls == ["draft"]
            action = following
    assert calls == ["draft", "numeric_repair"] + (
        ["qualitative_repair"] if repair_outcome == "qualitative" else []
    )
    assert actions == [
        "assess_evidence",
        "draft_pr",
        "repair_pr_fields",
        *(["repair_pr_fields"] if repair_outcome == "qualitative" else []),
        "review_pr",
        "route_pr",
        "finish_pr",
    ]
    assert len(state.checks) == 1 and state.checks[0]["approved"] is True
    assert ("10 ms" in session.result["prProgress"][0]["effects_and_limits"]) == (
        repair_outcome == "numeric"
    )
    if repair_outcome == "qualitative":
        assert any(
            record["code"] == "pr_field_qualitative_repaired" for record in state.diagnostics
        )


def test_repair_queue_batches_at_most_six_prs_before_any_review(monkeypatch):
    sources = [source(number) for number in range(701, 708)]
    state = state_for(sources)
    candidate = query.Synthesis().model_dump()
    candidate["references"] = []
    candidate["prDecisions"] = [
        {"sourceId": row["id"], "relevance": "direct", "reason": "缓存路径变化。"}
        for row in sources
    ]
    candidate["prProgress"] = [
        {
            **draft([row])["prProgress"][0],
            "effects_and_limits": query.PR_FIELD_FALLBACKS["effects_and_limits"],
        }
        for row in sources
    ]
    repairs, reviews = [], []
    monkeypatch.setattr(query, "_synthesize", lambda *args, **kwargs: deepcopy(candidate))

    def repair(part, originals, selected, model, deadline, budget, **kwargs):
        assert not kwargs["qualitative_only"] and kwargs["retry_qualitative"] is False
        assert 1 <= len(part["prProgress"]) <= 6
        repairs.append([row["sourceId"] for row in part["prProgress"]])
        for row in part["prProgress"]:
            row["effects_and_limits"] = "作者完成了单负载时延测量，其他负载尚未覆盖。"

    def review(_query, current, *args):
        assert len(repairs) == 2
        reviews.append(True)
        return review_for(current)

    monkeypatch.setattr(query, "_repair_pr_fields", repair)
    monkeypatch.setattr(query, "review_candidate", review)
    session = PRSession(state)
    actions = run_steps(session)
    assert [len(batch) for batch in repairs] == [6, 1]
    assert actions.count("repair_pr_fields") == 2 and reviews == [True]
    assert len(session.result["prProgress"]) == 7


def test_expired_repair_action_preserves_the_previous_signed_neighbor(monkeypatch):
    sources = [source(701), source(702)]
    state = state_for(sources)
    monkeypatch.setattr(query, "_synthesize", lambda *args, **kwargs: draft(sources))
    monkeypatch.setattr(
        query,
        "review_candidate",
        lambda _query, candidate, *args: review_for(candidate, rejected=[sources[1]["id"]]),
    )

    def revision(candidate, review, issues, **kwargs):
        revised = deepcopy(candidate)
        revised["prProgress"][1]["effects_and_limits"] = query.PR_FIELD_FALLBACKS[
            "effects_and_limits"
        ]
        return revised

    monkeypatch.setattr(state, "_revise", revision)
    monkeypatch.setattr(
        query,
        "_repair_pr_fields",
        lambda *args, **kwargs: pytest.fail("An expired repair must not call the model"),
    )
    session = PRSession(state)
    for action in ("assess_evidence", "draft_pr", "review_pr", "route_pr", "prepare_pr_revision"):
        session.step(action)
    assert session.step("revise_pr") == "repair_pr_fields"
    state.deadline.expires = 0
    assert session.step("repair_pr_fields") == "finish_pr"
    assert session.step("finish_pr") == "prepare_research"
    assert state.stop_reason == "deadline"
    assert [row["sourceId"] for row in session.result["prProgress"]] == [sources[0]["id"]]
