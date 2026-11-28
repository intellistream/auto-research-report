"""Owned studies and durable jobs, adapting the existing ResearchWorker protocol.

The auth resolver is called with this store's connection, including inside the
same write transaction that accepts a job and reserves its personal quota.
"""

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from time import time
from uuid import uuid4

from .config import ResearchConfig
from .errors import ResearchError, missing
from .schema import SCHEMA

ACTIVE = ("queued", "running")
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
FAILURES = {
    "generation_failed": "报告生成失败，请稍后重试。",
    "configuration_changed": "服务配置已变更，请重新提交生成。",
    "interrupted": "服务重启中断了生成，请在本研究中重试。",
    "member_inactive": "成员资格已停用，本次生成已停止。",
}
BEIJING = timezone(timedelta(hours=8))


def _json(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _hash(value):
    return sha256(_json(value).encode()).hexdigest()


def _iso(value):
    return (
        None
        if value is None
        else datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
    )


def _day(now):
    return datetime.fromtimestamp(now, BEIJING).date().isoformat()


def _reset(now):
    dt = datetime.fromtimestamp(now, BEIJING)
    return (dt.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp()


def _field(member, key, default=None):
    return member.get(key, default) if isinstance(member, dict) else getattr(member, key, default)


class ResearchStore:
    def __init__(self, database_path, *, member_resolver=None, config=None, clock=time):
        self.path = Path(database_path).expanduser()
        if not self.path.is_absolute():
            raise ValueError("Research requires an absolute database path")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.config = config or ResearchConfig()
        self.member_resolver = member_resolver
        self.clock = clock
        self._next_prune_at = 0
        self.journal = Path(
            self.config.deletion_journal or self.path.with_suffix(".deletions.jsonl")
        )
        if not self.journal.is_absolute() or self.journal == self.path:
            raise ValueError("Invalid deletion journal path")
        self.initialize()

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

    def initialize(self):
        with self._connection() as conn:
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if {"jobs", "service_metadata"} & tables:
                raise ValueError("Workbench requires a separate database from anonymous research")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            versions = [r[0] for r in conn.execute("SELECT version FROM wb_research_meta")]
            if not versions:
                conn.execute("INSERT INTO wb_research_meta VALUES (1)")
            elif versions != [1]:
                raise ValueError("Unsupported workbench research schema")
        os.chmod(self.path, 0o600)
        self.prune()

    def _member(self, conn, user):
        user_id = user if isinstance(user, str) else _field(user, "user_id")
        if self.member_resolver is None or not user_id:
            raise ResearchError("unauthenticated", "请先登录后再访问研究。", 401)
        try:
            member = self.member_resolver(user_id, connection=conn)
        except sqlite3.Error:
            raise
        except Exception:
            raise ResearchError(
                "member_inactive", "当前账号无研究权限，请重新登录或联系管理员。", 403
            ) from None
        if _field(member, "user_id") != user_id or _field(member, "status") != "active":
            raise ResearchError(
                "member_inactive", "当前账号无研究权限，请重新登录或联系管理员。", 403
            )
        return member

    def _admin(self, conn, user):
        member = self._member(conn, user)
        if _field(member, "is_admin") is not True:
            raise ResearchError("admin_required", "此操作需要管理员权限。", 403)
        return member

    def _audit(self, conn, user_id, action, study_id=None, job_id=None):
        conn.execute(
            "INSERT INTO wb_research_audit(actor_user_id,action,study_id,job_id,at,result) VALUES (?,?,?,?,?,'ok')",
            (user_id, action, study_id, job_id, self.clock()),
        )

    def _journal_fact(self, conn, kind, object_id, owner, study_id, reason, *, at=None):
        if conn.execute(
            "SELECT 1 FROM wb_research_tombstones WHERE kind=? AND object_id=?", (kind, object_id)
        ).fetchone():
            return
        fact = dict(
            kind=kind,
            objectId=object_id,
            ownerUserId=owner,
            studyId=study_id,
            at=self.clock() if at is None else at,
            reason=reason,
        )
        self.journal.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(
            self.journal,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(descriptor, "ab") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write((_json(fact) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())
        # Write-ahead deletion fact survives a crash or restoration of an older DB.
        self._apply_fact(conn, fact)

    def _apply_fact(self, conn, fact):
        if (
            set(fact) != {"kind", "objectId", "ownerUserId", "studyId", "at", "reason"}
            or fact["kind"] not in {"study", "job", "report"}
            or fact["reason"] not in {"deleted", "expired"}
            or any(
                not isinstance(fact[k], str) or not 1 <= len(fact[k]) <= 200
                for k in ("objectId", "ownerUserId", "studyId")
            )
            or type(fact["at"]) not in (int, float)
        ):
            raise ValueError("Invalid deletion facts")
        conn.execute(
            "INSERT OR IGNORE INTO wb_research_tombstones VALUES (?,?,?,?,?,?)",
            (
                fact["kind"],
                fact["objectId"],
                fact["ownerUserId"],
                fact["studyId"],
                fact["at"],
                fact["reason"],
            ),
        )
        if fact["kind"] == "study":
            conn.execute(
                "DELETE FROM wb_research_studies WHERE id=? AND owner_user_id=?",
                (fact["objectId"], fact["ownerUserId"]),
            )
        elif fact["kind"] == "job":
            conn.execute(
                "DELETE FROM wb_research_jobs WHERE id=? AND owner_user_id=? AND study_id=?",
                (fact["objectId"], fact["ownerUserId"], fact["studyId"]),
            )
        else:
            conn.execute(
                """UPDATE wb_research_jobs SET report_json=NULL,html=NULL,pdf=NULL,
                status='complete',stage=NULL,error_code=NULL,retryable=0,
                report_expires_at=MIN(COALESCE(report_expires_at,?),?)
                WHERE id=? AND owner_user_id=? AND study_id=?""",
                (fact["at"], fact["at"], fact["objectId"], fact["ownerUserId"], fact["studyId"]),
            )
            conn.execute(
                "UPDATE wb_research_usage SET outcome='complete' WHERE job_id=? AND owner_user_id=?",
                (fact["objectId"], fact["ownerUserId"]),
            )

    def _replay(self, conn):
        if self.journal.exists():
            for line in self.journal.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self._apply_fact(conn, json.loads(line))

    def _prune(self, conn):
        now = self.clock()
        self._replay(conn)
        expired = conn.execute(
            "SELECT * FROM wb_research_jobs WHERE report_expires_at<=? AND report_json IS NOT NULL",
            (now,),
        ).fetchall()
        for row in expired:
            self._journal_fact(
                conn,
                "report",
                row["id"],
                row["owner_user_id"],
                row["study_id"],
                "expired",
                at=row["report_expires_at"],
            )
        studies = conn.execute(
            """SELECT * FROM wb_research_studies s WHERE updated_at<=?
            AND NOT EXISTS (SELECT 1 FROM wb_research_jobs j WHERE j.study_id=s.id
                AND (j.status IN ('queued','running') OR (j.report_json IS NOT NULL AND j.report_expires_at>?)))""",
            (now - self.config.study_retention_seconds, now),
        ).fetchall()
        for row in studies:
            self._journal_fact(conn, "study", row["id"], row["owner_user_id"], row["id"], "expired")
        conn.execute(
            "DELETE FROM wb_research_audit WHERE at<=?",
            (now - self.config.audit_retention_seconds,),
        )
        return {"reports": len(expired), "studies": len(studies)}

    def prune(self):
        with self._connection(write=True) as conn:
            result = self._prune(conn)
        self._next_prune_at = self.clock() + self.config.maintenance_interval_seconds
        return result

    def replay_deletions(self):
        """Replay the configured authoritative journal before opening a restored DB."""
        return self.prune()

    def _study(self, conn, owner, study_id):
        row = conn.execute(
            "SELECT * FROM wb_research_studies WHERE id=? AND owner_user_id=?", (study_id, owner)
        ).fetchone()
        if row is None:
            raise missing()
        protected = conn.execute(
            """SELECT 1 FROM wb_research_jobs WHERE study_id=? AND
            (status IN ('queued','running') OR (report_json IS NOT NULL AND report_expires_at>?)) LIMIT 1""",
            (study_id, self.clock()),
        ).fetchone()
        if (
            row["updated_at"] + self.config.study_retention_seconds <= self.clock()
            and not protected
        ):
            raise missing()
        return row

    def _job(self, conn, owner, study_id, job_id):
        self._study(conn, owner, study_id)
        row = conn.execute(
            "SELECT * FROM wb_research_jobs WHERE id=? AND study_id=? AND owner_user_id=?",
            (job_id, study_id, owner),
        ).fetchone()
        if row is None:
            raise missing()
        return row

    def _study_payload(self, conn, row):
        now = self.clock()
        counts = conn.execute(
            """SELECT COALESCE(SUM(status='complete' AND report_json IS NOT NULL AND report_expires_at>?),0),
            COALESCE(SUM(status IN ('queued','running')),0),MAX(report_expires_at)
            FROM wb_research_jobs WHERE study_id=?""",
            (now, row["id"]),
        ).fetchone()
        expires = max(row["updated_at"] + self.config.study_retention_seconds, counts[2] or 0)
        return dict(
            id=row["id"],
            name=row["name"],
            description=row["description"],
            createdAt=_iso(row["created_at"]),
            updatedAt=_iso(row["updated_at"]),
            expiresAt=None if counts[1] else _iso(expires),
            reportCount=counts[0],
            activeJobCount=counts[1],
        )

    def _job_payload(self, row):
        readable = (
            row["status"] == "complete"
            and row["report_json"] is not None
            and row["report_expires_at"] > self.clock()
        )
        prefix = f"/api/research/studies/{row['study_id']}/jobs/{row['id']}"
        formats = {fmt: f"{prefix}/report.{fmt}" for fmt in ("html", "json")} if readable else {}
        if readable and row["pdf"] is not None:
            formats["pdf"] = f"{prefix}/report.pdf"
        return dict(
            id=row["id"],
            studyId=row["study_id"],
            number=row["number"],
            query=row["query"],
            days=row["days"],
            retryOf=row["retry_of"],
            status=row["status"],
            stage=row["stage"],
            stageHistory=json.loads(row["stages_json"]),
            createdAt=_iso(row["created_at"]),
            updatedAt=_iso(row["updated_at"]),
            finishedAt=_iso(row["finished_at"]),
            generatedAt=_iso(row["finished_at"]) if row["status"] == "complete" else None,
            reportExpiresAt=_iso(row["report_expires_at"]),
            reportExpired=row["status"] == "complete" and not readable,
            reportVersion=row["report_version"],
            synthesisStatus=row["synthesis_status"],
            reviewStatus=row["review_status"],
            hasPdf="pdf" in formats,
            report=formats,
            errorCode=row["error_code"],
            error=FAILURES.get(row["error_code"]),
            retryable=bool(row["retryable"]),
        )

    def _key(self, key):
        if (
            not isinstance(key, str)
            or not 1 <= len(key) <= 128
            or any(not 33 <= ord(c) <= 126 for c in key)
        ):
            raise ResearchError("invalid_idempotency_key", "请使用有效的提交确认标记。", 422)
        return _hash(key)

    def _prior(self, conn, owner, operation, key, body):
        row = conn.execute(
            "SELECT * FROM wb_research_keys WHERE owner_user_id=? AND operation=? AND key_hash=?",
            (owner, operation, self._key(key)),
        ).fetchone()
        if row is not None and row["body_hash"] != _hash(body):
            raise ResearchError(
                "idempotency_conflict", "本次提交标记已用于其他参数，请检查原提交结果。"
            )
        return row

    def _save_key(self, conn, owner, operation, key, body, target, study_id):
        conn.execute(
            "INSERT INTO wb_research_keys VALUES (?,?,?,?,?,?)",
            (owner, operation, self._key(key), _hash(body), target, study_id),
        )

    @staticmethod
    def _study_text(name, description):
        if (
            not isinstance(name, str)
            or not 1 <= len(name.strip()) <= 120
            or not name.strip().isprintable()
            or not isinstance(description, str)
            or len(description) > 2000
            or any(ord(c) < 32 and c not in "\n\t" for c in description)
        ):
            raise ResearchError(
                "invalid_input", "研究名称需为1–120个字符，说明最多2000个字符。", 422
            )
        return name.strip(), description.strip()

    def create_study(self, user, name, description="", *, idempotency_key):
        name, description = self._study_text(name, description)
        body = dict(name=name, description=description)
        with self._connection(write=True) as conn:
            member = self._member(conn, user)
            owner = _field(member, "user_id")
            prior = self._prior(conn, owner, "study", idempotency_key, body)
            if prior:
                try:
                    return self._study_payload(
                        conn, self._study(conn, owner, prior["target_id"])
                    ), True
                except ResearchError:
                    raise ResearchError(
                        "content_gone", "原提交内容已不可用，请明确新建另一项研究。", 410
                    ) from None
            study_id, now = str(uuid4()), self.clock()
            conn.execute(
                "INSERT INTO wb_research_studies(id,owner_user_id,name,description,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                (study_id, owner, name, description, now, now),
            )
            self._save_key(conn, owner, "study", idempotency_key, body, study_id, study_id)
            self._audit(conn, owner, "study.create", study_id)
            return self._study_payload(conn, self._study(conn, owner, study_id)), False

    def list_studies(self, user, *, limit=20, offset=0, search=""):
        self._page(limit, offset)
        if not isinstance(search, str) or len(search) > 120:
            raise ResearchError("invalid_input", "搜索条件过长。", 422)
        with self._connection() as conn:
            owner = _field(self._member(conn, user), "user_id")
            # SQL filters owner and visibility before returning any row to the caller.
            predicate = """owner_user_id=? AND instr(lower(name),lower(?))>0 AND
            (updated_at>? OR EXISTS (SELECT 1 FROM wb_research_jobs j WHERE j.study_id=wb_research_studies.id
            AND (j.status IN ('queued','running') OR (j.report_json IS NOT NULL AND j.report_expires_at>?))))"""
            args = (owner, search, self.clock() - self.config.study_retention_seconds, self.clock())
            total = conn.execute(
                f"SELECT COUNT(*) FROM wb_research_studies WHERE {predicate}", args
            ).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM wb_research_studies WHERE {predicate} ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?",
                (*args, limit, offset),
            ).fetchall()
            return dict(
                studies=[self._study_payload(conn, r) for r in rows],
                limit=limit,
                offset=offset,
                total=total,
            )

    def get_study(self, user, study_id):
        with self._connection() as conn:
            owner = _field(self._member(conn, user), "user_id")
            return self._study_payload(conn, self._study(conn, owner, study_id))

    def update_study(self, user, study_id, **changes):
        if not changes or set(changes) - {"name", "description"}:
            raise ResearchError("invalid_input", "请提供研究名称或说明。", 422)
        with self._connection(write=True) as conn:
            owner = _field(self._member(conn, user), "user_id")
            row = self._study(conn, owner, study_id)
            name, description = self._study_text(
                changes.get("name", row["name"]), changes.get("description", row["description"])
            )
            conn.execute(
                "UPDATE wb_research_studies SET name=?,description=?,updated_at=? WHERE id=?",
                (name, description, self.clock(), study_id),
            )
            self._audit(conn, owner, "study.update", study_id)
            return self._study_payload(conn, self._study(conn, owner, study_id))

    def delete_study(self, user, study_id):
        with self._connection(write=True) as conn:
            owner = _field(self._member(conn, user), "user_id")
            self._study(conn, owner, study_id)
            if conn.execute(
                "SELECT 1 FROM wb_research_jobs WHERE study_id=? AND status IN ('queued','running')",
                (study_id,),
            ).fetchone():
                raise ResearchError("active_jobs", "研究仍有生成未结束，请结束后再删除。")
            self._audit(conn, owner, "study.delete", study_id)
            self._journal_fact(conn, "study", study_id, owner, study_id, "deleted")

    @staticmethod
    def _page(limit, offset):
        if (
            type(limit) is not int
            or not 1 <= limit <= 100
            or type(offset) is not int
            or not 0 <= offset <= 100000
        ):
            raise ResearchError("invalid_input", "分页参数无效。", 422)

    @staticmethod
    def _query(query, days):
        if (
            not isinstance(query, str)
            or not 2 <= len(query.strip()) <= 120
            or not query.strip().isprintable()
            or not any(c.isalnum() for c in query)
            or type(days) is not int
            or days not in {7, 30, 90, 180, 365}
        ):
            raise ResearchError(
                "invalid_input", "请输入2–120个字符的问题，并选择有效检索时间。", 422
            )
        return " ".join(query.split())

    def enqueue(
        self,
        user,
        study_id,
        query,
        days=30,
        *,
        idempotency_key,
        retry_of=None,
        model=None,
        ready=True,
    ):
        query = self._query(query, days)
        body = dict(studyId=study_id, query=query, days=days, retryOf=retry_of)
        with self._connection(write=True) as conn:
            member = self._member(conn, user)
            owner = _field(member, "user_id")
            prior = self._prior(conn, owner, "job", idempotency_key, body)
            if prior:
                try:
                    return self._job_payload(
                        self._job(conn, owner, study_id, prior["target_id"])
                    ), True
                except ResearchError:
                    raise ResearchError(
                        "content_gone", "原提交内容已不可用，不会自动重新生成。", 410
                    ) from None
            self._study(conn, owner, study_id)
            if retry_of is not None:
                failed = self._job(conn, owner, study_id, retry_of)
                if failed["status"] != "failed" or not failed["retryable"]:
                    raise ResearchError("not_retryable", "仅可重试允许重试的失败记录。")
                if (failed["query"], failed["days"]) != (query, days):
                    raise ResearchError("idempotency_conflict", "重试需保留原问题和检索时间。")
            fingerprint = _hash(dict(query=query.casefold(), days=days))
            existing = conn.execute(
                """SELECT * FROM wb_research_jobs WHERE owner_user_id=? AND study_id=?
                AND fingerprint=? AND status IN ('queued','running') ORDER BY created_at,id LIMIT 1""",
                (owner, study_id, fingerprint),
            ).fetchone()
            if existing:
                self._save_key(conn, owner, "job", idempotency_key, body, existing["id"], study_id)
                return self._job_payload(existing), True
            if not ready:
                raise ResearchError("not_ready", "生成服务暂未就绪，请稍后重试。", 503)
            now = self.clock()
            day = _day(now)
            used = conn.execute(
                "SELECT COALESCE(SUM(charged),0) FROM wb_research_usage WHERE owner_user_id=? AND day=?",
                (owner, day),
            ).fetchone()[0]
            daily, active_limit = (
                _field(member, "daily_generation_limit"),
                _field(member, "active_job_limit"),
            )
            if (
                type(daily) is not int
                or daily < 0
                or type(active_limit) is not int
                or active_limit < 1
            ):
                raise ResearchError("policy_unavailable", "成员额度尚未配置，请联系管理员。", 503)
            if used >= daily:
                raise ResearchError(
                    "daily_limit",
                    "今日生成额度已用完，仍可查看已有研究与报告。",
                    429,
                    retry_after=_reset(now) - now,
                )
            active = conn.execute(
                "SELECT COUNT(*) FROM wb_research_jobs WHERE owner_user_id=? AND status IN ('queued','running')",
                (owner,),
            ).fetchone()[0]
            if active >= active_limit:
                raise ResearchError(
                    "active_limit", "你有生成尚未结束，请稍后再试。", 429, retry_after=30
                )
            total = conn.execute(
                "SELECT COUNT(*) FROM wb_research_jobs WHERE status IN ('queued','running')"
            ).fetchone()[0]
            if total >= self.config.max_active_jobs:
                raise ResearchError("queue_full", "生成队列已满，请稍后重试。", 429, retry_after=30)
            study = self._study(conn, owner, study_id)
            job_id = str(uuid4())
            conn.execute(
                """INSERT INTO wb_research_jobs
                (id,study_id,owner_user_id,number,query,days,fingerprint,model_json,retry_of,status,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,'queued',?,?)""",
                (
                    job_id,
                    study_id,
                    owner,
                    study["next_number"],
                    query,
                    days,
                    fingerprint,
                    _json(model),
                    retry_of,
                    now,
                    now,
                ),
            )
            conn.execute(
                "UPDATE wb_research_studies SET next_number=next_number+1,updated_at=? WHERE id=?",
                (now, study_id),
            )
            conn.execute(
                "INSERT INTO wb_research_usage(job_id,owner_user_id,study_id,day,accepted_at) VALUES (?,?,?,?,?)",
                (job_id, owner, study_id, day, now),
            )
            self._save_key(conn, owner, "job", idempotency_key, body, job_id, study_id)
            self._audit(conn, owner, "job.submit", study_id, job_id)
            return self._job_payload(self._job(conn, owner, study_id, job_id)), False

    def retry(self, user, study_id, job_id, *, idempotency_key, model=None, ready=True):
        # The second transaction repeats all ownership and status checks.
        old = self.get_job(user, study_id, job_id)
        return self.enqueue(
            user,
            study_id,
            old["query"],
            old["days"],
            idempotency_key=idempotency_key,
            retry_of=job_id,
            model=model,
            ready=ready,
        )

    def get_job(self, user, study_id, job_id):
        with self._connection() as conn:
            owner = _field(self._member(conn, user), "user_id")
            return self._job_payload(self._job(conn, owner, study_id, job_id))

    def list_jobs(self, user, study_id, *, limit=20, offset=0):
        self._page(limit, offset)
        with self._connection() as conn:
            owner = _field(self._member(conn, user), "user_id")
            self._study(conn, owner, study_id)
            total = conn.execute(
                "SELECT COUNT(*) FROM wb_research_jobs WHERE owner_user_id=? AND study_id=?",
                (owner, study_id),
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT * FROM wb_research_jobs WHERE owner_user_id=? AND study_id=? ORDER BY number DESC LIMIT ? OFFSET ?",
                (owner, study_id, limit, offset),
            ).fetchall()
            return dict(
                jobs=[self._job_payload(r) for r in rows], total=total, limit=limit, offset=offset
            )

    def artifacts(self, user, study_id, job_id):
        with self._connection(write=True) as conn:
            owner = _field(self._member(conn, user), "user_id")
            row = self._job(conn, owner, study_id, job_id)
            if row["status"] != "complete":
                raise ResearchError("report_not_ready", "报告尚未生成，请稍后查看。")
            if row["report_json"] is None or row["report_expires_at"] <= self.clock():
                raise ResearchError(
                    "report_expired", "报告文件已到期，生成历史仍按研究期限保留。", 410
                )
            self._audit(conn, owner, "report.read", study_id, job_id)
            return json.loads(row["report_json"]), row["html"], row["pdf"]

    def delete_job(self, user, study_id, job_id):
        with self._connection(write=True) as conn:
            owner = _field(self._member(conn, user), "user_id")
            row = self._job(conn, owner, study_id, job_id)
            if row["status"] in ACTIVE:
                raise ResearchError("active_jobs", "生成尚未结束，请结束后再删除。")
            self._audit(conn, owner, "job.delete", study_id, job_id)
            self._journal_fact(conn, "job", job_id, owner, study_id, "deleted")

    def _worker_row(self, conn, job_id):
        row = conn.execute("SELECT * FROM wb_research_jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise missing()
        return row

    def _fail(self, conn, row, code, retryable):
        if row["status"] not in ACTIVE:
            return
        now = self.clock()
        code = code if code in FAILURES else "generation_failed"
        conn.execute(
            "UPDATE wb_research_jobs SET status='failed',stage=NULL,updated_at=?,finished_at=?,error_code=?,retryable=? WHERE id=?",
            (now, now, code, int(retryable), row["id"]),
        )
        # Charges are never deleted with content. Refund once only before real work.
        conn.execute(
            "UPDATE wb_research_usage SET outcome='failed', charged=CASE WHEN ? THEN 0 ELSE charged END, refunded=CASE WHEN ? THEN 1 ELSE refunded END WHERE job_id=?",
            (row["started_at"] is None, row["started_at"] is None, row["id"]),
        )
        conn.execute(
            "UPDATE wb_research_studies SET updated_at=? WHERE id=?", (now, row["study_id"])
        )
        self._audit(conn, row["owner_user_id"], "job.fail", row["study_id"], row["id"])

    def _worker_eligible(self, conn, row):
        try:
            self._member(conn, row["owner_user_id"])
        except ResearchError:
            self._fail(conn, row, "member_inactive", False)
            return False
        return True

    def claim_next(self):
        if self.clock() >= self._next_prune_at:
            self.prune()
        with self._connection(write=True) as conn:
            while True:
                row = conn.execute(
                    "SELECT * FROM wb_research_jobs WHERE status='queued' ORDER BY created_at,rowid LIMIT 1"
                ).fetchone()
                if row is None:
                    return None
                if not self._worker_eligible(conn, row):
                    continue
                conn.execute(
                    "UPDATE wb_research_jobs SET status='running',updated_at=? WHERE id=?",
                    (self.clock(), row["id"]),
                )
                conn.execute(
                    "UPDATE wb_research_usage SET outcome='running' WHERE job_id=?", (row["id"],)
                )
                return dict(
                    id=row["id"],
                    query=row["query"],
                    days=row["days"],
                    model=json.loads(row["model_json"]),
                )

    def progress(self, job_id, stage):
        inactive = False
        with self._connection(write=True) as conn:
            row = self._worker_row(conn, job_id)
            if row["status"] != "running":
                raise ResearchError("job_finished", "生成已结束。")
            if not self._worker_eligible(conn, row):
                inactive = True
            else:
                stage = (
                    stage
                    if isinstance(stage, str)
                    and (stage in STAGES or re.fullmatch(r"supplementing_[1-9][0-9]?", stage))
                    else "processing"
                )
                history = json.loads(row["stages_json"])
                if len(history) < 32 and (not history or history[-1] != stage):
                    history.append(stage)
                now = self.clock()
                conn.execute(
                    "UPDATE wb_research_jobs SET stage=?,stages_json=?,updated_at=?,started_at=COALESCE(started_at,?) WHERE id=?",
                    (stage, _json(history), now, now, job_id),
                )
        # Raise after committing the stopped state; worker's generic fail is idempotent.
        if inactive:
            raise ResearchError("member_inactive", "成员资格已停用，本次生成已停止。", 403)

    def complete(self, job_id, report, html, pdf=None):
        if (
            not isinstance(report, dict)
            or not isinstance(html, str)
            or not html
            or (pdf is not None and not isinstance(pdf, bytes))
        ):
            raise ValueError("A structured report and HTML are required")
        encoded = _json(report)
        review = report.get("review")
        review_status = review.get("status") if isinstance(review, dict) else None
        with self._connection(write=True) as conn:
            row = self._worker_row(conn, job_id)
            if row["status"] != "running":
                raise ResearchError("job_finished", "生成已结束。")
            if not self._worker_eligible(conn, row):
                return
            now = self.clock()
            conn.execute(
                """UPDATE wb_research_jobs SET status='complete',stage=NULL,updated_at=?,finished_at=?,
                report_expires_at=?,report_json=?,html=?,pdf=?,report_version=?,synthesis_status=?,review_status=?,
                error_code=NULL,retryable=0 WHERE id=?""",
                (
                    now,
                    now,
                    now + self.config.report_retention_seconds,
                    encoded,
                    html,
                    pdf,
                    report.get("version"),
                    report.get("synthesisStatus"),
                    review_status,
                    job_id,
                ),
            )
            conn.execute(
                "UPDATE wb_research_studies SET updated_at=? WHERE id=?", (now, row["study_id"])
            )
            conn.execute(
                "UPDATE wb_research_usage SET outcome='complete' WHERE job_id=?", (job_id,)
            )
            self._audit(conn, row["owner_user_id"], "job.complete", row["study_id"], job_id)

    def fail(self, job_id, message=None, *, retryable=False, code=None):
        # Existing worker passes a display message; only our fixed code map is persisted.
        with self._connection(write=True) as conn:
            row = self._worker_row(conn, job_id)
            self._fail(conn, row, code, retryable)

    def recover_interrupted(self):
        with self._connection(write=True) as conn:
            rows = conn.execute("SELECT * FROM wb_research_jobs WHERE status='running'").fetchall()
            for row in rows:
                self._fail(conn, row, "interrupted", True)
            self._prune(conn)
            return len(rows)

    def _usage(self, conn, owner, day):
        row = conn.execute(
            """SELECT COUNT(*),COALESCE(SUM(charged),0),COALESCE(SUM(refunded),0),
            COALESCE(SUM(outcome='complete'),0),COALESCE(SUM(outcome='failed'),0)
            FROM wb_research_usage WHERE owner_user_id=? AND day=?""",
            (owner, day),
        ).fetchone()
        active = conn.execute(
            "SELECT COUNT(*) FROM wb_research_jobs WHERE owner_user_id=? AND status IN ('queued','running')",
            (owner,),
        ).fetchone()[0]
        return dict(
            userId=owner,
            day=day,
            accepted=row[0],
            charged=row[1],
            refunded=row[2],
            succeeded=row[3],
            failed=row[4],
            active=active,
            resourceUsage=None,
        )

    def usage(self, user):
        with self._connection() as conn:
            member = self._member(conn, user)
            result = self._usage(conn, _field(member, "user_id"), _day(self.clock()))
            result.update(
                dailyGenerationLimit=_field(member, "daily_generation_limit"),
                activeJobLimit=_field(member, "active_job_limit"),
                resetsAt=_iso(_reset(self.clock())),
            )
            return result

    def admin_queue(self, user, *, limit=20, offset=0):
        self._page(limit, offset)
        with self._connection() as conn:
            self._admin(conn, user)
            # Deliberate allowlist: never select title/query/model/artifacts or exception text.
            total = conn.execute(
                "SELECT COUNT(*) FROM wb_research_jobs WHERE status IN ('queued','running')"
            ).fetchone()[0]
            rows = conn.execute(
                """SELECT id,study_id,owner_user_id,status,stage,created_at,updated_at,started_at
                FROM wb_research_jobs WHERE status IN ('queued','running') ORDER BY created_at,id LIMIT ? OFFSET ?""",
                (limit, offset),
            ).fetchall()
            now = self.clock()
            jobs = [
                dict(
                    id=r["id"],
                    studyId=r["study_id"],
                    userId=r["owner_user_id"],
                    status=r["status"],
                    stage=r["stage"],
                    createdAt=_iso(r["created_at"]),
                    updatedAt=_iso(r["updated_at"]),
                    waitSeconds=max(0, (r["started_at"] or now) - r["created_at"]),
                    runningSeconds=max(0, now - r["started_at"])
                    if r["started_at"] is not None
                    else None,
                )
                for r in rows
            ]
            return dict(jobs=jobs, total=total, limit=limit, offset=offset)

    def admin_usage(self, user, *, day=None):
        if day is None:
            day = _day(self.clock())
        try:
            if datetime.strptime(day, "%Y-%m-%d").date().isoformat() != day:
                raise ValueError
        except (ValueError, TypeError):
            raise ResearchError("invalid_input", "用量日期无效。", 422) from None
        with self._connection() as conn:
            self._admin(conn, user)
            owners = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT owner_user_id FROM wb_research_usage WHERE day=? ORDER BY owner_user_id",
                    (day,),
                )
            ]
            return dict(day=day, usage=[self._usage(conn, owner, day) for owner in owners])

    def healthcheck(self):
        with self._connection() as conn:
            return conn.execute("SELECT version FROM wb_research_meta").fetchone()[0] == 1
