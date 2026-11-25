"""Private, offline adapter for explicitly selected archived PR materials.

The caller retains the bundle: item_id points back to its Material and raw
response. This prototype is not a stage handoff or a network retrieval API.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urldefrag

from sage_vllm_daily.contracts.stages import (
    EvidenceAttachment,
    EvidenceGap,
    ExcludedMaterial,
    OmittedMaterial,
    SourceExcerpt,
)
from sage_vllm_daily.retrieval.storage import replay_collection
from sage_vllm_daily.schemas import EvidenceItem, PullRequestSubject

# Only these material kinds carry text that initial analysis may quote. The
# collection currently archives a paper's abstract, not its PDF or full text.
EVIDENCE_KINDS = ("pr_body", "issue_comment", "review_comment", "paper_abstract")
EVIDENCE_SOURCE_TYPES = {
    "pr_body": "pr_body",
    "issue_comment": "issue_comment",
    "review_comment": "review_comment",
    "paper_abstract": "arxiv_abstract",
    "code_diff": "diff",
}

# A prefix shorter than this is noise, not evidence: drop the material instead.
MIN_PREFIX_CHARS = 200
_HEADING = re.compile(r"(?m)^(#{1,6})[ \t]+(\S[^\r\n]*)")
_FENCE = re.compile(r"(?m)^[ \t]*(\x60{3,}|~{3,})[^\r\n]*\r?\n[\s\S]*?(?:^[ \t]*\1[ \t]*\r?$|\Z)")
_TABLE = re.compile(
    r"(?m)^\|[^\r\n]+\|\r?\n\|(?:[ \t]*:?-{3,}:?[ \t]*\|)+[ \t]*\r?\n"
    r"(?:\|[^\r\n]+\|[ \t]*(?:\r?\n|$))+"
)
_BENCHMARK = re.compile(
    r"benchmarks?|performance|measured results|throughput|latency|实验结果|性能|基准", re.I
)
_PERFORMANCE = re.compile(r"throughput|latency|tok/s|req/s|\b(?:ttft|tpot)\b|吞吐|时延", re.I)


def initial_body_view(text, limit):
    """Keep an opening prefix plus one complete, later performance table with context."""
    if len(text) <= limit or limit < 2 * MIN_PREFIX_CHARS:
        return min(len(text), limit), ()
    markdown = _FENCE.sub(lambda m: re.sub(r"[^\r\n]", " ", m.group()), text)
    headings = list(_HEADING.finditer(markdown))
    for table in _TABLE.finditer(markdown, pos=limit):
        if not re.search(r"\d", table.group()):
            continue
        parents = []
        for heading in headings:
            if heading.start() > table.start():
                break
            while parents and len(parents[-1][1]) >= len(heading[1]):
                parents.pop()
            parents.append(heading)
        section = next((h for h in parents if _BENCHMARK.search(h[2])), None)
        if section is None or section.start() < limit:
            continue
        current = parents[-1]
        end = table.end()
        if not _PERFORMANCE.search(markdown[current.start() : end]):
            continue
        allowance = limit // 2
        if end - section.start() <= allowance:
            spans = ((section.start(), end),)
        elif section != current and section[2] != current[2]:
            context_end = headings[headings.index(section) + 1].start()
            spans = ((section.start(), context_end), (current.start(), end))
        else:
            continue
        size = sum(hi - lo for lo, hi in spans)
        if size <= allowance:
            return limit - size, spans
    return limit, ()


def _eligible_event(bundle, event_id, as_of):
    """Resolve one selected event that may enter initial analysis at the cutoff."""
    if bundle.status != "complete" and not bundle.complete_merge_discovery:
        raise ValueError("Incomplete collection cannot enter initial analysis")
    events = [event for event in bundle.events if event.event_id == event_id]
    if len(events) != 1:
        raise ValueError(
            "Expected exactly one GitHub event or arXiv paper event in the collection for this ID"
        )
    event = events[0]
    if event.date_membership != "in_window" or event.occurred_at > as_of:
        raise ValueError("Event is not eligible at the cutoff")
    return event


def _eligible_event_record(bundle, event_id, as_of):
    event = _eligible_event(bundle, event_id, as_of)
    records = [record for record in bundle.records if record.record_id == event.record_id]
    if len(records) != 1:
        raise ValueError("Event record is missing or duplicated")
    return event, records[0]


def _diff_head(material):
    """The head commit a code_diff was observed at, or None when unreadable."""
    try:
        payload = json.loads(material.content)
    except ValueError:
        return None
    return payload.get("head_sha") if isinstance(payload, dict) else None


def diff_payload(material):
    """Return a validated archived diff payload, or None when it is unreadable."""
    try:
        payload = json.loads(material.content)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if not isinstance(payload.get("base_sha"), str) or not isinstance(payload.get("head_sha"), str):
        return None
    if not isinstance(payload.get("files"), list):
        return None
    return payload


def _diff_problem(material, by_id, as_of):
    """A diff is timed by its head commit, and only while that commit is archived.

    The file list itself carries no time; taking the head commit's date is the only
    honest source. A commit pushed after the cutoff means the diff describes a later
    state, so it is refused rather than attributed to the reporting day.
    """
    head = _diff_head(material)
    if not head:
        return "Diff content does not name its head commit"
    if material.object_id != f"files:{head}":
        return "Diff material identity does not match its head commit"
    if by_id is None:
        return "Diff admissibility requires the archived materials"
    for other in by_id.values():
        if (
            other.record_id != material.record_id
            or other.kind != "commit"
            or other.object_id != f"commit:{head}"
        ):
            continue
        if other.created_at is None:
            return "Diff head commit has no recorded date"
        if other.created_at > as_of:
            return "Diff head commit is later than the cutoff"
        return None
    return "Diff head commit is not archived at or before the cutoff"


def latest_admissible_diff(bundle, record, as_of):
    """Choose the newest archived diff version that is attributable to the cutoff."""
    by_id = {material.material_id: material for material in bundle.materials}
    commits = {
        material.object_id.removeprefix("commit:"): material
        for material in bundle.materials
        if material.record_id == record.record_id and material.kind == "commit"
    }
    candidates = []
    for material_id in record.material_ids:
        material = by_id.get(material_id)
        if material is None or material.kind != "code_diff":
            continue
        payload = diff_payload(material)
        if (
            payload is None
            or payload.get("patch_scope") != "github_files_api_fragments_may_be_truncated"
            or _diff_problem(material, by_id, as_of) is not None
        ):
            continue
        commit = commits.get(payload["head_sha"])
        if commit is None or commit.created_at is None:
            continue
        candidates.append((commit.created_at, payload["head_sha"], material.material_id, material))
    return max(candidates, default=(None, None, None, None))[-1]


def _material_problem(material, record, as_of, by_id=None):
    """Return why a material cannot be initial evidence, or None when it can.

    Selection and validation share this predicate, so SearchEvents can never pick
    a material that the adapter would later reject.
    """
    if material.record_id != record.record_id:
        return "Material belongs to a different record"
    if material.kind == "code_diff":
        return _diff_problem(material, by_id, as_of)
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


def _split_materials(record, by_id, as_of):
    """Split one record's materials into ranked eligible ones and explained rejects."""
    eligible, excluded = [], []
    for material_id in record.material_ids:
        material = by_id.get(material_id)
        if material is None:
            excluded.append((material_id, "Material is not archived in the collection"))
            continue
        problem = _material_problem(material, record, as_of, by_id)
        if problem is not None:
            excluded.append((material_id, problem))
            continue
        eligible.append(material)
    # Keep the proposal and inline review before general discussion: a long early
    # summary must not consume the entire budget before implementation objections.
    # The legacy planner keeps file lists last. The PR planner promotes its selected patch.
    eligible.sort(key=_sort_key)
    return eligible, excluded


def _sort_key(material):
    kind = material.kind
    # Some legacy archives map a conversation comment into both comment kinds.
    # Do not promote that duplicate merely because it was called a review.
    if kind == "review_comment" and "#issuecomment-" in str(material.url):
        kind = "issue_comment"
    group = {
        "pr_body": 0,
        "paper_abstract": 0,
        "review_comment": 1,
        "issue_comment": 2,
        "code_diff": 3,
    }[kind]
    stamp = material.created_at.timestamp() if material.created_at else 0.0
    return (group, stamp, material.material_id)


def _dedupe_by_locator(materials):
    """One source location is one piece of evidence.

    The same comment can be mapped as both an issue_comment and a review_comment;
    re-picking it would only duplicate the text under a second identity.
    """
    selected, seen_urls = [], set()
    for material in materials:
        url = str(material.url)
        if url in seen_urls:
            continue
        seen_urls.add(url)
        selected.append(material)
    return selected


@dataclass(frozen=True)
class EvidencePlan:
    """What the batch will attach, how much of it, and what it lost."""

    selections: dict[str, list[str]]
    limits: dict[str, int]
    excerpts: dict[str, tuple[tuple[int, int], ...]]
    gaps: list[EvidenceGap]
    omitted: list[OmittedMaterial]


def _budget_materials(chosen, room, limits, excerpts):
    selected, dropped, used = [], [], 0
    for material in chosen:
        material_id = material.material_id
        remaining = room - used
        # A material stays identical across events once its view is selected.
        if material_id in limits:
            size = limits[material_id] + sum(hi - lo for lo, hi in excerpts.get(material_id, ()))
        else:
            size = len(material.content)
            if size > remaining >= MIN_PREFIX_CHARS:
                prefix, spans = (
                    initial_body_view(material.content, remaining)
                    if material.kind == "pr_body"
                    else (remaining, ())
                )
                size = prefix + sum(hi - lo for lo, hi in spans)
                limits[material_id] = prefix
                if spans:
                    excerpts[material_id] = spans
        if size > remaining:
            dropped.append((material_id, "Character budget could not fit the selected view"))
            continue
        limits.setdefault(material_id, len(material.content))
        selected.append(material_id)
        used += size
    return selected, dropped, used


def plan_evidence(bundle, event_ids, *, as_of, max_chars, max_total_chars):
    """Choose initial evidence for a whole batch and record what each event lost.

    Materials are taken whole while they fit; only the last one that does not fit is
    kept as a prefix, so a long PR body stays useful instead of disappearing. A
    prefix shorter than `MIN_PREFIX_CHARS` is dropped rather than attached as a stub.
    Neither a missing nor an oversized corpus fails the run: one empty PR body must
    not block a day of events.
    """
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    for name, value in (("max_chars", max_chars), ("max_total_chars", max_total_chars)):
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} must be positive")
    by_id = {material.material_id: material for material in bundle.materials}
    selections: dict[str, list[str]] = {}
    limits: dict[str, int] = {}
    excerpts: dict[str, tuple[tuple[int, int], ...]] = {}
    gaps: list[EvidenceGap] = []
    omitted: list[OmittedMaterial] = []
    total = 0
    for event_id in event_ids:
        event = _eligible_event(bundle, event_id, as_of)
        records = [record for record in bundle.records if record.record_id == event.record_id]
        if len(records) != 1:
            gaps.append(
                EvidenceGap(
                    event_id=event_id,
                    record_id=event.record_id,
                    reason="record_missing",
                    cause="Event record is missing or duplicated in the collection",
                )
            )
            continue
        record = records[0]
        if not record.material_ids:
            gaps.append(
                EvidenceGap(
                    event_id=event_id,
                    record_id=record.record_id,
                    reason="no_materials",
                    cause="Record has no archived material",
                )
            )
            continue
        eligible, excluded = _split_materials(record, by_id, as_of)
        if not eligible:
            gaps.append(
                EvidenceGap(
                    event_id=event_id,
                    record_id=record.record_id,
                    reason="material_excluded",
                    cause="No archived material is admissible as initial evidence",
                    excluded=[
                        ExcludedMaterial(material_id=material_id, cause=cause)
                        for material_id, cause in excluded
                    ],
                )
            )
            continue
        chosen = _dedupe_by_locator(eligible)
        selected, dropped, used = _budget_materials(
            chosen, min(max_chars, max_total_chars - total), limits, excerpts
        )
        total += used
        if not selected:
            gaps.append(
                EvidenceGap(
                    event_id=event_id,
                    record_id=record.record_id,
                    reason="char_budget",
                    cause="Character budget left no usable evidence for this event",
                    excluded=[
                        ExcludedMaterial(material_id=material_id, cause=cause)
                        for material_id, cause in dropped
                    ],
                )
            )
            continue
        selections[event_id] = selected
        # The event has evidence, so the loss is partial: say exactly what it missed
        # instead of leaving "some evidence" to be read as "complete evidence".
        for material_id, cause in [*excluded, *dropped]:
            omitted.append(OmittedMaterial(event_id=event_id, material_id=material_id, cause=cause))
    return EvidencePlan(
        selections=selections, limits=limits, excerpts=excerpts, gaps=gaps, omitted=omitted
    )


def _subject_record(bundle, subject, as_of):
    """Validate a subject as an exact grouping of eligible collection events."""
    paper = not isinstance(subject, PullRequestSubject)
    record_id = f"arxiv:{subject.arxiv_id}" if paper else subject.subject_id
    expected_source = "arxiv" if paper else "github"
    records = [record for record in bundle.records if record.record_id == record_id]
    if len(records) != 1 or records[0].source_type != expected_source:
        return None
    by_event = {event.event_id: event for event in bundle.events}
    for activity in subject.activity_events:
        event = by_event.get(activity.event_id)
        if (
            event is None
            or event.source_type != expected_source
            or event.record_id != record_id
            or event.date_membership != "in_window"
            or event.occurred_at > as_of
        ):
            raise ValueError("Analysis subject contains an ineligible source event")
    return records[0]


def plan_subject_evidence(bundle, subjects, *, as_of, max_chars, max_total_chars):
    """Choose one evidence set per source subject and selected source version."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    for name, value in (("max_chars", max_chars), ("max_total_chars", max_total_chars)):
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} must be positive")
    by_id = {material.material_id: material for material in bundle.materials}
    selections, limits, excerpts, gaps, omitted = {}, {}, {}, [], []
    total = 0
    for subject in subjects:
        record = _subject_record(bundle, subject, as_of)
        if record is None:
            gaps.append(
                EvidenceGap(
                    event_id=subject.subject_id,
                    record_id=subject.subject_id,
                    reason="record_missing",
                    cause="Analysis record is missing or duplicated in the collection",
                )
            )
            continue
        if not record.material_ids:
            gaps.append(
                EvidenceGap(
                    event_id=subject.subject_id,
                    record_id=record.record_id,
                    reason="no_materials",
                    cause="Record has no archived material",
                )
            )
            continue
        eligible, excluded = _split_materials(record, by_id, as_of)
        selected_diff = (
            subject.version.patch.material_id
            if isinstance(subject, PullRequestSubject) and subject.version.patch
            else None
        )
        filtered = []
        for material in eligible:
            if not isinstance(subject, PullRequestSubject):
                filtered.append(material)
            elif material.kind != "code_diff" or material.material_id == selected_diff:
                filtered.append(material)
            else:
                cause = (
                    "Legacy file summary has no versioned patch evidence"
                    if (diff_payload(material) or {}).get("patch_scope") is None
                    else "Diff belongs to a code version other than the selected PR head"
                )
                excluded.append((material.material_id, cause))
        if not filtered:
            gaps.append(
                EvidenceGap(
                    event_id=subject.subject_id,
                    record_id=record.record_id,
                    reason="material_excluded",
                    cause="No archived material is admissible as initial evidence",
                    excluded=[
                        ExcludedMaterial(material_id=material_id, cause=cause)
                        for material_id, cause in excluded
                    ],
                )
            )
            continue
        # Preserve the body and inline reviews first, but keep general discussion
        # from exhausting the remaining budget before the selected code patch.
        if isinstance(subject, PullRequestSubject):
            filtered.sort(key=lambda material: (0, 1, 3, 2)[_sort_key(material)[0]])
        else:
            filtered.sort(key=_sort_key)
        chosen = _dedupe_by_locator(filtered)
        selected, dropped, used = _budget_materials(
            chosen, min(max_chars, max_total_chars - total), limits, excerpts
        )
        total += used
        if not selected:
            gaps.append(
                EvidenceGap(
                    event_id=subject.subject_id,
                    record_id=record.record_id,
                    reason="char_budget",
                    cause="Character budget left no usable evidence for this subject",
                    excluded=[
                        ExcludedMaterial(material_id=material_id, cause=cause)
                        for material_id, cause in dropped
                    ],
                )
            )
            continue
        selections[subject.subject_id] = selected
        for material_id, cause in [*excluded, *dropped]:
            omitted.append(
                OmittedMaterial(event_id=subject.subject_id, material_id=material_id, cause=cause)
            )
    return EvidencePlan(
        selections=selections, limits=limits, excerpts=excerpts, gaps=gaps, omitted=omitted
    )


def _items_for(bundle, event_id, material_ids, *, as_of, limits=None):
    """Map selected same-record materials; `limits` caps a material's retained prefix."""
    event, record = _eligible_event_record(bundle, event_id, as_of)
    if len(set(material_ids)) != len(material_ids):
        raise ValueError("Duplicate material ID")
    by_id = {material.material_id: material for material in bundle.materials}
    items, locators = [], set()
    for material_id in material_ids:
        material = by_id.get(material_id)
        if material is None or material_id not in record.material_ids:
            raise ValueError("Material is not attached to the event record")
        problem = _material_problem(material, record, as_of, by_id)
        if problem is not None:
            raise ValueError(problem)
        locator = str(material.url)
        if locator in locators:
            raise ValueError("Duplicate evidence locator")
        locators.add(locator)
        text = material.content
        limit = (limits or {}).get(material_id)
        if limit is not None and limit < len(text):
            text = text[:limit]
        items.append(
            EvidenceItem(
                item_id=material.material_id,
                # Public evidence names differ from collection material names.
                source_type=EVIDENCE_SOURCE_TYPES[material.kind],
                locator=locator,
                text=text,
                retrieved_at=material.captured_at,
                retrieved_round=0,
                # The item is what later rounds compare against, so the prefix flag
                # belongs on it; the attachment mirrors it.
                truncated=limit is not None and limit < len(material.content),
            )
        )
    return items


def initial_evidence(bundle, event_id, material_ids, *, as_of, max_chars):
    """Map selected same-record materials without inventing historical content."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    if type(max_chars) is not int or max_chars < 1:
        raise ValueError("max_chars must be positive")
    items = _items_for(bundle, event_id, material_ids, as_of=as_of)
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


def evidence_attachments(
    bundle,
    selections,
    *,
    as_of,
    max_chars,
    max_total_chars,
    limits=None,
    excerpts=None,
    source_events=None,
):
    """Build PreparedInput-ready attachments for an explicit batch selection.

    Each attachment keeps the material, record and response identity, so the
    handoff never has to copy the collection or re-derive provenance later. A
    material listed in `limits` is attached as its retained prefix and flagged.
    """
    if type(max_total_chars) is not int or max_total_chars < 1:
        raise ValueError("max_total_chars must be positive")
    by_id = {material.material_id: material for material in bundle.materials}
    attachments, seen = [], set()
    total = 0
    for event_id, material_ids in selections.items():
        source_id = source_events[event_id] if source_events is not None else event_id
        items = _items_for(bundle, source_id, material_ids, as_of=as_of, limits=limits)
        size = sum(
            len(item.text) + sum(hi - lo for lo, hi in (excerpts or {}).get(item.item_id, ()))
            for item in items
        )
        if size > max_chars:
            raise ValueError("Initial evidence exceeds character budget")
        total += size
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
                    truncated=item.truncated,
                )
            )
            for lo, hi in (excerpts or {}).get(item.item_id, ()):
                if not len(item.text) <= lo < hi <= len(material.content):
                    raise ValueError("Evidence excerpt must be a disjoint range after the prefix")
                text = material.content[lo:hi]
                excerpt_id = f"{material.material_id}:chars:{lo}-{hi}"
                heading = text.splitlines()[0].lstrip("# ")
                locator = urldefrag(item.locator)[0] + "#:~:text=" + quote(heading, safe="")
                if (event_id, locator) in seen:
                    raise ValueError("Duplicate excerpt locator")
                seen.add((event_id, locator))
                attachments.append(
                    EvidenceAttachment(
                        event_id=event_id,
                        record_id=material.record_id,
                        material_id=excerpt_id,
                        response_id=material.response_id,
                        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                        item=item.model_copy(
                            update={
                                "item_id": excerpt_id,
                                "locator": locator,
                                "text": text,
                                "truncated": False,
                            }
                        ),
                        source_excerpt=SourceExcerpt(
                            material_id=material.material_id, start=lo, end=hi
                        ),
                    )
                )
    return attachments


def subject_evidence_attachments(
    bundle, subjects, selections, *, as_of, max_chars, max_total_chars, limits=None, excerpts=None
):
    """Build one attachment set per source subject while preserving material identity."""
    by_subject = {subject.subject_id: subject for subject in subjects}
    by_id = {material.material_id: material for material in bundle.materials}
    source_events = {}
    for subject_id, material_ids in selections.items():
        subject = by_subject.get(subject_id)
        if subject is None:
            raise ValueError("Evidence selection belongs to an unknown analysis subject")
        selected_diff = (
            subject.version.patch.material_id
            if isinstance(subject, PullRequestSubject) and subject.version.patch
            else None
        )
        for material_id in material_ids:
            material = by_id.get(material_id)
            if (
                material is not None
                and isinstance(subject, PullRequestSubject)
                and material.kind == "code_diff"
                and material_id != selected_diff
            ):
                raise ValueError("Evidence diff does not match the selected PR version")
        source_events[subject_id] = subject.activity_events[0].event_id
    return evidence_attachments(
        bundle,
        selections,
        as_of=as_of,
        max_chars=max_chars,
        max_total_chars=max_total_chars,
        limits=limits,
        excerpts=excerpts,
        source_events=source_events,
    )


def initial_evidence_batch_from_archive(archive, selections, *, as_of, max_chars, max_total_chars):
    """Replay once and map each selected event; fail the batch on any gap.

    This is the strict policy: a caller that must have complete evidence gets an
    error instead of a partial result. `SearchEvents` uses the lenient
    `plan_evidence` + `evidence_attachments` pair, where the same losses become
    `EvidenceGap`/`OmittedMaterial` so one empty PR body cannot block a day of
    reports. Both exist on purpose: they encode different policies, not two copies
    of one.
    """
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
