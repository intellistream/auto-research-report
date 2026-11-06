"""Bounded GitHub HTTP with a shared ledger and immutable body blobs."""

import json
import os
import time
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from sage_vllm_daily.github_urls import pagination_url
from sage_vllm_daily.retrieval.budget import BudgetLedger
from sage_vllm_daily.retrieval.contracts import GitHubSource, RawResponse, RetrievalRequest
from sage_vllm_daily.retrieval.errors import CollectionError
from sage_vllm_daily.retrieval.transport import RawRecorder

__all__ = [
    "API_ROOT",
    "API_VERSION",
    "SAVED_HEADERS",
    "ArchivedHTTP",
    "CollectionError",
    "check_url",
    "next_link",
    "utcnow",
]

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
# Codes after which this source cannot make further progress in this run.
TERMINAL_CODES = {"raw_byte_budget", "elapsed_budget", "request_budget", "page_budget"}


def utcnow():
    return datetime.now(timezone.utc)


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
    """One GitHub transport sharing the run-wide ledger and blob store."""

    def __init__(
        self,
        request: RetrievalRequest,
        root: Path,
        *,
        client: httpx.Client,
        ledger: BudgetLedger | None = None,
        recorder: RawRecorder | None = None,
        now=utcnow,
        sleep=time.sleep,
        reuse_roots=(),
    ):
        self.request, self.root, self.client = request, root, client
        self.now, self.sleep = now, sleep
        from sage_vllm_daily.retrieval.reuse import ResponseArchive

        self.archive = ResponseArchive(reuse_roots)
        self.ledger = ledger or BudgetLedger(request.budget, sleep=sleep)
        self.recorder = recorder or RawRecorder(root, self.ledger, now)
        self.token = ""
        for source in request.sources:
            if isinstance(source, GitHubSource):
                self.token = os.environ.get(source.credential_env, "").strip()
        (root / "raw/sha256").mkdir(parents=True, exist_ok=True)

    @property
    def responses(self) -> list[RawResponse]:
        return self.recorder.responses

    @property
    def bytes(self) -> int:
        return self.ledger.counts["raw_byte"]

    @property
    def authentication_mode(self) -> str:
        return "token" if self.token else "anonymous"

    def remaining_seconds(self):
        return self.ledger.remaining_seconds()

    def get(self, path: str, params: dict | None = None, *, query_id=None, page_offset=None):
        url = path if path.startswith("https://") else API_ROOT + path
        check_url(url)
        cached_url = str(self.client.build_request("GET", url, params=params).url)
        cached = self.archive.read(cached_url)
        if cached is not None:
            original, body, payload = cached
            self.ledger.consume_bytes(len(body))
            raw = self.recorder.record(
                source_type="github",
                url=cached_url,
                status=200,
                headers=original.headers,
                body=body,
                query_id=query_id,
                page_offset=page_offset,
                origin="cache",
                reused_at=self.now(),
                captured_at=original.captured_at,
                token=self.token,
            )
            if raw.error:
                raise CollectionError(raw.error, raw.response_id)
            return payload, raw
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "auto-research-report/0.1",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        delay = 0.0
        for attempt in range(self.request.retry.max_attempts):
            # Every attempt, including retries, is charged to the shared ledger.
            self.ledger.before_request("github", retry_delay=delay)
            req = self.client.build_request(
                "GET",
                url,
                params=params,
                headers=headers,
                timeout=min(self.request.retry.timeout_seconds, self.remaining_seconds()),
            )
            status, response_headers, error = None, {}, None
            chunks: list[bytes] = []
            try:
                with closing(
                    self.client.send(req, stream=True, follow_redirects=False)
                ) as response:
                    status, response_headers = response.status_code, dict(response.headers)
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
                            # The attempt already happened; keep the received prefix.
                            error = exc.code if exc.code in TERMINAL_CODES else "elapsed_budget"
                            break
                        if self.remaining_seconds() <= 0:
                            error = "elapsed_budget"
                            break
            except httpx.TransportError:
                error = "transport_error"
            finally:
                body = b"".join(chunks)
            raw = self.recorder.record(
                source_type="github",
                url=str(req.url),
                status=status,
                headers={
                    key: value
                    for key, value in response_headers.items()
                    if key.lower() in SAVED_HEADERS
                },
                body=body,
                error=error,
                body_format="json",
                query_id=query_id,
                page_offset=page_offset,
                retry_index=attempt,
                token=self.token,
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
        raise AssertionError("unreachable")


def next_link(raw: RawResponse, endpoint: str, *, repository_id: int | None = None) -> str | None:
    link = raw.headers.get("link", "")
    response = httpx.Response(200, headers={"link": link})
    target = response.links.get("next", {}).get("url")
    if target:
        check_url(target)
        try:
            target = pagination_url(target, endpoint, repository_id)
        except ValueError:
            raise CollectionError("unsafe_pagination", raw.response_id) from None
    return target
