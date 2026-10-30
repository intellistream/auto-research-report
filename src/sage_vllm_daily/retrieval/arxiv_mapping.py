"""Pure official Atom -> public record/event/material mapping, without HTTP."""

import hashlib
import re
from datetime import timedelta, timezone

from sage_vllm_daily.retrieval.contracts import (
    ArxivMetadata,
    ArxivQueryTrace,
    Discovery,
    Material,
    SourceEvent,
    SourceRecord,
)


def keyword_expression(keyword):
    term = keyword.strip()
    if not term or any(c in term for c in '"\r\n'):
        raise ValueError("Keyword must be a non-empty phrase without quotes/newlines")
    return f'all:"{term}"'


def plan_queries(source, window, *, page_size=100):
    """queries are API expressions. --keyword must use keyword_expression().

    Query minutes are a conservative superset of the exact half-open Window.
    Every result must subsequently pass window.contains(published).
    """
    start = window.start.astimezone(timezone.utc).replace(second=0, microsecond=0)
    last = (window.end_exclusive - timedelta(microseconds=1)).astimezone(timezone.utc)
    last = last.replace(second=0, microsecond=0)
    clause = f"submittedDate:[{start:%Y%m%d%H%M} TO {last:%Y%m%d%H%M}]"
    if any(not re.fullmatch(r"[A-Za-z0-9.-]+", c) for c in source.categories):
        raise ValueError("Invalid arXiv category")
    if len(set(source.categories)) != len(source.categories):
        raise ValueError("Duplicate category")
    categories = " OR ".join(f"cat:{c}" for c in source.categories)
    seen, queries = set(), []
    for expression in source.queries:
        expression = expression.strip()
        if not expression or "\n" in expression or "\r" in expression:
            raise ValueError("Invalid arXiv query expression")
        if expression in seen:
            raise ValueError("Duplicate query expression")
        seen.add(expression)
        full = f"({expression})" + (f" AND ({categories})" if categories else "")
        full += f" AND {clause}"
        identity = f"{full}|{window.start.isoformat()}|{window.end_exclusive.isoformat()}"
        queries.append(
            ArxivQueryTrace(
                query_id="arxiv:query:" + hashlib.sha256(identity.encode()).hexdigest()[:24],
                expression=full,
                start=window.start,
                end_exclusive=window.end_exclusive,
                page_size=page_size,
            )
        )
    return queries


def query_params(query, offset):
    if offset < 0:
        raise ValueError("Negative page offset")
    return {
        "search_query": query.expression,
        "start": offset,
        "max_results": query.page_size,
        "sortBy": "submittedDate",
        "sortOrder": "ascending",
    }


def map_paper(paper, raw, locator, window):
    if not window.contains(paper.published):
        raise ValueError("Paper published timestamp outside requested window")
    if paper.published > raw.captured_at or paper.updated > raw.captured_at:
        raise ValueError("Paper timestamp follows response capture")
    record_id = f"arxiv:{paper.arxiv_id}"
    # A versionless Atom ID is allowed but must not be called a pinned version.
    temporality = "versioned_record" if paper.version else "captured_state_only"
    material = Material.create(
        record_id=record_id,
        object_id=f"abstract:{paper.version or 'unversioned'}",
        kind="paper_abstract",
        url=paper.abs_url,
        created_at=paper.published,
        updated_at=paper.updated,
        captured_at=raw.captured_at,
        content=paper.abstract,
        response_id=raw.response_id,
        locator=locator + "/atom:summary",
        temporality=temporality,
    )
    record = SourceRecord(
        record_id=record_id,
        source_type="arxiv",
        canonical_url=f"https://arxiv.org/abs/{paper.arxiv_id}",
        title=paper.title,
        content=paper.abstract,
        content_temporality=temporality,
        observed_at=raw.captured_at,
        material_ids=[material.material_id],
        metadata=ArxivMetadata(
            identifier=paper.arxiv_id,
            version=paper.version,
            atom_id=paper.abs_url,
            primary_category=paper.primary_category,
            authors=list(paper.authors),
            categories=list(paper.categories),
            published=paper.published,
            updated=paper.updated,
            pdf_url=paper.pdf_url,
        ),
    )
    event = SourceEvent(
        event_id=f"{record_id}:first_submission:{paper.published.isoformat()}",
        record_id=record_id,
        source_type="arxiv",
        event_type="first_submission",
        occurred_at=paper.published,
        date_membership="in_window",
        time_basis="arxiv_api.published",
        response_id=raw.response_id,
        locator=locator + "/atom:published",
        material_ids=[material.material_id],
        date_note=(
            "API first-submission timestamp, not announcement date; abstract is the "
            "observed version and is not historical first-version content. "
            "updated alone does not establish a complete version-event history."
        ),
    )
    return record, event, material


def merge_observations(observations, window):
    """Input: (paper, raw_response, Atom entry locator, query_id).

    First archived occurrence owns the selected provenance. All query matches
    are retained. A different version or metadata/content for one identity is
    a conflict, not a silent overwrite. Caller marks that source partial.
    """
    records, events, materials, matches, identities = {}, {}, {}, {}, {}
    for paper, raw, locator, qid in observations:
        if not window.contains(paper.published):
            continue
        identity = (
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
        rid = f"arxiv:{paper.arxiv_id}"
        if rid in identities and identities[rid] != identity:
            raise ValueError(f"Conflicting arXiv observations: {rid}")
        identities[rid] = identity
        matches.setdefault(rid, set()).add(qid)
        if rid not in records:
            record, event, material = map_paper(paper, raw, locator, window)
            records[rid], events[event.event_id], materials[material.material_id] = (
                record,
                event,
                material,
            )
    discoveries = [
        Discovery(record_id=rid, query_ids=sorted(qids), resolution="supported_events_found")
        for rid, qids in sorted(matches.items())
    ]
    return (
        sorted(records.values(), key=lambda x: x.record_id),
        sorted(events.values(), key=lambda x: x.event_id),
        sorted(materials.values(), key=lambda x: x.material_id),
        discoveries,
    )
