"""Date-specific official announcements; no submission-date recovery or lookback."""

import json
import re
from collections import defaultdict
from hashlib import sha256
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx

from sage_vllm_daily.collectors.arxiv_abs import parse_arxiv_abs
from sage_vllm_daily.collectors.arxiv_daily_list import parse_daily_list
from sage_vllm_daily.retrieval.arxiv_http import ArxivCache, ArxivHTTP
from sage_vllm_daily.retrieval.arxiv_predicate import predicate_dnf
from sage_vllm_daily.retrieval.budget import BudgetLedger
from sage_vllm_daily.retrieval.contracts import (
    ArxivMetadata,
    ArxivQueryTrace,
    Discovery,
    Material,
    SourceEvent,
    SourceRecord,
)
from sage_vllm_daily.retrieval.dispatch import SourceSession
from sage_vllm_daily.retrieval.errors import CollectionError
from sage_vllm_daily.retrieval.raw_store import read_blob
from sage_vllm_daily.retrieval.replay_dispatch import ReconstructedSource

PROTOCOL = "arxiv-daily-announcement-v1"
LIMITATIONS = [
    "arXiv membership uses only the official category announcement list bearing the requested report date; submission timestamps never decide membership.",
    "New and cross-list announcements are considered; replacements are excluded. Topic expressions and category configuration are retained, with positive Boolean terms matched locally against archived announcement text.",
    "Announcement evidence has day precision. Event occurred_at is the reporting-day start marker, not an observed release timestamp; metadata.published remains the original submission timestamp.",
    "An explicit complete zero is final for this run: no prior-date search, deferred-publication recovery or later automatic recheck is scheduled. HTTP and parsing failures remain failures.",
    "Official date-specific announcement pages support only the past 90 days; unsupported dates fail rather than falling back to submission-date queries.",
]
STOP = {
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


def report_day(window):
    start = window.start.astimezone(ZoneInfo(window.timezone))
    end = window.end_exclusive.astimezone(ZoneInfo(window.timezone))
    if (
        start.hour
        or start.minute
        or start.second
        or start.microsecond
        or (end - start).total_seconds() != 86400
    ):
        raise ValueError("Announcement collection requires one reporting calendar day")
    return start.date()


def query_for(source, window, kind, **values):
    expression = json.dumps(
        {"protocol": PROTOCOL, "kind": kind, **values}, sort_keys=True, separators=(",", ":")
    )
    identity = expression + "|" + window.model_dump_json() + "|" + source.model_dump_json()
    return ArxivQueryTrace(
        query_id="arxiv:announcement:" + sha256(identity.encode()).hexdigest()[:24],
        expression=expression,
        start=window.start,
        end_exclusive=window.end_exclusive,
        page_size=2000 if kind == "list" else 1,
    )


def request_url(query, offset):
    spec = json.loads(query.expression)
    if spec["protocol"] != PROTOCOL:
        raise ValueError("Unexpected announcement protocol")
    if spec["kind"] == "list":
        if offset % 2000 or offset < 0:
            raise ValueError("Invalid announcement offset")
        return str(
            httpx.URL(
                f"https://arxiv.org/catchup/{spec['category']}/{spec['day']}",
                params={"abs": "True", "page": str(offset // 2000 + 1)},
            )
        )
    if offset != 0 or spec["kind"] != "metadata":
        raise ValueError("Invalid announcement metadata request")
    return f"https://arxiv.org/abs/{spec['identifier']}v1"


class AnnouncementHTTP(ArxivHTTP):
    body_format = "binary"
    invalid_body_code = "invalid_arxiv_html"

    def url_for(self, query, offset):
        return request_url(query, offset)

    def validate_body(self, body):
        if "<html" not in body.decode("utf-8").lower():
            raise ValueError("Expected official HTML")


def topic_matches(hit, expressions):
    fields = {"title": hit.title, "abstract": hit.abstract, "all": hit.searchable}

    def matches(field, term):
        words = re.findall(r"\w+", term.strip('"').casefold())
        pattern = r"(?<!\w)" + r"[\s\W_]+".join(map(re.escape, words)) + r"(?!\w)"
        return bool(words) and re.search(pattern, fields[field].casefold()) is not None

    return any(
        all(matches(field, term) for field, term in clause)
        for expression in expressions
        for clause in predicate_dnf(expression)
    )


def map_announcement(paper, raw, listing, list_raw, query, window, day):
    if paper.published > raw.captured_at or paper.updated > raw.captured_at:
        raise ValueError("Paper timestamp follows response capture")
    rid = "arxiv:" + paper.arxiv_id
    material = Material.create(
        record_id=rid,
        object_id="abstract:v1",
        kind="paper_abstract",
        url=paper.abs_url,
        created_at=paper.published,
        updated_at=paper.updated,
        captured_at=raw.captured_at,
        content=paper.abstract,
        response_id=raw.response_id,
        locator="/html/blockquote.abstract",
        temporality="versioned_record",
    )
    record = SourceRecord(
        record_id=rid,
        source_type="arxiv",
        canonical_url=f"https://arxiv.org/abs/{paper.arxiv_id}",
        title=paper.title,
        content=paper.abstract,
        content_temporality="versioned_record",
        observed_at=raw.captured_at,
        material_ids=[material.material_id],
        metadata=ArxivMetadata(
            identifier=paper.arxiv_id,
            version=paper.version,
            atom_id=None,
            primary_category=paper.primary_category,
            authors=list(paper.authors),
            categories=list(paper.categories),
            published=paper.published,
            updated=paper.updated,
            pdf_url=paper.pdf_url,
            announcement_date=day,
        ),
    )
    event = SourceEvent(
        event_id=f"{rid}:publication:{day.isoformat()}",
        record_id=rid,
        source_type="arxiv",
        event_type="publication",
        occurred_at=window.start,
        date_membership="in_window",
        time_basis="arxiv.catchup.announcement_date",
        response_id=list_raw.response_id,
        locator=f"/html/dl/dt[{listing.position}]",
        material_ids=[material.material_id],
        date_note=f"Official category {listing.section} announcement dated {day}; day precision. occurred_at is a normalized report-day start marker, not the release time. First submission was {paper.published.isoformat()}.",
    )
    return record, event, material


def run_announcements(session, transport):
    source, window = session.source, session.request.window
    day = report_day(window)
    if (
        not source.categories
        or len(set(source.categories)) != len(source.categories)
        or any(re.fullmatch(r"[A-Za-z0-9.-]+", c) is None for c in source.categories)
    ):
        raise ValueError("Announcement collection requires distinct valid categories")
    # Validate every topic before making any request.
    for expression in source.queries:
        predicate_dnf(expression)
    planned = [
        query_for(source, window, "list", category=c, day=day.isoformat())
        for c in source.categories
    ]
    session.queries.extend(planned)
    session.planned_scopes = len(planned)
    records, events, materials, discoveries, metadata = {}, {}, {}, {}, {}
    stopped = False
    for query in planned:
        if stopped:
            break
        category = json.loads(query.expression)["category"]
        offset, total, seen = 0, None, set()
        try:
            while True:
                session.ledger.reserve_page()
                body, raw = transport.get(query, offset)
                try:
                    page = parse_daily_list(body, day, offset // 2000 + 1, category=category)
                except (ValueError, UnicodeError):
                    transport.forget(query, offset)
                    raise CollectionError(
                        "invalid_arxiv_announcement_page", raw.response_id
                    ) from None
                if total is not None and page.total != total:
                    transport.forget(query, offset)
                    raise CollectionError("announcement_total_changed", raw.response_id)
                if seen.intersection(hit.identifier for hit in page.hits):
                    transport.forget(query, offset)
                    raise CollectionError("announcement_duplicate_page", raw.response_id)
                transport.remember(query, offset, body, raw)
                seen.update(hit.identifier for hit in page.hits)
                total = page.total
                query.response_ids.append(raw.response_id)
                query.pages += 1
                query.total_count = total
                query.fetched += len(page.hits)
                for hit in page.hits:
                    if hit.section == "replacement" or not topic_matches(hit, source.queries):
                        continue
                    rid = "arxiv:" + hit.identifier
                    if rid not in metadata:
                        detail = query_for(source, window, "metadata", identifier=hit.identifier)
                        session.queries.append(detail)
                        session.planned_scopes += 1
                        try:
                            session.ledger.reserve_page()
                            detail_body, detail_raw = transport.get(detail, 0)
                            try:
                                paper = parse_arxiv_abs(
                                    detail_body, hit.identifier, "v1", html_parser_version=2
                                )
                            except (ValueError, UnicodeError):
                                transport.forget(detail, 0)
                                raise CollectionError(
                                    "invalid_arxiv_abs_metadata", detail_raw.response_id
                                ) from None
                            if category not in paper.categories:
                                transport.forget(detail, 0)
                                raise CollectionError(
                                    "arxiv_announcement_category_conflict", detail_raw.response_id
                                )
                            session.ledger.reserve_record(rid)
                            record, event, material = map_announcement(
                                paper, detail_raw, hit, raw, query, window, day
                            )
                        except CollectionError as error:
                            detail.status = "partial"
                            session.fail(detail.query_id, error)
                            metadata[rid] = False
                            if error.code in STOP:
                                raise
                        else:
                            transport.remember(detail, 0, detail_body, detail_raw)
                            detail.response_ids = [detail_raw.response_id]
                            detail.pages = detail.fetched = detail.total_count = 1
                            detail.status = "complete"
                            session.completed_scopes += 1
                            metadata[rid] = True
                            (
                                records[rid],
                                events[event.event_id],
                                materials[material.material_id],
                            ) = record, event, material
                    discovery = discoveries.setdefault(
                        rid,
                        Discovery(
                            record_id=rid,
                            query_ids=[],
                            resolution="supported_events_found"
                            if metadata[rid]
                            else "fetch_failed",
                        ),
                    )
                    if query.query_id not in discovery.query_ids:
                        discovery.query_ids.append(query.query_id)
                        discovery.query_ids.sort()
                if offset + len(page.hits) == total:
                    break
                offset += 2000
        except CollectionError as error:
            query.status = "partial"
            session.fail(query.query_id, error)
            stopped = error.code in STOP
        else:
            query.status = "complete"
            session.completed_scopes += 1
    session.records = sorted(records.values(), key=lambda x: x.record_id)
    session.events = sorted(events.values(), key=lambda x: x.event_id)
    session.materials = sorted(materials.values(), key=lambda x: x.material_id)
    session.discoveries = sorted(discoveries.values(), key=lambda x: x.record_id)
    session.raw_responses = [r for r in session.recorder.responses if r.source_type == "arxiv"]
    session.coverage_limitations.extend(LIMITATIONS)


def collect_announcements(
    session, *, client, now, sleep, cache_dir=None, cache_ttl_seconds=3600.0, offline=False
):
    own_client = client is None
    http_client = client or httpx.Client()
    cache = (
        ArxivCache(cache_dir, ttl_seconds=cache_ttl_seconds, now=now)
        if cache_dir is not None
        else None
    )
    transport = AnnouncementHTTP(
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
    try:
        run_announcements(session, transport)
    finally:
        if own_client:
            http_client.close()


class ReplayHTTP:
    def __init__(self, bundle, root):
        self.root, self.used = root, set()
        self.attempts = defaultdict(list)
        self.failures = defaultdict(list)
        for raw in bundle.raw_responses:
            if raw.source_type == "arxiv":
                self.attempts[(raw.query_id, raw.page_offset)].append(raw)
        for failure in bundle.failures:
            if failure.source_type == "arxiv":
                self.failures[failure.scope].append(failure)

    def get(self, query, offset):
        key = (query.query_id, offset)
        if key in self.used:
            raise ValueError("Announcement replay requested the same page twice")
        attempts = self.attempts.get(key, [])
        if not attempts:
            terminal = [
                f for f in self.failures[query.query_id] if f.response_id is None and f.code in STOP
            ]
            if terminal:
                raise CollectionError(terminal[-1].code)
            raise ValueError("Announcement replay lacks the required archived request")
        self.used.add(key)
        if [r.retry_index for r in attempts] != list(range(len(attempts))):
            raise ValueError("Announcement retry sequence differs")
        for raw in attempts:
            if str(raw.url) != request_url(query, offset) or raw.body_format != "binary":
                raise ValueError("Archived announcement request differs from the regenerated plan")
        raw = attempts[-1]
        if raw.error or raw.status_code != 200:
            failures = [
                f for f in self.failures[query.query_id] if f.response_id == raw.response_id
            ]
            code = failures[0].code if failures else raw.error or f"http_{raw.status_code}"
            raise CollectionError(code, raw.response_id)
        return read_blob(self.root, raw), raw

    def remember(self, query, offset, body, raw):
        """Replay reads the sealed archive and never changes a live cache."""

    def forget(self, query, offset):
        """A rejected historical page remains immutable evidence."""


def replay_announcements(bundle, root, context):
    source = next(s for s in bundle.request.sources if s.source_type == "arxiv")
    # Retain legacy handling for a source that dispatch could not start.
    saved_queries = [q for q in bundle.queries if q.source_type == "arxiv"]
    if not saved_queries:
        raise ValueError("Announcement source has no query plan")
    ledger = BudgetLedger(bundle.request.budget, clock=lambda: 0.0)
    for i in range(context.reserved_before):
        ledger.reserve_record("prior:" + str(i))
    raws = [r for r in bundle.raw_responses if r.source_type == "arxiv"]
    session = SourceSession(
        source,
        bundle.request,
        root,
        ledger,
        bundle.started_at,
        len(source.categories),
        recorder=SimpleNamespace(responses=raws),
    )
    transport = ReplayHTTP(bundle, root)
    run_announcements(session, transport)
    if session.queries != saved_queries:
        raise ValueError("Announcement query plan or counters differ from archived evidence")
    if session.failures != [f for f in bundle.failures if f.source_type == "arxiv"]:
        raise ValueError("Announcement failures differ from archived evidence")
    if transport.used != set(transport.attempts):
        raise ValueError("Announcement archive contains unplanned requests")
    return ReconstructedSource(
        records=session.records,
        events=session.events,
        materials=session.materials,
        discoveries=session.discoveries,
        outcome=session.outcome(),
        reserved=len(session.records),
    )
