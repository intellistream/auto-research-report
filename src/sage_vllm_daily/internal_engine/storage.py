"""Independent durable execution SQLite, no membership or personal accounting."""

import json
import os
import re
import sqlite3
import stat
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from time import time
from uuid import UUID

from .protocol import FORMATS, MAX_ARTIFACT_BYTES, MAX_REQUEST_TTL, request_digest

TERMINAL = {"complete", "failed", "cancelled", "cleared"}
STAGES = {
    "planning",
    "searching",
    "summarizing",
    "analyzing",
    "synthesizing",
    "supplementing",
    "reviewing",
    "revising",
    "verifying",
    "rendering",
    "processing",
}


class EngineError(Exception):
    def __init__(self, code, status=409):
        self.code, self.status = code, status


class ExecutionCancelled(Exception):
    pass


def execution_id(value):
    try:
        if str(UUID(value)) != value:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise EngineError("invalid_execution_id", 422) from None
    return value


def validate(payload):
    keys = {
        "protocolVersion",
        "requestDigest",
        "query",
        "days",
        "generationConfig",
        "expiresAt",
    }
    if not isinstance(payload, dict) or set(payload) != keys:
        raise EngineError("invalid_execution", 422)
    if (
        type(payload["protocolVersion"]) is not int
        or payload["protocolVersion"] != 1
        or type(payload["days"]) is not int
        or payload["days"] not in {7, 30, 90, 180, 365}
        or not isinstance(payload["query"], str)
        or not 2 <= len(payload["query"].strip()) <= 120
        or not isinstance(payload["generationConfig"], str)
        or not 1 <= len(payload["generationConfig"]) <= 128
        or type(payload["expiresAt"]) is not int
        or not isinstance(payload["requestDigest"], str)
        or not re.fullmatch("[0-9a-f]{64}", payload["requestDigest"])
    ):
        raise EngineError("invalid_execution", 422)
    if request_digest(payload) != payload["requestDigest"]:
        raise EngineError("execution_conflict")
    return payload


class EngineStore:
    def __init__(self, directory, *, generation_config="default", max_active=10, clock=time):
        self.directory = Path(directory).resolve()
        if self.directory in {Path(self.directory.anchor), Path.home()}:
            raise ValueError("a dedicated execution directory is required")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.directory.is_symlink() or stat.S_IMODE(self.directory.stat().st_mode) & 0o077:
            raise ValueError("execution directory must be private")
        self.database = self.directory / "executions.sqlite3"
        self.marker = self.directory / ".engine-initialized"
        if self.database.is_symlink() or self.marker.exists() and not self.database.is_file():
            raise ValueError("initialized engine database is missing or invalid")
        self.generation_config = generation_config
        self.max_active = max_active
        self.clock = clock
        with self.connection(write=True) as conn:
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if tables - {"engine_meta", "executions", "sqlite_sequence"}:
                raise ValueError("website/legacy data cannot be adopted by the engine")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS engine_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)"
            )
            conn.execute("INSERT OR IGNORE INTO engine_meta VALUES('protocol','1')")
            if (
                conn.execute("SELECT value FROM engine_meta WHERE key='protocol'").fetchone()[0]
                != "1"
            ):
                raise ValueError("unsupported execution schema")
            conn.execute("""CREATE TABLE IF NOT EXISTS executions(
                id TEXT PRIMARY KEY,digest TEXT NOT NULL,config_id TEXT NOT NULL,payload TEXT,
                status TEXT NOT NULL,started INTEGER NOT NULL DEFAULT 0,stage TEXT,
                created REAL NOT NULL,updated REAL NOT NULL,started_at REAL,finished_at REAL,
                revision INTEGER NOT NULL DEFAULT 1,cancel_requested INTEGER NOT NULL DEFAULT 0,
                error_code TEXT,manifest TEXT NOT NULL DEFAULT '{}',html BLOB,json BLOB,pdf BLOB)""")
        self.database.chmod(0o600)
        fd = os.open(self.marker, os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)

    @contextmanager
    def connection(self, *, write=False):
        conn = sqlite3.connect(self.database, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _row(self, conn, identity):
        row = conn.execute("SELECT * FROM executions WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise EngineError("not_found", 404)
        return row

    def _view(self, row):
        return {
            "protocolVersion": 1,
            "executionId": row["id"],
            "requestDigest": row["digest"],
            "generationConfig": row["config_id"],
            "status": row["status"],
            "started": bool(row["started"]),
            "stage": row["stage"],
            "createdAt": row["created"],
            "updatedAt": row["updated"],
            "startedAt": row["started_at"],
            "finishedAt": row["finished_at"],
            "revision": row["revision"],
            "cancelRequested": bool(row["cancel_requested"]),
            "errorCode": row["error_code"],
            "artifacts": json.loads(row["manifest"]),
        }

    def get(self, identity):
        execution_id(identity)
        with self.connection() as conn:
            return self._view(self._row(conn, identity))

    def accept(self, identity, payload):
        execution_id(identity)
        validate(payload)
        now = self.clock()
        with self.connection(write=True) as conn:
            existing = conn.execute("SELECT * FROM executions WHERE id=?", (identity,)).fetchone()
            if existing is not None:
                if existing["digest"] != payload["requestDigest"]:
                    raise EngineError("execution_conflict")
                if existing["status"] == "cleared":
                    raise EngineError("execution_gone")
                return self._view(existing), False
            if payload["expiresAt"] <= now or payload["expiresAt"] > now + MAX_REQUEST_TTL:
                raise EngineError("execution_expired", 422)
            if payload["generationConfig"] != self.generation_config:
                raise EngineError("configuration_changed")
            if (
                conn.execute(
                    "SELECT COUNT(*) FROM executions WHERE status IN ('queued','running')"
                ).fetchone()[0]
                >= self.max_active
            ):
                raise EngineError("engine_capacity", 503)
            conn.execute(
                """INSERT INTO executions(id,digest,config_id,payload,status,created,updated)
                         VALUES(?,?,?,?,'queued',?,?)""",
                (
                    identity,
                    payload["requestDigest"],
                    payload["generationConfig"],
                    json.dumps(payload, ensure_ascii=False, allow_nan=False),
                    now,
                    now,
                ),
            )
            return self._view(self._row(conn, identity)), True

    def _finish(self, conn, row, status, error=None):
        now = self.clock()
        conn.execute(
            """UPDATE executions SET status=?,error_code=?,stage=NULL,updated=?,
                     finished_at=?,revision=revision+1 WHERE id=?""",
            (status, error, now, now, row["id"]),
        )

    def claim_next(self):
        with self.connection(write=True) as conn:
            rows = conn.execute(
                "SELECT * FROM executions WHERE status='queued' ORDER BY created,id"
            ).fetchall()
            for row in rows:
                payload = json.loads(row["payload"])
                if row["cancel_requested"]:
                    self._finish(conn, row, "cancelled", "cancelled")
                    continue
                if payload["expiresAt"] <= self.clock():
                    self._finish(conn, row, "failed", "execution_expired")
                    continue
                if row["config_id"] != self.generation_config:
                    self._finish(conn, row, "failed", "configuration_changed")
                    continue
                now = self.clock()
                conn.execute(
                    """UPDATE executions SET status='running',started=1,stage='searching',
                             started_at=?,updated=?,revision=revision+1 WHERE id=?""",
                    (now, now, row["id"]),
                )
                return {
                    "id": row["id"],
                    "query": payload["query"],
                    "days": payload["days"],
                    "model": {"generationConfig": row["config_id"]},
                }
        return None

    def progress(self, identity, stage):
        with self.connection(write=True) as conn:
            row = self._row(conn, identity)
            if row["cancel_requested"] or row["status"] != "running":
                raise ExecutionCancelled()
            conn.execute(
                "UPDATE executions SET stage=?,updated=?,revision=revision+1 WHERE id=?",
                (stage if stage in STAGES else "processing", self.clock(), identity),
            )

    def complete(self, identity, report, html, pdf=None):
        if not isinstance(report, dict) or not isinstance(html, str) or not html:
            raise ValueError("valid report and HTML required")
        content = {
            "json": json.dumps(
                report,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode(),
            "html": html.encode(),
        }
        if pdf is not None:
            if not isinstance(pdf, bytes) or not pdf.startswith(b"%PDF"):
                raise ValueError("invalid PDF")
            content["pdf"] = pdf
        if any(not data or len(data) > MAX_ARTIFACT_BYTES for data in content.values()):
            raise ValueError("invalid artifact size")
        manifest = {
            fmt: {
                "sha256": sha256(data).hexdigest(),
                "bytes": len(data),
                "version": 1,
                "contentType": FORMATS[fmt],
            }
            for fmt, data in content.items()
        }
        with self.connection(write=True) as conn:
            row = self._row(conn, identity)
            if row["status"] != "running":
                return
            if row["cancel_requested"]:
                self._finish(conn, row, "cancelled", "cancelled")
                return
            self._finish(conn, row, "complete")
            conn.execute(
                "UPDATE executions SET manifest=?,html=?,json=?,pdf=? WHERE id=?",
                (
                    json.dumps(manifest),
                    content["html"],
                    content["json"],
                    content.get("pdf"),
                    identity,
                ),
            )

    def fail(self, identity, message=None, *, retryable=False, code=None):
        with self.connection(write=True) as conn:
            row = self._row(conn, identity)
            if row["status"] in TERMINAL:
                return
            cancelled = bool(row["cancel_requested"])
            safe = (
                code
                if code
                in {
                    "generation_failed",
                    "configuration_changed",
                    "interrupted",
                    "execution_expired",
                }
                else "generation_failed"
            )
            self._finish(
                conn,
                row,
                "cancelled" if cancelled else "failed",
                "cancelled" if cancelled else safe,
            )

    def recover_interrupted(self):
        with self.connection(write=True) as conn:
            for row in conn.execute("SELECT * FROM executions WHERE status='running'").fetchall():
                self._finish(
                    conn,
                    row,
                    "cancelled" if row["cancel_requested"] else "failed",
                    "cancelled" if row["cancel_requested"] else "interrupted",
                )

    def cancel(self, identity, digest):
        execution_id(identity)
        with self.connection(write=True) as conn:
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                raise EngineError("invalid_execution", 422)
            row = conn.execute("SELECT * FROM executions WHERE id=?", (identity,)).fetchone()
            if row is None:
                now = self.clock()
                conn.execute(
                    """INSERT INTO executions
                    (id,digest,config_id,status,created,updated,finished_at,cancel_requested,error_code)
                    VALUES(?,?,?,'cancelled',?,?,?,1,'cancelled')""",
                    (identity, digest, self.generation_config, now, now, now),
                )
                return self._view(self._row(conn, identity))
            if row["digest"] != digest:
                raise EngineError("execution_conflict")
            if row["status"] not in TERMINAL:
                conn.execute(
                    "UPDATE executions SET cancel_requested=1,updated=?,revision=revision+1 WHERE id=?",
                    (self.clock(), identity),
                )
                if row["status"] == "queued":
                    self._finish(conn, row, "cancelled", "cancelled")
            return self._view(self._row(conn, identity))

    def acknowledge(self, identity, digest):
        execution_id(identity)
        with self.connection(write=True) as conn:
            row = self._row(conn, identity)
            if row["digest"] != digest:
                raise EngineError("execution_conflict")
            if row["status"] not in TERMINAL:
                raise EngineError("execution_active")
            if row["status"] != "cleared":
                conn.execute(
                    """UPDATE executions SET status='cleared',stage=NULL,payload=NULL,
                             html=NULL,json=NULL,pdf=NULL,manifest='{}',updated=?,revision=revision+1 WHERE id=?""",
                    (self.clock(), identity),
                )
            return self._view(self._row(conn, identity))

    def artifact(self, identity, fmt):
        execution_id(identity)
        if fmt not in FORMATS:
            raise EngineError("not_found", 404)
        with self.connection() as conn:
            row = self._row(conn, identity)
            manifest = json.loads(row["manifest"])
            if row["status"] != "complete" or fmt not in manifest:
                raise EngineError("artifact_unavailable", 404)
            return row[fmt], manifest[fmt]
