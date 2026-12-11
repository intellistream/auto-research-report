"""Joint P2A/P2B replays; all retrieval and model transports are offline."""

import json
from copy import deepcopy

import httpx
import pytest
import test_topic_research_synthesis as fixture
from test_topic_query_plan import atom, public_pr
from test_topic_research_quality import research_report

from sage_vllm_daily.agents.harness import Budget, LLMClient
from sage_vllm_daily.config import ModelConfig, ResearchStagePolicy
from sage_vllm_daily.topics import evidence_reading, query, research_synthesis
from sage_vllm_daily.topics.model_budget import CountedModel, ModelAttemptLimit
from sage_vllm_daily.topics.quality import apply_research_quality
from sage_vllm_daily.topics.verification import Deadline


@pytest.mark.parametrize(
    "reason", ["result_limit", "page_limit", "filtered_candidates", "irrelevant_candidates"]
)
@pytest.mark.parametrize("nested", [False, True])
def test_sampling_and_relevance_filtering_preserve_complete_evidence(reason, nested):
    report = research_report()
    receipt = {"status": "limited", "reasonCode": reason}
    if nested:
        receipt = {"status": "limited", "queries": [receipt]}
    report["coverage"]["sources"] = [receipt]
    original = deepcopy(report["sections"])
    apply_research_quality(report)
    assert report["quality"]["status"] == "sufficient"
    assert "source_limited" not in report["quality"]["reasonCodes"]
    assert report["quality"]["coverageWarnings"]
    assert report["sections"] == original


@pytest.mark.parametrize(
    "fault",
    [
        "child_failure",
        "parent_failure",
        "unknown_parent",
        "unknown_child",
        "deadline",
        "http_budget",
        "no_papers",
        "unread",
        "empty_body",
        "bad_citation",
        "local_claims",
    ],
)
def test_sampling_never_masks_missing_evidence_or_real_failures(fault):
    report = research_report()
    receipt = {
        "status": "limited",
        "reasonCode": "page_limit",
        "queries": [{"status": "limited", "reasonCode": "filtered_candidates"}],
    }
    report["coverage"]["sources"] = [receipt]
    if fault == "child_failure":
        receipt["queries"].append({"status": "failed", "reasonCode": "source_failure"})
    elif fault in {"parent_failure", "unknown_parent"}:
        receipt["reasonCode"] = "source_failure" if fault == "parent_failure" else "unknown_cause"
    elif fault in {"unknown_child", "deadline", "http_budget"}:
        receipt["queries"].append(
            {
                "status": "limited" if fault == "unknown_child" else "budget_exhausted",
                "reasonCode": "unknown_cause" if fault == "unknown_child" else fault,
            }
        )
    elif fault == "no_papers":
        report["papers"] = []
    elif fault == "unread":
        report["papers"][0].update(readStatus="skipped", excerpts=[])
    elif fault == "empty_body":
        report.update(abstract="", sections=[])
    elif fault == "bad_citation":
        report["sections"][0]["sourceIds"] = ["forged"]
    else:
        report["needsReview"] = [{"path": "abstract", "reasonCode": "unsupported_claim"}]
    apply_research_quality(report)
    assert report["quality"]["status"] != "sufficient"
    assert report["review"]["status"] != "approved"


@pytest.mark.parametrize("limit", [10, 24, 32, 64])
def test_workflow_receipt_uses_the_actual_wrapped_model_limit(limit):
    with LLMClient(
        ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda request: pytest.fail("Unexpected model call")),
    ) as client:
        model = CountedModel(client, Deadline(600), max_attempts=limit)
        workflow = query._ResearchWorkflow(
            fixture.PUBLIC_QUERY,
            model,
            None,
            start=fixture.NOW,
            end=fixture.NOW,
            repositories=(),
            token="",
            deadline=Deadline(600),
            progress=None,
        )
        assert workflow.model.max_attempts == limit
        assert workflow.receipts()["researchProcess"]["maxModelAttempts"] == limit


@pytest.mark.parametrize("with_model", [False, True])
def test_default_and_unwrapped_receipts_keep_the_legacy_limit(with_model):
    with LLMClient(
        ModelConfig(base_url="https://fixture.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda request: pytest.fail("Unexpected model call")),
    ) as client:
        workflow = query._ResearchWorkflow(
            fixture.PUBLIC_QUERY,
            client if with_model else None,
            None,
            start=fixture.NOW,
            end=fixture.NOW,
            repositories=(),
            token="",
            deadline=Deadline(600),
            progress=None,
        )
        assert workflow.receipts()["researchProcess"]["maxModelAttempts"] == 10


@pytest.mark.parametrize("limit", [None, 10, 24, 32, 64])
def test_reading_repairs_leave_both_synthesis_and_review_reserves(limit):
    calls = []

    def respond(request):
        wire = json.loads(request.content)
        if (
            not wire["messages"]
            or evidence_reading.READING_PROMPT not in wire["messages"][0]["content"]
        ):
            calls.append("other")
            return fixture.response({})
        _, payload = fixture.unpack(request)
        calls.append([row["sourceId"] for row in payload["sources"]])
        rows = [_span_reading(row) for row in payload["sources"]]
        if len(rows) == 3:
            return fixture.response({"not_readings": []})
        return fixture.response({"readings": rows})

    policy = ResearchStagePolicy(max_attempts=limit) if limit else None
    with LLMClient(
        ModelConfig.for_report("opencode-go"),
        research_stage_policy=policy,
        api_key="fixture",
        transport=httpx.MockTransport(respond),
    ) as client:
        model = CountedModel(client, Deadline(600))
        for _ in range(model.max_attempts - 6):
            model.complete("research", [], Budget("topic-query-plan"))
        papers = [
            {"id": f"p{index}", "title": "Prefill decode", "summary": fixture.SUMMARY}
            for index in range(4)
        ]
        records = evidence_reading.read_evidence(papers, [], {}, model, Deadline(600))
        assert [row["readStatus"] for row in records] == ["read", "skipped", "skipped", "skipped"]
        assert records[-1]["reasonCode"] == "evidence_reading_downstream_reserved"
        assert len(model.attempts) == model.max_attempts - 4
        for card, role in [
            ("topic-research-synthesis", "research"),
            ("topic-research-local-repair", "research"),
            ("topic-research-review", "review"),
            ("topic-research-review", "review"),
        ]:
            model.complete(role, [], Budget(card))
        assert len(model.attempts) == len(calls) == model.max_attempts
        with pytest.raises(ModelAttemptLimit):
            model.complete("review", [], Budget("topic-research-review"))


def _span_reading(source):
    return {
        "sourceId": source["sourceId"],
        "contentHash": source["contentHash"],
        "spanIds": [
            span["spanId"]
            for span in source["spans"]
            if span.get("citable", True)
            and span["field"]
            == (
                "summary"
                if source.get("repository")
                or not any(item["field"] == "abstract" for item in source["spans"])
                else "abstract"
            )
        ][:4],
        "readDepth": "metadata_excerpt" if source.get("repository") else "abstract_only",
        "readStatus": "read",
        "relevance": "direct",
        "limitations": ["仅阅读给定摘要和作者描述。"],
    }


def test_full_offline_pagination_span_repair_chinese_synthesis_and_independent_review(monkeypatch):
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0)
    calls, pages = [], []
    fallback = fixture.model_responder(calls)
    good = "分离 prefill 与 decode 可降低相互干扰。"
    fixed = good + "在 A100 上，吞吐提升 20%。"
    source_text = (
        "Prefill processes prompt tokens. Decode reuses KV cache for generation. "
        "Separating prefill and decode reduces interference. On A100, throughput increases 20%."
    )

    def retrieve(request):
        if request.url.host == "api.github.com":
            page = 2 if request.url.params.get("sort") == "updated" else 1
            pages.append(("github", page))
            relevant = fixture.frozen_sources(request).json()["items"][0]
            unrelated = [
                {
                    **public_pr(),
                    "number": page * 1000 + index,
                    "title": "Unrelated housekeeping",
                    "body": "No mechanism change.",
                    "pull_request": {
                        "html_url": f"https://github.com/vllm-project/vllm/pull/{page * 1000 + index}"
                    },
                }
                for index in range(24)
            ]
            return httpx.Response(
                200,
                json={
                    "total_count": 701,
                    "incomplete_results": False,
                    "items": [relevant, *unrelated[:23]] if page == 1 else unrelated,
                },
            )
        assert request.url.host == "export.arxiv.org"
        offset = int(request.url.params["start"])
        background = "199101010000" in request.url.params["search_query"]
        pages.append(("background" if background else "arxiv", offset))
        unrelated = [
            (
                f"2611.{index + offset + 100:05d}",
                "Unrelated statistics",
                "Unrelated physics observation.",
                "2017-01-01T00:00:00Z" if background else "2026-11-21T17:00:00Z",
            )
            for index in range(24 if not offset else 1)
        ]
        if background:
            background_entry = (
                "1706.00100",
                "Prefill Decode for gravitational waves",
                "Gravitational wave observations.",
                "2017-01-01T00:00:00Z",
            )
            return httpx.Response(
                200,
                text=atom([background_entry]).text.replace('term="cs.DC"', 'term="astro-ph.HE"'),
            )
        entries = (
            [
                (
                    "2611.00001",
                    "Prefill Decode KV cache mechanisms",
                    source_text,
                    "2026-11-21T17:00:00Z",
                ),
                *unrelated[:23],
            ]
            if not offset
            else unrelated
        )
        return httpx.Response(
            200,
            text=atom(entries, total=25).text.replace(
                "<opensearch:startIndex>0", f"<opensearch:startIndex>{offset}"
            ),
        )

    def respond(request):
        wire, payload = fixture.unpack(request)
        system = wire["messages"][0]["content"]
        if evidence_reading.READING_PROMPT in system:
            calls.append(("span_read", payload))
            rows = [_span_reading(row) for row in payload["sources"]]
            if len([kind for kind, _ in calls if kind == "span_read"]) == 1:
                return fixture.response({"not_readings": []})
            return fixture.response({"readings": rows})
        if research_synthesis.LOCAL_REPAIR_PROMPT in system:
            calls.append(("local_repair", payload))
            assert payload["bindingWarnings"][0]["path"] == "sections.0.paragraphs.0"
            return fixture.response(
                {"repairs": [{"path": "sections.0.paragraphs.0", "text": fixed}]}
            )
        if research_synthesis.SYNTHESIS_PROMPT in system:
            calls.append(("synthesis", payload))
            output = fixture.body(payload["queryPlan"])
            output["abstract"] = good
            output["sections"][0]["paragraphs"] = [good + "在 A100 上，吞吐提升 80%。"]
            output["sections"][1]["paragraphs"] = ["来源仅限摘要和作者描述，跨硬件适用性仍需验证。"]
            return fixture.response(output)
        wire["model"] = "fixture-model"
        return fallback(httpx.Request(request.method, request.url, json=wire))

    with LLMClient(
        ModelConfig.for_report("opencode-go"),
        research_stage_policy=ResearchStagePolicy(max_attempts=32),
        api_key="fixture",
        transport=httpx.MockTransport(respond),
    ) as model:
        report = query.run_query(
            fixture.PUBLIC_QUERY,
            days=7,
            repositories=("vllm-project/vllm",),
            github_token="",
            now=fixture.NOW,
            model=model,
            transport=httpx.MockTransport(retrieve),
        )
    reasons = {
        row["reasonCode"]
        for source in report["coverage"]["sources"]
        for row in source.get("queries", [])
    }
    assert {"page_limit", "filtered_candidates", "irrelevant_candidates"} <= reasons
    assert ("github", 2) in pages and ("arxiv", 24) in pages
    assert [kind for kind, _ in calls].count("span_read") == 3
    assert [kind for kind, _ in calls].count("local_repair") == 1
    assert [kind for kind, _ in calls].count("research_review") == 1
    assert report["quality"]["status"] == "sufficient"
    assert report["review"]["status"] == "approved"
    assert report["researchProcess"]["maxModelAttempts"] == 32
    assert report["researchProcess"]["model_attempts"] == len(calls)
    assert report["sections"][0]["paragraphs"] == [fixed]
    assert not report.get("needsReview")
    assert "80%" not in json.dumps(report["sections"], ensure_ascii=False)
    assert all(row["readStatus"] == "read" for row in report["evidenceReadings"])
    assert evidence_reading.validate_excerpt_bindings(
        report["evidenceReadings"], report["papers"], report["pullRequests"]
    )
