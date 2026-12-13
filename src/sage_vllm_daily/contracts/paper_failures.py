"""Pure, portable attribution of legacy paper analysis failures before selection.

A failed-event display placeholder is never evidence of a keep decision. Callers
provide the sealed archive, original native Cards, events and failure ledger.
The standalone deployment gate mirrors this exact rule and reopens those files.
"""

import hashlib
import re
from datetime import datetime, timedelta, timezone


def legacy_analysis_failures(rows):
    """Match the native AnalysisFailure defaults without a deployment dependency."""
    result = []
    for row in rows:
        value = {
            "schema_version": "1.0",
            "stage": "analysis",
            "retryable": False,
            "report_section": None,
            **row,
        }
        if (
            set(value)
            != {"schema_version", "stage", "retryable", "report_section", "event_id", "error_type"}
            or value["schema_version"] != "1.0"
            or value["stage"] != "analysis"
            or type(value["retryable"]) is not bool
            or not isinstance(value["event_id"], str)
            or not value["event_id"]
            or not isinstance(value["error_type"], str)
            or not value["error_type"].strip()
        ):
            raise ValueError("legacy_analysis_failure_shape")
        result.append(value)
    return result


def legacy_paper_records(records):
    """Seal just the identity, date and abstract binding from the replayed archive."""
    result = []
    for record in records:
        if record.get("source_type") != "arxiv":
            continue
        metadata = record["metadata"]
        content = record.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("legacy_paper_missing_abstract")
        result.append(
            {
                "source_type": "arxiv",
                "record_id": record["record_id"],
                "title": record["title"],
                "abstract_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "metadata": {
                    key: metadata.get(key)
                    for key in (
                        "identifier",
                        "version",
                        "atom_id",
                        "published",
                        "announcement_date",
                    )
                },
            }
        )
    return result


def _paper_time(value):
    if not isinstance(value, str):
        raise ValueError("legacy_paper_failure_date")
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.utcoffset() is None:
        raise ValueError("legacy_paper_failure_date")
    return moment.astimezone(timezone(timedelta(hours=8)))


def _submission_id_matches(event_id, record_id, identity, occurred):
    if event_id == identity:
        return True
    prefix = f"{record_id}:first_submission:"
    return event_id.startswith(prefix) and _paper_time(event_id[len(prefix) :]) == occurred


def legacy_paper_failure_scope(records, cards, events, failures, *, date_basis=None, day=None):
    archive, native = {}, {}
    for record in records:
        if record.get("source_type") != "arxiv":
            continue
        metadata = record.get("metadata", {})
        identifier, version = metadata.get("identifier", ""), metadata.get("version", "")
        identity = f"arxiv:{identifier}@{version}"
        if (
            not re.fullmatch(r"(?:\d{4}\.\d{4,5}|[A-Za-z.-]+/\d{7})", identifier)
            or not re.fullmatch(r"v[1-9]\d*", version)
            or record.get("record_id") != f"arxiv:{identifier}"
            or identity in archive
            or not record.get("title")
        ):
            raise ValueError("legacy_paper_archive_identity")
        archive[identity] = record
    for card in cards:
        event = card.get("event", {})
        identity = card.get("card_id", event.get("subject_id", event.get("event_id", "")))
        if not identity.startswith("arxiv:"):
            continue
        if identity not in archive or identity in native:
            raise ValueError("legacy_paper_native_identity")
        event, record = card.get("event", {}), archive[identity]
        metadata = record["metadata"]
        if (
            event.get("subject_id", identity) != identity
            or event.get("arxiv_id") != metadata["identifier"]
            or event.get("version") != metadata["version"]
            or event.get("title") != record["title"]
        ):
            raise ValueError("legacy_paper_native_version")
        native[identity] = card
    failed = {}
    for row in legacy_analysis_failures(failures):
        identity = row.get("event_id", "")
        if identity in failed:
            raise ValueError("legacy_paper_duplicate_failure")
        failed[identity] = row
        if not identity.startswith("arxiv:"):
            continue
        if (
            identity not in archive
            or row.get("stage", "analysis") != "analysis"
            or not isinstance(row.get("error_type"), str)
            or not row["error_type"].strip()
            or type(row.get("retryable", False)) is not bool
        ):
            raise ValueError("legacy_paper_failure_identity")
    missing = set(archive) - set(native)
    if not missing <= set(failed):
        raise ValueError("legacy_paper_missing_decision_or_failure")
    # A publication record seals one version. Selecting by version first
    # would hide another row for the same paper under a different event ID.
    by_paper = {}
    for event in events:
        if event.get("source_type") == "arxiv":
            event_id = event.get("event_id")
            # An extra event must not hide behind a different arxiv_id when
            # its historical or native ID still claims the failed paper.
            claimed = (
                re.match(r"arxiv:([^:@]+)(?:@|:)", event_id) if isinstance(event_id, str) else None
            )
            identifiers = {event.get("arxiv_id")}
            if claimed:
                identifiers.add(claimed[1])
            for identifier in identifiers:
                by_paper.setdefault(identifier, []).append(event)
    for identity in missing:
        record = archive[identity]
        metadata = record["metadata"]
        evidence = by_paper.get(metadata["identifier"], [])
        if (
            len(evidence) != 1
            or evidence[0].get("arxiv_id") != metadata["identifier"]
            or evidence[0].get("version") != metadata["version"]
            or not isinstance(evidence[0].get("event_id"), str)
            or not evidence[0].get("event_id")
        ):
            raise ValueError("legacy_paper_failure_event_missing_or_duplicate")
        event = evidence[0]
        url = f"https://arxiv.org/abs/{metadata['identifier']}{metadata['version']}"
        # The archive replay verifies the original listing and abstract. Bind
        # the projected failure to that same announcement, never its older
        # submission date. Standalone callers with raw records have the native
        # announcement_date marker. Production callers pass the request basis.
        announcement = metadata.get("announcement_date")
        basis = (
            date_basis
            if date_basis is not None
            else ("announcement" if announcement is not None else "first_submission")
        )
        atom = metadata.get("atom_id")
        occurred = _paper_time(event.get("occurred_at"))
        if day is not None and occurred.date().isoformat() != day:
            raise ValueError("legacy_paper_failure_date")
        if basis == "announcement":
            valid = (
                metadata["version"] == "v1"
                and announcement == occurred.date().isoformat()
                and occurred.time() == datetime.min.time()
                and event.get("event_type") == "publication"
                and event.get("event_id") == f"{record['record_id']}:publication:{announcement}"
                and atom in (None, url)
            )
        elif basis == "first_submission":
            valid = (
                announcement is None
                and atom == url
                and event.get("event_type") == "first_submission"
                and occurred == _paper_time(metadata.get("published"))
                and _submission_id_matches(
                    event["event_id"], record["record_id"], identity, occurred
                )
            )
        else:
            raise ValueError("legacy_paper_failure_date_basis")
        if not valid:
            raise ValueError("legacy_paper_failure_date_or_identity")
        abstract = event.get("abstract")
        if (
            event.get("provenance") != "arxiv"
            or event.get("title") != record["title"]
            or event.get("url") != url
            or not isinstance(abstract, str)
            or not abstract.strip()
            or (
                abstract != record["content"]
                if "content" in record
                else hashlib.sha256(abstract.encode("utf-8")).hexdigest()
                != record.get("abstract_sha256")
            )
        ):
            raise ValueError("legacy_paper_failure_event_version")
    return {
        "archive_paper_ids": sorted(archive),
        "unscreened_failed_item_ids": sorted(missing),
        "selected_failed_item_ids": sorted(set(native) & set(failed)),
    }
