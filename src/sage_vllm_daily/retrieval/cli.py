"""Collection CLI options; the original analysis entry points remain available."""

import json
import sys
from datetime import date, datetime
from pathlib import Path

from sage_vllm_daily.devtools.export_contracts import export_contracts
from sage_vllm_daily.retrieval.contracts import Budget, GitHubSource, RetrievalRequest, Window
from sage_vllm_daily.retrieval.pipeline import run_collection
from sage_vllm_daily.retrieval.storage import replay_collection

COMMANDS = {"collect", "replay-collection", "export-workflow-contracts"}


def add_commands(commands):
    collect = commands.add_parser(
        "collect", help="Collect source evidence using SAGE without model calls"
    )
    window = collect.add_mutually_exclusive_group(required=True)
    window.add_argument("--date", type=date.fromisoformat)
    window.add_argument("--start", type=datetime.fromisoformat)
    window.add_argument("--config", type=Path)
    collect.add_argument("--end", type=datetime.fromisoformat)
    collect.add_argument("--timezone", choices=["UTC", "Asia/Shanghai"], default="Asia/Shanghai")
    collect.add_argument("--source", choices=["github"], default="github")
    collect.add_argument(
        "--repository", action="append", choices=["vllm-project/vllm", "vllm-project/vllm-ascend"]
    )
    for field, info in Budget.model_fields.items():
        collect.add_argument(
            "--" + field.replace("_", "-"), type=float if field == "max_elapsed_seconds" else int
        )
    collect.add_argument("--output", type=Path, default=Path("collections"))
    replay = commands.add_parser(
        "replay-collection", help="Verify archives and repeat normalization offline"
    )
    replay.add_argument("--input", type=Path, required=True)
    export = commands.add_parser(
        "export-workflow-contracts", help="Export operator JSON schemas and validated examples"
    )
    export.add_argument("--output", type=Path, required=True)


def collection_request(args):
    overrides = {
        key: getattr(args, key) for key in Budget.model_fields if getattr(args, key) is not None
    }
    if args.config:
        if args.end or args.repository or overrides:
            raise ValueError(
                "Configuration file cannot be combined with window, repository or budget overrides"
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
    return RetrievalRequest(
        window=window,
        sources=[GitHubSource(**({"repositories": args.repository} if args.repository else {}))],
        budget=Budget(**overrides),
    )


def run_command(args):
    try:
        if args.command == "export-workflow-contracts":
            export_contracts(args.output)
            print(f"Operator schemas and examples: {args.output.resolve()}")
            return 0
        if args.command == "replay-collection":
            bundle = replay_collection(args.input)
            print(
                f"Replayed {len(bundle.records)} records / {len(bundle.events)} events; collection status: {bundle.status}"
            )
            return 0 if bundle.status == "complete" else 2
        path = run_collection(collection_request(args), args.output)
        manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        print(
            f"Collection {manifest['status']}: {path}; {manifest['record_count']} records / {manifest['event_count']} events"
        )
        return 0 if manifest["status"] == "complete" else 2
    except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
        print(
            f"Collection command failed ({type(exc).__name__}); inspect local audit artifacts.",
            file=sys.stderr,
        )
        return 2
