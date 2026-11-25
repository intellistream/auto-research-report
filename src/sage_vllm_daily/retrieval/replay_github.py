"""Offline GitHub reconstruction: rebuild traces, records and coverage from bytes only.

The search state machine must be replayed, not guessed:

* A page counts as observed when the collector consumed a 200 response, even if
  the payload shape was rejected afterwards.
* A trace is `split` only when child traces exist for it; a 1000+ total that hit
  the split budget stays `partial`.
* Records are re-normalized from the archived bodies, and the number of candidates
  this source reserved feeds the next source's record budget.
* Every archived search URL is compared against the query this project would emit for
  that trace today, through the same builder the collector calls. A replay that merely
  parses a URL cannot prove the split tree followed the protocol; an equality check can.
"""

import json
from collections import Counter, defaultdict
from datetime import timedelta, timezone
from types import SimpleNamespace

import httpx

from sage_vllm_daily.retrieval.contracts import QueryTrace, SourceOutcome
from sage_vllm_daily.retrieval.github_normalize import (
    VERDICT_CODES,
    normalize,
    scan_candidates,
)
from sage_vllm_daily.retrieval.raw_store import read_blob
from sage_vllm_daily.retrieval.replay_dispatch import ReconstructedSource, ReplayContext
from sage_vllm_daily.retrieval.search_query import build_query, interval_end, parse_query

ELIGIBILITY_CODES = frozenset(VERDICT_CODES.values()) | {"detail_missing"}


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
    """Recover (repository, qualifier, start, inclusive end) from the archived URL."""
    return parse_query(raw.url)


def _validate_plan(bundle, source, saved_queries, raws, failures):
    """Bind roots to the Request and require the collector's exact DFS split tree.

    A trace and its URL may agree with each other yet both refer to a repo
    absent from the request. Roots are therefore constructed independently.
    A pre-half-open merged archive uses end_inclusive, whereas newer merged
    archives use end_exclusive. Validate each archive against its own protocol,
    never silently rewrite the interval.
    """
    end_modes = {q.end_exclusive is not None for q in saved_queries}
    if len(end_modes) > 1:
        raise ValueError("GitHub query plan mixes interval protocols")
    exclusive = next(iter(end_modes), source.discovery_scope == "merged")
    if exclusive and source.discovery_scope != "merged":
        raise ValueError("Activity query plan cannot use half-open merge protocol")
    if not saved_queries:
        if (
            raws
            or len(failures) != 1
            or failures[0].scope != "github"
            or failures[0].code not in {"elapsed_budget", "adapter_not_installed"}
            or failures[0].response_id is not None
        ):
            raise ValueError("GitHub plan has no queries and no dispatch failure")
        return exclusive

    window = bundle.request.window
    start = window.start.astimezone(timezone.utc).replace(microsecond=0)
    end = interval_end(window.end_exclusive, exclusive=exclusive)
    updated_end = (
        (source.discovery_cutoff or bundle.started_at)
        .astimezone(timezone.utc)
        .replace(microsecond=0)
    )
    if not end <= updated_end <= bundle.started_at:
        raise ValueError("Invalid discovery cutoff")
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
            or (query.end_exclusive is not None) != exclusive
            or query.parent_id != parent_id
        ):
            raise ValueError(f"GitHub query differs from Request/split plan: {query.query_id}")
        if bundle.schema_version == "1.1" and query.query_id != f"github:query:{index:06d}":
            raise ValueError("GitHub query IDs do not follow collector traversal order")
        if query.status == "split":
            seconds = int((upper - lower).total_seconds())
            if seconds < (2 if exclusive else 1):
                raise ValueError("GitHub split interval is too short")
            middle = lower + timedelta(seconds=seconds // 2)
            consume(repository, qualifier, lower, middle, query.query_id)
            consume(
                repository,
                qualifier,
                middle if exclusive else middle + timedelta(seconds=1),
                upper,
                query.query_id,
            )

    qualifiers = source.search_qualifiers
    current = [(repo, qualifier) for qualifier in qualifiers for repo in source.repositories]
    legacy = [(repo, qualifier) for repo in source.repositories for qualifier in qualifiers]
    roots = [(q.repository, q.qualifier) for q in saved_queries if q.parent_id is None]
    if roots == current:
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
    return exclusive


def _rebuild_trace(saved, raws, root, failures, *, exclusive):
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

    upper = _right_end(saved)
    # The one query string this project emits for this trace. Comparing the archived URL
    # to it is what keeps search and replay on one protocol instead of two parsers.
    expected_query = build_query(
        saved.repository, saved.qualifier, saved.start, upper, exclusive=exclusive
    )
    seen_items = set()
    broken = False
    last_offset = None
    retry_index = 0
    for raw in raws:
        if raw.body_format != "json":
            raise ValueError("GitHub query referenced a non-JSON response")
        # A reused response is observed at its original capture and read again later;
        # the reuse itself must not look like a new page.
        if raw.origin == "cache" and (raw.reused_at is None or raw.reused_at < raw.captured_at):
            raise ValueError("Invalid GitHub cache observation")
        recovered = _query_of(raw)
        if recovered is None or recovered[:3] != (
            saved.repository,
            saved.qualifier,
            saved.start,
        ):
            raise ValueError("Archived search URL differs from the saved query")
        if httpx.URL(str(raw.url)).params.get("q") != expected_query:
            raise ValueError("Archived search URL differs from the collector protocol")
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


def _status_of(rebuilt, seen_items, has_children, failures, split_threshold):
    if has_children:
        if (
            rebuilt.pages != 1
            or rebuilt.total_count is None
            or not (rebuilt.total_count > split_threshold or rebuilt.incomplete_results)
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


def _eligibility(failures):
    """Failure multiset: order is irrelevant but forged duplicates are not."""
    return Counter(
        (f.source_type, f.scope, f.code, f.response_id)
        for f in failures
        if f.code in ELIGIBILITY_CODES
    )


def replay_github(bundle, root, context=None) -> ReconstructedSource:
    context = context or ReplayContext()
    sources = [s for s in bundle.request.sources if s.source_type == "github"]
    if len(sources) != 1:
        raise ValueError("Replay requires exactly one GitHub source")
    source = sources[0]
    exclusive = source.discovery_scope == "merged"
    raws = [r for r in bundle.raw_responses if r.source_type == "github"]
    by_query = defaultdict(list)
    for raw in raws:
        if raw.query_id is None:
            continue
        by_query[raw.query_id].append(raw)

    saved_queries = [q for q in bundle.queries if isinstance(q, QueryTrace)]
    failures = [f for f in bundle.failures if f.source_type == "github"]
    query_exclusive = _validate_plan(bundle, source, saved_queries, raws, failures)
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
            saved,
            by_query.get(saved.query_id, []),
            root,
            failures_by_scope[saved.query_id],
            exclusive=query_exclusive,
        )
        if not terminal:
            rebuilt.status = _status_of(
                rebuilt,
                seen_items,
                children.get(saved.query_id),
                failures_by_scope[saved.query_id],
                source.split_threshold,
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
        failures=failures,
    )
    records, events, materials, discoveries, normalized_failures = normalize(view, root)
    if exclusive:
        saved_invalid = [f for f in failures if f.code == "invalid_merged_at"]
        replayed_invalid = [f for f in normalized_failures if f.code == "invalid_merged_at"]
        if replayed_invalid != saved_invalid:
            raise ValueError("Replay invalid merged_at failures do not match source evidence")
        # Every candidate whose detail could not establish eligibility must be accounted
        # for by the archive itself. A replayed verdict the source never recorded — or a
        # recorded verdict the bytes no longer support — means the archive and its replay
        # disagree about which candidates disappeared, and why.
        if _eligibility(normalized_failures) != _eligibility(failures):
            raise ValueError("Replay merge-eligibility failures do not match source evidence")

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
    planned = len(source.search_qualifiers) * len(source.repositories)
    all_done = bool(rebuilt_queries) and all(
        q.status in ("complete", "split") for q in rebuilt_queries
    )
    if completed == planned and all_done and not failures:
        status = "complete"
    elif records or completed or any(q.status == "complete" for q in rebuilt_queries):
        status = "partial"
    else:
        status = "failed"

    # Candidates reserved before the fan-out: one per unique pull request whose detail
    # admitted it, counted in the collector's own order. This is what the next source's
    # record budget must subtract, so it has to be recomputed, not estimated.
    from sage_vllm_daily.retrieval.candidate_policy import select_candidates
    from sage_vllm_daily.retrieval.github_normalize import ADMITTED, detail_verdict

    scan = scan_candidates(view, root)
    ordered, _ = select_candidates(view, root, scan.admitted)
    details = defaultdict(list)
    for raw in raws:
        if raw.status_code == 200 and raw.error is None and raw.body_sha256:
            details[httpx.URL(str(raw.url)).path].append(raw)
    admitted = 0
    for repository, number in ordered:
        archived = details.get(f"/repos/{repository}/pulls/{number}", [])
        if not archived:
            continue
        decoded, payload = _payload(archived[-1], root)
        if not decoded:
            continue
        if exclusive and detail_verdict(bundle.request.window, number, payload) != ADMITTED:
            continue
        admitted += 1
    remaining = max(0, bundle.request.budget.max_records - context.reserved_before)
    reserved = min(admitted, remaining)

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
