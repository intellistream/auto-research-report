"""Controlled execution/HTTP checks, no OAuth or model/network calls."""

import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep, time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from sage_vllm_daily.internal_engine.app import create_app
from sage_vllm_daily.internal_engine.protocol import request_digest
from sage_vllm_daily.internal_engine.storage import EngineError, EngineStore

TOKEN = "controlled-internal-token-32-bytes-or-more"
HEADERS = {"Authorization": "Bearer " + TOKEN}
BASE = "/internal/v1/executions/"


def body(query="controlled research", expires=None):
    payload = {
        "protocolVersion": 1,
        "query": query,
        "days": 30,
        "generationConfig": "default",
        "expiresAt": int(time() + 3600) if expires is None else expires,
    }
    return {**payload, "requestDigest": request_digest(payload)}


def report(query, *, days, progress):
    progress("synthesizing")
    return {
        "query": query,
        "title": query,
        "version": "controlled",
        "asOf": "2026-11-29",
        "synthesisStatus": "generated",
        "coverage": {
            "startDate": "2026-10-30",
            "endDate": "2026-11-29",
            "searchTerms": [query],
            "sources": [
                {"source": "arXiv", "status": "complete", "returned": 0, "note": "controlled"}
            ],
        },
        "papers": [],
        "pullRequests": [],
        "references": [],
        "gaps": [],
        "limitations": [],
    }


def wait(client, identity, status="complete"):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        row = client.get(BASE + identity, headers=HEADERS).json()
        if row.get("status") == status:
            return row
        sleep(0.01)
    pytest.fail("controlled worker did not reach expected state")


def test_all_internal_routes_reject_browser_and_unknown_credentials(tmp_path):
    with pytest.raises(ValueError):
        create_app(data_dir=tmp_path / "bad", token="")
    identity = str(uuid4())
    with TestClient(
        create_app(data_dir=tmp_path / "engine", token=TOKEN, query=report, minimum_free_bytes=0)
    ) as client:
        for method, path in [
            ("put", BASE + identity),
            ("get", BASE + identity),
            ("get", BASE + identity + "/artifacts/html"),
            ("post", BASE + identity + "/cancel"),
            ("post", BASE + identity + "/ack"),
        ]:
            response = getattr(client, method)(path)
            assert response.status_code == 401 and response.headers["cache-control"] == "no-store"
        for extra in [{"Origin": "http://127.0.0.1:8767"}, {"Cookie": "fake=website-session"}]:
            assert client.get(BASE + identity, headers={**HEADERS, **extra}).status_code == 401
        assert client.get(BASE + identity, headers=HEADERS).status_code == 404
        assert client.get("/api/research/jobs").status_code == 404
        assert client.get("/auth/github/login").status_code == 404
        assert client.put(BASE + identity, content=b"x" * 17000, headers=HEADERS).status_code == 413


def test_concurrent_acceptance_is_one_persistent_execution(tmp_path):
    store = EngineStore(tmp_path / "engine")
    identity = str(uuid4())
    payload = body()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: store.accept(identity, payload), range(20)))
    assert sum(new for row, new in results) == 1
    assert all(
        row["executionId"] == identity and row["requestDigest"] == payload["requestDigest"]
        for row, new in results
    )
    with pytest.raises(EngineError, match="execution_conflict"):
        store.accept(identity, body("changed private question"))
    with pytest.raises(EngineError):
        store.accept(identity, {**payload, "owner": "forged"})
    again = EngineStore(tmp_path / "engine")
    assert again.get(identity)["revision"] == 1
    with sqlite3.connect(again.database) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables == {"engine_meta", "executions"}


def test_original_worker_generates_once_with_hashes_and_pdf_degradation(tmp_path):
    calls = []

    def query(text, **kwargs):
        calls.append(text)
        return report(text, **kwargs)

    def failed_pdf(report, path):
        raise RuntimeError("CONTROLLED_PRIVATE_PDF_FAILURE")

    identity = str(uuid4())
    payload = body()
    with TestClient(
        create_app(
            data_dir=tmp_path / "engine",
            token=TOKEN,
            query=query,
            pdf_renderer=failed_pdf,
            minimum_free_bytes=0,
        )
    ) as client:
        assert client.put(BASE + identity, json=payload, headers=HEADERS).status_code == 202
        row = wait(client, identity)
        assert (
            row["started"] is True
            and row["revision"] > 1
            and set(row["artifacts"]) == {"html", "json"}
        )
        for fmt, meta in row["artifacts"].items():
            response = client.get(BASE + identity + "/artifacts/" + fmt, headers=HEADERS)
            assert response.status_code == 200
            assert len(response.content) == meta["bytes"] == int(response.headers["content-length"])
            assert hashlib.sha256(response.content).hexdigest() == meta["sha256"]
            assert response.headers["etag"] == '"' + meta["sha256"] + '"'
            assert response.headers["x-artifact-version"] == "1"
        assert client.get(BASE + identity + "/artifacts/pdf", headers=HEADERS).status_code == 404
        for _ in range(3):
            assert client.put(BASE + identity, json=payload, headers=HEADERS).status_code == 200
        assert len(calls) == 1
        assert TOKEN not in json.dumps(row) and "CONTROLLED_PRIVATE_PDF_FAILURE" not in json.dumps(
            row
        )


def test_queued_and_cooperative_running_cancellation_discard_late_result(tmp_path):
    entered, release = Event(), Event()

    def query(text, **kwargs):
        entered.set()
        assert release.wait(5)
        return report(text, **kwargs)

    first, second = str(uuid4()), str(uuid4())
    one, two = body(), body("queued request")
    with TestClient(
        create_app(data_dir=tmp_path / "engine", token=TOKEN, query=query, minimum_free_bytes=0)
    ) as client:
        try:
            client.put(BASE + first, json=one, headers=HEADERS)
            assert entered.wait(2)
            client.put(BASE + second, json=two, headers=HEADERS)
            cancelled = client.post(
                BASE + second + "/cancel",
                json={"requestDigest": two["requestDigest"]},
                headers=HEADERS,
            ).json()
            assert cancelled["status"] == "cancelled" and not cancelled["started"]
            running = client.post(
                BASE + first + "/cancel",
                json={"requestDigest": one["requestDigest"]},
                headers=HEADERS,
            ).json()
            assert running["started"] and running["cancelRequested"]
        finally:
            release.set()
        row = wait(client, first, "cancelled")
        assert not row["artifacts"]
        assert client.get(BASE + first + "/artifacts/html", headers=HEADERS).status_code == 404


def test_restart_marks_started_interrupted_without_reexecuting_queued(tmp_path):
    store = EngineStore(tmp_path / "engine")
    first, second = str(uuid4()), str(uuid4())
    one, two = body(), body("queued through restart")
    store.accept(first, one)
    store.claim_next()
    store.accept(second, two)
    restarted = EngineStore(tmp_path / "engine")
    restarted.recover_interrupted()
    failed = restarted.get(first)
    assert (
        failed["status"] == "failed" and failed["errorCode"] == "interrupted" and failed["started"]
    )
    assert restarted.accept(first, one)[1] is False
    assert restarted.get(second)["status"] == "queued" and not restarted.get(second)["started"]


def test_expiry_and_configuration_failure_are_confirmed_not_started(tmp_path):
    now = [time()]
    store = EngineStore(tmp_path / "engine", clock=lambda: now[0])
    identity = str(uuid4())
    payload = body(expires=int(now[0]) + 1)
    store.accept(identity, payload)
    now[0] += 2
    assert store.claim_next() is None
    row = store.get(identity)
    assert (
        row["status"] == "failed" and row["errorCode"] == "execution_expired" and not row["started"]
    )
    with pytest.raises(EngineError):
        store.accept(str(uuid4()), payload)
    mismatch = body()
    mismatch["generationConfig"] = "different"
    mismatch["requestDigest"] = request_digest(mismatch)
    with pytest.raises(EngineError, match="configuration_changed"):
        store.accept(str(uuid4()), mismatch)


def test_cleanup_retains_tombstone_and_never_resurrects(tmp_path):
    store = EngineStore(tmp_path / "engine")
    identity = str(uuid4())
    payload = body()
    store.accept(identity, payload)
    with pytest.raises(EngineError, match="execution_active"):
        store.acknowledge(identity, payload["requestDigest"])
    store.cancel(identity, payload["requestDigest"])
    cleared = store.acknowledge(identity, payload["requestDigest"])
    assert cleared["status"] == "cleared" and not cleared["started"] and not cleared["artifacts"]
    assert store.acknowledge(identity, payload["requestDigest"])["revision"] == cleared["revision"]
    with pytest.raises(EngineError, match="execution_gone"):
        EngineStore(tmp_path / "engine").accept(identity, payload)
    with sqlite3.connect(store.database) as conn:
        row = conn.execute("SELECT payload,html,json,pdf FROM executions").fetchone()
    assert row == (None, None, None, None)


def test_website_database_and_missing_persistent_database_are_never_adopted(tmp_path):
    root = tmp_path / "engine"
    root.mkdir(mode=0o700)
    with sqlite3.connect(root / "executions.sqlite3") as conn:
        conn.execute("CREATE TABLE wb_auth_members(user_id TEXT)")
    with pytest.raises(ValueError):
        EngineStore(root)
    lost = tmp_path / "lost"
    lost.mkdir(mode=0o700)
    (lost / ".engine-initialized").touch()
    with pytest.raises(ValueError):
        EngineStore(lost)


def test_cancel_before_acceptance_reserves_tombstone_against_late_submit(tmp_path):
    store = EngineStore(tmp_path / "engine")
    identity = str(uuid4())
    payload = body()
    cancelled = store.cancel(identity, payload["requestDigest"])
    assert cancelled["status"] == "cancelled" and not cancelled["started"]
    replay, new = store.accept(identity, payload)
    assert not new and replay["status"] == "cancelled" and not replay["started"]
    assert store.claim_next() is None
    store.acknowledge(identity, payload["requestDigest"])
    with pytest.raises(EngineError, match="execution_gone"):
        store.accept(identity, payload)


def test_engine_formatter_drops_private_library_urls_and_tracebacks():
    import io
    import logging

    from sage_vllm_daily.internal_engine.logging import MetadataOnlyFormatter

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(MetadataOnlyFormatter())
    logger = logging.Logger("controlled-private-check")
    logger.addHandler(handler)
    logger.warning("HTTP request query=%s authorization=%s", "PRIVATE_QUESTION", "PRIVATE_TOKEN")
    try:
        raise RuntimeError("PRIVATE_EXCEPTION")
    except RuntimeError:
        logger.exception("PRIVATE_BODY")
    assert "PRIVATE_" not in stream.getvalue() and "runtime_event" in stream.getvalue()
