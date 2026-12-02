"""Typed projection from a verified collection into initial-analysis events."""

from sage_vllm_daily.retrieval.contracts import ArxivMetadata, CollectionBundle
from sage_vllm_daily.retrieval.storage import snapshot_v1
from sage_vllm_daily.schemas import PaperEvent, Snapshot

_GITHUB_ONLY_NOTE = (
    "Only GitHub records are exported; arXiv papers are not represented as RawEvent."
)


def project_events(bundle: CollectionBundle, *, include_merged_activity: bool = False) -> Snapshot:
    """Keep the v1 GitHub projection and add version-aware paper events.

    A partial mixed-source collection is not complete merely because GitHub merge
    discovery finished: an arXiv failure must not be reported as an empty paper day.
    """
    github = snapshot_v1(bundle, include_merged_activity=include_merged_activity)
    records = {record.record_id: record for record in bundle.records}
    papers = []
    for source_event in bundle.events:
        if source_event.source_type != "arxiv" or source_event.date_membership != "in_window":
            continue
        if source_event.event_type not in {"first_submission", "version_update", "publication"}:
            continue
        if source_event.occurred_at is None:
            raise ValueError("arXiv event has no occurrence time")
        record = records.get(source_event.record_id)
        if record is None or not isinstance(record.metadata, ArxivMetadata):
            raise ValueError("arXiv event points at a missing or non-paper record")
        metadata = record.metadata
        if not record.content.strip():
            raise ValueError("arXiv paper has no archived abstract")
        suffix = metadata.version or ""
        papers.append(
            PaperEvent(
                event_id=source_event.event_id,
                arxiv_id=metadata.identifier,
                version=metadata.version,
                title=record.title,
                url=f"https://arxiv.org/abs/{metadata.identifier}{suffix}",
                event_type=source_event.event_type,
                occurred_at=source_event.occurred_at,
                observed_at=record.observed_at,
                abstract=record.content,
                provenance="arxiv",
                date_note=source_event.date_note
                if source_event.event_type == "publication"
                else None,
            )
        )
    arxiv_requested = any(source.source_type == "arxiv" for source in bundle.request.sources)
    return Snapshot(
        collection_complete=bundle.status == "complete" or bundle.complete_merge_discovery,
        collection_notes=[
            *(note for note in github.collection_notes if note != _GITHUB_ONLY_NOTE),
            *(
                [
                    "Typed analysis projection retains versioned arXiv papers and their "
                    "archived abstracts."
                ]
                if arxiv_requested
                else []
            ),
        ],
        events=[*github.events, *papers],
    )
