import hashlib
import json
from datetime import date, datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

from sage.runtime import LocalEnvironment

from sage_vllm_daily.collectors.snapshot import (
    REPORT_TZ,
    daily_window,
    read_snapshot,
)
from sage_vllm_daily.config import ModelConfig, personal_api_key
from sage_vllm_daily.operators.report.save import SaveRun
from sage_vllm_daily.operators.search.editorial import EDITORIAL_POLICIES, POLICY_V2
from sage_vllm_daily.orchestration.analysis import build_analysis_stage
from sage_vllm_daily.orchestration.report import build_report_stage
from sage_vllm_daily.orchestration.review import build_card_review_graph
from sage_vllm_daily.orchestration.search import (
    build_collection_search_stage,
    build_search_stage,
)
from sage_vllm_daily.reporting import (
    ReportProfile,
)
from sage_vllm_daily.retrieval.projection import project_events
from sage_vllm_daily.retrieval.storage import replay_collection, snapshot_v1
from sage_vllm_daily.review.report_loop import (
    ReportComposer,
    ReportReviewer,
)
from sage_vllm_daily.runtime.card import CardGraphResources
from sage_vllm_daily.schemas import LoopGuardConfig


def _validate_selection_analysis_resume(
    prior,
    terminal,
    *,
    collection,
    collection_path,
    day,
    max_events,
    one_event_per_work,
    config,
    guard,
    selection,
    paper_selection_checkpoint,
    selection_sha256,
    reader_checkpoint,
):
    """S+A must describe the exact frozen INITIAL, including failed inputs."""
    from sage_vllm_daily.contracts.stages import PreparedInput
    from sage_vllm_daily.operators.analysis.analyze import (
        analysis_input_digest,
        analysis_policy_fingerprint,
    )
    from sage_vllm_daily.operators.search.events import SearchEvents
    from sage_vllm_daily.schemas import card_paper

    if terminal is None or prior.analysis_fingerprint != analysis_policy_fingerprint(
        None, config, guard, None
    ):
        raise ValueError(
            "Paper selection analysis recovery requires its hash-bound original INITIAL and terminal lineage"
        )
    bound_sha = terminal.manifest.get("paper_selection", {}).get("sha256")
    binding = {"source": "parent_manifest", "sha256": bound_sha}
    if bound_sha is None:
        # Older native runs kept S/SHA in the scheduler job rather than SaveRun's
        # manifest. Require that original job; matching keep IDs alone is not proof.
        from sage_vllm_daily.contracts.scheduled_analysis import validate_scheduled_analysis_job
        from sage_vllm_daily.orchestration.analysis_recovery import read

        root = terminal.root
        if root.parent.name != str(day) or root.parent.parent.name != "generate":
            raise ValueError("Analysis recovery lacks its original paper selection binding")
        job_path = root.parents[2] / "job.json"
        raw_job = read(job_path)
        job = json.loads(raw_job)
        validate_scheduled_analysis_job(
            job,
            day=day,
            attempt_dir=job_path.parent,
            collection_path=collection_path,
            selection_path=paper_selection_checkpoint,
            selection_sha256=selection_sha256,
        )
        bound_sha = job.get("paper_selection_sha256")
        selection_path = job.get("paper_selection_checkpoint")
        if hashlib.sha256(read(selection_path)).hexdigest() != bound_sha:
            raise ValueError("Analysis recovery scheduled selection binding changed")
        terminal.snapshots[job_path] = hashlib.sha256(raw_job).hexdigest()
        binding = {
            "source": "scheduled_job",
            "path": str(job_path),
            "sha256": terminal.snapshots[job_path],
        }
    if bound_sha != selection_sha256:
        raise ValueError("Paper selection differs from the original analysis run")
    prepared = PreparedInput.from_batch(
        SearchEvents(
            collection,
            day,
            max_events,
            one_event_per_work=one_event_per_work,
        ).execute()
    )
    keep = set(selection["selected_card_ids"])
    subjects = [s for s in prepared.subjects if not hasattr(s, "arxiv_id") or s.subject_id in keep]
    ids = {s.subject_id for s in subjects}
    expected = prepared.model_copy(
        update={
            "subjects": subjects,
            "events": [
                e
                for e in prepared.events
                if not hasattr(e, "arxiv_id") or f"arxiv:{e.arxiv_id}@{e.version}" in ids
            ],
            "evidence": [a for a in prepared.evidence if a.event_id in ids],
            "evidence_gaps": [a for a in prepared.evidence_gaps if a.event_id in ids],
            "omitted": [a for a in prepared.omitted if a.event_id in ids],
        }
    )
    retained = PreparedInput.model_validate(
        prior.model_dump(include=set(PreparedInput.model_fields))
    )
    if expected != retained or not prior.analysis_receipts:
        raise ValueError("Paper selection analysis checkpoint events or evidence changed")
    evidence, screening = retained.evidence_index(), retained.screening_index()
    receipts = {r.event_id: r for r in prior.analysis_receipts}
    for event in retained.analysis_inputs():
        if receipts[event.event_id].input_sha256 != analysis_input_digest(
            event,
            evidence.get(event.event_id, ()),
            screening.get(event.event_id),
            body_fallback=retained.body_semantics == "single_material",
        ):
            raise ValueError("Paper selection analysis checkpoint input fingerprint changed")
    if {card.card_id for card in prior.cards if card_paper(card)} | {
        failure.event_id for failure in prior.failures if failure.event_id in keep
    } != keep:
        raise ValueError("Paper selection analysis success and failure coverage differ")
    if reader_checkpoint is not None:
        reader = Path(reader_checkpoint).resolve()
        if reader != terminal.root / "daily-report" or not all(
            (reader / name).is_file()
            and isinstance(json.loads((reader / name).read_bytes()), dict)
            and json.loads((reader / name).read_bytes())
            for name in ("reader-entries.json", "reader-delivery.json")
        ):
            raise ValueError("Paper selection recovery cannot reuse a foreign or empty Reader")
        manifest = json.loads((reader / "manifest.json").read_bytes())
        if manifest.get("paper_selection_sha256") != selection_sha256:
            raise ValueError("Reader checkpoint belongs to a different paper selection")
    return binding


def run_pipeline(
    snapshot_path: Path | None,
    day: date,
    output_root: Path,
    *,
    collection_path: Path | None = None,
    collection_resume: Path | None = None,
    collection_request=None,
    collection_root: Path = Path("collections"),
    collector=None,
    annotations_path: Path | None = None,
    synthetic: bool = False,
    backend: str | None = None,
    model_policy: str = "flash-kimi",
    model_state_dir: Path | None = None,
    priority_plan_recovery: Path | None = None,
    priority_plan_recovery_sha256: str | None = None,
    max_events: int = 20,
    one_event_per_work: bool = False,
    continue_analysis_failures: bool = False,
    max_review_rounds: int = 8,
    max_tokens_per_card: int | None = None,
    max_tool_calls_per_card: int | None = None,
    max_seconds_per_card: int | None = None,
    no_review: bool = False,
    report_reviewer: ReportReviewer | None = None,
    report_composer: ReportComposer | None = None,
    report_profile: ReportProfile | None = None,
    daily_report: bool = False,
    direct_reader_writing: bool = False,
    defer_reader_rework: bool = False,
    daily_report_generator=None,
    daily_report_font_files=None,
    repair_mode="off",
    repair_options=None,
    writing_client=None,
    writing_limits=None,
    screen_performance=False,
    reuse_collections=(),
    search_plan_directory=None,
    screen_input_policy="segments",
    screen_history=None,
    shortlist_high_value=False,
    paper_high_value_screen=False,
    paper_selection_checkpoint: Path | None = None,
    paper_selection_sha256: str | None = None,
    recheck_archived=False,
    recheck_mechanisms_enabled=False,
    select_report_body=False,
    reader_checkpoint=None,
    verify_reader=False,
    compact_report=False,
    body_history=None,
    analysis_checkpoint: Path | None = None,
) -> Path:
    if (paper_selection_checkpoint is None) != (paper_selection_sha256 is None):
        raise ValueError("Paper selection checkpoint and SHA-256 must be provided together")
    if paper_selection_checkpoint is not None:
        if (
            collection_path is None
            or collection_request is not None
            or collection_resume is not None
            or not daily_report
            or not direct_reader_writing
            or not paper_high_value_screen
            or synthetic
            or snapshot_path is not None
            or annotations_path is not None
            or (reader_checkpoint is not None and analysis_checkpoint is None)
        ):
            raise ValueError(
                "Paper selection consumption requires a native daily run with bound analysis reuse only"
            )
        from sage_vllm_daily.operators.search._paper_screen_sources import (
            make_source_snapshot_replay,
        )
        from sage_vllm_daily.operators.search.paper_high_value import load_normal_selection
        from sage_vllm_daily.orchestration.source_review import (
            _fulltext_title,
            read_source_supplement,
        )

        def check_selection():
            return load_normal_selection(
                paper_selection_checkpoint,
                paper_selection_sha256,
                day=day,
                collection_path=collection_path,
                source_snapshot_replay=make_source_snapshot_replay(
                    source_supplement_reader=read_source_supplement,
                    title_normalizer=_fulltext_title,
                ),
            )[0]

        paper_selection_checkpoint = check_selection()
    if repair_mode not in ("off", "shadow", "candidate"):
        raise ValueError("repair_mode must be off, shadow or candidate")
    if repair_mode != "off":
        from sage_vllm_daily.orchestration.daily_report import _validate_repair_configuration

        _validate_repair_configuration(repair_mode, repair_options)
    if repair_mode != "off" and not daily_report:
        raise ValueError("editorial repair requires daily_report")
    if paper_high_value_screen and (not daily_report or synthetic or snapshot_path is not None):
        raise ValueError("Paper high-value screening requires a production collection daily report")
    if shortlist_high_value and screen_input_policy != POLICY_V2:
        raise ValueError("--shortlist-high-value requires --screen-input-policy editorial-v2")
    if recheck_archived and not shortlist_high_value:
        raise ValueError("--recheck-archived-evidence requires --shortlist-high-value")
    if recheck_mechanisms_enabled and not shortlist_high_value:
        raise ValueError("--recheck-archived-mechanisms requires --shortlist-high-value")
    if (screen_input_policy in EDITORIAL_POLICIES or screen_history is not None) and not (
        screen_performance and daily_report and collection_request is not None
    ):
        raise ValueError("Editorial screening requires run --collect --daily-report with GitHub")
    if daily_report:
        report_profile = ReportProfile.inference()
    if direct_reader_writing and (not daily_report or synthetic or snapshot_path is not None):
        raise ValueError(
            "Direct reader writing requires a production daily report from source archives"
        )
    if defer_reader_rework and (not direct_reader_writing or no_review or select_report_body):
        raise ValueError(
            "Reader rework deferral requires upstream review and direct source-bound reader writing without body selection"
        )
    if (select_report_body or body_history is not None) and not daily_report:
        raise ValueError("Body selection requires --daily-report")
    if compact_report and not daily_report:
        raise ValueError("--compact-report requires --daily-report")
    if verify_reader and not daily_report:
        raise ValueError("--verify-reader requires --daily-report")
    if reader_checkpoint is not None and not daily_report:
        raise ValueError("--reader-checkpoint requires --daily-report")
    if body_history is not None and not select_report_body:
        raise ValueError("Body history requires --select-report-body")
    targeted_rework = daily_report and annotations_path is None
    if targeted_rework:
        continue_analysis_failures = True
    start, end = daily_window(day)
    if max_events < 1:
        raise ValueError("--max-events must be positive")
    guard = LoopGuardConfig(
        max_rounds=min(max_review_rounds, 2) if targeted_rework else max_review_rounds,
        max_tokens_per_card=max_tokens_per_card
        if max_tokens_per_card is not None
        else (42000 if targeted_rework else 16384),
        max_tool_calls_per_card=max_tool_calls_per_card
        if max_tool_calls_per_card is not None
        else (5 if targeted_rework else 16),
        max_seconds_per_card=max_seconds_per_card
        if max_seconds_per_card is not None
        else (150 if targeted_rework else 120),
    )
    given = [
        snapshot_path is not None,
        collection_path is not None,
        collection_request is not None,
        collection_resume is not None,
    ]
    if sum(given) != 1:
        raise ValueError(
            "Provide exactly one of a snapshot, collection, collection request, or recovery parent"
        )
    collected = collection_request is not None
    screening = ()
    config = None
    if annotations_path is None and daily_report:
        config = ModelConfig.for_report(backend)
    if collection_resume is not None:
        if (
            not daily_report
            or synthetic
            or screen_performance
            or shortlist_high_value
            or recheck_archived
            or recheck_mechanisms_enabled
            or reuse_collections
            or search_plan_directory is not None
            or collector is not None
        ):
            raise ValueError("Collection recovery uses only the sealed original source selection")
        from sage_vllm_daily.retrieval.recovery import recover_collection

        collection_path = recover_collection(collection_resume, collection_root, day=day)
    if collected:
        # A collection can take minutes; never spend it on a run that cannot analyze.
        if annotations_path is None:
            config = config or ModelConfig.from_env(backend)
            personal_api_key(config)
        from sage_vllm_daily.retrieval.pipeline import make_default_collector, run_collection

        reuse_roots = list(reuse_collections)
        if screen_performance and any(
            s.source_type == "github" for s in collection_request.sources
        ):
            from sage_vllm_daily.operators.search.events import SearchEvents

            search_plan_directory = (
                search_plan_directory
                or collection_root / str(day) / f"search-plan-{uuid4().hex[:12]}"
            )
            collection_request, search_plan = SearchEvents.prepare_collection(
                collection_request,
                search_plan_directory,
                config=config or ModelConfig.for_report(backend),
                reuse_roots=reuse_roots,
                input_policy=screen_input_policy,
                history_path=screen_history,
                shortlist_high_value=shortlist_high_value,
                recheck_archived=recheck_archived,
                recheck_mechanisms_enabled=recheck_mechanisms_enabled,
            )
            screening = search_plan.get("verdicts", ())
            reuse_roots.append(search_plan_directory)
        if collector is None:
            collector = make_default_collector(
                reuse_roots=reuse_roots, cache_dir=collection_root / ".cache" / "arxiv"
            )

        collection_path = run_collection(collection_request, collection_root, collector=collector)
    collection = None
    pr_candidates = None
    paper_only = False
    if collection_path is not None:
        collection = replay_collection(collection_path)
        if collection.status != "complete" and not (
            daily_report and collection.complete_merge_discovery
        ):
            from sage_vllm_daily.retrieval.status import collection_status_text

            raise ValueError(
                collection_status_text(collection)
                + ". Collection is incomplete; no normal draft will be generated. "
                f"Inspect the archive at {collection_path}"
            )
        snapshot = project_events(collection)
        paper_only = all(source.source_type == "arxiv" for source in collection.request.sources)
        if daily_report and direct_reader_writing and paper_only:
            if collection.request.window != type(collection.request.window).for_day(day):
                raise ValueError("Paper archive must match the full report day")
            one_event_per_work = True
        if daily_report and any(
            source.source_type == "github" and source.discovery_scope == "merged"
            for source in collection.request.sources
        ):
            from sage_vllm_daily.daily_report.production import (
                audit_inventory,
                diagnostics_note,
                merged_pr_inventory,
                report_diagnostics,
            )

            window = collection.request.window
            if (window.start, window.end_exclusive) != (start, end):
                raise ValueError("Merged inventory archive must match the full report day")
            github_snapshot = snapshot_v1(collection)
            pr_candidates = merged_pr_inventory(
                collection, collection_path, github_snapshot, screening
            )
            if direct_reader_writing:
                # Merged analysis already uses one unit per PR. Reserve each unit's
                # evidence allowance so a busy day cannot starve later selections.
                one_event_per_work = True
            # Candidates whose date was never verified are reported next to the day's list,
            # with the reason first. They are not merged PRs of this day and never become
            # analysis inputs, but they must not vanish from the run either.
            diagnostics = report_diagnostics(collection, collection_path, screening)
            note = diagnostics_note(diagnostics)
            if note:
                snapshot.collection_notes.append(note)
            continue_analysis_failures = True
        source_digest = hashlib.sha256((collection_path / "manifest.json").read_bytes()).hexdigest()
    else:
        snapshot = read_snapshot(snapshot_path)
        source_digest = hashlib.sha256(snapshot_path.read_bytes()).hexdigest()
    if not snapshot.collection_complete:
        raise ValueError("Snapshot collection is incomplete; no normal draft will be generated")
    if direct_reader_writing and pr_candidates is None and not paper_only:
        raise ValueError("Direct reader writing requires a paper archive or a merged PR inventory")
    if synthetic:
        if any(event.provenance != "synthetic" for event in snapshot.events):
            raise ValueError("Snapshot provenance does not match demo/run mode")
    elif any(event.provenance == "synthetic" for event in snapshot.events):
        raise ValueError("Synthetic provenance cannot be reported as a live run")
    if annotations_path and not synthetic:
        raise ValueError("Fixture annotations are permitted only for synthetic demos")
    annotations = (
        json.loads(annotations_path.read_text(encoding="utf-8")) if annotations_path else None
    )
    if annotations is None:
        config = config or ModelConfig.from_env(backend)
        personal_api_key(config)  # Fail before submitting the graph; never persist the key.
    run_id = uuid4().hex[:12]
    mode = "fixture_demo" if annotations is not None else ("llm_demo" if synthetic else "live")
    destination = output_root.resolve() / day.isoformat() / f"{mode}-{run_id}"
    analysis_progress = (
        destination.with_name(destination.name + ".analysis") / "analysis.json"
        if daily_report
        else None
    )
    metadata = {
        "run_id": run_id,
        "created_at": datetime.now(REPORT_TZ).isoformat(),
        "report_date": day.isoformat(),
        "timezone": "Asia/Shanghai",
        "window_start": start.isoformat(),
        "window_end_exclusive": end.isoformat(),
        "mode": mode,
        "source_sha256": source_digest,
        "source_mode": "collected"
        if collected
        else "source_recovery"
        if collection_resume is not None
        else "collection"
        if collection is not None
        else "snapshot",
        "search_plan_directory": str(search_plan_directory) if search_plan_directory else None,
        "collection_run_id": collection.run_id if collection is not None else None,
        "sage_version": version("isage"),
        "model": config.model if config else None,
        "base_url": config.base_url if config else None,
        "one_event_per_work": one_event_per_work,
        "continue_analysis_failures": continue_analysis_failures,
        "review_enabled": not no_review,
        "review_mode": "disabled"
        if no_review
        else "rule_only"
        if annotations is not None
        else "rule_and_llm",
        "review_guard": guard.model_dump(),
        "review_strategy": "targeted_rework_reader_handoff"
        if defer_reader_rework
        else "targeted_rework"
        if targeted_rework
        else "standard",
        "writing_enabled": daily_report and not direct_reader_writing,
        "report_review_mode": "rule_and_llm" if report_reviewer is not None else "rule_only",
    }
    if analysis_progress is not None:
        metadata["analysis_progress_path"] = str(analysis_progress)
    if paper_selection_checkpoint is not None:
        metadata["paper_selection"] = {
            "path": str(paper_selection_checkpoint),
            "sha256": paper_selection_sha256,
        }
    terminal_reuse = None
    if analysis_checkpoint is not None:
        from sage_vllm_daily.contracts.stages import AnalysisCheckpoint
        from sage_vllm_daily.orchestration.analysis_recovery import load_terminal_reuse

        analysis_checkpoint = Path(analysis_checkpoint).resolve()
        checkpoint_bytes = analysis_checkpoint.read_bytes()
        prior_analysis = AnalysisCheckpoint.model_validate_json(checkpoint_bytes)
        metadata["initial_analysis_reuse"] = {
            "checkpoint": str(analysis_checkpoint),
            "sha256": hashlib.sha256(checkpoint_bytes).hexdigest(),
            "checkpoint_cards": len(prior_analysis.cards),
            "retry_events": len(prior_analysis.failures),
            "mode": "reuse_initial_cards_new_downstream_run",
        }
        if (
            daily_report
            and direct_reader_writing
            and collection is not None
            and targeted_rework
            and annotations is None
            and not no_review
        ):
            terminal_reuse = load_terminal_reuse(
                analysis_checkpoint, day=day, source_sha256=source_digest, guard=guard
            )
            if terminal_reuse is not None:
                metadata["initial_analysis_reuse"]["mode"] = (
                    "reuse_initial_and_hash_bound_terminal_cards"
                )
        if paper_selection_checkpoint is not None:
            metadata["initial_analysis_reuse"]["paper_selection_binding"] = (
                _validate_selection_analysis_resume(
                    prior_analysis,
                    terminal_reuse,
                    collection=collection,
                    collection_path=collection_path,
                    day=day,
                    max_events=max_events,
                    one_event_per_work=one_event_per_work,
                    config=config,
                    guard=guard,
                    selection=json.loads(paper_selection_checkpoint.read_bytes()),
                    paper_selection_checkpoint=paper_selection_checkpoint,
                    selection_sha256=paper_selection_sha256,
                    reader_checkpoint=reader_checkpoint,
                )
            )
    env = LocalEnvironment(f"sage-vllm-daily-{run_id}")
    resources = CardGraphResources()
    try:
        batches = (
            build_collection_search_stage(
                env,
                collection,
                day,
                max_events,
                one_event_per_work=one_event_per_work,
                overflow_path=destination.with_name(destination.name + ".failed")
                / "search-candidates.json",
            )
            if collection is not None
            else build_search_stage(
                env, snapshot, day, max_events, one_event_per_work=one_event_per_work
            )
        )
        paper_selection_path = None
        if paper_high_value_screen:
            from sage_vllm_daily.operators.search.paper_high_value import PaperHighValueScreen
            from sage_vllm_daily.orchestration.source_review import (
                _fulltext_title,
                read_source_supplement,
            )

            paper_selection_path = paper_selection_checkpoint or (
                destination.with_name(destination.name + ".paper-screen") / "selection.json"
            )
            batches = batches.map(
                PaperHighValueScreen,
                config,
                day=day,
                collection_path=collection_path,
                output_dir=paper_selection_path.parent,
                state_dir=model_state_dir,
                history_path=screen_history,
                source_supplement_reader=read_source_supplement,
                title_normalizer=_fulltext_title,
                paper_selection_checkpoint=paper_selection_checkpoint,
                paper_selection_sha256=paper_selection_sha256,
            )
        analyzed = build_analysis_stage(
            batches,
            annotations,
            config,
            guard,
            continue_analysis_failures=continue_analysis_failures,
            checkpoint_path=destination.with_name(destination.name + ".failed") / "analysis.json",
            progress_path=analysis_progress,
            reuse_checkpoint=analysis_checkpoint,
        )
        reviewed = build_card_review_graph(
            env,
            analyzed,
            run_id,
            guard,
            demo=annotations is not None,
            no_review=no_review,
            config=config,
            as_of=end - timedelta(microseconds=1),
            resources=resources,
            profile=report_profile,
            targeted_rework=targeted_rework,
            defer_reader_rework=defer_reader_rework,
            terminal_reuse=terminal_reuse,
        )
        if daily_report and not direct_reader_writing:
            from sage_vllm_daily.operators.report.write_content import WriteReportCards

            reviewed = reviewed.map(
                WriteReportCards,
                config or ModelConfig.for_report(backend),
                resources,
                writing_client,
                writing_limits,
            )
        build_report_stage(
            reviewed,
            day,
            synthetic,
            guard,
            reviewer=report_reviewer,
            composer=report_composer,
            profile=report_profile,
        ).sink(SaveRun, destination, metadata)
        env.submit(autostop=True)
    finally:
        try:
            resources.close()
        finally:
            env.close()
    if not (destination / "manifest.json").is_file():
        raise RuntimeError("SAGE finished without a complete output manifest")
    if paper_selection_checkpoint is not None:
        check_selection()
    if daily_report:
        from contextlib import ExitStack
        from dataclasses import replace

        from sage_vllm_daily.daily_report.model_setup import report_generator
        from sage_vllm_daily.orchestration.daily_report import run_daily_report, write_json

        analysis_failures = json.loads(
            (destination / "analysis-failures.json").read_text(encoding="utf-8")
        )
        collection_complete = (
            collection.status == "complete"
            if collection is not None
            else snapshot.collection_complete
        )
        if pr_candidates is not None:
            ledger_summary = audit_inventory(collection, collection_path)
            write_json(
                destination / "pr-inventory.json",
                {
                    "day": day.isoformat(),
                    "collection_manifest_sha256": source_digest,
                    "collection_complete": collection_complete,
                    "collection_notes": snapshot.collection_notes,
                    "cards_sha256": hashlib.sha256(
                        (destination / "cards.jsonl").read_bytes()
                    ).hexdigest(),
                    "analysis_failures": analysis_failures,
                    "candidates": [row.model_dump(mode="json") for row in pr_candidates],
                    "diagnostics": [row.model_dump(mode="json") for row in diagnostics],
                    "ledger": {
                        "date_states": ledger_summary.date_states,
                        "dispositions": ledger_summary.dispositions,
                        "discovery_complete": ledger_summary.discovery_complete,
                    },
                },
            )

        try:
            with ExitStack() as stack:
                generator = daily_report_generator
                if generator is None:
                    report_config = replace(
                        config or ModelConfig.for_report(backend), max_tokens=8192
                    )
                    generator = report_generator(
                        stack,
                        report_config,
                        policy=model_policy,
                        state_dir=model_state_dir,
                    )
                run_daily_report(
                    destination / "cards.jsonl",
                    destination / "daily-report",
                    generator,
                    day=day,
                    synthetic=synthetic,
                    collection_complete=collection_complete,
                    collection_notes=snapshot.collection_notes,
                    font_files=daily_report_font_files,
                    writing_audit=json.loads(
                        (destination / "writing-audit.json").read_text(encoding="utf-8")
                    ),
                    direct_reader_writing=direct_reader_writing,
                    **(
                        {"repair_mode": repair_mode, "repair_options": repair_options}
                        if repair_mode != "off"
                        else {}
                    ),
                    analysis_failures=analysis_failures,
                    source_collection_path=collection_path,
                    reader_checkpoint=reader_checkpoint,
                    paper_selection_checkpoint=paper_selection_path,
                    paper_selection_sha256=paper_selection_sha256,
                    select_report_body=select_report_body,
                    priority_plan_recovery=priority_plan_recovery,
                    priority_plan_recovery_sha256=priority_plan_recovery_sha256,
                    verify_reader=verify_reader,
                    compact_report=compact_report,
                    body_history_path=(body_history or screen_history)
                    if select_report_body
                    else None,
                )
            if paper_selection_checkpoint is not None:
                check_selection()
            daily_manifest = json.loads(
                (destination / "daily-report" / "manifest.json").read_text(encoding="utf-8")
            )
            manifest_path = destination / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest.update(
                daily_report_path="daily-report",
                daily_report_status=daily_manifest["status"],
                daily_report_delivery_result=daily_manifest.get("delivery_result"),
                publication_ready=False,
            )
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
        except Exception as error:
            manifest_path = destination / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest.update(
                status="daily_report_failed", daily_report_error_type=type(error).__name__
            )
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            raise
    return destination
