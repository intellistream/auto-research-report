"""Run durable research jobs with one process owning the data directory."""

import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread

from sage_vllm_daily.topics.reports import html_report

LOG = logging.getLogger(__name__)


class InstanceLock:
    """Use an OS advisory lock, released automatically if the process exits."""

    def __init__(self, directory: Path):
        self.directory = Path(directory).expanduser().resolve()
        self.stream = None

    def __enter__(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(self.directory / ".instance.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.stream = os.fdopen(descriptor, "r+b")
        try:
            if os.name == "nt":
                import msvcrt

                if self.stream.seek(0, os.SEEK_END) == 0:
                    self.stream.write(b"0")
                    self.stream.flush()
                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.stream.close()
            self.stream = None
            raise RuntimeError("Research data directory is already in use") from exc
        return self

    def __exit__(self, *_):
        if self.stream is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
        finally:
            self.stream.close()
            self.stream = None


class ResearchWorker:
    def __init__(self, store, query, pdf_renderer, *, model_identity=None):
        self.store = store
        self.query = query
        self.pdf_renderer = pdf_renderer
        self.model_identity = model_identity
        self.stopping = Event()
        self.wake = Event()
        self.thread = Thread(target=self._run, name="research-worker", daemon=True)

    def start(self):
        self.thread.start()

    def notify(self):
        self.wake.set()

    def stop(self):
        self.stopping.set()
        self.wake.set()
        self.thread.join()

    def ready(self):
        return self.thread.is_alive() and not self.stopping.is_set()

    def _run(self):
        try:
            while not self.stopping.is_set():
                self.wake.clear()
                job = self.store.claim_next()
                if job is None:
                    self.wake.wait(0.5)
                    continue
                self._process(job)
        except Exception as exc:
            LOG.error("Research worker stopped (%s)", type(exc).__name__)

    def _process(self, job):
        job_id = job["id"]

        def progress(stage):
            self.store.progress(job_id, stage)

        try:
            if (
                job.get("model") is not None
                and self.model_identity is not None
                and job["model"] != self.model_identity()
            ):
                self.store.fail(
                    job_id,
                    "服务的模型配置已变更，请重新提交调研。",
                    retryable=True,
                    code="configuration_changed",
                )
                return
            progress("searching")
            report = self.query(job["query"], days=job["days"], progress=progress)
            progress("rendering")
            html = html_report(report)
            pdf = self._try_pdf(report)
            self.store.complete(job_id, report, html, pdf)
        except Exception as exc:
            LOG.error("Research job %s failed (%s)", job_id, type(exc).__name__)
            self.store.fail(
                job_id,
                "调研报告生成失败，请稍后重试。",
                retryable=True,
                code="generation_failed",
            )

    def _try_pdf(self, report):
        try:
            with TemporaryDirectory(prefix="sage-research-") as folder:
                output = Path(folder) / "report.pdf"
                self.pdf_renderer(report, output)
                return output.read_bytes()
        except Exception as exc:
            LOG.warning("Research PDF unavailable (%s); HTML is available", type(exc).__name__)
            return None
