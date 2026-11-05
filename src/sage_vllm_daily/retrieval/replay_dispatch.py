"""Verify all bytes first, then require independent per-source reconstruction.

This module deliberately has no live HTTP imports or fallback. The registry
must contain both source implementations before it is bound to public CLI.

The record budget is charged by the run, not by a single source, so adapters are
told how many records earlier sources already consumed. Their own admissions are
reported back and carried forward in request order.
"""

from dataclasses import dataclass
from pathlib import Path

from sage_vllm_daily.retrieval.contracts import CollectionBundle, SourceOutcome
from sage_vllm_daily.retrieval.raw_store import read_blob


@dataclass
class ReplayContext:
    reserved_before: int = 0


@dataclass
class ReconstructedSource:
    records: list
    events: list
    materials: list
    discoveries: list
    outcome: SourceOutcome
    # Unique records this source actually reserved, for the next source's budget.
    reserved: int = 0


def verify_reconstruction(bundle, root: Path, *, adapters):
    # Even failed HTTP bodies and truncated bodies must pass digest/size checks.
    for raw in bundle.raw_responses:
        read_blob(root, raw)
    records_by_id = {r.record_id: r for r in bundle.records}
    reserved = 0
    for source in bundle.request.sources:
        kind = source.source_type
        if kind not in adapters:
            raise ValueError(f"Replay adapter missing: {kind}")
        rebuilt = adapters[kind](bundle, root, ReplayContext(reserved_before=reserved))
        if rebuilt.outcome.source_type != kind:
            raise ValueError("Replay adapter returned a different source")
        for field_name, key in (
            ("records", "record_id"),
            ("events", "event_id"),
            ("materials", "material_id"),
            ("discoveries", "record_id"),
        ):
            if field_name == "discoveries":
                # Failed discoveries can legitimately refer to a missing record.
                query_sources = {q.query_id: q.source_type for q in bundle.queries}
                saved = [
                    d
                    for d in bundle.discoveries
                    if (
                        d.query_ids and all(query_sources[q] == kind for q in d.query_ids)
                    ) or (
                        # Preserved GitHub observations may no longer occur in the
                        # current query tree. The GitHub adapter independently
                        # verifies their archived search bytes and query bounds.
                        not d.query_ids
                        and kind == "github"
                        and d.record_id.startswith("github:pull:")
                    )
                ]
            elif field_name == "materials":
                saved = [
                    m for m in bundle.materials if records_by_id[m.record_id].source_type == kind
                ]
            else:
                saved = [x for x in getattr(bundle, field_name) if x.source_type == kind]
            actual = getattr(rebuilt, field_name)
            if len({getattr(x, key) for x in actual}) != len(actual):
                raise ValueError(f"Replay produced duplicate {field_name}")
            if sorted(actual, key=lambda x: getattr(x, key)) != sorted(
                saved, key=lambda x: getattr(x, key)
            ):
                raise ValueError(f"Normalization replay mismatch: {kind}/{field_name}")
        declared = [o for o in bundle.source_outcomes if o.source_type == kind]
        if bundle.schema_version == "1.1" and declared != [rebuilt.outcome]:
            raise ValueError(f"Coverage replay mismatch: {kind}")
        if rebuilt.reserved < 0:
            raise ValueError("Replay adapter reported a negative reservation")
        reserved += rebuilt.reserved
    # Re-run graph/status invariants; model_copy(update=...) alone does not validate.
    return CollectionBundle.model_validate(bundle.model_dump())
