"""Offline GitHub reconstruction: rebuild traces, records and coverage from bytes only.

The search state machine must be replayed, not guessed:

* A page counts as observed when the collector consumed a 200 response, even if
  the payload shape was rejected afterwards.
* A trace is `split` only when child traces exist for it; a 1000+ total that hit
  the split budget stays `partial`.
* Records are re-normalized from the archived bodies, and the number of candidates
  this source reserved feeds the next source's record budget.
"""

import json
from collections import defaultdict
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx

from sage_vllm_daily.retrieval.contracts import QueryTrace, SourceOutcome
from sage_vllm_daily.retrieval.github_normalize import candidate_queries, normalize
from sage_vllm_daily.retrieval.raw_store import read_blob
from sage_vllm_daily.retrieval.replay_dispatch import ReconstructedSource, ReplayContext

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
    """Replay the search loop: pages, counts and status must follow the archive."""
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
        if saved.status != "partial" or saved.response_ids:
            raise ValueError(f"Search trace has no archived response: {saved.query_id}")
        rebuilt.status = "partial"
        return rebuilt, set(), True

    expected = (saved.repository, saved.qualifier, saved.start, saved.end_inclusive)
    seen_items = set()
    broken = False
    for raw in raws:
        if raw.body_format != "json":
            raise ValueError("GitHub query referenced a non-JSON body")
        if _query_of(raw) != expected:
            raise ValueError("Archived search URL differs from the saved query")
        if raw.error is not None or raw.status_code != 200:
            # A failed attempt stays archived but is not consumed by the query.
            continue
        rebuilt.response_ids.append(raw.response_id)
        # The collector counts the page before validating its payload shape.
        rebuilt.pages += 1
        payload = _payload(raw, root)
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("total_count"), int)
            or not isinstance(payload.get("incomplete_results"), bool)
            or not isinstance(payload.get("items"), list)
        ):
            broken = True
            break
        count = payload["total_count"]
        if rebuilt.total_count is not None and rebuilt.total_count != count:
            broken = True
            break
        rebuilt.total_count = count
        rebuilt.incomplete_results |= payload["incomplete_results"]
        rebuilt.fetched += len(payload["items"])
        for item in payload["items"]:
            if isinstance(item, dict) and isinstance(item.get("number"), int):
                seen_items.add(item["number"])
    if broken:
        rebuilt.status = "partial"
        return rebuilt, seen_items, True
    return rebuilt, seen_items, False


def _status_of(rebuilt, seen_items, has_children):
    if has_children:
        return "split"
    if rebuilt.total_count is not None and len(seen_items) == rebuilt.total_count:
        return "complete"
    return "partial"


def replay_github(bundle, root, context=None) -> ReconstructedSource:
    context = context or ReplayContext()
    sources = [s for s in bundle.request.sources if s.source_type == "github"]
    if len(sources) != 1:
        raise ValueError("Replay requires exactly one GitHub source")
    source = sources[0]
    raws = [r for r in bundle.raw_responses if r.source_type == "github"]
    by_query = defaultdict(list)
    for raw in raws:
        if raw.query_id is None:
            continue
        by_query[raw.query_id].append(raw)

    saved_queries = [q for q in bundle.queries if isinstance(q, QueryTrace)]
    children = defaultdict(list)
    for query in saved_queries:
        if query.parent_id is not None:
            children[query.parent_id].append(query.query_id)

    rebuilt_queries = []
    for saved in saved_queries:
        rebuilt, seen_items, terminal = _rebuild_trace(
            saved, by_query.get(saved.query_id, []), root
        )
        if not terminal:
            rebuilt.status = _status_of(rebuilt, seen_items, children.get(saved.query_id))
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
    planned = 4 * len(source.repositories)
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

    # Candidates reserved before detail fetch: one record per unique pull request.
    candidates = candidate_queries(view, root)
    remaining = max(0, bundle.request.budget.max_records - context.reserved_before)
    reserved = min(len(candidates), remaining)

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
        reserved=reserved,
    )
