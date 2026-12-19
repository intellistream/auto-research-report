"""Independent Agent HTTP factory; importing this module starts no services.

Use uvicorn sage_vllm_daily.topics.agent_app:create_app_from_env --factory.
Execution is supplied by a separate worker; this module never imports the human
API or research pipeline. Quantity limits and HTTP rate limits default to off.
"""

import asyncio
import inspect
import json
import os
import re
from collections.abc import Awaitable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from .agent_auth import AgentKeyRegistry
from .agent_jobs import MAX_SECONDS, _seconds
from .agent_storage import (
    AgentCapacityExceeded,
    AgentIdempotencyConflict,
    AgentJobNotFound,
    AgentQuotaExceeded,
    AgentReportNotReady,
    AgentResearchStore,
)
from .agent_wallet import BUDGET_KEYS, AgentWallet, WalletSettings, budget_enabled
from .agent_webhook import OutboxDispatcher, WebhookRegistry

MAX_REQUEST_BODY_BYTES = 2048
MAX_REQUEST_BODY_SECONDS = 10
JOBS_URL = "/api/agent/research/jobs"
DEFAULT_MODEL_SIGNATURE = "opencode-go/deepseek-v4.1-flash"
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_ERRORS = {
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    405: "Method Not Allowed",
    408: "Request Timeout",
    409: "Conflict",
    413: "Payload Too Large",
    415: "Unsupported Media Type",
    422: "Unprocessable Entity",
    429: "Too Many Requests",
    500: "Internal Server Error",
    503: "Service Unavailable",
}


class AgentWorker(Protocol):
    """Bounded sync/async hooks; an optional lock hook authorizes startup recovery."""

    def start(self) -> None | Awaitable[None]: ...

    def stop(self) -> None | Awaitable[None]: ...


class _SubmissionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    query: str = Field(min_length=2, max_length=120)
    days: int = Field(default=30, ge=7, le=365)
    webhook_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

    @field_validator("query")
    @classmethod
    def utf8_query(cls, value):
        value.encode("utf-8")  # Reject lone surrogates before SQLite encoding.
        return value


class _JSONResponse(JSONResponse):
    def render(self, content):
        # Preserve the store's JSON-native values, including escaped lone
        # surrogates in future quality fields, without emitting invalid UTF-8.
        return json.dumps(
            content, ensure_ascii=True, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")


def _error_response(status_code, headers=None):
    return _JSONResponse(
        {"detail": _ERRORS.get(status_code, "Request failed")},
        status_code=status_code,
        headers=headers,
    )


def _header_values(request, header):
    return [
        value.decode("latin-1")
        for name, value in request.scope["headers"]
        if name.lower() == header
    ]


def _idempotency_key(request):
    values = _header_values(request, b"idempotency-key")
    if not values:
        return None
    if len(values) != 1 or not re.fullmatch(r"[\x21-\x7e]{1,128}", values[0]):
        raise HTTPException(422)
    return values[0]


def _unique_fields(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError
        result[name] = value
    return result


async def _parameters(request: Request) -> _SubmissionBody:
    types = _header_values(request, b"content-type")
    if len(types) != 1 or types[0].lower() not in {
        "application/json",
        "application/json; charset=utf-8",
    }:
        raise HTTPException(415)
    lengths = _header_values(request, b"content-length")
    if len(lengths) > 1:
        raise HTTPException(400)
    if lengths:
        if not re.fullmatch(r"[0-9]+", lengths[0]):
            raise HTTPException(400)
        # Do not convert an unbounded client-supplied integer.
        length = lengths[0].lstrip("0") or "0"
        if len(length) > 4 or int(length) > MAX_REQUEST_BODY_BYTES:
            raise HTTPException(413)
    body = bytearray()
    try:
        # One deadline for the entire stream, not a fresh timeout per chunk.
        async with asyncio.timeout(MAX_REQUEST_BODY_SECONDS):
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_REQUEST_BODY_BYTES:
                    raise HTTPException(413)
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408) from None
    except ClientDisconnect:
        raise HTTPException(400) from None
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
        return _SubmissionBody.model_validate(data)
    except (ValueError, RecursionError):
        raise HTTPException(422) from None


def _job_id(value):
    if not _UUID.fullmatch(value):
        raise HTTPException(404)
    return str(UUID(value))


def _iso8601(value):
    if value is None:
        return None
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


async def _worker_hook(hook):
    result = await run_in_threadpool(hook)
    if inspect.isawaitable(result):
        await result


def create_agent_app(
    data_dir: str | Path = "data/agent-research",
    *,
    store: AgentResearchStore | None = None,
    auth: AgentKeyRegistry | None = None,
    worker: AgentWorker | None = None,
    model_signature: str = DEFAULT_MODEL_SIGNATURE,
    cache_version: str = "1",
    max_seconds: int | float = 600,
    model_attempts_per_job: int = 10,
    max_queued: int | None = None,
    max_active_per_key: int | None = None,
    max_per_hour_per_key: int | None = None,
    max_per_day_per_key: int | None = None,
    max_global_per_day: int | None = None,
    wallet: AgentWallet | None = None,
    webhooks: WebhookRegistry | None = None,
    webhook_dispatcher: OutboxDispatcher | None = None,
) -> FastAPI:
    """Create only machine routes. Injected stores own their quota configuration."""
    _seconds(max_seconds, maximum=MAX_SECONDS)
    if worker is not None and hasattr(worker, "max_seconds"):
        if _seconds(worker.max_seconds, maximum=MAX_SECONDS) != max_seconds:
            raise ValueError("Agent worker execution limit must match max_seconds")
    if any(
        not isinstance(value, str) or not value.strip()
        for value in (model_signature, cache_version)
    ):
        raise ValueError("Agent model signature and cache version are required")
    if store is None:
        store = AgentResearchStore(
            data_dir,
            max_queued=max_queued,
            max_active_per_key=max_active_per_key,
            max_per_hour_per_key=max_per_hour_per_key,
            max_per_day_per_key=max_per_day_per_key,
            max_global_per_day=max_global_per_day,
            model_attempts_per_job=model_attempts_per_job,
        )
    auth = AgentKeyRegistry.from_env() if auth is None else auth
    webhooks = WebhookRegistry() if webhooks is None else webhooks

    @asynccontextmanager
    async def lifespan(app):
        acquire = getattr(worker, "acquire_instance_lock", None)
        cleanup_worker = False
        cleanup_dispatcher = False
        try:
            if acquire is not None:
                cleanup_worker = True
                await _worker_hook(acquire)
                # Only the instance that acquired execution ownership may
                # recover interrupted work. HTTP-only instances and stubs
                # without a lock hook must leave running jobs alone.
                if wallet is None:
                    await run_in_threadpool(store.recover_orphaned_running)
                else:
                    await run_in_threadpool(store.recover_orphaned_running, paid_execution=True)
            cleanup_worker = True
            if worker is not None:
                await _worker_hook(worker.start)
            if webhook_dispatcher is not None:
                cleanup_dispatcher = True
                await _worker_hook(webhook_dispatcher.start)
            yield
        finally:
            try:
                if webhook_dispatcher is not None and cleanup_dispatcher:
                    await _worker_hook(webhook_dispatcher.stop)
            finally:
                if worker is not None and cleanup_worker:
                    await _worker_hook(worker.stop)

    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        default_response_class=_JSONResponse,
        redirect_slashes=False,
        lifespan=lifespan,
    )
    app.state.store = store
    app.state.auth = auth
    app.state.worker = worker
    app.state.max_seconds = max_seconds
    app.state.wallet = wallet
    app.state.webhook_dispatcher = webhook_dispatcher

    @app.middleware("http")
    async def secure_response(request, call_next):
        try:
            response = await call_next(request)
        except Exception:
            # Do not let exceptions reach the server's traceback logger, or
            # expose exception text (which may contain paths or request data).
            response = _error_response(500)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, error):
        headers = {
            name: value
            for name, value in (error.headers or {}).items()
            if name.lower() in {"www-authenticate", "retry-after", "allow"}
        }
        return _error_response(error.status_code, headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        return _error_response(422)

    def limits(job):
        return {
            "maxSeconds": max_seconds,
            "maxModelAttempts": job["modelAttemptsReserved"],
        }

    @app.post(JOBS_URL, status_code=202)
    async def submit(request: Request, owner_key_id: str = Depends(auth)):
        idempotency_key = _idempotency_key(request)
        parameters = await _parameters(request)
        if (
            parameters.webhook_id is not None
            and webhooks.get(owner_key_id, parameters.webhook_id) is None
        ):
            raise HTTPException(422)
        try:
            result = await run_in_threadpool(
                store.submit_job,
                parameters.query,
                parameters.days,
                owner_key_id=owner_key_id,
                model_signature=model_signature,
                cache_version=cache_version,
                idempotency_key=idempotency_key,
                webhook_id=parameters.webhook_id,
            )
        except AgentIdempotencyConflict:
            raise HTTPException(409) from None
        except AgentQuotaExceeded as error:
            raise HTTPException(429, headers={"Retry-After": str(error.retry_after)}) from None
        except AgentCapacityExceeded as error:
            raise HTTPException(503, headers={"Retry-After": str(error.retry_after)}) from None
        except ValueError:
            raise HTTPException(422) from None
        job = result.job
        status_url = f"{JOBS_URL}/{job['id']}"
        return _JSONResponse(
            {
                "id": job["id"],
                "status": job["status"],
                "cached": result.cached,
                "idempotentReplay": result.idempotent_replay,
                "createdAt": _iso8601(job["createdAt"]),
                "statusUrl": status_url,
                "limits": limits(job),
            },
            status_code=202,
            headers={"Location": status_url},
        )

    @app.get(JOBS_URL + "/{job_id}")
    def detail(job_id: str, owner_key_id: str = Depends(auth)):
        try:
            job = store.get_job(_job_id(job_id), owner_key_id=owner_key_id)
        except AgentJobNotFound:
            raise HTTPException(404) from None
        response = {
            "id": job["id"],
            "status": job["status"],
            "stage": job["stage"],
            "createdAt": _iso8601(job["createdAt"]),
            "updatedAt": _iso8601(job["updatedAt"]),
            "finishedAt": _iso8601(job["finishedAt"]),
            "retryable": job["retryable"],
            "errorCode": job["errorCode"],
            "limits": limits(job),
        }
        if "cached" in job:
            response["cached"] = job["cached"]
        if job["status"] == "complete":
            response.update(
                quality=job["quality"],
                sourceCommit=job["sourceCommit"],
                reports={
                    "markdown": f"{JOBS_URL}/{job['id']}/report.md",
                    "json": f"{JOBS_URL}/{job['id']}/report.json",
                },
            )
        delivery = store.webhook_delivery(job["id"], owner_key_id=owner_key_id)
        if delivery is not None:
            response["webhook"] = delivery
        return response

    def artifact(job_id, owner_key_id, fmt):
        try:
            content = store.read_report_artifact(
                _job_id(job_id), owner_key_id=owner_key_id, fmt=fmt
            )
        except AgentJobNotFound:
            raise HTTPException(404) from None
        except AgentReportNotReady:
            raise HTTPException(409) from None
        content_type = "text/markdown" if fmt == "md" else "application/json"
        return Response(content, headers={"Content-Type": f"{content_type}; charset=utf-8"})

    @app.get(JOBS_URL + "/{job_id}/report.md")
    def markdown(job_id: str, owner_key_id: str = Depends(auth)):
        return artifact(job_id, owner_key_id, "md")

    @app.get(JOBS_URL + "/{job_id}/report.json")
    def report_json(job_id: str, owner_key_id: str = Depends(auth)):
        return artifact(job_id, owner_key_id, "json")

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.get("/readyz")
    def ready():
        if not auth.configured:
            raise HTTPException(503)
        if webhook_dispatcher is not None and not webhook_dispatcher.ready():
            raise HTTPException(503)
        if wallet is not None:
            try:
                if worker is None or not worker.ready() or not wallet.ready():
                    raise HTTPException(503)
            except Exception:
                raise HTTPException(503) from None
        try:
            # Public store read, without counts, mutations, or a tenant's data.
            store.get_job(str(UUID(int=0)), owner_key_id="readiness")
        except AgentJobNotFound:
            pass
        except Exception:
            raise HTTPException(503) from None
        return {"status": "ok"}

    return app


def _env_int(name, default):
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        if not re.fullmatch(r"[0-9]+", raw) or int(raw) <= 0:
            raise ValueError
        return int(raw)
    except ValueError:
        raise ValueError("Invalid Agent service configuration") from None


def create_app_from_env(*, worker: AgentWorker | None = None) -> FastAPI:
    """Environment factory for deployment or an S2d-supplied worker.

    AGENT_RESEARCH_DATA_DIR defaults to data/agent-research. MAX_* quantity
    limits are disabled when unset/empty; configured values must be positive.
    Authentication comes only from AGENT_RESEARCH_API_KEYS.
    """
    from .agent_jobs import DEFAULT_SOURCE_COMMIT, AgentResearchWorker

    enabled = budget_enabled()
    webhooks = WebhookRegistry.from_env()
    wallet = None
    signature = os.environ.get("AGENT_RESEARCH_MODEL_SIGNATURE", DEFAULT_MODEL_SIGNATURE)
    if enabled:
        from hashlib import sha256

        from .agent_execution import MODEL_SIGNATURE, MODELS

        settings = WalletSettings.from_env()
        if not os.environ.get("OPENCODE_GO_API_KEY", "").strip():
            raise ValueError("Invalid Agent budget configuration")
        for model in MODELS:
            settings.cost("opencode-go", model, 1, 1)
        wallet = AgentWallet(os.environ.get("AGENT_RESEARCH_DATA_DIR", ""), settings)
        signature = (
            MODEL_SIGNATURE
            + "/"
            + sha256(
                json.dumps(
                    {
                        k: os.environ.get(k)
                        for k in sorted(
                            BUDGET_KEYS
                            | {
                                "AGENT_RESEARCH_MODEL_ATTEMPTS_PER_JOB",
                                "AGENT_RESEARCH_MAX_SECONDS",
                                "AGENT_RESEARCH_SOURCE_COMMIT",
                            }
                        )
                    },
                    sort_keys=True,
                ).encode()
            ).hexdigest()[:16]
        )
    max_seconds = _env_int("AGENT_RESEARCH_MAX_SECONDS", 600)
    if max_seconds > MAX_SECONDS:
        raise ValueError("Invalid Agent service configuration")
    store = AgentResearchStore(
        os.environ.get("AGENT_RESEARCH_DATA_DIR", "data/agent-research"),
        model_attempts_per_job=_env_int(
            "AGENT_RESEARCH_MODEL_ATTEMPTS_PER_JOB", 64 if enabled else 10
        ),
        **{
            name: _env_int(f"AGENT_RESEARCH_{name.upper()}", None)
            for name in (
                "max_queued",
                "max_active_per_key",
                "max_per_hour_per_key",
                "max_per_day_per_key",
                "max_global_per_day",
            )
        },
    )
    if enabled and not 5 <= store.model_attempts_per_job <= 64:
        raise ValueError("Invalid Agent budget configuration")
    dispatcher = OutboxDispatcher(store, webhooks)
    if worker is None and os.environ.get("AGENT_RESEARCH_START_WORKER", "1").lower() not in {
        "0",
        "false",
    }:
        worker = AgentResearchWorker(
            store,
            max_seconds=max_seconds,
            source_commit=os.environ.get("AGENT_RESEARCH_SOURCE_COMMIT", DEFAULT_SOURCE_COMMIT),
            webhook_dispatcher=dispatcher,
        )
    return create_agent_app(
        store=store,
        worker=worker,
        model_signature=signature,
        cache_version=os.environ.get("AGENT_RESEARCH_CACHE_VERSION", "1"),
        max_seconds=max_seconds,
        wallet=wallet,
        webhooks=webhooks,
        webhook_dispatcher=dispatcher,
    )
