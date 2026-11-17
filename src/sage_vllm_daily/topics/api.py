"""Serve on-demand topic reports without running the daily report pipeline."""

import logging
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from sage_vllm_daily.topics.pdf import render_pdf
from sage_vllm_daily.topics.query import normalize_query, run_query
from sage_vllm_daily.topics.reports import html_report

LOG = logging.getLogger(__name__)
JOBS_PATH = "/api/research/jobs"
JOB_HEADERS = {"Cache-Control": "no-store"}
ACTIVE = {"queued", "running"}
MAX_ACTIVE = 4
MAX_RETAINED = 32
RETENTION_SECONDS = 3600
MAX_REQUEST_BYTES = 2048


class ResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    query: str = Field(min_length=2, max_length=120)
    days: int = Field(default=30, ge=7, le=365)

    @field_validator("query")
    @classmethod
    def meaningful_query(cls, value: str) -> str:
        if not any(char.isalnum() for char in value) or not value.isprintable():
            raise ValueError("query must contain a letter or number and printable characters")
        return normalize_query(value)


@dataclass
class ResearchJob:
    id: UUID
    status: str = "queued"
    stage: str | None = None
    finished_at: float | None = None
    error: str | None = None
    html: str | None = None
    pdf: bytes | None = None

    def payload(self) -> dict:
        payload = {"id": str(self.id), "status": self.status}
        if self.stage:
            payload["stage"] = self.stage
        if self.error:
            payload["error"] = self.error
        if self.status == "complete":
            prefix = f"{JOBS_PATH}/{self.id}"
            payload["report"] = {"html": f"{prefix}/report.html"}
            if self.pdf is not None:
                payload["report"]["pdf"] = f"{prefix}/report.pdf"
        return payload


class ResearchQueue:
    def __init__(self, query: Callable[..., dict], pdf_renderer: Callable):
        self.query = query
        self.pdf_renderer = pdf_renderer
        # A single worker keeps overlapping requests within the upstream arXiv quota.
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="research")
        self.lock = Lock()
        self.jobs: dict[UUID, ResearchJob] = {}

    def _expire(self):
        cutoff = monotonic() - RETENTION_SECONDS
        for job_id, job in list(self.jobs.items()):
            if job.finished_at is not None and job.finished_at < cutoff:
                del self.jobs[job_id]

    def submit(self, parameters: ResearchRequest) -> dict:
        with self.lock:
            self._expire()
            if sum(job.status in ACTIVE for job in self.jobs.values()) >= MAX_ACTIVE:
                raise HTTPException(429, "调研任务队列已满，请稍后重试。", {"Retry-After": "30"})
            if len(self.jobs) >= MAX_RETAINED:
                oldest = min(
                    (job for job in self.jobs.values() if job.finished_at is not None),
                    key=lambda job: job.finished_at,
                )
                del self.jobs[oldest.id]
            job = ResearchJob(id=uuid4())
            self.jobs[job.id] = job
            self.executor.submit(self._run, job, parameters)
            return job.payload()

    def _run(self, job: ResearchJob, parameters: ResearchRequest):
        def progress(stage: str):
            with self.lock:
                job.status = "running"
                job.stage = stage

        try:
            progress("searching")
            report = self.query(parameters.query, days=parameters.days, progress=progress)
            progress("rendering")
            html = html_report(report)
            pdf = self._try_pdf(report)
        except Exception as exc:
            LOG.error("Research job %s failed (%s)", job.id, type(exc).__name__)
            with self.lock:
                job.error = "调研报告生成失败，请稍后重试。"
                job.status = "failed"
                job.stage = None
                job.finished_at = monotonic()
            return
        with self.lock:
            job.html = html
            job.pdf = pdf
            job.status = "complete"
            job.stage = None
            job.finished_at = monotonic()

    def _try_pdf(self, report: dict) -> bytes | None:
        try:
            with TemporaryDirectory(prefix="sage-research-") as folder:
                output = Path(folder) / "report.pdf"
                self.pdf_renderer(report, output)
                return output.read_bytes()
        except Exception as exc:
            LOG.warning("Research PDF unavailable (%s); HTML is available", type(exc).__name__)
            return None

    def _find(self, job_id: UUID) -> ResearchJob:
        self._expire()
        if job_id not in self.jobs:
            raise HTTPException(404, "调研任务不存在或已过期。")
        return self.jobs[job_id]

    def status(self, job_id: UUID) -> dict:
        with self.lock:
            return self._find(job_id).payload()

    def report(self, job_id: UUID, fmt: str) -> str | bytes:
        with self.lock:
            job = self._find(job_id)
            if job.status != "complete":
                raise HTTPException(409, "调研报告尚未生成。")
            content = job.pdf if fmt == "pdf" else job.html
            if content is None:
                raise HTTPException(404, "此报告没有 PDF 版本。")
            return content


def _allowed_origins() -> tuple[str, ...]:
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


async def _parameters(request: Request) -> ResearchRequest:
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise HTTPException(415, "请使用 application/json 提交调研查询。")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_REQUEST_BYTES:
            raise HTTPException(413, "查询请求过长。")
        body.extend(chunk)
    try:
        return ResearchRequest.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "请输入 2–120 个字符的查询，时间范围为 7–365 天。") from None


def _live_query(query: str, *, days: int, progress: Callable[[str], None]) -> dict:
    return run_query(
        query, days=days, backend=os.getenv("RESEARCH_MODEL_BACKEND") or None, progress=progress
    )


def create_app(
    query: Callable[..., dict] = _live_query, pdf_renderer: Callable = render_pdf
) -> FastAPI:
    origins = _allowed_origins()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        queue = ResearchQueue(query, pdf_renderer)
        application.state.research_queue = queue
        try:
            yield
        finally:
            queue.executor.shutdown(cancel_futures=True)

    application = FastAPI(title="Auto Research Report API", version="1.0", lifespan=lifespan)
    if origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["GET", "POST"],
            allow_headers=["Content-Type"],
        )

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
        payload = request.app.state.research_queue.submit(parameters)
        response.headers.update(JOB_HEADERS)
        response.headers["Location"] = f"{JOBS_PATH}/{payload['id']}"
        return payload

    @application.get(f"{JOBS_PATH}/{{job_id}}")
    def status(job_id: UUID, request: Request, response: Response):
        response.headers.update(JOB_HEADERS)
        return request.app.state.research_queue.status(job_id)

    @application.get(f"{JOBS_PATH}/{{job_id}}/report.{{fmt}}")
    def report(job_id: UUID, fmt: str, request: Request, download: bool = False):
        if fmt not in {"html", "pdf"}:
            raise HTTPException(404, "此报告格式不可用。")
        content = request.app.state.research_queue.report(job_id, fmt)
        headers = {
            **JOB_HEADERS,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }
        disposition = "attachment" if download else "inline"
        headers["Content-Disposition"] = f'{disposition}; filename="research-{job_id}.{fmt}"'
        mime = "application/pdf"
        if fmt == "html":
            mime = "text/html"
            ancestors = " ".join(("'self'", *origins))
            headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                f"form-action 'none'; frame-ancestors {ancestors}"
            )
        return Response(content=content, media_type=mime, headers=headers)

    return application


app = create_app()
