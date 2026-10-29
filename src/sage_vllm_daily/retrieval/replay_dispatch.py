"""Verify all bytes first, then require independent per-source reconstruction.

This module deliberately has no live HTTP imports or fallback. The registry
must contain both source implementations before it is bound to public CLI.
"""

from dataclasses import dataclass
from pathlib import Path

from sage_vllm_daily.retrieval.contracts import CollectionBundle, SourceOutcome
from sage_vllm_daily.retrieval.raw_store import read_blob


@dataclass
class ReconstructedSource:
    records: list
    events: list
    materials: list
    discoveries: list
    outcome: SourceOutcome


def verify_reconstruction(bundle, root: Path, *, adapters):
    # Even failed HTTP bodies and truncated bodies must pass digest/size checks.
    for raw in bundle.raw_responses:
        read_blob(root, raw)
    records_by_id = {r.record_id: r for r in bundle.records}
    for source in bundle.request.sources:
        kind = source.source_type
        if kind not in adapters:
            raise ValueError(f"Replay adapter missing: {kind}")
        rebuilt = adapters[kind](bundle, root)
        if rebuilt.outcome.source_type != kind:
            raise ValueError("Replay adapter returned a different source")
        for field, key in (
            ("records", "record_id"),
            ("events", "event_id"),
            ("materials", "material_id"),
            ("discoveries", "record_id"),
        ):
            if field == "discoveries":
                # Failed discoveries can legitimately refer to a missing record.
                query_sources = {q.query_id: q.source_type for q in bundle.queries}
                saved = [
                    d
                    for d in bundle.discoveries
                    if d.query_ids and all(query_sources[q] == kind for q in d.query_ids)
                ]
            elif field == "materials":
                saved = [
                    m for m in bundle.materials if records_by_id[m.record_id].source_type == kind
                ]
            else:
                saved = [x for x in getattr(bundle, field) if x.source_type == kind]
            actual = getattr(rebuilt, field)
            if len({getattr(x, key) for x in actual}) != len(actual):
                raise ValueError(f"Replay produced duplicate {field}")
            if sorted(actual, key=lambda x: getattr(x, key)) != sorted(
                saved, key=lambda x: getattr(x, key)
            ):
                raise ValueError(f"Normalization replay mismatch: {kind}/{field}")
        declared = [o for o in bundle.source_outcomes if o.source_type == kind]
        if bundle.schema_version == "1.1" and declared != [rebuilt.outcome]:
            raise ValueError(f"Coverage replay mismatch: {kind}")
    # Re-run graph/status invariants; model_copy(update=...) alone does not validate.
    return CollectionBundle.model_validate(bundle.model_dump())
