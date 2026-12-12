"""Executable report-only chain for already delivered Cards, without review loops."""

import hashlib
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from uuid import uuid4

from sage_vllm_daily.agents.harness import HarnessError
from sage_vllm_daily.contracts.daily_report import DailyReportInput
from sage_vllm_daily.daily_report.adapter import adapt_cards
from sage_vllm_daily.daily_report.assembly import ReportCheckFailed, assemble, validate_report
from sage_vllm_daily.daily_report.diagram import (
    SLOTS,
    expand_display_labels,
    fill,
    rasterize,
    static_tree,
)
from sage_vllm_daily.daily_report.generation import ModelGenerator, ReportModelUnavailable
from sage_vllm_daily.daily_report.publication import (
    READER_VALIDATOR_VERSION,
    ReaderReceipt,
    project_candidate_outcomes,
    receipt_from_native,
)
from sage_vllm_daily.daily_report.reader_notes import pending_reader_notes
from sage_vllm_daily.daily_report.render import markdown, verify_exports, word


class DailyReportFailed(RuntimeError):
    def __init__(self, stage, error_type):
        self.stage, self.error_type = stage, error_type
        super().__init__(f"daily report failed at {stage} ({error_type}); see manifest.json")


def write_json(path, value):
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.pending")
    try:
        temporary.write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        for delay in (0.05, 0.10, 0.20, None):
            try:
                temporary.replace(path)
                break
            except PermissionError as error:
                # A Windows reader can briefly deny replacement of an open checkpoint.
                if delay is None or getattr(error, "winerror", None) not in {5, 32, 33}:
                    raise
                time.sleep(delay)
    finally:
        temporary.unlink(missing_ok=True)


def input_hash(batch):
    from sage_vllm_daily.daily_report.titles import prepare_batch

    data = prepare_batch(batch).model_dump(mode="json")
    # Input list order is immaterial; work identity sorting is enforced in assembly.
    data["cards"] = sorted(
        data["cards"], key=lambda c: json.dumps(c, sort_keys=True, ensure_ascii=False)
    )
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _retained_reader_matches(
    entries, deliveries, native, selection, *, day, collection_path, generator
):
    """Require a reusable verified receipt for an actual current Card and its sources."""
    from sage_vllm_daily.daily_report.reader import (
        FIELDS,
        archived_reader_sources,
        reader_field,
        reader_source_hash,
        reader_sources,
        repeated_method,
    )
    from sage_vllm_daily.daily_report.reader_delivery import replay_reader_review
    from sage_vllm_daily.reporting import is_relevant, needs_verification
    from sage_vllm_daily.retrieval.storage import replay_collection
    from sage_vllm_daily.schemas import EvidenceCard, EvidenceCardV2, is_paper_source

    originals = [
        (EvidenceCardV2 if "origin" in value else EvidenceCard).model_validate(value)
        for value in native
    ]
    cards = {card.card_id: card for card in originals}
    archived = archived_reader_sources(
        replay_collection(collection_path),
        day,
        cards,
        keep_dispatch=getattr(generator, "reader_dispatch_evidence", False),
        keep_limit_context=getattr(generator, "reader_limit_context", False),
    )
    for cid, card in cards.items():
        if is_paper_source(card) and cid not in selection["selected_card_ids"]:
            continue
        if not is_paper_source(card) and not (is_relevant(card) or needs_verification(card)):
            continue
        entry, record = entries.get(cid), deliveries.get(cid)
        if not isinstance(entry, dict) or not isinstance(record, dict):
            continue
        try:
            receipt, fields = record["receipt"], record["final"]
            if receipt["status"] != "verified" or (
                is_paper_source(card) and "paper_relations" not in receipt
            ):
                continue
            sources = reader_sources(card, archived.get(cid, {}))
            if entry["source_sha256"] != reader_source_hash(sources):
                continue
            replay_reader_review(
                receipt,
                fields,
                sources,
                current_provenance_check=True,
                headline_actions=getattr(generator, "reader_headline_actions", False),
            )
            if not repeated_method(fields) and all(
                reader_field(key, fields[key], sources.values()) for key in FIELDS
            ):
                return True
        except (KeyError, TypeError, ValueError):
            continue
    return False


def verify_diagram(master, generated, numbers):
    original, actual = ET.parse(master).getroot(), ET.parse(generated).getroot()
    if static_tree(original) != static_tree(actual):
        raise ValueError("fixed diagram structure changed")
    for slot in SLOTS:
        target = actual.find('.//*[@id="ids-' + slot + '"]')
        tokens = " ".join(target.itertext()).split()
        labels = expand_display_labels(tokens, len(numbers[slot]))
        if labels != numbers[slot]:
            raise ValueError("diagram labels differ from delivered positions")
    if "【A/V/P 编号】" in Path(generated).read_text(encoding="utf-8"):
        raise ValueError("diagram placeholder remains")


def export_report(report, output, manifest, stage, *, font_files=None):
    """Run the same real renderers and export checks for live and offline delivery."""
    stage("diagram")
    master = Path(__file__).parents[1] / "daily_report" / "master.svg"
    write_json(output / "numbers.json", report.diagram_numbers)
    fill(master, output / "numbers.json", output / "flow.svg")
    verify_diagram(master, output / "flow.svg", report.diagram_numbers)
    manifest["checks"]["diagram_structure_positions_numbers"] = "passed"
    manifest["diagram_fonts"] = rasterize(
        output / "flow.svg", output / "flow.png", font_files=font_files
    )
    stage("markdown")
    (output / "report.md").write_text(markdown(report), encoding="utf-8")
    stage("word")
    word(report, output / "report.docx", output / "flow.png")
    stage("export_checks")
    verify_exports(report, output)
    manifest["checks"]["markdown_word_text_sources_image"] = "passed"
    manifest["checks"]["word_font_settings"] = "passed"
    manifest["checks"]["word_figure_alignment"] = "passed"
    manifest["checks"]["page_layout"] = "not_checked_by_runtime"


def run_daily_report(
    input_path,
    output,
    generator,
    *,
    font_files=None,
    day=None,
    synthetic=False,
    collection_complete=None,
    collection_notes=None,
    analysis_failures=None,
    writing_audit=None,
    allow_legacy_analysis=False,
    direct_reader_writing=False,
    pr_candidates=None,
    select_report_body=False,
    body_history_path=None,
    source_collection_path=None,
    reader_checkpoint=None,
    paper_selection_checkpoint=None,
    paper_selection_sha256=None,
    retained_cards_recovery=False,
    priority_plan_recovery=None,
    priority_plan_recovery_sha256=None,
    verify_reader=False,
    compact_report=False,
    isolate_reader_failures=False,
):
    """No overwrite, no heuristic fallback, no publishing; failures end explicitly."""
    from sage_vllm_daily.contracts.paper_screening import (
        POLICY_SHA256,
        completion_readiness,
        selection_readiness,
    )

    completion_readiness(0, 0)  # Validate configuration before any model work.
    completion_readiness(0, 0, kind="screen")
    output = Path(output)
    if bind_output := getattr(generator, "_bind_overview_output", None):
        bind_output(output)
    output.mkdir(parents=True, exist_ok=False)
    manifest = {
        "schema_version": "daily-report-run/0.1",
        "status": "running",
        "stage": "input",
        "semantic_quality": "not_assessed",
        "checks": {},
        "timings_seconds": {},
    }
    if release_id := os.getenv("SAGE_DAILY_MODEL_RELEASE"):
        manifest["model_release"] = release_id
    started = time.monotonic()
    stage_started = started
    responses = {"schema_version": "daily-report-responses/0.3", "groups": {}, "summary": ""}

    def stage(name):
        nonlocal stage_started
        now = time.monotonic()
        manifest["timings_seconds"][manifest["stage"]] = round(now - stage_started, 6)
        manifest["stage"], stage_started = name, now
        write_json(output / "manifest.json", manifest)

    def checkpoint(kind, value):
        if kind == "phase":
            stage(value)
            return
        responses[kind] = value
        write_json(output / "responses.json", responses)

    def select_effects(card_id, payload):
        selection = generator.select_effects(card_id, payload)
        responses.setdefault("effect_selections", {})[card_id] = selection
        return selection

    def polish_entry(card_id, material):
        draft = generator.polish_entry(card_id, material)
        if draft is not None:
            responses.setdefault("entry_prose", {})[card_id] = draft
        return draft

    def polish_title(card_id, material):
        draft = generator.polish_title(card_id, material)
        if draft is not None:
            responses.setdefault("entry_titles", {})[card_id] = draft
        return draft

    def ground_pending(card_id, fields, sources):
        replacements = generator.ground_pending(card_id, fields, sources)
        if replacements:
            responses.setdefault("pending_prose", {})[card_id] = replacements
        return replacements

    diagnostics = {
        "source_input_path": str(Path(input_path).resolve()),
        "collection_notes": collection_notes or [],
        "analysis_failures": [
            f.model_dump(mode="json") if hasattr(f, "model_dump") else f
            for f in (analysis_failures or [])
        ],
        "writing_audit": writing_audit or [],
        "selection": None,
    }

    def save_diagnostics():
        write_json(output / "diagnostics.json", diagnostics)
        (output / "diagnostics.md").write_text(
            "# 运行诊断\n\n完整来源、待核实与失败记录：\n\n```json\n"
            + json.dumps(diagnostics, ensure_ascii=False, indent=2)
            + "\n```\n",
            encoding="utf-8",
        )

    def save_pending_papers(batch):
        pending = [
            item.model_dump(mode="json")
            for item in batch.pending_cards
            if item.source_type == "paper"
        ]
        if pending or paper_selection_checkpoint is not None:
            manifest["pending_papers"] = len(pending)
            if paper_selection_checkpoint is not None:
                manifest["pending_cards"] = len(batch.pending_cards)
            write_json(output / "pending-papers.json", pending)

    try:
        save_diagnostics()
        from sage_vllm_daily.contracts.stages import AnalysisFailure

        input_path = Path(input_path)
        if isolate_reader_failures and not direct_reader_writing:
            raise ValueError("Reader isolation requires direct source-bound reader writing")
        raw_input = input_path.read_bytes()
        if priority_plan_recovery is not None or priority_plan_recovery_sha256 is not None:
            from sage_vllm_daily.daily_report.model_routing import HybridModelGenerator

            if not isinstance(generator, HybridModelGenerator):
                raise ValueError("Priority recovery requires the persisted hybrid generator")
        if retained_cards_recovery:
            from sage_vllm_daily.contracts.paper_screening import validate_retained_normal_binding

            validate_retained_normal_binding(
                input_path,
                paper_selection_checkpoint,
                day=day,
                collection_path=source_collection_path,
                selection_sha256=paper_selection_sha256,
                reader_checkpoint=reader_checkpoint,
                reader_checkpoint_replay=lambda entries, deliveries, native, selection: (
                    _retained_reader_matches(
                        entries,
                        deliveries,
                        native,
                        selection,
                        day=day,
                        collection_path=source_collection_path,
                        generator=generator,
                    )
                ),
            )
        if paper_selection_sha256 is not None and paper_selection_checkpoint is None:
            raise ValueError("A paper selection checksum requires a checkpoint")
        if paper_selection_checkpoint is not None and input_path.suffix != ".jsonl":
            raise ValueError("Paper selection requires native Cards")
        inventory_path = input_path.with_name("pr-inventory.json")
        inventory = None
        if pr_candidates is None and input_path.suffix == ".jsonl" and inventory_path.is_file():
            raw_inventory = inventory_path.read_bytes()
            inventory = json.loads(raw_inventory)
            if (
                day is None
                or inventory["day"] != day.isoformat()
                or inventory["cards_sha256"] != hashlib.sha256(raw_input).hexdigest()
            ):
                raise ValueError("Merged inventory checkpoint does not match the report input")
            pr_candidates = inventory["candidates"]
            if collection_complete is None:
                collection_complete = inventory.get("collection_complete")
            if collection_notes is None:
                collection_notes = inventory.get("collection_notes")
                diagnostics["collection_notes"] = collection_notes or []
            if analysis_failures is None:
                analysis_failures = inventory["analysis_failures"]
                diagnostics["analysis_failures"] = analysis_failures
            elif diagnostics["analysis_failures"] != inventory["analysis_failures"]:
                raise ValueError("Analysis failures do not match the merged inventory checkpoint")
            (output / "pr-inventory.json").write_bytes(raw_inventory)
            manifest["pr_inventory_sha256"] = hashlib.sha256(raw_inventory).hexdigest()
        if (
            analysis_failures is None
            and paper_selection_checkpoint is not None
            and input_path.suffix == ".jsonl"
        ):
            adjacent_failures = input_path.with_name("analysis-failures.json")
            if adjacent_failures.is_file():
                analysis_failures = json.loads(adjacent_failures.read_bytes())
                diagnostics["analysis_failures"] = analysis_failures
        failures = [AnalysisFailure.model_validate(f) for f in (analysis_failures or [])]
        write_json(output / "analysis-failures.json", [f.model_dump(mode="json") for f in failures])
        manifest["analysis_failures"] = len(failures)
        raw = raw_input.decode("utf-8-sig")
        originals = None
        paper_only = False
        if input_path.suffix == ".jsonl":
            from sage_vllm_daily.schemas import (
                EvidenceCard,
                EvidenceCardV2,
                card_paper,
                card_pull_request,
                is_paper_source,
            )

            values = [json.loads(line) for line in raw.splitlines() if line.strip()]
            originals = [
                (EvidenceCardV2 if "origin" in value else EvidenceCard).model_validate(value)
                for value in values
            ]
        reader_writer = getattr(generator, "write_reader_entry", None)
        if not getattr(generator, "reader_projection", False) or allow_legacy_analysis or synthetic:
            reader_writer = None
        if source_collection_path is not None:
            from sage_vllm_daily.retrieval.storage import replay_collection

            source_collection_path = Path(source_collection_path)
            digest = hashlib.sha256(
                (source_collection_path / "manifest.json").read_bytes()
            ).hexdigest()
            if inventory is not None and inventory.get("collection_manifest_sha256") != digest:
                raise ValueError("Reader source archive differs from the original collection")
            source_collection = replay_collection(source_collection_path)
            paper_only = all(
                source.source_type == "arxiv" for source in source_collection.request.sources
            )
            diagnostics["reader_source_sha256"] = digest
        else:
            source_collection = None
        from sage_vllm_daily.daily_report.generation import ReplayGenerator

        if direct_reader_writing and (
            (inventory is None and not paper_only) or source_collection is None
        ):
            raise ValueError(
                "Direct reader writing requires the source archive and, for PR inputs, the original merged inventory"
            )
        if (
            direct_reader_writing
            and paper_only
            and (
                day is None
                or source_collection.status != "complete"
                or source_collection.request.window
                != type(source_collection.request.window).for_day(day)
                or originals is None
                or any(not is_paper_source(card) for card in originals)
            )
        ):
            raise ValueError("Direct paper writing requires the complete paper archive for the day")
        if direct_reader_writing and originals is not None:
            if not source_collection.records and not originals:
                raise ReportCheckFailed("no_valid_material", {"collection_records": 0})
            paper_versions = {
                (record.metadata.identifier, record.metadata.version)
                for record in source_collection.records
                if record.source_type == "arxiv"
            }
            if any(
                is_paper_source(card) and card_paper(card) not in paper_versions
                for card in originals
            ):
                raise ValueError(
                    "Paper card identifier or version does not match the source archive"
                )
            if paper_only and collection_complete is None:
                collection_complete = True
        verify_reader = (
            verify_reader
            or reader_checkpoint is not None
            or direct_reader_writing
            or compact_report
        )
        replayed = getattr(generator, "responses", {})
        replay_body = replayed.get("body_selection")
        replay_layout = replayed.get("report_layout")
        replay_reader = "reader_delivery" in replayed
        select_report_body = select_report_body or replay_body is not None
        if replay_layout is not None and (reader_writer is None or input_path.suffix != ".jsonl"):
            raise ValueError("Compact report requires the production reader projection")
        if verify_reader and (
            reader_writer is None
            or input_path.suffix != ".jsonl"
            or source_collection is None
            or not hasattr(generator, "audit_reader_entry")
            or (isinstance(generator, ReplayGenerator) and not replay_reader)
        ):
            raise ValueError(
                "Reader verification requires production cards and the source archive, with receipts in replay mode"
            )
        if (select_report_body or body_history_path is not None) and (
            input_path.suffix != ".jsonl" or allow_legacy_analysis or day is None
        ):
            raise ValueError("Body selection requires dated production cards.jsonl")
        if body_history_path is not None and not select_report_body:
            raise ValueError("Body history requires body selection")
        if input_path.suffix == ".jsonl":
            from sage_vllm_daily.daily_report.production import production_input
            from sage_vllm_daily.schemas import PaperEvent, RawEvent

            (output / "cards.jsonl").write_bytes(raw_input)
            if writing_audit is None:
                adjacent = Path(input_path).with_name("writing-audit.json")
                writing_audit = (
                    json.loads(adjacent.read_text("utf-8-sig")) if adjacent.exists() else []
                )
            diagnostics["writing_audit"] = writing_audit
            save_diagnostics()
            write_json(output / "writing-audit.json", writing_audit)
            manifest["writing_failures"] = sum(r.get("status") == "failed" for r in writing_audit)
            manifest["handoff_mode"] = (
                "paper_source_bound_reader"
                if direct_reader_writing and paper_only
                else "source_bound_reader"
                if direct_reader_writing
                else "legacy_analysis"
                if allow_legacy_analysis
                else "strict_writer"
            )
            reader_view = (
                bool(getattr(generator, "reader_view", False)) and not allow_legacy_analysis
            )
            if reader_view:
                responses["reader_view"] = True
            plain_chinese = reader_view and getattr(generator, "plain_chinese", False)
            if plain_chinese:
                responses["plain_chinese"] = True
            if day is None:
                raise ValueError("production cards.jsonl requires --date")
            failed_events = []
            paper_events = []
            events_path = input_path.with_name("events.jsonl")
            if failures and not allow_legacy_analysis and events_path.is_file():
                failed_ids = {failure.event_id for failure in failures}
                for line in events_path.read_text("utf-8-sig").splitlines():
                    if line.strip():
                        event = json.loads(line)
                        if event.get("source_type") == "arxiv":
                            paper_event = PaperEvent.model_validate(event)
                            # Keep every original row until the archive has established
                            # which version and which single source event own the failure.
                            paper_events.append(event)
                            subject_id = f"arxiv:{paper_event.arxiv_id}@{paper_event.version}"
                            failure_id = (
                                subject_id if subject_id in failed_ids else paper_event.event_id
                            )
                            if failure_id in failed_ids:
                                failed_events.append((failure_id, paper_event))
                        elif pr_candidates is None and event["event_id"] in failed_ids:
                            failed_events.append(
                                (event["event_id"], RawEvent.model_validate(event))
                            )
                (output / events_path.name).write_text(
                    "".join(event.model_dump_json() + "\n" for _, event in failed_events),
                    encoding="utf-8",
                )
            paper_selection = None
            paper_coverage = None
            if paper_selection_checkpoint is not None:
                from sage_vllm_daily.contracts.paper_screening import (
                    analysis_failure_coverage,
                    validate_selection,
                )
                from sage_vllm_daily.operators.search._paper_screen_sources import (
                    make_source_snapshot_replay,
                )
                from sage_vllm_daily.orchestration.source_review import (
                    _fulltext_title,
                    read_source_supplement,
                )

                if (
                    day is None
                    or source_collection_path is None
                    or not direct_reader_writing
                    or synthetic
                    or allow_legacy_analysis
                ):
                    raise ValueError("Paper selection requires dated native source-bound assembly")
                selection_path = Path(paper_selection_checkpoint)
                if selection_path.is_symlink() or not selection_path.is_file():
                    raise ValueError("Paper selection must be a regular checkpoint")
                selection_raw = selection_path.read_bytes()
                selection_digest = hashlib.sha256(selection_raw).hexdigest()
                if (
                    paper_selection_sha256 is not None
                    and selection_digest != paper_selection_sha256
                ):
                    raise ValueError("Paper selection checksum differs from the scheduled attempt")
                selection_value = json.loads(selection_raw)
                native_paper_ids = {card.card_id for card in originals if is_paper_source(card)}
                missing_papers = sorted(
                    set(selection_value.get("selected_card_ids", [])) - native_paper_ids
                )
                diagnostics["missing_paper_ids"] = [
                    cid
                    for cid in missing_papers
                    if re.fullmatch(r"arxiv:(?:\d{4}\.\d{4,5}|[a-z][a-z.-]*/\d{7})@v[1-9]\d*", cid)
                ]
                if (
                    missing_papers
                    and selection_value.get("mode") == "normal"
                    and all(
                        input_path.with_name(name).is_file()
                        for name in (
                            "manifest.json",
                            "analysis-receipts.json",
                            "events.jsonl",
                        )
                    )
                ):
                    paper_coverage = analysis_failure_coverage(
                        input_path,
                        selection_path,
                        day=day,
                        collection_path=source_collection_path,
                    )
                    write_json(output / "paper-failure-coverage.json", paper_coverage)
                paper_selection = validate_selection(
                    selection_path,
                    input_path,
                    day=day,
                    collection_path=source_collection_path,
                    source_snapshot_replay=make_source_snapshot_replay(
                        source_supplement_reader=read_source_supplement,
                        title_normalizer=_fulltext_title,
                    ),
                    coverage_disposition=paper_coverage,
                )
                if paper_selection.get("policy_sha256", POLICY_SHA256) != POLICY_SHA256:
                    raise ValueError("Paper selection requires the current domain policy")
                if any(
                    row.get("decision_policy_sha256", POLICY_SHA256) != POLICY_SHA256
                    for row in paper_selection.get("decisions", [])
                ):
                    raise ValueError(
                        "Paper selection contains decisions requiring domain rescreening"
                    )
                manifest["paper_screen_readiness"] = selection_readiness(paper_selection)
                manifest["paper_screen_pending"] = len(paper_selection["pending_card_ids"])
                manifest["review_checklist"] = [
                    {
                        "card_id": row["card_id"],
                        "stage": "paper_screen",
                        "status": "needs_review",
                        "reason": row["reason"],
                        "boundary": row["boundary"],
                    }
                    for row in paper_selection.get("decisions", [])
                    if row["status"] == "pending"
                ]
                if selection_path.read_bytes() != selection_raw:
                    raise ValueError("Paper selection changed while loading")
                if (
                    input_path.read_bytes() != raw_input
                    or hashlib.sha256(
                        (source_collection_path / "manifest.json").read_bytes()
                    ).hexdigest()
                    != digest
                ):
                    raise ValueError(
                        "Paper selection native input or archive changed while loading"
                    )
                (output / "paper-selection.json").write_bytes(selection_raw)
                manifest["paper_selection_sha256"] = selection_digest
                manifest["paper_selection"] = {
                    "mode": paper_selection["mode"],
                    "eligible": len(paper_selection["eligible_card_ids"]),
                    "selected": len(paper_selection["selected_card_ids"]),
                    "excluded": len(paper_selection["excluded_card_ids"]),
                    "pending": len(paper_selection["pending_card_ids"]),
                }
                manifest["checks"]["paper_high_value_selection"] = "passed"
                responses["paper_selection_sha256"] = selection_digest
                diagnostics["paper_selection_checkpoint"] = str(selection_path.resolve())
                diagnostics["failed_paper_ids"] = diagnostics["missing_paper_ids"]
                manifest["failed_paper_ids"] = diagnostics["failed_paper_ids"]
                conflict_ids = [
                    card.card_id
                    for card in originals
                    if card.card_id in paper_selection["selected_card_ids"]
                    and not card.analysis.relevant
                ]
                manifest["paper_coverage"] = {
                    "selected": len(paper_selection["selected_card_ids"]),
                    "ready": 0,
                    "pending": len(paper_selection["selected_card_ids"]),
                    "conflict": len(conflict_ids),
                }
                diagnostics["paper_coverage"] = manifest["paper_coverage"]
                diagnostics["paper_conflict_ids"] = conflict_ids
            body_history = {}
            unscreened_paper_failures = ()
            if direct_reader_writing and paper_selection is None:
                native_versions = {card_paper(card) for card in originals if is_paper_source(card)}
                missing_versions = paper_versions - native_versions
                if paper_versions:
                    manifest["legacy_archive_paper_ids"] = sorted(
                        f"arxiv:{identifier}@{version}" for identifier, version in paper_versions
                    )
                if missing_versions or any(row.event_id.startswith("arxiv:") for row in failures):
                    from sage_vllm_daily.contracts.paper_failures import (
                        legacy_paper_failure_scope,
                        legacy_paper_records,
                    )

                    (paper_source,) = (
                        source
                        for source in source_collection.request.sources
                        if source.source_type == "arxiv"
                    )
                    archive_papers = legacy_paper_records(
                        record.model_dump(mode="json")
                        for record in source_collection.records
                        if record.source_type == "arxiv"
                    )
                    scope = legacy_paper_failure_scope(
                        archive_papers,
                        [card.model_dump(mode="json") for card in originals],
                        paper_events,
                        [failure.model_dump(mode="json") for failure in failures],
                        date_basis=paper_source.date_basis,
                        day=day.isoformat(),
                    )
                    unscreened_paper_failures = scope["unscreened_failed_item_ids"]
                    write_json(
                        output / "legacy-paper-failure-scope.json",
                        {
                            "schema_version": "legacy-paper-failure-scope/1",
                            "collection_manifest_sha256": diagnostics["reader_source_sha256"],
                            "date_basis": paper_source.date_basis,
                            "records": archive_papers,
                            **scope,
                        },
                    )
            if select_report_body:
                from collections import Counter

                from sage_vllm_daily.daily_report.body_selection import BodyPlan, select_body
                from sage_vllm_daily.operators.search.editorial import POLICY_V2, read_history

                body_history = read_history(body_history_path, day, policy=POLICY_V2)
                manifest["body_history_supplied"] = body_history_path is not None
                stage("body_selection")

                def plan_body(rows):
                    if replay_body is not None:
                        plan = BodyPlan.model_validate(replay_body)
                    else:
                        judge = getattr(generator, "judge_body", None)
                        if judge is None:
                            raise ValueError("Report generator does not support body selection")
                        plan = select_body(rows, judge)
                    value = plan.model_dump(mode="json")
                    write_json(output / "body-selection.json", value)
                    responses["body_selection"] = value
                    manifest["body_dispositions"] = dict(Counter(d.action for d in plan.decisions))
                    return plan

            batch, selection = production_input(
                originals,
                day,
                synthetic=synthetic,
                collection_complete=collection_complete,
                collection_notes=collection_notes,
                writing_audit=writing_audit,
                allow_legacy_analysis=allow_legacy_analysis,
                direct_reader_writing=direct_reader_writing,
                pr_candidates=pr_candidates,
                analysis_failures=failures,
                failed_events=failed_events,
                unscreened_paper_ids=unscreened_paper_failures,
                select_effects=select_effects if hasattr(generator, "select_effects") else None,
                polish_entry=polish_entry if hasattr(generator, "polish_entry") else None,
                ground_pending=ground_pending if hasattr(generator, "ground_pending") else None,
                polish_title=(
                    polish_title
                    if reader_writer is None and hasattr(generator, "polish_title")
                    else None
                ),
                reader_view=reader_view,
                plain_chinese=plain_chinese,
                edit_pending=reader_writer is None,
                select_body=plan_body if select_report_body else None,
                body_history=body_history,
                paper_selected_card_ids=(
                    paper_selection["selected_card_ids"] if paper_selection is not None else None
                ),
                paper_failure_coverage=paper_coverage,
            )
            write_json(output / "selection.json", selection.model_dump(mode="json"))
            write_json(
                output / "pending.json",
                [e.model_dump(mode="json") for e in selection.pending_entries],
            )
            write_json(output / "event-chains.json", selection.event_chains)
            manifest["pending_cards"] = (
                len(selection.pending_entries)
                if allow_legacy_analysis
                else len(batch.pending_cards)
            )
            manifest["selected_cards"] = len(batch.cards)
            manifest["review_status"] = "needs_review"
            save_pending_papers(batch)
        else:
            batch = DailyReportInput.model_validate_json(raw)
            manifest["handoff_mode"] = "legacy_typed_input"
            if batch.pr_outcomes is not None and not batch.pending_cards:
                from sage_vllm_daily.daily_report.production import pending_display_card

                batch.pending_cards = [
                    pending_display_card(candidate=row.candidate)
                    for row in batch.pr_outcomes
                    if row.status == "pending"
                ]
            if failures:
                warning = f"初始分析失败 {len(failures)} 项；仅覆盖本次输入材料，不代表全量更新，仍需人工审核。"
                batch.coverage_notice = "\n\n".join(filter(None, [batch.coverage_notice, warning]))
        from sage_vllm_daily.daily_report.titles import prepare_batch

        if prepare_models := getattr(generator, "prepare", None):
            stage("model_routing")
            # Keep arXiv writing on Flash and reserve priority slots for visible PRs.
            # Typed JSON already delivers prose, so it needs synthesis only.
            visible_ids = {card.card_id for card in adapt_cards(batch)}
            candidates = (
                [
                    raw_card
                    for original, raw_card in zip(originals, values, strict=True)
                    if original.card_id in visible_ids and card_pull_request(original) is not None
                ]
                if input_path.suffix == ".jsonl"
                else []
            )
            recovery_options = {}
            if priority_plan_recovery is not None or priority_plan_recovery_sha256 is not None:
                recovery_options = {
                    "day": day,
                    "priority_plan_recovery": priority_plan_recovery,
                    "priority_plan_recovery_sha256": priority_plan_recovery_sha256,
                }
            prepare_models(candidates, **recovery_options)
            write_json(
                output / "model-routing.json",
                {
                    "priority_plan": generator.priority_plan,
                    "requests": generator.routes,
                },
            )

        reader_audit_sources = {}
        if isinstance(generator, ModelGenerator):
            generator.reader_candidate_sink = lambda records: write_json(
                output / "reader-candidates.json", records
            )
        publication_receipts = {}
        unresolved_locations = set()
        if reader_writer is not None and Path(input_path).suffix == ".jsonl":
            from sage_vllm_daily.daily_report.benchmarks import protected_benchmark
            from sage_vllm_daily.daily_report.reader import (
                FIELDS,
                apply_reader_projection,
                archived_reader_sources,
                paragraph,
                reader_field,
                reader_placement_chapter,
                reader_publication_decisions,
                reader_publication_sources,
                reader_source_hash,
                repeated_method,
            )
            from sage_vllm_daily.daily_report.reader_delivery import (
                ReaderReviewProtocol,
                checkpoint_reader_evidence,
                rejected_reader_claims,
                replay_reader_review,
                validate_reader_evidence,
            )

            write_json(output / "projection-input.json", batch.model_dump(mode="json"))
            stage("reader_projection")
            responses["reader_entries"] = {}
            diagnostics["reader_benchmarks"] = {}
            original_cards = {card.card_id: card for card in originals}
            keep_limit_context = getattr(generator, "reader_limit_context", False)
            if keep_limit_context:
                responses["reader_limit_context"] = True
            archived = archived_reader_sources(
                source_collection,
                day,
                original_cards,
                keep_dispatch=getattr(generator, "reader_dispatch_evidence", False),
                keep_limit_context=keep_limit_context,
            )
            protect_benchmarks = not isinstance(generator, ReplayGenerator)
            audit_reader = getattr(generator, "audit_reader_entry", None)
            if (
                not (verify_reader or replay_layout is not None or replay_reader)
                or (
                    isinstance(generator, ReplayGenerator)
                    and "reader_delivery" not in generator.responses
                )
                or (not isinstance(generator, ReplayGenerator) and source_collection is None)
            ):
                audit_reader = None
            if audit_reader is not None:
                responses["reader_delivery"] = {}
                if not isinstance(generator, ReplayGenerator):
                    generator.source_bound_overview = True
            resume_writer = (
                getattr(generator, "draft_reader_entry", None) if audit_reader is not None else None
            )
            resume_review = getattr(generator, "resume_reader_review", None)
            paper_plans = {}

            def paper_evidence(card_id, sources):
                card = original_cards.get(card_id)
                if (
                    not direct_reader_writing
                    or not isinstance(card, EvidenceCard)
                    or not is_paper_source(card)
                    or not isinstance(generator, ModelGenerator)
                ):
                    return None
                digest = reader_source_hash(sources)
                saved = paper_plans.get(card_id)
                if saved is None or saved[0] != digest:
                    evidence, _ = checkpoint_reader_evidence(cached_reviews.get(card_id), sources)
                    if evidence is not None:
                        evidence = validate_reader_evidence(evidence, sources)
                    else:
                        evidence = generator.plan_reader_evidence(card_id, sources)
                    saved = (digest, evidence)
                    paper_plans[card_id] = saved
                return saved[1]

            cached_entries, cached_reviews = {}, {}
            if reader_checkpoint is not None:
                if source_collection is None or audit_reader is None:
                    raise ValueError("Reader checkpoints require source-bound reader verification")
                checkpoint_path = Path(reader_checkpoint)
                if not checkpoint_path.is_dir():
                    raise ValueError("Reader checkpoint directory does not exist")
                for filename, target in (
                    ("reader-entries.json", cached_entries),
                    ("reader-delivery.json", cached_reviews),
                ):
                    candidate = checkpoint_path / filename
                    if candidate.exists():
                        value = json.loads(candidate.read_text(encoding="utf-8-sig"))
                        if not isinstance(value, dict):
                            raise ValueError("Invalid reader checkpoint records")
                        target.update(value)
                if paper_selection_checkpoint is not None:
                    active_ids = {row["card_id"] for row in batch.cards} | {
                        row.card_id for row in batch.pending_cards
                    }
                    cached_entries = {
                        key: value for key, value in cached_entries.items() if key in active_ids
                    }
                    cached_reviews = {
                        key: value for key, value in cached_reviews.items() if key in active_ids
                    }
                diagnostics["reader_checkpoint"] = str(checkpoint_path.resolve())
                manifest["reader_reused_drafts"] = manifest["reader_reused_reviews"] = 0
                manifest["reader_reused_fields"] = 0
                if cached_entries:
                    write_json(output / "reader-entries.json", cached_entries)
                if cached_reviews:
                    write_json(output / "reader-delivery.json", cached_reviews)

            def reusable_review(card_id, sources):
                record = cached_reviews.get(card_id)
                if not isinstance(record, dict):
                    return None
                try:
                    if record["receipt"]["status"] != "verified":
                        return None
                    from sage_vllm_daily.schemas import is_paper_source

                    if (
                        direct_reader_writing
                        and is_paper_source(original_cards.get(card_id))
                        and "paper_relations" not in record["receipt"]
                    ):
                        return None
                    fields = record["final"]
                    replay_reader_review(
                        record["receipt"],
                        fields,
                        sources,
                        current_provenance_check=True,
                        headline_actions=getattr(generator, "reader_headline_actions", False),
                    )
                    if repeated_method(fields) or not all(
                        reader_field(key, fields[key], sources.values()) for key in FIELDS
                    ):
                        return None
                except (KeyError, TypeError, ValueError):
                    return None
                return record

            def write_reader(card_id, sources):
                def draft(*, existing=None):
                    evidence = paper_evidence(card_id, sources)
                    if evidence is not None:
                        return generator.draft_reader_entry(
                            card_id, sources, existing=existing, evidence=evidence
                        )
                    if existing is not None and isinstance(generator, ModelGenerator):
                        return reader_writer(card_id, sources, existing=existing)
                    return reader_writer(card_id, sources)

                cached = reusable_review(card_id, sources)
                checkpoint = cached_reviews.get(card_id)
                previous = checkpoint.get("receipt") if isinstance(checkpoint, dict) else None
                entry = cached_entries.get(card_id, {})
                if not isinstance(entry, dict):
                    entry = {}
                reused = cached is not None
                sources_sha256 = reader_source_hash(sources)
                if cached is not None:
                    fields = dict(cached["final"])
                elif (
                    isinstance(generator, ModelGenerator)
                    and isinstance(previous, dict)
                    and previous.get("status") == "needs_revision"
                    and previous.get("local_repair_issues")
                    and rejected_reader_claims(checkpoint, sources)
                ):
                    # Restart writing after an exhausted local repair, while keeping the
                    # failed review available to the independent audit below.
                    fields = dict(draft())
                    manifest["reader_regenerated_after_rejection"] = (
                        manifest.get("reader_regenerated_after_rejection", 0) + 1
                    )
                elif entry.get("source_sha256") == sources_sha256 and isinstance(
                    entry.get("fields"), dict
                ):
                    seed = {}
                    for key in FIELDS:
                        saved = entry["fields"].get(key)
                        if not isinstance(saved, str):
                            continue
                        text = paragraph(saved, sources.values())
                        if reader_field(key, text, sources.values()):
                            seed[key] = text
                    if repeated_method(seed):
                        seed.pop("optimization")
                    if len(seed) == len(FIELDS):
                        fields, reused = seed, True
                    elif seed and resume_writer is not None:
                        fields = dict(
                            draft(existing=seed)
                            if paper_evidence(card_id, sources) is not None
                            else resume_writer(card_id, sources, existing=seed)
                        )
                        if not all(fields.get(key) for key in FIELDS):
                            if isinstance(generator, ModelGenerator):
                                fields = dict(draft(existing=fields))
                            else:
                                fields = dict(draft()) | fields
                        manifest["reader_reused_fields"] += sum(
                            fields.get(key) == text for key, text in seed.items()
                        )
                    else:
                        fields = dict(draft())
                else:
                    fields = dict(draft())
                if reused:
                    manifest["reader_reused_drafts"] = manifest.get("reader_reused_drafts", 0) + 1
                if (benchmark := protected_benchmark(sources)) and (
                    protect_benchmarks or fields.get("effects_and_limits") == benchmark.render()
                ):
                    fields["effects_and_limits"] = benchmark.render()
                    diagnostics["reader_benchmarks"][card_id] = {
                        "metric": benchmark.metric,
                        "condition": benchmark.condition,
                        "readings": benchmark.readings,
                        "limit": benchmark.limit,
                        "sources": [ref.model_dump(mode="json") for ref in benchmark.sources],
                    }
                responses["reader_entries"][card_id] = {
                    "source_sha256": sources_sha256,
                    "fields": fields,
                }
                from sage_vllm_daily.daily_report.reader import reader_field_assessment

                record = responses["reader_entries"][card_id]
                record["assessment"] = {
                    key: reader_field_assessment(key, fields.get(key), sources.values())
                    for key in FIELDS
                }
                record["omitted_source_blocks"] = getattr(sources, "omitted_blocks", [])
                # Custom/offline writers also retain their complete unfiltered return.
                if not isinstance(generator, ModelGenerator):
                    if not hasattr(generator, "reader_candidates"):
                        generator.reader_candidates = {}
                    generator.reader_candidates[card_id] = fields
                    write_json(output / "reader-candidates.json", generator.reader_candidates)
                write_json(
                    output / "reader-entries.json", cached_entries | responses["reader_entries"]
                )
                return fields

            def audit_entry(card_id, fields, sources):
                reader_audit_sources[card_id] = sources
                cached = reusable_review(card_id, sources)
                if cached is not None and fields == cached["final"]:
                    final, receipt = dict(cached["final"]), cached["receipt"]
                    manifest["reader_reused_reviews"] += 1
                elif (
                    resume_review is not None
                    and card_id in cached_reviews
                    and paper_evidence(card_id, sources) is None
                ):
                    final, receipt = resume_review(
                        card_id, fields, sources, cached_reviews[card_id]
                    )
                else:
                    evidence = paper_evidence(card_id, sources)
                    final, receipt = (
                        audit_reader(
                            card_id,
                            fields,
                            sources,
                            evidence=evidence,
                            prior_claims=rejected_reader_claims(
                                cached_reviews.get(card_id), sources
                            ),
                        )
                        if evidence is not None
                        else audit_reader(card_id, fields, sources)
                    )
                from sage_vllm_daily.schemas import is_paper_source

                if not isinstance(final, dict) or not isinstance(receipt, dict):
                    raise ReaderReviewProtocol("reader_review_wire_shape")
                if (
                    direct_reader_writing
                    and is_paper_source(original_cards.get(card_id))
                    and receipt.get("status") == "verified"
                ):
                    from sage_vllm_daily.daily_report.relation_audit import (
                        DIMENSIONS,
                        RelationAuditError,
                        validate_relation_audit,
                    )

                    relation = receipt.get("paper_relations")
                    if relation is None:
                        if not isinstance(generator, ModelGenerator):
                            raise RelationAuditError("paper_relation_missing_receipt")
                        relation = generator.audit_paper_relations(card_id, final, sources)
                    validate_relation_audit(relation, final, sources)
                    receipt["paper_relations"] = relation
                    if relation["status"] != "verified":
                        receipt["status"] = "needs_revision"
                        for key, check in relation["checks"].items():
                            if check["verdict"] not in {"supported", "not_applicable"}:
                                field = DIMENSIONS[key]
                                receipt["fields"][field]["ok"] = False
                                receipt["fields"][field]["note"] = check["reason"]
                if isinstance(generator, ModelGenerator) and receipt["status"] == "verified":
                    receipt = generator.resolve_upstream_alerts(
                        card_id,
                        receipt,
                        final,
                        sources,
                        upstream_card=original_cards.get(card_id),
                    )
                responses["reader_delivery"][card_id] = {
                    "draft_sha256": reader_source_hash(fields),
                    "final": final,
                    "receipt": receipt,
                }
                from sage_vllm_daily.daily_report.reader import reader_field_assessment

                responses["reader_delivery"][card_id]["assessment"] = {
                    key: reader_field_assessment(key, final.get(key), sources.values())
                    for key in FIELDS
                }
                try:
                    publication_receipts[card_id] = receipt_from_native(
                        receipt, final, sources, upstream_card=original_cards.get(card_id)
                    )
                except (KeyError, TypeError, ValueError):
                    publication_receipts[card_id] = receipt_from_native(
                        {
                            "status": "unverified",
                            "validator_version": READER_VALIDATOR_VERSION,
                            "source_sha256": reader_source_hash(sources),
                            "fields_sha256": reader_source_hash(final),
                            "reason": "format",
                        },
                        final,
                        sources,
                        upstream_card=original_cards.get(card_id),
                    )
                previous = cached_reviews.get(card_id)
                placement = previous.get("placement") if isinstance(previous, dict) else None
                if isinstance(placement, dict) and placement.get("status") != "unconfirmed":
                    try:
                        reader_placement_chapter(placement, sources)
                    except (TypeError, ValueError):
                        pass
                    else:
                        responses["reader_delivery"][card_id]["placement"] = placement
                write_json(
                    output / "reader-delivery.json", cached_reviews | responses["reader_delivery"]
                )
                manifest["reader_entries_completed"] = len(responses["reader_delivery"])
                write_json(output / "manifest.json", manifest)
                return final

            def record_reader_failure(card_id, failure):
                fields = responses["reader_entries"].get(card_id, {}).get("fields", {})
                responses.setdefault("reader_delivery", {})[card_id] = {
                    "final": fields,
                    "receipt": {
                        **failure,
                        "status": "unverified",
                        "reason": failure["error_code"],
                        "fields_sha256": reader_source_hash(fields),
                    },
                }
                diagnostics.setdefault("reader_blockers", {})[card_id] = failure
                write_json(
                    output / "reader-delivery.json", cached_reviews | responses["reader_delivery"]
                )
                save_diagnostics()

            blockers = apply_reader_projection(
                batch,
                original_cards,
                archived,
                write_reader,
                protect_benchmarks=protect_benchmarks,
                audit=audit_entry if audit_reader is not None else None,
                isolate_paper_failures=direct_reader_writing
                and (
                    (paper_only is False and pr_candidates is not None)
                    or paper_selection is not None
                ),
                replayed_paper_failures={
                    card_id: {
                        "source_sha256": entry["source_sha256"],
                        "error_code": entry["error_code"],
                    }
                    for card_id, entry in replayed.get("reader_entries", {}).items()
                    if isinstance(entry, dict) and "error_code" in entry
                },
                isolate_entry_failures=direct_reader_writing or isolate_reader_failures,
                selected_paper_ids=paper_selection["selected_card_ids"] if paper_selection else (),
                on_entry_failure=record_reader_failure,
            )
            diagnostics["reader_blockers"] = blockers
            if direct_reader_writing or isolate_reader_failures:
                manifest["reader_failure_policy"] = "isolate"
                for card_id, blocker in blockers.items():
                    entry = responses["reader_entries"].get(
                        card_id, replayed.get("reader_entries", {}).get(card_id, {})
                    )
                    responses["reader_entries"][card_id] = {
                        **entry,
                        "source_sha256": blocker.get("source_sha256", entry.get("source_sha256")),
                        "error_code": blocker.get("error_code", "format"),
                    }
            if blockers:
                diagnostics["reader_writer_findings"] = [
                    row
                    for row in getattr(generator, "fallbacks", [])
                    if row.get("stage", "").removeprefix("reader-entry:") in blockers
                ]
            save_diagnostics()
            write_json(output / "reader-entries.json", responses["reader_entries"])
            if audit_reader is not None:
                write_json(output / "reader-delivery.json", responses["reader_delivery"])
            if direct_reader_writing:
                from sage_vllm_daily.daily_report.draft_delivery import retain_written_drafts

                draft_readiness = retain_written_drafts(
                    batch,
                    responses["reader_entries"],
                    responses.get("reader_delivery", {}),
                    expected_ids=paper_selection["selected_card_ids"] if paper_selection else (),
                    failures=failures,
                    unscreened_failed_ids=unscreened_paper_failures,
                )
                manifest["automation_readiness"] = draft_readiness
            elif blockers and not isolate_reader_failures:
                raise ReportCheckFailed("reader_fields_incomplete", {"entries": blockers})
            if direct_reader_writing:
                confirm_location = getattr(generator, "confirm_reader_section", None)
                if confirm_location is not None:
                    stage("reader_placement")
                failed_sections = {failure.event_id: failure.report_section for failure in failures}
                placements = {}
                for item in batch.pending_cards if batch.pending_in_body else ():
                    card_id = item.card_id
                    if (
                        item.source_type == "paper"
                        or card_id not in reader_audit_sources
                        or (
                            batch.reader_ready_ids is not None
                            and card_id not in batch.reader_ready_ids
                        )
                    ):
                        continue
                    card = original_cards.get(card_id)
                    assignment = (
                        card.report_section if card is not None else failed_sections.get(card_id)
                    )
                    if assignment is not None and assignment.status == "confirmed":
                        continue
                    sources = reader_audit_sources[card_id]
                    prior = (
                        replayed.get("reader_delivery", {}).get(card_id, {})
                        if replay_reader
                        else (cached_reviews.get(card_id, {}))
                    )
                    receipt = prior.get("placement") if isinstance(prior, dict) else None
                    chapter = None
                    if isinstance(receipt, dict) and receipt.get("status") == "unconfirmed":
                        if replay_reader:
                            if receipt.get("source_sha256") != reader_source_hash(sources):
                                raise ValueError("Reader placement replay uses different evidence")
                            unresolved_locations.add(card_id)
                            responses["reader_delivery"][card_id]["placement"] = receipt
                        receipt = None
                    if receipt is not None:
                        try:
                            chapter = reader_placement_chapter(receipt, sources)
                        except (TypeError, ValueError):
                            if replay_reader:
                                raise
                    if chapter is None and confirm_location is not None:
                        candidate = (
                            assignment.section_id
                            if assignment and assignment.status == "proposed"
                            else None
                        )
                        try:
                            receipt = confirm_location(
                                card_id,
                                item.content.original_title or item.content.title_zh,
                                sources,
                                candidate=candidate if candidate != "papers" else None,
                            )
                        except (HarnessError, ReportModelUnavailable, ValueError):
                            receipt = None
                        if receipt is not None:
                            chapter = reader_placement_chapter(receipt, sources)
                        else:
                            unresolved_locations.add(card_id)
                            responses["reader_delivery"][card_id]["placement"] = {
                                "status": "unconfirmed",
                                "source_sha256": reader_source_hash(sources),
                            }
                    if chapter is not None:
                        item.content = item.content.model_copy(
                            update={
                                "chapter": chapter,
                                "diagram_nodes": [chapter],
                                "location_basis": "reader_verified",
                            }
                        )
                        placements[card_id] = receipt
                        responses["reader_delivery"][card_id]["placement"] = receipt
                    if chapter is not None or card_id in unresolved_locations:
                        write_json(
                            output / "reader-delivery.json",
                            cached_reviews | responses["reader_delivery"],
                        )
                if placements or unresolved_locations or confirm_location is not None:
                    diagnostics["reader_placement_unresolved"] = sorted(unresolved_locations)
                    manifest["reader_placements_verified"] = len(placements)
        batch = prepare_batch(batch, polish_title if hasattr(generator, "polish_title") else None)
        if replay_layout is not None:
            from sage_vllm_daily.daily_report.layout import FIELDS as BRIEF_FIELDS
            from sage_vllm_daily.daily_report.layout import (
                LayoutPlan,
                apply_layout,
                layout_rows,
            )
            from sage_vllm_daily.daily_report.reader_delivery import (
                reader_key_facts,
                replay_reader_review,
            )

            stage("report_layout")
            rows = layout_rows(batch)
            original_review = responses.get("reader_delivery", {})
            # Preserve the exact assembly inputs recorded by older response bundles.
            layout = LayoutPlan.model_validate(replay_layout)
            brief_records = replayed.get("brief_delivery", {})
            if brief_records.keys() != {
                item.id
                for item in layout.decisions
                if item.brief_outcome in {"compressed", "compression_unverified"}
            }:
                raise ValueError("Brief review records do not match the layout")
            shortened = {}
            for card_id, record in brief_records.items():
                original = original_review[card_id]
                if record["original_sha256"] != original["receipt"]["fields_sha256"]:
                    raise ValueError("Brief replay uses a different original draft")
                final = record["final"]
                if final is None:
                    continue
                receipt = record["receipt"]
                replay_reader_review(receipt, final, reader_audit_sources[card_id])
                if (
                    receipt["status"] != "verified"
                    or original["receipt"]["status"] != "verified"
                    or final["title_zh"] != original["final"]["title_zh"]
                    or not set(reader_key_facts(original["receipt"]))
                    <= set(reader_key_facts(receipt))
                ):
                    raise ValueError("Brief lacks original fact coverage")
                shortened[card_id] = {key: final[key] for key in BRIEF_FIELDS}
            apply_layout(batch, rows, layout, shortened=shortened)
            layout_value = layout.model_dump(mode="json")
            responses["report_layout"] = layout_value
            write_json(output / "report-layout.json", layout_value)
            if brief_records:
                responses["brief_delivery"] = brief_records
                write_json(output / "brief-delivery.json", brief_records)
            manifest["brief_entries"] = sum(item.lane == "brief" for item in layout.decisions)
            manifest["brief_compressed"] = len(shortened)
            manifest["brief_retained_main"] = sum(
                item.brief_outcome in {"source_unverified", "compression_unverified"}
                for item in layout.decisions
            )
            manifest["layout_unresolved"] = sum(
                item.status == "unresolved" for item in layout.decisions
            )
        if Path(input_path).suffix == ".jsonl":
            diagnostics["selection"] = selection.model_dump(mode="json")
        publication = None
        if "reader_delivery" in responses:
            # Final release check runs AFTER title normalization and layout and
            # BEFORE candidate-outcomes. Never remint a receipt for changed prose.
            current_sources = reader_publication_sources(
                batch,
                original_cards,
                archived,
                isolate=direct_reader_writing or isolate_reader_failures,
            )
            for card_id, brief in responses.get("brief_delivery", {}).items():
                if brief.get("final") is not None:
                    publication_receipts[card_id] = receipt_from_native(
                        brief["receipt"],
                        brief["final"],
                        current_sources.get(card_id, {}),
                        upstream_card=original_cards.get(card_id),
                    )
            for card_id, receipt in replayed.get("reader_receipts", {}).items():
                if card_id in current_sources and card_id not in diagnostics.get(
                    "reader_blockers", {}
                ):
                    publication_receipts[card_id] = ReaderReceipt.model_validate(receipt)
            publication = reader_publication_decisions(
                batch,
                original_cards,
                current_sources,
                publication_receipts,
                failures={
                    key: row.get("error_code", "format")
                    for key, row in diagnostics.get("reader_blockers", {}).items()
                },
            )
            responses["reader_receipts"] = {
                key: receipt.model_dump(mode="json")
                for key, receipt in publication_receipts.items()
            }
            manifest["publication_decision"] = publication.model_dump(mode="json")
            if direct_reader_writing:
                batch.reader_ready_ids = [row.item_id for row in publication.ready_items]
                paper_ids = {cid for cid, card in original_cards.items() if is_paper_source(card)}
                paper_ids.update((paper_selection or {}).get("selected_card_ids", []))
                pending_paper_ids = {row.item_id for row in publication.missing_items} & paper_ids
                manifest["pending_papers"] = len(pending_paper_ids)
                all_entries = adapt_cards(
                    batch.model_copy(update={"reader_ready_ids": None, "reader_draft_ids": None})
                )
                write_json(
                    output / "pending-papers.json",
                    [
                        item.model_dump(mode="json")
                        for item in all_entries
                        if item.card_id in pending_paper_ids
                    ],
                )
                diagnostics["reader_pending_papers"] = sorted(pending_paper_ids)
            write_json(output / "reader-receipts.json", responses["reader_receipts"])
            write_json(output / "publication-decisions.json", manifest["publication_decision"])
            if not direct_reader_writing and (
                isolate_reader_failures or paper_selection is not None
            ):
                batch.reader_ready_ids = [row.item_id for row in publication.ready_items]
                manifest["selected_cards"] = len(adapt_cards(batch))
        if paper_selection_checkpoint is not None and "paper_coverage" in manifest:
            selected_papers = set(paper_selection["selected_card_ids"])
            ready_papers = (
                selected_papers & {row.item_id for row in publication.ready_items}
                if publication
                else set()
            )
            manifest["paper_coverage"].update(
                ready=len(ready_papers),
                pending=len(selected_papers - ready_papers),
            )
            diagnostics["paper_coverage"] = manifest["paper_coverage"]
        save_diagnostics()
        if batch.pr_outcomes is not None:
            outcomes = batch.pr_outcomes
            if direct_reader_writing:
                # The input records upstream handoff. The output ledger follows the
                # verified prose that will actually be displayed.
                manifest["upstream_pending_cards"] = sum(
                    row.status == "pending" for row in outcomes
                )
                outcomes = project_candidate_outcomes(
                    outcomes,
                    publication,
                    item_ids_by_work={
                        item.work_id: item.card_id
                        for item in adapt_cards(batch.model_copy(update={"reader_ready_ids": None}))
                    },
                )
            write_json(
                output / "candidate-outcomes.json",
                [row.model_dump(mode="json") for row in outcomes],
            )
            manifest["candidate_coverage"] = {
                "total": len(outcomes),
                **{
                    status: sum(row.status == status for row in outcomes)
                    for status in ("included", "pending", "excluded")
                },
            }
            manifest["pending_cards"] = (
                manifest["candidate_coverage"]["pending"]
                + manifest.get("pending_papers", 0)
                + manifest.get("paper_screen_pending", 0)
            )
        manifest["synthetic"] = batch.synthetic
        fingerprint = input_hash(batch)
        manifest["input_sha256"] = fingerprint
        responses["input_sha256"] = fingerprint
        write_json(output / "input.json", batch.model_dump(mode="json"))
        cards = adapt_cards(batch)
        if direct_reader_writing:
            manifest["selected_cards"] = len(cards)
        if "reader_delivery" in responses:
            decisions = responses["reader_delivery"]
            counts = dict.fromkeys(("verified", "needs_revision", "unverified"), 0)
            for card in cards:
                decision = decisions.get(card.card_id)
                brief = responses.get("brief_delivery", {}).get(card.card_id)
                if brief and brief["final"] is not None:
                    decision = brief
                status = (
                    decision.get("receipt", {}).get("status", "unverified")
                    if decision
                    else "unverified"
                )
                if status not in counts:
                    status = "unverified"
                if (
                    decision
                    and status == "verified"
                    and decision.get("receipt", {}).get("fields_sha256") is not None
                    and (
                        card.content.body is not None
                        or decision["receipt"]["fields_sha256"]
                        != reader_source_hash({key: getattr(card.content, key) for key in FIELDS})
                    )
                ):
                    raise ValueError("Display prose changed after reader review")
                counts[status] += 1
            manifest["reader_delivery"] = counts
            manifest["semantic_quality"] = (
                "reader_entries_verified"
                if cards
                and counts["verified"] == len(cards)
                and not any(
                    row.item_id in {card.card_id for card in cards}
                    for row in publication.missing_items
                )
                else "reader_entries_need_review"
            )
        write_json(output / "normalized-cards.json", [c.model_dump(mode="json") for c in cards])
        diagnostics["diagram_locations"] = [
            {
                "card_id": c.card_id,
                "chapter": c.content.chapter,
                "basis": c.content.location_basis,
                "needs_review": c.needs_review,
            }
            for c in cards
            if c.source_type != "paper"
        ]
        manifest["provisional_locations"] = sum(
            c.card_id in unresolved_locations
            or c.content.location_basis in {"title_hint", "default_scheduling"}
            for c in cards
        )
        if unresolved_locations:
            manifest["semantic_quality"] = "reader_locations_need_review"
        title_audit = [
            {
                "card_id": c.card_id,
                "original_title": c.content.original_title,
                "title_zh": c.content.title_zh,
                "status": c.content.title_status,
                "error_code": c.content.title_error,
            }
            for c in cards
        ]
        write_json(output / "titles.json", title_audit)
        diagnostics["titles"] = title_audit
        save_diagnostics()
        manifest["title_failures"] = sum(row["status"] == "failed" for row in title_audit)
        manifest["checks"]["chinese_titles"] = (
            "incomplete" if manifest["title_failures"] else "passed"
        )
        manifest["generation_mode"] = type(generator).__name__
        checklist = manifest.setdefault("review_checklist", [])
        if publication is not None:
            checklist.extend(
                {
                    "card_id": row.item_id,
                    "stage": "reader",
                    "status": "needs_review",
                    "reason": ",".join(row.reasons) or row.status.value,
                    "categories": [category.value for category in row.categories],
                }
                for row in publication.missing_items
            )
        ready = (
            {row.item_id for row in publication.ready_items} if publication is not None else set()
        )
        for card in cards:
            reasons = []
            if card.needs_review and card.card_id not in ready:
                reasons.append("条目保留待审标记")
            if card.content.title_status == "failed":
                reasons.append("中文标题待审")
            if (
                card.content.location_basis in {"title_hint", "default_scheduling"}
                or card.card_id in unresolved_locations
            ):
                reasons.append("栏目定位待审")
            if reasons:
                checklist.append(
                    {
                        "card_id": card.card_id,
                        "stage": "display",
                        "status": "needs_review",
                        "reason": "；".join(reasons),
                    }
                )
        if checklist:
            manifest["review_status"] = "needs_review"
            manifest["publication_ready"] = False
        if direct_reader_writing:
            from sage_vllm_daily.daily_report.draft_delivery import (
                require_written_drafts,
                review_checklist,
            )

            all_display = adapt_cards(
                batch.model_copy(update={"reader_ready_ids": None, "reader_draft_ids": None})
            )
            titles = {card.card_id: card.content.title_zh for card in all_display}
            for failure_id, event in failed_events:
                titles.setdefault(failure_id, event.title)
            for record in source_collection.records:
                if record.source_type == "arxiv" and getattr(record, "title", None):
                    titles.setdefault(
                        f"arxiv:{record.metadata.identifier}@{record.metadata.version}",
                        record.title,
                    )
            for row in (paper_selection or {}).get("decisions", []):
                titles.setdefault(row["card_id"], row.get("title") or row["card_id"])
            checklist.extend(
                {
                    "card_id": cid,
                    "stage": "reader",
                    "status": "needs_review",
                    "reason": blocker.get("error_code") or "reader_fields_incomplete",
                    "categories": ["reader_failure"],
                    "details": blocker,
                }
                for cid, blocker in diagnostics.get("reader_blockers", {}).items()
            )
            checklist.extend(
                {
                    "card_id": cid,
                    "stage": "style",
                    "status": "needs_review",
                    "reason": "；".join(notes),
                    "categories": ["style_notes"],
                }
                for cid, entry in responses.get("reader_entries", {}).items()
                if (
                    notes := [
                        note
                        for assessment in entry.get("assessment", {}).values()
                        for note in assessment["style_notes"]
                    ]
                )
            )
            checklist = review_checklist(
                checklist,
                titles=titles,
                failures=failures,
                entries=responses.get("reader_entries", {}),
                deliveries=responses.get("reader_delivery", {}),
                publication=manifest.get("publication_decision"),
                expected_ids=draft_readiness["expected_item_ids"],
                written_ids=draft_readiness["written_item_ids"],
                unscreened_ids=draft_readiness.get("unscreened_failed_item_ids", ()),
            )
            manifest["review_checklist"] = checklist
            manifest["pending_review_items"] = len(checklist)
            manifest["pending_cards"] = len(
                {row["card_id"] for row in checklist} - {"report-summary"}
            )
            manifest["pending_papers"] = len(
                {row["card_id"] for row in checklist if row["card_id"].startswith("arxiv:")}
                - set((paper_selection or {}).get("pending_card_ids", []))
            )
            write_json(output / "review-checklist.json", checklist)
            if not draft_readiness["can_continue"]:
                stage("reader_projection")
            require_written_drafts(
                manifest, draft_readiness, selection=paper_selection, batch=batch
            )
        elif input_path.suffix == ".jsonl" and paper_selection is not None:
            from sage_vllm_daily.daily_report.draft_delivery import require_written_drafts

            expected_ids = {
                card.card_id
                for card in adapt_cards(
                    batch.model_copy(update={"reader_ready_ids": None, "reader_draft_ids": None})
                )
            }
            expected_ids.update(paper_selection["selected_card_ids"])
            expected_ids.update(failure.event_id for failure in failures)
            written_ids = {card.card_id for card in cards}
            require_written_drafts(
                manifest,
                {
                    **completion_readiness(len(written_ids), len(expected_ids)),
                    "basis": "written_drafts",
                    "written_item_ids": sorted(written_ids),
                    "expected_item_ids": sorted(expected_ids),
                },
                selection=paper_selection,
                batch=batch,
            )
        if checklist:
            batch.reader_notes = pending_reader_notes(batch)
        manifest["review_status"] = "needs_review" if checklist else "awaiting_human_signoff"
        manifest["publication_ready"] = False
        write_json(output / "review-checklist.json", checklist)
        review_ids = {row["card_id"] for row in checklist}
        for card in cards:
            if card.card_id in review_ids:
                card.needs_review = True
        write_json(
            output / "normalized-cards.json", [card.model_dump(mode="json") for card in cards]
        )
        if (
            hasattr(generator, "responses")
            and generator.responses.get("input_sha256") != fingerprint
        ):
            raise ValueError("replay responses do not match this input version")
        stage("grouping_and_summary")
        summary_methods = {}
        if getattr(generator, "source_bound_overview", False):
            from sage_vllm_daily.daily_report.reader_delivery import reader_method_reference

            for card_id, record in responses.get("reader_delivery", {}).items():
                if (
                    record["receipt"].get("status") != "verified"
                    or card_id not in reader_audit_sources
                ):
                    continue
                reference = reader_method_reference(
                    record["receipt"], record["final"], reader_audit_sources[card_id]
                )
                if reference is None:
                    continue
                excerpts = list(
                    dict.fromkeys(
                        ref["quote"] for ref in reference["citations"] if len(ref["quote"]) <= 1600
                    )
                )[:2]
                summary_methods[card_id] = {
                    "optimization": reference["text"],
                    "method_excerpts": excerpts,
                }
        summary_preview = any(
            (
                manifest.get("pending_cards", len(batch.pending_cards)),
                manifest.get("pending_papers", 0),
                manifest.get("provisional_locations", 0),
                bool(checklist),
            )
        )
        manifest["summary_mode"] = "preview" if summary_preview else "publication"
        if prepare_summary := getattr(generator, "prepare_summary", None):
            prepare_summary(preview=summary_preview)
        report = assemble(
            batch,
            generator,
            checkpoint=checkpoint,
            reader_mode=reader_writer is not None and input_path.suffix == ".jsonl",
            summary_methods=summary_methods,
        )
        for chapter in report.chapters:
            for group in chapter.groups:
                for entry in group.entries:
                    if entry.card.card_id in review_ids:
                        entry.card.needs_review = True
        generation_fallbacks = getattr(generator, "fallbacks", [])
        if "reader_delivery" in responses:
            overview_review = getattr(generator, "reader_summary_review", None)
            if overview_review is not None:
                ordered = [
                    entry.card.card_id
                    for chapter in report.chapters
                    for group in chapter.groups
                    for entry in group.entries
                ]
                write_json(
                    output / "reader-overview-review.json",
                    {
                        "paragraphs": overview_review,
                        "sources": {f"s{i}": card_id for i, card_id in enumerate(ordered, 1)},
                    },
                )
            manifest["checks"]["reader_overview_sources"] = (
                "passed" if overview_review else "not_assessed"
            )
            if direct_reader_writing and not overview_review:
                manifest["semantic_quality"] = "reader_overview_needs_review"
            if overview_review:
                manifest["checks"]["reader_overview_theme_sentences"] = (
                    "incomplete"
                    if any(row.get("lead_verified") is False for row in overview_review)
                    else "passed"
                )
            if (
                cards
                and getattr(generator, "source_bound_overview", False)
                and (
                    manifest["checks"].get("reader_overview_theme_sentences") != "passed"
                    or any(
                        row.get("stage") == "daily-summary:bound"
                        and row.get("reason") == "summary_verified_subset"
                        for row in generation_fallbacks
                    )
                )
            ):
                manifest["semantic_quality"] = "reader_overview_needs_review"
        if generation_fallbacks:
            manifest["generation_fallbacks"] = generation_fallbacks
        if generation_fallbacks or manifest["semantic_quality"] == "reader_overview_needs_review":
            checklist.append(
                {
                    "card_id": "report-summary",
                    "stage": "summary",
                    "status": "needs_review",
                    "reason": "归纳或生成回退保留待人工核对，未视为事实核验通过。",
                }
            )
            manifest["review_status"] = "needs_review"
            if direct_reader_writing:
                checklist = review_checklist(checklist, titles=titles)
                manifest["review_checklist"] = checklist
                manifest["pending_review_items"] = len(checklist)
            write_json(output / "review-checklist.json", checklist)
            report.reader_notes = pending_reader_notes(report)
        write_json(output / "report.json", report.model_dump(mode="json"))
        write_json(output / "responses.json", responses)
        validate_report(report, cards)
        if reader_writer is not None:
            from sage_vllm_daily.daily_report.reader import PLACEHOLDER

            # Reader notes disclose pending review separately from the draft prose.
            prose = [report.summary, *(chapter.intro for chapter in report.chapters)]
            prose.extend(
                text
                for chapter in report.chapters
                for group in chapter.groups
                for entry in group.entries
                for text in (
                    entry.card.content.body,
                    entry.card.content.title_zh,
                    entry.card.content.problem,
                    entry.card.content.optimization,
                    entry.card.content.effects_and_limits,
                )
                if text
            )
            if any(PLACEHOLDER.search(text) for text in prose):
                raise ValueError("Reader report still contains a diagnostic placeholder")
            manifest["checks"]["reader_placeholders"] = "passed"
        manifest["checks"]["structure_coverage_originals_numbers_intros"] = "passed"
        export_report(report, output, manifest, stage, font_files=font_files)
        manifest["status"] = (
            (
                "partial_draft"
                if failures or generation_fallbacks or batch.pending_cards
                else "completed_program_checks"
            )
            if cards or batch.pending_cards or failures
            else "no_cards"
        )
        if batch.pr_outcomes is not None:
            manifest["status"] = (
                "complete_with_pending" if manifest["pending_cards"] else "completed_program_checks"
            )
        if (
            manifest["title_failures"]
            or manifest["semantic_quality"]
            in {
                "reader_overview_needs_review",
                "reader_locations_need_review",
            }
            or (cards and manifest["semantic_quality"] == "reader_entries_need_review")
        ):
            manifest["status"] = "partial_draft"
        if (
            checklist
            and manifest["status"] != "no_cards"
            and manifest.get("automation_readiness", {}).get("can_continue")
        ):
            manifest["status"] = "complete_with_pending"
        if manifest.get("delivery_result", {}).get("state") == "partial_draft":
            manifest["status"] = "internal_partial"
    except Exception as error:
        manifest["status"] = "failed"
        manifest["artifact_valid"] = False
        manifest["review_required"] = True
        manifest["publication_ready"] = False
        manifest.setdefault(
            "delivery_result",
            {
                "schema_version": "daily-disposition/1",
                "artifact_valid": False,
                "screen_coverage": manifest.get("screen_coverage"),
                "written_coverage": manifest.get("written_coverage"),
                "review_required": True,
                "publication_ready": False,
                "state": "failed",
                "warnings": ["artifact_validation_failed"],
            },
        )
        if "delivery_result" in manifest:
            manifest["delivery_result"].update(artifact_valid=False, state="failed")
        manifest["error_type"] = type(error).__name__
        safe_selection_codes = {
            "paper_selection_native_card_missing",
            "paper_selection_day",
            "paper_selection_sha256",
            "paper_selection_archive_changed",
            "paper_selection_archive_path_mismatch",
            "paper_selection_archive_mismatch",
            "paper_selection_required_native_inventory",
            *(
                "paper_selection_coverage_" + suffix
                for suffix in (
                    "cards",
                    "run",
                    "selection",
                    "collection",
                    "initial",
                    "failures",
                    "receipts",
                    "events",
                    "pr_inventory",
                )
            ),
        }
        if type(error) is ValueError and str(error) in safe_selection_codes:
            manifest["error_code"] = diagnostics["error_code"] = str(error)
            manifest["missing_paper_ids"] = diagnostics.get("missing_paper_ids", [])
            save_diagnostics()
        from sage_vllm_daily.daily_report.reader_delivery import ReaderReviewProtocol
        from sage_vllm_daily.daily_report.relation_audit import RelationAuditError

        if isinstance(error, RelationAuditError):
            manifest["review_status"] = "needs_review"
            manifest["error_code"] = str(error)
            manifest["next_action"] = "review_paper_relations"

        if isinstance(error, ReaderReviewProtocol):
            manifest["review_status"] = "needs_review"
            manifest["error_code"] = (
                str(error)
                if re.fullmatch(r"reader_[a-z_]+", str(error))
                else "reader_evidence_binding_failed"
            )
            manifest["next_action"] = (
                "repair_evidence_plan"
                if str(error).startswith(("reader_evidence_", "reader_citation_repair_"))
                else "review_reader_entry"
            )
        from pydantic import ValidationError

        from sage_vllm_daily.daily_report.production import WritingHandoffError

        if isinstance(error, WritingHandoffError):
            manifest["error_code"] = str(error)
        if isinstance(error, ReportModelUnavailable):
            manifest["error_code"] = "model_rate_limited"
            if error.retry_after is not None:
                manifest["retry_after_seconds"] = error.retry_after
        if isinstance(error, ReportCheckFailed):
            manifest["error_code"] = error.code
            manifest["check_details"] = error.details
        if isinstance(error, ValidationError):
            manifest["validation_errors"] = [
                {"loc": list(e["loc"]), "type": e["type"]} for e in error.errors()
            ]
        safe_messages = {
            "group members must cover the current chapter exactly once",
            "duplicate normalized group titles",
            "group title must not contain Markdown or numbering",
            "summary must be a nonempty complete body string",
            "summary must be plain prose without JSON, heading, or code fence",
            "replay responses do not match this input version",
            "diagram requires a CJK font file; pass --font-file",
            "duplicate Card identity",
            "multiple Cards for one work; input must deliver one final Card per work",
        }
        if type(error) is ValueError and (
            str(error) in safe_messages
            or re.fullmatch(
                r"(?:startup|scheduling|prefill|pd_transfer|decode|speculative|output_return|resource_reclaim): (?:labels do not fit the fixed area|too many text rows); master was not modified",
                str(error),
            )
        ):
            manifest["error_reason"] = str(error)
        # Safe stage and type only; no model bodies or arbitrary exception messages.
        raise DailyReportFailed(manifest["stage"], type(error).__name__) from None
    finally:
        now = time.monotonic()
        manifest["timings_seconds"][manifest["stage"]] = round(now - stage_started, 6)
        manifest["elapsed_seconds"] = round(now - started, 6)
        from sage_vllm_daily.daily_report.binding_diagnostics import binding_failure_artifact

        if binding_failures := binding_failure_artifact(generator):
            write_json(output / "reader-binding-failures.json", binding_failures)
        if draft_failures := [
            row
            for row in getattr(generator, "fallbacks", [])
            if row.get("stage", "").startswith("reader-entry:") and row.get("unresolved")
        ]:
            write_json(output / "reader-draft-failures.json", draft_failures)
        if hasattr(generator, "client"):
            generator.client.trace.write_jsonl(output / "model.trace.jsonl")
        if hasattr(generator, "priority_plan"):
            write_json(
                output / "model-routing.json",
                {
                    "policy": "flash-kimi",
                    "priority_plan": generator.priority_plan,
                    "requests": generator.routes,
                },
            )
        manifest["artifacts"] = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(output.iterdir())
            if p.is_file() and p.name != "manifest.json"
        }
        write_json(output / "manifest.json", manifest)
    return output
