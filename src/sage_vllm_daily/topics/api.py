"""Serve durable on-demand research reports and an optional same-origin website."""

import asyncio
import hmac
import inspect
import logging
import os
import re
import sqlite3
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from sage_vllm_daily.config import ResearchModelRouting
from sage_vllm_daily.topics.jobs import (
    DEFAULT_WEBHOOK_RETRY_DELAYS,
    InstanceLock,
    ResearchWorker,
    validate_webhook_url,
)
from sage_vllm_daily.topics.paper_reading import (
    CARD_PROMPT,
    CARD_V2_PROMPT,
    CHUNK_PROMPT,
    FINDING_PROMPT,
    PAPER_REVIEW_PROMPT,
    PAPER_REVISION_PROMPT,
)
from sage_vllm_daily.topics.paper_search import PLAN_PROMPT as PAPER_PLAN_PROMPT
from sage_vllm_daily.topics.paper_search import RESEARCH_PLAN_PROMPT, TRIAGE_PROMPT
from sage_vllm_daily.topics.pdf import render_pdf
from sage_vllm_daily.topics.query import (
    PLAN_PROMPT,
    PR_CARD_PROMPT_V2,
    PR_FIELD_REPAIR_PROMPT,
    SYNTHESIS_PROMPT,
    normalize_query,
    run_query,
)
from sage_vllm_daily.topics.report_schema import REPORT_CONTRACT_REVISION, REPORT_SCHEMA_VERSION
from sage_vllm_daily.topics.reports import digest
from sage_vllm_daily.topics.research_agent import (
    AGENT_VERSION,
    READER_PROMPT,
    READER_REVIEW_PROMPT,
    READER_REVISION_PROMPT,
    V2_POLISH_PROMPT,
    V2_REVISION_PROMPT,
    V2_WRITER_PROMPT,
)
from sage_vllm_daily.topics.storage import (
    IdempotencyConflict,
    JobCapacity,
    JobConflict,
    JobNotFound,
    JobRateLimited,
    ResearchStore,
    request_fingerprint,
)
from sage_vllm_daily.topics.verification import (
    REVIEW_PROMPT,
    REVISION_PROMPT,
    SUPPLEMENT_PROMPT,
    V2_SYNTHESIS_REVIEW_PROMPT,
)

LOG = logging.getLogger(__name__)
JOBS_PATH = "/api/research/jobs"
AGENT_JOBS_PATH = "/api/agent/research/jobs"
JOB_HEADERS = {"Cache-Control": "no-store"}
MAX_REQUEST_BYTES = 2048
MAX_AGENT_REQUEST_BYTES = 4096
MAX_REQUEST_BODY_SECONDS = 10
CACHE_VERSION = digest(
    {
        "version": AGENT_VERSION,
        "reportSchemaVersion": REPORT_SCHEMA_VERSION,
        "reportContractRevision": REPORT_CONTRACT_REVISION,
        "reader": READER_PROMPT,
        "readerReview": READER_REVIEW_PROMPT,
        "readerRevision": READER_REVISION_PROMPT,
        "planning": PLAN_PROMPT,
        "synthesis": SYNTHESIS_PROMPT,
        "fieldRepair": PR_FIELD_REPAIR_PROMPT,
        "supplement": SUPPLEMENT_PROMPT,
        "review": REVIEW_PROMPT,
        "revision": REVISION_PROMPT,
        "paperPlanning": PAPER_PLAN_PROMPT,
        "paperChunkReading": CHUNK_PROMPT,
        "paperCard": CARD_PROMPT,
        "paperFinding": FINDING_PROMPT,
        "paperCardReview": PAPER_REVIEW_PROMPT,
        "paperCardRevision": PAPER_REVISION_PROMPT,
        "v2Writer": V2_WRITER_PROMPT,
        "v2Polish": V2_POLISH_PROMPT,
        "v2Revision": V2_REVISION_PROMPT,
        "v2SynthesisReview": V2_SYNTHESIS_REVIEW_PROMPT,
        "researchPlanning": RESEARCH_PLAN_PROMPT,
        "paperTriage": TRIAGE_PROMPT,
        "paperCardV2": CARD_V2_PROMPT,
        "prCardV2": PR_CARD_PROMPT_V2,
    }
)


class ResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    query: str = Field(min_length=2, max_length=512)
    days: int = Field(default=30, ge=7, le=365)
    force_refresh: bool = False

    @field_validator("query")
    @classmethod
    def meaningful_query(cls, value):
        if not any(char.isalnum() for char in value) or not value.isprintable():
            raise ValueError("query must contain printable letters or numbers")
        return normalize_query(value)


class AgentResearchRequest(ResearchRequest):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    webhook_url: str | None = Field(default=None, max_length=2048)
    webhook_secret: str | None = Field(default=None, min_length=16, max_length=256)

    @field_validator("webhook_secret", mode="before")
    @classmethod
    def printable_secret(cls, value):
        if isinstance(value, str) and any(not 33 <= ord(char) <= 126 for char in value):
            raise ValueError("webhook_secret must contain only visible ASCII characters")
        return value

    @field_validator("webhook_url", mode="before")
    @classmethod
    def unpadded_url(cls, value):
        if isinstance(value, str) and any(
            char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value
        ):
            raise ValueError("webhook_url must not contain whitespace or controls")
        return value

    @model_validator(mode="after")
    def secret_requires_url(self):
        if self.webhook_secret is not None and not self.webhook_url:
            raise ValueError("webhook_secret requires webhook_url")
        return self


def _agent_key(request: Request):
    keys = []
    for entry in os.getenv("RESEARCH_AGENT_API_KEYS", "").split(","):
        secret = entry.strip()
        if not secret:
            continue
        key_id = None
        if ":" in secret:
            raw_id, raw_secret = (value.strip() for value in secret.split(":", 1))
            if raw_secret and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", raw_id):
                key_id, secret = raw_id, raw_secret
        if key_id is None:
            key_id = "key_" + sha256(secret.encode("utf-8")).hexdigest()[:16]
        keys.append((key_id, secret.encode("utf-8")))
    if not keys:
        raise HTTPException(503, "Agent 调研接口未启用。")
    headers = request.headers.getlist("authorization")
    authorization = headers[0] if len(headers) == 1 else ""
    scheme, separator, token = authorization.partition(" ")
    valid = (
        scheme.lower() == "bearer"
        and separator
        and token
        and not any(char.isspace() for char in token)
    )
    provided = token.encode("utf-8") if valid else b""
    matched = None
    for key_id, expected in keys:
        if hmac.compare_digest(provided, expected) and valid:
            matched = key_id
    if matched is None:
        raise HTTPException(
            401, "未授权访问 Agent 调研接口。", headers={"WWW-Authenticate": "Bearer"}
        )
    return matched


def _iso_time(value):
    return (
        datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
        if isinstance(value, (int, float))
        else value
    )


def _payload(job):
    channel = job.get("channel", "human")
    payload = {
        "id": str(job["id"]),
        "status": job["status"],
        "query": job["query"],
        "days": job["days"],
        "cached": job.get("cached", False),
        "channel": channel,
    }
    for field in (
        "stage",
        "error",
        "errorCode",
        "synthesisStatus",
        "reviewStatus",
        "prReviewStatus",
        "paperReviewStatus",
        "synthesisReviewStatus",
        "deliveryGatePassed",
    ):
        if job.get(field) is not None:
            payload[field] = job[field]
    if job.get("stageHistory"):
        payload["stageHistory"] = job["stageHistory"]
    if job.get("retryable") is not None:
        payload["retryable"] = job["retryable"]
    for field in ("createdAt", "finishedAt", "generatedAt"):
        value = job.get(field)
        if value is not None:
            payload[field] = (
                datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
                if isinstance(value, (int, float))
                else value
            )
    if job["status"] == "complete":
        prefix = f"{JOBS_PATH}/{job['id']}"
        payload["report"] = {"html": f"{prefix}/report.html", "json": f"{prefix}/report.json"}
        if job.get("hasPdf"):
            payload["report"]["pdf"] = f"{prefix}/report.pdf"
    if channel == "agent":
        payload["audience"] = "agent"
        if job["status"] == "complete":
            prefix = f"{AGENT_JOBS_PATH}/{job['id']}"
            payload["report"] = {
                "markdown": f"{prefix}/report.md",
                "json": f"{prefix}/report.json",
            }
    for field in ("heartbeatAt", "budgetSeconds", "maxGraphSteps", "progress", "webhook"):
        if job.get(field) is not None:
            value = job[field]
            if field == "heartbeatAt":
                value = _iso_time(value)
            elif field == "webhook":
                value = dict(value)
                if value.get("deliveredAt") is not None:
                    value["deliveredAt"] = _iso_time(value["deliveredAt"])
            payload[field] = value
    return payload


def _allowed_origins():
    origins = tuple(value.strip() for value in os.getenv("RESEARCH_ALLOWED_ORIGINS", "").split(","))
    origins = tuple(dict.fromkeys(value for value in origins if value))
    for origin in origins:
        parsed = urlsplit(origin)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or origin != f"{parsed.scheme}://{parsed.netloc}"
            or any(c.isspace() or c in "*;'<>" for c in origin)
        ):
            raise ValueError("RESEARCH_ALLOWED_ORIGINS must contain exact HTTP(S) origins")
    return origins


def _public_mode():
    value = os.getenv("RESEARCH_PUBLIC_MODE", "0")
    if value not in {"0", "1"}:
        raise ValueError("RESEARCH_PUBLIC_MODE must be 0 or 1")
    return value == "1"


async def _parameters(request):
    return await _read_parameters(request, ResearchRequest, MAX_REQUEST_BYTES)


async def _agent_parameters(request):
    return await _read_parameters(request, AgentResearchRequest, MAX_AGENT_REQUEST_BYTES)


async def _read_parameters(request, schema, max_bytes):
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "application/json"
    ):
        raise HTTPException(415, "请使用 application/json 提交调研查询。")
    lengths = request.headers.getlist("content-length")
    if lengths:
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
            raise HTTPException(400, "请求长度无效。")
        # Compare bounded text before int conversion, including very long headers.
        length = lengths[0].lstrip("0") or "0"
        if len(length) > 4 or int(length) > max_bytes:
            raise HTTPException(413, "查询请求过长。")
    body = bytearray()
    try:
        async with asyncio.timeout(MAX_REQUEST_BODY_SECONDS):
            async for chunk in request.stream():
                if len(body) + len(chunk) > max_bytes:
                    raise HTTPException(413, "查询请求过长。")
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "提交请求超时，请重新提交。") from None
    try:
        return schema.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "请输入 2–512 个字符的查询，时间范围为 7–365 天。") from None


def _idempotency_key(request):
    values = request.headers.getlist("idempotency-key")
    if not values:
        return None
    value = values[0]
    if (
        len(values) != 1
        or not 1 <= len(value) <= 128
        or any(ord(char) < 33 or ord(char) > 126 for char in value)
    ):
        raise HTTPException(422, "Idempotency-Key 须为 1–128 个可见 ASCII 字符。")
    return value


def _model_identity():
    backend = os.getenv("RESEARCH_MODEL_BACKEND", "opencode-go")
    try:
        routing = ResearchModelRouting.from_env(backend)
        identity = {
            "backend": backend,
            "model": routing.writer.model,
            "reviewModel": routing.review.model,
            "baseUrl": routing.writer.resolved_base_url,
            "thinking": routing.writer.thinking,
            "routing": routing.identity(),
        }
    except ValueError:
        identity = {"backend": backend, "model": os.getenv("SAGE_DAILY_MODEL", ""), "invalid": True}
    explicit_routing = {
        key: value
        for key in (
            "RESEARCH_FAST_MODEL",
            "RESEARCH_READER_MODEL",
            "RESEARCH_WRITER_MODEL",
            "RESEARCH_REVIEW_MODEL",
            "RESEARCH_FAST_REASONING_EFFORT",
            "RESEARCH_READER_REASONING_EFFORT",
            "RESEARCH_WRITER_REASONING_EFFORT",
            "RESEARCH_REVIEW_REASONING_EFFORT",
            "RESEARCH_WRITER_FALLBACK_MODEL",
            "RESEARCH_WRITER_MAX_TOKENS",
            "RESEARCH_DAILY_CORPUS_DIR",
        )
        if (value := os.getenv(key, "").strip())
    }
    if explicit_routing:
        identity["v2Routing"] = explicit_routing
    return identity


def _live_query(
    query,
    *,
    days,
    progress,
    channel="human",
    on_progress=None,
    cancel_event=None,
    max_dynamic_seconds=None,
):
    parameters = {
        name
        for name, parameter in inspect.signature(run_query).parameters.items()
        if parameter.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    extras = {
        "channel": channel,
        "on_progress": on_progress,
        "cancel_event": cancel_event,
        "max_dynamic_seconds": max_dynamic_seconds,
    }
    return run_query(
        query,
        days=days,
        backend=os.getenv("RESEARCH_MODEL_BACKEND") or None,
        progress=progress,
        **{key: value for key, value in extras.items() if key in parameters},
    )


def create_app(
    query: Callable[..., dict] = _live_query,
    pdf_renderer: Callable = render_pdf,
    *,
    data_dir: Path | str | None = None,
    web_dir: Path | str | None = None,
    markdown_renderer=None,
    webhook_http_post=None,
    webhook_resolve_dns=None,
    webhook_retry_delays=DEFAULT_WEBHOOK_RETRY_DELAYS,
    webhook_shutdown_grace=None,
    heartbeat_interval=15.0,
) -> FastAPI:
    public = _public_mode()
    origins = _allowed_origins()
    configured_directory = data_dir or os.getenv("RESEARCH_DATA_DIR")
    if public and (
        not configured_directory or not Path(configured_directory).expanduser().is_absolute()
    ):
        raise ValueError("Public research requires an explicit absolute RESEARCH_DATA_DIR")
    directory = (
        Path(configured_directory or Path.home() / ".local/share/sage-research")
        .expanduser()
        .resolve()
    )
    website = web_dir or os.getenv("RESEARCH_WEB_DIR")

    @asynccontextmanager
    async def lifespan(application):
        with InstanceLock(directory):
            store = (
                ResearchStore(directory, audience="public") if public else ResearchStore(directory)
            )
            store.recover_interrupted()
            store.prune()
            worker = ResearchWorker(
                store,
                query,
                pdf_renderer,
                model_identity=_model_identity,
                markdown_renderer=markdown_renderer,
                webhook_http_post=webhook_http_post,
                webhook_resolve_dns=webhook_resolve_dns,
                webhook_retry_delays=webhook_retry_delays,
                webhook_shutdown_grace=webhook_shutdown_grace,
                heartbeat_interval=heartbeat_interval,
            )
            application.state.research_store = store
            application.state.research_worker = worker
            worker.start()
            try:
                yield
            finally:
                await asyncio.to_thread(worker.stop)

    application = FastAPI(
        title="Auto Research Report API",
        version="1.1",
        lifespan=lifespan,
        docs_url=None if public else "/docs",
        redoc_url=None if public else "/redoc",
        openapi_url=None if public else "/openapi.json",
    )
    if origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["GET", "POST"] if public else ["GET", "POST", "DELETE"],
            allow_headers=["Content-Type", "Authorization", "Idempotency-Key"],
            expose_headers=["Location", "Retry-After"],
        )

    @application.middleware("http")
    async def security_headers(request, call_next):
        path = request.url.path.rstrip("/")
        request_origins = request.headers.getlist("origin")
        if (
            public
            and request_origins
            and (len(request_origins) != 1 or request_origins[0] not in origins)
        ):
            response = JSONResponse({"detail": "此网站未获准访问调研接口。"}, status_code=403)
        elif public and (
            (request.method in {"GET", "HEAD"} and path == JOBS_PATH)
            or (request.method == "DELETE" and path.startswith(JOBS_PATH))
            or path in {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}
        ):
            response = JSONResponse({"detail": "接口不存在。"}, status_code=404)
        else:
            response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if request.url.path.startswith("/api/") or request.url.path in ("/healthz", "/readyz"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @application.exception_handler(JobNotFound)
    async def missing_job(request, exc):
        return JSONResponse({"detail": "调研任务不存在或已过期。"}, status_code=404)

    @application.exception_handler(JobConflict)
    async def conflicted_job(request, exc):
        message = (
            "此 Idempotency-Key 已用于不同的查询参数。"
            if isinstance(exc, IdempotencyConflict)
            else "当前任务状态不支持此操作。"
        )
        return JSONResponse({"detail": message}, status_code=409)

    @application.exception_handler(JobCapacity)
    @application.exception_handler(JobRateLimited)
    async def limited_submission(request, exc):
        return JSONResponse(
            {"detail": "调研提交已达到限制，请稍后重试。"},
            status_code=429,
            headers={"Retry-After": str(exc.retry_after)},
        )

    @application.exception_handler(sqlite3.Error)
    async def unavailable_store(request, exc):
        LOG.error("Research storage unavailable (%s)", type(exc).__name__)
        return JSONResponse({"detail": "调研存储暂不可用，请稍后重试。"}, status_code=503)

    @application.get("/healthz")
    def health():
        return {"status": "ok"}

    @application.get("/readyz")
    def readiness(request: Request):
        store = request.app.state.research_store
        worker = request.app.state.research_worker
        if not worker.ready() or not store.healthcheck():
            raise HTTPException(503, "调研服务暂未就绪。")
        return {"status": "ready"}

    @application.post(
        JOBS_PATH,
        status_code=202,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": ResearchRequest.model_json_schema()}},
            }
        },
    )
    async def submit(request: Request, response: Response):
        parameters = await _parameters(request)
        if public and request.headers.getlist("idempotency-key"):
            raise HTTPException(422, "公开查询不接受 Idempotency-Key。")
        key = None if public else _idempotency_key(request)
        if not request.app.state.research_worker.ready():
            raise HTTPException(503, "调研服务暂未就绪。")
        model = _model_identity()
        fingerprint = request_fingerprint(
            parameters.query, parameters.days, model=model, cache_version=CACHE_VERSION
        )
        job, _ = await asyncio.to_thread(
            request.app.state.research_store.enqueue,
            parameters.query,
            parameters.days,
            fingerprint=fingerprint,
            idempotency_key=key,
            force_refresh=parameters.force_refresh,
            model=model,
            cache_version=CACHE_VERSION,
        )
        request.app.state.research_worker.notify()
        response.headers.update(JOB_HEADERS)
        response.headers["Location"] = f"{JOBS_PATH}/{job['id']}"
        return _payload(job)

    @application.get(JOBS_PATH)
    def history(
        request: Request,
        limit: int = Query(20, ge=1, le=100),
        offset: int = Query(0, ge=0, le=10000),
    ):
        jobs = request.app.state.research_store.list_jobs(
            limit=limit, offset=offset, channel="human"
        )
        return {"jobs": [_payload(job) for job in jobs], "limit": limit, "offset": offset}

    @application.get(f"{JOBS_PATH}/{{job_id}}")
    def status(job_id: UUID, request: Request):
        return _payload(request.app.state.research_store.get(str(job_id), channel="human"))

    @application.delete(f"{JOBS_PATH}/{{job_id}}", status_code=204)
    def delete(job_id: UUID, request: Request):
        request.app.state.research_store.delete(str(job_id), channel="human")
        return Response(status_code=204)

    @application.get(f"{JOBS_PATH}/{{job_id}}/report.{{fmt}}")
    def report(job_id: UUID, fmt: str, request: Request, download: bool = False):
        if fmt not in {"html", "pdf", "json"}:
            raise HTTPException(404, "此报告格式不可用。")
        structured, html, pdf = request.app.state.research_store.artifacts(
            str(job_id), channel="human"
        )
        content = {"html": html, "pdf": pdf, "json": structured}[fmt]
        if content is None:
            raise HTTPException(404, "此报告没有 PDF 版本。")
        disposition = "attachment" if download else "inline"
        headers = {
            **JOB_HEADERS,
            "Content-Disposition": f'{disposition}; filename="research-{job_id}.{fmt}"',
        }
        if fmt == "json":
            return JSONResponse(content=content, headers=headers)
        if fmt == "html":
            ancestors = " ".join(("'self'", *origins))
            headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                f"form-action 'none'; frame-ancestors {ancestors}"
            )
        mime = "text/html" if fmt == "html" else "application/pdf"
        return Response(content=content, media_type=mime, headers=headers)

    @application.post(AGENT_JOBS_PATH, status_code=202)
    async def agent_submit(
        request: Request,
        response: Response,
        key_id: str = Depends(_agent_key),
    ):
        parameters = await _agent_parameters(request)
        if parameters.webhook_url is not None:
            try:
                await asyncio.to_thread(
                    validate_webhook_url, parameters.webhook_url, resolve_dns=webhook_resolve_dns
                )
            except ValueError:
                raise HTTPException(422, "Webhook URL 无效或不满足 HTTPS 公网安全要求。") from None
        key = _idempotency_key(request)
        worker = request.app.state.research_worker
        if not worker.ready():
            raise HTTPException(503, "调研服务尚未就绪。")
        model = _model_identity()
        fingerprint = request_fingerprint(
            parameters.query,
            parameters.days,
            model=model,
            cache_version=CACHE_VERSION,
            channel="agent",
        )
        job, _ = await asyncio.to_thread(
            request.app.state.research_store.enqueue,
            parameters.query,
            parameters.days,
            fingerprint=fingerprint,
            idempotency_key=key,
            force_refresh=parameters.force_refresh,
            model=model,
            cache_version=CACHE_VERSION,
            channel="agent",
            agent_key_id=key_id,
            webhook_url=parameters.webhook_url,
            webhook_secret=parameters.webhook_secret,
        )
        worker.notify()
        response.headers.update(JOB_HEADERS)
        response.headers["Location"] = f"{AGENT_JOBS_PATH}/{job['id']}"
        return _payload(job)

    @application.get(f"{AGENT_JOBS_PATH}/{{job_id}}")
    def agent_status(job_id: UUID, request: Request, key_id: str = Depends(_agent_key)):
        return _payload(
            request.app.state.research_store.get(str(job_id), channel="agent", agent_key_id=key_id)
        )

    @application.get(f"{AGENT_JOBS_PATH}/{{job_id}}/report.md")
    def agent_markdown(
        job_id: UUID,
        request: Request,
        download: bool = False,
        key_id: str = Depends(_agent_key),
    ):
        _, markdown = request.app.state.research_store.agent_artifacts(
            str(job_id), agent_key_id=key_id
        )
        disposition = "attachment" if download else "inline"
        return Response(
            content=markdown,
            media_type="text/markdown; charset=utf-8",
            headers={
                **JOB_HEADERS,
                "Content-Disposition": f'{disposition}; filename="research-{job_id}.md"',
            },
        )

    @application.get(f"{AGENT_JOBS_PATH}/{{job_id}}/report.json")
    def agent_json(
        job_id: UUID,
        request: Request,
        download: bool = False,
        key_id: str = Depends(_agent_key),
    ):
        structured, _ = request.app.state.research_store.agent_artifacts(
            str(job_id), agent_key_id=key_id
        )
        disposition = "attachment" if download else "inline"
        return JSONResponse(
            content=structured,
            headers={
                **JOB_HEADERS,
                "Content-Disposition": f'{disposition}; filename="research-{job_id}.json"',
            },
        )

    if website:

        @application.api_route(
            "/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"]
        )
        def unknown_api(path: str):
            raise HTTPException(404, "接口不存在。")

        application.mount("/", StaticFiles(directory=Path(website).expanduser(), html=True))

    return application


app = create_app()
