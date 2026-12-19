"""Isolated Agent queue, immutable report files and durable usage accounting.

All limits are opt-in. Logical owner IDs, never bearer tokens, identify tenants.
Daily usage belongs to the submission's UTC date, including attempts recorded
after midnight. Reservations are cumulative observations, not refundable credit.
HTTP handlers must expose only their public response fields from job metadata.
"""

import json
import math
import os
import re
import sqlite3
import stat
import tempfile
import unicodedata
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from time import time
from typing import Any
from uuid import uuid4

from .agent_markdown import build_agent_report_json, render_agent_markdown

DAY = 86400
HOUR = 3600
SERVICE = "agent-research"
SCHEMA_VERSION = 1
SAFE_ERROR_CODES = frozenset(
    {
        "worker_interrupted",
        "worker_timeout",
        "queue_timeout",
        "model_budget_exceeded",
        "model_unavailable",
        "research_failed",
        "invalid_report",
        "artifact_write_failed",
        "execution_failed",
        "internal_error",
    }
)
_ARTIFACTS = ("raw_report.json", "report.json", "report.md")
_SCHEMA = (
    "CREATE TABLE service_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE jobs (
        id TEXT PRIMARY KEY,
        owner_key_id TEXT NOT NULL CHECK(length(owner_key_id)>0),
        channel TEXT NOT NULL DEFAULT 'agent' CHECK(channel='agent'),
        query TEXT NOT NULL, normalized_query TEXT NOT NULL, days INTEGER NOT NULL,
        fingerprint TEXT NOT NULL, cache_version TEXT NOT NULL, model_signature TEXT NOT NULL,
        utc_date TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('queued','running','complete','failed')),
        stage TEXT NOT NULL, stages_json TEXT NOT NULL DEFAULT '[]',
        created_at REAL NOT NULL, updated_at REAL NOT NULL, finished_at REAL,
        cache_expires_at REAL, artifact_dir TEXT, source_commit TEXT, quality_json TEXT,
        error_code TEXT, retryable INTEGER NOT NULL DEFAULT 0 CHECK(retryable IN (0,1)),
        model_attempts_reserved INTEGER NOT NULL CHECK(model_attempts_reserved>0),
        model_attempts_used INTEGER NOT NULL DEFAULT 0
            CHECK(model_attempts_used>=0 AND model_attempts_used<=model_attempts_reserved),
        UNIQUE(id, owner_key_id, channel)
    )""",
    """CREATE TABLE idempotency_keys (
        owner_key_id TEXT NOT NULL, channel TEXT NOT NULL CHECK(channel='agent'),
        idempotency_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
        job_id TEXT NOT NULL, expires_at REAL NOT NULL,
        cached INTEGER NOT NULL CHECK(cached IN (0,1)),
        PRIMARY KEY(owner_key_id, channel, idempotency_key),
        FOREIGN KEY(job_id, owner_key_id, channel)
            REFERENCES jobs(id, owner_key_id, channel) ON DELETE CASCADE
    )""",
    """CREATE TABLE quota_ledger (
        owner_key_id TEXT NOT NULL, utc_date TEXT NOT NULL,
        submissions INTEGER NOT NULL CHECK(submissions>=0),
        model_attempts_reserved INTEGER NOT NULL CHECK(model_attempts_reserved>=0),
        model_attempts_used INTEGER NOT NULL CHECK(model_attempts_used>=0),
        PRIMARY KEY(owner_key_id, utc_date)
    )""",
    # Deliberately independent of jobs: retention cannot reset hourly limits.
    """CREATE TABLE submission_events (
        sequence INTEGER PRIMARY KEY, owner_key_id TEXT NOT NULL, created_at REAL NOT NULL
    )""",
    "CREATE INDEX submission_hour ON submission_events(owner_key_id, created_at)",
    "CREATE INDEX agent_queue ON jobs(channel, status, created_at)",
    """CREATE INDEX agent_cache ON jobs(
        owner_key_id, channel, normalized_query, days, model_signature,
        cache_version, utc_date, status, cache_expires_at
    )""",
)

# Additive, explicitly versioned extension. Base v1 tables/markers stay byte-
# compatible with v1 readers; no private/personal database can be adopted here.
_WEBHOOK_TABLES = {"agent_webhook_schema", "agent_webhook_jobs", "agent_webhook_outbox"}
_WEBHOOK_SCHEMA = (
    "CREATE TABLE agent_webhook_schema(version INTEGER PRIMARY KEY CHECK(version=1))",
    "INSERT INTO agent_webhook_schema VALUES (1)",
    """CREATE TABLE agent_webhook_jobs (
        job_id TEXT NOT NULL, owner_key_id TEXT NOT NULL, channel TEXT NOT NULL DEFAULT 'agent' CHECK(channel='agent'),
        webhook_id TEXT NOT NULL, PRIMARY KEY(job_id,owner_key_id,channel),
        FOREIGN KEY(job_id,owner_key_id,channel) REFERENCES jobs(id,owner_key_id,channel) ON DELETE CASCADE)""",
    """CREATE TABLE agent_webhook_outbox (
        event_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, owner_key_id TEXT NOT NULL,
        channel TEXT NOT NULL DEFAULT 'agent' CHECK(channel='agent'), webhook_id TEXT NOT NULL,
        body BLOB NOT NULL, status TEXT NOT NULL CHECK(status IN ('pending','sending','delivered','failed')),
        attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts BETWEEN 0 AND 4),
        next_attempt_at REAL NOT NULL, lease_until REAL, claim_token TEXT,
        last_error TEXT, delivered_at REAL,
        UNIQUE(job_id,owner_key_id,channel),
        FOREIGN KEY(job_id,owner_key_id,channel) REFERENCES jobs(id,owner_key_id,channel) ON DELETE CASCADE)""",
    "CREATE INDEX agent_webhook_due ON agent_webhook_outbox(status,next_attempt_at,lease_until)",
)


def _migrate_webhooks(connection):
    found = {
        row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    } & _WEBHOOK_TABLES
    if not found:
        for statement in _WEBHOOK_SCHEMA:
            connection.execute(statement)
    elif found != _WEBHOOK_TABLES:
        raise AgentDatabaseError("Not a compatible Agent database")
    if [tuple(row) for row in connection.execute("SELECT version FROM agent_webhook_schema")] != [
        (1,)
    ]:
        raise AgentDatabaseError("Not a compatible Agent database")
    connection.execute(
        "SELECT job_id,owner_key_id,channel,webhook_id FROM agent_webhook_jobs LIMIT 0"
    )
    connection.execute(
        "SELECT event_id,job_id,owner_key_id,channel,webhook_id,body,status,attempts,next_attempt_at,lease_until,claim_token,last_error,delivered_at FROM agent_webhook_outbox LIMIT 0"
    )


class AgentDatabaseError(RuntimeError):
    """The database is not a compatible, isolated Agent database."""


class AgentJobNotFound(LookupError):
    def __init__(self):
        super().__init__("Agent job not found")


class AgentJobConflict(ValueError):
    """The requested operation is incompatible with the job's state."""


class AgentIdempotencyConflict(AgentJobConflict):
    pass


class AgentReportNotReady(AgentJobConflict):
    pass


class AgentQuotaExceeded(RuntimeError):
    def __init__(self, limit: str, retry_after: float):
        super().__init__("Agent quota exceeded")
        self.limit = limit
        self.retry_after = max(1, math.ceil(retry_after))


class AgentCapacityExceeded(RuntimeError):
    retry_after = 30

    def __init__(self):
        super().__init__("Agent queue is full")


@dataclass(frozen=True)
class AgentSubmission:
    job: dict[str, Any]
    cached: bool = False
    idempotent_replay: bool = False


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False)


def _positive_int(value, name):
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer")


def _owner(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value):
        raise ValueError("Invalid logical owner_key_id")
    return value


def _request(query, days, cache_version, model_signature):
    if not isinstance(query, str):
        raise ValueError("Invalid Agent query")
    query = " ".join(query.split())
    # Match query.normalize_query without importing the research/model pipeline.
    phrase = " ".join(
        re.findall(r"[^\W_]+(?:\+\+|#(?=\s|$))?", unicodedata.normalize("NFKC", query))
    )
    if not 2 <= len(query) <= 120 or len(phrase) < 2:
        raise ValueError("Invalid Agent query")
    if type(days) is not int or not 7 <= days <= 365:
        raise ValueError("Agent days must be between 7 and 365")
    if any(
        not isinstance(value, str) or not value.strip()
        for value in (cache_version, model_signature)
    ):
        raise ValueError("Agent cache version and model signature are required")
    normalized = query.casefold()
    fingerprint = sha256(
        _json([normalized, days, cache_version, model_signature]).encode("utf-8")
    ).hexdigest()
    return query, normalized, fingerprint


def _metadata(row):
    return {
        "id": row["id"],
        "ownerKeyId": row["owner_key_id"],
        "channel": row["channel"],
        "query": row["query"],
        "normalizedQuery": row["normalized_query"],
        "days": row["days"],
        "fingerprint": row["fingerprint"],
        "cacheVersion": row["cache_version"],
        "modelSignature": row["model_signature"],
        "utcDate": row["utc_date"],
        "status": row["status"],
        "stage": row["stage"],
        "stageHistory": json.loads(row["stages_json"]),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "finishedAt": row["finished_at"],
        "sourceCommit": row["source_commit"],
        "quality": json.loads(row["quality_json"]) if row["quality_json"] is not None else None,
        "errorCode": row["error_code"],
        "retryable": bool(row["retryable"]),
        "modelAttemptsReserved": row["model_attempts_reserved"],
        "modelAttemptsUsed": row["model_attempts_used"],
    }


def _remove_artifacts(directory):
    for name in _ARTIFACTS:
        (directory / name).unlink(missing_ok=True)
    directory.rmdir()


def _atomic_write(path, data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".tmp-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _private_file_stat(path, *, is_directory=False):
    info = path.lstat()
    if (
        path.is_symlink()
        or stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or not (stat.S_ISDIR if is_directory else stat.S_ISREG)(info.st_mode)
    ):
        raise ValueError("Invalid Agent private file")
    return info


def _check_private_file_stat(actual, expected, *, is_directory=False):
    if (
        not (stat.S_ISDIR if is_directory else stat.S_ISREG)(actual.st_mode)
        or getattr(actual, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino)
    ):
        raise ValueError("Invalid Agent private file")


def _read_private_file(path, *, directory, limit=None):
    """Read a regular file under a private root without following links.

    POSIX directory descriptors pin each checked parent through the read.
    Windows also rejects junctions and rechecks directory identities after
    opening; private service directories remain an OS-permission boundary.
    """
    root = Path(os.path.abspath(directory))
    path = Path(path)
    if ".." in path.parts:
        raise ValueError("Invalid Agent private file")
    path = Path(os.path.abspath(path))
    try:
        relative = path.relative_to(root)
        resolved_relative = path.resolve(strict=True).relative_to(root.resolve(strict=True))
    except ValueError:
        raise ValueError("Invalid Agent private file") from None
    if not relative.parts or not resolved_relative.parts:
        raise ValueError("Invalid Agent private file")
    parents = [root]
    for part in relative.parts[:-1]:
        parents.append(parents[-1] / part)
    directories = [(parent, _private_file_stat(parent, is_directory=True)) for parent in parents]
    expected = _private_file_stat(path)
    with ExitStack() as opened:
        directory_fd = None
        if os.name == "posix":
            for parent, info in directories:
                directory_fd = os.open(
                    parent if directory_fd is None else parent.name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=directory_fd,
                )
                opened.callback(os.close, directory_fd)
                _check_private_file_stat(os.fstat(directory_fd), info, is_directory=True)
        descriptor = os.open(
            path if directory_fd is None else path.name,
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0),
            dir_fd=directory_fd,
        )
        opened.callback(os.close, descriptor)
        _check_private_file_stat(os.fstat(descriptor), expected)
        for parent, info in directories:
            _check_private_file_stat(
                _private_file_stat(parent, is_directory=True), info, is_directory=True
            )
        _check_private_file_stat(_private_file_stat(path), expected)
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            return stream.read() if limit is None else stream.read(limit + 1)


class AgentResearchStore:
    def __init__(
        self,
        data_dir,
        *,
        db_path=None,
        max_queued=None,
        max_active_per_key=None,
        max_per_hour_per_key=None,
        max_per_day_per_key=None,
        max_global_per_day=None,
        model_attempts_per_job=10,
        cache_seconds=HOUR,
        idempotency_seconds=DAY,
        retention_days=7,
        clock=time,
    ):
        for name, value in (
            ("max_queued", max_queued),
            ("max_active_per_key", max_active_per_key),
            ("max_per_hour_per_key", max_per_hour_per_key),
            ("max_per_day_per_key", max_per_day_per_key),
            ("max_global_per_day", max_global_per_day),
        ):
            if value is not None:
                _positive_int(value, name)
            setattr(self, name, value)
        _positive_int(model_attempts_per_job, "model_attempts_per_job")
        _positive_int(retention_days, "retention_days")
        if not math.isfinite(cache_seconds) or cache_seconds < 0:
            raise ValueError("Invalid Agent cache lifetime")
        if not math.isfinite(idempotency_seconds) or idempotency_seconds < DAY:
            raise ValueError("Agent idempotency lifetime must be at least 24 hours")
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = (
            Path(db_path) if db_path is not None else self.data_dir / "agent_research.sqlite3"
        )
        self.artifacts_dir = self.data_dir / "agent-reports"
        self.model_attempts_per_job = model_attempts_per_job
        self.cache_seconds = cache_seconds
        self.idempotency_seconds = idempotency_seconds
        self.retention_days = retention_days
        self.clock = clock
        # Only this exclusive creation authorizes initialization. An existing
        # empty/unmarked file is NOT permission to adopt somebody else's DB.
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            fresh = False
        else:
            os.close(descriptor)
            fresh = True
        try:
            with self._transaction() as connection:
                if fresh:
                    for statement in _SCHEMA:
                        connection.execute(statement)
                    connection.executemany(
                        "INSERT INTO service_metadata(key, value) VALUES (?, ?)",
                        (("service", SERVICE), ("schema_version", str(SCHEMA_VERSION))),
                    )
                    connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                else:
                    markers = dict(connection.execute("SELECT key, value FROM service_metadata"))
                    if (
                        markers.get("service") != SERVICE
                        or markers.get("schema_version") != str(SCHEMA_VERSION)
                        or connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION
                    ):
                        raise AgentDatabaseError("Not a compatible Agent database")
                    # Fail closed on an incomplete schema instead of repairing it.
                    for table in ("jobs", "idempotency_keys", "quota_ledger", "submission_events"):
                        connection.execute(f"SELECT * FROM {table} LIMIT 0")
                _migrate_webhooks(connection)
            with self._connection() as connection:
                if connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                    raise AgentDatabaseError("Agent database requires WAL mode")
        except sqlite3.DatabaseError:
            raise AgentDatabaseError("Not a compatible Agent database") from None
        self.artifacts_dir.mkdir(exist_ok=True)

    @contextmanager
    def _connection(self):
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self):
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def _now(self):
        now = self.clock()
        if not math.isfinite(now):
            raise ValueError("Invalid Agent clock")
        return now

    @staticmethod
    def _job(connection, job_id, owner_key_id):
        row = connection.execute(
            "SELECT * FROM jobs WHERE id=? AND owner_key_id=? AND channel='agent'",
            (job_id, _owner(owner_key_id)),
        ).fetchone()
        if row is None:
            raise AgentJobNotFound()
        return row

    def get_job(self, job_id, *, owner_key_id):
        with self._connection() as connection:
            return _metadata(self._job(connection, job_id, owner_key_id))

    def get_usage(self, *, owner_key_id, utc_date):
        """Durable submission-date totals, retained even after job cleanup."""
        _owner(owner_key_id)
        if datetime.strptime(utc_date, "%Y-%m-%d").date().isoformat() != utc_date:
            raise ValueError("Invalid UTC date")
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM quota_ledger WHERE owner_key_id=? AND utc_date=?",
                (owner_key_id, utc_date),
            ).fetchone()
        return {
            "ownerKeyId": owner_key_id,
            "utcDate": utc_date,
            "submissions": row["submissions"] if row else 0,
            "modelAttemptsReserved": row["model_attempts_reserved"] if row else 0,
            "modelAttemptsUsed": row["model_attempts_used"] if row else 0,
        }

    def _check_limits(self, connection, owner_key_id, now, utc_date):
        if self.max_queued is not None:
            queued = connection.execute(
                "SELECT count(*) FROM jobs WHERE status='queued' AND channel='agent'"
            ).fetchone()[0]
            if queued >= self.max_queued:
                raise AgentCapacityExceeded()
        if self.max_active_per_key is not None:
            active = connection.execute(
                """SELECT count(*) FROM jobs WHERE owner_key_id=? AND channel='agent'
                    AND status IN ('queued','running')""",
                (owner_key_id,),
            ).fetchone()[0]
            if active >= self.max_active_per_key:
                raise AgentQuotaExceeded("max_active_per_key", 30)
        if self.max_per_hour_per_key is not None:
            events = connection.execute(
                """SELECT created_at FROM submission_events WHERE owner_key_id=?
                    AND created_at>? ORDER BY created_at""",
                (owner_key_id, now - HOUR),
            ).fetchall()
            if len(events) >= self.max_per_hour_per_key:
                # Wait until enough events expire even if an operator lowered the limit.
                expiration = events[-self.max_per_hour_per_key][0] + HOUR
                raise AgentQuotaExceeded("max_per_hour_per_key", expiration - now)
        midnight = datetime.fromtimestamp(now, timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        ) + timedelta(days=1)
        for limit, sql, params in (
            (
                "max_per_day_per_key",
                "SELECT coalesce(sum(submissions),0) FROM quota_ledger WHERE owner_key_id=? AND utc_date=?",
                (owner_key_id, utc_date),
            ),
            (
                "max_global_per_day",
                "SELECT coalesce(sum(submissions),0) FROM quota_ledger WHERE utc_date=?",
                (utc_date,),
            ),
        ):
            maximum = getattr(self, limit)
            if maximum is not None and connection.execute(sql, params).fetchone()[0] >= maximum:
                raise AgentQuotaExceeded(limit, midnight.timestamp() - now)

    def submit_job(
        self,
        query,
        days=30,
        *,
        owner_key_id,
        model_signature,
        cache_version="1",
        idempotency_key=None,
        allow_cache=True,
        webhook_id=None,
    ) -> AgentSubmission:
        owner_key_id = _owner(owner_key_id)
        query, normalized, fingerprint = _request(query, days, cache_version, model_signature)
        if webhook_id is not None:
            if not isinstance(webhook_id, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", webhook_id
            ):
                raise ValueError("Invalid registered webhook ID")
            fingerprint = sha256(_json([fingerprint, webhook_id]).encode()).hexdigest()
        if idempotency_key is not None and (
            not isinstance(idempotency_key, str)
            or not 1 <= len(idempotency_key) <= 256
            or not idempotency_key.strip()
            or any(not 32 <= ord(char) < 127 for char in idempotency_key)
        ):
            raise ValueError("Invalid Agent idempotency key")
        if type(allow_cache) is not bool:
            raise ValueError("allow_cache must be a boolean")
        with self._transaction() as connection:
            now = self._now()  # Read after acquiring the write lock, including at UTC midnight.
            utc_date = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
            if idempotency_key is not None:
                previous = connection.execute(
                    """SELECT * FROM idempotency_keys WHERE owner_key_id=? AND channel='agent'
                        AND idempotency_key=? AND expires_at>?""",
                    (owner_key_id, idempotency_key, now),
                ).fetchone()
                if previous is not None:
                    if previous["fingerprint"] != fingerprint:
                        raise AgentIdempotencyConflict(
                            "Agent idempotency key conflicts with request"
                        )
                    return AgentSubmission(
                        _metadata(self._job(connection, previous["job_id"], owner_key_id)),
                        cached=bool(previous["cached"]),
                        idempotent_replay=True,
                    )
            cached = None
            if allow_cache and self.cache_seconds > 0:
                candidate = connection.execute(
                    """SELECT id FROM jobs WHERE owner_key_id=? AND channel='agent'
                        AND normalized_query=? AND days=? AND model_signature=? AND cache_version=?
                        AND utc_date=? AND status='complete' AND cache_expires_at>? AND fingerprint=?
                        ORDER BY finished_at DESC, rowid DESC LIMIT 1""",
                    (
                        owner_key_id,
                        normalized,
                        days,
                        model_signature,
                        cache_version,
                        utc_date,
                        now,
                        fingerprint,
                    ),
                ).fetchone()
                if candidate is not None:
                    cached = self._job(connection, candidate["id"], owner_key_id)
            if cached is None:
                self._check_limits(connection, owner_key_id, now, utc_date)
                job_id = str(uuid4())
                connection.execute(
                    """INSERT INTO jobs (
                        id, owner_key_id, query, normalized_query, days, fingerprint,
                        cache_version, model_signature, utc_date, status, stage,
                        created_at, updated_at, model_attempts_reserved
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 'queued', ?, ?, ?)""",
                    (
                        job_id,
                        owner_key_id,
                        query,
                        normalized,
                        days,
                        fingerprint,
                        cache_version,
                        model_signature,
                        utc_date,
                        now,
                        now,
                        self.model_attempts_per_job,
                    ),
                )
                connection.execute(
                    "INSERT INTO submission_events(owner_key_id, created_at) VALUES (?, ?)",
                    (owner_key_id, now),
                )
                if webhook_id is not None:
                    connection.execute(
                        "INSERT INTO agent_webhook_jobs(job_id,owner_key_id,webhook_id) VALUES (?,?,?)",
                        (job_id, owner_key_id, webhook_id),
                    )
                connection.execute(
                    """INSERT INTO quota_ledger VALUES (?, ?, 1, ?, 0)
                        ON CONFLICT(owner_key_id, utc_date) DO UPDATE SET
                        submissions=submissions+1,
                        model_attempts_reserved=model_attempts_reserved+excluded.model_attempts_reserved""",
                    (owner_key_id, utc_date, self.model_attempts_per_job),
                )
            else:
                job_id = cached["id"]
            if idempotency_key is not None:
                connection.execute(
                    """INSERT INTO idempotency_keys VALUES (?, 'agent', ?, ?, ?, ?, ?)
                        ON CONFLICT(owner_key_id, channel, idempotency_key) DO UPDATE SET
                        fingerprint=excluded.fingerprint, job_id=excluded.job_id,
                        expires_at=excluded.expires_at, cached=excluded.cached""",
                    (
                        owner_key_id,
                        idempotency_key,
                        fingerprint,
                        job_id,
                        now + self.idempotency_seconds,
                        int(cached is not None),
                    ),
                )
            return AgentSubmission(
                _metadata(self._job(connection, job_id, owner_key_id)), cached=cached is not None
            )

    def claim_next(self, *, owner_key_id=None):
        """Executor-only FIFO claim; optionally restrict to a logical owner."""
        with self._transaction() as connection:
            clause = " AND owner_key_id=?" if owner_key_id is not None else ""
            candidate = connection.execute(
                "SELECT id, owner_key_id FROM jobs WHERE status='queued' AND channel='agent'"
                + clause
                + " ORDER BY created_at, rowid LIMIT 1",
                (_owner(owner_key_id),) if owner_key_id is not None else (),
            ).fetchone()
            if candidate is None:
                return None
            connection.execute(
                """UPDATE jobs SET status='running', stage='running', stages_json='["running"]',
                    updated_at=? WHERE id=? AND owner_key_id=? AND channel='agent' AND status='queued'""",
                (self._now(), candidate["id"], candidate["owner_key_id"]),
            )
            return _metadata(self._job(connection, candidate["id"], candidate["owner_key_id"]))

    @staticmethod
    def _require_running(row):
        if row["status"] != "running":
            raise AgentJobConflict("Agent job is not running")

    def update_stage(self, job_id, stage, *, owner_key_id):
        if not isinstance(stage, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", stage):
            raise ValueError("Invalid Agent stage")
        with self._transaction() as connection:
            row = self._job(connection, job_id, owner_key_id)
            self._require_running(row)
            stages = json.loads(row["stages_json"])
            if not stages or stages[-1] != stage:
                stages.append(stage)
            connection.execute(
                """UPDATE jobs SET stage=?, stages_json=?, updated_at=?
                    WHERE id=? AND owner_key_id=? AND channel='agent' AND status='running'""",
                (stage, _json(stages), self._now(), job_id, owner_key_id),
            )
            return _metadata(self._job(connection, job_id, owner_key_id))

    @staticmethod
    def _record_attempts(connection, row, attempts):
        if (
            type(attempts) is not int
            or not row["model_attempts_used"] <= attempts <= row["model_attempts_reserved"]
        ):
            raise ValueError("Invalid cumulative Agent model attempt count")
        connection.execute(
            """UPDATE quota_ledger SET model_attempts_used=model_attempts_used+?
                WHERE owner_key_id=? AND utc_date=?""",
            (attempts - row["model_attempts_used"], row["owner_key_id"], row["utc_date"]),
        )
        connection.execute(
            """UPDATE jobs SET model_attempts_used=?
                WHERE id=? AND owner_key_id=? AND channel='agent' AND status='running'""",
            (attempts, row["id"], row["owner_key_id"]),
        )

    def record_model_attempts(self, job_id, *, owner_key_id, model_attempts_used):
        """Persist a cumulative count before dispatching each model attempt."""
        with self._transaction() as connection:
            row = self._job(connection, job_id, owner_key_id)
            self._require_running(row)
            self._record_attempts(connection, row, model_attempts_used)
            return _metadata(self._job(connection, job_id, owner_key_id))

    def complete_job(
        self,
        job_id,
        raw_report: Mapping[str, Any],
        *,
        owner_key_id,
        source_commit,
        model_attempts_used,
    ):
        directory = None
        try:
            with self._transaction() as connection:
                row = self._job(connection, job_id, owner_key_id)
                self._require_running(row)
                if not isinstance(source_commit, str) or not source_commit.strip():
                    raise ValueError("Agent source commit is required")
                raw_report = deepcopy(dict(raw_report))
                canonical = build_agent_report_json(
                    raw_report, job_id=job_id, source_commit=source_commit
                )
                markdown = render_agent_markdown(
                    raw_report,
                    job_id=job_id,
                    source_commit=source_commit,
                    report_json_url=f"/api/agent/research/jobs/{job_id}/report.json",
                )
                self._record_attempts(connection, row, model_attempts_used)
                # A unique unpublished generation keeps failed transactions from
                # deleting a later concurrent completion's immutable artifacts.
                directory = Path(tempfile.mkdtemp(prefix=job_id + "-", dir=self.artifacts_dir))
                for name, content in zip(
                    _ARTIFACTS, (_json(dict(raw_report)), _json(canonical), markdown)
                ):
                    _atomic_write(directory / name, content.encode("utf-8"))
                now = self._now()
                connection.execute(
                    """UPDATE jobs SET status='complete', stage='complete', finished_at=?, updated_at=?,
                        cache_expires_at=?, artifact_dir=?, source_commit=?, quality_json=?
                        WHERE id=? AND owner_key_id=? AND channel='agent' AND status='running'""",
                    (
                        now,
                        now,
                        now + self.cache_seconds,
                        directory.name,
                        source_commit,
                        _json(raw_report.get("quality")),
                        job_id,
                        owner_key_id,
                    ),
                )
                result = _metadata(self._job(connection, job_id, owner_key_id))
                self._enqueue_webhook(connection, self._job(connection, job_id, owner_key_id))
            return result
        except BaseException:
            if directory is not None:
                _remove_artifacts(directory)
            raise

    def fail_job(self, job_id, *, owner_key_id, error_code, retryable, model_attempts_used):
        if not isinstance(error_code, str) or error_code not in SAFE_ERROR_CODES:
            raise ValueError("Invalid Agent error code")
        if type(retryable) is not bool:
            raise ValueError("Agent retryable must be a boolean")
        with self._transaction() as connection:
            row = self._job(connection, job_id, owner_key_id)
            self._require_running(row)
            self._record_attempts(connection, row, model_attempts_used)
            now = self._now()
            connection.execute(
                """UPDATE jobs SET status='failed', stage='failed', finished_at=?, updated_at=?,
                    error_code=?, retryable=?
                    WHERE id=? AND owner_key_id=? AND channel='agent' AND status='running'""",
                (now, now, error_code, int(retryable), job_id, owner_key_id),
            )
            self._enqueue_webhook(connection, self._job(connection, job_id, owner_key_id))
            return _metadata(self._job(connection, job_id, owner_key_id))

    def recover_orphaned_running(self, *, paid_execution=False):
        """Startup-only; never requeue or refund reservations of interrupted work."""
        # Explicit paid startup also covers a missing/unavailable wallet. The
        # persisted machine-wallet path conservatively covers direct recovery
        # and a restart with budget mode disabled. Never open or modify it here.
        retryable = not (paid_execution or os.path.lexists(self.data_dir / "agent_wallet.sqlite3"))
        with self._transaction() as connection:
            now = self._now()
            interrupted = connection.execute(
                "SELECT id,owner_key_id FROM jobs WHERE status='running' AND channel='agent'"
            ).fetchall()
            count = connection.execute(
                """UPDATE jobs SET status='failed', stage='failed', finished_at=?, updated_at=?,
                    error_code='worker_interrupted', retryable=?
                    WHERE status='running' AND channel='agent'""",
                (now, now, int(retryable)),
            ).rowcount
            for row in interrupted:
                self._enqueue_webhook(
                    connection, self._job(connection, row["id"], row["owner_key_id"])
                )
            return count

    @staticmethod
    def _enqueue_webhook(connection, job):
        endpoint = connection.execute(
            "SELECT webhook_id FROM agent_webhook_jobs WHERE job_id=? AND owner_key_id=? AND channel='agent'",
            (job["id"], job["owner_key_id"]),
        ).fetchone()
        if endpoint is None:
            return
        event_id = str(uuid4())
        prefix = f"/api/agent/research/jobs/{job['id']}"
        body = json.dumps(
            {
                "service": SERVICE,
                "owner": job["owner_key_id"],
                "eventId": event_id,
                "jobId": job["id"],
                "status": job["status"],
                "finishedAt": datetime.fromtimestamp(job["finished_at"], timezone.utc)
                .isoformat()
                .replace("+00:00", "Z"),
                "reports": {"markdown": prefix + "/report.md", "json": prefix + "/report.json"}
                if job["status"] == "complete"
                else {},
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        connection.execute(
            """INSERT INTO agent_webhook_outbox(event_id,job_id,owner_key_id,webhook_id,body,status,next_attempt_at)
            VALUES (?,?,?,?,?,'pending',?)""",
            (event_id, job["id"], job["owner_key_id"], endpoint[0], body, job["finished_at"]),
        )

    def webhook_delivery(self, job_id, *, owner_key_id):
        with self._connection() as connection:
            self._job(connection, job_id, owner_key_id)
            row = connection.execute(
                """SELECT b.webhook_id,o.event_id,o.status,o.attempts,o.last_error,o.delivered_at
                FROM agent_webhook_jobs b LEFT JOIN agent_webhook_outbox o
                USING(job_id,owner_key_id,channel) WHERE b.job_id=? AND b.owner_key_id=? AND b.channel='agent'""",
                (job_id, owner_key_id),
            ).fetchone()
            if row is None:
                return None
            return {
                "webhookId": row["webhook_id"],
                "eventId": row["event_id"],
                "status": row["status"] or "waiting",
                "attempts": row["attempts"] or 0,
                "lastError": row["last_error"],
                "deliveredAt": row["delivered_at"],
            }

    def claim_webhook(self, *, lease_seconds=30):
        if (
            type(lease_seconds) not in (int, float)
            or not math.isfinite(lease_seconds)
            or not 10 <= lease_seconds <= 120
        ):
            raise ValueError("Invalid webhook lease")
        with self._transaction() as connection:
            now = self._now()
            connection.execute(
                """UPDATE agent_webhook_outbox SET status='failed',last_error='attempts_exhausted',claim_token=NULL,lease_until=NULL
                WHERE status='sending' AND lease_until<=? AND attempts>=4""",
                (now,),
            )
            row = connection.execute(
                """SELECT * FROM agent_webhook_outbox WHERE attempts<4 AND
                ((status='pending' AND next_attempt_at<=?) OR (status='sending' AND lease_until<=?))
                ORDER BY next_attempt_at,rowid LIMIT 1""",
                (now, now),
            ).fetchone()
            if row is None:
                return None
            token = uuid4().hex
            connection.execute(
                "UPDATE agent_webhook_outbox SET status='sending',attempts=attempts+1,lease_until=?,claim_token=? WHERE event_id=?",
                (now + lease_seconds, token, row["event_id"]),
            )
            return dict(
                connection.execute(
                    "SELECT * FROM agent_webhook_outbox WHERE event_id=?", (row["event_id"],)
                ).fetchone()
            )

    def finish_webhook(self, event_id, claim_token, *, error=None, permanent=False):
        errors = {
            "blocked_destination",
            "not_registered",
            "http_error",
            "timeout",
            "network_error",
            "redirect_blocked",
            "response_too_large",
            "interrupted",
        }
        if error is not None and error not in errors:
            raise ValueError("Invalid webhook delivery result")
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT attempts FROM agent_webhook_outbox WHERE event_id=? AND claim_token=? AND status='sending'",
                (event_id, claim_token),
            ).fetchone()
            if row is None:
                return False
            now = self._now()
            status = (
                "delivered"
                if error is None
                else "failed"
                if permanent or row[0] >= 4
                else "pending"
            )
            connection.execute(
                """UPDATE agent_webhook_outbox SET status=?,last_error=?,delivered_at=?,next_attempt_at=?,claim_token=NULL,lease_until=NULL
                WHERE event_id=? AND claim_token=?""",
                (
                    status,
                    error,
                    now if error is None else None,
                    now + min(30, 2 ** row[0]),
                    event_id,
                    claim_token,
                ),
            )
            return True

    def read_report_artifact(self, job_id, *, owner_key_id, fmt) -> bytes:
        if not isinstance(fmt, str) or fmt not in {"md", "json"}:
            raise ValueError("Invalid Agent report format")
        # Keep cleanup from deleting a file between the ownership check and read.
        with self._transaction() as connection:
            row = self._job(connection, job_id, owner_key_id)
            if row["status"] != "complete":
                raise AgentReportNotReady("Agent report is not ready")
            try:
                if not isinstance(row["artifact_dir"], str):
                    raise ValueError
                return _read_private_file(
                    self.artifacts_dir / row["artifact_dir"] / f"report.{fmt}",
                    directory=self.artifacts_dir,
                )
            except (OSError, ValueError, RuntimeError):
                raise AgentReportNotReady("Agent report is not ready") from None

    def cleanup_expired_jobs(self, *, retention_days=None):
        """Remove expired terminal jobs; retain all usage and live idempotency bindings.

        Files are deleted before rows, so filesystem failures leave a retryable
        cleanup record. Crash-left unpublished generations are swept after the
        same retention interval; active jobs' generations are always preserved.
        """
        days = self.retention_days if retention_days is None else retention_days
        _positive_int(days, "retention_days")
        with self._transaction() as connection:
            now = self._now()
            cutoff = now - days * DAY
            expired = connection.execute(
                """SELECT id, owner_key_id, artifact_dir FROM jobs WHERE channel='agent'
                    AND status IN ('complete','failed') AND finished_at<=?
                    AND NOT EXISTS (SELECT 1 FROM agent_webhook_outbox o WHERE o.job_id=jobs.id AND o.owner_key_id=jobs.owner_key_id AND o.status IN ('pending','sending'))
                    AND NOT EXISTS (SELECT 1 FROM idempotency_keys k WHERE k.job_id=jobs.id
                        AND k.owner_key_id=jobs.owner_key_id AND k.channel='agent' AND k.expires_at>?)""",
                (cutoff, now),
            ).fetchall()
            for row in expired:
                if row["artifact_dir"] is not None:
                    directory = self.artifacts_dir / row["artifact_dir"]
                    if directory.exists():
                        _remove_artifacts(directory)
                connection.execute(
                    "DELETE FROM jobs WHERE id=? AND owner_key_id=? AND channel='agent'",
                    (row["id"], row["owner_key_id"]),
                )
            live = {
                row[0]
                for row in connection.execute(
                    "SELECT artifact_dir FROM jobs WHERE channel='agent' AND artifact_dir IS NOT NULL"
                )
            }
            active = {
                row[0]
                for row in connection.execute(
                    "SELECT id FROM jobs WHERE channel='agent' AND status IN ('queued','running')"
                )
            }
            for directory in self.artifacts_dir.iterdir():
                if (
                    directory.is_dir()
                    and not directory.is_symlink()
                    and directory.name not in live
                    and directory.name[:36] not in active
                    and directory.stat().st_mtime <= cutoff
                ):
                    # Only sweep this module's generated UUID-prefixed directories.
                    if re.fullmatch(r"[0-9a-f-]{36}-.+", directory.name):
                        for temporary in directory.glob(".tmp-*"):
                            temporary.unlink()
                        _remove_artifacts(directory)
            return len(expired)
