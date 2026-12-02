"""Collection CLI options; the original analysis entry points remain available."""

import json
import sys
from datetime import date, datetime
from pathlib import Path

from sage_vllm_daily.devtools.export_contracts import export_contracts
from sage_vllm_daily.retrieval.arxiv_mapping import keyword_expression
from sage_vllm_daily.retrieval.arxiv_topics import INFERENCE_CATEGORIES, INFERENCE_QUERIES
from sage_vllm_daily.retrieval.contracts import (
    ArxivSource,
    Budget,
    GitHubSource,
    RetrievalRequest,
    Window,
)
from sage_vllm_daily.retrieval.pipeline import run_collection
from sage_vllm_daily.retrieval.storage import replay_collection

COMMANDS = {"collect", "replay-collection", "export-workflow-contracts"}
SOURCE_TYPES = ("github", "arxiv")


def add_commands(commands):
    collect = commands.add_parser(
        "collect",
        help=(
            "Collect source evidence without model calls; GitHub discovery covers only "
            "pull requests merged inside the window"
        ),
    )
    window = collect.add_mutually_exclusive_group(required=True)
    window.add_argument("--date", type=date.fromisoformat)
    window.add_argument("--start", type=datetime.fromisoformat)
    window.add_argument("--config", type=Path)
    window.add_argument(
        "--resume-collection",
        type=Path,
        help="Recover the original failed announcement source, keeping GitHub selection fixed",
    )
    collect.add_argument("--end", type=datetime.fromisoformat)
    collect.add_argument("--timezone", choices=["UTC", "Asia/Shanghai"], default="Asia/Shanghai")
    collect.add_argument("--source", action="append", choices=list(SOURCE_TYPES))
    collect.add_argument(
        "--repository", action="append", choices=["vllm-project/vllm", "vllm-project/vllm-ascend"]
    )
    collect.add_argument(
        "--archive-pull-files",
        action="store_true",
        help="Archive per-file GitHub patch fragments for version-bound analysis",
    )
    collect.add_argument("--keyword", action="append", help='Phrase; encoded as all:"..."')
    collect.add_argument("--query", action="append", help="Raw arXiv API expression")
    collect.add_argument(
        "--arxiv-inference", action="store_true", help="Collect daily inference-performance papers"
    )
    collect.add_argument("--category", action="append", help="arXiv category, repeatable")
    collect.add_argument(
        "--performance-candidates",
        type=int,
        help="Opt-in title/label preselection limit before GitHub detail retrieval",
    )
    collect.add_argument("--page-size", type=int, default=100)
    collect.add_argument("--cache-dir", type=Path, help="Persistent arXiv response cache")
    collect.add_argument("--cache-ttl", type=float, default=3600.0)
    collect.add_argument(
        "--offline-cache",
        action="store_true",
        help="Read cached arXiv pages only; a miss fails the source",
    )
    for field, info in Budget.model_fields.items():
        collect.add_argument(
            "--" + field.replace("_", "-"), type=float if field == "max_elapsed_seconds" else int
        )
    collect.add_argument("--output", type=Path, default=Path("collections"))
    replay = commands.add_parser(
        "replay-collection", help="Verify archives and rebuild normalization offline"
    )
    replay.add_argument("--input", type=Path, required=True)
    export = commands.add_parser(
        "export-workflow-contracts", help="Export operator JSON schemas and validated examples"
    )
    export.add_argument("--output", type=Path, required=True)


def arxiv_source_from_options(keywords, queries, categories, *, inference=False):
    if inference:
        if keywords or queries:
            raise ValueError("--arxiv-inference cannot be combined with --keyword or --query")
        return ArxivSource(
            date_basis="announcement",
            queries=list(INFERENCE_QUERIES),
            categories=list(categories or INFERENCE_CATEGORIES),
        )
    if keywords and queries:
        raise ValueError("--keyword and --query are different interfaces; use one of them")
    if keywords:
        expressions = [keyword_expression(keyword) for keyword in keywords]
    elif queries:
        expressions = [query.strip() for query in queries if query.strip()]
    else:
        raise ValueError("arXiv collection requires --keyword, --query or a --config file")
    return ArxivSource(
        queries=expressions,
        categories=list(categories or []),
    )


def collection_request(args):
    overrides = {
        key: getattr(args, key) for key in Budget.model_fields if getattr(args, key) is not None
    }
    performance = getattr(args, "performance_candidates", None)
    inference = getattr(args, "arxiv_inference", False)
    requested = args.source or (["arxiv"] if inference else ["github"])
    if inference and "arxiv" not in requested:
        raise ValueError("--arxiv-inference requires an arXiv source")
    if performance is not None and (performance < 1 or "github" not in requested):
        raise ValueError("--performance-candidates requires GitHub and a positive limit")
    if args.config:
        if (
            args.end
            or performance is not None
            or args.repository
            or getattr(args, "archive_pull_files", False)
            or overrides
            or args.source
            or args.keyword
            or args.query
            or inference
            or args.category
        ):
            raise ValueError(
                "Configuration file cannot be combined with window, source, query or budget overrides"
            )
        return RetrievalRequest.model_validate_json(args.config.read_text(encoding="utf-8"))
    if args.start:
        if not args.end:
            raise ValueError("--start requires --end")
        window = Window(start=args.start, end_exclusive=args.end, timezone=args.timezone)
    else:
        if args.end:
            raise ValueError("--end requires --start")
        window = Window.for_day(args.date, args.timezone)
    if len(set(requested)) != len(requested):
        raise ValueError("Each source type may be requested once")
    sources = []
    for source_type in requested:
        if source_type == "github":
            sources.append(
                GitHubSource(
                    **({"repositories": args.repository} if args.repository else {}),
                    archive_pull_files=getattr(args, "archive_pull_files", False),
                    versioned_patch_evidence=getattr(args, "archive_pull_files", False),
                    **(
                        {"candidate_policy": "performance-v1", "candidate_limit": performance}
                        if performance
                        else {}
                    ),
                )
            )
        else:
            sources.append(
                arxiv_source_from_options(
                    args.keyword, args.query, args.category, inference=inference
                )
            )
    if performance:
        overrides = {
            "max_requests": 2000,
            "max_pages": 800,
            "max_query_splits": 128,
            "max_elapsed_seconds": 1800,
            **overrides,
        }
    return RetrievalRequest(window=window, sources=sources, budget=Budget(**overrides))


def run_command(args):
    try:
        if args.command == "export-workflow-contracts":
            export_contracts(args.output)
            print(f"Operator schemas and examples: {args.output.resolve()}")
            return 0
        if args.command == "replay-collection":
            bundle = replay_collection(args.input)
            outcomes = ", ".join(
                f"{outcome.source_type}={outcome.status}" for outcome in bundle.source_outcomes
            )
            print(
                f"Replayed and verified {len(bundle.records)} records / "
                f"{len(bundle.events)} events; collection status: {bundle.status}"
                + (f" ({outcomes})" if outcomes else "")
            )
            return 0 if bundle.status == "complete" else 2
        if args.resume_collection:
            if (
                args.end
                or args.source
                or args.repository
                or args.archive_pull_files
                or args.keyword
                or args.query
                or args.arxiv_inference
                or args.category
                or args.performance_candidates is not None
                or args.cache_dir is not None
                or args.cache_ttl != 3600.0
                or args.offline_cache
                or args.page_size != 100
                or any(getattr(args, key) is not None for key in Budget.model_fields)
            ):
                raise ValueError("Collection recovery cannot override the original request")
            from sage_vllm_daily.retrieval.recovery import recover_collection

            path = recover_collection(args.resume_collection, args.output)
        else:
            request = collection_request(args)
            if not 1 <= args.page_size <= 2000:
                raise ValueError("--page-size must be between 1 and 2000")
            cache_dir = args.cache_dir
            if cache_dir is None and any(
                source.source_type == "arxiv" for source in request.sources
            ):
                cache_dir = args.output / ".cache" / "arxiv"
            path = run_collection(
                request,
                args.output,
                cache_dir=cache_dir,
                cache_ttl_seconds=args.cache_ttl,
                offline=args.offline_cache,
                page_size=args.page_size,
            )
        manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        from sage_vllm_daily.retrieval.contracts import CollectionBundle
        from sage_vllm_daily.retrieval.status import collection_status_text

        bundle = CollectionBundle.model_validate_json((path / "collection.json").read_bytes())
        print(collection_status_text(bundle))
        print(
            f"Collection {manifest['status']}: {path}; "
            f"{manifest['record_count']} records / {manifest['event_count']} events"
        )
        return 0 if manifest["status"] == "complete" else 2
    except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
        print(
            f"Collection command failed ({type(exc).__name__}); inspect local audit artifacts.",
            file=sys.stderr,
        )
        return 2
