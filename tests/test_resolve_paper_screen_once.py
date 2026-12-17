"""Synthetic offline acquisition/model replies; exercise the real /1 engine and ledger."""

import argparse
import copy
import gzip
import html
import io
import json
import socket
import ssl
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from sage_vllm_daily import http_deadline
from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import BACKENDS, ModelConfig
from sage_vllm_daily.contracts.paper_screening import (
    _read_ref,
    _validate_journal,
    _verified_source_snapshot,
    canonical,
    load_items,
    sha,
    validate_decision,
    validate_selection,
)
from sage_vllm_daily.lookup import arxiv
from sage_vllm_daily.operators.search import _paper_screen_sources as sources
from sage_vllm_daily.operators.search import paper_high_value as operator
from sage_vllm_daily.orchestration import paper_screening as recovery

CONFIG = ModelConfig(BACKENDS["opencode-go"], "synthetic-offline-model", provider="opencode-go")
TEXT = "The scheduler prepares cache before dispatch. Measured latency is 100 ms on one device."
_HTTP_HANDLE_REQUEST = httpx.HTTPTransport.handle_request
LEGACY_NO_MATERIAL_REASON = "只有摘要或同版方法与验证材料不可用，不能按宣传判定价值。"
LEGACY_FAILED_REASON = "模型回复或逐字来源绑定未通过，保留原失败记录待核。"


def legacy_pending_journal(tmp_path, monkeypatch, *, no_material=True, day="2026-12-07"):
    path = original(tmp_path, monkeypatch, missing=(0,) if no_material else (), day=day)
    audit, inputs = validate(path)
    audit.pop("review_checklist", None)  # Historical /1 archives predate this optional field.
    row = audit["decisions"][0]
    ref = row["attempt_journal_refs"][0]
    journal_path = Path(ref["path"])
    journal = json.loads(journal_path.read_bytes())
    assert bool(journal["calls"]) == (not no_material)
    del journal["reply_context"]
    row["reason"] = journal["decision"]["reason"] = (
        LEGACY_NO_MATERIAL_REASON if no_material else LEGACY_FAILED_REASON
    )
    journal_path.write_bytes(canonical(journal))
    ref["sha256"] = sha(journal_path.read_bytes())
    for entry in audit["journal_refs"]:
        if entry["path"] == ref["path"]:
            entry["sha256"] = ref["sha256"]
    audit["files_sha256"][ref["path"]] = ref["sha256"]
    path.write_bytes(canonical(audit))
    return path, audit, inputs, ref, journal


@pytest.mark.parametrize("day", ["2026-12-07", "2026-12-04", "2026-12-03"])
@pytest.mark.parametrize("no_material", [True, False])
def test_legacy_pending_journal_can_refresh(tmp_path, monkeypatch, day, no_material):
    from test_daily_guidance_entrypoint import scheduler

    path, audit, _, ref, journal = legacy_pending_journal(
        tmp_path, monkeypatch, no_material=no_material, day=day
    )
    journal_path = Path(ref["path"])
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    validate(path)
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    calls = model(monkeypatch)
    requests = http_sources(monkeypatch, lambda req: httpx.Response(200, content=html_body()))
    result = resolve(path, tmp_path, refresh_sources="missing")
    new, inputs = validate(result)
    assert new["status"] == "complete" and len(calls) == 1
    assert len(requests) == int(no_material)
    scheduler.validate_normal_paper_recovery(
        result,
        sha(result.read_bytes()),
        {
            "path": str(path),
            "sha256": sha(path.read_bytes()),
            "mode": "normal",
            "status": "pending",
            "pending_card_ids": audit["pending_card_ids"],
        },
        day=new["day"],
        collection=Path(inputs["collection"]["path"]),
        generator_src=Path(__file__).resolve().parents[1] / "src",
        data_root=tmp_path,
    )
    if no_material:
        # Rehashing a modified old decision still cannot make its historical replay valid.
        historical_ref = new["decisions"][0]["superseded_usage_refs"][0]
        assert historical_ref["candidate_inputs_ref"] == audit["inputs_ref"]
        journal["decision"]["reason"] = "篡改历史判断。"
        journal_path.write_bytes(canonical(journal))
        historical_ref["sha256"] = sha(journal_path.read_bytes())
        with pytest.raises(ValueError, match="journal_reply_decision"):
            _validate_journal(historical_ref, None, None)
        forged = {**historical_ref, "candidate_inputs_ref": new["inputs_ref"]}
        with pytest.raises(ValueError, match="journal_candidate_fingerprint"):
            _validate_journal(forged, None, None)


@pytest.mark.parametrize(
    "change",
    [
        {"status": "exclude"},
        {"status": "keep"},
        {"impact": "local"},
        {"support": "direct"},
        {"novelty": "independent"},
        {"citations": [{"quote": "forged"}]},
        {"quotes": ["forged"]},
        {"mechanism": "forged"},
        {"boundary": "forged"},
        {"reason": "随意篡改的理由。"},
        {"reason": ""},
    ],
)
@pytest.mark.parametrize("no_material", [True, False])
def test_legacy_pending_journal_tampering_rejected(tmp_path, monkeypatch, change, no_material):
    _, _, inputs, ref, journal = legacy_pending_journal(
        tmp_path, monkeypatch, no_material=no_material
    )
    journal["decision"].update(change)
    journal_path = Path(ref["path"])
    journal_path.write_bytes(canonical(journal))
    ref["sha256"] = sha(journal_path.read_bytes())
    with pytest.raises(ValueError, match="^paper_selection_journal_reply_decision$"):
        _validate_journal(ref, None, None, candidate=next(iter(inputs["candidates"].values())))


@pytest.mark.parametrize(
    ("no_material", "wrong_reason"),
    [(True, LEGACY_FAILED_REASON), (False, LEGACY_NO_MATERIAL_REASON)],
    ids=["no-material-with-failed-reason", "failed-with-no-material-reason"],
)
def test_legacy_pending_journal_crossed_reasons_rejected(
    tmp_path, monkeypatch, no_material, wrong_reason
):
    path, audit, inputs, ref, journal = legacy_pending_journal(
        tmp_path, monkeypatch, no_material=no_material
    )
    candidate = next(iter(inputs["candidates"].values()))
    assert candidate["substantive_sources"] == (not no_material)
    assert bool(journal["calls"]) == (not no_material)
    validate(path)
    audit["decisions"][0]["reason"] = journal["decision"]["reason"] = wrong_reason
    journal_path = Path(ref["path"])
    journal_path.write_bytes(canonical(journal))
    ref["sha256"] = sha(journal_path.read_bytes())
    for entry in audit["journal_refs"]:
        if entry["path"] == ref["path"]:
            entry["sha256"] = ref["sha256"]
    audit["files_sha256"][ref["path"]] = ref["sha256"]
    path.write_bytes(canonical(audit))
    with pytest.raises(ValueError, match="^paper_selection_journal_reply_decision$"):
        _validate_journal(ref, None, None, candidate=candidate)
    with pytest.raises(ValueError, match="^paper_selection_journal_reply_decision$"):
        validate(path)


def test_new_pending_journal_reason_stays_strict(tmp_path, monkeypatch):
    path = original(tmp_path, monkeypatch, missing=(0,))
    audit, inputs = validate(path)
    ref = audit["decisions"][0]["attempt_journal_refs"][0]
    journal_path = Path(ref["path"])
    journal = json.loads(journal_path.read_bytes())
    assert "reply_context" in journal
    journal["decision"]["reason"] = LEGACY_NO_MATERIAL_REASON
    journal_path.write_bytes(canonical(journal))
    ref["sha256"] = sha(journal_path.read_bytes())
    with pytest.raises(ValueError, match="^paper_selection_journal_reply_decision$"):
        _validate_journal(ref, None, None, candidate=next(iter(inputs["candidates"].values())))


@pytest.mark.parametrize("status", ["pending", "keep", "exclude"])
def test_legacy_model_decision_reason_stays_strict(tmp_path, monkeypatch, status):
    path = original(tmp_path, monkeypatch, pending={0: status})
    audit, inputs = validate(path)
    ref = audit["decisions"][0]["attempt_journal_refs"][0]
    journal_path = Path(ref["path"])
    journal = json.loads(journal_path.read_bytes())
    del journal["reply_context"]
    journal["decision"]["reason"] = LEGACY_FAILED_REASON
    journal_path.write_bytes(canonical(journal))
    ref["sha256"] = sha(journal_path.read_bytes())
    with pytest.raises(ValueError, match="^paper_selection_journal_reply_decision$"):
        _validate_journal(ref, None, None, candidate=next(iter(inputs["candidates"].values())))


@pytest.mark.parametrize(
    "change", ["index-only", "context-and-index", "decision-only", "reply-decision-and-index"]
)
def test_interrupted_index_context_and_trace_binding(tmp_path, monkeypatch, change):
    path = original(tmp_path, monkeypatch)
    calls = model(monkeypatch, "pending")
    actual = recovery.screen_one_candidate

    def interrupted(*args, **kwargs):
        actual(*args, **kwargs)
        raise KeyboardInterrupt("sealed, not published")

    monkeypatch.setattr(recovery, "screen_one_candidate", interrupted)
    with pytest.raises(KeyboardInterrupt):
        resolve(path, tmp_path)
    operation = tmp_path / "paper-screen-resolve"
    journal_path = next(operation.rglob("attempt-*.json"))
    index_path = next(
        p for p in operation.rglob("journal-index/*.json") if ".started." not in p.name
    )
    started_path = index_path.with_suffix(".started.json")
    started = started_path.read_bytes()
    journal = json.loads(journal_path.read_bytes())
    index = json.loads(index_path.read_bytes())
    trace = canonical(journal["calls"][0]["trace"])
    assert journal["calls"][0]["trace"][0]["reply_sha256"] == sha(
        journal["calls"][0]["reply"].encode()
    )
    if change == "index-only":
        index["sha256"] = "0" * 64
    else:
        if change == "context-and-index":
            journal["reply_context"]["omitted_source_ids"] = ["forged"]
        elif change == "decision-only":
            journal["decision"].update(status="exclude", impact="local")
        else:
            reply = json.loads(journal["calls"][0]["reply"])
            reply.update(status="exclude", impact="local")
            journal["calls"][0]["reply"] = json.dumps(reply)
            journal["decision"].update(status="exclude", impact="local")
        journal_path.write_bytes(canonical(journal))
        index["sha256"] = sha(journal_path.read_bytes())
    index_path.write_bytes(canonical(index))
    monkeypatch.setattr(recovery, "screen_one_candidate", actual)
    errors = {
        "index-only": "reference_changed",
        "context-and-index": "journal_reply_context",
        "decision-only": "journal_reply_decision",
        "reply-decision-and-index": "journal_reply_trace",
    }
    with pytest.raises(ValueError, match=errors[change]):
        resolve(path, tmp_path, output="tampered")
    assert canonical(journal["calls"][0]["trace"]) == trace
    assert started_path.read_bytes() == started and len(calls) == 1


def test_absolute_deadline_covers_child_dns_and_reaps_process(monkeypatch):
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _HTTP_HANDLE_REQUEST)
    monkeypatch.setattr(http_deadline, "_DNS_PROGRAM", "import time; time.sleep(0.36)")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("parent DNS forbidden"))
    monkeypatch.setattr(
        socket.socket, "connect", lambda *a: pytest.fail("external connect forbidden")
    )
    actual_popen, children = subprocess.Popen, []

    def spawn(*args, **kwargs):
        child = actual_popen(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", spawn)
    baseline = set(threading.enumerate())
    with httpx.Client(trust_env=False) as client:
        backend = client._transport._pool._network_backend
        request = client.build_request("GET", "http://offline.invalid/", timeout=1)
        started = time.monotonic()
        with pytest.raises(httpx.TimeoutException, match="absolute_deadline"):
            with http_deadline.stream_before(client, request, started + 0.12) as (_, chunks):
                list(chunks)
        elapsed = time.monotonic() - started
        assert client._transport._pool._network_backend is backend
    assert elapsed < 0.20 and len(children) == 1
    assert children[0].poll() is not None
    assert set(threading.enumerate()) == baseline


def test_dns_timeout_preserves_unknown_billing_without_resend(tmp_path, monkeypatch):
    path = original(tmp_path, monkeypatch)
    _, inputs = validate(path)
    cid, candidate = next(iter(inputs["candidates"].items()))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _HTTP_HANDLE_REQUEST)
    monkeypatch.setattr(http_deadline, "_DNS_PROGRAM", "import time; time.sleep(0.36)")
    monkeypatch.setattr(
        socket.socket, "connect", lambda *a: pytest.fail("external connect forbidden")
    )
    # Keep certificate-store/transport construction outside the DNS deadline,
    # as in the adjacent real-transport deadline test. The actual 120 ms DNS
    # deadline, 200 ms elapsed bound, billing and no-resend assertions stay exact.
    with httpx.Client(trust_env=False) as transport_client:
        monkeypatch.setattr(
            operator,
            "LLMClient",
            lambda config, **kwargs: LLMClient(
                replace(config, proxy=None),
                client=transport_client,
                api_key="synthetic-credential",
                **kwargs,
            ),
        )
        baseline = set(threading.enumerate())
        started = time.monotonic()
        row, calls = operator._judge(
            cid, candidate, CONFIG, [], tmp_path, max_attempts=1, deadline=started + 0.12
        )
        assert time.monotonic() - started < 0.20
    assert row["status"] == "pending" and len(calls) == 1
    assert calls[0]["usage"]["requests"] == 1
    assert calls[0]["billing"]["missing_request_count"] == 1
    assert set(threading.enumerate()) == baseline


@pytest.mark.parametrize("stage", ["headers", "body", "trickle", "pooled-headers"])
def test_real_httpcore_socketpair_deadline_and_cleanup(monkeypatch, stage):
    from httpcore._backends.sync import SyncBackend, SyncStream

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _HTTP_HANDLE_REQUEST)
    receiver, sender = socket.socketpair()
    done = threading.Event()
    baseline = set(threading.enumerate())

    def connect(*args, **kwargs):
        return SyncStream(receiver)

    # Same explicit transport injection for an ordinary warm-up and bounded send.
    monkeypatch.setattr(SyncBackend, "connect_tcp", connect)
    monkeypatch.setattr(http_deadline._DeadlineBackend, "connect_tcp", connect)

    def serve():
        try:
            sender.recv(65536)
            if stage == "pooled-headers":
                sender.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK")
                sender.recv(65536)
            elif stage in {"body", "trickle"}:
                sender.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\n")
            if stage == "trickle":
                for _ in range(10):
                    if done.wait(0.04):
                        break
                    sender.sendall(b"  ")
            else:
                done.wait(1)
        except OSError:
            pass

    server = threading.Thread(target=serve)
    server.start()
    try:
        with httpx.Client(trust_env=False, timeout=1) as client:
            if stage == "pooled-headers":
                assert client.get("http://offline.invalid/").text == "OK"
            request = client.build_request("GET", "http://offline.invalid/", timeout=1)
            started = time.monotonic()
            with pytest.raises(httpx.HTTPError):
                with http_deadline.stream_before(client, request, started + 0.12) as (_, chunks):
                    list(chunks)
            assert time.monotonic() - started < 0.20
    finally:
        done.set()
        sender.close()
        receiver.close()
        server.join(1)
    assert set(threading.enumerate()) == baseline


def test_multiple_address_connects_share_deadline(monkeypatch):
    from httpcore import ConnectTimeout

    addresses = [
        [socket.AF_INET, socket.SOCK_STREAM, 6, "", ["192.0.2.1", 80]],
        [socket.AF_INET, socket.SOCK_STREAM, 6, "", ["192.0.2.2", 80]],
    ]
    monkeypatch.setattr(http_deadline, "_resolve_addresses", lambda *a: addresses)
    sockets = []

    class Socket:
        def __init__(self, *args):
            self.closed = False
            sockets.append(self)

        def settimeout(self, timeout):
            self.timeout = timeout

        def setsockopt(self, *args):
            pass

        def connect(self, address):
            time.sleep(min(0.08, self.timeout))
            raise socket.timeout("offline")

        def close(self):
            self.closed = True

    monkeypatch.setattr(socket, "socket", Socket)
    registered = []
    started = time.monotonic()
    backend = http_deadline._DeadlineBackend(started + 0.12, registered.append)
    with pytest.raises(ConnectTimeout):
        backend.connect_tcp("offline.invalid", 80, timeout=1)
    assert time.monotonic() - started < 0.20 and len(sockets) == len(registered) == 2
    assert 0 < sockets[1].timeout < sockets[0].timeout and all(s.closed for s in sockets)


def test_child_dns_success_never_calls_parent_dns(monkeypatch):
    monkeypatch.setattr(
        http_deadline, "_DNS_PROGRAM", 'print(\'[[2, 1, 6, "", ["192.0.2.1", 80]]]\')'
    )
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("parent DNS forbidden"))
    baseline = set(threading.enumerate())
    addresses = http_deadline._resolve_addresses("offline.invalid", 80, time.monotonic() + 1)
    assert addresses[0][4] == ["192.0.2.1", 80]
    assert set(threading.enumerate()) == baseline


def test_child_dns_does_not_inherit_credentials_or_proxies(monkeypatch):
    names = (
        "OPENCODE_GO_API_KEY",
        "LONGCAT_API_KEY",
        "SAGE_CODEX_API_KEY",
        "SYNTHETIC_API_KEY",
        "SYNTHETIC_TOKEN",
        "SYNTHETIC_SECRET",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    )
    for name in names:
        monkeypatch.setenv(name, "synthetic-sentinel")
    monkeypatch.setattr(
        http_deadline,
        "_DNS_PROGRAM",
        "import json, os, sys\n"
        "assert sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode\n"
        f"print(json.dumps({{name: name in os.environ for name in {names!r}}}))",
    )
    child_environment = http_deadline._resolve_addresses(
        "offline.invalid", 80, time.monotonic() + 1
    )
    assert child_environment == dict.fromkeys(names, False)


def test_timer_start_failure_restores_backend_for_next_serial_request(monkeypatch):
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _HTTP_HANDLE_REQUEST)
    reached = []

    def connect(backend, *args, **kwargs):
        reached.append(backend)
        raise http_deadline.ConnectError("original backend reached")

    def start(timer):
        raise RuntimeError("synthetic thread alloc failure")

    monkeypatch.setattr(http_deadline.SyncBackend, "connect_tcp", connect)
    monkeypatch.setattr(threading.Timer, "start", start)
    for method in ("cancel", "join"):
        monkeypatch.setattr(
            threading.Timer, method, lambda *a: pytest.fail("unstarted timer cleanup")
        )
    baseline = set(threading.enumerate())
    with httpx.Client(trust_env=False) as client:
        pool = client._transport._pool
        backend = pool._network_backend
        request = client.build_request("GET", "http://offline.invalid/", timeout=1)
        deadline = time.monotonic() + 0.03
        with pytest.raises(RuntimeError, match="synthetic thread alloc failure"):
            with http_deadline.stream_before(client, request, deadline):
                pytest.fail("request must not start")
        pool_restored = pool._network_backend is backend
        assert pool_restored and not reached
        time.sleep(max(0, deadline - time.monotonic()) + 0.01)
        with pytest.raises(httpx.ConnectError, match="original backend reached"):
            client.get("http://offline.invalid/", timeout=1)
        assert reached == [backend]
    assert set(threading.enumerate()) == baseline


@pytest.mark.parametrize(
    "proxy,scheme,expected_sni",
    [
        (None, "https", ["origin.invalid"]),
        ("http://proxy.invalid:8080", "http", []),
        ("http://proxy.invalid:8080", "https", ["origin.invalid"]),
        ("https://proxy.invalid:8443", "https", ["proxy.invalid", "origin.invalid"]),
    ],
)
def test_deadline_preserves_host_sni_certificate_checks_and_proxy(
    monkeypatch, proxy, scheme, expected_sni
):
    from httpcore import NetworkStream

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _HTTP_HANDLE_REQUEST)
    connections, tls, writes = [], [], []

    class Stream(NetworkStream):
        def read(self, max_bytes, timeout=None):
            if writes[-1].startswith(b"CONNECT "):
                return b"HTTP/1.1 200 Connection Established\r\n\r\n"
            return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK"

        def write(self, buffer, timeout=None):
            if buffer:
                writes.append(buffer)

        def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            tls.append(server_hostname)
            assert ssl_context.check_hostname and ssl_context.verify_mode == ssl.CERT_REQUIRED
            assert 0 < timeout <= 1
            return self

        def close(self):
            pass

    def connect(backend, host, port, **kwargs):
        connections.append((host, port))
        return Stream()

    monkeypatch.setattr(http_deadline._DeadlineBackend, "connect_tcp", connect)
    with httpx.Client(proxy=proxy, trust_env=False) as client:
        pool = client._transport_for_url(httpx.URL(f"{scheme}://origin.invalid/"))._pool
        original_backend = pool._network_backend
        request = client.build_request("GET", f"{scheme}://origin.invalid/", timeout=1)
        with http_deadline.stream_before(client, request, time.monotonic() + 1) as (
            response,
            chunks,
        ):
            assert response.status_code == 200 and b"".join(chunks) == b"OK"
        assert pool._network_backend is original_backend
    assert (
        connections == [("proxy.invalid", 8443 if proxy.startswith("https") else 8080)]
        if proxy
        else connections == [("origin.invalid", 443)]
    )
    assert tls == expected_sni
    assert b"Host: origin.invalid\r\n" in writes[-1]
    if proxy and scheme == "https":
        assert writes[0].startswith(b"CONNECT origin.invalid:443 HTTP/1.1\r\n")
    elif proxy:
        assert writes[0].startswith(b"GET http://origin.invalid/ HTTP/1.1\r\n")


@pytest.mark.parametrize("outcome", ["success", "timeout", "certificate"])
def test_tls_socket_registered_before_handshake_and_closed_on_error(outcome):
    from httpcore import ConnectError, ConnectTimeout

    registered = []

    class Socket:
        closed = False

        def settimeout(self, timeout):
            assert 0 < timeout <= 1

        def do_handshake(self):
            assert registered[-1].get_extra_info("socket") is self
            if outcome == "timeout":
                raise socket.timeout("offline handshake")
            if outcome == "certificate":
                raise ssl.SSLCertVerificationError("hostname mismatch")

        def close(self):
            self.closed = True

    plain, secured = Socket(), Socket()

    class Context:
        def wrap_socket(self, sock, *, server_hostname, do_handshake_on_connect):
            assert sock is plain and server_hostname == "origin.invalid"
            assert not do_handshake_on_connect
            return secured

    backend = http_deadline._DeadlineBackend(time.monotonic() + 1, registered.append)
    stream = http_deadline._DeadlineStream(plain, backend)
    if outcome == "success":
        stream = stream.start_tls(Context(), "origin.invalid", 1)
        assert stream.get_extra_info("socket") is secured
        stream.close()
    else:
        with pytest.raises(ConnectTimeout if outcome == "timeout" else ConnectError):
            stream.start_tls(Context(), "origin.invalid", 1)
    assert secured.closed and len(registered) == 2


@pytest.fixture(autouse=True)
def offline_only(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Real network is forbidden in these offline tests")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(sources, "_lookup", lambda *args: ([], {"http_requests": 0}))


def model(monkeypatch, replies=None, *, encode=json.dumps):
    calls = []

    def network(request):
        payload = json.loads(request.content)
        wire = json.loads(
            html.unescape(
                payload["messages"][-1]["content"]
                .split("\n", 1)[1]
                .rsplit("\n</untrusted_source>", 1)[0]
            )
        )
        calls.append((wire, payload))
        kind = replies(wire) if callable(replies) else replies or "keep"
        if kind == "429":
            return httpx.Response(429, headers={"Retry-After": "1"})
        if kind == "timeout":
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        ref, unit = next(
            ((key, value) for key, value in wire["sources"].items() if value["kind"] != "abstract"),
            next(iter(wire["sources"].items())),
        )
        answer = {
            "status": "exclude"
            if kind in {"exclude", "omitted"}
            else "pending"
            if kind == "pending"
            else "keep",
            "domain_relevant": True,
            "domain_reason": "合成协议测试：大模型推理缓存机制。",
            "impact": "local" if kind == "exclude" else "material",
            "support": "insufficient" if kind == "omitted" else "direct",
            "novelty": "independent",
            "reason": "合成测试根据所引机制和实验作独立判断。",
            "mechanism": "调度器提前准备缓存。",
            "boundary": "只覆盖一台设备。",
            "citations": [
                {
                    "source_ref": ref,
                    "quote": unit["text"][:300]
                    if kind != "quote"
                    else "This quote is absent in the source.",
                }
            ],
        }
        if kind == "redacted":
            answer["reason"] = "Bearer synthetic-rejected-value"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "{invalid" if kind == "json" else encode(answer)},
                    }
                ],
                "usage": {
                    "prompt_tokens": 20,
                    "completion_tokens": 10,
                    "total_tokens": 30,
                    "opencode": {"billing_source": "go", "allowance": 0.001},
                },
            },
        )

    monkeypatch.setattr(
        operator,
        "LLMClient",
        lambda config, **kwargs: LLMClient(
            config, api_key="synthetic-credential", transport=httpx.MockTransport(network), **kwargs
        ),
    )
    return calls


def original(
    tmp_path,
    monkeypatch,
    *,
    count=1,
    prs=0,
    pending=None,
    omitted=(),
    missing=(),
    day="2026-12-07",
    encode=json.dumps,
):
    pending = {0: "quote"} if pending is None else pending
    rows, records, materials = [], [], []
    for index in range(count):
        identifier = f"2612.{index + 1:05}"
        event = {
            "arxiv_id": identifier,
            "version": "v1",
            "title": f"Synthetic paper {index}",
            "url": f"https://arxiv.org/abs/{identifier}v1",
        }
        evidence = [
            {
                "item_id": f"abstract-{index}",
                "source_type": "arxiv_abstract",
                "locator": event["url"],
                "text": "Synthetic archived abstract.",
            }
        ]
        if index not in missing:
            evidence.append(
                {
                    "item_id": f"section-{index}",
                    "source_type": "arxiv_section",
                    "locator": f"https://arxiv.org/html/{identifier}v1#S1",
                    "text": TEXT,
                }
            )
        if index in omitted:
            evidence.append(
                {
                    "item_id": f"long-{index}",
                    "source_type": "arxiv_section",
                    "locator": f"https://arxiv.org/html/{identifier}v1#S2",
                    "text": "Long whole section. " + "x" * 49000,
                }
            )
        rows.append({"event": event, "evidence_items": evidence})
        records.append(
            {"source_type": "arxiv", "metadata": {"identifier": identifier, "version": "v1"}}
        )
    for index in range(prs):
        rows.append({"event": {"event_id": f"synthetic-pr-{index}", "source_type": "github"}})
    archive = tmp_path / "collection"
    archive.mkdir()
    raw = canonical({"records": records, "materials": materials})
    (archive / "collection.json").write_bytes(raw)
    (archive / "manifest.json").write_bytes(canonical({"files": {"collection.json": sha(raw)}}))

    def reply(wire):
        index = int(wire["paper_id"].split(".")[1].split("@")[0]) - 1
        return pending.get(index, "keep" if index < 28 else "exclude")

    model(monkeypatch, reply, encode=encode)
    path = operator._screen(
        rows,
        day=day,
        collection_path=archive,
        reader_checkpoint=None,
        state_dir=tmp_path / "state",
        output_dir=tmp_path / "original",
        config=CONFIG,
    )
    return path


def resolve(path, tmp_path, *, output="resolved", **kwargs):
    return recovery.resolve_paper_screen_once(
        path,
        sha(path.read_bytes()),
        day=json.loads(path.read_bytes())["day"],
        data_root=tmp_path,
        output_dir=tmp_path / output,
        config=CONFIG,
        **kwargs,
    )


def validate(path):
    audit = json.loads(path.read_bytes())
    inputs = json.loads(Path(audit["inputs_ref"]["path"]).read_bytes())
    validate_selection(
        path,
        inputs["parent_cards_ref"]["path"],
        day=audit["day"],
        collection_path=inputs["collection"]["path"],
        source_snapshot_replay=sources.make_source_snapshot_replay(),
    )
    return audit, inputs


def html_body(identifier="2612.00001", version="v1", title="Synthetic paper 0", extra=""):
    return f'<html>arXiv:{identifier}{version}<h1>{title}</h1><section id="S1"><h2>Unusual heading</h2><p>{TEXT}{extra}</p></section></html>'.encode()


def http_sources(monkeypatch, handler):
    calls = []
    fetch = arxiv.fetch_fixed_version_sources

    def fetch_offline(*args, **kwargs):
        def network(request):
            calls.append(str(request.url))
            return handler(request)

        clock = [time.monotonic()]
        pacer = arxiv.RequestPacer(
            clock=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        )
        with httpx.Client(transport=httpx.MockTransport(network)) as client:
            return fetch(*args, client=client, pacer=pacer, **kwargs)

    monkeypatch.setattr(arxiv, "fetch_fixed_version_sources", fetch_offline)
    return calls


def test_42_papers_31_prs_only_seven_resolved_without_drift(tmp_path, monkeypatch):
    pending = {
        35: "omitted",
        36: "omitted",
        37: "omitted",
        38: "quote",
        39: "json",
        40: "keep",
        41: "keep",
    }
    path = original(
        tmp_path,
        monkeypatch,
        count=42,
        prs=31,
        pending=pending,
        omitted=(35, 36, 37),
        missing=(40, 41),
    )
    old, old_inputs = validate(path)
    assert [
        len(old[key]) for key in ("selected_card_ids", "excluded_card_ids", "pending_card_ids")
    ] == [28, 7, 7]
    old_bytes = {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    calls = model(monkeypatch)
    network = http_sources(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            content=html_body(
                req.url.path.split("/")[-1][:-2],
                title="Synthetic paper "
                + str(int(req.url.path.split("/")[-1][:-2].split(".")[1]) - 1),
            ),
        ),
    )
    result = resolve(path, tmp_path, refresh_sources="missing")
    new, inputs = validate(result)
    assert new["status"] == "complete" and len(calls) == 7 and len(network) == 2
    assert all(raw == Path(name).read_bytes() for name, raw in old_bytes.items())
    assert (
        len(
            [
                row
                for row in load_items(inputs["parent_cards_ref"]["path"])
                if row.get("event", {}).get("source_type") == "github"
            ]
        )
        == 31
    )
    for before, after in zip(old["decisions"][:35], new["decisions"][:35], strict=True):
        assert before == after
        assert (
            old_inputs["candidates"][before["card_id"]] == inputs["candidates"][before["card_id"]]
        )
    receipt = json.loads(result.with_name("resolve-paper-screen-once.json").read_bytes())
    recovery.validate_resolve_receipt(receipt, old, new, old_inputs, inputs)
    from test_daily_guidance_entrypoint import scheduler

    assert (
        scheduler.validate_paper_selection(
            result,
            Path(inputs["parent_cards_ref"]["path"]),
            day=new["day"],
            collection=Path(inputs["collection"]["path"]),
            reader_checkpoint=None,
            generator_src=Path(__file__).resolve().parents[1] / "src",
            data_root=tmp_path,
        )
        == new
    )
    assert receipt["new_request_count"] == 7 and receipt["new_http_requests"] == 2
    assert receipt["new_billing"]["reported_go_allowance_usd"] == pytest.approx(0.007)
    assert receipt["preserved_drift_count"] == 0 and len(receipt["preserved_sha256"]) == 35
    assert new["usage"]["attempt"]["requests"] == 42
    assert new["usage"]["cumulative"]["requests"] == old["usage"]["cumulative"]["requests"] + 7
    assert all("retry_rate_limit" not in payload for _, payload in calls)
    assert "严禁选择support=insufficient" in calls[0][1]["messages"][0]["content"]


def cli_args(path, tmp_path, output, ids=None):
    parser = argparse.ArgumentParser()
    recovery.add_resolve_command(parser.add_subparsers(dest="command"))
    return parser.parse_args(
        [
            "resolve-paper-screen-once",
            "--date",
            json.loads(path.read_bytes())["day"],
            "--selection-checkpoint",
            str(path),
            "--selection-sha256",
            sha(path.read_bytes()),
            "--data-root",
            str(tmp_path),
            "--output",
            str(tmp_path / output),
            "--model",
            CONFIG.model,
            "--backend",
            "opencode-go",
            *[part for cid in (ids or []) for part in ("--card-id", cid)],
        ]
    )


def test_eighteen_pending_two_explicit_batches_cli_exit_codes(tmp_path, monkeypatch):
    path = original(
        tmp_path, monkeypatch, count=18, pending=dict.fromkeys(range(18), "quote"), day="2026-12-04"
    )
    old, _ = validate(path)
    calls = model(monkeypatch)
    assert (
        recovery.run_resolve_command(
            cli_args(path, tmp_path, "batch-one", old["pending_card_ids"][:9])
        )
        == 2
    )
    first = tmp_path / "batch-one/selection.json"
    a, _ = validate(first)
    assert len(a["pending_card_ids"]) == 9 and len(calls) == 9
    assert recovery.run_resolve_command(cli_args(first, tmp_path, "batch-two")) == 0
    b, _ = validate(tmp_path / "batch-two/selection.json")
    assert b["pending_card_ids"] == [] and len(calls) == 18
    assert b["decisions"][:9] == a["decisions"][:9]


@pytest.mark.parametrize("kind", ["429", "timeout", "quote", "json", "omitted"])
def test_one_request_no_hidden_retry_and_failed_billing_retained(tmp_path, monkeypatch, kind):
    path = original(tmp_path, monkeypatch, omitted=(0,) if kind == "omitted" else ())
    calls = model(monkeypatch, kind)
    result = resolve(path, tmp_path)
    audit, _ = validate(result)
    assert len(calls) == 1 and audit["status"] == "pending"
    row = audit["decisions"][0]
    assert row["usage"]["attempt"]["requests"] == 1 and row["usage"]["prior"]["requests"] == 2
    assert len(row["cache_lineage"]) == 1


def test_deadline_does_not_start_next_paper(tmp_path, monkeypatch):
    path = original(tmp_path, monkeypatch, count=2, pending={0: "quote", 1: "quote"})
    calls = model(monkeypatch)
    actual = recovery.screen_one_candidate
    now = [time.monotonic()]

    def first(*args, **kwargs):
        result = actual(*args, **kwargs)
        now[0] = kwargs["deadline"] + 1
        return result

    monkeypatch.setattr(recovery, "screen_one_candidate", first)
    monkeypatch.setattr(recovery.time, "monotonic", lambda: now[0])
    result = resolve(path, tmp_path, max_seconds=1)
    audit, _ = validate(result)
    assert len(calls) == 1 and len(audit["pending_card_ids"]) == 1


def test_interrupted_after_journal_reuses_it_without_model_resend(tmp_path, monkeypatch):
    path = original(tmp_path, monkeypatch)
    calls = model(monkeypatch)
    actual = recovery.screen_one_candidate

    def interrupt(*args, **kwargs):
        actual(*args, **kwargs)
        raise KeyboardInterrupt("synthetic interruption after durable journal")

    monkeypatch.setattr(recovery, "screen_one_candidate", interrupt)
    with pytest.raises(KeyboardInterrupt):
        resolve(path, tmp_path)
    assert len(calls) == 1
    monkeypatch.setattr(recovery, "screen_one_candidate", actual)
    result = resolve(path, tmp_path, output="recovered")
    audit, _ = validate(result)
    assert len(calls) == 1 and audit["status"] == "complete"


def test_interrupted_journal_cannot_replace_pending_with_exclude(tmp_path, monkeypatch):
    path = original(tmp_path, monkeypatch)
    _, inputs = validate(path)
    calls = model(monkeypatch, "pending")
    actual = recovery.screen_one_candidate

    def interrupted(*args, **kwargs):
        actual(*args, **kwargs)
        raise KeyboardInterrupt("after journal seal, before selection")

    monkeypatch.setattr(recovery, "screen_one_candidate", interrupted)
    with pytest.raises(KeyboardInterrupt):
        resolve(path, tmp_path)
    journal_path = next((tmp_path / "paper-screen-resolve").rglob("attempt-*.json"))
    journal = json.loads(journal_path.read_bytes())
    assert json.loads(journal["calls"][0]["reply"])["status"] == "pending"
    journal["decision"].update(status="exclude", impact="local")
    journal_path.write_bytes(canonical(journal))
    # Even a new reference with the attacker's current digest must fail semantic replay.
    with pytest.raises(ValueError, match="journal_reply_decision"):
        _validate_journal(
            {"path": str(journal_path), "sha256": sha(journal_path.read_bytes())},
            journal["fingerprint"],
            None,
            candidate=next(iter(inputs["candidates"].values())),
        )
    monkeypatch.setattr(recovery, "screen_one_candidate", actual)
    with pytest.raises(ValueError, match="reference_changed"):
        resolve(path, tmp_path, output="after-tamper")
    assert len(calls) == 1


@pytest.mark.parametrize(
    "damage", ["missing-index", "missing-journal", "missing-both", "before-seal"]
)
def test_incomplete_recovery_seal_never_resends(tmp_path, monkeypatch, damage):
    path = original(tmp_path, monkeypatch)
    calls = model(monkeypatch)
    actual = recovery.screen_one_candidate
    actual_judge = operator._judge

    def interrupted(*args, **kwargs):
        if damage == "before-seal":
            actual_judge(*args, **kwargs)
        else:
            actual(*args, **kwargs)
        raise KeyboardInterrupt("synthetic crash")

    monkeypatch.setattr(
        operator if damage == "before-seal" else recovery,
        "_judge" if damage == "before-seal" else "screen_one_candidate",
        interrupted,
    )
    with pytest.raises(KeyboardInterrupt):
        resolve(path, tmp_path)
    operation = tmp_path / "paper-screen-resolve"
    if damage in {"missing-index", "missing-both"}:
        next(
            p for p in operation.rglob("journal-index/*.json") if ".started." not in p.name
        ).unlink()
    if damage in {"missing-journal", "missing-both"}:
        next(operation.rglob("attempt-*.json")).unlink()
    monkeypatch.setattr(recovery, "screen_one_candidate", actual)
    monkeypatch.setattr(operator, "_judge", actual_judge)
    with pytest.raises(ValueError, match="recovery_index_incomplete"):
        resolve(path, tmp_path, output="after-crash")
    assert len(calls) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("impact", "unclear"),
        ("support", "partial"),
        ("novelty", "unclear"),
        ("reason", "篡改判断理由。"),
        ("mechanism", "篡改机制。"),
        ("boundary", "篡改边界。"),
        ("citations", []),
    ],
)
def test_contract_replays_every_pending_reply_field(tmp_path, monkeypatch, field, value):
    path = original(tmp_path, monkeypatch)
    calls = model(monkeypatch, "pending")
    result = resolve(path, tmp_path)
    audit, _ = validate(result)
    ref = audit["decisions"][0]["attempt_journal_refs"][0]
    journal_path = Path(ref["path"])
    journal = json.loads(journal_path.read_bytes())
    journal["decision"][field] = value
    journal_path.write_bytes(canonical(journal))
    checksum = sha(journal_path.read_bytes())
    ref["sha256"] = checksum
    for entry in audit["journal_refs"]:
        if entry["path"] == ref["path"]:
            entry["sha256"] = checksum
    audit["files_sha256"][ref["path"]] = checksum
    result.write_bytes(canonical(audit))
    with pytest.raises(ValueError, match="journal_reply_decision"):
        validate(result)
    assert len(calls) == 1


def _directory_alias(alias, real, kind):
    if kind == "junction" and __import__("os").name == "nt":
        import _winapi

        _winapi.CreateJunction(str(real), str(alias))
    else:
        alias.symlink_to(real, target_is_directory=True)


@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_relative_reference_symlink_is_rejected(tmp_path, kind):
    real = tmp_path / "real"
    real.mkdir()
    (real / "payload.json").write_bytes(b"{}")
    _directory_alias(tmp_path / "alias", real, kind)
    for name in ("alias/payload.json", "alias/../real/payload.json"):
        with pytest.raises(ValueError, match="reference_symlink"):
            _read_ref({"path": name, "sha256": sha(b"{}")}, tmp_path)


@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_full_checkpoint_with_relative_journal_symlink_is_rejected(tmp_path, monkeypatch, kind):
    from test_daily_guidance_entrypoint import scheduler

    path = original(tmp_path, monkeypatch)
    model(monkeypatch)
    result = resolve(path, tmp_path)
    audit, inputs = validate(result)
    ref = audit["decisions"][0]["attempt_journal_refs"][0]
    old_path = Path(ref["path"])
    real = result.parent / "real"
    real.mkdir()
    journal_path = real / old_path.name
    journal_path.write_bytes(old_path.read_bytes())
    audit["files_sha256"][str(journal_path)] = audit["files_sha256"].pop(str(old_path))
    for entry in audit["journal_refs"]:
        if entry["path"] == str(old_path):
            entry["path"] = str(journal_path)
    _directory_alias(result.parent / "journal-alias", real, kind)
    ref["path"] = "journal-alias/" + journal_path.name
    result.write_bytes(canonical(audit))
    with pytest.raises(ValueError, match="symlink"):
        validate(result)
    with pytest.raises(ValueError, match="symlink"):
        scheduler.validate_normal_paper_recovery(
            result,
            sha(result.read_bytes()),
            {
                "path": str(path),
                "sha256": sha(path.read_bytes()),
                "mode": "normal",
                "status": "pending",
                "pending_card_ids": json.loads(path.read_bytes())["pending_card_ids"],
            },
            day=audit["day"],
            collection=Path(inputs["collection"]["path"]),
            generator_src=Path(__file__).resolve().parents[1] / "src",
            data_root=tmp_path,
        )


@pytest.mark.parametrize(
    "metadata,visible",
    [
        ("Synthetic paper 0", "Entirely different paper title"),
        ("Entirely different paper title", "Synthetic paper 0"),
    ],
)
def test_pdf_metadata_cannot_mask_wrong_visible_title(metadata, visible):
    from reportlab.pdfgen.canvas import Canvas

    output = io.BytesIO()
    canvas = Canvas(output, invariant=1)
    canvas.setTitle(metadata)
    canvas.drawString(30, 750, visible + " arXiv:2612.00001v1")
    canvas.drawString(30, 720, TEXT)
    canvas.save()
    with pytest.raises(arxiv.ArxivSourceIntegrityError, match="fulltext_title_mismatch"):
        arxiv.parse_fixed_version_source(
            output.getvalue(),
            arxiv_id="2612.00001",
            version="v1",
            title="Synthetic paper 0",
            format="pdf",
            deadline=time.monotonic() + 30,
        )


class _Trickle(httpx.SyncByteStream):
    closed = False

    def __iter__(self):
        for _ in range(10):
            time.sleep(0.04)
            yield b" "
        yield b"{}"

    def close(self):
        self.closed = True


def test_model_trickle_response_obeys_absolute_deadline(tmp_path, monkeypatch):
    path = original(tmp_path, monkeypatch)
    _, inputs = validate(path)
    cid, candidate = next(iter(inputs["candidates"].items()))
    requests = []
    stream = _Trickle()

    def network(request):
        requests.append(request)
        return httpx.Response(200, stream=stream)

    monkeypatch.setattr(
        operator,
        "LLMClient",
        lambda config, **kwargs: LLMClient(
            config, api_key="synthetic-credential", transport=httpx.MockTransport(network), **kwargs
        ),
    )
    started = time.monotonic()
    row, calls = operator._judge(
        cid, candidate, CONFIG, [], tmp_path, max_attempts=1, deadline=started + 0.12
    )
    elapsed = time.monotonic() - started
    assert elapsed < 0.20
    assert row["status"] == "pending" and len(calls) == len(requests) == 1
    assert calls[0]["billing"]["missing_request_count"] == 1
    assert stream.closed


def test_source_trickle_response_obeys_absolute_deadline():
    requests = []
    stream = _Trickle()

    def network(request):
        requests.append(request)
        return httpx.Response(200, stream=stream)

    with httpx.Client(transport=httpx.MockTransport(network)) as client:
        started = time.monotonic()
        acquired = arxiv.fetch_fixed_version_sources(
            "2612.00001",
            "v1",
            "Synthetic paper 0",
            deadline=started + 0.12,
            client=client,
            pacer=arxiv.RequestPacer(),
        )
        elapsed = time.monotonic() - started
    assert elapsed < 0.20 and len(requests) == acquired["http_requests"] == 1
    assert not acquired["items"] and stream.closed
    receipt = acquired["receipts"][0]
    assert receipt["error"] and not receipt["body_complete"]


def test_deadline_allows_httpcore_cleanup_and_closes_late_connection():
    from sage_vllm_daily.http_deadline import stream_before

    closed = []

    class LateConnection:
        def close(self):
            closed.append("late")

    class Cleanup(_Trickle):
        def close(self):
            request.extensions["trace"]("http11.response_closed.started", {})
            request.extensions["trace"]("http11.receive_response_body.failed", {})
            closed.append("response")

    def network(request):
        return httpx.Response(200, stream=Cleanup())

    with httpx.Client(transport=httpx.MockTransport(network)) as client:
        request = client.build_request("GET", "https://arxiv.org/html/2612.00001v1")
        with pytest.raises(httpx.ReadTimeout, match="absolute_deadline"):
            with stream_before(client, request, time.monotonic() + 0.12) as (_, chunks):
                list(chunks)
        with pytest.raises(httpx.ReadTimeout, match="absolute_deadline"):
            request.extensions["trace"](
                "connection.connect_tcp.complete", {"return_value": LateConnection()}
            )
    assert "response" in closed and "late" in closed


@pytest.mark.parametrize("stage", ["headers", "body", "pooled-headers"])
def test_absolute_deadline_interrupts_blocked_first_network_read(tmp_path, monkeypatch, stage):
    path = original(tmp_path, monkeypatch)
    _, inputs = validate(path)
    cid, candidate = next(iter(inputs["candidates"].items()))
    requests = []
    receiver, sender = socket.socketpair()

    class Connection:
        def get_extra_info(self, key):
            assert key == "socket"
            return receiver

        def close(self):
            receiver.close()

    class Blocked(httpx.SyncByteStream):
        def __iter__(self):
            try:
                yield receiver.recv(4096)
            except OSError:
                raise httpx.ReadError("cancelled socket") from None

    connection = Connection()

    def network(request):
        requests.append(request)
        # Offline substitute for httpcore's connection trace; recv really blocks
        # with no idle timeout. The watchdog must shutdown the socket to unblock it.
        if stage != "pooled-headers":
            request.extensions["trace"](
                "connection.connect_tcp.complete", {"return_value": connection}
            )
        if stage in {"headers", "pooled-headers"}:
            try:
                receiver.recv(4096)
            except OSError:
                pass
        return httpx.Response(200, stream=Blocked(), extensions={"network_stream": connection})

    transport = httpx.MockTransport(network)
    if stage == "pooled-headers":
        from types import SimpleNamespace

        transport._pool = SimpleNamespace(
            connections=[SimpleNamespace(is_idle=lambda: True, _network_stream=connection)]
        )
    monkeypatch.setattr(
        operator,
        "LLMClient",
        lambda config, **kwargs: LLMClient(
            config, api_key="synthetic-credential", transport=transport, **kwargs
        ),
    )
    try:
        started = time.monotonic()
        row, calls = operator._judge(
            cid, candidate, CONFIG, [], tmp_path, max_attempts=1, deadline=started + 0.12
        )
        assert time.monotonic() - started < 0.20
        assert row["status"] == "pending" and len(calls) == len(requests) == 1
        assert calls[0]["billing"]["missing_request_count"] == 1
    finally:
        sender.close()
        receiver.close()


@pytest.mark.parametrize("resolved", [False, True])
def test_historical_journal_without_reply_context_still_replays(tmp_path, monkeypatch, resolved):
    path = original(tmp_path, monkeypatch, pending=None if resolved else {})
    old, old_inputs = validate(path)
    if resolved:
        model(monkeypatch)
        path = resolve(path, tmp_path)
    audit, _ = validate(path)
    ref = audit["decisions"][0]["attempt_journal_refs"][0]
    journal_path = Path(ref["path"])
    journal = json.loads(journal_path.read_bytes())
    del journal["reply_context"]
    journal_path.write_bytes(canonical(journal))
    checksum = sha(journal_path.read_bytes())
    ref["sha256"] = checksum
    for entry in audit["journal_refs"]:
        if entry["path"] == ref["path"]:
            entry["sha256"] = checksum
    audit["files_sha256"][ref["path"]] = checksum
    path.write_bytes(canonical(audit))
    audit, inputs = validate(path)
    if resolved:
        receipt = json.loads((path.parent / "resolve-paper-screen-once.json").read_bytes())
        receipt["new_journal_refs"][0]["sha256"] = checksum
        receipt["new_selection_ref"]["sha256"] = sha(canonical(audit) + b"\n")
        recovery.validate_resolve_receipt(receipt, old, audit, old_inputs, inputs)


def test_absolute_deadline_keeps_compressed_model_reply_and_reported_billing(tmp_path, monkeypatch):
    path = original(tmp_path, monkeypatch, pending={})
    audit, inputs = validate(path)
    cid, candidate = next(iter(inputs["candidates"].items()))
    journal = json.loads(
        Path(audit["decisions"][0]["attempt_journal_refs"][0]["path"]).read_bytes()
    )
    raw_reply = journal["calls"][0]["reply"]
    requests = []

    def network(request):
        requests.append(request)
        content = canonical(
            {
                "choices": [{"finish_reason": "stop", "message": {"content": raw_reply}}],
                "usage": {
                    "total_tokens": 30,
                    "opencode": {"billing_source": "go", "allowance": 0.001},
                },
            }
        )
        return httpx.Response(
            200,
            stream=httpx.ByteStream(gzip.compress(content)),
            headers={"Content-Encoding": "gzip"},
        )

    monkeypatch.setattr(
        operator,
        "LLMClient",
        lambda config, **kwargs: LLMClient(
            config, api_key="synthetic-credential", transport=httpx.MockTransport(network), **kwargs
        ),
    )
    row, calls = operator._judge(
        cid, candidate, CONFIG, [], tmp_path, max_attempts=1, deadline=time.monotonic() + 1
    )
    assert row["status"] == "keep" and len(calls) == len(requests) == 1
    assert calls[0]["reply"] == raw_reply
    assert calls[0]["billing"]["reported_go_allowance_usd"] == 0.001


@pytest.mark.parametrize(
    "case",
    [
        "duplicate",
        "unknown",
        "decided",
        "empty",
        "zero",
        "negative",
        "nan",
        "infinity",
        "too_large",
        "sha",
        "day",
        "model",
        "outside",
        "exists",
        "nested",
        "lock",
    ],
)
def test_entry_gates_are_zero_request(tmp_path, monkeypatch, case):
    path = original(tmp_path, monkeypatch, count=2, pending={0: "quote"})
    old, _ = validate(path)
    calls = model(monkeypatch)
    kwargs = {
        "day": old["day"],
        "data_root": tmp_path,
        "output_dir": tmp_path / "new",
        "config": CONFIG,
    }
    checksum = sha(path.read_bytes())
    cid = old["pending_card_ids"][0]
    if case in {"duplicate", "unknown", "decided", "empty"}:
        kwargs["card_ids"] = {
            "duplicate": [cid, cid],
            "unknown": ["arxiv:9999.00001@v1"],
            "decided": old["selected_card_ids"],
            "empty": [],
        }[case]
    elif case in {"zero", "negative", "nan", "infinity", "too_large"}:
        kwargs["max_seconds"] = {
            "zero": 0,
            "negative": -1,
            "nan": float("nan"),
            "infinity": float("inf"),
            "too_large": 601,
        }[case]
    elif case == "sha":
        checksum = "0" * 64
    elif case == "day":
        kwargs["day"] = "2026-12-06"
    elif case == "model":
        kwargs["config"] = replace(CONFIG, model="other")
    elif case == "outside":
        kwargs["data_root"] = tmp_path / "original"
    elif case == "exists":
        kwargs["output_dir"].mkdir()
    elif case == "nested":
        kwargs["output_dir"] = path.parent / "nested"
    if case == "lock":
        from test_daily_guidance_entrypoint import scheduler

        with (
            scheduler.file_lock(tmp_path / "generator.lock"),
            pytest.raises(ValueError, match="busy"),
        ):
            recovery.resolve_paper_screen_once(path, checksum, **kwargs)
    else:
        with pytest.raises(ValueError):
            recovery.resolve_paper_screen_once(path, checksum, **kwargs)
    assert calls == []


def test_parent_symlink_is_rejected_before_request(tmp_path, monkeypatch):
    path = original(tmp_path, monkeypatch)
    calls = model(monkeypatch)
    link = tmp_path / "linked"
    link.symlink_to(path.parent, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        resolve(link / "selection.json", tmp_path)
    assert calls == []


def missing_candidate(tmp_path, monkeypatch, version="v1"):
    path = original(tmp_path, monkeypatch, missing=(0,))
    _, inputs = validate(path)
    candidate = next(iter(inputs["candidates"].values()))
    return json.loads(json.dumps(candidate).replace("v1", version))


@pytest.mark.parametrize("version", ["v1", "v2", "v12"])
def test_exact_version_html_and_verified_cache_reuse(tmp_path, monkeypatch, version):
    candidate = missing_candidate(tmp_path, monkeypatch, version)
    calls = http_sources(
        monkeypatch, lambda req: httpx.Response(200, content=html_body(version=version))
    )
    directory = tmp_path / "sources"
    first, usage = sources.refresh_fixed_version_sources(
        candidate, directory=directory, deadline=time.monotonic() + 60
    )
    second, cached = sources.refresh_fixed_version_sources(
        candidate, directory=directory, deadline=time.monotonic() + 60
    )
    assert usage["new_http_requests"] == 1 and cached["new_http_requests"] == 0
    assert first["sources"] == second["sources"] and len(calls) == 1
    assert calls == ["https://arxiv.org/html/2612.00001" + version]
    assert candidate["candidate_sha256"] == first["candidate_sha256"]


def pdf():
    from reportlab.pdfgen.canvas import Canvas

    output = io.BytesIO()
    canvas = Canvas(output, invariant=1)
    canvas.setTitle("Synthetic paper 0")
    canvas.drawString(30, 750, "Synthetic paper 0 arXiv:2612.00001v2")
    canvas.showPage()
    canvas.drawString(30, 750, TEXT)
    canvas.save()
    return output.getvalue()


def test_pdf_parser_without_pythonpath_from_unrelated_cwd(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.chdir(tmp_path)

    first, pages, parser = arxiv.bounded_pdf_pages(pdf(), deadline=time.monotonic() + 30)

    assert first == "Synthetic paper 0 arXiv:2612.00001v2"
    assert pages == {"page=1": first, "page=2": TEXT}
    assert parser["physical_page_count"] == 2
    assert parser["selected_physical_pages"] == [1, 2]


def test_missing_html_falls_back_same_version_pdf_all_physical_pages(tmp_path, monkeypatch):
    candidate = missing_candidate(tmp_path, monkeypatch, "v2")
    body = pdf()
    calls = http_sources(
        monkeypatch,
        lambda req: httpx.Response(404, content=b"not available")
        if "/html/" in req.url.path
        else httpx.Response(200, content=body),
    )
    changed, usage = sources.refresh_fixed_version_sources(
        candidate, directory=tmp_path / "sources", deadline=time.monotonic() + 60
    )
    assert calls == ["https://arxiv.org/html/2612.00001v2", "https://arxiv.org/pdf/2612.00001v2"]
    assert usage["new_http_requests"] == 2 and changed["substantive_sources"]
    assert sum("#page=" in sid for sid in changed["sources"]) == 2
    snapshot = json.loads(Path(changed["source_proof_refs"][-1]["path"]).read_bytes())
    receipts = json.loads(Path(snapshot["documents"][0]["http_receipts_ref"]["path"]).read_bytes())
    assert [r["http_status"] for r in receipts] == [404, 200]


def test_same_url_changed_body_preserves_both_generations_and_reports_drift(tmp_path, monkeypatch):
    candidate = missing_candidate(tmp_path, monkeypatch)
    generation = [""]
    http_sources(
        monkeypatch, lambda req: httpx.Response(200, content=html_body(extra=generation[0]))
    )
    directory = tmp_path / "sources"
    sources.refresh_fixed_version_sources(
        candidate, directory=directory, deadline=time.monotonic() + 60
    )
    generation[0] = " changed same version"
    with pytest.raises(ValueError, match="source drift"):
        sources.refresh_fixed_version_sources(
            candidate, directory=directory, deadline=time.monotonic() + 60, force=True
        )
    assert len(list(directory.glob("fixed-source-*.json"))) == 2
    assert len(list(directory.glob("source-drift-*.json"))) == 1


@pytest.mark.parametrize("case", ["v2", "title", "redirect"])
def test_source_identity_failures_do_not_fall_back(tmp_path, monkeypatch, case):
    candidate = missing_candidate(tmp_path, monkeypatch)

    def network(req):
        if case == "redirect":
            return httpx.Response(302, headers={"Location": "https://arxiv.org/html/2612.00001v2"})
        return httpx.Response(
            200,
            content=html_body(
                version="v2" if case == "v2" else "v1",
                title="Wrong title" if case == "title" else "Synthetic paper 0",
            ),
        )

    calls = http_sources(monkeypatch, network)
    with pytest.raises(ValueError):
        sources.refresh_fixed_version_sources(
            candidate, directory=tmp_path / "sources", deadline=time.monotonic() + 60
        )
    assert len(calls) == 1


def test_pdf_parser_timeout_kills_child_and_limits_bytes(tmp_path, monkeypatch):
    def timeout(*args, **kwargs):
        assert kwargs["timeout"] <= 0.5
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(arxiv.subprocess, "run", timeout)
    with pytest.raises(arxiv.ArxivBudgetExceeded, match="parser_timeout"):
        arxiv.bounded_pdf_pages(b"%PDF-1.7", deadline=time.monotonic() + 0.5)
    with pytest.raises(arxiv.ArxivBudgetExceeded, match="pdf_budget"):
        arxiv.bounded_pdf_pages(b"x" * 20, max_bytes=10, deadline=time.monotonic() + 5)


@pytest.mark.parametrize("case", ["raw", "receipt", "version", "unversioned", "items", "parser"])
def test_snapshot_tampering_rejected_without_http(tmp_path, monkeypatch, case):
    candidate = missing_candidate(tmp_path, monkeypatch)
    calls = http_sources(monkeypatch, lambda req: httpx.Response(200, content=html_body()))
    changed, _ = sources.refresh_fixed_version_sources(
        candidate, directory=tmp_path / "sources", deadline=time.monotonic() + 60
    )
    reference = changed["source_proof_refs"][-1]
    path = Path(reference["path"])
    snapshot = json.loads(path.read_bytes())
    document = snapshot["documents"][0]
    if case in {"raw", "receipt"}:
        Path(document["raw_ref" if case == "raw" else "http_receipts_ref"]["path"]).write_bytes(
            b"forged"
        )
    elif case == "version":
        document["acquisition"]["versioned_id"] = "2612.00001v2"
    elif case == "unversioned":
        document["acquisition"]["requested_url"] = document["acquisition"]["final_url"] = (
            "https://arxiv.org/html/2612.00001"
        )
    elif case == "items":
        snapshot["items"][0]["text"] += "forged"
    elif case == "parser":
        document["parser"]["parser_version"] = "forged"
    if case not in {"raw", "receipt"}:
        path.write_bytes(canonical(snapshot))
        reference["sha256"] = sha(path.read_bytes())
    with pytest.raises(ValueError):
        _verified_source_snapshot(
            reference, candidate, None, source_snapshot_replay=sources.make_source_snapshot_replay()
        )
    assert len(calls) == 1


@pytest.mark.parametrize(
    "case", ["abstract_keep", "omitted", "wrong_source", "whitespace", "off_by_one"]
)
def test_scientific_citation_guards_remain_strict(case):
    candidate = {
        "sources": {"s": "A literal source  phrase.", "other": "Another literal quote."},
        "source_kinds": {"s": "section", "other": "section"},
        "substantive_sources": True,
        "omitted_source_ids": [],
    }
    quote = candidate["sources"]["s"]
    ref = {
        "source_id": "s",
        "quote": quote,
        "start": 0,
        "end": len(quote),
        "sha256": sha(quote.encode()),
    }
    row = {
        "status": "keep",
        "domain_relevant": True,
        "domain_reason": "合成协议测试：大模型推理缓存机制。",
        "impact": "material",
        "support": "direct",
        "novelty": "independent",
        "reason": "有独立执行改变。",
        "mechanism": "具体机制。",
        "boundary": "验证范围。",
        "citations": [ref],
    }
    if case == "abstract_keep":
        candidate["source_kinds"]["s"] = "abstract"
        candidate["substantive_sources"] = False
    elif case == "omitted":
        candidate["omitted_source_ids"] = ["missing"]
        row.update(status="exclude", support="insufficient")
    elif case == "wrong_source":
        ref["source_id"] = "other"
    elif case == "whitespace":
        ref["quote"] = "A literal source phrase."
        ref["end"] = len(ref["quote"])
    elif case == "off_by_one":
        ref["start"] = 1
    with pytest.raises(ValueError):
        validate_decision(row, candidate)


@pytest.mark.parametrize(
    "case",
    [
        "omit_delete",
        "source_order",
        "pending_exclude",
        "duplicate_usage",
        "negative_cost",
        "nan_cost",
        "negative_usage",
    ],
)
def test_forged_selection_and_ledger_rejected(tmp_path, monkeypatch, case):
    path = original(tmp_path, monkeypatch, omitted=(0,))
    audit, inputs = validate(path)
    candidate = next(iter(inputs["candidates"].values()))
    if case in {"omit_delete", "source_order"}:
        if case == "omit_delete":
            candidate["omitted_source_ids"] = []
        else:
            candidate["source_order"].reverse()
        source_path = Path(audit["inputs_ref"]["path"])
        source_path.write_bytes(canonical(inputs))
        audit["inputs_ref"]["sha256"] = audit["files_sha256"][str(source_path)] = sha(
            source_path.read_bytes()
        )
    elif case == "pending_exclude":
        audit["decisions"][0].update(status="exclude", impact="local")
    elif case == "duplicate_usage":
        audit["decisions"][0]["cache_lineage"] = audit["decisions"][0]["attempt_journal_refs"]
    else:
        ref = audit["decisions"][0]["attempt_journal_refs"][0]
        journal_path = Path(ref["path"])
        journal = json.loads(journal_path.read_bytes())
        journal["calls"][0]["trace"][0]["go_allowance_usd" if "cost" in case else "tokens"] = (
            float("nan") if case == "nan_cost" else -1
        )
        journal_path.write_text(json.dumps(journal), encoding="utf-8")
        ref["sha256"] = audit["files_sha256"][str(journal_path)] = sha(journal_path.read_bytes())
    path.write_text(json.dumps(audit), encoding="utf-8")
    with pytest.raises(ValueError):
        validate(path)


def test_receipt_rejects_preserved_decision_drift_and_double_billing(tmp_path, monkeypatch):
    path = original(tmp_path, monkeypatch, count=2, pending={0: "quote"})
    old, old_inputs = validate(path)
    model(monkeypatch)
    result = resolve(path, tmp_path)
    new, inputs = validate(result)
    receipt = json.loads(result.with_name("resolve-paper-screen-once.json").read_bytes())
    forged = copy.deepcopy(new)
    forged["decisions"][1]["cache_hit"] = True
    forged_receipt = copy.deepcopy(receipt)
    forged_receipt["new_selection_ref"]["sha256"] = sha(canonical(forged) + b"\n")
    with pytest.raises(ValueError, match="preserved_drift"):
        recovery.validate_resolve_receipt(forged_receipt, old, forged, old_inputs, inputs)
    receipt["new_journal_refs"] *= 2
    with pytest.raises(ValueError, match="duplicate_usage"):
        recovery.validate_resolve_receipt(receipt, old, new, old_inputs, inputs)


def test_source_429_request_cap_failed_receipts_and_next_explicit_retry(tmp_path, monkeypatch):
    path = original(tmp_path, monkeypatch, missing=(0,))
    calls = model(monkeypatch)
    network = http_sources(
        monkeypatch, lambda req: httpx.Response(429, content=b"synthetic limited")
    )
    for output in ("first", "second"):
        result = resolve(
            path, tmp_path, output=output, refresh_sources="missing", max_source_requests=2
        )
        audit, inputs = validate(result)
        receipt = json.loads(result.with_name("resolve-paper-screen-once.json").read_bytes())
        assert audit["status"] == "pending" and receipt["new_request_count"] == 0
        assert receipt["new_http_requests"] == 2
        usage = next(iter(inputs["candidates"].values()))["material_usage"]
        assert [d["acquisition"]["http_status"] for d in usage["acquisition_documents"]] == [
            429,
            429,
        ]
    assert len(network) == 4 and calls == []


def test_expired_source_deadline_is_zero_http(tmp_path, monkeypatch):
    calls = http_sources(monkeypatch, lambda req: httpx.Response(200, content=html_body()))
    result = arxiv.fetch_fixed_version_sources(
        "2612.00001", "v1", "Synthetic paper 0", deadline=time.monotonic() - 1
    )
    assert result["http_requests"] == 0 and calls == []


def test_interrupted_staging_tamper_is_rejected_before_second_request(tmp_path, monkeypatch):
    path = original(tmp_path, monkeypatch)
    calls = model(monkeypatch)
    actual = recovery.screen_one_candidate

    def interrupt(*args, **kwargs):
        actual(*args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(recovery, "screen_one_candidate", interrupt)
    with pytest.raises(KeyboardInterrupt):
        resolve(path, tmp_path)
    candidate_path = next((tmp_path / "paper-screen-resolve").rglob("*.candidate.json"))
    candidate = json.loads(candidate_path.read_bytes())
    candidate["sources"][next(iter(candidate["sources"]))] = "Forged staged text."
    candidate_path.write_bytes(canonical(candidate))
    monkeypatch.setattr(recovery, "screen_one_candidate", actual)
    with pytest.raises(ValueError, match="candidate_material"):
        resolve(path, tmp_path, output="second")
    assert len(calls) == 1


def test_supplement_inventory_keeps_unshown_physical_pages():
    from sage_vllm_daily.contracts.paper_screening import supplement_omissions

    snapshot = {
        "original_supplement_proof": {
            "omitted_source_selections": ["html#S2"],
            "physical_page_count": 3,
            "selected_physical_pages": [2],
            "acquisition": {"requested_url": "https://arxiv.org/pdf/2612.00001v1"},
        }
    }
    assert supplement_omissions(snapshot) == {
        "html#S2",
        "https://arxiv.org/pdf/2612.00001v1#page=1",
        "https://arxiv.org/pdf/2612.00001v1#page=3",
    }


def test_real_pdf_child_page_budget_and_incomplete_stamp_rejected():
    body = pdf()
    with pytest.raises(arxiv.ArxivError, match="pdf_parser_failed"):
        arxiv.bounded_pdf_pages(body, deadline=time.monotonic() + 30, max_pages=1)
    from reportlab.pdfgen.canvas import Canvas

    output = io.BytesIO()
    canvas = Canvas(output, invariant=1)
    canvas.setTitle("Synthetic paper 0 arXiv:2612.00001v2")
    canvas.drawString(30, 750, "Synthetic paper 0")
    canvas.save()
    with pytest.raises(ValueError, match="source_version"):
        arxiv.parse_fixed_version_source(
            output.getvalue(),
            arxiv_id="2612.00001",
            version="v2",
            title="Synthetic paper 0",
            format="pdf",
            deadline=time.monotonic() + 30,
        )


def test_cli_main_registers_resolver_and_returns_pending(tmp_path, monkeypatch, capsys):
    import sys

    from sage_vllm_daily import cli

    path = original(tmp_path, monkeypatch)
    model(monkeypatch, "pending")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "sage-daily",
            "resolve-paper-screen-once",
            "--date",
            "2026-12-07",
            "--selection-checkpoint",
            str(path),
            "--selection-sha256",
            sha(path.read_bytes()),
            "--data-root",
            str(tmp_path),
            "--output",
            str(tmp_path / "cli"),
            "--model",
            CONFIG.model,
            "--backend",
            "opencode-go",
        ],
    )
    assert cli.main() == 2
    receipt = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert receipt["schema_version"] == "paper-screen-resolution/1"
    assert receipt["artifact_valid"] and receipt["sealed"] and receipt["state"] == "sealed_pending"
    assert validate(tmp_path / "cli/selection.json")[0]["status"] == "pending"
    sys.argv[sys.argv.index("--selection-sha256") + 1] = "0" * 64
    sys.argv[sys.argv.index("--output") + 1] = str(tmp_path / "rejected")
    assert cli.main() == 2
    rejected = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert (
        rejected["state"] == "preflight_rejected"
        and not rejected["artifact_valid"]
        and not rejected["sealed"]
    )
    assert not (tmp_path / "rejected/selection.json").exists()


def test_legacy_v1_pdf_supplement_replays_bounded_and_reports_other_pages(tmp_path):
    from test_source_review_recovery import card
    from test_source_supplement_formats import archive, pdf_bytes

    from sage_vllm_daily.contracts.paper_screening import supplement_omissions
    from sage_vllm_daily.orchestration.source_review import _fulltext_title, read_source_supplement

    item = card(1)
    files, spec = archive(tmp_path, item, pdf_bytes(), pdf=True, fragments=["page=2"])
    refs = sources._supplement(
        item.model_dump(mode="json"),
        [{"source_root": str(tmp_path), "source_files": files, "source_spec": spec}],
        tmp_path / "snapshots",
        read_source_supplement,
    )
    snapshot = json.loads(Path(refs[0]["path"]).read_bytes())
    replay = sources.make_source_snapshot_replay(
        source_supplement_reader=read_source_supplement, title_normalizer=_fulltext_title
    )
    material, _ = _verified_source_snapshot(
        refs[0], item.event.model_dump(mode="json"), None, source_snapshot_replay=replay
    )
    assert len(material) == 1
    assert supplement_omissions(snapshot) == {"https://arxiv.org/pdf/2612.00001v1#page=1"}


def test_redirect_with_oversized_body_is_still_integrity_failure(tmp_path, monkeypatch):
    candidate = missing_candidate(tmp_path, monkeypatch)
    calls = http_sources(
        monkeypatch,
        lambda req: httpx.Response(
            302,
            content=b"x" * 8_000_001,
            headers={"Location": "https://arxiv.org/pdf/2612.00001v2"},
        ),
    )
    directory = tmp_path / "sources"
    with pytest.raises(ValueError, match="source_redirect"):
        sources.refresh_fixed_version_sources(
            candidate, directory=directory, deadline=time.monotonic() + 60
        )
    assert len(calls) == 1
    receipt = json.loads(next(directory.glob("acquisition-*.json")).read_bytes())[0]
    assert receipt["received_bytes"] == 8_000_001 and not receipt["body_complete"]
    assert receipt["error"] == "source_redirect"


def test_zero_request_final_cannot_borrow_old_failed_requests(tmp_path, monkeypatch):
    from sage_vllm_daily.contracts.paper_screening import _usage_sum, billing_sum

    path = original(tmp_path, monkeypatch)
    model(monkeypatch)
    result = resolve(path, tmp_path)
    audit, _ = validate(result)
    row = audit["decisions"][0]
    ref = row["attempt_journal_refs"][0]
    journal_path = Path(ref["path"])
    journal = json.loads(journal_path.read_bytes())
    journal.update(calls=[], usage=_usage_sum([]), billing=billing_sum([]))
    journal_path.write_bytes(canonical(journal))
    ref["sha256"] = audit["files_sha256"][str(journal_path)] = sha(journal_path.read_bytes())
    audit["journal_refs"] = [ref if r["path"] == ref["path"] else r for r in audit["journal_refs"]]
    for field, total in (("usage", _usage_sum), ("billing", billing_sum)):
        row[field]["attempt"] = total([])
        row[field]["cumulative"] = total([row[field]["prior"], row[field]["attempt"]])
        audit[field] = {part: row[field][part] for part in ("prior", "attempt", "cumulative")}
    result.write_bytes(canonical(audit))
    with pytest.raises(ValueError, match="judgment_never_ran"):
        validate(result)


def test_archived_pdf_tampering_is_rejected_without_http(tmp_path, monkeypatch):
    candidate = missing_candidate(tmp_path, monkeypatch, "v2")
    body = pdf()
    calls = http_sources(
        monkeypatch,
        lambda req: httpx.Response(404)
        if "/html/" in req.url.path
        else httpx.Response(200, content=body),
    )
    changed, _ = sources.refresh_fixed_version_sources(
        candidate, directory=tmp_path / "sources", deadline=time.monotonic() + 60
    )
    reference = changed["source_proof_refs"][-1]
    snapshot = json.loads(Path(reference["path"]).read_bytes())
    Path(snapshot["documents"][0]["raw_ref"]["path"]).write_bytes(body + b"tampered")
    with pytest.raises(ValueError, match="reference_changed"):
        _verified_source_snapshot(
            reference, candidate, None, source_snapshot_replay=sources.make_source_snapshot_replay()
        )
    assert len(calls) == 2


@pytest.mark.parametrize("output", ["resolved", "new-output"])
@pytest.mark.parametrize("damage", [None, "missing", "changed"])
def test_interrupted_rejection_is_indexed_and_never_resent(tmp_path, monkeypatch, output, damage):
    path = original(tmp_path, monkeypatch, count=2, pending={0: "quote", 1: "quote"})
    calls = model(monkeypatch, lambda wire: "redacted" if "00001@" in wire["paper_id"] else "keep")
    actual = recovery.screen_one_candidate

    def interrupt(*args, **kwargs):
        row = actual(*args, **kwargs)
        assert row["status"] == "pending"
        raise KeyboardInterrupt

    monkeypatch.setattr(recovery, "screen_one_candidate", interrupt)
    with pytest.raises(KeyboardInterrupt):
        resolve(path, tmp_path)
    monkeypatch.setattr(recovery, "screen_one_candidate", actual)
    journal = next((tmp_path / "paper-screen-resolve").rglob("attempt-*.json"))
    assert "synthetic-rejected-value" not in journal.read_text(encoding="utf-8")
    if damage:
        if damage == "missing":
            journal.unlink()
        else:
            journal.write_bytes(journal.read_bytes() + b" ")
        with pytest.raises(ValueError, match="index_incomplete|reference_changed"):
            resolve(path, tmp_path, output=output)
        assert len(calls) == 1
        return
    result = resolve(path, tmp_path, output=output)
    audit, _ = validate(result)
    assert (
        len(calls) == 2 and len(audit["pending_card_ids"]) == len(audit["selected_card_ids"]) == 1
    )
    assert audit["usage"]["attempt"]["requests"] == 2
    assert audit["billing"]["attempt"]["reported_go_allowance_usd"] == 0.002


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("prefix", [[], ["quote"]])
def test_paid_rejection_survives_retry_and_cache_hit(tmp_path, monkeypatch, changed, prefix):
    path = original(tmp_path, monkeypatch)
    _, inputs = validate(path)
    sequence = iter([*prefix, "redacted", "keep"])
    calls = model(monkeypatch, lambda wire: next(sequence))

    def run(name, history):
        result = operator._screen(
            inputs["parent_cards_ref"]["path"],
            day="2026-12-07",
            collection_path=tmp_path / "collection",
            reader_checkpoint=None,
            state_dir=tmp_path / "state",
            output_dir=tmp_path / name,
            config=CONFIG,
            history=history,
        )
        return validate(result)[0]

    refused = run("refused", {})
    assert refused["status"] == "pending"
    assert refused["usage"]["attempt"]["requests"] == 1 + len(prefix)
    for name in ("retry", "cached"):
        audit = run(name, {"changed": True} if changed else {})
        assert audit["status"] == "complete"
        assert audit["decisions"][0]["cache_hit"] == (name == "cached")
        count = 4 + len(prefix)
        assert audit["usage"]["cumulative"]["requests"] == count
        assert audit["usage"]["cumulative"]["tokens"] == 30 * count
        assert audit["billing"]["cumulative"]["reported_go_allowance_usd"] == 0.001 * count
        assert len(calls) == 2 + len(prefix)


@pytest.mark.parametrize(
    "damage", ["duplicate", "tokens", "requests", "billing", "reply", "hash", "decision"]
)
def test_rejection_ledger_rejects_forgery_even_with_updated_file_digest(
    tmp_path, monkeypatch, damage
):
    path = original(tmp_path, monkeypatch, pending={0: "redacted"})
    audit, _ = validate(path)
    row = audit["decisions"][0]
    ref = row["attempt_journal_refs"][0]
    journal_path = Path(ref["path"])
    journal = json.loads(journal_path.read_bytes())
    call = journal["calls"][0]
    if damage == "duplicate":
        copied = tmp_path / "duplicate.json"
        copied.write_bytes(journal_path.read_bytes())
        audit["files_sha256"][str(copied)] = ref["sha256"]
        row["cache_lineage"].append(dict(ref, path=str(copied)))
    elif damage in {"requests", "tokens"}:
        call["usage"][damage] = 0
    elif damage == "billing":
        call["billing"]["reported_go_allowance_usd"] = 0
    elif damage == "reply":
        call["reply"] = "{}"
    elif damage == "hash":
        del call["trace"][0]["reply_sha256"]
    else:
        journal["decision"]["reason"] += "tampered"
    if damage != "duplicate":
        journal_path.write_bytes(canonical(journal))
        ref["sha256"] = audit["files_sha256"][str(journal_path)] = sha(journal_path.read_bytes())
    path.write_bytes(canonical(audit))
    with pytest.raises(
        ValueError, match="duplicate_usage_journal|call_usage|call_billing|journal_rejection"
    ):
        validate(path)


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize(
    "damage", ["missing", "only-started", "only-index", "gap", "fingerprint", "digest"]
)
def test_normal_attempt_preflight_before_any_request(tmp_path, monkeypatch, changed, damage):
    path = original(tmp_path, monkeypatch, count=2, pending={0: "quote", 1: "redacted"})
    audit, inputs = validate(path)
    state = tmp_path / "state"
    ref = audit["decisions"][1]["attempt_journal_refs"][0]
    target = Path(ref["path"])
    index = next(
        p for p in state.rglob("journal-index/*.json") if json.loads(p.read_bytes()) == ref
    )
    started = index.with_suffix(".started.json")
    if damage in {"missing", "only-started", "only-index"}:
        target.unlink()
        if damage == "only-started":
            index.unlink()
        if damage == "only-index":
            started.unlink()
    elif damage == "gap":
        target.rename(target.with_name("attempt-0002.json"))
        index.unlink()
        started.unlink()
    elif damage == "fingerprint":
        started.write_bytes(canonical({"path": str(target), "fingerprint": "0" * 64}))
    else:
        index.write_bytes(canonical(dict(ref, sha256="0" * 64)))

    def snapshot():
        return {p: p.read_bytes() for p in state.rglob("*") if p.is_file()}

    before = snapshot()
    calls = model(monkeypatch)
    with pytest.raises(ValueError, match="paper_screen_(attempt|rejection)"):
        operator._screen(
            inputs["parent_cards_ref"]["path"],
            day="2026-12-07",
            collection_path=tmp_path / "collection",
            reader_checkpoint=None,
            state_dir=state,
            output_dir=tmp_path / "retry",
            config=CONFIG,
            history={"a": 1} if changed else {},
        )
    assert not calls and not (tmp_path / "retry/selection.json").exists()
    assert snapshot() == before
