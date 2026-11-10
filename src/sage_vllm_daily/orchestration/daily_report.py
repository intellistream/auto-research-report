"""Executable report-only chain for already delivered Cards, without review loops."""

import hashlib
import json
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from uuid import uuid4

from sage_vllm_daily.contracts.daily_report import DailyReportInput
from sage_vllm_daily.daily_report.adapter import adapt_cards
from sage_vllm_daily.daily_report.assembly import ReportCheckFailed, assemble, validate_report
from sage_vllm_daily.daily_report.diagram import SLOTS, fill, rasterize, static_tree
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
        temporary.replace(path)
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


def verify_diagram(master, generated, numbers):
    original, actual = ET.parse(master).getroot(), ET.parse(generated).getroot()
    if static_tree(original) != static_tree(actual):
        raise ValueError("fixed diagram structure changed")
    for slot in SLOTS:
        target = actual.find('.//*[@id="ids-' + slot + '"]')
        labels = " ".join(target.itertext()).split()
        if labels != numbers[slot]:
            raise ValueError("diagram labels differ from delivered positions")
    if "【A/V/P 编号】" in Path(generated).read_text(encoding="utf-8"):
        raise ValueError("diagram placeholder remains")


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
    pr_candidates=None,
    select_report_body=False,
    body_history_path=None,
    source_collection_path=None,
):
    """No overwrite, no heuristic fallback, no publishing; failures end explicitly."""
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    manifest = {
        "schema_version": "daily-report-run/0.1",
        "status": "running",
        "stage": "input",
        "semantic_quality": "not_assessed",
        "checks": {},
        "timings_seconds": {},
    }
    started = time.monotonic()
    stage_started = started
    responses = {"schema_version": "daily-report-responses/0.3", "groups": {}, "summary": ""}

    def stage(name):
        nonlocal stage_started
        now = time.monotonic()
        manifest["timings_seconds"][manifest["stage"]] = round(now - stage_started, 6)
        manifest["stage"], stage_started = name, now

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

    try:
        save_diagnostics()
        from sage_vllm_daily.contracts.stages import AnalysisFailure

        input_path = Path(input_path)
        raw_input = input_path.read_bytes()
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
        failures = [AnalysisFailure.model_validate(f) for f in (analysis_failures or [])]
        write_json(output / "analysis-failures.json", [f.model_dump(mode="json") for f in failures])
        manifest["analysis_failures"] = len(failures)
        raw = raw_input.decode("utf-8-sig")
        reader_writer = getattr(generator, "write_reader_entry", None)
        if not getattr(generator, "reader_projection", False) or allow_legacy_analysis or synthetic:
            reader_writer = None
        if source_collection_path is not None:
            from sage_vllm_daily.retrieval.storage import replay_collection

            source_collection_path = Path(source_collection_path)
            digest = hashlib.sha256((source_collection_path / "manifest.json").read_bytes()).hexdigest()
            if inventory is not None and inventory.get("collection_manifest_sha256") != digest:
                raise ValueError("Reader source archive differs from the original collection")
            source_collection = replay_collection(source_collection_path)
            diagnostics["reader_source_sha256"] = digest
        else:
            source_collection = None
        replay_body = getattr(generator, "responses", {}).get("body_selection")
        select_report_body = select_report_body or replay_body is not None
        if (select_report_body or body_history_path is not None) and (
            input_path.suffix != ".jsonl" or allow_legacy_analysis or day is None
        ):
            raise ValueError("Body selection requires dated production cards.jsonl")
        if body_history_path is not None and not select_report_body:
            raise ValueError("Body history requires body selection")
        if input_path.suffix == ".jsonl":
            from sage_vllm_daily.daily_report.production import production_input
            from sage_vllm_daily.schemas import EvidenceCard, EvidenceCardV2, RawEvent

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
                "legacy_analysis" if allow_legacy_analysis else "strict_writer"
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
            values = [json.loads(line) for line in raw.splitlines() if line.strip()]
            originals = [
                (EvidenceCardV2 if "origin" in value else EvidenceCard).model_validate(value)
                for value in values
            ]
            failed_events = []
            events_path = input_path.with_name("events.jsonl")
            if (
                failures
                and pr_candidates is None
                and not allow_legacy_analysis
                and events_path.is_file()
            ):
                failed_ids = {failure.event_id for failure in failures}
                for line in events_path.read_text("utf-8-sig").splitlines():
                    if line.strip():
                        event = json.loads(line)
                        if event["event_id"] in failed_ids:
                            failed_events.append(RawEvent.model_validate(event))
                (output / events_path.name).write_text(
                    "".join(event.model_dump_json() + "\n" for event in failed_events),
                    encoding="utf-8",
                )
            body_history = {}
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
                pr_candidates=pr_candidates,
                analysis_failures=failures,
                failed_events=failed_events,
                select_effects=select_effects if hasattr(generator, "select_effects") else None,
                polish_entry=polish_entry if hasattr(generator, "polish_entry") else None,
                ground_pending=ground_pending if hasattr(generator, "ground_pending") else None,
                polish_title=(polish_title if reader_writer is None and hasattr(generator, "polish_title") else None),
                reader_view=reader_view,
                plain_chinese=plain_chinese,
                edit_pending=reader_writer is None,
                select_body=plan_body if select_report_body else None,
                body_history=body_history,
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

        if reader_writer is not None and Path(input_path).suffix == ".jsonl":
            from sage_vllm_daily.daily_report.benchmarks import protected_benchmark
            from sage_vllm_daily.daily_report.generation import ReplayGenerator
            from sage_vllm_daily.daily_report.reader import (
                apply_reader_projection,
                archived_reader_sources,
                reader_source_hash,
            )

            stage("reader_projection")
            responses["reader_entries"] = {}
            diagnostics["reader_benchmarks"] = {}
            original_cards = {card.card_id: card for card in originals}
            archived = archived_reader_sources(source_collection, day, original_cards)
            protect_benchmarks = not isinstance(generator, ReplayGenerator)

            def write_reader(card_id, sources):
                fields = dict(reader_writer(card_id, sources))
                if (benchmark := protected_benchmark(sources)) and (
                    protect_benchmarks or fields.get("effects_and_limits") == benchmark.render()
                ):
                    fields["effects_and_limits"] = benchmark.render()
                    diagnostics["reader_benchmarks"][card_id] = {
                        "metric": benchmark.metric, "condition": benchmark.condition,
                        "readings": benchmark.readings, "limit": benchmark.limit,
                        "sources": [ref.model_dump(mode="json") for ref in benchmark.sources],
                    }
                responses["reader_entries"][card_id] = {
                    "source_sha256": reader_source_hash(sources), "fields": fields,
                }
                return fields

            blockers = apply_reader_projection(batch, original_cards, archived, write_reader,
                                               protect_benchmarks=protect_benchmarks)
            diagnostics["reader_blockers"] = blockers
            save_diagnostics()
            write_json(output / "reader-entries.json", responses["reader_entries"])
            if blockers:
                if batch.pr_outcomes is not None:
                    write_json(output / "candidate-outcomes.json", [r.model_dump(mode="json") for r in batch.pr_outcomes])
                raise ValueError("Reader prose could not be sourced for all displayed entries")
        batch = prepare_batch(batch, polish_title if hasattr(generator, "polish_title") else None)
        if Path(input_path).suffix == ".jsonl":
            diagnostics["selection"] = selection.model_dump(mode="json")
        save_diagnostics()
        if batch.pr_outcomes is not None:
            outcomes = batch.pr_outcomes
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
            manifest["pending_cards"] = manifest["candidate_coverage"]["pending"]
        manifest["synthetic"] = batch.synthetic
        fingerprint = input_hash(batch)
        manifest["input_sha256"] = fingerprint
        responses["input_sha256"] = fingerprint
        write_json(output / "input.json", batch.model_dump(mode="json"))
        cards = adapt_cards(batch)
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
            c.content.location_basis != "delivered_chapter" for c in cards
        )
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
        if (
            hasattr(generator, "responses")
            and generator.responses.get("input_sha256") != fingerprint
        ):
            raise ValueError("replay responses do not match this input version")
        stage("grouping_and_summary")
        report = assemble(batch, generator, checkpoint=checkpoint,
                          reader_mode=reader_writer is not None and input_path.suffix == ".jsonl")
        generation_fallbacks = getattr(generator, "fallbacks", [])
        if generation_fallbacks:
            manifest["generation_fallbacks"] = generation_fallbacks
        write_json(output / "report.json", report.model_dump(mode="json"))
        write_json(output / "responses.json", responses)
        validate_report(report, cards)
        if reader_writer is not None:
            from sage_vllm_daily.daily_report.reader import PLACEHOLDER
            from sage_vllm_daily.daily_report.render import blocks

            if any(PLACEHOLDER.search(block.visible_text) for block in blocks(report)):
                raise ValueError("Reader report still contains a diagnostic placeholder")
            manifest["checks"]["reader_placeholders"] = "passed"
        manifest["checks"]["structure_coverage_originals_numbers_intros"] = "passed"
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
        manifest["status"] = (
            (
                "partial_draft"
                if failures or generation_fallbacks or batch.pending_cards
                else "completed_program_checks"
            )
            if cards
            else "no_cards"
        )
        if batch.pr_outcomes is not None:
            manifest["status"] = (
                "complete_with_pending"
                if manifest["candidate_coverage"]["pending"]
                else "completed_program_checks"
            )
        if manifest["title_failures"]:
            manifest["status"] = "partial_draft"
    except Exception as error:
        manifest["status"] = "failed"
        manifest["error_type"] = type(error).__name__
        from pydantic import ValidationError

        from sage_vllm_daily.daily_report.production import WritingHandoffError

        if isinstance(error, WritingHandoffError):
            manifest["error_code"] = str(error)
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
        if hasattr(generator, "client"):
            generator.client.trace.write_jsonl(output / "model.trace.jsonl")
        manifest["artifacts"] = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(output.iterdir())
            if p.is_file() and p.name != "manifest.json"
        }
        write_json(output / "manifest.json", manifest)
    return output
