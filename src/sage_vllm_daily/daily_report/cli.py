"""CLI wiring for the report-only entry; production upstream is a separate handoff."""

import argparse
import hashlib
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


def add_validate_reader_once_command(commands):
    parser = commands.add_parser(
        "validate-reader-once",
        help="Patch explicit PR targets and review each once; no report assembly",
    )
    parser.add_argument("--input", type=Path, required=True, help="Original cards.jsonl")
    parser.add_argument("--reader-checkpoint", type=Path, required=True)
    parser.add_argument("--targets", nargs="+", required=True, help="Unique full card IDs")
    parser.add_argument(
        "--corrections",
        type=Path,
        required=True,
        help="Target -> old hashes and minimal fields JSON",
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="New, separate checkpoint directory"
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--source-collection", type=Path, help="Hash-verified native collection")
    source.add_argument(
        "--sources", type=Path, help="Frozen card_id -> source_id -> exact archive text JSON"
    )
    parser.add_argument("--date", type=date.fromisoformat, help="Required with --source-collection")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--responses", type=Path, help="Hash-bound validate-reader-once frozen responses"
    )
    mode.add_argument("--model", action="store_true")
    parser.add_argument("--backend", choices=REPORT_BACKENDS)
    parser.add_argument("--model-proxy")
    parser.add_argument(
        "--max-tokens", type=int, default=16384, help="Per-target total token budget"
    )
    parser.add_argument(
        "--max-seconds", type=float, default=120, help="Per-target review time budget"
    )
    parser.add_argument(
        "--no-limit-context",
        action="store_true",
        help="Match archives from older reader checkpoints",
    )


def run_validate_reader_once_command(args):
    from sage_vllm_daily.daily_report.reader_once import _read_json, validate_reader_once

    try:
        config = None
        if args.responses and (args.backend or args.model_proxy):
            raise ValueError("Model parameters require --model and cannot be used with --responses")
        if args.source_collection and args.date is None:
            raise ValueError("--source-collection requires --date")
        if args.model:
            config = replace(ModelConfig.for_report(args.backend), max_tokens=4096)
            if args.model_proxy:
                proxy = urlsplit(args.model_proxy)
                if (
                    proxy.scheme not in {"http", "https"}
                    or not proxy.hostname
                    or proxy.username
                    or proxy.password
                    or proxy.query
                    or proxy.fragment
                    or proxy.path not in {"", "/"}
                ):
                    raise ValueError("invalid proxy URL")
                proxy.port
                config = replace(config, proxy=args.model_proxy)
        result = validate_reader_once(
            args.input,
            args.output,
            reader_checkpoint=args.reader_checkpoint,
            targets=args.targets,
            corrections=args.corrections,
            sources_by_id=_read_json(args.sources) if args.sources else None,
            source_collection=args.source_collection,
            day=args.date,
            responses=args.responses,
            config=config,
            max_tokens=args.max_tokens,
            max_seconds=args.max_seconds,
            keep_limit_context=not args.no_limit_context,
        )
    except (OSError, ValueError, TypeError) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["publication"]["status"] == "ready" else 2


def add_command(commands):
    add_validate_reader_once_command(commands)
    checkpoint = commands.add_parser(
        "assemble-from-checkpoint", help="Export a sealed reader checkpoint with zero model calls"
    )
    checkpoint.add_argument(
        "--checkpoint", type=Path, required=True, help="Existing live run or daily-report directory"
    )
    checkpoint.add_argument(
        "--output", type=Path, required=True, help="New daily-report directory outside the source"
    )
    checkpoint.add_argument("--date", type=date.fromisoformat, required=True)
    checkpoint.add_argument("--font-file", action="append", type=Path)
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
        "--source-review",
        type=Path,
        help="Resume only explicitly targeted pending Cards before reader assembly",
    )
    parser.add_argument("--source-review-sha256", help=argparse.SUPPRESS)
    parser.add_argument(
        "--paper-high-value-screen",
        action="store_true",
        help="Apply the version-bound paper high-value selection before reader assembly",
    )
    paper_mode = parser.add_mutually_exclusive_group()
    paper_mode.add_argument(
        "--paper-screen-only",
        action="store_true",
        help="Seal paper selection for review and stop before reader assembly",
    )
    paper_mode.add_argument(
        "--paper-selection-checkpoint",
        type=Path,
        help="Reuse a complete source-bound paper selection without new screening calls",
    )
    parser.add_argument("--paper-selection-sha256", help=argparse.SUPPRESS)
    parser.add_argument(
        "--priority-plan-recovery",
        type=Path,
        help="Explicit offline recovery of a failed priority selection, bound to its input and state hashes",
    )
    parser.add_argument(
        "--priority-plan-recovery-sha256", help="SHA-256 of the authorized recovery JSON"
    )
    parser.add_argument(
        "--paper-screen-evidence",
        type=Path,
        help="Version-bound supplemental evidence packet for selection-only recovery",
    )
    parser.add_argument("--paper-screen-evidence-sha256", help=argparse.SUPPRESS)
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
    if args.command == "assemble-from-checkpoint":
        from sage_vllm_daily.daily_report.checkpoint_assembly import assemble_from_checkpoint

        try:
            output = assemble_from_checkpoint(
                args.checkpoint, args.output, day=args.date, font_files=args.font_file
            )
        except (OSError, ValueError, KeyError, TypeError, DailyReportFailed) as error:
            print(
                f"Checkpoint assembly failed ({type(error).__name__}); inspect the manifest.",
                file=sys.stderr,
            )
            return 2
        from sage_vllm_daily.daily_report.draft_delivery import internal_partial_notice

        manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
        if notice := internal_partial_notice(manifest, output):
            print(notice)
            print("model_calls=0")
        else:
            print(f"Draft ready for review: {output} (model_calls=0)")
        return 0
    if args.command == "validate-reader-once":
        return run_validate_reader_once_command(args)
    try:
        from sage_vllm_daily.daily_report.model_routing import read_priority_plan_recovery

        priority_recovery = getattr(args, "priority_plan_recovery", None)
        priority_checksum = getattr(args, "priority_plan_recovery_sha256", None)
        if (priority_recovery is None) != (priority_checksum is None):
            raise ValueError("Priority recovery requires its path and checksum")
        if priority_recovery is not None:
            if (
                not args.model
                or args.responses
                or args.synthetic
                or args.model_policy != "flash-kimi"
                or args.model_state_dir is None
            ):
                raise ValueError("Priority recovery requires a persisted hybrid model report")
            read_priority_plan_recovery(priority_recovery, priority_checksum, day=args.date)
        paper_selection = getattr(args, "paper_selection_checkpoint", None)
        paper_checksum = getattr(args, "paper_selection_sha256", None)
        paper_only = getattr(args, "paper_screen_only", False)
        paper_enabled = getattr(args, "paper_high_value_screen", False) or paper_only
        paper_evidence = getattr(args, "paper_screen_evidence", None)
        evidence_checksum = getattr(args, "paper_screen_evidence_sha256", None)
        if (paper_evidence is None) != (evidence_checksum is None):
            raise ValueError("Paper screening evidence requires its path and checksum")
        if paper_evidence is not None:
            if not paper_only or getattr(args, "source_review", None):
                raise ValueError("Supplemental paper evidence requires selection-only recovery")
            if (
                paper_evidence.is_symlink()
                or not paper_evidence.is_file()
                or hashlib.sha256(paper_evidence.read_bytes()).hexdigest() != evidence_checksum
            ):
                raise ValueError("Paper screening evidence changed after scheduling")
        if paper_only and paper_selection is not None:
            raise ValueError("Selection-only screening and selection replay are mutually exclusive")
        if paper_checksum is not None and paper_selection is None:
            raise ValueError("A paper-selection checksum requires its checkpoint")
        if paper_selection is not None:
            if paper_selection.is_symlink() or not paper_selection.is_file():
                raise ValueError("Paper selection must be a regular JSON file")
            if (
                paper_checksum is not None
                and hashlib.sha256(paper_selection.read_bytes()).hexdigest() != paper_checksum
            ):
                raise ValueError("Paper selection changed after scheduling")
            if (
                json.loads(paper_selection.read_bytes()).get("mode") == "normal"
                and args.reader_checkpoint is not None
            ):
                from sage_vllm_daily.contracts.paper_screening import reader_checkpoint_valid

                if not reader_checkpoint_valid(args.reader_checkpoint):
                    raise ValueError(
                        "Normal retained recovery requires a valid Reader or no Reader checkpoint"
                    )
        if paper_enabled and (
            not args.model
            or args.responses
            or args.synthetic
            or args.allow_legacy_analysis
            or not args.direct_reader_writing
            or args.source_collection is None
            or args.date is None
        ):
            raise ValueError("Paper screening requires a dated production source assembly")
        if paper_only and (args.reader_checkpoint is None or getattr(args, "source_review", None)):
            raise ValueError(
                "Selection-only recovery requires retained reader Cards without source rework"
            )
        source_review = getattr(args, "source_review", None)
        source_checksum = getattr(args, "source_review_sha256", None)
        review_seed = None
        if source_checksum is not None and source_review is None:
            raise ValueError("A source-review checksum requires --source-review")
        if source_review is not None:
            if (
                not args.model
                or args.responses
                or args.synthetic
                or args.allow_legacy_analysis
                or args.date is None
                or args.source_collection is None
                or not args.direct_reader_writing
                or args.reader_checkpoint is None
            ):
                raise ValueError("Source review requires a dated native reader-checkpoint recovery")
            if not args.reader_checkpoint.is_dir() or any(
                (args.reader_checkpoint / name).is_symlink()
                or not (args.reader_checkpoint / name).is_file()
                for name in ("reader-entries.json", "reader-delivery.json")
            ):
                raise ValueError("Source review requires a real reader checkpoint")
            if args.output.exists():
                raise ValueError("Source-review assembly requires a new report output")
            if source_review.is_symlink() or not source_review.is_file():
                raise ValueError("Source-review seed must be a regular JSON file")
            raw_seed = source_review.read_bytes()
            checksum = hashlib.sha256(raw_seed).hexdigest()
            if source_checksum is not None and checksum != source_checksum:
                raise ValueError("Source-review seed checksum differs from the scheduled attempt")
            review_seed = json.loads(raw_seed.decode("utf-8-sig"))
            if not isinstance(review_seed, dict) or review_seed.get("day") != args.date.isoformat():
                raise ValueError("Source-review seed differs from the assembly date")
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
                paper_selection_checkpoint=paper_selection,
                paper_selection_sha256=paper_checksum,
                analysis_failures=json.loads(args.analysis_failures.read_text(encoding="utf-8-sig"))
                if args.analysis_failures
                else None,
            )
        else:
            try:
                config = replace(ModelConfig.for_report(args.backend), max_tokens=8192)
                if priority_recovery is not None and config.provider != "opencode-go":
                    raise ValueError("Priority recovery requires the opencode-go hybrid backend")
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
            input_path = args.input
            if review_seed is not None:
                from sage_vllm_daily.orchestration.source_review import (
                    SourceReviewPending,
                    resume_source_review,
                )

                try:
                    input_path = resume_source_review(
                        parent_cards=args.input,
                        initial_checkpoint=Path(review_seed["initial_checkpoint"]["path"]),
                        parent_report=Path(review_seed["parent_report"]["path"]),
                        source_collection=args.source_collection,
                        review_seed=review_seed,
                        output_root=args.output.with_name(args.output.name + ".source-review"),
                        config=replace(config, max_tokens=1536),
                    )
                except SourceReviewPending as error:
                    print(
                        json.dumps(
                            {
                                "phase": "source_review",
                                "status": "pending",
                                "result_path": str(error.result_path),
                                "pending_ids": list(error.pending_ids),
                            },
                            ensure_ascii=False,
                        ),
                        file=sys.stderr,
                    )
                    return 2
            if paper_enabled and paper_selection is None:
                from sage_vllm_daily.orchestration.paper_screening import screen_cards

                evidence_options = {}
                if paper_evidence is not None:
                    if hashlib.sha256(paper_evidence.read_bytes()).hexdigest() != evidence_checksum:
                        raise ValueError("Paper screening evidence changed before screening")
                    evidence_options["evidence_packet"] = paper_evidence
                paper_selection = screen_cards(
                    input_path,
                    day=args.date,
                    collection_path=args.source_collection,
                    reader_checkpoint=args.reader_checkpoint,
                    state_dir=args.model_state_dir,
                    output_dir=args.output.with_name(args.output.name + ".paper-screen"),
                    config=replace(config, max_tokens=1536),
                    **evidence_options,
                )
                selection = json.loads(paper_selection.read_bytes())
                from sage_vllm_daily.contracts.paper_screening import selection_readiness

                can_continue = selection_readiness(selection)["can_continue"]
                if paper_only:
                    print(
                        json.dumps(
                            {
                                "phase": "paper_high_value_screen",
                                "status": selection["status"],
                                "selection_path": str(paper_selection),
                                "selection_sha256": hashlib.sha256(
                                    paper_selection.read_bytes()
                                ).hexdigest(),
                                "eligible_papers": len(selection["eligible_card_ids"]),
                                "selected_papers": len(selection["selected_card_ids"]),
                                "excluded_papers": len(selection["excluded_card_ids"]),
                                "pending_papers": len(selection["pending_card_ids"]),
                                "reader_assembly_started": False,
                            },
                            ensure_ascii=False,
                        )
                    )
                    return 0 if can_continue else 2
            with ExitStack() as stack:
                generator = report_generator(
                    stack,
                    config,
                    policy=args.model_policy,
                    api_key=api_key,
                    state_dir=args.model_state_dir,
                )
                result = run_daily_report(
                    input_path,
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
                    paper_selection_checkpoint=paper_selection,
                    paper_selection_sha256=paper_checksum,
                    retained_cards_recovery=(
                        paper_selection is not None
                        and json.loads(paper_selection.read_bytes()).get("mode") == "normal"
                    ),
                    priority_plan_recovery=priority_recovery,
                    priority_plan_recovery_sha256=priority_checksum,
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
    from sage_vllm_daily.daily_report.draft_delivery import internal_partial_notice

    if manifest["status"] == "no_cards":
        print(f"No eligible cards; coverage and pending diagnostics: {result}")
        return 0
    if notice := internal_partial_notice(manifest, result):
        print(notice)
    elif manifest["status"] == "partial_draft":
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
