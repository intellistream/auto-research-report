"""CLI wiring for the report-only entry; production upstream is a separate handoff."""

import json
import sys
from dataclasses import replace
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from sage_vllm_daily.agents.harness import LLMClient, RoleConfig
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.daily_report.generation import ModelGenerator, ReplayGenerator
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report


def add_command(commands):
    parser = commands.add_parser(
        "assemble-report", help="Group delivered Cards and assemble the eleven-chapter daily report"
    )
    parser.add_argument(
        "--date", type=date.fromisoformat, help="Required for production cards.jsonl"
    )
    parser.add_argument(
        "--synthetic", action="store_true", help="Explicitly label synthetic production cards"
    )
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--source-collection", type=Path, help="Verified source collection for reader prose")
    parser.add_argument(
        "--select-report-body",
        action="store_true",
        help="Select independent contributions for today's report body",
    )
    parser.add_argument(
        "--body-history", type=Path, help="Prior-report JSON index for body selection"
    )
    parser.add_argument(
        "--writing-audit",
        type=Path,
        help="Writer receipts; defaults to adjacent writing-audit.json",
    )
    parser.add_argument(
        "--allow-legacy-analysis",
        action="store_true",
        help="Explicit legacy compatibility; no production writing assurance",
    )
    parser.add_argument(
        "--analysis-failures", type=Path, help="Initial failure audit JSON from the source run"
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="A new output directory; never overwrite"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--responses", type=Path, help="Frozen offline response fixture bound to the input hash"
    )
    mode.add_argument(
        "--model",
        action="store_true",
        help="Edit verified entries and generate chapter groups, introductions, and daily summary",
    )
    parser.add_argument(
        "--model-proxy",
        help="Explicit HTTP(S) model proxy; overrides SAGE_DAILY_MODEL_PROXY",
    )
    parser.add_argument(
        "--font-file",
        action="append",
        type=Path,
        help="CJK font file for the fixed diagram; repeat to load multiple fonts",
    )
    parser.add_argument("--backend", choices=["longcat"])


def run_command(args):
    try:
        if args.responses:
            generator = ReplayGenerator(json.loads(args.responses.read_text(encoding="utf-8-sig")))
            result = run_daily_report(
                args.input,
                args.output,
                generator,
                font_files=args.font_file,
                day=args.date,
                synthetic=args.synthetic,
                writing_audit=json.loads(args.writing_audit.read_text("utf-8-sig"))
                if args.writing_audit
                else None,
                allow_legacy_analysis=args.allow_legacy_analysis,
                select_report_body=args.select_report_body,
                body_history_path=args.body_history,
                source_collection_path=args.source_collection,
                analysis_failures=json.loads(args.analysis_failures.read_text(encoding="utf-8-sig"))
                if args.analysis_failures
                else None,
            )
        else:
            try:
                config = replace(ModelConfig.for_report(args.backend), max_tokens=8192)
            except ValueError as error:
                print(str(error), file=sys.stderr)
                return 2
            if args.model_proxy:
                proxy = urlsplit(args.model_proxy)
                if (
                    proxy.scheme not in {"http", "https"}
                    or not proxy.hostname
                    or proxy.username
                    or proxy.password
                    or proxy.query
                    or proxy.fragment
                ):
                    raise ValueError("invalid proxy URL")
            # One owned transport; same existing credential protection and safe trace.
            with httpx.Client(
                trust_env=False,
                follow_redirects=False,
                timeout=config.timeout_seconds,
                proxy=args.model_proxy or config.proxy,
            ) as transport:
                with LLMClient(
                    config, client=transport, roles={"research": RoleConfig(temperature=0)}
                ) as client:
                    result = run_daily_report(
                        args.input,
                        args.output,
                        ModelGenerator(client),
                        font_files=args.font_file,
                        day=args.date,
                        synthetic=args.synthetic,
                        writing_audit=json.loads(args.writing_audit.read_text("utf-8-sig"))
                        if args.writing_audit
                        else None,
                        allow_legacy_analysis=args.allow_legacy_analysis,
                        select_report_body=args.select_report_body,
                        body_history_path=args.body_history,
                        source_collection_path=args.source_collection,
                        analysis_failures=json.loads(
                            args.analysis_failures.read_text(encoding="utf-8-sig")
                        )
                        if args.analysis_failures
                        else None,
                    )
    except DailyReportFailed as error:
        print(str(error), file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(
            f"Daily report configuration/input failed ({type(error).__name__}); no completed run.",
            file=sys.stderr,
        )
        return 2
    status = json.loads((result / "manifest.json").read_text(encoding="utf-8"))["status"]
    if status == "no_cards":
        print(f"No eligible cards; coverage and pending diagnostics: {result}")
        return 0
    print(f"Program checks completed: {result / 'report.md'}; semantic quality was not assessed.")
    return 0
