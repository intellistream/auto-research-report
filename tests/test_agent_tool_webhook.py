"""Offline callback acceptance: fake DNS/sockets only, never third-party probes."""

import hashlib
import hmac
import http.client
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_topic_agent_jobs import OWNER, REPORT, SOURCE

from sage_vllm_daily.topics import agent_webhook
from sage_vllm_daily.topics.agent_storage import AgentResearchStore
from sage_vllm_daily.topics.agent_webhook import (
    MAX_BODY_BYTES,
    DeliveryError,
    OutboxDispatcher,
    ReplayStore,
    WebhookError,
    WebhookRegistry,
    post_pinned,
    public_target,
    sign_webhook,
    verify_webhook,
)

SECRET = "offline-Signing-Key_2x7Q9N3vLpJr6GzD4mF8C"
URL = "https://receiver.example.org/research-hook"


def registry():
    return WebhookRegistry({OWNER: {"rsi": {"url": URL, "secret": SECRET}}})


@pytest.fixture
def queue(tmp_path):
    clock = [1_800_000_000.0]
    store = AgentResearchStore(tmp_path / "machine", clock=lambda: clock[0])
    return store, clock


def completed(store, *, status="complete", webhook_id="rsi", query="private research sentinel"):
    job = store.submit_job(
        query, owner_key_id=OWNER, model_signature="offline", webhook_id=webhook_id
    ).job
    store.claim_next()
    if status == "complete":
        store.complete_job(
            job["id"], REPORT, owner_key_id=OWNER, source_commit=SOURCE, model_attempts_used=0
        )
    else:
        store.fail_job(
            job["id"],
            owner_key_id=OWNER,
            error_code="execution_failed",
            retryable=False,
            model_attempts_used=0,
        )
    return job


def public_dns(host, port, deadline):
    assert host == "receiver.example.org" and port == 443 and deadline > time.monotonic()
    return ["8.8.8.8", "2001:4860:4860::8888"]


@pytest.mark.parametrize(
    "address",
    [
        "0.0.0.0",
        "10.0.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "172.16.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "198.18.0.1",
        "192.0.2.1",
        "224.0.0.1",
        "240.0.0.1",
        "::",
        "::1",
        "fe80::1",
        "fc00::1",
        "ff02::1",
        "2001:db8::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "64:ff9b::7f00:1",
        "2002:7f00:1::",
    ],
)
def test_all_dns_results_must_be_public_including_mapped_addresses(address):
    with pytest.raises(DeliveryError, match="delivery failed"):
        public_target(URL, resolve=lambda *a: ["8.8.8.8", address], deadline=time.monotonic() + 5)


@pytest.mark.parametrize(
    "url",
    [
        "http://receiver.example.org/hook",
        "https://user:pass@receiver.example.org/hook",
        "https://localhost/hook",
        "https://name.internal/hook",
        "https://name.local/hook",
        "https://receiver.example.org/hook#fragment",
        "https://receiver.example.org:0/hook",
        "https://receiver.example.org/hook?token=forbidden",
        "https://receiver.example.org/\r\nheader",
        "https://[fe80::1%25eth0]/hook",
        "https://receiver.example.org\\@127.0.0.1/",
    ],
)
def test_registry_rejects_unsafe_urls_without_resolving(url):
    with pytest.raises(WebhookError):
        WebhookRegistry({OWNER: {"rsi": {"url": url, "secret": SECRET}}})


def test_public_ip_validation_and_deadline_are_separate_from_dns():
    assert public_target(URL, resolve=public_dns, deadline=time.monotonic() + 5)[3] == (
        "8.8.8.8",
        "2001:4860:4860::8888",
    )
    assert public_target(
        "https://8.8.8.8/hook",
        resolve=lambda *a: pytest.fail("literal must not resolve"),
        deadline=time.monotonic() + 5,
    )[3] == ("8.8.8.8",)
    with pytest.raises(TimeoutError):
        public_target(URL, resolve=lambda *a: pytest.fail("expired"), deadline=time.monotonic() - 1)


@pytest.mark.parametrize(
    "address",
    [
        "::ffff:8.8.8.8",
        "::ffff:808:808",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
    ],
)
@pytest.mark.parametrize("literal", [False, True])
def test_all_ipv4_mapped_destinations_are_rejected_without_public_exceptions(address, literal):
    def resolve(*_):
        assert not literal
        return ["8.8.8.8", address]

    with pytest.raises(DeliveryError) as error:
        public_target(
            f"https://[{address}]/hook" if literal else URL,
            resolve=resolve,
            deadline=time.monotonic() + 5,
        )
    assert error.value.code == "blocked_destination" and error.value.permanent


def signed_body(*, owner=OWNER, service="agent-research"):
    job = str(uuid4())
    prefix = f"/api/agent/research/jobs/{job}"
    return json.dumps(
        {
            "service": service,
            "owner": owner,
            "eventId": str(uuid4()),
            "jobId": job,
            "status": "complete",
            "finishedAt": "2026-12-19T01:00:00Z",
            "reports": {"markdown": prefix + "/report.md", "json": prefix + "/report.json"},
        },
        separators=(",", ":"),
    ).encode()


def headers(body, timestamp=1800000000):
    return {
        "X-Research-Timestamp": str(timestamp),
        "X-Research-Signature": sign_webhook(SECRET, timestamp, body),
    }


def test_signature_uses_exact_timestamp_dot_and_raw_bytes(monkeypatch):
    body = signed_body()
    expected = (
        "sha256=" + hmac.new(SECRET.encode(), b"1800000000." + body, hashlib.sha256).hexdigest()
    )
    assert headers(body)["X-Research-Signature"] == expected
    calls = []
    compare = hmac.compare_digest
    monkeypatch.setattr(
        agent_webhook.hmac, "compare_digest", lambda a, b: (calls.append((a, b)), compare(a, b))[1]
    )
    assert (
        verify_webhook(body, headers(body), secret=SECRET, owner=OWNER, now=1800000300)["owner"]
        == OWNER
    )
    assert calls
    assert verify_webhook(body, headers(body), secret=SECRET, owner=OWNER, now=1799999700)


@pytest.mark.parametrize(
    "fault", ["old", "future", "duplicate", "signature", "body", "owner", "size", "path"]
)
def test_receipt_authentication_and_signed_fields_fail_closed(fault):
    body = signed_body()
    request_headers = headers(body)
    now = 1800000000
    owner = OWNER
    if fault == "old":
        now += 301
    elif fault == "future":
        now -= 301
    elif fault == "duplicate":
        request_headers = list(request_headers.items()) + [("x-research-timestamp", "1800000000")]
    elif fault == "signature":
        request_headers["X-Research-Signature"] = "sha256=" + "0" * 64
    elif fault == "body":
        body += b" "
    elif fault == "owner":
        owner = "another-team"
    elif fault == "size":
        body = b" " * (MAX_BODY_BYTES + 1)
    else:
        payload = json.loads(body)
        payload["reports"]["markdown"] = "https://elsewhere.invalid/private"
        body = json.dumps(payload).encode()
        request_headers = headers(body)
    with pytest.raises(WebhookError):
        verify_webhook(body, request_headers, secret=SECRET, owner=owner, now=now)


def test_persistent_dedup_is_atomic_and_handler_can_share_sqlite_transaction(tmp_path):
    path = tmp_path / "inbox.sqlite3"
    inbox = ReplayStore(path)
    body = signed_body()

    def handle(db, event):
        db.execute("CREATE TABLE IF NOT EXISTS effects(event TEXT PRIMARY KEY)")
        db.execute("INSERT INTO effects VALUES (?)", (event["eventId"],))

    def receive(_):
        return inbox.receive(
            body, headers(body), secret=SECRET, owner=OWNER, now=1800000000, handler=handle
        )["alreadyProcessed"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(receive, range(16)))
    assert results.count(False) == 1 and results.count(True) == 15
    restarted = ReplayStore(path)
    assert restarted.receive(
        body, headers(body, 1800000001), secret=SECRET, owner=OWNER, now=1800000001
    )["alreadyProcessed"]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM effects").fetchone()[0] == 1
    new = signed_body()
    with pytest.raises(RuntimeError):
        inbox.receive(
            new,
            headers(new),
            secret=SECRET,
            owner=OWNER,
            now=1800000000,
            handler=lambda *a: (_ for _ in ()).throw(RuntimeError("rollback")),
        )
    assert not inbox.receive(new, headers(new), secret=SECRET, owner=OWNER, now=1800000000)[
        "alreadyProcessed"
    ]


def test_dedup_keys_include_service_owner_and_event_and_reject_body_collision(tmp_path):
    inbox = ReplayStore(tmp_path / "inbox.sqlite3")
    payload = json.loads(signed_body())
    for service, owner in [
        ("agent-research", OWNER),
        ("other-service", OWNER),
        ("agent-research", "another-team"),
    ]:
        body = json.dumps({**payload, "service": service, "owner": owner}).encode()
        assert not inbox.receive(
            body, headers(body), secret=SECRET, owner=owner, service=service, now=1800000000
        )["alreadyProcessed"]
    body = json.dumps({**payload, "finishedAt": "2026-12-19T02:00:00Z"}).encode()
    with pytest.raises(WebhookError):
        inbox.receive(body, headers(body), secret=SECRET, owner=OWNER, now=1800000000)


def test_retry_has_stable_signed_event_and_fresh_timestamp_with_no_private_content(queue):
    store, clock = queue
    job = completed(store)
    sent = []
    resolved = []

    def resolve(*args):
        resolved.append(args[:2])
        return public_dns(*args)

    def post(target, body, request_headers, *, deadline):
        event = verify_webhook(body, request_headers, secret=SECRET, owner=OWNER, now=clock[0])
        sent.append((body, request_headers, event))
        assert b"private research sentinel" not in body and SECRET.encode() not in body
        assert b"Bearer" not in body and URL.encode() not in body
        assert set(request_headers) == {
            "Content-Type",
            "User-Agent",
            "X-Research-Timestamp",
            "X-Research-Signature",
        }
        return 503 if len(sent) == 1 else 204

    dispatcher = OutboxDispatcher(store, registry(), resolve=resolve, post=post)
    assert dispatcher.deliver_once()
    assert store.webhook_delivery(job["id"], owner_key_id=OWNER)["status"] == "pending"
    assert not dispatcher.deliver_once()
    clock[0] += 2
    restarted = OutboxDispatcher(
        AgentResearchStore(store.data_dir, clock=lambda: clock[0]),
        registry(),
        resolve=resolve,
        post=post,
    )
    assert restarted.deliver_once()
    assert sent[0][0] == sent[1][0] and sent[0][2]["eventId"] == sent[1][2]["eventId"]
    assert sent[0][1]["X-Research-Timestamp"] != sent[1][1]["X-Research-Timestamp"]
    assert sent[0][1]["X-Research-Signature"] != sent[1][1]["X-Research-Signature"]
    assert len(resolved) == 2
    assert store.webhook_delivery(job["id"], owner_key_id=OWNER)["status"] == "delivered"
    assert store.get_job(job["id"], owner_key_id=OWNER)["modelAttemptsUsed"] == 0


@pytest.mark.parametrize("failure", ["http", "timeout", "exception", "large"])
def test_bounded_attempts_and_failures_preserve_reports_and_other_jobs(queue, failure):
    store, clock = queue
    first = completed(store)
    before = store.read_report_artifact(first["id"], owner_key_id=OWNER, fmt="md")
    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        if failure == "http":
            return 503
        if failure == "timeout":
            raise TimeoutError
        if failure == "exception":
            raise OSError("private URL/secret must not be stored")
        raise DeliveryError("response_too_large")

    dispatcher = OutboxDispatcher(store, registry(), resolve=public_dns, post=fail)
    for _ in range(4):
        assert dispatcher.deliver_once()
        clock[0] += 31
    assert not dispatcher.deliver_once() and len(calls) == 4
    assert store.webhook_delivery(first["id"], owner_key_id=OWNER)["status"] == "failed"
    assert store.read_report_artifact(first["id"], owner_key_id=OWNER, fmt="md") == before
    other = completed(store, query="a second unrelated research task")
    assert store.get_job(other["id"], owner_key_id=OWNER)["status"] == "complete"


def test_rebinding_and_redirect_never_follow_or_send_private_addresses(queue):
    store, clock = queue
    job = completed(store)
    answers = iter([["8.8.8.8"], ["127.0.0.1"]])
    calls = []
    dispatcher = OutboxDispatcher(
        store,
        registry(),
        resolve=lambda *a: next(answers),
        post=lambda *a, **k: (calls.append(1), 503)[1],
    )
    assert dispatcher.deliver_once()
    clock[0] += 2
    assert dispatcher.deliver_once() and calls == [1]
    assert (
        store.webhook_delivery(job["id"], owner_key_id=OWNER)["lastError"] == "blocked_destination"
    )
    redirected = completed(store, query="redirected task")
    dispatcher = OutboxDispatcher(store, registry(), resolve=public_dns, post=lambda *a, **k: 302)
    assert dispatcher.deliver_once()
    assert store.webhook_delivery(redirected["id"], owner_key_id=OWNER)["status"] == "failed"


def test_claim_lease_recovery_is_bounded_and_stale_receipts_cannot_overwrite(queue):
    store, clock = queue
    job = completed(store)
    first = store.claim_webhook()
    assert not AgentResearchStore(store.data_dir, clock=lambda: clock[0]).claim_webhook()
    clock[0] += 31
    second = store.claim_webhook()
    assert second["event_id"] == first["event_id"] and second["attempts"] == 2
    assert not store.finish_webhook(first["event_id"], first["claim_token"])
    for _ in range(2):
        clock[0] += 31
        assert store.claim_webhook()
    clock[0] += 31
    assert not store.claim_webhook()
    delivery = store.webhook_delivery(job["id"], owner_key_id=OWNER)
    assert delivery["attempts"] == 4 and delivery["lastError"] == "attempts_exhausted"


@pytest.mark.parametrize("status", ["complete", "failed"])
def test_terminal_and_outbox_are_one_transaction(queue, status):
    store, _ = queue
    job = store.submit_job(
        "atomic research task", owner_key_id=OWNER, model_signature="offline", webhook_id="rsi"
    ).job
    store.claim_next()
    with store._connection() as db:
        db.execute(
            "CREATE TRIGGER deny_outbox BEFORE INSERT ON agent_webhook_outbox BEGIN SELECT RAISE(ABORT,'offline failure'); END"
        )

    def finish():
        if status == "complete":
            store.complete_job(
                job["id"], REPORT, owner_key_id=OWNER, source_commit=SOURCE, model_attempts_used=1
            )
        else:
            store.fail_job(
                job["id"],
                owner_key_id=OWNER,
                error_code="execution_failed",
                retryable=False,
                model_attempts_used=1,
            )

    with pytest.raises(sqlite3.IntegrityError):
        finish()
    current = store.get_job(job["id"], owner_key_id=OWNER)
    assert current["status"] == "running" and current["modelAttemptsUsed"] == 0
    assert store.webhook_delivery(job["id"], owner_key_id=OWNER)["eventId"] is None
    assert not list(store.artifacts_dir.iterdir())
    with store._connection() as db:
        db.execute("DROP TRIGGER deny_outbox")
    finish()
    event = store.claim_webhook()
    assert json.loads(event["body"])["status"] == status
    assert bool(json.loads(event["body"])["reports"]) == (status == "complete")


def test_recovery_generates_failed_event_once_and_cleanup_retains_pending_delivery(queue):
    store, clock = queue
    job = store.submit_job(
        "interrupted task", owner_key_id=OWNER, model_signature="offline", webhook_id="rsi"
    ).job
    store.claim_next()
    assert store.recover_orphaned_running() == 1 and store.recover_orphaned_running() == 0
    clock[0] += 8 * 86400
    assert store.cleanup_expired_jobs() == 0
    dispatcher = OutboxDispatcher(
        store,
        WebhookRegistry(),
        resolve=lambda *a: pytest.fail("revoked registry"),
        post=lambda *a: pytest.fail("revoked registry"),
    )
    assert dispatcher.deliver_once()
    assert store.webhook_delivery(job["id"], owner_key_id=OWNER)["lastError"] == "not_registered"
    assert store.cleanup_expired_jobs() == 1


def test_pinned_tls_uses_validated_ip_original_host_and_bounded_response(monkeypatch):
    connected = []
    snis = []
    writes = []
    sockets = []

    class FakeSocket:
        def __init__(self, *args):
            sockets.append(self)

        def settimeout(self, value):
            assert 0 < value <= 5

        def connect(self, address):
            connected.append(address)

        def do_handshake(self):
            pass

        def shutdown(self, *args):
            pass

        def close(self):
            pass

    monkeypatch.setattr(agent_webhook.socket, "socket", FakeSocket)
    monkeypatch.setattr(
        agent_webhook.ssl,
        "create_default_context",
        lambda: SimpleNamespace(wrap_socket=lambda sock, **kw: (snis.append(kw), sock)[1]),
    )

    def request(self, method, path, body, headers):
        self.connect()
        writes.append((method, path, body, headers, self.host))

    monkeypatch.setattr(http.client.HTTPSConnection, "request", request)
    status = [204]
    body = [b"ok"]
    reads = []
    monkeypatch.setattr(
        http.client.HTTPSConnection,
        "getresponse",
        lambda _: SimpleNamespace(status=status[0], read=lambda n: (reads.append(n), body[0])[1]),
    )
    monkeypatch.setenv("HTTPS_PROXY", "http://offline-proxy.invalid:1")
    monkeypatch.setattr(
        agent_webhook.socket,
        "getaddrinfo",
        lambda *a, **k: pytest.fail("must not resolve again during connect"),
    )
    target = public_target(URL, resolve=public_dns, deadline=time.monotonic() + 5)
    assert post_pinned(target, b"payload", {}, deadline=time.monotonic() + 5) == 204
    assert connected == [("8.8.8.8", 443)] and snis[0]["server_hostname"] == "receiver.example.org"
    assert writes[0][0:2] == ("POST", "/research-hook") and writes[0][-1] == "receiver.example.org"
    assert reads == [4097]
    status[0] = 302
    with pytest.raises(DeliveryError) as error:
        post_pinned(target, b"payload", {}, deadline=time.monotonic() + 5)
    assert error.value.code == "redirect_blocked"
    status[0] = 200
    body[0] = b"x" * 4097
    with pytest.raises(DeliveryError) as error:
        post_pinned(target, b"payload", {}, deadline=time.monotonic() + 5)
    assert error.value.code == "response_too_large"


def test_callback_thread_is_bounded_and_can_stop_without_touching_research(queue):
    store, _ = queue
    completed(store)
    delivered = threading.Event()
    dispatcher = OutboxDispatcher(
        store,
        registry(),
        resolve=public_dns,
        post=lambda *a, **k: (delivered.set(), 204)[1],
        poll_seconds=0.01,
    )
    dispatcher.start()
    try:
        assert dispatcher.ready() and delivered.wait(2)
    finally:
        dispatcher.stop()
    assert not dispatcher.ready()


def test_absolute_deadline_interrupts_slow_response_even_after_connection_detach(monkeypatch):
    closed = threading.Event()

    class FakeSocket:
        def __init__(self, *args):
            pass

        def settimeout(self, value):
            assert value > 0

        def connect(self, address):
            pass

        def do_handshake(self):
            pass

        def shutdown(self, *args):
            closed.set()

        def close(self):
            pass

    monkeypatch.setattr(agent_webhook.socket, "socket", FakeSocket)
    monkeypatch.setattr(
        agent_webhook.ssl,
        "create_default_context",
        lambda: SimpleNamespace(wrap_socket=lambda sock, **kw: sock),
    )
    monkeypatch.setattr(
        http.client.HTTPSConnection, "request", lambda self, *a, **k: self.connect()
    )

    def headers_then_slow_body(connection):
        # HTTPConnection may detach its socket when the peer says Connection:
        # close. The response's file object still owns the active connection.
        connection.sock = None
        assert closed.wait(1)
        raise TimeoutError

    monkeypatch.setattr(http.client.HTTPSConnection, "getresponse", headers_then_slow_body)
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        post_pinned(
            ("receiver.example.org", 443, "/hook", ("8.8.8.8",)), b"body", {}, deadline=start + 0.05
        )
    assert time.monotonic() - start < 1


@pytest.mark.parametrize("fault", ["duplicate", "headers", "short_key", "reuse_bearer"])
def test_registration_config_fails_closed_without_exposing_credentials(fault):
    value = {OWNER: {"rsi": {"url": URL, "secret": SECRET}}}
    env = {}
    if fault == "headers":
        value[OWNER]["rsi"]["headers"] = {"Authorization": "forbidden"}
    elif fault == "short_key":
        value[OWNER]["rsi"]["secret"] = "short"
    elif fault == "reuse_bearer":
        env["AGENT_RESEARCH_API_KEYS"] = json.dumps({OWNER: SECRET})
    raw = json.dumps(value)
    if fault == "duplicate":
        raw = '{ "' + OWNER + '":{}, "' + OWNER + '":{} }'
    env[agent_webhook.WEBHOOK_ENV] = raw
    with pytest.raises(WebhookError) as error:
        WebhookRegistry.from_env(env)
    assert SECRET not in str(error.value) and URL not in str(error.value)
