"""Public synthetic topics only; every retrieval and model response is offline."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from pydantic import ValidationError

from sage_vllm_daily.agents.harness import HarnessError
from sage_vllm_daily.topics import query, query_plan
from sage_vllm_daily.topics.query_plan import (
    QueryPlanV1,
    build_query_plan,
    build_zero_paper_fallback_queries,
    compile_arxiv_query,
    compile_github_query,
)
from sage_vllm_daily.topics.verification import Deadline, assess_evidence

NOW = datetime(2026, 11, 22, 1, tzinfo=timezone.utc)
START = NOW - timedelta(days=7)


@pytest.fixture(autouse=True)
def offline_pacing(monkeypatch):
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0)
    monkeypatch.setattr(query, "read_evidence", lambda *args, **kwargs: [])


def atom(entries=(), *, total=None):
    rows = "".join(
        f"""<entry><id>https://arxiv.org/abs/{identity}</id><title>{title}</title>
        <summary>{summary}</summary><published>{published}</published><updated>{published}</updated>
        <author><name>Public fixture</name></author><category term="cs.DC"/></entry>"""
        for identity, title, summary, published in entries
    )
    return httpx.Response(
        200,
        text=f"""<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
      <opensearch:totalResults>{len(entries) if total is None else total}</opensearch:totalResults>
      <opensearch:startIndex>0</opensearch:startIndex>
      <opensearch:itemsPerPage>24</opensearch:itemsPerPage>{rows}</feed>""",
    )


def github(items=()):
    return httpx.Response(
        200, json={"total_count": len(items), "incomplete_results": False, "items": list(items)}
    )


def public_pr():
    return {
        "number": 100,
        "title": "KV cache capture buffers",
        "body": "KV cache buffer reuse.",
        "state": "open",
        "repository_url": "https://api.github.com/repos/vllm-project/vllm",
        "created_at": "2026-11-21T17:00:00Z",
        "updated_at": "2026-11-21T17:00:00Z",
        "pull_request": {"html_url": "https://github.com/vllm-project/vllm/pull/100"},
    }


@pytest.mark.parametrize(
    "text,labels",
    [
        (
            "  公开示例：专家权重卸载 + 动态显存位置 + ACL Graph 静态图冲突  ",
            {"MoE offloading", "Static graph", "Dynamic memory"},
        ),
        (
            "公开示例 Prefill vs Decode，计算瓶颈、内存瓶颈与 KV Cache",
            {"Prefill", "Decode", "KV cache"},
        ),
    ],
)
def test_compound_topics_split_without_whole_question_quotes(text, labels):
    plan = build_query_plan(text, None)
    assert labels <= {concept.label for concept in plan.concepts}
    assert plan.originalQuery == text
    assert plan.planningStatus == "fallback" and plan.requiresPapers
    assert len(plan.concepts) <= 6 and len(plan.questions) <= 4
    assert len(plan.recentPaperQueries) <= 2 and len(plan.backgroundPaperQueries) <= 2
    assert len(plan.engineeringQueries) <= 2
    for spec in [*plan.recentPaperQueries, *plan.backgroundPaperQueries]:
        expression = compile_arxiv_query(spec)
        assert text.strip() not in expression
        assert all(
            term.isascii() and len(term.split()) <= 5 for group in spec.groups for term in group
        )
    broad = build_zero_paper_fallback_queries(plan)
    assert len(broad) <= 2
    assert all(len(spec.groups) == 2 for spec in broad)
    assert all("inference" in compile_arxiv_query(spec) for spec in broad)


def test_arxiv_compiler_exact_or_groups_and_and_groups():
    assert compile_arxiv_query([["MoE", "mixture of experts"], ["offload", "offloading"]]) == (
        '(ti:MoE OR abs:MoE OR ti:"mixture of experts" OR abs:"mixture of experts"'
        " OR ((ti:mixture OR abs:mixture) AND (ti:of OR abs:of) AND (ti:experts OR abs:experts)))"
        " AND (ti:offload OR abs:offload OR ti:offloading OR abs:offloading)"
        " AND (cat:cs.* OR cat:stat.ML)"
    )
    assert compile_arxiv_query([["CUDA graph", "ACL Graph", "static graph"]]) == (
        '(ti:"CUDA graph" OR abs:"CUDA graph" OR ti:"ACL Graph" OR abs:"ACL Graph"'
        ' OR ti:"static graph" OR abs:"static graph")'
        ' AND (cat:cs.* OR cat:stat.ML OR ti:"CUDA graph" OR abs:"CUDA graph"'
        ' OR ti:"ACL Graph" OR abs:"ACL Graph")'
    )


def test_model_planner_reuses_client_and_cannot_change_policy(monkeypatch):
    original = "  公开主题 KV Cache 与 Prefill 比较  "
    supplied = object()
    calls = []

    def structured(*args, **kwargs):
        calls.append((args, kwargs))
        result = build_query_plan("prefill decode", None)
        return result.model_copy(update={"originalQuery": "rewritten", "requiresPapers": False})

    monkeypatch.setattr(query_plan, "run_structured", structured)
    plan = build_query_plan(original, supplied, Deadline())
    assert len(calls) == 1 and calls[0][1]["client"] is supplied
    assert calls[0][1]["max_retries"] == 0
    assert plan.requiresPapers is True and plan.originalQuery == original
    assert plan.planningStatus == "generated"
    assert build_query_plan(original, supplied, requires_papers=False).requiresPapers is False


def test_model_planning_failure_uses_deterministic_concepts(monkeypatch):
    def unavailable(*args, **kwargs):
        raise HarnessError("offline failure")

    monkeypatch.setattr(query_plan, "run_structured", unavailable)
    plan = build_query_plan("公开示例 MoE offloading 与 static graph", object())
    assert plan.planningStatus == "fallback"
    assert {concept.label for concept in plan.concepts} == {"MoE offloading", "Static graph"}


def test_unknown_chinese_topic_reports_unavailable_without_literal_query():
    plan = build_query_plan("公开主题示例", None)
    assert plan.planningStatus == "unavailable"
    assert not plan.recentPaperQueries and not plan.engineeringQueries


@pytest.mark.parametrize(
    "field", ["recentPaperQueries", "backgroundPaperQueries", "engineeringQueries"]
)
def test_plan_enforces_query_limits(field):
    data = build_query_plan("prefill decode", None).model_dump()
    data[field].append({**data[field][0], "id": "too-many"})
    with pytest.raises(ValidationError):
        QueryPlanV1.model_validate(data)


@pytest.mark.parametrize(
    "value",
    [
        'cache" OR repo:private/private',
        "cache is:private updated:>=1991-01-01",
        "cache https://private.example/x NOT stars:>0",
    ],
)
def test_github_and_arxiv_compilers_discard_injected_qualifiers(value):
    expression = compile_github_query("vllm-project/vllm", [value], START, NOW)
    assert expression.startswith('"cache" in:title,body is:public ')
    assert expression.count("repo:") == 1 and expression.count("updated:") == 1
    assert "private" not in expression and "http" not in expression
    assert compile_arxiv_query([[value]]) == "(ti:cache OR abs:cache) AND (cat:cs.* OR cat:stat.ML)"
    with pytest.raises(ValueError):
        compile_github_query("private/private", ["cache"], START, NOW)


def test_recent_background_windows_and_fixed_arxiv_identity(monkeypatch):
    recent = ("2611.00001v1", "KV cache", "Cache reuse", "2026-11-21T17:00:00Z")
    version = ("2611.00001v2", *recent[1:])
    classic = ("1706.00001v3", "KV cache background", "Cache design", "2017-06-01T00:00:00Z")
    requests = []

    def sources(request):
        requests.append(request)
        if request.url.host == "api.github.com":
            return github()
        if "199101010000" in request.url.params["search_query"]:
            return atom([classic, recent])  # Deliberate source out-of-window result.
        return atom([recent, version, classic])

    def unavailable(*args, **kwargs):
        raise HarnessError("No A3 synthesis in this fixture")

    monkeypatch.setattr(query, "_synthesize", unavailable)
    report = query.run_query(
        "KV cache",
        days=7,
        now=NOW,
        github_token="",
        model=object(),
        repositories=("vllm-project/vllm",),
        transport=httpx.MockTransport(sources),
    )
    assert report["coverage"]["startDate"] == "2026-11-16"
    assert report["coverage"]["endDate"] == "2026-11-22"
    assert {(paper["id"], paper["track"]) for paper in report["papers"]} == {
        ("arxiv-2611.00001", "recent"),
        ("arxiv-1706.00001", "background"),
    }
    receipts = report["researchProcess"]["searchReceipts"]
    recent_receipt = next(row for row in receipts if row["track"] == "recent")
    background = next(row for row in receipts if row["track"] == "background")
    assert background["endDate"] < recent_receipt["startDate"]
    assert background["startDate"] == "1991-01-01T00:00:00Z"
    assert len(report["papers"]) == 2 and len(requests) == 3
    assert not report["researchProcess"]["supplementRounds"]


@pytest.mark.parametrize("found_on_fallback", [False, True])
def test_one_valid_pr_never_short_circuits_zero_paper_supplement(monkeypatch, found_on_fallback):
    paper_requests = []

    def sources(request):
        if request.url.host == "api.github.com":
            return github([public_pr()])
        expression = request.url.params["search_query"]
        paper_requests.append(expression)
        if len(paper_requests) > 2 and found_on_fallback:
            return atom(
                [
                    (
                        "2611.00001v1",
                        "LLM KV cache reuse",
                        "KV cache reuse for inference.",
                        "2026-11-21T17:00:00Z",
                    )
                ]
            )
        return atom()

    def unavailable(*args, **kwargs):
        raise HarnessError("A2 fixture")

    monkeypatch.setattr(query, "_synthesize", unavailable)
    report = query.run_query(
        "KV cache",
        days=7,
        now=NOW,
        github_token="",
        model=object(),
        repositories=("vllm-project/vllm",),
        transport=httpx.MockTransport(sources),
    )
    assert len(report["pullRequests"]) == 1
    assert len(paper_requests) == (3 if found_on_fallback else 4)
    assert all(
        "inference" in expression and "cat:cs.*" in expression for expression in paper_requests[2:]
    )
    supplements = report["researchProcess"]["supplementRounds"]
    assert 1 <= len(supplements) <= 2
    assert all(
        item["track"] in {"recent", "background"}
        for round_ in supplements
        for item in round_["queries"]
    )
    assert report["queryPlan"]["requiresPapers"]
    assert report["quality"]["status"] != "sufficient"
    assert report["review"]["status"] != "approved"
    assert ("no_papers" in report["quality"]["reasonCodes"]) is not found_on_fallback


def test_global_expression_and_http_caps_include_both_repositories_and_fallback():
    requests = []

    def sources(request):
        requests.append(request)
        return atom() if request.url.host == "export.arxiv.org" else github()

    report = query.run_query(
        "prefill decode",
        days=7,
        now=NOW,
        model=object(),
        github_token="",
        transport=httpx.MockTransport(sources),
    )
    budget = report["researchProcess"]["retrievalBudget"]
    assert budget["expressions"] == budget["httpRequests"] == len(requests) == 10
    assert budget["maxExpressions"] == 10 and budget["maxHttpRequests"] == 12
    assert len(report["researchProcess"]["searchReceipts"]) == 10
    assert {request.url.host for request in requests} == {"export.arxiv.org", "api.github.com"}


@pytest.mark.parametrize(
    "mode,expected,reason",
    [
        ("zero", "complete", "complete"),
        ("failed", "unavailable", "source_failure"),
        ("limited", "limited", "page_limit"),
        ("expression", "budget_exhausted", "expression_budget"),
        ("http", "budget_exhausted", "http_budget"),
        ("deadline", "budget_exhausted", "deadline"),
    ],
)
def test_receipts_distinguish_true_zero_source_failure_limits_and_budget(mode, expected, reason):
    requests = []

    def sources(request):
        requests.append(request)
        if mode == "failed":
            return httpx.Response(503)
        return atom(total=99 if mode == "limited" else 0)

    budget = query.RetrievalBudget(
        max_expressions=0 if mode == "expression" else 10, max_http=0 if mode == "http" else 12
    )
    deadline = Deadline()
    if mode == "deadline":
        deadline.expires = 0
    with httpx.Client(transport=httpx.MockTransport(sources)) as client:
        papers, coverage = query._search_papers(
            client, ["cache"], START, NOW, deadline, budget=budget
        )
    receipt = coverage["queries"][0]
    assert not papers and receipt["status"] == coverage["status"] == expected
    assert receipt["reasonCode"] == reason and receipt["returned"] == 0
    assert receipt["total"] == (99 if mode == "limited" else 0 if mode == "zero" else None)
    assert set(receipt) >= {
        "queryId",
        "track",
        "expression",
        "startDate",
        "endDate",
        "status",
        "returned",
        "total",
        "limited",
        "reasonCode",
    }
    assert len(requests) == (0 if mode in {"expression", "http", "deadline"} else 1)


def test_http_budget_is_global_even_if_requests_repeat_one_expression():
    requests = []
    budget = query.RetrievalBudget()
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: requests.append(request) or github())
    ) as client:
        for _ in range(12):
            query._request(
                client, "https://api.github.com/search/issues", params={}, headers={}, budget=budget
            )
        with pytest.raises(query.RetrievalLimit, match="http_budget"):
            query._request(
                client, "https://api.github.com/search/issues", params={}, headers={}, budget=budget
            )
    assert budget.http == len(requests) == 12


class ExecutionCancelled(RuntimeError):
    """Same public exception behavior as the calling engine's progress callback."""


@pytest.mark.parametrize("after_requests", [1, 2, 3])
def test_cancellation_during_search_stops_before_any_next_http(after_requests):
    requests = []

    def sources(request):
        requests.append(request)
        return atom() if request.url.host == "export.arxiv.org" else github()

    def progress(stage):
        if len(requests) >= after_requests:
            raise ExecutionCancelled("cancelled")

    with pytest.raises(ExecutionCancelled):
        query.run_query(
            "KV cache",
            now=NOW,
            model=object(),
            github_token="",
            progress=progress,
            repositories=("vllm-project/vllm",),
            transport=httpx.MockTransport(sources),
        )
    assert len(requests) == after_requests


def test_cancellation_at_zero_paper_phase_is_not_swallowed():
    requests = []

    def sources(request):
        requests.append(request)
        return atom() if request.url.host == "export.arxiv.org" else github([public_pr()])

    def progress(stage):
        if stage.startswith("supplementing"):
            raise ExecutionCancelled("cancelled")

    with pytest.raises(ExecutionCancelled):
        query.run_query(
            "KV cache",
            now=NOW,
            model=object(),
            github_token="",
            progress=progress,
            repositories=("vllm-project/vllm",),
            transport=httpx.MockTransport(sources),
        )
    assert len(requests) == 3


@pytest.mark.parametrize("limit", ["bytes", "elapsed"])
def test_entire_stream_obeys_byte_and_elapsed_limits(monkeypatch, limit):
    ticks = [0.0]
    monkeypatch.setattr(query.time, "monotonic", lambda: ticks[0])
    monkeypatch.setattr(query, "RESPONSE_BYTES", 8 if limit == "bytes" else 3_000_000)

    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(2):
                ticks[0] += 8 if limit == "elapsed" else 0
                yield b"12345"

    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Stream()))
    ) as client:
        with pytest.raises(ValueError, match="request budget"):
            query._request(client, "https://api.github.com/search/issues", params={}, headers={})


def test_paper_policy_is_independent_from_dated_pr_material():
    pr = {"summary": "Public technical excerpt", "eventAt": "2026-11-21T17:00:00Z"}
    assert assess_evidence([], [pr])
    assert assess_evidence([], [pr], requires_papers=False) == []


def test_graph_fallback_keeps_mechanism_and_inference_domain():
    plan = build_query_plan("ACL Graph", None)
    queries = build_zero_paper_fallback_queries(plan)
    assert len(queries) == 2
    assert all("graph capture" in compile_arxiv_query(spec) for spec in queries)
    assert all("inference" in compile_arxiv_query(spec) for spec in queries)
    assert all("(ti:graph OR abs:graph)" not in compile_arxiv_query(spec) for spec in queries)


def test_forced_paper_supplement_does_not_need_an_available_model():
    requests = []

    def sources(request):
        requests.append(request)
        return atom() if request.url.host == "export.arxiv.org" else github([public_pr()])

    with httpx.Client(transport=httpx.MockTransport(sources)) as client:
        workflow = query._ResearchWorkflow(
            "KV cache",
            None,
            client,
            start=START,
            end=NOW,
            repositories=("vllm-project/vllm",),
            token="",
            deadline=Deadline(),
            progress=None,
        )
        assert workflow.run() is None
    assert len(workflow.rounds) == 2 and len(requests) == 5
    assert len(workflow.pull_requests) == 1 and not workflow.papers


def test_deadline_receipt_survives_stopping_next_phase():
    deadline = Deadline()

    def sources(request):
        deadline.expires = 0
        return atom()

    with httpx.Client(transport=httpx.MockTransport(sources)) as client:
        workflow = query._ResearchWorkflow(
            "KV cache",
            None,
            client,
            start=START,
            end=NOW,
            repositories=("vllm-project/vllm",),
            token="",
            deadline=deadline,
            progress=None,
        )
        with pytest.raises(query.ResearchDeadline):
            workflow.run()
    searches = workflow.receipts()["researchProcess"]["searchReceipts"]
    assert len(searches) == 1
    assert searches[0]["status"] == "budget_exhausted" and searches[0]["reasonCode"] == "deadline"


def test_cancel_while_waiting_for_arxiv_pacing(monkeypatch):
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 3)
    monkeypatch.setattr(query, "_last_arxiv_request", query.time.monotonic())
    checks = []

    def progress():
        checks.append(True)
        if len(checks) == 2:
            raise ExecutionCancelled("cancelled")

    with httpx.Client(
        transport=httpx.MockTransport(lambda request: pytest.fail("Cancelled before HTTP"))
    ) as client:
        with pytest.raises(ExecutionCancelled):
            query._search_papers(client, ["cache"], START, NOW, Deadline(), progress=progress)
    assert len(checks) == 2
