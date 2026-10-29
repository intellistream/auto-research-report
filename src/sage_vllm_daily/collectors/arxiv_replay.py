"""Offline, deterministic verification of complete, partial and failed arXiv runs.

Never contacts arXiv. A verified *partial* run is still incomplete collection;
verification proves archive consistency, not source coverage.
"""

import hashlib
import json
from datetime import date
from pathlib import Path

import httpx

from sage_vllm_daily.collectors.arxiv_atom import parse_arxiv_feed
from sage_vllm_daily.collectors.arxiv_collect import API_URL, _paper_dict
from sage_vllm_daily.collectors.arxiv_query import build_query_plan
from sage_vllm_daily.collectors.snapshot import daily_window


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _check_blob(root: Path, attempt: dict) -> bytes:
    digest = attempt.get("sha256")
    filename = attempt.get("raw_file")
    if digest is None:
        if filename is not None:
            raise ValueError("Raw file without digest")
        return b""
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(c not in "0123456789abcdef" for c in digest)
    ):
        raise ValueError("Invalid raw SHA-256")
    relative = f"raw/{digest}.atom.xml"
    if filename != relative:
        raise ValueError("Raw response filename does not match digest")
    # Construct the path ourselves. Never follow a stored absolute or relative path.
    path = root / relative
    if not path.is_file():
        raise ValueError("Missing raw response")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Raw response SHA-256 mismatch")
    return raw


def replay_arxiv_collection(directory: Path) -> dict:
    """Verify all raw attempts; re-normalize successful pages and compare JSONL."""
    root = Path(directory).resolve(strict=True)
    manifest = _read_json(root / "manifest.json")
    if manifest.get("source_type") != "arxiv":
        raise ValueError("Not an arXiv collection")
    status = manifest.get("status")
    if status not in {"complete", "partial", "failed"}:
        raise ValueError("Invalid collection status")
    request = manifest["request"]
    if request["api_url"] != API_URL:
        raise ValueError("Unexpected API endpoint")
    day = date.fromisoformat(manifest["report_date"])
    start, end = daily_window(day)
    if (
        manifest["timezone"] != "Asia/Shanghai"
        or manifest["window_start"] != start.isoformat()
        or manifest["window_end_exclusive"] != end.isoformat()
    ):
        raise ValueError("Collection window differs from date")
    queries = build_query_plan(
        day, tuple(request["keywords"]), tuple(request["categories"]), request["page_size"]
    )
    traces = manifest["queries"]
    if len(queries) != len(traces):
        raise ValueError("Query count mismatch")
    by_query = {}
    states = {}
    for query, trace in zip(queries, traces):
        if trace["query_id"] != query.query_id or trace["expression"] != query.expression:
            raise ValueError("Query trace differs from request")
        by_query[query.query_id] = query
        states[query.query_id] = {
            "pages": 0,
            "returned": 0,
            "outside_window": 0,
            "reported_total": None,
            "offset": 0,
            "seen_query_papers": set(),
        }

    records = {}
    last_retry = {}
    seen_attempts = set()
    parsed_responses = set()
    total_raw_bytes = 0
    for index, attempt in enumerate(manifest["attempts"], 1):
        response_id = attempt["response_id"]
        if response_id in seen_attempts or response_id != f"r{index:05d}":
            raise ValueError("Duplicate or reordered response ID")
        seen_attempts.add(response_id)
        query_id = attempt["query_id"]
        if query_id not in by_query:
            raise ValueError("Unknown attempt query")
        query = by_query[query_id]
        state = states[query_id]
        offset = attempt["start"]
        if offset != state["offset"]:
            raise ValueError("Attempt offset skips a page")
        retry_key = (query_id, offset)
        expected_retry = last_retry.get(retry_key, 0)
        if attempt.get("retry_index", 0) != expected_retry:
            raise ValueError("Retry index mismatch")
        last_retry[retry_key] = expected_retry + 1
        url = str(httpx.Request("GET", API_URL, params=query.params(offset)).url)
        if attempt["request_url"] != url:
            raise ValueError("Archived request URL differs from Query Plan")
        raw = _check_blob(root, attempt)
        total_raw_bytes += len(raw)
        error = attempt.get("error_code")
        if error is not None:
            if not isinstance(error, str) or not error:
                raise ValueError("Invalid recorded error code")
            # The raw body must always be verified, including failures and truncation.
            if error == "invalid_atom" and attempt.get("http_status") == 200:
                try:
                    parse_arxiv_feed(raw)
                except (ValueError, TypeError):
                    pass
                else:
                    raise ValueError("invalid_atom attempt contains valid Atom")
            if error in {"start_index_mismatch", "total_count_changed", "page_count_mismatch"}:
                feed = parse_arxiv_feed(raw)
                code = (
                    "start_index_mismatch"
                    if feed.start_index != offset
                    else "total_count_changed"
                    if state["reported_total"] is not None
                    and state["reported_total"] != feed.total_results
                    else "page_count_mismatch"
                    if len(feed.papers) != min(query.page_size, max(0, feed.total_results - offset))
                    else None
                )
                if code != error:
                    raise ValueError("Page error does not match archived response")
            if error == "duplicate_result_in_query":
                feed = parse_arxiv_feed(raw)
                ids = [paper.arxiv_id for paper in feed.papers]
                if (
                    feed.start_index != offset
                    or (
                        state["reported_total"] is not None
                        and feed.total_results != state["reported_total"]
                    )
                    or len(feed.papers) != min(query.page_size, max(0, feed.total_results - offset))
                ):
                    raise ValueError("Duplicate page has inconsistent pagination metadata")
                if len(ids) == len(set(ids)) and not state["seen_query_papers"].intersection(ids):
                    raise ValueError("Duplicate page error is not supported by archived Atom")
                continue
            # A page which hit the record budget (or an across-query version conflict)
            # is handled as a successful parsed page below, unlike HTTP failures.
            if error not in {"record_budget", "version_conflict_across_queries"}:
                continue
        if attempt.get("http_status") != 200 or attempt.get("body_truncated", False):
            raise ValueError("Successful page is not a complete HTTP 200 response")
        feed = parse_arxiv_feed(raw)
        if feed.start_index != offset:
            raise ValueError("Raw pagination start mismatch")
        if state["reported_total"] is None:
            state["reported_total"] = feed.total_results
        elif state["reported_total"] != feed.total_results:
            raise ValueError("Raw total count changed without failure")
        if len(feed.papers) != min(query.page_size, max(0, feed.total_results - offset)):
            raise ValueError("Raw page count mismatch")
        page_ids = [paper.arxiv_id for paper in feed.papers]
        if len(page_ids) != len(set(page_ids)) or state["seen_query_papers"].intersection(page_ids):
            raise ValueError("Duplicate paper within a successful query's pages")
        state["seen_query_papers"].update(page_ids)
        parsed_responses.add(response_id)
        state["pages"] += 1
        state["returned"] += len(feed.papers)
        page_failure = None
        for paper in feed.papers:
            if not start <= paper.published < end:
                state["outside_window"] += 1
                continue
            key = paper.arxiv_id
            if key not in records and len(records) >= request["max_records"]:
                page_failure = "record_budget"
                break
            if key not in records:
                records[key] = {**_paper_dict(paper), "matched_query_ids": [], "response_ids": []}
            elif records[key]["version"] != paper.version:
                page_failure = "version_conflict_across_queries"
                break
            row = records[key]
            if query_id not in row["matched_query_ids"]:
                row["matched_query_ids"].append(query_id)
            if response_id not in row["response_ids"]:
                row["response_ids"].append(response_id)
        if page_failure is not None:
            if not any(
                f["query_id"] == query_id and f["start"] == offset and f["code"] == page_failure
                for f in manifest["errors"]
            ):
                raise ValueError("Record-budget/version error missing from manifest")
        elif error in {"record_budget", "version_conflict_across_queries"}:
            raise ValueError("Unwarranted record-budget/version error")
        if not page_failure:
            state["offset"] += len(feed.papers)

    errors = manifest["errors"]
    errors_by_query = {q.query_id: [] for q in queries}
    for failure in errors:
        qid = failure["query_id"]
        if qid not in errors_by_query:
            raise ValueError("Error references unknown query")
        errors_by_query[qid].append(failure)
        if not isinstance(failure["code"], str) or not failure["code"]:
            raise ValueError("Invalid error code")
    for trace in traces:
        qid = trace["query_id"]
        state = states[qid]
        for field in ("pages", "returned", "outside_window", "reported_total"):
            if trace[field] != state[field]:
                raise ValueError(f"Query trace mismatch: {qid} {field}")
        expected_status = "partial" if errors_by_query[qid] else "complete"
        if trace["status"] != expected_status:
            raise ValueError("Query status disagrees with errors")
        if expected_status == "complete" and state["offset"] != (state["reported_total"] or 0):
            raise ValueError("Complete query has missing pages")

    expected_status = (
        "complete" if not errors else ("partial" if any(t["pages"] for t in traces) else "failed")
    )
    if status != expected_status:
        raise ValueError("Collection status disagrees with errors")
    if len(seen_attempts) > request["max_requests"]:
        raise ValueError("Request budget exceeded")
    if sum(s["pages"] for s in states.values()) > request["max_pages"]:
        raise ValueError("Page budget exceeded")
    if total_raw_bytes != manifest["statistics"]["raw_bytes"]:
        raise ValueError("Raw-byte statistics mismatch")
    if len(seen_attempts) != manifest["statistics"]["requests"]:
        raise ValueError("Request statistics mismatch")
    if len(parsed_responses) != manifest["statistics"]["pages"]:
        raise ValueError("Page statistics mismatch")

    ordered = sorted(records.values(), key=lambda row: row["record_id"])
    for row in ordered:
        row["matched_query_ids"].sort()
        row["response_ids"].sort()
    saved = [
        json.loads(line)
        for line in (root / "papers.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if (
        json.loads(json.dumps(ordered, ensure_ascii=False)) != saved
        or len(ordered) != manifest["records"]
    ):
        raise ValueError("Saved papers differ from archived Atom replay")
    return {
        "status": "verified" if status == "complete" else f"verified_{status}",
        "queries": len(queries),
        "responses": len(seen_attempts),
        "papers": len(ordered),
    }
