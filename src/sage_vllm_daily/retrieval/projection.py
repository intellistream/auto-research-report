"""Typed projection: which events a verified collection contributes to one day.

`snapshot_v1` stays the GitHub-only compatibility export that old consumers and
existing archives depend on. This module adds the papers that export drops, without
changing what those consumers read.
"""

from sage_vllm_daily.retrieval.contracts import ArxivMetadata, CollectionBundle
from sage_vllm_daily.retrieval.storage import (
    CURRENT_TEXT_NOTE,
    LOSSY_EXPORT_NOTE,
    snapshot_v1,
)
from sage_vllm_daily.schemas import PaperEvent, Snapshot

# `map_paper` only emits first_submission today. A version observed as v2 is still a
# first submission of that version; calling it a version_update would invent an event
# nobody archived.
PAPER_EVENT_TYPES = ("first_submission", "version_update")


def project_events(bundle: CollectionBundle) -> Snapshot:
    """GitHub events keep the v1 projection; papers become first-class `PaperEvent`s."""
    github = snapshot_v1(bundle)
    records = {record.record_id: record for record in bundle.records}
    papers = []
    for event in bundle.events:
        if event.source_type != "arxiv" or event.date_membership != "in_window":
            continue
        if event.event_type not in PAPER_EVENT_TYPES:
            continue
        record = records[event.record_id]
        metadata = record.metadata
        if not isinstance(metadata, ArxivMetadata):
            raise ValueError(f"arXiv event {event.event_id} points at a non-paper record")
        if event.occurred_at is None:
            raise ValueError(f"arXiv event {event.event_id} has no occurrence time")
        if not record.content.strip():
            # The collector rejects an empty Atom summary, so this only happens on a
            # damaged archive. Fail loudly instead of projecting a paper with no text.
            raise ValueError(f"Paper {metadata.identifier} has no archived abstract text")
        papers.append(
            PaperEvent(
                event_id=event.event_id,
                arxiv_id=metadata.identifier,
                version=metadata.version,
                title=record.title,
                url=_paper_url(metadata),
                event_type=event.event_type,
                occurred_at=event.occurred_at,
                observed_at=record.observed_at,
                abstract=record.content,
                provenance="arxiv",
            )
        )
    return Snapshot(
        collection_complete=bundle.status == "complete",
        collection_notes=[
            *bundle.coverage_limitations,
            LOSSY_EXPORT_NOTE,
            "GitHub events carry no code version; a paper carries the arXiv version it was observed at.",
            CURRENT_TEXT_NOTE,
        ],
        events=[*github.events, *papers],
    )


def _paper_url(metadata: ArxivMetadata) -> str:
    """The archived Atom id when it names the version, else the canonical abs URL.

    A pinned version must be visible in the URL: `https://arxiv.org/abs/X` always shows
    the latest version, so using it for a v2 observation would be a quiet mismatch.
    """
    if metadata.atom_id is not None:
        return str(metadata.atom_id)
    suffix = metadata.version or ""
    return f"https://arxiv.org/abs/{metadata.identifier}{suffix}"
