"""Atomic publication of audit artifacts and verified offline normalization replay."""

import hashlib
import json
from pathlib import Path

from sage_vllm_daily.retrieval.candidate_ledger import build as build_ledger
from sage_vllm_daily.retrieval.candidate_ledger import read_ledger
from sage_vllm_daily.retrieval.contracts import CollectionBundle
from sage_vllm_daily.retrieval.github_normalize import normalize
from sage_vllm_daily.retrieval.http import API_VERSION
from sage_vllm_daily.retrieval.replay_arxiv import replay_arxiv
from sage_vllm_daily.retrieval.replay_dispatch import verify_reconstruction
from sage_vllm_daily.retrieval.replay_github import replay_github
from sage_vllm_daily.schemas import RawEvent, Snapshot

REPLAY_ADAPTERS = {"github": replay_github, "arxiv": replay_arxiv}
#: Written into staging before the manifest is hashed, so the archive's own integrity
#: check covers the ledger and replay can compare it against the evidence.
LEDGER_FILE = "candidate-ledger.json"
SOURCE_PROTOCOLS = {"github": API_VERSION, "arxiv": "arxiv-atom-v1"}


def snapshot_v1(bundle: CollectionBundle, *, include_merged_activity: bool = False) -> Snapshot:
    """Export a compatibility view without losing the PR analysis activity chain.

    Persisted merge-only snapshots contain one merge event per PR. SearchEvents opts
    into all in-window activity events for those same merged PRs, so one PR card can
    retain comments and reviews while the production inventory remains merge-only.
    """
    records = {r.record_id: r for r in bundle.records}
    materials = {m.material_id: m for m in bundle.materials}
    merged = any(
        source.source_type == "github" and source.discovery_scope == "merged"
        for source in bundle.request.sources
    )
    events = []
    for event in bundle.events:
        if event.source_type != "github" or event.date_membership != "in_window":
            continue
        if merged and not include_merged_activity and event.event_type != "merged":
            continue
        record = records[event.record_id]
        selected = [materials[mid] for mid in event.material_ids]
        body = "\n\n".join(
            f"Source: {m.url}\nCaptured: {m.captured_at.isoformat()}\nTemporality: {m.temporality}\n{m.content}"
            for m in selected
        )
        events.append(
            RawEvent(
                event_id=event.event_id,
                repository=record.metadata.repository,
                pr_number=record.metadata.pr_number,
                title=record.title,
                url=record.canonical_url,
                event_type=event.event_type
                if event.event_type in ("opened", "merged", "closed")
                else "updated",
                occurred_at=event.occurred_at,
                observed_at=max([record.observed_at, *[m.captured_at for m in selected]]),
                status=record.metadata.status_observed,
                body=body,
                provenance="github",
            )
        )
    return Snapshot(
        collection_complete=bundle.status == "complete" or bundle.complete_merge_discovery,
        collection_notes=[
            *bundle.coverage_limitations,
            *(
                ["Merged PR inventory is complete; individual detail collection is incomplete."]
                if bundle.complete_merge_discovery and bundle.status != "complete"
                else []
            ),
            "v1 compatibility export loses typed event metadata; use collection.json for research.",
            "Only GitHub records are exported; arXiv papers are not represented as RawEvent.",
            "Current source text must not be represented as historical cutoff text.",
        ],
        events=events,
    )


def save_collection(bundle: CollectionBundle, staging: Path, destination: Path) -> Path:
    if destination.exists():
        raise FileExistsError("Collection destination already exists")
    staging.mkdir(parents=True, exist_ok=True)
    for filename, data in [
        ("collection.json", bundle.model_dump(mode="json")),
        ("request.json", bundle.request.model_dump(mode="json")),
        ("snapshot-v1.json", snapshot_v1(bundle).model_dump(mode="json")),
    ]:
        (staging / filename).write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    for field in ("records", "events", "materials", "discoveries", "queries", "failures"):
        (staging / f"{field}.jsonl").write_text(
            "".join(x.model_dump_json() + "\n" for x in getattr(bundle, field)), encoding="utf-8"
        )
    ledger = build_ledger(bundle, staging)
    (staging / LEDGER_FILE).write_text(
        json.dumps(ledger.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    files = {
        path.relative_to(staging).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(staging.rglob("*"))
        if path.is_file() and path != staging / "manifest.json"
    }
    manifest = dict(
        schema_version=bundle.schema_version,
        run_id=bundle.run_id,
        status=bundle.status,
        api_version=SOURCE_PROTOCOLS["github"],
        source_protocols={
            source.source_type: (
                "arxiv-daily-announcement-v1"
                if source.source_type == "arxiv" and source.date_basis == "announcement"
                else SOURCE_PROTOCOLS[source.source_type]
            )
            for source in bundle.request.sources
        },
        files=files,
        statistics=bundle.statistics,
        coverage_limitations=bundle.coverage_limitations,
        record_count=len(bundle.records),
        event_count=len(bundle.events),
        candidate_ledger={
            "version": ledger.version,
            "scope": ledger.scope,
            "entries": len(ledger.entries),
            "date_states": ledger.date_states,
            "dispositions": ledger.dispositions,
            "screening": ledger.screening,
            "discovery_complete": ledger.discovery_complete,
            "budget_truncated": ledger.budget_truncated,
        },
        review_status="needs_review",
    )
    recovery = staging / "collection-recovery.json"
    if recovery.is_file():
        receipt = json.loads(recovery.read_bytes())
        manifest["source_recovery"] = {
            "schema_version": receipt["schema_version"],
            "parent_manifest_sha256": receipt["parent_manifest_sha256"],
        }
    (staging / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging.rename(destination)
    return destination


def replay_collection(directory: Path) -> CollectionBundle:
    root = directory.resolve()
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    version = manifest.get("schema_version")
    if version not in {"1.0", "1.1"} or "collection.json" not in manifest.get("files", {}):
        raise ValueError("Invalid collection manifest")
    for relative, digest in manifest["files"].items():
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("Invalid manifest path")
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError("Artifact hash mismatch")
    bundle = CollectionBundle.model_validate_json(
        (root / "collection.json").read_text(encoding="utf-8")
    )
    recovery = root / "collection-recovery.json"
    if ("source_recovery" in manifest) != recovery.is_file() or recovery.is_file() != (
        "collection-recovery.json" in manifest["files"]
    ):
        raise ValueError("Manifest and collection recovery receipt disagree")
    if recovery.is_file():
        from sage_vllm_daily.retrieval.recovery import verify_recovery

        receipt = verify_recovery(root, bundle)
        if manifest["source_recovery"] != {
            "schema_version": receipt["schema_version"],
            "parent_manifest_sha256": receipt["parent_manifest_sha256"],
        }:
            raise ValueError("Collection recovery manifest binding differs")
    # The manifest version governs replay; never guess from the archive contents.
    if bundle.schema_version != version:
        raise ValueError("Manifest and collection versions disagree")
    # The ledger is declared, hashed and present as a triple. Accepting any one of them on
    # its own is how an archive "loses" its ledger: delete the file, delete its manifest
    # entry, and a strict reader would call the remainder a legacy archive.
    declared = "candidate_ledger" in manifest
    hashed = LEDGER_FILE in manifest["files"]
    present = (root / LEDGER_FILE).is_file()
    if declared != hashed or hashed != present:
        raise ValueError("Manifest and archive disagree about the candidate ledger")
    if declared:
        archived_ledger = read_ledger(root / LEDGER_FILE)
        summary = manifest["candidate_ledger"]
        if summary.get("version") != archived_ledger.version:
            raise ValueError("Ledger summary version disagrees with the file")
        if summary.get("entries") != len(archived_ledger.entries):
            raise ValueError("Ledger summary entry count disagrees with the file")
        # Re-derive from the archived responses and compare. This catches a dropped
        # candidate or a flipped verdict even when every file hash still matches, which a
        # manifest alone cannot do: the manifest proves the bytes did not change, not that
        # the ledger agrees with them.
        if archived_ledger != build_ledger(bundle, root):
            raise ValueError("Candidate ledger disagrees with the archived evidence")
    if version == "1.1":
        return verify_reconstruction(bundle, root, adapters=REPLAY_ADAPTERS)
    for raw in bundle.raw_responses:
        if raw.body_sha256:
            path = root / "raw/sha256" / f"{raw.body_sha256}.json"
            body = path.read_bytes()
            if hashlib.sha256(body).hexdigest() != raw.body_sha256 or len(body) != raw.body_bytes:
                raise ValueError("Raw response hash mismatch")
    records, events, materials, discoveries, _ = normalize(bundle, root)
    updates = dict(records=records, events=events, materials=materials, discoveries=discoveries)
    for key, value in updates.items():
        if value != getattr(bundle, key):
            raise ValueError(f"Normalization replay mismatch: {key}")
    return CollectionBundle.model_validate({**bundle.model_dump(), **updates})
