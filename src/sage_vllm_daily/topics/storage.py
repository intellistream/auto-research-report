"""Durable research queue and report artifacts on a local SQLite volume."""

import json
import os
import sqlite3
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from time import time
from uuid import uuid4

ACTIVE = ("queued", "running")
TERMINAL = ("complete", "failed")
HOUR = 3600
PUBLIC_MAX_ACTIVE = 2
PUBLIC_MAX_HOURLY = 10
CHANNELS = ("human", "agent")
MAX_STAGE_HISTORY = 128
DEFAULT_AGENT_MAX_ACTIVE = 2
DEFAULT_AGENT_MAX_HOURLY = 20
DEFAULT_LEASE_SECONDS = 120.0
JOB_COLUMNS_V2 = {
    "channel": "TEXT NOT NULL DEFAULT 'human'",
    "markdown": "TEXT",
    "progress_json": "TEXT",
    "heartbeat_at": "REAL",
    "lease_expires_at": "REAL",
    "owner_id": "TEXT",
    "attempt_id": "TEXT",
    "progress_seq": "INTEGER NOT NULL DEFAULT 0",
    "budget_seconds": "REAL",
    "max_graph_steps": "INTEGER",
    "agent_key_id": "TEXT",
    "webhook_url": "TEXT",
    "webhook_secret": "TEXT",
    "webhook_status": "TEXT",
    "webhook_attempts": "INTEGER NOT NULL DEFAULT 0",
    "webhook_last_error": "TEXT",
    "webhook_delivered_at": "REAL",
}
METADATA_COLUMNS = """
    id, query, days, status, stage, created_at, updated_at, finished_at,
    fingerprint, model_json, cache_version, error, error_code, retryable,
    report_version, synthesis_status, pdf IS NOT NULL AS has_pdf,
    channel, agent_key_id, markdown IS NOT NULL AS has_markdown, progress_json,
    heartbeat_at, attempt_id, progress_seq, budget_seconds, max_graph_steps,
    webhook_url, webhook_status, webhook_attempts, webhook_last_error, webhook_delivered_at,
    json_extract(report_json, '$.generation.capturedAt') AS generated_at,
    json_extract(report_json, '$.review.status') AS review_status,
    json_extract(report_json, '$.paperReview.status') AS paper_review_status,
    json_extract(report_json, '$.researchSynthesis.status') AS synthesis_review_status,
    json_extract(report_json, '$.deliveryGate.passed') AS delivery_gate_passed,
    (SELECT json_group_array(stage) FROM (
        SELECT stage FROM job_stages WHERE job_id=jobs.id ORDER BY sequence
    )) AS stage_history
"""


class JobNotFound(LookupError):
    pass


class JobConflict(ValueError):
    pass


class IdempotencyConflict(JobConflict):
    pass


class JobCapacity(RuntimeError):
    retry_after = 30


class JobRateLimited(RuntimeError):
    def __init__(self, retry_after):
        super().__init__("Research creation rate exceeded")
        self.retry_after = max(1, int(retry_after) + 1)


def _json(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def request_fingerprint(query, days, *, model=None, cache_version="1", now=None, channel="human"):
    """Separate cached requests across Beijing dates and model/config revisions."""
    if channel not in CHANNELS:
        raise ValueError("Invalid research channel")
    moment = now or datetime.now(timezone.utc)
    if moment.utcoffset() is None:
        raise ValueError("Fingerprint time must include a timezone")
    payload = {
        "query": " ".join(query.split()).casefold(),
        "days": days,
        "day": moment.astimezone(timezone(timedelta(hours=8))).date().isoformat(),
        "model": model,
        "cacheVersion": cache_version,
    }
    if channel != "human":
        payload["channel"] = channel
    return sha256(_json(payload).encode("utf-8")).hexdigest()


def _agent_limit(value, environment, default):
    if value is None:
        value = os.getenv(environment, str(default))
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            value = int(value)
        except ValueError:
            pass
    if type(value) is not int or value < 1:
        raise ValueError("Invalid research storage limits")
    return value


def _scope(channel, agent_key_id):
    clauses, parameters = [], []
    if channel is not None:
        if channel not in CHANNELS:
            raise ValueError("Invalid research channel")
        clauses.append("channel=?")
        parameters.append(channel)
    if channel == "agent" or agent_key_id is not None:
        clauses.append("agent_key_id IS ?")
        parameters.append(agent_key_id)
    return "".join(f" AND {clause}" for clause in clauses), parameters


def _metadata(row):
    generated_at = row["generated_at"]
    if generated_at is None and row["status"] == "complete":
        generated_at = (
            datetime.fromtimestamp(row["finished_at"], timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
    review_status = row["review_status"]
    paper_review_status = row["paper_review_status"]
    synthesis_review_status = row["synthesis_review_status"]
    delivery_gate_passed = (
        None if row["delivery_gate_passed"] is None else bool(row["delivery_gate_passed"])
    )
    needs_review = (
        paper_review_status not in (None, "approved")
        or synthesis_review_status not in (None, "approved")
        or delivery_gate_passed is False
    )
    if review_status == "approved" and needs_review:
        review_status = "needs_review"
    elif review_status is None and any(
        value is not None
        for value in (paper_review_status, synthesis_review_status, delivery_gate_passed)
    ):
        if needs_review:
            review_status = "needs_review"
        elif delivery_gate_passed is True or synthesis_review_status == "approved":
            review_status = "approved"
    return {
        "id": row["id"],
        "query": row["query"],
        "days": row["days"],
        "status": row["status"],
        "stage": row["stage"],
        "stageHistory": json.loads(row["stage_history"]),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "finishedAt": row["finished_at"],
        "generatedAt": generated_at,
        "fingerprint": row["fingerprint"],
        "model": json.loads(row["model_json"]),
        "cacheVersion": row["cache_version"],
        "error": row["error"],
        "errorCode": row["error_code"],
        "retryable": bool(row["retryable"]),
        "reportVersion": row["report_version"],
        "synthesisStatus": row["synthesis_status"],
        "reviewStatus": review_status,
        "prReviewStatus": row["review_status"],
        "paperReviewStatus": paper_review_status,
        "synthesisReviewStatus": synthesis_review_status,
        "deliveryGatePassed": delivery_gate_passed,
        "hasPdf": bool(row["has_pdf"]),
        "channel": row["channel"],
        "hasMarkdown": bool(row["has_markdown"]),
        "heartbeatAt": row["heartbeat_at"],
        "attemptId": row["attempt_id"],
        "budgetSeconds": row["budget_seconds"],
        "maxGraphSteps": row["max_graph_steps"],
        "progress": json.loads(row["progress_json"]) if row["progress_json"] else None,
        "webhook": {
            "configured": True,
            "status": row["webhook_status"],
            "attempts": row["webhook_attempts"],
            "lastError": row["webhook_last_error"],
            "deliveredAt": row["webhook_delivered_at"],
        }
        if row["webhook_url"]
        else None,
        "cached": False,
    }


class ResearchStore:
    def __init__(
        self,
        data_dir,
        *,
        retention_seconds=30 * 86400,
        max_retained=1000,
        max_active=4,
        max_hourly=30,
        cache_seconds=HOUR,
        clock=time,
        audience="internal",
        agent_max_active=None,
        agent_max_hourly=None,
    ):
        if (
            retention_seconds <= 0
            or max_retained < 1
            or max_active < 1
            or max_hourly < 1
            or not 0 <= cache_seconds <= HOUR
        ):
            raise ValueError("Invalid research storage limits")
        if audience not in {"internal", "public"}:
            raise ValueError("Invalid research storage audience")
        self.audience = audience
        self.agent_max_active = _agent_limit(
            agent_max_active, "RESEARCH_AGENT_MAX_ACTIVE", DEFAULT_AGENT_MAX_ACTIVE
        )
        self.agent_max_hourly = _agent_limit(
            agent_max_hourly, "RESEARCH_AGENT_MAX_HOURLY", DEFAULT_AGENT_MAX_HOURLY
        )
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "research.sqlite3"
        existing_database = self.path.exists()
        self.retention_seconds = retention_seconds
        self.max_retained = max_retained
        self.max_active = min(max_active, PUBLIC_MAX_ACTIVE) if audience == "public" else max_active
        self.max_hourly = min(max_hourly, PUBLIC_MAX_HOURLY) if audience == "public" else max_hourly
        self.cache_seconds = 0 if audience == "public" else cache_seconds
        self.agent_cache_seconds = cache_seconds
        self.clock = clock
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            metadata_exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='service_metadata'"
            ).fetchone()
            marker = (
                connection.execute(
                    "SELECT value FROM service_metadata WHERE key='audience'"
                ).fetchone()
                if metadata_exists
                else None
            )
            if marker is not None and marker[0] != audience:
                raise ValueError("Research database belongs to a different audience")
            if audience == "public" and existing_database and marker is None:
                raise ValueError("Public research requires a new, isolated database")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2):
                raise ValueError("Unsupported research database version")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS service_metadata "
                "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            connection.execute(
                "INSERT OR IGNORE INTO service_metadata(key, value) VALUES ('audience', ?)",
                (audience,),
            )
            connection.commit()
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    query TEXT NOT NULL,
                    days INTEGER NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('queued','running','complete','failed')),
                    stage TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    finished_at REAL,
                    fingerprint TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    cache_version TEXT NOT NULL,
                    error TEXT,
                    error_code TEXT,
                    retryable INTEGER NOT NULL DEFAULT 0,
                    report_version TEXT,
                    synthesis_status TEXT,
                    cacheable INTEGER NOT NULL DEFAULT 0,
                    report_json TEXT,
                    html TEXT,
                    pdf BLOB
                );
                CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(status, created_at);
                CREATE INDEX IF NOT EXISTS jobs_cache ON jobs(fingerprint, finished_at);
                CREATE TABLE IF NOT EXISTS job_stages (
                    sequence INTEGER PRIMARY KEY,
                    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                    stage TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS job_stages_history ON job_stages(job_id, sequence);
                CREATE TABLE IF NOT EXISTS request_keys (
                    key TEXT PRIMARY KEY,
                    body TEXT NOT NULL,
                    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS submissions (
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS submissions_time ON submissions(created_at);
            """)
            connection.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(jobs)")}
            for name, definition in JOB_COLUMNS_V2.items():
                if name not in columns:
                    connection.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(submissions)")}
            if "channel" not in columns:
                connection.execute(
                    "ALTER TABLE submissions ADD COLUMN channel TEXT NOT NULL DEFAULT 'human'"
                )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS jobs_channel_status "
                "ON jobs(channel, status, created_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS jobs_agent_owner "
                "ON jobs(channel, agent_key_id, created_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS submissions_channel_time "
                "ON submissions(channel, created_at)"
            )
            connection.execute("PRAGMA user_version=2")
            connection.commit()

    @contextmanager
    def _connection(self, *, write=False):
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                connection.execute("BEGIN IMMEDIATE")
            yield connection
            if write:
                connection.commit()
        except BaseException:
            if write:
                connection.rollback()
            raise
        finally:
            connection.close()

    def _find(self, connection, job_id, *, channel=None, agent_key_id=None):
        scope, parameters = _scope(channel, agent_key_id)
        row = connection.execute(
            f"SELECT {METADATA_COLUMNS} FROM jobs WHERE id=?{scope}",
            (str(job_id), *parameters),
        ).fetchone()
        if row is None:
            raise JobNotFound("Research job does not exist")
        return row

    def _prune(self, connection, now):
        expired = connection.execute(
            "DELETE FROM jobs WHERE status IN ('complete','failed') AND finished_at<=?",
            (now - self.retention_seconds,),
        ).rowcount
        excess = max(
            0, connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] - self.max_retained
        )
        deleted = connection.execute(
            """DELETE FROM jobs WHERE id IN (
                SELECT id FROM jobs WHERE status IN ('complete','failed')
                ORDER BY finished_at, rowid LIMIT ?
            )""",
            (excess,),
        ).rowcount
        connection.execute("DELETE FROM submissions WHERE created_at<=?", (now - HOUR,))
        return expired + deleted

    def prune(self):
        with self._connection(write=True) as connection:
            return self._prune(connection, self.clock())

    def enqueue(
        self,
        query,
        days,
        *,
        fingerprint,
        idempotency_key=None,
        force_refresh=False,
        model=None,
        cache_version="1",
        channel="human",
        agent_key_id=None,
        webhook_url=None,
        webhook_secret=None,
        budget_seconds=None,
        max_graph_steps=None,
    ):
        if channel not in CHANNELS:
            raise ValueError("Invalid research channel")
        if webhook_secret is not None and webhook_url is None:
            raise ValueError("webhook_secret requires webhook_url")
        if (
            not isinstance(query, str)
            or not query.strip()
            or type(days) is not int
            or not 1 <= days <= 365
        ):
            raise ValueError("Invalid research request")
        if not isinstance(fingerprint, str) or not fingerprint:
            raise ValueError("Missing research fingerprint")
        if type(force_refresh) is not bool:
            raise ValueError("Invalid force_refresh flag")
        if idempotency_key is not None and (
            not isinstance(idempotency_key, str)
            or not 1 <= len(idempotency_key) <= 200
            or not idempotency_key.isprintable()
        ):
            raise ValueError("Invalid idempotency key")
        if self.audience == "public" and channel == "human":
            if idempotency_key is not None:
                raise ValueError("Public research does not accept idempotency keys")
            # A query or client-controlled key must never reveal another visitor's job.
            fingerprint = f"public:{uuid4().hex}"
            force_refresh = True
        query = " ".join(query.split())
        body = _json({"query": query, "days": days, "force_refresh": force_refresh})
        if channel == "agent":
            if idempotency_key is not None:
                idempotency_key = f"agent:{agent_key_id or ''}:{idempotency_key}"
            request_body = json.loads(body) | {"channel": channel, "webhook_url": webhook_url}
            if webhook_secret is not None:
                request_body["webhook_secret"] = sha256(webhook_secret.encode("utf-8")).hexdigest()
            body = _json(request_body)
        scope, scope_parameters = _scope(channel, agent_key_id)
        cache_seconds = self.cache_seconds if channel == "human" else self.agent_cache_seconds
        model_json = _json(model)
        now = self.clock()
        with self._connection(write=True) as connection:
            self._prune(connection, now)
            if idempotency_key is not None:
                prior = connection.execute(
                    "SELECT body, job_id FROM request_keys WHERE key=?", (idempotency_key,)
                ).fetchone()
                if prior is not None:
                    if prior["body"] != body:
                        raise IdempotencyConflict("Idempotency key belongs to a different request")
                    return _metadata(
                        self._find(
                            connection, prior["job_id"], channel=channel, agent_key_id=agent_key_id
                        )
                    ), True

            cached = False
            active_webhook_clause = ""
            active_webhook_params = ()
            if channel == "agent" and webhook_url is not None:
                active_webhook_clause = " AND webhook_url=? AND webhook_secret IS ?"
                active_webhook_params = (webhook_url, webhook_secret)
            existing = connection.execute(
                f"""SELECT {METADATA_COLUMNS} FROM jobs
                    WHERE fingerprint=? AND model_json=? AND cache_version=?
                    {scope}{active_webhook_clause} AND status IN ('queued','running')
                    ORDER BY created_at, rowid LIMIT 1""",
                (
                    fingerprint,
                    model_json,
                    cache_version,
                    *scope_parameters,
                    *active_webhook_params,
                ),
            ).fetchone()
            if (
                existing is None
                and not force_refresh
                and cache_seconds
                and not (channel == "agent" and webhook_url is not None)
            ):
                existing = connection.execute(
                    f"""SELECT {METADATA_COLUMNS} FROM jobs WHERE fingerprint=?
                        AND model_json=? AND cache_version=? AND status='complete'
                        AND cacheable=1 AND finished_at>? {scope}
                        ORDER BY finished_at DESC LIMIT 1""",
                    (
                        fingerprint,
                        model_json,
                        cache_version,
                        now - cache_seconds,
                        *scope_parameters,
                    ),
                ).fetchone()
                cached = existing is not None
            reused = existing is not None
            if existing is None:
                active = connection.execute(
                    "SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running') AND channel=?",
                    (channel,),
                ).fetchone()[0]
                max_active = self.max_active if channel == "human" else self.agent_max_active
                max_hourly = self.max_hourly if channel == "human" else self.agent_max_hourly
                if active >= max_active:
                    raise JobCapacity("Research queue is full")
                submissions = connection.execute(
                    "SELECT COUNT(*), MIN(created_at) FROM submissions "
                    "WHERE created_at>? AND channel=?",
                    (now - HOUR, channel),
                ).fetchone()
                if submissions[0] >= max_hourly:
                    raise JobRateLimited(submissions[1] + HOUR - now)
                job_id = str(uuid4())
                connection.execute(
                    """INSERT INTO jobs (
                        id, query, days, status, created_at, updated_at,
                        fingerprint, model_json, cache_version, channel, agent_key_id,
                        webhook_url, webhook_secret, webhook_status, budget_seconds, max_graph_steps
                    ) VALUES (?,?,?,'queued',?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        job_id,
                        query,
                        days,
                        now,
                        now,
                        fingerprint,
                        model_json,
                        cache_version,
                        channel,
                        agent_key_id,
                        webhook_url,
                        webhook_secret,
                        "pending" if webhook_url else None,
                        budget_seconds,
                        max_graph_steps,
                    ),
                )
                connection.execute(
                    "INSERT INTO submissions(created_at, channel) VALUES (?,?)", (now, channel)
                )
                self._prune(connection, now)
                existing = self._find(connection, job_id)
            if idempotency_key is not None:
                connection.execute(
                    "INSERT INTO request_keys(key, body, job_id) VALUES (?,?,?)",
                    (idempotency_key, body, existing["id"]),
                )
            result = _metadata(existing)
            result["cached"] = cached
            return result, reused

    def claim_next(self, *, owner_id=None, lease_seconds=DEFAULT_LEASE_SECONDS):
        with self._connection(write=True) as connection:
            row = connection.execute(
                f"SELECT {METADATA_COLUMNS} FROM jobs WHERE status='queued' "
                "ORDER BY created_at, rowid LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            now = self.clock()
            connection.execute(
                """UPDATE jobs SET status='running', stage='searching', updated_at=?,
                    heartbeat_at=?, lease_expires_at=?, owner_id=?, attempt_id=?, progress_seq=0
                    WHERE id=?""",
                (now, now, now + lease_seconds, owner_id, uuid4().hex, row["id"]),
            )
            return _metadata(self._find(connection, row["id"]))

    def _record_progress(self, connection, row, event, now):
        current = json.loads(row["progress_json"]) if row["progress_json"] else {}
        seq = row["progress_seq"] + 1
        if type(event.get("seq")) is int:
            seq = max(seq, event["seq"])
        current.update(event)
        current.update(seq=seq, heartbeatAt=now)
        updates = {"progress_json": _json(current), "progress_seq": seq}
        if type(event.get("budgetSeconds")) in (int, float):
            updates["budget_seconds"] = event["budgetSeconds"]
        if type(event.get("maxGraphSteps")) is int:
            updates["max_graph_steps"] = event["maxGraphSteps"]
        stage = event.get("stage")
        if isinstance(stage, str) and stage:
            updates["stage"] = stage
            self._append_stage(connection, row, stage)
        connection.execute(
            f"UPDATE jobs SET {', '.join(f'{key}=?' for key in updates)} WHERE id=?",
            (*updates.values(), row["id"]),
        )

    def _append_stage(self, connection, row, stage):
        history = json.loads(row["stage_history"])
        if len(history) < MAX_STAGE_HISTORY and (not history or history[-1] != stage):
            connection.execute(
                "INSERT INTO job_stages (job_id, stage) VALUES (?, ?)", (row["id"], stage)
            )

    def heartbeat(
        self,
        job_id,
        *,
        owner_id=None,
        attempt_id=None,
        lease_seconds=DEFAULT_LEASE_SECONDS,
        event=None,
    ):
        with self._connection(write=True) as connection:
            try:
                row = self._find(connection, job_id)
            except JobNotFound:
                return False
            if row["status"] != "running" or (
                attempt_id is not None and row["attempt_id"] not in (None, attempt_id)
            ):
                return False
            now = self.clock()
            connection.execute(
                """UPDATE jobs SET updated_at=?, heartbeat_at=?, lease_expires_at=?,
                    owner_id=COALESCE(?, owner_id) WHERE id=?""",
                (now, now, now + lease_seconds, owner_id, str(job_id)),
            )
            if isinstance(event, Mapping):
                self._record_progress(connection, row, event, now)
            return True

    def progress(self, job_id, stage, *, event=None):
        if not isinstance(stage, str) or not stage:
            raise ValueError("Missing research stage")
        with self._connection(write=True) as connection:
            row = self._find(connection, job_id)
            if row["status"] != "running":
                raise JobConflict("Research job is not running")
            now = self.clock()
            if isinstance(event, Mapping):
                self._record_progress(connection, row, dict(event) | {"stage": stage}, now)
            else:
                self._append_stage(connection, row, stage)
            connection.execute(
                "UPDATE jobs SET stage=?, updated_at=?, heartbeat_at=? WHERE id=?",
                (stage, now, now, str(job_id)),
            )

    def complete(self, job_id, report, html=None, pdf=None, *, markdown=None):
        with self._connection() as connection:
            row = self._find(connection, job_id)
        if row["channel"] == "agent":
            if (
                not isinstance(report, dict)
                or not isinstance(markdown, str)
                or not markdown.strip()
            ):
                raise ValueError("Research report and Markdown are required")
            if html is not None and not isinstance(html, str):
                raise ValueError("HTML must be text")
            if pdf is not None and not isinstance(pdf, bytes):
                raise ValueError("PDF must be bytes")
        elif (
            not isinstance(report, dict)
            or not isinstance(html, str)
            or not html
            or (pdf is not None and not isinstance(pdf, bytes))
        ):
            raise ValueError("Research report and HTML are required")
        encoded = _json(report)
        sources = report.get("coverage", {}).get("sources", [])
        review = report.get("review")
        pr_coverage = report.get("prCoverage")
        research_synthesis = report.get("researchSynthesis")
        delivery_gate = report.get("deliveryGate")
        cacheable = (
            report.get("synthesisStatus") == "generated"
            and (review is None or review.get("status") == "approved")
            and (research_synthesis is None or research_synthesis.get("status") == "approved")
            and (delivery_gate is None or bool(delivery_gate.get("passed")))
            and (
                report.get("paperReview") is None
                or report["paperReview"].get("status") == "approved"
            )
            and (
                pr_coverage is None
                or (
                    pr_coverage.get("pending") == 0
                    and pr_coverage.get("summarized") == pr_coverage.get("direct")
                )
            )
            and bool(sources)
            and all(source.get("status") in ("complete", "limited") for source in sources)
            and all(
                request.get("status") != "unavailable"
                for source in sources
                for request in source.get("queries", [])
            )
        )
        now = self.clock()
        with self._connection(write=True) as connection:
            row = self._find(connection, job_id)
            if row["status"] != "running":
                raise JobConflict("Research job is not running")
            connection.execute(
                """UPDATE jobs SET status='complete', stage=NULL, updated_at=?, finished_at=?,
                    report_json=?, html=?, pdf=?, report_version=?, synthesis_status=?,
                    cacheable=?, markdown=?, heartbeat_at=?, lease_expires_at=NULL,
                    webhook_secret=CASE WHEN webhook_url IS NULL THEN NULL ELSE webhook_secret END,
                    error=NULL, error_code=NULL, retryable=0 WHERE id=?""",
                (
                    now,
                    now,
                    encoded,
                    html,
                    pdf,
                    report.get("version"),
                    report.get("synthesisStatus"),
                    int(cacheable),
                    markdown,
                    now,
                    str(job_id),
                ),
            )
            self._prune(connection, now)

    def fail(self, job_id, message, *, retryable=False, code=None):
        now = self.clock()
        with self._connection(write=True) as connection:
            row = self._find(connection, job_id)
            if row["status"] not in ACTIVE:
                raise JobConflict("Research job is already finished")
            connection.execute(
                """UPDATE jobs SET status='failed', stage=NULL, updated_at=?, finished_at=?,
                    error=?, error_code=?, retryable=?, lease_expires_at=NULL,
                    webhook_secret=CASE WHEN webhook_url IS NULL THEN NULL ELSE webhook_secret END
                    WHERE id=?""",
                (now, now, message, code, int(retryable), str(job_id)),
            )
            self._prune(connection, now)

    def _scrub_terminal_webhooks(self, connection, reason):
        return connection.execute(
            """UPDATE jobs SET
                webhook_secret=NULL,
                webhook_status=CASE
                    WHEN webhook_url IS NOT NULL
                         AND (webhook_status IS NULL OR webhook_status IN ('pending', 'retrying'))
                    THEN 'failed'
                    ELSE webhook_status
                END,
                webhook_last_error=CASE
                    WHEN webhook_url IS NOT NULL
                         AND (webhook_status IS NULL OR webhook_status IN ('pending', 'retrying'))
                    THEN COALESCE(webhook_last_error, ?)
                    ELSE webhook_last_error
                END
                WHERE status IN ('complete', 'failed')
                  AND (
                      webhook_secret IS NOT NULL
                      OR (
                          webhook_url IS NOT NULL
                          AND (
                              webhook_status IS NULL
                              OR webhook_status IN ('pending', 'retrying')
                          )
                      )
                  )""",
            (reason,),
        ).rowcount

    def scrub_pending_webhooks(self, *, reason="interrupted"):
        with self._connection(write=True) as connection:
            return self._scrub_terminal_webhooks(connection, reason)

    def recover_interrupted(self):
        now = self.clock()
        with self._connection(write=True) as connection:
            count = connection.execute(
                """UPDATE jobs SET status='failed', stage=NULL, updated_at=?, finished_at=?,
                    lease_expires_at=NULL, webhook_secret=NULL,
                    webhook_status=CASE
                        WHEN webhook_url IS NOT NULL
                             AND (
                                 webhook_status IS NULL
                                 OR webhook_status NOT IN ('delivered', 'failed')
                             )
                        THEN 'failed'
                        ELSE webhook_status
                    END,
                    webhook_last_error=CASE
                        WHEN webhook_url IS NOT NULL
                             AND (
                                 webhook_status IS NULL
                                 OR webhook_status NOT IN ('delivered', 'failed')
                             )
                        THEN COALESCE(webhook_last_error, 'interrupted')
                        ELSE webhook_last_error
                    END,
                    error='服务重启中断了调研，请重新提交。', error_code='interrupted', retryable=1
                    WHERE status='running'""",
                (now, now),
            ).rowcount
            self._scrub_terminal_webhooks(connection, "interrupted")
            self._prune(connection, now)
            return count

    def recover_expired_leases(self):
        now = self.clock()
        with self._connection(write=True) as connection:
            count = connection.execute(
                """UPDATE jobs SET status='failed', stage=NULL, updated_at=?, finished_at=?,
                    error='调研任务心跳超时，请重新提交。', error_code='lease_expired', retryable=1,
                    lease_expires_at=NULL, webhook_secret=NULL,
                    webhook_status=CASE
                        WHEN webhook_url IS NOT NULL
                             AND (
                                 webhook_status IS NULL
                                 OR webhook_status NOT IN ('delivered', 'failed')
                             )
                        THEN 'failed'
                        ELSE webhook_status
                    END,
                    webhook_last_error=CASE
                        WHEN webhook_url IS NOT NULL
                             AND (
                                 webhook_status IS NULL
                                 OR webhook_status NOT IN ('delivered', 'failed')
                             )
                        THEN COALESCE(webhook_last_error, 'lease_expired')
                        ELSE webhook_last_error
                    END
                    WHERE status='running' AND lease_expires_at IS NOT NULL
                    AND lease_expires_at<=?""",
                (now, now, now),
            ).rowcount
            connection.execute(
                """UPDATE jobs SET webhook_secret=NULL
                    WHERE status IN ('complete', 'failed')
                      AND webhook_secret IS NOT NULL
                      AND (webhook_url IS NULL OR webhook_status IN ('delivered', 'failed'))"""
            )
            return count

    def get(self, job_id, *, channel=None, agent_key_id=None):
        self.prune()
        with self._connection() as connection:
            return _metadata(
                self._find(connection, job_id, channel=channel, agent_key_id=agent_key_id)
            )

    def list_jobs(self, limit=20, offset=0, *, channel=None, agent_key_id=None):
        if (
            type(limit) is not int
            or not 1 <= limit <= 100
            or type(offset) is not int
            or not 0 <= offset <= 10000
        ):
            raise ValueError("Invalid job page")
        self.prune()
        scope, parameters = _scope(channel, agent_key_id)
        with self._connection() as connection:
            return [
                _metadata(row)
                for row in connection.execute(
                    f"SELECT {METADATA_COLUMNS} FROM jobs WHERE 1=1{scope} "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                    (*parameters, limit, offset),
                )
            ]

    def artifacts(self, job_id, *, channel=None, agent_key_id=None):
        self.prune()
        with self._connection() as connection:
            self._find(connection, job_id, channel=channel, agent_key_id=agent_key_id)
            record = connection.execute(
                "SELECT status, report_json, html, pdf FROM jobs WHERE id=?", (str(job_id),)
            ).fetchone()
            if record is None:
                raise JobNotFound("Research job does not exist")
            if record["status"] != "complete":
                raise JobConflict("Research report is not complete")
            return json.loads(record["report_json"]), record["html"], record["pdf"]

    def agent_artifacts(self, job_id, *, agent_key_id=None):
        self.prune()
        with self._connection() as connection:
            row = self._find(connection, job_id, channel="agent", agent_key_id=agent_key_id)
            if row["status"] != "complete":
                raise JobConflict("Research report is not complete")
            record = connection.execute(
                "SELECT report_json, markdown FROM jobs WHERE id=?", (str(job_id),)
            ).fetchone()
            if record is None:
                raise JobNotFound("Research job does not exist")
            return json.loads(record["report_json"]), record["markdown"]

    def webhook_target(self, job_id):
        with self._connection() as connection:
            row = connection.execute(
                "SELECT webhook_url, webhook_secret, webhook_status, webhook_attempts "
                "FROM jobs WHERE id=?",
                (str(job_id),),
            ).fetchone()
            if row is None or not row["webhook_url"]:
                return None
            return {
                "url": row["webhook_url"],
                "secret": row["webhook_secret"],
                "status": row["webhook_status"],
                "attempts": row["webhook_attempts"],
            }

    def record_webhook_delivery(
        self,
        job_id,
        *,
        status,
        attempts,
        last_error=None,
        delivered_at=None,
        clear_secret=False,
    ):
        with self._connection(write=True) as connection:
            connection.execute(
                """UPDATE jobs SET webhook_status=?, webhook_attempts=?, webhook_last_error=?,
                    webhook_delivered_at=?,
                    webhook_secret=CASE WHEN ? THEN NULL ELSE webhook_secret END WHERE id=?""",
                (status, attempts, last_error, delivered_at, clear_secret, str(job_id)),
            )

    def delete(self, job_id, *, channel=None, agent_key_id=None):
        with self._connection(write=True) as connection:
            row = self._find(connection, job_id, channel=channel, agent_key_id=agent_key_id)
            if row["status"] not in TERMINAL:
                raise JobConflict("Only finished research jobs can be deleted")
            connection.execute("DELETE FROM jobs WHERE id=?", (str(job_id),))

    def healthcheck(self):
        with self._connection() as connection:
            return connection.execute("SELECT 1").fetchone()[0] == 1
