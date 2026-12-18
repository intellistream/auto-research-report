"""Report-only chain with an explicit, isolated editorial continuation."""

import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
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
            json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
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
    (output / "report.md").write_text(markdown(report), encoding="utf-8", newline="\n")
    stage("word")
    word(report, output / "report.docx", output / "flow.png")
    stage("export_checks")
    verify_exports(report, output)
    manifest["checks"]["markdown_word_text_sources_image"] = "passed"
    manifest["checks"]["word_font_settings"] = "passed"
    manifest["checks"]["word_figure_alignment"] = "passed"
    manifest["checks"]["page_layout"] = "not_checked_by_runtime"


def export_editorial_report(report, output, *, font_files=None):
    """Export a review-only bundle with its own current, atomic website manifest."""
    write_json(output / "report.json", report.model_dump(mode="json"))
    manifest = {
        "schema_version": "daily-report-run/0.1",
        "day": report.day.isoformat(),
        "report_date": report.day.isoformat(),
        "status": "complete_with_pending",
        "synthetic": report.synthetic,
        "candidate_editorial": True,
        "publication_ready": False,
        "human_signoff_required": True,
        "review_status": "awaiting_human_signoff",
        "checks": {},
    }
    export_report(report, output, manifest, lambda stage: None, font_files=font_files)
    artifacts, sizes = {}, {}
    for path in sorted(output.rglob("*")):
        if _editorial_link(path):
            raise ValueError("editorial export symlink rejected")
        if path.is_file() and path != output / "manifest.json":
            data = path.read_bytes()
            name = path.relative_to(output).as_posix()
            artifacts[name], sizes[name] = hashlib.sha256(data).hexdigest(), len(data)
    manifest.update(artifacts=artifacts, artifact_bytes=sizes)
    write_json(output / "manifest.json", manifest)
    with (output / "manifest.json").open("r+b") as stream:
        os.fsync(stream.fileno())


def _editorial_link(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _archive_file(root, relative):
    # Host-computed Path values use platform separators; archive strings must be
    # portable relative POSIX paths, including on Windows.
    value = relative.as_posix() if isinstance(relative, Path) else relative
    if not isinstance(value, str) or "\\" in value or ":" in value:
        raise ValueError("archive path denied")
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("archive path denied")
    path = root
    for part in relative.parts:
        path = path / part
        if _editorial_link(path):
            raise ValueError("archive symlink denied")
    if not path.resolve().is_relative_to(root):
        raise ValueError("archive path denied")
    return path


@dataclass(frozen=True)
class RepairArchiveSources:
    """Frozen extracts and file provenance; carries no approval or model receipts."""

    root: Path
    report_date: str
    input_relative: str
    originals: tuple
    sources: Mapping
    source_bindings: Mapping
    file_hashes: Mapping
    issues: Mapping

    def verify_unchanged(self):
        for relative, digest in self.file_hashes.items():
            if (
                hashlib.sha256(_archive_file(self.root, relative).read_bytes()).hexdigest()
                != digest
            ):
                raise ValueError("archive source changed")
        return True


def load_repair_archive_sources(
    root,
    *,
    input_path,
    cards_path=None,
    collection_path=None,
    keep_dispatch=False,
    keep_limit_context=False,
):
    """Read a transferred archive without fetching missing raw bodies or approvals.

    Paths are relative to root. Collection extracts must match their declared hash;
    absent HTTP bodies are not reconstructed or claimed as acquisition validation.
    Paper snapshots supply version-pinned text, never verified reader receipts.
    """
    from sage_vllm_daily.contracts.reader_sources import select_paper_reader_blocks
    from sage_vllm_daily.daily_report.reader import archived_reader_sources, reader_sources
    from sage_vllm_daily.retrieval.contracts import CollectionBundle
    from sage_vllm_daily.schemas import EvidenceCard, EvidenceCardV2, EvidenceItem, card_paper

    root, files = Path(root).resolve(), {}

    def read(relative):
        relative = Path(relative).as_posix()
        data = _archive_file(root, relative).read_bytes()
        files[relative] = hashlib.sha256(data).hexdigest()
        return data

    batch = DailyReportInput.model_validate_json(read(input_path))
    native_path = (
        Path(cards_path) if cards_path is not None else Path(input_path).with_name("cards.jsonl")
    )
    if _archive_file(root, native_path).is_file():
        values = [
            json.loads(row)
            for row in read(native_path).decode("utf-8-sig").splitlines()
            if row.strip()
        ]
        pointers = [f"line:{index + 1}" for index in range(len(values))]
    else:
        values, native_path = batch.cards, Path(input_path)
        pointers = [f"/cards/{index}" for index in range(len(values))]
    cards, refs = {}, {}
    for value, pointer in zip(values, pointers):
        cls = EvidenceCardV2 if "origin" in value else EvidenceCard
        card = cls.model_validate(
            {key: val for key, val in value.items() if key in cls.model_fields}
        )
        if card.card_id in cards:
            raise ValueError("duplicate archive card")
        cards[card.card_id] = card
        refs[card.card_id] = {
            item.item_id: (native_path.as_posix(), pointer) for item in card.evidence_items
        }

    collection = None
    candidates = sorted(root.glob(f"collections/{batch.day.isoformat()}/*/collection.json"))
    if collection_path is not None:
        candidates = [_archive_file(root, Path(collection_path) / "collection.json")]
    if len(candidates) > 1:
        raise ValueError("choose one archive collection explicitly")
    material_refs = {}
    if candidates:
        relative = candidates[0].relative_to(root)
        raw = read(relative)
        manifest = json.loads(read(relative.with_name("manifest.json")))
        if manifest.get("files", {}).get("collection.json") != hashlib.sha256(raw).hexdigest():
            raise ValueError("archive collection hash mismatch")
        collection = CollectionBundle.model_validate_json(raw)
        for index, material in enumerate(collection.materials):
            if hashlib.sha256(material.content.encode()).hexdigest() != material.sha256:
                raise ValueError("archive material hash mismatch")
            material_refs[material.material_id] = (
                relative.as_posix(),
                f"/materials/{index}/content",
            )
        material_file = relative.with_name("materials.jsonl")
        if _archive_file(root, material_file).is_file():
            if hashlib.sha256(read(material_file)).hexdigest() != manifest.get("files", {}).get(
                "materials.jsonl"
            ):
                raise ValueError("archive materials hash mismatch")

    issues = {}
    for path in sorted(
        root.glob(
            f"model-routing/paper-screening/{batch.day.isoformat()}/sources/*/fixed-source-*.json"
        )
    ):
        relative = path.relative_to(root)
        snapshot = json.loads(read(relative))
        cid = snapshot.get("card_id")
        if cid not in cards:
            continue
        identity = card_paper(cards[cid])
        if (
            snapshot.get("schema_version") != "paper-screen-source-snapshot/1"
            or not identity
            or snapshot.get("source_version") != identity[1]
            or snapshot.get("title") != cards[cid].event.title
        ):
            raise ValueError("archive paper identity mismatch")
        select_paper_reader_blocks(snapshot["items"], *identity)
        existing = {item.item_id: item for item in cards[cid].evidence_items}
        for index, value in enumerate(snapshot["items"]):
            item = EvidenceItem.model_validate(value)
            if item.item_id in existing and (
                existing[item.item_id].text != item.text
                or existing[item.item_id].locator != item.locator
            ):
                issues[cid] = "frozen_source_conflict"
                continue
            existing[item.item_id] = item
            refs[cid][item.item_id] = (relative.as_posix(), f"/items/{index}/text")
        cards[cid] = cards[cid].model_copy(update={"evidence_items": list(existing.values())})

    archived = archived_reader_sources(
        collection,
        batch.day,
        cards,
        keep_dispatch=keep_dispatch,
        keep_limit_context=keep_limit_context,
    )
    texts, bindings = {}, {}
    for cid, card in cards.items():
        try:
            sources = reader_sources(card, archived.get(cid, {})) if cid not in issues else {}
        except (ValueError, TypeError, KeyError) as error:
            issues[cid], sources = type(error).__name__, {}
        texts[cid], bindings[cid] = MappingProxyType(dict(sources)), {}
        for label, text in sources.items():
            item_id = label.split(" | ", 1)[0]
            reference = refs[cid].get(item_id)
            if reference is None:
                reference = next(
                    (ref for key, ref in material_refs.items() if label.startswith(key)), None
                )
            if reference is None and candidates:
                reference = (candidates[0].relative_to(root).as_posix(), "/materials")
            if reference is None:
                raise ValueError("archive source provenance missing")
            relative, pointer = reference
            bindings[cid][label] = MappingProxyType(
                {
                    "relative_path": relative,
                    "sha256": files[relative],
                    "pointer": pointer,
                    "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                    "projection": "native_reader_sources",
                }
            )
        bindings[cid] = MappingProxyType(bindings[cid])
    result = RepairArchiveSources(
        root,
        batch.day.isoformat(),
        Path(input_path).as_posix(),
        tuple(cards.values()),
        MappingProxyType(texts),
        MappingProxyType(bindings),
        MappingProxyType(files),
        MappingProxyType(issues),
    )
    result.verify_unchanged()
    return result


@dataclass(frozen=True)
class RepairDeliveryOptions:
    """Trusted host bindings; no live model or inspector is selected implicitly.

    targets maps actual Card IDs to the prose fields requiring source review.
    frozen_edits contains existing response data for offline shadow/candidate tests.
    reviews maps Card ID -> reader fields hash -> native, source-bound receipt.
    Gateways/inspectors must honor the finite timeout_seconds passed by this adapter.
    """

    targets: Mapping = field(default_factory=dict)
    frozen_edits: Mapping = field(default_factory=dict)
    reviews: Mapping = field(default_factory=dict)
    call_model: Callable | None = None
    route: object | None = None
    inspect: Callable | None = None
    limits: object | None = None
    io_timeout_seconds: float = 30.0
    archive_sources: RepairArchiveSources | None = None

    def __post_init__(self):
        if not math.isfinite(self.io_timeout_seconds) or not 0 < self.io_timeout_seconds <= 90:
            raise ValueError("repair I/O timeout must be within 90 seconds")
        if self.archive_sources is not None and not isinstance(
            self.archive_sources, RepairArchiveSources
        ):
            raise ValueError("archive_sources must be loaded frozen archive sources")


def _validate_repair_configuration(mode, options):
    if mode not in ("off", "shadow", "candidate"):
        raise ValueError("repair_mode must be off, shadow or candidate")
    if options is not None and not isinstance(options, RepairDeliveryOptions):
        raise ValueError("repair_options must be RepairDeliveryOptions")


def _editorial_delivery(
    batch,
    report,
    output,
    *,
    mode,
    options,
    originals,
    sources,
    responses,
    diagnostics,
    font_files=None,
):
    """One common post-baseline/pre-export hook. Never mutate report or batch.

    All shared-core/SAGE/editorial imports are lazy: off never enters this function.
    The only candidate authority is a fresh source-bound check plus final export
    and inspector checks for the current workspace bundle; no automatic publishing.
    """
    from research_agent_core.contracts import (
        CONTRACT_VERSION,
        ItemOutcome,
        ItemStatus,
        RunEnvelope,
        RunnerBackend,
        ToolCall,
        TrackKind,
    )
    from research_agent_core.loop import ModelRoute
    from sage.foundation import SinkFunction
    from sage.runtime import LocalEnvironment
    from sage.runtime.local_backend import get_local_runtime_backend

    from sage_vllm_daily.contracts.daily_report import GroupReply, ReportContent
    from sage_vllm_daily.daily_report.benchmarks import protected_benchmark
    from sage_vllm_daily.daily_report.publication import decide_publication
    from sage_vllm_daily.daily_report.reader import (
        FIELDS,
        reader_field,
        reader_source_hash,
        reader_sources,
        repeated_method,
    )
    from sage_vllm_daily.daily_report.reader_delivery import replay_reader_review
    from sage_vllm_daily.editorial.repair_tools import (
        CheckResult,
        EditorialWorkspace,
        EntryPolicy,
        VerificationCallbacks,
        build_repair_tool_executor,
    )
    from sage_vllm_daily.operators.review.repair import (
        FrozenTurn,
        RepairBatchResult,
        RepairLimits,
        RepairMode,
        ReviewRepairExecutor,
        ReviewRepairOperator,
    )

    options = options or RepairDeliveryOptions()
    limits = options.limits or RepairLimits()
    # Reserve one final local verification inside the eight-tool allowance.
    limits = replace(limits, max_tools=min(limits.max_tools, 7))
    stop_at = time.monotonic() + limits.max_seconds

    def io_timeout():
        remaining = min(options.io_timeout_seconds, stop_at - time.monotonic())
        if remaining <= 0:
            raise TimeoutError("editorial active deadline exceeded")
        return remaining

    baseline = (output / "report.json").read_bytes()
    run_id = "repair-" + hashlib.sha256(str(output.resolve()).encode() + baseline).hexdigest()[:24]
    seed = output / "editorial" / (run_id + "-inputs")
    seed.mkdir(parents=True, exist_ok=False, mode=0o700)
    native = {card.card_id: card for card in originals or ()}
    archive = options.archive_sources
    if archive is not None:
        archive.verify_unchanged()
        if (
            archive.report_date != batch.day.isoformat()
            or hashlib.sha256(Path(diagnostics["source_input_path"]).read_bytes()).hexdigest()
            != archive.file_hashes[archive.input_relative]
        ):
            raise ValueError("editorial archive does not match this input/date")
        native = {card.card_id: card for card in archive.originals} | native
    displays = {card.card_id: card for card in adapt_cards(batch)}
    # Only the existing selection may supply pending drafts, never excluded work.
    excluded = {
        f"github:{row.candidate.repository}#{row.candidate.pr_number}"
        for row in batch.pr_outcomes or ()
        if row.status == "excluded"
    }
    for card in batch.pending_cards:
        if card.work_id not in excluded:
            displays.setdefault(card.card_id, card)

    def key_for(cid):
        return "entry-" + hashlib.sha256(cid.encode()).hexdigest()[:24]

    source_map, source_files, documents, policies, rows, row_sources = {}, {}, {}, {}, {}, {}
    allowed = {"title_zh", "body", "problem", "optimization", "effects_and_limits"}
    for cid, display in displays.items():
        key = key_for(cid)
        texts = dict(sources.get(cid, {}))
        if not texts and archive is not None:
            texts = dict(archive.sources.get(cid, {}))
        if not texts and cid in native and not (archive is not None and cid in archive.issues):
            try:
                texts = reader_sources(native[cid], {})
            except (ValueError, TypeError, KeyError):
                texts = {}
        source_map[key] = texts
        granted = []
        for label, text in texts.items():
            source_id = "source-" + hashlib.sha256((cid + ":" + label).encode()).hexdigest()[:24]
            payload = {"text": text, "source_label": label}
            if archive is not None and label in archive.source_bindings.get(cid, {}):
                payload["archive_ref"] = dict(archive.source_bindings[cid][label])
            write_json(seed / (source_id + ".json"), payload)
            source_files[source_id] = source_id + ".json"
            granted.append(source_id)
        row_sources[key] = granted
        documents[key] = {
            "entry_id": key,
            "card_id": cid,
            "report_date": batch.day.isoformat(),
            "body": display.content.model_dump(mode="json"),
        }
        requested = options.targets.get(cid, ())
        malformed = not isinstance(requested, (list, tuple)) or not all(
            isinstance(name, str) and name in allowed for name in requested
        )
        fields = tuple(requested) if not malformed else ()
        policies[key] = EntryPolicy(
            tuple("/body/" + name for name in fields), ("native_review_required",), tuple(granted)
        )
        rows[key] = (cid, display, malformed, fields)
    ws = EditorialWorkspace(
        output,
        run_id,
        report_date=batch.day.isoformat(),
        report_file=output / "report.json",
        entries=documents,
        policies=policies,
        source_root=seed,
        source_files=source_files,
        scope_ref=run_id,
    )
    if archive is not None:
        write_json(
            ws.root / "archive-source-bindings.json",
            {
                "report_date": archive.report_date,
                "input_sha256": archive.file_hashes[archive.input_relative],
                "files": dict(archive.file_hashes),
                "sources": {
                    cid: {label: dict(ref) for label, ref in refs.items()}
                    for cid, refs in archive.source_bindings.items()
                },
                "issues": dict(archive.issues),
                "approval_receipts_loaded": False,
            },
        )
    journal = ws.root / "MODEL-EVENTS.jsonl"

    def durable(event):
        with journal.open("ab") as stream:
            stream.write((json.dumps(event.to_dict(), ensure_ascii=False) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())

    def plain(value):
        if isinstance(value, Mapping):
            return {key: plain(child) for key, child in value.items()}
        if isinstance(value, (tuple, list)):
            return [plain(child) for child in value]
        return value

    def checked(key, document):
        cid, display, _, _ = rows[key]
        if archive is not None and cid in archive.issues:
            raise ValueError("archive source needs review")
        content = ReportContent.model_validate(plain(document["body"]), strict=True)
        if (
            content.chapter != display.content.chapter
            or content.source_links != display.content.source_links
        ):
            raise ValueError("editorial identity or sources changed")
        texts = source_map[key]
        if content.body is not None:
            # Existing strict writer qualification is reusable only byte-for-byte.
            if content != display.content or display.needs_review:
                raise ValueError("opaque writer edits need a native review adapter")
            return content
        fields = {name: getattr(content, name) for name in FIELDS}
        if (
            not texts
            or repeated_method(fields)
            or not all(reader_field(name, value, texts.values()) for name, value in fields.items())
        ):
            raise ValueError("native reader field or numeric boundary failed")
        benchmark = protected_benchmark(texts)
        if (
            benchmark
            and display.content.effects_and_limits == benchmark.render()
            and content.effects_and_limits != benchmark.render()
        ):
            raise ValueError("protected measurement changed")
        expected_hash = reader_source_hash(fields)
        reviews = options.reviews.get(cid, {})
        if not isinstance(reviews, Mapping):
            raise ValueError("invalid native review records")
        receipt = reviews.get(expected_hash)
        if receipt is None:
            for kind in ("brief_delivery", "reader_delivery"):
                record = responses.get(kind, {}).get(cid, {})
                current = record.get("receipt", {})
                if current.get("fields_sha256") == expected_hash:
                    receipt = current
                    break
        if not isinstance(receipt, dict) or receipt.get("status") != "verified":
            raise ValueError("current native reader receipt required")
        replay_reader_review(receipt, fields, texts, current_provenance_check=True)
        publication_receipt = receipt_from_native(
            receipt, fields, texts, upstream_card=native.get(cid)
        )
        decision = decide_publication(
            cid, publication_receipt, fields, texts, upstream_card=native.get(cid)
        )
        if decision.status.value != "ready":
            raise ValueError("native publication qualification rejected")
        return content

    def eligible(snapshot, *, keys=None):
        result = {}
        for key in snapshot.entries if keys is None else keys:
            try:
                result[key] = checked(key, snapshot.entries[key])
            except (ValueError, TypeError, KeyError):
                pass
        return result

    class FixedGrouping:
        def group(self, chapter, cards):
            return GroupReply(
                intro="本节列出通过当前原文核验的候选，具体条件与来源见各项正文。",
                groups=[]
                if chapter == "papers"
                else [{"title": "已核验候选", "card_ids": [card["card_id"] for card in cards]}],
            )

        def summarize(self, entries):
            return "本候选仅保留通过当前原文核验的条目，所有结论与适用条件均见对应正文和来源。"

    def projected(snapshot, *, keys=None):
        contents, cards = eligible(snapshot, keys=keys), []
        if keys is not None and set(contents) != set(keys):
            raise ValueError("current native receipts do not cover accepted items")
        for key, content in contents.items():
            cid, display, _, _ = rows[key]
            if display.source_type == "paper":
                origin = {"kind": "paper", "identifier": display.work_id.removeprefix("paper:")}
            else:
                repository, number = display.work_id.removeprefix("github:").rsplit("#", 1)
                origin = {"kind": "github_pr", "repository": repository, "pr_number": int(number)}
            cards.append(
                {
                    "card_id": cid,
                    "origin": origin,
                    "display_content": content.model_dump(mode="json"),
                }
            )
        candidate_batch = DailyReportInput(
            schema_version="daily-report-input/0.2",
            day=batch.day,
            synthetic=batch.synthetic,
            coverage_notice=batch.coverage_notice,
            cards=cards,
        )
        candidate = assemble(candidate_batch, FixedGrouping())
        validate_report(candidate, adapt_cards(candidate_batch))
        actual = {
            entry.card.card_id: entry.card.content
            for chapter in candidate.chapters
            for group in chapter.groups
            for entry in group.entries
        }
        if any(actual[rows[key][0]] != value for key, value in contents.items()):
            raise ValueError("candidate normalization changed reviewed fields")
        return candidate

    def render(snapshot, directory, *, keys=None):
        candidate = projected(snapshot, keys=keys)
        write_json(directory / "report.json", candidate.model_dump(mode="json"))
        # The renderer has a hard timeout and receives no model credentials/DB handles.
        program = (
            "import json,sys; from pathlib import Path; "
            "from sage_vllm_daily.contracts.daily_report import DailyReport; "
            "from sage_vllm_daily.orchestration.daily_report import export_editorial_report; "
            "p=Path.cwd(); r=DailyReport.model_validate_json((p/'report.json').read_bytes()); "
            "export_editorial_report(r,p,font_files=json.loads(sys.argv[1]))"
        )
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                program,
                json.dumps([str(path) for path in font_files] if font_files else None),
            ],
            cwd=directory,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=io_timeout(),
            check=True,
            env={
                "PATH": os.defpath,
                "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
                "HOME": str(directory),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )
        return candidate

    def inspect(directory):
        if options.inspect is None:
            return CheckResult(1, ("inspect_not_configured",))
        value = options.inspect(directory, timeout_seconds=io_timeout())
        if not isinstance(value, CheckResult):
            raise ValueError("inspect must return CheckResult")
        return value

    backends = {}
    for key in rows:

        def schema(snapshot, key=key):
            try:
                checked(key, snapshot.entries[key])
                return CheckResult(0)
            except (ValueError, TypeError, KeyError):
                return CheckResult(1, ("native_review_required",))

        backends[key] = build_repair_tool_executor(
            ws, key, callbacks=VerificationCallbacks(schema, render, inspect), mode=RepairMode(mode)
        )
    frozen, entries = {}, []
    for key, (cid, display, malformed, fields) in rows.items():
        if malformed:
            entries.append({"entry_id": key})
            continue
        try:
            checked(key, documents[key])
            verified = True
        except (ValueError, TypeError, KeyError):
            verified = False
        entries.append(
            replace(
                ws.repair_entry(
                    key,
                    native_verified=verified,
                    borderline=bool(fields),
                    validation_error=not verified,
                ),
                native_issues=() if verified and not fields else ("native_review_required",),
            )
        )
        script = []
        for round_number, edits in enumerate(options.frozen_edits.get(cid, ())[:2], 1):
            if not isinstance(edits, Mapping) or not set(edits) <= set(fields):
                break
            # Placeholder hashes are rebound from the current bundle before execution.
            before, bundle_hash = entries[-1].original_hash, "0" * 64

            def call(name, args, index):
                return ToolCall(
                    call_id=f"repair-{key}-{round_number}-{index}",
                    name=name,
                    arguments=args,
                    permission_scope=run_id,
                )

            calls = []
            if round_number == 1:
                calls.append(
                    call("read_entry_draft", {"entry_id": key, "expected_hash": before}, 1)
                )
                if entries[-1].sources:
                    source = entries[-1].sources[0]
                    calls.append(
                        call(
                            "read_source_evidence",
                            {
                                "source_id": source.source_id,
                                "content_hash": source.content_hash,
                                "json_pointer": "/text",
                            },
                            2,
                        )
                    )
            calls.extend(
                (
                    call(
                        "patch_entry_json",
                        {
                            "entry_id": key,
                            "target_ref": entries[-1].working_ref,
                            "expected_hash": before,
                            "ops": [
                                {"op": "replace", "path": "/body/" + name, "value": value}
                                for name, value in edits.items()
                            ],
                            "issue_ids": ["native_review_required"],
                        },
                        3,
                    ),
                    call("run_verify_exports_and_inspect", {"working_bundle_hash": bundle_hash}, 4),
                )
            )
            script.append(FrozenTurn(tool_calls=tuple(calls)))
        frozen[key] = tuple(script)
    by_ref = {entry.working_ref: entry for entry in entries if not isinstance(entry, dict)}

    def backend_for(entry, _):
        # Bind data-only replay calls to current hashes just before this item.
        # Earlier independent items may have changed the shared bundle already.
        state = {name: ws.read_entry(name) for name in rows}
        bound = []
        for turn in frozen.get(entry.entry_id, ()):
            calls = []
            for call in turn.tool_calls:
                args = call.to_dict()["arguments"]
                if call.name in {"read_entry_draft", "patch_entry_json"}:
                    args["expected_hash"] = hashlib.sha256(
                        json.dumps(
                            state[entry.entry_id],
                            sort_keys=True,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ).encode()
                    ).hexdigest()
                if call.name == "patch_entry_json":
                    for op in args["ops"]:
                        state[entry.entry_id]["body"][op["path"].removeprefix("/body/")] = op[
                            "value"
                        ]
                if call.name == "run_verify_exports_and_inspect":
                    hashes = {
                        name: hashlib.sha256(
                            json.dumps(
                                doc, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                            ).encode()
                        ).hexdigest()
                        for name, doc in state.items()
                    }
                    args["working_bundle_hash"] = hashlib.sha256(
                        json.dumps(
                            {
                                "run_id": run_id,
                                "report_date": ws.report_date,
                                "entries": hashes,
                                "originals": ws._original_files,
                            },
                            sort_keys=True,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ).encode()
                    ).hexdigest()
                calls.append(replace(call, arguments=args))
            bound.append(replace(turn, tool_calls=tuple(calls)))
        frozen[entry.entry_id] = tuple(bound)
        executor.frozen_turns[entry.entry_id] = tuple(bound)
        return backends[entry.entry_id]

    def model(request):
        entry = by_ref[request.input_ref]
        remaining = min(io_timeout(), request.run.deadline_epoch_s - time.time())
        return options.call_model(
            request,
            timeout_seconds=remaining,
            context={
                "entry_id": entry.entry_id,
                "card_id": rows[entry.entry_id][0],
                "replay_turns": frozen.get(entry.entry_id, ()),
            },
        )

    executor = ReviewRepairExecutor(
        RunEnvelope(
            contract_version=CONTRACT_VERSION,
            run_id=run_id,
            track=TrackKind.DAILY_REPORT,
            scope_ref=run_id,
            workflow_version="daily-editorial-v1",
            backend=RunnerBackend.SAGE_ISOLATED,
            source_commit="a416f576",
            input_hash=hashlib.sha256(baseline).hexdigest(),
            deadline_epoch_s=time.time() + max(0, stop_at - time.monotonic()),
            max_steps=limits.max_rounds,
            max_sends=limits.max_sends,
        ),
        mode=RepairMode(mode),
        limits=limits,
        backend_for=backend_for,
        call_model=model if options.call_model is not None else None,
        route=options.route or ModelRoute(reserved_units=100000),
        frozen_turns=frozen,
        emit_event=durable,
    )
    captured = []

    class Sink(SinkFunction):
        def execute(self, result):
            captured.append(result)

    env = LocalEnvironment("daily_editorial_repair")
    manager, before_jobs = env.jobmanager, set(env.jobmanager.jobs)
    try:
        env.from_batch([entries]).map(ReviewRepairOperator, executor, parallelism=1).sink(Sink)
        env.submit(autostop=True)
    finally:
        owned = set(manager.jobs) - before_jobs
        env.close()
        for job_id in owned:
            manager.delete_job(job_id, force=True)
            manager.deleted_jobs.pop(job_id, None)
        get_local_runtime_backend().stop()
    result = captured[0]
    ws.record_results(result)
    accepted = [
        item.outcome.item_id
        for item in result.items
        if item.outcome.status is ItemStatus.OK and item.audit.selected
    ]
    summary = {
        "mode": mode,
        "run_id": run_id,
        "operator_runs": 1,
        "items": len(result.items),
        "pending": len(result.pending_items),
        "publication_ready": False,
        "human_signoff_required": True,
        "workspace": str(ws.root.relative_to(output)),
        "candidate": None,
    }
    if accepted:
        from types import MappingProxyType

        from sage_vllm_daily.editorial.repair_tools import FrozenBundle

        with ws.locked():
            snapshot = FrozenBundle(
                run_id,
                ws.report_date,
                MappingProxyType({key: ws.read_entry(key) for key in rows}),
                ws.bundle_hash(),
            )
            directory = ws.root / "exports" / "final"
            directory.mkdir()
            try:

                def hashes():
                    values = {}
                    for path in directory.rglob("*"):
                        if _editorial_link(path):
                            raise ValueError("editorial export symlink rejected")
                        if path.is_file():
                            values[path.relative_to(directory).as_posix()] = hashlib.sha256(
                                path.read_bytes()
                            ).hexdigest()
                    return values

                final = render(snapshot, directory, keys=accepted)
                verify_exports(final, directory)
                before = hashes()
                check = inspect(directory)
                after = hashes()
                if archive is not None:
                    archive.verify_unchanged()
                if check.exit_code or before != after or snapshot.bundle_hash != ws.bundle_hash():
                    raise ValueError("editorial final native gate failed")
                qualifications = {
                    key: {
                        "entry_hash": ws.entry_hash(key),
                        "bundle_hash": snapshot.bundle_hash,
                        "export_hashes": after,
                    }
                    for key in accepted
                }
                write_json(ws.root / "final-qualifications.json", qualifications)
                if mode == "candidate":
                    destination = ws.root / "candidate"
                    shutil.copytree(directory, destination)
                    summary["candidate"] = str(destination.relative_to(output))
                summary["final_checks"] = "passed"
            except Exception:
                summary["final_checks"] = "failed"
                failed = tuple(
                    replace(
                        item,
                        outcome=ItemOutcome(
                            item_id=item.outcome.item_id,
                            status=ItemStatus.PENDING,
                            artifact_ref=item.outcome.artifact_ref,
                            diagnostic={"reason_code": "final_native_gate_failed"},
                        ),
                        audit=replace(
                            item.audit,
                            conclusion=ItemStatus.PENDING,
                            reason_code="final_native_gate_failed",
                        ),
                    )
                    if item.outcome.item_id in accepted
                    else item
                    for item in result.items
                )
                result = RepairBatchResult(failed)
                ws.record_results(result)
                summary["pending"] = len(result.pending_items)
    write_json(
        ws.root / "item-results.json",
        [
            {"outcome": item.outcome.to_dict(), "audit": item.audit.to_dict()}
            for item in result.items
        ],
    )
    ws.verify_originals_unchanged()
    if archive is not None:
        archive.verify_unchanged()
    if (output / "report.json").read_bytes() != baseline:
        raise ValueError("editorial baseline changed")
    write_json(ws.root / "result.json", summary)
    return summary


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
    repair_mode="off",
    repair_options=None,
):
    """No overwrite, no heuristic fallback, no publishing; failures end explicitly."""
    from sage_vllm_daily.contracts.paper_screening import (
        POLICY_SHA256,
        completion_readiness,
        selection_readiness,
    )

    _validate_repair_configuration(repair_mode, repair_options)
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
            newline="\n",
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
                    newline="\n",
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
        if repair_mode != "off":
            try:
                manifest["editorial_repair"] = _editorial_delivery(
                    batch,
                    report,
                    output,
                    mode=repair_mode,
                    options=repair_options,
                    originals=originals,
                    sources=reader_audit_sources,
                    responses=responses,
                    diagnostics=diagnostics,
                    font_files=font_files,
                )
            except Exception:
                # Editorial opt-in failure cannot rewrite or suppress the baseline.
                manifest["editorial_repair"] = {
                    "mode": repair_mode,
                    "status": "failed",
                    "publication_ready": False,
                }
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
