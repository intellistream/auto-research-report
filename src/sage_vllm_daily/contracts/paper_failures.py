"""Pure, portable attribution of legacy paper analysis failures before selection.

A failed-event display placeholder is never evidence of a keep decision. Callers
provide the sealed archive, original native Cards, events and failure ledger.
The standalone deployment gate mirrors this exact rule and reopens those files.
"""

import re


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


def legacy_paper_failure_scope(records, cards, events, failures):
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
    for identity in missing:
        record = archive[identity]
        metadata = record["metadata"]
        evidence = [
            event
            for event in events
            if event.get("source_type") == "arxiv"
            and f"arxiv:{event.get('arxiv_id')}@{event.get('version')}" == identity
        ]
        if len(evidence) != 1:
            raise ValueError("legacy_paper_failure_event_missing_or_duplicate")
        event = evidence[0]
        url = f"https://arxiv.org/abs/{metadata['identifier']}{metadata['version']}"
        if (
            event.get("provenance") != "arxiv"
            or event.get("title") != record["title"]
            or event.get("url") != url
            or metadata.get("atom_id", url) != url
        ):
            raise ValueError("legacy_paper_failure_event_version")
    return {
        "archive_paper_ids": sorted(archive),
        "unscreened_failed_item_ids": sorted(missing),
        "selected_failed_item_ids": sorted(set(native) & set(failed)),
    }
