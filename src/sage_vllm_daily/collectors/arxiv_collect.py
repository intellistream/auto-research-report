"""Bounded arXiv collection with audited retries; independent of SAGE.

Searches first-submission candidates only. A later-version abstract is *not*
evidence of that content existing on the original submission date.
"""

import hashlib
import json
import math
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from sage_vllm_daily.collectors.arxiv_atom import parse_arxiv_feed
from sage_vllm_daily.collectors.arxiv_query import build_query_plan
from sage_vllm_daily.collectors.snapshot import daily_window

API_URL = "https://export.arxiv.org/api/query"
RETRYABLE = {429, 500, 502, 503, 504}
REQUEST_INTERVAL_SECONDS = 3.0


def _utcnow():
    return datetime.now(timezone.utc)


def _paper_dict(paper):
    result = asdict(paper)
    for key in ("published", "updated"):
        result[key] = result[key].isoformat()
    result["record_id"] = f"arxiv:{paper.arxiv_id}"
    result["source_type"] = "arxiv"
    return result


def _retry_after(value: str | None, now: datetime) -> float | None:
    """Return the server-requested wait, or None if header is invalid."""
    if not value:
        return None
    try:
        seconds = float(value)
        return max(0.0, seconds) if math.isfinite(seconds) else None
    except ValueError:
        try:
            target = parsedate_to_datetime(value)
            if target.tzinfo is None:
                return None
            return max(0.0, (target - now).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return None


def collect_arxiv(
    day: date,
    keywords: tuple[str, ...],
    categories: tuple[str, ...],
    output: Path,
    *,
    page_size: int = 100,
    max_requests: int = 20,
    max_pages: int = 20,
    max_records: int = 500,
    max_elapsed_seconds: float = 180.0,
    max_raw_bytes: int = 16_000_000,
    max_attempts: int = 3,
    timeout_seconds: float = 20.0,
    max_retry_delay_seconds: float = 60.0,
    client: httpx.Client | None = None,
    clock=time.monotonic,
    sleep=time.sleep,
    now=_utcnow,
) -> dict:
    """Save all attempts and return complete/partial/failed scoped to Query Plan.

    The 3-second limiter is process-local; users must coordinate other
    processes/machines sharing the same arXiv API access.
    """
    if not all(
        type(n) is int and n > 0
        for n in (max_requests, max_pages, max_records, max_raw_bytes, max_attempts)
    ):
        raise ValueError("Integer budgets must be positive")
    if max_attempts > 10:
        raise ValueError("max_attempts must not exceed 10")
    if not all(
        isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n) and n > 0
        for n in (max_elapsed_seconds, timeout_seconds, max_retry_delay_seconds)
    ):
        raise ValueError("Time budgets must be finite and positive")

    queries = build_query_plan(day, keywords, categories, page_size)
    output = Path(output)
    if output.exists():
        raise FileExistsError(f"Output directory already exists: {output}")
    raw_dir = output / "raw"
    raw_dir.mkdir(parents=True)
    records, attempts, traces, errors = {}, [], [], []
    started_at = now().isoformat()
    deadline = clock() + max_elapsed_seconds
    start, end = daily_window(day)
    own_client = client is None
    if client is None:
        client = httpx.Client(follow_redirects=False, trust_env=True)
    last_request_at = None
    total_raw_bytes = 0

    def request_page(query, offset):
        """Return (parsed feed, attempt) or (None, terminal error code)."""
        nonlocal last_request_at, total_raw_bytes
        retry_wait = 0.0
        for retry_index in range(max_attempts):
            if len(attempts) >= max_requests:
                return None, "request_budget"
            remaining = deadline - clock()
            if remaining <= 0:
                return None, "elapsed_budget"
            pace_wait = (
                max(0.0, REQUEST_INTERVAL_SECONDS - (clock() - last_request_at))
                if last_request_at is not None
                else 0.0
            )
            wait = max(pace_wait, retry_wait)
            if wait >= remaining:
                return None, "retry_wait_budget" if retry_index else "elapsed_budget"
            if wait:
                sleep(wait)
            if clock() >= deadline:
                return None, "elapsed_budget"
            if len(attempts) >= max_requests:
                return None, "request_budget"

            params = query.params(offset)
            requested_url = str(httpx.Request("GET", API_URL, params=params).url)
            attempt = {
                "response_id": f"r{len(attempts) + 1:05d}",
                "query_id": query.query_id,
                "start": offset,
                "request_url": requested_url,
                "captured_at": now().isoformat(),
                "http_status": None,
                "content_type": None,
                "sha256": None,
                "raw_file": None,
                "error_code": None,
                "body_truncated": False,
                "retry_index": retry_index,
            }
            attempts.append(attempt)
            last_request_at = clock()
            status = None
            retry_header = None
            raw_chunks = []
            error_code = None
            try:
                with client.stream(
                    "GET",
                    API_URL,
                    params=params,
                    follow_redirects=False,
                    timeout=min(timeout_seconds, max(0.001, deadline - clock())),
                    headers={
                        "Accept": "application/atom+xml",
                        "User-Agent": "auto-research-report/0.1 (arxiv collector)",
                    },
                ) as response:
                    status = response.status_code
                    retry_header = response.headers.get("retry-after")
                    attempt["request_url"] = str(response.request.url)
                    attempt["http_status"] = status
                    attempt["content_type"] = response.headers.get("content-type")
                    for chunk in response.iter_bytes(chunk_size=65536):
                        allowed = max_raw_bytes - total_raw_bytes
                        if len(chunk) > allowed:
                            if allowed > 0:
                                raw_chunks.append(chunk[:allowed])
                                total_raw_bytes += allowed
                            attempt["body_truncated"] = True
                            error_code = "raw_byte_budget"
                            break
                        total_raw_bytes += len(chunk)
                        raw_chunks.append(chunk)
                        if clock() >= deadline:
                            error_code = "elapsed_budget"
                            break
            except httpx.TimeoutException:
                error_code = "timeout"
            except httpx.TransportError:
                error_code = "transport_error"

            raw = b"".join(raw_chunks)
            if raw:
                digest = hashlib.sha256(raw).hexdigest()
                raw_path = raw_dir / f"{digest}.atom.xml"
                if not raw_path.exists():
                    raw_path.write_bytes(raw)
                attempt["sha256"] = digest
                attempt["raw_file"] = raw_path.relative_to(output).as_posix()
            attempt["captured_at"] = now().isoformat()
            if error_code:
                attempt["error_code"] = error_code
                if error_code not in {"timeout", "transport_error"}:
                    return None, error_code
            elif status == 200:
                try:
                    return parse_arxiv_feed(raw), attempt
                except (ValueError, TypeError, UnicodeError, ET.ParseError):
                    # Catch malformed XML safely; never save source text as error data.
                    attempt["error_code"] = "invalid_atom"
                    return None, "invalid_atom"
            elif status in RETRYABLE:
                error_code = f"http_{status}"
                attempt["error_code"] = error_code
            else:
                error_code = f"http_{status}"
                attempt["error_code"] = error_code
                return None, error_code

            if retry_index + 1 >= max_attempts:
                return None, error_code or "retry_exhausted"
            default_delay = min(REQUEST_INTERVAL_SECONDS * 2**retry_index, max_retry_delay_seconds)
            requested_delay = _retry_after(retry_header, now()) if status in {429, 503} else None
            retry_wait = requested_delay if requested_delay is not None else default_delay
            if retry_wait > max_retry_delay_seconds:
                return None, "retry_wait_budget"
        return None, "retry_exhausted"

    try:
        for query in queries:
            trace = {
                "query_id": query.query_id,
                "expression": query.expression,
                "reported_total": None,
                "pages": 0,
                "returned": 0,
                "outside_window": 0,
                "status": "complete",
            }
            traces.append(trace)
            offset = 0
            seen_query_papers: set[str] = set()
            while True:
                if sum(t["pages"] for t in traces) >= max_pages:
                    trace["status"] = "partial"
                    errors.append(
                        {"query_id": query.query_id, "start": offset, "code": "page_budget"}
                    )
                    break
                feed, attempt_or_code = request_page(query, offset)
                if feed is None:
                    trace["status"] = "partial"
                    errors.append(
                        {"query_id": query.query_id, "start": offset, "code": attempt_or_code}
                    )
                    break
                attempt = attempt_or_code
                if feed.start_index != offset:
                    code = "start_index_mismatch"
                elif (
                    trace["reported_total"] is not None
                    and trace["reported_total"] != feed.total_results
                ):
                    code = "total_count_changed"
                elif len(feed.papers) != min(query.page_size, max(0, feed.total_results - offset)):
                    code = "page_count_mismatch"
                else:
                    code = None
                if code:
                    attempt["error_code"] = code
                    trace["status"] = "partial"
                    errors.append({"query_id": query.query_id, "start": offset, "code": code})
                    break
                # Duplicate items within one query indicate pagination drift.
                # A paper matched by a *different* query is expected and is
                # deduplicated later while preserving both matching query IDs.
                page_ids = [paper.arxiv_id for paper in feed.papers]
                if len(page_ids) != len(set(page_ids)) or seen_query_papers.intersection(page_ids):
                    attempt["error_code"] = "duplicate_result_in_query"
                    trace["status"] = "partial"
                    errors.append(
                        {
                            "query_id": query.query_id,
                            "start": offset,
                            "code": "duplicate_result_in_query",
                        }
                    )
                    break
                seen_query_papers.update(page_ids)
                if trace["reported_total"] is None:
                    trace["reported_total"] = feed.total_results
                trace["pages"] += 1
                trace["returned"] += len(feed.papers)
                budget_exhausted = False
                for paper in feed.papers:
                    if not start <= paper.published < end:
                        trace["outside_window"] += 1
                        continue
                    key = paper.arxiv_id
                    if key not in records and len(records) >= max_records:
                        trace["status"] = "partial"
                        errors.append(
                            {"query_id": query.query_id, "start": offset, "code": "record_budget"}
                        )
                        budget_exhausted = True
                        break
                    if key not in records:
                        records[key] = {
                            **_paper_dict(paper),
                            "matched_query_ids": [],
                            "response_ids": [],
                        }
                    elif records[key]["version"] != paper.version:
                        trace["status"] = "partial"
                        errors.append(
                            {
                                "query_id": query.query_id,
                                "start": offset,
                                "code": "version_conflict_across_queries",
                            }
                        )
                        budget_exhausted = True
                        break
                    if query.query_id not in records[key]["matched_query_ids"]:
                        records[key]["matched_query_ids"].append(query.query_id)
                    if attempt["response_id"] not in records[key]["response_ids"]:
                        records[key]["response_ids"].append(attempt["response_id"])
                if budget_exhausted:
                    break
                offset += len(feed.papers)
                if offset >= feed.total_results:
                    break
    finally:
        if own_client:
            client.close()

    status = (
        "complete" if not errors else ("partial" if any(t["pages"] for t in traces) else "failed")
    )
    ordered = sorted(records.values(), key=lambda row: row["record_id"])
    for record in ordered:
        record["matched_query_ids"].sort()
        record["response_ids"].sort()
    manifest = {
        "source_type": "arxiv",
        "status": status,
        "request": {
            "api_url": API_URL,
            "keywords": list(keywords),
            "categories": list(categories),
            "page_size": page_size,
            "max_requests": max_requests,
            "max_pages": max_pages,
            "max_records": max_records,
            "max_elapsed_seconds": max_elapsed_seconds,
            "max_raw_bytes": max_raw_bytes,
            "max_attempts": max_attempts,
            "timeout_seconds": timeout_seconds,
            "max_retry_delay_seconds": max_retry_delay_seconds,
        },
        "report_date": day.isoformat(),
        "timezone": "Asia/Shanghai",
        "window_start": start.isoformat(),
        "window_end_exclusive": end.isoformat(),
        "started_at": started_at,
        "finished_at": now().isoformat(),
        "queries": traces,
        "attempts": attempts,
        "errors": errors,
        "records": len(ordered),
        "statistics": {
            "requests": len(attempts),
            "pages": sum(t["pages"] for t in traces),
            "raw_bytes": total_raw_bytes,
        },
        "coverage_limitations": [
            "submittedDate searches first submissions only; historical version updates are not exhaustively discoverable",
            "returned metadata may describe a later version, not the paper state on the report date",
            "offline replay verifies archived responses without re-querying arXiv, so it cannot recover pages never fetched",
            "request pacing is per-process; other arXiv clients must be coordinated",
            "shared SourceRetrieval/CollectionBundle integration belongs to Issue #2 and is not implemented here",
        ],
    }
    (output / "papers.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in ordered),
        encoding="utf-8",
    )
    (output / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest
