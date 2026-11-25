"""Both communities, one archived day: discovery → admission → archive → replay.

The fixtures under `tests/fixtures/github/` are the real Search API pages captured for
2026-11-03, per repository and per qualifier. Serving them through `FrozenDay` drives the
real collector offline, so this test answers one question with captured bytes rather than
with invented ones:

    given the merges the search index reported for that day, does the merged scope admit
    exactly the pull requests whose detail merged_at falls inside the report window?

For `vllm-project/vllm` the answer is 69 of 100, because the capture used the UTC calendar
day while the report window is the Asia/Shanghai day — 31 merges belong to the previous
report day and must not appear. `vllm-ascend`'s capture was already the Shanghai day, so
all 53 are admitted. Those two different ratios are what makes this worth asserting: a
date filter that silently did nothing would admit 100 and 53.
"""

import json
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest
from github_day import FrozenDay

from sage_vllm_daily.retrieval.contracts import Budget, GitHubSource, RetrievalRequest, Window
from sage_vllm_daily.retrieval.github import collect_github
from sage_vllm_daily.retrieval.storage import replay_collection, save_collection

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "github"
DAY = date(2026, 11, 3)
NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)
CASES = {
    "vllm-project/vllm": "candidates-20261103.json",
    "vllm-project/vllm-ascend": "candidates-20261103-ascend.json",
}


def _captured(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _merged_items(payload, window):
    """The captured merged candidates split by whether their detail fits the window."""
    by_number = {int(row["number"]): row for row in payload["items"]}
    inside, outside = set(), set()
    for number in payload["queries"]["merged"]:
        row = by_number[int(number)]
        merged = datetime.fromisoformat(row["merged_at"].replace("Z", "+00:00"))
        (inside if window.contains(merged.astimezone(timezone.utc)) else outside).add(int(number))
    return inside, outside


@pytest.mark.parametrize("repository", sorted(CASES))
def test_the_captured_day_admits_exactly_the_in_window_merges_and_replays(tmp_path, repository):
    payload = _captured(CASES[repository])
    window = Window.for_day(DAY)
    inside, outside = _merged_items(payload, window)

    day = FrozenDay(payload)
    request = RetrievalRequest(
        window=window,
        sources=[GitHubSource(repositories=[repository], discovery_scope="merged")],
        budget=Budget(max_requests=4000, max_pages=2000, max_records=2000),
    )
    staging = tmp_path / "staging"
    with httpx.Client(transport=httpx.MockTransport(day)) as client:
        bundle = collect_github(
            request, staging, client=client, now=lambda: NOW, sleep=lambda _: None
        )

    assert bundle.status == "complete", [f.code for f in bundle.failures[:5]]
    admitted = {record.metadata.pr_number for record in bundle.records}
    assert admitted == inside
    assert not (admitted & outside)
    # The exclusion is counted, not silently applied: the archive states how many search
    # candidates the authoritative timestamp removed.
    counted = any(
        f"{len(outside)} search candidates carried a merge time outside the window" in note
        for note in bundle.coverage_limitations
    )
    assert counted is bool(outside)

    # One search request: the merged scope must not fall back to the four-sweep plan.
    assert [query.qualifier for query in bundle.queries] == ["merged"]
    assert day.calls["search"] == 1

    saved = save_collection(bundle, staging, tmp_path / "saved")
    assert replay_collection(saved) == bundle


def test_the_two_captured_days_differ_in_how_much_the_window_removes():
    """The vLLM capture spans the UTC day, so its window removes 31 merges; the Ascend
    capture is already the Shanghai day and removes none. A no-op filter would show 0."""
    window = Window.for_day(DAY)
    removed = {}
    for repository, name in CASES.items():
        inside, outside = _merged_items(_captured(name), window)
        removed[repository] = len(outside)
    assert removed["vllm-project/vllm"] > 0
    assert removed["vllm-project/vllm-ascend"] == 0
    assert sum(removed.values()) == 31
