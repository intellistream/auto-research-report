import json
import multiprocessing
import os
import sqlite3
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime, timezone

import pytest

from sage_vllm_daily.topics import agent_storage
from sage_vllm_daily.topics.agent_markdown import build_agent_report_json, render_agent_markdown
from sage_vllm_daily.topics.agent_storage import (
    DAY,
    HOUR,
    AgentCapacityExceeded,
    AgentDatabaseError,
    AgentIdempotencyConflict,
    AgentJobConflict,
    AgentJobNotFound,
    AgentQuotaExceeded,
    AgentReportNotReady,
    AgentResearchStore,
)


@pytest.fixture
def clock():
    return [datetime(2026, 12, 7, 12, tzinfo=timezone.utc).timestamp()]


@pytest.fixture
def store(tmp_path, clock):
    return AgentResearchStore(tmp_path, clock=lambda: clock[0])


def submit(store, query="RSI quality", *, owner="team-a", **kwargs):
    options = {"owner_key_id": owner, "model_signature": "offline-model-v1", **kwargs}
    return store.submit_job(query, **options)


def report():
    return {
        "title": "研究质量与 RSI",
        "generation": {"capturedAt": "2026-12-07T12:00:00Z"},
        "quality": {
            "status": "limited",
            "bodyProduced": True,
            "reasonCodes": ["abstract_only"],
            "missingRequirements": ["independent_review"],
            "futureQualityField": {"observed": [True, None]},
        },
        "abstract": "Saved evidence [source:paper-1]",
        "papers": [{"id": "paper-1", "title": "A paper"}],
        "references": [{"id": "paper-1", "url": "https://example.org/paper"}],
        "evidenceReadings": [{"sourceId": "paper-1", "readDepth": "abstract_only"}],
        "unknownFutureField": {"text": "``` quoted \\" + "\ud800", "nested": [1, 2, None]},
    }


def finish(store, *, owner="team-a", payload=None, attempts=2):
    job = store.claim_next(owner_key_id=owner)
    assert job is not None
    return store.complete_job(
        job["id"],
        report() if payload is None else payload,
        owner_key_id=owner,
        source_commit="s1-commit",
        model_attempts_used=attempts,
    )


def usage(store, owner="team-a", date="2026-12-07"):
    return store.get_usage(owner_key_id=owner, utc_date=date)


def fail(store, job_id, *, owner="team-a", attempts=0):
    return store.fail_job(
        job_id,
        owner_key_id=owner,
        error_code="research_failed",
        retryable=True,
        model_attempts_used=attempts,
    )


def _process_submission(arguments):
    directory, now, index = arguments
    store = AgentResearchStore(directory, clock=lambda: now, max_global_per_day=3)
    try:
        submit(store, query=f"Process request {index}", owner=f"team-{index}")
    except AgentQuotaExceeded:
        return False
    return True


def test_initialization_is_isolated_wal_foreign_keys_and_restartable(tmp_path, clock):
    human = tmp_path / "research.sqlite3"
    with sqlite3.connect(human) as connection:
        connection.execute("CREATE TABLE human_jobs(id TEXT)")
    original = human.read_bytes()
    store = AgentResearchStore(tmp_path, clock=lambda: clock[0])
    assert store.path == tmp_path / "agent_research.sqlite3"
    with store._connection() as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert dict(connection.execute("SELECT key, value FROM service_metadata")) == {
            "service": "agent-research",
            "schema_version": "1",
        }
    job = submit(store).job
    restarted = AgentResearchStore(tmp_path, clock=lambda: clock[0])
    assert restarted.get_job(job["id"], owner_key_id="team-a") == job
    assert human.read_bytes() == original


@pytest.mark.parametrize(
    "kind",
    [
        "empty",
        "human",
        "corrupt",
        "unmarked",
        "wrong_service",
        "wrong_schema",
        "wrong_pragma",
        "incomplete",
    ],
)
def test_existing_non_agent_database_fails_closed_without_writing(tmp_path, kind):
    path = tmp_path / "research.sqlite3"
    if kind == "corrupt":
        path.write_bytes(b"This is not SQLite")
    elif kind == "empty":
        path.touch()
    elif kind in {"wrong_service", "wrong_schema", "wrong_pragma", "incomplete"}:
        agent = AgentResearchStore(tmp_path)
        path = agent.path
        with sqlite3.connect(path) as connection:
            if kind == "wrong_service":
                connection.execute("UPDATE service_metadata SET value='human' WHERE key='service'")
            elif kind == "wrong_schema":
                connection.execute(
                    "UPDATE service_metadata SET value='2' WHERE key='schema_version'"
                )
            elif kind == "wrong_pragma":
                connection.execute("PRAGMA user_version=2")
            else:
                connection.execute("DROP TABLE submission_events")
    else:
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE jobs(id TEXT, private_data TEXT)")
            connection.execute("INSERT INTO jobs VALUES ('private-id', 'keep me')")
            if kind == "human":
                connection.execute(
                    "CREATE TABLE service_metadata(key TEXT PRIMARY KEY, value TEXT)"
                )
                connection.execute("INSERT INTO service_metadata VALUES ('audience', 'internal')")
    original = path.read_bytes()
    with pytest.raises(AgentDatabaseError, match="compatible Agent"):
        AgentResearchStore(tmp_path, db_path=path)
    assert path.read_bytes() == original


def test_schema_creation_rolls_back_all_ddl_and_version(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_storage, "_SCHEMA", (*agent_storage._SCHEMA, "INVALID SQL"))
    with pytest.raises(AgentDatabaseError):
        AgentResearchStore(tmp_path)
    with sqlite3.connect(tmp_path / "agent_research.sqlite3") as connection:
        assert connection.execute("SELECT name FROM sqlite_master").fetchall() == []
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
    assert not (tmp_path / "agent-reports").exists()
    with pytest.raises(AgentDatabaseError):
        AgentResearchStore(tmp_path)  # An empty, existing DB cannot be adopted.


def test_tenant_isolation_covers_details_writes_artifacts_cache_and_idempotency(store):
    first = submit(store, idempotency_key="same-key").job
    for fmt in ("md", "json"):
        with pytest.raises(AgentReportNotReady):
            store.read_report_artifact(first["id"], owner_key_id="team-a", fmt=fmt)
        errors = []
        for job_id in (first["id"], "does-not-exist"):
            with pytest.raises(AgentJobNotFound) as error:
                store.read_report_artifact(job_id, owner_key_id="team-b", fmt=fmt)
            errors.append(str(error.value))
        assert errors[0] == errors[1] == "Agent job not found"
    with pytest.raises(AgentJobNotFound):
        store.get_job(first["id"], owner_key_id="team-b")
    assert store.claim_next(owner_key_id="team-b") is None
    store.claim_next(owner_key_id="team-a")
    for operation in (
        lambda: store.update_stage(first["id"], "searching", owner_key_id="team-b"),
        lambda: store.record_model_attempts(
            first["id"], owner_key_id="team-b", model_attempts_used=1
        ),
        lambda: fail(store, first["id"], owner="team-b"),
        lambda: store.complete_job(
            first["id"],
            report(),
            owner_key_id="team-b",
            source_commit="commit",
            model_attempts_used=1,
        ),
    ):
        with pytest.raises(AgentJobNotFound):
            operation()
    store.complete_job(
        first["id"], report(), owner_key_id="team-a", source_commit="commit", model_attempts_used=1
    )
    for fmt in ("md", "json"):
        with pytest.raises(AgentJobNotFound):
            store.read_report_artifact(first["id"], owner_key_id="team-b", fmt=fmt)
    other = submit(store, owner="team-b", idempotency_key="same-key")
    assert other.job["id"] != first["id"]
    assert not other.cached and not other.idempotent_replay
    assert other.job["channel"] == "agent" and other.job["ownerKeyId"] == "team-b"
    assert usage(store)["submissions"] == usage(store, "team-b")["submissions"] == 1
    with store._connection() as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE jobs SET channel='human' WHERE id=?", (first["id"],))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO idempotency_keys VALUES (?, 'agent', ?, ?, ?, ?, 0)",
                ("team-b", "foreign", "fingerprint", first["id"], 9999999999),
            )


def test_idempotency_normalizes_request_and_does_not_increment_usage(store, clock):
    first = submit(store, query="  RSI   QUALITY ", idempotency_key="request-1")
    repeated = submit(store, query="rsi quality", idempotency_key="request-1")
    assert repeated.job == first.job and repeated.idempotent_replay and not repeated.cached
    assert usage(store)["submissions"] == 1
    clock[0] += DAY - 1
    assert submit(store, idempotency_key="request-1").idempotent_replay
    assert usage(store)["modelAttemptsReserved"] == 10


@pytest.mark.parametrize(
    "changed",
    [
        {"query": "other query"},
        {"days": 31},
        {"model_signature": "other-model"},
        {"cache_version": "new-version"},
    ],
)
def test_idempotency_conflicts_on_each_fingerprint_field(store, changed):
    submit(store, idempotency_key="request")
    with pytest.raises(AgentIdempotencyConflict, match="conflicts"):
        submit(store, idempotency_key="request", **changed)
    assert usage(store)["submissions"] == 1


def test_expired_idempotency_can_be_rebound_after_24_hours(store, clock):
    first = submit(store, idempotency_key="request").job
    clock[0] += DAY
    replacement = submit(store, query="other query", idempotency_key="request")
    assert replacement.job["id"] != first["id"] and not replacement.idempotent_replay
    assert usage(store, date="2026-12-08")["submissions"] == 1


def test_longer_idempotency_retention_is_respected(tmp_path, clock):
    store = AgentResearchStore(tmp_path, clock=lambda: clock[0], idempotency_seconds=2 * DAY)
    submit(store, idempotency_key="request")
    clock[0] += DAY + 1
    with pytest.raises(AgentIdempotencyConflict):
        submit(store, query="other query", idempotency_key="request")


def test_idempotency_is_atomic_across_independent_connections(tmp_path, clock):
    AgentResearchStore(tmp_path)

    def request(_):
        store = AgentResearchStore(tmp_path, clock=lambda: clock[0])
        return submit(store, idempotency_key="one-request")

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(request, range(16)))
    assert len({result.job["id"] for result in results}) == 1
    assert sum(not result.idempotent_replay for result in results) == 1
    store = AgentResearchStore(tmp_path, clock=lambda: clock[0])
    assert usage(store)["submissions"] == 1
    assert usage(store)["modelAttemptsReserved"] == 10


def test_cache_and_cached_idempotency_reuse_report_without_new_accounting(store):
    first = submit(store, idempotency_key="original").job
    completed = finish(store)
    cached = submit(store, idempotency_key="cache-request")
    assert cached.cached and not cached.idempotent_replay and cached.job == completed
    assert cached.job["id"] == first["id"]
    repeated = submit(store, idempotency_key="cache-request", allow_cache=False)
    assert repeated.cached and repeated.idempotent_replay
    assert usage(store)["submissions"] == 1
    assert usage(store)["modelAttemptsReserved"] == 10
    assert usage(store)["modelAttemptsUsed"] == 2
    assert store.claim_next() is None


@pytest.mark.parametrize(
    "changed",
    [
        {"query": "other query"},
        {"days": 31},
        {"model_signature": "other"},
        {"cache_version": "new"},
        {"owner": "team-b"},
        {"allow_cache": False},
    ],
)
def test_cache_partition_and_opt_out(store, changed):
    first = submit(store).job
    finish(store)
    fresh = submit(store, **changed)
    assert not fresh.cached and fresh.job["id"] != first["id"]


def test_cache_expiry_and_utc_date_boundary(store, clock):
    first = submit(store).job
    finish(store)
    clock[0] += HOUR - 1
    assert submit(store).cached
    clock[0] += 1
    assert not submit(store).cached
    clock[0] = datetime(2026, 12, 7, 23, 59, 59, tzinfo=timezone.utc).timestamp()
    submit(store, query="near midnight")
    finish(store)  # Finish the older queue item first.
    midnight_job = finish(store)
    assert submit(store, query="near midnight").job["id"] == midnight_job["id"]
    clock[0] += 1
    after_midnight = submit(store, query="near midnight")
    assert not after_midnight.cached and after_midnight.job["id"] != first["id"]


def test_only_complete_jobs_are_cached_and_pending_requests_are_not_deduplicated(store):
    first = submit(store).job
    second = submit(store).job
    assert first["id"] != second["id"]
    store.claim_next()
    fail(store, first["id"])
    third = submit(store)
    assert not third.cached and third.job["id"] not in {first["id"], second["id"]}


def test_default_limits_are_all_disabled_but_usage_always_accumulates(store):
    assert all(
        getattr(store, limit) is None
        for limit in (
            "max_queued",
            "max_active_per_key",
            "max_per_hour_per_key",
            "max_per_day_per_key",
            "max_global_per_day",
        )
    )
    results = [submit(store, query=f"RSI trial {index}") for index in range(32)]
    assert len({result.job["id"] for result in results}) == 32
    assert all(result.job["status"] == "queued" for result in results)
    assert usage(store) == {
        "ownerKeyId": "team-a",
        "utcDate": "2026-12-07",
        "submissions": 32,
        "modelAttemptsReserved": 320,
        "modelAttemptsUsed": 0,
    }


@pytest.mark.parametrize(
    "limit",
    [
        "max_queued",
        "max_active_per_key",
        "max_per_hour_per_key",
        "max_per_day_per_key",
        "max_global_per_day",
    ],
)
def test_each_opt_in_limit_is_atomic_and_survives_restart_and_rotation(tmp_path, clock, limit):
    AgentResearchStore(tmp_path)

    def request(index):
        # Each connection represents a restarted process or rotated secret.
        store = AgentResearchStore(tmp_path, clock=lambda: clock[0], **{limit: 3})
        try:
            return submit(store, query=f"unique research {index}")
        except (AgentQuotaExceeded, AgentCapacityExceeded) as error:
            return error

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(request, range(16)))
    accepted = [result for result in results if not isinstance(result, Exception)]
    rejected = [result for result in results if isinstance(result, Exception)]
    assert len(accepted) == 3 and len(rejected) == 13
    expected = AgentCapacityExceeded if limit == "max_queued" else AgentQuotaExceeded
    assert all(isinstance(error, expected) and error.retry_after > 0 for error in rejected)
    restarted = AgentResearchStore(tmp_path, clock=lambda: clock[0], **{limit: 3})
    with pytest.raises(expected):
        submit(restarted, query="new bearer same logical owner")
    assert usage(restarted)["submissions"] == 3
    assert usage(restarted)["modelAttemptsReserved"] == 30


def test_daily_and_global_limits_reset_at_utc_midnight_and_hourly_does_not(tmp_path, clock):
    clock[0] = datetime(2026, 12, 7, 23, 59, 50, tzinfo=timezone.utc).timestamp()
    store = AgentResearchStore(
        tmp_path,
        clock=lambda: clock[0],
        max_per_day_per_key=1,
        max_global_per_day=2,
        max_per_hour_per_key=1,
    )
    submit(store)
    submit(store, owner="team-b")
    with pytest.raises(AgentQuotaExceeded) as global_limit:
        submit(store, owner="team-c")
    assert global_limit.value.limit == "max_global_per_day" and global_limit.value.retry_after == 10
    clock[0] += 10
    with pytest.raises(AgentQuotaExceeded) as hourly_limit:
        submit(store)
    assert hourly_limit.value.limit == "max_per_hour_per_key"
    assert hourly_limit.value.retry_after == HOUR - 10
    assert submit(store, owner="team-c").job["utcDate"] == "2026-12-08"
    assert usage(store)["submissions"] == 1
    assert usage(store, date="2026-12-08")["submissions"] == 0
    clock[0] += HOUR - 10
    assert submit(store).job["utcDate"] == "2026-12-08"


def test_daily_retry_after_and_rotation_share_logical_owner_budget(tmp_path, clock):
    store = AgentResearchStore(tmp_path, clock=lambda: clock[0], max_per_day_per_key=1)
    submit(store)
    # Bearer values never enter storage; a replacement secret resolves to the same ID.
    rotated = AgentResearchStore(tmp_path, clock=lambda: clock[0], max_per_day_per_key=1)
    with pytest.raises(AgentQuotaExceeded) as error:
        submit(rotated, query="rotated secret request")
    assert error.value.limit == "max_per_day_per_key" and error.value.retry_after == 12 * HOUR
    assert submit(rotated, owner="different-logical-owner").job["status"] == "queued"
    clock[0] += 12 * HOUR
    assert submit(rotated).job["status"] == "queued"


def test_global_daily_budget_is_shared_across_different_keys(tmp_path, clock):
    store = AgentResearchStore(tmp_path, clock=lambda: clock[0], max_global_per_day=3)

    def request(index):
        try:
            return submit(store, owner=f"team-{index}")
        except AgentQuotaExceeded as error:
            return error

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(request, range(16)))
    assert sum(not isinstance(result, Exception) for result in results) == 3
    assert sum(isinstance(result, AgentQuotaExceeded) for result in results) == 13


def test_quota_is_atomic_between_real_processes_and_persists_after_they_exit(tmp_path, clock):
    AgentResearchStore(tmp_path)
    with ProcessPoolExecutor(
        max_workers=4, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        accepted = list(pool.map(_process_submission, [(tmp_path, clock[0], i) for i in range(12)]))
    assert sum(accepted) == 3
    restarted = AgentResearchStore(tmp_path, clock=lambda: clock[0], max_global_per_day=3)
    with pytest.raises(AgentQuotaExceeded):
        submit(restarted, owner="new-logical-owner")
    assert sum(usage(restarted, f"team-{i}")["submissions"] for i in range(12)) == 3


@pytest.mark.parametrize(
    "limit", ["max_per_hour_per_key", "max_per_day_per_key", "max_global_per_day"]
)
def test_deleting_jobs_cannot_reset_persistent_quotas(tmp_path, clock, limit):
    store = AgentResearchStore(tmp_path, clock=lambda: clock[0], **{limit: 1})
    submit(store)
    finish(store)
    with store._connection() as connection:
        connection.execute("DELETE FROM jobs")
    restarted = AgentResearchStore(tmp_path, clock=lambda: clock[0], **{limit: 1})
    with pytest.raises(AgentQuotaExceeded):
        submit(restarted)
    assert usage(restarted)["submissions"] == 1
    assert usage(restarted)["modelAttemptsUsed"] == 2


def test_replays_and_cache_are_available_even_when_queue_and_daily_budget_are_full(tmp_path, clock):
    store = AgentResearchStore(tmp_path, clock=lambda: clock[0], max_queued=1, max_global_per_day=1)
    first = submit(store, idempotency_key="request")
    assert submit(store, idempotency_key="request").idempotent_replay
    with pytest.raises(AgentCapacityExceeded):
        submit(store, query="other research")
    finish(store)
    assert submit(store).cached
    assert usage(store)["submissions"] == 1
    assert first.job["status"] == "queued"


def test_active_limit_frees_after_terminal_but_hourly_does_not(tmp_path, clock):
    store = AgentResearchStore(
        tmp_path, clock=lambda: clock[0], max_active_per_key=1, max_per_hour_per_key=1
    )
    first = submit(store).job
    store.claim_next()
    with pytest.raises(AgentQuotaExceeded) as active:
        submit(store, query="other research")
    assert active.value.limit == "max_active_per_key"
    fail(store, first["id"], attempts=1)
    with pytest.raises(AgentQuotaExceeded) as hourly:
        submit(store, query="other research")
    assert hourly.value.limit == "max_per_hour_per_key"
    clock[0] += HOUR
    assert submit(store, query="other research").job["status"] == "queued"


def test_failed_submission_rolls_back_job_idempotency_events_and_ledger(store):
    with sqlite3.connect(store.path) as connection:
        connection.execute("""CREATE TRIGGER reject_usage BEFORE INSERT ON quota_ledger
            BEGIN SELECT RAISE(ABORT, 'usage rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="usage rollback"):
        submit(store, idempotency_key="request")
    with store._connection() as connection:
        for table in ("jobs", "idempotency_keys", "submission_events", "quota_ledger"):
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_fifo_claim_is_exclusive_across_connections_and_preserves_creation_time(store, clock):
    first = submit(store).job
    second = submit(store, query="second research").job
    clock[0] += 10
    assert store.claim_next()["id"] == first["id"]
    with ThreadPoolExecutor(max_workers=4) as executor:
        claims = list(executor.map(lambda _: store.claim_next(), range(8)))
    assert [job["id"] for job in claims if job] == [second["id"]]
    running = store.get_job(first["id"], owner_key_id="team-a")
    assert running["createdAt"] == first["createdAt"] and running["updatedAt"] == clock[0]


def test_lifecycle_produces_s1_artifacts_without_losing_unknown_fields(store):
    first = submit(store).job
    store.claim_next()
    for stage in ("searching", "searching", "reviewing", "supplementing_1", "reviewing"):
        current = store.update_stage(first["id"], stage, owner_key_id="team-a")
    assert current["stageHistory"] == [
        "running",
        "searching",
        "reviewing",
        "supplementing_1",
        "reviewing",
    ]
    store.record_model_attempts(first["id"], owner_key_id="team-a", model_attempts_used=1)
    payload = report()
    completed = store.complete_job(
        first["id"],
        payload,
        owner_key_id="team-a",
        source_commit="saved-commit",
        model_attempts_used=3,
    )
    md = store.read_report_artifact(first["id"], owner_key_id="team-a", fmt="md")
    canonical = store.read_report_artifact(first["id"], owner_key_id="team-a", fmt="json")
    assert completed["status"] == "complete" and completed["quality"] == payload["quality"]
    assert completed["modelAttemptsUsed"] == 3 and completed["sourceCommit"] == "saved-commit"
    assert json.loads(canonical) == build_agent_report_json(
        payload, job_id=first["id"], source_commit="saved-commit"
    )
    assert md == render_agent_markdown(
        payload,
        job_id=first["id"],
        source_commit="saved-commit",
        report_json_url=f"/api/agent/research/jobs/{first['id']}/report.json",
    ).encode("utf-8")
    assert "abstract_only" in md.decode("utf-8") and payload == report()
    directories = list(store.artifacts_dir.iterdir())
    assert len(directories) == 1
    assert sorted(path.name for path in directories[0].iterdir()) == [
        "raw_report.json",
        "report.json",
        "report.md",
    ]
    assert json.loads((directories[0] / "raw_report.json").read_bytes()) == payload
    assert usage(store)["modelAttemptsUsed"] == 3


def test_conflicting_metadata_in_report_remains_lossless(store):
    first = submit(store).job
    payload = report() | {"jobId": "original", "report": {"unknown": 1}, "sourceCommit": "original"}
    finish(store, payload=payload)
    canonical = json.loads(
        store.read_report_artifact(first["id"], owner_key_id="team-a", fmt="json")
    )
    assert canonical["report"] == payload and canonical["jobId"] == first["id"]


@pytest.mark.parametrize("failure", ["replace", "render", "database"])
def test_completion_failure_rolls_back_files_metadata_and_attempts(store, monkeypatch, failure):
    first = submit(store).job
    store.claim_next()
    if failure == "replace":
        original_replace = os.replace
        calls = []

        def broken_replace(source, destination):
            calls.append(destination)
            if len(calls) == 2:
                raise OSError("injected file failure")
            return original_replace(source, destination)

        monkeypatch.setattr(agent_storage.os, "replace", broken_replace)
        expected = OSError
    elif failure == "render":

        def broken_render(*args, **kwargs):
            raise ValueError("injected rendering failure")

        monkeypatch.setattr(agent_storage, "render_agent_markdown", broken_render)
        expected = ValueError
    else:
        with sqlite3.connect(store.path) as connection:
            connection.execute("""CREATE TRIGGER reject_completion BEFORE UPDATE ON jobs
                WHEN NEW.status='complete' BEGIN SELECT RAISE(ABORT, 'completion rollback'); END""")
        expected = sqlite3.IntegrityError
    with pytest.raises(expected):
        store.complete_job(
            first["id"],
            report(),
            owner_key_id="team-a",
            source_commit="commit",
            model_attempts_used=4,
        )
    current = store.get_job(first["id"], owner_key_id="team-a")
    assert current["status"] == "running" and current["modelAttemptsUsed"] == 0
    assert current["quality"] is None and current["finishedAt"] is None
    assert usage(store)["modelAttemptsUsed"] == 0
    assert list(store.artifacts_dir.iterdir()) == []
    monkeypatch.undo()
    if failure == "database":
        with sqlite3.connect(store.path) as connection:
            connection.execute("DROP TRIGGER reject_completion")
    store.complete_job(
        first["id"], report(), owner_key_id="team-a", source_commit="commit", model_attempts_used=2
    )
    assert usage(store)["modelAttemptsUsed"] == 2


@pytest.mark.parametrize("terminal", ["complete", "failed"])
def test_terminal_states_are_immutable_and_not_requeued(store, terminal):
    first = submit(store).job
    for operation in (
        lambda: fail(store, first["id"]),
        lambda: store.update_stage(first["id"], "searching", owner_key_id="team-a"),
        lambda: store.complete_job(
            first["id"], report(), owner_key_id="team-a", source_commit="c", model_attempts_used=1
        ),
    ):
        with pytest.raises(AgentJobConflict):
            operation()  # queued cannot skip running
    store.claim_next()
    if terminal == "complete":
        store.complete_job(
            first["id"], report(), owner_key_id="team-a", source_commit="c", model_attempts_used=2
        )
    else:
        fail(store, first["id"], attempts=2)
    original = store.get_job(first["id"], owner_key_id="team-a")
    original_files = {
        path: path.read_bytes() for path in store.artifacts_dir.rglob("*") if path.is_file()
    }
    for operation in (
        lambda: fail(store, first["id"], attempts=3),
        lambda: store.update_stage(first["id"], "searching", owner_key_id="team-a"),
        lambda: store.record_model_attempts(
            first["id"], owner_key_id="team-a", model_attempts_used=3
        ),
        lambda: store.complete_job(
            first["id"], report(), owner_key_id="team-a", source_commit="new", model_attempts_used=3
        ),
    ):
        with pytest.raises(AgentJobConflict):
            operation()
    assert store.get_job(first["id"], owner_key_id="team-a") == original
    assert {path: path.read_bytes() for path in original_files} == original_files
    assert usage(store)["modelAttemptsUsed"] == 2 and store.claim_next() is None
    if terminal == "failed":
        with pytest.raises(AgentReportNotReady):
            store.read_report_artifact(first["id"], owner_key_id="team-a", fmt="json")


def test_concurrent_opposite_terminal_writers_commit_exactly_once(store):
    first = submit(store).job
    store.claim_next()

    def finish_or_fail(index):
        try:
            if index % 2:
                return fail(store, first["id"], attempts=2)
            return store.complete_job(
                first["id"],
                report(),
                owner_key_id="team-a",
                source_commit="commit",
                model_attempts_used=2,
            )
        except AgentJobConflict:
            return None

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(finish_or_fail, range(16)))
    assert sum(result is not None for result in results) == 1
    assert usage(store)["modelAttemptsUsed"] == 2


def test_recovery_marks_running_failed_once_and_never_retries_or_refunds(tmp_path, clock):
    store = AgentResearchStore(tmp_path, clock=lambda: clock[0])
    completed = submit(store).job
    finish(store)
    running = submit(store, query="interrupted research").job
    store.claim_next()
    store.record_model_attempts(running["id"], owner_key_id="team-a", model_attempts_used=3)
    queued = submit(store, query="pending research").job
    clock[0] += DAY
    restarted = AgentResearchStore(tmp_path, clock=lambda: clock[0])
    assert restarted.get_job(running["id"], owner_key_id="team-a")["status"] == "running"
    assert restarted.recover_orphaned_running() == 1
    failed = restarted.get_job(running["id"], owner_key_id="team-a")
    assert failed["status"] == "failed" and failed["retryable"]
    assert failed["errorCode"] == "worker_interrupted" and failed["modelAttemptsUsed"] == 3
    assert restarted.recover_orphaned_running() == 0
    assert restarted.claim_next()["id"] == queued["id"]
    assert restarted.claim_next() is None
    assert restarted.get_job(completed["id"], owner_key_id="team-a")["status"] == "complete"
    assert usage(restarted)["modelAttemptsReserved"] == 30
    assert usage(restarted)["modelAttemptsUsed"] == 5
    assert usage(restarted, date="2026-12-08")["modelAttemptsUsed"] == 0


def test_model_accounting_is_monotonic_cumulative_and_charged_to_submission_date(store, clock):
    first = submit(store).job
    store.claim_next()
    clock[0] += DAY
    for count in (1, 1, 3):
        store.record_model_attempts(first["id"], owner_key_id="team-a", model_attempts_used=count)
    for invalid in (-1, 2, 11, True, 3.0):
        with pytest.raises(ValueError, match="count"):
            store.record_model_attempts(
                first["id"], owner_key_id="team-a", model_attempts_used=invalid
            )
    fail(store, first["id"], attempts=4)
    assert usage(store)["modelAttemptsUsed"] == 4
    assert usage(store)["modelAttemptsReserved"] == 10
    assert usage(store, date="2026-12-08")["modelAttemptsUsed"] == 0


def test_failure_error_codes_are_closed_and_cannot_save_raw_errors_or_secrets(store):
    first = submit(store).job
    store.claim_next()
    for unsafe in ("Traceback: secret query", "Bearer secret", "unknown", "", None):
        with pytest.raises(ValueError, match="error code"):
            store.fail_job(
                first["id"],
                owner_key_id="team-a",
                error_code=unsafe,
                retryable=True,
                model_attempts_used=1,
            )
    failed = fail(store, first["id"], attempts=1)
    assert failed["errorCode"] == "research_failed" and "error" not in failed
    assert not list(store.artifacts_dir.iterdir())


def test_cleanup_deletes_only_expired_terminal_jobs_and_files_and_keeps_accounting(store, clock):
    completed = submit(store, idempotency_key="finished").job
    finish(store)
    failed = submit(store, query="failed research").job
    store.claim_next()
    fail(store, failed["id"])
    running = submit(store, query="active research").job
    store.claim_next()
    queued = submit(store, query="pending research").job
    assert store.cleanup_expired_jobs() == 0
    clock[0] += 7 * DAY
    assert store.cleanup_expired_jobs() == 2
    assert store.cleanup_expired_jobs() == 0
    for job in (completed, failed):
        with pytest.raises(AgentJobNotFound):
            store.get_job(job["id"], owner_key_id="team-a")
    assert store.get_job(running["id"], owner_key_id="team-a")["status"] == "running"
    assert store.get_job(queued["id"], owner_key_id="team-a")["status"] == "queued"
    assert list(store.artifacts_dir.iterdir()) == []
    assert usage(store)["submissions"] == 4 and usage(store)["modelAttemptsReserved"] == 40
    with store._connection() as connection:
        assert connection.execute("SELECT count(*) FROM submission_events").fetchone()[0] == 4
        assert connection.execute("SELECT count(*) FROM idempotency_keys").fetchone()[0] == 0


def test_cleanup_keeps_jobs_bound_to_live_idempotency_key(tmp_path, clock):
    store = AgentResearchStore(tmp_path, clock=lambda: clock[0], idempotency_seconds=3 * DAY)
    first = submit(store, idempotency_key="keep").job
    finish(store)
    clock[0] += 2 * DAY
    assert store.cleanup_expired_jobs(retention_days=1) == 0
    assert submit(store, idempotency_key="keep").job["id"] == first["id"]
    clock[0] += DAY
    assert store.cleanup_expired_jobs(retention_days=1) == 1


def test_cleanup_sweeps_old_unpublished_generations_but_preserves_active_and_unknown_dirs(
    store, clock
):
    active = submit(store).job
    store.claim_next()
    active_dir = store.artifacts_dir / (active["id"] + "-unpublished")
    orphan = store.artifacts_dir / "00000000-0000-0000-0000-000000000000-unpublished"
    unknown = store.artifacts_dir / "operator-files"
    for directory in (active_dir, orphan, unknown):
        directory.mkdir()
        (directory / "raw_report.json").write_text("{}", encoding="utf-8")
        os.utime(directory, (clock[0] - 8 * DAY, clock[0] - 8 * DAY))
    (orphan / ".tmp-crash").write_text("partial", encoding="utf-8")
    os.utime(orphan, (clock[0] - 8 * DAY, clock[0] - 8 * DAY))
    assert store.cleanup_expired_jobs() == 0
    assert active_dir.exists() and unknown.exists() and not orphan.exists()


@pytest.mark.parametrize(
    "option",
    [
        "max_queued",
        "max_active_per_key",
        "max_per_hour_per_key",
        "max_per_day_per_key",
        "max_global_per_day",
        "model_attempts_per_job",
    ],
)
@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_limits_require_explicit_positive_integers(tmp_path, option, value):
    with pytest.raises(ValueError, match="positive integer"):
        AgentResearchStore(tmp_path, **{option: value})
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "options",
    [
        {"idempotency_seconds": DAY - 1},
        {"cache_seconds": -1},
        {"cache_seconds": float("nan")},
        {"retention_days": 0},
    ],
)
def test_invalid_lifetimes_do_not_create_database(tmp_path, options):
    with pytest.raises(ValueError):
        AgentResearchStore(tmp_path, **options)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "options",
    [
        {"query": ""},
        {"query": "a"},
        {"query": "x" * 121},
        {"days": 6},
        {"days": True},
        {"owner": ""},
        {"owner": "../secret"},
        {"idempotency_key": ""},
        {"idempotency_key": "bad\nheader"},
        {"cache_version": ""},
        {"model_signature": ""},
        {"allow_cache": "yes"},
    ],
)
def test_invalid_requests_leave_no_jobs_or_observations(store, options):
    with pytest.raises(ValueError):
        submit(store, **options)
    assert store.claim_next() is None and usage(store)["submissions"] == 0


@pytest.mark.parametrize("query", ["C++", "C#", "ＡＢ", "中文", "a" * 120])
@pytest.mark.parametrize("days", [7, 365])
def test_storage_accepts_existing_query_contract_and_day_boundaries(store, query, days):
    assert submit(store, query=query, days=days).job["days"] == days


@pytest.mark.parametrize("fmt", ["html", "pdf", "../raw_report", "MD", ""])
def test_report_artifact_format_is_a_closed_set(store, fmt):
    with pytest.raises(ValueError, match="format"):
        store.read_report_artifact("any-id", owner_key_id="team-a", fmt=fmt)


@pytest.mark.parametrize("fmt", ["json", "md"])
@pytest.mark.parametrize("traversal", [False, True])
def test_report_artifact_rejects_database_paths_outside_private_root(
    store, tmp_path, fmt, traversal
):
    job = submit(store).job
    finish(store)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / f"report.{fmt}").write_bytes(b"private external contents")
    directory = "../outside" if traversal else str(outside)
    with store._connection() as connection:
        connection.execute("UPDATE jobs SET artifact_dir=? WHERE id=?", (directory, job["id"]))
    with pytest.raises(AgentReportNotReady) as error:
        store.read_report_artifact(job["id"], owner_key_id="team-a", fmt=fmt)
    assert str(error.value) == "Agent report is not ready"
    assert "outside" not in str(error.value)


@pytest.mark.parametrize("fmt", ["json", "md"])
@pytest.mark.parametrize("link_kind", ["file", "directory", "root"])
@pytest.mark.parametrize("outside", [False, True])
def test_report_artifact_rejects_real_symlinks_in_every_path_component(
    store, tmp_path, fmt, link_kind, outside
):
    job = submit(store).job
    finish(store)
    directory = next(store.artifacts_dir.iterdir())
    target = (tmp_path if outside else store.artifacts_dir) / "linked-target"
    if link_kind == "root":
        target = tmp_path / "linked-root"
        store.artifacts_dir.rename(target)
        store.artifacts_dir.symlink_to(target, target_is_directory=True)
    elif link_kind == "directory":
        directory.rename(target)
        directory.symlink_to(target, target_is_directory=True)
    else:
        target.mkdir()
        (target / f"report.{fmt}").write_bytes(b"private linked contents")
        path = directory / f"report.{fmt}"
        path.unlink()
        path.symlink_to(target / f"report.{fmt}")
    with pytest.raises(AgentReportNotReady) as error:
        store.read_report_artifact(job["id"], owner_key_id="team-a", fmt=fmt)
    assert str(error.value) == "Agent report is not ready"


@pytest.mark.parametrize("fmt", ["json", "md"])
def test_report_artifact_rejects_non_regular_files(store, fmt):
    job = submit(store).job
    finish(store)
    path = next(store.artifacts_dir.iterdir()) / f"report.{fmt}"
    path.unlink()
    path.mkdir()
    with pytest.raises(AgentReportNotReady, match="^Agent report is not ready$"):
        store.read_report_artifact(job["id"], owner_key_id="team-a", fmt=fmt)


def test_report_artifact_rejects_traversal_that_resolves_back_inside_root(store):
    job = submit(store).job
    finish(store)
    directory = next(store.artifacts_dir.iterdir())
    with store._connection() as connection:
        connection.execute(
            "UPDATE jobs SET artifact_dir=? WHERE id=?",
            ("../agent-reports/" + directory.name, job["id"]),
        )
    with pytest.raises(AgentReportNotReady, match="^Agent report is not ready$"):
        store.read_report_artifact(job["id"], owner_key_id="team-a", fmt="json")


def test_report_artifact_rejects_junctions_or_directory_links(store, tmp_path):
    job = submit(store).job
    finish(store)
    directory = next(store.artifacts_dir.iterdir())
    target = tmp_path / "junction-target"
    directory.rename(target)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(directory))
        assert not directory.is_symlink()
    else:
        directory.symlink_to(target, target_is_directory=True)
    with pytest.raises(AgentReportNotReady, match="^Agent report is not ready$"):
        store.read_report_artifact(job["id"], owner_key_id="team-a", fmt="json")
