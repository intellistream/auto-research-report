"""Private, offline adapter for explicitly selected archived PR materials.

The caller retains the bundle: item_id points back to its Material and raw
response. This prototype is not a stage handoff or a network retrieval API.
"""

import hashlib
from pathlib import Path

from sage_vllm_daily.contracts.stages import EvidenceAttachment
from sage_vllm_daily.retrieval.storage import replay_collection
from sage_vllm_daily.schemas import EvidenceItem

# Only these material kinds carry text that initial analysis may quote.
EVIDENCE_KINDS = ("pr_body", "issue_comment", "review_comment")


def _eligible_event_record(bundle, event_id, as_of):
    if bundle.status != "complete":
        raise ValueError("Incomplete collection cannot enter initial analysis")
    events = [event for event in bundle.events if event.event_id == event_id]
    if len(events) != 1 or events[0].source_type != "github":
        raise ValueError("Expected one GitHub event in the collection")
    event = events[0]
    if event.date_membership != "in_window" or event.occurred_at > as_of:
        raise ValueError("Event is not eligible at the cutoff")
    records = [record for record in bundle.records if record.record_id == event.record_id]
    if len(records) != 1:
        raise ValueError("Event record is missing or duplicated")
    return event, records[0]


def _material_problem(material, record, as_of):
    """Return why a material cannot be initial evidence, or None when it can.

    Selection and validation share this predicate, so SearchEvents can never pick
    a material that the adapter would later reject.
    """
    if material.record_id != record.record_id:
        return "Material belongs to a different record"
    if material.kind not in EVIDENCE_KINDS:
        return "Unsupported initial evidence type"
    if not material.content.strip():
        return "Empty material cannot be evidence"
    if material.created_at is None or material.updated_at is None:
        return "Material timestamps are insufficient for cutoff"
    if max(material.created_at, material.updated_at) > as_of:
        return "Material cannot be attributed to the cutoff"
    if material.captured_at < as_of:
        return "Material was captured before the cutoff"
    return None


def select_material_ids(bundle, event_id, *, as_of):
    """Deterministically choose the eligible materials of one event's record."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    _, record = _eligible_event_record(bundle, event_id, as_of)
    by_id = {material.material_id: material for material in bundle.materials}
    eligible = [
        by_id[material_id]
        for material_id in record.material_ids
        if material_id in by_id and _material_problem(by_id[material_id], record, as_of) is None
    ]
    eligible.sort(key=lambda m: (m.kind != "pr_body", m.created_at, m.material_id))
    # One source location is one piece of evidence: the same comment can be mapped
    # as both an issue_comment and a review_comment, and re-picking it would only
    # duplicate the text under a second identity.
    selected, seen_urls = [], set()
    for material in eligible:
        url = str(material.url)
        if url in seen_urls:
            continue
        seen_urls.add(url)
        selected.append(material.material_id)
    return selected


def initial_evidence(bundle, event_id, material_ids, *, as_of, max_chars):
    """Map selected same-record materials without inventing historical content."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    if type(max_chars) is not int or max_chars < 1:
        raise ValueError("max_chars must be positive")
    event, record = _eligible_event_record(bundle, event_id, as_of)
    if len(set(material_ids)) != len(material_ids):
        raise ValueError("Duplicate material ID")
    by_id = {material.material_id: material for material in bundle.materials}
    items, locators = [], set()
    for material_id in material_ids:
        material = by_id.get(material_id)
        if material is None or material_id not in record.material_ids:
            raise ValueError("Material is not attached to the event record")
        problem = _material_problem(material, record, as_of)
        if problem is not None:
            raise ValueError(problem)
        locator = str(material.url)
        if locator in locators:
            raise ValueError("Duplicate evidence locator")
        locators.add(locator)
        items.append(
            EvidenceItem(
                item_id=material.material_id,
                source_type=material.kind,
                locator=locator,
                text=material.content,
                retrieved_at=material.captured_at,
                retrieved_round=0,
            )
        )
    if sum(len(item.text) for item in items) > max_chars:
        raise ValueError("Initial evidence exceeds character budget")
    return items


def initial_evidence_from_archive(archive, event_id, material_ids, *, as_of, max_chars):
    """Verify the archive before selection and retain it for provenance lookup."""
    bundle = replay_collection(Path(archive))
    if bundle.schema_version != "1.1":
        raise ValueError("Initial evidence requires a 1.1 archive with strict replay")
    evidence = initial_evidence(bundle, event_id, material_ids, as_of=as_of, max_chars=max_chars)
    return bundle, evidence


def evidence_attachments(bundle, selections, *, as_of, max_chars, max_total_chars):
    """Build PreparedInput-ready attachments for an explicit batch selection.

    Each attachment keeps the material, record and response identity, so the
    handoff never has to copy the collection or re-derive provenance later.
    """
    if type(max_total_chars) is not int or max_total_chars < 1:
        raise ValueError("max_total_chars must be positive")
    by_id = {material.material_id: material for material in bundle.materials}
    attachments, seen = [], set()
    total = 0
    for event_id, material_ids in selections.items():
        items = initial_evidence(bundle, event_id, material_ids, as_of=as_of, max_chars=max_chars)
        total += sum(len(item.text) for item in items)
        if total > max_total_chars:
            raise ValueError("Initial evidence exceeds total character budget")
        for item in items:
            key = (event_id, item.locator)
            if key in seen:
                raise ValueError("Duplicate evidence locator")
            seen.add(key)
            material = by_id[item.item_id]
            attachments.append(
                EvidenceAttachment(
                    event_id=event_id,
                    record_id=material.record_id,
                    material_id=material.material_id,
                    response_id=material.response_id,
                    sha256=hashlib.sha256(item.text.encode("utf-8")).hexdigest(),
                    item=item,
                )
            )
    return attachments


def initial_evidence_batch_from_archive(archive, selections, *, as_of, max_chars, max_total_chars):
    """Replay once and map each selected event; fail the batch on any gap."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    if type(max_chars) is not int or max_chars < 1:
        raise ValueError("max_chars must be positive")
    if type(max_total_chars) is not int or max_total_chars < 1:
        raise ValueError("max_total_chars must be positive")
    bundle = replay_collection(Path(archive))
    if bundle.schema_version != "1.1":
        raise ValueError("Initial evidence requires a 1.1 archive with strict replay")
    if bundle.status != "complete":
        raise ValueError("Incomplete collection cannot enter initial analysis")
    selected = {}
    total = 0
    for event_id, material_ids in selections.items():
        items = initial_evidence(bundle, event_id, material_ids, as_of=as_of, max_chars=max_chars)
        total += sum(len(item.text) for item in items)
        if total > max_total_chars:
            raise ValueError("Initial evidence exceeds total character budget")
        selected[event_id] = items
    return bundle, selected
