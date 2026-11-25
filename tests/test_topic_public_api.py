"""Public visitors can use unguessable job links without accessing shared history."""

import json
import sqlite3
from threading import Event
from time import monotonic, sleep
from uuid import UUID

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from sage_vllm_daily.topics.api import JOBS_PATH, create_app
from sage_vllm_daily.topics.storage import JobCapacity, JobRateLimited, ResearchStore


@pytest.fixture(autouse=True)
def public_configuration(monkeypatch, tmp_path):
    monkeypatch.setenv("RESEARCH_PUBLIC_MODE", "1")
    monkeypatch.setenv("RESEARCH_DATA_DIR", str(tmp_path / "public"))
    monkeypatch.delenv("RESEARCH_WEB_DIR", raising=False)
    monkeypatch.delenv("RESEARCH_ALLOWED_ORIGINS", raising=False)


def report(query, *, days, progress):
    progress("synthesizing")
    return {
        "query": query,
        "title": query,
        "version": "fixture",
        "asOf": "2026-11-22",
        "synthesisStatus": "generated",
        "coverage": {
            "startDate": "2026-10-24",
            "endDate": "2026-11-22",
            "searchTerms": [query],
            "sources": [{"source": "arXiv", "status": "complete", "returned": 0, "note": ""}],
        },
        "papers": [],
        "pullRequests": [],
        "references": [],
        "gaps": [],
        "limitations": [],
    }


def pdf_renderer(payload, path):
    path.write_bytes(b"%PDF-public-fixture")


def completed(client, path):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        value = client.get(path).json()
        if value["status"] in {"complete", "failed"}:
            assert value["status"] == "complete"
            return value
        sleep(0.01)
    pytest.fail("public report did not complete")


def test_public_uuid_reports_work_with_exact_cors_without_history_or_docs(monkeypatch):
    monkeypatch.setenv("RESEARCH_ALLOWED_ORIGINS", "https://reports.example.test")
    origin = {"Origin": "https://reports.example.test"}
    with TestClient(create_app(report, pdf_renderer)) as client:
        preflight = client.options(
            JOBS_PATH,
            headers={
                **origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type",
            },
        )
        assert preflight.status_code == 200
        assert "DELETE" not in preflight.headers["access-control-allow-methods"]
        created = client.post(JOBS_PATH, json={"query": "KV cache"}, headers=origin)
        assert created.status_code == 202
        assert UUID(created.json()["id"]).version == 4
        path = created.headers["location"]
        job = completed(client, path)
        for fmt in ("html", "pdf", "json"):
            response = client.get(job["report"][fmt], headers=origin)
            assert response.status_code == 200
            assert response.headers["access-control-allow-origin"] == origin["Origin"]
            assert response.headers["cache-control"] == "no-store"
        html = client.get(job["report"]["html"])
        assert (
            "frame-ancestors 'self' https://reports.example.test"
            in html.headers["content-security-policy"]
        )
        assert (
            "access-control-allow-origin"
            not in client.get(
                job["report"]["json"], headers={"Origin": "https://untrusted.example.test"}
            ).headers
        )
        for hidden in (JOBS_PATH, JOBS_PATH + "/?limit=101", "/docs", "/redoc", "/openapi.json"):
            assert client.get(hidden).status_code == 404
        assert client.delete(path).status_code == 404
        assert client.get(path).json()["status"] == "complete"
        assert client.get("/readyz").status_code == 200
        assert client.get("/healthz").status_code == 200


def test_public_same_query_never_shares_active_or_completed_jobs():
    started, release = Event(), Event()

    def waiting_query(query, **kwargs):
        started.set()
        release.wait(5)
        return report(query, **kwargs)

    with TestClient(create_app(waiting_query, pdf_renderer)) as client:
        try:
            first = client.post(JOBS_PATH, json={"query": "KV cache"})
            assert started.wait(3)
            second = client.post(JOBS_PATH, json={"query": "KV cache"})
            assert second.status_code == 202
            assert first.json()["id"] != second.json()["id"]
            limited = client.post(JOBS_PATH, json={"query": "another query"})
            assert limited.status_code == 429
            assert limited.headers["retry-after"] == "30"
            keyed = client.post(
                JOBS_PATH, json={"query": "KV cache"}, headers={"Idempotency-Key": "known-key"}
            )
            assert keyed.status_code == 422
        finally:
            release.set()
        completed(client, first.headers["location"])
        completed(client, second.headers["location"])
        third = client.post(JOBS_PATH, json={"query": "KV cache"})
        assert third.status_code == 202
        assert third.json()["id"] not in {first.json()["id"], second.json()["id"]}
        assert third.json()["cached"] is False
        completed(client, third.headers["location"])


def test_public_rejects_untrusted_and_duplicate_origins_before_submission(monkeypatch):
    monkeypatch.setenv("RESEARCH_ALLOWED_ORIGINS", "https://reports.example.test")
    calls = []

    def tracked_query(query, **kwargs):
        calls.append(query)
        return report(query, **kwargs)

    with TestClient(create_app(tracked_query, pdf_renderer)) as client:
        for headers in (
            {"Origin": "https://untrusted.example.test"},
            {"Origin": "null"},
            [("Origin", "https://reports.example.test"), ("Origin", "https://evil.test")],
        ):
            response = client.post(JOBS_PATH, json={"query": "KV cache"}, headers=headers)
            assert response.status_code == 403
            assert "access-control-allow-origin" not in response.headers
        assert calls == []
        assert client.app.state.research_store.list_jobs() == []
        # A public API is also usable by non-browser clients with no Origin header.
        created = client.post(JOBS_PATH, json={"query": "KV cache"})
        assert created.status_code == 202
        completed(client, created.headers["location"])


def test_public_requires_explicit_absolute_data_directory_and_valid_switch(monkeypatch):
    monkeypatch.delenv("RESEARCH_DATA_DIR")
    with pytest.raises(ValueError, match="explicit absolute"):
        create_app(report)
    with pytest.raises(ValueError, match="explicit absolute"):
        create_app(report, data_dir="relative-public-data")
    monkeypatch.setenv("RESEARCH_PUBLIC_MODE", "true")
    with pytest.raises(ValueError, match="must be 0 or 1"):
        create_app(report)


def test_audience_is_persistent_and_prevents_exposing_private_or_legacy_jobs(tmp_path):
    directory = tmp_path / "private"
    private = ResearchStore(directory)
    job, _ = private.enqueue("private request", 30, fingerprint="private")
    with pytest.raises(ValueError, match="different audience"):
        with TestClient(create_app(report, data_dir=directory)):
            pass
    assert private.get(job["id"])["status"] == "queued"

    with sqlite3.connect(private.path) as connection:
        connection.execute("DROP TABLE service_metadata")
    with pytest.raises(ValueError, match="new, isolated"):
        ResearchStore(directory, audience="public")
    with sqlite3.connect(private.path) as connection:
        assert connection.execute("SELECT query FROM jobs").fetchone() == ("private request",)
        assert not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='service_metadata'"
        ).fetchone()
    assert ResearchStore(directory).get(job["id"])["status"] == "queued"

    public_directory = tmp_path / "new-public"
    public = ResearchStore(public_directory, audience="public")
    created, _ = public.enqueue("public request", 30, fingerprint="shared")
    assert ResearchStore(public_directory, audience="public").get(created["id"])
    with pytest.raises(ValueError, match="different audience"):
        ResearchStore(public_directory)
    with TestClient(create_app(report, data_dir=public_directory)) as client:
        private_path = f"{JOBS_PATH}/{job['id']}"
        assert client.get(private_path).status_code == 404
        assert client.get(private_path + "/report.json").status_code == 404


def test_public_storage_enforces_global_limits_and_rejects_reuse(tmp_path):
    store = ResearchStore(tmp_path, audience="public")
    first, _ = store.enqueue("same query", 30, fingerprint="shared")
    second, reused = store.enqueue("same query", 30, fingerprint="shared")
    assert not reused and first["id"] != second["id"]
    assert first["fingerprint"] != second["fingerprint"]
    with pytest.raises(JobCapacity):
        store.enqueue("third query", 30, fingerprint="third")
    with pytest.raises(ValueError, match="idempotency"):
        store.enqueue("same query", 30, fingerprint="shared", idempotency_key="known-key")
    for row in (first, second):
        store.fail(row["id"], "fixture")
    for index in range(8):
        row, _ = store.enqueue(f"query {index}", 30, fingerprint="shared")
        store.fail(row["id"], "fixture")
    with pytest.raises(JobRateLimited):
        store.enqueue("eleventh query", 30, fingerprint="shared")


@pytest.mark.parametrize("legacy", [False, True])
def test_public_audience_validation_precedes_any_v2_migration(tmp_path, legacy):
    from test_topic_storage import create_v1_database

    create_v1_database(tmp_path)
    path = tmp_path / "research.sqlite3"
    with sqlite3.connect(path) as connection:
        if legacy:
            connection.execute("DROP TABLE service_metadata")
        # Audience isolation must take precedence even over an unsupported version.
        connection.execute("PRAGMA user_version=99")
        before = connection.execute("SELECT type, name, sql FROM sqlite_master").fetchall()
        rows = connection.execute("SELECT * FROM jobs").fetchall()
    message = "new, isolated" if legacy else "different audience"
    with pytest.raises(ValueError, match=message):
        ResearchStore(tmp_path, audience="public")
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (99,)
        assert connection.execute("SELECT type, name, sql FROM sqlite_master").fetchall() == before
        assert connection.execute("SELECT * FROM jobs").fetchall() == rows


@pytest.mark.parametrize("length", [200, 512])
def test_public_api_accepts_long_utf8_compound_queries(length):
    query = ("如何优化混合推理解码等待并降低批次开销同时评估昇腾平台适用性？" * 20)[:length]
    body = json.dumps({"query": query}, ensure_ascii=False).encode("utf-8")
    assert len(query) == length and len(body) <= 2048
    with TestClient(create_app(report, pdf_renderer)) as client:
        submitted = client.post(
            JOBS_PATH, content=body, headers={"Content-Type": "application/json"}
        )
        assert submitted.status_code == 202
        job = completed(client, submitted.headers["location"])
        assert job["query"] == query and job["cached"] is False
        structured = client.get(job["report"]["json"])
        assert structured.status_code == 200 and structured.json()["query"] == query


def test_public_api_rejects_513_chars_and_preserves_body_byte_limit():
    query = "研究" * 256 + "问"
    body = json.dumps({"query": query}, ensure_ascii=False).encode("utf-8")
    assert len(query) == 513 and len(body) < 2048
    with TestClient(create_app(report, pdf_renderer)) as client:
        rejected = client.post(
            JOBS_PATH, content=body, headers={"Content-Type": "application/json"}
        )
        assert rejected.status_code == 422 and "2–512" in rejected.json()["detail"]
        valid = json.dumps({"query": "研究" * 256}, ensure_ascii=False).encode("utf-8")
        oversized = valid + b" " * (2049 - len(valid))
        assert len(oversized) == 2049
        assert (
            client.post(
                JOBS_PATH, content=oversized, headers={"Content-Type": "application/json"}
            ).status_code
            == 413
        )
        assert client.app.state.research_store.list_jobs() == []
