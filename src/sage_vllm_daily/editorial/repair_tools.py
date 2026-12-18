"""Run-scoped editorial copies and four host-bound repair tools; never publish.

Host-private workspace, no shell or network interface. Model arguments contain
IDs/pointers, never file names. Host callbacks supply schema/citation validation,
rendering and the read-only website inspector; native verify_exports is mandatory.
Copies, immutable revisions and append-only audit remain separate from originals.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import threading
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path, PurePosixPath
from types import MappingProxyType

from research_agent_core.contracts import ItemStatus, ToolResult

from sage_vllm_daily.editorial.object_review import clause_parts
from sage_vllm_daily.operators.review.repair import (
    RepairEntry,
    RepairMode,
    RepairSource,
    tool_specs,
)

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}\Z")
_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,96}\Z")
_SECRET_KEY = re.compile(
    r"authorization|api.?key|password|credential|cookie|access.?token|refresh.?token|private.?key|secret|^token$",
    re.I,
)
_SECRET_TEXT = re.compile(r"(?i)Bearer\s+[A-Za-z0-9._~+/=-]+|\bsk-[A-Za-z0-9_-]{12,}")
_SECRET_ASSIGNMENT = re.compile(
    r"(?im)\b(?:api[_-]?key|access[_-]?token|password|authorization|secret)\s*[:=]\s*[^\r\n,;]+"
)
_FIELD_ASSIGNMENT = re.compile(
    r"""(?P<key>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[A-Za-z_][A-Za-z0-9_-]*)\s*[:=]\s*"""
)
_IDENTITY = {
    "id",
    "entry_id",
    "pr_number",
    "arxiv_id",
    "source_url",
    "report_date",
    "day",
    "date",
    "category",
    "selected",
    "source_ids",
    "context_id",
    "kind",
    "unit_id",
}
_CONTENT = {
    "body",
    "summary",
    "technical_details",
    "performance",
    "effects_and_limits",
    "conditions",
    "limitations",
    "caveats",
    "mechanisms",
    "units",
    "intro",
    "citation_bindings",
    "source_refs",
}
_QUALIFIERS = {
    "conditions",
    "caveats",
    "triggers",
    "boundaries",
    "limitations",
    "device",
    "hardware",
    "workload",
    "baseline",
}
_WINDOWS = os.name == "nt"


def _is_link(path):
    """Reject Windows junctions/reparse points as well as POSIX symlinks."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _open_regular(path, flags):
    if not _WINDOWS:
        return os.open(path, flags | os.O_NOFOLLOW)
    # O_NOFOLLOW is unavailable on Windows. Match the opened file identity to
    # lstat and reject every reparse point; parent traversal is checked by _safe.
    before = path.lstat()
    _check(not _is_link(path) and stat.S_ISREG(before.st_mode), "path_denied")
    fd = os.open(path, flags | os.O_BINARY)
    try:
        opened = os.fstat(fd)
        _check(
            os.path.samestat(before, opened)
            and stat.S_ISREG(opened.st_mode)
            and not _is_link(path)
            and os.path.samestat(opened, path.lstat()),
            "path_denied",
        )
    except BaseException:
        os.close(fd)
        raise
    return fd


def _file_lock(fd, *, acquire):
    if _WINDOWS:
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK if acquire else msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX if acquire else fcntl.LOCK_UN)


def _replace_durable(source, destination):
    if _WINDOWS:
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        move = kernel.MoveFileExW
        move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
        move.restype = wintypes.BOOL
        # Atomic same-volume replacement with write-through metadata, following
        # fsync of the temporary file. No directory fsync API exists in os on NT.
        if not move(str(source), str(destination), 0x1 | 0x8):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        os.replace(source, destination)
        directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


class RepairToolError(ValueError):
    """Fixed, non-sensitive code; never include file paths or exception bodies."""

    def __init__(self, code):
        safe = isinstance(code, str) and _LABEL.fullmatch(code)
        super().__init__(code if safe else "repair_tool_failed")


def _check(condition, code):
    if not condition:
        raise RepairToolError(code)


def _id(value):
    _check(
        isinstance(value, str) and bool(_ID.fullmatch(value)) and value not in {".", ".."},
        "invalid_id",
    )
    return value


def _json(value):
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _relative(value):
    _check(isinstance(value, str) and "\\" not in value and ":" not in value, "path_denied")
    path = PurePosixPath(value)
    _check(
        bool(value)
        and not path.is_absolute()
        and all(p not in {".", "..", ""} for p in value.split("/")),
        "path_denied",
    )
    return path.parts


def _safe(root: Path, relative: str):
    _check(not _is_link(root) and root.is_dir(), "path_denied")
    current = root
    for part in _relative(relative):
        current = current / part
        _check(not _is_link(current), "path_denied")
    _check(current.resolve().is_relative_to(root.resolve()), "path_denied")
    return current


def _read(path):
    fd = _open_regular(path, os.O_RDONLY)
    with os.fdopen(fd, "rb") as source:
        _check(stat.S_ISREG(os.fstat(source.fileno()).st_mode), "path_denied")
        return source.read()


def _write(path, data, *, mode=0o600):
    """Atomic same-directory replacement, fsynced before publication."""
    temporary = path.parent / (".repair-" + secrets.token_hex(12))
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= os.O_BINARY if _WINDOWS else os.O_NOFOLLOW
        fd = os.open(temporary, flags, mode)
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        _replace_durable(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _redact(value):
    if isinstance(value, Mapping):
        return {
            key: "[redacted]" if _SECRET_KEY.search(key) else _redact(child)
            for key, child in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(child) for child in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


def _redact_text(text):
    """Handle quoted/structured credential values in otherwise plain text too."""
    fragments, consumed = [], 0
    decoder = json.JSONDecoder()
    for match in _FIELD_ASSIGNMENT.finditer(text):
        if match.start() < consumed:
            continue
        key = match["key"]
        key = json.loads(key) if key.startswith('"') else key.strip("'")
        if not _SECRET_KEY.search(key):
            continue
        start = match.end()
        _check(start < len(text), "unsafe_credential_format")
        if text[start] in '"[{':
            try:
                _, end = decoder.raw_decode(text, start)
            except ValueError:
                raise RepairToolError("unsafe_credential_format") from None
        elif text[start] == "'":
            value = re.match(r"'(?:\\.|[^'\\])*'", text[start:], re.S)
            _check(value is not None, "unsafe_credential_format")
            end = start + value.end()
        else:
            boundary = re.search(r"[\r\n,;\f]", text[start:])
            end = start + boundary.start() if boundary else len(text)
        # Keep source line/page boundaries even when a structured value spans them.
        separators = "".join(char for char in text[start:end] if char in "\r\n\f")
        fragments.extend((text[consumed:start], '"[redacted]"' + separators))
        consumed = end
    redacted = "".join(fragments) + text[consumed:]
    return _SECRET_ASSIGNMENT.sub("[redacted]", _SECRET_TEXT.sub("[redacted]", redacted))


def _preview(value, *, already_redacted=False):
    data = _json(value if already_redacted else _redact(value))
    if len(data) > 11500:
        size = 8500
        full = data
        while True:
            data = _json({"fragment": full[:size].decode("utf-8", "ignore"), "truncated": True})
            if len(data) <= 11500:
                break
            size //= 2
    return data.decode()


def _pointer(value):
    _check(
        isinstance(value, str)
        and value.startswith("/")
        and value != "/"
        and len(value) <= 256
        and not re.search(r"~(?![01])|[\x00-\x1f]", value),
        "invalid_pointer",
    )
    parts = [part.replace("~1", "/").replace("~0", "~") for part in value[1:].split("/")]
    _check(all(part and part not in {".", ".."} for part in parts), "invalid_pointer")
    return parts


def _at(value, parts):
    for part in parts:
        if isinstance(value, list):
            _check(part.isdecimal() and str(int(part)) == part, "invalid_pointer")
            value = value[int(part)]
        else:
            value = value[part]
    return value


@dataclass(frozen=True)
class EntryPolicy:
    failed_fields: tuple[str, ...]
    issue_ids: tuple[str, ...]
    source_ids: tuple[str, ...]
    frozen_fields: tuple[str, ...] = ()
    correctable_qualifiers: tuple[str, ...] = ()
    frozen_clauses: tuple[tuple[str, int, str], ...] = ()

    def __post_init__(self):
        for name in (
            "failed_fields",
            "issue_ids",
            "source_ids",
            "frozen_fields",
            "correctable_qualifiers",
        ):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        for pointer in (*self.failed_fields, *self.frozen_fields, *self.correctable_qualifiers):
            parts = _pointer(pointer)
            _check(
                parts[0] in _CONTENT
                and not set(parts) & _IDENTITY
                and not any(_SECRET_KEY.search(p) for p in parts),
                "protected_field",
            )
        for identifier in (*self.issue_ids, *self.source_ids):
            _id(identifier)
        object.__setattr__(
            self, "frozen_clauses", tuple(tuple(guard) for guard in self.frozen_clauses)
        )
        for pointer, index, text in self.frozen_clauses:
            _pointer(pointer)
            _check(
                type(index) is int and index >= 0 and isinstance(text, str) and bool(text.strip()),
                "invalid_clause_guard",
            )


@dataclass(frozen=True)
class CheckResult:
    exit_code: int
    structured_issues: tuple[str, ...] = ()

    def __post_init__(self):
        _check(type(self.exit_code) is int, "invalid_verifier_result")
        object.__setattr__(self, "structured_issues", tuple(self.structured_issues))
        _check(
            all(
                isinstance(code, str) and _LABEL.fullmatch(code) for code in self.structured_issues
            ),
            "invalid_verifier_result",
        )


@dataclass(frozen=True)
class FrozenBundle:
    run_id: str
    report_date: str
    entries: Mapping[str, Mapping]
    bundle_hash: str


@dataclass(frozen=True)
class VerificationCallbacks:
    schema_and_citations: Callable[[FrozenBundle], CheckResult]
    render_exports: Callable[[FrozenBundle, Path], object]
    inspect: Callable[[Path], CheckResult]


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(child) for key, child in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(child) for child in value)
    return value


class EditorialWorkspace:
    """One fresh run directory; no in-place access to the generator checkpoint.

    Host owns this private directory. Symlink checks/O_NOFOLLOW reject model path
    traversal; this is not a sandbox against a privileged OS actor renaming parents.
    The file lock serializes CAS and audit across adapters/processes; the RLock
    makes nested calls through the same workspace safe within a host callback.
    """

    def __init__(
        self,
        work_root,
        run_id,
        *,
        report_date,
        report_file,
        entries,
        policies,
        source_root,
        source_files,
        scope_ref="daily-public",
        page_chars=1600,
    ):
        self.run_id, self.scope_ref = _id(run_id), _id(scope_ref)
        self.report_date = date.fromisoformat(report_date).isoformat()
        _check(type(page_chars) is int and 64 <= page_chars <= 1800, "invalid_page_size")
        self.page_chars = page_chars
        self._mutex, self._local = threading.RLock(), threading.local()
        self._cursor_key = secrets.token_bytes(32)
        self.policies = MappingProxyType(dict(policies))
        _check(set(entries) == set(policies), "entry_manifest_mismatch")
        self._entries, self._sources, self._external = {}, {}, []
        root = Path(work_root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        editorial = root / "editorial"
        _check(not _is_link(editorial), "path_denied")
        editorial.mkdir(exist_ok=True, mode=0o700)
        self.root = editorial / self.run_id
        self.root.mkdir(mode=0o700)  # existing run is never overwritten
        for name in ("original", "working", "revisions", "exports"):
            (self.root / name).mkdir(mode=0o700)
        self.original, self.working = self.root / "original", self.root / "working"
        for name in ("entries", "sources"):
            (self.original / name).mkdir(mode=0o700)
        (self.working / "entries").mkdir(mode=0o700)
        report = Path(report_file)
        _check(not _is_link(report), "path_denied")
        report_bytes = _read(report)
        report_data = json.loads(report_bytes)
        _check(
            isinstance(report_data, dict)
            and all(
                report_data.get(key, self.report_date) == self.report_date
                for key in ("report_date", "day", "date")
            ),
            "report_date_mismatch",
        )
        self._external.append((report.resolve(), _sha(report_bytes)))
        self._original_files = {"report.json": _sha(report_bytes)}
        _write(self.original / "report.json", report_bytes, mode=0o444)
        for identifier, value in entries.items():
            _id(identifier)
            _check(isinstance(value, dict), "invalid_entry")
            _check(
                value.get("entry_id", identifier) == identifier
                and all(
                    value.get(key, self.report_date) == self.report_date
                    for key in ("report_date", "day", "date")
                ),
                "entry_scope_denied",
            )
            filename = _sha(identifier.encode()) + ".json"
            data = _json(value)
            original_hash = _sha(data)
            self._entries[identifier] = (filename, original_hash)
            self._original_files["entries/" + filename] = original_hash
            _write(self.original / "entries" / filename, data, mode=0o444)
            _write(self.working / "entries" / filename, data)
        _check(not _is_link(Path(source_root)), "path_denied")
        source_root = Path(source_root).resolve()
        for identifier, relative in source_files.items():
            _id(identifier)
            source = _safe(source_root, relative)
            data = _read(source)
            filename, content_hash = _sha(identifier.encode()) + ".blob", _sha(data)
            self._sources[identifier] = (filename, content_hash)
            self._external.append((source, content_hash))
            self._original_files["sources/" + filename] = content_hash
            _write(self.original / "sources" / filename, data, mode=0o444)
        _check(
            all(set(p.source_ids) <= self._sources.keys() for p in self.policies.values()),
            "source_manifest_mismatch",
        )
        manifest = _json(
            {"run_id": self.run_id, "report_date": self.report_date, "files": self._original_files}
        )
        _write(self.original / "manifest.json", manifest, mode=0o444)
        self._original_files["manifest.json"] = _sha(manifest)
        for directory in (self.original / "entries", self.original / "sources", self.original):
            directory.chmod(0o555)
        _write(self.root / "EDITOR-CHANGES.jsonl", b"")
        _write(self.root / "pending_items.json", b"[]")
        _write(self.root / ".lock", b"\0" if _WINDOWS else b"")

    @contextmanager
    def locked(self):
        with self._mutex:
            if getattr(self._local, "depth", 0):
                yield
                return
            _safe(self.root.parent, self.run_id)
            fd = _open_regular(_safe(self.root, ".lock"), os.O_RDWR)
            acquired = False
            try:
                _file_lock(fd, acquire=True)
                acquired = True
                self._local.depth = 1
                yield
            finally:
                self._local.depth = 0
                try:
                    if acquired:
                        _file_lock(fd, acquire=False)
                finally:
                    os.close(fd)

    def verify_originals_unchanged(self):
        with self.locked():
            for relative, expected in self._original_files.items():
                _check(_sha(_read(_safe(self.original, relative))) == expected, "original_changed")
            for path, expected in self._external:
                _check(not _is_link(path) and _sha(_read(path)) == expected, "source_changed")
            return True

    def _entry_path(self, entry_id):
        _check(entry_id in self._entries, "entry_scope_denied")
        return _safe(self.working, "entries/" + self._entries[entry_id][0])

    def entry_hash(self, entry_id):
        with self.locked():
            return _sha(_read(self._entry_path(entry_id)))

    def read_entry(self, entry_id):
        with self.locked():
            return json.loads(_read(self._entry_path(entry_id)))

    def bundle_hash(self):
        with self.locked():
            return _sha(
                _json(
                    {
                        "run_id": self.run_id,
                        "report_date": self.report_date,
                        "entries": {key: self.entry_hash(key) for key in sorted(self._entries)},
                        "originals": self._original_files,
                    }
                )
            )

    def repair_entry(self, entry_id, **flags):
        _check(entry_id in self._entries, "entry_scope_denied")
        policy = self.policies[entry_id]
        key = _sha(entry_id.encode())[:24]
        return RepairEntry(
            entry_id=entry_id,
            original_ref="original-" + key,
            original_hash=self._entries[entry_id][1],
            working_ref="copy-" + key,
            failed_fields=policy.failed_fields,
            native_issues=policy.issue_ids,
            sources=tuple(
                RepairSource(source_id=s, content_hash=self._sources[s][1])
                for s in policy.source_ids
            ),
            **flags,
        )

    def _pending(self, entry_id, code=None):
        path = _safe(self.root, "pending_items.json")
        rows = {row["entry_id"]: row for row in json.loads(_read(path))}
        if code is None:
            rows.pop(entry_id, None)
        else:
            rows[entry_id] = {"entry_id": _id(entry_id), "reason_code": code}
        _write(path, _json(list(rows.values())))

    def record_results(self, batch):
        """Host finalizer persists model-unknown and malformed items too."""
        with self.locked():
            for result in batch.items:
                self._pending(
                    result.outcome.item_id,
                    None
                    if result.outcome.status is ItemStatus.OK
                    else result.outcome.diagnostic.get("reason_code", "repair_pending"),
                )

    def _append_change(self, record):
        path = _safe(self.root, "EDITOR-CHANGES.jsonl")
        data = _read(path)
        rows = [json.loads(line) for line in data.splitlines()]
        previous = "0" * 64
        for row in rows:
            actual = row.pop("record_hash")
            _check(row["previous_hash"] == previous and _sha(_json(row)) == actual, "audit_changed")
            previous = actual
        record = {**record, "seq": len(rows) + 1, "previous_hash": previous}
        record["record_hash"] = _sha(_json(record))
        # Atomic publication preserves the old byte prefix and never exposes a
        # half-written JSON line. The API only appends; it cannot edit old rows.
        _write(path, data + _json(record) + b"\n")


def _slot_nonempty(value):
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        content = [
            child
            for key, child in value.items()
            if key
            not in _IDENTITY | {"source_refs", "source_id", "source_ref", "span_id", "content_hash"}
            and child is not None
            and child not in ([], {})
        ]
        return bool(content) and all(_slot_nonempty(child) for child in content)
    if isinstance(value, list):
        return bool(value) and all(_slot_nonempty(child) for child in value)
    return value is not None


def _preserve(old, new, policy, path=""):
    if old is not None:
        _check(type(old) is type(new), "schema_type_changed")
    if isinstance(old, str) and old.strip():
        _check(bool(new.strip()), "empty_fact")
    if isinstance(old, dict):
        _check(isinstance(new, dict), "protected_structure")
        _check(old.keys() <= new.keys(), "structured_key_dropped")
        if old.get("kind") == "repeated_comparison":
            _check(new == old, "protected_measurement")
        for key in set(old) | set(new):
            pointer = path + "/" + key.replace("~", "~0").replace("/", "~1")
            if key in _IDENTITY:
                _check(old.get(key) == new.get(key), "protected_identity")
            if key in _QUALIFIERS and key in old:
                previous, updated = old[key], new.get(key)
                if isinstance(previous, list):
                    _check(
                        isinstance(updated, list)
                        and (
                            len(updated) >= len(previous)
                            if pointer in policy.correctable_qualifiers
                            else all(value in updated for value in previous)
                        ),
                        "qualification_dropped",
                    )
                else:
                    _check(previous == updated, "qualification_changed")
            if key in {"before", "after", "outcome"} and old.get(key) is not None:
                _check(new.get(key) is not None, "behavior_dropped")
            if key in old and key in new:
                _preserve(old[key], new[key], policy, pointer)
    elif isinstance(old, list) and isinstance(new, list):
        _check(len(new) >= len(old), "accepted_item_dropped")
        if path.rsplit("/", 1)[-1] not in {
            "source_refs",
            "citation_bindings",
            "sources",
            "source_ids",
        }:
            _check(all(_slot_nonempty(slot) for slot in new), "empty_fact_slot")
        if path.rsplit("/", 1)[-1] in {"units", "mechanisms"}:
            _check(len(new) == len(old), "unit_identity_changed")
        for index, (before, after) in enumerate(zip(old, new)):
            _preserve(before, after, policy, path + f"/{index}")
        if old:
            for index in range(len(old), len(new)):
                _preserve(old[0], new[index], policy, path + f"/{index}")


class RepairToolExecutor:
    isolated_copy = True

    def __init__(self, workspace, entry_id, *, callbacks=None, mode=RepairMode.CANDIDATE):
        self.workspace, self.entry = workspace, workspace.repair_entry(entry_id)
        self.policy, self.callbacks = workspace.policies[entry_id], callbacks
        self.offline = RepairMode(mode) is RepairMode.SHADOW
        self.last_verification = None

    def copy_hash(self, target_ref):
        _check(target_ref == self.entry.working_ref, "copy_scope_denied")
        return self.workspace.entry_hash(self.entry.entry_id)

    def bundle_hash(self):
        return self.workspace.bundle_hash()

    def __call__(self, spec, call):
        return self.execute_tool(spec, call)

    def execute_tool(self, spec, call):
        ws = self.workspace
        with ws.locked():
            try:
                expected = tool_specs(ws.scope_ref).get(call.name)
                _id(call.call_id)
                _check(
                    expected is not None
                    and spec == expected
                    and call.permission_scope == ws.scope_ref,
                    "tool_scope_denied",
                )
                args = call.to_dict()["arguments"]
                schema = expected.input_schema
                _check(
                    set(schema["required"]) <= args.keys() <= schema["properties"].keys(),
                    "tool_arguments_denied",
                )
                ws.verify_originals_unchanged()
                if call.name == "read_entry_draft":
                    _check(args["entry_id"] == self.entry.entry_id, "entry_scope_denied")
                    _check(
                        args["expected_hash"] == self.copy_hash(self.entry.working_ref),
                        "cas_conflict",
                    )
                    data = {
                        "draft": ws.read_entry(self.entry.entry_id),
                        "issues": self.policy.issue_ids,
                        "failed_fields": self.policy.failed_fields,
                    }
                    return self._result(
                        call, data, content_hash=self.copy_hash(self.entry.working_ref)
                    )
                if call.name == "read_source_evidence":
                    return self._source(call, args)
                if call.name == "patch_entry_json":
                    return self._patch(call, args)
                return self._verify(call, args)
            except RepairToolError as exc:
                code = str(exc)
            except Exception:
                code = "repair_tool_failed"
            ws._pending(self.entry.entry_id, code)
            return ToolResult(
                call_id=call.call_id,
                name=call.name,
                status=ItemStatus.FAILED,
                preview="",
                error_code=code,
            )

    def _result(self, call, value, *, source_ref=None, already_redacted=False, **fields):
        return ToolResult(
            call_id=call.call_id,
            name=call.name,
            status=ItemStatus.OK,
            preview=_preview(value, already_redacted=already_redacted),
            source_ref=source_ref or self.entry.working_ref,
            **fields,
        )

    def _source(self, call, args):
        ws = self.workspace
        identifier = args["source_id"]
        _check(identifier in self.policy.source_ids, "source_scope_denied")
        filename, expected = ws._sources[identifier]
        raw = _read(_safe(ws.original, "sources/" + filename))
        _check(args["content_hash"] == expected == _sha(raw), "source_hash_mismatch")
        ranges = args.keys() & {"json_pointer", "page_range", "line_range"}
        _check(len(ranges) == 1, "invalid_source_range")
        kind = next(iter(ranges))
        context = {}
        try:
            document, is_json = _redact(json.loads(raw)), True
        except (json.JSONDecodeError, UnicodeError):
            document, is_json = None, False
        if kind == "json_pointer":
            _check(is_json, "invalid_source_json")
            parts = _pointer(args[kind])
            _check(not any(_SECRET_KEY.search(part) for part in parts), "credential_denied")
            value = _at(document, parts)
            text = value if isinstance(value, str) else _json(value).decode()
            if isinstance(document, dict):
                context = {key: value for key, value in document.items() if key in _QUALIFIERS}
        else:
            bounds = args[kind]
            text = _json(document).decode() if is_json else _redact_text(raw.decode("utf-8"))
            chunks = text.split("\f") if kind == "page_range" else text.splitlines(keepends=True)
            _check(
                isinstance(bounds, list)
                and len(bounds) == 2
                and all(type(n) is int for n in bounds)
                and 1 <= bounds[0] <= bounds[1] <= len(chunks),
                "invalid_source_range",
            )
            text = ("\f" if kind == "page_range" else "").join(chunks[bounds[0] - 1 : bounds[1]])
        # Redact before pagination so recognizable credentials cannot escape by
        # straddling two independently returned chunks.
        text = _redact(text)
        binding = _json(
            {
                "run": ws.run_id,
                "source": identifier,
                "hash": expected,
                "kind": kind,
                "range": args[kind],
            }
        )
        offset = 0
        if args.get("cursor") is not None:
            _check(isinstance(args["cursor"], str) and len(args["cursor"]) <= 256, "invalid_cursor")
            pieces = args["cursor"].split(":")
            _check(
                len(pieces) == 3 and pieces[0] == "v1" and pieces[1].isdecimal(), "invalid_cursor"
            )
            offset = int(pieces[1])
            signature = hmac.new(
                ws._cursor_key, binding + str(offset).encode(), hashlib.sha256
            ).hexdigest()[:32]
            _check(hmac.compare_digest(signature, pieces[2]), "invalid_cursor")
        _check(0 <= offset <= len(text), "invalid_cursor")
        end = min(len(text), offset + ws.page_chars)
        cursor = None
        if end < len(text):
            signature = hmac.new(
                ws._cursor_key, binding + str(end).encode(), hashlib.sha256
            ).hexdigest()[:32]
            cursor = f"v1:{end}:{signature}"
        return self._result(
            call,
            {"fragment": text[offset:end], "context": context, "truncated": cursor is not None},
            content_hash=expected,
            range_spec=f"{kind}={json.dumps(args[kind], ensure_ascii=False)};redacted_chars={offset}:{end};view={'json' if is_json else 'text'}",
            next_cursor=cursor,
            source_ref=identifier,
            already_redacted=True,  # full source and context were sanitized before slicing
        )

    def _patch(self, call, args):
        ws = self.workspace
        _check(
            args["entry_id"] == self.entry.entry_id
            and args["target_ref"] == self.entry.working_ref,
            "entry_scope_denied",
        )
        path = ws._entry_path(self.entry.entry_id)
        original_bytes = _read(path)
        old_hash = _sha(original_bytes)
        _check(args["expected_hash"] == old_hash, "cas_conflict")
        _check(
            isinstance(args["issue_ids"], list)
            and bool(args["issue_ids"])
            and set(args["issue_ids"]) <= set(self.policy.issue_ids),
            "issue_scope_denied",
        )
        original, updated = json.loads(original_bytes), json.loads(original_bytes)
        _check(isinstance(args["ops"], list) and bool(args["ops"]), "invalid_patch")
        paths = []
        for op in args["ops"]:
            _check(
                isinstance(op, dict)
                and set(op) == {"op", "path", "value"}
                and op["op"] in {"replace", "add"},
                "invalid_patch",
            )
            parts = _pointer(op["path"])
            _check(
                op["path"] in self.policy.failed_fields
                and parts[0] in _CONTENT
                and not set(parts) & _IDENTITY,
                "patch_scope_denied",
            )
            _check(
                op["value"] not in (None, "", [], {})
                and (not isinstance(op["value"], str) or bool(op["value"].strip())),
                "empty_patch",
            )
            if parts[-1] not in {"source_refs", "citation_bindings"}:
                _check(_slot_nonempty(op["value"]), "empty_fact_slot")
            _check(_redact(op["value"]) == op["value"], "credential_denied")
            parent = _at(updated, parts[:-1])
            if isinstance(parent, list):
                _check(parts[-1].isdecimal() and int(parts[-1]) < len(parent), "invalid_pointer")
                parent[int(parts[-1])] = op["value"]
            else:
                _check(
                    isinstance(parent, dict) and (op["op"] == "add" or parts[-1] in parent),
                    "invalid_pointer",
                )
                parent[parts[-1]] = op["value"]
            paths.append(op["path"])
        _check(len(set(paths)) == len(paths), "duplicate_patch")
        _preserve(original, updated, self.policy)
        for pointer in self.policy.frozen_fields:
            _check(
                _at(original, _pointer(pointer)) == _at(updated, _pointer(pointer)),
                "accepted_fact_changed",
            )
        for pointer, index, text in self.policy.frozen_clauses:
            before = clause_parts(_at(original, _pointer(pointer)))
            after = clause_parts(_at(updated, _pointer(pointer)))
            _check(
                index < len(before)
                and index < len(after)
                and before[index] == text == after[index],
                "accepted_clause_changed",
            )
        for key in ("source_refs", "citation_bindings"):
            if key in updated and isinstance(updated[key], list):
                _check(
                    all(
                        isinstance(value, str) and value in self.policy.source_ids
                        for value in updated[key]
                    ),
                    "source_scope_denied",
                )
        data, new_hash = _json(updated), _sha(_json(updated))
        _check(new_hash != old_hash, "no_progress")
        revision = _safe(ws.root, "revisions/" + new_hash + ".json")
        if not revision.exists():
            _write(revision, data, mode=0o444)
        old_audit = _read(_safe(ws.root, "EDITOR-CHANGES.jsonl"))
        round_number = (
            sum(
                json.loads(line)["entry_id"] == self.entry.entry_id
                for line in old_audit.splitlines()
            )
            + 1
        )
        _write(path, data)
        try:
            ws._append_change(
                {
                    "entry_id": self.entry.entry_id,
                    "old_hash": old_hash,
                    "new_hash": new_hash,
                    "changed_fields": paths,
                    "source_refs": list(self.policy.source_ids),
                    "round": round_number,
                    "call_id": _id(call.call_id),
                    "outcome": "applied",
                }
            )
        except Exception:
            _write(path, original_bytes)
            raise
        ws.verify_originals_unchanged()
        self.last_verification = None
        return self._result(
            call, {"entry_hash": new_hash, "structured_issues": []}, content_hash=new_hash
        )

    def _verify(self, call, args):
        from sage_vllm_daily.daily_report.render import verify_exports

        ws = self.workspace
        expected = ws.bundle_hash()
        _check(args["working_bundle_hash"] == expected, "stale_bundle")
        self.last_verification = None
        _check(self.callbacks is not None, "verifier_not_configured")
        snapshot = FrozenBundle(
            ws.run_id,
            ws.report_date,
            _freeze({key: ws.read_entry(key) for key in ws._entries}),
            expected,
        )
        result = self.callbacks.schema_and_citations(snapshot)
        _check(isinstance(result, CheckResult), "invalid_verifier_result")
        exports = {}
        if result.exit_code == 0:
            directory = _safe(ws.root, "exports/" + secrets.token_hex(12))
            directory.mkdir(mode=0o700)
            try:
                report = self.callbacks.render_exports(snapshot, directory)
                verify_exports(report, directory)
                before_inspect = _export_hashes(directory)
                result = self.callbacks.inspect(directory)
                _check(isinstance(result, CheckResult), "invalid_verifier_result")
                exports = _export_hashes(directory)
                _check(exports == before_inspect, "inspect_modified_exports")
            except Exception:
                result = CheckResult(1, ("native_exports_or_inspect_failed",))
        ws.verify_originals_unchanged()
        _check(ws.bundle_hash() == expected, "bundle_changed_during_validation")
        self.last_verification = {
            "exit_code": result.exit_code,
            "structured_issues": result.structured_issues,
            "export_hashes": exports,
            "working_bundle_hash": expected,
        }
        ws._pending(
            self.entry.entry_id, None if result.exit_code == 0 else "native_verification_failed"
        )
        return ToolResult(
            call_id=call.call_id,
            name=call.name,
            status=ItemStatus.OK if result.exit_code == 0 else ItemStatus.FAILED,
            preview=_preview(self.last_verification),
            error_code=None if result.exit_code == 0 else "native_verification_failed",
            source_ref=self.entry.working_ref,
            content_hash=expected,
            exit_code=result.exit_code,
            validator_issues=result.structured_issues,
        )


def build_repair_tool_executor(workspace, entry_id, *, callbacks=None, mode=RepairMode.CANDIDATE):
    """Return a callable satisfying Phase 2a's RepairBackend without new loops."""
    return RepairToolExecutor(workspace, entry_id, callbacks=callbacks, mode=mode)


def _export_hashes(directory):
    result = {}
    for path in directory.rglob("*"):
        _check(not _is_link(path), "path_denied")
        if path.is_file():
            relative = path.relative_to(directory).as_posix()
            result[relative] = _sha(_read(_safe(directory, relative)))
    return result
