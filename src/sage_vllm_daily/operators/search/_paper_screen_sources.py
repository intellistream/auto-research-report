"""Independent version-pinned paper material, without modifying INITIAL evidence."""

import json
from datetime import datetime, timezone
from pathlib import Path

from sage_vllm_daily.contracts.paper_screening import (
    PACKET_VERSION,
    _verified_source_snapshot,
    bound_card_sources,
    canonical,
    digest,
    paper_identity,
    sha,
    source_digest,
)


def write(path, value):
    raw = canonical(value) + b"\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != raw:
            raise ValueError("paper_screen_immutable_artifact_changed")
    else:
        with path.open("xb") as stream:
            stream.write(raw)
    return {"path": str(path.resolve()), "sha256": sha(raw)}


def _supplement(card, specifications, directory, source_supplement_reader):
    if source_supplement_reader is None:
        raise ValueError("paper_screen_source_reader_required")

    output = []
    for index, specification in enumerate(specifications):
        items, proof = source_supplement_reader(
            _source_identity(card),
            Path(specification["source_root"]),
            specification["source_files"],
            specification["source_spec"],
        )
        raw_path = Path(specification["source_root"]) / proof["raw_source_path"]
        snapshot = {
            "schema_version": "paper-screen-source-snapshot/1",
            "card_id": paper_identity(card),
            "title": card["event"]["title"],
            "runtime_extraction_verified": True,
            "items": [item.model_dump(mode="json") for item in items],
            "documents": [
                {
                    "raw_ref": {
                        "path": str(raw_path.resolve()),
                        "sha256": proof["raw_source_sha256"],
                    },
                    "format": "pdf" if raw_path.suffix == ".pdf" else "html",
                    "acquisition": proof["acquisition"],
                    "http_receipts_ref": {
                        "path": str(
                            (
                                Path(specification["source_root"]) / proof["http_receipt_path"]
                            ).resolve()
                        ),
                        "sha256": proof["http_receipt_sha256"],
                    },
                }
            ],
            "original_supplement_proof": proof,
            "subject": card.get("event", card),
            "source_root": str(Path(specification["source_root"]).resolve()),
            "source_spec": specification["source_spec"],
        }
        output.append(write(directory / f"supplement-{index}.json", snapshot))
    return output


def _lookup(subject, directory, title_normalizer):
    """Reuse the released arXiv client and parser, archiving the actual bounded reads."""
    from sage_vllm_daily.lookup import arxiv

    if title_normalizer is None:
        raise ValueError("paper_screen_title_normalizer_required")

    cid = paper_identity(subject)
    snapshot_path = directory / "lookup-source.json"
    if snapshot_path.exists():
        reference = {
            "path": str(snapshot_path.resolve()),
            "sha256": sha(snapshot_path.read_bytes()),
        }
        _verified_source_snapshot(
            reference,
            subject,
            None,
            source_snapshot_replay=make_source_snapshot_replay(title_normalizer=title_normalizer),
        )
        return [reference], {"http_requests": 0, "cached_source": True}
    directory.mkdir(parents=True, exist_ok=True)

    class ArchiveClient(arxiv.ArxivClient):
        def __init__(self):
            super().__init__()
            self.documents = []

        def _get(self, url, **kwargs):
            started = datetime.now(timezone.utc).isoformat()
            body = super()._get(url, **kwargs)
            if body is not None and kwargs.get("html"):
                checksum = sha(body)
                path = directory / (checksum + ".html")
                if not path.exists():
                    with path.open("xb") as stream:
                        stream.write(body)
                acquisition = {
                    "requested_url": url,
                    "final_url": url,
                    "http_status": 200,
                    "redirects": [],
                    "error": None,
                    "versioned_id": subject["arxiv_id"] + subject["version"],
                    "body_file": path.name,
                    "body_sha256": checksum,
                    "body_bytes": len(body),
                    "started_at_utc": started,
                    "finished_at_utc": datetime.now(timezone.utc).isoformat(),
                }
                self.documents.append(
                    {
                        "raw_ref": {"path": str(path.resolve()), "sha256": checksum},
                        "format": "html",
                        "acquisition": acquisition,
                    }
                )
            return body

    with ArchiveClient() as client:
        items = client.paper_sections(subject["arxiv_id"], subject["version"])
        items = [item for item in items if not arxiv.is_unavailable(item) and item.text.strip()]
        if not items:
            return [], {"http_requests": client.requests_used, "source_unavailable": True}
        # Version declarations are checked by ArxivClient._html. Independently
        # bind the actual fulltext title to the archived candidate as well.
        visible = " ".join(
            arxiv._text(root) for root in client._html_cache.values() if root is not None
        )
        if title_normalizer(subject["title"]) not in title_normalizer(visible):
            raise ValueError("paper_screen_fulltext_title_mismatch")
        snapshot = {
            "schema_version": "paper-screen-source-snapshot/1",
            "card_id": cid,
            "title": subject["title"],
            "runtime_extraction_verified": True,
            "items": [item.model_dump(mode="json") for item in items],
            "documents": client.documents,
            "parser": "lookup.arxiv.ArxivClient.paper_sections",
            "http_requests": client.requests_used,
        }
        reference = write(snapshot_path, snapshot)
        return [reference], {"http_requests": client.requests_used, "bytes": client.bytes_used}


def candidates(
    items,
    *,
    mode,
    archive,
    directory,
    state_root,
    evidence_packet=None,
    source_supplement_reader=None,
    title_normalizer=None,
):
    packet = None
    if evidence_packet is not None:
        packet = (
            json.loads(Path(evidence_packet).read_bytes())
            if isinstance(evidence_packet, (str, Path))
            else evidence_packet
        )
        if packet.get("schema_version") != PACKET_VERSION:
            raise ValueError("paper_screen_evidence_packet_schema")
        if packet.get("collection_manifest_sha256") != archive["manifest_sha256"]:
            raise ValueError("paper_screen_evidence_archive_mismatch")
        for path, checksum in packet.get("source_files", {}).items():
            if sha(Path(path).read_bytes()) != checksum:
                raise ValueError("paper_screen_source_file_changed")
    by_id = {paper_identity(item): item for item in items if paper_identity(item)}
    if mode == "recovery":
        by_id = {
            cid: row
            for cid, row in by_id.items()
            if row.get("analysis", {}).get("relevant") is True
        }
    if packet is not None and set(packet["candidates"]) != set(by_id):
        raise ValueError("paper_screen_packet_scope_mismatch")
    result = {}
    for cid, row in by_id.items():
        event = row.get("event", row)
        source, kinds = bound_card_sources(row)
        if mode == "normal":
            for material in archive["bundle"].get("materials", []):
                if (
                    material.get("record_id") == "arxiv:" + event["arxiv_id"]
                    and material.get("kind") == "paper_abstract"
                    and material.get("object_id") == "abstract:" + event["version"]
                ):
                    sid = material["material_id"] + " | " + material["locator"]
                    source[sid], kinds[sid] = material["content"], "abstract"
        supplement = packet["candidates"][cid].get("supplements", []) if packet else []
        proofs = (
            _supplement(row, supplement, directory / digest(cid), source_supplement_reader)
            if supplement
            else []
        )
        material_usage = {"http_requests": 0}
        material_error = None
        if mode == "normal" and not proofs:
            try:
                proofs, material_usage = _lookup(
                    event, state_root / "sources" / digest([cid, event["title"]]), title_normalizer
                )
            except arxiv_error_types() as error:
                material_error = type(error).__name__
        for reference in proofs:
            more, more_kinds = _verified_source_snapshot(
                reference,
                event,
                None,
                source_snapshot_replay=make_source_snapshot_replay(
                    source_supplement_reader=source_supplement_reader,
                    title_normalizer=title_normalizer,
                ),
            )
            source.update(more)
            kinds.update(more_kinds)
        if packet:
            proposed = packet["candidates"][cid]
            for key in ("arxiv_id", "version", "title"):
                if key in proposed and proposed[key] != event[key]:
                    raise ValueError("paper_screen_packet_identity_mismatch")
            if "sources" in proposed and proposed["sources"] != source:
                raise ValueError("paper_screen_packet_text_not_in_bound_material")
            if "source_sha256" in proposed and proposed["source_sha256"] != source_digest(source):
                raise ValueError("paper_screen_packet_source_fingerprint")
        # Keep complete material units; record omissions rather than cutting a
        # table or silently representing a prefix as a whole section.
        selected, used = {}, 0
        for sid, text in source.items():
            if used + len(sid) + len(text) <= 48000:
                selected[sid] = text
                used += len(sid) + len(text)
        result[cid] = {
            "arxiv_id": event["arxiv_id"],
            "version": event["version"],
            "title": event["title"],
            "url": str(event["url"]),
            "sources": selected,
            "source_order": list(selected),
            "source_kinds": {sid: kinds[sid] for sid in selected},
            "source_sha256": source_digest(selected),
            "candidate_sha256": digest(row),
            "source_proof_refs": proofs,
            "substantive_sources": any(kinds[sid] != "abstract" for sid in selected),
            "omitted_source_ids": sorted(set(source) - set(selected)),
            "material_usage": material_usage,
            "material_error": material_error,
        }
    return result, packet


def arxiv_error_types():
    import httpx

    from sage_vllm_daily.lookup.arxiv import ArxivError

    return (ArxivError, ValueError, OSError, httpx.HTTPError)


def _source_identity(row):
    """Only the real archived event is needed by the existing source parser."""
    from types import SimpleNamespace

    from sage_vllm_daily.schemas import PaperEvent, PaperSubject

    event = row.get("event", row)
    subject = (PaperSubject if "subject_id" in event else PaperEvent).model_validate(event)
    return SimpleNamespace(event=subject, card_id=paper_identity(event))


def make_source_snapshot_replay(*, source_supplement_reader=None, title_normalizer=None):
    """Replay immutable bytes through the released parser; never perform HTTP."""

    def replay(snapshot, candidate, documents):
        from sage_vllm_daily.lookup import arxiv

        if "original_supplement_proof" in snapshot:
            if source_supplement_reader is None:
                raise ValueError("paper_screen_source_reader_required")
            identity = _source_identity(snapshot["subject"])
            if (
                identity.card_id != paper_identity(candidate)
                or identity.event.title != candidate["title"]
            ):
                raise ValueError("paper_screen_supplement_identity")
            root = Path(snapshot["source_root"]).resolve()
            spec = snapshot["source_spec"]
            if len(documents) != 1 or "http_receipts" not in documents[0]:
                raise ValueError("paper_screen_supplement_documents")
            document = documents[0]
            files = {}
            for field, ref, body in (
                ("body", document["raw_ref"], document["body"]),
                ("http_receipts", document["http_receipts_ref"], document["http_receipts"]),
            ):
                path = (root / spec[field]).resolve()
                if not path.is_relative_to(root) or path != Path(ref["path"]).resolve():
                    raise ValueError("paper_screen_supplement_reference")
                files[spec[field]] = sha(body)
            items, _ = source_supplement_reader(identity, root, files, spec)
        else:
            if title_normalizer is None:
                raise ValueError("paper_screen_title_normalizer_required")
            bodies = {d["acquisition"]["requested_url"]: d["body"] for d in documents}

            class OfflineClient(arxiv.ArxivClient):
                def _get(self, url, **kwargs):
                    if url not in bodies or not kwargs.get("html"):
                        raise ValueError("paper_screen_unarchived_source_read")
                    return bodies[url]

            with OfflineClient() as client:
                items = client.paper_sections(candidate["arxiv_id"], candidate["version"])
                visible = " ".join(
                    arxiv._text(root) for root in client._html_cache.values() if root is not None
                )
                if title_normalizer(candidate["title"]) not in title_normalizer(visible):
                    raise ValueError("paper_screen_fulltext_title_mismatch")
        return [item.model_dump(mode="json") for item in items]

    return replay
