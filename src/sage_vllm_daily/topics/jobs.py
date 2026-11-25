"""Run durable research jobs with one process owning the data directory."""

import hashlib
import hmac
import http.client
import inspect
import ipaddress
import json
import logging
import math
import os
import socket
import ssl
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread, current_thread
from time import monotonic, time
from urllib.parse import urlsplit
from uuid import uuid4

from sage_vllm_daily.agents.harness import HarnessCancelled
from sage_vllm_daily.topics.reports import html_report

LOG = logging.getLogger(__name__)
MAX_WEBHOOK_RESPONSE_BYTES = 4096
DEFAULT_WEBHOOK_TIMEOUT_SECONDS = 10.0
DEFAULT_WEBHOOK_RETRY_DELAYS = (2.0, 10.0, 30.0)
BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in (
        "100.64.0.0/10",
        "0.0.0.0/8",
        "192.0.0.0/24",
        "198.18.0.0/15",
    )
)


class WebhookValidationError(ValueError):
    pass


class _WebhookRedirectError(ValueError):
    pass


def _is_public_ip(addr):
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        not any(addr in network for network in BLOCKED_NETWORKS)
        and addr.is_global
        and not (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
        )
    )


def validate_webhook_url(url: str, *, resolve_dns=None) -> list[str]:
    if (
        not isinstance(url, str)
        or not url
        or len(url) > 2048
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url)
    ):
        raise WebhookValidationError("Invalid webhook URL")
    try:
        parsed = urlsplit(url)
        hostname = (parsed.hostname or "").rstrip(".").lower()
        port = parsed.port
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or not hostname
            or hostname == "localhost"
            or hostname.endswith((".localhost", ".local", ".internal"))
            or "%" in hostname
            or (port is not None and not 1 <= port <= 65535)
        ):
            raise WebhookValidationError("Invalid webhook destination")
        try:
            literal = ipaddress.ip_address(hostname)
        except ValueError:
            literal = None
        if literal is not None:
            addresses = [str(literal)]
        else:
            records = (resolve_dns or socket.getaddrinfo)(
                hostname, port or 443, type=socket.SOCK_STREAM
            )
            addresses = list(dict.fromkeys(record[4][0] for record in records))
        if not addresses or any(not _is_public_ip(ipaddress.ip_address(ip)) for ip in addresses):
            raise WebhookValidationError("Webhook destination must be public")
        return addresses
    except (ValueError, OSError, IndexError, TypeError) as exc:
        raise WebhookValidationError("Invalid webhook destination") from exc


def sign_webhook_payload(secret: str, timestamp: int | str, body: bytes) -> str:
    return (
        "sha256="
        + hmac.new(
            secret.encode("utf-8"), f"{timestamp}.".encode("ascii") + body, hashlib.sha256
        ).hexdigest()
    )


def _post_webhook_pinned(url, body, headers, timeout, resolved_ips):
    parsed = urlsplit(url)

    class PinnedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self):
            sock = socket.create_connection((resolved_ips[0], self.port), self.timeout)
            try:
                self.sock = ssl.create_default_context().wrap_socket(
                    sock, server_hostname=parsed.hostname
                )
            except BaseException:
                sock.close()
                raise

    connection = PinnedHTTPSConnection(parsed.hostname, parsed.port or 443, timeout=timeout)
    try:
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        connection.request("POST", path, body=body, headers=headers)
        response = connection.getresponse()
        if 300 <= response.status < 400:
            raise _WebhookRedirectError("redirect_blocked")
        return response.status, response.read(MAX_WEBHOOK_RESPONSE_BYTES)
    finally:
        connection.close()


def _positive_seconds(value):
    result = float(value)
    if isinstance(value, bool) or not math.isfinite(result) or result <= 0:
        raise ValueError("Research timing limits must be positive")
    return result


def _positive_int(value):
    if isinstance(value, bool):
        raise ValueError("Research max_dynamic_seconds must be a positive integer")
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped.isascii() or not stripped.isdecimal():
            raise ValueError("Research max_dynamic_seconds must be a positive integer")
        result = int(stripped)
    elif type(value) is int:
        result = value
    else:
        raise ValueError("Research max_dynamic_seconds must be a positive integer")
    if result < 1:
        raise ValueError("Research max_dynamic_seconds must be a positive integer")
    return result


def _report_is_cancelled(report):
    if not isinstance(report, Mapping):
        return False
    if report.get("stopReason") == "cancelled" or report.get("stop_reason") == "cancelled":
        return True
    for root in (report, report.get("reportV2"), report.get("report_v2")):
        if not isinstance(root, Mapping):
            continue
        appendices = root.get("appendices")
        if not isinstance(appendices, Mapping):
            continue
        for key in ("retrievalCoverageSummary", "retrieval_coverage_summary"):
            coverage = appendices.get(key)
            if isinstance(coverage, Mapping) and (
                coverage.get("stopReason") == "cancelled"
                or coverage.get("stop_reason") == "cancelled"
            ):
                return True
    return False


def _render_markdown(report):
    from sage_vllm_daily.topics.markdown_report import render_agent_markdown

    return render_agent_markdown(report)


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
    def __init__(
        self,
        store,
        query,
        pdf_renderer,
        *,
        model_identity=None,
        markdown_renderer=None,
        heartbeat_interval=15.0,
        lease_seconds=120.0,
        webhook_retry_delays=DEFAULT_WEBHOOK_RETRY_DELAYS,
        webhook_http_post=None,
        webhook_resolve_dns=None,
        webhook_shutdown_grace=None,
        max_dynamic_seconds=None,
    ):
        self.store = store
        self.query = query
        self.pdf_renderer = pdf_renderer
        self.model_identity = model_identity
        self.markdown_renderer = markdown_renderer or _render_markdown
        self.heartbeat_interval = _positive_seconds(heartbeat_interval)
        self.lease_seconds = _positive_seconds(lease_seconds)
        self.webhook_retry_delays = tuple(webhook_retry_delays)
        self.webhook_http_post = webhook_http_post
        self.webhook_resolve_dns = webhook_resolve_dns
        self.webhook_timeout = _positive_seconds(
            os.getenv("RESEARCH_WEBHOOK_TIMEOUT_SECONDS", "").strip()
            or str(DEFAULT_WEBHOOK_TIMEOUT_SECONDS)
        )
        self.webhook_shutdown_grace = (
            _positive_seconds(webhook_shutdown_grace)
            if webhook_shutdown_grace is not None
            else self.webhook_timeout + 2.0
        )
        self.max_dynamic_seconds = (
            _positive_int(max_dynamic_seconds) if max_dynamic_seconds is not None else None
        )
        self.owner_id = uuid4().hex
        self.stopping = Event()
        self.wake = Event()
        self.webhook_threads = set()
        self.webhook_lock = Lock()
        self.thread = Thread(target=self._run, name="research-worker", daemon=True)

    def start(self):
        self.thread.start()

    def notify(self):
        self.wake.set()

    def stop(self):
        self.stopping.set()
        self.wake.set()
        if self.thread.ident is not None:
            self.thread.join()
        deadline = monotonic() + self.webhook_shutdown_grace
        with self.webhook_lock:
            deliveries = tuple(self.webhook_threads)
        for thread in deliveries:
            thread.join(max(0.0, deadline - monotonic()))
        try:
            self.store.scrub_pending_webhooks(reason="interrupted")
        except Exception as exc:
            LOG.warning("Research webhook secret scrub unavailable (%s)", type(exc).__name__)

    def ready(self):
        return self.thread.is_alive() and not self.stopping.is_set()

    def _run(self):
        try:
            while not self.stopping.is_set():
                self.wake.clear()
                job = self.store.claim_next(
                    owner_id=self.owner_id, lease_seconds=self.lease_seconds
                )
                if job is None:
                    self.wake.wait(0.5)
                    continue
                self._process(job)
        except Exception as exc:
            LOG.error("Research worker stopped (%s)", type(exc).__name__)

    def _process(self, job):
        job_id = job["id"]
        channel = job.get("channel", "human")
        heartbeat_stop = Event()
        terminal_event = None

        def heartbeat(event=None):
            return self.store.heartbeat(
                job_id,
                owner_id=self.owner_id,
                attempt_id=job.get("attemptId"),
                lease_seconds=self.lease_seconds,
                event=event,
            )

        def keep_alive():
            while not heartbeat_stop.wait(self.heartbeat_interval):
                if self.stopping.is_set():
                    break
                try:
                    if not heartbeat():
                        break
                except Exception as exc:
                    LOG.warning("Research heartbeat unavailable (%s)", type(exc).__name__)

        def progress(stage):
            self.store.progress(job_id, stage)

        heartbeat_thread = Thread(target=keep_alive, name="research-heartbeat", daemon=True)
        heartbeat_thread.start()
        try:
            if (
                job.get("model") is not None
                and self.model_identity is not None
                and job["model"] != self.model_identity()
            ):
                self.store.fail(
                    job_id,
                    "当前模型配置已变更，请重新提交调研。",
                    retryable=True,
                    code="configuration_changed",
                )
                terminal_event = "research.job.failed"
                return
            progress("searching")
            parameters = {
                name
                for name, parameter in inspect.signature(self.query).parameters.items()
                if parameter.kind
                in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            }
            kwargs = {"days": job["days"], "progress": progress}
            extras = {"channel": channel, "on_progress": heartbeat, "cancel_event": self.stopping}
            if "max_dynamic_seconds" in parameters:
                dynamic = self.max_dynamic_seconds
                if dynamic is None:
                    dynamic = os.getenv("RESEARCH_MAX_DYNAMIC_SECONDS", "").strip() or None
                extras["max_dynamic_seconds"] = (
                    _positive_int(dynamic) if dynamic is not None else None
                )
            kwargs.update({key: value for key, value in extras.items() if key in parameters})
            report = self.query(job["query"], **kwargs)
            if _report_is_cancelled(report) or (
                "cancel_event" in parameters and self.stopping.is_set()
            ):
                self.store.fail(
                    job_id,
                    "服务关闭中断了调研，请重新提交。",
                    retryable=True,
                    code="interrupted",
                )
                terminal_event = "research.job.failed"
                return
            progress("rendering")
            if channel == "agent":
                markdown = self.markdown_renderer(report)
                self.store.complete(job_id, report, html=None, pdf=None, markdown=markdown)
            else:
                html = html_report(report)
                pdf = self._try_pdf(report)
                self.store.complete(job_id, report, html, pdf)
            terminal_event = "research.job.complete"
        except Exception as exc:
            interrupted = (
                isinstance(exc, (InterruptedError, HarnessCancelled)) and self.stopping.is_set()
            )
            LOG.error("Research job %s failed (%s)", job_id, type(exc).__name__)
            self.store.fail(
                job_id,
                "服务关闭中断了调研，请重新提交。"
                if interrupted
                else "调研报告生成失败，请稍后重试。",
                retryable=True,
                code="interrupted" if interrupted else "generation_failed",
            )
            terminal_event = "research.job.failed"
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join()
            if terminal_event and job.get("webhook"):
                self._spawn_webhook(job_id, terminal_event)

    def _spawn_webhook(self, job_id, event_name):
        def deliver():
            try:
                self._deliver_webhook(job_id, event_name)
            except Exception as exc:
                LOG.error("Research webhook failed (%s)", type(exc).__name__)
                target = self.store.webhook_target(job_id)
                if target:
                    self.store.record_webhook_delivery(
                        job_id,
                        status="failed",
                        attempts=target["attempts"],
                        last_error="delivery_failed",
                        clear_secret=True,
                    )
            finally:
                with self.webhook_lock:
                    self.webhook_threads.discard(current_thread())

        thread = Thread(target=deliver, name="research-webhook", daemon=True)
        with self.webhook_lock:
            self.webhook_threads.add(thread)
        thread.start()

    def _deliver_webhook(self, job_id, event_name):
        target = self.store.webhook_target(job_id)
        if not target or target["status"] in {"delivered", "failed"}:
            return
        job = self.store.get(job_id)
        payload = {
            "event": event_name,
            "jobId": job_id,
            "channel": job["channel"],
            "status": job["status"],
            "query": job["query"],
            "days": job["days"],
            "finishedAt": datetime.fromtimestamp(job["finishedAt"], timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
        }
        if job["status"] == "complete":
            prefix = f"/api/agent/research/jobs/{job_id}"
            payload["report"] = {
                "markdown": f"{prefix}/report.md",
                "json": f"{prefix}/report.json",
            }
        elif job["status"] == "failed":
            payload.update({key: job[key] for key in ("error", "errorCode", "retryable")})
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        url, secret = target["url"], target["secret"]
        for attempt in range(1, len(self.webhook_retry_delays) + 2):
            try:
                resolved_ips = validate_webhook_url(url, resolve_dns=self.webhook_resolve_dns)
            except ValueError:
                self.store.record_webhook_delivery(
                    job_id,
                    status="failed",
                    attempts=attempt,
                    last_error="blocked_destination",
                    clear_secret=True,
                )
                return
            timestamp = int(time())
            headers = {
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": "sage-vllm-daily-research-webhook/1",
                "X-Research-Event": event_name,
                "X-Research-Delivery": str(uuid4()),
                "X-Research-Timestamp": str(timestamp),
            }
            if secret:
                headers["X-Research-Signature"] = sign_webhook_payload(secret, timestamp, body)
            try:
                status, _ = (self.webhook_http_post or _post_webhook_pinned)(
                    url, body, headers, self.webhook_timeout, resolved_ips
                )
                if 200 <= status < 300:
                    self.store.record_webhook_delivery(
                        job_id,
                        status="delivered",
                        attempts=attempt,
                        delivered_at=self.store.clock(),
                        clear_secret=True,
                    )
                    return
                error = "redirect_blocked" if 300 <= status < 400 else f"http_{status}"
            except _WebhookRedirectError:
                error = "redirect_blocked"
            except Exception as exc:
                # Exception messages can contain URLs, credentials, or response bodies.
                error = "timeout" if isinstance(exc, TimeoutError) else "network_error"
            if error == "redirect_blocked" or attempt > len(self.webhook_retry_delays):
                self.store.record_webhook_delivery(
                    job_id,
                    status="failed",
                    attempts=attempt,
                    last_error=error,
                    clear_secret=True,
                )
                return
            self.store.record_webhook_delivery(
                job_id,
                status="retrying",
                attempts=attempt,
                last_error=error,
            )
            if self.stopping.wait(self.webhook_retry_delays[attempt - 1]):
                self.store.record_webhook_delivery(
                    job_id,
                    status="failed",
                    attempts=attempt,
                    last_error="interrupted",
                    clear_secret=True,
                )
                return

    def _try_pdf(self, report):
        try:
            with TemporaryDirectory(prefix="sage-research-") as folder:
                output = Path(folder) / "report.pdf"
                self.pdf_renderer(report, output)
                return output.read_bytes()
        except Exception as exc:
            LOG.warning("Research PDF unavailable (%s); HTML is available", type(exc).__name__)
            return None
