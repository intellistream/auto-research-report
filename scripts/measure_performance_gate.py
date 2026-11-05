"""Measure the performance gate on the frozen candidate day; offline, no network.

The fixture is a real GitHub search result slice (one page per qualifier for
2026-11-03 on vllm-project/vllm), so the numbers below describe actual candidate
traffic rather than a synthetic mix. Both runs use the same bytes, the same adapter
and the same budget; only ``GitHubSource.performance_profile`` changes.

    python scripts/measure_performance_gate.py
    python scripts/measure_performance_gate.py --limit 60   # quicker slice

What it can and cannot tell you:

* it measures requests, pages, records and which candidates were deep-retrieved;
* it does not measure whether an analysis would have been good, and it does not claim
  that a skipped pull request is unimportant — only that its title declares a scope
  that changes no runtime behaviour (see the printed reasons).
"""

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sage_vllm_daily.retrieval.contracts import (  # noqa: E402
    Budget,
    GitHubSource,
    RetrievalRequest,
    Window,
)
from sage_vllm_daily.retrieval.github import collect_github  # noqa: E402
from sage_vllm_daily.retrieval.relevance import classify  # noqa: E402

FIXTURES = {
    "vllm": ("vllm-project/vllm", "candidates-20261103.json"),
    "ascend": ("vllm-project/vllm-ascend", "candidates-20261103-ascend.json"),
}
STRICT_BUDGET = Budget(max_requests=20000, max_pages=20000, max_records=5000)


def load(limit=None, repo="vllm"):
    name, filename = FIXTURES[repo]
    fixture = json.loads((ROOT / "tests/fixtures/github" / filename).read_text(encoding="utf-8"))
    rows = fixture["items"]
    return (rows[:limit] if limit else rows), fixture["provenance"], name


def run(rows, mode, tmp, repo):
    by_number = {row["number"]: row for row in rows}
    seen = {"detail": 0}

    def handler(req):
        path = req.url.path
        if path == "/search/issues":
            return httpx.Response(
                200,
                json={"total_count": len(rows), "incomplete_results": False, "items": rows},
            )
        if path.startswith("/repos/") and "/pulls/" in path:
            tail = path.rsplit("/", 1)[-1]
            if tail.isdigit():
                seen["detail"] += 1
                row = by_number[int(tail)]
                return httpx.Response(
                    200,
                    json={
                        "number": row["number"],
                        "node_id": f"PR_{row['number']}",
                        "title": row["title"],
                        "body": row["body"],
                        "html_url": row["html_url"],
                        "user": {"login": "dev"},
                        "draft": row["draft"],
                        "state": "closed",
                        "merged_at": row["merged_at"],
                        "closed_at": row["closed_at"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                        "labels": [{"name": name} for name in row["labels"]],
                        "head": {"sha": "a" * 40},
                        "base": {"sha": "b" * 40},
                    },
                )
        return httpx.Response(200, json=[])

    request = RetrievalRequest(
        window=Window.for_day(date(2026, 11, 3)),
        sources=[GitHubSource(repositories=[repo], performance_profile=mode)],
        budget=STRICT_BUDGET,
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bundle = collect_github(
            request,
            tmp / mode,
            client=client,
            now=lambda: datetime(2026, 11, 5, tzinfo=timezone.utc),
            sleep=lambda _: None,
        )
    counts = {}
    for discovery in bundle.discoveries:
        counts[discovery.resolution] = counts.get(discovery.resolution, 0) + 1
    return bundle, counts, seen["detail"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--root", type=Path, default=Path("/tmp/perf-gate"))
    parser.add_argument(
        "--repo",
        choices=sorted(FIXTURES),
        default="vllm",
        help="which frozen day to measure: vllm (306 candidates) or ascend (232)",
    )
    args = parser.parse_args()

    rows, provenance, repo = load(args.limit, args.repo)
    import shutil

    shutil.rmtree(args.root, ignore_errors=True)
    args.root.mkdir(parents=True)

    verdicts = {"relevant": 0, "uncertain": 0, "irrelevant": 0}
    for row in rows:
        verdicts[classify(row).verdict] += 1

    print(f"fixture: {provenance['repository']} {provenance['day']} ({provenance['source']})")
    if provenance.get("note"):
        print(f"  note: {provenance['note']}")
    print(f"candidates: {len(rows)}  verdicts: {verdicts}")
    bundles = {}
    for mode in ("off", "performance"):
        bundle, counts, details = run(rows, mode, args.root, repo)
        bundles[mode] = bundle
        print(
            f"  {mode:<12} records={len(bundle.records):4} detail_requests={details:5} "
            f"requests={bundle.statistics['requests']:5} pages={bundle.statistics['pages_reserved']:5} "
            f"events={len(bundle.events):5} resolutions={dict(sorted(counts.items()))}"
        )

    wide, gated = bundles["off"], bundles["performance"]
    wide_records = {event.record_id for event in wide.events}
    gated_records = {event.record_id for event in gated.events}
    dropped = wide_records - gated_records
    print(
        f"\nevents: {len(wide.events)} -> {len(gated.events)}; "
        f"pull requests losing every event: {len(dropped)} of {len(wide_records)}"
    )
    print("  a skip changes the day's corpus, not just the fetch plan: those records")
    print("  are listed below and every one of them is an out-of-scope declaration.")

    print("\nskipped candidates and why:")
    for row in rows:
        result = classify(row)
        if result.skip:
            print(f"  {row['number']:>6}  {result.reasons[0]:<28} {row['title'][:88]}")


if __name__ == "__main__":
    main()
