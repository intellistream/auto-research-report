"""Recover an entirely failed announcement source without rerunning PR selection.

The supported boundary is deliberately narrow: a verified complete GitHub source
and an announcement source whose category lists all failed before any page or
record was accepted. Sources with partial arXiv success require another contract.
"""

import hashlib
import json
import shutil
import time
from pathlib import Path

from sage_vllm_daily.collectors.arxiv_daily_list import parse_daily_list
from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
from sage_vllm_daily.retrieval.arxiv_announcements import STOP, query_for, report_day, request_url
from sage_vllm_daily.retrieval.arxiv_http import ArxivCache, utcnow
from sage_vllm_daily.retrieval.budget import BudgetLedger
from sage_vllm_daily.retrieval.candidate_ledger import build as build_ledger
from sage_vllm_daily.retrieval.candidate_ledger import read_ledger
from sage_vllm_daily.retrieval.contracts import CollectionBundle, RawResponse
from sage_vllm_daily.retrieval.dispatch import collect_sources
from sage_vllm_daily.retrieval.pipeline import run_collection
from sage_vllm_daily.retrieval.raw_store import read_blob, write_blob
from sage_vllm_daily.retrieval.replay_dispatch import verify_reconstruction
from sage_vllm_daily.retrieval.replay_github import replay_github

RECEIPT = "collection-recovery.json"
PARENT = "recovery-parent"
PROTOCOL = "failed-announcement-source-recovery/1"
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
    values = bundle.model_dump()
    values.update(
        request=bundle.request.model_copy(update={"sources": [bundle.request.sources[0]]}),
        status="complete",
        source_outcomes=[bundle.source_outcomes[0]],
        queries=[q for q in bundle.queries if q.source_type == "github"],
        raw_responses=[r for r in bundle.raw_responses if r.source_type == "github"],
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


def recover_collection(
    parent, output_root, *, day=None, arxiv_adapter=None, client=None, now=None, sleep=None
):
    """Use the original collection graph; only the failed arXiv adapter runs live."""
    parent = Path(parent).resolve()
    bundle, manifest, manifest_raw = validate_recovery_parent(parent, day=day)
    now, sleep = now or utcnow, sleep or time.sleep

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
