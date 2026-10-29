"""Offline arXiv reconstruction: parse archived Atom again and re-derive coverage.

Two things make naive replay wrong, so both are reproduced explicitly:

* A page may have several attempts. A failed attempt that was retried is not a
  failure of the query; only the final attempt for an offset decides that page.
* The record budget is charged per unique paper and shared by the whole run.
  Replay repeats that accounting, so the query cut short stays partial and every
  query behind it stays pending.
"""

from collections import defaultdict

from sage_vllm_daily.collectors.arxiv_atom import parse_arxiv_feed
from sage_vllm_daily.retrieval.arxiv_mapping import merge_observations
from sage_vllm_daily.retrieval.arxiv_pages import PageState
from sage_vllm_daily.retrieval.contracts import ArxivQueryTrace, SourceOutcome
from sage_vllm_daily.retrieval.errors import CollectionError
from sage_vllm_daily.retrieval.raw_store import read_blob
from sage_vllm_daily.retrieval.replay_dispatch import ReconstructedSource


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
    if not set(saved.response_ids) <= set(rebuilt.response_ids):
        raise ValueError(f"arXiv query references unarchived responses: {saved.query_id}")


def replay_arxiv(bundle, root) -> ReconstructedSource:
    sources = [s for s in bundle.request.sources if s.source_type == "arxiv"]
    if len(sources) != 1:
        raise ValueError("Replay requires exactly one arXiv source")
    window = bundle.request.window
    budget = bundle.request.budget
    raws = [r for r in bundle.raw_responses if r.source_type == "arxiv"]
    by_query = defaultdict(list)
    for raw in raws:
        if raw.query_id is None:
            raise ValueError("arXiv response lost its query reference")
        by_query[raw.query_id].append(raw)

    saved_queries = [q for q in bundle.queries if isinstance(q, ArxivQueryTrace)]
    saved_record_ids = {
        record.record_id for record in bundle.records if record.source_type == "arxiv"
    }
    # A query stopped before any request has no archived attempt; only an archived
    # failure row can justify it, and only as an explicitly unfinished scope.
    failed_scopes = {f.scope for f in bundle.failures if f.source_type == "arxiv"}
    # A single-source run owns the record budget, so its stop position is deterministic.
    # A mixed run shares the budget; there the accepted prefix is read from the archive
    # and the first entry outside it is treated as the budget stop.
    shared_budget = len(bundle.request.sources) > 1

    observations = []
    identities = {}
    reserved = set()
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
        if not query_raws:
            # Nothing was requested for this query. It is legitimate only as a pending
            # scope, or as a partial scope backed by its own archived failure row.
            if saved.status == "pending" and not saved.response_ids:
                rebuilt.status = "pending"
            elif saved.status == "partial" and not saved.response_ids:
                if saved.query_id not in failed_scopes:
                    raise ValueError(f"arXiv query has no archived response: {saved.query_id}")
                rebuilt.status = "partial"
            else:
                raise ValueError(f"arXiv query has no archived response: {saved.query_id}")
            _compare(saved, rebuilt)
            continue
        if stopped:
            raise ValueError(f"Archived responses follow a stopped source: {saved.query_id}")

        state = PageState(saved.page_size)
        for offset, attempts in _attempts_by_offset(query_raws):
            chosen = _final_attempt(attempts)
            if chosen is None or offset != state.offset:
                rebuilt.status = "partial"
                stopped = True
                break
            try:
                feed = parse_arxiv_feed(read_blob(root, chosen))
                state.accept(feed, chosen.response_id)
            except (ValueError, CollectionError):
                rebuilt.status = "partial"
                stopped = True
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
                    if shared_budget:
                        exhausted = record_id not in saved_record_ids
                    else:
                        exhausted = len(reserved) >= budget.max_records
                    if exhausted:
                        rebuilt.status = "partial"
                        stopped = True
                        break
                    reserved.add(record_id)
                identities[record_id] = identity
                observations.append(
                    (paper, chosen, f"/atom:feed/atom:entry[{offset + index}]", saved.query_id)
                )
            if stopped:
                break

        if rebuilt.status == "pending":
            rebuilt.status = "complete" if state.complete else "partial"
        if rebuilt.status == "complete":
            completed += 1
        _compare(saved, rebuilt)

    records, events, materials, discoveries = merge_observations(observations, window)
    failures = [f for f in bundle.failures if f.source_type == "arxiv"]
    planned = len(sources[0].queries)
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
    )
