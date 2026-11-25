"""Bounded, versioned patch evidence from an existing GitHub response archive."""

import hashlib
import re
from dataclasses import dataclass

from sage_vllm_daily.retrieval.errors import CollectionError
from sage_vllm_daily.retrieval.github_normalize import timestamp

_MAX_SOURCE_BYTES = 400_000
_MAX_SNIPPETS = 5
_SNIPPET_CHARS = 1_100
_RUNTIME_ROOTS = ("vllm/", "vllm_ascend/", "csrc/", "rust/")
_WORK = re.compile(
    r"(?<![a-z0-9])(?:clone|cop(?:y|ies)|materializ|reload|offload|allocat|empty|zero|"
    r"sync|warmup|compil|dispatch|launch|scan|transfer|gather|scatter|reduce|prefill|decode|"
    r"fuse|logits|proj|workspace|buffer)\w*",
    re.I,
)
_GUARD = re.compile(r"\b(?:if|elif|else|match|return|raise)\b")
_HUNK = re.compile(r"(?m)^@@ ")
_CALL = re.compile(r"\b([A-Za-z_]\w*)\(")
_DEF = re.compile(r"(?m)^\+\s*(?:async\s+)?def\s+(\w+)\(")
_CONFIG = re.compile(r"(?m)^\+.*(?:env_with_choices|argparse\.BooleanOptionalAction)\(")


@dataclass(frozen=True)
class ArchivedPatch:
    segments: list[dict]
    version: dict


def _excerpt(index, filename, patch):
    starts = [match.start() for match in _HUNK.finditer(patch)]
    best = None
    for start, end in zip(starts, [*starts[1:], len(patch)]):
        lines = patch[start:end].splitlines(keepends=True)
        offsets = [start]
        for line in lines:
            offsets.append(offsets[-1] + len(line))
        work = {
            i
            for i, line in enumerate(lines)
            if line[:1] in ("+", "-")
            and not line[1:].lstrip().startswith(("#", "//", "/*", "*", '"""', "'''"))
            and _WORK.search(line[1:])
        }
        for i in work:
            left, right = max(0, i - 4), min(len(lines), i + 12)
            if offsets[right] - offsets[left] > _SNIPPET_CHARS:
                continue
            window = lines[left:right]
            old, new = (
                sum(j in work and lines[j].startswith(sign) for j in range(left, right))
                for sign in ("-", "+")
            )
            before, after = (
                {
                    name
                    for j in range(left, right)
                    if j in work and lines[j].startswith(sign)
                    for name in _CALL.findall(lines[j][1:])
                }
                for sign in ("-", "+")
            )
            guard = any(line.startswith("+") and _GUARD.search(line) for line in window)
            rank = (
                not (before - after and after - before),
                not (old and new),
                not guard,
                -min(old + new, 5),
                index,
                offsets[left],
            )
            if best is None or rank < best[0]:
                text = patch[offsets[left] : offsets[right]]
                best = (
                    rank,
                    {
                        "id": f"patch-{index}",
                        "kind": f"patch {filename}",
                        "text": text,
                        "start": offsets[left],
                        "end": offsets[right],
                        "source_field": f"/{index}/patch",
                        "sha256": hashlib.sha256(text.encode()).hexdigest(),
                    },
                )
    return best


def _snippets(files):
    evidence, filenames = [], set()
    for index, file in enumerate(files):
        if not isinstance(file, dict):
            return []
        filename, patch = file.get("filename"), file.get("patch")
        if not isinstance(filename, str) or not filename or filename in filenames:
            return []
        filenames.add(filename)
        if filename.startswith(_RUNTIME_ROOTS) and isinstance(patch, str):
            if excerpt := _excerpt(index, filename, patch):
                evidence.append(excerpt)
    if not evidence:
        return []
    ordered = [excerpt for _, excerpt in sorted(evidence)]
    definitions = {excerpt["id"]: set(_DEF.findall(excerpt["text"])) for excerpt in ordered}
    calls = {
        excerpt["id"]: {
            name
            for line in excerpt["text"].splitlines()
            if line.startswith("+")
            for name in _CALL.findall(line[1:])
        }
        - definitions[excerpt["id"]]
        for excerpt in ordered
    }

    def linked_to(excerpt):
        return next(
            (
                other
                for other in ordered
                if other is not excerpt
                and calls[excerpt["id"]].intersection(definitions[other["id"]])
            ),
            None,
        )

    primary = next((excerpt for excerpt in ordered if linked_to(excerpt)), ordered[0])
    chosen = [primary]
    ordered.remove(primary)
    for _ in range(2):
        linked = linked_to(chosen[-1])
        if linked is None:
            break
        chosen.append(linked)
        ordered.remove(linked)
    if config := next((s for s in ordered if _CONFIG.search(s["text"])), None):
        chosen.append(config)
        ordered.remove(config)
    return [*chosen, *ordered][:_MAX_SNIPPETS]


def _versioned_triple(archive, record_id, window, expected_head):
    _, _, repo, number = record_id.split(":")
    path = f"https://api.github.com/repos/{repo}/pulls/{number}"
    urls = (path, path + "/commits?per_page=100", path + "/files?per_page=100")
    entries = [archive.responses.get(url) for url in urls]
    if any(entry is None for entry in entries):
        return None
    source_roots = {root for root, _ in entries}
    metadata = [raw for _, raw in entries]
    if (
        len(source_roots) != 1
        or sum(raw.body_bytes for raw in metadata) > _MAX_SOURCE_BYTES
        or any(raw.page_offset not in (None, 0) or raw.headers.get("link") for raw in metadata)
    ):
        return None
    detail_entry, commits_entry, files_entry = (archive.read(url) for url in urls)
    detail, commits, files = (item[2] for item in (detail_entry, commits_entry, files_entry))
    try:
        merged = timestamp(detail["merged_at"])
        base, head = detail["base"]["sha"], detail["head"]["sha"]
        final = commits[-1]
        author = timestamp(final["commit"]["author"]["date"])
        committer = timestamp(final["commit"]["committer"]["date"])
        target = detail["base"]["repo"]
        valid = (
            detail["number"] == int(number)
            and window.contains(merged)
            and isinstance(base, str)
            and bool(base)
            and isinstance(head, str)
            and bool(head)
            and final["sha"] == head
            and (expected_head is None or expected_head == head)
            and target["full_name"] == repo
            and detail["base"]["ref"] == target["default_branch"]
            and max(author, committer) <= merged
            and merged
            <= metadata[0].captured_at
            <= metadata[1].captured_at
            <= metadata[2].captured_at
            and isinstance(files, list)
            and 0 < len(files) == detail["changed_files"]
        )
    except (IndexError, KeyError, TypeError, ValueError):
        return None
    if not valid:
        return None
    version = {"base_sha": base, "head_sha": head, "head_at": max(author, committer).isoformat()}
    return (detail_entry, commits_entry, files_entry), version


def read_archived_patch(archive, recorder, window, row):
    """Copy only a usable, version-bound source triple into the current plan audit."""
    triple = _versioned_triple(archive, row["record_id"], window, row.get("head_sha"))
    if triple is None:
        return None, "no_versioned_archive_patch"
    entries, version = triple
    snippets = _snippets(entries[-1][2])
    if not snippets:
        return None, "no_runtime_patch_signal"
    try:
        recorder.ledger.consume_bytes(sum(len(body) for _, body, _ in entries))
    except CollectionError as error:
        return None, error.code
    responses = [
        recorder.record(
            source_type="github",
            url=str(raw.url),
            status=raw.status_code,
            headers=raw.headers,
            body=body,
            page_offset=raw.page_offset,
            origin="cache",
            reused_at=recorder.now(),
            captured_at=raw.captured_at,
        )
        for raw, body, _ in entries
    ]
    version["response_ids"] = [response.response_id for response in responses]
    version["files_sha256"] = responses[-1].body_sha256
    return ArchivedPatch(
        [{**excerpt, "response_id": responses[-1].response_id} for excerpt in snippets],
        version,
    ), None
