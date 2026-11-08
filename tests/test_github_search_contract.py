"""The GitHub search contract, checked twice: offline on the emitted string, live on the API.

The offline half can only prove that the collector sends the string we intended. It cannot
prove GitHub interprets that string as a date filter — and it did not, for the two-qualifier
form this project used to send. The live half is therefore part of the contract, not a
nice-to-have: it asks the real Search API whether the range bounds the result set and
whether the endpoints are inclusive, and it fails if either answer changes.

Run it with a token and an explicit opt-in:

    GITHUB_SEARCH_LIVE=1 GITHUB_TOKEN=... python -m pytest tests/test_github_search_contract.py

It is skipped otherwise, so CI never depends on network state — but the numbers it prints
are the numbers quoted in docs/contracts/collection.md.
"""

import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from sage_vllm_daily.retrieval.search_query import build_query, search_end

# 2026-11-03 in Asia/Shanghai, the window the review measured against.
START = datetime(2026, 11, 2, 16, 0, 0, tzinfo=timezone.utc)
END = datetime(2026, 11, 3, 16, 0, 0, tzinfo=timezone.utc)
REPOSITORIES = ("vllm-project/vllm", "vllm-project/vllm-ascend")


def test_the_window_is_one_inclusive_range_that_stops_one_second_early():
    for repository in REPOSITORIES:
        query = build_query(repository, "merged", START, END, exclusive=True)
        assert query == (
            f"repo:{repository} is:pr merged:2026-11-02T16:00:00Z..2026-11-03T15:59:59Z"
        )
        # A second `merged:` qualifier cancels the first instead of intersecting it.
        assert query.count("merged:") == 1
        assert ">=" not in query and "merged:<" not in query


def test_the_activity_sweep_keeps_its_inclusive_end():
    query = build_query(REPOSITORIES[0], "created", START, END, exclusive=False)
    assert query.endswith("created:2026-11-02T16:00:00Z..2026-11-03T16:00:00Z")


def test_search_end_is_the_identity_only_for_the_inclusive_form():
    assert search_end(END, exclusive=False) == END
    assert END - search_end(END, exclusive=True) == timedelta(seconds=1)


def _live():
    if os.environ.get("GITHUB_SEARCH_LIVE") != "1":
        pytest.skip("live GitHub search contract: set GITHUB_SEARCH_LIVE=1 to run")
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        pytest.skip("live GitHub search contract needs GITHUB_TOKEN")
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}


@pytest.mark.live
def test_live_single_range_bounds_the_result_set_and_two_qualifiers_do_not():
    headers = _live()
    with httpx.Client(base_url="https://api.github.com", headers=headers, timeout=30) as client:

        def count(query):
            response = client.get("/search/issues", params={"q": query, "per_page": 1})
            response.raise_for_status()
            return response.json()["total_count"]

        for repository in REPOSITORIES:
            ranged = count(build_query(repository, "merged", START, END, exclusive=True))
            doubled = count(
                f"repo:{repository} is:pr is:merged "
                "merged:>=2026-11-02T16:00:00Z merged:<2026-11-03T16:00:00Z"
            )
            total_merged = count(f"repo:{repository} is:pr is:merged")
            print(f"{repository}: one range={ranged} two qualifiers={doubled} all={total_merged}")
            assert ranged < total_merged, "a one-day window cannot be the whole merged history"
            assert doubled > ranged, "two merged: qualifiers must not narrow the result set"


@pytest.mark.live
def test_live_range_endpoints_are_inclusive_so_one_second_comes_off():
    headers = _live()
    repository = REPOSITORIES[0]
    with httpx.Client(base_url="https://api.github.com", headers=headers, timeout=30) as client:

        def items(start, end):
            query = f"repo:{repository} is:pr merged:{start}..{end}"
            response = client.get("/search/issues", params={"q": query, "per_page": 100})
            response.raise_for_status()
            return [item["number"] for item in response.json()["items"]]

        # One real merge second, taken from the window itself so the test cannot go stale
        # with the repository: the newest merge inside [START, END).
        sample = items(
            START.strftime("%Y-%m-%dT%H:%M:%SZ"),
            search_end(END, exclusive=True).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        assert sample, "the measured window should contain merges"
        number = sample[-1]
        detail = client.get(f"/repos/{repository}/pulls/{number}")
        detail.raise_for_status()
        merged = detail.json()["merged_at"]
        assert merged is not None
        second = datetime.strptime(merged, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)

        stamp = second.strftime("%Y-%m-%dT%H:%M:%SZ")
        one_after = (second + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        print(f"{repository}#{number} merged at {stamp}")
        # A single-instant range matches its own instant, so both endpoints are inclusive;
        # the half-open translation (subtract one second from the end) is then arithmetic,
        # and is asserted offline in the first test above.
        assert number in items(stamp, stamp)
        assert number not in items(one_after, one_after)
