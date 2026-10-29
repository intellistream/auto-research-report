"""Offline GitHub reconstruction: rebuild traces, records and coverage from bytes only."""

import json
from collections import defaultdict
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx

from sage_vllm_daily.retrieval.contracts import QueryTrace, SourceOutcome
from sage_vllm_daily.retrieval.github_normalize import normalize
from sage_vllm_daily.retrieval.raw_store import read_blob
from sage_vllm_daily.retrieval.replay_dispatch import ReconstructedSource

STAMP = "%Y-%m-%dT%H:%M:%SZ"


def _payload(raw, root):
    body = read_blob(root, raw)
    if not body:
        return None
    try:
        return json.loads(body)
    except (ValueError, UnicodeError):
        return None


def _query_of(raw):
    """Recover (repository, qualifier, start, end) from the archived search URL."""
    url = httpx.URL(str(raw.url))
    if url.path != "/search/issues":
        return None
    query = url.params.get("q", "")
    head = query.split(" is:pr ", 1)
    if len(head) != 2 or not head[0].startswith("repo:"):
        return None
    repository = head[0][len("repo:") :]
    tail = head[1]
    for qualifier in ("created", "merged", "closed", "updated"):
        prefix = qualifier + ":"
        if not tail.startswith(prefix):
            continue
        window = tail[len(prefix) :]
        try:
            start, end = window.split("..", 1)
            return (
                repository,
                qualifier,
                datetime.strptime(start, STAMP).replace(tzinfo=timezone.utc),
                datetime.strptime(end, STAMP).replace(tzinfo=timezone.utc),
            )
        except ValueError:
            return None
    return None


def _rebuild_trace(saved, raws, root):
    """Recompute one search trace from its archived responses."""
    rebuilt = QueryTrace(
        query_id=saved.query_id,
        repository=saved.repository,
        qualifier=saved.qualifier,
        start=saved.start,
        end_inclusive=saved.end_inclusive,
        parent_id=saved.parent_id,
    )
    if not raws:
        # The query never left the process (budget exhausted before the request).
        # Only an explicitly partial trace may have no archived attempt.
        if saved.status != "partial" or saved.response_ids:
            raise ValueError(f"Search trace has no archived response: {saved.query_id}")
        rebuilt.status = "partial"
        return rebuilt
    seen_items = set()
    for raw in raws:
        if raw.body_format != "json":
            raise ValueError("GitHub query referenced a non-JSON body")
        query = _query_of(raw)
        expected = (
            saved.repository,
            saved.qualifier,
            saved.start,
            saved.end_inclusive,
        )
        if query != expected:
            raise ValueError("Archived search URL differs from the saved query")
        if raw.error is not None or raw.status_code != 200:
            # A failed attempt stays archived but is not consumed by the query, so it is
            # not referenced. This keeps a retried 429 from looking like a failed page.
            continue
        rebuilt.response_ids.append(raw.response_id)
        payload = _payload(raw, root)
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            continue
        rebuilt.pages += 1
        if not isinstance(payload.get("total_count"), int):
            continue
        if rebuilt.total_count is not None and rebuilt.total_count != payload["total_count"]:
            rebuilt.status = "partial"
            continue
        rebuilt.total_count = payload["total_count"]
        rebuilt.incomplete_results |= bool(payload.get("incomplete_results"))
        rebuilt.fetched += len(payload["items"])
        for item in payload["items"]:
            if isinstance(item, dict) and isinstance(item.get("number"), int):
                seen_items.add(item["number"])
    if rebuilt.status == "partial":
        return rebuilt
    truncated = (rebuilt.total_count or 0) > 1000 or rebuilt.incomplete_results
    if truncated:
        rebuilt.status = "split"
    elif rebuilt.total_count is not None and len(seen_items) == rebuilt.total_count:
        rebuilt.status = "complete"
    else:
        rebuilt.status = "partial"
    return rebuilt


def replay_github(bundle, root) -> ReconstructedSource:
    sources = [s for s in bundle.request.sources if s.source_type == "github"]
    if len(sources) != 1:
        raise ValueError("Replay requires exactly one GitHub source")
    raws = [r for r in bundle.raw_responses if r.source_type == "github"]
    by_query = defaultdict(list)
    for raw in raws:
        if raw.query_id is None:
            continue
        by_query[raw.query_id].append(raw)

    saved_queries = [q for q in bundle.queries if isinstance(q, QueryTrace)]
    rebuilt_queries = []
    for saved in saved_queries:
        rebuilt = _rebuild_trace(saved, by_query.get(saved.query_id, []), root)
        # `response_ids` is re-derived from the archive, so it may be a superset of what
        # an older writer recorded (failed attempts were not always referenced).
        saved_fields = saved.model_dump()
        rebuilt_fields = rebuilt.model_dump()
        saved_fields.pop("response_ids")
        rebuilt_fields.pop("response_ids")
        if saved_fields != rebuilt_fields:
            raise ValueError(f"Search trace does not match its archived evidence: {saved.query_id}")
        if not set(saved.response_ids) <= set(rebuilt.response_ids):
            raise ValueError(f"Search trace references unarchived responses: {saved.query_id}")
        rebuilt_queries.append(rebuilt)

    view = SimpleNamespace(
        request=bundle.request,
        queries=rebuilt_queries,
        raw_responses=raws,
        failures=[f for f in bundle.failures if f.source_type == "github"],
    )
    records, events, materials, discoveries, _ = normalize(view, root)

    by_id = {q.query_id: q for q in rebuilt_queries}
    children = defaultdict(list)
    for query in rebuilt_queries:
        if query.parent_id is not None:
            children[query.parent_id].append(query.query_id)

    def done(query_id, seen=()):
        if query_id in seen:
            return False
        query = by_id[query_id]
        if query.status == "complete":
            return True
        if query.status != "split":
            return False
        kids = children.get(query_id, ())
        return bool(kids) and all(done(kid, (*seen, query_id)) for kid in kids)

    completed = sum(1 for q in rebuilt_queries if q.parent_id is None and done(q.query_id))
    planned = 4 * len(sources[0].repositories)
    failures = [f for f in bundle.failures if f.source_type == "github"]
    all_done = bool(rebuilt_queries) and all(
        q.status in ("complete", "split") for q in rebuilt_queries
    )
    if completed == planned and all_done and not failures:
        status = "complete"
    elif records or completed or any(q.status == "complete" for q in rebuilt_queries):
        status = "partial"
    else:
        status = "failed"
    return ReconstructedSource(
        records=records,
        events=events,
        materials=materials,
        discoveries=discoveries,
        outcome=SourceOutcome(
            source_type="github",
            status=status,
            planned_scopes=planned,
            completed_scopes=completed,
            useful_records=len(records),
            requests=sum(1 for r in raws if r.origin == "network"),
            pages=sum(q.pages for q in rebuilt_queries),
            raw_bytes=sum(r.body_bytes for r in raws),
        ),
    )
