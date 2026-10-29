"""Argument handling for offline developer runs."""

import json
import runpy
import sys
from datetime import date
from pathlib import Path

from sage_vllm_daily.workflows.debug import run_node, run_stage


def add_debug_command(commands):
    parser = commands.add_parser(
        "debug", help="Offline production graph, stage, or checkout node example"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--stage", choices=["all", "search", "analysis", "review", "report"])
    mode.add_argument("--node", help="Operator name from examples/operators/run_examples.py")
    parser.add_argument("--input", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--annotations", type=Path)
    parser.add_argument("--no-review", action="store_true")


def run_debug_command(args):
    try:
        if args.node:
            if args.no_review:
                raise ValueError("Nodes do not accept --no-review")
            if args.input is not None:
                if args.output is None or args.date is None:
                    raise ValueError("Node input requires --output and --date")
                result = run_node(
                    args.node, args.input, args.output, args.date, annotations_path=args.annotations
                )
                print(f"Offline node result: {result}")
                return 0
            if any(value is not None for value in (args.output, args.date, args.annotations)):
                raise ValueError(
                    "Fixture node cases do not accept input/output/date/annotation flags"
                )
            script = Path(__file__).resolve().parents[3] / "examples/operators/run_examples.py"
            if not script.is_file():
                raise ValueError("Node cases require a repository checkout")
            cases = runpy.run_path(str(script))["CASES"]
            if args.node not in cases:
                raise ValueError("Unknown node")
            print(json.dumps(cases[args.node](), ensure_ascii=False, indent=2))
        else:
            if args.input is None or args.output is None or args.date is None:
                raise ValueError("Stage debugging requires --input, --output and --date")
            result = run_stage(
                args.stage,
                args.input,
                args.output,
                args.date,
                annotations_path=args.annotations,
                no_review=args.no_review,
            )
            print(f"Offline result: {result}")
        return 0
    except (ValueError, RuntimeError, OSError, KeyError, TypeError) as error:
        print(
            f"Offline debug failed ({type(error).__name__}); inspect input or failure checkpoint.",
            file=sys.stderr,
        )
        return 2
