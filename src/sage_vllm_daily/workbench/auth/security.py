"""Same-origin, CSRF and logging protection for the composing application."""

import hashlib
import hmac
from urllib.parse import urlsplit

from starlette.responses import JSONResponse

from .models import SECRET, AuthError


def fingerprint(secret):
    return hashlib.sha256(secret.encode("ascii")).hexdigest()


def csrf_token(session_secret):
    return hmac.new(
        session_secret.encode("ascii"), b"workbench-csrf-v1", hashlib.sha256
    ).hexdigest()


def cookie(request, name):
    values = []
    for header in request.headers.getlist("cookie"):
        for part in header.split(";"):
            key, sep, value = part.strip().partition("=")
            if sep and key == name:
                values.append(value)
    if len(values) == 1 and SECRET.fullmatch(values[0]):
        return values[0]
    return None


def check_host(request, config):
    if request.headers.getlist("host") != [urlsplit(config.workbench_origin).netloc]:
        raise AuthError(400, "invalid_host", "请通过固定研究工作台地址访问。")


def check_csrf(request, config, session_secret):
    origins = request.headers.getlist("origin")
    tokens = request.headers.getlist("x-csrf-token")
    if (
        origins != [config.workbench_origin]
        or request.headers.get("sec-fetch-site") == "cross-site"
        or len(tokens) != 1
        or len(tokens[0]) != 64
        or not hmac.compare_digest(tokens[0], csrf_token(session_secret))
    ):
        raise AuthError(403, "csrf_failed", "请求验证未通过，请刷新页面后重试。")


class AuthSecurityMiddleware:
    """Install outside the routers; proxies must separately omit auth query strings.

    Uvicorn keeps the original ASGI scope for its access log. Scrub that scope's
    callback query, while a private copy carries it only to the callback handler.
    Also configure uvicorn access_log=False: other servers and upstream proxies
    need their own safe logging policy.
    """

    def __init__(self, app, config):
        self.app = app
        self.config = config

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        protected = path.startswith(("/auth/", "/api/"))
        inner = scope
        if path.startswith("/auth/"):
            inner = dict(scope)
            scope["query_string"] = b""
        if protected:
            hosts = [v.decode("latin1") for k, v in scope["headers"] if k.lower() == b"host"]
            if hosts != [urlsplit(self.config.workbench_origin).netloc]:
                response = JSONResponse(
                    {
                        "detail": {
                            "code": "invalid_host",
                            "message": "请通过固定研究工作台地址访问。",
                        }
                    },
                    status_code=400,
                    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
                )
                return await response(scope, receive, send)

        async def safe_send(message):
            if protected and message["type"] == "http.response.start":
                replace = {b"cache-control", b"referrer-policy", b"x-content-type-options"}
                message["headers"] = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() not in replace
                ] + [
                    (b"cache-control", b"no-store"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"x-content-type-options", b"nosniff"),
                ]
            await send(message)

        await self.app(inner, receive, safe_send)
