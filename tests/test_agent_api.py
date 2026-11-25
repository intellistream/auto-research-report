"""Deterministic agent API, channel isolation, leases, and outbound webhook security."""

import asyncio
import hashlib
import hmac
import ipaddress
import json
import socket
import sqlite3
from threading import Event
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest

pytest.importorskip("fastapi")

from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request
from test_topic_api import query_report
from test_topic_storage import create_v1_database

from sage_vllm_daily.agents.harness import HarnessCancelled
from sage_vllm_daily.config import research_max_dynamic_seconds
from sage_vllm_daily.topics import api, jobs
from sage_vllm_daily.topics.api import AGENT_JOBS_PATH, JOBS_PATH, create_app
from sage_vllm_daily.topics.jobs import ResearchWorker, validate_webhook_url
from sage_vllm_daily.topics.storage import (
    IdempotencyConflict,
    JobCapacity,
    JobNotFound,
    JobRateLimited,
    ResearchStore,
)

AUTH = {"Authorization": "Bearer secret-one"}
SECRET = "webhook-fixture-secret-123"
WEBHOOK = "https://example.com/callback?private=do-not-expose"


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    for name in (
        "RESEARCH_PUBLIC_MODE",
        "RESEARCH_WEB_DIR",
        "RESEARCH_ALLOWED_ORIGINS",
        "RESEARCH_AGENT_MAX_ACTIVE",
        "RESEARCH_AGENT_MAX_HOURLY",
        "RESEARCH_MAX_DYNAMIC_SECONDS",
        "RESEARCH_WEBHOOK_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RESEARCH_DATA_DIR", str(tmp_path / "api"))
    monkeypatch.setenv("RESEARCH_AGENT_API_KEYS", "key1:secret-one,key2:secret-two,raw-secret")


def public_dns(hostname, port, *, type):
    return [(socket.AF_INET, type, 6, "", ("93.184.216.34", port))]


def no_pdf(*args):
    raise AssertionError("Agent jobs must never render PDF")


def simple_markdown(report):
    return "---\naudience: agent\n---\n# " + report["query"] + "\n"


def application(query=query_report, **kwargs):
    kwargs.setdefault("markdown_renderer", simple_markdown)
    kwargs.setdefault("webhook_resolve_dns", public_dns)
    kwargs.setdefault("webhook_retry_delays", ())
    return create_app(query, kwargs.pop("pdf_renderer", no_pdf), **kwargs)


def wait_for(predicate):
    until = monotonic() + 5
    while monotonic() < until:
        result = predicate()
        if result:
            return result
        sleep(0.01)
    pytest.fail("background operation did not finish")


def await_job(client, path, *, webhook=False, headers=AUTH):
    def finished():
        response = client.get(path, headers=headers)
        assert response.status_code == 200
        job = response.json()
        if job["status"] not in {"complete", "failed"}:
            return None
        if webhook and job["webhook"]["status"] not in {"delivered", "failed"}:
            return None
        return job

    return wait_for(finished)


def submit(client, *, headers=AUTH, **parameters):
    response = client.post(
        AGENT_JOBS_PATH, json={"query": "KV cache", **parameters}, headers=headers
    )
    assert response.status_code == 202, response.text
    return response


def assert_scrubbed(client, job_id):
    store = client.app.state.research_store
    with sqlite3.connect(store.path) as connection:
        assert connection.execute(
            "SELECT webhook_secret FROM jobs WHERE id=?", (job_id,)
        ).fetchone() == (None,)


@pytest.mark.parametrize("configured", [None, "", " , , "])
def test_unconfigured_auth_fails_closed_on_every_endpoint(monkeypatch, configured):
    if configured is None:
        monkeypatch.delenv("RESEARCH_AGENT_API_KEYS")
    else:
        monkeypatch.setenv("RESEARCH_AGENT_API_KEYS", configured)
    with TestClient(application()) as client:
        path = f"{AGENT_JOBS_PATH}/{uuid4()}"
        # Auth runs before body, UUID, or job lookup validation.
        assert client.post(AGENT_JOBS_PATH, content=b"bad", headers=AUTH).status_code == 503
        for suffix in ("", "/report.md", "/report.json"):
            assert client.get(path + suffix, headers=AUTH).status_code == 503
        assert client.get(f"{AGENT_JOBS_PATH}/invalid", headers=AUTH).status_code == 503


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Basic secret-one"},
        {"Authorization": "Bearer wrong"},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer  secret-one"},
        {"Authorization": "Bearer secret-one extra"},
        [("Authorization", "Bearer secret-one"), ("Authorization", "Bearer secret-one")],
    ],
)
def test_invalid_auth_returns_bearer_challenge_on_every_endpoint(headers):
    with TestClient(application()) as client:
        path = f"{AGENT_JOBS_PATH}/{uuid4()}"
        responses = [client.post(AGENT_JOBS_PATH, content=b"bad", headers=headers)]
        responses.extend(
            client.get(path + suffix, headers=headers)
            for suffix in ("", "/report.md", "/report.json")
        )
        for response in responses:
            assert response.status_code == 401
            assert response.headers["www-authenticate"] == "Bearer"


def test_auth_is_dynamic_checks_all_keys_and_supports_raw_fallback(monkeypatch):
    original = hmac.compare_digest
    comparisons = []

    def compare(left, right):
        comparisons.append(right)
        return original(left, right)

    monkeypatch.setenv("RESEARCH_AGENT_API_KEYS", " key1:secret-one , bad/id:raw , plain ")
    monkeypatch.setattr(api.hmac, "compare_digest", compare)
    request = Request({"type": "http", "headers": [(b"authorization", b"bEaReR secret-one")]})
    assert api._agent_key(request) == "key1"
    assert comparisons == [b"secret-one", b"bad/id:raw", b"plain"]
    raw = Request({"type": "http", "headers": [(b"authorization", b"Bearer bad/id:raw")]})
    assert api._agent_key(raw) == "key_" + hashlib.sha256(b"bad/id:raw").hexdigest()[:16]
    with TestClient(application()) as client:
        created = submit(client)
        monkeypatch.setenv("RESEARCH_AGENT_API_KEYS", "new:replacement")
        assert client.get(created.headers["location"], headers=AUTH).status_code == 401


def test_full_lifecycle_progress_and_agent_artifacts_without_html_or_pdf(monkeypatch):
    calls = []

    def forbidden_html(report):
        calls.append("html")
        raise AssertionError("Agent jobs must never render HTML")

    def forbidden_pdf(report, path):
        calls.append("pdf")
        raise AssertionError("Agent jobs must never render PDF")

    def query(query, *, days, progress, channel, on_progress, cancel_event, max_dynamic_seconds):
        assert channel == "agent" and not cancel_event.is_set()
        assert type(max_dynamic_seconds) is int and max_dynamic_seconds == 600
        on_progress(
            {"stage": "verifying", "checked": 3, "budgetSeconds": 600, "maxGraphSteps": 500}
        )
        return query_report(query, days=days, progress=progress)

    monkeypatch.setattr(jobs, "html_report", forbidden_html)
    monkeypatch.setenv("RESEARCH_MAX_DYNAMIC_SECONDS", "600")
    with TestClient(application(query, pdf_renderer=forbidden_pdf)) as client:
        created = submit(client)
        assert created.headers["location"] == f"{AGENT_JOBS_PATH}/{created.json()['id']}"
        assert created.headers["cache-control"] == "no-store"
        job = await_job(client, created.headers["location"])
        assert job["status"] == "complete" and job["channel"] == job["audience"] == "agent"
        assert job["heartbeatAt"].endswith("Z") and job["progress"]["checked"] == 3
        assert (job["budgetSeconds"], job["maxGraphSteps"]) == (600, 500)
        assert "verifying" in job["stageHistory"]
        assert set(job["report"]) == {"markdown", "json"}
        for download in (False, True):
            markdown = client.get(
                job["report"]["markdown"], headers=AUTH, params={"download": download}
            )
            assert markdown.status_code == 200
            assert markdown.headers["content-type"] == "text/markdown; charset=utf-8"
            assert markdown.headers["cache-control"] == "no-store"
            disposition = "attachment" if download else "inline"
            assert markdown.headers["content-disposition"] == (
                f'{disposition}; filename="research-{job["id"]}.md"'
            )
            assert markdown.text == simple_markdown({"query": "KV cache"})
            structured = client.get(
                job["report"]["json"], headers=AUTH, params={"download": download}
            )
            assert structured.status_code == 200 and structured.json()["query"] == "KV cache"
            assert structured.headers["content-disposition"].startswith(disposition)
        assert not calls


def test_real_markdown_renderer_produces_frontmatter_and_all_sections():
    with TestClient(application(markdown_renderer=None)) as client:
        created = submit(client)
        job = await_job(client, created.headers["location"])
        assert job["status"] == "complete"
        response = client.get(job["report"]["markdown"], headers=AUTH)
        frontmatter, body = response.text.removeprefix("---\n").split("\n---\n", 1)
        assert response.text.startswith("---\n")
        assert 'format: "research-report-agent-markdown"' in frontmatter
        assert 'audience: "agent"' in frontmatter
        assert "# " in body and "KV cache" in body
        for number in range(1, 9):
            assert f"## {number}. " in body
        assert "\r" not in response.text


def test_pending_artifacts_conflict_and_legacy_kwargs_wrappers_remain_compatible():
    started, release = Event(), Event()

    def waiting(query, **channel):
        started.set()
        assert release.wait(5)
        return query_report(query, **channel)

    with TestClient(application(waiting)) as client:
        try:
            first = submit(client)
            assert started.wait(3)
            second = submit(client, query="queued query")
            for created in (first, second):
                for suffix in ("/report.md", "/report.json"):
                    assert (
                        client.get(created.headers["location"] + suffix, headers=AUTH).status_code
                        == 409
                    )
        finally:
            release.set()
        assert await_job(client, first.headers["location"])["status"] == "complete"
        assert await_job(client, second.headers["location"])["status"] == "complete"


@pytest.mark.parametrize("public", [False, True])
def test_channels_and_agent_keys_are_strictly_isolated(monkeypatch, public):
    monkeypatch.setenv("RESEARCH_PUBLIC_MODE", str(int(public)))
    with TestClient(application()) as client:
        first = submit(client, headers={**AUTH, "Idempotency-Key": "shared-key"})
        job = await_job(client, first.headers["location"])
        for secret in ("secret-two", "raw-secret"):
            headers = {"Authorization": f"Bearer {secret}", "Idempotency-Key": "shared-key"}
            for suffix in ("", "/report.md", "/report.json"):
                assert (
                    client.get(first.headers["location"] + suffix, headers=headers).status_code
                    == 404
                )
            other = submit(client, headers=headers)
            assert other.json()["id"] != job["id"]
            assert (
                await_job(client, other.headers["location"], headers=headers)["status"]
                == "complete"
            )
        human_path = f"{JOBS_PATH}/{job['id']}"
        for suffix in ("", "/report.json", "/report.html", "/report.pdf"):
            assert client.get(human_path + suffix).status_code == 404
        assert client.delete(human_path).status_code == 404
        history = client.get(JOBS_PATH)
        assert history.status_code == (404 if public else 200)
        if not public:
            assert history.json()["jobs"] == []
        human = client.post(JOBS_PATH, json={"query": "human query"})
        assert human.status_code == 202
        agent_path = f"{AGENT_JOBS_PATH}/{human.json()['id']}"
        for suffix in ("", "/report.md", "/report.json"):
            assert client.get(agent_path + suffix, headers=AUTH).status_code == 404


def test_public_agent_idempotency_is_accepted_but_human_still_rejects(monkeypatch):
    monkeypatch.setenv("RESEARCH_PUBLIC_MODE", "1")
    headers = {**AUTH, "Idempotency-Key": "request-one"}
    with TestClient(application()) as client:
        assert (
            client.post(JOBS_PATH, json={"query": "KV cache"}, headers=headers).status_code == 422
        )
        first = submit(client, headers=headers)
        await_job(client, first.headers["location"])
        assert submit(client, headers=headers).json()["id"] == first.json()["id"]
        for changes in (
            {"query": "other query"},
            {"days": 60},
            {"force_refresh": True},
            {"webhook_url": WEBHOOK},
        ):
            response = client.post(
                AGENT_JOBS_PATH, json={"query": "KV cache", **changes}, headers=headers
            )
            assert response.status_code == 409


@pytest.mark.parametrize("first_channel", ["human", "agent"])
def test_active_and_hourly_limits_are_independent(tmp_path, first_channel):
    store = ResearchStore(
        tmp_path, max_active=1, max_hourly=1, agent_max_active=1, agent_max_hourly=1
    )
    second_channel = "agent" if first_channel == "human" else "human"

    def enqueue(channel, query):
        return store.enqueue(query, 30, fingerprint=query, channel=channel)[0]

    first = enqueue(first_channel, "first")
    with pytest.raises(JobCapacity):
        enqueue(first_channel, "blocked")
    second = enqueue(second_channel, "second")
    store.fail(first["id"], "fixture")
    store.delete(first["id"])
    with pytest.raises(JobRateLimited):
        enqueue(first_channel, "hourly blocked")
    assert store.get(second["id"])["status"] == "queued"
    store.fail(second["id"], "fixture")
    store.delete(second["id"])
    with pytest.raises(JobRateLimited):
        enqueue(second_channel, "also hourly blocked")


def test_v1_public_database_migrates_and_accepts_agent_jobs(tmp_path):
    complete_id, queued_id, snapshot = create_v1_database(tmp_path, audience="public")
    store = ResearchStore(tmp_path, audience="public")
    with sqlite3.connect(store.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)
        columns = ",".join(snapshot["columns"])
        assert connection.execute(f"SELECT {columns} FROM jobs").fetchall() == snapshot["jobs"]
    assert store.get(complete_id)["channel"] == store.get(queued_id)["channel"] == "human"
    assert store.artifacts(complete_id)[1:] == ("<p>preserved</p>", b"%PDF-preserved")
    created, _ = store.enqueue(
        "agent query",
        30,
        fingerprint="new",
        channel="agent",
        agent_key_id="key1",
        idempotency_key="accepted",
    )
    assert store.get(created["id"], channel="agent", agent_key_id="key1")["status"] == "queued"


def test_worker_heartbeat_and_cooperative_shutdown(tmp_path):
    store = ResearchStore(tmp_path)
    started = Event()
    observed = {}

    def query(query, *, days, progress, channel, on_progress, cancel_event, max_dynamic_seconds):
        observed.update(channel=channel, cancel=cancel_event, budget=max_dynamic_seconds)
        for index in range(135):
            on_progress({"stage": f"verify-{index}", "seq": index})
        started.set()
        assert cancel_event.wait(5)
        raise InterruptedError("fixture cooperative cancellation")

    worker = ResearchWorker(
        store,
        query,
        no_pdf,
        heartbeat_interval=0.01,
        markdown_renderer=simple_markdown,
        max_dynamic_seconds=700,
    )
    job, _ = store.enqueue("cancel me", 30, fingerprint="cancel", channel="agent")
    worker.start()
    try:
        assert started.wait(3)
        heartbeat = store.get(job["id"])["heartbeatAt"]
        wait_for(lambda: store.get(job["id"])["heartbeatAt"] > heartbeat)
        assert len(store.get(job["id"])["stageHistory"]) == 128
    finally:
        worker.stop()
    assert observed["channel"] == "agent"
    assert type(observed["budget"]) is int and observed["budget"] == 700
    assert observed["cancel"].is_set()
    failed = store.get(job["id"])
    assert failed["status"] == "failed" and failed["errorCode"] == "interrupted"
    assert failed["retryable"] is True


@pytest.mark.parametrize("first_channel", ["human", "agent"])
def test_http_active_pools_do_not_block_the_other_channel(monkeypatch, first_channel):
    monkeypatch.setattr(
        api,
        "ResearchStore",
        lambda directory: ResearchStore(
            directory,
            max_active=1,
            agent_max_active=1,
        ),
    )
    started, release = Event(), Event()

    def waiting(query, *, days, progress):
        started.set()
        assert release.wait(5)
        return query_report(query, days=days, progress=progress)

    first = JOBS_PATH if first_channel == "human" else AGENT_JOBS_PATH
    second = AGENT_JOBS_PATH if first_channel == "human" else JOBS_PATH
    with TestClient(application(waiting)) as client:
        try:
            assert client.post(first, json={"query": "first"}, headers=AUTH).status_code == 202
            assert started.wait(3)
            assert client.post(first, json={"query": "blocked"}, headers=AUTH).status_code == 429
            assert (
                client.post(second, json={"query": "other channel"}, headers=AUTH).status_code
                == 202
            )
        finally:
            release.set()


@pytest.mark.parametrize("audience", ["internal", "public"])
def test_storage_active_and_cached_reuse_never_cross_keys_or_channels(tmp_path, audience):
    store = ResearchStore(tmp_path, agent_max_active=4, audience=audience)
    one, _ = store.enqueue("same", 30, fingerprint="same", channel="agent", agent_key_id="one")
    two, reused = store.enqueue("same", 30, fingerprint="same", channel="agent", agent_key_id="two")
    human, _ = store.enqueue("same", 30, fingerprint="same")
    assert not reused and len({one["id"], two["id"], human["id"]}) == 3
    assert store.claim_next()["id"] == one["id"]
    payload = {"synthesisStatus": "generated", "coverage": {"sources": [{"status": "complete"}]}}
    store.complete(one["id"], payload, markdown="# report")
    cached, reused = store.enqueue(
        "same", 30, fingerprint="same", channel="agent", agent_key_id="one"
    )
    assert reused and cached["cached"] and cached["id"] == one["id"]
    third, reused = store.enqueue(
        "same", 30, fingerprint="same", channel="agent", agent_key_id="three"
    )
    assert not reused and third["id"] != one["id"]
    for operation in (store.get, store.artifacts, store.delete):
        with pytest.raises(JobNotFound):
            operation(one["id"], channel="human")
        with pytest.raises(JobNotFound):
            operation(one["id"], channel="agent", agent_key_id="two")
    with pytest.raises(JobNotFound):
        store.agent_artifacts(one["id"])
    assert [row["id"] for row in store.list_jobs(channel="human")] == [human["id"]]
    assert [row["id"] for row in store.list_jobs(channel="agent", agent_key_id="one")] == [
        one["id"]
    ]
    assert store.agent_artifacts(one["id"], agent_key_id="one") == (payload, "# report")


def test_agent_completion_requires_nonempty_markdown_and_valid_artifact_types(tmp_path):
    store = ResearchStore(tmp_path)
    job, _ = store.enqueue("agent", 30, fingerprint="agent", channel="agent")
    store.claim_next()
    for markdown in (None, "", "  ", 1):
        with pytest.raises(ValueError):
            store.complete(job["id"], {}, markdown=markdown)
    for report, html, pdf in (([], None, None), ({}, b"html", None), ({}, None, "pdf")):
        with pytest.raises(ValueError):
            store.complete(job["id"], report, html, pdf, markdown="# report")
    assert store.get(job["id"])["status"] == "running"
    store.complete(job["id"], {}, markdown="# report")
    assert store.get(job["id"])["hasMarkdown"] is True
    with sqlite3.connect(store.path) as connection:
        assert connection.execute("SELECT html, pdf, lease_expires_at FROM jobs").fetchone() == (
            None,
            None,
            None,
        )


def test_idempotency_body_hashes_secret_and_detects_webhook_changes(tmp_path):
    store = ResearchStore(tmp_path)
    kwargs = {
        "fingerprint": "agent",
        "channel": "agent",
        "agent_key_id": "key1",
        "idempotency_key": "request",
        "webhook_url": WEBHOOK,
        "webhook_secret": SECRET,
    }
    created, _ = store.enqueue("agent", 30, **kwargs)
    assert store.enqueue("agent", 30, **kwargs)[0]["id"] == created["id"]
    for changes in (
        {"webhook_secret": "different-secret-123"},
        {"webhook_url": "https://other.com"},
    ):
        with pytest.raises(IdempotencyConflict):
            store.enqueue("agent", 30, **(kwargs | changes))
    with sqlite3.connect(store.path) as connection:
        key, body = connection.execute("SELECT key, body FROM request_keys").fetchone()
        assert key == "agent:key1:request"
        assert SECRET not in body and hashlib.sha256(SECRET.encode()).hexdigest() in body
        assert json.loads(body)["channel"] == "agent"
    with pytest.raises(ValueError, match="webhook_secret requires webhook_url"):
        store.enqueue("invalid", 30, fingerprint="invalid", webhook_secret=SECRET)
    with pytest.raises(ValueError, match="channel"):
        store.enqueue("invalid", 30, fingerprint="invalid", channel="other")


@pytest.mark.parametrize(
    "parameters",
    [
        {"query": "x"},
        {"query": "x" * 513},
        {"query": "!!!"},
        {"query": "ab\ncd"},
        {"query": 123},
        {"days": True},
        {"days": "30"},
        {"days": 6},
        {"days": 366},
        {"force_refresh": 1},
        {"unknown": True},
        {"webhook_secret": SECRET},
        {"webhook_url": WEBHOOK, "webhook_secret": "short"},
        {"webhook_url": WEBHOOK, "webhook_secret": "x" * 257},
        {"webhook_url": WEBHOOK, "webhook_secret": " secret-with-leading-space"},
        {"webhook_url": WEBHOOK, "webhook_secret": "secret with spaces"},
        {"webhook_url": WEBHOOK, "webhook_secret": "nonascii-\u00e9-secret"},
    ],
)
def test_agent_request_validation_is_strict(parameters):
    with TestClient(application()) as client:
        response = client.post(
            AGENT_JOBS_PATH, json={"query": "KV cache", **parameters}, headers=AUTH
        )
        assert response.status_code == 422


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "file:///etc/passwd",
        "https://u:p@example.com",
        "https://example.com/#fragment",
        "https://localhost",
        "https://foo.localhost.",
        "https://foo.local",
        "https://foo.INTERNAL",
        "https://127.0.0.1",
        "https://10.0.0.1",
        "https://172.16.0.1",
        "https://192.168.1.1",
        "https://169.254.169.254",
        "https://100.64.0.1",
        "https://[::1]",
        "https://[fc00::1]",
        "https://[::ffff:127.0.0.1]",
        "https://0.1.2.3",
        "https://192.0.0.9",
        "https://198.18.0.1",
        "https://224.0.0.1",
        "https://[ff02::1]",
        "https://[::]",
        "https://example.com:0",
        "https://example.com:65536",
        "https://example.com:invalid",
        "https://",
        "",
        " https://example.com",
        "https://example.com/\t",
        "https://example.com/\x7f",
        "https://example.com/" + "a" * 2048,
    ],
)
def test_unsafe_webhooks_are_rejected_at_submission(url):
    with TestClient(application()) as client:
        response = client.post(
            AGENT_JOBS_PATH, json={"query": "KV cache", "webhook_url": url}, headers=AUTH
        )
        assert response.status_code == 422


@pytest.mark.parametrize("addresses", [[], ["10.0.0.1"], ["93.184.216.34", "127.0.0.1"]])
def test_all_dns_answers_must_be_public(addresses):
    def dns(host, port, *, type):
        return [(socket.AF_INET, type, 6, "", (ip, port)) for ip in addresses]

    with TestClient(application(webhook_resolve_dns=dns)) as client:
        response = client.post(
            AGENT_JOBS_PATH, json={"query": "KV cache", "webhook_url": WEBHOOK}, headers=AUTH
        )
        assert response.status_code == 422


def test_webhook_validation_handles_dns_errors_and_deduplicates_public_addresses():
    def unavailable(*args, **kwargs):
        raise socket.gaierror("fixture")

    with pytest.raises(ValueError):
        validate_webhook_url(WEBHOOK, resolve_dns=unavailable)
    assert validate_webhook_url(
        WEBHOOK, resolve_dns=lambda *a, **k: (public_dns(*a, **k) + public_dns(*a, **k))
    ) == ["93.184.216.34"]
    assert validate_webhook_url("https://[2606:4700:4700::1111]") == ["2606:4700:4700::1111"]
    assert validate_webhook_url("https://[::ffff:93.184.216.34]") == [
        str(ipaddress.ip_address("::ffff:93.184.216.34"))
    ]


def test_agent_body_limit_is_independent_of_human_limit():
    body = json.dumps({"query": "x" * 512}).encode() + b" " * 2000
    assert 2048 < len(body) <= 4096
    with TestClient(application()) as client:
        headers = {**AUTH, "Content-Type": "application/json"}
        assert client.post(AGENT_JOBS_PATH, content=body, headers=headers).status_code == 202
        assert client.post(JOBS_PATH, content=body, headers=headers).status_code == 413
        assert client.post(AGENT_JOBS_PATH, content=b" " * 4097, headers=headers).status_code == 413
        assert client.post(AGENT_JOBS_PATH, content=b"{}", headers=AUTH).status_code == 415
        assert client.post(AGENT_JOBS_PATH, content=b"{", headers=headers).status_code == 422


def stream_request(chunks, *, headers=(), delay=0):
    remaining = iter(chunks)

    async def receive():
        await asyncio.sleep(delay)
        chunk = next(remaining, None)
        return {"type": "http.request", "body": chunk or b"", "more_body": chunk is not None}

    return Request(
        {"type": "http", "headers": [(b"content-type", b"application/json"), *headers]}, receive
    )


@pytest.mark.parametrize(
    "headers,status",
    [
        ([(b"content-length", b"bad")], 400),
        ([(b"content-length", b"-1")], 400),
        ([(b"content-length", b"0")] * 2, 400),
        ([(b"content-length", b"4097")], 413),
        ([(b"content-length", b"9" * 10000)], 413),
    ],
)
def test_agent_body_rejects_invalid_or_oversized_lengths(headers, status):
    with pytest.raises(HTTPException) as error:
        asyncio.run(api._agent_parameters(stream_request([], headers=headers)))
    assert error.value.status_code == status


def test_agent_stream_limit_and_deadline(monkeypatch):
    parsed = asyncio.run(api._agent_parameters(stream_request([b'{"query":', b'"KV cache"}'])))
    assert parsed.query == "KV cache"
    with pytest.raises(HTTPException) as error:
        asyncio.run(api._agent_parameters(stream_request([b" " * 2048] * 3)))
    assert error.value.status_code == 413
    monkeypatch.setattr(api, "MAX_REQUEST_BODY_SECONDS", 0.03)
    with pytest.raises(HTTPException) as error:
        asyncio.run(api._agent_parameters(stream_request([b" "] * 100, delay=0.01)))
    assert error.value.status_code == 408


def test_worker_not_ready_rejects_authenticated_submission():
    with TestClient(application()) as client:
        client.app.state.research_worker.stop()
        response = client.post(AGENT_JOBS_PATH, json={"query": "KV cache"}, headers=AUTH)
        assert response.status_code == 503


def test_dns_rebinding_is_blocked_before_http_and_secret_is_scrubbed():
    resolutions, posts = [], []

    def dns(host, port, *, type):
        ip = "93.184.216.34" if not resolutions else "127.0.0.1"
        resolutions.append(ip)
        return [(socket.AF_INET, type, 6, "", (ip, port))]

    with TestClient(
        application(webhook_resolve_dns=dns, webhook_http_post=lambda *args: posts.append(args))
    ) as client:
        created = submit(client, webhook_url=WEBHOOK, webhook_secret=SECRET)
        job = await_job(client, created.headers["location"], webhook=True)
        assert job["status"] == "complete"
        assert job["webhook"]["status"] == "failed"
        assert job["webhook"]["lastError"] == "blocked_destination"
        assert resolutions == ["93.184.216.34", "127.0.0.1"] and posts == []
        assert_scrubbed(client, job["id"])


@pytest.mark.parametrize(
    "statuses,delays,expected",
    [
        ([204], (), "delivered"),
        ([302], (0, 0), "failed"),
        ([502, 503, 200], (0, 0), "delivered"),
        ([500, 500, 500], (0, 0), "failed"),
        ([TimeoutError(), OSError("https://secret-url/?token=secret"), 200], (0, 0), "delivered"),
    ],
)
def test_webhook_hmac_retry_redirect_and_secret_scrubbing(statuses, delays, expected):
    attempts, resolutions = [], []
    remaining = iter(statuses)

    def dns(*args, **kwargs):
        resolutions.append(True)
        return public_dns(*args, **kwargs)

    def post(url, body, headers, timeout, resolved_ips):
        attempts.append((body, headers))
        assert url == WEBHOOK and timeout == 10
        assert resolved_ips == ["93.184.216.34"]
        status = next(remaining)
        if isinstance(status, Exception):
            raise status
        return status, b"ignored response"

    with TestClient(
        application(webhook_http_post=post, webhook_resolve_dns=dns, webhook_retry_delays=delays)
    ) as client:
        created = submit(client, webhook_url=WEBHOOK, webhook_secret=SECRET)
        job = await_job(client, created.headers["location"], webhook=True)
        assert job["webhook"]["status"] == expected
        assert job["webhook"]["attempts"] == len(attempts) == len(statuses)
        assert len(resolutions) == len(attempts) + 1
        assert len({headers["X-Research-Delivery"] for _, headers in attempts}) == len(attempts)
        for body, headers in attempts:
            timestamp = headers["X-Research-Timestamp"]
            expected_signature = (
                "sha256="
                + hmac.new(
                    SECRET.encode(),
                    (timestamp + ".").encode("ascii") + body,
                    hashlib.sha256,
                ).hexdigest()
            )
            assert headers["X-Research-Signature"] == expected_signature
            assert headers["Content-Type"] == "application/json; charset=utf-8"
            assert headers["User-Agent"] == "sage-vllm-daily-research-webhook/1"
            assert headers["X-Research-Event"] == "research.job.complete"
            assert str(UUID(headers["X-Research-Delivery"])) == headers["X-Research-Delivery"]
            payload = json.loads(body)
            assert payload["event"] == "research.job.complete" and payload["jobId"] == job["id"]
            assert payload["channel"] == "agent" and payload["status"] == "complete"
            assert payload["query"] == "KV cache" and payload["days"] == 30
            assert payload["finishedAt"].endswith("Z")
            assert payload["report"] == job["report"]
        if statuses[0] == 302:
            assert job["webhook"]["lastError"] == "redirect_blocked"
        if expected == "delivered":
            assert job["webhook"]["deliveredAt"].endswith("Z")
        encoded = json.dumps(job)
        assert SECRET not in encoded and WEBHOOK not in encoded and "private=" not in encoded
        assert "webhook_secret" not in encoded
        assert_scrubbed(client, job["id"])


@pytest.mark.parametrize("configuration_changed", [False, True])
def test_failed_jobs_deliver_failure_event_and_clear_secret(monkeypatch, configuration_changed):
    deliveries = []

    def failed_query(query, *, days, progress):
        raise RuntimeError("fixture")

    def post(url, body, headers, timeout, resolved_ips):
        deliveries.append((json.loads(body), headers))
        return 200, b""

    with TestClient(application(failed_query, webhook_http_post=post)) as client:
        if configuration_changed:
            client.app.state.research_worker.model_identity = lambda: {"changed": True}
        created = submit(client, webhook_url=WEBHOOK, webhook_secret=SECRET)
        job = await_job(client, created.headers["location"], webhook=True)
        assert job["status"] == "failed" and job["webhook"]["status"] == "delivered"
        payload, headers = deliveries[0]
        assert payload["event"] == headers["X-Research-Event"] == "research.job.failed"
        assert payload["errorCode"] == (
            "configuration_changed" if configuration_changed else "generation_failed"
        )
        assert payload["retryable"] is True and payload["error"] == job["error"]
        assert "report" not in payload
        assert_scrubbed(client, job["id"])


def test_webhook_delivery_does_not_block_next_job_and_stop_joins_threads():
    started, release = Event(), Event()

    def post(*args):
        started.set()
        assert release.wait(5)
        return 200, b""

    with TestClient(application(webhook_http_post=post)) as client:
        try:
            first = submit(client, webhook_url=WEBHOOK, webhook_secret=SECRET)
            assert started.wait(3)
            second = submit(client, query="next job")
            assert await_job(client, second.headers["location"])["status"] == "complete"
        finally:
            release.set()
        await_job(client, first.headers["location"], webhook=True)
        worker = client.app.state.research_worker
        worker.stop()
        assert not worker.webhook_threads


@pytest.mark.parametrize("status", [200, 302])
def test_default_sender_pins_tcp_address_preserves_tls_host_and_limits_response(
    monkeypatch, status
):
    observed = {}
    raw_socket, tls_socket = object(), object()

    def connect(address, timeout):
        observed.update(address=address, timeout=timeout)
        return raw_socket

    class TLSContext:
        def wrap_socket(self, sock, *, server_hostname):
            assert sock is raw_socket
            observed["server_hostname"] = server_hostname
            return tls_socket

    class Reply:
        def read(self, size):
            observed["read_limit"] = size
            return b"bounded"

    reply = Reply()
    reply.status = status

    def request(connection, method, path, *, body, headers):
        connection.connect()
        assert connection.sock is tls_socket
        observed.update(method=method, path=path, body=body, headers=headers)

    monkeypatch.setattr(jobs.socket, "create_connection", connect)
    monkeypatch.setattr(jobs.ssl, "create_default_context", lambda: TLSContext())
    monkeypatch.setattr(jobs.http.client.HTTPSConnection, "request", request)
    monkeypatch.setattr(jobs.http.client.HTTPSConnection, "getresponse", lambda self: reply)
    monkeypatch.setattr(
        jobs.http.client.HTTPSConnection, "close", lambda self: observed.update(closed=True)
    )
    args = (
        "https://example.com:8443/hook?key=private",
        b"exact bytes",
        {"X-Test": "yes"},
        2.5,
        ["93.184.216.34", "1.1.1.1"],
    )
    if status == 302:
        with pytest.raises(ValueError, match="redirect_blocked"):
            jobs._post_webhook_pinned(*args)
        assert "read_limit" not in observed
    else:
        assert jobs._post_webhook_pinned(*args) == (200, b"bounded")
        assert observed["read_limit"] == jobs.MAX_WEBHOOK_RESPONSE_BYTES == 4096
    assert observed["address"] == ("93.184.216.34", 8443)
    assert observed["server_hostname"] == "example.com"
    assert observed["method"] == "POST" and observed["path"] == "/hook?key=private"
    assert observed["timeout"] == 2.5 and observed["closed"]
    assert observed["body"] == b"exact bytes" and observed["headers"] == {"X-Test": "yes"}


def test_tls_verification_failure_closes_unwrapped_socket(monkeypatch):
    observed = []

    class Socket:
        def close(self):
            observed.append("closed")

    class TLSContext:
        def wrap_socket(self, sock, *, server_hostname):
            raise jobs.ssl.SSLCertVerificationError("invalid certificate")

    monkeypatch.setattr(jobs.socket, "create_connection", lambda *args: Socket())
    monkeypatch.setattr(jobs.ssl, "create_default_context", lambda: TLSContext())
    with pytest.raises(jobs.ssl.SSLCertVerificationError):
        jobs._post_webhook_pinned(WEBHOOK, b"{}", {}, 1, ["93.184.216.34"])
    assert observed == ["closed"]


@pytest.mark.parametrize("stop_during_backoff", [False, True])
def test_backoff_delays_fresh_timestamps_and_interrupted_secret_scrubbing(
    tmp_path,
    monkeypatch,
    stop_during_backoff,
):
    store = ResearchStore(tmp_path)
    created, _ = store.enqueue(
        "callback",
        30,
        fingerprint="callback",
        channel="agent",
        webhook_url=WEBHOOK,
        webhook_secret=SECRET,
    )
    store.claim_next()
    store.complete(created["id"], {}, markdown="# report")
    delays, posts, states = [], [], []
    timestamps = iter((100, 101, 102))
    monkeypatch.setattr(jobs, "time", lambda: next(timestamps))

    class Stopping:
        def wait(self, delay):
            delays.append(delay)
            states.append(store.get(created["id"])["webhook"]["status"])
            return stop_during_backoff

    def post(url, body, headers, timeout, resolved_ips):
        posts.append(headers)
        return (503 if len(posts) < 3 else 204), b""

    worker = ResearchWorker(
        store,
        query_report,
        no_pdf,
        webhook_http_post=post,
        webhook_resolve_dns=public_dns,
        webhook_retry_delays=(2, 10),
    )
    worker.stopping = Stopping()
    worker._deliver_webhook(created["id"], "research.job.complete")
    metadata = store.get(created["id"])["webhook"]
    assert states == ["retrying"] * len(delays)
    if stop_during_backoff:
        assert delays == [2] and len(posts) == 1
        assert metadata["status"] == "failed" and metadata["lastError"] == "interrupted"
    else:
        assert delays == [2, 10] and metadata["status"] == "delivered"
        assert [post["X-Research-Timestamp"] for post in posts] == ["100", "101", "102"]
    assert store.webhook_target(created["id"])["secret"] is None


def test_dns_is_revalidated_on_retry_and_optional_signature_is_absent(tmp_path):
    store = ResearchStore(tmp_path)
    created, _ = store.enqueue(
        "callback", 30, fingerprint="callback", channel="agent", webhook_url=WEBHOOK
    )
    store.claim_next()
    store.complete(created["id"], {}, markdown="# report")
    resolutions, posts = [], []

    def dns(host, port, *, type):
        ip = "93.184.216.34" if not resolutions else "127.0.0.1"
        resolutions.append(ip)
        return [(socket.AF_INET, type, 6, "", (ip, port))]

    def post(url, body, headers, timeout, resolved_ips):
        posts.append(headers)
        return 503, b""

    worker = ResearchWorker(
        store,
        query_report,
        no_pdf,
        webhook_http_post=post,
        webhook_resolve_dns=dns,
        webhook_retry_delays=(0, 0),
    )
    worker._deliver_webhook(created["id"], "research.job.complete")
    assert len(posts) == 1 and len(resolutions) == 2
    assert "X-Research-Signature" not in posts[0]
    assert store.get(created["id"])["webhook"]["lastError"] == "blocked_destination"


def test_webhook_timeout_setting_is_forwarded(monkeypatch):
    monkeypatch.setenv("RESEARCH_WEBHOOK_TIMEOUT_SECONDS", "1.25")
    timeouts = []

    def post(url, body, headers, timeout, resolved_ips):
        timeouts.append(timeout)
        return 200, b""

    with TestClient(application(webhook_http_post=post)) as client:
        created = submit(client, webhook_url=WEBHOOK)
        assert (
            await_job(client, created.headers["location"], webhook=True)["webhook"]["status"]
            == "delivered"
        )
    assert timeouts == [1.25]


def test_harness_cancelled_during_stop_marks_interrupted_and_blank_timing_env_uses_defaults(
    monkeypatch,
):
    monkeypatch.setenv("RESEARCH_WEBHOOK_TIMEOUT_SECONDS", "   ")
    monkeypatch.setenv("RESEARCH_MAX_DYNAMIC_SECONDS", "   ")
    started = Event()
    observed = {}

    def cancellable_query(query, *, days, progress, cancel_event, max_dynamic_seconds):
        observed["max_dynamic_seconds"] = max_dynamic_seconds
        started.set()
        assert cancel_event.wait(5)
        raise HarnessCancelled("cooperative stop")

    with TestClient(application(cancellable_query)) as client:
        assert client.app.state.research_worker.webhook_timeout == 10.0
        created = submit(client)
        assert started.wait(5)
        client.app.state.research_worker.stop()
        job = client.get(created.headers["location"], headers=AUTH).json()
        assert job["status"] == "failed"
        assert job["errorCode"] == "interrupted"
        assert job["retryable"] is True
        assert observed["max_dynamic_seconds"] is None


def test_max_dynamic_seconds_env_5400_passes_strict_int_to_config_end_to_end(monkeypatch, tmp_path):
    monkeypatch.setenv("RESEARCH_MAX_DYNAMIC_SECONDS", "5400")
    observed = {}

    def stub_run_query(
        query,
        *,
        days=90,
        backend=None,
        progress=None,
        channel="human",
        on_progress=None,
        cancel_event=None,
        max_dynamic_seconds=None,
    ):
        observed["raw"] = max_dynamic_seconds
        observed["resolved"] = research_max_dynamic_seconds(max_dynamic_seconds)
        return query_report(query, days=days, progress=progress)

    monkeypatch.setattr(api, "run_query", stub_run_query)
    with TestClient(application(api._live_query)) as client:
        created = submit(client)
        job = await_job(client, created.headers["location"])
        assert job["status"] == "complete"
    assert type(observed["raw"]) is int and observed["raw"] == 5400
    assert observed["resolved"] == 5400

    store = ResearchStore(tmp_path / "invalid-budget")
    for invalid in (5400.5, 0, -1, True, "5400.0", "abc"):
        with pytest.raises(ValueError, match="positive integer"):
            ResearchWorker(store, query_report, no_pdf, max_dynamic_seconds=invalid)


def test_stop_scrubs_terminal_webhook_secret_even_if_delivery_exceeds_grace_timeout():
    started, unblock = Event(), Event()

    def hanging_post(*args):
        started.set()
        unblock.wait(5)
        return 200, b""

    with TestClient(
        application(webhook_http_post=hanging_post, webhook_shutdown_grace=0.05)
    ) as client:
        created = submit(client, webhook_url=WEBHOOK, webhook_secret=SECRET)
        assert started.wait(3)
        worker = client.app.state.research_worker
        try:
            worker.stop()
            assert_scrubbed(client, created.json()["id"])
            job = client.get(created.headers["location"], headers=AUTH).json()
            assert job["webhook"]["status"] == "failed"
            assert job["webhook"]["lastError"] == "interrupted"
        finally:
            unblock.set()


@pytest.mark.parametrize(
    "cancelled_payload",
    [
        {"stopReason": "cancelled"},
        {"stop_reason": "cancelled"},
        {"reportV2": {"appendices": {"retrievalCoverageSummary": {"stopReason": "cancelled"}}}},
        {"report_v2": {"appendices": {"retrieval_coverage_summary": {"stop_reason": "cancelled"}}}},
    ],
)
def test_cancelled_report_fails_as_interrupted_and_never_fires_complete_webhook(cancelled_payload):
    deliveries, rendered = [], []

    def cancelled_query(query, *, days, progress):
        return query_report(query, days=days, progress=progress) | cancelled_payload

    def post(url, body, headers, timeout, resolved_ips):
        deliveries.append((json.loads(body), headers))
        return 200, b""

    def spy_markdown(report):
        rendered.append(report)
        return simple_markdown(report)

    with TestClient(
        application(cancelled_query, markdown_renderer=spy_markdown, webhook_http_post=post)
    ) as client:
        created = submit(client, webhook_url=WEBHOOK, webhook_secret=SECRET)
        job = await_job(client, created.headers["location"], webhook=True)
        assert job["status"] == "failed"
        assert job["errorCode"] == "interrupted" and job["retryable"] is True
        assert "report" not in job and not rendered
        assert len(deliveries) == 1
        payload, headers = deliveries[0]
        assert payload["event"] == headers["X-Research-Event"] == "research.job.failed"
        assert payload["errorCode"] == "interrupted"
        assert_scrubbed(client, job["id"])


def test_cancellable_query_returning_partial_report_during_stop_fails_as_interrupted():
    started, rendered = Event(), []

    def partial_on_cancel(query, *, days, progress, cancel_event):
        started.set()
        assert cancel_event.wait(5)
        return query_report(query, days=days, progress=progress)

    def spy_markdown(report):
        rendered.append(report)
        return simple_markdown(report)

    with TestClient(application(partial_on_cancel, markdown_renderer=spy_markdown)) as client:
        created = submit(client)
        assert started.wait(5)
        client.app.state.research_worker.stop()
        job = client.get(created.headers["location"], headers=AUTH).json()
        assert job["status"] == "failed"
        assert job["errorCode"] == "interrupted" and job["retryable"] is True
        assert not rendered


def test_agent_distinct_webhooks_are_never_swallowed_on_active_or_cached_requests():
    first_started, release_first = Event(), Event()
    deliveries = []
    call_count = 0

    def cacheable_query(query, *, days, progress):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            first_started.set()
            assert release_first.wait(5)
        report = query_report(query, days=days, progress=progress)
        report["synthesisStatus"] = "generated"
        report["coverage"]["sources"] = [
            {"source": "arXiv", "status": "complete", "returned": 0, "note": "fixture"}
        ]
        return report

    def post(url, body, headers, timeout, resolved_ips):
        deliveries.append((url, json.loads(body), headers, body))
        return 200, b""

    hook_a = "https://hook-a.example.com/callback"
    hook_b = "https://hook-b.example.com/callback"
    hook_c = "https://hook-c.example.com/callback"
    secret_a = "webhook-secret-alpha-123"
    secret_b = "webhook-secret-bravo-456"
    secret_c = "webhook-secret-charl-789"

    with TestClient(application(cacheable_query, webhook_http_post=post)) as client:
        try:
            first = submit(client, webhook_url=hook_a, webhook_secret=secret_a)
            assert first_started.wait(3)
            second = submit(client, webhook_url=hook_b, webhook_secret=secret_b)
            assert second.json()["id"] != first.json()["id"]
        finally:
            release_first.set()
        job_a = await_job(client, first.headers["location"], webhook=True)
        job_b = await_job(client, second.headers["location"], webhook=True)
        assert job_a["status"] == job_b["status"] == "complete"
        assert job_a["webhook"]["status"] == job_b["webhook"]["status"] == "delivered"

        # After cacheable completion, a third request with a new webhook must still deliver it.
        third = submit(client, webhook_url=hook_c, webhook_secret=secret_c)
        assert third.json()["id"] not in {job_a["id"], job_b["id"]}
        job_c = await_job(client, third.headers["location"], webhook=True)
        assert job_c["status"] == "complete" and job_c["webhook"]["status"] == "delivered"

        # Without a webhook, cache hit still reuses the completed job cleanly.
        cached = submit(client).json()
        assert cached["cached"] is True

        for job_id in (job_a["id"], job_b["id"], job_c["id"]):
            assert_scrubbed(client, job_id)

    delivered_by_url = {url: (headers, body) for url, _, headers, body in deliveries}
    assert set(delivered_by_url) == {hook_a, hook_b, hook_c}
    for url, secret in ((hook_a, secret_a), (hook_b, secret_b), (hook_c, secret_c)):
        headers, body = delivered_by_url[url]
        expected_sig = (
            "sha256="
            + hmac.new(
                secret.encode(),
                (headers["X-Research-Timestamp"] + ".").encode("ascii") + body,
                hashlib.sha256,
            ).hexdigest()
        )
        assert headers["X-Research-Signature"] == expected_sig


@pytest.mark.parametrize("public", [False, True])
def test_agent_cors_preflight_allows_authorization_and_idempotency_key(monkeypatch, public):
    monkeypatch.setenv("RESEARCH_PUBLIC_MODE", str(int(public)))
    monkeypatch.setenv("RESEARCH_ALLOWED_ORIGINS", "https://console.example.test")
    with TestClient(application()) as client:
        preflight = client.options(
            AGENT_JOBS_PATH,
            headers={
                "Origin": "https://console.example.test",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type, Authorization, Idempotency-Key",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers["access-control-allow-origin"] == "https://console.example.test"
        allowed_headers = {
            item.strip().lower()
            for item in preflight.headers["access-control-allow-headers"].split(",")
        }
        assert {"content-type", "authorization", "idempotency-key"} <= allowed_headers
        if public:
            untrusted = client.options(
                AGENT_JOBS_PATH,
                headers={
                    "Origin": "https://evil.example.test",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "Authorization",
                },
            )
            assert untrusted.status_code == 403
            assert "access-control-allow-origin" not in untrusted.headers
            # Human public route still rejects Idempotency-Key even though CORS allows it for Agent.
            assert (
                client.post(
                    JOBS_PATH,
                    json={"query": "KV cache"},
                    headers={
                        "Origin": "https://console.example.test",
                        "Idempotency-Key": "rejected-on-human",
                    },
                ).status_code
                == 422
            )
