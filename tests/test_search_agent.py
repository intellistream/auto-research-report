"""Offline SearchAgent and live wiring tests; no environment key or real HTTP."""

import hashlib
import html
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from sage_vllm_daily import pipeline
from sage_vllm_daily.agents import Budget, BudgetExceeded, LLMClient, ToolError
from sage_vllm_daily.agents.search import SearchAgent
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.lookup import arxiv, github
from sage_vllm_daily.review import graph
from sage_vllm_daily.schemas import (
    Analysis,
    EvidenceCard,
    EvidenceCardV2,
    EvidenceItem,
    LoopGuardConfig,
    ReviewIssue,
)

CONFIG = ModelConfig(base_url="https://model.example.invalid/v1", model="fixture")
FIXTURES = Path(__file__).parent / "fixtures"
CUTOFF = datetime(2026, 10, 24, 15, 59, 59, 999999, timezone.utc)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Tests must use injected credentials and mocked HTTP")

    monkeypatch.setattr("sage_vllm_daily.agents.harness.personal_api_key", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)


@pytest.fixture
def card(snapshot, annotation):
    return EvidenceCard(
        event=snapshot.events[0],
        analysis=Analysis.model_validate(annotation),
        analysis_source="fixture",
    )


def issue(card, hint="diff benchmark", key="gap"):
    return ReviewIssue(
        issue_id=key,
        card_id=card.card_id,
        field="performance",
        claim="Missing experiment",
        issue_type="evidence_gap",
        target="search",
        search_hint=hint,
        severity="major",
        source="llm",
    )


def item(key="new", *, locator=None, source_type="diff", text="Measured source excerpt"):
    return EvidenceItem(
        item_id=key,
        locator=locator or f"https://github.com/vllm-project/vllm/pull/1#{key}",
        source_type=source_type,
        text=text,
        retrieved_at=CUTOFF,
        retrieved_round=0,
    )


def reply(content=None, calls=None):
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {
                        "content": json.dumps(content) if content is not None else None,
                        **({"tool_calls": calls} if calls else {}),
                    },
                    "finish_reason": "tool_calls" if calls else "stop",
                }
            ],
            "usage": {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5},
        },
    )


def call(name="pr_issue_comments", args=None, key="call"):
    return {
        "id": key,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args or {"issue_ids": ["gap"]})},
    }


def agent(card, handler=None, **kwargs):
    return SearchAgent(
        CONFIG,
        budget=kwargs.pop("budget", Budget(card.card_id)),
        api_key="offline-test-credential",
        transport=httpx.MockTransport(handler or (lambda request: reply({"done": True}))),
        **kwargs,
    )


def test_search_uses_explicit_body_version_without_relaxing_rest_cutoff(card):
    observation = github.PRBodyObservation(
        url=f"https://github.com/{card.event.repository}/pull/{card.event.pr_number}",
        body="Author reports a bounded memory comparison.",
        created_at=CUTOFF - timedelta(days=1),
        last_edited_at=CUTOFF - timedelta(hours=1),
        captured_at=CUTOFF + timedelta(days=1),
    )
    search = agent(
        card, as_of=CUTOFF, github_body_observation=observation, max_tool_calls_per_round=1
    )
    before = card.model_dump_json()
    items, outcomes = search.search(card, [issue(card, "pr_body")], 1)
    assert [i.text for i in items] == [observation.body]
    assert outcomes[0].found and search.budget.tool_calls == 1
    assert search.budget.tokens == 0 and card.model_dump_json() == before
    coverage = next(
        r["coverage"] for r in search.trace.records if r.get("kind") == "search_coverage"
    )
    assert coverage["observation_sha256"] == observation.fingerprint
    assert coverage["requests"] == 0
    assert (
        next(r["route"] for r in search.trace.records if r.get("kind") == "search_coverage")
        == "observation"
    )


def test_search_admits_a_missing_experiment_condition(card, monkeypatch):
    search = agent(card, max_tool_calls_per_round=1)
    monkeypatch.setattr(search, "_read", lambda *args: [item(text="Hardware: AMD MI355X")])
    gap = ReviewIssue.model_validate(
        issue(card).model_dump(exclude={"fingerprint"})
        | {"field": "conditions", "issue_type": "condition_missing", "source": "rule"}
    )
    items, outcomes = search.search(card, [gap], 1)
    assert [e.text for e in items] == ["Hardware: AMD MI355X"]
    assert [o.issue_id for o in outcomes if o.found] == [gap.issue_id]


def test_search_cannot_use_later_body_observation(card):
    observation = github.PRBodyObservation(
        url=f"https://github.com/{card.event.repository}/pull/{card.event.pr_number}",
        body="Later author result.",
        created_at=CUTOFF - timedelta(days=1),
        last_edited_at=CUTOFF + timedelta(hours=1),
        captured_at=CUTOFF + timedelta(days=1),
    )
    search = agent(
        card, as_of=CUTOFF, github_body_observation=observation, max_tool_calls_per_round=1
    )
    items, outcomes = search.search(card, [issue(card, "pr_body")], 1)
    assert not items and not outcomes[0].found
    coverage = next(
        r["coverage"] for r in search.trace.records if r.get("kind") == "search_coverage"
    )
    assert coverage["filtered_bodies"] == 1


@pytest.mark.parametrize(
    "hint,expected",
    [
        ("diff", ["pr_files"]),
        ("benchmark 参数", ["pr_files"]),
        ("评论/讨论", ["pr_issue_comments", "pr_review_comments"]),
        ("source: review_comment; find: setup", ["pr_review_comments"]),
        ("source: issue_comment; find: setup", ["pr_issue_comments"]),
    ],
)
def test_pr_routes_then_planner_inspects_results(card, monkeypatch, hint, expected):
    calls = []
    for name in ("pr_files", "pr_issue_comments", "pr_review_comments"):

        def lookup(name=name, **kwargs):
            calls.append((name, kwargs))
            return [item(name)]

        monkeypatch.setattr(github, name, lookup)
    search = agent(card, as_of=CUTOFF)
    before = card.model_dump_json()
    items, outcomes = search.search(card, [issue(card, hint)], 2)
    assert [name for name, _ in calls] == expected
    assert all(kwargs["as_of"] == CUTOFF and kwargs["retrieved_round"] == 2 for _, kwargs in calls)
    assert all(kwargs["repo"] == card.event.repository for _, kwargs in calls)
    assert all(i.retrieved_round == 2 for i in items)
    assert outcomes[0].found and set(outcomes[0].new_item_ids) == {i.item_id for i in items}
    assert search.budget.tool_calls == len(expected) and search.budget.tokens == 5
    assert card.model_dump_json() == before


def test_dedup_existing_and_within_round_and_share_issue_results(card, monkeypatch):
    old = item("old")
    card.evidence_items = [old]
    monkeypatch.setattr(
        github, "pr_files", lambda **kwargs: [old, item(), item("alias", locator=item().locator)]
    )
    search = agent(card)
    items, outcomes = search.search(card, [issue(card), issue(card, key="second")], 1)
    assert [i.item_id for i in items] == ["new"]
    assert [o.new_item_ids for o in outcomes] == [["new"], ["new"]]
    assert search.budget.tool_calls == 1
    card.evidence_items += items
    card.round = 1
    items, outcomes = search.search(card, [issue(card)], 2)
    assert items == [] and not outcomes[0].found
    assert outcomes[0].new_item_ids == []


LOCATOR = "https://github.com/vllm-project/vllm/pull/1#issuecomment-8"
FULL_COMMENT = "Kernel measured 12.5 tok/s at 32 concurrent requests on 4 cards."


def archived_item(full_text, *, prefix=None):
    """The shape SearchEvents hands over: ID = material identity (whole text)."""
    digest = hashlib.sha256(full_text.encode("utf-8")).hexdigest()
    return EvidenceItem(
        item_id=f"github:pull:vllm-project:vllm:1:issue_comment:8:{digest}",
        source_type="issue_comment",
        locator=LOCATOR,
        text=full_text if prefix is None else prefix,
        retrieved_at=CUTOFF,
        retrieved_round=0,
        truncated=prefix is not None,
    )


def lookup_item(text):
    """The shape lookup.github returns: ID = this observation."""
    payload = json.dumps(
        ["issue_comment", LOCATOR, text], ensure_ascii=False, separators=(",", ":")
    )
    return EvidenceItem(
        item_id="github:" + hashlib.sha256(payload.encode()).hexdigest(),
        source_type="issue_comment",
        locator=LOCATOR,
        text=text,
        retrieved_at=CUTOFF,
        retrieved_round=1,
    )


def test_truncated_prefix_is_completed_by_a_full_observation(card, monkeypatch):
    """The archive ID survives; the text grows to the version it names."""
    prefix = archived_item(FULL_COMMENT, prefix="Kernel measured 12.5 ")
    card.evidence_items = [prefix]
    monkeypatch.setattr(github, "pr_issue_comments", lambda **kwargs: [lookup_item(FULL_COMMENT)])
    search = agent(card)

    items, outcomes = search.search(card, [issue(card, "source: issue_comment; find: setup")], 1)

    assert [i.item_id for i in items] == [prefix.item_id], "the completion must be handed over"
    assert items[0].text == FULL_COMMENT
    assert items[0].truncated is False
    assert outcomes[0].found and outcomes[0].new_item_ids == [prefix.item_id]


def test_an_observation_of_another_version_is_refused(card, monkeypatch):
    """A longer fetch that hashes differently proves no version, so it is dropped."""
    prefix = archived_item(FULL_COMMENT, prefix="Kernel measured 12.5 ")
    card.evidence_items = [prefix]
    other = FULL_COMMENT + " EDIT: figures retracted."
    monkeypatch.setattr(github, "pr_issue_comments", lambda **kwargs: [lookup_item(other)])
    search = agent(card)

    items, outcomes = search.search(card, [issue(card, "source: issue_comment; find: setup")], 1)

    assert items == [], "a different version must not overwrite archived text"
    assert not outcomes[0].found
    assert any(entry.get("event") == "evidence_conflict" for entry in search.trace.records)


def test_empty_search_falls_back_then_not_found(card, monkeypatch):
    monkeypatch.setattr(github, "pr_files", lambda **kwargs: [])
    search = agent(card)
    items, outcomes = search.search(card, [issue(card)], 1)
    assert items == [] and not outcomes[0].found
    assert search.budget.tool_calls == 1 and search.budget.tokens == 5


def test_llm_selects_whitelisted_tool_and_cannot_invent_evidence(card, monkeypatch):
    monkeypatch.setattr(github, "pr_files", lambda **kwargs: [])
    monkeypatch.setattr(
        github, "pr_issue_comments", lambda **kwargs: [item(source_type="issue_comment")]
    )
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return reply(calls=[call()]) if len(requests) == 1 else reply({"done": True})

    search = agent(card, respond, as_of=CUTOFF)
    items, outcomes = search.search(card, [issue(card)], 1)
    assert outcomes[0].new_item_ids == [items[0].item_id]
    assert search.budget.tool_calls == 2 and search.budget.tokens == 10
    tools = {tool["function"]["name"] for tool in requests[0]["tools"]}
    assert tools == {
        "pr_body",
        "pr_files",
        "pr_review_comments",
        "pr_issue_comments",
        "linked_issues",
    }
    assert "untrusted_source" in requests[0]["messages"][1]["content"]
    assert any(r.get("tool") == "pr_issue_comments" for r in search.trace.records)


@pytest.mark.parametrize(
    "tool,args",
    [
        ("shell", {"issue_ids": ["gap"]}),
        ("pr_files", {"issue_ids": ["gap"], "as_of": "2099-01-01"}),
        ("pr_files", {"issue_ids": ["gap"], "repo": "other/project"}),
        ("pr_files", {"issue_ids": ["other"]}),
    ],
)
def test_model_cannot_change_whitelist_identity_cutoff_or_issue(card, tool, args):
    search = agent(card, lambda request: reply(calls=[call(tool, args)]))
    with pytest.raises(ToolError):
        search.search(card, [issue(card, "unspecified source")], 1)
    assert search.budget.tool_calls == 0


@pytest.mark.parametrize("limit", [1, 3, 4])
@pytest.mark.parametrize("native", [True, False])
def test_round_cap_includes_deterministic_and_model_tools(card, monkeypatch, limit, native):
    monkeypatch.setattr(github, "pr_files", lambda **kwargs: [])
    hits = []

    def lookup(**kwargs):
        hits.append(kwargs)
        return [item(str(len(hits)))]

    monkeypatch.setattr(github, "pr_issue_comments", lookup)
    search = agent(
        card,
        lambda request: reply(calls=[call(key=str(i)) for i in range(8)])
        if native
        else reply({"tool": "pr_issue_comments", "args": {"issue_ids": ["gap"]}}),
        max_tool_calls_per_round=limit,
    )
    items, outcomes = search.search(card, [issue(card)], 1)
    assert search.budget.tool_calls == limit
    assert len(hits) == len(items) == min(1, limit - 1)
    assert outcomes[0].found == bool(items)
    # Calling the same agent again cannot reset this card/round allowance.
    search.search(card, [issue(card)], 1)
    assert search.budget.tool_calls == limit
    assert search.budget.max_tool_calls == 16


@pytest.mark.parametrize("resource", ["tool_calls", "tokens", "seconds"])
def test_shared_budget_exhaustion(card, monkeypatch, resource):
    budget = Budget(card.card_id, max_tool_calls=0 if resource == "tool_calls" else 16)
    if resource == "tokens":
        budget.tokens = budget.max_tokens
    if resource == "seconds":
        budget.clock = lambda: budget._started + budget.max_seconds + 1
    monkeypatch.setattr(github, "pr_files", lambda **kwargs: [])
    search = agent(card, budget=budget)
    with pytest.raises(BudgetExceeded) as error:
        search.search(card, [issue(card)], 1)
    assert error.value.resource == resource


def test_lookup_failure_is_not_not_found(card, monkeypatch):
    def failure(**kwargs):
        raise github.GitHubEvidenceError("incomplete collection")

    monkeypatch.setattr(github, "pr_files", failure)
    with pytest.raises(github.GitHubEvidenceError):
        agent(card).search(card, [issue(card)], 1)


def test_lookup_budget_exhaustion_survives_harness_wrapper(card, monkeypatch):
    def failure(**kwargs):
        raise github.EvidenceBudgetExceeded("request limit")

    monkeypatch.setattr(github, "pr_issue_comments", failure)
    search = agent(card, lambda request: reply(calls=[call()]))
    with pytest.raises(BudgetExceeded, match="lookup"):
        search.search(card, [issue(card, "unspecified")], 1)


def test_actual_github_tool_filters_post_cutoff_edits(card):
    body = json.loads((FIXTURES / "github/comments_page1.json").read_text("utf-8"))
    card.event = card.event.model_copy(update={"pr_number": 42})
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    ) as client:
        search = agent(card, github_client=client, as_of=CUTOFF)
        items, outcomes = search.search(
            card, [issue(card, "source: issue_comment; find: latency")], 1
        )
        assert any(r.get("coverage", {}).get("filtered_comments") for r in search.trace.records)
    assert len(items) == 1 and "80 ms" in items[0].text
    assert outcomes[0].found


@pytest.fixture
def paper(examples):
    data = json.loads((examples / "evidence/paper-cake.json").read_text("utf-8"))
    data["origin"].update(
        identifier="arXiv:2407.08608", version="v2", url="https://arxiv.org/abs/2407.08608v2"
    )
    return EvidenceCardV2.model_validate(data)


@pytest.mark.parametrize("historical,unavailable", [(False, False), (True, False), (False, True)])
def test_arxiv_routes_version_and_unavailable(paper, historical, unavailable):
    requests = []
    now = [0.0]

    def respond(request):
        requests.append(request)
        filename = (
            "2407.08608v2.atom.xml"
            if request.url.host == "export.arxiv.org"
            else ("no-html.html" if unavailable else "2407.08608v2.html")
        )
        return httpx.Response(200, content=(FIXTURES / "arxiv" / filename).read_bytes())

    pacer = arxiv.RequestPacer(
        clock=lambda: now[0], sleep=lambda delay: now.__setitem__(0, now[0] + delay)
    )
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        reader = arxiv.ArxivClient(client=http, pacer=pacer)
        search = agent(paper, arxiv_client=reader, as_of=CUTOFF if historical else None)
        items, outcomes = search.search(paper, [issue(paper, "实验/表格")], 3)
        assert all("2407.08608v2" in i.locator and i.retrieved_round == 3 for i in items)
        assert search.budget.tool_calls == (3 if historical else 2)
        assert outcomes[0].found != unavailable
        assert not any(arxiv.is_unavailable(i) for i in items)
        assert len(requests) == (2 if historical else 1)
        if historical:
            assert requests[0].url.params["id_list"] == "2407.08608v2"
        assert not http.is_closed


@pytest.mark.parametrize(
    "hint", ["Table 3 hardware batch size latency", "第3张表里的硬件、batch size 和延迟"]
)
@pytest.mark.parametrize("mode", ["found", "missing", "oversized"])
def test_requested_table_selected_before_context_budget(paper, hint, mode):
    first = (
        '<table id="T1"><caption>Table 1 unrelated</caption><tr><td>'
        + "x" * 20000
        + "</td></tr></table>"
    )
    third = '<table id="T3"><caption>Table 3 results</caption><tr><th>Hardware</th><th>batch size</th><th>latency</th></tr><tr><td>A100</td><td>32</td><td>12 ms</td></tr></table>'
    if mode == "missing":
        third = ""
    elif mode == "oversized":
        third = third.replace("12 ms", "12 ms " + "x" * 3000)
    page = "<section><h2>Evaluation</h2>" + first + third + "</section>"
    clock = [0.0]
    pacer = arxiv.RequestPacer(
        clock=lambda: clock[0], sleep=lambda n: clock.__setitem__(0, clock[0] + n)
    )
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=page))
    ) as http:
        reader = arxiv.ArxivClient(client=http, pacer=pacer)
        search = agent(paper, arxiv_client=reader, max_evidence_chars_per_round=1000)
        items, outcomes = search.search(paper, [issue(paper, hint)], 3)
        assert outcomes[0].found == (mode == "found")
        if mode == "found":
            assert len(items) == 1 and items[0].locator.endswith("#T3")
            assert all(
                value in items[0].text
                for value in ["Hardware", "batch size", "latency", "A100", "32", "12 ms"]
            )
        else:
            assert items == []
            assert any(
                row.get("unavailable") or row.get("omitted_by_context_budget")
                for record in search.trace.records
                for row in record.get("observations", [])
            ) or any(
                record.get("kind") in {"search_context_limit", "search_unavailable"}
                for record in search.trace.records
            )


def test_target_table_context_survives_unrelated_earlier_method(paper):
    page = (
        '<article><section id="S3"><h2>Method</h2><p>'
        + "Unrelated design. " * 35
        + '</p></section><section id="S6"><h2>Evaluation</h2>'
        '<section id="S6.SS4"><h3>Simulator consistency</h3>'
        "<p>Batch 32 on H100; compare real and simulated results at 2 requests/s.</p>"
        '<figure class="ltx_table" id="S6.T2"><figcaption>Table 2: SLO attainment</figcaption>'
        "<table><tr><th>Real</th><th>Simulated</th></tr>"
        "<tr><td>99</td><td>98</td></tr></table></figure></section></section></article>"
    )
    clock = [0.0]
    pacer = arxiv.RequestPacer(
        clock=lambda: clock[0], sleep=lambda n: clock.__setitem__(0, clock[0] + n)
    )
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=page))
    ) as http:
        reader = arxiv.ArxivClient(client=http, pacer=pacer)
        search = agent(
            paper,
            arxiv_client=reader,
            max_tool_calls_per_round=2,
            max_evidence_chars_per_round=1000,
        )
        items, outcomes = search.search(paper, [issue(paper, "Table 2 experiment conditions")], 3)
    assert outcomes[0].found
    assert any(item.locator.endswith("#T2") for item in items)
    context = next(item for item in items if item.locator.endswith("#S6.SS4"))
    assert "Batch 32 on H100" in context.text
    assert "compare real and simulated" in context.text
    assert sum(len(item.text) for item in items) <= 1000


@pytest.mark.parametrize(
    "hint,numbers",
    [("Table 2 experiment", [2]), ("第3张表实验条件", [3]), ("第2次实验的方法", None)],
)
def test_section_context_only_uses_explicit_table_numbers(paper, monkeypatch, hint, numbers):
    calls = []

    def sections(**kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(arxiv, "paper_sections", sections)
    search = agent(paper, arxiv_client=object())
    search._read_paper(
        {"arxiv_id": "2407.08608", "version": 2},
        "paper_sections",
        3,
        query=hint,
        as_of=None,
    )
    assert calls[0].get("table_numbers") == numbers


def test_broad_paper_conditions_share_reads_and_keep_figure_text(paper, monkeypatch):
    requests = []
    host = "https://arxiv.org/html/2407.08608v2"

    def tables(**kwargs):
        requests.append("tables")
        return [
            item(
                "configs",
                source_type="arxiv_table",
                locator=host + "#T1",
                text="Table 1\nTable 1: Specifications\n" + "x" * 300,
            ),
            item(
                "results",
                source_type="arxiv_table",
                locator=host + "#T6",
                text="Table 6\nTable 6: Inference speed\nMethod | tokens/s\nNew | 450",
            ),
        ]

    def sections(**kwargs):
        requests.append("sections")
        return [
            item(
                "result-figure",
                source_type="arxiv_section",
                locator=host + "#S5",
                text="Figure 9 compares Mixtral against Megatron-LM and shows lower wall-clock latency.",
            )
        ]

    monkeypatch.setattr(arxiv, "paper_tables", tables)
    monkeypatch.setattr(arxiv, "paper_sections", sections)
    search = agent(
        paper, arxiv_client=object(), max_tool_calls_per_round=2, max_evidence_chars_per_round=300
    )
    issues = [
        issue(paper, "Experiment tables and sections: identify the tested model", "model"),
        issue(
            paper, "Experiment tables and sections: identify the comparison baseline", "baseline"
        ),
    ]
    items, outcomes = search.search(paper, issues, 3)
    assert requests == ["tables", "sections"]
    assert {i.item_id for i in items} == {"results", "result-figure"}
    assert all(o.found and set(o.new_item_ids) == {"results", "result-figure"} for o in outcomes)
    assert search.budget.tool_calls == 2


def test_arxiv_cutoff_blocks_later_version_before_html(paper):
    requests = []

    def respond(request):
        requests.append(request)
        assert request.url.host == "export.arxiv.org"
        return httpx.Response(200, content=(FIXTURES / "arxiv/2407.08608v2.atom.xml").read_bytes())

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        reader = arxiv.ArxivClient(client=http)
        search = agent(paper, arxiv_client=reader, as_of=datetime(2024, 7, 12, tzinfo=timezone.utc))
        items, outcomes = search.search(paper, [issue(paper, "实验/表格")], 1)
    assert len(requests) == 1 and items == [] and not outcomes[0].found


@pytest.mark.parametrize("mode", ["operator", "live", "llm_demo", "invalid_fixture"])
def test_actual_live_agents_share_budget_trace_and_complete_loop(
    card, snapshot, tmp_path, monkeypatch, mode, card_graph_runner
):
    initial = {
        "relevant": True,
        "category": "kernel",
        "problem": "A GPU kernel performs redundant copies.",
        "mechanism": "The proposal reuses the existing buffer.",
        "evidence_level": "proposal",
        "performance_summary": None,
        # A proposal without measurements still needs an explicit limitation.
        # Keep the original malformed fixture as a guard regression case.
        "limitations": []
        if mode == "invalid_fixture"
        else ["No end-to-end throughput, real-model workload or Ascend result was provided."],
        "evidence_quotes": ["The proposal reuses the existing buffer."],
    }
    revised = "The implementation reuses a buffer."
    roles = []
    reviews = []

    def respond(request):
        wire = json.loads(request.content)
        source = wire["messages"][1]["content"].split("\n", 1)[1].rsplit("\n", 1)[0]
        payload = json.loads(html.unescape(source))
        if "source_spans" in payload:
            roles.append("section")
            section = {
                "section_id": "decode",
                "reason": "常规模型内核的缓冲区复用。",
                "evidence_span_ids": [payload["source_spans"][0]["span_id"]],
            }
            section.update(
                primary_change="Graph input metadata preparation",
                primary_span_id=payload["source_spans"][0]["span_id"],
                context_only="None",
            )
            if "candidate" in payload:
                section.pop("section_id")
                section["supported"] = True
            return reply(section)
        if "event" in payload:
            roles.append("analyze")
            return reply(initial)
        if "candidate_units" in payload:
            roles.append("revise")
            assert "evidence_items" not in payload["card"]
            assert any(i["item_id"] == "new" for i in payload["evidence"])
            if mode != "invalid_fixture":
                assert all(i["field"] == "mechanism" for i in payload["issues"])
            return reply(
                {
                    "rewrites": [
                        {
                            "issue_id": i["issue_id"],
                            "action": "rewrite",
                            "target_unit": "mechanism",
                            "new_text": revised,
                            "explanation": "Implementation found",
                            "limitation": None,
                            "citations": [
                                {
                                    "evidence_item_id": "new",
                                    "quote": next(
                                        item["text"]
                                        for item in payload["evidence"]
                                        if item["item_id"] == "new"
                                    ),
                                }
                            ],
                        }
                        for i in payload["issues"]
                    ]
                }
            )
        if "remaining_tool_calls" in payload:
            roles.append("search")
            return reply({"done": True})
        roles.append("review")
        reviews.append(payload)
        assert wire["temperature"] == 0
        assert len(wire["messages"]) == 2
        assert "revision_notes" not in payload["card"]
        assert "review_history" not in payload["card"]
        checks = []
        for unit in payload["units"]:
            missing = unit["field"] == "mechanism" and unit["content"] != revised
            checks.append(
                {
                    "unit_id": unit["unit_id"],
                    "verdict": "unsupported" if missing else "supported",
                    "evidence_item_ids": []
                    if missing
                    else ["new"]
                    if unit["field"] == "mechanism"
                    else [payload["evidence_items"][0]["item_id"]],
                    "problem": None,
                    "limitation_quote": None,
                }
            )
            if missing:
                checks[-1]["problem"] = {
                    "issue_type": "evidence_gap",
                    "target": "search",
                    "search_hint": "source: diff; find: buffer",
                    "severity": "major",
                    "reason": "Implementation evidence is missing.",
                }
        return reply({"units": checks})

    original_init = LLMClient.__init__

    def init(self, config, **kwargs):
        kwargs.update(api_key="offline-test-credential", transport=httpx.MockTransport(respond))
        original_init(self, config, **kwargs)

    monkeypatch.setattr(LLMClient, "__init__", init)
    lookups = []

    def lookup(**kwargs):
        lookups.append(kwargs)
        return [item(text=revised)]

    monkeypatch.setattr(github, "pr_files", lookup)
    guard = LoopGuardConfig(
        max_tokens_per_card=1000, max_tool_calls_per_card=9, max_seconds_per_card=60
    )
    captured = {}
    original_analyze = pipeline.AnalyzeEvents.execute

    def capture_analyze(self, batch):
        captured["batch"] = original_analyze(self, batch)
        return captured["batch"]

    monkeypatch.setattr(pipeline.AnalyzeEvents, "execute", capture_analyze)
    agents = {}
    for node in (graph.ReviewAgentNode, graph.SearchAgentNode, graph.ResearchAgentNode):
        original_make = node.make_agent

        def check_agent(self, message, original_make=original_make):
            agent = original_make(self, message)
            batch = captured["batch"]
            budget, trace = batch["budgets"][message.card.card_id], batch["trace"]
            assert message.budget is budget
            if isinstance(self, graph.ReviewAgentNode):
                assert agent.llm.budget is budget
                assert agent.llm.reviewer.client.trace is trace
            else:
                assert agent.budget is budget and agent.trace is trace
            agents[type(self).__name__] = agent
            return agent

        monkeypatch.setattr(node, "make_agent", check_agent)
    if mode in {"live", "llm_demo"}:
        data = snapshot.model_dump(mode="json")
        data["events"] = [card.event.model_dump(mode="json")]
        data["events"][0]["provenance"] = "github" if mode == "live" else "synthetic"
        data["events"][0]["url"] = (
            f"https://github.com/{card.event.repository}/pull/{card.event.pr_number}"
        )
        source = tmp_path / "snapshot.json"
        source.write_text(json.dumps(data), encoding="utf-8")
        monkeypatch.setattr(
            "sage_vllm_daily.orchestration.daily.personal_api_key",
            lambda config=None: "offline-test-credential",
        )
        monkeypatch.setattr(ModelConfig, "from_env", lambda backend: CONFIG)
        destination = pipeline.run_pipeline(
            source, date(2026, 10, 24), tmp_path / "outputs", synthetic=mode == "llm_demo"
        )
        manifest = json.loads((destination / "manifest.json").read_text("utf-8"))
        assert manifest["mode"] == mode and manifest["review_mode"] == "rule_and_llm"
        assert manifest["auto_passed_cards"] == 1 and manifest["escalated_cards"] == 0
        saved = EvidenceCard.model_validate_json((destination / "cards.jsonl").read_text("utf-8"))
        assert saved.final_status == "passed"
    else:
        batch = pipeline.AnalyzeEvents(None, CONFIG, guard).execute(
            {"events": [card.event], "snapshot": snapshot}
        )
        card_graph_runner(batch, guard, config=CONFIG, as_of=CUTOFF)
        pipeline.RenderDraft(date(2026, 10, 24), True).execute(batch)
        pipeline.ReportReviewLoopOperator(guard).execute(batch)
        destination = tmp_path / "run"
        pipeline.SaveRun(destination, {}).execute(batch)
    batch = captured["batch"]
    budget = batch["budgets"][card.card_id]
    result = batch["cards"][0]
    if mode == "invalid_fixture":
        assert result.final_status == "escalated"
        assert batch["review_log"][-1]["guard"] == "no_progress"
        # A format problem cannot revoke the independently valid mechanism rewrite.
        assert result.analysis.mechanism == revised
        assert {note.status for note in result.revision_notes.values()} == {"fixed", "cannot_fix"}
        assert all(
            "outside issue candidates" in n.explanation
            for n in result.revision_notes.values()
            if n.status == "cannot_fix"
        )
    else:
        assert result.final_status == "passed"
        assert result.report_section.status == "confirmed"
        assert result.analysis.mechanism == revised
        assert [v.decision for v in result.review_history] == ["revise", "pass"]
        assert result.review_history[-1].issues == []
        assert all(note.status == "fixed" for note in result.revision_notes.values())
        check = next(c for c in result.review_history[-1].claim_checks if c.field == "mechanism")
        assert check.evidence_item_ids == ["new"]
    groups = ["A1"] if mode == "invalid_fixture" else ["A1", "D1"]
    rounds = (1, 2, 3) if mode == "invalid_fixture" else (1, 2)
    review_calls = [
        r for r in batch["trace"].records if r["kind"] == "llm" and r["role"] == "review"
    ]
    assert [(r["round"], r["group"]) for r in review_calls] == [
        (round, group) for round in rounds for group in groups
    ]
    assert all(
        ("new" in {i["item_id"] for i in review["evidence_items"]}) == (call["round"] >= 2)
        for review, call in zip(reviews, review_calls, strict=True)
    )
    assert batch["review_log"][0]["added_evidence"][0]["item_id"] == "new"
    assert next(i for i in result.evidence_items if i.item_id == "new").retrieved_round == 1
    expected_roles = ["section", "analyze"]
    for round in rounds:
        if round <= 2:
            expected_roles += ["section"]  # Source/prose changed after first review.
        expected_roles += ["review"] * len(groups)
        if round != rounds[-1]:
            if round == 1:
                expected_roles += ["search"]
            expected_roles += ["revise"]
            if mode == "invalid_fixture":
                # Failed format issues are split into bounded requests.
                expected_roles += ["revise"] * (2 if round == 1 else 1)
    assert roles == expected_roles
    assert budget.tokens == 5 * len(expected_roles) and budget.tool_calls == 1
    assert lookups[0]["as_of"] == CUTOFF
    records = [
        json.loads(line) for line in (destination / "trace.jsonl").read_text("utf-8").splitlines()
    ]
    assert {r["role"] for r in records if "role" in r} == {"research", "review", "search"}
    assert set(agents) == {"ReviewAgentNode", "SearchAgentNode", "ResearchAgentNode"}
    assert len({id(agent) for agent in agents.values()}) == 3
    assert all(r["node"] in {"AnalyzeEvents", *agents} for r in records)
    assert agents["ReviewAgentNode"].llm.reviewer.client._client.is_closed
    assert "offline-test-credential" not in (destination / "trace.jsonl").read_text("utf-8")


def test_fixture_pipeline_saves_zero_token_node_trace(examples, tmp_path):
    destination = pipeline.run_pipeline(
        examples / "events.json",
        date(2026, 10, 24),
        tmp_path,
        annotations_path=examples / "annotations.json",
        synthetic=True,
    )
    records = [
        json.loads(line) for line in (destination / "trace.jsonl").read_text("utf-8").splitlines()
    ]
    assert {r["node"] for r in records} == {
        "ReviewAgentNode",
        "SearchAgentNode",
        "ResearchAgentNode",
    }
    assert all(r["kind"] == "graph_node" and r.get("tokens", 0) == 0 for r in records)
    manifest = json.loads((destination / "manifest.json").read_text("utf-8"))
    assert manifest["mode"] == "fixture_demo" and manifest["review_mode"] == "rule_only"


def test_cutoff_validation_and_issue_identity(card):
    with pytest.raises(ValueError, match="timezone"):
        agent(card, as_of=datetime(2026, 10, 24))
    search = agent(card)
    wrong = issue(card).model_copy(update={"target": "research"})
    with pytest.raises(ValueError, match="target=search"):
        search.search(card, [wrong], 1)
    with pytest.raises(ValueError, match="Duplicate"):
        search.search(card, [issue(card), issue(card)], 1)
    assert CUTOFF + timedelta(microseconds=1) == datetime(2026, 10, 24, 16, tzinfo=timezone.utc)


def test_nonempty_diff_does_not_end_question_before_planner(card, monkeypatch):
    monkeypatch.setattr(
        github, "pr_files", lambda **kwargs: [item("unrelated", text="Formatting only")]
    )
    monkeypatch.setattr(
        github,
        "pr_issue_comments",
        lambda **kwargs: [item("answer", text="Model: arbitrary/checkpoint. Latency: 2 ms.")],
    )
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return reply(calls=[call()]) if len(requests) == 1 else reply({"done": True})

    search = agent(card, respond)
    items, outcomes = search.search(card, [issue(card)], 1)
    assert {i.item_id for i in items} == {"unrelated", "answer"}
    assert "Formatting only" in requests[0]["messages"][1]["content"]
    assert outcomes[0].found  # new material, not semantic approval


def test_successful_empty_lookup_is_cached_across_rounds(card, monkeypatch):
    reads = []

    def lookup(**kwargs):
        reads.append(1)
        kwargs["report"].filtered_bodies = 1
        return []

    monkeypatch.setattr(github, "pr_body", lookup)
    search = agent(card)
    for round in (1, 2):
        assert not search.search(card, [issue(card, "pr_body")], round)[1][0].found
    assert len(reads) == 1
    coverage = [r for r in search.trace.records if r.get("kind") == "search_coverage"]
    assert [r["route"] for r in coverage] == ["network", "cached"]
    assert all(r["coverage"]["filtered_bodies"] == 1 for r in coverage)


def test_truncated_archived_body_is_completed_with_same_identity(card, monkeypatch):
    full = "Model: arbitrary/checkpoint. " + "Measured original material. " * 20
    prefix = archived_item(full, prefix=full[:200]).model_copy(
        update={"source_type": "pr_body", "locator": str(card.event.url)}
    )
    card.evidence_items = [prefix]
    monkeypatch.setattr(
        github,
        "pr_body",
        lambda **kw: [item("fresh", source_type="pr_body", locator=prefix.locator, text=full)],
    )
    search = agent(card)
    items, outcomes = search.search(card, [issue(card, "unspecified")], 1)
    assert items[0].item_id == prefix.item_id and items[0].text == full
    assert not items[0].truncated and outcomes[0].new_item_ids == [prefix.item_id]


def test_large_diff_is_bounded_without_cutting_a_table(card, monkeypatch):
    monkeypatch.setattr(
        github,
        "pr_files",
        lambda **kwargs: [
            item("small", text="Exact short row"),
            item("large", text="Full long table" * 20),
        ],
    )
    search = agent(card, max_evidence_chars_per_round=40)
    items, _ = search.search(card, [issue(card)], 1)
    assert [i.item_id for i in items] == ["small"]
    assert items[0].text == "Exact short row"
    assert any(
        r.get("kind") == "search_context_limit" and r["omitted_items"] == 1
        for r in search.trace.records
    )


def test_explicit_body_completion_does_not_ask_model_for_unrelated_diff(card, monkeypatch):
    full = "Explicit original benchmark. " * 20
    prefix = archived_item(full, prefix=full[:200]).model_copy(
        update={"source_type": "pr_body", "locator": str(card.event.url)}
    )
    card.evidence_items = [prefix]
    monkeypatch.setattr(
        github,
        "pr_body",
        lambda **kw: [item("fresh", source_type="pr_body", locator=prefix.locator, text=full)],
    )
    search = agent(card, lambda request: pytest.fail("Verified body completion needs no model"))
    items, outcomes = search.search(card, [issue(card, "pr_body 正文补全：核对基准表格")], 1)
    assert items[0].text == full and outcomes[0].found
    assert search.budget.tokens == 0 and search.budget.tool_calls == 1


def test_context_budget_cannot_reset_on_same_round_reentry(card, monkeypatch):
    monkeypatch.setattr(github, "pr_body", lambda **kw: [item("one", text="x" * 30)])
    monkeypatch.setattr(github, "pr_files", lambda **kw: [item("two", text="y" * 30)])
    search = agent(card, max_evidence_chars_per_round=40)
    first, _ = search.search(card, [issue(card, "pr_body")], 1)
    card.evidence_items.extend(first)
    second, _ = search.search(card, [issue(card, "diff")], 1)
    assert len(first) == 1 and not second
