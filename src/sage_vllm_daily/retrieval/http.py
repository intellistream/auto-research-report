"""Bounded GitHub HTTP with an append-only attempt ledger and immutable body blobs."""

import hashlib
import json
import os
import time
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from sage_vllm_daily.retrieval.contracts import GitHubSource, RawResponse, RetrievalRequest

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
SAVED_HEADERS = {
    "link",
    "retry-after",
    "x-ratelimit-remaining",
    "x-ratelimit-reset",
    "x-ratelimit-resource",
    "etag",
    "last-modified",
    "content-type",
    "x-github-request-id",
}


def utcnow():
    return datetime.now(timezone.utc)


class CollectionError(Exception):
    def __init__(self, code: str, response_id: str | None = None):
        super().__init__(code)
        self.code = code
        self.response_id = response_id


def check_url(url: str):
    parsed = httpx.URL(url)
    if (
        parsed.scheme != "https"
        or parsed.host != "api.github.com"
        or parsed.port not in (443, None)
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise CollectionError("unsafe_pagination")


class ArchivedHTTP:
    def __init__(
        self,
        request: RetrievalRequest,
        root: Path,
        *,
        client: httpx.Client,
        now=utcnow,
        sleep=time.sleep,
    ):
        self.request, self.root, self.client = request, root, client
        self.now, self.sleep = now, sleep
        self.responses: list[RawResponse] = []
        self.bytes = 0
        self.started = time.monotonic()
        self.token = ""
        for source in request.sources:
            if isinstance(source, GitHubSource):
                self.token = os.environ.get(source.credential_env, "").strip()
        (root / "raw/sha256").mkdir(parents=True, exist_ok=True)

    def remaining_seconds(self):
        return self.request.budget.max_elapsed_seconds - (time.monotonic() - self.started)

    def _record(self, *, url, status, headers, body, error=None):
        # Credentials are never persisted, including accidental response echoes.
        if self.token and self.token.encode() in body:
            body, error = b"", "credential_echo"
        digest = hashlib.sha256(body).hexdigest() if body else None
        if digest:
            path = self.root / "raw/sha256" / f"{digest}.json"
            if not path.exists():
                path.write_bytes(body)
        item = RawResponse(
            response_id=f"a{len(self.responses) + 1:06d}",
            url=url,
            captured_at=self.now(),
            status_code=status,
            headers={
                k: v
                for k, v in headers.items()
                if k.lower() in SAVED_HEADERS and (not self.token or self.token not in v)
            },
            body_sha256=digest,
            body_bytes=len(body),
            error=error,
        )
        self.responses.append(item)
        with (self.root / "raw/index.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(item.model_dump_json() + "\n")
        return item

    def get(self, path: str, params: dict | None = None):
        url = path if path.startswith("https://") else API_ROOT + path
        check_url(url)
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "auto-research-report/0.1",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        for attempt in range(self.request.retry.max_attempts):
            if len(self.responses) >= self.request.budget.max_requests:
                raise CollectionError("request_budget")
            if self.remaining_seconds() <= 0:
                raise CollectionError("elapsed_budget")
            req = self.client.build_request(
                "GET",
                url,
                params=params,
                headers=headers,
                timeout=min(self.request.retry.timeout_seconds, self.remaining_seconds()),
            )
            body, status, response_headers, error = b"", None, {}, None
            try:
                with closing(
                    self.client.send(req, stream=True, follow_redirects=False)
                ) as response:
                    status, response_headers = response.status_code, dict(response.headers)
                    chunks = []
                    for chunk in response.iter_bytes(chunk_size=65536):
                        remaining = self.request.budget.max_raw_bytes - self.bytes
                        if len(chunk) > remaining:
                            chunks.append(chunk[:remaining])
                            self.bytes += remaining
                            error = "raw_byte_budget"
                            break
                        chunks.append(chunk)
                        self.bytes += len(chunk)
                        if self.remaining_seconds() <= 0:
                            error = "elapsed_budget"
                            break
                    body = b"".join(chunks)
            except httpx.TransportError:
                error = "transport_error"
            raw = self._record(
                url=str(req.url), status=status, headers=response_headers, body=body, error=error
            )
            if raw.error and raw.error != "transport_error":
                raise CollectionError(raw.error, raw.response_id)
            if error is None and status == 200:
                try:
                    return json.loads(body), raw
                except (ValueError, UnicodeError):
                    raise CollectionError("invalid_json", raw.response_id) from None
            rate_limited = status == 429 or (
                status == 403
                and (
                    response_headers.get("x-ratelimit-remaining") == "0"
                    or "retry-after" in response_headers
                    or b"secondary rate limit" in body.lower()
                )
            )
            retryable = error == "transport_error" or status in (500, 502, 503, 504) or rate_limited
            code = "rate_limited" if rate_limited else (error or f"http_{status}")
            if not retryable or attempt + 1 >= self.request.retry.max_attempts:
                raise CollectionError(code, raw.response_id)
            delay = self.request.retry.base_delay_seconds * 2**attempt
            if rate_limited:
                delay = 60.0
                try:
                    if "retry-after" in response_headers:
                        value = response_headers["retry-after"]
                        try:
                            delay = float(value)
                        except ValueError:
                            delay = (parsedate_to_datetime(value) - self.now()).total_seconds()
                    if response_headers.get("x-ratelimit-remaining") == "0":
                        delay = max(
                            delay if "retry-after" in response_headers else 0,
                            float(response_headers["x-ratelimit-reset"])
                            - self.now().timestamp()
                            + 1,
                        )
                except (ValueError, KeyError, TypeError):
                    delay = 60.0
            delay = max(0, delay)
            if delay > self.request.retry.max_delay_seconds or delay >= self.remaining_seconds():
                raise CollectionError(
                    "rate_limit_wait" if rate_limited else "retry_wait_budget", raw.response_id
                )
            self.sleep(delay)
        raise AssertionError("unreachable")


def next_link(raw: RawResponse, endpoint: str) -> str | None:
    link = raw.headers.get("link", "")
    response = httpx.Response(200, headers={"link": link})
    target = response.links.get("next", {}).get("url")
    if target:
        check_url(target)
        if (
            httpx.URL(target).path
            != httpx.URL(endpoint if endpoint.startswith("https://") else API_ROOT + endpoint).path
        ):
            raise CollectionError("unsafe_pagination", raw.response_id)
    return target
