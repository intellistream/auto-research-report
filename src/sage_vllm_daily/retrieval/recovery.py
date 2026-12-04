"""Recover frozen source failures without rerunning PR selection.

The supported boundary is deliberately narrow: a verified complete GitHub source
and an announcement source whose category lists all failed before any page or
record was accepted. A separate, offline-only contract admits previously failed
HTTP-200 abstract metadata from an otherwise successful announcement archive.
"""

import hashlib
import json
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from sage_vllm_daily.collectors import arxiv_abs
from sage_vllm_daily.collectors.arxiv_daily_list import parse_daily_list
from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
from sage_vllm_daily.retrieval.arxiv_announcements import (
    STOP,
    ReplayHTTP,
    query_for,
    report_day,
    request_url,
    run_announcements,
)
from sage_vllm_daily.retrieval.arxiv_http import ArxivCache, utcnow
from sage_vllm_daily.retrieval.budget import BudgetLedger
from sage_vllm_daily.retrieval.candidate_ledger import build as build_ledger
from sage_vllm_daily.retrieval.candidate_ledger import read_ledger
from sage_vllm_daily.retrieval.contracts import CollectionBundle, RawResponse
from sage_vllm_daily.retrieval.dispatch import SourceSession, collect_sources
from sage_vllm_daily.retrieval.errors import CollectionError
from sage_vllm_daily.retrieval.pipeline import run_collection
from sage_vllm_daily.retrieval.raw_store import read_blob, write_blob
from sage_vllm_daily.retrieval.replay_dispatch import ReconstructedSource, verify_reconstruction
from sage_vllm_daily.retrieval.replay_github import replay_github

RECEIPT = "collection-recovery.json"
PARENT = "recovery-parent"
PROTOCOL = "failed-announcement-source-recovery/1"
METADATA_PROTOCOL = "archived-announcement-metadata-reparse/1"
STATISTICS = {
    "requests": ("request", "max_requests"),
    "pages_reserved": ("page", "max_pages"),
    "raw_bytes": ("raw_byte", "max_raw_bytes"),
    "unique_records": ("record", "max_records"),
    "query_splits": ("query_split", "max_query_splits"),
}


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _read_files(root):
    root = Path(root).resolve()
    manifest_raw = (root / "manifest.json").read_bytes()
    manifest = json.loads(manifest_raw)
    files = manifest.get("files")
    if not isinstance(files, dict) or "collection.json" not in files:
        raise ValueError("Recovery requires a sealed collection manifest")
    for name, digest in files.items():
        path = root / name
        if (
            Path(name).is_absolute()
            or not path.resolve().is_relative_to(root)
            or any(part == ".." for part in Path(name).parts)
            or any(p.is_symlink() for p in (path, *path.parents) if p.is_relative_to(root))
            or not path.is_file()
            or _sha(path.read_bytes()) != digest
        ):
            raise ValueError("Recovery parent artifact hash/path mismatch")
    bundle = CollectionBundle.model_validate_json((root / "collection.json").read_bytes())
    if (
        manifest.get("schema_version") != bundle.schema_version
        or manifest.get("status") != bundle.status
        or manifest.get("run_id") != bundle.run_id
        or json.loads((root / "request.json").read_bytes())
        != bundle.request.model_dump(mode="json")
    ):
        raise ValueError("Recovery parent manifest/request differs from its collection")
    for field in ("records", "events", "materials", "discoveries", "queries", "failures"):
        rows = [json.loads(line) for line in (root / f"{field}.jsonl").read_bytes().splitlines()]
        if rows != [item.model_dump(mode="json") for item in getattr(bundle, field)]:
            raise ValueError("Recovery parent projection differs: " + field)
    raws = [
        RawResponse.model_validate_json(line)
        for line in (root / "raw/index.jsonl").read_bytes().splitlines()
    ]
    if raws != bundle.raw_responses:
        raise ValueError("Recovery parent raw index differs")
    for raw in raws:
        read_blob(root, raw)
    if "candidate-ledger.json" not in files or read_ledger(
        root / "candidate-ledger.json"
    ) != build_ledger(bundle, root):
        raise ValueError("Recovery parent candidate ledger differs")
    return bundle, manifest, manifest_raw


def _github_view(bundle):
    ids = {r.record_id for r in bundle.records if r.source_type == "github"}
    values = bundle.model_dump()
    values.update(
        request=bundle.request.model_copy(update={"sources": [bundle.request.sources[0]]}),
        status="complete",
        source_outcomes=[bundle.source_outcomes[0]],
        queries=[q for q in bundle.queries if q.source_type == "github"],
        raw_responses=[r for r in bundle.raw_responses if r.source_type == "github"],
        records=[r for r in bundle.records if r.source_type == "github"],
        events=[e for e in bundle.events if e.source_type == "github"],
        materials=[m for m in bundle.materials if m.record_id in ids],
        discoveries=[d for d in bundle.discoveries if d.record_id.startswith("github:pull:")],
        failures=[],
    )
    return CollectionBundle.model_validate(values)


def validate_recovery_parent(parent, *, day=None):
    """CPU-only validation, including original GitHub normalization and selection.

    Historical parse failures are preserved as recorded failures. A fixed parser
    is not asked to reproduce its predecessor's bug or to label it successful.
    """
    root = Path(parent).resolve()
    bundle, manifest, manifest_raw = _read_files(root)
    if bundle.schema_version != "1.1" or bundle.status != "partial":
        raise ValueError("Recovery requires a partial 1.1 collection")
    if [s.source_type for s in bundle.request.sources] != ["github", "arxiv"]:
        raise ValueError("Recovery supports GitHub followed by announcement arXiv only")
    github, arxiv = bundle.request.sources
    outcomes = {o.source_type: o for o in bundle.source_outcomes}
    if outcomes.get("arxiv") and outcomes["arxiv"].status == "partial":
        _validate_metadata_parent(root, bundle, day=day)
        return bundle, manifest, manifest_raw
    if (
        [o.source_type for o in bundle.source_outcomes] != ["github", "arxiv"]
        or outcomes["github"].status != "complete"
        or github.discovery_scope != "merged"
        or github.candidate_policy != "selected-v1"
        or github.selected_records is None
        or arxiv.date_basis != "announcement"
        or outcomes["arxiv"].status != "failed"
        or outcomes["arxiv"].completed_scopes != 0
        or any(f.source_type != "arxiv" for f in bundle.failures)
        or any(r.source_type != "github" for r in bundle.records)
        or any(e.source_type != "github" for e in bundle.events)
        or any(not d.record_id.startswith("github:pull:") for d in bundle.discoveries)
    ):
        raise ValueError("Recovery requires complete selected GitHub and no arXiv success")
    report_date = report_day(bundle.request.window)
    if day is not None and report_date != day:
        raise ValueError("Recovery collection belongs to a different report day")
    planned = [
        query_for(arxiv, bundle.request.window, "list", category=c, day=report_date.isoformat())
        for c in arxiv.categories
    ]
    queries = [q for q in bundle.queries if q.source_type == "arxiv"]
    if len(queries) != len(planned) or outcomes["arxiv"].planned_scopes != len(planned):
        raise ValueError("Recovery only supports failed category-list scopes")
    failures = {f.scope: f for f in bundle.failures}
    if len(failures) != len(queries) or set(failures) != {q.query_id for q in queries}:
        raise ValueError("Every announcement category must have one recorded failure")
    for query, expected in zip(queries, planned, strict=True):
        if query.model_copy(update={"status": "pending"}) != expected or query.status != "partial":
            raise ValueError("Recovery refuses accepted pages or partly successful arXiv scopes")
        attempts = [r for r in bundle.raw_responses if r.query_id == query.query_id]
        if (
            not attempts
            or [r.retry_index for r in attempts] != list(range(len(attempts)))
            or any(
                r.source_type != "arxiv"
                or r.page_offset != 0
                or r.body_format != "binary"
                or str(r.url) != request_url(query, 0)
                for r in attempts
            )
            or failures[query.query_id].response_id != attempts[-1].response_id
        ):
            raise ValueError("Recovery failure lacks its exact category request attempts")
    if any(r.source_type == "arxiv" and r.query_id not in failures for r in bundle.raw_responses):
        raise ValueError("Recovery parent contains other arXiv attempts")
    if set(bundle.statistics) != set(STATISTICS):
        raise ValueError("Recovery requires the original complete statistics ledger")
    for name, (_, limit) in STATISTICS.items():
        value = bundle.statistics[name]
        if type(value) is not int or not 0 <= value <= getattr(bundle.request.budget, limit):
            raise ValueError("Invalid prior collection budget usage")
    if not (root / RECEIPT).exists() and (
        bundle.statistics["requests"] != sum(r.origin == "network" for r in bundle.raw_responses)
        or bundle.statistics["raw_bytes"] != sum(r.body_bytes for r in bundle.raw_responses)
    ):
        raise ValueError("Prior collection usage differs from archived observations")
    verify_reconstruction(_github_view(bundle), root, adapters={"github": replay_github})
    if (root / RECEIPT).exists():
        verify_recovery(root, bundle)
    return bundle, manifest, manifest_raw


def _metadata_targets(bundle):
    """Bind only original, unaccepted fixed-v1 metadata failures, never new hits."""
    failures = {f.scope: f for f in bundle.failures}
    if (
        not failures
        or len(failures) != len(bundle.failures)
        or any(
            f.source_type != "arxiv" or f.code != "invalid_arxiv_abs_metadata"
            for f in failures.values()
        )
    ):
        raise ValueError("Metadata reparse requires only original abstract-metadata failures")
    source = bundle.request.sources[1]
    records = {r.record_id for r in bundle.records}
    discoveries = {d.record_id: d for d in bundle.discoveries}
    targets = []
    for query in (q for q in bundle.queries if q.query_id in failures):
        spec = json.loads(query.expression)
        identifier = spec.get("identifier")
        expected = query_for(source, bundle.request.window, "metadata", identifier=identifier)
        attempts = [r for r in bundle.raw_responses if r.query_id == query.query_id]
        rid = "arxiv:" + identifier if isinstance(identifier, str) else ""
        if (
            spec.get("kind") != "metadata"
            or query.status != "partial"
            or query.model_copy(update={"status": "pending"}) != expected
            or not attempts
            or [r.retry_index for r in attempts] != list(range(len(attempts)))
            or any(
                r.source_type != "arxiv"
                or r.page_offset != 0
                or r.body_format != "binary"
                or str(r.url) != request_url(query, 0)
                for r in attempts
            )
            or attempts[-1].status_code != 200
            or attempts[-1].error is not None
            or failures[query.query_id].response_id != attempts[-1].response_id
            or rid in records
            or rid not in discoveries
            or discoveries[rid].resolution != "fetch_failed"
        ):
            raise ValueError("Metadata reparse lacks its exact failed fixed-v1 response")
        targets.append((query, failures[query.query_id], attempts[-1], rid))
    if len(targets) != len(failures) or len({rid for _, _, _, rid in targets}) != len(targets):
        raise ValueError("Metadata reparse target identities differ")
    return targets


def _metadata_source(bundle, root, *, historical=False):
    """Use the native announcement state machine with a read-only raw transport."""
    targets = {q.query_id: raw for q, _, raw, _ in _metadata_targets(bundle)}
    ledger = BudgetLedger(bundle.request.budget, clock=lambda: 0.0)
    for record in bundle.records:
        if record.source_type == "github":
            ledger.reserve_record(record.record_id)
    source = bundle.request.sources[1]
    session = SourceSession(
        source,
        bundle.request,
        root,
        ledger,
        bundle.started_at,
        len(source.categories),
        recorder=SimpleNamespace(
            responses=[r for r in bundle.raw_responses if r.source_type == "arxiv"]
        ),
    )

    class ArchivedMetadata(ReplayHTTP):
        def get(self, query, offset):
            body, raw = super().get(query, offset)
            if historical and query.query_id in targets:
                if raw != targets[query.query_id]:
                    raise ValueError("Historical metadata failure response differs")
                # Preserve the recorded old failure, not the predecessor's parser bug.
                raise CollectionError("invalid_arxiv_abs_metadata", raw.response_id)
            return body, raw

    transport = ArchivedMetadata(bundle, root)
    run_announcements(session, transport)
    if transport.used != set(transport.attempts):
        raise ValueError("Metadata reparse contains unplanned archived requests")
    return session


def _validate_metadata_parent(root, bundle, *, day=None):
    github, arxiv = bundle.request.sources
    if (
        (root / RECEIPT).exists()
        or [o.source_type for o in bundle.source_outcomes] != ["github", "arxiv"]
        or bundle.source_outcomes[0].status != "complete"
        or github.discovery_scope != "merged"
        or github.candidate_policy != "selected-v1"
        or github.selected_records is None
        or arxiv.date_basis != "announcement"
        or bundle.source_outcomes[1].completed_scopes <= 0
        or (day is not None and report_day(bundle.request.window) != day)
    ):
        raise ValueError(
            "Metadata reparse requires an original selected mixed-source partial archive"
        )
    _metadata_targets(bundle)
    if set(bundle.statistics) != set(STATISTICS) or any(
        type(bundle.statistics[name]) is not int
        or not 0 <= bundle.statistics[name] <= getattr(bundle.request.budget, limit)
        for name, (_, limit) in STATISTICS.items()
    ):
        raise ValueError("Metadata parent statistics are incomplete or invalid")
    if (
        bundle.statistics["requests"] != sum(r.origin == "network" for r in bundle.raw_responses)
        or bundle.statistics["raw_bytes"] != sum(r.body_bytes for r in bundle.raw_responses)
        or bundle.statistics["unique_records"] != len(bundle.records)
    ):
        raise ValueError("Metadata parent usage differs from archived observations")

    def historical_arxiv(saved, directory, context):
        session = _metadata_source(saved, directory, historical=True)
        if (
            session.queries != [q for q in saved.queries if q.source_type == "arxiv"]
            or session.failures != saved.failures
        ):
            raise ValueError("Historical metadata failures or query counters differ")
        return ReconstructedSource(
            records=session.records,
            events=session.events,
            materials=session.materials,
            discoveries=session.discoveries,
            outcome=session.outcome(),
            reserved=len(session.records),
        )

    verify_reconstruction(
        bundle, root, adapters={"github": replay_github, "arxiv": historical_arxiv}
    )
    _metadata_projection(bundle, root)


def _metadata_projection(bundle, root):
    """CPU-only candidate: only original failed metadata may become new admissions."""
    targets = _metadata_targets(bundle)
    if bundle.statistics["unique_records"] + len(targets) > bundle.request.budget.max_records:
        raise ValueError("Metadata admissions exceed the original record budget")
    repaired_ids = {rid for _, _, _, rid in targets}
    query_ids = {q.query_id for q, _, _, _ in targets}
    session = _metadata_source(bundle, root)
    if session.failures or session.completed_scopes != session.planned_scopes:
        raise ValueError("Archived metadata still fails current native parsing")
    for field, key in (
        ("records", "record_id"),
        ("events", "event_id"),
        ("materials", "material_id"),
    ):
        old = {getattr(x, key): x for x in getattr(bundle, field)}
        new = {getattr(x, key): x for x in getattr(session, field)}
        if any(
            new.get(k) != value
            for k, value in old.items()
            if getattr(value, "source_type", "arxiv") == "arxiv"
            and (field != "materials" or value.record_id.startswith("arxiv:"))
        ):
            raise ValueError("Metadata reparse changed an accepted source object")
        added = [x for k, x in new.items() if k not in old]
        if len(added) != len(targets) or {x.record_id for x in added} != repaired_ids:
            raise ValueError("Metadata reparse added an unselected record, event or material")
    original_queries = {q.query_id: q for q in bundle.queries if q.source_type == "arxiv"}
    if len(session.queries) != len(original_queries):
        raise ValueError("Metadata reparse changed the discovery plan")
    target_raw = {q.query_id: raw for q, _, raw, _ in targets}
    for query in session.queries:
        old = original_queries.get(query.query_id)
        expected = (
            old.model_copy(
                update={
                    "status": "complete",
                    "pages": 1,
                    "fetched": 1,
                    "total_count": 1,
                    "response_ids": [target_raw[query.query_id].response_id],
                }
            )
            if query.query_id in query_ids
            else old
        )
        if query != expected:
            raise ValueError("Metadata reparse changed a successful query or failed-query identity")
    original_discoveries = {
        d.record_id: d for d in bundle.discoveries if d.record_id.startswith("arxiv:")
    }
    if len(session.discoveries) != len(original_discoveries) or any(
        d
        != (
            original_discoveries[d.record_id].model_copy(
                update={"resolution": "supported_events_found"}
            )
            if d.record_id in repaired_ids
            else original_discoveries[d.record_id]
        )
        for d in session.discoveries
    ):
        raise ValueError("Metadata reparse changed discovery membership or scope")
    expected_outcome = bundle.source_outcomes[1].model_copy(
        update={
            "status": "complete",
            "completed_scopes": bundle.source_outcomes[1].planned_scopes,
            "useful_records": bundle.source_outcomes[1].useful_records + len(targets),
            "pages": bundle.source_outcomes[1].pages + len(targets),
        }
    )
    if session.outcome() != expected_outcome:
        raise ValueError("Metadata reparse changed source observations or coverage")
    ledger = BudgetLedger(bundle.request.budget, clock=lambda: 0.0)
    for name, (counter, _) in STATISTICS.items():
        ledger.counts[counter] = bundle.statistics[name]
    ledger.identities.update(r.record_id for r in bundle.records)
    for rid in sorted(repaired_ids):
        ledger.reserve_record(rid)
    values = {"status": "complete", "failures": [], "statistics": ledger.snapshot()}
    gh_ids = {r.record_id for r in bundle.records if r.source_type == "github"}
    for field in ("records", "events", "materials", "queries", "discoveries"):
        old = [
            x
            for x in getattr(bundle, field)
            if (
                x.record_id in gh_ids
                if field == "materials"
                else x.record_id.startswith("github:pull:")
                if field == "discoveries"
                else x.source_type == "github"
            )
        ]
        values[field] = [*old, *getattr(session, field)]
    values["source_outcomes"] = [bundle.source_outcomes[0], session.outcome()]
    return values


def _retained(bundle):
    github_ids = {r.record_id for r in bundle.records if r.source_type == "github"}
    return {
        key: [x.model_dump(mode="json") for x in getattr(bundle, key) if x.source_type == "github"]
        for key in ("records", "events", "queries", "raw_responses")
    } | {
        "materials": [
            m.model_dump(mode="json") for m in bundle.materials if m.record_id in github_ids
        ],
        "discoveries": [
            d.model_dump(mode="json")
            for d in bundle.discoveries
            if d.record_id.startswith("github:pull:")
        ],
        "outcome": bundle.source_outcomes[0].model_dump(mode="json"),
    }


def _validated_listings(bundle, root):
    for query in (q for q in bundle.queries if q.source_type == "arxiv"):
        raw = [r for r in bundle.raw_responses if r.query_id == query.query_id][-1]
        if raw.status_code != 200 or raw.error:
            continue
        body = read_blob(root, raw)
        spec = json.loads(query.expression)
        try:
            parse_daily_list(body, report_day(bundle.request.window), 1, category=spec["category"])
        except (ValueError, UnicodeError):
            continue
        yield raw, body, request_url(query, 0)


def verify_recovery(root, bundle):
    """Verify the optional immutable recovery edge during ordinary archive replay."""
    root = Path(root)
    receipt = json.loads((root / RECEIPT).read_bytes())
    if receipt.get("schema_version") == METADATA_PROTOCOL:
        return _verify_metadata_recovery(root, bundle, receipt)
    if receipt.get("schema_version") != PROTOCOL or receipt.get("parent_directory") != PARENT:
        raise ValueError("Unsupported collection recovery receipt")
    parent, _, manifest_raw = validate_recovery_parent(root / PARENT)
    if (
        receipt.get("parent_manifest_sha256") != _sha(manifest_raw)
        or bundle.request != parent.request
        or _retained(bundle) != _retained(parent)
        or receipt.get("prior_statistics") != parent.statistics
        or receipt.get("cumulative_statistics") != bundle.statistics
    ):
        raise ValueError("Collection recovery changed parent source/selection/provenance")
    # The retained view's materials/discoveries are GitHub-only in the parent;
    # child arXiv additions are checked separately by the normal native replay.
    attempt = receipt.get("attempt_statistics", {})
    if set(attempt) != set(STATISTICS):
        raise ValueError("Collection recovery attempt ledger is incomplete")
    for name, (_, limit) in STATISTICS.items():
        value = attempt[name]
        if (
            type(value) is not int
            or value < 0
            or parent.statistics[name] + value != bundle.statistics[name]
            or bundle.statistics[name] > getattr(bundle.request.budget, limit)
        ):
            raise ValueError("Collection recovery erased or grew its original budget")
    if attempt["requests"] != next(
        o.requests for o in bundle.source_outcomes if o.source_type == "arxiv"
    ):
        raise ValueError("Collection recovery request ledger differs from new attempts")
    listings = list(_validated_listings(parent, root / PARENT))
    promoted = [
        {"response_id": raw.response_id, "url": url, "body_sha256": raw.body_sha256}
        for raw, _, url in listings
    ]
    if receipt.get("validated_parent_listings") != promoted:
        raise ValueError("Collection recovery listing cache proof differs")
    for original, _, _ in listings:
        observed = [
            r
            for r in bundle.raw_responses
            if r.query_id == original.query_id and r.page_offset == 0
        ]
        if observed:
            if len(observed) != 1 or observed[0].origin != "cache":
                raise ValueError("A preserved announcement listing must stay a cache observation")
        elif bundle.status == "complete" or not any(f.code in STOP for f in bundle.failures):
            raise ValueError(
                "Collection recovery did not consume its preserved announcement listing"
            )
    for raw in bundle.raw_responses:
        if raw.source_type != "arxiv" or raw.origin != "cache":
            continue
        originals = [old for old, _, url in listings if str(raw.url) == url]
        if len(originals) != 1 or (
            raw.query_id != originals[0].query_id
            or raw.page_offset != 0
            or raw.body_bytes != originals[0].body_bytes
            or raw.body_sha256 != originals[0].body_sha256
            or raw.captured_at != originals[0].captured_at
            or raw.reused_at is None
        ):
            raise ValueError("Collection recovery changed a cached listing observation")
    new_raws = [r for r in bundle.raw_responses if r.source_type == "arxiv"]
    if attempt["raw_bytes"] != sum(r.body_bytes for r in new_raws):
        raise ValueError("Recovery received-byte ledger differs from archived observations")
    if attempt["query_splits"] != 0:
        raise ValueError("Announcement recovery cannot consume GitHub query splits")
    return receipt


def _metadata_receipt(bundle, manifest_raw, projection):
    return {
        "schema_version": METADATA_PROTOCOL,
        "mode": "reparse_frozen_http200_metadata",
        "parent_directory": PARENT,
        "parent_manifest_sha256": _sha(manifest_raw),
        "parser": {
            "module": "sage_vllm_daily.collectors.arxiv_abs",
            "html_parser_version": 2,
            "source_sha256": _sha(Path(arxiv_abs.__file__).read_bytes()),
        },
        "targets": [
            {
                "query_id": query.query_id,
                "record_id": rid,
                "response_id": raw.response_id,
                "url": str(raw.url),
                "body_sha256": raw.body_sha256,
                "body_bytes": raw.body_bytes,
                "captured_at": raw.captured_at.isoformat(),
            }
            for query, _, raw, rid in _metadata_targets(bundle)
        ],
        "historical_failures": [f.model_dump(mode="json") for f in bundle.failures],
        "prior_statistics": bundle.statistics,
        "attempt_statistics": {
            name: projection["statistics"][name] - bundle.statistics[name] for name in STATISTICS
        },
        "cumulative_statistics": projection["statistics"],
        "new_http_requests": 0,
        "new_discoveries": 0,
        "new_screening_requests": 0,
    }


def _verify_metadata_recovery(root, bundle, receipt):
    parent_root = root / PARENT
    parent, _, manifest_raw = validate_recovery_parent(parent_root)
    projection = _metadata_projection(parent, parent_root)
    expected = _metadata_receipt(parent, manifest_raw, projection)
    parser = receipt.get("parser", {})
    if not isinstance(parser, dict):
        raise ValueError("Archived metadata parser provenance is invalid")
    # A sealed historical implementation hash is provenance, not an allowance to
    # bypass today's independent source replay after another parser upgrade.
    digest = parser.get("source_sha256")
    if (
        set(receipt) != set(expected)
        or any(receipt[key] != value for key, value in expected.items() if key != "parser")
        or set(parser) != set(expected["parser"])
        or parser.get("module") != expected["parser"]["module"]
        or type(parser.get("html_parser_version")) is not int
        or parser.get("html_parser_version") != 2
        or not isinstance(digest, str)
        or len(digest) != 64
        or any(c not in "0123456789abcdef" for c in digest)
        or any(
            type(receipt.get(key)) is not int
            for key in ("new_http_requests", "new_discoveries", "new_screening_requests")
        )
        or any(
            not isinstance(receipt.get(key), dict)
            or set(receipt[key]) != set(STATISTICS)
            or any(type(value) is not int for value in receipt[key].values())
            for key in ("prior_statistics", "attempt_statistics", "cumulative_statistics")
        )
        or bundle.request != parent.request
        or bundle.authentication_mode != parent.authentication_mode
        or bundle.coverage_limitations != parent.coverage_limitations
        or bundle.raw_responses != parent.raw_responses
        or bundle.started_at < parent.finished_at
        or any(getattr(bundle, key) != value for key, value in projection.items())
        or (root / "raw/index.jsonl").read_bytes() != (parent_root / "raw/index.jsonl").read_bytes()
    ):
        raise ValueError("Archived metadata reparse changed its frozen source, scope or usage")
    return receipt


def _recover_metadata(parent, output_root, bundle, manifest, manifest_raw, *, now):
    output_root = Path(output_root).resolve()
    if output_root.is_relative_to(parent):
        raise ValueError("Metadata recovery output must be separate from its immutable parent")

    def collect(request, staging):
        if request != bundle.request:
            raise ValueError("Metadata recovery changed its original request")
        preserved = staging / PARENT
        preserved.mkdir()
        for name in ["manifest.json", *manifest["files"]]:
            target = preserved / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(parent / name, target)
        original, _, copied_manifest = validate_recovery_parent(preserved)
        if copied_manifest != manifest_raw or original != bundle:
            raise ValueError("Metadata recovery parent changed while preserving it")
        (staging / "raw").mkdir()
        shutil.copyfile(preserved / "raw/index.jsonl", staging / "raw/index.jsonl")
        for raw in original.raw_responses:
            write_blob(staging, raw, read_blob(preserved, raw))
        projection = _metadata_projection(original, preserved)
        values = original.model_dump()
        values.update(projection, run_id=uuid4().hex[:12], started_at=now(), finished_at=now())
        recovered = CollectionBundle.model_validate(values)
        (staging / RECEIPT).write_text(
            json.dumps(_metadata_receipt(original, manifest_raw, projection), indent=2) + "\n",
            encoding="utf-8",
        )
        return recovered

    destination = run_collection(bundle.request, output_root, collector=collect)
    from sage_vllm_daily.retrieval.storage import replay_collection

    replay_collection(destination)
    return destination


def recover_collection(
    parent, output_root, *, day=None, arxiv_adapter=None, client=None, now=None, sleep=None
):
    """Use the original collection graph; only the failed arXiv adapter runs live."""
    parent = Path(parent).resolve()
    bundle, manifest, manifest_raw = validate_recovery_parent(parent, day=day)
    now, sleep = now or utcnow, sleep or time.sleep
    if bundle.source_outcomes[1].status == "partial":
        if arxiv_adapter is not None or client is not None:
            raise ValueError("Frozen metadata reparse does not accept live source adapters")
        return _recover_metadata(parent, output_root, bundle, manifest, manifest_raw, now=now)

    def collect(request, staging):
        if request != bundle.request:
            raise ValueError("Recovery request changed before collection")
        preserved = staging / PARENT
        preserved.mkdir()
        for name in ["manifest.json", *manifest["files"]]:
            original = parent / name
            target = preserved / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, target)
        if (preserved / "manifest.json").read_bytes() != manifest_raw:
            raise ValueError("Recovery parent changed while copying")
        validate_recovery_parent(preserved, day=day)
        # The former parser can reject valid complete HTTP 200 bytes. Promote
        # only pages the current exact-date parser independently accepts, using
        # the existing cache and retaining their original capture timestamps.
        cache_dir = staging / "recovery-cache/arxiv"
        cache = ArxivCache(cache_dir, ttl_seconds=-1, now=now)
        promoted = []
        for raw, body, url in _validated_listings(bundle, preserved):
            cache.store(cache.key(url), url, body, raw.headers, raw.captured_at)
            promoted.append(
                {"response_id": raw.response_id, "url": url, "body_sha256": raw.body_sha256}
            )
        (staging / "raw").mkdir(exist_ok=True)
        lines = (parent / "raw/index.jsonl").read_bytes().splitlines(keepends=True)
        (staging / "raw/index.jsonl").write_bytes(
            b"".join(
                line
                for line in lines
                if RawResponse.model_validate_json(line).source_type == "github"
            )
        )
        for raw in bundle.raw_responses:
            if raw.source_type == "github" and raw.body_sha256:
                write_blob(staging, raw, read_blob(parent, raw))
        ledger = BudgetLedger(request.budget)
        for name, (counter, _) in STATISTICS.items():
            ledger.counts[counter] = bundle.statistics[name]
        ledger.identities.update(r.record_id for r in bundle.records)

        def retained_github(session):
            view = _github_view(bundle)
            for name in (
                "queries",
                "records",
                "events",
                "materials",
                "discoveries",
                "raw_responses",
            ):
                setattr(session, name, list(getattr(view, name)))
            original = bundle.source_outcomes[0]
            session.planned_scopes = original.planned_scopes
            session.completed_scopes = original.completed_scopes
            session.authentication_mode = bundle.authentication_mode
            session.coverage_limitations = list(bundle.coverage_limitations)

        recovered = collect_sources(
            request,
            staging,
            adapters={
                "github": retained_github,
                "arxiv": arxiv_adapter
                or make_arxiv_adapter(
                    client=client,
                    cache_dir=cache_dir,
                    cache_ttl_seconds=-1,
                    now=now,
                    sleep=sleep,
                ),
            },
            ledger=ledger,
            now=now,
        )
        receipt = {
            "schema_version": PROTOCOL,
            "parent_directory": PARENT,
            "parent_manifest_sha256": _sha(manifest_raw),
            "validated_parent_listings": promoted,
            "prior_statistics": bundle.statistics,
            "attempt_statistics": {
                key: recovered.statistics[key] - bundle.statistics[key] for key in STATISTICS
            },
            "cumulative_statistics": recovered.statistics,
        }
        (staging / RECEIPT).write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        return recovered

    destination = run_collection(bundle.request, Path(output_root), collector=collect)
    from sage_vllm_daily.retrieval.storage import replay_collection

    replay_collection(destination)
    return destination
