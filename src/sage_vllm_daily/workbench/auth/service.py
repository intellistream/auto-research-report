"""Composable routes and mandatory session dependencies, without a second app."""

import asyncio
import base64
import hashlib
import secrets
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .github import GitHubClient, GitHubUnavailable
from .models import SECRET, AuthError, CurrentMember, GitHubIdentity, github_login, safe_return_to
from .security import AuthSecurityMiddleware, check_csrf, check_host, cookie, csrf_token


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Resolve(_Input):
    github_login: str = Field(min_length=1, max_length=256)

    @field_validator("github_login")
    @classmethod
    def valid_login(cls, value):
        return github_login(value)


class _Confirm(_Input):
    confirmation_token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class _Membership(_Input):
    status: Literal["active", "disabled"] | None = None
    daily_generation_limit: int | None = Field(default=None, ge=0, le=100000)
    active_job_limit: int | None = Field(default=None, ge=1, le=100)

    @field_validator("*")
    @classmethod
    def not_null(cls, value):
        if value is None:
            raise ValueError("a supplied membership value cannot be null")
        return value


async def _body(request, model):
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "application/json"
    ):
        raise AuthError(415, "json_required", "请使用 JSON 提交。")
    data = bytearray()
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                if len(data) + len(chunk) > 4096:
                    raise AuthError(413, "input_too_large", "请求内容过长。")
                data.extend(chunk)
    except TimeoutError:
        raise AuthError(408, "input_timeout", "提交超时，请重试。") from None
    try:
        return model.model_validate_json(data)
    except ValidationError:
        # Default validation responses can echo secrets or arbitrary supplied text.
        raise AuthError(422, "input_invalid", "提交内容无效，请核对后重试。") from None


def _service(request):
    service = getattr(request.app.state, "workbench_auth", None)
    if not isinstance(service, AuthService):
        raise AuthError(503, "auth_unavailable", "登录服务尚未配置完成，请联系管理员。")
    return service


def require_member(request: Request) -> CurrentMember:
    """Use on EVERY research read/download/write; unsafe requests also check CSRF."""
    member, _, token = _service(request).authenticate_request(request)
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        check_csrf(request, _service(request).config, token)
    return member


def require_admin(request: Request) -> CurrentMember:
    member = require_member(request)
    if not member.is_admin:
        raise AuthError(403, "admin_required", "此操作需要管理员权限。")
    return member


class AuthService:
    def __init__(self, config, store, github=None):
        self.config = config
        self.store = store
        self.github = github if github is not None else GitHubClient(config)
        self.initialized = False
        self.router = self._router()

    def initialize(self):
        self.store.initialize()
        if self.config.configured:
            self.store.bootstrap_admin(self.config)
        self.initialized = True

    def install(self, app):
        """Convenience for T04; it still owns the app, startup and all research wiring."""
        self.initialize()
        app.state.workbench_auth = self
        app.include_router(self.router)
        app.add_middleware(AuthSecurityMiddleware, config=self.config)

    def ensure_available(self, request):
        if not self.initialized or not self.config.configured:
            raise AuthError(503, "auth_unavailable", "登录服务尚未配置完成，请联系管理员。")
        check_host(request, self.config)

    def _name(self, kind):
        return self.config.cookie_prefix + kind

    def _set_cookie(self, response, kind, value, seconds):
        response.set_cookie(
            self._name(kind),
            value,
            max_age=seconds,
            path="/",
            secure=not self.config.development_http,
            httponly=True,
            samesite="lax",
        )

    def _clear_cookie(self, response, kind):
        response.delete_cookie(
            self._name(kind),
            path="/",
            secure=not self.config.development_http,
            httponly=True,
            samesite="lax",
        )

    def authenticate_request(self, request):
        self.ensure_available(request)
        token = cookie(request, self._name("session"))
        if token is None:
            raise AuthError(401, "authentication_required", "请使用 GitHub 登录。")
        member, expires_at = self.store.authenticate(token, self.config.session_idle_seconds)
        return member, expires_at, token

    def _failure(self, code, return_to, login=None):
        response = RedirectResponse(
            safe_return_to(return_to, self.config.login_return_path), status_code=303
        )
        self._set_cookie(
            response,
            "notice",
            self.store.notice(code, login, self.config.notice_seconds),
            self.config.notice_seconds,
        )
        self._clear_cookie(response, "oauth")
        self._clear_cookie(response, "session")
        return response

    def _router(self):
        router = APIRouter(include_in_schema=False)

        @router.get("/auth/github/login")
        async def login(request: Request):
            self.ensure_available(request)
            previous = cookie(request, self._name("session"))
            if previous:
                self.store.revoke(previous)
            state, binding, verifier = (secrets.token_urlsafe(32) for _ in range(3))
            return_to = safe_return_to(
                request.query_params.get("return_to"), self.config.login_return_path
            )
            self.store.begin_oauth(state, binding, verifier, return_to, self.config.oauth_seconds)
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
                .decode("ascii")
                .rstrip("=")
            )
            response = RedirectResponse(
                self.github.authorization_url(state, challenge), status_code=302
            )
            self._set_cookie(response, "oauth", binding, self.config.oauth_seconds)
            self._clear_cookie(response, "session")
            self._clear_cookie(response, "notice")
            return response

        @router.get("/auth/github/callback")
        async def callback(request: Request):
            self.ensure_available(request)
            return_to = self.config.login_return_path
            binding = cookie(request, self._name("oauth"))
            states = request.query_params.getlist("state")
            if not binding or len(states) != 1 or not SECRET.fullmatch(states[0]):
                return self._failure("oauth_failed", return_to)
            try:
                verifier, return_to = self.store.consume_oauth(states[0], binding)
                codes = request.query_params.getlist("code")
                if (
                    request.query_params.getlist("error")
                    or len(codes) != 1
                    or not 1 <= len(codes[0]) <= 1024
                    or not codes[0].isascii()
                    or any(ord(c) < 33 or ord(c) > 126 for c in codes[0])
                ):
                    return self._failure("oauth_failed", return_to)
                identity = await self.github.identity_from_code(codes[0], verifier)
                if not isinstance(identity, GitHubIdentity):
                    raise GitHubUnavailable()
                token = self.store.create_session(identity, self.config.session_absolute_seconds)
            except AuthError as error:
                return self._failure(
                    error.detail["code"], return_to, error.detail.get("github_login")
                )
            except GitHubUnavailable:
                return self._failure("github_unavailable", return_to)
            response = RedirectResponse(return_to, status_code=303)
            self._set_cookie(response, "session", token, self.config.session_absolute_seconds)
            self._clear_cookie(response, "oauth")
            self._clear_cookie(response, "notice")
            return response

        @router.get("/api/session")
        async def session(request: Request):
            self.ensure_available(request)
            notice = cookie(request, self._name("notice"))
            if notice:
                value = self.store.consume_notice(notice)
                if value:
                    code, login = value
                    messages = {
                        "oauth_failed": (401, "本次登录未完成，请重新登录。"),
                        "github_unavailable": (503, "GitHub 登录暂不可用，请稍后重试。"),
                        "member_not_allowed": (403, "尚未开通研究权限，请联系管理员。"),
                        "member_disabled": (403, "账号已停用，请联系管理员。"),
                    }
                    status, message = messages[code]
                    detail = {"code": code, "message": message}
                    if login:
                        detail["github_login"] = login
                    response = JSONResponse({"detail": detail}, status_code=status)
                    self._clear_cookie(response, "notice")
                    return response
            member, expires_at, token = self.authenticate_request(request)
            return JSONResponse(
                {
                    "authenticated": True,
                    "member": member.public(),
                    "csrf_token": csrf_token(token),
                    "expires_at": datetime.fromtimestamp(expires_at, timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z"),
                },
                headers={"Cache-Control": "no-store", "Vary": "Cookie"},
            )

        @router.post("/api/session/logout", status_code=204)
        async def logout(request: Request, member: CurrentMember = Depends(require_member)):
            self.store.revoke(cookie(request, self._name("session")))
            response = Response(status_code=204)
            self._clear_cookie(response, "session")
            return response

        @router.post("/api/session/logout-all", status_code=204)
        async def logout_all(request: Request, member: CurrentMember = Depends(require_member)):
            self.store.revoke(cookie(request, self._name("session")), all_sessions=True)
            response = Response(status_code=204)
            self._clear_cookie(response, "session")
            return response

        @router.get("/api/admin/members")
        async def members(
            member: CurrentMember = Depends(require_admin),
            limit: int = Query(100, ge=1, le=100),
            offset: int = Query(0, ge=0, le=1000000),
        ):
            return self.store.list_members(member.user_id, limit=limit, offset=offset)

        @router.post("/api/admin/members/resolve")
        async def resolve(request: Request, member: CurrentMember = Depends(require_admin)):
            body = await _body(request, _Resolve)
            try:
                identity = await self.github.resolve_identity(body.github_login)
                if not isinstance(identity, GitHubIdentity):
                    raise GitHubUnavailable()
            except GitHubUnavailable:
                raise AuthError(
                    503, "github_unavailable", "GitHub 身份查询失败，请稍后重试。"
                ) from None
            token = self.store.invitation(member.user_id, identity, self.config.invitation_seconds)
            return {
                "identity": identity.public(),
                "confirmation_token": token,
                "expires_in": self.config.invitation_seconds,
            }

        @router.post("/api/admin/members")
        async def admit(request: Request, member: CurrentMember = Depends(require_admin)):
            body = await _body(request, _Confirm)
            return {
                "member": self.store.admit(
                    member.user_id, body.confirmation_token, self.config
                ).public()
            }

        @router.patch("/api/admin/members/{user_id}")
        async def update(
            user_id: str, request: Request, member: CurrentMember = Depends(require_admin)
        ):
            body = await _body(request, _Membership)
            changes = body.model_dump(exclude_unset=True)
            if not changes:
                raise AuthError(422, "input_invalid", "请选择需要修改的资格或额度。")
            return {"member": self.store.update_member(member.user_id, user_id, changes).public()}

        return router
