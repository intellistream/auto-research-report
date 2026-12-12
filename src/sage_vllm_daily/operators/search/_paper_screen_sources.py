"""Independent version-pinned paper material, without modifying INITIAL evidence."""

import copy
import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path

from sage_vllm_daily.contracts.paper_screening import (
    PACKET_VERSION,
    _verified_source_snapshot,
    bound_card_sources,
    canonical,
    digest,
    domain_assessment,
    paper_identity,
    sha,
    source_digest,
    supplement_omissions,
)


def write(path, value):
    raw = canonical(value) + b"\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != raw:
            raise ValueError("paper_screen_immutable_artifact_changed")
    else:
        descriptor, temporary = tempfile.mkstemp(prefix=".seal-", dir=path.parent)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            # Publish without replacing an existing immutable artifact.
            os.link(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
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


def _lookup(subject, directory, title_normalizer, abstract=None):
    """Normal screening and recovery share the same bounded HTML/PDF acquisition."""
    if title_normalizer is None:
        raise ValueError("paper_screen_title_normalizer_required")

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
    candidate = {
        **subject,
        "sources": {"abstract": abstract} if abstract else {},
        "source_order": ["abstract"] if abstract else [],
        "source_kinds": {"abstract": "abstract"} if abstract else {},
        "source_proof_refs": [],
        "omitted_source_ids": [],
    }
    refreshed, _ = refresh_fixed_version_sources(
        candidate, directory=directory, deadline=time.monotonic() + 120
    )
    return refreshed["source_proof_refs"], refreshed["material_usage"]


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
        off_domain = (
            domain_assessment({"title": event["title"], "sources": source, "source_kinds": kinds})[
                "domain_relevant"
            ]
            is False
        )
        if mode == "normal" and not proofs and not off_domain:
            try:
                proofs, material_usage = _lookup(
                    event,
                    state_root / "sources" / digest([cid, event["title"]]),
                    title_normalizer,
                    next((text for sid, text in source.items() if kinds[sid] == "abstract"), None),
                )
                material_error = material_usage.get("error_code")
            except Exception as error:
                from sage_vllm_daily.lookup.arxiv import source_error_code

                material_error = source_error_code(error)
                material_usage = {
                    **getattr(error, "material_usage", material_usage),
                    "error_code": material_error,
                }
        for reference in proofs:
            more, more_kinds = _verified_source_snapshot(
                reference,
                {**event, "sources": source, "source_order": list(source), "source_kinds": kinds},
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
        supplement_omitted = {
            locator
            for ref in proofs
            for locator in supplement_omissions(json.loads(Path(ref["path"]).read_bytes()))
        }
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
            "omitted_source_ids": sorted((set(source) - set(selected)) | supplement_omitted),
            "material_usage": material_usage,
            "material_error": material_error,
        }
    return result, packet


def refresh_fixed_version_sources(
    candidate,
    *,
    directory,
    deadline,
    max_source_requests=6,
    force=False,
    source_snapshot_replay=None,
):
    """Return a new candidate; immutable source generations are reusable offline."""
    from sage_vllm_daily.lookup import arxiv

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if list(directory.glob("source-drift-*.json")):
        raise ValueError("paper_screen_source_drift: source drift requires review")
    cid = paper_identity(candidate)
    replay = source_snapshot_replay or make_source_snapshot_replay(deadline=deadline)
    existing = sorted(directory.glob("fixed-source-*.json"))
    references = []
    for path in existing:
        ref = {"path": str(path.resolve()), "sha256": sha(path.read_bytes())}
        _verified_source_snapshot(ref, candidate, None, source_snapshot_replay=replay)
        references.append(ref)
    requests = 0
    if references and not force:
        proof = references[-1]
    else:
        integrity_error = None
        try:
            acquired = arxiv.fetch_fixed_version_sources(
                candidate["arxiv_id"],
                candidate["version"],
                candidate["title"],
                deadline=deadline,
                max_requests=max_source_requests,
                abstract=_candidate_abstract(candidate),
                screening_identity=True,
            )
        except Exception as error:
            if not hasattr(error, "acquired"):
                raise
            acquired, integrity_error = error.acquired, error
        requests = acquired["http_requests"]
        # Every response, including failures, has its own body and acquisition receipt.
        receipt_generation = digest(acquired["receipts"])
        receipts = write(directory / f"acquisition-{receipt_generation}.json", acquired["receipts"])
        documents, acquisition_documents = [], []
        for document in acquired["documents"]:
            acquisition = document["acquisition"]
            path = directory / (acquisition["body_sha256"] + "." + document["format"])
            if path.exists() and path.read_bytes() != document["body"]:
                raise ValueError("paper_screen_snapshot_body_changed")
            if not path.exists():
                with path.open("xb") as stream:
                    stream.write(document["body"])
            acquisition_documents.append(
                {
                    "format": document["format"],
                    "acquisition": acquisition,
                    "raw_ref": {"path": str(path.resolve()), "sha256": sha(document["body"])},
                }
            )
            if acquisition["error"] is None:
                documents.append(
                    {
                        "format": document["format"],
                        "acquisition": acquisition,
                        "raw_ref": {"path": str(path.resolve()), "sha256": sha(document["body"])},
                        "http_receipts_ref": receipts,
                        "parser": document["parser"],
                    }
                )
        material_usage = {
            "http_requests": requests,
            "bytes": sum(r["received_bytes"] for r in acquired["receipts"]),
            "http_statuses": [r["http_status"] for r in acquired["receipts"]],
            "acquisition_ref": receipts,
            "acquisition_documents": acquisition_documents,
        }
        if integrity_error is not None:
            integrity_error.material_usage = {
                **material_usage,
                "error_code": arxiv.source_error_code(integrity_error),
            }
            raise integrity_error
        if not acquired["items"]:
            result = copy.deepcopy(candidate)
            material_usage.update(
                source_unavailable=True,
                error_code=acquired["receipts"][-1]["error"]
                if acquired["receipts"]
                else "source_acquisition_failed",
            )
            result["material_usage"] = material_usage
            result["material_error"] = material_usage["error_code"]
            return result, {"new_http_requests": requests, "source_unavailable": True}
        snapshot = {
            "schema_version": "paper-screen-source-snapshot/1",
            "source_version": candidate["version"],
            "card_id": cid,
            "title": candidate["title"],
            "runtime_extraction_verified": True,
            "parser": "fixed-version-full-inventory/1",
            "identity_parser": arxiv.SCREEN_IDENTITY_PARSER,
            "extraction_parser": arxiv.SCREEN_EXTRACTION_PARSER,
            "documents": documents,
            "items": [item.model_dump(mode="json") for item in acquired["items"]],
        }
        generation = digest(snapshot)
        proof = write(directory / f"fixed-source-{generation}.json", snapshot)
        old_bodies = {
            d["acquisition"]["requested_url"]: d["acquisition"]["body_sha256"]
            for ref in references
            for d in json.loads(Path(ref["path"]).read_bytes())["documents"]
        }
        if any(
            d["acquisition"]["requested_url"] in old_bodies
            and old_bodies[d["acquisition"]["requested_url"]] != d["acquisition"]["body_sha256"]
            for d in documents
        ):
            write(directory / f"source-drift-{generation}.json", {"old": references, "new": proof})
            error = ValueError("paper_screen_source_drift: source drift")
            error.material_usage = material_usage
            raise error
    if requests == 0:
        material_usage = {"http_requests": 0, "cached_source": True}
    try:
        more, kinds = _verified_source_snapshot(
            proof, candidate, None, source_snapshot_replay=replay
        )
    except Exception as error:
        error.material_usage = material_usage
        raise
    result = copy.deepcopy(candidate)
    # Preserve the original abstract and previously bound units in their original order.
    sources = {sid: candidate["sources"][sid] for sid in candidate["source_order"]}
    all_kinds = dict(candidate["source_kinds"])
    sources.update(more)
    all_kinds.update(kinds)
    selected, used = {}, 0
    for sid, text in sources.items():
        if all_kinds[sid] == "abstract" or used + len(sid) + len(text) <= 48000:
            selected[sid] = text
            used += len(sid) + len(text)
    omitted = (set(candidate["omitted_source_ids"]) | (set(sources) - set(selected))) - set(
        selected
    )
    result.update(
        sources=selected,
        source_order=list(selected),
        source_kinds={sid: all_kinds[sid] for sid in selected},
        source_sha256=source_digest(selected),
        source_proof_refs=list(
            {ref["path"]: ref for ref in [*candidate["source_proof_refs"], proof]}.values()
        ),
        substantive_sources=any(all_kinds[sid] != "abstract" for sid in selected),
        omitted_source_ids=sorted(omitted),
        material_error=None,
        material_usage=material_usage,
    )
    return result, {"new_http_requests": requests, "cached_source": requests == 0}


def _candidate_abstract(candidate):
    return next(
        (
            candidate["sources"][sid]
            for sid in candidate.get("source_order", [])
            if candidate["source_kinds"][sid] == "abstract"
        ),
        None,
    )


def validate_refreshed_candidate(original, candidate, *, data_root=None, source_snapshot_replay):
    """Revalidate interrupted staging before any model sees its source text."""
    mutable = {
        "sources",
        "source_order",
        "source_kinds",
        "source_sha256",
        "source_proof_refs",
        "substantive_sources",
        "omitted_source_ids",
        "material_usage",
        "material_error",
    }
    if set(original) != set(candidate) or any(
        original[k] != candidate[k] for k in set(original) - mutable
    ):
        raise ValueError("paper_screen_resolve_candidate_identity")
    original_proofs = {ref["path"]: ref for ref in original["source_proof_refs"]}
    candidate_proofs = {ref["path"]: ref for ref in candidate["source_proof_refs"]}
    if len(candidate_proofs) != len(candidate["source_proof_refs"]) or any(
        candidate_proofs.get(k) != v for k, v in original_proofs.items()
    ):
        raise ValueError("paper_screen_resolve_candidate_proofs")
    allowed = {sid: original["sources"][sid] for sid in original["source_order"]}
    kinds = dict(original["source_kinds"])
    for ref in candidate["source_proof_refs"]:
        if data_root is not None:
            if not Path(ref["path"]).resolve().is_relative_to(data_root):
                raise ValueError("paper_screen_path_outside_data_root")
        snapshot = json.loads(Path(ref["path"]).read_bytes())
        if data_root is not None:
            for reference in [
                ref,
                *[
                    d[key]
                    for d in snapshot["documents"]
                    for key in ("raw_ref", "http_receipts_ref")
                    if key in d
                ],
            ]:
                if not Path(reference["path"]).resolve().is_relative_to(data_root):
                    raise ValueError("paper_screen_path_outside_data_root")
        extra, extra_kinds = _verified_source_snapshot(
            ref,
            candidate,
            None,
            source_snapshot_replay=source_snapshot_replay,
        )
        if ref["path"] not in original_proofs:
            allowed.update(extra)
            kinds.update(extra_kinds)
    selected, used = {}, 0
    for sid, text in allowed.items():
        if kinds[sid] == "abstract" or used + len(sid) + len(text) <= 48000:
            selected[sid] = text
            used += len(sid) + len(text)
    omitted = sorted(
        (set(original["omitted_source_ids"]) | (set(allowed) - set(selected))) - set(selected)
    )
    if (
        candidate["sources"] != selected
        or candidate["source_order"] != list(selected)
        or candidate["source_kinds"] != {sid: kinds[sid] for sid in selected}
        or candidate["omitted_source_ids"] != omitted
        or candidate["source_sha256"] != source_digest(selected)
        or candidate["substantive_sources"] != any(kinds[sid] != "abstract" for sid in selected)
    ):
        raise ValueError("paper_screen_resolve_candidate_material")
    from sage_vllm_daily.contracts.paper_screening import validate_material_usage

    usage = candidate.get("material_usage", {})
    if data_root is not None and "acquisition_ref" in usage:
        for ref in [
            usage["acquisition_ref"],
            *[d["raw_ref"] for d in usage["acquisition_documents"]],
        ]:
            if not Path(ref["path"]).resolve().is_relative_to(data_root):
                raise ValueError("paper_screen_path_outside_data_root")
    validate_material_usage(usage, candidate)
    return candidate


def _source_identity(row):
    """Only the real archived event is needed by the existing source parser."""
    from types import SimpleNamespace

    from sage_vllm_daily.schemas import PaperEvent, PaperSubject

    event = row.get("event", row)
    subject = (PaperSubject if "subject_id" in event else PaperEvent).model_validate(event)
    return SimpleNamespace(event=subject, card_id=paper_identity(event))


def make_source_snapshot_replay(
    *, source_supplement_reader=None, title_normalizer=None, deadline=None
):
    """Replay immutable bytes through the released parser; never perform HTTP."""
    verified = {}

    def replay(snapshot, candidate, documents):
        from sage_vllm_daily.lookup import arxiv

        key = digest(
            [
                snapshot,
                {k: candidate[k] for k in ("arxiv_id", "version", "title")},
                _candidate_abstract(candidate),
                [(sha(d["body"]), sha(d.get("http_receipts", b""))) for d in documents],
            ]
        )
        if key in verified:
            return copy.deepcopy(verified[key])

        if snapshot.get("parser") == "fixed-version-full-inventory/1":
            if snapshot.get("source_version") != candidate["version"] or len(documents) != 1:
                raise ValueError("paper_screen_snapshot_version")
            document = documents[0]
            if snapshot.get("identity_parser") not in {None, arxiv.SCREEN_IDENTITY_PARSER}:
                raise ValueError("paper_screen_snapshot_parser_changed")
            if snapshot.get("extraction_parser") not in {None, arxiv.SCREEN_EXTRACTION_PARSER}:
                raise ValueError("paper_screen_snapshot_parser_changed")
            receipts = json.loads(document["http_receipts"])
            if not isinstance(receipts, list) or receipts.count(document["acquisition"]) != 1:
                raise ValueError("paper_screen_snapshot_receipt_changed")
            acquired = document["acquisition"]
            if (
                acquired.get("source_version") != candidate["version"]
                or acquired.get("body_complete") is not True
                or acquired.get("received_bytes") != acquired["body_bytes"]
                or datetime.fromisoformat(acquired["started_at_utc"]).utcoffset() is None
                or datetime.fromisoformat(acquired["started_at_utc"])
                > datetime.fromisoformat(acquired["finished_at_utc"])
            ):
                raise ValueError("paper_screen_snapshot_acquisition")
            items, parser = arxiv.parse_fixed_version_source(
                document["body"],
                arxiv_id=candidate["arxiv_id"],
                version=candidate["version"],
                title=candidate["title"],
                format=document["format"],
                deadline=deadline if deadline is not None else time.monotonic() + 25,
                abstract=_candidate_abstract(candidate),
                screening_identity=snapshot.get("identity_parser") == arxiv.SCREEN_IDENTITY_PARSER,
            )
            if (
                parser != document["parser"]
                or acquired.get("parser_version") != parser["parser_version"]
            ):
                raise ValueError("paper_screen_snapshot_parser_changed")
        elif "original_supplement_proof" in snapshot:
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
            if document["format"] == "pdf":
                # Preserve the old v1 supplement contract, but never run its
                # synchronous PDF parser on the operator's main thread.
                if candidate["version"] != "v1" or set(spec) != {
                    "body",
                    "http_receipts",
                    "locators",
                }:
                    raise ValueError("paper_screen_supplement_version")
                all_items, parser = arxiv.parse_fixed_version_source(
                    document["body"],
                    arxiv_id=candidate["arxiv_id"],
                    version=candidate["version"],
                    title=candidate["title"],
                    format="pdf",
                    deadline=deadline if deadline is not None else time.monotonic() + 25,
                )
                acquired = document["acquisition"]
                receipts = json.loads(document["http_receipts"])
                matching = [
                    r for r in receipts if r.get("requested_url") == acquired["requested_url"]
                ]
                if matching != [acquired] or acquired["body_file"] != spec["body"]:
                    raise ValueError("paper_screen_supplement_receipt")
                fragments = spec["locators"]
                if not fragments or len(fragments) != len(set(fragments)):
                    raise ValueError("paper_screen_supplement_selections")
                available = {item.locator.rsplit("#", 1)[-1]: item for item in all_items}
                if any(fragment not in available for fragment in fragments):
                    raise ValueError("paper_screen_supplement_selections")
                captured = datetime.fromisoformat(acquired["finished_at_utc"])
                items = [
                    available[fragment].model_copy(update={"retrieved_at": captured})
                    for fragment in fragments
                ]
                if sum(len(item.text) for item in items) > 16000:
                    raise ValueError("paper_screen_supplement_context_limit")
                parser["selected_physical_pages"] = [
                    int(fragment.removeprefix("page=")) for fragment in fragments
                ]
                proof = {
                    "schema_version": "source-review-supplement/1",
                    "card_id": identity.card_id,
                    "raw_source_path": spec["body"],
                    "raw_source_sha256": sha(document["body"]),
                    "http_receipt_path": spec["http_receipts"],
                    "http_receipt_sha256": sha(document["http_receipts"]),
                    "acquisition": acquired,
                    **parser,
                    "items": [item.model_dump(mode="json") for item in items],
                    "omitted_source_selections": [],
                    "new_http_requests": 0,
                }
            else:
                items, proof = source_supplement_reader(identity, root, files, spec)
            if proof != snapshot["original_supplement_proof"]:
                raise ValueError("paper_screen_supplement_proof_changed")
        else:
            # Early /1 lookup snapshots omitted the parser marker; they still
            # require the frozen legacy extraction and full byte-bound replay.
            if (
                snapshot.get("parser", "lookup.arxiv.ArxivClient.paper_sections")
                != "lookup.arxiv.ArxivClient.paper_sections"
                or snapshot.get("extraction_parser") is not None
            ):
                raise ValueError("paper_screen_snapshot_parser_changed")
            if title_normalizer is None:
                raise ValueError("paper_screen_title_normalizer_required")
            bodies = {d["acquisition"]["requested_url"]: d["body"] for d in documents}

            class OfflineClient(arxiv.ArxivClient):
                def _get(self, url, **kwargs):
                    if url not in bodies or not kwargs.get("html"):
                        raise ValueError("paper_screen_unarchived_source_read")
                    return bodies[url]

            with OfflineClient() as client:
                items = client.paper_sections(
                    candidate["arxiv_id"], candidate["version"], legacy_extraction=True
                )
                visible = " ".join(
                    arxiv._text(root) for root in client._html_cache.values() if root is not None
                )
                if title_normalizer(candidate["title"]) not in title_normalizer(visible):
                    raise ValueError("paper_screen_fulltext_title_mismatch")
        result = [item.model_dump(mode="json") for item in items]
        verified[key] = result
        return copy.deepcopy(result)

    return replay
