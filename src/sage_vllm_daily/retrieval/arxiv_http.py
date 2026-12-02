"""arXiv HTTP: paced attempts, bounded streaming, and a persistent parse-only cache."""

import hashlib
import json
import os
import time
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from types import SimpleNamespace

import httpx

from sage_vllm_daily.collectors.arxiv_atom import parse_arxiv_feed
from sage_vllm_daily.retrieval.arxiv_mapping import query_params
from sage_vllm_daily.retrieval.errors import CollectionError

API_URL = "https://export.arxiv.org/api/query"
SAVED_HEADERS = {"content-type", "retry-after", "etag", "last-modified"}
MINIMUM_INTERVAL_SECONDS = 3.0
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
# These mean the run cannot make further progress on this source.
TERMINAL_CODES = {"raw_byte_budget", "elapsed_budget", "request_budget", "page_budget"}


def utcnow():
    return datetime.now(timezone.utc)


def canonical_url(expression: str, page_size: int, offset: int) -> str:
    """The exact request URL for one logical page; shared by transport and replay."""
    query = SimpleNamespace(expression=expression, page_size=page_size)
    return str(httpx.URL(API_URL, params=query_params(query, offset)))


class ArxivCache:
    """Content-addressed cache for pages that already passed pagination checks.

    A hit reuses the original capture time; `reused_at` records this run. Failed,
    truncated or semantically rejected pages are never promoted here.
    """

    def __init__(self, directory: Path, *, ttl_seconds: float, now=utcnow):
        self.directory = Path(directory)
        self.ttl_seconds = ttl_seconds
        self.now = now
        self.blobs = self.directory / "sha256"
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.index_path = self.directory / "index.json"
        self.entries = self._load()

    def _load(self):
        if not self.index_path.is_file():
            return {}
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def key(url: str) -> str:
        return hashlib.sha256(url.encode("utf-8")).hexdigest()

    def _write_index(self):
        temporary = self.index_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(self.entries, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, self.index_path)

    def lookup(self, key: str):
        entry = self.entries.get(key)
        if not isinstance(entry, dict):
            return None
        try:
            captured = datetime.fromisoformat(entry["captured_at"])
            digest = entry["sha256"]
            size = int(entry["body_bytes"])
        except (KeyError, TypeError, ValueError):
            return None
        if self.ttl_seconds >= 0 and (self.now() - captured).total_seconds() > self.ttl_seconds:
            return None
        path = self.blobs / f"{digest}.atom.xml"
        if not path.is_file():
            return None
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != digest or len(body) != size:
            return None
        return {**entry, "body": body, "captured": captured}

    def store(self, key: str, url: str, body: bytes, headers: dict[str, str], captured_at):
        digest = hashlib.sha256(body).hexdigest()
        blob = self.blobs / f"{digest}.atom.xml"
        if not blob.is_file():
            temporary = blob.with_suffix(".tmp")
            temporary.write_bytes(body)
            os.replace(temporary, blob)
        self.entries[key] = {
            "url": url,
            "sha256": digest,
            "body_bytes": len(body),
            # Preserve the original capture time; a later run must not look newer.
            "captured_at": captured_at.isoformat(),
            "headers": {k: v for k, v in headers.items() if k.lower() in SAVED_HEADERS},
        }
        self._write_index()

    def discard(self, key: str):
        if key in self.entries:
            del self.entries[key]
            self._write_index()


class ArxivHTTP:
    """One arXiv transport sharing the run ledger, recorder and optional cache."""

    def __init__(
        self,
        request,
        root: Path,
        *,
        client: httpx.Client,
        ledger,
        recorder,
        cache: ArxivCache | None = None,
        offline: bool = False,
        now=utcnow,
        sleep=time.sleep,
        minimum_interval: float = MINIMUM_INTERVAL_SECONDS,
    ):
        self.request, self.root, self.client = request, root, client
        self.ledger, self.recorder = ledger, recorder
        self.cache, self.offline = cache, offline
        self.now, self.sleep = now, sleep
        self.minimum_interval = minimum_interval

    body_format = "atom"
    invalid_body_code = "invalid_atom"

    def validate_body(self, body):
        parse_arxiv_feed(body)

    def url_for(self, query, offset) -> str:
        return canonical_url(query.expression, query.page_size, offset)

    def _cached(self, url, query, offset):
        if self.cache is None:
            return None
        hit = self.cache.lookup(self.cache.key(url))
        if hit is None or hit.get("url") != url:
            return None
        body = hit["body"]
        if len(body) > self.ledger.remaining_bytes():
            raise CollectionError("raw_byte_budget")
        self.ledger.consume_bytes(len(body))
        raw = self.recorder.record(
            source_type="arxiv",
            url=url,
            status=200,
            headers=hit.get("headers", {}),
            body=body,
            body_format=self.body_format,
            query_id=query.query_id,
            page_offset=offset,
            origin="cache",
            captured_at=hit["captured"],
            reused_at=self.now(),
        )
        return body, raw

    def remember(self, query, offset, body: bytes, raw):
        """Promote a page to the cache only after its semantic checks passed."""
        if self.cache is None or raw.origin == "cache":
            return
        url = self.url_for(query, offset)
        self.cache.store(self.cache.key(url), url, body, raw.headers, captured_at=raw.captured_at)

    def forget(self, query, offset):
        if self.cache is not None:
            self.cache.discard(self.cache.key(self.url_for(query, offset)))

    def get(self, query, offset):
        url = self.url_for(query, offset)
        cached = self._cached(url, query, offset)
        if cached is not None:
            return cached
        if self.offline:
            raise CollectionError("cache_miss")
        delay = 0.0
        for attempt in range(self.request.retry.max_attempts):
            # Every attempt is paced and charged; Retry-After is never shortened.
            self.ledger.before_request(
                "arxiv", minimum_interval=self.minimum_interval, retry_delay=delay
            )
            request = self.client.build_request(
                "GET",
                url,
                headers={
                    "Accept": "application/atom+xml" if self.body_format == "atom" else "text/html",
                    "User-Agent": "auto-research-report/0.1 (arxiv collection)",
                },
                timeout=min(self.request.retry.timeout_seconds, self.ledger.remaining_seconds()),
            )
            status, headers, error = None, {}, None
            chunks: list[bytes] = []
            try:
                with closing(
                    self.client.send(request, stream=True, follow_redirects=False)
                ) as response:
                    status, headers = response.status_code, dict(response.headers)
                    for chunk in response.iter_bytes(chunk_size=65536):
                        try:
                            remaining = self.ledger.remaining_bytes()
                            if len(chunk) > remaining:
                                chunks.append(chunk[:remaining])
                                self.ledger.consume_received_bytes(remaining)
                                error = "raw_byte_budget"
                                break
                            chunks.append(chunk)
                            self.ledger.consume_received_bytes(len(chunk))
                        except CollectionError as exc:
                            # The attempt already happened; keep what arrived.
                            error = exc.code if exc.code in TERMINAL_CODES else "elapsed_budget"
                            break
                        if self.ledger.remaining_seconds() <= 0:
                            error = "elapsed_budget"
                            break
            except httpx.TransportError:
                error = "transport_error"
            finally:
                # Whatever arrived before an error is still archived and hashed.
                body = b"".join(chunks)
            raw = self.recorder.record(
                source_type="arxiv",
                url=str(request.url),
                status=status,
                headers={k: v for k, v in headers.items() if k.lower() in SAVED_HEADERS},
                body=body,
                error=error or (None if status == 200 else f"http_{status}"),
                body_format=self.body_format,
                query_id=query.query_id,
                page_offset=offset,
                retry_index=attempt,
            )
            if error in TERMINAL_CODES:
                raise CollectionError(error, raw.response_id)
            if error is None and status == 200:
                try:
                    self.validate_body(body)
                except ValueError:
                    # Malformed XML is archived but never cached.
                    raise CollectionError(self.invalid_body_code, raw.response_id) from None
                return body, raw
            code = error or f"http_{status}"
            retryable = error == "transport_error" or status in RETRYABLE_STATUS
            if not retryable or attempt + 1 >= self.request.retry.max_attempts:
                raise CollectionError("rate_limited" if status == 429 else code, raw.response_id)
            delay = self.request.retry.base_delay_seconds * 2**attempt
            if status in (429, 503):
                value = headers.get("retry-after")
                seconds = None
                if value:
                    try:
                        seconds = float(value)
                    except ValueError:
                        try:
                            target = parsedate_to_datetime(value)
                            if target.tzinfo is not None:
                                seconds = (target - self.now()).total_seconds()
                        except (TypeError, ValueError, OverflowError):
                            seconds = None
                # An unparseable Retry-After must never be shortened.
                delay = max(
                    delay,
                    seconds if seconds is not None else self.request.retry.max_delay_seconds,
                )
            if (
                delay > self.request.retry.max_delay_seconds
                or delay >= self.ledger.remaining_seconds()
            ):
                raise CollectionError(
                    "rate_limit_wait" if status == 429 else "retry_wait_budget", raw.response_id
                )
        raise AssertionError("unreachable")
