"""Exercise durable queue transitions and reuse without upstream services."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
from time import time
from uuid import uuid4

import pytest

from sage_vllm_daily.topics.storage import (
    MAX_STAGE_HISTORY,
    IdempotencyConflict,
    JobCapacity,
    JobConflict,
    JobNotFound,
    JobRateLimited,
    ResearchStore,
    request_fingerprint,
)


@pytest.fixture
def clock():
    moments = [1_790_000_000.0]
    return moments


def enqueue(store, query="KV cache", **kwargs):
    return store.enqueue(query, 30, fingerprint=query, **kwargs)


def report(*statuses, synthesis="generated"):
    return {
        "title": "缓存调研",
        "version": "test-version",
        "synthesisStatus": synthesis,
        "coverage": {"sources": [{"status": status} for status in statuses or ("complete",)]},
    }


def finish(store, payload=None):
    claimed = store.claim_next()
    assert claimed is not None
    store.complete(claimed["id"], payload or report(), "<p>缓存</p>", b"%PDF-test")
    return claimed


def test_restart_retains_queue_report_and_artifacts_and_recovers_running(tmp_path, clock):
    store = ResearchStore(tmp_path, clock=lambda: clock[0])
    completed, _ = enqueue(store, model={"backend": "test", "model": "fixed"})
    finish(store)
    running, _ = enqueue(store, "running")
    store.claim_next()
    queued, _ = enqueue(store, "queued")

    restarted = ResearchStore(tmp_path, clock=lambda: clock[0])
    assert restarted.path == tmp_path / "research.sqlite3"
    assert restarted.healthcheck()
    assert restarted.recover_interrupted() == 1
    assert restarted.recover_interrupted() == 0
    failed = restarted.get(running["id"])
    assert failed["status"] == "failed"
    assert failed["retryable"] and failed["errorCode"] == "interrupted"
    assert restarted.claim_next()["id"] == queued["id"]
    assert restarted.get(completed["id"])["model"] == {"backend": "test", "model": "fixed"}
    assert restarted.artifacts(completed["id"]) == (report(), "<p>缓存</p>", b"%PDF-test")


def test_idempotency_and_active_dedup_are_atomic_across_connections(tmp_path, clock):
    store = ResearchStore(tmp_path, clock=lambda: clock[0])
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(
            executor.map(lambda _: enqueue(store, idempotency_key="client-request"), range(4))
        )
    assert len({row["id"] for row, _ in results}) == 1
    assert sum(not reused for _, reused in results) == 1
    row = results[0][0]
    duplicate, reused = enqueue(store, idempotency_key="second-key")
    assert reused and duplicate["id"] == row["id"] and not duplicate["cached"]
    with pytest.raises(IdempotencyConflict):
        enqueue(store, "other query", idempotency_key="client-request")
    with pytest.raises(IdempotencyConflict):
        enqueue(store, idempotency_key="client-request", force_refresh=True)
    finish(store)
    repeat, reused = enqueue(
        ResearchStore(tmp_path, clock=lambda: clock[0]), idempotency_key="second-key"
    )
    assert reused and repeat["id"] == row["id"]


def test_fifo_claim_is_exclusive_and_preserves_creation_time(tmp_path, clock):
    store = ResearchStore(tmp_path, clock=lambda: clock[0])
    first, _ = enqueue(store, "first")
    second, _ = enqueue(store, "second")
    assert store.claim_next()["id"] == first["id"]
    with ThreadPoolExecutor(max_workers=2) as executor:
        claims = list(executor.map(lambda _: store.claim_next(), range(2)))
    assert [row["id"] for row in claims if row] == [second["id"]]
    clock[0] += 10
    store.progress(first["id"], "synthesizing")
    current = store.get(first["id"])
    assert current["createdAt"] == first["createdAt"]
    assert current["updatedAt"] == clock[0]
    assert current["stage"] == "synthesizing"


def test_stage_history_is_additive_and_retains_review_loops(tmp_path):
    original = ResearchStore(tmp_path)
    old_job, _ = enqueue(original, "old report")
    finish(original)
    with sqlite3.connect(original.path) as connection:
        connection.execute("DROP TABLE job_stages")

    store = ResearchStore(tmp_path)
    assert store.get(old_job["id"])["stageHistory"] == []
    assert store.artifacts(old_job["id"])[2] == b"%PDF-test"
    job, _ = enqueue(store)
    store.claim_next()
    for stage in ("searching", "searching", "reviewing", "supplementing_1", "reviewing"):
        store.progress(job["id"], stage)
    store.complete(job["id"], report(), "<p>缓存</p>")
    completed = ResearchStore(tmp_path).get(job["id"])
    assert completed["status"] == "complete"
    assert completed["stageHistory"] == ["searching", "reviewing", "supplementing_1", "reviewing"]


def test_completion_commits_all_artifacts_or_rolls_back(tmp_path, clock):
    store = ResearchStore(tmp_path, clock=lambda: clock[0])
    job, _ = enqueue(store)
    store.claim_next()
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            """CREATE TRIGGER reject_completion BEFORE UPDATE ON jobs
               WHEN NEW.status='complete'
               BEGIN SELECT RAISE(ABORT, 'test rollback'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="test rollback"):
        store.complete(job["id"], report(), "<p>report</p>", b"%PDF-test")
    assert store.get(job["id"])["status"] == "running"
    with sqlite3.connect(store.path) as connection:
        assert connection.execute("SELECT report_json, html, pdf FROM jobs").fetchone() == (
            None,
            None,
            None,
        )
        connection.execute("DROP TRIGGER reject_completion")
    store.complete(job["id"], report(), "<p>report</p>", b"%PDF-test")
    assert store.get(job["id"])["reportVersion"] == "test-version"
    assert store.artifacts(job["id"]) == (report(), "<p>report</p>", b"%PDF-test")
    with pytest.raises(JobConflict):
        store.complete(job["id"], report(), "overwrite")


def test_cache_reuses_only_fresh_successful_report_and_force_refresh_bypasses(tmp_path, clock):
    store = ResearchStore(tmp_path, clock=lambda: clock[0])
    original, _ = enqueue(store)
    finish(store, report("complete", "limited"))
    clock[0] += 3599
    cached, reused = enqueue(store)
    assert reused and cached["cached"] and cached["id"] == original["id"]
    fresh, reused = enqueue(store, force_refresh=True)
    assert not reused and fresh["id"] != original["id"]
    finish(store, report("complete", "unavailable"))
    clock[0] += 2
    replacement, reused = enqueue(store)
    assert not reused and replacement["id"] not in {original["id"], fresh["id"]}
    finish(store, report(synthesis="unavailable"))
    final, reused = enqueue(store)
    assert not reused and final["id"] != replacement["id"]


@pytest.mark.parametrize(
    "coverage",
    [{"pending": 1, "direct": 1, "summarized": 1}, {"pending": 0, "direct": 2, "summarized": 1}],
)
def test_incomplete_pr_coverage_is_available_without_being_cached(tmp_path, coverage):
    store = ResearchStore(tmp_path)
    first, _ = enqueue(store)
    partial = report("complete") | {"prCoverage": coverage, "review": {"status": "approved"}}
    finish(store, partial)
    assert store.artifacts(first["id"])[0]["prCoverage"] == coverage
    second, reused = enqueue(store)
    assert not reused and first["id"] != second["id"]


def test_limits_apply_atomically_and_deleting_jobs_cannot_bypass_hourly_rate(tmp_path, clock):
    store = ResearchStore(tmp_path, clock=lambda: clock[0], max_active=1, max_hourly=2)
    first, _ = enqueue(store, "first")
    with pytest.raises(JobCapacity):
        enqueue(store, "second")
    finish(store)
    store.delete(first["id"])
    second, _ = enqueue(store, "second")
    finish(store)
    store.delete(second["id"])
    with pytest.raises(JobRateLimited) as error:
        enqueue(store, "third")
    assert error.value.retry_after == 3601
    clock[0] += 3601
    assert enqueue(store, "third")[0]["status"] == "queued"


def test_pruning_keeps_active_jobs_and_enforces_retention_count_and_ttl(tmp_path, clock):
    store = ResearchStore(tmp_path, clock=lambda: clock[0], max_retained=2, retention_seconds=60)
    oldest, _ = enqueue(store, "old")
    finish(store)
    clock[0] += 1
    newer, _ = enqueue(store, "new")
    finish(store)
    clock[0] += 1
    queued, _ = enqueue(store, "queued")
    with pytest.raises(JobNotFound):
        store.get(oldest["id"])
    clock[0] += 61
    assert store.prune() == 1
    with pytest.raises(JobNotFound):
        store.get(newer["id"])
    assert store.get(queued["id"])["status"] == "queued"


def test_history_bounds_unknown_jobs_and_terminal_deletion(tmp_path):
    store = ResearchStore(tmp_path)
    first, _ = enqueue(store, "first", idempotency_key="key")
    second, _ = enqueue(store, "second")
    assert [row["id"] for row in store.list_jobs(limit=1, offset=1)] == [first["id"]]
    with pytest.raises(JobConflict):
        store.delete(first["id"])
    with pytest.raises(JobConflict):
        store.artifacts(first["id"])
    store.fail(first["id"], "测试失败", retryable=True, code="source_failure")
    store.delete(first["id"])
    for read in (store.get, store.artifacts, store.delete):
        with pytest.raises(JobNotFound):
            read(first["id"])
    assert store.get(second["id"])["status"] == "queued"
    for limit, offset in ((0, 0), (101, 0), (1, -1), (1, 10001), (True, 0)):
        with pytest.raises(ValueError):
            store.list_jobs(limit=limit, offset=offset)


def test_daily_fingerprint_changes_at_beijing_midnight_and_configuration_boundary():
    before = datetime(2026, 11, 20, 15, 59, tzinfo=timezone.utc)
    after = datetime(2026, 11, 20, 16, 0, tzinfo=timezone.utc)
    original = request_fingerprint(" KV Cache ", 30, model={"model": "one"}, now=before)
    assert original == request_fingerprint("kv cache", 30, model={"model": "one"}, now=before)
    assert original != request_fingerprint("kv cache", 30, model={"model": "one"}, now=after)
    assert original != request_fingerprint("kv cache", 30, model={"model": "two"}, now=before)
    assert original != request_fingerprint(
        "kv cache", 30, model={"model": "one"}, cache_version="2", now=before
    )
    with pytest.raises(ValueError, match="timezone"):
        request_fingerprint("kv cache", 30, now=before.replace(tzinfo=None))


def test_generated_timestamp_survives_restart_and_fresh_cache_reuse(tmp_path, clock):
    store = ResearchStore(tmp_path, clock=lambda: clock[0])
    original, _ = enqueue(store)
    payload = report()
    payload["generation"] = {"capturedAt": "2026-11-21T01:02:03Z"}
    finish(store, payload)
    clock[0] += 100
    restarted = ResearchStore(tmp_path, clock=lambda: clock[0])
    assert restarted.get(original["id"])["generatedAt"] == "2026-11-21T01:02:03Z"
    assert restarted.list_jobs()[0]["generatedAt"] == "2026-11-21T01:02:03Z"
    reused, cached = enqueue(restarted)
    assert cached and reused["generatedAt"] == "2026-11-21T01:02:03Z"


def create_v1_database(directory, *, audience="internal"):
    """Build the original schema independently of the migration under test."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "research.sqlite3"
    complete_id, queued_id = str(uuid4()), str(uuid4())
    now = time()
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            CREATE TABLE service_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY, query TEXT NOT NULL, days INTEGER NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('queued','running','complete','failed')),
                stage TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL, finished_at REAL,
                fingerprint TEXT NOT NULL, model_json TEXT NOT NULL, cache_version TEXT NOT NULL,
                error TEXT, error_code TEXT, retryable INTEGER NOT NULL DEFAULT 0,
                report_version TEXT, synthesis_status TEXT, cacheable INTEGER NOT NULL DEFAULT 0,
                report_json TEXT, html TEXT, pdf BLOB
            );
            CREATE INDEX jobs_queue ON jobs(status, created_at);
            CREATE INDEX jobs_cache ON jobs(fingerprint, finished_at);
            CREATE TABLE job_stages (
                sequence INTEGER PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE, stage TEXT NOT NULL
            );
            CREATE INDEX job_stages_history ON job_stages(job_id, sequence);
            CREATE TABLE request_keys (
                key TEXT PRIMARY KEY, body TEXT NOT NULL,
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE
            );
            CREATE TABLE submissions (created_at REAL NOT NULL);
            CREATE INDEX submissions_time ON submissions(created_at);
            PRAGMA user_version=1;
        """)
        connection.execute("INSERT INTO service_metadata VALUES ('audience', ?)", (audience,))
        for job_id, status in ((complete_id, "complete"), (queued_id, "queued")):
            complete = status == "complete"
            connection.execute(
                "INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    job_id,
                    status + " query",
                    30,
                    status,
                    None,
                    now,
                    now,
                    now if complete else None,
                    status,
                    '{"model":"fixture"}',
                    "v1",
                    None,
                    None,
                    0,
                    "test-version" if complete else None,
                    "generated" if complete else None,
                    int(complete),
                    json.dumps(report()) if complete else None,
                    "<p>preserved</p>" if complete else None,
                    b"%PDF-preserved" if complete else None,
                ),
            )
            connection.execute("INSERT INTO submissions VALUES (?)", (now,))
        connection.execute("INSERT INTO job_stages VALUES (1, ?, 'rendering')", (complete_id,))
        connection.execute("INSERT INTO request_keys VALUES ('old-key', '{}', ?)", (complete_id,))
        snapshot = {
            table: connection.execute(f"SELECT * FROM {table}").fetchall()
            for table in ("jobs", "job_stages", "request_keys", "submissions", "service_metadata")
        }
        snapshot["columns"] = [row[1] for row in connection.execute("PRAGMA table_info(jobs)")]
    return complete_id, queued_id, snapshot


@pytest.mark.parametrize("audience", ["internal", "public"])
def test_v1_migration_preserves_every_row_and_reopens_idempotently(tmp_path, audience):
    complete_id, queued_id, snapshot = create_v1_database(tmp_path, audience=audience)
    for _ in range(2):
        store = ResearchStore(tmp_path, audience=audience)
        with sqlite3.connect(store.path) as connection:
            assert connection.execute("PRAGMA user_version").fetchone() == (2,)
            columns = ",".join(snapshot["columns"])
            assert connection.execute(f"SELECT {columns} FROM jobs").fetchall() == snapshot["jobs"]
            for table in ("job_stages", "request_keys", "service_metadata"):
                assert connection.execute(f"SELECT * FROM {table}").fetchall() == snapshot[table]
            assert (
                connection.execute("SELECT created_at FROM submissions").fetchall()
                == (snapshot["submissions"])
            )
            assert connection.execute("SELECT DISTINCT channel FROM submissions").fetchall() == [
                ("human",)
            ]
            assert connection.execute("SELECT DISTINCT channel FROM jobs").fetchall() == [
                ("human",)
            ]
            indexes = {
                row[0]
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type='index'")
            }
            assert {
                "jobs_channel_status",
                "jobs_agent_owner",
                "submissions_channel_time",
            } <= indexes
        assert store.get(complete_id)["channel"] == "human"
        assert store.get(queued_id)["status"] == "queued"
        assert store.artifacts(complete_id) == (report(), "<p>preserved</p>", b"%PDF-preserved")
    agent, _ = enqueue(store, channel="agent", agent_key_id="one")
    assert store.get(agent["id"], channel="agent", agent_key_id="one")["channel"] == "agent"


@pytest.mark.parametrize("version", [0, 2])
def test_partial_migration_is_repaired_without_replacing_existing_columns(tmp_path, version):
    complete_id, _, _ = create_v1_database(tmp_path)
    with sqlite3.connect(tmp_path / "research.sqlite3") as connection:
        connection.execute("ALTER TABLE jobs ADD COLUMN markdown TEXT")
        connection.execute("UPDATE jobs SET markdown='preserve me' WHERE id=?", (complete_id,))
        connection.execute(f"PRAGMA user_version={version}")
    store = ResearchStore(tmp_path)
    with sqlite3.connect(store.path) as connection:
        assert connection.execute(
            "SELECT markdown FROM jobs WHERE id=?", (complete_id,)
        ).fetchone() == ("preserve me",)
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)


def test_unsupported_version_is_not_changed(tmp_path):
    create_v1_database(tmp_path)
    with sqlite3.connect(tmp_path / "research.sqlite3") as connection:
        connection.execute("PRAGMA user_version=99")
    with pytest.raises(ValueError, match="Unsupported research database version"):
        ResearchStore(tmp_path)
    with sqlite3.connect(tmp_path / "research.sqlite3") as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (99,)
        assert "channel" not in {row[1] for row in connection.execute("PRAGMA table_info(jobs)")}


@pytest.mark.parametrize("name", ["agent_max_active", "agent_max_hourly"])
@pytest.mark.parametrize("value", [True, False, 0, -1, 1.5, "0", "-1", "bad", "1.5", ""])
def test_agent_limits_reject_invalid_values(tmp_path, name, value):
    with pytest.raises(ValueError, match="Invalid research storage limits"):
        ResearchStore(tmp_path, **{name: value})


def test_agent_limits_read_environment_and_allow_explicit_override(tmp_path, monkeypatch):
    monkeypatch.setenv("RESEARCH_AGENT_MAX_ACTIVE", "3")
    monkeypatch.setenv("RESEARCH_AGENT_MAX_HOURLY", "7")
    store = ResearchStore(tmp_path)
    assert (store.agent_max_active, store.agent_max_hourly) == (3, 7)
    store = ResearchStore(tmp_path, agent_max_active=4, agent_max_hourly=9)
    assert (store.agent_max_active, store.agent_max_hourly) == (4, 9)
    monkeypatch.setenv("RESEARCH_AGENT_MAX_ACTIVE", "true")
    with pytest.raises(ValueError, match="Invalid research storage limits"):
        ResearchStore(tmp_path)


def test_human_fingerprint_is_byte_compatible_and_agent_is_separate():
    now = datetime(2026, 11, 24, tzinfo=timezone.utc)
    payload = {
        "query": "kv cache",
        "days": 30,
        "day": "2026-11-24",
        "model": None,
        "cacheVersion": "1",
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    human = request_fingerprint(" KV cache ", 30, now=now)
    assert human == sha256(encoded.encode("utf-8")).hexdigest()
    assert human != request_fingerprint("KV cache", 30, now=now, channel="agent")
    with pytest.raises(ValueError):
        request_fingerprint("KV cache", 30, channel="other")


def test_heartbeat_attempts_progress_merging_and_history_cap(tmp_path, clock):
    store = ResearchStore(tmp_path, clock=lambda: clock[0])
    job, _ = enqueue(store)
    assert not store.heartbeat(job["id"])
    assert not store.heartbeat("missing")
    claimed = store.claim_next(owner_id="worker-1", lease_seconds=30)
    assert claimed["attemptId"] and claimed["heartbeatAt"] == clock[0]
    assert not store.heartbeat(job["id"], attempt_id="stale", event={"stage": "wrong"})
    clock[0] += 2
    assert store.heartbeat(
        job["id"],
        attempt_id=claimed["attemptId"],
        event={
            "seq": 10,
            "stage": "reading",
            "budgetSeconds": 50.5,
            "maxGraphSteps": 100,
        },
    )
    store.progress(job["id"], "reading", event={"seq": 2, "checked": 4})
    updated = store.get(job["id"])
    assert updated["progress"] == {
        "seq": 11,
        "stage": "reading",
        "budgetSeconds": 50.5,
        "maxGraphSteps": 100,
        "checked": 4,
        "heartbeatAt": clock[0],
    }
    assert updated["heartbeatAt"] == clock[0]
    assert (updated["budgetSeconds"], updated["maxGraphSteps"]) == (50.5, 100)
    assert updated["stageHistory"] == ["reading"]
    store.heartbeat(job["id"], event={"seq": True, "budgetSeconds": True, "maxGraphSteps": 2.5})
    assert store.get(job["id"])["progress"]["seq"] == 12
    assert store.get(job["id"])["budgetSeconds"] == 50.5
    assert store.get(job["id"])["maxGraphSteps"] == 100
    for index in range(140):
        store.heartbeat(job["id"], event={"stage": f"step-{index}"})
    assert MAX_STAGE_HISTORY == 128
    assert len(store.get(job["id"])["stageHistory"]) == 128
    assert store.get(job["id"])["stage"] == "step-139"
    store.complete(job["id"], report(), "<p>report</p>")
    assert not store.heartbeat(job["id"])
    with pytest.raises(JobConflict):
        store.progress(job["id"], "late")


def test_expired_lease_recovery_only_fails_expired_running_jobs_and_scrubs_secret(tmp_path, clock):
    store = ResearchStore(tmp_path, clock=lambda: clock[0])
    expired, _ = enqueue(
        store, "expired", webhook_url="https://example.com", webhook_secret="secret"
    )
    store.claim_next(owner_id="worker", lease_seconds=10)
    renewed, _ = enqueue(
        store, "renewed", webhook_url="https://example.com", webhook_secret="renewed-secret"
    )
    store.claim_next(lease_seconds=10)
    queued, _ = enqueue(store, "queued")
    clock[0] += 5
    store.heartbeat(renewed["id"], lease_seconds=20, owner_id="new-worker")
    clock[0] += 5
    assert store.recover_expired_leases() == 1
    assert store.recover_expired_leases() == 0
    failed = store.get(expired["id"])
    assert (failed["status"], failed["errorCode"], failed["retryable"]) == (
        "failed",
        "lease_expired",
        True,
    )
    assert failed["stage"] is None and failed["finishedAt"] == clock[0]
    assert store.get(renewed["id"])["status"] == "running"
    assert store.get(queued["id"])["status"] == "queued"
    with sqlite3.connect(store.path) as connection:
        assert connection.execute(
            "SELECT lease_expires_at, webhook_secret FROM jobs WHERE id=?", (expired["id"],)
        ).fetchone() == (None, None)
    assert store.recover_interrupted() == 1
    with sqlite3.connect(store.path) as connection:
        assert connection.execute(
            "SELECT lease_expires_at, webhook_secret FROM jobs WHERE id=?", (renewed["id"],)
        ).fetchone() == (None, None)


def test_recover_interrupted_scrubs_terminal_pending_and_retrying_webhook_secrets(tmp_path, clock):
    store = ResearchStore(tmp_path, clock=lambda: clock[0], agent_max_active=5)
    completed, _ = store.enqueue(
        "complete pending webhook",
        30,
        fingerprint="c1",
        channel="agent",
        agent_key_id="k1",
        webhook_url="https://example.com/a",
        webhook_secret="secret-complete-1234",
    )
    store.claim_next()
    store.complete(completed["id"], report(), markdown="# complete")

    failed, _ = store.enqueue(
        "failed retrying webhook",
        30,
        fingerprint="f1",
        channel="agent",
        agent_key_id="k1",
        webhook_url="https://example.com/b",
        webhook_secret="secret-failed-123456",
    )
    store.claim_next()
    store.fail(failed["id"], "boom", retryable=True, code="generation_failed")
    store.record_webhook_delivery(
        failed["id"], status="retrying", attempts=1, last_error="http_502"
    )

    running, _ = store.enqueue(
        "running webhook",
        30,
        fingerprint="r1",
        channel="agent",
        agent_key_id="k1",
        webhook_url="https://example.com/c",
        webhook_secret="secret-running-12345",
    )
    store.claim_next()

    queued, _ = store.enqueue(
        "queued webhook",
        30,
        fingerprint="q1",
        channel="agent",
        agent_key_id="k1",
        webhook_url="https://example.com/d",
        webhook_secret="secret-queued-123456",
    )

    assert store.recover_interrupted() == 1
    with sqlite3.connect(store.path) as connection:
        terminal_leaks = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE status IN ('complete','failed') "
            "AND webhook_secret IS NOT NULL"
        ).fetchone()[0]
        assert terminal_leaks == 0
        assert connection.execute(
            "SELECT webhook_secret FROM jobs WHERE id=?", (queued["id"],)
        ).fetchone() == ("secret-queued-123456",)
    assert store.get(completed["id"])["webhook"]["status"] == "failed"
    assert store.get(completed["id"])["webhook"]["lastError"] == "interrupted"
    assert store.get(failed["id"])["webhook"]["status"] == "failed"
    assert store.get(failed["id"])["webhook"]["lastError"] == "http_502"
    assert store.get(running["id"])["webhook"]["status"] == "failed"
    assert store.get(running["id"])["webhook"]["lastError"] == "interrupted"


def test_agent_enqueue_never_swallows_distinct_webhook_on_active_or_cached_job(tmp_path, clock):
    store = ResearchStore(tmp_path, clock=lambda: clock[0], agent_max_active=5)
    first, reused = store.enqueue(
        "KV cache",
        30,
        fingerprint="same",
        channel="agent",
        agent_key_id="k1",
        webhook_url="https://hook-a.example.com/cb",
        webhook_secret="secret-a-1234567890",
    )
    assert not reused
    second, reused = store.enqueue(
        "KV cache",
        30,
        fingerprint="same",
        channel="agent",
        agent_key_id="k1",
        webhook_url="https://hook-b.example.com/cb",
        webhook_secret="secret-b-1234567890",
    )
    assert not reused and second["id"] != first["id"]
    diff_secret, reused = store.enqueue(
        "KV cache",
        30,
        fingerprint="same",
        channel="agent",
        agent_key_id="k1",
        webhook_url="https://hook-a.example.com/cb",
        webhook_secret="secret-c-1234567890",
    )
    assert not reused and diff_secret["id"] not in {first["id"], second["id"]}

    store.claim_next()
    store.complete(first["id"], report("complete"), markdown="# report")
    store.claim_next()
    store.fail(second["id"], "done")
    store.claim_next()
    store.fail(diff_secret["id"], "done")

    # Without webhook_url, cache hit works normally.
    cached, reused = store.enqueue(
        "KV cache", 30, fingerprint="same", channel="agent", agent_key_id="k1"
    )
    assert reused and cached["cached"] and cached["id"] == first["id"]

    # With webhook_url, completed cache must NOT swallow the caller's webhook.
    fresh_hook, reused = store.enqueue(
        "KV cache",
        30,
        fingerprint="same",
        channel="agent",
        agent_key_id="k1",
        webhook_url="https://hook-d.example.com/cb",
        webhook_secret="secret-d-1234567890",
    )
    assert not reused and not fresh_hook["cached"] and fresh_hook["id"] != first["id"]
