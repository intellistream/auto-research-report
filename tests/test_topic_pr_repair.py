"""Repair a rejected statement without erasing independently supported PR work."""

import html
import json
from copy import deepcopy
from datetime import datetime, timezone

import httpx
import pytest

from sage_vllm_daily.agents.harness import HarnessError, LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import query, verification


def source(number):
    return {
        "id": f"pr-vllm-{number}",
        "workId": f"github:vllm-project/vllm#{number}",
        "repository": "vllm-project/vllm",
        "number": number,
        "title": "Reuse KV cache metadata",
        "url": f"https://github.com/vllm-project/vllm/pull/{number}",
        "summary": "Reuse KV metadata instead of repeated transfers. Author measured latency 10 ms.",
        "evidenceLevel": "PR author description",
        "state": "open",
        "event": "updated",
        "eventAt": "2026-11-23T03:00:00Z",
        "createdAt": "2026-11-22T03:00:00Z",
    }


def prose(source_id, effect="作者报告单负载时延为10 ms，其他负载尚未测量。"):
    return {
        "sourceId": source_id,
        "problem": "原路径重复传输缓存元数据。",
        "optimization": "复用缓存元数据，减少重复传输。",
        "effects_and_limits": effect,
    }


def draft(sources):
    rows = [
        {**prose(row["id"]), "relevance": "direct", "reason": "直接改变缓存传输路径。"}
        for row in sources
    ]
    result = query.Synthesis(prDecisions=rows).model_dump()
    query._normalize_batch(result, sources, [])
    result["references"] = []
    return result


def assessment(source_id, supported=True, **extra):
    return {
        "sourceId": source_id,
        "verdict": "supported" if supported else "needs_evidence",
        "relevanceSupported": True,
        "reason": "三段与同一来源一致。" if supported else "需要纠正对照口径。",
        "sourceIds": [source_id],
        **extra,
    }


def review(sources, rejected=()):
    return {
        "approved": not rejected,
        "issues": [],
        "supplementQueries": [],
        "gapAssessments": [],
        "prAssessments": [assessment(row["id"], row["id"] not in rejected) for row in sources],
    }


def workflow(sources):
    result = query._ResearchWorkflow(
        "KV cache",
        object(),
        None,
        start=datetime(2026, 11, 1, tzinfo=timezone.utc),
        end=datetime(2026, 11, 23, tzinfo=timezone.utc),
        repositories=("vllm-project/vllm",),
        token="",
        deadline=verification.Deadline(),
        progress=None,
    )
    result.evidence = deepcopy(sources)
    result.pull_requests = deepcopy(sources)
    return result


@pytest.mark.parametrize("repair_kind", ["valid", "invented_number", "wrong_source", "qualitative"])
def test_numeric_failure_gets_one_same_source_field_correction(repair_kind):
    sources = [source(701), source(702)]
    calls = []

    def respond(request):
        messages = json.loads(request.content)["messages"]
        is_repair = query.PR_FIELD_REPAIR_PROMPT in messages[0]["content"]
        calls.append(is_repair)
        if is_repair:
            content = html.unescape(html.unescape(messages[1]["content"]))
            payload = json.JSONDecoder().raw_decode(content[content.index("{") :])[0]
            assert payload["expectedPRIds"] == [sources[1]["id"]]
            assert [row["id"] for row in payload["evidence"]] == [sources[1]["id"]]
            assert "20 ms" not in payload["previousDraft"][0]["effects_and_limits"]
            assert "已撤回" in payload["previousDraft"][0]["effects_and_limits"]
            assert payload["previousDraft"][0]["problem"] == prose(sources[1]["id"])["problem"]
            fixed = prose(sources[1]["id"])
            fixed["problem"] = "这段未被标记，不应覆盖原有问题。"
            if repair_kind in {"invented_number", "qualitative"}:
                fixed["effects_and_limits"] = "作者报告单负载时延为99 ms。"
                if repair_kind == "qualitative" and sum(calls) == 2:
                    fixed["effects_and_limits"] = "作者完成了单负载时延测量；其他负载尚未覆盖。"
            if repair_kind == "wrong_source":
                fixed["sourceId"] = sources[0]["id"]
            output = {"prProgress": [fixed]}
        else:
            output = {
                "prDecisions": [
                    {**prose(sources[0]["id"]), "relevance": "direct", "reason": "改变缓存路径。"},
                    {
                        **prose(sources[1]["id"], "作者报告时延为20 ms。"),
                        "relevance": "direct",
                        "reason": "改变缓存路径。",
                    },
                ],
                "gaps": [],
            }
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(output)}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 200},
            },
        )

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture"),
        transport=httpx.MockTransport(respond),
        api_key="fixture-key",
    ) as model:
        result = query._write_batch("KV cache", {}, sources, model, verification.Deadline())
    assert calls == ([False, True] if repair_kind == "valid" else [False, True, True])
    first, repaired = result["prProgress"]
    assert first == prose(sources[0]["id"])
    assert repaired["problem"] == prose(sources[1]["id"])["problem"]
    assert (repaired["effects_and_limits"] == prose(sources[1]["id"])["effects_and_limits"]) == (
        repair_kind == "valid"
    )
    assert "20 ms" not in repaired["effects_and_limits"]
    assert "99 ms" not in repaired["effects_and_limits"]
    if repair_kind == "qualitative":
        assert repaired["effects_and_limits"] == "作者完成了单负载时延测量；其他负载尚未覆盖。"
        assert result["_localRepairs"][-1]["code"] == "pr_field_qualitative_repaired"
    verification.validate_citations(result, sources)


@pytest.mark.parametrize("revision_fails", [False, True])
def test_revision_targets_only_rejected_pr_and_preserves_signed_neighbors(
    monkeypatch, revision_fails
):
    sources = [source(701), source(702)]
    candidate = draft(sources)
    initial = deepcopy(candidate)
    reviewed = review(sources, rejected=[sources[1]["id"]])
    state = workflow(sources)
    called = []

    def write(_query, _coverage, selected, _model, _deadline, **kwargs):
        called.append([row["id"] for row in selected])
        assert kwargs["include_gaps"] is False
        if revision_fails:
            raise HarnessError("fixture service failure")
        result = draft([sources[1]])
        result["prProgress"][0]["optimization"] = "复用元数据，并保留原缓存传输契约。"
        return result

    monkeypatch.setattr(query, "_write_batch", write)
    result = state._revise(candidate, reviewed, [])
    assert called == [[sources[1]["id"]]]
    assert candidate == initial
    assert result["prProgress"][0] == candidate["prProgress"][0]
    assert len(result["prProgress"]) == 2
    assert state.pr_batches[-1]["status"] == ("pending" if revision_fails else "complete")
    verification.validate_citations(result, sources)


@pytest.mark.parametrize(
    "change", [None, "prose", "source", "context", "decision", "explicit_rejection"]
)
def test_reuse_requires_an_identical_previously_checked_pr(change):
    sources = [source(701)]
    old = draft(sources)
    state = workflow(sources)
    state.last_reviewed = deepcopy(old), review(sources), deepcopy(sources)
    candidate = deepcopy(old)
    current = review(sources, rejected=[sources[0]["id"]])
    current["prAssessments"][0].update(processingStatus="pending", relevanceSupported=None)
    if change == "prose":
        candidate["prProgress"][0]["optimization"] += "也改变其他路径。"
    elif change == "source":
        state.evidence[0]["summary"] += "Updated author evidence."
    elif change == "context":
        state.evidence.append(source(702))
    elif change == "decision":
        candidate["prDecisions"][0]["reason"] += "新判断。"
    elif change == "explicit_rejection":
        current["prAssessments"][0].pop("processingStatus")
    reused = state._reuse_completed_assessments(candidate, current)
    assert reused == ([sources[0]["id"]] if change is None else [])
    assert current["approved"] == (change is None)


def test_rejected_gap_is_removed_without_rewriting_good_prs(monkeypatch):
    sources = [source(701)]
    candidate = draft(sources)
    candidate["gaps"] = [
        {
            "id": "gap-1",
            "status": "待验证假设",
            "title": "不充分问题",
            "observation": "观察",
            "question": "问题",
            "validation": "验证",
            "sourceIds": [sources[0]["id"]],
        }
    ]
    checked = review(sources)
    checked["approved"] = False
    checked["gapAssessments"] = [{"gapId": "gap-1", "verdict": "unsupported"}]
    state = workflow(sources)
    monkeypatch.setattr(
        query, "_write_batch", lambda *a, **kw: pytest.fail("No PR needs rewriting")
    )
    revised = state._revise(
        candidate,
        checked,
        [
            {
                "kind": "overstated_gap",
                "scope": "gaps",
                "claim": "不充分假设。",
                "reason": "来源不足以支持这个假设。",
                "sourceIds": [sources[0]["id"]],
            }
        ],
    )
    assert revised["prProgress"] == candidate["prProgress"]
    assert revised["gaps"] == []


def test_supplement_ranking_keeps_the_paper_of_an_unchanged_supported_gap(monkeypatch):
    sources = [source(701)]
    old_paper = {
        "id": "paper-old",
        "title": "KV cache study",
        "summary": "A measured cache study.",
        "publishedAt": "2026-11-20T03:00:00Z",
        "evidenceLevel": "arXiv abstract",
    }
    new_paper = {**old_paper, "id": "paper-new"}
    candidate = draft(sources)
    candidate["gaps"] = [
        {
            "id": "gap-1",
            "status": "待验证假设",
            "title": "更长上下文",
            "observation": "仅测量当前长度。",
            "question": "更长上下文是否仍成立？",
            "validation": "固定配置比较上下文长度。",
            "sourceIds": [old_paper["id"]],
        }
    ]
    state = workflow(sources)
    state.papers = [old_paper]
    monkeypatch.setattr(state, "_collect", lambda terms: None)
    monkeypatch.setattr(state, "_draft", lambda **kwargs: deepcopy(candidate))
    monkeypatch.setattr(
        query,
        "_synthesis_sources",
        lambda *args: [
            *sources,
            new_paper if state.rounds else old_paper,
        ],
    )
    monkeypatch.setattr(query, "_write_batch", lambda *args, **kwargs: draft(sources))

    def collect(terms, reason=None):
        if reason is not None:
            state.papers.append(new_paper)
            state.rounds.append({"addedSourceIds": [new_paper["id"]]})

    monkeypatch.setattr(state, "_collect", collect)
    monkeypatch.setattr(query, "plan_supplement", lambda *args: ["cache reuse"])
    reviews = []

    def check(current):
        checked = review(sources, rejected=[sources[0]["id"]] if not reviews else [])
        checked["gapAssessments"] = [
            {
                "gapId": "gap-1",
                "verdict": "supported",
                "sourceIds": [old_paper["id"]],
            }
        ]
        if not reviews:
            checked["issues"] = [
                {
                    "kind": "missing_evidence",
                    "claim": "核对配置。",
                    "reason": "补充同配置证据。",
                    "sourceIds": [sources[0]["id"]],
                }
            ]
        else:
            assert {row["id"] for row in state.evidence} == {
                sources[0]["id"],
                old_paper["id"],
                new_paper["id"],
            }
            verification.validate_citations(current, query._evidence_excerpts(state.evidence))
        reviews.append(current)
        return checked

    monkeypatch.setattr(state, "_review", check)
    result = state.run(["KV cache"])
    assert len(reviews) == 2
    assert result["gaps"][0]["sourceIds"] == [old_paper["id"]]


def test_model_approval_cannot_turn_a_program_placeholder_into_a_summary(monkeypatch):
    sources = [source(701)]
    candidate = draft(sources)
    candidate["prProgress"][0]["effects_and_limits"] = query.PR_FIELD_FALLBACKS[
        "effects_and_limits"
    ]
    state = workflow(sources)
    monkeypatch.setattr(query, "review_candidate", lambda *args: review(sources))
    checked = state._review(candidate)
    assert checked["approved"] is False
    assert checked["prAssessments"][0]["verdict"] == "needs_evidence"
    assert checked["issues"][-1]["kind"] == "unsupported_claim"
    assert checked["issues"][-1]["sourceIds"] == [sources[0]["id"]]


def test_valid_separate_prose_is_not_discarded_when_decision_fields_are_empty():
    sources = [source(701)]
    candidate = query.Synthesis(
        prDecisions=[
            {"sourceId": sources[0]["id"], "relevance": "direct", "reason": "直接改变缓存路径。"}
        ],
        prProgress=[prose(sources[0]["id"])],
    ).model_dump()
    result = query._normalize_batch(candidate, sources, [])
    assert result["prProgress"] == [prose(sources[0]["id"])]
    assert [row["code"] for row in result["_localRepairs"]] == ["pr_prose_recovered"] * 3
    verification.validate_citations(result, sources)


def test_separate_prose_still_requires_a_matching_source_and_supported_numbers():
    sources = [source(701)]
    candidate = query.Synthesis(
        prDecisions=[{"sourceId": sources[0]["id"], "relevance": "direct", "reason": "缓存路径。"}],
        prProgress=[prose("pr-vllm-702")],
    ).model_dump()
    with pytest.raises(verification.CitationError, match="actual source"):
        query._normalize_batch(candidate, sources, [])
    candidate["prProgress"] = [prose(sources[0]["id"], "时延为99 ms。")]
    result = query._normalize_batch(candidate, sources, [])
    assert (
        result["prProgress"][0]["effects_and_limits"]
        == query.PR_FIELD_FALLBACKS["effects_and_limits"]
    )


def test_publication_counts_no_placeholder_even_if_given_a_bad_approval():
    sources = [source(701)]
    candidate = draft(sources)
    candidate["prProgress"][0]["effects_and_limits"] = query.PR_FIELD_FALLBACKS[
        "effects_and_limits"
    ]
    state = workflow(sources)
    result = state._publish_supported(candidate, review(sources))
    assert result["prProgress"] == []
    assert result["pendingPRIds"] == [sources[0]["id"]]
    assert state.review_status == "needs_review"


def test_revision_review_checks_only_changed_or_previously_rejected_prs(monkeypatch):
    sources = [source(701), source(702)]
    old = draft(sources)
    state = workflow(sources)
    state.last_reviewed = (
        deepcopy(old),
        review(sources, rejected=[sources[1]["id"]]),
        deepcopy(sources),
    )
    candidate = deepcopy(old)
    candidate["prProgress"][1]["optimization"] = "复用元数据并保留传输契约。"
    inspected = []

    def check(_query, part, *_args):
        inspected.extend(row["sourceId"] for row in part["prDecisions"])
        return review([sources[1]])

    monkeypatch.setattr(query, "review_candidate", check)
    result = state._review(candidate)
    assert inspected == [sources[1]["id"]]
    assert result["approved"]
    assert {row["sourceId"] for row in result["prAssessments"]} == {row["id"] for row in sources}
    assert state.checks[-1]["reusedPRIds"] == [sources[0]["id"]]


def test_changed_context_requires_fresh_review_of_all_prs(monkeypatch):
    sources = [source(701), source(702)]
    candidate = draft(sources)
    state = workflow(sources)
    state.last_reviewed = deepcopy(candidate), review(sources), deepcopy(sources)
    state.evidence.append(source(703))
    inspected = []

    def check(_query, part, *_args):
        inspected.extend(row["sourceId"] for row in part["prDecisions"])
        return review(sources)

    monkeypatch.setattr(query, "review_candidate", check)
    state._review(candidate)
    assert inspected == [row["id"] for row in sources]
    assert state.checks[-1]["reusedPRIds"] == []


@pytest.mark.parametrize("issue_scope", ["pr", "gaps"])
def test_fresh_objection_revokes_only_the_signature_it_actually_reviews(monkeypatch, issue_scope):
    sources = [source(701), source(702)]
    candidate = draft(sources)
    state = workflow(sources)
    state.last_reviewed = (
        deepcopy(candidate),
        review(sources, rejected=[sources[1]["id"]]),
        deepcopy(sources),
    )

    def check(*args):
        checked = review([sources[1]])
        checked["approved"] = False
        checked["issues"] = [
            {
                "kind": "unsupported_claim",
                "claim": "PR701的优化陈述。",
                "reason": "本轮核查发现该陈述缺少来源支撑。",
                "sourceIds": [sources[0]["id"]],
                "scope": issue_scope,
            }
        ]
        return checked

    monkeypatch.setattr(query, "review_candidate", check)
    checked = state._review(candidate)
    assert checked["prAssessments"][-1]["verdict"] == (
        "needs_evidence" if issue_scope == "pr" else "supported"
    )
    assert state.checks[-1]["reusedPRIds"] == ([] if issue_scope == "pr" else [sources[0]["id"]])
    result = state._publish_supported(candidate, checked)
    assert {row["sourceId"] for row in result["prProgress"]} == (
        {sources[1]["id"]} if issue_scope == "pr" else {row["id"] for row in sources}
    )
    assert result["pendingPRIds"] == ([sources[0]["id"]] if issue_scope == "pr" else [])


@pytest.mark.parametrize("last_pass", [True, False])
def test_pr_repair_gets_at_most_two_targeted_revisions(monkeypatch, last_pass):
    sources = [source(701)]
    candidate = draft(sources)
    state = workflow(sources)
    monkeypatch.setattr(state, "_collect", lambda terms: None)
    monkeypatch.setattr(state, "_draft", lambda **kwargs: deepcopy(candidate))
    monkeypatch.setattr(query, "_synthesis_sources", lambda *args: sources)
    revisions, reviews = [], []

    def revise(current, _checked, _issues, *, repair_fields=True):
        assert repair_fields is False
        revisions.append(True)
        return current

    def check(current):
        approved = last_pass and len(reviews) == 2
        reviews.append(True)
        return review(sources, rejected=[] if approved else [sources[0]["id"]])

    monkeypatch.setattr(state, "_revise", revise)
    monkeypatch.setattr(state, "_review", check)
    state.run(["KV cache"])
    assert len(revisions) == state.revision_rounds == 2
    assert len(reviews) == 3
