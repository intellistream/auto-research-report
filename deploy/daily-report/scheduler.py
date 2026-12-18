#!/usr/bin/env python3
"""Persistent, single-worker daily generation. Program checks never approve source QA."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import runpy
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time as clock
import uuid
import zlib
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

FROZEN_COMMIT = "acff459c4a5b36eda482aa71936f3105950f358e"
ARXIV_GENERATOR_COMMIT = "0fdf0d94b6e70a2d672dd883ca0b0ee8c83a5936"
FIRST_DAY = date(2026, 11, 23)
BEIJING = ZoneInfo("Asia/Shanghai")
SECRET_KEYS = frozenset({"GITHUB_TOKEN", "OPENCODE_GO_API_KEY"})
OPTIONAL_SECRET_KEYS = frozenset({"GENNOVA_9470_API_KEY"})
REQUIRED_CHECKS = (
    "chinese_titles",
    "reader_overview_sources",
    "reader_overview_theme_sentences",
    "reader_placeholders",
    "structure_coverage_originals_numbers_intros",
    "diagram_structure_positions_numbers",
    "markdown_word_text_sources_image",
    "word_font_settings",
    "word_figure_alignment",
)
SUCCESS = {"review_ready", "published"}


def paper_selection_ready(audit):
    return runpy.run_path(str(Path(__file__).with_name("coverage_gate.py")))["selection_ready"](
        audit
    )


class Busy(RuntimeError):
    pass


class GateError(ValueError):
    pass


class _DayConflict(Exception):
    """An unregistered date acquired external contents before its state commit."""


def _real_directory(path: Path):
    metadata = os.lstat(path)
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or getattr(os.path, "isjunction", lambda _: False)(path)
        or getattr(metadata, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    ):
        raise ValueError("Scheduler directory must be real, not a link or reparse point")
    return metadata


def _entry_identity(metadata):
    return metadata.st_dev, metadata.st_ino, stat.S_IFMT(metadata.st_mode)


def _remove_owned_empty_directory(path, identity, root):
    try:
        if not path.resolve(strict=True).is_relative_to(root):
            return
        for parent in path.parents:
            _real_directory(parent)
            if parent == root:
                break
        if _entry_identity(_real_directory(path)) == identity:
            os.rmdir(path)
    except (OSError, ValueError):
        # A replaced or populated directory belongs to the archive; never recurse.
        pass


def _own_directory(path, cleanup, root):
    os.mkdir(path, mode=0o700)
    identity = _entry_identity(_real_directory(path))
    cleanup.callback(_remove_owned_empty_directory, path, identity, root)
    return identity


def _exclusive_job(path, job, *, created):
    payload = (json.dumps(job, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except FileExistsError as error:
        raise _DayConflict from error
    with os.fdopen(descriptor, "wb") as stream:
        identity = _entry_identity(os.fstat(stream.fileno()))
        created(identity, payload)
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
        return identity


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def stamp(value: datetime | None = None) -> str:
    return (value or utcnow()).astimezone(timezone.utc).isoformat()


def read_json(path: Path) -> Any:
    if path.is_symlink():
        raise ValueError(f"Refusing a symlink: {path.name}")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def atomic_json(path: Path, value: Any, *, before_replace=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError(f"Refusing a symlink: {path.name}")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".pending-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            os.chmod(temporary, 0o600)
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if before_replace is not None:
            before_replace()
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def digest(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or symlink artifact: {path.name}")
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def inside(path: Path, root: Path) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError("Checkpoint or job path is outside the persistent data directory")
    return resolved


def persistent_file(path: Path, root: Path) -> Path:
    """Bind queued selection inputs to regular files in the persistent archive."""
    path = path if path.is_absolute() else Path.cwd() / path
    if (
        any(
            part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction())
            for part in (path, *path.parents)
        )
        or not path.is_file()
        or not stat.S_ISREG(path.stat().st_mode)
    ):
        raise ValueError("Paper selection input must be a regular file")
    return inside(path, root)


def has_reader_products(reader: Path, root: Path) -> bool:
    """Only source-bound drafts with a matching delivery receipt are reusable."""
    try:
        entries, deliveries = (
            read_json(persistent_file(reader / name, root))
            for name in ("reader-entries.json", "reader-delivery.json")
        )
        return (
            isinstance(entries, dict)
            and isinstance(deliveries, dict)
            and any(
                isinstance(entry, dict)
                and isinstance(entry.get("source_sha256"), str)
                and re.fullmatch(r"[0-9a-f]{64}", entry["source_sha256"])
                and isinstance(entry.get("fields"), dict)
                and all(
                    isinstance(entry["fields"].get(key), str) and entry["fields"][key].strip()
                    for key in ("title_zh", "problem", "optimization", "effects_and_limits")
                )
                and isinstance(deliveries.get(cid), dict)
                and isinstance(deliveries[cid].get("receipt"), dict)
                and deliveries[cid]["receipt"].get("source_sha256") == entry["source_sha256"]
                for cid, entry in entries.items()
            )
        )
    except (OSError, ValueError, TypeError):
        return False


def check_paper_screen_evidence(
    path: Path, root: Path, day: str, expected_sha256: str | None = None
) -> str:
    """Scope immutable packet inputs; the original source parser owns their meaning."""
    path = persistent_file(path, root)
    before = digest(path)
    if expected_sha256 is not None and before != expected_sha256:
        raise ValueError("Paper screen evidence changed")
    packet = read_json(path)
    if (
        not isinstance(packet, dict)
        or packet.get("schema_version") != "paper-screen-evidence/1"
        or ("day" in packet and packet["day"] != day)
        or not isinstance(packet.get("candidates"), dict)
        or not isinstance(packet.get("source_files"), dict)
    ):
        raise ValueError("Invalid dated paper screen evidence packet")
    references = {}
    for name, checksum in packet["source_files"].items():
        if (
            not isinstance(name, str)
            or not Path(name).is_absolute()
            or not isinstance(checksum, str)
            or not re.fullmatch(r"[0-9a-f]{64}", checksum)
        ):
            raise ValueError("Invalid paper screen evidence source reference")
        file = persistent_file(Path(name), root)
        if file in references or digest(file) != checksum:
            raise ValueError("Paper screen evidence source changed or is aliased")
        references[file] = checksum
    for candidate in packet["candidates"].values():
        supplements = candidate.get("supplements", []) if isinstance(candidate, dict) else None
        if not isinstance(supplements, list):
            raise ValueError("Invalid paper screen evidence supplements")
        for supplement in supplements:
            if not isinstance(supplement, dict):
                raise ValueError("Invalid paper screen evidence supplement")
            source_root = supplement.get("source_root")
            source_files = supplement.get("source_files")
            specification = supplement.get("source_spec")
            if (
                not isinstance(source_root, str)
                or not Path(source_root).is_absolute()
                or not isinstance(source_files, dict)
                or not isinstance(specification, dict)
                or not {"body", "http_receipts"} <= specification.keys()
            ):
                raise ValueError("Invalid paper screen evidence source archive")
            source = inside(Path(source_root), root)
            if not source.is_dir() or Path(source_root).is_symlink():
                raise ValueError("Paper screen evidence source archive is unavailable")
            for name, checksum in source_files.items():
                if (
                    not isinstance(name, str)
                    or Path(name).is_absolute()
                    or ".." in Path(name).parts
                ):
                    raise ValueError("Paper screen evidence supplement path escapes its archive")
                file = persistent_file(source / name, root)
                if (
                    not file.is_relative_to(source)
                    or file not in references
                    or references[file] != checksum
                ):
                    raise ValueError("Paper screen evidence supplement is not hash-bound")
            if any(
                not isinstance(specification[key], str) or specification[key] not in source_files
                for key in ("body", "http_receipts")
            ):
                raise ValueError("Paper screen evidence specification is not hash-bound")
    if digest(path) != before or any(digest(file) != value for file, value in references.items()):
        raise ValueError("Paper screen evidence changed while validating")
    return before


def validate_paper_selection(
    selection: Path,
    cards: Path,
    *,
    day: str,
    collection: Path,
    reader_checkpoint: Path | None,
    generator_src: Path,
    data_root: Path,
) -> dict[str, Any]:
    """Load the same stdlib-only contract from the configured generator source."""
    selection = persistent_file(selection, data_root)
    contract = generator_src / "sage_vllm_daily/contracts/paper_screening.py"
    digest(contract)
    helper = runpy.run_path(str(contract))
    validator = helper["validate_selection"]
    coverage = runpy.run_path(str(Path(__file__).with_name("coverage_gate.py")))
    replay = coverage["paper_selection_source_replay"](generator_src)
    before = digest(selection)
    # Inspect original names before the portable contract normalizes references.
    audit_value = read_json(selection)
    if not isinstance(audit_value, dict) or not isinstance(
        audit_value.get("files_sha256", {}), dict
    ):
        raise ValueError("Invalid paper selection archive")
    for name, checksum in audit_value.get("files_sha256", {}).items():
        if digest(persistent_file(Path(name), data_root)) != checksum:
            raise ValueError("Paper selection archive input changed")
    references = helper["selection_references"](selection)
    if not isinstance(references, dict):
        raise ValueError("Invalid paper selection input references")
    snapshots = {}
    for name, checksum in references.items():
        if (
            not isinstance(name, str)
            or not isinstance(checksum, str)
            or not re.fullmatch(r"[0-9a-f]{64}", checksum)
        ):
            raise ValueError("Invalid paper selection input reference")
        path = persistent_file(Path(name), data_root)
        if digest(path) != checksum:
            raise ValueError("Paper selection archive input changed")
        snapshots[path] = checksum
    coverage_disposition = None
    if audit_value.get("mode") == "normal":
        native_ids = {helper["paper_identity"](row) for row in helper["load_items"](cards)}
        if set(audit_value.get("selected_card_ids", [])) - native_ids:
            coverage_disposition = helper["analysis_failure_coverage"](
                cards, selection, day=day, collection_path=collection
            )
    audit = validator(
        selection,
        cards,
        day=day,
        collection_path=collection,
        # The audit owns its original reader anchor. A newer recovery draft is
        # not allowed to replace that anchor during selection validation.
        reader_checkpoint=None,
        source_snapshot_replay=replay,
        coverage_disposition=coverage_disposition,
    )
    inputs = read_json(persistent_file(Path(audit["inputs_ref"]["path"]), data_root))
    if (audit["mode"] == "normal" and inputs.get("reader_checkpoint_ref") is not None) or (
        audit["mode"] == "recovery" and not inputs.get("reader_checkpoint_ref")
    ):
        raise ValueError("Paper selection mode and original reader binding differ")
    if digest(selection) != before or any(
        digest(path) != checksum for path, checksum in snapshots.items()
    ):
        raise ValueError("Paper selection changed while validating")
    return audit


def _has_pending_binding(proof):
    return (
        isinstance(proof, dict)
        and proof.get("mode") == "normal"
        and proof.get("status") == "pending"
        and isinstance(proof.get("pending_card_ids"), list)
        and bool(proof["pending_card_ids"])
        and all(isinstance(key, str) and key for key in proof["pending_card_ids"])
        and isinstance(proof.get("path"), str)
        and bool(proof["path"].strip())
        and isinstance(proof.get("sha256"), str)
        and re.fullmatch("[0-9a-f]{64}", proof["sha256"]) is not None
    )


def _pending_selection(record, root):
    """A pending marker on either side requires a matching proof and attempt."""
    command = record.get("command")
    if not isinstance(command, (list, tuple)):
        command = ()
    attempts = record.get("attempts")
    last = attempts[-1] if isinstance(attempts, list) and attempts else None
    proof = record.get("paper_selection")
    if (
        "--paper-screen-only" in command
        and isinstance(proof, dict)
        and proof.get("mode") == "recovery"
    ):
        return None
    if not (
        record.get("legacy_pending_reuse") is True
        or isinstance(last, dict)
        and (last.get("paper_selection_status") == "pending" or "paper_selection_output" in last)
        or isinstance(proof, dict)
        and proof.get("mode") == "normal"
        or "paper_selection" in record
        and "--paper-high-value-screen" in command
    ):
        return None
    if (
        not _has_pending_binding(proof)
        or not isinstance(last, dict)
        or "run" not in command
        or "--paper-high-value-screen" not in command
        or "--paper-screen-only" in command
        or last.get("paper_selection_output") != proof["path"]
        or last.get("paper_selection_sha256") != proof["sha256"]
        or last.get("paper_selection_status") != "pending"
        or record.get("last_exit_code") not in (None, 2)
        or last.get("returncode") not in (None, 2)
    ):
        raise GateError("Original pre-analysis selection inheritance is unproven")
    selection = persistent_file(Path(proof["path"]), root)
    if digest(selection) != proof["sha256"]:
        raise GateError("Inherited paper selection changed")
    return selection, proof["sha256"]


def _pending_recovery_hint(day, proof):
    command = f"run-once --date {day} --retry --paper-selection-checkpoint <verified-path>"
    if not _has_pending_binding(proof):
        return (
            "Normal recovery requires the original pending paper selection proof. "
            f"The paper_selection binding in state.json for {day} is missing or invalid. "
            "--paper-selection-checkpoint alone cannot replace it. Verify and restore the "
            "original binding from a trusted historical backup or sealed archive first. "
            "Without one, keep this day blocked for manual review and do not rerun. "
            f"Only after restoration use {command}"
        )
    return (
        f"Cannot inherit sealed paper selection for {day}. Verify the original command, "
        "attempt and pending paper_selection path and SHA-256 against the trusted archive. "
        "Restore any mismatch before retrying. If unverifiable, keep this day blocked. "
        f"After verification use {command}"
    )


def validate_normal_paper_recovery(
    selection: Path,
    checksum: str,
    proof: dict[str, Any],
    *,
    day: str,
    collection: Path,
    generator_src: Path,
    data_root: Path,
) -> dict[str, Any]:
    """Verify the original pre-analysis pending archive and its converged descendant."""
    if not _has_pending_binding(proof):
        raise ValueError(_pending_recovery_hint(day, proof))

    def load(path, expected):
        path = persistent_file(Path(path), data_root)
        if digest(path) != expected:
            raise ValueError("Paper selection changed while planning the attempt")
        value = read_json(path)
        if not isinstance(value, dict) or not isinstance(value.get("inputs_ref"), dict):
            raise ValueError("Invalid paper selection input reference")
        ref = value["inputs_ref"]
        inputs_path = persistent_file(Path(ref["path"]), data_root)
        if digest(inputs_path) != ref["sha256"]:
            raise ValueError("Paper selection inputs changed")
        inputs = read_json(inputs_path)
        if not isinstance(inputs, dict) or not isinstance(inputs.get("parent_cards_ref"), dict):
            raise ValueError("Invalid paper selection parent reference")
        parent_ref = inputs["parent_cards_ref"]
        parent = persistent_file(Path(parent_ref["path"]), data_root)
        if digest(parent) != parent_ref["sha256"]:
            raise ValueError("Paper selection parent changed")
        audit = validate_paper_selection(
            path,
            parent,
            day=day,
            collection=collection,
            reader_checkpoint=None,
            generator_src=generator_src,
            data_root=data_root,
        )
        if audit["mode"] != "normal" or inputs.get("reader_checkpoint_ref") is not None:
            raise ValueError("Normal paper recovery cannot reuse an old Reader")
        if digest(path) != expected:
            raise ValueError("Paper selection changed while validating recovery")
        return audit, inputs

    old, before = load(proof["path"], proof["sha256"])
    new, after = load(selection, checksum)
    if old["status"] != "pending" or old["pending_card_ids"] != proof["pending_card_ids"]:
        raise ValueError("Original pending paper selection proof differs")
    if (
        set(before) != set(after)
        or json.dumps({k: v for k, v in before.items() if k != "candidates"}, sort_keys=True)
        != json.dumps({k: v for k, v in after.items() if k != "candidates"}, sort_keys=True)
        or Path(after["collection"]["path"]).resolve() != collection.resolve()
    ):
        raise ValueError("Paper selection frozen inputs or collection changed")
    old_rows = {row["card_id"]: row for row in old["decisions"]}
    new_rows = {row["card_id"]: row for row in new["decisions"]}
    if set(old_rows) != set(new_rows) or set(before["candidates"]) != set(after["candidates"]):
        raise ValueError("Paper selection candidate inventory changed")
    pending = set(old["pending_card_ids"])
    for cid, row in old_rows.items():
        if cid not in pending and json.dumps(
            [row, before["candidates"][cid]], sort_keys=True
        ) != json.dumps([new_rows[cid], after["candidates"][cid]], sort_keys=True):
            raise ValueError("Paper selection changed an originally decided row")
        if any(
            before["candidates"][cid][key] != after["candidates"][cid][key]
            for key in ("candidate_sha256", "arxiv_id", "version", "title", "url")
        ):
            raise ValueError("Paper selection parent identity changed")
    return new


def check_queued_paper_selection(owner: dict[str, Any], root: Path) -> None:
    """Recheck the exact queued path and bytes before work and before acceptance."""
    path = owner.get("paper_selection_checkpoint")
    checksum = owner.get("paper_selection_sha256")
    if path is None and checksum is None:
        if not {"--paper-selection-checkpoint", "--paper-selection-sha256"}.intersection(
            owner.get("command", ())
        ):
            return
        raise ValueError("Queued paper selection binding is missing")
    if path is None or not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum):
        raise ValueError("Queued paper selection checksum is invalid")
    selection = persistent_file(Path(path), root)
    if digest(selection) != checksum:
        raise ValueError("Queued paper selection changed")
    command = owner["command"]
    for flag, value in (
        ("--paper-selection-checkpoint", str(selection)),
        ("--paper-selection-sha256", checksum),
    ):
        if command.count(flag) != 1 or command[command.index(flag) + 1] != value:
            raise ValueError("Queued paper selection binding differs")


def check_queued_priority_recovery(owner: dict[str, Any], root: Path) -> None:
    path, checksum = owner.get("priority_plan_recovery"), owner.get("priority_plan_recovery_sha256")
    command = owner.get("command", [])
    flags = ("--priority-plan-recovery", "--priority-plan-recovery-sha256")
    if path is None and checksum is None and not set(flags).intersection(command):
        return
    if path is None or not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum):
        raise ValueError("Queued priority recovery binding is missing")
    file = persistent_file(Path(path), root)
    if digest(file) != checksum:
        raise ValueError("Queued priority recovery changed")
    for flag, value in zip(flags, (str(file), checksum), strict=True):
        if (
            command.count(flag) != 1
            or command[command.index(flag) + 1] != value
            or any(arg.startswith(flag + "=") for arg in command)
        ):
            raise ValueError("Queued priority recovery binding differs")


def check_analysis_resume_job(
    record: dict[str, Any],
    *,
    day: str,
    checkpoint: Path,
    collection: Path,
    selection: Path,
    checksum: str,
    root: Path,
    generator_src: Path,
) -> None:
    """Cross-check the original generation job against its retained attempt and state."""
    error = "Analysis recovery original scheduled job or attempt differs"
    if (
        checkpoint.name != "analysis.json"
        or not checkpoint.parent.name.endswith((".analysis", ".failed"))
        or checkpoint.parents[1].name != day
        or checkpoint.parents[2].name != "generate"
    ):
        raise ValueError(error)
    attempt = checkpoint.parents[3]
    job_path = persistent_file(attempt / "job.json", root)
    before = digest(job_path)
    job = read_json(job_path)
    contract = generator_src / "sage_vllm_daily/contracts/scheduled_analysis.py"
    digest(contract)
    validate = runpy.run_path(str(contract))["validate_scheduled_analysis_job"]
    options = {
        "day": day,
        "attempt_dir": attempt,
        "collection_path": collection,
        "selection_path": selection,
        "selection_sha256": checksum,
    }
    validate(job, **options)
    check_queued_paper_selection(job, root)
    attempts = record.get("attempts")
    if (
        not isinstance(attempts, list)
        or not attempts
        or any(
            not isinstance(row, dict) or not isinstance(row.get("attempt_dir"), str)
            for row in attempts
        )
    ):
        raise ValueError(error)
    matches = [row for row in attempts if Path(row["attempt_dir"]).resolve() == attempt]
    if len(matches) != 1:
        raise ValueError(error)
    original = matches[0]
    if not {"phase", "attempt_dir", "output_root"} <= original.keys():
        raise ValueError(error)
    validate(original, **options)
    if job["job_id"] != original["job_id"] or job["command"] != original["command"]:
        raise ValueError(error)
    # State names the latest attempt; it may be newer than the INITIAL's owner.
    for field in (
        "job_id",
        "phase",
        "attempt_dir",
        "output_root",
        "command",
        "paper_selection_checkpoint",
        "paper_selection_sha256",
    ):
        if record.get(field) != attempts[-1].get(field):
            raise ValueError(error)
    if "job_file" in record and inside(Path(record["job_file"]), root) != (
        Path(attempts[-1]["attempt_dir"]).resolve() / "job.json"
    ):
        raise ValueError(error)
    if digest(job_path) != before:
        raise ValueError("Analysis recovery original scheduled job changed")


def paper_screen_output(command: list[str], root: Path, day: str) -> Path:
    """The screen-only CLI writes beside its precise, uncreated report directory."""
    if command.count("--output") != 1 or "assemble-report" not in command:
        raise ValueError("Paper screening-only requires the original assembly command")
    output = inside(Path(command[command.index("--output") + 1]), root / "days" / day)
    return inside(
        output.with_name(output.name + ".paper-screen") / "selection.json", root / "days" / day
    )


def source_review_paths(seed_path: Path, root: Path) -> None:
    """Constrain formal scheduler input archives to its trusted data directory.

    The standalone generator CLI may read explicitly hash-bound archives
    elsewhere. A scheduled production attempt must stay inside its data_dir,
    including every ancestor source-review checkpoint's own seed references.
    Detailed source/receipt validation remains the generator core's contract.
    """
    seen: set[Path] = set()

    def scoped(value: Any) -> Path:
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ValueError("Source-review input paths must be absolute and inside data_dir")
        return inside(Path(value), root)

    def visit(path: Path) -> None:
        path = inside(path, root)
        if path in seen:
            raise ValueError("Cyclic source-review checkpoint references")
        seen.add(path)
        seed = read_json(path)
        if not isinstance(seed, dict):
            raise ValueError("Source-review seed must be an object")
        scoped(seed.get("source_root"))
        for field in ("initial_checkpoint", "parent_report"):
            reference = seed.get(field)
            if not isinstance(reference, dict):
                raise ValueError("Source-review seed is missing an input archive reference")
            scoped(reference.get("path"))
        previous = seed.get("previous_source_review")
        if previous is not None:
            if not isinstance(previous, dict):
                raise ValueError("Invalid previous source-review reference")
            checkpoint = scoped(previous.get("path"))
            visit(checkpoint / "seed.json")

    visit(seed_path)


@contextmanager
def file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError(f"Refusing a symlink lock: {path.name}")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    stream = os.fdopen(fd, "r+b", buffering=0)
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            if not os.fstat(fd).st_size:
                stream.write(b"\0")
            stream.seek(0)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise Busy("Another scheduler or generator is active") from error
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise Busy("Another scheduler or generator is active") from error
        locked = True
        yield fd
    finally:
        if locked:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        stream.close()


def is_locked(path: Path) -> bool:
    try:
        with file_lock(path):
            return False
    except Busy:
        return True


def private_environment(path: Path) -> dict[str, str]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("The protected JSON environment file is missing or is a symlink")
    metadata = path.stat()
    if os.name == "posix":
        if metadata.st_mode & 0o077 or metadata.st_uid != os.geteuid():
            raise ValueError(
                "The protected JSON environment file must be owned by this user and mode 0600"
            )
    value = read_json(path)
    if (
        not isinstance(value, dict)
        or not SECRET_KEYS <= set(value)
        or set(value) - SECRET_KEYS - OPTIONAL_SECRET_KEYS
    ):
        raise ValueError(
            "The protected environment file requires GitHub and OpenCode credentials; "
            "only the dedicated 9470 credential is optional"
        )
    if any(
        not isinstance(item, str) or not item.strip() or "\x00" in item for item in value.values()
    ):
        raise ValueError("A required credential is empty or invalid")
    return value


def generator_environment(secret: dict[str, str]) -> dict[str, str]:
    # Do not inherit deployment PYTHONPATH/PYTHONHOME or unrelated model overrides.
    keep = {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "SYSTEMROOT",
        "WINDIR",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "SAGE_DAILY_MIN_COMPLETION_RATIO",
        "SAGE_DAILY_MIN_SCREEN_RATIO",
        "SAGE_DAILY_MIN_WRITTEN_RATIO",
        "GENNOVA_9470_ENABLED",
        "GENNOVA_9470_BASE_URL",
        "GENNOVA_9470_MODEL",
        "GENNOVA_9470_MAX_CONCURRENCY",
        "GENNOVA_9470_USER_AGENT",
        "GENNOVA_9470_FALLBACK_ENABLED",
    }
    result = {key: value for key, value in os.environ.items() if key in keep}
    result.update(secret)
    result.update(
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        PYTHONUNBUFFERED="1",
        PYTHONNOUSERSITE="1",
        TZ="Asia/Shanghai",
    )
    return result


def verify_commit_release(commit: str, source: Path, command: list[str], *, require_arxiv=False):
    """A new commit is admitted by its immutable release, never by hash shape alone."""
    if not isinstance(commit, str) or re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise ValueError("This scheduler requires a verified, pinned generator commit")
    root = source.parent
    entrypoint = root / "entrypoint.py"
    if (
        source.name != "generator"
        or not source.is_dir()
        or entrypoint.is_symlink()
        or not entrypoint.is_file()
        or len(command) < 3
        or "-I" not in command[1:-1]
        or any(part not in {"-I", "-B", "-u"} for part in command[1:-1])
        or Path(command[-1]).resolve() != entrypoint.resolve()
    ):
        raise ValueError("Generator command and commit release layout differ")
    receipt = read_json(root / "release-receipt.json")
    files = receipt.get("files_sha256")
    if (
        receipt.get("source_commit") != commit
        or not isinstance(files, dict)
        or not files
        or "entrypoint.py" not in files
        or not any(name.startswith("generator/src/") for name in files)
    ):
        raise ValueError("Generator commit differs from the release receipt")
    if require_arxiv and receipt.get("arxiv_date_basis") != "announcement":
        raise ValueError("Commit release does not declare the arXiv announcement contract")
    actual = set()
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError("Commit release contains a symlink")
        if path.is_file() and path != root / "release-receipt.json":
            actual.add(path.relative_to(root).as_posix())
    if actual != set(files):
        raise ValueError("Commit release file inventory differs from its receipt")
    for name, expected in files.items():
        relative = Path(name)
        path = root / relative
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or not path.resolve().is_relative_to(root.resolve())
            or digest(path) != expected
        ):
            raise ValueError("Commit release checksum differs: " + name)
    return receipt


@dataclass(frozen=True)
class Config:
    data_dir: Path
    source_dir: Path
    font_file: Path
    env_file: Path
    generator_command: tuple[str, ...]
    generator_commit: str = FROZEN_COMMIT
    start_date: date = FIRST_DAY
    daily_time: time = time(7)
    poll_seconds: int = 60
    retry_delay_seconds: int = 900
    max_automatic_attempts: int = 3
    process_timeout_seconds: int = 14400
    max_log_bytes: int = 20 * 1024 * 1024
    arxiv_inference: bool = False

    @classmethod
    def load(cls, path: Path) -> "Config":
        values = read_json(path)
        if not isinstance(values, dict):
            raise ValueError("Scheduler configuration must be an object")
        allowed = {
            "schema_version",
            "timezone",
            "data_dir",
            "source_dir",
            "font_file",
            "env_file",
            "generator_command",
            "generator_commit",
            "start_date",
            "daily_time",
            "poll_seconds",
            "retry_delay_seconds",
            "max_automatic_attempts",
            "process_timeout_seconds",
            "max_log_bytes",
            "arxiv_inference",
        }
        if set(values) - allowed or values.get("schema_version", 1) != 1:
            raise ValueError("Unknown scheduler setting or schema version")
        if values.get("timezone", "Asia/Shanghai") != "Asia/Shanghai":
            raise ValueError("The reporting timezone must be Asia/Shanghai")
        generator_commit = values.get("generator_commit", FROZEN_COMMIT)
        arxiv_inference = values.get("arxiv_inference", False)
        if type(arxiv_inference) is not bool:
            raise ValueError("arxiv_inference must be a boolean")
        command = values.get("generator_command")
        if (
            not isinstance(command, list)
            or not command
            or any(not isinstance(part, str) or not part or "\x00" in part for part in command)
        ):
            raise ValueError("generator_command must be a nonempty argument array")
        if command[-2:] == ["-m", "sage_vllm_daily.cli"]:
            raise ValueError(
                "v2.0 cli.py has no module entrypoint; use sage-daily or an isolated main() call"
            )

        def location(key: str) -> Path:
            value = values.get(key)
            if not isinstance(value, str) or not value:
                raise ValueError(f"Missing path setting: {key}")
            candidate = Path(value).expanduser()
            candidate = candidate if candidate.is_absolute() else path.resolve().parent / candidate
            if key == "env_file" and candidate.is_symlink():
                raise ValueError("The protected environment file cannot be a symlink")
            return candidate.resolve()

        start = date.fromisoformat(values.get("start_date", FIRST_DAY.isoformat()))
        if start < FIRST_DAY:
            raise ValueError("Never regenerate reports before 2026-11-23")
        daily = time.fromisoformat(values.get("daily_time", "07:00"))
        if daily.tzinfo is not None or daily.second or daily.microsecond:
            raise ValueError("daily_time must be a local HH:MM value")
        options = {}
        for key, default in (
            ("poll_seconds", 60),
            ("retry_delay_seconds", 900),
            ("max_automatic_attempts", 3),
            ("process_timeout_seconds", 14400),
            ("max_log_bytes", 20 * 1024 * 1024),
        ):
            value = values.get(key, default)
            if type(value) is not int or value < 1:
                raise ValueError(f"{key} must be a positive integer")
            options[key] = value
        locations = {
            key: location(key) for key in ("data_dir", "source_dir", "font_file", "env_file")
        }
        if generator_commit not in (FROZEN_COMMIT, ARXIV_GENERATOR_COMMIT):
            verify_commit_release(
                generator_commit, locations["source_dir"], command, require_arxiv=arxiv_inference
            )
        elif arxiv_inference and generator_commit != ARXIV_GENERATOR_COMMIT:
            raise ValueError("arxiv_inference requires a verified arXiv-capable generator")
        return cls(
            *(locations[key] for key in ("data_dir", "source_dir", "font_file", "env_file")),
            tuple(command),
            generator_commit=generator_commit,
            start_date=start,
            daily_time=daily,
            arxiv_inference=arxiv_inference,
            **options,
        )

    def due_through(self, now: datetime) -> date:
        local = now.astimezone(BEIJING)
        return local.date() - timedelta(days=1 if local.time() >= self.daily_time else 2)


def process_identity(pid: int) -> str | None:
    try:
        # Linux starttime prevents adopting an unrelated process after PID reuse.
        text = Path(f"/proc/{pid}/stat").read_text()
        return text.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def process_alive(pid: int | None, identity: str | None = None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        # os.kill(pid, 0) terminates processes on Windows; query instead.
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            exit_code = wintypes.DWORD()
            kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
            return (
                bool(kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)))
                and exit_code.value == 259
            )
        finally:
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            kernel.CloseHandle(handle)
    try:
        if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
            return False
    except (OSError, IndexError):
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return identity is None or process_identity(pid) == identity


def discover_resume(output: Path, day: str) -> dict[str, str]:
    result: dict[str, str] = {}
    day_root = output / day
    analyses = [
        *day_root.glob("*.analysis/analysis.json"),
        *day_root.glob("*.failed/analysis.json"),
    ]
    if analyses:
        result["analysis_checkpoint"] = str(
            max(analyses, key=lambda p: p.stat().st_mtime_ns).resolve()
        )
    reports = [
        p for p in day_root.glob("live-*/daily-report") if not p.parent.name.endswith(".failed")
    ]
    if len(reports) == 1:
        report = reports[0]
        result["reader_checkpoint"] = str(report.resolve())
        failures = report / "analysis-failures.json"
        analysis_complete = failures.is_file() and read_json(failures) == []
        for cards in (report.parent / "cards.jsonl", report / "cards.jsonl"):
            if cards.is_file() and analysis_complete:
                result["cards"] = str(cards.resolve())
                break
    return result


def verified_collection(day_root: Path, day: str) -> Path | None:
    found = []
    for manifest in (day_root / "collections" / day).glob("*/manifest.json"):
        if (
            not manifest.parent.name.endswith(".pending")
            and read_json(manifest).get("status") == "complete"
        ):
            found.append(manifest.parent.resolve())
    if len(found) > 1:
        raise ValueError("Multiple complete collections require an explicit operator choice")
    return found[0] if found else None


def partial_collection(day_root: Path, day: str) -> Path | None:
    """Route a unique failed-source lineage to native validation, never re-screen it.

    The generator validates the complete archive before any source operation.
    The controller only selects its same-day immutable lineage leaf.
    """
    candidates, superseded = {}, set()
    for manifest in (day_root / "collections" / day).glob("*/manifest.json"):
        if manifest.parent.name.endswith(".pending"):
            continue
        value = read_json(manifest)
        if value.get("status") != "partial":
            continue
        candidates[digest(manifest)] = manifest.parent.resolve()
        recovery = value.get("source_recovery")
        if recovery:
            superseded.add(recovery["parent_manifest_sha256"])
    leaves = [path for checksum, path in candidates.items() if checksum not in superseded]
    if len(leaves) > 1:
        raise ValueError("Multiple partial source lineages require an explicit operator choice")
    return leaves[0] if leaves else None


def collection_failure(day_root: Path, day: str, started_at: str) -> dict | None:
    """Keep a new attempt's sealed source failure ahead of absent report errors."""
    found = []
    for manifest in (day_root / "collections" / day).glob("*/manifest.json"):
        value = read_json(manifest)
        if value.get("status") not in {"partial", "failed"}:
            continue
        collection = manifest.with_name("collection.json")
        if digest(collection) != value.get("files", {}).get("collection.json"):
            raise ValueError("Failed source collection hash differs")
        bundle = read_json(collection)
        if datetime.fromisoformat(bundle["started_at"]) < datetime.fromisoformat(started_at):
            continue
        failures = [
            {key: row.get(key) for key in ("source_type", "scope", "code")}
            for row in bundle.get("failures", [])
        ]
        found.append(
            {
                "stage": "collection",
                "collection": str(manifest.parent.resolve()),
                "manifest_sha256": digest(manifest),
                "status": value["status"],
                "source_errors": failures,
            }
        )
    if len(found) > 1:
        raise ValueError("Multiple failed collections belong to this attempt")
    return found[0] if found else None


def candidate_paths(output: Path, day: str) -> dict[str, Any]:
    reports = [
        p
        for p in (output / day).glob("live-*/daily-report")
        if not p.parent.name.endswith(".failed") and (p / "manifest.json").is_file()
    ]
    if len(reports) != 1:
        raise GateError("Expected exactly one delivered daily-report manifest")
    report = reports[0].resolve()
    names = {
        "manifest": "manifest.json",
        "report_json": "report.json",
        "flow_png": "flow.png",
        "report_docx": "report.docx",
        "reader_delivery": "reader-delivery.json",
    }
    return {
        "run_root": str(output.resolve()),
        "report_dir": str(report),
        **{key: str(report / name) for key, name in names.items() if (report / name).is_file()},
    }


_EXPORTS = {"report.json", "report.md", "report.docx", "flow.svg", "flow.png", "numbers.json"}


def _docx_targets(package, part):
    """Resolve internal OPC relationships relative to their owning part."""
    directory, name = posixpath.split(part)
    rels = posixpath.join(directory, "_rels", name + ".rels")
    try:
        data = package.read(rels)
    except KeyError:
        if part:
            return  # A leaf part need not have its own relationships.
        raise
    ns = "{http://schemas.openxmlformats.org/package/2006/relationships}"
    root = ET.fromstring(data)
    if root.tag != ns + "Relationships":
        raise GateError("Invalid report.docx relationships")
    for rel in root.findall(ns + "Relationship"):
        if rel.get("TargetMode") == "External":
            continue
        target = rel.attrib["Target"].partition("#")[0]
        path = posixpath.normpath(posixpath.join(directory, target)).lstrip("/")
        if not target or not package.getinfo(path).file_size:
            raise GateError("Empty report.docx relationship target")
        yield rel.attrib["Type"], path


def _check_word_type(package, main):
    ns = "{http://schemas.openxmlformats.org/package/2006/content-types}"
    types = ET.fromstring(package.read("[Content_Types].xml"))
    if types.tag != ns + "Types":
        raise GateError("Invalid report.docx content types")
    # A part-specific declaration takes precedence over the extension default.
    matches = [
        item for item in types.findall(ns + "Override") if item.get("PartName") == "/" + main
    ]
    if not matches:
        extension = posixpath.splitext(main)[1][1:].lower()
        matches = [
            item
            for item in types.findall(ns + "Default")
            if item.get("Extension", "").lower() == extension
        ]
    if len(matches) != 1 or matches[0].get("ContentType") not in {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
    }:
        raise GateError("Invalid report.docx main content type")


def _check_docx(path):
    word = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    try:
        with ZipFile(path) as package:
            if package.testzip() is not None:
                raise GateError("Corrupt report.docx package")
            office = (
                "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
            )
            roots = list(_docx_targets(package, ""))
            main = [target for kind, target in roots if kind == office]
            if len(main) != 1:
                raise GateError("Missing or ambiguous report.docx main relationship")
            _check_word_type(package, main[0])
            document = ET.fromstring(package.read(main[0]))
            pending = [target for _, target in roots]
            visited = set()
            while pending:
                target = pending.pop()
                if target in visited:
                    continue
                visited.add(target)
                if target != main[0] and target.lower().endswith((".xml", ".rels")):
                    ET.fromstring(package.read(target))
                pending.extend(child for _, child in _docx_targets(package, target))
    except (BadZipFile, EOFError, RuntimeError, zlib.error, ET.ParseError, LookupError) as error:
        raise GateError("Unreadable report.docx package") from error
    body = document.find(word + "body")
    if (
        document.tag != word + "document"
        or body is None
        or not any((text.text or "").strip() for text in body.iter(word + "t"))
    ):
        raise GateError("Missing or empty report.docx body")


def _checked_exports(directory, manifest, day):
    """Validate the sealed files independently of their content and evidence version."""
    hashes = manifest.get("artifacts")
    if not isinstance(hashes, dict) or not _EXPORTS <= hashes.keys():
        raise GateError("The delivered artifact inventory is incomplete")
    for name, checksum in hashes.items():
        path = directory / name
        if Path(name).name != name or digest(path) != checksum:
            raise GateError(f"Artifact checksum mismatch: {name}")
        if name in _EXPORTS and not path.stat().st_size:
            raise GateError(f"Empty export: {name}")
    report = read_json(directory / "report.json")
    if not isinstance(report, dict) or report.get("day") != day:
        raise GateError("Report day mismatch")
    if not isinstance(read_json(directory / "numbers.json"), dict):
        raise GateError("Invalid numbers.json")
    _check_docx(directory / "report.docx")
    return report


def _retained_exports(output, day):
    """Recognize completed export bytes for retry suppression only, never acceptance."""
    try:
        paths = candidate_paths(output, day)
        directory = inside(Path(paths["report_dir"]), output / day)
        manifest = read_json(persistent_file(directory / "manifest.json", directory))
        if (
            not isinstance(manifest, dict)
            or manifest.get("stage") != "export_checks"
            or manifest.get("artifact_valid") is not True
            or manifest.get("synthetic") is not False
        ):
            return None
        _checked_exports(directory, manifest, day)
        return paths
    except (OSError, ValueError, KeyError, TypeError):
        return None


def check_program_output(
    output: Path,
    day: str,
    day_root: Path,
    *,
    require_arxiv: bool = False,
    generator_src: Path | None = None,
    allow_internal: bool = False,
) -> dict[str, Any]:
    """Strict operational gate. This intentionally does NOT perform source QA."""
    candidate = candidate_paths(output, day)
    directory = Path(candidate["report_dir"])
    manifest = read_json(directory / "manifest.json")
    coverage_helpers = runpy.run_path(str(Path(__file__).with_name("coverage_gate.py")))
    draft = coverage_helpers["reviewable_draft"](manifest, allow_internal=allow_internal)
    errors = []
    if manifest.get("delivery_result", {}).get("state") == "failed" or (
        not allow_internal and manifest.get("delivery_result", {}).get("state") == "partial_draft"
    ):
        errors.append("Internal partial drafts cannot enter public import or publication")
    if (
        manifest.get("schema_version") != "daily-report-run/0.1"
        or manifest.get("status")
        not in (
            {
                "completed_program_checks",
                "complete_with_pending",
                "partial_draft",
                *({"internal_partial"} if allow_internal else set()),
            }
            if draft
            else {"completed_program_checks"}
        )
        or manifest.get("stage") != "export_checks"
        or manifest.get("synthetic") is not False
    ):
        errors.append("Program checks have not completed for a real report")
    if (
        manifest.get("summary_mode") is not None
        and manifest["summary_mode"] != "publication"
        and not (draft and manifest["summary_mode"] == "preview")
    ):
        errors.append("Invalid summary_mode: publication required")
    # Earlier analysis/writing failures remain in the diagnostic ledger after a
    # source-bound reader independently completes every displayed entry.
    for key in ("analysis_failures", "writing_failures"):
        if type(manifest.get(key)) is not int or manifest[key] < 0:
            errors.append(f"Invalid historical diagnostic count: {key}")
    for key in ("title_failures", "provisional_locations"):
        if (
            type(manifest.get(key)) is not int
            or manifest[key] < 0
            or (manifest[key] != 0 and not draft)
        ):
            errors.append(f"Nonzero or missing {key}")
    if any(
        manifest.get("checks", {}).get(key) != "passed"
        for key in REQUIRED_CHECKS
        if not (
            draft
            and (
                key in {"chinese_titles", "reader_overview_theme_sentences"}
                or (
                    key == "reader_overview_sources"
                    and any(
                        row["card_id"] == "report-summary" for row in manifest["review_checklist"]
                    )
                )
            )
        )
    ):
        errors.append("A required program check did not pass")
    if errors:
        raise GateError("; ".join(errors))
    hashes = manifest.get("artifacts")
    if not isinstance(hashes, dict) or "reader-delivery.json" not in hashes:
        raise GateError("The delivered artifact inventory is incomplete")
    if allow_internal and manifest.get("delivery_result", {}).get("state") == "partial_draft":
        if not {"review-checklist.json", "reader-entries.json"} <= hashes.keys():
            raise GateError("Internal partial draft artifacts are incomplete")
        if read_json(directory / "review-checklist.json") != manifest.get("review_checklist"):
            raise GateError("Internal review checklist differs from its manifest")
    report = _checked_exports(directory, manifest, day)
    if report.get("schema_version") != "daily-report/0.4" or report.get("synthetic") is not False:
        raise GateError("Report day, schema or provenance mismatch")
    entries = [
        entry
        for chapter in report["chapters"]
        for group in chapter["groups"]
        for entry in group["entries"]
    ]
    ids = [entry["card"]["card_id"] for entry in entries]
    numbers = [entry["number"] for entry in entries]
    if len(ids) != len(set(ids)) or len(numbers) != len(set(numbers)):
        raise GateError("Duplicate report identity or number")
    legacy_coverage = manifest.get("candidate_coverage") == {
        "total": len(ids),
        "included": len(ids),
        "pending": 0,
        "excluded": 0,
    }
    delivery = read_json(directory / "reader-delivery.json")
    if (
        (not set(ids) <= set(delivery) and not draft)
        or (set(ids) != set(delivery) and not draft)
        or (manifest.get("reader_entries_completed") != len(ids) and not draft)
        or (
            manifest.get("reader_delivery")
            != {"verified": len(ids), "needs_revision": 0, "unverified": 0}
            and not draft
        )
    ):
        raise GateError("Reader verification coverage mismatch")
    fields = ("title_zh", "problem", "optimization", "effects_and_limits")
    drafts = (
        read_json(directory / "reader-entries.json")
        if draft and (directory / "reader-entries.json").is_file()
        else {}
    )
    review_ids = {row["card_id"] for row in manifest.get("review_checklist", [])}
    if (
        draft
        and manifest.get("automation_readiness", {}).get("basis") == "written_drafts"
        and set(ids) != set(manifest["automation_readiness"]["written_item_ids"])
    ):
        raise GateError("Written draft inventory differs from the report")
    for entry in entries:
        card = entry["card"]
        receipt = delivery.get(card["card_id"], {})
        if coverage_helpers["confirmed_fact_conflict"](receipt):
            raise GateError("Known fact conflict cannot count as written")
        if any(
            coverage_helpers["reader_content_issue"](card["content"].get(key)) for key in fields
        ):
            raise GateError("Displayed reader text contains raw implementation diagnostics")
        final = receipt.get("final", {})
        if draft and card["card_id"] in review_ids:
            if not all(final.get(key) for key in fields):
                final = drafts.get(card["card_id"], {}).get("fields", {})
            if not card.get("needs_review"):
                raise GateError("Pending displayed draft lacks a review marker")
        elif receipt.get("receipt", {}).get("status") != "verified":
            raise GateError("Displayed entry lacks review permission")
        if any(card["content"][key] != final.get(key) for key in fields):
            raise GateError("Displayed text differs from independently verified reader text")
    collection = verified_collection(day_root, day)
    if collection is None:
        raise GateError("A complete collection is required")
    records = [
        json.loads(line)
        for line in (collection / "records.jsonl").read_bytes().splitlines()
        if line.strip()
    ]
    record_ids = [row["record_id"] for row in records]
    request_path = collection / "request.json"
    request = read_json(request_path) if request_path.is_file() else {}
    archived_arxiv = any(source["source_type"] == "arxiv" for source in request.get("sources", []))
    if require_arxiv and not archived_arxiv:
        raise GateError("This run requested arXiv but the collection has no arXiv source")
    mixed_coverage = (
        archived_arxiv
        or any(identity.startswith("arxiv:") for identity in record_ids)
        or any(entry["card"].get("source_type") == "paper" for entry in entries)
    )
    if not mixed_coverage:
        plan = read_json(day_root / "plan" / "high-value-shortlist.json")
        selected = {
            key for key, decision in plan["decisions"].items() if decision["status"] == "selected"
        }
        if (
            len(record_ids) != len(set(record_ids))
            or set(record_ids) != selected
            or not set(ids) <= selected
            or (
                legacy_coverage
                and manifest.get("disposition_table") is None
                and set(ids) != selected
            )
        ):
            raise GateError("Collection, shortlist and delivered report identities differ")
    coverage_proof = None
    if mixed_coverage or not legacy_coverage or manifest.get("disposition_table") is not None:
        # Validate archived paper identities separately from the GitHub shortlist.
        # The native GitHub ledger can include screened-out, detail-confirmed PRs.
        helper = runpy.run_path(str(Path(__file__).with_name("coverage_gate.py")))
        try:
            coverage_proof = helper["validate_coverage_files"](
                directory,
                day_root,
                collection,
                generator_src=generator_src,
                allow_internal=allow_internal,
            )
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise GateError(
                "Candidate coverage is incomplete or inconsistent: " + str(error)
            ) from error
    if (collection / "failures.jsonl").read_bytes().strip():
        raise GateError("Collection has source failures")
    primary = {
        name: digest(directory / name) for name in ("manifest.json", "report.json", "flow.png")
    }
    candidate.update(
        bundle_sha256=hashlib.sha256(
            json.dumps(primary, sort_keys=True, separators=(",", ":")).encode("ascii")
        ).hexdigest(),
        artifacts=primary,
        entries=len(ids),
        collection=str(collection),
        delivery_state=manifest.get("delivery_result", {}).get("state", "reviewable"),
    )
    if coverage_proof is not None:
        candidate["candidate_coverage_proof"] = coverage_proof
    return candidate


def checkpoint_fingerprint(path: Path) -> str:
    values = {name: digest(path / name) for name in ("reader-entries.json", "reader-delivery.json")}
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


class Scheduler:
    def __init__(self, config: Config):
        self.config = config
        self.root = config.data_dir.resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state_path = self.root / "state.json"

    def load(self) -> dict[str, Any]:
        # The top-level hash is the schema 1 state marker. Attempts record the
        # active generator hash so a release change does not migrate old state.
        state = (
            read_json(self.state_path)
            if self.state_path.exists()
            else {
                "schema_version": 1,
                "generator_commit": FROZEN_COMMIT,
                "days": {},
            }
        )
        if (
            state.get("schema_version") != 1
            or state.get("generator_commit") != FROZEN_COMMIT
            or not isinstance(state.get("days"), dict)
        ):
            raise ValueError("Invalid persistent state; preserve it and restore a verified copy")
        for key in state["days"]:
            if date.fromisoformat(key) < self.config.start_date:
                raise ValueError("Persistent state contains an out-of-scope historical day")
        return state

    def save(self, state: dict[str, Any], *, before_replace=None) -> None:
        atomic_json(self.state_path, state, before_replace=before_replace)

    def _failure(self, record: dict[str, Any], error: str, now: datetime, *, review: bool) -> None:
        record.update(
            status="review_blocked" if review else "failed",
            source_qa="pending",
            last_error=error,
            finished_at=stamp(now),
        )
        if not review:
            record["retry_after"] = stamp(now + timedelta(seconds=self.config.retry_delay_seconds))
        else:
            record.pop("retry_after", None)

    def _missing_exit(self, record, finished_at):
        record.update(recovered_without_exit_receipt=True, last_exit_code=None)
        record["last_error"] = (
            record["last_error"] + "; " if record["last_error"] else ""
        ) + "Worker exit receipt is missing; no exit code was inferred"
        attempt = record["attempts"][-1]
        attempt.pop("returncode", None)
        attempt.update(finished_at=finished_at, exit_receipt="missing")

    def _finish_candidate(self, record, candidate, *, finished_at, missing_exit=False):
        partial = candidate.get("delivery_state") in {"partial_draft", "internal_partial"}
        if partial:
            # Internal checks can inspect coverage, but a held draft carries no approval proof.
            candidate = candidate.copy()
            candidate.pop("candidate_coverage_proof", None)
        record.update(
            candidate=candidate,
            status="review_blocked" if partial else "review_ready",
            source_qa="pending",
            finished_at=finished_at,
            last_error=(
                "Valid internal partial draft retained for manual review; public import prohibited"
                if partial
                else None
            ),
        )
        record.pop("retry_after", None)
        if missing_exit:
            self._missing_exit(record, finished_at)

    def _paper_screen_result(
        self,
        record: dict[str, Any],
        day: str,
        now: datetime,
        *,
        returncode: int | None,
        finished_at: str,
    ) -> None:
        """A genuine selection is a review checkpoint, never a delivered report."""
        try:
            selection = persistent_file(
                paper_screen_output(record["command"], self.root, day), self.root
            )
            if str(selection) != record["paper_screen_selection_path"]:
                raise GateError("Paper selection output path changed")
            cards = persistent_file(Path(record["resume"]["cards"]), self.root)
            if digest(cards) != record["paper_screen_input_sha256"]:
                raise GateError("Paper selection input changed")
            if record.get("paper_screen_evidence") is not None:
                check_paper_screen_evidence(
                    Path(record["paper_screen_evidence"]),
                    self.root,
                    day,
                    record["paper_screen_evidence_sha256"],
                )
            reader = inside(Path(record["resume"]["reader_checkpoint"]), self.root)
            collection = verified_collection(self.root / "days" / day, day)
            if collection is None:
                raise GateError("Paper selection collection is incomplete")
            audit = validate_paper_selection(
                selection,
                cards,
                day=day,
                collection=collection,
                reader_checkpoint=reader,
                generator_src=self.config.source_dir / "src",
                data_root=self.root,
            )
            if (
                audit["schema_version"] != "paper-high-value-selection/1"
                or audit["day"] != day
                or audit["mode"] != "recovery"
                or audit["status"] not in {"complete", "pending"}
                or (audit["status"] == "complete") != (not audit["pending_card_ids"])
            ):
                raise GateError("Invalid paper selection outcome")
            if returncode is not None and returncode != (0 if paper_selection_ready(audit) else 2):
                raise GateError("Paper selection exit code and outcome disagree")
            proof = {
                "path": str(selection),
                "sha256": digest(selection),
                "mode": "recovery",
                "status": audit["status"],
                "eligible_card_ids": audit["eligible_card_ids"],
                "selected_card_ids": audit["selected_card_ids"],
                "excluded_card_ids": audit["excluded_card_ids"],
                "pending_card_ids": audit["pending_card_ids"],
            }
        except (OSError, ValueError, KeyError, TypeError):
            self._failure(
                record,
                "Paper selection requires review; its output or retained-input checks failed",
                now,
                review=True,
            )
            return
        record["resume"].update(
            paper_selection_checkpoint=proof["path"], paper_selection_sha256=proof["sha256"]
        )
        record["paper_selection"] = proof
        record["attempts"][-1].update(
            paper_selection_checkpoint=proof["path"],
            paper_selection_sha256=proof["sha256"],
            paper_selection_status=proof["status"],
        )
        record.update(
            status="review_blocked",
            source_qa="pending",
            finished_at=finished_at,
            last_exit_code=returncode,
            last_error=(
                "Paper selection ready for review before assembly"
                if proof["status"] == "complete"
                else "Paper selection has pending decisions; review before assembly"
            ),
        )
        record.pop("candidate", None)
        record.pop("retry_after", None)
        if returncode is None:
            record["recovered_without_exit_receipt"] = True

    def _normal_paper_pending(
        self,
        record: dict[str, Any],
        day: str,
        now: datetime,
        *,
        returncode: int | None,
        finished_at: str,
    ) -> bool:
        """Recognize the one real pre-Analyze pending selection of this attempt."""
        if "--paper-high-value-screen" not in record.get("command", ()):
            return False
        if returncode not in (None, 2):
            return False
        output = inside(Path(record["output_root"]), self.root)
        # A new worker can finish an honest internal partial with pending papers.
        # Let the artifact gate classify it; it is not a pre-analysis legacy stop.
        if any((output / day).glob("live-*/daily-report/manifest.json")):
            return False
        paths = list((output / day).glob("live-*.paper-screen/selection.json"))
        if len(paths) != 1:
            return False
        try:
            selection = persistent_file(paths[0], self.root)
            value = read_json(selection)
        except (OSError, ValueError, TypeError):
            return False
        if not isinstance(value, dict) or (
            value.get("schema_version") != "paper-high-value-selection/1"
            or value.get("day") != day
            or value.get("mode") != "normal"
            or value.get("status") != "pending"
        ):
            return False
        try:
            inputs_ref = value["inputs_ref"]
            if not isinstance(inputs_ref, dict) or set(inputs_ref) != {"path", "sha256"}:
                raise GateError("Invalid paper selection inputs reference")
            inputs_path = persistent_file(Path(inputs_ref["path"]), self.root)
            if digest(inputs_path) != inputs_ref["sha256"]:
                raise GateError("Paper selection inputs changed")
            parent_ref = read_json(inputs_path)["parent_cards_ref"]
            if not isinstance(parent_ref, dict) or set(parent_ref) != {"path", "sha256"}:
                raise GateError("Invalid paper selection parent reference")
            parent = persistent_file(Path(parent_ref["path"]), self.root)
            if digest(parent) != parent_ref["sha256"]:
                raise GateError("Paper selection parent changed")
            collection = verified_collection(self.root / "days" / day, day)
            if collection is None:
                raise GateError("Paper selection collection is incomplete")
            audit = validate_paper_selection(
                selection,
                parent,
                day=day,
                collection=collection,
                reader_checkpoint=None,
                generator_src=self.config.source_dir / "src",
                data_root=self.root,
            )
            if (
                audit["mode"] != "normal"
                or audit["status"] != "pending"
                or not audit["pending_card_ids"]
            ):
                raise GateError("Invalid pending paper selection")
            proof = {
                "path": str(selection),
                "sha256": digest(selection),
                "mode": "normal",
                "status": "pending",
                "pending_card_ids": audit["pending_card_ids"],
            }
        except (OSError, ValueError, KeyError, TypeError):
            self._failure(
                record,
                "Pending paper selection archive requires review. "
                + _pending_recovery_hint(day, record.get("paper_selection")),
                now,
                review=True,
            )
            return True
        self._failure(
            record,
            "Legacy worker stopped before analysis; retry reuses the sealed selection",
            now,
            review=False,
        )
        record.update(
            source_qa="pending",
            finished_at=finished_at,
            last_exit_code=returncode,
            paper_selection=proof,
            legacy_pending_reuse=True,
            last_error="Legacy worker stopped before analysis; retry reuses the sealed selection",
        )
        record["attempts"][-1].update(
            paper_selection_output=proof["path"],
            paper_selection_sha256=proof["sha256"],
            paper_selection_status="pending",
        )
        record.pop("candidate", None)
        return True

    def reconcile(self, record: dict[str, Any], day: str, now: datetime) -> None:
        day_root = self.root / "days" / day
        command = record.get("command")
        if not isinstance(command, (list, tuple)):
            command = ()
        require_arxiv = "--arxiv-inference" in command
        screen_only = "--paper-screen-only" in command
        if screen_only and record["status"] != "running":
            if record["status"] in SUCCESS:
                self._failure(
                    record, "Paper selection is not a report or publication", now, review=True
                )
            elif proof := record.get("paper_selection"):
                try:
                    selection = persistent_file(Path(proof["path"]), self.root)
                    cards = persistent_file(Path(record["resume"]["cards"]), self.root)
                    if (
                        digest(selection) != proof["sha256"]
                        or digest(cards) != record["paper_screen_input_sha256"]
                    ):
                        raise GateError("Selection or input changed")
                    if record.get("paper_screen_evidence") is not None:
                        check_paper_screen_evidence(
                            Path(record["paper_screen_evidence"]),
                            self.root,
                            day,
                            record["paper_screen_evidence_sha256"],
                        )
                except (OSError, ValueError, KeyError, TypeError):
                    self._failure(
                        record,
                        "Paper selection archive changed; review is required",
                        now,
                        review=True,
                    )
            return
        if record["status"] in {"failed", "review_blocked"}:
            try:
                if _pending_selection(record, self.root) is not None:
                    return
            except (OSError, ValueError, KeyError, TypeError):
                hint = _pending_recovery_hint(day, record.get("paper_selection"))
                if record.get("last_error") != hint or record["status"] != "review_blocked":
                    self._failure(record, hint, now, review=True)
                return
        if record["status"] in SUCCESS:
            candidate = record.get("candidate", {})
            try:
                check_queued_paper_selection(record, self.root)
                check_queued_priority_recovery(record, self.root)
                directory = inside(Path(candidate["report_dir"]), self.root)
                if any(
                    digest(directory / name) != checksum
                    for name, checksum in candidate["artifacts"].items()
                ):
                    self._failure(
                        record,
                        "Previously checked candidate artifacts changed; do not publish",
                        now,
                        review=True,
                    )
            except (OSError, ValueError, KeyError):
                self._failure(
                    record,
                    "Previously checked candidate artifacts are unavailable",
                    now,
                    review=True,
                )
            return
        if record["status"] == "review_blocked" and record.get("last_exit_code") == 0:
            # Recheck an already finished real output after an operational gate
            # fix. This never launches a model or grants independent source QA.
            try:
                job_dir = inside(Path(record["attempt_dir"]), self.root)
                result = read_json(job_dir / "result.json")
                if (
                    result.get("job_id") != record["job_id"]
                    or result.get("day") != day
                    or result.get("returncode") != 0
                ):
                    return
                check_queued_paper_selection(record, self.root)
                check_queued_priority_recovery(record, self.root)
                candidate = check_program_output(
                    inside(Path(record["output_root"]), self.root),
                    day,
                    day_root,
                    require_arxiv=require_arxiv,
                    generator_src=self.config.source_dir / "src",
                )
            except (OSError, ValueError, KeyError, TypeError):
                return
            record.update(
                status="review_ready",
                source_qa="pending",
                candidate=candidate,
                last_error=None,
                program_rechecked_at=stamp(now),
            )
            return
        if record["status"] != "running":
            return
        job_dir = inside(Path(record["attempt_dir"]), self.root)
        result_path = job_dir / "result.json"
        if result_path.is_file():
            result = read_json(result_path)
            if result.get("job_id") != record["job_id"] or result.get("day") != day:
                raise ValueError("Worker result identity mismatch")
            output = Path(record["output_root"])
            record["last_exit_code"] = result["returncode"]
            record["attempts"][-1].update(
                finished_at=result["finished_at"], returncode=result["returncode"]
            )
            try:
                check_queued_paper_selection(record, self.root)
                check_queued_priority_recovery(record, self.root)
            except (OSError, ValueError, KeyError, TypeError):
                self._failure(
                    record, "Queued paper selection changed; review is required", now, review=True
                )
                return
            if screen_only:
                self._paper_screen_result(
                    record,
                    day,
                    now,
                    returncode=result["returncode"],
                    finished_at=result["finished_at"],
                )
                return
            if self._normal_paper_pending(
                record, day, now, returncode=result["returncode"], finished_at=result["finished_at"]
            ):
                return
            self._finish_output(
                record,
                day,
                now,
                output,
                day_root,
                require_arxiv,
                returncode=result["returncode"],
                finished_at=result["finished_at"],
            )
            return
        start_path = job_dir / "started.json"
        started = read_json(start_path) if start_path.is_file() else {}
        pid = started.get("pid", record.get("worker_pid"))
        identity = started.get("process_identity", record.get("worker_identity"))
        worker_alive = process_alive(pid, identity)
        generator_alive = process_alive(
            started.get("generator_pid"), started.get("generator_identity")
        )
        age = (now - datetime.fromisoformat(record["started_at"])).total_seconds()
        # A killed worker no longer owns process.wait(timeout). Adopt its timer,
        # but only signal the exact Linux process/session recorded before it died.
        if not worker_alive and generator_alive and age >= self.config.process_timeout_seconds:
            generator_pid = started["generator_pid"]
            generation_identity = started.get("generator_identity")
            try:
                exact_session = (
                    os.name == "posix"
                    and generation_identity is not None
                    and process_identity(generator_pid) == generation_identity
                    and os.getpgid(generator_pid) == generator_pid
                )
                if exact_session:
                    os.killpg(generator_pid, signal.SIGKILL)
                    record["last_error"] = (
                        "Orphan generator exceeded its deadline; termination requested"
                    )
                else:
                    record["last_error"] = (
                        "Orphan generator exceeded its deadline; process identity needs operator review"
                    )
            except ProcessLookupError:
                pass
            return
        generator_locked = is_locked(self.root / "generator.lock")
        if (
            not worker_alive
            and generator_locked
            and not generator_alive
            and age >= self.config.process_timeout_seconds
        ):
            record["last_error"] = (
                "Orphan generator lock exceeded its deadline; PID unavailable, operator review required"
            )
        if worker_alive or generator_alive or generator_locked:
            return
        if pid is None and age < 30:
            return
        output = inside(Path(record["output_root"]), self.root)
        try:
            check_queued_paper_selection(record, self.root)
            check_queued_priority_recovery(record, self.root)
        except (OSError, ValueError, KeyError, TypeError):
            self._failure(
                record, "Queued paper selection changed; review is required", now, review=True
            )
            return
        if screen_only:
            self._paper_screen_result(record, day, now, returncode=None, finished_at=stamp(now))
            return
        if self._normal_paper_pending(record, day, now, returncode=None, finished_at=stamp(now)):
            return
        self._finish_output(
            record,
            day,
            now,
            output,
            day_root,
            require_arxiv,
            returncode=None,
            finished_at=stamp(now),
        )

    def _finish_output(
        self, record, day, now, output, day_root, require_arxiv, *, returncode, finished_at
    ):
        """The exit receipt records process history, never artifact completeness."""
        record["resume"] = {**record.get("resume", {}), **discover_resume(output, day)}
        record.pop("candidate", None)
        try:
            if returncode not in (None, 0):
                raise GateError(
                    f"Generator returned a nonzero exit code ({returncode}); inspect its retained diagnostics"
                )
            candidate = check_program_output(
                output,
                day,
                day_root,
                require_arxiv=require_arxiv,
                generator_src=self.config.source_dir / "src",
                allow_internal=True,
            )
        except (OSError, ValueError, KeyError, TypeError) as error:
            # A worker can time out after sealing the export. Check the bytes
            # independently of the receipt, without granting an acceptance proof.
            retained = _retained_exports(output, day)
            message = str(error)
            if retained is not None:
                record["candidate"] = retained
                message = (
                    f"Completed exports retained for manual evidence review or migration: {error}"
                )
            elif returncode is None:
                message = f"Scheduler or worker was interrupted; checkpoints retained: {error}"
            elif (failure := collection_failure(day_root, day, record["started_at"])) is not None:
                record["collection_failure"] = failure
                record["attempts"][-1]["collection_failure"] = failure
                summary = ", ".join(
                    str(row["source_type"]) + ":" + str(row["code"])
                    for row in failure["source_errors"]
                )
                message = (
                    "Source collection incomplete ("
                    + summary
                    + "); archive: "
                    + failure["collection"]
                )
            self._failure(record, message, now, review=retained is not None)
            if returncode is None:
                self._missing_exit(record, finished_at)
        else:
            self._finish_candidate(
                record, candidate, finished_at=finished_at, missing_exit=returncode is None
            )

    def _plan(
        self,
        day: str,
        record: dict[str, Any],
        attempt: Path,
        override: Path | None,
        guidance_seed: Path | None = None,
        guidance_sha256: str | None = None,
        source_review: Path | None = None,
        source_review_sha256: str | None = None,
        paper_screen_only: bool = False,
        paper_selection_checkpoint: Path | None = None,
        paper_selection_sha256: str | None = None,
        paper_screen_evidence: Path | None = None,
        paper_screen_evidence_sha256: str | None = None,
        priority_plan_recovery: Path | None = None,
        priority_plan_recovery_sha256: str | None = None,
    ) -> tuple[list[str], Path, str]:
        config = self.config
        day_root = self.root / "days" / day
        collection = verified_collection(day_root, day)
        resume = record.get("resume", {})
        priority_args = []
        if (priority_plan_recovery is None) != (priority_plan_recovery_sha256 is None):
            raise ValueError("Priority recovery requires its path and checksum")
        if priority_plan_recovery is not None:
            recovery = persistent_file(priority_plan_recovery, self.root)
            if digest(recovery) != priority_plan_recovery_sha256:
                raise ValueError("Priority recovery changed while planning")
            priority_args = [
                "--priority-plan-recovery",
                str(recovery),
                "--priority-plan-recovery-sha256",
                priority_plan_recovery_sha256,
            ]
        if not isinstance(resume, dict):
            raise ValueError("Invalid paper recovery resume state")
        if paper_screen_only and paper_selection_checkpoint is not None:
            raise ValueError("Paper screening-only and selection checkpoint are mutually exclusive")
        if paper_screen_only and source_review is not None:
            raise ValueError("Paper screening-only cannot change source-review Cards")
        if paper_screen_evidence is not None and not paper_screen_only:
            raise ValueError("Paper screen evidence requires paper screening-only")
        if paper_screen_evidence is not None and (
            not isinstance(paper_screen_evidence_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", paper_screen_evidence_sha256)
        ):
            raise ValueError("Paper screen evidence requires its scheduled checksum")
        if paper_screen_only and not (
            collection is not None and resume.get("cards") and resume.get("reader_checkpoint")
        ):
            raise ValueError(
                "Paper selection recovery requires retained Cards, reader and complete sources"
            )
        normal_analysis_resume = False
        if (
            paper_selection_checkpoint is not None
            and not resume.get("cards")
            and resume.get("analysis_checkpoint")
        ):
            selection_data = read_json(paper_selection_checkpoint)
            if not isinstance(selection_data, dict):
                raise ValueError("Invalid paper selection checkpoint")
            normal_analysis_resume = selection_data.get("mode") == "normal"
        normal_selection = paper_selection_checkpoint is not None and (
            record.get("resume") == {} or normal_analysis_resume
        )
        if paper_selection_checkpoint is not None:
            if collection is None or not (normal_selection or resume.get("cards")):
                raise ValueError(
                    "Paper selection recovery requires retained Cards and reader or an empty resume with complete sources"
                )
            if normal_selection:
                if override is not None or guidance_seed is not None or source_review is not None:
                    raise ValueError(
                        "Normal paper recovery cannot reuse Reader, guidance or source-review"
                    )
                validate_normal_paper_recovery(
                    paper_selection_checkpoint,
                    paper_selection_sha256,
                    record.get("paper_selection_pending_proof", record.get("paper_selection")),
                    day=day,
                    collection=collection,
                    generator_src=config.source_dir / "src",
                    data_root=self.root,
                )
                if normal_analysis_resume:
                    if record.get("paper_selection_sha256") != paper_selection_sha256:
                        raise ValueError(
                            "Analysis recovery must retain its original paper selection checksum"
                        )
                    checkpoint = persistent_file(Path(resume["analysis_checkpoint"]), self.root)
                    check_analysis_resume_job(
                        record,
                        day=day,
                        checkpoint=checkpoint,
                        collection=collection,
                        selection=paper_selection_checkpoint,
                        checksum=paper_selection_sha256,
                        root=self.root,
                        generator_src=config.source_dir / "src",
                    )
        if collection is not None and resume.get("cards"):
            output = attempt / "assemble"
            destination = output / day / "live-recovered" / "daily-report"
            args = [
                "assemble-report",
                "--date",
                day,
                "--input",
                resume["cards"],
                "--source-collection",
                str(collection),
                "--direct-reader-writing",
                "--model",
                "--backend",
                "opencode-go",
                "--font-file",
                str(config.font_file),
                "--output",
                str(destination),
            ]
            reader = override or Path(
                resume.get("reader_checkpoint") or Path(resume["cards"]).parent / "daily-report"
            )
            valid_reader = has_reader_products(reader, self.root)
            if valid_reader:
                args += ["--reader-checkpoint", str(reader)]
            if paper_screen_only or paper_selection_checkpoint is not None:
                cards = persistent_file(Path(resume["cards"]), self.root)
                reader = inside(reader, self.root)
                if not reader.is_dir() or reader.is_symlink():
                    raise ValueError(
                        "Paper selection recovery requires an archived reader checkpoint"
                    )
                if paper_screen_only:
                    args.append("--paper-screen-only")
                    if paper_screen_evidence is not None:
                        check_paper_screen_evidence(
                            paper_screen_evidence, self.root, day, paper_screen_evidence_sha256
                        )
                        args += [
                            "--paper-screen-evidence",
                            str(paper_screen_evidence),
                            "--paper-screen-evidence-sha256",
                            paper_screen_evidence_sha256,
                        ]
                else:
                    selection = persistent_file(paper_selection_checkpoint, self.root)
                    if digest(selection) != paper_selection_sha256:
                        raise ValueError("Paper selection changed while planning the attempt")
                    audit = validate_paper_selection(
                        selection,
                        cards,
                        day=day,
                        collection=collection,
                        reader_checkpoint=reader,
                        generator_src=self.config.source_dir / "src",
                        data_root=self.root,
                    )
                    if audit["mode"] == "normal" and not valid_reader:
                        if (
                            override is not None
                            or guidance_seed is not None
                            or source_review is not None
                        ):
                            raise ValueError(
                                "Normal retained Cards cannot change Reader or sources"
                            )
                        contract = runpy.run_path(
                            str(
                                config.source_dir
                                / "src/sage_vllm_daily/contracts/paper_screening.py"
                            )
                        )
                        retained_manifest = contract["validate_retained_normal_binding"](
                            cards,
                            selection,
                            day=day,
                            collection_path=collection,
                            selection_sha256=paper_selection_sha256,
                        )
                        check_analysis_resume_job(
                            record,
                            day=day,
                            checkpoint=Path(retained_manifest["analysis_progress_path"]),
                            collection=collection,
                            selection=selection,
                            checksum=paper_selection_sha256,
                            root=self.root,
                            generator_src=config.source_dir / "src",
                        )
                    elif audit["mode"] != "recovery":
                        raise ValueError(
                            "Retained Cards recovery requires a recovery checkpoint, not parent-cards"
                        )
                    args += [
                        "--paper-selection-checkpoint",
                        str(selection),
                        "--paper-selection-sha256",
                        paper_selection_sha256,
                    ]
            if config.arxiv_inference and not paper_screen_only:
                args.append("--paper-high-value-screen")
            if guidance_seed is not None:
                if digest(guidance_seed) != guidance_sha256:
                    raise ValueError("Guidance seed changed while planning the attempt")
                args += [
                    "--guidance-seed",
                    str(guidance_seed),
                    "--guidance-seed-sha256",
                    guidance_sha256,
                ]
            if source_review is not None:
                if digest(source_review) != source_review_sha256:
                    raise ValueError("Source-review seed changed while planning the attempt")
                source_review_paths(source_review, self.root)
                args += [
                    "--source-review",
                    str(source_review),
                    "--source-review-sha256",
                    source_review_sha256,
                ]
            return [*config.generator_command, *args, *priority_args], output, "assemble"
        if source_review is not None:
            raise ValueError(
                "Source review requires retained Cards, reader checkpoint and complete sources"
            )
        initial_reader_recovery = (
            collection is not None
            and resume.get("analysis_checkpoint")
            and resume.get("reader_checkpoint")
        )
        if normal_analysis_resume and initial_reader_recovery:
            reader = Path(resume["reader_checkpoint"])
            if reader.is_symlink() or not reader.resolve().is_relative_to(self.root.resolve()):
                raise ValueError("Reader recovery must stay in its retained data archive")
            initial_parent = Path(resume["analysis_checkpoint"]).parent
            terminal_name = initial_parent.name.removesuffix(".analysis").removesuffix(".failed")
            if (
                reader.resolve()
                != (initial_parent.with_name(terminal_name) / "daily-report").resolve()
            ):
                raise ValueError("Reader recovery must belong to its original analysis run")
            initial_reader_recovery = has_reader_products(reader, self.root)
            if initial_reader_recovery:
                initial_reader_recovery = (
                    read_json(reader / "manifest.json").get("paper_selection_sha256")
                    == paper_selection_sha256
                )
        if guidance_seed is not None and not initial_reader_recovery:
            raise ValueError(
                "Guidance requires retained Cards, reader checkpoint and complete sources"
            )
        if guidance_seed is not None:
            if digest(guidance_seed) != guidance_sha256:
                raise ValueError("Guidance seed changed while planning the attempt")
            seed_value = read_json(guidance_seed)
            overview = (
                seed_value.get("overview_checkpoint") if isinstance(seed_value, dict) else None
            )
            if not isinstance(overview, dict) or "current_report_dir" in overview:
                raise ValueError("Initial guidance requires a runtime-bound overview checkpoint")
        if override is not None and not initial_reader_recovery:
            raise ValueError(
                "A source-review checkpoint requires retained Cards and a complete collection"
            )
        output = attempt / "generate"
        args = [
            "run",
            "--date",
            day,
            "--backend",
            "opencode-go",
            "--daily-report",
            "--direct-reader-writing",
            "--one-event-per-work",
            "--font-file",
            str(config.font_file),
            "--output",
            str(output),
        ]
        if collection is not None:
            args += ["--collection", str(collection)]
        elif (parent := partial_collection(day_root, day)) is not None:
            args += [
                "--resume-collection",
                str(parent),
                "--collection-root",
                str(day_root / "collections"),
            ]
        else:
            args += [
                "--collect",
                "--repository",
                "vllm-project/vllm",
                "--repository",
                "vllm-project/vllm-ascend",
                "--screen-input-policy",
                "editorial-v2",
                "--shortlist-high-value",
                "--recheck-archived-evidence",
                "--search-plan-directory",
                str(day_root / "plan"),
                "--collection-root",
                str(day_root / "collections"),
            ]
            if config.arxiv_inference:
                args.append("--arxiv-inference")
        if config.arxiv_inference or normal_selection:
            args.append("--paper-high-value-screen")
        if normal_selection:
            args += [
                "--paper-selection-checkpoint",
                str(paper_selection_checkpoint),
                "--paper-selection-sha256",
                paper_selection_sha256,
            ]
        if resume.get("analysis_checkpoint"):
            args += ["--analysis-checkpoint", resume["analysis_checkpoint"]]
        if initial_reader_recovery:
            args += ["--reader-checkpoint", str(override or Path(resume["reader_checkpoint"]))]
        if guidance_seed is not None:
            args += [
                "--guidance-seed",
                str(guidance_seed),
                "--guidance-seed-sha256",
                guidance_sha256,
            ]
        return [*config.generator_command, *args, *priority_args], output, "generate"

    def _days_root(self):
        _real_directory(self.root)
        days_root = self.root / "days"
        try:
            metadata = _real_directory(days_root)
        except FileNotFoundError:
            return None
        resolved = days_root.resolve(strict=True)
        if resolved == self.root or not resolved.is_relative_to(self.root):
            raise ValueError("Scheduler days directory is outside its data root")
        return _entry_identity(metadata)

    def _disk_day_refusal(self, day: str) -> dict[str, Any]:
        day_dir = self.root / "days" / day
        return {
            "day": day,
            "status": "unregistered_disk_artifacts",
            "action": "refused",
            "reason": "day_path_exists_without_state_record",
            "day_dir": str(day_dir),
            "source_qa": "pending",
        }

    def _unregistered_disk_day(self, day: str) -> dict[str, Any] | None:
        self._days_root()
        try:
            os.lstat(self.root / "days" / day)
        except FileNotFoundError:
            return None
        # Metadata errors propagate. Every existing leaf, including a broken
        # link, is an archive, without inspecting or adopting its contents.
        return self._disk_day_refusal(day)

    def _claim_new_day(self, day, cleanup):
        days_root = self.root / "days"
        parent_identity = self._days_root()
        if parent_identity is None:
            try:
                _own_directory(days_root, cleanup, self.root)
            except FileExistsError:
                pass
            parent_identity = self._days_root()
            if parent_identity is None:
                raise ValueError("Scheduler days directory disappeared during creation")
        day_dir = days_root / day
        try:
            identity = _own_directory(day_dir, cleanup, self.root)
        except FileExistsError as error:
            raise _DayConflict from error
        owned = {day_dir: identity}
        if not self._claim_intact(parent_identity, owned):
            raise _DayConflict
        return parent_identity, owned

    def _claim_intact(self, parent_identity, owned):
        if self._days_root() != parent_identity:
            raise ValueError("Scheduler days directory changed during creation")
        for path, identity in owned.items():
            try:
                metadata = os.lstat(path)
            except FileNotFoundError:
                return False
            if _entry_identity(metadata) != identity:
                return False
            if stat.S_ISDIR(metadata.st_mode):
                _real_directory(path)
                expected = {child.name for child in owned if child.parent == path}
                if set(os.listdir(path)) != expected:
                    return False
            elif not stat.S_ISREG(metadata.st_mode) or getattr(
                metadata, "st_file_attributes", 0
            ) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                return False
        return True

    def _require_claim(self, parent_identity, owned):
        if not self._claim_intact(parent_identity, owned):
            raise _DayConflict

    def _remove_unpublished_job(self, day, path, payload, parent_identity, owned, publication):
        try:
            # An ambiguous or completed state commit must retain its job. A
            # polluted/replaced tree also belongs to the archive, not cleanup.
            if publication["committed"] or day in self.load()["days"]:
                return
            if not self._claim_intact(parent_identity, owned):
                return
            if path.read_bytes() != payload or _entry_identity(os.lstat(path)) != owned[path]:
                return
            os.unlink(path)
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _revoke_unstarted_day(self, day, job_id, job_file):
        # Called only while the scheduler still holds state.lock. Reload the
        # committed record and remove only the first attempt we just published.
        state = self.load()
        record = state["days"].get(day, {})
        if (
            record.get("status") != "running"
            or record.get("job_id") != job_id
            or record.get("job_file") != str(job_file)
            or record.get("fresh_day_attempt") is not True
            or "worker_pid" in record
        ):
            raise ValueError("Cannot revoke an unstarted day with a different registration")
        del state["days"][day]
        self.save(state)
        return state

    def run_once(
        self,
        requested: date | None = None,
        *,
        retry: bool = False,
        reader_checkpoint: Path | None = None,
        guidance_seed: Path | None = None,
        source_review: Path | None = None,
        paper_screen_only: bool = False,
        paper_selection_checkpoint: Path | None = None,
        priority_plan_recovery: Path | None = None,
        paper_screen_evidence: Path | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or utcnow()
        if now.tzinfo is None:
            raise ValueError("An aware clock is required")
        due = self.config.due_through(now)
        if requested is not None and (requested < self.config.start_date or requested > due):
            raise ValueError(
                "The requested date is outside the completed, scheduled reporting window"
            )
        if paper_screen_only and paper_selection_checkpoint is not None:
            raise ValueError("Paper screening-only and selection checkpoint are mutually exclusive")
        if (paper_screen_only or paper_selection_checkpoint is not None) and (
            not retry or requested is None
        ):
            raise ValueError("Paper selection recovery requires an explicit dated --retry")
        if paper_screen_only and source_review is not None:
            raise ValueError("Paper screening-only cannot change source-review Cards")
        if paper_screen_evidence is not None and (
            not paper_screen_only
            or not retry
            or requested is None
            or source_review is not None
            or paper_selection_checkpoint is not None
        ):
            raise ValueError(
                "Paper screen evidence requires an explicit dated screening-only retry"
            )
        evidence = (
            persistent_file(paper_screen_evidence, self.root)
            if paper_screen_evidence is not None
            else None
        )
        evidence_sha256 = (
            check_paper_screen_evidence(evidence, self.root, requested.isoformat())
            if evidence is not None
            else None
        )
        selection = (
            persistent_file(paper_selection_checkpoint, self.root)
            if paper_selection_checkpoint is not None
            else None
        )
        selection_sha256 = digest(selection) if selection is not None else None
        if priority_plan_recovery is not None and (
            not retry or requested is None or paper_screen_only
        ):
            raise ValueError("Priority recovery requires an explicit dated report retry")
        priority_recovery = (
            persistent_file(priority_plan_recovery, self.root)
            if priority_plan_recovery is not None
            else None
        )
        priority_sha256 = digest(priority_recovery) if priority_recovery is not None else None
        override = inside(reader_checkpoint, self.root) if reader_checkpoint is not None else None
        if override is not None and not retry:
            raise ValueError("Source-review checkpoint revisions require explicit --retry")
        seed = inside(guidance_seed, self.root) if guidance_seed is not None else None
        if seed is not None and not retry:
            raise ValueError("Source guidance requires explicit --retry")
        guidance_sha256 = digest(seed) if seed is not None else None
        review = inside(source_review, self.root) if source_review is not None else None
        if review is not None and not retry:
            raise ValueError("Source review requires explicit --retry")
        source_review_sha256 = digest(review) if review is not None else None
        if review is not None:
            source_review_paths(review, self.root)
        fingerprint = checkpoint_fingerprint(override) if override is not None else None
        with file_lock(self.root / "state.lock"):
            self._days_root()
            state = self.load()
            newly_blocked = []
            before = json.dumps(state, sort_keys=True)
            for key, previous in state["days"].items():
                prior = previous.get("last_error")
                self.reconcile(previous, key, now)
                if previous.get("last_error") != prior and previous.get(
                    "last_error"
                ) == _pending_recovery_hint(key, previous.get("paper_selection")):
                    newly_blocked.append(key)
            state_changed = json.dumps(state, sort_keys=True) != before
            running = [
                (key, value) for key, value in state["days"].items() if value["status"] == "running"
            ]
            if running:
                if state_changed:
                    self.save(state)
                return {"day": running[0][0], **running[0][1]}
            selected = requested or self.config.start_date
            refused_days = []
            while selected <= due:
                day = selected.isoformat()
                record = state["days"].get(day)
                new_day = day not in state["days"]
                if new_day:
                    refusal = self._unregistered_disk_day(day)
                    if refusal is not None:
                        refused_days.append(refusal)
                        if requested is not None:
                            if state_changed:
                                self.save(state)
                            return refusal
                        selected += timedelta(days=1)
                        continue
                elif requested is None and not self._automatic_retry(record, now):
                    selected += timedelta(days=1)
                    continue
                if not new_day and state_changed:
                    self.save(state)
                    state_changed = False
                skipped = {"skipped_days": refused_days} if refused_days else {}
                job_id = None
                try:
                    with ExitStack() as cleanup:
                        publication = {"committed": False}
                        owned = None
                        if new_day:
                            parent_identity, owned = self._claim_new_day(day, cleanup)
                        if record is not None:
                            if (
                                record["status"] in SUCCESS
                                and not paper_screen_only
                                and (
                                    override is None
                                    or record.get("reader_override_sha256") == fingerprint
                                )
                                and (
                                    seed is None
                                    or record.get("guidance_seed_sha256") == guidance_sha256
                                )
                                and (
                                    review is None
                                    or record.get("source_review_sha256") == source_review_sha256
                                )
                                and (
                                    selection is None
                                    or record.get("paper_selection_sha256") == selection_sha256
                                )
                            ):
                                if selection is not None:
                                    # The selection file can stay unchanged while a bound
                                    # source or parent receipt changes. Idempotent explicit
                                    # retries still verify every referenced archive input.
                                    collection = verified_collection(self.root / "days" / day, day)
                                    if collection is None:
                                        raise ValueError("Paper selection collection is incomplete")
                                    value = read_json(selection)
                                    if not isinstance(value, dict):
                                        raise ValueError("Invalid paper selection checkpoint")
                                    if value.get("mode") == "normal":
                                        validate_normal_paper_recovery(
                                            selection,
                                            selection_sha256,
                                            record.get("paper_selection_pending_proof"),
                                            day=day,
                                            collection=collection,
                                            generator_src=self.config.source_dir / "src",
                                            data_root=self.root,
                                        )
                                        inputs = read_json(
                                            persistent_file(
                                                Path(value["inputs_ref"]["path"]), self.root
                                            )
                                        )
                                        cards = (
                                            record.get("resume", {}).get("cards")
                                            or inputs["parent_cards_ref"]["path"]
                                        )
                                    else:
                                        cards = record["resume"]["cards"]
                                    validate_paper_selection(
                                        selection,
                                        persistent_file(Path(cards), self.root),
                                        day=day,
                                        collection=collection,
                                        reader_checkpoint=None,
                                        generator_src=self.config.source_dir / "src",
                                        data_root=self.root,
                                    )
                                    if digest(selection) != selection_sha256:
                                        raise ValueError(
                                            "Paper selection changed while checking the retry"
                                        )
                                return {"day": day, **record, **skipped}
                            if record["status"] == "review_blocked" and not retry:
                                return {"day": day, **record, **skipped}
                            if (
                                record["status"] == "failed"
                                and not retry
                                and not self._automatic_retry(record, now)
                            ):
                                return {"day": day, **record, **skipped}
                        record = record or {
                            "status": "new",
                            "attempts": [],
                            "automatic_attempts": 0,
                            "source_qa": "pending",
                            "resume": {},
                        }
                        inherited_selection = None
                        if selection is None and not paper_screen_only:
                            try:
                                inherited_selection = _pending_selection(record, self.root)
                            except (OSError, ValueError, KeyError, TypeError):
                                self._failure(
                                    record,
                                    _pending_recovery_hint(day, record.get("paper_selection")),
                                    now,
                                    review=True,
                                )
                                self.save(state)
                                return {"day": day, **record, **skipped}
                            if inherited_selection:
                                selection, selection_sha256 = inherited_selection
                        # Validate credentials before creating an attempted model run; never store their values.
                        private_environment(self.config.env_file)
                        if owned is not None and not self._claim_intact(parent_identity, owned):
                            raise _DayConflict
                        if (
                            not self.config.source_dir.is_dir()
                            or not self.config.font_file.is_file()
                        ):
                            raise ValueError(
                                "Frozen source directory or Chinese font is unavailable"
                            )
                        if is_locked(self.root / "generator.lock"):
                            raise Busy("A generation worker is still active")
                        attempt_root = self.root / "days" / day / "attempts"
                        if new_day:
                            attempt = attempt_root / "attempt-0001"
                        else:
                            sequence = len(record["attempts"]) + 1
                            attempt = attempt_root / f"attempt-{sequence:04d}"
                            # Registered days keep interrupted directories and their retry lifecycle.
                            while attempt.exists():
                                sequence += 1
                                attempt = attempt_root / f"attempt-{sequence:04d}"
                        paper_options = {}
                        if priority_recovery is not None:
                            paper_options.update(
                                priority_plan_recovery=priority_recovery,
                                priority_plan_recovery_sha256=priority_sha256,
                            )
                        if paper_screen_only:
                            paper_options["paper_screen_only"] = True
                        if selection is not None:
                            paper_options.update(
                                paper_selection_checkpoint=selection,
                                paper_selection_sha256=selection_sha256,
                            )
                        if evidence is not None:
                            paper_options.update(
                                paper_screen_evidence=evidence,
                                paper_screen_evidence_sha256=evidence_sha256,
                            )
                        try:
                            command, output, phase = self._plan(
                                day,
                                record,
                                attempt,
                                override,
                                seed,
                                guidance_sha256,
                                review,
                                source_review_sha256,
                                **paper_options,
                            )
                        except (OSError, ValueError, KeyError, TypeError):
                            if not inherited_selection:
                                raise
                            self._failure(
                                record,
                                f'Cannot validate inherited selection or resume; review then use run-once --date {day} --retry --paper-selection-checkpoint "{selection}"',
                                now,
                                review=True,
                            )
                            self.save(state)
                            return {"day": day, **record, **skipped}
                        if owned is not None:
                            if not self._claim_intact(parent_identity, owned):
                                raise _DayConflict
                            try:
                                owned[attempt_root] = _own_directory(
                                    attempt_root, cleanup, self.root
                                )
                                if not self._claim_intact(parent_identity, owned):
                                    raise _DayConflict
                                owned[attempt] = _own_directory(attempt, cleanup, self.root)
                            except FileExistsError as error:
                                raise _DayConflict from error
                            if not self._claim_intact(parent_identity, owned):
                                raise _DayConflict
                        else:
                            attempt.mkdir(parents=True, exist_ok=False, mode=0o700)
                        job_id = uuid.uuid4().hex
                        job_file = attempt / "job.json"
                        job = {
                            "job_id": job_id,
                            "day": day,
                            "data_dir": str(self.root),
                            "command": command,
                            "cwd": str(self.config.source_dir),
                            "env_file": str(self.config.env_file),
                            "timeout": self.config.process_timeout_seconds,
                            "max_log_bytes": self.config.max_log_bytes,
                        }
                        metadata = {
                            "job_id": job_id,
                            "phase": phase,
                            "attempt_dir": str(attempt),
                            "output_root": str(output),
                            "started_at": stamp(now),
                            "command": command,
                            "generator_commit": self.config.generator_commit,
                        }
                        record.pop("fresh_day_attempt", None)
                        if new_day:
                            job["fresh_day_attempt"] = metadata["fresh_day_attempt"] = True
                        if priority_recovery is not None:
                            binding = {
                                "priority_plan_recovery": str(priority_recovery),
                                "priority_plan_recovery_sha256": priority_sha256,
                            }
                            job.update(binding)
                            metadata.update(binding)
                            check_queued_priority_recovery(job, self.root)
                        else:
                            record.pop("priority_plan_recovery", None)
                            record.pop("priority_plan_recovery_sha256", None)
                        if evidence is not None:
                            check_paper_screen_evidence(evidence, self.root, day, evidence_sha256)
                            binding = {
                                "paper_screen_evidence": str(evidence),
                                "paper_screen_evidence_sha256": evidence_sha256,
                            }
                            job.update(binding)
                            metadata.update(binding)
                        else:
                            record.pop("paper_screen_evidence", None)
                            record.pop("paper_screen_evidence_sha256", None)
                        if paper_screen_only:
                            binding = {
                                "paper_screen_only": True,
                                "paper_screen_input_sha256": digest(
                                    persistent_file(Path(record["resume"]["cards"]), self.root)
                                ),
                                "paper_screen_selection_path": str(
                                    paper_screen_output(command, self.root, day)
                                ),
                            }
                            job.update(binding)
                            metadata.update(binding)
                        else:
                            record.pop("paper_screen_only", None)
                            record.pop("paper_screen_input_sha256", None)
                            record.pop("paper_screen_selection_path", None)
                        if selection is not None:
                            binding = {
                                "paper_selection_checkpoint": str(selection),
                                "paper_selection_sha256": selection_sha256,
                            }
                            if "run" in command:
                                binding["paper_selection_pending_proof"] = record.get(
                                    "paper_selection_pending_proof", record.get("paper_selection")
                                )
                            job.update(binding)
                            metadata.update(binding)
                            check_queued_paper_selection(job, self.root)
                        else:
                            record.pop("paper_selection_checkpoint", None)
                            record.pop("paper_selection_sha256", None)
                        if seed is not None:
                            binding = {
                                "guidance_seed": str(seed),
                                "guidance_seed_sha256": guidance_sha256,
                            }
                            job.update(binding)
                            metadata.update(binding)
                        else:
                            record.pop("guidance_seed", None)
                            record.pop("guidance_seed_sha256", None)
                        if review is not None:
                            binding = {
                                "source_review": str(review),
                                "source_review_sha256": source_review_sha256,
                            }
                            job.update(binding)
                            metadata.update(binding)
                        else:
                            record.pop("source_review", None)
                            record.pop("source_review_sha256", None)
                        if owned is not None:
                            self._require_claim(parent_identity, owned)

                            def created(identity, payload):
                                owned[job_file] = identity
                                cleanup.callback(
                                    self._remove_unpublished_job,
                                    day,
                                    job_file,
                                    payload,
                                    parent_identity,
                                    owned,
                                    publication,
                                )

                            _exclusive_job(job_file, job, created=created)
                            self._require_claim(parent_identity, owned)
                        else:
                            atomic_json(job_file, job)
                        record["attempts"].append(metadata.copy())
                        record.update(
                            metadata,
                            status="running",
                            source_qa="pending",
                            job_file=str(job_file),
                            reader_override_sha256=fingerprint,
                            last_error=None,
                        )
                        if not retry:
                            record["automatic_attempts"] += 1
                        record.pop("candidate", None)
                        record.pop("paper_selection", None)
                        record.pop("legacy_pending_reuse", None)
                        record.pop("worker_pid", None)
                        record.pop("worker_identity", None)
                        state["days"][day] = record
                        if owned is not None:
                            self._require_claim(parent_identity, owned)
                            self.save(
                                state,
                                before_replace=lambda: self._require_claim(parent_identity, owned),
                            )
                            publication["committed"] = True
                            state_changed = False
                            try:
                                self._require_claim(parent_identity, owned)
                            except (_DayConflict, OSError, ValueError):
                                state = self._revoke_unstarted_day(day, job_id, job_file)
                                raise
                            cleanup.pop_all()  # The running record now owns these directories.
                        else:
                            self.save(state)
                        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
                        worker = subprocess.Popen(
                            [
                                sys.executable,
                                "-I",
                                str(Path(__file__).resolve()),
                                "--internal-worker",
                                str(job_file),
                            ],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=os.name != "nt",
                            creationflags=flags,
                            env=generator_environment({}),
                        )
                        record.update(
                            worker_pid=worker.pid, worker_identity=process_identity(worker.pid)
                        )
                        self.save(state)
                        worker.wait()
                        self.reconcile(record, day, max(now, utcnow()))
                        self.save(state)
                        return {"day": day, **record, **skipped}
                except _DayConflict:
                    if new_day and state["days"].get(day, {}).get("job_id") == job_id:
                        state["days"].pop(day, None)
                    refusal = self._disk_day_refusal(day)
                    refused_days.append(refusal)
                    if requested is not None:
                        if state_changed:
                            self.save(state)
                        return refusal
                    selected += timedelta(days=1)
            if state_changed:
                self.save(state)
            skipped = {"skipped_days": refused_days} if refused_days else {}
            if requested is None and newly_blocked:
                key = min(newly_blocked)
                return {"day": key, **state["days"][key], **skipped}
            if refused_days:
                return {**refused_days[0], **skipped}
            return {"status": "not_due", "due_through": due.isoformat(), "source_qa": "pending"}

    def _automatic_retry(self, record: dict[str, Any], now: datetime) -> bool:
        return (
            record["status"] == "failed"
            and record.get("automatic_attempts", 0) < self.config.max_automatic_attempts
            and datetime.fromisoformat(record.get("retry_after", stamp(now))) <= now
        )

    def status(self, now: datetime | None = None) -> dict[str, Any]:
        now = now or utcnow()
        state = self.load()
        try:
            private_environment(self.config.env_file)
            credentials_ready = True
        except (OSError, ValueError):
            credentials_ready = False
        first_start = datetime.combine(
            self.config.start_date + timedelta(days=1), self.config.daily_time, BEIJING
        )
        return {
            **state,
            "now": now.astimezone(BEIJING).isoformat(),
            "timezone": "Asia/Shanghai",
            "first_report_day": self.config.start_date.isoformat(),
            "first_scheduled_run": first_start.isoformat(),
            "due_through": self.config.due_through(now).isoformat(),
            "credentials_ready": credentials_ready,
            "configured_generator_commit": self.config.generator_commit,
            "arxiv_inference": self.config.arxiv_inference,
            "source_qa_policy": "review_ready is program-only; independent source QA and publication are external",
        }


def _fresh_day_tree(root, day, directory):
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError("Worker day is not a canonical date")
    days_root = root / "days"
    day_dir = days_root / day
    attempts = day_dir / "attempts"
    if directory != attempts / "attempt-0001":
        raise ValueError("Fresh worker attempt is outside its first day attempt")
    _real_directory(root)
    _real_directory(days_root)
    for path, expected in (
        (day_dir, {"attempts"}),
        (attempts, {"attempt-0001"}),
        (directory, {"job.json"}),
    ):
        _real_directory(path)
        if set(os.listdir(path)) != expected:
            raise ValueError("Fresh worker day contains external archive entries")


def _claim_worker(job_file, job, root, directory):
    # The scheduler holds state.lock while waiting for us. Read its atomic
    # running commit without trying to acquire that lock again.
    state = read_json(root / "state.json")
    record = state["days"][job["day"]]
    attempts = record.get("attempts")
    active = attempts[-1] if isinstance(attempts, list) and attempts else None
    if (
        state.get("schema_version") != 1
        or state.get("generator_commit") != FROZEN_COMMIT
        or record.get("status") != "running"
        or not isinstance(job["job_id"], str)
        or not job["job_id"]
        or record.get("job_id") != job["job_id"]
        or record.get("command") != job.get("command")
        or persistent_file(Path(record["job_file"]), root) != persistent_file(job_file, root)
        or inside(Path(record["attempt_dir"]), root) != directory
        or not isinstance(active, dict)
        or active.get("job_id") != job["job_id"]
        or active.get("command") != job.get("command")
        or inside(Path(active["attempt_dir"]), root) != directory
        or record.get("fresh_day_attempt", False) != job.get("fresh_day_attempt", False)
        or active.get("fresh_day_attempt", False) != job.get("fresh_day_attempt", False)
        or any(key in active for key in ("finished_at", "returncode", "exit_receipt"))
    ):
        raise ValueError("Worker job has no matching active running registration")
    if job.get("fresh_day_attempt") is True:
        if len(attempts) != 1:
            raise ValueError("Fresh worker registration contains prior attempts")
        _fresh_day_tree(root, job["day"], directory)
    _real_directory(directory)
    for name in ("started.json", "generator.log", "result.json"):
        try:
            os.lstat(directory / name)
        except FileNotFoundError:
            continue
        raise ValueError("Worker attempt already has execution receipts; refusing replay")


def run_worker(job_file: Path) -> int:
    claimed = False
    result = {"returncode": 1}
    try:
        job = read_json(job_file)
        root = Path(job["data_dir"]).resolve()
        directory = inside(job_file.parent, root)
        result.update(job_id=job["job_id"], day=job["day"])
        with file_lock(root / "generator.lock") as lock_fd:
            _claim_worker(job_file, job, root, directory)
            claimed = True
            check_queued_paper_selection(job, root)
            check_queued_priority_recovery(job, root)
            if job.get("paper_screen_evidence") is not None:
                evidence = persistent_file(Path(job["paper_screen_evidence"]), root)
                checksum = job["paper_screen_evidence_sha256"]
                if not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum):
                    raise ValueError("Queued paper screen evidence checksum is invalid")
                command = job["command"]
                if "--paper-screen-only" not in command or {
                    "--source-review",
                    "--paper-selection-checkpoint",
                }.intersection(command):
                    raise ValueError(
                        "Paper screen evidence requires the original screening-only command"
                    )
                for flag, value in (
                    ("--paper-screen-evidence", str(evidence)),
                    ("--paper-screen-evidence-sha256", checksum),
                ):
                    if command.count(flag) != 1 or command[command.index(flag) + 1] != value:
                        raise ValueError("Queued paper screen evidence binding differs")
                check_paper_screen_evidence(evidence, root, job["day"], checksum)
            started = {
                "job_id": job["job_id"],
                "pid": os.getpid(),
                "process_identity": process_identity(os.getpid()),
                "started_at": stamp(),
            }
            atomic_json(directory / "started.json", started)
            secret = private_environment(Path(job["env_file"]))
            flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            inheritance = {"pass_fds": (lock_fd,)} if os.name == "posix" else {}
            process = subprocess.Popen(
                job["command"],
                cwd=job["cwd"],
                env=generator_environment(secret),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=os.name != "nt",
                creationflags=flags,
                **inheritance,
            )
            started.update(
                generator_pid=process.pid, generator_identity=process_identity(process.pid)
            )
            atomic_json(directory / "started.json", started)

            def log_output() -> None:
                written = 0
                with (directory / "generator.log").open("wb") as stream:
                    assert process.stdout is not None
                    while line := process.stdout.readline():
                        for value in secret.values():
                            line = line.replace(value.encode(), b"[REDACTED]")
                        remaining = max(0, job["max_log_bytes"] - written)
                        if remaining:
                            stream.write(line[:remaining])
                            stream.flush()
                            written += min(remaining, len(line))

            pump = threading.Thread(target=log_output, daemon=True)
            pump.start()
            try:
                result["returncode"] = process.wait(timeout=job["timeout"])
            except subprocess.TimeoutExpired:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
                process.wait()
                result.update(returncode=124, error_type="generation_timeout")
            pump.join(timeout=5)
            check_queued_paper_selection(job, root)
            check_queued_priority_recovery(job, root)
    except Exception as error:
        # Error classes are sufficient; exception strings can include credential-bearing third-party URLs.
        result.update(returncode=1, error_type=type(error).__name__)
    finally:
        if claimed:
            result["finished_at"] = stamp()
            atomic_json(directory / "result.json", result)
    return int(result["returncode"])


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 2 and argv[0] == "--internal-worker":
        return run_worker(Path(argv[1]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument(
        "--status", action="store_true", help="Read persistent state without starting work"
    )
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("status")
    once = commands.add_parser("run-once")
    once.add_argument("--date", type=date.fromisoformat)
    once.add_argument(
        "--retry", action="store_true", help="Explicitly retry a blocked/failed stage"
    )
    once.add_argument(
        "--reader-checkpoint", type=Path, help="Source-reviewed checkpoint revision inside data_dir"
    )
    once.add_argument(
        "--guidance-seed",
        type=Path,
        help="Active-release JSON guidance inside data_dir; requires --retry and reader recovery",
    )
    once.add_argument(
        "--source-review",
        type=Path,
        help="Pending-card source-review JSON inside data_dir; requires --retry and reader recovery",
    )
    once.add_argument(
        "--paper-screen-only",
        action="store_true",
        help="Screen archived papers, then stop for review; requires a dated --retry",
    )
    once.add_argument(
        "--paper-selection-checkpoint",
        type=Path,
        help="Complete source-bound paper selection inside data_dir; requires a dated --retry",
    )
    once.add_argument(
        "--paper-screen-evidence",
        type=Path,
        help="Hash-bound source packet inside data_dir; requires a dated screening-only retry",
    )
    once.add_argument(
        "--priority-plan-recovery",
        type=Path,
        help="Authorized offline priority plan inside data_dir; requires a dated --retry",
    )
    commands.add_parser("daemon")
    args = parser.parse_args(argv)
    try:
        scheduler = Scheduler(Config.load(args.config))
        if args.status or args.command == "status":
            print(json.dumps(scheduler.status(), ensure_ascii=False))
            return 0
        if args.command == "run-once":
            source_options = {"source_review": args.source_review} if args.source_review else {}
            if args.paper_screen_only:
                source_options["paper_screen_only"] = True
            if args.paper_selection_checkpoint is not None:
                source_options["paper_selection_checkpoint"] = args.paper_selection_checkpoint
            if args.paper_screen_evidence is not None:
                source_options["paper_screen_evidence"] = args.paper_screen_evidence
            if args.priority_plan_recovery is not None:
                source_options["priority_plan_recovery"] = args.priority_plan_recovery
            result = scheduler.run_once(
                args.date,
                retry=args.retry,
                reader_checkpoint=args.reader_checkpoint,
                guidance_seed=args.guidance_seed,
                **source_options,
            )
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["status"] in SUCCESS | {"running", "not_due"} else 1
        if args.command != "daemon":
            parser.error("Choose --status, status, run-once or daemon")
        previous = None
        while True:
            try:
                result = scheduler.run_once()
                marker = (
                    result.get("day"),
                    result["status"],
                    result.get("job_id"),
                    result.get("last_error"),
                )
                if marker != previous:
                    print(
                        json.dumps({"event": "scheduler_state", **result}, ensure_ascii=False),
                        flush=True,
                    )
                    previous = marker
            except Busy:
                pass
            clock.sleep(scheduler.config.poll_seconds)
    except Busy as error:
        print(json.dumps({"status": "busy", "error": str(error)}))
        return 75
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(
            json.dumps({"status": "configuration_or_state_error", "error": str(error)}),
            file=sys.stderr,
        )
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
