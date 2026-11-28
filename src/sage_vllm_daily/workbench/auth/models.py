"""Identity and policy values shared with the private research module."""

import re
from dataclasses import asdict, dataclass, field
from urllib.parse import unquote, urlsplit

from fastapi import HTTPException

LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z")
SECRET = re.compile(r"[A-Za-z0-9_-]{43}\Z")


class AuthError(HTTPException):
    """Only fixed, safe messages may cross the HTTP boundary."""

    def __init__(self, status_code, code, message, **safe_fields):
        super().__init__(
            status_code,
            {"code": code, "message": message, **safe_fields},
            headers={"Cache-Control": "no-store", "Vary": "Cookie"},
        )


@dataclass(frozen=True)
class GitHubIdentity:
    github_id: int
    github_login: str

    def __post_init__(self):
        if type(self.github_id) is not int or not 0 < self.github_id < 2**63:
            raise ValueError("invalid GitHub identity")
        if not isinstance(self.github_login, str) or not LOGIN.fullmatch(self.github_login):
            raise ValueError("invalid GitHub identity")

    def public(self):
        return asdict(self)


@dataclass(frozen=True)
class CurrentMember:
    user_id: str
    github_id: int
    github_login: str
    is_admin: bool
    status: str
    daily_generation_limit: int
    active_job_limit: int

    def public(self):
        return asdict(self)


@dataclass(frozen=True)
class AuthConfig:
    workbench_origin: str
    github_client_id: str = ""
    github_client_secret: str = field(default="", repr=False)
    bootstrap_github_id: int | None = None
    development_http: bool = False
    session_absolute_seconds: int = 7 * 86400
    session_idle_seconds: int = 86400
    oauth_seconds: int = 600
    invitation_seconds: int = 300
    notice_seconds: int = 120
    default_daily_generation_limit: int = 5
    default_active_job_limit: int = 1
    login_return_path: str = "/research"

    def __post_init__(self):
        parsed = urlsplit(self.workbench_origin)
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or self.workbench_origin != f"{parsed.scheme}://{parsed.netloc}"
            or any(c.isspace() or c in "*;'<>\\" for c in self.workbench_origin)
        ):
            raise ValueError("workbench_origin must be one exact origin")
        # Parsing the port also rejects malformed authorities.
        _ = parsed.port
        if self.development_http:
            if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
                raise ValueError("development HTTP is restricted to loopback")
        elif parsed.scheme != "https":
            raise ValueError("HTTPS is required")
        for value in (
            self.session_absolute_seconds,
            self.session_idle_seconds,
            self.oauth_seconds,
            self.invitation_seconds,
            self.notice_seconds,
        ):
            if type(value) is not int or value <= 0:
                raise ValueError("authentication lifetimes must be positive seconds")
        if not 0 <= self.default_daily_generation_limit <= 100000:
            raise ValueError("invalid default daily generation limit")
        if not 1 <= self.default_active_job_limit <= 100:
            raise ValueError("invalid default active job limit")
        if self.bootstrap_github_id is not None and (
            type(self.bootstrap_github_id) is not int or not 0 < self.bootstrap_github_id < 2**63
        ):
            raise ValueError("bootstrap administrator must use a stable GitHub ID")
        if safe_return_to(self.login_return_path) != self.login_return_path:
            raise ValueError("login_return_path must be a safe local path")

    @property
    def configured(self):
        return bool(
            self.github_client_id and self.github_client_secret and self.bootstrap_github_id
        )

    @property
    def cookie_prefix(self):
        return "workbench_" if self.development_http else "__Host-workbench_"

    @property
    def callback_url(self):
        return self.workbench_origin + "/auth/github/callback"


def safe_return_to(value, default="/research"):
    if not isinstance(value, str) or len(value) > 2048:
        return default
    decoded = value
    for _ in range(3):
        decoded = unquote(decoded)
    try:
        parsed = urlsplit(decoded)
    except ValueError:
        return default
    if (
        not value.startswith("/")
        or not decoded.startswith("/")
        or decoded.startswith("//")
        or parsed.scheme
        or parsed.netloc
        or any(ord(c) < 33 or ord(c) == 127 or c == "\\" for c in decoded)
    ):
        return default
    return value


def github_login(value):
    if value.startswith("https://github.com/"):
        parsed = urlsplit(value)
        if parsed.query or parsed.fragment:
            raise ValueError("invalid GitHub login")
        value = parsed.path.strip("/")
    if not LOGIN.fullmatch(value):
        raise ValueError("invalid GitHub login")
    return value
