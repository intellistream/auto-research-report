"""Auth-owned SQLite tables; no global user_version or private research queries."""

import secrets
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from time import time
from uuid import uuid4

from .models import AuthError, CurrentMember
from .security import fingerprint

MEMBER_COLUMNS = (
    "user_id, github_id, github_login, is_admin, status, daily_generation_limit, active_job_limit"
)


def _member(row):
    return CurrentMember(*row[:3], bool(row[3]), *row[4:7])


class AuthStore:
    def __init__(self, database_path, *, clock=time):
        self.database_path = Path(database_path)
        self.clock = clock

    @contextmanager
    def connection(self):
        connection = sqlite3.connect(self.database_path, timeout=10, isolation_level=None)
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self):
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def initialize(self):
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as connection:
            existing_schema = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_auth_schema'"
            ).fetchone()
            if existing_schema and connection.execute(
                "SELECT version FROM wb_auth_schema ORDER BY version"
            ).fetchall() != [(1,)]:
                raise ValueError("unsupported auth schema version")
            connection.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS wb_auth_schema (version INTEGER PRIMARY KEY);
                INSERT OR IGNORE INTO wb_auth_schema VALUES (1);
                CREATE TABLE IF NOT EXISTS wb_auth_members (
                    user_id TEXT PRIMARY KEY,
                    github_id INTEGER NOT NULL UNIQUE CHECK(github_id > 0),
                    github_login TEXT NOT NULL,
                    is_admin INTEGER NOT NULL CHECK(is_admin IN (0,1)),
                    status TEXT NOT NULL CHECK(status IN ('active','disabled')),
                    daily_generation_limit INTEGER NOT NULL CHECK(daily_generation_limit BETWEEN 0 AND 100000),
                    active_job_limit INTEGER NOT NULL CHECK(active_job_limit BETWEEN 1 AND 100),
                    created_at REAL NOT NULL,
                    last_login_at REAL
                );
                CREATE TABLE IF NOT EXISTS wb_auth_sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES wb_auth_members(user_id),
                    created_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    revoked_at REAL,
                    revoke_reason TEXT
                );
                CREATE INDEX IF NOT EXISTS wb_auth_session_user ON wb_auth_sessions(user_id);
                CREATE TABLE IF NOT EXISTS wb_auth_oauth (
                    state_hash TEXT PRIMARY KEY,
                    binding_hash TEXT NOT NULL,
                    verifier TEXT NOT NULL,
                    return_to TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS wb_auth_invitations (
                    token_hash TEXT PRIMARY KEY,
                    actor_user_id TEXT NOT NULL REFERENCES wb_auth_members(user_id),
                    github_id INTEGER NOT NULL,
                    github_login TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS wb_auth_notices (
                    token_hash TEXT PRIMARY KEY,
                    code TEXT NOT NULL,
                    github_login TEXT,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS wb_auth_audit (
                    event_id TEXT PRIMARY KEY,
                    actor_user_id TEXT,
                    action TEXT NOT NULL,
                    target_user_id TEXT,
                    created_at REAL NOT NULL,
                    result TEXT NOT NULL
                );
                COMMIT;
            """)
            if connection.execute(
                "SELECT version FROM wb_auth_schema ORDER BY version"
            ).fetchall() != [(1,)]:
                raise ValueError("unsupported auth schema version")

    def _audit(self, connection, actor, action, target=None, result="success"):
        connection.execute(
            "INSERT INTO wb_auth_audit VALUES (?,?,?,?,?,?)",
            (str(uuid4()), actor, action, target, self.clock(), result),
        )

    def bootstrap_admin(self, config):
        """Explicit stable ID only, once. Restart never promotes or re-enables someone."""
        if not config.configured:
            raise AuthError(503, "auth_unavailable", "登录服务尚未配置完成，请联系管理员。")
        with self.transaction() as connection:
            admins = connection.execute(
                "SELECT github_id FROM wb_auth_members WHERE is_admin=1"
            ).fetchall()
            if admins:
                if (config.bootstrap_github_id,) not in admins:
                    raise ValueError(
                        "bootstrap GitHub ID does not match the initialized administrator"
                    )
                return
            member = connection.execute(
                "SELECT user_id FROM wb_auth_members WHERE github_id=?",
                (config.bootstrap_github_id,),
            ).fetchone()
            if member:
                raise ValueError("bootstrap administrator conflicts with an existing member")
            user_id = str(uuid4())
            connection.execute(
                "INSERT INTO wb_auth_members VALUES (?,?,?,1,'active',?,?,?,NULL)",
                (
                    user_id,
                    config.bootstrap_github_id,
                    "",
                    config.default_daily_generation_limit,
                    config.default_active_job_limit,
                    self.clock(),
                ),
            )
            self._audit(connection, None, "administrator.bootstrap", user_id)

    def require_active_member(self, user_id, *, connection=None):
        """Use the caller's write transaction for qualification AND current quota."""
        if connection is None:
            with self.connection() as owned:
                return self.require_active_member(user_id, connection=owned)
        row = connection.execute(
            f"SELECT {MEMBER_COLUMNS} FROM wb_auth_members WHERE user_id=?", (user_id,)
        ).fetchone()
        if row is None:
            raise AuthError(401, "authentication_required", "请使用 GitHub 登录。")
        member = _member(row)
        if member.status != "active":
            raise AuthError(403, "member_disabled", "账号已停用，请联系管理员。")
        return member

    def _admin(self, connection, user_id):
        member = self.require_active_member(user_id, connection=connection)
        if not member.is_admin:
            raise AuthError(403, "admin_required", "此操作需要管理员权限。")
        return member

    def begin_oauth(self, state, binding, verifier, return_to, seconds):
        with self.transaction() as connection:
            connection.execute("DELETE FROM wb_auth_oauth WHERE expires_at<=?", (self.clock(),))
            connection.execute(
                "INSERT INTO wb_auth_oauth VALUES (?,?,?,?,?)",
                (
                    fingerprint(state),
                    fingerprint(binding),
                    verifier,
                    return_to,
                    self.clock() + seconds,
                ),
            )

    def consume_oauth(self, state, binding):
        import hmac

        with self.transaction() as connection:
            row = connection.execute(
                "SELECT binding_hash,verifier,return_to,expires_at FROM wb_auth_oauth WHERE state_hash=?",
                (fingerprint(state),),
            ).fetchone()
            if (
                row is None
                or not hmac.compare_digest(row[0], fingerprint(binding))
                or row[3] <= self.clock()
            ):
                raise AuthError(400, "oauth_failed", "本次登录未完成，请重新登录。")
            connection.execute(
                "DELETE FROM wb_auth_oauth WHERE state_hash=?", (fingerprint(state),)
            )
            return row[1], row[2]

    def create_session(self, identity, absolute_seconds):
        token = secrets.token_urlsafe(32)
        now = self.clock()
        with self.transaction() as connection:
            row = connection.execute(
                f"SELECT {MEMBER_COLUMNS} FROM wb_auth_members WHERE github_id=?",
                (identity.github_id,),
            ).fetchone()
            if row is None:
                self._audit(connection, None, "login", result="member_not_allowed")
                # Commit the safe rejection audit before returning the error.
                error = AuthError(
                    403,
                    "member_not_allowed",
                    "尚未开通研究权限，请联系管理员。",
                    github_login=identity.github_login,
                )
            elif row[4] != "active":
                self._audit(connection, row[0], "login", result="member_disabled")
                error = AuthError(
                    403,
                    "member_disabled",
                    "账号已停用，请联系管理员。",
                    github_login=identity.github_login,
                )
            else:
                connection.execute(
                    "UPDATE wb_auth_members SET github_login=?,last_login_at=? WHERE user_id=?",
                    (identity.github_login, now, row[0]),
                )
                connection.execute("DELETE FROM wb_auth_sessions WHERE expires_at<=?", (now,))
                connection.execute(
                    "INSERT INTO wb_auth_sessions VALUES (?,?,?,?,?,NULL,NULL)",
                    (fingerprint(token), row[0], now, now, now + absolute_seconds),
                )
                self._audit(connection, row[0], "login", row[0])
                error = None
        if error is not None:
            raise error
        return token

    def authenticate(self, token, idle_seconds):
        now = self.clock()
        with self.transaction() as connection:
            session = connection.execute(
                "SELECT user_id,last_seen_at,expires_at,revoked_at FROM wb_auth_sessions WHERE token_hash=?",
                (fingerprint(token),),
            ).fetchone()
            if session is None:
                raise AuthError(401, "session_expired", "登录已过期，请重新登录。")
            member = self.require_active_member(session[0], connection=connection)
            if session[3] is not None:
                raise AuthError(401, "session_revoked", "已退出登录，请重新登录。")
            if session[2] <= now or session[1] + idle_seconds <= now:
                raise AuthError(401, "session_expired", "登录已过期，请重新登录。")
            connection.execute(
                "UPDATE wb_auth_sessions SET last_seen_at=? WHERE token_hash=?",
                (now, fingerprint(token)),
            )
            return member, min(session[2], now + idle_seconds)

    def revoke(self, token, *, all_sessions=False):
        now = self.clock()
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT user_id FROM wb_auth_sessions WHERE token_hash=?", (fingerprint(token),)
            ).fetchone()
            if not row:
                return
            if all_sessions:
                connection.execute(
                    "UPDATE wb_auth_sessions SET revoked_at=?,revoke_reason='logout_all' WHERE user_id=? AND revoked_at IS NULL",
                    (now, row[0]),
                )
            else:
                connection.execute(
                    "UPDATE wb_auth_sessions SET revoked_at=?,revoke_reason='logout' WHERE token_hash=? AND revoked_at IS NULL",
                    (now, fingerprint(token)),
                )
            self._audit(connection, row[0], "logout_all" if all_sessions else "logout", row[0])

    def invitation(self, actor, identity, seconds):
        token = secrets.token_urlsafe(32)
        with self.transaction() as connection:
            self._admin(connection, actor)
            connection.execute(
                "DELETE FROM wb_auth_invitations WHERE expires_at<=?", (self.clock(),)
            )
            connection.execute(
                "INSERT INTO wb_auth_invitations VALUES (?,?,?,?,?)",
                (
                    fingerprint(token),
                    actor,
                    identity.github_id,
                    identity.github_login,
                    self.clock() + seconds,
                ),
            )
        return token

    def admit(self, actor, token, config):
        with self.transaction() as connection:
            self._admin(connection, actor)
            invitation = connection.execute(
                "SELECT github_id,github_login FROM wb_auth_invitations WHERE token_hash=? AND actor_user_id=? AND expires_at>?",
                (fingerprint(token), actor, self.clock()),
            ).fetchone()
            if not invitation:
                raise AuthError(
                    409, "invitation_expired", "成员确认已失效，请重新查询并核对 GitHub 身份。"
                )
            connection.execute(
                "DELETE FROM wb_auth_invitations WHERE token_hash=?", (fingerprint(token),)
            )
            row = connection.execute(
                f"SELECT {MEMBER_COLUMNS} FROM wb_auth_members WHERE github_id=?", (invitation[0],)
            ).fetchone()
            if row:
                return _member(row)
            user_id = str(uuid4())
            connection.execute(
                "INSERT INTO wb_auth_members VALUES (?,?,?,0,'active',?,?,?,NULL)",
                (
                    user_id,
                    *invitation,
                    config.default_daily_generation_limit,
                    config.default_active_job_limit,
                    self.clock(),
                ),
            )
            self._audit(connection, actor, "member.admit", user_id)
            return self.require_active_member(user_id, connection=connection)

    def list_members(self, actor, *, limit=100, offset=0):
        with self.connection() as connection:
            self._admin(connection, actor)
            rows = connection.execute(
                f"SELECT {MEMBER_COLUMNS},created_at,last_login_at FROM wb_auth_members ORDER BY created_at,user_id LIMIT ? OFFSET ?",
                (limit + 1, offset),
            ).fetchall()
            return {
                "members": [
                    {**_member(row).public(), "created_at": row[7], "last_login_at": row[8]}
                    for row in rows[:limit]
                ],
                "next_offset": offset + limit if len(rows) > limit else None,
            }

    def update_member(self, actor, user_id, changes):
        with self.transaction() as connection:
            self._admin(connection, actor)
            row = connection.execute(
                f"SELECT {MEMBER_COLUMNS} FROM wb_auth_members WHERE user_id=?", (user_id,)
            ).fetchone()
            if not row:
                raise AuthError(404, "member_not_found", "成员不存在。")
            if (
                row[3]
                and changes.get("status") == "disabled"
                and connection.execute(
                    "SELECT count(*) FROM wb_auth_members WHERE is_admin=1 AND status='active'"
                ).fetchone()[0]
                <= 1
            ):
                raise AuthError(409, "last_admin", "不能停用最后一位可用管理员。")
            # Column names are a fixed allowlist, never supplied by a request.
            allowed = {"status", "daily_generation_limit", "active_job_limit"}
            if not changes or changes.keys() - allowed:
                raise ValueError("invalid membership change")
            for name, value in changes.items():
                connection.execute(
                    f"UPDATE wb_auth_members SET {name}=? WHERE user_id=?", (value, user_id)
                )
            if changes.get("status") == "disabled":
                connection.execute(
                    "UPDATE wb_auth_sessions SET revoked_at=?,revoke_reason='disabled' WHERE user_id=? AND revoked_at IS NULL",
                    (self.clock(), user_id),
                )
            self._audit(connection, actor, "member.update", user_id)
            return _member(
                connection.execute(
                    f"SELECT {MEMBER_COLUMNS} FROM wb_auth_members WHERE user_id=?", (user_id,)
                ).fetchone()
            )

    def notice(self, code, login, seconds):
        if code not in {
            "oauth_failed",
            "member_not_allowed",
            "member_disabled",
            "github_unavailable",
        }:
            code, login = "oauth_failed", None
        token = secrets.token_urlsafe(32)
        with self.transaction() as connection:
            connection.execute("DELETE FROM wb_auth_notices WHERE expires_at<=?", (self.clock(),))
            self._audit(connection, None, "oauth.callback", result=code)
            connection.execute(
                "INSERT INTO wb_auth_notices VALUES (?,?,?,?)",
                (fingerprint(token), code, login, self.clock() + seconds),
            )
        return token

    def consume_notice(self, token):
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT code,github_login FROM wb_auth_notices WHERE token_hash=? AND expires_at>?",
                (fingerprint(token), self.clock()),
            ).fetchone()
            connection.execute(
                "DELETE FROM wb_auth_notices WHERE token_hash=?", (fingerprint(token),)
            )
            return row
