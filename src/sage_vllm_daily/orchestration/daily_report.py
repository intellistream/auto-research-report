"""Executable report-only chain for already delivered Cards, without review loops."""

import hashlib
import json
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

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
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def input_hash(batch):
    data = batch.model_dump(mode="json")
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

        failures = [AnalysisFailure.model_validate(f) for f in (analysis_failures or [])]
        write_json(output / "analysis-failures.json", [f.model_dump(mode="json") for f in failures])
        manifest["analysis_failures"] = len(failures)
        raw = Path(input_path).read_text(encoding="utf-8-sig")
        if Path(input_path).suffix == ".jsonl":
            from sage_vllm_daily.daily_report.production import production_input
            from sage_vllm_daily.schemas import EvidenceCard, EvidenceCardV2

            (output / "cards.jsonl").write_bytes(Path(input_path).read_bytes())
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
            if day is None:
                raise ValueError("production cards.jsonl requires --date")
            values = [json.loads(line) for line in raw.splitlines() if line.strip()]
            originals = [
                (EvidenceCardV2 if "origin" in value else EvidenceCard).model_validate(value)
                for value in values
            ]
            batch, selection = production_input(
                originals,
                day,
                synthetic=synthetic,
                collection_complete=collection_complete,
                collection_notes=collection_notes,
                writing_audit=writing_audit,
                allow_legacy_analysis=allow_legacy_analysis,
                initial_failure_count=len(failures),
            )
            write_json(output / "selection.json", selection.model_dump(mode="json"))
            write_json(
                output / "pending.json",
                [e.model_dump(mode="json") for e in selection.pending_entries],
            )
            write_json(output / "event-chains.json", selection.event_chains)
            manifest["pending_cards"] = len(selection.pending_entries)
            manifest["selected_cards"] = len(batch.cards)
            manifest["review_status"] = "needs_review"
        else:
            batch = DailyReportInput.model_validate_json(raw)
            manifest["handoff_mode"] = "legacy_typed_input"
            if failures:
                warning = f"初始分析失败 {len(failures)} 项；仅覆盖本次输入材料，不代表全量更新，仍需人工审核。"
                batch.coverage_notice = "\n\n".join(filter(None, [batch.coverage_notice, warning]))
        if Path(input_path).suffix == ".jsonl":
            diagnostics["selection"] = selection.model_dump(mode="json")
        save_diagnostics()
        manifest["synthetic"] = batch.synthetic
        fingerprint = input_hash(batch)
        manifest["input_sha256"] = fingerprint
        responses["input_sha256"] = fingerprint
        write_json(output / "input.json", batch.model_dump(mode="json"))
        cards = adapt_cards(batch)
        write_json(output / "normalized-cards.json", [c.model_dump(mode="json") for c in cards])
        manifest["generation_mode"] = type(generator).__name__
        if (
            hasattr(generator, "responses")
            and generator.responses.get("input_sha256") != fingerprint
        ):
            raise ValueError("replay responses do not match this input version")
        stage("grouping_and_summary")
        report = assemble(batch, generator, checkpoint=checkpoint)
        write_json(output / "report.json", report.model_dump(mode="json"))
        write_json(output / "responses.json", responses)
        validate_report(report, cards)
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
                if failures or manifest.get("writing_failures")
                else "completed_program_checks"
            )
            if cards
            else "no_cards"
        )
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
