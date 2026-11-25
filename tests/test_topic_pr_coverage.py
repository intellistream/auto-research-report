"""Check complete per-PR screening across batches and ID retention on revision."""

import html
import json
from datetime import datetime, timezone

import httpx
import pytest

from sage_vllm_daily.agents.harness import BudgetExceeded, LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import query, verification

pytestmark = pytest.mark.usefixtures("legacy_topic_pipeline")


def pr_sources(repository, count=8):
    return [
        {
            "id": f"pr-{repository.rsplit('/', 1)[1]}-{number}",
            "workId": f"github:{repository}#{number}",
            "repository": repository,
            "number": number,
            "title": f"KV cache metadata change {number}",
            "url": f"https://github.com/{repository}/pull/{number}",
            "summary": "The change directly adapts KV cache capture buffers. No measurement is supplied.",
            "evidenceLevel": "PR author description",
            "state": "open",
            "event": "updated",
            "eventAt": "2026-11-21T17:00:00Z",
            "createdAt": "2026-11-21T17:00:00Z",
        }
        for number in range(1, count + 1)
    ]


def test_explicit_successor_groups_only_the_old_pr_in_the_same_repository():
    old, continuation = pr_sources("vllm-project/vllm", 2)
    unrelated = pr_sources("vllm-project/vllm-ascend", 1)[0]
    continuation["title"] = "Updated cache change (supersedes #1)"
    sources = [old, continuation, unrelated]
    draft = {
        "prDecisions": [
            {"sourceId": row["id"], "relevance": "direct", "reason": "缓冲区改动"}
            for row in sources
        ],
        "prProgress": [{"sourceId": row["id"]} for row in sources],
    }
    query._group_superseded_prs(draft, sources)
    assert [row["relevance"] for row in draft["prDecisions"]] == ["related", "direct", "direct"]
    assert "#2" in draft["prDecisions"][0]["reason"]
    assert [row["sourceId"] for row in draft["prProgress"]] == [continuation["id"], unrelated["id"]]


def decision(source_id, relevance="direct"):
    result = {"sourceId": source_id, "relevance": relevance, "reason": "根据实际路径改动判断。"}
    if relevance == "direct":
        result.update(
            problem="旧缓存元数据与捕获缓冲交接需要保持一致。",
            optimization="调整缓存捕获缓冲的交接路径。",
            effects_and_limits="本次摘录未见配对性能测试数据，性能收益仍待验证。",
        )
    return result


def user_payload(request):
    content = json.loads(request.content)["messages"][1]["content"]
    decoded = html.unescape(html.unescape(content))
    return json.JSONDecoder().raw_decode(decoded[decoded.index("{") :])[0]


@pytest.mark.parametrize("failure_mode", ["omit_once", "omit_batch", "omit_all"])
def test_all_fetched_prs_receive_explicit_classification_or_pending_status(
    monkeypatch, failure_mode
):
    sources = [source for repo in query.REPOSITORIES for source in pr_sources(repo)]
    seen_batches, writes, reviews = [], [], []
    monkeypatch.setattr(
        query,
        "_search_papers",
        lambda *args: (
            [],
            {"source": "arXiv", "status": "unavailable", "returned": 0, "note": "fixture"},
        ),
    )

    def prs(client, repository, *args):
        rows = [source for source in sources if source["repository"] == repository]
        return rows, {
            "source": "GitHub",
            "repository": repository,
            "status": "complete",
            "returned": len(rows),
            "note": "fixture",
        }

    monkeypatch.setattr(query, "_search_prs", prs)

    def respond(request):
        system = json.loads(request.content)["messages"][0]["content"]
        payload = user_payload(request)
        if verification.REVIEW_PROMPT in system:
            reviews.append(payload)
            output = {
                "approved": True,
                "issues": [],
                "supplementQueries": [],
                "gapAssessments": [],
                "prAssessments": [
                    {
                        "sourceId": row["sourceId"],
                        "verdict": "supported",
                        "relevanceSupported": True,
                        "reason": "相关性与三段均依据对应来源。",
                        "sourceIds": [row["sourceId"]],
                    }
                    for row in payload["candidate"]["prDecisions"]
                ],
            }
        else:
            expected = payload["expectedPRIds"]
            writes.append(expected)
            if expected not in seen_batches:
                seen_batches.append(expected)
            rows = []
            for source_id in expected:
                number = int(source_id.rsplit("-", 1)[1])
                rows.append(
                    decision(source_id, {1: "excluded", 2: "related"}.get(number, "direct"))
                )
            omit = (
                failure_mode == "omit_all"
                or failure_mode == "omit_batch"
                and expected == seen_batches[0]
                or failure_mode == "omit_once"
                and len(writes) == 1
            )
            output = {"prDecisions": rows[:-1] if omit else rows, "gaps": []}
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(output)}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 100},
            },
        )

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture"),
        transport=httpx.MockTransport(respond),
        api_key="fixture-key",
    ) as model:
        report = query.run_query(
            "KV cache",
            github_token="",
            model=model,
            now=datetime(2026, 11, 22, tzinfo=timezone.utc),
            transport=httpx.MockTransport(lambda request: pytest.fail("Unexpected network call")),
        )
    expected_ids = {source["id"] for source in sources}
    assert {source_id for batch in seen_batches for source_id in batch} == expected_ids
    assert all(len(batch) <= query.PR_BATCH_SIZE for batch in writes)
    assert {row["sourceId"] for row in report["prProgress"]} == expected_ids
    coverage = report["prCoverage"]
    assert coverage["fetched"] == 16
    if failure_mode == "omit_once":
        assert coverage == {
            "fetched": 16,
            "screened": 16,
            "direct": 12,
            "related": 2,
            "excluded": 2,
            "pending": 0,
            "summarized": 12,
        }
        assert report["review"]["status"] == "approved"
        direct_ids = {
            row["sourceId"] for row in report["prProgress"] if row["relevance"] == "direct"
        }
        assert len(reviews) == coverage["direct"] == 12
        assert all(
            len(review["requiredPRIds"]) <= verification.PR_REVIEW_BATCH_SIZE for review in reviews
        )
        assert {
            source_id for review in reviews for source_id in review["requiredPRIds"]
        } == direct_ids
        assessments = report["review"]["prAssessments"]
        assert {row["sourceId"] for row in assessments} == expected_ids
        assert all(row["verdict"] == "supported" for row in assessments)
    elif failure_mode == "omit_all":
        assert coverage["pending"] == 16 and coverage["screened"] == coverage["summarized"] == 0
        assert not reviews
    else:
        assert coverage["pending"] == query.PR_BATCH_SIZE
        assert report["review"]["status"] == "needs_review"
        assert coverage["summarized"] == coverage["direct"] > 0
    for row in report["prProgress"]:
        assert row["relevanceReason"]
        if row["relevance"] == "direct" and row["status"] == "reviewed":
            assert all(row[field] for field in verification.PROSE_FIELDS)


def test_revision_cannot_discard_previously_direct_pr_ids():
    sources = pr_sources(query.REPOSITORIES[0], count=3)
    prior = query.Synthesis().model_dump()
    prior["prDecisions"] = [decision(source["id"]) for source in sources]
    prior["prProgress"] = [decision(source["id"]) for source in sources]
    requested = []

    def respond(request):
        payload = user_payload(request)
        requested.extend(payload["requiredDirectIds"])
        output = {
            "prDecisions": [decision(source["id"], "excluded") for source in sources],
            "gaps": [],
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(output)}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 100},
            },
        )

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture"),
        transport=httpx.MockTransport(respond),
        api_key="fixture-key",
    ) as model:
        with pytest.raises(query.PRBatchFailure) as caught:
            query._synthesize(
                "KV cache",
                {"searchTerms": ["KV cache"]},
                sources,
                model,
                verification.Deadline(),
                previous=prior,
            )
    assert set(requested) == {source["id"] for source in sources}
    assert {row["sourceId"] for row in caught.value.decisions} == set(requested)
    assert all(row["relevance"] == "direct" for row in caught.value.decisions)


def test_unbound_numeric_field_preserves_six_classifications_and_other_prose():
    sources = pr_sources(query.REPOSITORIES[0], count=6)
    rows = [decision(source["id"]) for source in sources]
    rows[-1]["effects_and_limits"] = "时延降低至1 ms，收益稳定。"
    draft = query.Synthesis(prDecisions=rows).model_dump()
    normalized = query._normalize_batch(draft, sources, [])
    assert len(normalized["prDecisions"]) == len(normalized["prProgress"]) == 6
    assert normalized["_localRepairs"] == [
        {
            "stage": "synthesizing",
            "code": "numeric_claim_unbound",
            "sourceId": sources[-1]["id"],
            "field": "effects_and_limits",
        }
    ]
    assert normalized["prProgress"][0]["effects_and_limits"] == rows[0]["effects_and_limits"]
    assert "1 ms" not in normalized["prProgress"][-1]["effects_and_limits"]
    verification.validate_citations(normalized, sources)


def test_individually_signed_prs_survive_a_rejected_neighbor_and_prune_bibliography():
    sources = pr_sources(query.REPOSITORIES[0], count=3)
    candidate = query.Synthesis(
        prDecisions=[decision(source["id"]) for source in sources]
    ).model_dump()
    query._normalize_batch(candidate, sources, [])
    candidate["references"] = [
        {key: source[key] for key in ("id", "title", "url")} for source in sources
    ]
    now = datetime(2026, 11, 22, tzinfo=timezone.utc)
    workflow = query._ResearchWorkflow(
        "KV cache",
        object(),
        None,
        start=now,
        end=now,
        repositories=query.REPOSITORIES,
        token="",
        deadline=verification.Deadline(),
        progress=None,
    )
    workflow.evidence = workflow.pull_requests = sources
    workflow.pr_decisions = candidate["prDecisions"]
    review = {
        "approved": False,
        "gapAssessments": [],
        "prAssessments": [
            {
                "sourceId": source["id"],
                "verdict": "unsupported" if index == 1 else "supported",
                "relevanceSupported": True,
                "reason": "逐项核对对应来源。",
                "sourceIds": [source["id"]],
            }
            for index, source in enumerate(sources)
        ],
    }
    published = workflow._publish_supported(candidate, review)
    signed_ids = {sources[0]["id"], sources[2]["id"]}
    assert {row["sourceId"] for row in published["prProgress"]} == signed_ids
    assert {row["id"] for row in published["references"]} == signed_ids
    assert published["pendingPRIds"] == [sources[1]["id"]]
    assert len(workflow.pr_decisions) == 3
    assert workflow.review_status == "needs_review"
    assert workflow.stop_reason == "partial_review"
    verification.validate_citations(published, sources)


def test_timed_out_review_batch_keeps_neighbor_signatures_and_bounded_context(monkeypatch):
    sources = pr_sources(query.REPOSITORIES[0], count=14)
    candidate = query.Synthesis().model_dump()
    candidate["prDecisions"] = [
        {
            key: value
            for key, value in decision(source["id"]).items()
            if key in ("sourceId", "relevance", "reason")
        }
        for source in sources
    ]
    candidate["prDecisions"][0]["reason"] = "同仓 #10 声明了后续取代关系，需要核对。"
    candidate["prProgress"] = [
        {
            key: value
            for key, value in decision(source["id"]).items()
            if key in ("sourceId", *verification.PROSE_FIELDS)
        }
        for source in sources
    ]
    calls = []

    def review(role, system, payload, schema, budget, **kwargs):
        decoded = html.unescape(html.unescape(payload))
        scoped = json.JSONDecoder().raw_decode(decoded[decoded.index("{") :])[0]
        calls.append(scoped)
        assert budget.max_seconds <= 30
        assert len(scoped["requiredPRIds"]) <= verification.PR_REVIEW_BATCH_SIZE
        if scoped["requiredPRIds"] == [sources[0]["id"]]:
            assert sources[9]["id"] in {row["id"] for row in scoped["evidence"]}
            assert sources[9]["id"] not in scoped["requiredPRIds"]
            raise BudgetExceeded("seconds", budget.used)
        return schema(
            approved=True,
            issues=[],
            supplementQueries=[],
            gapAssessments=[],
            prAssessments=[
                {
                    "sourceId": source_id,
                    "verdict": "supported",
                    "relevanceSupported": True,
                    "reason": "对应来源支持本条三段。",
                    "sourceIds": [source_id],
                }
                for source_id in scoped["requiredPRIds"]
            ],
        )

    monkeypatch.setattr(verification, "run_structured", review)
    result = verification.review_candidate(
        "KV cache",
        candidate,
        {},
        sources,
        object(),
        verification.Deadline(),
    )
    assert len(calls) == len(sources)
    assert not result["approved"] and result["supplementQueries"] == []
    assert [batch["status"] for batch in result["_reviewBatches"]] == [
        "pending",
        *["complete"] * (len(sources) - 1),
    ]
    signed = {row["sourceId"] for row in result["prAssessments"] if row["verdict"] == "supported"}
    assert signed == {row["id"] for row in sources[1:]}
    pending = [row for row in result["prAssessments"] if row["verdict"] == "needs_evidence"]
    assert len(pending) == 1 and all(row["relevanceSupported"] is None for row in pending)
    assert result["_diagnostics"][0]["code"] == "step_timeout"
