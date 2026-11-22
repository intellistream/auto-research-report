"""Exercise durable queue transitions and reuse without upstream services."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest

from sage_vllm_daily.topics.storage import (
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
