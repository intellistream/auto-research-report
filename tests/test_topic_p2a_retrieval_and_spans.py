"""P2A offline regressions: bounded recall, coverage and program-owned citations."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import test_topic_research_synthesis as fixture
from test_topic_query_plan import atom, public_pr

from sage_vllm_daily.agents.harness import HarnessError, LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import evidence_reading as reader
from sage_vllm_daily.topics import query, query_plan, verification
from sage_vllm_daily.topics.model_budget import CountedModel
from sage_vllm_daily.topics.verification import Deadline

NOW = datetime(2026, 11, 22, 1, tzinfo=timezone.utc)
START = NOW - timedelta(days=7)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0)


def pr(number, **updates):
    row = public_pr()
    row.update(number=number, title="Unrelated housekeeping", body="No mechanism change.")
    row["pull_request"] = {"html_url": f"https://github.com/vllm-project/vllm/pull/{number}"}
    return {**row, **updates}


def test_second_github_page_recalls_noncontinuous_mechanism_and_counts_funnel():
    calls = []
    first = [pr(i) for i in range(1, 25)]
    relevant = pr(25, title="Transfer KV state asynchronously", body="KV cache transfer works.")
    second = [
        relevant,
        deepcopy(relevant),
        pr(26, updated_at="2020-01-01T00:00:00Z"),
        pr(27, repository_url="https://api.github.com/repos/private/private"),
    ]

    def respond(request):
        page = 2 if request.url.params.get("sort") == "updated" else 1
        calls.append(page)
        return httpx.Response(
            200,
            json={
                "total_count": 28,
                "incomplete_results": False,
                "items": first if page == 1 else second,
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        rows, coverage = query._search_prs(
            client,
            "vllm-project/vllm",
            ["KV cache transfer"],
            START,
            NOW,
            "",
            Deadline(),
            budget=query.RetrievalBudget(),
        )
    assert [row["number"] for row in rows] == [25]
    assert calls == [1, 2]
    receipt = coverage["queries"][0]
    expected = {
        "upstreamTotal": 28,
        "pageFetched": 2,
        "fetched": 28,
        "identityRejected": 1,
        "dateRejected": 1,
        "phraseRejected": 24,
        "domainRejected": 0,
        "deduplicated": 1,
        "selected": 1,
        "selectionLimitRejected": 0,
    }
    assert {key: receipt[key] for key in expected} == expected
    assert receipt["reasonCode"] == "filtered_candidates"


@pytest.mark.parametrize("http_limit,expected_pages", [(1, 1), (12, 2)])
def test_pagination_never_exceeds_two_pages_or_global_http_budget(http_limit, expected_pages):
    calls = []

    def respond(request):
        calls.append(request)
        page = 2 if request.url.params.get("sort") == "updated" else 1
        return httpx.Response(
            200,
            json={
                "total_count": 701,
                "incomplete_results": False,
                "items": [pr(i + page * 24, title="KV cache") for i in range(24)],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        budget = query.RetrievalBudget(max_http=http_limit)
        rows, coverage = query._search_prs(
            client,
            "vllm-project/vllm",
            ["KV cache"],
            START,
            NOW,
            "",
            budget=budget,
        )
    assert len(calls) == budget.http == expected_pages
    assert len(rows) == 24  # Keep completed pages when the next page has no budget.
    assert coverage["queries"][0]["reasonCode"] == (
        "http_budget" if http_limit == 1 else "page_limit"
    )
    assert coverage["queries"][0]["selected"] == 24
    assert coverage["queries"][0]["selectionLimitRejected"] == (expected_pages - 1) * 24


def test_arxiv_paginates_and_separates_domain_date_and_phrase_rejections():
    calls = []
    plan = query_plan.build_query_plan("ACL Graph")
    entries = [
        (f"2611.{i:05d}", "Unrelated statistics", "No relevant mechanism.", "2026-11-21T17:00:00Z")
        for i in range(24)
    ]
    second = [
        (
            "2611.00101",
            "Graph capture for LLM inference",
            "Graph capture works.",
            "2026-11-21T17:00:00Z",
        ),
        (
            "2611.00102",
            "Graph capture",
            "Graph capture for gravitational waves.",
            "2026-11-21T17:00:00Z",
        ),
        ("2611.00103", "ACL Graph", "ACL Graph inference.", "2017-01-01T00:00:00Z"),
    ]

    def respond(request):
        offset = int(request.url.params["start"])
        calls.append(offset)
        response = atom(entries if offset == 0 else second, total=27)
        text = response.text.replace("<opensearch:startIndex>0", f"<opensearch:startIndex>{offset}")
        if offset:
            text = text.replace('<category term="cs.DC"/>', '<category term="astro-ph.HE"/>', 2)
            # The first source has an explicit core systems phrase across category.
            text = text.replace(
                "Graph capture for LLM inference", "CUDA graph capture for LLM inference"
            )
        return httpx.Response(200, text=text)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        papers, coverage = query._search_papers(
            client,
            ["graph capture", "ACL Graph"],
            START,
            NOW,
            query_plan=plan,
        )
    assert [paper["id"] for paper in papers] == ["arxiv-2611.00101"]
    assert calls == [0, 24]
    receipt = coverage["queries"][0]
    assert {
        k: receipt[k]
        for k in ("pageFetched", "dateRejected", "phraseRejected", "domainRejected", "selected")
    } == {
        "pageFetched": 2,
        "dateRejected": 1,
        "phraseRejected": 24,
        "domainRejected": 1,
        "selected": 1,
    }


def test_long_search_terms_compile_to_safe_word_groups():
    github = query_plan.compile_github_query("vllm-project/vllm", ["KV cache transfer"], START, NOW)
    arxiv = query_plan.compile_arxiv_query([["KV cache transfer"]])
    assert '"KV" AND "cache" AND "transfer"' in github
    assert (
        "(ti:KV OR abs:KV) AND (ti:cache OR abs:cache) AND (ti:transfer OR abs:transfer)" in arxiv
    )
    assert not query._matches("graphical prefillers recache", ["graph prefill cache"])


def paper(
    identity="p1", text="前言🙂\n重复的原句。\n重复的原句。\nEnglish evidence supports KV transfer."
):
    return {
        "id": identity,
        "title": "Prefill decode disaggregation",
        "summary": text,
        "abstract": text,
        "publishedAt": "2026-11-21T17:00:00Z",
        "track": "recent",
    }


def test_background_only_is_not_recent_or_direct_question_coverage():
    plan = query_plan.build_query_plan("prefill decode")
    background = paper(text="An old generic systems survey.")
    background.update(
        track="background", relevance="background", publishedAt="2017-01-01T00:00:00Z"
    )
    missing = verification.assess_evidence([background], [], query_plan=plan)
    assert any("recent=0" in reason for reason in missing)
    assert any("direct=0" in reason for reason in missing)
    assert any("q1" in reason for reason in missing)
    assert any("q2" in reason for reason in missing)
    assert (
        verification.assess_evidence(
            [paper(text="Prefill and decode mechanisms.")], [], query_plan=plan
        )
        == []
    )


def test_recent_direct_hit_still_exposes_an_uncovered_mechanism_question():
    plan = query_plan.build_query_plan("prefill decode")
    prefill = {**paper(text="Prefill processing for LLM serving."), "title": "Prefill scheduling"}
    missing = verification.assess_evidence([prefill], [], query_plan=plan)
    assert len(missing) == 1 and "q2" in missing[0]
    specs = query_plan.build_coverage_queries(plan, missing)
    assert "decode" in specs[0].groups[0]


def test_paper_mechanism_words_across_title_and_abstract_are_recalled():
    plan = query_plan.build_query_plan("KV cache transfer")
    entries = [
        (
            "2611.00101",
            "Transfer of KV state",
            "An LLM cache is moved asynchronously.",
            "2026-11-21T17:00:00Z",
        )
    ]
    with httpx.Client(transport=httpx.MockTransport(lambda _: atom(entries))) as client:
        papers, _ = query._search_papers(client, ["KV cache transfer"], START, NOW, query_plan=plan)
    assert len(papers) == 1 and papers[0]["relevanceScore"] > 0


def test_failed_second_page_keeps_completed_page_and_explicit_stop_reason():
    def respond(request):
        if request.url.params.get("sort") == "updated":
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "total_count": 701,
                "incomplete_results": False,
                "items": [pr(i, title="KV cache") for i in range(1, 25)],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        rows, coverage = query._search_prs(
            client, "vllm-project/vllm", ["KV cache"], START, NOW, ""
        )
    receipt = coverage["queries"][0]
    assert len(rows) == 24 and receipt["pageFetched"] == 1
    assert receipt["reasonCode"] == receipt["stopReason"] == "source_failure"


def test_background_coverage_triggers_bounded_supplement_without_a_model():
    def respond(request):
        background = "199101010000" in request.url.params["search_query"]
        return atom(
            [
                (
                    "1706.00001",
                    "Prefill background",
                    "Prefill systems survey.",
                    "2017-01-01T00:00:00Z",
                )
            ]
            if background
            else []
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        workflow = query._ResearchWorkflow(
            "prefill decode",
            None,
            client,
            start=START,
            end=NOW,
            repositories=(),
            token="",
            deadline=Deadline(),
            progress=None,
        )
        workflow.run()
    assert len(workflow.rounds) == 2
    assert any("recent=0" in row["reason"] for row in workflow.rounds)
    assert workflow.papers[0]["track"] == "background"
    assert workflow.retrieval_budget.http <= workflow.retrieval_budget.max_http
    assert workflow.stop_reason == "supplement_limit"
    counts = workflow.receipts()["researchProcess"]["evidenceCoverage"]
    assert counts["papers"] == {"recent": 0, "background": 1, "direct": 0}
    assert counts["pullRequests"] == {"retrieved": 0, "direct": 0}


def selected_reading(source, spans):
    return {
        "sourceId": source["sourceId"],
        "contentHash": source["contentHash"],
        "spanIds": [spans[-1]["spanId"]],
        "readDepth": "abstract_only",
        "readStatus": "read",
        "relevance": "direct",
        "limitations": ["Abstract only."],
    }


def test_span_ids_resolve_unicode_newlines_and_repeated_sentence_exactly():
    papers = [paper()]
    captured = []

    def respond(request):
        _, payload = fixture.unpack(request)
        captured.extend(payload["sources"])
        source = payload["sources"][0]
        spans = [span for span in source["spans"] if span["field"] == "abstract"]
        repeated = [span for span in spans if "重复的原句。" in span["text"]]
        assert len(repeated) == 2
        return fixture.response(
            {
                "readings": [
                    selected_reading(source, [spans[0], repeated[1]])
                    | {
                        "spanIds": [spans[0]["spanId"], repeated[1]["spanId"]],
                    }
                ]
            }
        )

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture"),
        transport=httpx.MockTransport(respond),
        api_key="public-fixture-key",
    ) as model:
        records = reader.read_evidence(papers, [], {}, model, Deadline())
    assert records[0]["readStatus"] == "read"
    assert reader.validate_excerpt_bindings(records, papers) == records
    quotes = records[0]["excerpts"]
    assert quotes[0]["text"] == "前言🙂\n"
    assert quotes[1]["start"] == papers[0]["abstract"].rindex("重复的原句。")
    assert all(
        papers[0][quote["field"]][quote["start"] : quote["end"]] == quote["text"]
        for quote in quotes
    )
    assert "contentHash" not in records[0]  # Preserve the downstream EvidenceReading contract.
    assert reader.build_span_catalog([paper()]) == reader.build_span_catalog([paper()])
    assert (
        captured[0]["contentHash"]
        != reader.build_span_catalog([paper(text="Changed.")])[0]["contentHash"]
    )


@pytest.mark.parametrize(
    "fault,code",
    [
        ("unknown", "unknown_span_id"),
        ("cross_source", "span_source_mismatch"),
        ("hash", "content_hash_mismatch"),
        ("blank", "empty_quote"),
        ("title", "invalid_field"),
        ("legacy_quote", "quote_not_found_in_source"),
    ],
)
def test_bad_span_selection_never_discards_other_sources(fault, code):
    papers = [paper("p1"), paper("p2")]

    def respond(request):
        _, payload = fixture.unpack(request)
        sources = payload["sources"]
        rows = [
            selected_reading(s, [span for span in s["spans"] if span["field"] == "abstract"])
            for s in sources
        ]
        if fault == "unknown":
            rows[0]["spanIds"] = ["S999999"]
        elif fault == "cross_source":
            rows[0]["spanIds"] = rows[1]["spanIds"]
        elif fault == "hash":
            rows[0]["contentHash"] = "0" * 64
        elif fault == "blank":
            rows[0]["spanIds"] = []
        elif fault == "title":
            rows[0]["spanIds"] = [s["spanId"] for s in sources[0]["spans"] if s["field"] == "title"]
        else:
            rows[0] = fixture.reading(papers[0])
            rows[0]["excerpts"][0]["text"] = "Invented evidence."
        return fixture.response({"readings": rows})

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture"),
        transport=httpx.MockTransport(respond),
        api_key="public-fixture-key",
    ) as model:
        records = reader.read_evidence(papers, [], {}, model, Deadline())
    assert records[0]["readStatus"] == "failed" and records[0]["reasonCode"] == code
    assert records[1]["readStatus"] == "read"
    assert reader.validate_excerpt_bindings(records, papers) == records


@pytest.mark.parametrize("failure", ["bad_json", "truncated"])
def test_bad_batch_retries_each_failed_source_once_and_never_rereads_successes(failure):
    papers = [paper(f"p{i}") for i in range(6)]
    calls = []

    def respond(request):
        _, payload = fixture.unpack(request)
        ids = [s["id"] for s in payload["sources"]]
        calls.append(ids)
        if len(calls) == 2:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"content": '{"readings":['},
                            "finish_reason": "length" if failure == "truncated" else "stop",
                        }
                    ],
                    "usage": {"total_tokens": 100},
                },
            )
        return fixture.response(
            {
                "readings": [
                    selected_reading(
                        s, [span for span in s["spans"] if span["field"] == "abstract"]
                    )
                    for s in payload["sources"]
                ]
            }
        )

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture"),
        transport=httpx.MockTransport(respond),
        api_key="public-fixture-key",
    ) as model:
        records = reader.read_evidence(papers, [], {}, model, Deadline())
    assert all(row["readStatus"] == "read" for row in records)
    assert all(len(ids) <= 3 for ids in calls)
    successful_first = set(calls[0])
    assert all(not successful_first.intersection(ids) for ids in calls[1:])
    failed = calls[1]
    assert all(sum(identity in ids for ids in calls) == 2 for identity in failed)
    assert all(len(ids) == 1 for ids in calls[2:])


def test_unrepairable_batch_stops_after_one_single_source_retry(monkeypatch):
    calls = []

    def broken(*args, **kwargs):
        calls.append(args[4])
        raise HarnessError("Model output failed JSON or protocol validation")

    monkeypatch.setattr(reader, "run_structured", broken)
    records = reader.read_evidence([paper()], [], {}, object(), Deadline())
    assert len(calls) == 2 and calls[1].stage is calls[0]
    assert calls[1].stage.stage is calls[0].stage
    assert calls[0].max_seconds > 35 and calls[0].max_tokens > 18000
    assert records[0]["readStatus"] == "failed"


@pytest.mark.parametrize("limit", ["http", "expression"])
def test_saturated_initial_sources_reach_reading_draft_and_research_review(monkeypatch, limit):
    requests, calls = [], []
    model_reply = fixture.model_responder(calls)

    def respond_model(request):
        result = model_reply(request)
        if limit == "expression":
            # This cap admits only papers; cite the second actual paper instead
            # of the PR used by the shared research-body fixture.
            return httpx.Response(200, text=result.text.replace(fixture.PR_ID, "arxiv-2611.00002"))
        return result

    def saturated(request):
        requests.append(request)
        if request.url.host == "export.arxiv.org":
            offset = int(request.url.params["start"])
            background = "199101010000" in request.url.params["search_query"]
            date = "2017-06-01T00:00:00Z" if background else "2026-11-21T17:00:00Z"
            prefix = "1706" if background else "2611"
            rows = [
                (f"{prefix}.{i:05d}", "Prefill decode mechanisms", fixture.SUMMARY, date)
                for i in range(offset + 1, offset + 25)
            ]
            return httpx.Response(
                200,
                text=atom(rows, total=80).text.replace(
                    "<opensearch:startIndex>0", f"<opensearch:startIndex>{offset}"
                ),
            )
        repo = next(
            repo
            for repo in reversed(query_plan.REPOSITORIES)
            if f"repo:{repo}" in request.url.params["q"]
        )
        offset = (int(request.url.params["page"]) - 1) * 24
        rows = []
        for number in range(701 + offset, 725 + offset):
            row = public_pr()
            row.update(
                number=number,
                title="Prefill decode mechanisms",
                body=fixture.SUMMARY,
                repository_url=f"https://api.github.com/repos/{repo}",
                pull_request={"html_url": f"https://github.com/{repo}/pull/{number}"},
            )
            rows.append(row)
        return httpx.Response(
            200, json={"total_count": 80, "incomplete_results": False, "items": rows}
        )

    with (
        httpx.Client(transport=httpx.MockTransport(saturated)) as client,
        LLMClient(
            ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
            transport=httpx.MockTransport(respond_model),
            api_key="public-fixture-key",
        ) as model,
    ):
        workflow = query._ResearchWorkflow(
            "prefill decode",
            model,
            client,
            start=START,
            end=NOW,
            repositories=query_plan.REPOSITORIES,
            token="",
            deadline=Deadline(),
            progress=None,
        )
        if limit == "expression":
            workflow.retrieval_budget.max_expressions = 2
        draft_reached = False

        def draft():
            nonlocal draft_reached
            draft_reached = True
            return {"gaps": [], "prProgress": []}

        # Isolate retrieval from PR batching; reading and research use the real
        # counted client, span validation, synthesis and review implementations.
        monkeypatch.setattr(workflow, "_draft", draft)
        monkeypatch.setattr(workflow, "_review", lambda _: {"approved": True})
        monkeypatch.setattr(workflow, "_publish_supported", lambda candidate, _: candidate)
        workflow.run()
        process = workflow.receipts()["researchProcess"]

    assert draft_reached
    assert workflow.papers and any(stage == "read" for stage, _ in calls)
    assert any(stage == "synthesis" for stage, _ in calls)
    assert any(stage == "research_review" for stage, _ in calls)
    assert workflow.research_synthesis["status"] == "generated"
    assert len(requests) == workflow.retrieval_budget.http <= 20
    assert workflow.retrieval_budget.expressions <= workflow.retrieval_budget.max_expressions <= 16
    assert process["stopReason"] != "budget_exhausted"
    if limit == "http":
        first_pages = [
            request
            for request in requests
            if request.url.params.get("start", "0") == "0"
            and request.url.params.get("page", "1") == "1"
            and request.url.params.get("sort") != "updated"
        ]
        assert len(first_pages) == 8  # Two recent, two background, four PR expressions.
        assert requests[:8] == first_pages
        assert any("199101010000" in r.url.params.get("search_query", "") for r in first_pages)
        assert all(
            any(f"repo:{repo}" in r.url.params.get("q", "") for r in first_pages)
            for repo in query_plan.REPOSITORIES
        )
    assert any(
        r["reasonCode"] in {"http_budget", "expression_budget", "page_limit", "result_limit"}
        for r in process["searchReceipts"]
    )


@pytest.mark.parametrize("remaining", [0, 1, 2, 4, 5])
@pytest.mark.parametrize("failure", ["none", "bad_json", "truncated", "outer_schema"])
def test_reading_and_each_repair_preserve_downstream_calls(monkeypatch, remaining, failure):
    papers = [paper(f"p{i}") for i in range(6)]
    calls, budgets = [], []
    original = reader.run_structured

    def structured(*args, **kwargs):
        budgets.append(args[4])
        assert kwargs["max_retries"] == 0
        return original(*args, **kwargs)

    monkeypatch.setattr(reader, "run_structured", structured)

    def respond(request):
        _, payload = fixture.unpack(request)
        sources = payload["sources"]
        calls.append([source["id"] for source in sources])
        if len(calls) == 1 and failure != "none":
            if failure == "outer_schema":
                return fixture.response({"not_readings": []})
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"content": '{"readings":['},
                            "finish_reason": "length" if failure == "truncated" else "stop",
                        }
                    ],
                    "usage": {"total_tokens": 100},
                },
            )
        return fixture.response(
            {
                "readings": [
                    selected_reading(
                        source, [s for s in source["spans"] if s["field"] == "abstract"]
                    )
                    for source in sources
                ]
            }
        )

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture"),
        transport=httpx.MockTransport(respond),
        api_key="public-fixture-key",
    ) as raw:
        deadline = Deadline()
        model = CountedModel(raw, deadline)
        model.attempts = [{"stage": "prior"} for _ in range(10 - remaining)]
        records = reader.read_evidence(papers, [], {}, model, deadline)
        reserved = 4 if remaining >= 5 else 2
        assert len(calls) <= max(0, remaining - reserved)
        assert model.max_attempts - len(model.attempts) >= min(remaining, reserved)
        assert len(model.attempts) == 10 - remaining + len(calls)
        assert not model.blocked
    assert len(records) == 6
    if remaining != 4 or failure != "none":
        assert any(row["readStatus"] == "skipped" for row in records)
    assert all(
        row.get("reasonCode") == "evidence_reading_downstream_reserved"
        for row in records
        if row["readStatus"] == "skipped"
    )
    assert reader.validate_excerpt_bindings(records, papers) == records
    assert all(sum(source["id"] in ids for ids in calls) <= 2 for source in papers)
    if budgets:
        assert all(
            budget.stage is budgets[0].stage
            or getattr(budget.stage, "stage", None) is budgets[0].stage
            for budget in budgets
        )
        assert budgets[0].stage.max_tokens == 320000 and budgets[0].max_seconds <= 120


@pytest.mark.parametrize("relevance", ["excluded", "pending", "background", "related", "direct"])
@pytest.mark.parametrize("decision_only", [False, True])
def test_required_question_uses_qualified_evidence_and_pr_decisions(relevance, decision_only):
    plan = query_plan.build_query_plan("prefill decode")
    prefill = {**paper(text="Prefill mechanisms."), "title": "Prefill scheduling"}
    pull = {
        "id": "decode-pr",
        "title": "Decode handoff",
        "summary": "Decode mechanisms.",
        "eventAt": "2026-11-21T17:00:00Z",
    }
    kwargs = {}
    if decision_only:
        kwargs["pr_decisions"] = [{"sourceId": pull["id"], "relevance": relevance}]
    else:
        pull["relevance"] = relevance
    missing = verification.assess_evidence([prefill], [pull], query_plan=plan, **kwargs)
    assert any("q2" in reason for reason in missing) == (relevance != "direct")
    # Qualified PRs still cannot replace paper or direct-paper requirements.
    missing_papers = verification.assess_evidence([], [pull], query_plan=plan, **kwargs)
    assert any("recent=0" in reason for reason in missing_papers)
    assert any("direct=0" in reason for reason in missing_papers)


def test_final_coverage_merges_pr_review_decisions():
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("Unexpected HTTP"))
    ) as client:
        workflow = query._ResearchWorkflow(
            "prefill decode",
            None,
            client,
            start=START,
            end=NOW,
            repositories=(),
            token="",
            deadline=Deadline(),
            progress=None,
        )
        workflow.plan = query_plan.build_query_plan("prefill decode")
        workflow.papers = [{**paper(text="Prefill mechanisms."), "title": "Prefill scheduling"}]
        workflow.pull_requests = [
            {
                "id": "decode-pr",
                "title": "Decode",
                "summary": "Decode mechanisms.",
                "eventAt": "2026-11-21T17:00:00Z",
            }
        ]
        workflow.pr_decisions = [{"sourceId": "decode-pr", "relevance": "excluded"}]
        assert any(
            "q2" in reason
            for reason in workflow.receipts()["researchProcess"]["evidenceCoverage"]["missing"]
        )


@pytest.mark.parametrize("wanted", ["C", "C++", "C#"])
@pytest.mark.parametrize("actual", ["C", "C++", "C#"])
def test_technical_language_tokens_are_mutually_exclusive(wanted, actual):
    assert query._matches(f"{actual} compilation", [wanted]) == (wanted == actual)
    assert query._matches(f"采用{actual}，实现编译", [wanted]) == (wanted == actual)


def test_c_compiler_is_not_a_cplusplus_paper():
    assert (
        query._paper_relevance(
            {
                "title": "C programming language",
                "summary": "A new C compiler.",
                "categories": ["cs.PL"],
            },
            query_plan.build_query_plan("C++"),
        )
        == 0
    )
