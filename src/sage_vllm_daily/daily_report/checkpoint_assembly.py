"""Read sealed reader checkpoints and export a new preview without a model client."""

import hashlib
import json
import os
import stat
from pathlib import Path

from sage_vllm_daily.contracts.daily_report import (
    DailyReport,
    DailyReportInput,
    GroupReply,
    public_reader_text,
)
from sage_vllm_daily.contracts.stages import AnalysisFailure
from sage_vllm_daily.daily_report.adapter import adapt_cards
from sage_vllm_daily.daily_report.assembly import assemble, validate_report
from sage_vllm_daily.daily_report.draft_delivery import (
    complete_fields,
    require_written_drafts,
    retain_written_drafts,
    review_checklist,
)
from sage_vllm_daily.daily_report.production import production_input
from sage_vllm_daily.daily_report.publication import project_candidate_outcomes
from sage_vllm_daily.daily_report.reader import FIELDS, reader_source_hash
from sage_vllm_daily.daily_report.reader_notes import pending_reader_notes
from sage_vllm_daily.orchestration.daily_report import (
    DailyReportFailed,
    export_report,
    input_hash,
    write_json,
)


class CheckpointGenerator:
    """Mechanical grouping and a labelled inventory, without new research claims."""

    def __init__(self, prior_report=None):
        self.prior_report = prior_report

    def group(self, chapter, cards):
        if self.prior_report is not None:
            prior = next(row for row in self.prior_report.chapters if row.key == chapter)
            return GroupReply(
                intro=f"以下续装本栏目已写出的 {len(cards)} 条草稿，待人工核对。",
                groups=[]
                if chapter == "papers"
                else [
                    {
                        "title": group.title,
                        "card_ids": [entry.card.card_id for entry in group.entries],
                    }
                    for group in prior.groups
                ],
            )
        return GroupReply(
            intro="以下保留检查点中已写出的完整草稿，审读状态与待核原因见复核清单。",
            groups=[]
            if chapter == "papers"
            else [{"title": "已写出草稿", "card_ids": [card["card_id"] for card in cards]}],
        )

    def summarize(self, entries):
        return f"本期从既有检查点续装 {len(entries)} 条草稿。正文与原自动审读记录一并保留，待人工核对签字；本次未调用模型。"


def _legacy_reader_projection(value):
    """Isolate old queue-contaminated notices; original bytes remain hash-bound."""
    result = dict(value)
    if notice := result.get("coverage_notice"):
        try:
            public_reader_text(notice)
        except ValueError:
            result["coverage_notice"] = "本期仅覆盖检查点中保留的材料。"
    return result


def _checkpoint_title_inputs(source, reference, blobs):
    """Use hash-bound bundle inputs only; never probe an external reference."""
    metadata = {"status": "not_provided"}
    if not reference:
        return {}, metadata
    if not isinstance(reference, dict) or not isinstance(reference.get("path"), str):
        return {}, {"status": "skipped", "reason": "invalid_inputs_ref"}
    metadata = {"status": "skipped", "path": reference["path"]}

    def skipped(reason):
        return {}, {**metadata, "reason": reason}

    # abspath normalizes '..' lexically. Reject escapes BEFORE resolve/stat/open,
    # so even a nonexistent external reference is never probed on the host.
    candidate = Path(os.path.abspath(source / reference["path"]))
    if not candidate.is_relative_to(source):
        return skipped("skipped_out_of_bundle_inputs_ref")
    current = source
    try:
        for part in candidate.relative_to(source).parts:
            current /= part
            entry_stat = current.lstat()
            if stat.S_ISLNK(entry_stat.st_mode) or getattr(entry_stat, "st_reparse_tag", 0):
                return skipped("skipped_symlink_inputs_ref")
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(source):
            return skipped("skipped_out_of_bundle_inputs_ref")
        if not resolved.is_file():
            return skipped("skipped_missing_inputs_ref")
        relative = resolved.relative_to(source).as_posix()
        raw = blobs[relative] if relative in blobs else resolved.read_bytes()
    except (OSError, ValueError):
        return skipped("skipped_missing_inputs_ref")
    if hashlib.sha256(raw).hexdigest() != reference.get("sha256"):
        return skipped("skipped_inputs_ref_checksum_mismatch")
    try:
        candidates = json.loads(raw)["candidates"]
        if not isinstance(candidates, dict) or not all(
            isinstance(row, dict) for row in candidates.values()
        ):
            return skipped("skipped_invalid_inputs_ref")
    except (ValueError, KeyError, TypeError):
        return skipped("skipped_invalid_inputs_ref")
    return candidates, {"status": "loaded", "path": relative, "sha256": reference["sha256"]}


def assemble_from_checkpoint(checkpoint, output, *, day, font_files=None):
    """Never overwrite the source, rerun analysis, or upgrade a stored verdict."""
    source, output = Path(checkpoint).resolve(), Path(output).resolve()
    if (source / "daily-report").is_dir():
        source = (source / "daily-report").resolve()
    if output.exists() or output.is_relative_to(source):
        raise ValueError("Checkpoint output must be a new directory outside the source")
    if (source / "manifest.json").is_symlink():
        raise ValueError("Checkpoint manifest must be a regular file")
    manifest_raw = (source / "manifest.json").read_bytes()
    old = json.loads(manifest_raw)
    if old.get("schema_version") != "daily-report-run/0.1":
        raise ValueError("Unsupported checkpoint manifest")
    blobs = {}
    for name, digest in old["artifacts"].items():
        path = source / name
        if Path(name).name != name or path.is_symlink() or not path.is_file():
            raise ValueError("Unsafe or missing checkpoint artifact")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("Checkpoint artifact checksum mismatch: " + name)
        blobs[name] = raw

    def read(name, default=None):
        return json.loads(blobs[name]) if name in blobs else default

    entries, deliveries = read("reader-entries.json", {}), read("reader-delivery.json", {})
    if not isinstance(entries, dict) or not isinstance(deliveries, dict):
        raise ValueError("Invalid reader checkpoint")
    failures = [AnalysisFailure.model_validate(row) for row in read("analysis-failures.json", [])]
    paper = read("paper-selection.json", {})
    inventory = read("pr-inventory.json", {})
    unscreened = ()
    if not paper and (
        "legacy-paper-failure-scope.json" in blobs
        or old.get("legacy_archive_paper_ids")
        or any(row.event_id.startswith("arxiv:") for row in failures)
        or any(
            row.get("event_id", "").startswith("arxiv:")
            for row in inventory.get("analysis_failures", [])
        )
    ):
        from sage_vllm_daily.contracts.paper_failures import (
            legacy_analysis_failures,
            legacy_paper_failure_scope,
        )

        native = [json.loads(line) for line in blobs["cards.jsonl"].splitlines() if line.strip()]
        ledger = [row.model_dump(mode="json") for row in failures]
        if inventory and legacy_analysis_failures(inventory.get("analysis_failures", [])) != ledger:
            raise ValueError("legacy_paper_failure_ledger_changed")
        if "legacy-paper-failure-scope.json" in blobs:
            proof = read("legacy-paper-failure-scope.json")
            if (
                not isinstance(proof, dict)
                or proof.get("schema_version") != "legacy-paper-failure-scope/1"
                or proof.get("date_basis") not in {"announcement", "first_submission"}
                or not proof.get("collection_manifest_sha256")
                or proof["collection_manifest_sha256"]
                != read("diagnostics.json", {}).get("reader_source_sha256")
                or inventory
                and proof["collection_manifest_sha256"]
                != inventory.get("collection_manifest_sha256")
            ):
                raise ValueError("legacy_paper_failure_scope_binding")
            scope = legacy_paper_failure_scope(
                proof["records"],
                native,
                [
                    json.loads(line)
                    for line in blobs.get("events.jsonl", b"").splitlines()
                    if line.strip()
                ],
                ledger,
                date_basis=proof["date_basis"],
                day=day.isoformat(),
            )
            if any(proof.get(key) != value for key, value in scope.items()) or (
                scope["archive_paper_ids"] != old.get("legacy_archive_paper_ids")
            ):
                raise ValueError("legacy_paper_failure_scope_changed")
            unscreened = scope["unscreened_failed_item_ids"]
        else:
            native_ids = sorted(
                f"arxiv:{event['arxiv_id']}@{event['version']}"
                for card in native
                if (event := card.get("event", {})).get("arxiv_id")
            )
            if native_ids != old.get("legacy_archive_paper_ids") or any(
                row.event_id.startswith("arxiv:") for row in failures
            ):
                raise ValueError("legacy_paper_missing_decision_or_failure")
    days = {
        value.get("day")
        for value in (old, inventory, paper, read("input.json", {}), read("selection.json", {}))
        if value.get("day") is not None
    }
    if days - {day.isoformat()}:
        raise ValueError("Checkpoint day differs from requested date")
    projection = read("projection-input.json", read("input.json"))
    if projection is not None:
        batch = DailyReportInput.model_validate(_legacy_reader_projection(projection))
    else:
        from sage_vllm_daily.schemas import EvidenceCard, EvidenceCardV2

        native = [json.loads(line) for line in blobs["cards.jsonl"].splitlines() if line.strip()]
        originals = [
            (EvidenceCardV2 if "origin" in row else EvidenceCard).model_validate(row)
            for row in native
        ]
        pr_ids = {row.get("event_id") for row in inventory.get("candidates", [])}
        batch, _ = production_input(
            originals,
            day,
            collection_complete=inventory.get("collection_complete"),
            direct_reader_writing=True,
            reader_view=True,
            edit_pending=False,
            pr_candidates=inventory.get("candidates"),
            analysis_failures=[row for row in failures if row.event_id in pr_ids],
            paper_selected_card_ids=(
                sorted(set(paper["selected_card_ids"]) & {row.card_id for row in originals})
                if paper
                else None
            ),
        )
    if batch.day != day or batch.synthetic or old.get("synthetic") is True:
        raise ValueError("Checkpoint must be a real report for the requested date")
    readiness = retain_written_drafts(
        batch,
        entries,
        deliveries,
        expected_ids=paper.get("selected_card_ids", ()),
        failures=failures,
        unscreened_failed_ids=unscreened,
    )
    cards = adapt_cards(batch)
    prior_report = None
    if prior_json := read("report.json"):
        try:
            prior = DailyReport.model_validate(_legacy_reader_projection(prior_json))
            prior_cards = [
                entry.card
                for chapter in prior.chapters
                for group in chapter.groups
                for entry in group.entries
            ]
            validate_report(prior, prior_cards)

            def displayed(items):
                return {
                    card.card_id: (
                        card.content.chapter,
                        {key: getattr(card.content, key) for key in FIELDS},
                    )
                    for card in items
                }

            if (
                prior.day == day
                and not prior.synthetic
                and displayed(prior_cards) == displayed(cards)
            ):
                prior_report = prior
        except (ValueError, TypeError, KeyError):
            pass  # The original stays hash-bound; incomplete synthesis needs manual review.
    titles = {card.card_id: card.content.title_zh for card in cards}
    title_inputs, inputs_ref_metadata = _checkpoint_title_inputs(
        source, paper.get("inputs_ref"), blobs
    )
    for cid, candidate in title_inputs.items():
        titles.setdefault(cid, candidate.get("title") or cid)
    titles.update(
        {
            row["event_id"]: row["title"]
            for row in inventory.get("candidates", [])
            if row.get("event_id")
        }
    )
    for row in paper.get("decisions", []):
        titles.setdefault(row["card_id"], row.get("title") or row["card_id"])
    # Retain prior decisions only; a missing/stale receipt cannot gain READY here.
    prior = read("publication-decisions.json", old.get("publication_decision", {}))
    decisions = {
        item["item_id"]: item
        for key in ("ready_items", "expert_required_items", "retryable_items", "blocked_items")
        for item in prior.get(key, [])
    }
    publication = {
        "schema_version": "publication-decision/1",
        "status": "partial",
        "ready_items": [],
        "expert_required_items": [],
        "retryable_items": [],
        "blocked_items": [],
    }
    for cid in readiness["expected_item_ids"]:
        decision = decisions.get(cid)
        record = deliveries.get(cid, {})
        receipt = record.get("receipt") or {}
        if (
            decision
            and decision["status"] == "ready"
            and (
                receipt.get("status") != "verified"
                or not complete_fields(record.get("final"))
                or receipt.get("fields_sha256") != reader_source_hash(record.get("final", {}))
            )
        ):
            decision = None
        if decision is None:
            decision = {
                "item_id": cid,
                "status": "blocked",
                "categories": ["binding"],
                "reasons": ["checkpoint_receipt_missing_or_unconfirmed"],
                "unresolved_alert_ids": [],
            }
        publication[
            {
                "ready": "ready_items",
                "expert_required": "expert_required_items",
                "retryable": "retryable_items",
                "blocked": "blocked_items",
            }[decision["status"]]
        ].append(decision)
    publication["status"] = (
        "ready"
        if len(publication["ready_items"]) == readiness["total"]
        else "partial"
        if publication["ready_items"]
        else "blocked"
    )
    rows = list(old.get("review_checklist", []))
    rows.extend(
        {
            "card_id": row["card_id"],
            "stage": "paper_screen",
            "status": "needs_review",
            "reason": row.get("reason") or "pending",
            "boundary": row.get("boundary", ""),
        }
        for row in paper.get("decisions", [])
        if row["status"] == "pending"
    )
    rows.append(
        {
            "card_id": "report-summary",
            "stage": "summary",
            "status": "needs_review",
            "reason": "沿用检查点分组，按本次条目表重建数量说明；未新增事实审读，请人工核对覆盖范围。"
            if prior_report
            else "本次离线续装仅生成草稿目录导语与数量说明，需人工编写和复核本日归纳。",
        }
    )
    checklist = review_checklist(
        rows,
        titles=titles,
        failures=failures,
        entries=entries,
        deliveries=deliveries,
        publication=publication,
        expected_ids=readiness["expected_item_ids"],
        written_ids=readiness["written_item_ids"],
        unscreened_ids=unscreened,
    )
    manifest = {
        **old,
        "status": "running",
        "stage": "assemble",
        "synthetic": False,
        "generation_mode": "checkpoint_assembly",
        "checkpoint_synthesis": "reused" if prior_report else "inventory_only",
        "checkpoint_inputs_ref": inputs_ref_metadata,
        "model_calls": 0,
        "review_status": "needs_review",
        "publication_ready": False,
        "semantic_quality": "reader_entries_need_review",
        "summary_mode": "preview",
        "publication_decision": publication,
        "review_checklist": checklist,
        "pending_review_items": len(checklist),
        "checks": {},
        "timings_seconds": {},
        "analysis_failures": len(failures),
        "writing_failures": old.get("writing_failures", 0),
    }
    if projection and projection.get("coverage_notice"):
        historical = {"day": str(batch.day), "text": projection["coverage_notice"]}
        records = manifest.setdefault("historical_coverage_notices", [])
        if historical not in records:
            records.append(historical)
    for key in (
        "error_type",
        "error_code",
        "error_reason",
        "check_details",
        "validation_errors",
        "next_action",
    ):
        manifest.pop(key, None)
    output.mkdir(parents=True, exist_ok=False)

    def stage(name):
        manifest["stage"] = name
        write_json(output / "manifest.json", manifest)

    try:
        for name, raw in blobs.items():
            if name in {
                "report.md",
                "report.docx",
                "report.json",
                "flow.svg",
                "flow.png",
                "numbers.json",
            }:
                continue
            (
                output / ("checkpoint-responses.json" if name == "responses.json" else name)
            ).write_bytes(raw)
        if "reader-delivery.json" not in blobs:
            write_json(output / "reader-delivery.json", deliveries)
        write_json(
            output / "source-checkpoint.json",
            {
                "directory": str(source),
                "manifest_sha256": hashlib.sha256(manifest_raw).hexdigest(),
                "artifacts": old["artifacts"],
                "model_calls": 0,
            },
        )
        write_json(output / "review-checklist.json", checklist)
        require_written_drafts(manifest, readiness, selection=paper, batch=batch)
        review_ids = {row["card_id"] for row in checklist}
        batch.reader_ready_ids = [row["item_id"] for row in publication["ready_items"]]
        # Candidate outcomes are publication decisions, independent of visible drafts.
        if batch.pr_outcomes is not None:
            from sage_vllm_daily.daily_report.publication import IssuePublicationDecision

            outcomes = project_candidate_outcomes(
                batch.pr_outcomes,
                IssuePublicationDecision.model_validate(publication),
                item_ids_by_work={card.work_id: card.card_id for card in cards},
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
        manifest["reader_delivery"] = {
            status: sum(
                (deliveries.get(card.card_id, {}).get("receipt") or {}).get("status", "unverified")
                == status
                for card in cards
            )
            for status in ("verified", "needs_revision", "unverified")
        }
        manifest["reader_entries_completed"] = len(deliveries)
        manifest["selected_cards"] = len(cards)
        manifest["pending_cards"] = len(review_ids - {"report-summary"})
        manifest["pending_papers"] = sum(
            cid.startswith("arxiv:")
            for cid in review_ids
            if cid not in paper.get("pending_card_ids", [])
        )
        if paper:
            ready_papers = set(paper["selected_card_ids"]) & {
                row["item_id"] for row in publication["ready_items"]
            }
            manifest["paper_coverage"] = {
                **old.get("paper_coverage", {}),
                "selected": len(paper["selected_card_ids"]),
                "ready": len(ready_papers),
                "pending": len(set(paper["selected_card_ids"]) - ready_papers),
            }
        from sage_vllm_daily.daily_report.draft_delivery import update_coverage_notice

        update_coverage_notice(manifest, batch)
        if prior_report:
            historical_summary = {
                "day": str(prior_report.day),
                "text": prior_report.summary,
            }
            manifest.setdefault("historical_summary", historical_summary)
            summaries = manifest.setdefault("historical_summaries", [])
            if historical_summary not in summaries:
                summaries.append(historical_summary)
        manifest["title_failures"] = sum(card.content.title_status == "failed" for card in cards)
        manifest["provisional_locations"] = sum(
            card.content.location_basis in {"title_hint", "default_scheduling"} for card in cards
        )
        manifest["checks"].update(
            chinese_titles="passed" if not manifest["title_failures"] else "incomplete",
            reader_placeholders="passed",
            structure_coverage_originals_numbers_intros="passed",
            reader_overview_sources="not_assessed",
        )
        batch.reader_notes = pending_reader_notes(batch, checkpoint=True)
        write_json(output / "input.json", batch.model_dump(mode="json"))
        manifest["input_sha256"] = input_hash(batch)
        write_json(output / "publication-decisions.json", publication)
        normalized = adapt_cards(batch)
        for card in normalized:
            if card.card_id in review_ids:
                card.needs_review = True
        write_json(
            output / "normalized-cards.json", [card.model_dump(mode="json") for card in normalized]
        )
        responses = {
            "schema_version": "daily-report-responses/0.3",
            "input_sha256": manifest["input_sha256"],
            "reader_entries": entries,
            "reader_delivery": deliveries,
            "groups": {},
            "summary": "",
        }

        def assembled(kind, value):
            if kind != "phase":
                responses[kind] = value

        report = assemble(batch, CheckpointGenerator(prior_report), checkpoint=assembled)
        for chapter in report.chapters:
            for group in chapter.groups:
                for entry in group.entries:
                    if entry.card.card_id in review_ids:
                        entry.card.needs_review = True
        write_json(output / "responses.json", responses)
        write_json(output / "report.json", report.model_dump(mode="json"))
        export_report(report, output, manifest, stage, font_files=font_files)
        if (source / "manifest.json").read_bytes() != manifest_raw or any(
            (source / name).read_bytes() != raw for name, raw in blobs.items()
        ):
            raise ValueError("Source checkpoint changed during assembly")
        manifest["status"] = (
            "internal_partial"
            if manifest["delivery_result"]["state"] == "partial_draft"
            else "complete_with_pending"
        )
    except Exception as error:
        manifest.update(status="failed", error_type=type(error).__name__)
        manifest["artifact_valid"] = False
        if "delivery_result" in manifest:
            manifest["delivery_result"].update(artifact_valid=False, state="failed")
        if hasattr(error, "code"):
            manifest.update(error_code=error.code, check_details=error.details)
        raise DailyReportFailed(manifest["stage"], type(error).__name__) from None
    finally:
        manifest["artifacts"] = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(output.iterdir())
            if path.is_file() and path.name != "manifest.json"
        }
        write_json(output / "manifest.json", manifest)
    return output
