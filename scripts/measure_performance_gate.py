"""Measure the performance gate on a frozen candidate day.

**Everything printed here is simulated.** The fixture under `tests/fixtures/github/`
holds what four real date-qualified searches returned for one day; `tests/github_day.py`
serves those bytes through `httpx.MockTransport`. No request leaves the machine, so
these are request *counts the adapter would make*, not a measured wall-clock or a
network bill. A live number has to come from a live `collect` run, and this script does
not claim one.

Both runs use the same rows, the same adapter, the same budget and the same window; only
`GitHubSource.performance_profile` changes.

    python scripts/measure_performance_gate.py --repo vllm
    python scripts/measure_performance_gate.py --repo ascend --per-page 25

What it can and cannot tell you:

* it measures requests, pages, records, events and which candidates were retrieved;
* it does not measure whether an analysis would have been good, and it does not claim
  that a skipped pull request is unimportant — only that its title declares a scope
  that changes no runtime behaviour (the reason is printed for each one);
* the fixture holds at most one page per qualifier, so pagination is exercised by
  lowering `--per-page`, not by replaying a query that really had more results.
"""

import argparse
import json
import shutil
import sys
from datetime import date, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from github_day import FrozenDay  # noqa: E402

from sage_vllm_daily.retrieval.contracts import (  # noqa: E402
    Budget,
    GitHubSource,
    RetrievalRequest,
    Window,
)
from sage_vllm_daily.retrieval.github import collect_github  # noqa: E402
from sage_vllm_daily.retrieval.relevance import RULE_VERSION, classify  # noqa: E402

FIXTURES = {
    "vllm": ("vllm-project/vllm", "candidates-20261103.json"),
    "ascend": ("vllm-project/vllm-ascend", "candidates-20261103-ascend.json"),
}
BUDGET = Budget(max_requests=20000, max_pages=20000, max_records=5000)


def load(repo):
    _, filename = FIXTURES[repo]
    return json.loads((ROOT / "tests/fixtures/github" / filename).read_text(encoding="utf-8"))


def run(payload, mode, tmp, repository, per_page):
    day = FrozenDay(payload, per_page=per_page)
    captured = datetime.fromisoformat(
        payload["provenance"].get("fetched_at", "2026-11-05T00:00:00Z").replace("Z", "+00:00")
    )
    request = RetrievalRequest(
        window=Window.for_day(date(2026, 11, 3)),
        sources=[GitHubSource(repositories=[repository], performance_profile=mode)],
        budget=BUDGET,
    )
    with httpx.Client(transport=httpx.MockTransport(day)) as client:
        bundle = collect_github(
            request,
            tmp / mode,
            client=client,
            now=lambda: captured,
            sleep=lambda _: None,
        )
    return bundle, day


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", choices=sorted(FIXTURES), default="vllm")
    parser.add_argument("--per-page", type=int, default=100)
    parser.add_argument("--root", type=Path, default=Path("/tmp/perf-gate"))
    args = parser.parse_args()

    payload = load(args.repo)
    repository, _ = FIXTURES[args.repo]
    shutil.rmtree(args.root, ignore_errors=True)
    args.root.mkdir(parents=True)

    rows = payload["items"]
    verdicts = {"relevant": 0, "uncertain": 0, "irrelevant": 0}
    for row in rows:
        verdicts[classify(row).verdict] += 1

    print("SIMULATED: archived bytes served over MockTransport; zero network requests.")
    print(f"fixture: {payload['provenance']['repository']} {payload['provenance']['day']}")
    print(f"  note: {payload['provenance'].get('note', '')}")
    print(f"  per_page={args.per_page}  rule={RULE_VERSION}")
    print(f"candidates: {len(rows)}  verdicts: {verdicts}")
    print(
        "  captured per qualifier: "
        + ", ".join(f"{q}={len(v)}" for q, v in sorted(payload.get("queries", {}).items()))
    )

    bundles = {}
    for mode in ("off", "performance"):
        bundle, day = run(payload, mode, args.root, repository, args.per_page)
        bundles[mode] = bundle
        counts = {}
        for discovery in bundle.discoveries:
            counts[discovery.resolution] = counts.get(discovery.resolution, 0) + 1
        print(
            f"  {mode:<12} records={len(bundle.records):4} "
            f"search_requests={day.calls['search']:3} pull_requests={day.calls['pull']:4} "
            f"list_requests={day.calls['list']:4} simulated_total={sum(day.calls.values()):5} "
            f"pages_reserved={bundle.statistics['pages_reserved']:5} "
            f"events={len(bundle.events):4} resolutions={dict(sorted(counts.items()))}"
        )
        if bundle.failures:
            print(f"               failures: {sorted({f.code for f in bundle.failures})}")

    wide, gated = bundles["off"], bundles["performance"]
    wide_records = {event.record_id for event in wide.events}
    gated_records = {event.record_id for event in gated.events}
    dropped = wide_records - gated_records
    print(
        f"\nevents: {len(wide.events)} -> {len(gated.events)}; "
        f"pull requests losing every event: {len(dropped)} of {len(wide_records)}"
    )
    print(
        "  a skip changes the day's corpus, not just the fetch plan; every lost record is "
        "an out-of-scope declaration, listed below."
    )

    print(f"\nskipped candidates ({RULE_VERSION}):")
    for row in rows:
        result = classify(row)
        if result.skip:
            print(f"  {row['number']:>6}  {result.reasons[0]:<28} {row['title'][:84]}")

    print("\nnot measured here: live request counts, wall clock, rate-limit behaviour,")
    print("downstream report quality, and the `updated` sweep, which this gate cannot pre-filter.")


if __name__ == "__main__":
    main()
