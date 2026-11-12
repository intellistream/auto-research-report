"""Identify a documented scope correction corroborated by the merged diff."""

import re

_CODE_NAME = r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+"
_IDENTIFIER = re.compile(rf"\b{_CODE_NAME}\b")
_REWORK = re.compile(
    r"(?im)^(?:rework|revise|adjust)[^\r\n]{1,100}\b(?:after|following)\s+(?:merging|rebasing|review)\b"
)
_REMOVED = re.compile(rf"(?im)^[ \t]*[-*][ \t]+(?:drop|remove|retire)[ \t]+`?({_CODE_NAME})\b")


def _added_names(text):
    lines = (
        line[1:]
        for line in text.splitlines()
        if line.startswith("+")
        and not line.startswith("+++")
        and not line[1:].lstrip().startswith(("#", "//", "/*", "*"))
    )
    return set(_IDENTIFIER.findall("\n".join(lines)))


def _corroborated_names(note, earlier_names, added_names):
    if not _REWORK.search(note):
        return set()
    removed = set(_REMOVED.findall(note)) & earlier_names
    if not removed or removed & added_names:
        return set()
    names = set(_IDENTIFIER.findall(note)) & added_names
    return names if len(names) >= 2 else set()


def archived_scope_correction(record, materials, head, body, patch_sections, cutoff):
    """Return the unique pre-merge correction for this exact merged record."""
    metadata = record.metadata
    merged_at = getattr(metadata, "merged_at", None)
    if (
        getattr(metadata, "status_observed", None) != "merged"
        or getattr(metadata, "head_sha", None) != head
        or merged_at is None
        or merged_at >= cutoff
    ):
        return None
    earlier_names = set(_IDENTIFIER.findall(body))
    added_names = set().union(*(_added_names(text) for _, text in patch_sections))
    matches = []
    for material_id in record.material_ids:
        material = materials.get(material_id)
        if (
            material is None
            or material.record_id != record.record_id
            or material.kind != "commit"
            or material.temporality != "versioned_record"
            or material.created_at is None
            or material.created_at > merged_at
            or len(material.content) > 2500
        ):
            continue
        if _corroborated_names(material.content, earlier_names, added_names):
            matches.append((material.material_id, material.content))
    return matches[0] if len(matches) == 1 else None


def merged_method_references(sources, catalog):
    """Bind current method references and the explanatory commit to exact passages."""
    notes = [(key, text) for key, text in sources.items() if ":commit:" in key]
    if len(notes) != 1:
        return (), ()
    note_id, note = notes[0]
    record_id = note_id.split(":commit:", 1)[0]
    earlier = set().union(
        *(
            _IDENTIFIER.findall(text)
            for key, text in sources.items()
            if key.startswith(record_id + ":body:")
        )
    )
    added = set().union(
        *(
            _added_names(text)
            for key, text in sources.items()
            if key.startswith(record_id + ":files:")
        )
    )
    names = _corroborated_names(note, earlier, added)
    if not names:
        return (), ()
    code = tuple(
        ref
        for ref, loc in catalog.items()
        if loc["source_id"].startswith(record_id + ":files:") and _added_names(loc["quote"]) & names
    )
    correction = tuple(ref for ref, loc in catalog.items() if loc["source_id"] == note_id)
    return code, correction


def retired_method_references(catalog, correction):
    """Find early descriptions that explicitly mention an interface the correction withdrew."""
    removed = {name for ref in correction for name in _REMOVED.findall(catalog[ref]["quote"])}
    return tuple(
        ref
        for ref, loc in catalog.items()
        if ":body:" in loc["source_id"] and removed.intersection(_IDENTIFIER.findall(loc["quote"]))
    )


def method_proof_issues(checks, sources, catalog):
    """Return fields whose citations cannot establish the actual merged method."""
    code, correction = merged_method_references(sources, catalog)
    if not code or not correction:
        return (), [], []
    runtime = [catalog[ref] for ref in code]
    allowed = [*runtime, *(catalog[ref] for ref in correction)]
    missing = []
    for key in ("title_zh", "optimization"):
        citations = checks[key]["citations"]
        if not any(ref in runtime for ref in citations) or any(
            ref not in allowed for ref in citations
        ):
            missing.append(key)
    obsolete = [catalog[ref] for ref in retired_method_references(catalog, correction)]
    return missing, allowed, obsolete
