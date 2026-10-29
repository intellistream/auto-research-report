"""Real SAGE arXiv collection without private model credentials."""

import argparse
import json
from datetime import date
from pathlib import Path

from sage_vllm_daily.collectors.arxiv_sage import run_sage_arxiv


def main() -> int:
    parser = argparse.ArgumentParser(description="SAGE-backed arXiv collection")
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--keyword", action="append")
    parser.add_argument("--category", action="append", default=[])
    parser.add_argument("--config", type=Path, help="JSON with keywords and categories")
    parser.add_argument("--output", type=Path, default=Path("data/arxiv-sage"))
    parser.add_argument("--page-size", type=int, default=100)
    parser.add_argument("--max-requests", type=int, default=30)
    parser.add_argument("--max-pages", type=int, default=30)
    parser.add_argument("--max-records", type=int, default=500)
    parser.add_argument("--max-raw-bytes", type=int, default=16_000_000)
    parser.add_argument("--max-elapsed-seconds", type=float, default=600)
    args = parser.parse_args()
    if args.config:
        if args.keyword or args.category:
            parser.error("--config cannot be combined with --keyword/--category")
        config = json.loads(args.config.read_text(encoding="utf-8"))
        if not isinstance(config, dict) or set(config) != {"keywords", "categories"}:
            parser.error("config must contain only keywords and categories")
        keywords = tuple(config["keywords"])
        categories = tuple(config["categories"])
    else:
        keywords = tuple(args.keyword or ())
        categories = tuple(args.category)
    if not keywords:
        parser.error("at least one keyword is required")
    path, receipt = run_sage_arxiv(
        args.date,
        keywords,
        categories,
        args.output,
        page_size=args.page_size,
        max_requests=args.max_requests,
        max_pages=args.max_pages,
        max_records=args.max_records,
        max_raw_bytes=args.max_raw_bytes,
        max_elapsed_seconds=args.max_elapsed_seconds,
    )
    print("SAGE receipt:", receipt)
    print("Archive:", path)
    return 0 if receipt["status"] == "verified" else 2


if __name__ == "__main__":
    raise SystemExit(main())
