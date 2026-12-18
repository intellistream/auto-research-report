"""Real file/CAS repair tools, native export verifier and SAGE integration."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date

import pytest
from research_agent_core.contracts import (
    CONTRACT_VERSION,
    BillingCall,
    BillingState,
    ItemStatus,
    RunEnvelope,
    RunnerBackend,
    ToolCall,
    TrackKind,
)
from research_agent_core.loop import ModelReply, ModelRoute

from sage_vllm_daily.editorial.repair_tools import (
    CheckResult,
    EditorialWorkspace,
    EntryPolicy,
    RepairToolError,
    VerificationCallbacks,
    build_repair_tool_executor,
)
from sage_vllm_daily.operators.review.repair import (
    RepairMode,
    ReviewRepairExecutor,
    ReviewRepairOperator,
    tool_specs,
)


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def sha(value):
    return hashlib.sha256(value).hexdigest()


def symlink_or_skip(path, target, *, directory=False):
    try:
        path.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        if os.name == "nt" and exc.winerror == 1314:
            pytest.skip("Windows symlink creation requires Developer Mode or SeCreateSymbolicLink")
        raise


DAY = "2026-12-18"
DOCUMENT = {
    "entry_id": "a",
    "report_date": DAY,
    "pr_number": 42,
    "category": "selected",
    "body": "draft",
    "conditions": ["GPU baseline retained"],
    "source_refs": ["source-a"],
}


def workspace(
    tmp_path, *, run_id="repair-run", entries=None, policy=None, source_files=None, page_chars=128
):
    incoming = tmp_path / "incoming"
    incoming.mkdir(exist_ok=True)
    report = incoming / "report.json"
    if not report.exists():
        report.write_bytes(b'{"report_date":"2026-12-18","original":true}\n')
    sources = tmp_path / "sources"
    sources.mkdir(exist_ok=True)
    source = sources / "evidence.json"
    if not source.exists():
        source.write_bytes(
            encoded(
                {
                    "body": "公开推理性能材料。" * 80,
                    "device": "public GPU",
                    "workload": "batch=8",
                    "baseline": "v1",
                    "conditions": ["not a universal speedup"],
                    "api_key": "SECRET_SOURCE_CANARY",
                }
            )
        )
    documents = entries or {"a": DOCUMENT, "b": {**DOCUMENT, "entry_id": "b", "pr_number": 43}}
    policies = {
        key: policy or EntryPolicy(("/body",), ("body_invalid",), ("source-a",))
        for key in documents
    }
    return EditorialWorkspace(
        tmp_path / "edits",
        run_id,
        report_date=DAY,
        report_file=report,
        entries=documents,
        policies=policies,
        source_root=sources,
        source_files=source_files or {"source-a": "evidence.json"},
        page_chars=page_chars,
    )


def call(backend, name, args, identity="test-call"):
    request = ToolCall(
        call_id=identity, name=name, arguments=args, permission_scope=backend.workspace.scope_ref
    )
    return backend(tool_specs(backend.workspace.scope_ref)[name], request)


def patch_args(ws, *, entry_id="a", body="first-fix", expected=None):
    entry = ws.repair_entry(entry_id)
    return {
        "entry_id": entry_id,
        "target_ref": entry.working_ref,
        "expected_hash": expected or ws.entry_hash(entry_id),
        "ops": [{"op": "replace", "path": "/body", "value": body}],
        "issue_ids": ["body_invalid"],
    }


def test_originals_readonly_hashes_unchanged_and_cas_audit(tmp_path):
    ws = workspace(tmp_path)
    backend = build_repair_tool_executor(ws, "a")
    before = ws.entry_hash("a")
    assert ws.verify_originals_unchanged()
    if os.name != "nt":
        assert stat.S_IMODE(ws.original.stat().st_mode) == 0o555
    assert all(
        not (path.stat().st_mode & 0o222) for path in ws.original.rglob("*") if path.is_file()
    )
    draft = call(backend, "read_entry_draft", {"entry_id": "a", "expected_hash": before})
    assert json.loads(draft.preview)["draft"]["body"] == "draft"
    changed = call(backend, "patch_entry_json", patch_args(ws), "patch-1")
    assert changed.status is ItemStatus.OK
    assert changed.content_hash == ws.entry_hash("a") != before
    assert ws.read_entry("a")["conditions"] == DOCUMENT["conditions"]
    audit_path = ws.root / "EDITOR-CHANGES.jsonl"
    old_bytes = audit_path.read_bytes()
    row = json.loads(old_bytes)
    assert row["old_hash"] == before and row["new_hash"] == ws.entry_hash("a")
    assert row["changed_fields"] == ["/body"] and row["source_refs"] == ["source-a"]
    assert row["round"] == 1 and row["call_id"] == "patch-1"
    second = call(backend, "patch_entry_json", patch_args(ws, body="verified-good"), "patch-2")
    assert second.status is ItemStatus.OK
    assert audit_path.read_bytes().startswith(old_bytes)
    assert (
        len([json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]) == 2
    )
    assert ws.verify_originals_unchanged()
    stale = call(backend, "patch_entry_json", patch_args(ws, body="stale", expected=before))
    assert stale.error_code == "cas_conflict"
    assert ws.read_entry("a")["body"] == "verified-good"


@pytest.mark.parametrize(
    "relative",
    ["../escape.json", "/tmp/escape.json", "sub/../../escape.json", "https://example.test/a"],
)
def test_source_manifest_paths_rejected(tmp_path, relative):
    with pytest.raises(RepairToolError, match="path_denied"):
        workspace(tmp_path, source_files={"source-a": relative})


def test_source_symlink_and_working_symlink_rejected(tmp_path):
    sources = tmp_path / "sources"
    sources.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("private outside bytes", encoding="utf-8", newline="\n")
    symlink_or_skip(sources / "escape.json", outside)
    with pytest.raises(RepairToolError, match="path_denied"):
        workspace(tmp_path, run_id="bad-source", source_files={"source-a": "escape.json"})
    ws = workspace(tmp_path)
    entry_path = ws._entry_path("a")
    entry_path.unlink()
    symlink_or_skip(entry_path, outside)
    backend = build_repair_tool_executor(ws, "a")
    result = call(
        backend,
        "read_entry_draft",
        {"entry_id": "a", "expected_hash": ws.repair_entry("a").original_hash},
    )
    assert result.status is ItemStatus.FAILED
    assert "private outside" not in result.preview
    assert outside.read_text(encoding="utf-8") == "private outside bytes"


def test_source_directory_symlink_and_cross_date_rejected(tmp_path):
    sources = tmp_path / "sources"
    sources.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data.json").write_text("outside", encoding="utf-8", newline="\n")
    symlink_or_skip(sources / "linked", outside, directory=True)
    with pytest.raises(RepairToolError, match="path_denied"):
        workspace(tmp_path, run_id="linked-source", source_files={"source-a": "linked/data.json"})
    with pytest.raises(RepairToolError, match="entry_scope_denied"):
        workspace(
            tmp_path, run_id="cross-date", entries={"a": {**DOCUMENT, "report_date": "2026-12-17"}}
        )


@pytest.mark.parametrize(
    "kind", ["entry", "target", "identity", "date", "category", "shell", "empty", "credential"]
)
def test_patch_scope_identity_and_credentials_rejected(tmp_path, kind):
    ws = workspace(tmp_path)
    backend = build_repair_tool_executor(ws, "a")
    args = patch_args(ws)
    if kind == "entry":
        args["entry_id"] = "b"
    elif kind == "target":
        args["target_ref"] = "../original/report.json"
    elif kind in {"identity", "date", "category"}:
        args["ops"][0]["path"] = {
            "identity": "/pr_number",
            "date": "/report_date",
            "category": "/category",
        }[kind]
    elif kind == "shell":
        args["command"] = "custom-command-not-allowed"
    elif kind == "empty":
        args["ops"][0]["value"] = "  "
    elif kind == "credential":
        args["ops"][0]["value"] = "Authorization: Bearer PRIVATE_TOKEN_CANARY"
    original = ws.entry_hash("a")
    result = call(backend, "patch_entry_json", args)
    assert result.status is ItemStatus.FAILED
    assert ws.entry_hash("a") == original
    assert (ws.root / "EDITOR-CHANGES.jsonl").read_bytes() == b""
    assert "PRIVATE_TOKEN_CANARY" not in result.preview
    assert ws.verify_originals_unchanged()


def test_accepted_qualifiers_frozen_fields_and_schema_preserved(tmp_path):
    policy = EntryPolicy(
        ("/body", "/conditions"), ("body_invalid",), ("source-a",), frozen_fields=("/body",)
    )
    ws = workspace(tmp_path, policy=policy)
    backend = build_repair_tool_executor(ws, "a")
    assert call(backend, "patch_entry_json", patch_args(ws)).error_code == "accepted_fact_changed"
    args = patch_args(ws)
    args["ops"] = [{"op": "replace", "path": "/conditions", "value": ["new condition"]}]
    assert call(backend, "patch_entry_json", args).error_code == "qualification_dropped"
    args = patch_args(ws)
    args["ops"][0]["value"] = 42
    assert call(backend, "patch_entry_json", args).error_code == "schema_type_changed"


def test_accepted_clause_keeps_its_position_during_local_repair(tmp_path):
    policy = EntryPolicy(
        ("/body",), ("body_invalid",), ("source-a",), frozen_clauses=(("/body", 0, "已确认事实"),)
    )
    ws = workspace(
        tmp_path, entries={"a": {**DOCUMENT, "body": "已确认事实。待修订结论。"}}, policy=policy
    )
    backend = build_repair_tool_executor(ws, "a")
    assert (
        call(
            backend,
            "patch_entry_json",
            patch_args(ws, body="已确认事实。修订后的结论。"),
            "valid-clause-repair",
        ).status
        is ItemStatus.OK
    )
    accepted_hash = ws.entry_hash("a")
    result = call(
        backend,
        "patch_entry_json",
        patch_args(ws, body="改写已确认事实。修订后的结论。"),
        "bad-clause-repair",
    )
    assert result.error_code == "accepted_clause_changed"
    assert ws.entry_hash("a") == accepted_hash


def test_cas_concurrency_only_one_winner_and_audit_rollback(tmp_path, monkeypatch):
    ws = workspace(tmp_path)
    backends = [build_repair_tool_executor(ws, "a") for _ in range(2)]
    expected = ws.entry_hash("a")
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                call,
                backend,
                "patch_entry_json",
                patch_args(ws, body=f"writer-{n}", expected=expected),
                f"writer-{n}",
            )
            for n, backend in enumerate(backends)
        ]
    outcomes = [future.result() for future in futures]
    assert [r.status for r in outcomes].count(ItemStatus.OK) == 1
    assert [r.error_code for r in outcomes].count("cas_conflict") == 1
    assert len((ws.root / "EDITOR-CHANGES.jsonl").read_text(encoding="utf-8").splitlines()) == 1
    before, audit = ws.entry_hash("a"), (ws.root / "EDITOR-CHANGES.jsonl").read_bytes()

    def unavailable(record):
        raise OSError("private disk detail must not escape")

    monkeypatch.setattr(ws, "_append_change", unavailable)
    result = call(backends[0], "patch_entry_json", patch_args(ws, body="rollback"))
    assert result.status is ItemStatus.FAILED and ws.entry_hash("a") == before
    assert (ws.root / "EDITOR-CHANGES.jsonl").read_bytes() == audit


def test_source_pointer_pagination_context_hash_and_credentials(tmp_path):
    ws = workspace(tmp_path)
    backend = build_repair_tool_executor(ws, "a")
    source = ws.repair_entry("a").sources[0]
    args = {
        "source_id": source.source_id,
        "content_hash": source.content_hash,
        "json_pointer": "/body",
    }
    fragments, cursor = [], None
    while True:
        result = call(
            backend, "read_source_evidence", {**args, **({"cursor": cursor} if cursor else {})}
        )
        assert result.status is ItemStatus.OK
        assert result.source_ref == source.source_id
        assert result.range_spec.startswith('json_pointer="/body";redacted_chars=')
        data = json.loads(result.preview)
        fragments.append(data["fragment"])
        assert data["context"]["device"] == "public GPU"
        assert data["context"]["workload"] == "batch=8"
        assert data["context"]["conditions"] == ["not a universal speedup"]
        cursor = result.next_cursor
        if cursor is None:
            break
    assert "".join(fragments) == "公开推理性能材料。" * 80
    assert len(fragments) > 1
    assert (
        call(backend, "read_source_evidence", {**args, "content_hash": "0" * 64}).error_code
        == "source_hash_mismatch"
    )
    assert (
        call(backend, "read_source_evidence", {**args, "source_id": "../escape"}).status
        is ItemStatus.FAILED
    )
    assert (
        call(backend, "read_source_evidence", {**args, "cursor": "v1:128:wrong"}).error_code
        == "invalid_cursor"
    )
    assert (
        call(backend, "read_source_evidence", {**args, "json_pointer": "/api_key"}).error_code
        == "credential_denied"
    )
    draft_path = ws._entry_path("a")
    current = ws.read_entry("a")
    current["api_key"] = "DRAFT_SECRET_CANARY"
    draft_path.write_bytes(encoded(current))
    result = call(
        backend, "read_entry_draft", {"entry_id": "a", "expected_hash": ws.entry_hash("a")}
    )
    assert "DRAFT_SECRET_CANARY" not in result.preview


@pytest.mark.parametrize("kind", ["line_range", "page_range"])
@pytest.mark.parametrize("line_ending", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_source_line_page_pagination_and_cursor_range_binding(tmp_path, kind, line_ending):
    sources = tmp_path / "sources"
    sources.mkdir()
    text = "GPU baseline\n" + "public evidence " * 30 + "\fconditions stay explicit\n"
    text = text.replace("\n", line_ending)
    (sources / "pages.txt").write_text(text, encoding="utf-8", newline="\n")
    ws = workspace(tmp_path, source_files={"source-a": "pages.txt"}, page_chars=64)
    backend = build_repair_tool_executor(ws, "a")
    source = ws.repair_entry("a").sources[0]
    assert (sources / "pages.txt").read_bytes() == text.encode("utf-8")
    assert source.content_hash == sha(text.encode("utf-8"))
    bounds = [1, 2] if kind == "page_range" else [1, len(text.splitlines())]
    args = {"source_id": "source-a", "content_hash": source.content_hash, kind: bounds}
    parts, cursor = [], None
    while True:
        result = call(
            backend, "read_source_evidence", {**args, **({"cursor": cursor} if cursor else {})}
        )
        assert result.status is ItemStatus.OK
        parts.append(json.loads(result.preview)["fragment"])
        cursor = result.next_cursor
        if cursor is None:
            break
        assert (
            call(
                backend, "read_source_evidence", {**args, kind: [1, 1], "cursor": cursor}
            ).error_code
            == "invalid_cursor"
        )
    assert "".join(parts) == text


def test_credentials_redacted_before_chunking(tmp_path):
    sources = tmp_path / "sources"
    sources.mkdir()
    (sources / "secret.json").write_bytes(
        encoded({"body": "x" * 127 + "Bearer CHUNK_SECRET_CANARY" + "tail" * 40})
    )
    ws = workspace(tmp_path, source_files={"source-a": "secret.json"}, page_chars=128)
    backend = build_repair_tool_executor(ws, "a")
    args = {
        "source_id": "source-a",
        "content_hash": ws.repair_entry("a").sources[0].content_hash,
        "json_pointer": "/body",
    }
    pieces, cursor = [], None
    while True:
        result = call(
            backend, "read_source_evidence", {**args, **({"cursor": cursor} if cursor else {})}
        )
        assert result.status is ItemStatus.OK
        pieces.append(json.loads(result.preview)["fragment"])
        cursor = result.next_cursor
        if cursor is None:
            break
    assert "CHUNK_SECRET_CANARY" not in "".join(pieces)
    assert "[redacted]" in "".join(pieces)


@pytest.mark.parametrize("selection", ["object", "array", "line_range", "page_range"])
def test_structured_source_credentials_removed_before_serialization(tmp_path, selection):
    sources = tmp_path / "sources"
    sources.mkdir()
    payload = {
        "padding": "public evidence " * 30,
        "token": "TOKEN_CANARY with spaces !",
        "nested": [
            {
                "password": "PASSWORD_CANARY,; quote text",
                "api_key": {"value": "OBJECT_SECRET_CANARY"},
                "facts": "preserve public facts",
            }
        ],
        "secret": ["ARRAY_SECRET_CANARY"],
    }
    document = {"object": payload, "array": [payload], "baseline": "public baseline"}
    raw = encoded(document)
    (sources / "structured.json").write_bytes(raw)
    ws = workspace(tmp_path, source_files={"source-a": "structured.json"}, page_chars=64)
    backend = build_repair_tool_executor(ws, "a")
    selector = (
        {"json_pointer": "/" + selection}
        if selection in {"object", "array"}
        else {selection: [1, 1]}
    )
    args = {"source_id": "source-a", "content_hash": sha(raw), **selector}
    fragments, cursor = [], None
    while True:
        result = call(
            backend, "read_source_evidence", {**args, **({"cursor": cursor} if cursor else {})}
        )
        assert result.status is ItemStatus.OK
        assert result.content_hash == sha(raw)
        assert "redacted_chars=" in result.range_spec
        fragments.append(json.loads(result.preview)["fragment"])
        cursor = result.next_cursor
        if cursor is None:
            break
    combined = "".join(fragments)
    assert len(fragments) > 1
    assert "preserve public facts" in combined
    assert all(
        marker not in combined
        for marker in (
            "TOKEN_CANARY",
            "PASSWORD_CANARY",
            "OBJECT_SECRET_CANARY",
            "ARRAY_SECRET_CANARY",
        )
    )
    assert ws.verify_originals_unchanged()


@pytest.mark.parametrize("malformed", [False, True])
def test_plain_source_quoted_credentials_redacted_or_refused(tmp_path, malformed):
    sources = tmp_path / "sources"
    sources.mkdir()
    secret = 'prefix "private_key": {"data": "PLAIN_KEY_CANARY"}'
    if malformed:
        secret = 'prefix "private_key": {"data": "PLAIN_KEY_CANARY"'
    raw = ("public evidence\n" + secret + "\npublic baseline\n").encode()
    (sources / "plain.txt").write_bytes(raw)
    ws = workspace(tmp_path, source_files={"source-a": "plain.txt"}, page_chars=64)
    backend = build_repair_tool_executor(ws, "a")
    args = {"source_id": "source-a", "content_hash": sha(raw), "line_range": [1, 3]}
    parts, cursor = [], None
    while True:
        result = call(
            backend, "read_source_evidence", {**args, **({"cursor": cursor} if cursor else {})}
        )
        assert "PLAIN_KEY_CANARY" not in result.preview
        if malformed:
            assert result.status is ItemStatus.FAILED
            break
        assert result.status is ItemStatus.OK
        parts.append(json.loads(result.preview)["fragment"])
        cursor = result.next_cursor
        if cursor is None:
            break
    assert "PLAIN_KEY_CANARY" not in "".join(parts)


@pytest.mark.parametrize(
    "updated",
    [
        {
            "after": {"source_refs": ["source-a"]},
            "conditions": [{"text": "valid condition"}],
            "detail": "valid detail",
        },
        {"after": {}, "conditions": [{"text": "valid condition"}], "detail": "valid detail"},
        {
            "after": {"text": "  ", "source_refs": ["source-a"]},
            "conditions": [{"text": "valid condition"}],
            "detail": "valid detail",
        },
        {
            "after": {"text": "valid behavior", "source_refs": ["source-a"]},
            "conditions": ["  "],
            "detail": "valid detail",
        },
        {
            "after": {"text": "valid behavior", "source_refs": ["source-a"]},
            "conditions": [{"text": " "}],
            "detail": "valid detail",
        },
        {
            "after": {"text": "valid behavior", "source_refs": ["source-a"]},
            "conditions": [{}],
            "detail": "valid detail",
        },
        {
            "after": {"text": "valid behavior", "source_refs": ["source-a"]},
            "conditions": [{"text": "valid condition"}],
            "detail": "\n\t",
        },
        {
            "after": {"text": "valid behavior", "source_refs": ["source-a"]},
            "conditions": [{"text": "valid condition"}],
        },
    ],
)
def test_nested_fact_slots_reject_empty_shell_without_any_writes(tmp_path, updated):
    original = {
        "after": {"text": "valid behavior", "source_refs": ["source-a"]},
        "conditions": [{"text": "valid condition"}],
        "detail": "valid detail",
    }
    policy = EntryPolicy(
        ("/technical_details",),
        ("body_invalid",),
        ("source-a",),
        correctable_qualifiers=("/technical_details/conditions",),
    )
    ws = workspace(
        tmp_path, entries={"a": {**DOCUMENT, "technical_details": original}}, policy=policy
    )
    backend = build_repair_tool_executor(ws, "a")
    before = ws._entry_path("a").read_bytes()
    audit = (ws.root / "EDITOR-CHANGES.jsonl").read_bytes()
    args = patch_args(ws)
    args["ops"] = [{"op": "replace", "path": "/technical_details", "value": updated}]
    result = call(backend, "patch_entry_json", args)
    assert result.status is ItemStatus.FAILED
    assert ws._entry_path("a").read_bytes() == before
    assert (ws.root / "EDITOR-CHANGES.jsonl").read_bytes() == audit
    assert ws.verify_originals_unchanged()


def test_nested_fact_and_correctable_condition_can_change_without_emptying(tmp_path):
    before = {
        "before": {"text": "accepted baseline"},
        "after": {"text": "behavior to correct", "source_refs": ["source-a"]},
        "conditions": [{"text": "condition to correct"}],
        "detail": "detail to correct",
    }
    policy = EntryPolicy(
        ("/technical_details",),
        ("body_invalid",),
        ("source-a",),
        frozen_fields=("/technical_details/before/text",),
        correctable_qualifiers=("/technical_details/conditions",),
    )
    ws = workspace(
        tmp_path, entries={"a": {**DOCUMENT, "technical_details": before}}, policy=policy
    )
    backend = build_repair_tool_executor(ws, "a")
    updated = {
        **before,
        "after": {"text": "corrected behavior", "source_refs": ["source-a"]},
        "conditions": [{"text": "corrected condition"}],
        "detail": "corrected detail",
    }
    args = patch_args(ws)
    args["ops"] = [{"op": "replace", "path": "/technical_details", "value": updated}]
    result = call(backend, "patch_entry_json", args)
    assert result.status is ItemStatus.OK
    assert ws.read_entry("a")["technical_details"] == updated
    assert (
        json.loads((ws.root / "EDITOR-CHANGES.jsonl").read_text(encoding="utf-8"))["outcome"]
        == "applied"
    )
    assert ws.verify_originals_unchanged()


def test_original_and_external_source_tamper_detected(tmp_path):
    ws = workspace(tmp_path)
    (tmp_path / "sources/evidence.json").write_text("changed", encoding="utf-8", newline="\n")
    with pytest.raises(RepairToolError, match="source_changed"):
        ws.verify_originals_unchanged()
    second = workspace(tmp_path, run_id="other")
    original = second.original / "report.json"
    original.chmod(0o644)
    original.write_bytes(b"changed")
    with pytest.raises(RepairToolError, match="original_changed"):
        second.verify_originals_unchanged()


def native_callbacks(entry_id, observed):
    from PIL import Image

    from sage_vllm_daily.contracts.daily_report import DailyReport
    from sage_vllm_daily.daily_report.render import markdown, word

    def schema(snapshot):
        observed.append("schema")
        good = snapshot.entries[entry_id]["body"] == "verified-good"
        return CheckResult(0 if good else 1, () if good else ("body_needs_revision",))

    def render(snapshot, directory):
        observed.append("render")
        report = DailyReport(
            day=date.fromisoformat(snapshot.report_date),
            synthetic=True,
            coverage_notice="公开合成测试材料。",
            summary=snapshot.entries[entry_id]["body"],
            chapters=[],
            numbers={},
            diagram_numbers={},
        )
        Image.new("RGB", (2200, 2100), "white").save(directory / "flow.png")
        (directory / "report.md").write_text(markdown(report), encoding="utf-8", newline="\n")
        word(report, directory / "report.docx", directory / "flow.png")
        return report

    def inspect(directory):
        observed.append("inspect")
        assert (directory / "report.md").is_file()
        return CheckResult(0)

    return VerificationCallbacks(schema, render, inspect)


def test_native_verifier_bridge_rejects_commands_and_stale_hash(tmp_path):
    ws = workspace(tmp_path)
    observed = []
    backend = build_repair_tool_executor(ws, "a", callbacks=native_callbacks("a", observed))
    assert (
        call(
            backend,
            "run_verify_exports_and_inspect",
            {"working_bundle_hash": ws.bundle_hash(), "command": "anything"},
        ).status
        is ItemStatus.FAILED
    )
    assert not observed
    assert (
        call(
            backend, "run_verify_exports_and_inspect", {"working_bundle_hash": "0" * 64}
        ).error_code
        == "stale_bundle"
    )
    assert not observed
    assert (
        call(backend, "patch_entry_json", patch_args(ws, body="verified-good")).status
        is ItemStatus.OK
    )
    checked = call(
        backend, "run_verify_exports_and_inspect", {"working_bundle_hash": ws.bundle_hash()}
    )
    assert checked.status is ItemStatus.OK and checked.exit_code == 0
    assert observed == ["schema", "render", "inspect"]
    assert set(json.loads(checked.preview)["export_hashes"]) == {
        "report.md",
        "report.docx",
        "flow.png",
    }
    assert checked.content_hash == ws.bundle_hash() and ws.verify_originals_unchanged()


def test_inspector_must_leave_verified_exports_unchanged(tmp_path):
    ws = workspace(tmp_path)
    observed = []
    callbacks = native_callbacks("a", observed)

    def mutating_inspector(directory):
        (directory / "report.md").write_text(
            "changed after native verification", encoding="utf-8", newline="\n"
        )
        return CheckResult(0)

    backend = build_repair_tool_executor(
        ws, "a", callbacks=replace(callbacks, inspect=mutating_inspector)
    )
    assert (
        call(backend, "patch_entry_json", patch_args(ws, body="verified-good")).status
        is ItemStatus.OK
    )
    checked = call(
        backend, "run_verify_exports_and_inspect", {"working_bundle_hash": ws.bundle_hash()}
    )
    assert checked.status is ItemStatus.FAILED
    assert checked.exit_code == 1
    assert ws.verify_originals_unchanged()


def test_real_candidate_operator_full_cas_feedback_and_pending(tmp_path):
    from sage.foundation import SinkFunction
    from sage.runtime.environments import LocalEnvironment
    from sage.runtime.local_backend import get_local_runtime_backend

    ws = workspace(tmp_path)
    observed = []
    backend = build_repair_tool_executor(ws, "a", callbacks=native_callbacks("a", observed))
    repairing = ws.repair_entry("a")
    clear = replace(ws.repair_entry("b", native_verified=True), native_issues=(), failed_fields=())
    specs = tool_specs(ws.scope_ref)
    sent = []

    def predict_bundle(updated):
        hashes = {
            key: sha(encoded(updated)) if key == "a" else ws.entry_hash(key)
            for key in sorted(ws._entries)
        }
        return sha(
            encoded(
                {
                    "run_id": ws.run_id,
                    "report_date": ws.report_date,
                    "entries": hashes,
                    "originals": ws._original_files,
                }
            )
        )

    def model(request):
        request.begin_send()
        sent.append(request.step)
        before = ws.read_entry("a")
        after = {**before, "body": "first-fix" if request.step == 1 else "verified-good"}

        def tool(name, args, index):
            return ToolCall(
                call_id=f"round-{request.step}-{index}",
                name=name,
                permission_scope=ws.scope_ref,
                arguments=args,
            )

        calls = []
        if request.step == 1:
            calls += [
                tool("read_entry_draft", {"entry_id": "a", "expected_hash": ws.entry_hash("a")}, 1),
                tool(
                    "read_source_evidence",
                    {
                        "source_id": "source-a",
                        "content_hash": repairing.sources[0].content_hash,
                        "json_pointer": "/body",
                    },
                    2,
                ),
            ]
        else:
            assert request.history[0].tool_results[-1].status is ItemStatus.FAILED
        calls += [
            tool("patch_entry_json", patch_args(ws, body=after["body"]), 3),
            tool(
                "run_verify_exports_and_inspect", {"working_bundle_hash": predict_bundle(after)}, 4
            ),
        ]
        return ModelReply(
            billing=BillingCall(
                call_id=request.call_id,
                state=BillingState.SETTLED,
                reserved_units=1,
                actual_units=1,
                receipt_id="receipt-" + request.call_id,
                provider="offline_fixture",
            ),
            tool_calls=tuple(calls),
        )

    run = RunEnvelope(
        contract_version=CONTRACT_VERSION,
        run_id=ws.run_id,
        track=TrackKind.DAILY_REPORT,
        scope_ref=ws.scope_ref,
        workflow_version="repair-v1",
        backend=RunnerBackend.SAGE_ISOLATED,
        source_commit="fb143196",
        input_hash="public-fixture",
        deadline_epoch_s=time.time() + 60,
        max_steps=2,
        max_sends=2,
    )
    executor = ReviewRepairExecutor(
        run,
        mode=RepairMode.CANDIDATE,
        backend_for=lambda item, mode: backend,
        call_model=model,
        route=ModelRoute(reserved_units=1, provider="offline_fixture"),
        emit_event=lambda event: None,
    )
    assert set(specs) == {
        "read_entry_draft",
        "read_source_evidence",
        "patch_entry_json",
        "run_verify_exports_and_inspect",
    }
    outputs = []

    class Sink(SinkFunction):
        def execute(self, value):
            outputs.append(value)

    env = LocalEnvironment("repair_tools_candidate")
    manager = env.jobmanager
    before_jobs = set(manager.jobs)
    try:
        env.from_batch([[{"entry_id": "bad"}, repairing, clear]]).map(
            ReviewRepairOperator, executor, parallelism=1
        ).sink(Sink)
        env.submit(autostop=True)
    finally:
        owned = set(manager.jobs) - before_jobs
        env.close()
        for job_id in owned:
            manager.delete_job(job_id, force=True)
            manager.deleted_jobs.pop(job_id, None)
        get_local_runtime_backend().stop()
    assert set(manager.jobs) == before_jobs
    result = outputs[0]
    ws.record_results(result)
    assert [item.outcome.status for item in result.items] == [
        ItemStatus.PENDING,
        ItemStatus.OK,
        ItemStatus.OK,
    ]
    assert sent == [1, 2]
    assert observed == ["schema", "schema", "render", "inspect"]
    changes = [
        json.loads(line)
        for line in (ws.root / "EDITOR-CHANGES.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(changes) == 2 and changes[0]["new_hash"] == changes[1]["old_hash"]
    assert changes[-1]["new_hash"] == ws.entry_hash("a")
    pending = json.loads((ws.root / "pending_items.json").read_bytes())
    assert [row["entry_id"] for row in pending] == ["bad"]
    assert ws.verify_originals_unchanged()
    print(
        "REPAIR_TOOLS_INTEGRATION",
        json.dumps(
            {
                "items": len(result.items),
                "ok": 2,
                "pending": len(pending),
                "patches": len(changes),
                "model_simulated_sends": len(sent),
                "native_exports_inspect_passed": backend.last_verification["exit_code"] == 0,
                "originals_unchanged": True,
            }
        ),
    )
