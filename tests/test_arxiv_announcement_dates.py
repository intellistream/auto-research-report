"""Single-digit official catchup dates retain exact day and completeness checks."""

from datetime import date, datetime, timezone

import httpx
import pytest
from test_arxiv_announcements import abstract, collect, item, listing

from sage_vllm_daily.collectors.arxiv_daily_list import parse_daily_list
from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

DAY = date(2026, 12, 2)
SHORT = "Wed, 2 Dec 2026"
PADDED = "Wed, 02 Dec 2026"
CAPTURED = datetime(2026, 12, 3, tzinfo=timezone.utc)


def official_date_page(stamp, *, category="cs.DC", rows=()):
    # The production failure had this exact date spelling in h1 and both totals;
    # keep only a small representative HTML shape, not the archived full pages.
    return listing(rows, day=DAY, category=category).replace(SHORT.encode(), stamp.encode())


@pytest.mark.parametrize("category", ["cs.DC", "cs.LG", "cs.PF"])
@pytest.mark.parametrize("stamp", [SHORT, PADDED])
@pytest.mark.parametrize("empty", [False, True])
def test_same_requested_date_accepts_both_official_day_spellings(category, stamp, empty):
    rows = () if empty else (item(categories=(category,)),)
    page = parse_daily_list(
        official_date_page(stamp, category=category, rows=rows), DAY, 1, category=category
    )
    assert page.total == len(page.hits) == (0 if empty else 1)
    if not empty:
        assert page.hits[0].identifier == "2611.00001"
        assert page.hits[0].section == "new"


@pytest.mark.parametrize("day", [1, 2, 9, 10, 30])
@pytest.mark.parametrize("padded", [False, True])
def test_date_spelling_works_across_single_and_double_digit_day_boundaries(day, padded):
    requested = date(2026, 12, day)
    body = listing(day=requested)
    if padded:
        full = requested.strftime("%a, %d %b %Y")
        body = body.replace(full.replace(", 0", ", ").encode(), full.encode())
    assert parse_daily_list(body, requested, 1, category="cs.DC").total == 0


@pytest.mark.parametrize("stamp", [SHORT, PADDED])
@pytest.mark.parametrize(
    "wrong",
    [
        "Tue, 02 Dec 2026",  # A wrong weekday is not another spelling of this day.
        "Thu, 03 Dec 2026",
        "Mon, 02 Nov 2026",
        "Thu, 02 Dec 2027",
        "Wed, 002 Dec 2026",
    ],
)
def test_padding_fix_never_accepts_a_different_or_malformed_heading_date(stamp, wrong):
    body = official_date_page(stamp).replace(("on " + stamp).encode(), ("on " + wrong).encode(), 1)
    with pytest.raises(ValueError, match="exact requested date"):
        parse_daily_list(body, DAY, 1, category="cs.DC")


@pytest.mark.parametrize("stamp", [SHORT, PADDED])
@pytest.mark.parametrize(
    "fault",
    ["total_date", "zero_date", "not_explicit_zero", "category", "missing_item", "wrong_subject"],
)
def test_single_digit_dates_keep_all_existing_zero_and_page_integrity_requirements(stamp, fault):
    rows = (item(),) if fault in {"missing_item", "wrong_subject"} else ()
    body = official_date_page(stamp, rows=rows)
    if fault == "total_date":
        body = body.replace(("entries for " + stamp).encode(), b"entries for Thu, 03 Dec 2026")
    elif fault == "zero_date":
        body = body.replace(
            ("No updates for " + stamp).encode(), b"No updates for Thu, 03 Dec 2026"
        )
    elif fault == "not_explicit_zero":
        body = body.replace(
            ("No updates for " + stamp).encode(), b"Announcements not yet available"
        )
    elif fault == "category":
        body = body.replace(b"Distributed, Parallel, and Cluster Computing", b"Machine Learning")
    elif fault == "missing_item":
        body = body[: body.index(b"<dt>")] + b"</dl></html>"
    elif fault == "wrong_subject":
        body = body.replace(b"Subject (cs.DC)", b"Subject (cs.LG)")
    with pytest.raises(ValueError):
        parse_daily_list(body, DAY, 1, category="cs.DC")


def test_padded_date_collects_new_and_cross_not_replacements_and_replays(tmp_path):
    rows = (
        item("2612.00001"),
        item("2612.00002", section="cross"),
        item("2611.00003", section="replacement"),
    )
    called = []

    def handler(request):
        called.append(request.url.path)
        if request.url.path == "/catchup/cs.DC/2026-12-02":
            return httpx.Response(200, content=official_date_page(PADDED, rows=rows))
        row = next(
            row for row in rows[:2] if request.url.path == "/abs/" + row["identifier"] + "v1"
        )
        return httpx.Response(200, content=abstract(row))

    staging, archive = tmp_path / "staging", tmp_path / "archive"
    bundle = collect(staging, handler, day=DAY, now=CAPTURED)
    assert bundle.status == "complete" and not bundle.failures
    assert {r.metadata.identifier for r in bundle.records} == {"2612.00001", "2612.00002"}
    assert all(record.metadata.announcement_date == DAY for record in bundle.records)
    assert all(event.time_basis == "arxiv.catchup.announcement_date" for event in bundle.events)
    assert called == ["/catchup/cs.DC/2026-12-02", "/abs/2612.00001v1", "/abs/2612.00002v1"]
    save_collection(bundle, staging, archive)
    assert replay_collection(archive) == bundle


def test_unavailable_date_page_is_failure_never_an_empty_complete_collection(tmp_path):
    called = []

    def handler(request):
        called.append(request.url.path)
        return httpx.Response(
            200,
            text="<html><h1>Choose a catchup date</h1>"
            "<p>Announcements not yet available for Wed, 02 Dec 2026</p></html>",
        )

    bundle = collect(tmp_path, handler, day=DAY, now=CAPTURED)
    assert bundle.status == "failed" and bundle.records == []
    assert [failure.code for failure in bundle.failures] == ["invalid_arxiv_announcement_page"]
    assert called == ["/catchup/cs.DC/2026-12-02"]
