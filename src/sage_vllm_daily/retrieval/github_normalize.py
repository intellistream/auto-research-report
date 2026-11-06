"""Pure normalization from archived GitHub responses (also used by replay)."""

import json
from datetime import datetime, timezone
from pathlib import Path

from pydantic import ValidationError

from sage_vllm_daily.retrieval.contracts import (
    CollectionBundle,
    Discovery,
    Failure,
    GitHubMetadata,
    Material,
    SourceEvent,
    SourceRecord,
)
from sage_vllm_daily.retrieval.relevance import gate_decision


def timestamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Timezone required")
    return result.astimezone(timezone.utc)


def proven_merges(window, payloads):
    """Split archived PR details into in-window merges and unusable merge timestamps.

    Returns ``(proven, unusable)`` keyed by ``(repository, number)``. A candidate that
    is in neither set either has no detail at all or a detail naming another pull
    request; the caller decides whether that is a fetch failure or a shape failure.
    """
    proven, unusable = set(), set()
    for key, payload in payloads.items():
        if not isinstance(payload, dict) or payload.get("number") != key[1]:
            continue
        try:
            if merged_in_window(payload, window):
                proven.add(key)
        except ValueError:
            unusable.add(key)
    return proven, unusable


def merged_in_window(payload, window):
    """Validate actual PR detail; absent or malformed merge time is a failure."""
    value = payload.get("merged_at") if isinstance(payload, dict) else None
    try:
        merged = timestamp(value)
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Missing or invalid merged_at") from None
    return window.contains(merged)


def read_body(root: Path, raw):
    if not raw.body_sha256:
        return None
    return json.loads((root / "raw/sha256" / f"{raw.body_sha256}.json").read_bytes())


def scan_candidates(bundle, root: Path):
    """One pass over the archived search pages.

    Returns the queries that found each candidate and the item itself, so the gate and
    the normalizer read the same bytes instead of walking every page twice.
    """
    raws = {r.response_id: r for r in bundle.raw_responses}
    queries_by_key, items_by_key = {}, {}
    for query in bundle.queries:
        for rid in query.response_ids:
            payload = read_body(root, raws[rid])
            if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
                continue
            for item in payload["items"]:
                if not isinstance(item, dict):
                    continue
                number = item.get("number")
                if not isinstance(number, int) or number < 1:
                    continue
                key = (query.repository, number)
                queries_by_key.setdefault(key, set()).add(query.query_id)
                items_by_key.setdefault(key, item)
    return queries_by_key, items_by_key


def skipped_from(request, items):
    """Candidates the performance profile declines to fetch, decided from the same bytes.

    Returns key -> reason terms, so the archive records *why* a candidate was skipped
    instead of only that it was.
    """
    decisions = {key: gate_decision(request, item) for key, item in items.items()}
    return {key: reasons for key, reasons in decisions.items() if reasons}


def normalize(bundle: CollectionBundle, root: Path):
    import httpx

    candidates, items = scan_candidates(bundle, root)
    by_path = {}
    for raw in bundle.raw_responses:
        if raw.status_code == 200 and raw.error is None and raw.body_sha256:
            by_path.setdefault(httpx.URL(str(raw.url)).path, []).append(raw)
    source = next(source for source in bundle.request.sources if source.source_type == "github")
    merged_window = source.discovery_mode == "merged_window"

    def detail_of(repository, number):
        raws = by_path.get(f"/repos/{repository}/pulls/{number}", [])
        return raws[-1] if raws else None

    # Eligibility is decided once, from archived bytes, and the same two sets drive the
    # per-candidate branches below. Replay recomputes them identically.
    proven, unusable = set(), set()
    if merged_window:
        payloads = {key: read_body(root, detail_of(*key)) for key in items if detail_of(*key)}
        proven, unusable = proven_merges(bundle.request.window, payloads)
        skipped = skipped_from(bundle.request, {key: items[key] for key in proven})
    else:
        skipped = skipped_from(bundle.request, items)
    records, materials, events, discoveries, failures = [], [], [], [], []
    versioned_patches = any(
        source.source_type == "github" and source.versioned_patch_evidence
        for source in bundle.request.sources
    )
    for (repository, number), queries in sorted(candidates.items()):
        record_id = f"github:pull:{repository}:{number}"
        path = f"/repos/{repository}/pulls/{number}"
        detail_raws = by_path.get(path, [])
        if not detail_raws:
            discoveries.append(
                Discovery(
                    record_id=record_id,
                    query_ids=sorted(queries),
                    resolution=(
                        "skipped_by_profile" if (repository, number) in skipped else "fetch_failed"
                    ),
                    reasons=list(skipped.get((repository, number), ())),
                )
            )
            continue
        if merged_window:
            key = (repository, number)
            if key in unusable:
                failures.append(
                    Failure(
                        source_type="github",
                        scope=record_id,
                        code="invalid_merged_at",
                        message="invalid merged at",
                        response_id=detail_raws[-1].response_id,
                    )
                )
                discoveries.append(
                    Discovery(
                        record_id=record_id, query_ids=sorted(queries), resolution="fetch_failed"
                    )
                )
                continue
            if key not in proven:
                # The search said "merged in this window"; the detail says otherwise, or
                # names another pull request (reported below by the shape check). Neither
                # is a record, and neither may be counted as a successful empty result.
                continue
            if key in skipped:
                discoveries.append(
                    Discovery(
                        record_id=record_id,
                        query_ids=sorted(queries),
                        resolution="skipped_by_profile",
                        reasons=list(skipped[key]),
                    )
                )
                continue
            if any(
                f.code == "record_budget" and f.response_id == detail_raws[-1].response_id
                for f in bundle.failures
            ):
                discoveries.append(
                    Discovery(
                        record_id=record_id, query_ids=sorted(queries), resolution="fetch_failed"
                    )
                )
                continue
        try:
            record, item_materials, item_events = normalize_pr(
                bundle.request.window,
                root,
                repository,
                number,
                detail_raws[-1],
                by_path,
                versioned_patches=versioned_patches,
            )
        except (ValueError, TypeError, KeyError, AttributeError, ValidationError):
            failures.append(
                Failure(
                    source_type="github",
                    scope=record_id,
                    code="invalid_source_shape",
                    message="Source fields could not be normalized",
                    response_id=detail_raws[-1].response_id,
                )
            )
            discoveries.append(
                Discovery(record_id=record_id, query_ids=sorted(queries), resolution="fetch_failed")
            )
            continue
        records.append(record)
        materials.extend(item_materials)
        events.extend(item_events)
        discoveries.append(
            Discovery(
                record_id=record_id,
                query_ids=sorted(queries),
                resolution=(
                    "supported_events_found"
                    if any(e.date_membership == "in_window" for e in item_events)
                    else "no_supported_event_found"
                ),
            )
        )
    return (
        records,
        sorted(events, key=lambda e: e.event_id),
        sorted(materials, key=lambda m: m.material_id),
        discoveries,
        failures,
    )


def normalize_pr(window, root, repository, number, raw, by_path, *, versioned_patches=False):
    data = read_body(root, raw)
    if data["number"] != number:
        raise ValueError("PR identity mismatch")
    record_id = f"github:pull:{repository}:{number}"
    url = f"https://github.com/{repository}/pull/{number}"
    mats, evs, object_versions = {}, {}, {}

    def material(
        obj,
        response,
        pointer,
        kind,
        object_id,
        content,
        link=None,
        created=None,
        updated=None,
        versioned=False,
    ):
        m = Material.create(
            record_id=record_id,
            object_id=object_id,
            kind=kind,
            url=link or url,
            created_at=created,
            updated_at=updated,
            captured_at=response.captured_at,
            content=content,
            response_id=response.response_id,
            locator=pointer,
            temporality="versioned_record" if versioned else "captured_state_only",
        )
        version_key = (object_id, updated or created)
        if version_key in object_versions and object_versions[version_key] != m.sha256:
            raise ValueError("Conflicting content for the same object version")
        object_versions[version_key] = m.sha256
        mats[m.material_id] = m
        return m

    def event(kind, value, basis, response, pointer, m, *, object_id=None, uncertain=False):
        if not value:
            return
        occurred = timestamp(value)
        if occurred > response.captured_at:
            raise ValueError("Event follows observation")
        if not window.contains(occurred):
            return
        # Lifecycle identity is independent of whether detail or timeline supplied it.
        identity = f"{record_id}:{kind}:{object_id or occurred.isoformat()}"
        if kind.endswith("_edited"):
            identity += ":" + occurred.isoformat()
        item = SourceEvent(
            event_id=identity,
            record_id=record_id,
            event_type=kind,
            occurred_at=occurred,
            date_membership="uncertain" if uncertain else "in_window",
            time_basis=basis,
            response_id=response.response_id,
            locator=pointer,
            material_ids=[m.material_id],
            date_note=(
                "Commit timestamp is not the PR push time; current history only."
                if uncertain
                else "Object timestamp is in the requested window; text is the captured version, not historical text."
            ),
        )
        previous = evs.get(identity)
        if previous and previous.occurred_at != item.occurred_at:
            raise ValueError("Conflicting event identity")
        evs.setdefault(identity, item)

    body = material(
        data,
        raw,
        "/body",
        "pr_body",
        "body",
        data.get("body") or "",
        created=data["created_at"],
        updated=data["updated_at"],
    )
    event("opened", data["created_at"], "created_at", raw, "/created_at", body)
    event("merged", data["merged_at"], "merged_at", raw, "/merged_at", body)
    if data["merged_at"] is None:
        event("closed", data["closed_at"], "closed_at", raw, "/closed_at", body)
    endpoints = [
        (f"/repos/{repository}/issues/{number}/comments", "issue_comment"),
        (f"/repos/{repository}/pulls/{number}/reviews", "review"),
        (f"/repos/{repository}/pulls/{number}/comments", "review_comment"),
        (f"/repos/{repository}/pulls/{number}/commits", "commit"),
        (f"/repos/{repository}/issues/{number}/timeline", "timeline"),
    ]
    for endpoint, kind in endpoints:
        seen_pages = set()
        for response in by_path.get(endpoint, []):
            if str(response.url) in seen_pages:
                continue
            seen_pages.add(str(response.url))
            items = read_body(root, response)
            if not isinstance(items, list):
                raise ValueError("Expected list response")
            for i, obj in enumerate(items):
                pointer = f"/{i}"
                if kind == "timeline":
                    event_type = obj.get("event")
                    if event_type not in ("closed", "reopened", "merged", "head_ref_force_pushed"):
                        continue
                    value = obj.get("created_at")
                    if not value or not window.contains(timestamp(value)):
                        continue
                    if (
                        event_type == "closed"
                        and data["merged_at"]
                        and timestamp(value) == timestamp(data["merged_at"])
                    ):
                        continue
                    m = material(
                        obj,
                        response,
                        pointer,
                        kind,
                        f"timeline:{obj['id']}",
                        json.dumps(obj, sort_keys=True),
                        created=value,
                    )
                    mapped = (
                        "code_revision" if event_type == "head_ref_force_pushed" else event_type
                    )
                    event(
                        mapped,
                        value,
                        "timeline.created_at",
                        response,
                        pointer + "/created_at",
                        m,
                        object_id=str(obj["id"]) if mapped == "code_revision" else None,
                    )
                elif kind == "commit":
                    commit = obj["commit"]
                    value = commit["committer"]["date"]
                    # Keep the archived commit even when it predates the report day:
                    # an opened/commented/merged PR may legitimately be analyzed at
                    # that head. Only an in-window commit becomes a dated activity.
                    if not versioned_patches and not window.contains(timestamp(value)):
                        continue
                    m = material(
                        obj,
                        response,
                        pointer + "/commit/message",
                        kind,
                        f"commit:{obj['sha']}",
                        commit["message"],
                        obj.get("html_url"),
                        created=value,
                        versioned=True,
                    )
                    event(
                        "code_revision",
                        value,
                        "commit.committer.date",
                        response,
                        pointer + "/commit/committer/date",
                        m,
                        object_id=obj["sha"],
                        uncertain=True,
                    )
                else:
                    field = "submitted_at" if kind == "review" else "created_at"
                    created, updated = obj.get(field), obj.get("updated_at")
                    if not created:  # Pending reviews have no submission event.
                        continue
                    in_created = window.contains(timestamp(created))
                    in_updated = (
                        updated and updated != created and window.contains(timestamp(updated))
                    )
                    if not (in_created or in_updated):
                        continue
                    m = material(
                        obj,
                        response,
                        pointer + "/body",
                        kind,
                        f"{kind}:{obj['id']}",
                        obj.get("body") or "",
                        obj.get("html_url"),
                        created=created,
                        updated=updated,
                    )
                    event(
                        kind,
                        created,
                        field,
                        response,
                        pointer + "/" + field,
                        m,
                        object_id=str(obj["id"]),
                    )
                    if kind != "review" and in_updated:
                        event(
                            kind + "_edited",
                            updated,
                            "updated_at",
                            response,
                            pointer + "/updated_at",
                            m,
                            object_id=str(obj["id"]),
                        )
    # The file list is content, not an event: it is versioned by the head commit it
    # was observed at, so the same PR can carry several diffs without overwriting.
    files_path = f"/repos/{repository}/pulls/{number}/files"
    pages = by_path.get(files_path, [])
    if pages:
        summary, named = [], set()
        for response in pages:
            for obj in read_body(root, response):
                name = obj.get("filename")
                if not name or name in named:
                    continue
                named.add(name)
                entry = {
                    key: obj.get(key) for key in ("filename", "status", "additions", "deletions")
                }
                if versioned_patches:
                    patch = obj.get("patch")
                    if isinstance(patch, str) and patch:
                        entry.update(patch_status="available_fragment", patch=patch)
                    elif patch == "":
                        entry.update(patch_status="empty_patch")
                    else:
                        entry.update(patch_status="binary_or_unavailable")
                summary.append(entry)
        material(
            None,
            pages[0],
            "/",
            "code_diff",
            f"files:{data['head']['sha']}",
            json.dumps(
                {
                    "base_sha": data["base"]["sha"],
                    "head_sha": data["head"]["sha"],
                    "files": sorted(summary, key=lambda entry: entry["filename"]),
                    **(
                        {"patch_scope": "github_files_api_fragments_may_be_truncated"}
                        if versioned_patches
                        else {}
                    ),
                },
                sort_keys=True,
            ),
            link=url + "/files",
            versioned=True,
        )

    metadata = GitHubMetadata(
        repository=repository,
        pr_number=number,
        node_id=data["node_id"],
        author=(data.get("user") or {}).get("login"),
        draft=data["draft"],
        status_observed="merged" if data["merged_at"] else data["state"],
        head_sha=data["head"]["sha"],
        base_sha=data["base"]["sha"],
        created_at=data["created_at"],
        updated_at=data["updated_at"],
        merged_at=data["merged_at"],
        closed_at=data["closed_at"],
        labels=[label["name"] for label in data["labels"]],
    )
    record = SourceRecord(
        record_id=record_id,
        source_type="github",
        canonical_url=data["html_url"],
        title=data["title"],
        content=data.get("body") or "",
        observed_at=raw.captured_at,
        material_ids=sorted(mats),
        metadata=metadata,
    )
    return record, list(mats.values()), list(evs.values())
