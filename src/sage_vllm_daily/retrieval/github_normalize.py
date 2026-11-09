"""Pure normalization from archived GitHub responses (also used by replay)."""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from pydantic import ValidationError

from sage_vllm_daily.retrieval.contracts import (
    CollectionBundle,
    Discovery,
    Failure,
    GitHubMetadata,
    Material,
    QueryTrace,
    SourceEvent,
    SourceRecord,
)

# What a candidate's detail supports. Only ADMITTED becomes a record. OUTSIDE is a
# legitimate exclusion and is counted, never failed. The rest are failures, because the
# candidate's eligibility could not be established from the evidence that was paid for —
# and a candidate that cannot be verified must not disappear as if it had not existed.
ADMITTED = "admitted"
OUTSIDE = "outside_window"
IDENTITY_MISMATCH = "identity_mismatch"
IDENTITY_MISSING = "identity_missing"
INVALID_TIME = "invalid_merged_at"

VERDICT_CODES = {
    IDENTITY_MISMATCH: "detail_identity_mismatch",
    IDENTITY_MISSING: "detail_identity_missing",
    INVALID_TIME: "invalid_merged_at",
}

VERDICT_MESSAGES = {
    IDENTITY_MISMATCH: "detail names another pull request",
    IDENTITY_MISSING: "detail lacks the number field",
    INVALID_TIME: "invalid merged at: missing, malformed or timezone-free",
}


def timestamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Timezone required")
    return result.astimezone(timezone.utc)


def merged_in_window(payload, window):
    """Validate actual PR detail; absent or malformed merge time is a failure."""
    value = payload.get("merged_at") if isinstance(payload, dict) else None
    try:
        merged = timestamp(value)
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Missing or invalid merged_at") from None
    return window.contains(merged)


def detail_verdict(window, number, payload):
    """One archived detail response -> one verdict. Never raises.

    The caller turns a non-admitted verdict into a `Failure` carrying the response id,
    so the reason survives in the archive without the collector having to remember it.
    """
    if not isinstance(payload, dict) or "number" not in payload:
        return IDENTITY_MISSING
    if payload["number"] != number:
        return IDENTITY_MISMATCH
    try:
        inside = merged_in_window(payload, window)
    except ValueError:
        return INVALID_TIME
    return ADMITTED if inside else OUTSIDE


def read_body(root: Path, raw):
    if not raw.body_sha256:
        return None
    return json.loads((root / "raw/sha256" / f"{raw.body_sha256}.json").read_bytes())


def fan_out_observed(attempted_paths, repository, number):
    """True when any of the five fan-out endpoints was actually attempted.

    Every attempt, including HTTP failures, is archived. Checking only successful
    responses loses a reserved PR when all its list requests fail and a later PR
    exhausts the shared record budget.
    """
    return any(
        f"/repos/{repository}/{kind}/{number}/{end}" in attempted_paths
        for kind, end in (
            ("issues", "timeline"),
            ("issues", "comments"),
            ("pulls", "reviews"),
            ("pulls", "comments"),
            ("pulls", "commits"),
        )
    )


def merge_time(item):
    value = item.get("pull_request", {}).get("merged_at") or item.get("merged_at")
    if not isinstance(value, str):
        raise ValueError("Merged search item lacks merged_at")
    return timestamp(value)


class CandidateScan(NamedTuple):
    """The search page split by the announced merge time.

    `admitted` is what the collector will ask about; `excluded` is what the search page
    itself placed outside the window. Counting `excluded` is what stops a pre-selection
    from becoming a silent drop: the number reaches `coverage_limitations`.
    """

    admitted: dict
    excluded: set


def search_items(bundle: CollectionBundle, root: Path):
    """Every pull request an admitted search page mentions, with the query that found it."""
    raws = {r.response_id: r for r in bundle.raw_responses}
    source = next(s for s in bundle.request.sources if s.source_type == "github")
    merged_only = source.discovery_scope == "merged"
    for query in bundle.queries:
        if not isinstance(query, QueryTrace):
            continue
        if merged_only and (query.qualifier != "merged" or query.status != "complete"):
            continue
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
                yield query, item


def files_document(files, *, limit=400):
    """A stable text listing of changed files, for screening and for replay.

    Pure and order-independent (the rows are sorted), so the same archived pages always
    produce the same document — which is what lets replay re-check a citation that was made
    against it. ``limit`` exists so one enormous PR cannot blow the input budget; callers
    must treat the result as incomplete when it triggers, and the screening gate already
    refuses to exclude on incomplete material.
    """
    rows = sorted(
        (row for row in files if isinstance(row, dict) and row.get("filename")),
        key=lambda row: row["filename"],
    )
    lines = [f"## Changed files ({len(rows)})", ""]
    for row in rows[:limit]:
        lines.append(
            f"- {row['filename']} ({row.get('status', 'modified')}, "
            f"+{row.get('additions', 0)} -{row.get('deletions', 0)})"
        )
    if len(rows) > limit:
        lines.append(f"- ... {len(rows) - limit} more files not listed")
    return "\n".join(lines) + "\n"


#: What separates a pull-request body from its file listing in verification material. It is
#: part of the reviewed text, so it must be byte-identical wherever that text is rebuilt.
REVIEW_SEPARATOR = "\n\n"


def combined_document(body, files, *, limit=400):
    """Verification material: the author's body, then the changed-file scope.

    A body cannot prove which files a pull request touched — the author rarely lists them,
    and GitHub's search response cuts the body before the checklist ends. A file listing
    alone cannot say what the change was *for*. An exclusion claim ("this only touches
    docs") is a claim about both, so the decision is read on both at once.
    """
    return (body or "") + REVIEW_SEPARATOR + files_document(files, limit=limit)


#: GitHub stops listing files past this many. A pull request that declares more cannot be
#: covered by the listing endpoint at all, so its scope is unknowable here.
GITHUB_FILE_LISTING_CAP = 3000


def files_complete(files, payload):
    """Whether the listing covers exactly the files the detail says the PR changed.

    This is the gate that decides whether an exclusion may be *verified*, so every way of
    being unsure has to answer False. Earlier versions answered True when ``changed_files``
    was absent or unusable ("nothing to check against"), which inverted the rule: a detail
    that omitted the count made an unverifiable listing look like proof.

    Distinct file names are counted, not rows: pagination that repeats a page, or an endpoint
    that repeats an entry, otherwise reaches the declared count while a file is still missing.
    """
    declared = payload.get("changed_files") if isinstance(payload, dict) else None
    if isinstance(declared, bool) or not isinstance(declared, int) or declared < 0:
        return False
    if declared > GITHUB_FILE_LISTING_CAP:
        return False
    names = {row["filename"] for row in files if isinstance(row, dict) and row.get("filename")}
    return len(names) == declared


def announced_scope(window, item) -> str:
    """What the search page itself says about the merge date.

    "outside" when the item carries a merge time the window rejects, "uncertain" when it
    carries none at all. Absent metadata is not evidence of being outside the window, so
    an uncertain item stays a candidate and its detail decides.
    """
    try:
        inside = window.contains(merge_time(item))
    except ValueError:
        return "uncertain"
    return "inside" if inside else "outside"


def scan_candidates(bundle: CollectionBundle, root: Path) -> CandidateScan:
    """Split the search page into candidates and announced exclusions.

    The merged scope does not fetch a detail for a pull request its own search page dates
    outside the window, and it says how many those were. Everything announced inside the
    window is fetched, and its detail still has to prove the merge — the announced date is
    a cost filter, the detail timestamp is the admission rule.
    """
    source = next(s for s in bundle.request.sources if s.source_type == "github")
    merged_only = source.discovery_scope == "merged"
    admitted, excluded = {}, set()
    for query, item in search_items(bundle, root):
        key = (query.repository, item["number"])
        if merged_only and announced_scope(bundle.request.window, item) == "outside":
            excluded.add(key)
            continue
        admitted.setdefault(key, set()).add(query.query_id)
    for raw, repository in supplemental_search(bundle):
        payload = read_body(root, raw)
        for item in payload.get("items", []):
            if isinstance(item, dict) and type(item.get("number")) is int and item["number"] > 0:
                admitted.setdefault((repository, item["number"]), set())
    return CandidateScan(admitted, excluded)


def query_items(bundle: CollectionBundle, root: Path):
    """The staged daily plan's candidate set: what the window admits, by announcement."""
    for query, item in search_items(bundle, root):
        if announced_scope(bundle.request.window, item) != "outside":
            yield query, item


def supplemental_search(bundle):
    from sage_vllm_daily.retrieval.replay_github import _query_of

    source = next(s for s in bundle.request.sources if s.source_type == "github")
    if source.discovery_scope == "merged":
        return
    window = bundle.request.window
    for raw in bundle.raw_responses:
        if raw.query_id is not None or raw.origin != "cache" or raw.error or raw.status_code != 200:
            continue
        query = _query_of(raw)
        if query is None:
            continue
        repo, qualifier, start, end = query
        upper = source.discovery_cutoff if qualifier == "updated" else window.end_exclusive
        if (
            repo not in source.repositories
            or upper is None
            or not window.start <= start <= end <= upper
        ):
            raise ValueError("Supplemental discovery is outside declared search scope")
        yield raw, repo


def normalize(bundle: CollectionBundle, root: Path):
    import httpx

    from sage_vllm_daily.retrieval.candidate_policy import select_candidates

    scan = scan_candidates(bundle, root)
    candidates = scan.admitted
    _, decisions = select_candidates(bundle, root, candidates)
    by_path = {}
    attempted_paths = set()
    for raw in bundle.raw_responses:
        if raw.source_type != "github":
            continue
        path = httpx.URL(str(raw.url)).path
        attempted_paths.add(path)
        if raw.status_code == 200 and raw.error is None and raw.body_sha256:
            by_path.setdefault(path, []).append(raw)
    source = next(source for source in bundle.request.sources if source.source_type == "github")
    merged_scope = source.discovery_scope == "merged"
    # A run that stopped on `max_records` already recorded one range failure; the
    # candidates behind it were never requested and must not each become a failure row.
    budget_truncated = any(f.code == "record_budget" for f in bundle.failures)
    failed_scopes = {f.scope for f in bundle.failures if f.source_type == "github"}

    def detail_of(repository, number):
        raws = by_path.get(f"/repos/{repository}/pulls/{number}", [])
        return raws[-1] if raws else None

    records, materials, events, discoveries, failures = [], [], [], [], []
    versioned_patches = any(
        source.source_type == "github" and source.versioned_patch_evidence
        for source in bundle.request.sources
    )
    for (repository, number), queries in sorted(candidates.items()):
        record_id = f"github:pull:{repository}:{number}"
        decision = decisions.get((repository, number))
        if decision is not None and not decision.selected:
            discoveries.append(
                Discovery(
                    record_id=record_id,
                    query_ids=sorted(queries),
                    resolution="excluded_by_policy",
                    candidate_decision=decision,
                )
            )
            continue
        path = f"/repos/{repository}/pulls/{number}"
        detail_raws = by_path.get(path, [])
        if not detail_raws:
            # No detail was archived. Either a recorded failure already names this
            # candidate, or the record budget truncated the plan — and otherwise a
            # candidate that search returned was dropped without an explanation, which
            # is precisely the silent loss this path exists to prevent.
            if not budget_truncated and record_id not in failed_scopes:
                failures.append(
                    Failure(
                        source_type="github",
                        scope=record_id,
                        code="detail_missing",
                        message="candidate discovered but no detail response was archived",
                    )
                )
            discoveries.append(
                Discovery(
                    record_id=record_id,
                    query_ids=sorted(queries),
                    resolution="fetch_failed",
                    candidate_decision=decision,
                )
            )
            continue
        if merged_scope:
            verdict = detail_verdict(
                bundle.request.window, number, read_body(root, detail_raws[-1])
            )
            if verdict == OUTSIDE:
                # Legitimate: search admitted it, the authoritative timestamp did not.
                continue
            if verdict != ADMITTED:
                failures.append(
                    Failure(
                        source_type="github",
                        scope=record_id,
                        code=VERDICT_CODES[verdict],
                        message=VERDICT_MESSAGES[verdict],
                        response_id=detail_raws[-1].response_id,
                    )
                )
                discoveries.append(
                    Discovery(
                        record_id=record_id,
                        query_ids=sorted(queries),
                        resolution="fetch_failed",
                        candidate_decision=decision,
                    )
                )
                continue
        if budget_truncated and not fan_out_observed(attempted_paths, repository, number):
            # The detail was archived but the fan-out never ran, so the record was never
            # reserved. The candidate keeps its discovery entry and is not a record; the
            # single range failure already explains the truncation, so this adds no noise.
            discoveries.append(
                Discovery(
                    record_id=record_id,
                    query_ids=sorted(queries),
                    resolution="fetch_failed",
                    candidate_decision=decision,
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
                Discovery(
                    record_id=record_id,
                    query_ids=sorted(queries),
                    resolution="fetch_failed",
                    candidate_decision=decision,
                )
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
                candidate_decision=decision,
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
