"""Offline arXiv reconstruction: rebuild the plan, replay pages, re-derive coverage.

Three rules keep replay independent of the values it is supposed to check:

* The query plan is regenerated from `RetrievalRequest` and must reproduce the
  archived query ids, expressions, window and page size; every archived attempt
  must match the canonical URL for its page offset.
* A page may have several attempts. A failed attempt that was retried is not a
  failure of the query; only the final attempt for an offset decides that page.
* A failed query only stops the source when its own archived failure is a
  source-terminal code. The record budget is replayed from the source order and
  `max_records`, never from the saved record list.
"""

from collections import defaultdict

from sage_vllm_daily.collectors.arxiv_atom import parse_arxiv_feed
from sage_vllm_daily.retrieval.arxiv import STOP_CODES as SOURCE_TERMINAL_CODES
from sage_vllm_daily.retrieval.arxiv_http import canonical_url
from sage_vllm_daily.retrieval.arxiv_mapping import merge_observations, plan_queries
from sage_vllm_daily.retrieval.arxiv_pages import PageState
from sage_vllm_daily.retrieval.contracts import ArxivQueryTrace, SourceOutcome
from sage_vllm_daily.retrieval.errors import CollectionError
from sage_vllm_daily.retrieval.raw_store import read_blob
from sage_vllm_daily.retrieval.replay_dispatch import ReconstructedSource, ReplayContext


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


def _attempts_by_offset(raws):
    """Group archived attempts per logical page, keeping archive order."""
    grouped = defaultdict(list)
    order = []
    for raw in raws:
        if raw.body_format != "atom":
            raise ValueError("arXiv query referenced a non-Atom body")
        if raw.page_offset is None:
            raise ValueError("arXiv response lost its page offset")
        if raw.page_offset not in grouped:
            order.append(raw.page_offset)
        grouped[raw.page_offset].append(raw)
    return [(offset, grouped[offset]) for offset in order]


def _validate_attempts(attempts, saved, offset):
    """Each attempt must be the canonical request for this very page."""
    if [raw.retry_index for raw in attempts] != list(range(len(attempts))):
        raise ValueError(f"Retry sequence is incomplete or reordered: {saved.query_id}")
    expected = canonical_url(saved.expression, saved.page_size, offset)
    for raw in attempts:
        if str(raw.url) != expected:
            raise ValueError(
                f"Archived request URL does not match the query plan: {saved.query_id}"
            )


def _final_attempt(attempts):
    """Return the attempt the collector acted on, or None if every attempt failed."""
    chosen = None
    for raw in attempts:
        if raw.status_code == 200 and raw.error is None:
            chosen = raw
    return chosen


def _compare(saved, rebuilt):
    """Compare every field except `response_ids`, which is re-derived from the archive."""
    saved_fields = saved.model_dump()
    rebuilt_fields = rebuilt.model_dump()
    saved_fields.pop("response_ids")
    rebuilt_fields.pop("response_ids")
    if saved_fields != rebuilt_fields:
        raise ValueError(f"arXiv query trace does not match archived evidence: {saved.query_id}")
    if saved.response_ids != rebuilt.response_ids:
        raise ValueError(f"arXiv query references unexpected responses: {saved.query_id}")


def _validate_plan(bundle, source, saved_queries):
    if not saved_queries:
        raise ValueError("Archive contains no arXiv query trace")
    page_size = saved_queries[0].page_size
    planned = plan_queries(source, bundle.request.window, page_size=page_size)
    if [query.query_id for query in planned] != [query.query_id for query in saved_queries]:
        raise ValueError("Archived arXiv queries do not match the planned query set")
    for expected, saved in zip(planned, saved_queries, strict=True):
        if (
            expected.expression != saved.expression
            or expected.start != saved.start
            or expected.end_exclusive != saved.end_exclusive
            or expected.page_size != saved.page_size
        ):
            raise ValueError(f"Archived arXiv query differs from the plan: {saved.query_id}")


def replay_arxiv(bundle, root, context=None) -> ReconstructedSource:
    context = context or ReplayContext()
    sources = [s for s in bundle.request.sources if s.source_type == "arxiv"]
    if len(sources) != 1:
        raise ValueError("Replay requires exactly one arXiv source")
    source = sources[0]
    if source.date_basis == "announcement" and any(
        q.source_type == "arxiv" for q in bundle.queries
    ):
        from sage_vllm_daily.retrieval.arxiv_announcements import replay_announcements

        return replay_announcements(bundle, root, context)
    window = bundle.request.window
    budget = bundle.request.budget
    raws = [r for r in bundle.raw_responses if r.source_type == "arxiv"]
    by_query = defaultdict(list)
    for raw in raws:
        if raw.query_id is None:
            raise ValueError("arXiv response lost its query reference")
        by_query[raw.query_id].append(raw)

    saved_queries = [q for q in bundle.queries if isinstance(q, ArxivQueryTrace)]
    if not saved_queries:
        # Dispatch can refuse to start a source before calling its adapter.
        # In that case no query plan or attempts exist; the source-level
        # failure, not a fabricated query trace, is the evidence of refusal.
        failures = [f for f in bundle.failures if f.source_type == "arxiv"]
        if (
            raws
            or len(failures) != 1
            or failures[0].scope != "arxiv"
            or failures[0].code not in {"elapsed_budget", "adapter_not_installed"}
            or failures[0].response_id is not None
        ):
            raise ValueError("Archive contains no arXiv query trace or valid dispatch failure")
        return ReconstructedSource(
            records=[],
            events=[],
            materials=[],
            discoveries=[],
            outcome=SourceOutcome(
                source_type="arxiv",
                status="failed",
                planned_scopes=len(source.queries),
                completed_scopes=0,
                useful_records=0,
                requests=0,
                pages=0,
                raw_bytes=0,
            ),
            reserved=0,
        )
    _validate_plan(bundle, source, saved_queries)

    failures_by_scope = defaultdict(list)
    for failure in bundle.failures:
        if failure.source_type == "arxiv":
            failures_by_scope[failure.scope].append(failure.code)

    remaining = max(0, budget.max_records - context.reserved_before)
    observations = []
    identities = {}
    reserved: set[str] = set()
    completed = 0
    stopped = False

    for saved in saved_queries:
        query_raws = by_query.get(saved.query_id, [])
        rebuilt = ArxivQueryTrace(
            query_id=saved.query_id,
            expression=saved.expression,
            start=saved.start,
            end_exclusive=saved.end_exclusive,
            page_size=saved.page_size,
        )
        if stopped:
            if query_raws:
                raise ValueError(f"Archived responses follow a stopped source: {saved.query_id}")
            if saved.status != "pending":
                raise ValueError(f"Stopped source must leave queries pending: {saved.query_id}")
            _compare(saved, rebuilt)
            continue
        if not query_raws:
            # Before a source-level stop, every planned query must either have an
            # attempt or a terminal failure raised before the request was sent.
            # Pending traces are created only for queries after such a stop and
            # are handled by the `stopped` branch above.
            codes = failures_by_scope.get(saved.query_id, [])
            if saved.status != "partial" or saved.response_ids or not codes:
                raise ValueError(f"arXiv query has no archived response: {saved.query_id}")
            if not any(code in SOURCE_TERMINAL_CODES for code in codes):
                raise ValueError(
                    f"arXiv query has no attempt or terminal failure: {saved.query_id}"
                )
            rebuilt.status = "partial"
            stopped = True
            _compare(saved, rebuilt)
            continue

        state = PageState(saved.page_size)
        query_failed = False
        for offset, attempts in _attempts_by_offset(query_raws):
            _validate_attempts(attempts, saved, offset)
            chosen = _final_attempt(attempts)
            if chosen is None or offset != state.offset:
                query_failed = True
                break
            try:
                feed = parse_arxiv_feed(read_blob(root, chosen))
                state.accept(feed, chosen.response_id)
            except (ValueError, CollectionError):
                query_failed = True
                break
            rebuilt.response_ids.append(chosen.response_id)
            rebuilt.pages = state.pages
            rebuilt.total_count = state.total
            rebuilt.fetched += len(feed.papers)
            for index, paper in enumerate(feed.papers, 1):
                if not window.contains(paper.published):
                    rebuilt.outside_window += 1
                    continue
                record_id = f"arxiv:{paper.arxiv_id}"
                identity = _identity(paper)
                known = identities.get(record_id)
                if known is not None and known != identity:
                    continue  # conflict: the collector kept the earlier observation
                if record_id not in reserved:
                    if len(reserved) >= remaining:
                        query_failed = True
                        break
                    reserved.add(record_id)
                identities[record_id] = identity
                # Page-local locator: the archived blob holds only this page's entries.
                observations.append(
                    (paper, chosen, f"/atom:feed/atom:entry[{index}]", saved.query_id)
                )
            if query_failed:
                break

        if query_failed:
            rebuilt.status = "partial"
            codes = failures_by_scope.get(saved.query_id, [])
            if not codes:
                raise ValueError(f"Failed arXiv query has no archived failure: {saved.query_id}")
            if "record_budget" in codes and len(reserved) >= remaining:
                stopped = True
            elif any(code in SOURCE_TERMINAL_CODES for code in codes):
                stopped = True
        elif state.complete:
            rebuilt.status = "complete"
            completed += 1
        else:
            rebuilt.status = "partial"
        _compare(saved, rebuilt)

    records, events, materials, discoveries = merge_observations(observations, window)
    failures = [f for f in bundle.failures if f.source_type == "arxiv"]
    planned = len(source.queries)
    if completed == planned and not failures:
        status = "complete"
    elif records or completed:
        status = "partial"
    else:
        status = "failed"
    return ReconstructedSource(
        records=records,
        events=events,
        materials=materials,
        discoveries=discoveries,
        outcome=SourceOutcome(
            source_type="arxiv",
            status=status,
            planned_scopes=planned,
            completed_scopes=completed,
            useful_records=len(records),
            requests=sum(1 for r in raws if r.origin == "network"),
            pages=sum(q.pages for q in saved_queries),
            raw_bytes=sum(r.body_bytes for r in raws),
        ),
        reserved=len(reserved),
    )
