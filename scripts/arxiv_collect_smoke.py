"""Manual arXiv collection run; no private SAGE API required."""

import argparse
from datetime import date, datetime, timezone
from pathlib import Path

from sage_vllm_daily.collectors.arxiv_collect import collect_arxiv


def main() -> int:
    p = argparse.ArgumentParser(description="Small bounded arXiv collection smoke test")
    p.add_argument("--date", type=date.fromisoformat, required=True)
    p.add_argument("--keyword", action="append", required=True)
    p.add_argument("--category", action="append", default=[])
    p.add_argument("--page-size", type=int, default=10)
    p.add_argument("--max-requests", type=int, default=6)
    p.add_argument("--max-pages", type=int, default=6)
    p.add_argument("--max-records", type=int, default=50)
    p.add_argument("--output-root", type=Path, default=Path("data/arxiv-collections"))
    args = p.parse_args()
    output = args.output_root / f"{args.date}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}"
    manifest = collect_arxiv(
        args.date,
        tuple(args.keyword),
        tuple(args.category),
        output,
        page_size=args.page_size,
        max_requests=args.max_requests,
        max_pages=args.max_pages,
        max_records=args.max_records,
    )
    print("Collection status:", manifest["status"])
    print("Unique papers:", manifest["records"])
    print("Requests:", len(manifest["attempts"]))
    print("Output:", output)
    print("Errors:", manifest["errors"])
    return 0 if manifest["status"] == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
