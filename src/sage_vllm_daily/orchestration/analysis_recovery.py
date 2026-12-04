"""Verified terminal reuse alongside the existing initial-analysis checkpoint.

The original INITIAL, terminal rows, review records and failed costs are parents,
not editable state. Missing cards still use AnalyzeEvents and the normal review.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from sage_vllm_daily.contracts.stages import AnalysisCheckpoint
from sage_vllm_daily.schemas import EvidenceCard

SCHEMA = "initial-terminal-reuse/1"
PROOF = "initial-terminal-reuse.json"
PARENT = "analysis-checkpoint-parent"
FILES = (
    "manifest.json",
    "cards.jsonl",
    "review_log.jsonl",
    "trace.jsonl",
    "analysis-receipts.json",
    "analysis-failures.json",
    "pr-inventory.json",
)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read(path):
    path = Path(path)
    if not path.is_file() or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("Missing or unsafe terminal-reuse parent")
    return path.read_bytes()


def usage(value):
    if not isinstance(value, dict) or set(value) != {"tokens", "tool_calls", "seconds"}:
        raise ValueError("Terminal-reuse usage is incomplete")
    if any(type(value[k]) is not int or value[k] < 0 for k in ("tokens", "tool_calls")) or (
        type(value["seconds"]) not in (int, float)
        or not math.isfinite(value["seconds"])
        or value["seconds"] < 0
    ):
        raise ValueError("Invalid terminal-reuse usage")
    return dict(value)


def total(values):
    result = {"tokens": 0, "tool_calls": 0, "seconds": 0.0}
    for value in values:
        for key, amount in usage(value).items():
            result[key] += amount
    return result


def initial_usage(receipt):
    return receipt.usage.model_dump(exclude={"schema_version"})


def rows(raw):
    result = {}
    for line in raw.splitlines(keepends=True):
        if not line.strip():
            raise ValueError("Terminal-reuse rows must be nonempty")
        card = EvidenceCard.model_validate_json(line)
        if card.card_id in result:
            raise ValueError("Duplicate terminal-reuse card")
        result[card.card_id] = (card, line)
    return result


def _relative(root, name):
    if not isinstance(name, str) or not name or "\\" in name or Path(name).is_absolute():
        raise ValueError("Unsafe terminal-reuse artifact")
    # Windows may supply an 8.3 TEMP alias; compare canonical paths on both
    # sides, otherwise a child of the same directory appears to escape it.
    root = Path(root).resolve()
    path = root / name
    if ".." in Path(name).parts or not path.resolve().is_relative_to(root):
        raise ValueError("Terminal-reuse artifact escapes its parent")
    return path


@dataclass
class TerminalReuse:
    root: Path
    initial: AnalysisCheckpoint
    initial_raw: bytes
    artifacts: dict[str, bytes]
    cards: dict
    logs: dict
    log_lines: dict
    receipts: dict
    effective_receipts: dict
    manifest: dict
    snapshots: dict
    cumulative_usage: dict

    def seal(self, staging, reused_ids, batch):
        return write_terminal_reuse(staging, self, reused_ids, batch)

    def unchanged(self):
        for path, expected in self.snapshots.items():
            if digest(read(path)) != expected:
                raise ValueError("Terminal-reuse parent changed during this run")

    def match(self, card, receipt, fingerprint):
        if receipt is None or receipt.status != "reused" or card.card_id not in self.cards:
            return None
        original = next(c for c in self.initial.cards if c.card_id == card.card_id)
        prior = self.receipts[card.card_id]
        if (
            card != original
            or fingerprint != self.initial.analysis_fingerprint
            or receipt.analysis_fingerprint != prior.analysis_fingerprint
            or receipt.input_sha256 != prior.input_sha256
            or initial_usage(receipt) != {"tokens": 0, "tool_calls": 0, "seconds": 0.0}
        ):
            raise ValueError("Terminal reuse no longer matches its exact initial input")
        return self.cards[card.card_id][0].model_copy(deep=True)


def _load(root, initial_raw, *, day, source_sha256, guard=None, seen=()):
    root = Path(root).resolve()
    if root in seen:
        raise ValueError("Cyclic terminal-reuse ancestry")
    artifacts = {name: read(root / name) for name in FILES}
    initial = AnalysisCheckpoint.model_validate_json(initial_raw)
    manifest = json.loads(artifacts["manifest.json"])
    if (
        manifest.get("report_date") != str(day)
        or manifest.get("source_sha256") != source_sha256
        or manifest.get("mode") != "live"
        or manifest.get("status") not in {"draft_ready", "partial_draft", "daily_report_failed"}
        or manifest.get("review_enabled") is not True
        or manifest.get("review_mode") != "rule_and_llm"
        or (guard is not None and manifest.get("review_guard") != guard.model_dump())
        or initial.status not in {"complete", "failed"}
        or initial.analysis_fingerprint != manifest.get("analysis_fingerprint")
        or json.loads(artifacts["analysis-receipts.json"])
        != [r.model_dump(mode="json") for r in initial.analysis_receipts]
        or json.loads(artifacts["analysis-failures.json"])
        != [f.model_dump(mode="json") for f in initial.failures]
        or manifest.get("analysis_failures") != json.loads(artifacts["analysis-failures.json"])
    ):
        raise ValueError("Terminal-reuse parent source, day or initial receipts differ")
    receipts = {r.event_id: r for r in initial.analysis_receipts}
    counts = Counter(r.status for r in initial.analysis_receipts)
    expected_accounting = {
        "complete": True,
        "inputs": len(initial.analysis_inputs()),
        "succeeded": counts["succeeded"],
        "reused": counts["reused"],
        "failed": counts["failed"],
        "untracked": 0,
    }
    accounting = manifest.get("analysis_accounting", {})
    if (
        accounting != expected_accounting
        or accounting.get("complete") is not True
        or any(type(accounting.get(k)) is not int for k in expected_accounting if k != "complete")
    ) or any(
        c.round or c.final_status != "pending" or c.review_history or c.report_content is not None
        for c in initial.cards
    ):
        raise ValueError("Expected genuine accounted INITIAL, not reset terminal state")
    cards = rows(artifacts["cards.jsonl"])
    if list(cards) != [c.card_id for c in initial.cards] or any(
        cards[c.card_id][0].event != c.event for c in initial.cards
    ):
        raise ValueError("Terminal-reuse identities differ from their INITIAL")
    inventory = json.loads(artifacts["pr-inventory.json"])
    if (
        inventory.get("day") != str(day)
        or inventory.get("cards_sha256") != digest(artifacts["cards.jsonl"])
        or inventory.get("collection_manifest_sha256") != source_sha256
        or inventory.get("analysis_failures") != json.loads(artifacts["analysis-failures.json"])
    ):
        raise ValueError("Terminal-reuse inventory does not bind the parent")
    logs, log_lines = {}, {}
    for line in artifacts["review_log.jsonl"].splitlines(keepends=True):
        record = json.loads(line)
        identity = record.get("card_id")
        if identity not in cards:
            raise ValueError("Unknown terminal-reuse review record")
        logs.setdefault(identity, []).append(record)
        log_lines.setdefault(identity, []).append(line)
    effective = dict(receipts)
    snapshots = {root / name: digest(body) for name, body in artifacts.items()}
    if any(r.status == "reused" for r in receipts.values()):
        inherited, prior_snapshots = validated_initial_receipts(root, initial, seen=(*seen, root))
        effective.update(inherited)
        snapshots.update(prior_snapshots)
        descriptor = manifest.get("initial_terminal_reuse", {})
        proof_raw = read(root / descriptor["proof_file"])
        proof = json.loads(proof_raw)
        artifacts[descriptor["proof_file"]] = proof_raw
        for name in proof["parent_files_sha256"]:
            artifacts[PARENT + "/" + name] = read(root / PARENT / name)
    for identity, (card, _) in cards.items():
        records = logs.get(identity, [])
        genuine_initial = next(c for c in initial.cards if c.card_id == identity)
        if (
            card.final_status not in {"passed", "escalated"}
            or card.review_status
            != ("auto_passed" if card.final_status == "passed" else "escalated")
            or not records
            or records[0].get("before", {}).get("analysis")
            != genuine_initial.analysis.model_dump(mode="json")
            or records[0].get("before", {}).get("event")
            != genuine_initial.event.model_dump(mode="json")
            or [r.get("verdict") for r in records]
            != [v.model_dump(mode="json") for v in card.review_history]
            or records[-1].get("after") != card.model_dump(mode="json")
            or records[-1].get("round") != card.round
        ):
            raise ValueError("Terminal-reuse row has no exact original terminal review")
        final_usage = usage(records[-1].get("usage"))
        inherited = initial_usage(effective[identity])
        if any(final_usage[k] < inherited[k] for k in final_usage):
            raise ValueError("Terminal-reuse review lost its original initial cost")
    cost = total(
        [usage(records[-1]["usage"]) for records in logs.values()]
        + [initial_usage(receipts[f.event_id]) for f in initial.failures]
    )
    if any(r.status == "reused" for r in receipts.values()):
        cost = usage(proof["cumulative_usage"])
    return TerminalReuse(
        root,
        initial,
        initial_raw,
        artifacts,
        cards,
        logs,
        log_lines,
        receipts,
        effective,
        manifest,
        snapshots,
        cost,
    )


def load_terminal_reuse(checkpoint, *, day, source_sha256, guard):
    """Existing --analysis-checkpoint gains terminal reuse only for its own run."""
    checkpoint = Path(checkpoint).resolve()
    name = checkpoint.parent.name
    suffix = next((s for s in (".analysis", ".failed") if name.endswith(s)), None)
    if suffix is None:
        return None
    parent = checkpoint.parent.with_name(name[: -len(suffix)])
    if not parent.exists():
        return None  # Preserve standalone initial-checkpoint behavior.
    raw = read(checkpoint)
    plan = _load(parent, raw, day=day, source_sha256=source_sha256, guard=guard)
    plan.snapshots[checkpoint] = digest(raw)
    return plan


def write_terminal_reuse(staging, plan, reused_ids, batch):
    """Seal preserved parents and exact row reuse, without rewriting any parent."""
    plan.unchanged()
    artifacts = {**plan.artifacts, "initial/analysis.json": plan.initial_raw}
    for name, body in artifacts.items():
        path = _relative(staging / PARENT, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    current_logs = {}
    for record in batch["review_log"]:
        current_logs[record["card_id"]] = record
    attempt_usage = total(
        [record["usage"] for identity, record in current_logs.items() if identity not in reused_ids]
        + [initial_usage(r) for r in batch["analysis_receipts"] if r.status == "failed"]
    )
    proof = {
        "schema_version": SCHEMA,
        "day": plan.manifest["report_date"],
        "source_sha256": plan.manifest["source_sha256"],
        "parent_directory": PARENT,
        "parent_files_sha256": {name: digest(body) for name, body in artifacts.items()},
        "reused_rows_sha256": {k: digest(plan.cards[k][1]) for k in reused_ids},
        "current_cards_sha256": digest(read(staging / "cards.jsonl")),
        "current_review_log_sha256": digest(read(staging / "review_log.jsonl")),
        "current_analysis_receipts_sha256": digest(read(staging / "analysis-receipts.json")),
        "historical_initial_failures": [f.model_dump(mode="json") for f in plan.initial.failures],
        "prior_initial_usage": total(initial_usage(r) for r in plan.receipts.values()),
        "attempt_initial_usage": total(initial_usage(r) for r in batch["analysis_receipts"]),
        "prior_usage": plan.cumulative_usage,
        "attempt_usage": attempt_usage,
        "cumulative_usage": total([plan.cumulative_usage, attempt_usage]),
        "original_initial_receipt_statuses_unchanged": True,
        "new_review_calls_for_reused_cards": 0,
    }
    (staging / PROOF).write_text(
        json.dumps(proof, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {
        "schema_version": SCHEMA,
        "proof_file": PROOF,
        "proof_sha256": digest(read(staging / PROOF)),
        "reused_cards": len(reused_ids),
    }


def validated_initial_receipts(parent, initial, *, seen=()):
    """Resolve reused receipts to genuine hash-bound initial receipts, never relabel."""
    parent = Path(parent).resolve()
    manifest_raw = read(parent / "manifest.json")
    manifest = json.loads(manifest_raw)
    descriptor = manifest.get("initial_terminal_reuse")
    if (
        not isinstance(descriptor, dict)
        or descriptor.get("schema_version") != SCHEMA
        or descriptor.get("proof_file") != PROOF
    ):
        raise ValueError("Reused initial receipts lack terminal-reuse lineage")
    raw = read(parent / PROOF)
    if digest(raw) != descriptor.get("proof_sha256"):
        raise ValueError("Terminal-reuse proof hash differs")
    proof = json.loads(raw)
    if proof.get("schema_version") != SCHEMA or proof.get("parent_directory") != PARENT:
        raise ValueError("Invalid terminal-reuse proof")
    files = proof.get("parent_files_sha256")
    if not isinstance(files, dict) or not set(FILES) | {"initial/analysis.json"} <= files.keys():
        raise ValueError("Terminal-reuse parent inventory is incomplete")
    snapshots = {parent / "manifest.json": digest(manifest_raw), parent / PROOF: digest(raw)}
    for name, expected in files.items():
        path = _relative(parent / PARENT, name)
        body = read(path)
        if digest(body) != expected:
            raise ValueError("Terminal-reuse parent artifact hash differs")
        snapshots[path] = expected
    for filename, key in (
        ("cards.jsonl", "current_cards_sha256"),
        ("review_log.jsonl", "current_review_log_sha256"),
        ("analysis-receipts.json", "current_analysis_receipts_sha256"),
    ):
        body = read(parent / filename)
        if digest(body) != proof.get(key):
            raise ValueError("Terminal-reuse current output differs")
        snapshots[parent / filename] = digest(body)
    if json.loads(read(parent / "analysis-receipts.json")) != [
        r.model_dump(mode="json") for r in initial.analysis_receipts
    ]:
        raise ValueError("Current INITIAL receipts differ from their native audit")
    prior = _load(
        parent / PARENT,
        read(parent / PARENT / "initial/analysis.json"),
        day=proof.get("day"),
        source_sha256=proof.get("source_sha256"),
        seen=seen,
    )
    if manifest.get("source_sha256") != proof.get("source_sha256") or manifest.get(
        "report_date"
    ) != proof.get("day"):
        raise ValueError("Terminal-reuse current source or date differs")
    current_cards = rows(read(parent / "cards.jsonl"))
    resolved = {}
    current_initial = {c.card_id: c for c in initial.cards}
    current_log_lines = {}
    for line in read(parent / "review_log.jsonl").splitlines(keepends=True):
        record = json.loads(line)
        current_log_lines.setdefault(record.get("card_id"), []).append(line)
    for receipt in initial.analysis_receipts:
        if receipt.status != "reused":
            continue
        identity = receipt.event_id
        if (
            identity not in prior.cards
            or identity not in current_cards
            or current_initial.get(identity)
            != next((c for c in prior.initial.cards if c.card_id == identity), None)
            or current_cards[identity][1] != prior.cards[identity][1]
            or current_log_lines.get(identity) != prior.log_lines.get(identity)
            or proof.get("reused_rows_sha256", {}).get(identity) != digest(prior.cards[identity][1])
            or receipt.input_sha256 != prior.receipts[identity].input_sha256
            or receipt.analysis_fingerprint != prior.receipts[identity].analysis_fingerprint
            or initial_usage(receipt) != {"tokens": 0, "tool_calls": 0, "seconds": 0.0}
        ):
            raise ValueError(
                "Reused initial receipt does not preserve its proven native terminal row"
            )
        resolved[identity] = prior.effective_receipts[identity]
    if (
        set(resolved) != set(proof.get("reused_rows_sha256", {}))
        or type(descriptor.get("reused_cards")) is not int
        or descriptor.get("reused_cards") != len(resolved)
    ):
        raise ValueError("Terminal-reuse scope differs from current receipts")
    latest = {}
    for line in read(parent / "review_log.jsonl").splitlines():
        record = json.loads(line)
        latest[record["card_id"]] = record
    attempt = total(
        [record["usage"] for identity, record in latest.items() if identity not in resolved]
        + [initial_usage(r) for r in initial.analysis_receipts if r.status == "failed"]
    )
    if (
        proof.get("historical_initial_failures")
        != [f.model_dump(mode="json") for f in prior.initial.failures]
        or proof.get("prior_initial_usage")
        != total(initial_usage(r) for r in prior.receipts.values())
        or proof.get("attempt_initial_usage")
        != total(initial_usage(r) for r in initial.analysis_receipts)
        or usage(proof.get("prior_usage")) != prior.cumulative_usage
        or usage(proof.get("attempt_usage")) != attempt
        or usage(proof.get("cumulative_usage")) != total([prior.cumulative_usage, attempt])
        or proof.get("original_initial_receipt_statuses_unchanged") is not True
        or type(proof.get("new_review_calls_for_reused_cards")) is not int
        or proof.get("new_review_calls_for_reused_cards") != 0
    ):
        raise ValueError("Terminal-reuse historical failures or cumulative costs differ")
    snapshots.update(prior.snapshots)
    return resolved, snapshots
