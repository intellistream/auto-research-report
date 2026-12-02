"""CLI wiring for the report-only entry; production upstream is a separate handoff."""

import json
import sys
from contextlib import ExitStack
from dataclasses import replace
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from sage_vllm_daily.config import REPORT_BACKENDS, ModelConfig, personal_api_key
from sage_vllm_daily.daily_report.generation import ReplayGenerator
from sage_vllm_daily.daily_report.model_setup import MODEL_POLICIES, report_generator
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
    parser.add_argument(
        "--source-collection", type=Path, help="Verified source collection for reader prose"
    )
    parser.add_argument(
        "--reader-checkpoint",
        type=Path,
        help="Reuse source-matched reader drafts and verified receipts from an earlier run",
    )
    parser.add_argument(
        "--select-report-body",
        action="store_true",
        help="Select independent contributions for today's report body",
    )
    parser.add_argument(
        "--body-history", type=Path, help="Prior-report JSON index for body selection"
    )
    parser.add_argument(
        "--compact-report", action="store_true", help="Compatibility alias for --verify-reader"
    )
    parser.add_argument(
        "--verify-reader",
        action="store_true",
        help="Independently check the displayed prose against its archived sources",
    )
    parser.add_argument(
        "--direct-reader-writing",
        action="store_true",
        help="Write from the source archive with independent reader checks; PRs also require their original merged inventory",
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
    parser.add_argument("--backend", choices=REPORT_BACKENDS)
    parser.add_argument(
        "--model-policy",
        choices=MODEL_POLICIES,
        default="flash-kimi",
        help="Go: Flash for routine work, Kimi for up to three priority entries and synthesis",
    )
    parser.add_argument(
        "--model-state-dir",
        type=Path,
        help="Shared per-day model budget and exact Kimi response cache across retries",
    )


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
                direct_reader_writing=args.direct_reader_writing,
                select_report_body=args.select_report_body,
                verify_reader=args.verify_reader,
                compact_report=args.compact_report,
                body_history_path=args.body_history,
                source_collection_path=args.source_collection,
                reader_checkpoint=args.reader_checkpoint,
                analysis_failures=json.loads(args.analysis_failures.read_text(encoding="utf-8-sig"))
                if args.analysis_failures
                else None,
            )
        else:
            try:
                config = replace(ModelConfig.for_report(args.backend), max_tokens=8192)
                api_key = personal_api_key(config)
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
            config = replace(config, proxy=args.model_proxy or config.proxy)
            with ExitStack() as stack:
                generator = report_generator(
                    stack,
                    config,
                    policy=args.model_policy,
                    api_key=api_key,
                    state_dir=args.model_state_dir,
                )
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
                    direct_reader_writing=args.direct_reader_writing,
                    select_report_body=args.select_report_body,
                    verify_reader=args.verify_reader,
                    compact_report=args.compact_report,
                    body_history_path=args.body_history,
                    source_collection_path=args.source_collection,
                    reader_checkpoint=args.reader_checkpoint,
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
    manifest = json.loads((result / "manifest.json").read_text(encoding="utf-8"))
    if manifest["status"] == "no_cards":
        print(f"No eligible cards; coverage and pending diagnostics: {result}")
        return 0
    if manifest["status"] == "partial_draft":
        print(f"Draft generated; see quality diagnostics: {result / 'manifest.json'}")
    else:
        print(f"Program checks completed: {result / 'report.md'}")
    if "reader_delivery" in manifest:
        counts = manifest["reader_delivery"]
        print(
            f"Reader verification: {counts['verified']} verified, "
            f"{counts['needs_revision']} need revision, {counts['unverified']} unverified."
        )
    else:
        print("Semantic quality was not assessed.")
    return 0
