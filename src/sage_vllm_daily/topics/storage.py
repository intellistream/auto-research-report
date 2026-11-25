"""Durable research queue and report artifacts on a local SQLite volume."""

import json
import sqlite3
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
MAX_STAGE_HISTORY = 32
METADATA_COLUMNS = """
    id, query, days, status, stage, created_at, updated_at, finished_at,
    fingerprint, model_json, cache_version, error, error_code, retryable,
    report_version, synthesis_status, pdf IS NOT NULL AS has_pdf,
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


def request_fingerprint(query, days, *, model=None, cache_version="1", now=None):
    """Separate cached requests across Beijing dates and model/config revisions."""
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
    return sha256(_json(payload).encode("utf-8")).hexdigest()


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
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "research.sqlite3"
        existing_database = self.path.exists()
        self.retention_seconds = retention_seconds
        self.max_retained = max_retained
        self.max_active = min(max_active, PUBLIC_MAX_ACTIVE) if audience == "public" else max_active
        self.max_hourly = min(max_hourly, PUBLIC_MAX_HOURLY) if audience == "public" else max_hourly
        self.cache_seconds = 0 if audience == "public" else cache_seconds
        self.clock = clock
        with self._connection() as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError("Unsupported research database version")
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
            connection.execute(
                "CREATE TABLE IF NOT EXISTS service_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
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
                PRAGMA user_version=1;
            """)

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

    def _find(self, connection, job_id):
        row = connection.execute(
            f"SELECT {METADATA_COLUMNS} FROM jobs WHERE id=?", (str(job_id),)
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
    ):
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
        if self.audience == "public":
            if idempotency_key is not None:
                raise ValueError("Public research does not accept idempotency keys")
            # A query or client-controlled key must never reveal another visitor's job.
            fingerprint = f"public:{uuid4().hex}"
            force_refresh = True
        query = " ".join(query.split())
        body = _json({"query": query, "days": days, "force_refresh": force_refresh})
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
                    return _metadata(self._find(connection, prior["job_id"])), True

            cached = False
            existing = connection.execute(
                f"""SELECT {METADATA_COLUMNS} FROM jobs
                    WHERE fingerprint=? AND model_json=? AND cache_version=?
                    AND status IN ('queued','running') ORDER BY created_at, rowid LIMIT 1""",
                (fingerprint, model_json, cache_version),
            ).fetchone()
            if existing is None and not force_refresh and self.cache_seconds:
                existing = connection.execute(
                    f"""SELECT {METADATA_COLUMNS} FROM jobs WHERE fingerprint=?
                        AND model_json=? AND cache_version=? AND status='complete'
                        AND cacheable=1 AND finished_at>? ORDER BY finished_at DESC LIMIT 1""",
                    (fingerprint, model_json, cache_version, now - self.cache_seconds),
                ).fetchone()
                cached = existing is not None
            reused = existing is not None
            if existing is None:
                active = connection.execute(
                    "SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')"
                ).fetchone()[0]
                if active >= self.max_active:
                    raise JobCapacity("Research queue is full")
                submissions = connection.execute(
                    "SELECT COUNT(*), MIN(created_at) FROM submissions WHERE created_at>?",
                    (now - HOUR,),
                ).fetchone()
                if submissions[0] >= self.max_hourly:
                    raise JobRateLimited(submissions[1] + HOUR - now)
                job_id = str(uuid4())
                connection.execute(
                    """INSERT INTO jobs (
                        id, query, days, status, created_at, updated_at,
                        fingerprint, model_json, cache_version
                    ) VALUES (?,?,?,'queued',?,?,?,?,?)""",
                    (job_id, query, days, now, now, fingerprint, model_json, cache_version),
                )
                connection.execute("INSERT INTO submissions(created_at) VALUES (?)", (now,))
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

    def claim_next(self):
        with self._connection(write=True) as connection:
            row = connection.execute(
                f"SELECT {METADATA_COLUMNS} FROM jobs WHERE status='queued' ORDER BY created_at, rowid LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE jobs SET status='running', stage='searching', updated_at=? WHERE id=?",
                (self.clock(), row["id"]),
            )
            return _metadata(self._find(connection, row["id"]))

    def progress(self, job_id, stage):
        if not isinstance(stage, str) or not stage:
            raise ValueError("Missing research stage")
        with self._connection(write=True) as connection:
            row = self._find(connection, job_id)
            if row["status"] != "running":
                raise JobConflict("Research job is not running")
            history = json.loads(row["stage_history"])
            if len(history) < MAX_STAGE_HISTORY and (not history or history[-1] != stage):
                connection.execute(
                    "INSERT INTO job_stages (job_id, stage) VALUES (?, ?)",
                    (str(job_id), stage),
                )
            connection.execute(
                "UPDATE jobs SET stage=?, updated_at=? WHERE id=?",
                (stage, self.clock(), str(job_id)),
            )

    def complete(self, job_id, report, html, pdf=None):
        if not isinstance(report, dict) or not isinstance(html, str) or not html:
            raise ValueError("Research report and HTML are required")
        if pdf is not None and not isinstance(pdf, bytes):
            raise ValueError("PDF must be bytes")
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
                    cacheable=?, error=NULL, error_code=NULL, retryable=0 WHERE id=?""",
                (
                    now,
                    now,
                    encoded,
                    html,
                    pdf,
                    report.get("version"),
                    report.get("synthesisStatus"),
                    int(cacheable),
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
                    error=?, error_code=?, retryable=? WHERE id=?""",
                (now, now, message, code, int(retryable), str(job_id)),
            )
            self._prune(connection, now)

    def recover_interrupted(self):
        now = self.clock()
        with self._connection(write=True) as connection:
            count = connection.execute(
                """UPDATE jobs SET status='failed', stage=NULL, updated_at=?, finished_at=?,
                    error='服务重启中断了调研，请重新提交。', error_code='interrupted', retryable=1
                    WHERE status='running'""",
                (now, now),
            ).rowcount
            self._prune(connection, now)
            return count

    def get(self, job_id):
        self.prune()
        with self._connection() as connection:
            return _metadata(self._find(connection, job_id))

    def list_jobs(self, limit=20, offset=0):
        if (
            type(limit) is not int
            or not 1 <= limit <= 100
            or type(offset) is not int
            or not 0 <= offset <= 10000
        ):
            raise ValueError("Invalid job page")
        self.prune()
        with self._connection() as connection:
            return [
                _metadata(row)
                for row in connection.execute(
                    f"SELECT {METADATA_COLUMNS} FROM jobs ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                    (limit, offset),
                )
            ]

    def artifacts(self, job_id):
        self.prune()
        with self._connection() as connection:
            record = connection.execute(
                "SELECT status, report_json, html, pdf FROM jobs WHERE id=?", (str(job_id),)
            ).fetchone()
            if record is None:
                raise JobNotFound("Research job does not exist")
            if record["status"] != "complete":
                raise JobConflict("Research report is not complete")
            return json.loads(record["report_json"]), record["html"], record["pdf"]

    def delete(self, job_id):
        with self._connection(write=True) as connection:
            row = self._find(connection, job_id)
            if row["status"] not in TERMINAL:
                raise JobConflict("Only finished research jobs can be deleted")
            connection.execute("DELETE FROM jobs WHERE id=?", (str(job_id),))

    def healthcheck(self):
        with self._connection() as connection:
            return connection.execute("SELECT 1").fetchone()[0] == 1
