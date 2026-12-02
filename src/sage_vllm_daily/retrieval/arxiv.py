"""arXiv adapter: planned queries -> archived pages -> records, plus cache controls."""

import time
from pathlib import Path

import httpx

from sage_vllm_daily.collectors.arxiv_atom import parse_arxiv_feed
from sage_vllm_daily.retrieval.arxiv_http import (
    TERMINAL_CODES as TRANSPORT_TERMINAL_CODES,
)
from sage_vllm_daily.retrieval.arxiv_http import (
    ArxivCache,
    ArxivHTTP,
    utcnow,
)
from sage_vllm_daily.retrieval.arxiv_mapping import merge_observations, plan_queries
from sage_vllm_daily.retrieval.arxiv_pages import PageState
from sage_vllm_daily.retrieval.errors import CollectionError

LIMITATIONS = [
    "complete means every planned query finished inside the shared budget, not exhaustive arXiv coverage.",
    "submittedDate selects first-submission candidates; the returned abstract may be a later version, not the historical first version.",
    "Version-event history and the announcement date are not reconstructed; one `updated` value cannot enumerate edits.",
    "Query minutes are a conservative superset of the exact half-open window; records are re-filtered locally.",
    "A cached capture keeps its original capture time; it is not a new observation of arXiv.",
    "Pacing is per process; other arXiv clients sharing this access must be coordinated.",
]

# Codes that end the whole source. Everything else is a query-local failure: the
# collector records it and continues with the next planned query.
STOP_CODES = {
    "rate_limited",
    "rate_limit_wait",
    "retry_wait_budget",
    "request_budget",
    "elapsed_budget",
    "raw_byte_budget",
    "page_budget",
    "record_budget",
    "cache_miss",
}
TERMINAL_CODES = STOP_CODES | TRANSPORT_TERMINAL_CODES


def _identity(paper):
    return (
        paper.version,
        paper.title,
        paper.abstract,
        paper.authors,
        paper.categories,
        paper.primary_category,
        paper.abs_url,
        paper.pdf_url,
        paper.published,
        paper.updated,
    )


def collect_arxiv_source(
    session,
    *,
    client=None,
    now=utcnow,
    sleep=time.sleep,
    page_size=100,
    cache_dir: Path | None = None,
    cache_ttl_seconds: float = 3600.0,
    offline: bool = False,
):
    """Run every planned query for this session; never raises CollectionError."""
    if session.source.date_basis == "announcement":
        from sage_vllm_daily.retrieval.arxiv_announcements import collect_announcements

        return collect_announcements(
            session,
            client=client,
            now=now,
            sleep=sleep,
            cache_dir=cache_dir,
            cache_ttl_seconds=cache_ttl_seconds,
            offline=offline,
        )
    own_client = client is None
    http_client = client or httpx.Client()
    cache = (
        ArxivCache(cache_dir, ttl_seconds=cache_ttl_seconds, now=now)
        if cache_dir is not None
        else None
    )
    transport = ArxivHTTP(
        session.request,
        session.root,
        client=http_client,
        ledger=session.ledger,
        recorder=session.recorder,
        cache=cache,
        offline=offline,
        now=now,
        sleep=sleep,
    )
    window = session.request.window
    observations = []
    identities = {}
    stop = False
    try:
        queries = plan_queries(session.source, window, page_size=page_size)
        # All planned traces exist up front, so an interrupted run cannot look complete.
        session.queries.extend(queries)
        for query in queries:
            if stop:
                break
            state = PageState(query.page_size)
            while not state.complete:
                offset = state.offset
                try:
                    session.ledger.reserve_page()
                    body, raw = transport.get(query, offset)
                    feed = parse_arxiv_feed(body)
                    state.accept(feed, raw.response_id)
                except CollectionError as exc:
                    # A rejected page must not stay reusable from the cache.
                    if exc.code not in TERMINAL_CODES:
                        transport.forget(query, offset)
                    query.status = "partial"
                    session.fail(query.query_id, exc)
                    stop = stop or exc.code in STOP_CODES
                    break
                # Promote to cache only now that offset/count/duplicate checks passed.
                transport.remember(query, offset, body, raw)
                query.response_ids.append(raw.response_id)
                query.pages = state.pages
                query.total_count = state.total
                query.fetched += len(feed.papers)
                for index, paper in enumerate(feed.papers, 1):
                    if not window.contains(paper.published):
                        query.outside_window += 1
                        continue
                    record_id = f"arxiv:{paper.arxiv_id}"
                    identity = _identity(paper)
                    known = identities.get(record_id)
                    if known is not None and known != identity:
                        # Keep evidence already gathered; never overwrite silently.
                        session.fail(
                            f"{record_id}@{query.query_id}",
                            CollectionError("arxiv_metadata_conflict", raw.response_id),
                        )
                        continue
                    try:
                        session.ledger.reserve_record(record_id)
                    except CollectionError as exc:
                        query.status = "partial"
                        session.fail(query.query_id, exc)
                        stop = True
                        break
                    identities[record_id] = identity
                    # The locator is page-local: the blob only holds this page's entries.
                    observations.append(
                        (paper, raw, f"/atom:feed/atom:entry[{index}]", query.query_id)
                    )
                if stop:
                    break
                if state.complete:
                    query.status = "complete"
            if query.status == "complete":
                session.completed_scopes += 1
    finally:
        if own_client:
            http_client.close()

    records, events, materials, discoveries = merge_observations(observations, window)
    session.raw_responses = [r for r in session.recorder.responses if r.source_type == "arxiv"]
    session.records = records
    session.events = events
    session.materials = materials
    session.discoveries = discoveries
    session.coverage_limitations.extend(LIMITATIONS)
    session.authentication_mode = "not_applicable"


def make_arxiv_adapter(**options):
    """Bind an arXiv adapter with transport/cache options for one run."""

    def run(session):
        collect_arxiv_source(session, **options)

    return run
