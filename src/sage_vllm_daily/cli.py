import argparse
import sys
from datetime import date
from pathlib import Path

from pydantic import ValidationError

from sage_vllm_daily.analyzers.llm import AnalysisError
from sage_vllm_daily.config import REPORT_BACKENDS, ModelConfig
from sage_vllm_daily.daily_report.cli import add_command as add_report_command
from sage_vllm_daily.daily_report.cli import run_command as run_report_command
from sage_vllm_daily.devtools.debug_cli import add_debug_command, run_debug_command
from sage_vllm_daily.editorial.cli import add_editorial_command, run_editorial_command
from sage_vllm_daily.eval.runner import add_eval_command, run_eval_command
from sage_vllm_daily.evidence_io import read_evidence_cards
from sage_vllm_daily.operators.search.planning import INPUT_POLICIES
from sage_vllm_daily.orchestration.daily import run_pipeline
from sage_vllm_daily.orchestration.paper_screening import add_resolve_command, run_resolve_command
from sage_vllm_daily.retrieval.cli import (
    COMMANDS,
    add_commands,
    arxiv_source_from_options,
    run_command,
)
from sage_vllm_daily.retrieval.contracts import (
    Budget,
    GitHubSource,
    RetrievalRequest,
    Window,
)


def collection_request_for_run(args):
    """Build the collection request behind `run --collect`.

    The window comes from `--date`, so the command has one source of truth for the
    reporting day; everything else reuses the shared retrieval contracts and the
    default budget of `collect`.
    """
    performance = getattr(args, "performance_candidates", None)
    if performance is not None and getattr(args, "daily_report", False):
        raise ValueError(
            "--daily-report requires a complete merged inventory; omit --performance-candidates"
        )
    if performance is not None and (
        performance < 1 or not getattr(args, "collect", False) or not args.repository
    ):
        raise ValueError(
            "--performance-candidates requires --collect --repository and a positive limit"
        )
    query = getattr(args, "query", None)
    arxiv_inference = getattr(args, "arxiv_inference", False)
    if not getattr(args, "collect", False):
        if args.repository or args.keyword or query or args.category or arxiv_inference:
            raise ValueError("Source options require --collect")
        return None
    sources = []
    if args.repository:
        # Bind archived patch evidence to the version sent to initial analysis.
        sources.append(
            GitHubSource(
                repositories=list(args.repository),
                archive_pull_files=True,
                versioned_patch_evidence=True,
                discovery_scope="merged" if getattr(args, "daily_report", False) else "activity",
                **(
                    {"candidate_policy": "performance-v1", "candidate_limit": performance}
                    if performance
                    else {}
                ),
            )
        )
    if args.category and not (args.keyword or query or arxiv_inference):
        raise ValueError("--category requires --keyword, --query or --arxiv-inference")
    if args.keyword or query or arxiv_inference:
        sources.append(
            arxiv_source_from_options(args.keyword, query, args.category, inference=arxiv_inference)
        )
    if not sources:
        raise ValueError("--collect requires --repository, --keyword, --query or --arxiv-inference")
    return RetrievalRequest(
        window=Window.for_day(args.date),
        sources=sources,
        budget=(
            Budget(max_requests=2000, max_pages=800, max_query_splits=128, max_elapsed_seconds=1800)
            if performance
            else Budget(
                max_requests=6000,
                max_pages=5000,
                max_records=5000,
                max_raw_bytes=536870912,
                max_query_splits=256,
                max_elapsed_seconds=7200,
            )
            if args.repository and getattr(args, "search_scope", "all") == "daily-performance"
            else Budget()
        ),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate reviewable daily drafts with SAGE")
    commands = parser.add_subparsers(dest="command", required=True)
    add_commands(commands)
    add_report_command(commands)
    add_eval_command(commands)
    add_debug_command(commands)
    add_editorial_command(commands)
    add_resolve_command(commands)
    demo = commands.add_parser("demo", help="Run explicitly synthetic examples from a checkout")
    demo.add_argument("--examples", type=Path, default=Path("examples"))
    demo.add_argument("--analyzer", choices=["fixture", "llm"], default="fixture")
    live = commands.add_parser("run", help="Analyze a snapshot, a collection, or fresh collection")
    source = live.add_mutually_exclusive_group(required=True)
    source.add_argument("--input", type=Path, help="Standardized snapshot JSON")
    source.add_argument("--collection", type=Path, help="Verified 1.1 collection archive")
    source.add_argument(
        "--resume-collection",
        type=Path,
        help="Recover a sealed partial source archive without rerunning PR selection",
    )
    source.add_argument(
        "--collect",
        action="store_true",
        help=(
            "Collect this day's sources first, then analyze them in one command; GitHub "
            "discovery covers pull requests merged inside the reporting window"
        ),
    )
    live.add_argument(
        "--repository", action="append", choices=["vllm-project/vllm", "vllm-project/vllm-ascend"]
    )
    live.add_argument("--keyword", action="append", help='arXiv phrase; encoded as all:"..."')
    live.add_argument("--query", action="append", help="arXiv API query expression, repeatable")
    live.add_argument(
        "--arxiv-inference", action="store_true", help="Collect daily inference-performance papers"
    )
    live.add_argument("--category", action="append", help="arXiv category, repeatable")
    live.add_argument(
        "--performance-candidates",
        type=int,
        help="Opt-in title/label performance preselection, bounded total PRs before details",
    )
    live.add_argument("--collection-root", type=Path, default=Path("collections"))
    live.add_argument(
        "--search-scope",
        choices=["daily-performance", "all"],
        default="daily-performance",
        help="Confirm daily scope and screen relevance before detail collection",
    )
    live.add_argument(
        "--reuse-collection",
        type=Path,
        action="append",
        default=[],
        help="Reuse archived successful GitHub responses, including interrupted runs",
    )
    live.add_argument(
        "--screen-input-policy",
        choices=INPUT_POLICIES,
        default="segments",
        help=(
            "Screening mode: selected segments (default), legacy prefix, or editorial-v1/v2 "
            "with compact receipts and bounded review"
        ),
    )
    live.add_argument(
        "--screen-history",
        type=Path,
        help="JSON index of prior reports for editorial screening",
    )
    live.add_argument(
        "--shortlist-high-value",
        action="store_true",
        help="After editorial-v2, send only high-value PRs to full evidence collection",
    )
    live.add_argument(
        "--paper-high-value-screen",
        action="store_true",
        help="Screen version-bound paper contributions in SAGE before initial analysis",
    )
    live.add_argument("--paper-selection-checkpoint", type=Path)
    live.add_argument("--paper-selection-sha256")
    live.add_argument(
        "--priority-plan-recovery",
        type=Path,
        help="Explicit offline, hash-bound recovery of a failed priority selection",
    )
    live.add_argument("--priority-plan-recovery-sha256")
    live.add_argument(
        "--search-plan-directory", type=Path, help="Durable scope and screening checkpoints"
    )
    live.add_argument(
        "--recheck-archived-evidence",
        action="store_true",
        help="Recheck a bounded set of deferred PRs using archived measurements",
    )
    live.add_argument(
        "--recheck-archived-mechanisms",
        action="store_true",
        help="Trial recheck of reserved PRs with archived inference-path evidence",
    )
    live.add_argument(
        "--direct-reader-writing",
        action="store_true",
        help="Write from the source archive with independent reader checks (PRs or papers)",
    )
    validate = commands.add_parser(
        "validate-evidence", help="Validate v2 cards without model calls"
    )
    validate.add_argument("--input", type=Path, required=True)
    for command in (demo, live):
        command.add_argument(
            "--daily-report",
            action="store_true",
            help="Generate grouped Markdown and Word after card review",
        )
        command.add_argument(
            "--select-report-body",
            action="store_true",
            help="Select independent contributions for today's report body",
        )
        command.add_argument(
            "--body-history", type=Path, help="Prior-report JSON index for body selection"
        )
        command.add_argument(
            "--compact-report", action="store_true", help="Compatibility alias for --verify-reader"
        )
        command.add_argument(
            "--verify-reader",
            action="store_true",
            help="Independently check the displayed prose against its archived sources",
        )
        command.add_argument(
            "--reader-checkpoint",
            type=Path,
            help="Reuse source-matched reader drafts and verified receipts from an earlier run",
        )
        command.add_argument(
            "--analysis-checkpoint",
            type=Path,
            help="Reuse completed initial analyses whose source and settings match",
        )
        command.add_argument("--font-file", type=Path, action="append")
        command.add_argument("--date", type=date.fromisoformat, required=True)
        command.add_argument("--output", type=Path, default=Path("outputs"))
        command.add_argument("--backend", choices=REPORT_BACKENDS)
        command.add_argument(
            "--model-policy",
            choices=("flash", "flash-kimi"),
            default="flash-kimi",
            help="Go report model split; discovery and initial screening stay on Flash",
        )
        command.add_argument(
            "--model-state-dir",
            type=Path,
            help="Shared per-day model budget and exact Kimi response cache across retries",
        )
        command.add_argument("--max-events", type=int)
        command.add_argument(
            "--one-event-per-work",
            action="store_true",
            help="Analyze latest same-day event per PR; retain event chain audit",
        )
        command.add_argument(
            "--continue-on-analysis-error",
            action="store_true",
            help="Continue successful Cards as a partial draft; retain initial failures",
        )
        command.add_argument(
            "--report-layout", choices=["legacy", "inference-v2"], default="legacy"
        )
        command.add_argument(
            "--max-review-rounds",
            type=int,
            default=8,
            help="Review limit, capped at 2 for the production daily report",
        )
        command.add_argument("--max-tokens-per-card", type=int)
        command.add_argument("--max-tool-calls-per-card", type=int)
        command.add_argument("--max-seconds-per-card", type=int)
        command.add_argument(
            "--no-review",
            action="store_true",
            help="Skip automatic review; relevant cards remain pending verification",
        )
    args = parser.parse_args()
    if args.command == "resolve-paper-screen-once":
        return run_resolve_command(args)
    if args.command == "write-entry":
        return run_editorial_command(args)
    if args.command in {"assemble-report", "assemble-from-checkpoint", "validate-reader-once"}:
        return run_report_command(args)
    if args.command == "debug":
        return run_debug_command(args)
    if args.command == "eval":
        return run_eval_command(args)
    if args.command in COMMANDS:
        return run_command(args)
    if args.command == "validate-evidence":
        try:
            cards = read_evidence_cards(args.input)
        except (ValidationError, ValueError, OSError, KeyError, TypeError):
            print(
                "Evidence validation failed; inspect the local card or manifest.", file=sys.stderr
            )
            return 2
        print(
            f"Validated {len(cards)} v2 evidence cards. Structural checks only; human review required."
        )
        return 0
    synthetic = args.command == "demo"
    snapshot_path = args.examples / "events.json" if synthetic else args.input
    collection_path = None if synthetic else getattr(args, "collection", None)
    annotations = (
        args.examples / "annotations.json" if synthetic and args.analyzer == "fixture" else None
    )
    try:
        from sage_vllm_daily.reporting import ReportProfile

        selection = getattr(args, "paper_selection_checkpoint", None)
        priority_recovery = getattr(args, "priority_plan_recovery", None)
        priority_checksum = getattr(args, "priority_plan_recovery_sha256", None)
        if (priority_recovery is None) != (priority_checksum is None):
            raise ValueError("Priority recovery requires its path and checksum")
        if priority_recovery is not None:
            from sage_vllm_daily.daily_report.model_routing import read_priority_plan_recovery

            if (
                synthetic
                or not args.daily_report
                or args.model_policy != "flash-kimi"
                or args.model_state_dir is None
            ):
                raise ValueError("Priority recovery requires a persisted hybrid model report")
            read_priority_plan_recovery(priority_recovery, priority_checksum, day=args.date)
            if ModelConfig.for_report(args.backend).provider != "opencode-go":
                raise ValueError("Priority recovery requires the opencode-go hybrid backend")
        selection_sha = getattr(args, "paper_selection_sha256", None)
        if (selection is None) != (selection_sha is None):
            raise ValueError("Paper selection checkpoint and SHA-256 must be provided together")
        if selection is not None and (
            synthetic
            or collection_path is None
            or not args.daily_report
            or not args.direct_reader_writing
            or not args.paper_high_value_screen
            or (args.reader_checkpoint is not None and args.analysis_checkpoint is None)
        ):
            raise ValueError(
                "Paper selection requires native --collection --daily-report "
                "--direct-reader-writing --paper-high-value-screen with bound analysis reuse only"
            )
        if annotations is None and not args.daily_report:
            ModelConfig.for_report(args.backend)
        destination = run_pipeline(
            snapshot_path,
            args.date,
            args.output,
            collection_path=collection_path,
            collection_resume=getattr(args, "resume_collection", None),
            collection_request=None if synthetic else collection_request_for_run(args),
            collection_root=getattr(args, "collection_root", Path("collections")),
            screen_performance=(
                getattr(args, "collect", False)
                and getattr(args, "search_scope", "all") == "daily-performance"
                and getattr(args, "performance_candidates", None) is None
            ),
            reuse_collections=getattr(args, "reuse_collection", []),
            search_plan_directory=getattr(args, "search_plan_directory", None),
            screen_input_policy=getattr(args, "screen_input_policy", "segments"),
            screen_history=getattr(args, "screen_history", None),
            shortlist_high_value=getattr(args, "shortlist_high_value", False),
            paper_high_value_screen=getattr(args, "paper_high_value_screen", False),
            paper_selection_checkpoint=selection,
            paper_selection_sha256=selection_sha,
            recheck_archived=getattr(args, "recheck_archived_evidence", False),
            recheck_mechanisms_enabled=getattr(args, "recheck_archived_mechanisms", False),
            annotations_path=annotations,
            synthetic=synthetic,
            backend=args.backend,
            model_policy=args.model_policy,
            model_state_dir=args.model_state_dir,
            priority_plan_recovery=priority_recovery,
            priority_plan_recovery_sha256=priority_checksum,
            max_events=args.max_events
            if args.max_events is not None
            else (5000 if args.daily_report and not synthetic else 20),
            one_event_per_work=args.one_event_per_work,
            continue_analysis_failures=args.continue_on_analysis_error,
            max_review_rounds=args.max_review_rounds,
            max_tokens_per_card=args.max_tokens_per_card,
            max_tool_calls_per_card=args.max_tool_calls_per_card,
            max_seconds_per_card=args.max_seconds_per_card,
            no_review=args.no_review,
            daily_report=args.daily_report,
            direct_reader_writing=getattr(args, "direct_reader_writing", False),
            select_report_body=args.select_report_body,
            verify_reader=args.verify_reader,
            reader_checkpoint=args.reader_checkpoint,
            analysis_checkpoint=args.analysis_checkpoint,
            compact_report=args.compact_report,
            body_history=args.body_history,
            daily_report_font_files=args.font_file,
            report_profile=ReportProfile.inference(taxonomy_version=args.report_layout)
            if args.report_layout == "inference-v2"
            else None,
        )
    except ValidationError:
        print(
            "Input or analysis failed schema/evidence validation; inspect the local source.",
            file=sys.stderr,
        )
        return 2
    except (ValueError, AnalysisError) as exc:
        # These errors carry explicit configuration/validation messages, not response bodies.
        print(f"Run failed: {exc}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError, KeyError) as exc:
        # Do not print request/response bodies, source text, environment or credentials.
        print(
            f"Run failed ({type(exc).__name__}); no completed draft was published.", file=sys.stderr
        )
        return 2
    report_path = (
        destination / "daily-report" / "report.md"
        if args.daily_report
        else destination / "report.md"
    )
    if args.daily_report:
        import json

        manifest = json.loads((report_path.parent / "manifest.json").read_text(encoding="utf-8"))
        status = manifest["status"]
        from sage_vllm_daily.daily_report.draft_delivery import internal_partial_notice

        if notice := internal_partial_notice(manifest, report_path.parent):
            print(notice)
            print(f"Word draft: {report_path.with_suffix('.docx')}")
            return 0
        if status == "no_cards":
            print(f"No eligible cards; coverage and pending diagnostics: {report_path.parent}")
            return 0
        if status in {"partial_draft", "complete_with_pending"}:
            print(f"Partial draft; unresolved items and coverage: {report_path.parent}")
    print(f"Draft ready for review: {report_path}")
    if args.daily_report:
        print(f"Word draft: {report_path.with_suffix('.docx')}")
    return 0
