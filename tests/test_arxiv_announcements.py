"""Announcement-day collection with small representative official HTML shapes."""

import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from html import escape

import httpx
import pytest

from sage_vllm_daily.collectors.arxiv_daily_list import parse_daily_list
from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
from sage_vllm_daily.retrieval.arxiv_http import ArxivCache
from sage_vllm_daily.retrieval.arxiv_topics import INFERENCE_CATEGORIES, INFERENCE_QUERIES
from sage_vllm_daily.retrieval.budget import BudgetLedger
from sage_vllm_daily.retrieval.cli import arxiv_source_from_options
from sage_vllm_daily.retrieval.contracts import ArxivSource, Budget, RetrievalRequest, Window
from sage_vllm_daily.retrieval.dispatch import collect_sources
from sage_vllm_daily.retrieval.projection import project_events
from sage_vllm_daily.retrieval.raw_store import read_blob
from sage_vllm_daily.retrieval.replay_arxiv import replay_arxiv
from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

DAY = date(2026, 11, 30)
NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
SUBJECT_NAMES = {
    "cs.DC": "Distributed, Parallel, and Cluster Computing",
    "cs.LG": "Machine Learning",
    "cs.PF": "Performance",
}


def item(identifier="2611.00001", *, section="new", categories=("cs.DC",), title="LLM serving"):
    return dict(
        identifier=identifier,
        section=section,
        categories=categories,
        title=title,
        abstract="KV-cache improves inference throughput.",
    )


def listing(items=(), *, day=DAY, category="cs.DC", total=None):
    """Keep the date/category, sections, dt/dd pairs and explicit-zero contract."""
    stamp = day.strftime("%a, %d %b %Y").replace(", 0", ", ")
    total = len(items) if total is None else total
    name = SUBJECT_NAMES.get(category, "Custom subject")
    parts = [
        f"<html><h1>Catchup results for {name} on {stamp}</h1>",
        f'<a href="/catchup/{category}/{day + timedelta(days=1)}?abs=True&amp;page=1">Next</a>',
        f"<div>Total of {total} entries for {stamp}</div>",
    ]
    for section in ("new", "cross", "replacement"):
        selected = [row for row in items if row["section"] == section]
        if not selected:
            continue
        parts.append(
            f"<h3>{section.title()} submissions (showing {len(selected)} of {total} entries)</h3><dl>"
        )
        for row in selected:
            subjects = "; ".join(f"Subject ({c})" for c in row["categories"])
            parts.append(
                f'<dt><a href="/abs/{row["identifier"]}" title="Abstract">abstract</a></dt>'
                f'<dd><div class="list-title">Title: {escape(row["title"])}</div>'
                f'<div class="list-subjects">{subjects}</div>'
                f'<p class="mathjax">{escape(row["abstract"])}</p></dd>'
            )
        parts.append("</dl>")
    if total == 0:
        parts.append(f"<p>No updates for {stamp}. No announcement within this subject.</p>")
    return ("".join(parts) + "</html>").encode()


def abstract(row, *, categories=None):
    """A fixed-v1 abstract: independent metadata, visible text and history agree."""
    identifier, title, text = row["identifier"], row["title"], row["abstract"]
    categories = categories or row["categories"]
    subjects = "; ".join(f"Subject ({c})" for c in categories)
    return (
        f"<html><title>[{identifier}v1] {escape(title)}</title>"
        f'<meta property="og:url" content="https://arxiv.org/abs/{identifier}v1">'
        f'<meta name="citation_arxiv_id" content="{identifier}">'
        f'<meta name="citation_title" content="{escape(title, quote=True)}">'
        f'<meta name="citation_abstract" content="{escape(text, quote=True)}">'
        '<meta name="citation_author" content="Example Author">'
        f'<h1 class="title">Title: {escape(title)}</h1>'
        f'<blockquote class="abstract">Abstract: {escape(text)}</blockquote>'
        f'<td class="subjects"><span class="primary-subject">Subject ({categories[0]})</span>; {subjects}</td>'
        '<div class="submission-history">[v1] Wed, 25 Nov 2026 10:00:00 UTC</div>'
        f'<a href="/pdf/{identifier}v1">PDF</a></html>'
    ).encode()


def collect(
    root,
    handler,
    *,
    day=DAY,
    categories=("cs.DC",),
    queries=("all:LLM",),
    now=NOW,
    cache_dir=None,
    ttl=3600,
    offline=False,
    **budget,
):
    source = ArxivSource(
        date_basis="announcement", categories=list(categories), queries=list(queries)
    )
    request = RetrievalRequest(
        window=Window.for_day(day), sources=[source], budget=Budget(**budget)
    )
    ledger = BudgetLedger(request.budget, clock=lambda: 0.0, sleep=lambda _: None)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return collect_sources(
            request,
            root,
            adapters={
                "arxiv": make_arxiv_adapter(
                    client=client,
                    now=lambda: now,
                    sleep=lambda _: None,
                    cache_dir=cache_dir,
                    cache_ttl_seconds=ttl,
                    offline=offline,
                )
            },
            now=lambda: now,
            ledger=ledger,
        )


def no_http(request):
    pytest.fail(f"Unexpected HTTP request: {request.url}")


def test_daily_preset_uses_announcements_without_changing_topics_or_categories():
    source = arxiv_source_from_options([], [], [], inference=True)
    assert source.date_basis == "announcement"
    assert source.categories == list(INFERENCE_CATEGORIES)
    assert source.queries == list(INFERENCE_QUERIES)
    assert ArxivSource(queries=["all:LLM"]).date_basis == "first_submission"


def test_new_and_cross_are_collected_but_matching_replacement_is_not_fetched(tmp_path):
    rows = [item(), item("2611.00002", section="cross"), item("2510.00003", section="replacement")]
    calls = []

    def handler(req):
        calls.append(str(req.url))
        if req.url.path == f"/catchup/cs.DC/{DAY}":
            return httpx.Response(200, content=listing(rows))
        selected = next(row for row in rows[:2] if req.url.path == f"/abs/{row['identifier']}v1")
        return httpx.Response(200, content=abstract(selected))

    bundle = collect(tmp_path, handler)
    assert bundle.status == "complete"
    assert {r.metadata.identifier for r in bundle.records} == {r["identifier"] for r in rows[:2]}
    assert len(calls) == 3
    assert not any("2510.00003" in url for url in calls)
    assert all(r.metadata.published.date() == date(2026, 11, 25) for r in bundle.records)
    assert all(r.metadata.announcement_date == DAY for r in bundle.records)
    assert all(
        e.event_type == "publication" and e.time_basis == "arxiv.catchup.announcement_date"
        for e in bundle.events
    )
    assert all("day precision" in e.date_note for e in bundle.events)
    assert all(e.date_note for e in project_events(bundle).events)
    assert replay_arxiv(bundle, tmp_path).records == bundle.records


def test_tex_accents_preserve_archived_bytes_abstract_and_material_fingerprint(tmp_path):
    day = date(2026, 12, 15)
    row = item("2612.19070")
    row["abstract"] = r"LLM results by P\'erez, Barcel\'o and Marinkovi\'c."
    shown = "LLM results by Pérez, Barceló and Marinković."
    body = abstract(row).replace(
        f'<blockquote class="abstract">Abstract: {escape(row["abstract"])}'.encode(),
        f'<blockquote class="abstract">Abstract: {escape(shown)}'.encode(),
    )

    def handler(req):
        if req.url.path == f"/catchup/cs.DC/{day}":
            return httpx.Response(200, content=listing([row], day=day))
        assert req.url.path == "/abs/2612.19070v1"
        return httpx.Response(200, content=body)

    staging = tmp_path / "staging"
    bundle = collect(staging, handler, day=day, now=datetime(2026, 12, 16, tzinfo=timezone.utc))
    assert bundle.status == "complete" and not bundle.failures
    record, material = bundle.records[0], bundle.materials[0]
    assert record.content == material.content == row["abstract"]
    digest = sha256(row["abstract"].encode()).hexdigest()
    assert material.sha256 == digest
    assert material.material_id == f"arxiv:2612.19070:abstract:v1:{digest}"
    raw = next(raw for raw in bundle.raw_responses if str(raw.url).endswith("/abs/2612.19070v1"))
    assert raw.body_sha256 == sha256(body).hexdigest()
    assert read_blob(staging, raw) == body
    archived = save_collection(bundle, staging, tmp_path / "archive")
    replayed = replay_collection(archived)
    assert replayed.records == bundle.records
    assert replayed.materials == bundle.materials
    assert read_blob(archived, raw) == body


@pytest.mark.parametrize("day", [date(2026, 11, 27), date(2026, 11, 28), date(2026, 11, 29)])
def test_explicit_zero_is_final_and_next_day_links_are_never_followed(tmp_path, day):
    calls = []

    def handler(req):
        calls.append(str(req.url))
        assert req.url.path == f"/catchup/cs.DC/{day}"
        assert dict(req.url.params) == {"abs": "True", "page": "1"}
        return httpx.Response(200, content=listing(day=day))

    bundle = collect(tmp_path, handler, day=day)
    assert bundle.status == "complete"
    assert bundle.records == bundle.events == bundle.failures == []
    assert len(calls) == 1
    assert bundle.queries[0].total_count == 0
    assert replay_arxiv(bundle, tmp_path).outcome == bundle.source_outcomes[0]


@pytest.mark.parametrize("status", [400, 403, 429, 500])
def test_http_errors_remain_failures_without_search_or_empty_fallback(tmp_path, status):
    calls = []

    def handler(req):
        calls.append(str(req.url))
        assert req.url.path == f"/catchup/cs.DC/{DAY}"
        return httpx.Response(status, content=b"rejected")

    bundle = collect(tmp_path, handler)
    assert bundle.status == "failed"
    assert bundle.failures and bundle.queries[0].total_count is None
    assert len(calls) == (3 if status in {429, 500} else 1)
    assert replay_arxiv(bundle, tmp_path).outcome == bundle.source_outcomes[0]


@pytest.mark.parametrize(
    "body",
    [
        listing(day=date(2026, 11, 29)),
        listing(category="cs.LG"),
        listing().replace(b"No updates for", b"Not an explicit zero for"),
        b"<html>maintenance</html>",
        listing([item()]).split(b"<dd>", 1)[0],
        listing([item(), item()]),
    ],
)
def test_invalid_date_category_zero_and_item_pages_fail(tmp_path, body):
    bundle = collect(tmp_path, lambda _: httpx.Response(200, content=body))
    assert bundle.status == "failed"
    assert bundle.failures[0].code == "invalid_arxiv_announcement_page"
    assert bundle.queries[0].total_count is None


def test_heading_and_navigation_category_must_both_match_even_for_zero():
    for body in (
        listing().replace(SUBJECT_NAMES["cs.DC"].encode(), b"Machine Learning"),
        listing().replace(b"/catchup/cs.DC/", b"/catchup/cs.LG/"),
    ):
        with pytest.raises(ValueError, match="category"):
            parse_daily_list(body, DAY, 1, category="cs.DC")


def test_cross_list_category_codes_bind_the_requested_page(tmp_path):
    bundle = collect(
        tmp_path, lambda _: httpx.Response(200, content=listing([item(categories=("cs.LG",))]))
    )
    assert bundle.status == "failed"
    assert bundle.failures[0].code == "invalid_arxiv_announcement_page"


@pytest.mark.parametrize("positive", [False, True])
def test_same_day_url_cache_replays_offline_with_original_capture(tmp_path, positive):
    rows = [item()] if positive else []

    def handler(req):
        return httpx.Response(
            200, content=abstract(rows[0]) if req.url.path.startswith("/abs/") else listing(rows)
        )

    cache = tmp_path / "cache"
    first = collect(tmp_path / "first", handler, cache_dir=cache)
    second = collect(
        tmp_path / "offline", no_http, cache_dir=cache, offline=True, now=NOW + timedelta(minutes=1)
    )
    assert first.status == second.status == "complete"
    assert len(first.records) == len(second.records) == int(positive)
    assert second.statistics["requests"] == 0
    assert len(second.raw_responses) == 1 + int(positive)
    assert all(raw.origin == "cache" and raw.captured_at == NOW for raw in second.raw_responses)
    assert all(raw.reused_at == NOW + timedelta(minutes=1) for raw in second.raw_responses)
    assert replay_arxiv(second, tmp_path / "offline").outcome == second.source_outcomes[0]


@pytest.mark.parametrize("miss", ["day", "category", "expired", "missing"])
def test_offline_cache_cannot_change_day_category_or_expiry(tmp_path, miss):
    cache = tmp_path / "cache"
    collect(tmp_path / "prime", lambda _: httpx.Response(200, content=listing()), cache_dir=cache)
    options = dict(cache_dir=cache, offline=True)
    if miss == "day":
        options["day"] = DAY + timedelta(days=1)
    elif miss == "category":
        options["categories"] = ("cs.LG",)
    elif miss == "expired":
        options["ttl"] = 30
        options["now"] = NOW + timedelta(seconds=31)
    else:
        options["cache_dir"] = tmp_path / "missing-cache"
    bundle = collect(tmp_path / "miss", no_http, **options)
    assert bundle.status == "failed"
    assert bundle.failures[0].code == "cache_miss"
    assert bundle.queries[0].total_count is None


@pytest.mark.parametrize("stale", ["prior_day", "expired_same_url"])
def test_http_failure_never_falls_back_to_a_cached_zero(tmp_path, stale):
    cache = tmp_path / "cache"
    collect(tmp_path / "prime", lambda _: httpx.Response(200, content=listing()), cache_dir=cache)
    calls = []
    day = DAY + timedelta(days=1) if stale == "prior_day" else DAY

    def handler(req):
        calls.append(str(req.url))
        assert req.url.path == f"/catchup/cs.DC/{day}"
        return httpx.Response(403, content=b"rejected")

    bundle = collect(
        tmp_path / "next",
        handler,
        day=day,
        cache_dir=cache,
        now=NOW + timedelta(seconds=31),
        ttl=30,
    )
    assert bundle.status == "failed" and bundle.failures[0].code == "http_403"
    assert len(calls) == 1 and bundle.queries[0].total_count is None


def test_rejected_cached_page_is_discarded_without_http_recovery(tmp_path):
    cache = ArxivCache(tmp_path / "cache", ttl_seconds=3600, now=lambda: NOW)
    url = f"https://arxiv.org/catchup/cs.DC/{DAY}?abs=True&page=1"
    cache.store(cache.key(url), url, listing(day=DAY - timedelta(days=1)), {}, NOW)
    bundle = collect(tmp_path / "bad", no_http, cache_dir=cache.directory, offline=True)
    assert bundle.status == "failed"
    assert bundle.failures[0].code == "invalid_arxiv_announcement_page"
    assert cache.key(url) not in json.loads(cache.index_path.read_text())


def test_cache_entry_must_name_the_exact_request_url(tmp_path):
    cache = ArxivCache(tmp_path / "cache", ttl_seconds=3600, now=lambda: NOW)
    url = f"https://arxiv.org/catchup/cs.DC/{DAY}?abs=True&page=1"
    cache.store(cache.key(url), url.replace("cs.DC", "cs.LG"), listing(), {}, NOW)
    bundle = collect(tmp_path / "mismatch", no_http, cache_dir=cache.directory, offline=True)
    assert bundle.status == "failed" and bundle.failures[0].code == "cache_miss"


def test_each_configured_category_zero_is_final_and_custom_category_stays_supported(tmp_path):
    categories = ("cs.DC", "cs.LG", "cs.PF", "cs.AI")
    calls = []

    def handler(req):
        calls.append(req.url.path)
        category = req.url.path.split("/")[2]
        return httpx.Response(200, content=listing(category=category))

    bundle = collect(tmp_path, handler, categories=categories)
    assert bundle.status == "complete" and bundle.records == []
    assert calls == [f"/catchup/{category}/{DAY}" for category in categories]


def test_preset_zero_does_not_require_a_next_day_navigation_link():
    body = listing().decode()
    start, end = body.index("<a "), body.index("</a>") + len("</a>")
    page = parse_daily_list((body[:start] + body[end:]).encode(), DAY, 1, category="cs.DC")
    assert page.total == 0 and page.hits == ()


def test_contradictory_section_total_cannot_be_accepted_as_explicit_zero(tmp_path):
    body = listing().replace(
        b"</html>", b"<h3>New submissions (showing 0 of 1 entries)</h3></html>"
    )
    bundle = collect(tmp_path, lambda _: httpx.Response(200, content=body))
    assert bundle.status == "failed"
    assert bundle.failures[0].code == "invalid_arxiv_announcement_page"
    assert bundle.queries[0].total_count is None


def test_invalid_live_page_is_not_cached(tmp_path):
    cache = tmp_path / "cache"
    first = collect(
        tmp_path / "bad",
        lambda _: httpx.Response(200, content=listing(category="cs.LG")),
        cache_dir=cache,
    )
    second = collect(tmp_path / "offline", no_http, cache_dir=cache, offline=True)
    assert first.status == second.status == "failed"
    assert second.failures[0].code == "cache_miss"


def test_invalid_abstract_is_not_cached_or_converted_to_empty_success(tmp_path):
    row = item()

    def handler(req):
        body = (
            abstract(row).replace(b'content="LLM serving"', b'content="Wrong title"')
            if req.url.path.startswith("/abs/")
            else listing([row])
        )
        return httpx.Response(200, content=body)

    cache = tmp_path / "cache"
    first = collect(tmp_path / "bad", handler, cache_dir=cache)
    second = collect(tmp_path / "offline", no_http, cache_dir=cache, offline=True)
    assert first.status != "complete" and second.status != "complete"
    assert first.failures[0].code == "invalid_arxiv_abs_metadata"
    assert any(f.code == "cache_miss" for f in second.failures)
    assert first.records == second.records == []
    assert replay_arxiv(first, tmp_path / "bad").outcome == first.source_outcomes[0]


def test_abs_metadata_must_match_this_category_not_just_another_configured_one(tmp_path):
    row = item()

    def handler(req):
        if req.url.path.startswith("/abs/"):
            return httpx.Response(200, content=abstract(row, categories=("cs.LG",)))
        category = req.url.path.split("/")[2]
        return httpx.Response(
            200, content=listing([row] if category == "cs.DC" else [], category=category)
        )

    bundle = collect(tmp_path, handler, categories=("cs.DC", "cs.LG"))
    assert bundle.status != "complete"
    assert bundle.records == []
    assert any(f.code == "arxiv_announcement_category_conflict" for f in bundle.failures)


def test_multiple_categories_share_one_abstract_and_one_publication(tmp_path):
    row = item(categories=("cs.DC", "cs.LG"))
    calls = []

    def handler(req):
        calls.append(req.url.path)
        if req.url.path.startswith("/abs/"):
            return httpx.Response(200, content=abstract(row))
        category = req.url.path.split("/")[2]
        return httpx.Response(200, content=listing([row], category=category))

    bundle = collect(tmp_path, handler, categories=("cs.DC", "cs.LG"))
    assert bundle.status == "complete"
    assert len(bundle.records) == len(bundle.events) == 1
    assert Counter(calls)["/abs/2611.00001v1"] == 1
    assert len(bundle.discoveries[0].query_ids) == 2
    assert replay_arxiv(bundle, tmp_path).records == bundle.records


@pytest.mark.parametrize("fault", [None, "duplicate", "total_changed"])
def test_pagination_is_exhaustive_and_rejects_drift(tmp_path, fault):
    first = [item(f"2611.{i:05d}", title="Unrelated subject") for i in range(1, 2001)]
    tail = [item("2611.02001", title="Unrelated subject")]
    if fault == "duplicate":
        tail = [first[0]]
    elif fault == "total_changed":
        tail.append(item("2611.02002", title="Unrelated subject"))
    calls = []

    def handler(req):
        calls.append(str(req.url))
        assert req.url.path == f"/catchup/cs.DC/{DAY}"
        page = int(req.url.params["page"])
        return httpx.Response(
            200,
            content=listing(
                first if page == 1 else tail,
                total=2002 if page == 2 and fault == "total_changed" else 2001,
            ),
        )

    bundle = collect(tmp_path, handler)
    assert len(calls) == 2
    if fault is None:
        assert bundle.status == "complete" and bundle.queries[0].fetched == 2001
        assert bundle.records == []  # all candidates failed the existing configured topic predicate
    else:
        assert bundle.status == "failed"
        assert bundle.failures[0].code == "announcement_" + (
            "duplicate_page" if fault == "duplicate" else "total_changed"
        )
    assert replay_arxiv(bundle, tmp_path).outcome == bundle.source_outcomes[0]


def test_verified_archive_roundtrip_and_url_tampering(tmp_path):
    staging, archive = tmp_path / "staging", tmp_path / "archive"
    bundle = collect(staging, lambda _: httpx.Response(200, content=listing()))
    save_collection(bundle, staging, archive)
    assert replay_collection(archive) == bundle
    assert (
        json.loads((archive / "manifest.json").read_text())["source_protocols"]["arxiv"]
        == "arxiv-daily-announcement-v1"
    )
    changed = bundle.model_copy(deep=True)
    changed.raw_responses[0].url = f"https://arxiv.org/catchup/cs.LG/{DAY}?abs=True&page=1"
    with pytest.raises(ValueError, match="regenerated plan"):
        replay_arxiv(changed, staging)


def test_topic_predicates_keep_positive_boolean_logic_and_reject_other_syntax():
    from types import SimpleNamespace

    from sage_vllm_daily.retrieval.arxiv_announcements import topic_matches
    from sage_vllm_daily.retrieval.arxiv_predicate import predicate_dnf

    hit = SimpleNamespace(
        title="LLM serving",
        abstract="KV-cache saves memory.",
        searchable="LLM serving KV-cache saves memory.",
    )
    assert topic_matches(hit, ['ti:LLM AND (abs:"KV cache" OR abs:throughput)'])
    assert not topic_matches(hit, ["ti:LLM AND abs:throughput"])
    assert not topic_matches(hit, ["ti:XL AND abs:memory"])
    with pytest.raises(ValueError):
        predicate_dnf("all:LLM AND NOT abs:training")
