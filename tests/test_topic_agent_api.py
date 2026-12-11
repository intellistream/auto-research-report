"""Offline security and HTTP contract tests for the independent Agent app."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from sage_vllm_daily.topics import agent_app, agent_auth
from sage_vllm_daily.topics.agent_app import JOBS_URL, create_agent_app, create_app_from_env
from sage_vllm_daily.topics.agent_auth import AgentKeyRegistry
from sage_vllm_daily.topics.agent_jobs import AgentInstanceLock, AgentResearchWorker
from sage_vllm_daily.topics.agent_storage import AgentResearchStore

TOKEN_A = "bTXRhv6DPt-qc8BxzR2uS_9ElNwV5GfJ3mK0aC7Y"
TOKEN_A_NEW = "YVn96v2mPkzM7wFaB5TtH3DscA0rGE8QjXxR_hCU"
TOKEN_B = "pN5J_2QckVaeH0W9Cf7xK3ZyEXm41RrL6DthBzuG"
QUERY = "Private RSI research question"
NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc).timestamp()


def headers(token=TOKEN_A, **extra):
    return {"Authorization": f"Bearer {token}", **extra}


@pytest.fixture(autouse=True)
def isolated_environment_and_safe_responses(monkeypatch):
    for name in os.environ:
        if name.startswith("AGENT_RESEARCH_"):
            monkeypatch.delenv(name)
    original = TestClient.send

    def send(self, *args, **kwargs):
        response = original(self, *args, **kwargs)
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert "access-control-allow-origin" not in response.headers
        if response.status_code >= 400:
            for private in (QUERY, TOKEN_A, TOKEN_A_NEW, TOKEN_B):
                assert private not in response.text
            assert "Traceback" not in response.text
        return response

    monkeypatch.setattr(TestClient, "send", send)


@pytest.fixture
def store(tmp_path):
    return AgentResearchStore(tmp_path, clock=lambda: NOW)


@pytest.fixture
def auth():
    return AgentKeyRegistry({"team-a": [TOKEN_A, TOKEN_A_NEW], "team-b": TOKEN_B})


@pytest.fixture
def app(store, auth):
    return create_agent_app(store=store, auth=auth, model_signature="offline-model-v1")


@pytest.fixture
def client(app):
    with TestClient(app) as client:
        yield client


def submit(client, *, query=QUERY, token=TOKEN_A, **extra_headers):
    return client.post(JOBS_URL, json={"query": query}, headers=headers(token, **extra_headers))


def report():
    return {
        "title": "RSI 研究交付",
        "generation": {"capturedAt": "2026-12-07T12:00:00Z"},
        "quality": {
            "status": "insufficient",
            "bodyProduced": True,
            "reasonCodes": ["abstract_only"],
            "missingRequirements": ["independent_review"],
            "futureField": {"unchanged": [None, 3, False]},
        },
        "abstract": "仅阅读摘要 [source:paper-1]",
        "papers": [{"id": "paper-1", "title": "A paper"}],
        "references": [{"id": "paper-1", "url": "https://example.org/paper"}],
        "evidenceReadings": [{"sourceId": "paper-1", "readDepth": "abstract_only"}],
        "unknownField": {"raw": "留存原始字段", "values": [1, None, False]},
    }


def complete(store):
    job = store.claim_next()
    assert job is not None
    return store.complete_job(
        job["id"],
        report(),
        owner_key_id=job["ownerKeyId"],
        source_commit="d43876684cee70d80b10304b473fcd8dade842fa",
        model_attempts_used=2,
    )


def test_import_factories_and_lifespan_never_import_human_api(tmp_path):
    # Other topic tests import the human app during collection. A clean process
    # checks real import/startup isolation without deleting their sys.modules.
    code = """
import importlib.abc
import os
import sys
class NoHumanAPI(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'sage_vllm_daily.topics.api':
            raise AssertionError('human API imported')
sys.meta_path.insert(0, NoHumanAPI())
from sage_vllm_daily.topics.agent_app import create_agent_app, create_app_from_env
from sage_vllm_daily.topics import agent_jobs
from fastapi.testclient import TestClient
assert 'sage_vllm_daily.topics.api' not in sys.modules
assert 'sage_vllm_daily.topics.query' not in sys.modules
app = create_agent_app(sys.argv[1])
with TestClient(app) as client:
    assert client.get('/readyz').status_code == 200
assert 'sage_vllm_daily.topics.api' not in sys.modules
os.environ['AGENT_RESEARCH_DATA_DIR'] = sys.argv[2]
with TestClient(create_app_from_env()) as client:
    assert client.get('/healthz').status_code == 200
assert 'sage_vllm_daily.topics.api' not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path / "direct"), str(tmp_path / "env")],
        env={**os.environ, "AGENT_RESEARCH_API_KEYS": json.dumps({"team-a": TOKEN_A})},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/research/jobs"),
        ("POST", "/api/research/jobs"),
        ("GET", JOBS_URL),
        pytest.param("DELETE", JOBS_URL + "/" + str(uuid4()), id="delete-random-job"),
        ("POST", JOBS_URL + "/"),
        ("GET", "/docs"),
        ("GET", "/redoc"),
        ("GET", "/openapi.json"),
        ("GET", "/api/unknown"),
    ],
)
@pytest.mark.parametrize("authenticated", [False, True])
def test_only_defined_machine_routes_exist(client, app, method, path, authenticated):
    response = client.request(method, path, headers=headers() if authenticated else {})
    assert response.status_code in {404, 405}
    assert app.docs_url is app.redoc_url is app.openapi_url is None


@pytest.mark.parametrize(
    "values",
    [
        [],
        [b"Basic " + TOKEN_A.encode()],
        [b"bearer " + TOKEN_A.encode()],
        [b"Bearer invalid"],
        [b"Bearer  " + TOKEN_A.encode()],
        [b" Bearer " + TOKEN_A.encode()],
        [b"Bearer " + TOKEN_A.encode() + b" "],
        [b"Bearer\t" + TOKEN_A.encode()],
        [b"Bearer " + TOKEN_A.encode() + b"\x00"],
        [b"Bearer " + TOKEN_A.encode() + b"\r\n"],
        [b"Bearer " + TOKEN_A.encode() + b"\x7f"],
        [b"Bearer " + TOKEN_A.encode() + b"\x80"],
        [b"Bearer " + b"x" * 2048],
        [b"Bearer " + TOKEN_A.encode(), b"Bearer " + TOKEN_A.encode()],
        [b"Bearer " + TOKEN_A.encode(), b"Bearer " + TOKEN_B.encode()],
        [b"Bearer " + TOKEN_A.encode() + b", Bearer " + TOKEN_B.encode()],
    ],
)
@pytest.mark.parametrize("suffix", ["", "/report.md", "/report.json"])
def test_auth_rejects_ambiguous_invalid_and_missing_headers(client, values, suffix):
    response = client.get(
        f"{JOBS_URL}/{uuid4()}{suffix}",
        headers=[(b"Authorization", value) for value in values],
    )
    assert response.status_code == 401
    assert response.json() == {"detail": "Unauthorized"}
    assert response.headers["www-authenticate"] == "Bearer"


def test_auth_runs_before_reading_or_validating_submission_body(client):
    response = client.post(JOBS_URL, content=b"x" * 2049)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_cookie_is_never_a_credential(client):
    response = client.get(
        f"{JOBS_URL}/{uuid4()}", headers={"Cookie": f"Authorization=Bearer {TOKEN_A}"}
    )
    assert response.status_code == 401
    assert submit(client, **{"Cookie": f"Authorization=Bearer {TOKEN_B}"}).status_code == 202


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        " ",
        "not json",
        "{}",
        "[]",
        "null",
        json.dumps({"": TOKEN_A}),
        json.dumps({"invalid owner": TOKEN_A}),
        json.dumps({"team-a": "short"}),
        json.dumps({"team-a": "x" * 64}),
        json.dumps({"team-a": "password" * 8}),
        json.dumps({"team-a": "0123456789abcdef" * 4}),
        json.dumps({"team-a": TOKEN_A + " "}),
        json.dumps({"team-a": TOKEN_A + "\n"}),
        json.dumps({"team-a": TOKEN_A + "é"}),
        json.dumps({"team-a": TOKEN_A * 20}),
        json.dumps({"team-a": []}),
        json.dumps({"team-a": [TOKEN_A, TOKEN_A]}),
        json.dumps({"team-a": TOKEN_A, "team-b": TOKEN_A}),
        json.dumps({"team-a": TOKEN_A, "team-b": "short"}),
        json.dumps({"team-a": [TOKEN_A, None]}),
        json.dumps({"team-a": {"nested": TOKEN_A}}),
        f'{{"team-a":"{TOKEN_A}","team-a":"{TOKEN_A_NEW}"}}',
    ],
)
def test_invalid_key_table_disables_entire_service(tmp_path, monkeypatch, raw):
    if raw is not None:
        monkeypatch.setenv("AGENT_RESEARCH_API_KEYS", raw)
    app = create_agent_app(tmp_path)
    assert not app.state.auth.configured
    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/readyz").status_code == 503
        assert submit(client).status_code == 503
        assert client.get(f"{JOBS_URL}/{uuid4()}", headers=headers()).status_code == 503
        for fmt in ("md", "json"):
            assert (
                client.get(f"{JOBS_URL}/{uuid4()}/report.{fmt}", headers=headers()).status_code
                == 503
            )


def test_successful_and_failed_lookup_compare_the_entire_registry(client, monkeypatch):
    calls = []
    original = agent_auth.hmac.compare_digest

    def compare(left, right):
        calls.append((len(left), len(right)))
        return original(left, right)

    monkeypatch.setattr(agent_auth.hmac, "compare_digest", compare)
    for token, expected in ((TOKEN_A, 202), (TOKEN_A_NEW, 202), ("invalid", 401)):
        calls.clear()
        assert submit(client, token=token).status_code == expected
        assert calls == [(32, 32)] * 3


def test_rotation_secrets_share_history_idempotency_and_usage(client, store, auth):
    first = submit(client, **{"Idempotency-Key": "rotation-request"}).json()
    replay = submit(client, token=TOKEN_A_NEW, **{"Idempotency-Key": "rotation-request"}).json()
    assert replay["id"] == first["id"]
    assert replay["idempotentReplay"] is True
    complete(store)
    url = first["statusUrl"]
    for suffix in ("", "/report.md", "/report.json"):
        old = client.get(url + suffix, headers=headers())
        new = client.get(url + suffix, headers=headers(TOKEN_A_NEW))
        assert old.status_code == new.status_code == 200
        assert old.content == new.content
    assert store.get_usage(owner_key_id="team-a", utc_date="2026-12-07")["submissions"] == 1
    assert TOKEN_A not in repr(auth)
    assert TOKEN_A not in repr(auth._entries)
    # Retiring the old secret preserves access through the logical owner.
    with TestClient(
        create_agent_app(store=store, auth=AgentKeyRegistry({"team-a": TOKEN_A_NEW}))
    ) as rotated:
        assert rotated.get(url, headers=headers()).status_code == 401
        assert rotated.get(url, headers=headers(TOKEN_A_NEW)).status_code == 200


@pytest.mark.parametrize("finished", [False, True])
def test_cross_key_details_and_artifacts_are_byte_identical_to_missing(client, store, finished):
    url = submit(client).json()["statusUrl"]
    if finished:
        complete(store)
    for suffix in ("", "/report.md", "/report.json"):
        denied = client.get(url + suffix, headers=headers(TOKEN_B))
        missing = client.get(f"{JOBS_URL}/{uuid4()}{suffix}", headers=headers(TOKEN_B))
        assert denied.status_code == missing.status_code == 404
        assert denied.content == missing.content == b'{"detail":"Not Found"}'
        assert denied.headers == missing.headers


@pytest.mark.parametrize(
    "value",
    ["not-a-uuid", "x" * 36, uuid4().hex, "{" + str(uuid4()) + "}"],
    ids=["not-uuid", "wrong-alphabet", "uuid-without-dashes", "uuid-with-braces"],
)
@pytest.mark.parametrize("suffix", ["", "/report.md", "/report.json"])
def test_invalid_uuid_is_404_before_store_access(client, store, monkeypatch, value, suffix):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid UUID must not reach storage")

    monkeypatch.setattr(store, "get_job", forbidden)
    monkeypatch.setattr(store, "read_report_artifact", forbidden)
    assert client.get(f"{JOBS_URL}/{value}{suffix}", headers=headers()).status_code == 404


@pytest.mark.parametrize(
    "field",
    [
        "model",
        "budget",
        "concurrency",
        "force_refresh",
        "webhookUrl",
        "webhook_url",
        "owner_key_id",
    ],
)
def test_unapproved_body_fields_are_forbidden(client, field):
    response = client.post(JOBS_URL, json={"query": QUERY, field: QUERY}, headers=headers())
    assert response.status_code == 422
    assert response.json() == {"detail": "Unprocessable Entity"}


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"query": "x"},
        {"query": "x" * 121},
        {"query": "  "},
        {"query": "!!"},
        {"query": 123},
        {"query": None},
        {"query": "\ud800x"},
        {"query": QUERY, "days": "30"},
        {"query": QUERY, "days": True},
        {"query": QUERY, "days": 30.0},
        {"query": QUERY, "days": None},
        {"query": QUERY, "days": 6},
        {"query": QUERY, "days": 366},
        [QUERY],
        None,
    ],
)
def test_body_validation_is_strict_and_does_not_echo_inputs(client, body):
    response = client.post(
        JOBS_URL,
        content=json.dumps(body).encode(),
        headers=headers(**{"Content-Type": "application/json"}),
    )
    assert response.status_code == 422


@pytest.mark.parametrize("days", [7, 365])
def test_days_bounds_and_legal_short_queries(client, store, days):
    response = client.post(JOBS_URL, json={"query": "C++", "days": days}, headers=headers())
    assert response.status_code == 202
    assert store.get_job(response.json()["id"], owner_key_id="team-a")["days"] == days


@pytest.mark.parametrize(
    "kind",
    [None, "text/plain", "text/json", "application/jsonp", "application/json; charset=utf-16"],
)
def test_only_utf8_application_json_is_accepted(client, kind):
    extra = {} if kind is None else {"Content-Type": kind}
    assert client.post(JOBS_URL, content=b"{}", headers=headers(**extra)).status_code == 415


@pytest.mark.parametrize(
    "body", [b"{", b"\xff", b"", b'{"query":"first","query":"second"}', b"[" * 1100]
)
def test_malformed_non_utf8_duplicate_and_deep_json_are_closed_errors(client, body):
    response = client.post(
        JOBS_URL, content=body, headers=headers(**{"Content-Type": "application/json"})
    )
    assert response.status_code == 422


def test_body_byte_limit_and_valid_boundary(client):
    small = json.dumps({"query": QUERY}).encode()
    for size, status in ((2048, 202), (2049, 413)):
        response = client.post(
            JOBS_URL,
            content=small + b" " * (size - len(small)),
            headers=headers(**{"Content-Type": "application/json"}),
        )
        assert response.status_code == status
    # Characters are not bytes: 700 Chinese characters exceed the byte limit.
    assert (
        client.post(
            JOBS_URL,
            content=("中" * 700).encode(),
            headers=headers(**{"Content-Type": "application/json"}),
        ).status_code
        == 413
    )


async def asgi_request(app, *, chunks=(), raw_headers=(), delay=0, complete_body=False):
    """Feed real ASGI chunks through all middleware, without httpx buffering."""
    messages = []
    remaining = iter(chunks)
    disconnected = asyncio.Event()
    sent_end = False

    async def receive():
        nonlocal sent_end
        chunk = next(remaining, None)
        if chunk is None:
            if complete_body and not sent_end:
                sent_end = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await disconnected.wait()
            return {"type": "http.disconnect"}
        await asyncio.sleep(delay)
        return {"type": "http.request", "body": chunk, "more_body": True}

    async def send(message):
        messages.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            disconnected.set()

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": JOBS_URL,
            "raw_path": JOBS_URL.encode(),
            "query_string": b"",
            "headers": [
                (b"authorization", b"Bearer " + TOKEN_A.encode()),
                (b"content-type", b"application/json"),
                *raw_headers,
            ],
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
        },
        receive,
        send,
    )
    start = messages[0]
    assert dict(start["headers"])[b"cache-control"] == b"no-store"
    assert dict(start["headers"])[b"x-content-type-options"] == b"nosniff"
    return start["status"], b"".join(m.get("body", b"") for m in messages[1:])


def test_valid_fragmented_json_without_content_length_is_accepted(app):
    status, body = asyncio.run(
        asgi_request(app, chunks=[b'{"query":', b'"KV cache",', b'"days":30}'], complete_body=True)
    )
    assert status == 202
    assert json.loads(body)["status"] == "queued"


@pytest.mark.parametrize(
    "raw_headers,status",
    [
        ([(b"Authorization", b"Bearer " + TOKEN_A.encode())], 401),
        ([(b"Idempotency-Key", b"one"), (b"idempotency-key", b"one")], 422),
        ([(b"Content-Type", b"application/json")], 415),
        ([(b"Content-Length", b"0"), (b"content-length", b"0")], 400),
    ],
)
def test_header_name_case_cannot_hide_duplicate_headers(app, raw_headers, status):
    result, _ = asyncio.run(asgi_request(app, raw_headers=raw_headers))
    assert result == status


@pytest.mark.parametrize("declared", [None, b"1"])
def test_cumulative_stream_limit_without_or_with_false_content_length(app, declared):
    raw = [] if declared is None else [(b"content-length", declared)]
    status, body = asyncio.run(asgi_request(app, chunks=[b" " * 1024] * 3, raw_headers=raw))
    assert status == 413
    assert body == b'{"detail":"Payload Too Large"}'


@pytest.mark.parametrize(
    "raw_headers,status",
    [
        ([(b"content-length", b"2049")], 413),
        ([(b"content-length", b"9" * 10000)], 413),
        ([(b"content-length", b"0")] * 2, 400),
        ([(b"content-length", b"-1")], 400),
        ([(b"content-length", b"abc")], 400),
        ([(b"content-type", b"application/json")], 415),
    ],
)
def test_declared_body_metadata_is_checked_before_reading(app, raw_headers, status):
    # No chunks: trying to read would hang. The timeout also bounds a regression.
    async def check():
        return await asyncio.wait_for(asgi_request(app, raw_headers=raw_headers), timeout=1)

    result, _ = asyncio.run(check())
    assert result == status


def test_drip_feed_cannot_extend_total_read_deadline(app, monkeypatch):
    assert agent_app.MAX_REQUEST_BODY_SECONDS == 10
    monkeypatch.setattr(agent_app, "MAX_REQUEST_BODY_SECONDS", 0.04)
    status, body = asyncio.run(asgi_request(app, chunks=[b" "] * 100, delay=0.01))
    assert status == 408
    assert body == b'{"detail":"Request Timeout"}'


@pytest.mark.parametrize(
    "values",
    [
        [""],
        [" "],
        ["has space"],
        [" leading"],
        ["trailing "],
        ["x\ty"],
        ["x\ny"],
        ["x\x00y"],
        ["x\x7fy"],
        ["x" * 129],
        ["one", "one"],
        ["one", "two"],
    ],
)
def test_idempotency_header_is_single_bounded_and_has_no_whitespace(client, values):
    response = client.post(
        JOBS_URL,
        json={"query": QUERY},
        headers=[*headers().items(), *(("Idempotency-Key", value) for value in values)],
    )
    assert response.status_code == 422


def test_idempotency_same_request_replays_different_request_conflicts(client, store):
    first = submit(client, **{"Idempotency-Key": "x" * 128})
    replay = submit(client, **{"Idempotency-Key": "x" * 128})
    assert first.status_code == replay.status_code == 202
    assert first.json()["id"] == replay.json()["id"]
    assert first.json()["idempotentReplay"] is False
    assert replay.json()["idempotentReplay"] is True
    changed = submit(client, query=QUERY + " changed", **{"Idempotency-Key": "x" * 128})
    assert changed.status_code == 409
    changed_days = client.post(
        JOBS_URL,
        json={"query": QUERY, "days": 31},
        headers=headers(**{"Idempotency-Key": "x" * 128}),
    )
    assert changed_days.status_code == 409
    assert store.get_usage(owner_key_id="team-a", utc_date="2026-12-07")["submissions"] == 1
    other = submit(client, token=TOKEN_B, **{"Idempotency-Key": "x" * 128})
    assert other.status_code == 202
    assert other.json()["id"] != first.json()["id"]


def test_default_app_never_rate_limits_25_submissions_or_frequent_polls(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RESEARCH_API_KEYS", json.dumps({"team-a": TOKEN_A}))
    app = create_agent_app(tmp_path)
    for name in (
        "max_queued",
        "max_active_per_key",
        "max_per_hour_per_key",
        "max_per_day_per_key",
        "max_global_per_day",
    ):
        assert getattr(app.state.store, name) is None
    with TestClient(app) as client:
        ids = []
        for index in range(25):
            response = submit(client, query=f"{QUERY} {index}")
            assert response.status_code == 202
            ids.append(response.json()["id"])
        assert len(set(ids)) == 25
        for _ in range(70):
            assert client.get(f"{JOBS_URL}/{ids[0]}", headers=headers()).status_code == 200


@pytest.mark.parametrize(
    "option",
    ["max_active_per_key", "max_per_hour_per_key", "max_per_day_per_key", "max_global_per_day"],
)
def test_explicit_quantity_limits_map_to_429_with_retry_after(tmp_path, auth, option):
    app = create_agent_app(tmp_path, auth=auth, **{option: 1})
    with TestClient(app) as client:
        assert submit(client).status_code == 202
        rejected = submit(client, token=TOKEN_A_NEW)
        assert rejected.status_code == 429
        assert int(rejected.headers["retry-after"]) >= 1
        assert rejected.json() == {"detail": "Too Many Requests"}


def test_full_queue_maps_to_503_with_retry_after(tmp_path, auth):
    with TestClient(create_agent_app(tmp_path, auth=auth, max_queued=1)) as client:
        assert submit(client).status_code == 202
        response = submit(client)
        assert response.status_code == 503
        assert response.headers["retry-after"] == "30"


def test_complete_lifecycle_download_bytes_and_original_quality(client, store):
    created = submit(client)
    assert created.status_code == 202
    data = created.json()
    url = f"{JOBS_URL}/{data['id']}"
    assert created.headers["location"] == data["statusUrl"] == url
    assert data == {
        "id": data["id"],
        "status": "queued",
        "cached": False,
        "idempotentReplay": False,
        "createdAt": "2026-12-07T12:00:00Z",
        "statusUrl": url,
        "limits": {"maxSeconds": 600, "maxModelAttempts": 10},
    }
    assert store.get_job(data["id"], owner_key_id="team-a")["days"] == 30
    detail = client.get(url, headers=headers()).json()
    assert detail == {
        "id": data["id"],
        "status": "queued",
        "stage": "queued",
        "createdAt": "2026-12-07T12:00:00Z",
        "updatedAt": "2026-12-07T12:00:00Z",
        "finishedAt": None,
        "retryable": False,
        "errorCode": None,
        "limits": data["limits"],
    }
    for fmt in ("md", "json"):
        assert client.get(f"{url}/report.{fmt}", headers=headers()).status_code == 409
    job = store.claim_next()
    assert job["id"] == data["id"]
    store.update_stage(data["id"], "searching", owner_key_id="team-a")
    running = client.get(url, headers=headers()).json()
    assert running["status"] == "running"
    assert running["stage"] == "searching"
    for fmt in ("md", "json"):
        assert client.get(f"{url}/report.{fmt}", headers=headers()).status_code == 409
    store.complete_job(
        data["id"],
        report(),
        owner_key_id="team-a",
        source_commit="source-commit",
        model_attempts_used=2,
    )
    finished = client.get(url, headers=headers()).json()
    assert set(finished) == set(detail) | {"quality", "sourceCommit", "reports"}
    assert finished["status"] == "complete"
    assert finished["quality"] == report()["quality"]
    assert finished["quality"]["status"] == "insufficient"
    assert finished["sourceCommit"] == "source-commit"
    assert finished["finishedAt"] == "2026-12-07T12:00:00Z"
    assert finished["reports"] == {"markdown": url + "/report.md", "json": url + "/report.json"}
    for fmt, media_type in (("md", "text/markdown"), ("json", "application/json")):
        response = client.get(f"{url}/report.{fmt}", headers=headers())
        assert response.status_code == 200
        assert response.headers["content-type"] == f"{media_type}; charset=utf-8"
        assert response.content == store.read_report_artifact(
            data["id"], owner_key_id="team-a", fmt=fmt
        )
        response.content.decode("utf-8")
    saved_json = client.get(url + "/report.json", headers=headers()).json()
    assert saved_json["quality"] == report()["quality"]
    assert saved_json["unknownField"] == report()["unknownField"]


def test_cache_hit_and_idempotent_cached_replay_remain_202(client, store):
    original = submit(client).json()
    complete(store)
    hit = submit(client, **{"Idempotency-Key": "cached-request"})
    replay = submit(client, **{"Idempotency-Key": "cached-request"})
    assert hit.status_code == replay.status_code == 202
    assert hit.json()["id"] == replay.json()["id"] == original["id"]
    assert hit.json()["cached"] is replay.json()["cached"] is True
    assert hit.json()["idempotentReplay"] is False
    assert replay.json()["idempotentReplay"] is True


def test_failed_job_exposes_only_closed_error_code(client, store):
    url = submit(client).json()["statusUrl"]
    job = store.claim_next()
    store.fail_job(
        job["id"],
        owner_key_id="team-a",
        error_code="research_failed",
        retryable=True,
        model_attempts_used=0,
    )
    data = client.get(url, headers=headers()).json()
    assert data["status"] == "failed"
    assert data["errorCode"] == "research_failed"
    assert data["retryable"] is True
    assert "quality" not in data
    assert "reports" not in data


def test_quality_with_unknown_unicode_fields_is_returned_unchanged(client, store):
    created = submit(client).json()
    job = store.claim_next()
    payload = report()
    payload["quality"]["unicodeField"] = "研究\ud800"
    store.complete_job(
        job["id"],
        payload,
        owner_key_id="team-a",
        source_commit="source-commit",
        model_attempts_used=0,
    )
    response = client.get(created["statusUrl"], headers=headers())
    assert response.status_code == 200
    assert response.json()["quality"] == payload["quality"]


def test_internal_store_metadata_never_leaks_into_detail(client, store, monkeypatch):
    created = submit(client).json()
    job = store.get_job(created["id"], owner_key_id="team-a")
    job.update(internalPath="/private/data/reports", fingerprint=TOKEN_A, cached=True)
    monkeypatch.setattr(store, "get_job", lambda *args, **kwargs: job)
    response = client.get(created["statusUrl"], headers=headers())
    assert response.status_code == 200
    assert response.json()["cached"] is True
    for private in ("ownerKeyId", "fingerprint", "internalPath", "/private/data", QUERY, TOKEN_A):
        assert private not in response.text


@pytest.mark.parametrize("operation", ["submit_job", "get_job", "read_report_artifact"])
def test_unexpected_errors_are_closed_500_with_security_headers(
    client, store, monkeypatch, caplog, operation
):
    def fail(*args, **kwargs):
        raise RuntimeError(f"{QUERY} {TOKEN_A} /private/database Traceback")

    monkeypatch.setattr(store, operation, fail)
    if operation == "submit_job":
        response = submit(client)
    else:
        suffix = "/report.md" if operation == "read_report_artifact" else ""
        response = client.get(f"{JOBS_URL}/{uuid4()}{suffix}", headers=headers())
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal Server Error"}
    assert "/private/database" not in response.text
    assert TOKEN_A not in caplog.text
    assert QUERY not in caplog.text


def test_readiness_is_unauthenticated_and_handles_database_failure(client, store, monkeypatch):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"status": "ok"}

    def broken(*args, **kwargs):
        raise sqlite3.DatabaseError(f"private path {QUERY} {TOKEN_A}")

    monkeypatch.setattr(store, "get_job", broken)
    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"detail": "Service Unavailable"}
    assert client.get("/healthz").status_code == 200


def test_readiness_detects_a_real_unreadable_database(client, store, tmp_path, monkeypatch):
    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"not a SQLite database")
    monkeypatch.setattr(store, "path", corrupt)
    assert client.get("/readyz").status_code == 503
    assert client.get("/healthz").status_code == 200


def test_browser_preflight_is_denied(client):
    response = client.options(
        JOBS_URL,
        headers={
            "Origin": "https://example.org",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert response.status_code == 405


@pytest.mark.parametrize("asynchronous", [False, True])
def test_lifespan_recovers_before_worker_start_and_stops_once(store, auth, asynchronous):
    job = store.submit_job(QUERY, owner_key_id="team-a", model_signature="offline").job
    store.claim_next()
    events = []
    lock = AgentInstanceLock(store.data_dir)

    def start():
        saved = store.get_job(job["id"], owner_key_id="team-a")
        assert saved["status"] == "failed"
        assert saved["errorCode"] == "worker_interrupted"
        events.append("start")

    def stop():
        lock.release()
        events.append("stop")

    class Worker:
        def acquire_instance_lock(self):
            lock.acquire()

        def start(self):
            start()

        def stop(self):
            stop()

    class AsyncWorker:
        async def acquire_instance_lock(self):
            lock.acquire()

        async def start(self):
            start()

        async def stop(self):
            stop()

    worker = AsyncWorker() if asynchronous else Worker()
    app = create_agent_app(store=store, auth=auth, worker=worker)
    assert events == []
    with TestClient(app) as client:
        assert client.get("/readyz").status_code == 200
        assert events == ["start"]
    assert events == ["start", "stop"]


def test_failed_worker_start_cleans_up_and_does_not_serve(store, auth):
    events = []

    class Worker:
        def start(self):
            events.append("start")
            raise RuntimeError("worker failed to start")

        def stop(self):
            events.append("stop")

    with pytest.raises(RuntimeError, match="failed to start"):
        with TestClient(create_agent_app(store=store, auth=auth, worker=Worker())):
            pytest.fail("startup must fail")
    assert events == ["start", "stop"]


def test_failed_recovery_never_starts_worker(store, auth, monkeypatch):
    events = []
    lock = AgentInstanceLock(store.data_dir)

    class Worker:
        def acquire_instance_lock(self):
            lock.acquire()

        def start(self):
            events.append("start")

        def stop(self):
            lock.release()
            events.append("stop")

    def fail():
        raise sqlite3.DatabaseError("recovery unavailable")

    monkeypatch.setattr(store, "recover_orphaned_running", fail)
    with pytest.raises(sqlite3.DatabaseError):
        with TestClient(create_agent_app(store=store, auth=auth, worker=Worker())):
            pytest.fail("startup must fail")
    assert events == ["stop"]
    assert lock.stream is None


@pytest.mark.parametrize("mode", ["direct", "env-0", "env-false", "stub"])
def test_unlocked_app_never_recovers_another_instances_running_job(store, monkeypatch, mode):
    job = store.submit_job(QUERY, owner_key_id="team-a", model_signature="offline").job
    store.claim_next()
    events = []

    class UnlockedWorker:
        def start(self):
            events.append("start")

        def stop(self):
            events.append("stop")

    with AgentInstanceLock(store.data_dir):
        if mode.startswith("env-"):
            monkeypatch.setenv("AGENT_RESEARCH_DATA_DIR", str(store.data_dir))
            monkeypatch.setenv("AGENT_RESEARCH_START_WORKER", mode.removeprefix("env-"))
            app = create_app_from_env()
        elif mode == "stub":
            app = create_agent_app(store=store, worker=UnlockedWorker())
        else:
            app = create_agent_app(store=store)
        with TestClient(app) as client:
            assert client.get("/healthz").status_code == 200
            assert store.get_job(job["id"], owner_key_id="team-a")["status"] == "running"
        assert store.get_job(job["id"], owner_key_id="team-a")["status"] == "running"
        with pytest.raises(RuntimeError, match="already in use"):
            AgentInstanceLock(store.data_dir).acquire()
    assert events == (["start", "stop"] if mode == "stub" else [])


def test_real_worker_recovers_orphans_only_after_acquiring_instance_lock(store, monkeypatch):
    job = store.submit_job(QUERY, owner_key_id="team-a", model_signature="offline").job
    store.claim_next()
    executor = AgentResearchWorker(store)
    recover = store.recover_orphaned_running
    recoveries = []

    def recovery():
        assert executor.instance_lock.stream is not None
        assert executor.thread is None
        with pytest.raises(RuntimeError, match="already in use"):
            AgentInstanceLock(store.data_dir).acquire()
        recoveries.append(recover())

    monkeypatch.setattr(store, "recover_orphaned_running", recovery)
    with TestClient(create_agent_app(store=store, worker=executor)):
        saved = store.get_job(job["id"], owner_key_id="team-a")
        assert saved["status"] == "failed"
        assert saved["errorCode"] == "worker_interrupted"
        assert executor.thread.is_alive()
    assert recoveries == [1]
    with AgentInstanceLock(store.data_dir):
        pass


@pytest.mark.parametrize(
    "limit",
    [True, False, None, "600", 0, -1, float("nan"), float("inf"), -float("inf"), 721, 720.01],
)
def test_direct_factory_rejects_invalid_execution_limits(store, limit):
    with pytest.raises(ValueError, match="Invalid Agent execution limit"):
        create_agent_app(store=store, max_seconds=limit)


@pytest.mark.parametrize("limit", [0.5, 600, 720])
def test_factory_and_real_worker_accept_the_same_execution_limit(store, auth, limit):
    executor = AgentResearchWorker(store, max_seconds=limit)
    # Without the lifespan context, exercise HTTP limits without launching research.
    client = TestClient(
        create_agent_app(store=store, auth=auth, worker=executor, max_seconds=limit)
    )
    try:
        response = submit(client).json()
        assert response["limits"]["maxSeconds"] == executor.max_seconds == limit
        assert executor.thread is None
    finally:
        client.close()


@pytest.mark.parametrize("limit", [True, float("nan"), float("inf"), 0, 721, 599])
def test_factory_rejects_invalid_or_mismatched_injected_worker_limits(store, limit):
    class Worker:
        max_seconds = limit

    with pytest.raises(ValueError, match="Agent.*execution limit"):
        create_agent_app(store=store, worker=Worker())


def test_environment_factory_rejects_injected_worker_deadline_mismatch(store, monkeypatch):
    monkeypatch.setenv("AGENT_RESEARCH_DATA_DIR", str(store.data_dir))
    monkeypatch.setenv("AGENT_RESEARCH_MAX_SECONDS", "720")
    with pytest.raises(ValueError, match="must match max_seconds"):
        create_app_from_env(worker=AgentResearchWorker(store, max_seconds=600))


@pytest.mark.parametrize("fmt", ["json", "md"])
@pytest.mark.parametrize("attack", ["database", "symlink"])
def test_unsafe_report_artifact_paths_return_a_fixed_error(client, store, tmp_path, fmt, attack):
    job = submit(client).json()
    complete(store)
    outside = tmp_path / "private-external-report"
    outside.mkdir()
    secret = outside / f"report.{fmt}"
    secret.write_bytes(b"external report secret")
    if attack == "database":
        with store._connection() as connection:
            connection.execute(
                "UPDATE jobs SET artifact_dir=? WHERE id=?", (str(outside), job["id"])
            )
    else:
        path = next(store.artifacts_dir.iterdir()) / f"report.{fmt}"
        path.unlink()
        path.symlink_to(secret)
    response = client.get(f"{job['statusUrl']}/report.{fmt}", headers=headers())
    assert response.status_code == 409
    assert response.json() == {"detail": "Conflict"}
    assert str(outside) not in response.text
    assert "external report secret" not in response.text


def test_environment_factory_defaults_and_explicit_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RESEARCH_API_KEYS", json.dumps({"team-a": [TOKEN_A, TOKEN_A_NEW]}))
    monkeypatch.setenv("AGENT_RESEARCH_DATA_DIR", str(tmp_path))
    app = create_app_from_env()
    assert app.state.store.data_dir == tmp_path
    assert isinstance(app.state.worker, AgentResearchWorker)
    assert app.state.worker.store is app.state.store
    assert app.state.worker.max_seconds == app.state.max_seconds == 600
    assert app.state.worker.source_commit
    assert app.state.worker.thread is None
    for name in (
        "max_queued",
        "max_active_per_key",
        "max_per_hour_per_key",
        "max_per_day_per_key",
        "max_global_per_day",
    ):
        assert getattr(app.state.store, name) is None
        monkeypatch.setenv("AGENT_RESEARCH_" + name.upper(), "2")
    monkeypatch.setenv("AGENT_RESEARCH_MAX_SECONDS", "45")
    monkeypatch.setenv("AGENT_RESEARCH_MODEL_ATTEMPTS_PER_JOB", "3")
    monkeypatch.setenv("AGENT_RESEARCH_MODEL_SIGNATURE", "offline-env-model")
    monkeypatch.setenv("AGENT_RESEARCH_CACHE_VERSION", "env-v2")
    monkeypatch.setenv("AGENT_RESEARCH_START_WORKER", "0")
    configured = create_app_from_env()
    assert configured.state.worker is None
    with TestClient(configured) as client:
        data = submit(client).json()
        assert data["limits"] == {"maxSeconds": 45, "maxModelAttempts": 3}
    saved = configured.state.store.get_job(data["id"], owner_key_id="team-a")
    assert saved["modelSignature"] == "offline-env-model"
    assert saved["cacheVersion"] == "env-v2"
    assert configured.state.store.max_queued == 2


@pytest.mark.parametrize("value", ["0", "false", "FALSE"])
def test_environment_factory_can_disable_default_worker(tmp_path, monkeypatch, value):
    monkeypatch.setenv("AGENT_RESEARCH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_RESEARCH_START_WORKER", value)
    assert create_app_from_env().state.worker is None


def test_environment_worker_uses_same_store_deadline_and_source_commit(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RESEARCH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_RESEARCH_MAX_SECONDS", "720")
    monkeypatch.setenv("AGENT_RESEARCH_MODEL_ATTEMPTS_PER_JOB", "4")
    monkeypatch.setenv("AGENT_RESEARCH_SOURCE_COMMIT", "offline-source-sha")
    app = create_app_from_env()
    assert app.state.worker.store is app.state.store
    assert app.state.worker.store.model_attempts_per_job == 4
    assert app.state.worker.max_seconds == app.state.max_seconds == 720
    assert app.state.worker.source_commit == "offline-source-sha"
    assert app.state.worker.thread is None
    # An explicitly supplied worker always takes precedence over env defaults.
    supplied = object()
    assert create_app_from_env(worker=supplied).state.worker is supplied


def test_environment_deadline_cannot_exceed_absolute_hard_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RESEARCH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_RESEARCH_MAX_SECONDS", "721")
    with pytest.raises(ValueError, match="Invalid Agent service configuration"):
        create_app_from_env()


@pytest.mark.parametrize("failure_point", ["recovery", "start"])
def test_acquired_instance_lock_is_released_when_lifespan_startup_fails(
    store, auth, monkeypatch, failure_point
):
    from sage_vllm_daily.topics.agent_jobs import AgentInstanceLock

    executor = AgentResearchWorker(store)

    def fail():
        assert executor.instance_lock.stream is not None
        raise RuntimeError("offline startup failure")

    if failure_point == "recovery":
        monkeypatch.setattr(store, "recover_orphaned_running", fail)
    else:
        monkeypatch.setattr(executor, "start", fail)
    with pytest.raises(RuntimeError, match="offline startup failure"):
        with TestClient(create_agent_app(store=store, auth=auth, worker=executor)):
            pytest.fail("startup must fail")
    assert executor.instance_lock.stream is None
    with AgentInstanceLock(store.data_dir):
        pass


@pytest.mark.parametrize("asynchronous", [False, True])
def test_optional_instance_lock_hook_precedes_recovery_and_releases_on_exit(
    store, auth, monkeypatch, asynchronous
):
    events = []
    recover = store.recover_orphaned_running

    def recovery():
        assert events == ["acquire"]
        events.append("recover")
        return recover()

    class SyncWorker:
        def acquire_instance_lock(self):
            events.append("acquire")

        def start(self):
            events.append("start")

        def stop(self):
            events.append("stop")

    class AsyncWorker:
        async def acquire_instance_lock(self):
            events.append("acquire")

        async def start(self):
            events.append("start")

        async def stop(self):
            events.append("stop")

    monkeypatch.setattr(store, "recover_orphaned_running", recovery)
    executor = AsyncWorker() if asynchronous else SyncWorker()
    with TestClient(create_agent_app(store=store, auth=auth, worker=executor)):
        assert events == ["acquire", "recover", "start"]
    assert events == ["acquire", "recover", "start", "stop"]


@pytest.mark.parametrize("raw", ["0", "-1", "true", "1.5", "invalid", "9" * 5000])
def test_invalid_environment_limits_fail_clearly_without_echo(tmp_path, monkeypatch, raw):
    monkeypatch.setenv("AGENT_RESEARCH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_RESEARCH_MAX_QUEUED", raw)
    with pytest.raises(ValueError, match="Invalid Agent service configuration") as error:
        create_app_from_env()
    assert str(error.value) == "Invalid Agent service configuration"
