"""Standalone Python 3.11+ Agent research client. Standard library only."""

import argparse
import asyncio
import codecs
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import os
import re
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

JOBS = "/api/agent/research/jobs"
MAX_WEBHOOK_BYTES = 16384
_SAFE_ERRORS = frozenset(
    {
        "worker_interrupted",
        "worker_timeout",
        "queue_timeout",
        "model_budget_exceeded",
        "model_unavailable",
        "research_failed",
        "invalid_report",
        "artifact_write_failed",
        "execution_failed",
        "internal_error",
    }
)
_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


class ResearchToolError(RuntimeError):
    def __init__(
        self, error_code, *, job_id=None, status=None, retryable=False, idempotency_key=None
    ):
        self.error_code = self.errorCode = error_code
        self.job_id, self.status, self.retryable = job_id, status, retryable
        self.idempotency_key = idempotency_key
        super().__init__(error_code)

    def as_dict(self):
        return {
            "errorCode": self.error_code,
            "job_id": self.job_id,
            "status": self.status,
            "retryable": self.retryable,
            "idempotency_key": self.idempotency_key,
        }


class ResearchTimeout(ResearchToolError):
    def __init__(self, *, job_id=None, idempotency_key=None):
        super().__init__("timeout", job_id=job_id, idempotency_key=idempotency_key)


class ResearchFailed(ResearchToolError):
    pass


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ResearchToolError("invalid_configuration")
    return float(value)


def _uuid(value):
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError
        return value
    except ValueError:
        raise ResearchToolError("invalid_job_id") from None


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _file_io(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except OSError:
        raise ResearchToolError("file_error") from None


def _private_text(path):
    try:
        path = Path(path)
        before = path.lstat()
        with os.fdopen(
            os.open(
                path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            ),
            "rb",
        ) as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or not stat.S_ISREG(opened.st_mode):
                raise ValueError
            if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
                raise ValueError
            if os.name == "posix" and (
                stat.S_IMODE(opened.st_mode) != 0o600 or opened.st_uid != os.getuid()
            ):
                raise ValueError
            value = stream.read(1025)
        if len(value) > 1024:
            raise ValueError
        return value.decode("ascii").strip()
    except (OSError, ValueError, UnicodeError):
        raise ResearchToolError("invalid_token_file") from None


class _IOGuard:
    """An absolute socket/DNS deadline, also cancelled when its async caller exits."""

    def __init__(self, deadline):
        self.deadline = deadline
        self.lock = threading.RLock()
        self.cancelled = False
        self.sockets = []
        self.process = None
        self.timer = threading.Timer(max(0, deadline - time.monotonic()), self.cancel)
        self.timer.daemon = True
        self.timer.start()

    def check(self):
        if self.cancelled or time.monotonic() >= self.deadline:
            raise TimeoutError
        return self.deadline - time.monotonic()

    def register(self, sock):
        with self.lock:
            self.sockets.append(sock)
            self.check()

    def cancel(self):
        with self.lock:
            self.cancelled = True
            self.timer.cancel()
            for sock in self.sockets:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass
            if self.process is not None and self.process.poll() is None:
                try:
                    self.process.kill()
                except ProcessLookupError:
                    pass

    def addresses(self, host, port):
        try:
            address = ipaddress.ip_address(host)
            return [
                (socket.AF_INET6 if address.version == 6 else socket.AF_INET, (str(address), port))
            ]
        except ValueError:
            pass
        program = "import json,socket,sys;print(json.dumps(socket.getaddrinfo(sys.argv[1],int(sys.argv[2]),0,socket.SOCK_STREAM)))"
        env = {
            k: v
            for k, v in os.environ.items()
            if k in {"PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "TMPDIR"}
        }
        with tempfile.TemporaryFile() as output:
            with self.lock:
                self.check()
                self.process = subprocess.Popen(
                    [sys.executable, "-I", "-S", "-B", "-c", program, host, str(port)],
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    env=env,
                )
                process = self.process
            try:
                process.wait(timeout=self.check())
                self.check()
                if process.returncode:
                    raise OSError
                output.seek(0)
                raw = output.read(65537)
                if len(raw) > 65536:
                    raise OSError
                rows = json.loads(raw)
                if not isinstance(rows, list) or not 1 <= len(rows) <= 32:
                    raise OSError
                return [(row[0], tuple(row[4])) for row in rows]
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                with self.lock:
                    self.process = None


class _Connection(http.client.HTTPConnection):
    def __init__(self, host, *, guard, tls=False, context=None, timeout=None, **_):
        self.default_port = 443 if tls else 80
        super().__init__(host, timeout=timeout)
        self.guard, self.tls = guard, tls
        self.context = context or (ssl.create_default_context() if tls else None)

    def connect(self):
        last = None
        for family, address in self.guard.addresses(self.host, self.port):
            sock = socket.socket(family, socket.SOCK_STREAM)
            self.sock = sock
            try:
                self.guard.register(sock)
                sock.settimeout(self.guard.check())
                sock.connect(address)
                if self.tls:
                    self.sock = self.context.wrap_socket(
                        sock, server_hostname=self.host, do_handshake_on_connect=False
                    )
                    self.guard.register(self.sock)
                    self.sock.settimeout(self.guard.check())
                    self.sock.do_handshake()
                return
            except OSError as error:
                sock.close()
                last = error
                self.guard.check()
        raise OSError from last


class _HTTP(urllib.request.HTTPHandler):
    def __init__(self, guard):
        super().__init__()
        self.guard = guard

    def http_open(self, request):
        return self.do_open(
            lambda host, **kwargs: _Connection(host, guard=self.guard, **kwargs), request
        )


class _HTTPS(urllib.request.HTTPSHandler):
    def __init__(self, guard):
        super().__init__()
        self.guard = guard

    def https_open(self, request):
        return self.do_open(
            lambda host, **kwargs: _Connection(host, guard=self.guard, tls=True, **kwargs),
            request,
            context=self._context,
        )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ResearchToolClient:
    """Async facade over bounded stdlib HTTP. Use one client per asyncio loop."""

    def __init__(
        self,
        base_url,
        *,
        token=None,
        token_env="SAGE_RESEARCH_API_TOKEN",
        allow_insecure_loopback=False,
        request_timeout=10,
        operation_timeout=30,
        max_retries=2,
        max_download_bytes=16 * 1024 * 1024,
        max_concurrency=2,
    ):
        try:
            if (
                not isinstance(base_url, str)
                or not base_url.isascii()
                or any(c.isspace() or ord(c) < 33 for c in base_url)
                or "\\" in base_url
            ):
                raise ValueError
            p = urlsplit(base_url)
            host = p.hostname
            if (
                not host
                or p.username is not None
                or p.password is not None
                or p.path not in ("", "/")
                or p.query
                or p.fragment
                or "%" in host
            ):
                raise ValueError
            if p.port is not None and not 1 <= p.port <= 65535:
                raise ValueError
            if p.scheme != "https" and not (
                allow_insecure_loopback is True
                and p.scheme == "http"
                and host in {"127.0.0.1", "localhost", "::1"}
            ):
                raise ValueError
            authority = ("[" + host + "]") if ":" in host else host.lower()
            self.base_url = (
                p.scheme + "://" + authority + (":" + str(p.port) if p.port is not None else "")
            )
            if not isinstance(token_env, str) or not re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]*", token_env
            ):
                raise ValueError
            token = os.environ.get(token_env, "") if token is None else token
            if (
                not isinstance(token, str)
                or not 32 <= len(token) <= 512
                or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token)
            ):
                raise ValueError
            if (
                type(max_retries) is not int
                or not 0 <= max_retries <= 5
                or type(max_download_bytes) is not int
                or not 1 <= max_download_bytes <= 1024**3
            ):
                raise ValueError
            if type(max_concurrency) is not int or not 1 <= max_concurrency <= 8:
                raise ValueError
        except (TypeError, ValueError):
            raise ResearchToolError("invalid_configuration") from None
        self._token = token
        self.request_timeout, self.operation_timeout = (
            _number(request_timeout),
            _number(operation_timeout),
        )
        self.max_retries, self.max_download_bytes = max_retries, max_download_bytes
        self._semaphore = asyncio.Semaphore(max_concurrency)

    def _sync_request(self, method, path, body, key, guard, output=None):
        headers = {
            "Authorization": "Bearer " + self._token,
            "User-Agent": "SAGE-ResearchTool/1.0",
            "Accept": "text/markdown" if output is not None else "application/json",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
            headers["Idempotency-Key"] = key
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect(), _HTTP(guard), _HTTPS(guard)
        )
        request = urllib.request.Request(
            self.base_url + path, data=body, headers=headers, method=method
        )
        temporary = None
        try:
            with opener.open(request, timeout=guard.check()) as response:
                expected = "text/markdown" if output is not None else "application/json"
                if (
                    response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                    != expected
                ):
                    raise ResearchToolError("invalid_content_type")
                charset = response.headers.get_content_charset()
                if charset is not None and charset.lower().replace("-", "") != "utf8":
                    raise ResearchToolError("invalid_content_type")
                limit = self.max_download_bytes if output is not None else 65536
                length = response.headers.get("Content-Length")
                if length is not None and (
                    not re.fullmatch(r"[0-9]{1,12}", length) or int(length) > limit
                ):
                    raise ResearchToolError(
                        "download_too_large" if output is not None else "invalid_response"
                    )
                if output is not None:
                    output = Path(output)
                    with _file_io(
                        tempfile.NamedTemporaryFile,
                        dir=output.parent,
                        prefix=".sage-research-",
                        delete=False,
                    ) as stream:
                        temporary = Path(stream.name)
                        decoder = codecs.getincrementaldecoder("utf-8")()
                        count = 0
                        while True:
                            guard.check()
                            chunk = response.read(min(65536, limit - count + 1))
                            if not chunk:
                                break
                            count += len(chunk)
                            if count > limit:
                                raise ResearchToolError("download_too_large")
                            decoder.decode(chunk)
                            _file_io(stream.write, chunk)
                        if length is not None and count != int(length):
                            raise http.client.IncompleteRead(b"")
                        decoder.decode(b"", final=True)
                        _file_io(stream.flush)
                        _file_io(os.fsync, stream.fileno())
                    with guard.lock:
                        guard.check()
                        _file_io(os.replace, temporary, output)
                    return output
                content = response.read(limit + 1)
                guard.check()
                if len(content) > limit:
                    raise ResearchToolError("invalid_response")
                if length is not None and len(content) != int(length):
                    raise http.client.IncompleteRead(b"")
                return json.loads(content.decode("utf-8"), object_pairs_hook=_unique)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    async def _request(
        self, method, path, *, body=None, key=None, job_id=None, deadline, output=None
    ):
        for attempt in range(self.max_retries + 1):
            guard = None
            retry_after = None
            status = None
            timed_out = False
            try:
                async with asyncio.timeout_at(deadline):
                    async with self._semaphore:
                        guard = _IOGuard(min(deadline, time.monotonic() + self.request_timeout))
                        return await asyncio.to_thread(
                            self._sync_request, method, path, body, key, guard, output
                        )
            except urllib.error.HTTPError as error:
                status = error.code
                retry_after = error.headers.get("Retry-After")
                error.close()
                if status not in {408, 429, 500, 502, 503, 504}:
                    raise ResearchToolError(
                        "redirect_blocked" if 300 <= status < 400 else "http_error",
                        status=status,
                        job_id=job_id,
                        idempotency_key=key,
                    ) from None
            except (TimeoutError, subprocess.TimeoutExpired):
                timed_out = True
                if time.monotonic() >= deadline:
                    raise ResearchTimeout(job_id=job_id, idempotency_key=key) from None
            except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
                timed_out = isinstance(getattr(error, "reason", None), TimeoutError)
            except (ValueError, UnicodeError, RecursionError):
                raise ResearchToolError(
                    "invalid_response", job_id=job_id, idempotency_key=key
                ) from None
            except ResearchToolError as error:
                error.job_id, error.idempotency_key = job_id, key
                raise
            finally:
                if guard is not None:
                    guard.cancel()
            if attempt == self.max_retries:
                if timed_out:
                    raise ResearchTimeout(job_id=job_id, idempotency_key=key)
                raise ResearchToolError(
                    "http_error" if status is not None else "network_error",
                    status=status,
                    job_id=job_id,
                    retryable=True,
                    idempotency_key=key,
                )
            delay = 0.25 * (2**attempt)
            if retry_after is not None:
                try:
                    delay = (
                        float(int(retry_after))
                        if re.fullmatch(r"[0-9]{1,8}", retry_after)
                        else max(0, parsedate_to_datetime(retry_after).timestamp() - time.time())
                    )
                except (ValueError, TypeError, OverflowError):
                    pass
            if delay >= deadline - time.monotonic():
                raise ResearchTimeout(job_id=job_id, idempotency_key=key)
            await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    @staticmethod
    def _status(data, job_id=None):
        try:
            if not isinstance(data, dict):
                raise ValueError
            found = _uuid(data["id"])
            if job_id is not None and job_id != found:
                raise ValueError
            state = data["status"]
            if state not in {"queued", "running", "complete", "failed"}:
                raise ValueError
            prefix = JOBS + "/" + found
            if "statusUrl" in data and data["statusUrl"] != prefix:
                raise ValueError
            if "reports" in data and data["reports"] != {
                "markdown": prefix + "/report.md",
                "json": prefix + "/report.json",
            }:
                raise ValueError
            for field in ("cached", "idempotentReplay", "retryable"):
                if field in data and type(data[field]) is not bool:
                    raise ValueError
            if state == "failed":
                code = data.get("errorCode")
                raise ResearchFailed(
                    code if code in _SAFE_ERRORS else "task_failed",
                    job_id=found,
                    retryable=data.get("retryable") is True,
                )
            return data
        except ResearchFailed:
            raise
        except (ValueError, KeyError, TypeError, ResearchToolError):
            raise ResearchToolError("invalid_response", job_id=job_id) from None

    async def submit_research(self, query, days=30, *, idempotency_key, webhook_id=None):
        if (
            not isinstance(query, str)
            or not 2 <= len(query) <= 120
            or type(days) is not int
            or not 7 <= days <= 365
        ):
            raise ResearchToolError("invalid_request")
        if not isinstance(idempotency_key, str) or not re.fullmatch(
            r"[\x21-\x7e]{1,128}", idempotency_key
        ):
            raise ResearchToolError("invalid_idempotency_key")
        payload = {"query": query, "days": days}
        if webhook_id is not None:
            if not isinstance(webhook_id, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", webhook_id
            ):
                raise ResearchToolError("invalid_request")
            payload["webhook_id"] = webhook_id
        try:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except UnicodeError:
            raise ResearchToolError("invalid_request") from None
        if len(body) > 2048:
            raise ResearchToolError("invalid_request")
        data = await self._request(
            "POST",
            JOBS,
            body=body,
            key=idempotency_key,
            deadline=time.monotonic() + self.operation_timeout,
        )
        return self._status(data)

    async def get_status(self, job_id):
        job_id = _uuid(job_id)
        return self._status(
            await self._request(
                "GET",
                JOBS + "/" + job_id,
                job_id=job_id,
                deadline=time.monotonic() + self.operation_timeout,
            ),
            job_id,
        )

    async def download_markdown(self, job_id, output_path):
        job_id = _uuid(job_id)
        deadline = time.monotonic() + self.operation_timeout
        status = self._status(
            await self._request("GET", JOBS + "/" + job_id, job_id=job_id, deadline=deadline),
            job_id,
        )
        if status["status"] != "complete":
            raise ResearchToolError("report_not_ready", job_id=job_id)
        if "reports" not in status:
            raise ResearchToolError("invalid_response", job_id=job_id)
        return await self._request(
            "GET",
            JOBS + "/" + job_id + "/report.md",
            job_id=job_id,
            deadline=deadline,
            output=output_path,
        )

    async def wait_and_download_markdown(self, job_id, output_path, *, timeout, poll_interval=3.0):
        job_id = _uuid(job_id)
        deadline = time.monotonic() + _number(timeout)
        interval = _number(poll_interval)
        while True:
            if time.monotonic() >= deadline:
                raise ResearchTimeout(job_id=job_id)
            status = self._status(
                await self._request("GET", JOBS + "/" + job_id, job_id=job_id, deadline=deadline),
                job_id,
            )
            if status["status"] == "complete":
                if "reports" not in status:
                    raise ResearchToolError("invalid_response", job_id=job_id)
                return await self._request(
                    "GET",
                    JOBS + "/" + job_id + "/report.md",
                    job_id=job_id,
                    deadline=deadline,
                    output=output_path,
                )
            await asyncio.sleep(min(interval, max(0, deadline - time.monotonic())))


class ReplayStore:
    """Private persistent receiver inbox. handler(db,event) shares its transaction."""

    def __init__(self, path, *, owner, service="agent-research", handler=None):
        if (
            not isinstance(owner, str)
            or not _OWNER.fullmatch(owner)
            or not isinstance(service, str)
            or not _OWNER.fullmatch(service)
        ):
            raise ResearchToolError("invalid_webhook_configuration")
        self.owner, self.service, self.handler = owner, service, handler
        self.path = Path(path).absolute()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)
            fresh = True
        except FileExistsError:
            fresh = False
        info = self.path.lstat()
        if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and info.st_mode & 0o077):
            raise ResearchToolError("invalid_webhook_store")
        try:
            with self._db() as db:
                if fresh:
                    db.execute("CREATE TABLE webhook_receipt_schema(service TEXT PRIMARY KEY)")
                    db.execute(
                        "INSERT INTO webhook_receipt_schema VALUES ('agent-webhook-receiver-v1')"
                    )
                    db.execute(
                        "CREATE TABLE receipts(service TEXT,owner TEXT,event TEXT,body_hash TEXT NOT NULL,PRIMARY KEY(service,owner,event))"
                    )
                if db.execute("SELECT service FROM webhook_receipt_schema").fetchall() != [
                    ("agent-webhook-receiver-v1",)
                ]:
                    raise ValueError
        except (sqlite3.Error, ValueError):
            raise ResearchToolError("invalid_webhook_store") from None

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=5)
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def _accept(self, event, body):
        digest = hashlib.sha256(body).hexdigest()
        key = (self.service, self.owner, event["eventId"])
        try:
            with self._db() as db:
                previous = db.execute(
                    "SELECT body_hash FROM receipts WHERE service=? AND owner=? AND event=?", key
                ).fetchone()
                if previous is not None:
                    if previous[0] != digest:
                        raise ValueError
                    return {"alreadyProcessed": True, "event": event}
                db.execute("INSERT INTO receipts VALUES (?,?,?,?)", (*key, digest))
                if self.handler is not None:
                    self.handler(db, event)
        except Exception:
            raise ResearchToolError("invalid_webhook_receipt") from None
        return {"alreadyProcessed": False, "event": event}


def verify_webhook(body_bytes, headers, *, secret, replay_store, now=None):
    """Authenticate exact raw bytes, bind owner/service, then atomically deduplicate."""
    try:
        if not isinstance(body_bytes, bytes) or len(body_bytes) > MAX_WEBHOOK_BYTES:
            raise ValueError
        if (
            not isinstance(secret, str)
            or not re.fullmatch(r"[A-Za-z0-9._~+/-]{32,512}={0,2}", secret)
            or len(set(secret)) < 12
        ):
            raise ValueError
        items = list(headers.items()) if isinstance(headers, Mapping) else list(headers)
        stamps = [v for k, v in items if k.lower() == "x-research-timestamp"]
        signs = [v for k, v in items if k.lower() == "x-research-signature"]
        if (
            len(stamps) != 1
            or len(signs) != 1
            or not isinstance(stamps[0], str)
            or not re.fullmatch(r"0|[1-9][0-9]{0,11}", stamps[0])
        ):
            raise ValueError
        stamp = int(stamps[0])
        current = time.time() if now is None else now
        if (
            type(current) not in (int, float)
            or not math.isfinite(current)
            or abs(current - stamp) > 300
        ):
            raise ValueError
        if not isinstance(signs[0], str) or not re.fullmatch(r"sha256=[0-9a-f]{64}", signs[0]):
            raise ValueError
        expected = (
            "sha256="
            + hmac.new(
                secret.encode("ascii"), f"{stamp}.".encode("utf-8") + body_bytes, hashlib.sha256
            ).hexdigest()
        )
        if not hmac.compare_digest(signs[0], expected):
            raise ValueError
        data = json.loads(body_bytes, object_pairs_hook=_unique)
        if not isinstance(data, dict) or set(data) != {
            "service",
            "owner",
            "eventId",
            "jobId",
            "status",
            "finishedAt",
            "reports",
        }:
            raise ValueError
        if data["service"] != replay_store.service or data["owner"] != replay_store.owner:
            raise ValueError
        _uuid(data["eventId"])
        job = _uuid(data["jobId"])
        if not isinstance(data["finishedAt"], str) or not data["finishedAt"].endswith("Z"):
            raise ValueError
        datetime.fromisoformat(data["finishedAt"].replace("Z", "+00:00"))
        reports = {
            "markdown": JOBS + "/" + job + "/report.md",
            "json": JOBS + "/" + job + "/report.json",
        }
        if data["status"] not in {"complete", "failed"} or data["reports"] != (
            reports if data["status"] == "complete" else {}
        ):
            raise ValueError
    except (
        TypeError,
        ValueError,
        KeyError,
        AttributeError,
        UnicodeError,
        RecursionError,
        ResearchToolError,
    ):
        raise ResearchToolError("invalid_webhook_receipt") from None
    return replay_store._accept(data, body_bytes)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ResearchToolError("invalid_arguments")  # Never echo argv or tokens.


def main(argv=None):
    token = None
    try:
        parser = _Parser(description=__doc__, allow_abbrev=False)
        commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
        for command in ("submit", "status", "wait", "download"):
            p = commands.add_parser(command, allow_abbrev=False)
            p.add_argument("--base-url", required=True)
            auth = p.add_mutually_exclusive_group()
            auth.add_argument("--token-env", default="SAGE_RESEARCH_API_TOKEN")
            auth.add_argument("--token-file", type=Path)
            p.add_argument("--allow-insecure-loopback", action="store_true")
            p.add_argument("--timeout", type=float, default=900 if command == "wait" else 30)
            if command == "submit":
                p.add_argument("--query", required=True)
                p.add_argument("--days", type=int, default=30)
                p.add_argument("--idempotency-key", required=True)
                p.add_argument("--webhook-id")
            else:
                p.add_argument("--job-id", required=True)
            if command in {"wait", "download"}:
                p.add_argument("--output", type=Path, required=True)
        args = parser.parse_args(argv)
        token = (
            _private_text(args.token_file)
            if args.token_file
            else os.environ.get(args.token_env, "")
        )
        client = ResearchToolClient(
            args.base_url,
            token=token,
            allow_insecure_loopback=args.allow_insecure_loopback,
            operation_timeout=args.timeout,
        )

        async def run():
            if args.command == "submit":
                result = await client.submit_research(
                    args.query,
                    args.days,
                    idempotency_key=args.idempotency_key,
                    webhook_id=args.webhook_id,
                )
            elif args.command == "status":
                result = await client.get_status(args.job_id)
            else:
                path = (
                    await client.wait_and_download_markdown(
                        args.job_id, args.output, timeout=args.timeout
                    )
                    if args.command == "wait"
                    else await client.download_markdown(args.job_id, args.output)
                )
                return {"id": args.job_id, "status": "downloaded", "path": str(path)}
            return {
                k: result[k]
                for k in (
                    "id",
                    "status",
                    "cached",
                    "idempotentReplay",
                    "statusUrl",
                )
                if k in result
            }

        output = {"ok": True, **asyncio.run(run())}
        code = 0
    except ResearchToolError as error:
        output = {"ok": False, **error.as_dict()}
        code = 1
        print("Research Tool failed; see the structured errorCode.", file=sys.stderr)
    except (OSError, ValueError, KeyboardInterrupt):
        output = {"ok": False, "errorCode": "client_error"}
        code = 1
        print("Research Tool could not complete the operation.", file=sys.stderr)
    rendered = json.dumps(output, ensure_ascii=True)
    print(rendered.replace(token, "[redacted]") if token else rendered)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
