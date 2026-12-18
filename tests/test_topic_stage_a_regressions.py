"""Deterministic adversarial replays using only synthetic public evidence."""

import json
from copy import deepcopy

import httpcore
import httpx
import pytest
import test_topic_research_synthesis as fixture
from test_topic_research_quality import research_report

from sage_vllm_daily.agents.harness import BudgetExceeded, LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import (
    evidence_reading,
    query,
    report_title,
    research_synthesis,
    verification,
)
from sage_vllm_daily.topics.evidence_reading import validate_excerpt_bindings
from sage_vllm_daily.topics.model_budget import CountedModel
from sage_vllm_daily.topics.quality import apply_research_quality
from sage_vllm_daily.topics.reports import html_report, reader_safe_url
from sage_vllm_daily.topics.verification import CitationError, Deadline

HTTP_HANDLE_REQUEST = httpx.HTTPTransport.handle_request


def replay(monkeypatch, transform, *, progress=None, verdicts=(True,)):
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0)
    calls = []
    base = fixture.model_responder(calls, verdicts=verdicts)

    def responder(request):
        response = base(request)
        system = json.loads(request.content)["messages"][0]["content"]
        _, payload = fixture.unpack(request)
        output = json.loads(response.json()["choices"][0]["message"]["content"])
        transform(system, payload, output)
        return fixture.response(output)

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(responder),
        api_key="public-fixture-key",
    ) as model:
        report = query.run_query(
            fixture.PUBLIC_QUERY,
            days=7,
            repositories=("vllm-project/vllm",),
            github_token="",
            now=fixture.NOW,
            model=model,
            progress=progress,
            transport=httpx.MockTransport(fixture.frozen_sources),
        )
    return report, calls


@pytest.mark.parametrize("paper_state", ["skipped", "failed", "read_but_unused"])
def test_required_papers_must_be_read_and_used_in_reviewed_body(monkeypatch, paper_state):
    def transform(system, payload, output):
        if evidence_reading.READING_PROMPT in system and paper_state != "read_but_unused":
            for row in output["readings"]:
                if row["readDepth"] == "abstract_only":
                    row.update(readStatus=paper_state, excerpts=[])
        elif research_synthesis.SYNTHESIS_PROMPT in system:
            output["abstractSourceIds"] = [fixture.PR_ID]
            for section in output["sections"]:
                section["sourceIds"] = [fixture.PR_ID]
        elif research_synthesis.REVIEW_PROMPT in system:
            for key in ("questionAssessments", "requirementAssessments"):
                for row in output[key]:
                    row["sourceIds"] = [fixture.PR_ID]

    report, _ = replay(monkeypatch, transform)
    assert report["quality"]["status"] == "limited"
    assert report["review"]["status"] == "needs_revision"
    assert report["prReview"]["status"] == "approved"
    assert report["papers"] and report["sections"] and report["prProgress"]
    reason = "papers_not_cited_in_body" if paper_state == "read_but_unused" else "no_papers_read"
    assert reason in report["quality"]["reasonCodes"]
    assert bool(report["quality"]["evidence"]["papersRead"]) == (paper_state == "read_but_unused")


@pytest.mark.parametrize(
    "fault", ["metadata_only", "forged_excerpt", "unavailable_receipt", "unreviewed_paper"]
)
def test_paper_metadata_and_flags_cannot_satisfy_paper_policy(fault):
    report = research_report()
    if fault == "metadata_only":
        report["papers"][0].pop("excerpts")
    elif fault == "forged_excerpt":
        report["papers"][0]["excerpts"][0]["text"] = "Invented text"
    elif fault == "unavailable_receipt":
        report["paperReview"] = {"status": "unavailable", "papersRead": 100}
    else:
        for row in [
            *report["review"]["questionAssessments"],
            *report["review"]["requirementAssessments"],
        ]:
            row["verdict"] = "needs_evidence"
    apply_research_quality(report)
    assert report["quality"]["status"] != "sufficient"
    assert report["review"]["status"] != "approved"
    if fault in {"metadata_only", "forged_excerpt"}:
        assert report["quality"]["evidence"]["papersRead"] == 0
        assert report["quality"]["status"] == "insufficient"
        assert report["quality"]["evidence"]["directSources"] == 0
    if fault == "unreviewed_paper":
        assert "papers_not_cited_in_body" in report["quality"]["reasonCodes"]


def candidate(claim, ids):
    return {
        "abstract": claim,
        "abstractSourceIds": ids,
        "researchQuestions": ["Evidence?"],
        "sections": [{"title": "Results", "paragraphs": [claim], "sourceIds": ids}],
    }


@pytest.mark.parametrize(
    "source,claim",
    [
        (
            "The cache hit rate improved by 50%. No latency measurement was performed.",
            "Latency improved by 50%.",
        ),
        ("Latency was not measured. Throughput improved by 50%.", "Latency improved by 50%."),
        ("Latency did not improve by 50%.", "Latency improved by 50%."),
        ("没有证据支持时延降低 50%。", "时延降低 50%。"),
        ("Latency improved by 40%, and throughput improved by 50%.", "Latency improved by 50%."),
        ("TTFT improved by 50%.", "TPOT improved by 50%."),
        ("ITL improved by 50%.", "Latency improved by 50%."),
        ("Memory decreased by 50%.", "Throughput improved by 50%."),
        ("Accuracy improved by 50%.", "Speedup improved by 50%."),
        ("Latency increased by 50%.", "Latency improved by 50%."),
        ("If the cache fits, latency improved by 50%.", "Latency improved by 50%."),
        ("Latency improved by 50% on A100.", "Latency improved by 50%."),
        (
            "If the cache fits, latency improved by 50%.",
            "If input is short, latency improved by 50%.",
        ),
        ("Latency improved by 50% only for short prompts.", "Latency improved by 50%."),
        ("Latency improved by 50% when the cache fits.", "Latency improved by 50%."),
        ("Latency improved by up to 50%.", "Latency improved by 50%."),
        ("Latency improved by about 50%.", "Latency improved by 50%."),
        ("The cache hit rate improved.", "Latency improved."),
        ("Performance improved by 50%.", "Performance improved by 50%."),
    ],
)
def test_numeric_and_gain_claims_reject_metric_negation_or_condition_swaps(source, claim):
    paper = {"id": "paper-synthetic", "summary": source}
    with pytest.raises(CitationError):
        research_synthesis.validate_research_bindings(
            candidate(claim, [paper["id"]]), [fixture.reading(paper)], [paper]
        )


@pytest.mark.parametrize(
    "source,claim",
    [
        ("Latency improved by 50%.", "Latency improved by 50%."),
        ("Throughput increased by 50%.", "吞吐提升 50%。"),
        ("Cache hit rate improved by 50%.", "命中率提升 50%。"),
        ("Memory decreased by 50%.", "显存降低 50%。"),
        ("Accuracy improved by 50%.", "精度提升 50%。"),
        ("TTFT improved by 50%.", "TTFT improved by 50%."),
        ("TPOT decreased by 50%.", "TPOT decreased by 50%."),
        ("ITL decreased by 50%.", "ITL decreased by 50%."),
        ("Latency improved by 50% on A100.", "Latency improved by 50% on A100."),
        ("Latency improved by up to 50%.", "Latency improved by up to 50%."),
        (
            "If the cache fits, latency improved by 50%.",
            "If the cache fits, latency improved by 50%.",
        ),
        (
            "Latency improved by 40%, and throughput improved by 50%.",
            "Latency improved by 40%. Throughput improved by 50%.",
        ),
    ],
)
def test_single_excerpt_claims_with_matching_metrics_and_conditions_pass(source, claim):
    paper = {"id": "paper-synthetic", "summary": source}
    assert research_synthesis.validate_research_bindings(
        candidate(claim, [paper["id"]]), [fixture.reading(paper)], [paper]
    )


@pytest.mark.parametrize("same_source", [True, False])
def test_numeric_claim_cannot_pool_metrics_or_numbers_across_excerpts(same_source):
    first, second = "Latency improved by 40%.", "Throughput improved by 50%."
    paper = {"id": "paper-first", "summary": first + " " + second if same_source else first}
    papers = [paper]
    readings = [fixture.reading(paper)]
    if same_source:
        readings[0]["excerpts"] = [
            {"field": "summary", "start": 0, "end": len(first), "text": first},
            {
                "field": "summary",
                "start": len(first) + 1,
                "end": len(paper["summary"]),
                "text": second,
            },
        ]
    else:
        papers.append({"id": "paper-second", "summary": second})
        readings.append(fixture.reading(papers[1]))
    with pytest.raises(CitationError):
        research_synthesis.validate_research_bindings(
            candidate("Latency improved by 50%.", [row["id"] for row in papers]), readings, papers
        )


def test_cross_metric_body_is_rejected_before_a_model_approval_can_release_it(monkeypatch):
    monkeypatch.setattr(
        fixture,
        "SUMMARY",
        fixture.SUMMARY + " Cache hit rate improved by 50%. No latency measurement was performed.",
    )

    def transform(system, payload, output):
        if research_synthesis.SYNTHESIS_PROMPT in system:
            output["abstract"] = "Latency improved by 50%."
            output["sections"][0]["paragraphs"] = [output["abstract"]]

    report, calls = replay(monkeypatch, transform)
    assert report["quality"]["status"] != "sufficient"
    assert report["review"]["status"] != "approved"
    assert "Latency improved by 50%" not in report["abstract"]
    assert any(kind == "research_review" for kind, _ in calls)
    assert report["quality"]["bodyProduced"] and report["withdrawnClaims"]
    assert "待人工复核" in report["abstract"]


@pytest.mark.parametrize(
    "sentence,title",
    [
        ("没有证据支持吞吐提升 99%，因此不能宣称性能突破。", "吞吐提升 99%"),
        ("未证实时延降低 50%。", "时延降低 50%"),
        ("无法保证吞吐提升 99%。", "吞吐提升 99%"),
        ("尚未观察到吞吐提升 99%。", "吞吐提升 99%"),
        ("并未实现吞吐提升 99%。", "吞吐提升 99%"),
        ("假设吞吐提升 99%，还需要测量。", "吞吐提升 99%"),
        ("若吞吐提升 99%，再进行验证。", "吞吐提升 99%"),
        ("在缓存足够大时，吞吐提升 99%。", "吞吐提升 99%"),
        ("假设可以成立；吞吐提升 99%。", "吞吐提升 99%"),
        ("No evidence supports throughput improved by 99%.", "throughput improved by 99%"),
        ("Latency improved by 50% if inputs fit.", "Latency improved by 50%"),
        ("We cannot guarantee a 50% speedup.", "50% speedup"),
        ("The 50% speedup is unverified.", "50% speedup"),
        ("The 50% speedup was not measured.", "50% speedup"),
    ],
)
def test_short_title_cannot_drop_sentence_negation_or_qualifiers(sentence, title):
    report = {
        "query": "KV cache",
        "quality": {"bodyProduced": True, "status": "limited"},
        "abstract": sentence,
        "sections": [],
    }
    before = deepcopy(report)
    deadline = Deadline()
    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(lambda _: fixture.response({"title": title})),
        api_key="public-fixture-key",
    ) as model:
        result, receipt = report_title.generate_short_title(
            report, CountedModel(model, deadline), deadline
        )
    assert receipt["status"] == "fallback"
    assert result == "KV cache" and len(result) <= 32
    assert report == before


def test_short_title_may_retain_the_entire_qualified_claim():
    report = {
        "query": "KV cache",
        "quality": {"bodyProduced": True},
        "abstract": "未证实吞吐提升 99%。",
        "sections": [],
    }
    deadline = Deadline()
    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(lambda _: fixture.response({"title": "未证实吞吐提升 99%"})),
        api_key="public-fixture-key",
    ) as model:
        _, receipt = report_title.generate_short_title(
            report, CountedModel(model, deadline), deadline
        )
    assert receipt["status"] == "generated"


def retained_gap(system, payload, output):
    if query.SYNTHESIS_PROMPT in system:
        output["gaps"] = [
            {
                "title": "Buffer handoff limit",
                "observation": "Only an author excerpt was read.",
                "question": "Which constraints remain?",
                "validation": "Pending paired test.",
                "sourceIds": [fixture.PR_ID],
            }
        ]
    elif verification.REVIEW_PROMPT in system:
        output["gapAssessments"] = [
            {**binding, "verdict": "supported", "reason": "Bound to author excerpt."}
            for binding in payload["requiredGapBindings"]
        ]


def assert_retained_material(report):
    assert report["gaps"] and report["prProgress"][0]["status"] == "reviewed"
    assert report["prDecisions"] and report["references"]
    assert report["prReview"]["status"] == "approved"
    assert report["prReview"]["gapAssessments"][0]["verdict"] == "supported"
    assert report["quality"]["status"] != "sufficient"
    assert report["review"]["status"] != "approved"


def test_timeout_after_pr_review_preserves_gap_summary_and_original_receipt(monkeypatch):
    saved = {}
    original = query._ResearchWorkflow._run_pr

    def run_pr(workflow):
        result = original(workflow)
        saved.update(
            workflow=workflow,
            before=deepcopy(result),
            receipt=deepcopy(workflow._pr_review_receipt()),
        )
        return result

    def progress(stage):
        if stage == "reading_evidence":
            saved["workflow"].deadline.expires = 0

    monkeypatch.setattr(query._ResearchWorkflow, "_run_pr", run_pr)
    report, _ = replay(monkeypatch, retained_gap, progress=progress)
    assert_retained_material(report)
    assert report["gaps"] == saved["before"]["gaps"]
    assert report["prReview"] == saved["receipt"]
    assert report["researchProcess"]["stopReason"] == "deadline"
    assert report["researchProcess"]["completedStages"] == ["pr_analysis"]
    assert report["researchProcess"]["unfinishedStage"] == "reading_evidence"


def test_review_failure_retains_written_body_references_and_review_attempts(monkeypatch):
    def transform(system, payload, output):
        retained_gap(system, payload, output)
        if research_synthesis.REVIEW_PROMPT in system:
            raise httpx.ReadTimeout("Synthetic reviewer failure")

    report, _ = replay(monkeypatch, transform)
    assert_retained_material(report)
    assert report["sections"] and report["abstract"] and report["evidenceReadings"]
    assert len(report["researchSynthesis"]["checks"]) == 2
    assert all(row["status"] == "unavailable" for row in report["researchSynthesis"]["checks"])
    assert "research_draft" in report["researchProcess"]["completedStages"]


def test_budget_exhaustion_during_revision_preserves_last_draft_and_first_review(monkeypatch):
    def transform(system, payload, output):
        retained_gap(system, payload, output)
        if research_synthesis.SYNTHESIS_PROMPT in system and "previousDraft" in payload:
            raise BudgetExceeded("seconds", {"seconds": 66})

    report, _ = replay(monkeypatch, transform, verdicts=(False,))
    assert_retained_material(report)
    assert report["sections"] and report["abstract"]
    assert report["researchSynthesis"]["checks"][0]["status"] == "needs_revision"
    assert report["researchProcess"]["model_attempts"] <= 10
    attempts = report["researchProcess"]["modelAttempts"]
    assert any(
        row["status"] == "budget_exhausted" and row["stage"] == "topic-research-revision"
        for row in attempts
    )
    assert attempts[-1]["status"] == "complete"  # Later title generation still has a chance.
    assert report["researchSynthesis"]["revisionUsed"] is True
    assert report["researchSynthesis"]["evidenceSynthesisStatus"] == "needs_revision"
    assert report["researchProcess"]["unfinishedStage"] == "revising_research"
    assert report["researchProcess"]["stopReason"] == "review_unavailable"


class TimedNetworkStream:
    """Use real HTTPX HTTP/1.1 parsing; only network I/O and time are virtual."""

    def __init__(self, clock, events):
        self.clock, self.events = clock, list(events)
        self.timeouts = []
        self.closed = False

    def wait(self, delay, timeout):
        self.timeouts.append(timeout)
        self.clock[0] += min(delay, timeout)
        if delay >= timeout:
            raise httpcore.ReadTimeout("Shared request deadline")

    def read(self, max_bytes, timeout=None):
        delay, data = self.events.pop(0)
        self.wait(delay, timeout)
        return data

    def write(self, buffer, timeout=None):
        assert timeout > 0

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.wait(0.5, timeout)
        return self

    def close(self):
        self.closed = True

    def get_extra_info(self, info):
        return None


class TimedNetworkBackend:
    def __init__(self, stream):
        self.stream = stream

    def connect_tcp(self, host, port, timeout=None, **kwargs):
        self.stream.wait(0.5, timeout)
        return self.stream


@pytest.mark.parametrize("mode,limit", [("chunks", 15), ("headers", 15), ("global", 5)])
def test_true_httpx_network_io_shares_connect_header_and_chunk_deadline(monkeypatch, mode, limit):
    clock = [0.0]
    monkeypatch.setattr(query.time, "monotonic", lambda: clock[0])
    header = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n"
    events = [(0, header), (13, b"a"), (14, b"b")]
    if mode == "headers":
        events = [(13, b"HTTP/1.1 200 OK\r\n"), (14, b"Content-Length: 2\r\n\r\nab")]
    elif mode == "global":
        events = [(1, header), (2, b"a"), (14, b"b")]
    stream = TimedNetworkStream(clock, events)
    transport = httpx.HTTPTransport()
    transport._pool._network_backend = TimedNetworkBackend(stream)
    # Restore HTTP parsing only for this transport; its fake backend cannot open
    # sockets. The suite's real-network guard stays active for every other client.
    transport.handle_request = HTTP_HANDLE_REQUEST.__get__(transport)
    deadline = Deadline(limit)
    with httpx.Client(transport=transport) as client:
        with pytest.raises(httpx.ReadTimeout):
            query._request(
                client,
                "https://api.github.com/search/issues",
                params={},
                headers={},
                deadline=deadline,
            )
    assert clock[0] == limit
    assert stream.closed
    assert stream.timeouts[-1] == 1
    assert stream.timeouts[0] == limit and stream.timeouts[1] == limit - 0.5


def test_httpx_bounded_stream_can_succeed_and_reuse_connection_with_a_new_budget(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(query.time, "monotonic", lambda: clock[0])
    header = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n"
    stream = TimedNetworkStream(
        clock,
        [
            (0, header),
            (1, b"a"),
            (1, b"b"),
            (0, header),
            (14, b"a"),
            (14, b"b"),
        ],
    )
    transport = httpx.HTTPTransport()
    transport._pool._network_backend = TimedNetworkBackend(stream)
    transport.handle_request = HTTP_HANDLE_REQUEST.__get__(transport)
    with httpx.Client(transport=transport) as client:
        assert (
            query._request(client, "https://api.github.com/search/issues", params={}, headers={})
            == b"ab"
        )
        assert clock[0] == 3
        assert query._request_clock.get() is None
        with pytest.raises(httpx.ReadTimeout):
            query._request(client, "https://api.github.com/search/issues", params={}, headers={})
        assert query._request_clock.get() is None
    assert clock[0] == 18 and stream.timeouts[-1] == 1 and stream.closed


def test_unbounded_injected_stream_is_rejected_before_any_blocking_read():
    class Unbounded(httpx.SyncByteStream):
        def __iter__(self):
            pytest.fail("A stream without timed network I/O must not be read")

    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=Unbounded()))
    ) as client:
        with pytest.raises(ValueError, match="request budget"):
            query._request(client, "https://api.github.com/search/issues", params={}, headers={})


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org/\x7ffoo",
        "https://example.org/\x80foo",
        "https://example.org/\x9ffoo",
        "https://@example.org/",
        "https://user:@example.org/",
        "https://:@example.org/",
    ],
)
def test_reader_url_rejects_all_controls_and_any_userinfo(url):
    assert reader_safe_url(url) is None
    assert 'href="' + url not in html_report(
        {"references": [{"id": "ref", "url": url, "title": "Source"}]}
    )


def test_reader_url_keeps_and_escapes_ordinary_quotes():
    url = 'https://example.org/?q="quoted"&x=<a>'
    assert reader_safe_url(url) == url
    output = html_report({"references": [{"id": "ref", "url": url, "title": "Source"}]})
    assert 'href="https://example.org/?q=&quot;quoted&quot;&amp;x=&lt;a&gt;"' in output


@pytest.mark.parametrize("overlap", [False, True])
def test_duplicate_excerpt_within_one_source_is_rejected_but_distinct_slices_pass(overlap):
    paper = {"id": "paper-synthetic", "summary": "Prefill writes state. Decode reuses it."}
    row = fixture.reading(paper)
    row["excerpts"].append(deepcopy(row["excerpts"][0]))
    with pytest.raises(CitationError, match="duplicate"):
        validate_excerpt_bindings([row], [paper])
    second_start = 15 if overlap else 21
    row["excerpts"] = [
        {"field": "summary", "start": 0, "end": 21, "text": paper["summary"][:21]},
        {
            "field": "summary",
            "start": second_start,
            "end": len(paper["summary"]),
            "text": paper["summary"][second_start:],
        },
    ]
    assert validate_excerpt_bindings([row], [paper]) == [row]
