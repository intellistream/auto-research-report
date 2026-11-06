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
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx

from sage_vllm_daily.retrieval.contracts import QueryTrace, SourceOutcome
from sage_vllm_daily.retrieval.github_normalize import (
    normalize,
    proven_merges,
    scan_candidates,
    skipped_from,
)
from sage_vllm_daily.retrieval.raw_store import read_blob
from sage_vllm_daily.retrieval.replay_dispatch import ReconstructedSource, ReplayContext

STAMP = "%Y-%m-%dT%H:%M:%SZ"


def _right_end(query):
    """The one interval end a trace carries: half-open for merged windows, else inclusive."""
    return query.end_exclusive if query.end_exclusive is not None else query.end_inclusive


def _payload(raw, root):
    """Distinguish successful JSON decoding from a rejected HTTP 200 body."""
    body = read_blob(root, raw)
    try:
        return True, json.loads(body)
    except (ValueError, UnicodeError):
        return False, None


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
    if tail.startswith("is:merged merged:>="):
        try:
            start, end = tail.removeprefix("is:merged merged:>=").split(" merged:<", 1)
            return (
                repository,
                "merged",
                datetime.strptime(start, STAMP).replace(tzinfo=timezone.utc),
                datetime.strptime(end, STAMP).replace(tzinfo=timezone.utc),
                "exclusive",
            )
        except ValueError:
            return None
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
                "inclusive",
            )
        except ValueError:
            return None
    return None


def _validate_plan(bundle, source, saved_queries, raws, failures):
    """Bind roots to the Request and require the collector's exact DFS split tree.

    A trace and its URL may agree with each other yet both refer to a repo
    absent from the request. Roots are therefore constructed independently.
    """
    if not saved_queries:
        if (
            raws
            or len(failures) != 1
            or failures[0].scope != "github"
            or failures[0].code not in {"elapsed_budget", "adapter_not_installed"}
            or failures[0].response_id is not None
        ):
            raise ValueError("GitHub plan has no queries and no dispatch failure")
        return

    window = bundle.request.window
    start = window.start.astimezone(timezone.utc).replace(microsecond=0)
    end = window.end_exclusive.astimezone(timezone.utc)
    if source.discovery_mode == "merged_window" and end.microsecond:
        end = end.replace(microsecond=0) + timedelta(seconds=1)
    else:
        end = end.replace(microsecond=0)
    updated_end = bundle.started_at.astimezone(timezone.utc).replace(microsecond=0)
    index = 0

    def consume(repository, qualifier, lower, upper, parent_id=None):
        nonlocal index
        if index >= len(saved_queries):
            raise ValueError("GitHub query plan is missing a root or split child")
        query = saved_queries[index]
        index += 1
        if (
            query.repository != repository
            or query.qualifier != qualifier
            or query.start != lower
            or _right_end(query) != upper
            or (query.end_exclusive is not None) != (source.discovery_mode == "merged_window")
            or query.parent_id != parent_id
        ):
            raise ValueError(f"GitHub query differs from Request/split plan: {query.query_id}")
        if bundle.schema_version == "1.1" and query.query_id != f"github:query:{index:06d}":
            raise ValueError("GitHub query IDs do not follow collector traversal order")
        if query.status == "split":
            seconds = int((upper - lower).total_seconds())
            if seconds < (2 if source.discovery_mode == "merged_window" else 1):
                raise ValueError("GitHub split interval is too short")
            middle = lower + timedelta(seconds=seconds // 2)
            consume(repository, qualifier, lower, middle, query.query_id)
            consume(
                repository,
                qualifier,
                middle
                if source.discovery_mode == "merged_window"
                else middle + timedelta(seconds=1),
                upper,
                query.query_id,
            )

    qualifiers = ("created", "merged", "closed", "updated")
    current = [(repo, qualifier) for qualifier in qualifiers for repo in source.repositories]
    legacy = [(repo, qualifier) for repo in source.repositories for qualifier in qualifiers]
    roots = [(q.repository, q.qualifier) for q in saved_queries if q.parent_id is None]
    if source.discovery_mode == "merged_window":
        plan = [(repo, "merged") for repo in source.repositories]
        if roots != plan:
            raise ValueError("GitHub query differs from Request/split plan: invalid root order")
    elif roots == current:
        plan = current
    elif roots == legacy:
        # Early collectors used repository-major traversal. Both plans are
        # reconstructed from the request; ordering alone is not provenance.
        plan = legacy
    else:
        raise ValueError("GitHub query differs from Request/split plan: invalid root order")
    for repository, qualifier in plan:
        consume(
            repository,
            qualifier,
            start,
            updated_end if qualifier == "updated" else end,
        )
    if index != len(saved_queries):
        raise ValueError("GitHub query plan has extra or detached split children")
    if sum(q.status == "split" for q in saved_queries) > bundle.request.budget.max_query_splits:
        raise ValueError("GitHub split tree exceeds the Request split budget")


def _rebuild_trace(saved, raws, root, failures):
    """Reproduce parsing, page admission and shape validation in collector order."""
    rebuilt = QueryTrace(
        query_id=saved.query_id,
        repository=saved.repository,
        qualifier=saved.qualifier,
        start=saved.start,
        end_inclusive=saved.end_inclusive,
        end_exclusive=saved.end_exclusive,
        parent_id=saved.parent_id,
    )
    if not raws:
        if saved.status != "partial" or saved.response_ids or not failures:
            raise ValueError(f"Search trace has no archived response/failure: {saved.query_id}")
        rebuilt.status = "partial"
        return rebuilt, set(), True

    expected = (
        saved.repository,
        saved.qualifier,
        saved.start,
        saved.end_exclusive if saved.end_exclusive is not None else saved.end_inclusive,
        "exclusive" if saved.end_exclusive is not None else "inclusive",
    )
    seen_items = set()
    broken = False
    last_offset = None
    retry_index = 0
    for raw in raws:
        if raw.body_format != "json" or raw.origin != "network":
            raise ValueError("GitHub query referenced a non-network JSON response")
        if _query_of(raw) != expected:
            raise ValueError("Archived search URL differs from the saved query")
        if raw.page_offset != rebuilt.pages:
            raise ValueError(f"GitHub attempt offset differs from collector: {saved.query_id}")
        if raw.page_offset != last_offset:
            retry_index = 0
            last_offset = raw.page_offset
        if raw.retry_index != retry_index:
            raise ValueError(f"GitHub retry sequence differs from collector: {saved.query_id}")
        retry_index += 1
        if raw.error is not None or raw.status_code != 200:
            # Retried failures and truncated streaming attempts are not pages.
            continue

        decoded, payload = _payload(raw, root)
        if not decoded:
            # Archived HTTP 200 is not consumed until json.loads succeeds.
            if not any(
                f.code == "invalid_json" and f.response_id == raw.response_id for f in failures
            ):
                raise ValueError("Malformed GitHub JSON lacks its collector failure")
            broken = True
            break

        rebuilt.response_ids.append(raw.response_id)
        rebuilt.pages += 1
        # Business-shape validation happens only *after* page admission.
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
            if not isinstance(item, dict) or not isinstance(item.get("number"), int):
                broken = True
                break
            seen_items.add(item["number"])
        if broken:
            break
    if broken:
        rebuilt.status = "partial"
        return rebuilt, seen_items, True
    return rebuilt, seen_items, False


def _status_of(rebuilt, seen_items, has_children, failures):
    if has_children:
        if (
            rebuilt.pages != 1
            or rebuilt.total_count is None
            or not (rebuilt.total_count > 1000 or rebuilt.incomplete_results)
        ):
            raise ValueError("GitHub split has no truncated search evidence")
        return "split"
    if (
        not failures
        and not rebuilt.incomplete_results
        and rebuilt.total_count is not None
        and len(seen_items) == rebuilt.total_count
    ):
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
    failures = [f for f in bundle.failures if f.source_type == "github"]
    _validate_plan(bundle, source, saved_queries, raws, failures)
    failures_by_scope = defaultdict(list)
    for failure in failures:
        failures_by_scope[failure.scope].append(failure)
    children = defaultdict(list)
    for query in saved_queries:
        if query.parent_id is not None:
            children[query.parent_id].append(query.query_id)

    rebuilt_queries = []
    for saved in saved_queries:
        rebuilt, seen_items, terminal = _rebuild_trace(
            saved, by_query.get(saved.query_id, []), root, failures_by_scope[saved.query_id]
        )
        if not terminal:
            rebuilt.status = _status_of(
                rebuilt, seen_items, children.get(saved.query_id), failures_by_scope[saved.query_id]
            )
        saved_fields = saved.model_dump()
        rebuilt_fields = rebuilt.model_dump()
        saved_fields.pop("response_ids")
        rebuilt_fields.pop("response_ids")
        if saved_fields != rebuilt_fields:
            raise ValueError(f"Search trace does not match its archived evidence: {saved.query_id}")
        if saved.response_ids != rebuilt.response_ids:
            raise ValueError(f"Search trace references unexpected responses: {saved.query_id}")
        rebuilt_queries.append(rebuilt)

    view = SimpleNamespace(
        request=bundle.request,
        queries=rebuilt_queries,
        raw_responses=raws,
        failures=[f for f in bundle.failures if f.source_type == "github"],
    )
    records, events, materials, discoveries, normalized_failures = normalize(view, root)
    if source.discovery_mode == "merged_window":
        expected_invalid = [f for f in normalized_failures if f.code == "invalid_merged_at"]
        saved_invalid = [f for f in failures if f.code == "invalid_merged_at"]
        if expected_invalid != saved_invalid:
            raise ValueError("Replay invalid merged_at failures do not match source evidence")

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
    planned = (
        len(source.repositories)
        if source.discovery_mode == "merged_window"
        else 4 * len(source.repositories)
    )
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
    candidates, items = scan_candidates(view, root)
    # The gate spends no budget, so replay must exclude the same candidates or the
    # reconstructed reservations drift from the original run.
    if source.discovery_mode == "merged_window":
        payloads = {}
        for key in items:
            repository, number = key
            path = f"/repos/{repository}/pulls/{number}"
            details = [
                raw
                for raw in raws
                if httpx.URL(str(raw.url)).path == path
                and raw.status_code == 200
                and raw.error is None
                and raw.body_sha256
            ]
            if not details:
                continue
            decoded, payload = _payload(details[-1], root)
            if decoded:
                payloads[key] = payload
        proven, _ = proven_merges(bundle.request.window, payloads)
        skipped = skipped_from(bundle.request, {key: items[key] for key in proven})
        candidate_count = len(proven)
    else:
        skipped = skipped_from(bundle.request, items)
        candidate_count = len(candidates)
    remaining = max(0, bundle.request.budget.max_records - context.reserved_before)
    reserved = min(candidate_count - len(skipped), remaining)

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
