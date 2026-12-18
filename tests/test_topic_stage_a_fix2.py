"""Offline regressions for original-sentence fidelity and shared I/O deadlines."""

import socket
import threading
from copy import deepcopy

import httpcore
import httpx
import pytest
import test_topic_research_synthesis as fixture
import test_topic_stage_a_regressions as regression
from httpcore._backends.sync import SyncStream

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import evidence_reading, query, report_title, research_synthesis
from sage_vllm_daily.topics.model_budget import CountedModel
from sage_vllm_daily.topics.verification import CitationError, Deadline, ResearchDeadline


@pytest.mark.parametrize(
    "source,claim,excerpt",
    [
        (
            "No evidence supports latency improved by 50%.",
            "Latency improved by 50%.",
            "latency improved by 50%",
        ),
        (
            "If the cache fits, latency improved by 50%.",
            "Latency improved by 50%.",
            "latency improved by 50%",
        ),
        (
            "Latency improved by 50% unless the cache fits.",
            "Latency improved by 50% if the cache fits.",
            None,
        ),
        (
            "Latency improved by 50% only when the cache fits.",
            "Latency improved by 50% when the cache fits.",
            None,
        ),
        ("Latency may improve by 50%.", "Latency improved by 50%.", None),
        ("Latency might improve by 50%.", "Latency improved by 50%.", "improve by 50%"),
        ("Latency could improve by 50%.", "Latency improved by 50%.", None),
        ("时延可能降低 50%。", "时延降低 50%。", "时延可能降低 50%"),
        ("时延有望降低 50%。", "时延降低 50%。", None),
        ("It is false that latency improved by 50%.", "Latency improved by 50%.", None),
        (
            "The claim that latency improved by 50% is false.",
            "Latency improved by 50%.",
            "latency improved by 50%",
        ),
        ("Latency improved by 50% is not supported.", "Latency improved by 50%.", None),
        ("Latency improved by 50% compared to the CPU baseline.", "Latency improved by 50%.", None),
        ("Latency improved by 50% with caching enabled.", "Latency improved by 50%.", None),
        ("Latency decreased by 50% without affecting accuracy.", "Latency decreased by 50%.", None),
        ("If inputs fit, batch size is 32.", "Batch size is 32.", "batch size is 32"),
        ("Batch size is 32.", "Concurrency is 32.", None),
        ("Latency is 10 ms. Throughput is 50 tokens/s.", "Latency is 50 ms.", None),
        (
            "Latency improved by 40% and throughput improved by 50%.",
            "Throughput improved by 40% and latency improved by 50%.",
            None,
        ),
    ],
)
def test_original_sentence_semantics_cannot_be_cropped_or_promoted(source, claim, excerpt):
    paper = {"id": "paper-synthetic", "summary": source}
    reading = fixture.reading(paper)
    if excerpt is not None:
        start = source.index(excerpt)
        reading["excerpts"] = [
            {"field": "summary", "start": start, "end": start + len(excerpt), "text": excerpt}
        ]
    with pytest.raises(CitationError):
        research_synthesis.validate_research_bindings(
            regression.candidate(claim, [paper["id"]]), [reading], [paper]
        )


@pytest.mark.parametrize(
    "source,claim",
    [
        (
            "Latency decreased by 50% without affecting accuracy.",
            "Latency decreased by 50% without affecting accuracy.",
        ),
        ("Latency and throughput improved by 50%.", "Latency and throughput improved by 50%."),
        ("Memory usage improved by 50%.", "Memory usage decreased by 50%."),
        ("Batch size is 32.", "Batch size is 32."),
        ("Latency improved by 50% on A100.", "Latency improved by 50% on A100."),
        ("Throughput increased by 50%.", "吞吐提升 50%。"),
        ("Peak throughput reached 100 tokens/s.", "Peak throughput reached 100 tokens/s."),
        ("Latency improved by 50% if inputs fit.", "If inputs fit, latency improved by 50%."),
        (
            "Latency improved by 50% unless inputs fit.",
            "Latency improved by 50% unless inputs fit.",
        ),
        ("Latency may improve by 50%.", "Latency may improve by 50%."),
        (
            "The claim that latency improved by 50% is false.",
            "The claim that latency improved by 50% is false.",
        ),
        (
            "Latency improved by 50% compared to the CPU baseline.",
            "Latency improved by 50% compared to the CPU baseline.",
        ),
        (
            "Latency improved by 50% with caching enabled.",
            "Latency improved by 50% with caching enabled.",
        ),
        ("Latency improved by 50%.", "待执行验证计划：固定并发为 32，记录时延。"),
        (
            "No latency result. Latency decreased by 12.5% on A100. No throughput result.",
            "Latency decreased by 12.5% on A100.",
        ),
    ],
)
def test_verbatim_results_settings_and_qualified_paraphrases_remain_legal(source, claim):
    paper = {"id": "paper-synthetic", "summary": source}
    candidate = regression.candidate(claim, [paper["id"]])
    if claim.startswith("待执行验证计划"):
        # Experimental inputs belong in the plan paragraph, not the abstract.
        candidate["abstract"] = source
    assert research_synthesis.validate_research_bindings(
        candidate, [fixture.reading(paper)], [paper]
    )


def test_context_is_restored_without_turning_unselected_measurements_into_evidence():
    text = "🙂 Intro. If inputs fit, latency decreased by 12.5% on A100. End."
    paper = {"id": "paper-synthetic", "summary": text}
    reading = fixture.reading(paper)
    selected = "latency decreased by 12.5%"
    start = text.index(selected)
    reading["excerpts"] = [
        {"field": "summary", "start": start, "end": start + len(selected), "text": selected}
    ]
    before = deepcopy(reading)
    bound = research_synthesis._read_sources([reading], [paper], ())
    excerpt = bound[paper["id"]]["excerpts"][0]
    assert excerpt["sentences"] == [
        {"text": selected, "context": " If inputs fit, latency decreased by 12.5% on A100."}
    ]
    assert reading == before
    assert evidence_reading.validate_excerpt_bindings([reading], [paper]) == [reading]
    assert research_synthesis.validate_research_bindings(
        regression.candidate("If inputs fit, latency decreased by 12.5% on A100.", [paper["id"]]),
        [reading],
        [paper],
    )
    reading["excerpts"][0].update(end=start + len("latency"), text="latency")
    with pytest.raises(CitationError):
        research_synthesis.validate_research_bindings(
            regression.candidate(
                "If inputs fit, latency decreased by 12.5% on A100.", [paper["id"]]
            ),
            [reading],
            [paper],
        )


@pytest.mark.parametrize(
    "mode", ["control", "cropped_negative", "cropped_condition", "unless_to_if"]
)
def test_end_to_end_cropped_or_reversed_claim_cannot_obtain_approval(monkeypatch, mode):
    source = {
        "control": "Latency decreased by 50% without affecting accuracy.",
        "cropped_negative": "No evidence supports latency improved by 50%.",
        "cropped_condition": "If the cache fits, latency improved by 50%.",
        "unless_to_if": "Latency improved by 50% unless the cache fits.",
    }[mode]
    claim = source if mode == "control" else "Latency improved by 50%."
    if mode == "unless_to_if":
        claim = "Latency improved by 50% if the cache fits."
    monkeypatch.setattr(fixture, "SUMMARY", source)

    def transform(system, payload, output):
        if evidence_reading.READING_PROMPT in system and mode.startswith("cropped"):
            selected = "latency improved by 50%"
            start = source.index(selected)
            for row in output["readings"]:
                if row["readDepth"] == "abstract_only":
                    row["excerpts"] = [
                        {
                            "field": "summary",
                            "start": start,
                            "end": start + len(selected),
                            "text": selected,
                        }
                    ]
        if research_synthesis.SYNTHESIS_PROMPT in system:
            output["abstract"] = claim
            output["sections"][0]["paragraphs"] = [claim]

    report, calls = regression.replay(monkeypatch, transform)
    if mode == "control":
        assert report["quality"]["status"] == "sufficient"
        assert report["review"]["status"] == "approved"
        synthesis = next(payload for kind, payload in calls if kind == "synthesis")
        review = next(payload for kind, payload in calls if kind == "research_review")
        for payload in (synthesis, review):
            assert all("sentences" in row["excerpts"][0] for row in payload["readings"])
    else:
        assert report["quality"]["status"] != "sufficient"
        assert report["review"]["status"] != "approved"
        assert claim not in report["abstract"]
        assert any(kind == "research_review" for kind, _ in calls)
        assert report["quality"]["bodyProduced"] and report["withdrawnClaims"]
        assert "待人工复核" in report["abstract"]


@pytest.mark.parametrize(
    "sentence,title,expected",
    [
        ("Latency improved by 50% on A100.", "Latency improved by 50%", "fallback"),
        ("Latency improved by 50% with caching enabled.", "Latency improved by 50%", "fallback"),
        ("在 A100 上，吞吐提升 99%。", "吞吐提升 99%", "fallback"),
        ("The claim that latency improved by 50% is false.", "latency improved by 50%", "fallback"),
        (
            "Latency improved by 50% compared to the CPU baseline.",
            "Latency improved by 50%",
            "fallback",
        ),
        ("Latency improved by 50% was not observed.", "Latency improved by 50%", "fallback"),
        ("吞吐提升 99% 未证实。", "吞吐提升 99%", "fallback"),
        ("50% faster if inputs fit.", "50% faster if inputs", "fallback"),
        ("Latency decreased on A100.", "Latency decreased", "fallback"),
        ("启用缓存时，吞吐提升 99%。", "吞吐提升 99%", "fallback"),
        ("与 CPU 基线相比，吞吐提升 99%。", "吞吐提升 99%", "fallback"),
        ("50% faster with caching enabled.", "50% faster with caching", "fallback"),
        ("Latency improved by 50% on A100.", "Latency improved by 50% on A100", "generated"),
        ("50% faster with caching enabled.", "50% faster with caching enabled", "generated"),
        ("在 A100 上，吞吐提升 99%。", "在 A100 上，吞吐提升 99%", "generated"),
        ("50% faster compared to CPU.", "50% faster compared to CPU", "generated"),
        ("50% speedup is false.", "50% speedup is false", "generated"),
        ("吞吐提升 99% 未证实。", "吞吐提升 99% 未证实", "generated"),
        ("50% faster if inputs fit.", "50% faster if inputs fit", "generated"),
        ("Latency decreased on A100.", "Latency decreased on A100", "generated"),
        ("Latency improved by 50% on A100.", "Latency", "generated"),
    ],
)
def test_title_requires_full_hardware_configuration_baseline_and_refutation(
    sentence, title, expected
):
    report = {
        "query": "KV cache",
        "abstract": sentence,
        "sections": [],
        "quality": {"bodyProduced": True, "status": "sufficient"},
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
    assert receipt["status"] == expected
    assert result == ("KV cache" if expected == "fallback" else title)
    assert len(result) <= 32 and report == before


@pytest.mark.parametrize("limit", [15, 5])
@pytest.mark.parametrize("first_delay", [None, 2])
def test_connect_addresses_share_one_deadline_and_close_every_attempt(
    monkeypatch, limit, first_delay
):
    clock, sockets = [0.0], []
    thread_count = threading.active_count()

    class ConnectSocket:
        def __init__(self, *args):
            self.closed = False
            sockets.append(self)

        def settimeout(self, timeout):
            self.timeout = timeout

        def connect(self, address):
            if len(sockets) == 1 and first_delay is not None:
                clock[0] += first_delay
                raise OSError("Synthetic first address unavailable")
            clock[0] += self.timeout
            raise socket.timeout("Synthetic per-address timeout")

        def close(self):
            self.closed = True

    transport = httpx.HTTPTransport()
    transport.handle_request = regression.HTTP_HANDLE_REQUEST.__get__(transport)
    monkeypatch.setattr(query.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(socket, "socket", ConnectSocket)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("192.0.2.1", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("192.0.2.2", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("192.0.2.3", 443)),
        ],
    )
    with httpx.Client(transport=transport, trust_env=False) as client:
        with pytest.raises((ResearchDeadline, ValueError, httpx.ConnectTimeout)):
            query._request(
                client,
                "https://api.github.com/search/issues",
                params={},
                headers={},
                deadline=Deadline(90 if limit == 15 else limit),
            )
    assert clock[0] == limit
    assert [sock.timeout for sock in sockets] == (
        [limit] if first_delay is None else [limit, limit - first_delay]
    )
    assert all(sock.closed for sock in sockets)
    assert query._request_clock.get() is None
    assert threading.active_count() == thread_count


class PartialSocket:
    def __init__(self, clock, delay):
        self.clock, self.delay = clock, delay
        self.timeouts = []
        self.closed = False

    def settimeout(self, timeout):
        self.timeout = timeout

    def send(self, buffer):
        self.timeouts.append(self.timeout)
        self.clock[0] += min(self.delay, self.timeout)
        return max(1, len(buffer) // 2)

    def close(self):
        self.closed = True

    def recv(self, size):
        pytest.fail("Expired write must not start reading a response")


@pytest.mark.parametrize("limit", [15, 5])
@pytest.mark.parametrize("tls", [False, True])
def test_partial_socket_sends_share_deadline_including_after_tls(monkeypatch, limit, tls):
    clock = [0.0]
    raw = PartialSocket(clock, limit - 1)
    encrypted = PartialSocket(clock, limit - 1)
    thread_count = threading.active_count()
    wraps = []

    class OfflineStream(SyncStream):
        def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            if tls:
                # Keep httpcore's real TLS upgrade path. Only wrapping and the
                # returned TLS socket's I/O are replaced by offline doubles.
                return super().start_tls(ssl_context, server_hostname, timeout)
            return self

    def wrap_socket(context, sock, **kwargs):
        wraps.append(sock)
        return encrypted

    class Backend:
        def connect_tcp(self, *args, **kwargs):
            return OfflineStream(raw)

    transport = httpx.HTTPTransport()
    transport._pool._network_backend = Backend()
    transport.handle_request = regression.HTTP_HANDLE_REQUEST.__get__(transport)
    monkeypatch.setattr(query.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(query.socket, "getaddrinfo", lambda *args: pytest.fail("No real DNS"))
    monkeypatch.setattr("ssl.SSLContext.wrap_socket", wrap_socket)
    with httpx.Client(transport=transport, trust_env=False) as client:
        with pytest.raises((ResearchDeadline, ValueError, httpx.WriteTimeout)):
            query._request(
                client,
                "https://api.github.com/search/issues",
                params={},
                headers={},
                deadline=Deadline(90 if limit == 15 else limit),
            )
    sock = encrypted if tls else raw
    assert wraps == ([raw] if tls else [])
    assert clock[0] == limit and sock.timeouts == [limit, 1]
    assert sock.closed and query._request_clock.get() is None
    assert threading.active_count() == thread_count


def test_zero_byte_send_fails_and_closes_instead_of_spinning(monkeypatch):
    clock = [0.0]
    sock = PartialSocket(clock, 0)
    monkeypatch.setattr(sock, "send", lambda buffer: 0)
    with pytest.raises(httpcore.WriteError):
        query._DeadlineStream(SyncStream(sock)).write(b"request", timeout=5)
    assert sock.closed
