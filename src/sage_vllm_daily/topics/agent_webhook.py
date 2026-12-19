"""Registered HTTPS callbacks, bounded outbox delivery and durable receipt dedup.

Only application-owned registry entries supply URLs/secrets. Nothing from a
research request can choose headers, a proxy or an arbitrary destination.
"""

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
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

MAX_BODY_BYTES = 16384
MAX_RESPONSE_BYTES = 4096
SERVICE = "agent-research"
WEBHOOK_ENV = "AGENT_RESEARCH_WEBHOOKS_JSON"
_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_TRANSLATION = tuple(
    ipaddress.ip_network(v) for v in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")
)


class WebhookError(ValueError):
    def __init__(self):
        super().__init__("Invalid webhook configuration or receipt")


class DeliveryError(RuntimeError):
    def __init__(self, code, *, permanent=False):
        self.code, self.permanent = code, permanent
        super().__init__("Webhook delivery failed")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise WebhookError()
        result[key] = value
    return result


def _key(secret):
    if not isinstance(secret, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]{32,512}={0,2}", secret):
        raise WebhookError()
    if len(set(secret)) < 12:
        raise WebhookError()
    return secret.encode("ascii")


def _url(url):
    try:
        if not isinstance(url, str) or not 1 <= len(url) <= 2048 or not url.isascii():
            raise ValueError
        if any(c.isspace() or ord(c) < 33 or ord(c) == 127 for c in url):
            raise ValueError
        p = urlsplit(url)
        host = (p.hostname or "").lower().rstrip(".")
        if p.scheme != "https" or not host or p.username is not None or p.password is not None:
            raise ValueError
        if p.fragment or p.query or "%" in host or "\\" in url:
            raise ValueError
        port = 443 if p.port is None else p.port
        if (
            not 1 <= port <= 65535
            or host == "localhost"
            or host.endswith((".localhost", ".local", ".internal"))
        ):
            raise ValueError
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if len(host) > 253 or any(
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in host.split(".")
            ):
                raise ValueError
        return host, port, p.path or "/"
    except (ValueError, TypeError):
        raise WebhookError() from None


@dataclass(frozen=True)
class Endpoint:
    url: str = field(repr=False)
    secret: str = field(repr=False)


class WebhookRegistry:
    def __init__(self, entries=None):
        self._entries = {}
        try:
            if entries is None:
                entries = {}
            if not isinstance(entries, dict) or len(entries) > 128:
                raise ValueError
            for owner, endpoints in entries.items():
                if (
                    not isinstance(owner, str)
                    or not _OWNER.fullmatch(owner)
                    or not isinstance(endpoints, dict)
                    or len(endpoints) > 16
                ):
                    raise ValueError
                for endpoint_id, value in endpoints.items():
                    if not isinstance(endpoint_id, str) or not _ID.fullmatch(endpoint_id):
                        raise ValueError
                    if not isinstance(value, dict) or set(value) != {"url", "secret"}:
                        raise ValueError
                    _url(value["url"])
                    _key(value["secret"])
                    self._entries[owner, endpoint_id] = Endpoint(value["url"], value["secret"])
        except (TypeError, ValueError):
            raise WebhookError() from None

    @classmethod
    def from_env(cls, environ=None):
        env = os.environ if environ is None else environ
        try:
            raw = env.get(WEBHOOK_ENV)
            if raw is not None and (not isinstance(raw, str) or len(raw.encode("utf-8")) > 65536):
                raise ValueError
            registry = cls(json.loads(raw, object_pairs_hook=_unique) if raw is not None else {})
            if registry._entries and env.get("AGENT_RESEARCH_API_KEYS") is not None:
                bearer = json.loads(env["AGENT_RESEARCH_API_KEYS"], object_pairs_hook=_unique)
                if not isinstance(bearer, dict):
                    raise ValueError
                digests = set()
                for values in bearer.values():
                    if not isinstance(values, (str, list)):
                        raise ValueError
                    for token in [values] if isinstance(values, str) else values:
                        if not isinstance(token, str):
                            raise ValueError
                        digests.add(hashlib.sha256(token.encode("utf-8")).digest())
                if any(
                    hashlib.sha256(endpoint.secret.encode("ascii")).digest() in digests
                    for endpoint in registry._entries.values()
                ):
                    raise ValueError
            return registry
        except (TypeError, ValueError, RecursionError):
            raise WebhookError() from None

    def get(self, owner, endpoint_id):
        return self._entries.get((owner, endpoint_id))


def _dns(host, port, deadline):
    # Existing killable stdlib resolver, not an unbounded getaddrinfo thread.
    from sage_vllm_daily.http_deadline import _resolve_addresses

    try:
        return [row[4][0] for row in _resolve_addresses(host, port, deadline)]
    except Exception:
        if time.monotonic() >= deadline:
            raise TimeoutError from None
        raise OSError("Webhook DNS unavailable") from None


def public_target(url, *, resolve=None, deadline):
    if time.monotonic() >= deadline:
        raise TimeoutError
    host, port, path = _url(url)
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    addresses = [str(literal)] if literal is not None else (resolve or _dns)(host, port, deadline)
    if time.monotonic() >= deadline:
        raise TimeoutError
    if not isinstance(addresses, (tuple, list)) or not 1 <= len(addresses) <= 32:
        raise DeliveryError("blocked_destination", permanent=True)
    checked = []
    for value in addresses:
        try:
            if not isinstance(value, str) or "%" in value:
                raise ValueError
            address = ipaddress.ip_address(value)
            if isinstance(address, ipaddress.IPv6Address):
                if address.ipv4_mapped is not None or any(
                    address in network for network in _TRANSLATION
                ):
                    raise ValueError
            if (
                not address.is_global
                or address.is_private
                or address.is_loopback
                or address.is_link_local
                or address.is_reserved
                or address.is_multicast
                or address.is_unspecified
            ):
                raise ValueError
            checked.append(str(address))
        except ValueError:
            raise DeliveryError("blocked_destination", permanent=True) from None
    return host, port, path, tuple(dict.fromkeys(checked))


def post_pinned(target, body, headers, *, deadline):
    """Numeric socket + original HTTPS Host/SNI. stdlib ignores env proxies.

    The absolute deadline watchdog shuts down the active socket, including
    slow headers/bodies. No redirect handler exists; only one POST is made.
    """
    host, port, path, addresses = target

    def remaining():
        value = deadline - time.monotonic()
        if value <= 0:
            raise TimeoutError
        return value

    active = [None]

    class PinnedHTTPS(http.client.HTTPSConnection):
        def connect(self):
            address = ipaddress.ip_address(addresses[0])
            self.sock = socket.socket(
                socket.AF_INET6 if address.version == 6 else socket.AF_INET, socket.SOCK_STREAM
            )
            active[0] = self.sock
            self.sock.settimeout(remaining())
            self.sock.connect((str(address), port))
            self.sock = ssl.create_default_context().wrap_socket(
                self.sock, server_hostname=host, do_handshake_on_connect=False
            )
            active[0] = self.sock
            self.sock.settimeout(remaining())
            self.sock.do_handshake()

    connection = PinnedHTTPS(host, port, timeout=remaining())

    def abort():
        sock = active[0]
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    timer = threading.Timer(remaining(), abort)
    timer.daemon = True
    timer.start()
    try:
        connection.request("POST", path, body=body, headers=headers)
        response = connection.getresponse()
        if 300 <= response.status < 400:
            raise DeliveryError("redirect_blocked", permanent=True)
        if not 200 <= response.status < 300:
            raise DeliveryError("http_error")
        content = response.read(MAX_RESPONSE_BYTES + 1)
        if len(content) > MAX_RESPONSE_BYTES:
            raise DeliveryError("response_too_large")
        remaining()
        return response.status
    finally:
        abort()
        connection.close()
        timer.cancel()
        timer.join(timeout=1)


def sign_webhook(secret, timestamp, raw_body):
    if (
        type(timestamp) is not int
        or not 0 <= timestamp < 10**12
        or not isinstance(raw_body, bytes)
        or len(raw_body) > MAX_BODY_BYTES
    ):
        raise WebhookError()
    return (
        "sha256="
        + hmac.new(
            _key(secret), f"{timestamp}.".encode("utf-8") + raw_body, hashlib.sha256
        ).hexdigest()
    )


def verify_webhook(raw_body, headers, *, secret, owner, service=SERVICE, now=None):
    """Pure authentication/schema validation; persistent dedup is ReplayStore.receive."""
    try:
        if not isinstance(raw_body, bytes) or len(raw_body) > MAX_BODY_BYTES:
            raise ValueError
        items = list(headers.items()) if isinstance(headers, Mapping) else list(headers)
        timestamps = [v for k, v in items if k.lower() == "x-research-timestamp"]
        signatures = [v for k, v in items if k.lower() == "x-research-signature"]
        if (
            len(timestamps) != 1
            or len(signatures) != 1
            or not isinstance(timestamps[0], str)
            or not re.fullmatch(r"0|[1-9][0-9]{0,11}", timestamps[0])
        ):
            raise ValueError
        timestamp = int(timestamps[0])
        current = time.time() if now is None else now
        if (
            type(current) not in (int, float)
            or not math.isfinite(current)
            or abs(current - timestamp) > 300
        ):
            raise ValueError
        if not isinstance(signatures[0], str) or not re.fullmatch(
            r"sha256=[0-9a-f]{64}", signatures[0]
        ):
            raise ValueError
        if not hmac.compare_digest(signatures[0], sign_webhook(secret, timestamp, raw_body)):
            raise ValueError
        data = json.loads(raw_body, object_pairs_hook=_unique)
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
        if (
            not isinstance(service, str)
            or not _OWNER.fullmatch(service)
            or data["service"] != service
            or data["owner"] != owner
            or not isinstance(owner, str)
            or not _OWNER.fullmatch(owner)
        ):
            raise ValueError
        for key in ("eventId", "jobId"):
            if not isinstance(data[key], str) or str(UUID(data[key])) != data[key]:
                raise ValueError
        if not isinstance(data["finishedAt"], str) or not data["finishedAt"].endswith("Z"):
            raise ValueError
        datetime.fromisoformat(data["finishedAt"].replace("Z", "+00:00"))
        prefix = f"/api/agent/research/jobs/{data['jobId']}"
        reports = {"markdown": prefix + "/report.md", "json": prefix + "/report.json"}
        if data["status"] not in {"complete", "failed"} or data["reports"] != (
            reports if data["status"] == "complete" else {}
        ):
            raise ValueError
        return data
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        raise WebhookError() from None


class ReplayStore:
    """Receiver reference inbox: verify first, insert once under SQLite lock.

    An optional handler(db,event) can commit its SQLite side effect in this SAME
    transaction. External effects still need their own idempotency; a receipt
    alone never promises exactly-once delivery across an external system.
    """

    def __init__(self, path):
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
            raise WebhookError()
        with self._connection() as db:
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
                raise WebhookError()

    @contextmanager
    def _connection(self):
        db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=5)
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def receive(self, raw_body, headers, *, secret, owner, service=SERVICE, now=None, handler=None):
        event = verify_webhook(
            raw_body, headers, secret=secret, owner=owner, service=service, now=now
        )
        digest = hashlib.sha256(raw_body).hexdigest()
        key = (service, owner, event["eventId"])
        with self._connection() as db:
            old = db.execute(
                "SELECT body_hash FROM receipts WHERE service=? AND owner=? AND event=?", key
            ).fetchone()
            if old is not None:
                if old[0] != digest:
                    raise WebhookError()
                return {"alreadyProcessed": True, "event": event}
            db.execute("INSERT INTO receipts VALUES (?,?,?,?)", (*key, digest))
            if handler is not None:
                handler(db, event)
        return {"alreadyProcessed": False, "event": event}


class OutboxDispatcher:
    def __init__(self, store, registry, *, resolve=None, post=None, timeout=5, poll_seconds=0.25):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 5:
            raise ValueError("Invalid webhook timeout")
        if (
            type(poll_seconds) not in (int, float)
            or not math.isfinite(poll_seconds)
            or not 0 < poll_seconds <= 1
        ):
            raise ValueError("Invalid webhook polling interval")
        self.store, self.registry, self.resolve, self.post = (
            store,
            registry,
            resolve,
            post or post_pinned,
        )
        self.timeout, self.poll_seconds = timeout, poll_seconds
        self.stopping, self.wake = threading.Event(), threading.Event()
        self.thread = None

    def start(self):
        if self.thread is not None and self.thread.is_alive():
            return
        self.stopping.clear()
        self.thread = threading.Thread(target=self._run, name="agent-webhook-outbox", daemon=True)
        self.thread.start()

    def notify(self):
        self.wake.set()

    def ready(self):
        return self.thread is not None and self.thread.is_alive() and not self.stopping.is_set()

    def stop(self):
        self.stopping.set()
        self.wake.set()
        if self.thread is not None:
            self.thread.join(timeout=self.timeout + 2)
            if self.thread.is_alive():
                raise RuntimeError("Webhook dispatcher did not stop")

    def _run(self):
        while not self.stopping.is_set():
            self.wake.clear()
            try:
                if self.deliver_once():
                    continue
            except Exception:
                # Database problems retain the claimed lease. No URL/secret or
                # request body is ever sent to logging/exception tracebacks.
                pass
            self.wake.wait(self.poll_seconds)

    def deliver_once(self):
        row = self.store.claim_webhook()
        if row is None:
            return False
        error = None
        permanent = False
        try:
            endpoint = self.registry.get(row["owner_key_id"], row["webhook_id"])
            if endpoint is None:
                raise DeliveryError("not_registered", permanent=True)
            deadline = time.monotonic() + self.timeout
            target = public_target(endpoint.url, resolve=self.resolve, deadline=deadline)
            if self.stopping.is_set():
                raise DeliveryError("interrupted")
            timestamp = int(self.store._now())
            headers = {
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": "SAGE-AgentResearch-Webhook/1.0",
                "X-Research-Timestamp": str(timestamp),
                "X-Research-Signature": sign_webhook(endpoint.secret, timestamp, row["body"]),
            }
            status = self.post(target, row["body"], headers, deadline=deadline)
            if type(status) is not int or not 200 <= status < 300:
                raise DeliveryError(
                    "redirect_blocked"
                    if type(status) is int and 300 <= status < 400
                    else "http_error",
                    permanent=type(status) is int and 300 <= status < 400,
                )
        except DeliveryError as exc:
            error, permanent = exc.code, exc.permanent
        except WebhookError:
            error, permanent = "blocked_destination", True
        except TimeoutError:
            error = "timeout"
        except Exception:
            error = "network_error"
        self.store.finish_webhook(
            row["event_id"], row["claim_token"], error=error, permanent=permanent
        )
        return True
