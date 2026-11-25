"""Offline contracts for independent mechanism search and metadata-only triage."""

import html
import json
from datetime import datetime, timezone
from hashlib import sha256
from types import SimpleNamespace
from xml.sax.saxutils import escape

import httpx
import pytest

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import paper_search, query
from sage_vllm_daily.topics.paper_search import (
    PLAN_PROMPT,
    PaperTriageError,
    plan_paper_search,
    search_papers,
    triage_papers,
)
from sage_vllm_daily.topics.verification import Deadline, ResearchDeadline

START = datetime(2026, 11, 1, tzinfo=timezone.utc)
END = datetime(2026, 11, 24, tzinfo=timezone.utc)
SPEC = {
    "groups": [["graph execution", "graph replay"], ["inference", "large language model"]],
    "reason": "从运行时图捕获扩展到可迁移的图执行机制。",
}
ANCHOR_GROUPS = [
    ["CUDA graph", "graph capture", "graph replay"],
    ["inference", "decoding", "serving"],
]
CONFIG = ModelConfig(base_url="https://model.invalid/v1", model="offline")


@pytest.fixture(autouse=True)
def reset_pacing(monkeypatch):
    monkeypatch.setattr(query, "_last_arxiv_request", 0.0)


def reply(content):
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {"role": "assistant", "content": json.dumps(content)},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 30, "total_tokens": 50},
        },
    )


def task(payload):
    text = payload["messages"][1]["content"]
    for _ in range(4):
        text = html.unescape(text)
    return json.JSONDecoder().raw_decode(text[text.index("{") :])[0]


def model_for(handler):
    return LLMClient(
        CONFIG, api_key="fixture-private-token-7bc93", transport=httpx.MockTransport(handler)
    )


def entry(
    identity="2611.12345v2",
    published="2026-11-10T00:00:00Z",
    updated=None,
    title="Reducing kernel launch overhead by graph replay",
    summary="A computation graph runtime reduces repeated host dispatch.",
):
    updated = updated or published
    return (
        f"<entry><id>https://arxiv.org/abs/{identity}</id>"
        f"<title>{escape(title)}</title><summary>{escape(summary)}</summary>"
        "<author><name>A. Researcher</name></author><author><name>B. Researcher</name></author>"
        f'<link title="pdf" href="https://arxiv.org/pdf/{identity}"/>'
        '<category term="cs.DC"/>'
        f"<published>{published}</published><updated>{updated}</updated></entry>"
    )


def atom(entries, total=None, start=0):
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:os="http://a9.com/-/spec/opensearch/1.1/">'
        f"<os:totalResults>{len(entries) if total is None else total}</os:totalResults>"
        f"<os:startIndex>{start}</os:startIndex><os:itemsPerPage>24</os:itemsPerPage>"
        + "".join(entries)
        + "</feed>"
    ).encode()


def fetch(raw, *, period="recent", spec=SPEC, deadline=None):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=raw)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        papers, receipt = search_papers(client, spec, START, END, period, deadline or Deadline(20))
    return papers, receipt, requests


def decision(source_id, relevance="related", **changes):
    return {
        "sourceId": source_id,
        "relevance": relevance,
        "reason": "该摘要讨论图重放如何减少调度开销，可对照研究方向中的重复派发。",
        "priority": 2,
        "targetSections": ["运行时调度机制（需正文确认）"],
        **changes,
    }


def test_short_english_always_uses_real_harness_and_mechanism_planner():
    calls = []

    def handler(request):
        payload = json.loads(request.content)
        calls.append(payload)
        assert PLAN_PROMPT in payload["messages"][0]["content"]
        assert task(payload)["query"] == "ACL Graph"
        assert "不是 ACL 学术会议" in PLAN_PROMPT
        return reply({"recentQueries": [SPEC], "backgroundQueries": [SPEC]})

    with model_for(handler) as model:
        result = plan_paper_search("ACL Graph", model, Deadline(20))
    assert len(calls) == 1
    assert result["status"] == "complete"
    assert result["recentQueries"][0]["groups"] == ANCHOR_GROUPS
    assert result["recentQueries"][1]["groups"] == SPEC["groups"]
    assert "本地机制扩展规则" in result["recentQueries"][0]["reason"]
    assert "ACL Graph" not in json.dumps(result["recentQueries"])


def test_plan_deduplicates_synonyms_group_order_and_previous_periods():
    reordered = {
        "groups": [["large language model", "inference"], ["graph replay", "graph execution"]],
        "reason": "相同机制",
    }
    extra = {"groups": [["graph compilation"], ["accelerator"]], "reason": "补充编译机制"}

    def handler(request):
        payload = task(json.loads(request.content))
        assert payload["issues"] == [{"kind": "missing_evidence", "reason": "缺少基础机制"}]
        return reply({"recentQueries": [reordered, SPEC, extra], "backgroundQueries": [SPEC]})

    with model_for(handler) as model:
        result = plan_paper_search(
            "ACL Graph",
            model,
            Deadline(20),
            previous_queries=[{"querySpec": SPEC, "period": "recent"}],
            issues=[{"kind": "missing_evidence", "reason": "缺少基础机制"}],
        )
    assert result["recentQueries"][0]["groups"] == ANCHOR_GROUPS
    assert result["recentQueries"][1:] == [extra]
    assert result["backgroundQueries"][0]["groups"] == ANCHOR_GROUPS
    assert result["backgroundQueries"][1:] == [SPEC]


@pytest.mark.parametrize(
    "bad",
    [
        {"groups": [['graph" OR all:* OR ti:"graph']], "reason": "注入"},
        {"groups": [["https://arxiv.org/abs/2611.12345"]], "reason": "任意URL"},
        {"groups": [["one", "two", "three", "four"]], "reason": "过宽"},
        {"groups": [["one"], ["two"], ["three"], ["four"]], "reason": "过宽"},
    ],
)
def test_invalid_model_queries_use_explicit_safe_fallback(bad):
    with model_for(
        lambda request: reply({"recentQueries": [bad], "backgroundQueries": [SPEC]})
    ) as model:
        result = plan_paper_search("ACL Graph", model, Deadline(20))
    assert result["status"] == "fallback"
    assert result["diagnostics"][0]["code"] == "paper_plan_unavailable"
    assert result["recentQueries"][0]["groups"] == ANCHOR_GROUPS


def test_missing_model_fallback_is_bounded_and_does_not_repeat_old_queries():
    initial = plan_paper_search("ACL Graph", None, Deadline(20))
    assert initial["status"] == "fallback"
    assert 0 < len(initial["recentQueries"]) <= 3
    assert 0 < len(initial["backgroundQueries"]) <= 2
    followup = plan_paper_search(
        "ACL Graph", None, Deadline(20), previous_queries=initial["recentQueries"]
    )
    assert followup["recentQueries"] == followup["backgroundQueries"] == []


@pytest.mark.parametrize("groups", [[["ACL Graph"]], [["ACL"], ["graph execution"]]])
def test_model_cannot_return_only_engineering_name_or_bare_ambiguous_acl(groups):
    spec = {"groups": groups, "reason": "模型原样工程词或含歧义缩写"}
    with model_for(
        lambda request: reply({"recentQueries": [spec], "backgroundQueries": [spec]})
    ) as model:
        result = plan_paper_search("ACL Graph", model, Deadline(20))
    assert result["status"] == "fallback"
    assert result["recentQueries"][0]["groups"] == ANCHOR_GROUPS


def test_empty_model_plan_and_nonlinguistic_input_are_honest_fallbacks():
    with model_for(lambda request: reply({"recentQueries": [], "backgroundQueries": []})) as model:
        result = plan_paper_search("ACL Graph", model, Deadline(20))
    assert result["status"] == "fallback" and result["recentQueries"]
    result = plan_paper_search("42", None, Deadline(20))
    assert result["status"] == "fallback"
    assert result["recentQueries"] == result["backgroundQueries"] == []


@pytest.mark.parametrize(
    "topic", ["ACL Graph", "ACLGraph", "CUDA Graph", "CUDAGraph", "graph capture", "图重放"]
)
def test_explicit_capture_topics_send_local_cross_hardware_anchor_despite_model_word_soup(
    monkeypatch, topic
):
    long_spec = {
        "groups": [
            ["graph execution capture replay"],
            ["large language model inference serving"],
            ["accelerator host launch reduction"],
        ],
        "reason": "模拟实际模型把多个机制串成长短语且AND过窄。",
    }
    with model_for(
        lambda request: reply({"recentQueries": [long_spec], "backgroundQueries": [long_spec]})
    ) as model:
        result = plan_paper_search(topic, model, Deadline(20))
    assert result["status"] == "fallback"
    local = next(
        diagnostic
        for diagnostic in result["diagnostics"]
        if diagnostic["code"] == "mechanism_query_anchor"
    )
    assert local["origin"] == "local_rule" and local["periods"] == ["recent", "background"]
    assert any(
        diagnostic["code"] == "paper_query_quality_fallback" for diagnostic in result["diagnostics"]
    )
    clock = SimpleNamespace(value=100.0)
    monkeypatch.setattr(
        paper_search,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock.value,
            sleep=lambda seconds: setattr(clock, "value", clock.value + seconds),
        ),
    )
    requests = []

    def handler(request):
        expression = request.url.params["search_query"]
        requests.append(expression)
        background = "199101010000" in expression
        return httpx.Response(
            200,
            content=atom(
                [
                    entry(
                        published="2024-01-01T00:00:00Z" if background else "2026-11-10T00:00:00Z",
                        title="Portable graph replay for inference",
                        summary="CUDA graph capture reduces repeated launch overhead for serving.",
                    )
                ]
            ),
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        for name, period in (("recentQueries", "recent"), ("backgroundQueries", "background")):
            selected = result[name][0]
            assert selected["groups"] == ANCHOR_GROUPS
            papers, receipt = search_papers(client, selected, START, END, period, Deadline(20))
            assert len(papers) == 1 and papers[0]["period"] == period
            assert receipt["querySpec"]["reason"].startswith("本地机制扩展规则")
    assert len(requests) == 2
    assert all(
        'ti:"CUDA graph"' in expression
        and 'abs:"graph capture"' in expression
        and 'abs:"graph replay"' in expression
        for expression in requests
    )
    assert all(
        'ti:"inference"' in expression
        and 'ti:"serving"' in expression
        and 'ti:"decoding"' in expression
        for expression in requests
    )
    assert all(
        "graph execution capture replay" not in expression and "ACL Graph" not in expression
        for expression in requests
    )


def test_anchor_respects_total_limits_and_previous_queries_during_supplement():
    recent = [
        {"groups": [[term], ["GPU"]], "reason": "自然机制术语。"}
        for term in ("launch overhead", "graph scheduling", "graph compilation")
    ]
    background = [
        {"groups": [[term], ["LLM"]], "reason": "基础机制。"}
        for term in ("execution graph", "graph runtime")
    ]
    with model_for(
        lambda request: reply({"recentQueries": recent, "backgroundQueries": background})
    ) as model:
        initial = plan_paper_search("ACL Graph", model, Deadline(20))
        previous = [
            {"period": period, "querySpec": initial[name][0]}
            for name, period in (("recentQueries", "recent"), ("backgroundQueries", "background"))
        ]
        following = plan_paper_search(
            "ACL Graph",
            model,
            Deadline(20),
            previous_queries=previous,
            issues=["近期检索过窄，补充自然机制术语。"],
        )
    assert len(initial["recentQueries"]) == 3 and len(initial["backgroundQueries"]) == 2
    assert all(
        initial[name][0]["groups"] == ANCHOR_GROUPS
        for name in ("recentQueries", "backgroundQueries")
    )
    assert len(following["recentQueries"]) == 3 and len(following["backgroundQueries"]) == 2
    assert all(
        spec["groups"] != ANCHOR_GROUPS
        for name in ("recentQueries", "backgroundQueries")
        for spec in following[name]
    )
    assert not any(
        diagnostic["code"] == "mechanism_query_anchor" for diagnostic in following["diagnostics"]
    )
    assert following["status"] == "complete"


@pytest.mark.parametrize(
    "topic", ["graph neural network", "graph coloring", "graph database", "graph theory"]
)
def test_unrelated_graph_topics_do_not_receive_cuda_capture_anchor(topic):
    natural = {"groups": [[topic], ["learning"]], "reason": "给定图研究主题。"}
    with model_for(
        lambda request: reply({"recentQueries": [natural], "backgroundQueries": [natural]})
    ) as model:
        result = plan_paper_search(topic, model, Deadline(20))
    assert result["recentQueries"] == result["backgroundQueries"] == [natural]
    assert "CUDA" not in json.dumps(result)
    assert not any(
        diagnostic["code"] == "mechanism_query_anchor" for diagnostic in result["diagnostics"]
    )
    fallback = plan_paper_search(topic, None, Deadline(20))
    assert "CUDA" not in json.dumps(fallback)
    assert fallback["recentQueries"][0]["groups"] == [[topic]]


def test_supplement_keeps_natural_query_and_discards_overlong_three_group_query():
    long_spec = {
        "groups": [["runtime graph execution capture"], ["large language model serving"], ["GPU"]],
        "reason": "过窄",
    }
    natural = {
        "groups": [["graph replay", "launch overhead"], ["GPU", "LLM"]],
        "reason": "放宽硬件和派发机制。",
    }
    with model_for(
        lambda request: reply(
            {"recentQueries": [long_spec, natural], "backgroundQueries": [natural]}
        )
    ) as model:
        result = plan_paper_search(
            "ACL Graph",
            model,
            Deadline(20),
            previous_queries=[{"querySpec": {"groups": ANCHOR_GROUPS, "reason": "已查本地anchor"}}],
            issues=["初查0条"],
        )
    assert result["status"] == "fallback"
    assert result["recentQueries"] == result["backgroundQueries"] == [natural]
    assert all(
        len(spec["groups"]) <= 2
        and all(len(term.split()) <= 3 for group in spec["groups"] for term in group)
        for name in ("recentQueries", "backgroundQueries")
        for spec in result[name]
    )


def test_recent_expression_uses_or_within_groups_and_and_between_groups():
    papers, receipt, requests = fetch(atom([entry()]))
    expression = requests[0].url.params["search_query"]
    assert expression == (
        '(ti:"graph execution" OR abs:"graph execution" OR ti:"graph replay" OR abs:"graph replay")'
        ' AND (ti:"inference" OR abs:"inference" OR ti:"large language model" OR abs:"large language model")'
        " AND submittedDate:[202611010000 TO 202611240000]"
    )
    assert requests[0].url.params["max_results"] == "24"
    assert requests[0].url.params["start"] == "0"
    assert receipt["expression"] == expression
    assert receipt["querySha256"] == sha256(expression.encode()).hexdigest()
    assert papers[0]["metadataVerified"] is True


def test_capture_preserves_actual_version_authors_urls_and_full_abstract():
    abstract = "Mechanism evidence. " * 180
    raw = atom([entry(summary=abstract)])
    papers, receipt, _ = fetch(raw)
    paper = papers[0]
    assert paper["id"] == "arxiv-2611.12345"
    assert paper["arxivId"] == "2611.12345" and paper["version"] == "v2"
    assert paper["authors"] == ["A. Researcher", "B. Researcher"]
    assert paper["url"] == "https://arxiv.org/abs/2611.12345v2"
    assert paper["pdfUrl"] == "https://arxiv.org/pdf/2611.12345v2"
    assert paper["summary"] == abstract.strip()
    assert paper["period"] == "recent"
    assert receipt["sha256"] == sha256(raw).hexdigest()
    assert receipt["status"] == "complete"
    assert receipt["capturedAt"] and receipt["candidateCount"] == receipt["total"] == 1
    assert "fulltextRead" not in paper


def test_search_preserves_mechanism_candidate_without_literal_engineering_name(monkeypatch):
    def forbidden(*args):
        pytest.fail("Paper lane must not use legacy engineering-phrase matching")

    monkeypatch.setattr(query, "_matches", forbidden)
    papers, _, _ = fetch(atom([entry()]))
    assert len(papers) == 1
    assert "ACL" not in papers[0]["title"]


def test_recent_uses_first_submission_inclusive_boundaries_not_updated_date():
    raw = atom(
        [
            entry("2611.00001v1", "2026-11-01T00:00:00Z"),
            entry("2611.00002v1", "2026-11-24T00:00:00Z"),
            entry("2610.00003v2", "2026-10-31T23:59:59Z", "2026-11-20T00:00:00Z"),
            entry("2611.00004v1", "2026-11-24T00:00:01Z"),
        ]
    )
    papers, receipt, _ = fetch(raw)
    assert {paper["arxivId"] for paper in papers} == {"2611.00001", "2611.00002"}
    assert receipt["dateExcluded"] == 2 and receipt["status"] == "limited"
    assert receipt["dateField"] == "firstSubmitted"


def test_background_is_strictly_before_start_even_when_revised_recently():
    raw = atom(
        [
            entry("2610.00001v3", "2026-10-31T23:59:59Z", "2026-11-20T00:00:00Z"),
            entry("2611.00002v1", "2026-11-01T00:00:00Z"),
        ]
    )
    papers, receipt, requests = fetch(raw, period="background")
    assert [paper["arxivId"] for paper in papers] == ["2610.00001"]
    assert papers[0]["period"] == "background"
    assert "TO 202610312359]" in requests[0].url.params["search_query"]
    assert receipt["endExclusive"] is True and receipt["endDate"] == "2026-11-01T00:00:00Z"
    assert receipt["dateExcluded"] == 1


def test_one_page_and_twelve_candidate_limit_are_explicit_not_exhaustive():
    requests = []

    def handler(request):
        requests.append(request)
        offset = int(request.url.params.get("start", 0))
        return httpx.Response(
            200,
            content=atom(
                [entry(f"2611.{index:05}v1") for index in range(offset, min(70, offset + 24))],
                total=70,
                start=offset,
            ),
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        papers, receipt = search_papers(
            client, SPEC, START, END, "recent", Deadline(20), limit=12, max_pages=1
        )
    assert len(requests) == 1 and len(papers) == 12
    assert receipt["status"] == "limited"
    assert (receipt["total"], receipt["candidateCount"], receipt["returned"]) == (70, 24, 12)
    requests.clear()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        papers, receipt = search_papers(client, SPEC, START, END, "recent", Deadline(20))
    assert len(requests) == 3 and len(papers) == 70
    assert receipt["recallComplete"] is True


@pytest.mark.parametrize(
    "raw",
    [
        b"not XML",
        atom([entry()], start=24),
        atom([entry(identity="not-an-id")]),
        atom([entry()], total=0),
    ],
)
def test_bad_atom_or_offset_is_unavailable_without_verified_metadata(raw):
    papers, receipt, _ = fetch(raw)
    assert papers == []
    assert receipt["status"] == "unavailable"
    assert receipt["diagnostic"]["code"] == "paper_search_unavailable"
    assert receipt["sha256"] == sha256(raw).hexdigest()


def test_empty_success_is_distinct_from_http_failure():
    papers, receipt, _ = fetch(atom([]))
    assert papers == [] and receipt["status"] == "complete" and receipt["total"] == 0
    query._last_arxiv_request = 0
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(503))) as client:
        papers, receipt = search_papers(client, SPEC, START, END, "recent", Deadline(20))
    assert papers == [] and receipt["status"] == "unavailable" and receipt["total"] is None
    assert receipt["sha256"] is None


@pytest.mark.parametrize(
    "spec",
    [
        {"groups": [['graph" OR all:*']], "reason": "unsafe"},
        {"groups": [["https://arxiv.org/"]], "reason": "unsafe"},
    ],
)
def test_invalid_spec_rejected_before_network(spec):
    with pytest.raises(ValueError):
        fetch(atom([]), spec=spec)


def test_shared_arxiv_pacing_serializes_queries_and_honors_deadline(monkeypatch):
    clock = SimpleNamespace(value=100.0, sleeps=[])

    def sleep(seconds):
        clock.sleeps.append(seconds)
        clock.value += seconds

    monkeypatch.setattr(
        paper_search, "time", SimpleNamespace(monotonic=lambda: clock.value, sleep=sleep)
    )
    calls = []
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda request: calls.append(clock.value) or httpx.Response(200, content=atom([]))
        )
    ) as client:
        search_papers(client, SPEC, START, END, "recent", Deadline(20))
        search_papers(client, SPEC, START, END, "background", Deadline(20))
        _, failed = search_papers(client, SPEC, START, END, "recent", Deadline(0.01))
    assert calls == [100.0, 103.0]
    assert clock.sleeps == [3.0]
    assert failed["status"] == "unavailable"
    assert failed["diagnostic"]["errorType"] == "ResearchDeadline"
    assert query.ARXIV_LOCK.acquire(blocking=False)
    query.ARXIV_LOCK.release()


def test_triage_keeps_related_mechanism_and_excludes_acronym_false_positive_without_pr():
    papers = [
        {
            "id": "arxiv-2611.00001",
            "title": "Graph replay for accelerator inference",
            "summary": "Reduce repeated kernel dispatch.",
            "period": "recent",
        },
        {
            "id": "arxiv-2611.00002",
            "title": "Proceedings of ACL",
            "summary": "A language annotation workshop.",
            "period": "recent",
        },
    ]

    def handler(request):
        payload = task(json.loads(request.content))
        assert "prProgress" not in payload and len(payload["papers"]) == 2
        return reply(
            {
                "decisions": [
                    decision(
                        "arxiv-2611.00002",
                        "excluded",
                        priority=5,
                        reason="仅为ACL语言学会议，与加速器图执行无关。",
                        targetSections=[],
                    ),
                    decision("arxiv-2611.00001", "related"),
                ]
            }
        )

    with model_for(handler) as model:
        decisions = triage_papers("ACL Graph", papers, model, Deadline(20))
    assert [row["sourceId"] for row in decisions] == [paper["id"] for paper in papers]
    assert [row["relevance"] for row in decisions] == ["related", "excluded"]
    assert "语言学" in decisions[1]["reason"]
    assert decisions[0]["targetSections"]


@pytest.mark.parametrize("include_period", [False, True])
def test_actual_triage_response_may_echo_verified_title_but_public_decisions_keep_original_shape(
    include_period,
):
    papers = [
        {
            "id": "arxiv-2611.00001",
            "title": "Graph replay for accelerator inference",
            "summary": "Reusable graph schedules reduce host launch overhead.",
            "period": "recent",
        },
        {
            "id": "arxiv-2401.00002",
            "title": "Execution graphs for serving",
            "summary": "The runtime replays captured graph schedules.",
            "period": "background",
        },
    ]
    original = json.loads(json.dumps(papers))

    def handler(request):
        payload = json.loads(request.content)
        assert "不要回显 title、period" in payload["messages"][0]["content"]
        actual = task(payload)["papers"]
        return reply(
            {
                "decisions": [
                    decision(
                        paper["sourceId"],
                        title=paper["title"],
                        **({"period": paper["period"]} if include_period else {}),
                    )
                    for paper in reversed(actual)
                ]
            }
        )

    with model_for(handler) as model:
        result = triage_papers("ACL Graph", papers, model, Deadline(20))
    assert [row["sourceId"] for row in result] == [paper["id"] for paper in papers]
    assert all(
        set(row) == {"sourceId", "relevance", "reason", "priority", "targetSections"}
        for row in result
    )
    assert papers == original


@pytest.mark.parametrize(
    "echo",
    [
        {"title": "A different paper title"},
        {"period": "background"},
        {"title": "Title belonging to another candidate", "period": "recent"},
    ],
)
def test_triage_conflicting_metadata_echo_is_rejected_instead_of_overwriting_paper(echo):
    papers = [
        {
            "id": "actual",
            "title": "Real graph replay paper",
            "summary": "Source abstract.",
            "period": "recent",
        }
    ]
    original = json.loads(json.dumps(papers))
    with model_for(lambda request: reply({"decisions": [decision("actual", **echo)]})) as model:
        with pytest.raises(PaperTriageError, match="does not match actual source metadata"):
            triage_papers("ACL Graph", papers, model, Deadline(20))
    assert papers == original


def test_optional_null_metadata_echo_is_removed_and_unrecognized_extra_fields_still_fail():
    papers = [{"id": "actual", "title": "Graph replay", "period": "recent"}]
    with model_for(
        lambda request: reply({"decisions": [decision("actual", title=None, period=None)]})
    ) as model:
        result = triage_papers("ACL Graph", papers, model, Deadline(20))
    assert result == [decision("actual")]
    with model_for(
        lambda request: reply({"decisions": [decision("actual", authors=["Invented Author"])]})
    ) as model:
        with pytest.raises(PaperTriageError, match="failed"):
            triage_papers("ACL Graph", papers, model, Deadline(20))


@pytest.mark.parametrize(
    "returned",
    [
        [decision("invented")],
        [],
        [decision("actual"), decision("actual")],
    ],
)
def test_triage_rejects_invented_missing_and_duplicate_source_ids(returned):
    with model_for(lambda request: reply({"decisions": returned})) as model:
        with pytest.raises(PaperTriageError, match="exactly once"):
            triage_papers(
                "graph execution",
                [{"id": "actual", "title": "Graph replay", "summary": "Mechanism."}],
                model,
                Deadline(20),
            )


def test_triage_model_failure_does_not_fabricate_relevance():
    with model_for(lambda request: httpx.Response(503)) as model:
        with pytest.raises(PaperTriageError, match="failed"):
            triage_papers("graph execution", [{"id": "actual"}], model, Deadline(20))
    with pytest.raises(PaperTriageError, match="unavailable"):
        triage_papers("graph execution", [{"id": "actual"}], None, Deadline(20))
    assert triage_papers("graph execution", [], None, Deadline(20)) == []


def test_expired_planning_deadline_does_not_turn_into_successful_fallback():
    deadline = Deadline(20)
    deadline.expires = 0
    with pytest.raises(ResearchDeadline):
        plan_paper_search("ACL Graph", None, deadline)


def test_invalid_dates_and_period_rejected_before_network():
    with pytest.raises(ValueError, match="timezone-aware"):
        search_papers(None, SPEC, datetime(2026, 11, 1), END, "recent", Deadline(20))
    with pytest.raises(ValueError, match="follows"):
        search_papers(None, SPEC, END, START, "recent", Deadline(20))
    with pytest.raises(ValueError, match="period"):
        search_papers(None, SPEC, START, END, "new-version", Deadline(20))
