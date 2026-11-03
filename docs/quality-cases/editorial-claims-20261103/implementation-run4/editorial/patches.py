"""Apply one scoped patch after structural closure; semantic review stays open."""

import hashlib
import json
import unicodedata

from sage_vllm_daily.contracts.editorial import (
    CoverageRequirement,
    EditorialDocument,
    EditorialIssue,
    ScopedPatch,
    SourceCatalog,
)
from sage_vllm_daily.editorial.validation import validate_document


def document_digest(document: EditorialDocument) -> str:
    data = json.dumps(
        document.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _normalized(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def apply_patch(
    document: EditorialDocument,
    patch: ScopedPatch,
    requirements: list[CoverageRequirement],
    catalog: SourceCatalog,
    issues: list[EditorialIssue],
) -> EditorialDocument:
    if patch.expected_digest != document_digest(document):
        raise ValueError("stale document digest")
    if patch.target_field not in document.fields:
        raise ValueError("unknown target field")
    if _normalized(document.fields[patch.target_field].text) == _normalized(patch.replacement.text):
        raise ValueError("no_progress: unchanged text")
    current = validate_document(document, requirements, catalog)
    current_by_id = {issue.issue_id: issue for issue in current.issues}
    supplied = {issue.issue_id: issue for issue in issues}
    for issue_id in patch.issue_ids:
        issue = supplied.get(issue_id)
        if issue is None or issue.target_field != patch.target_field:
            raise ValueError("unknown issue or issue outside patch target")
        if current_by_id.get(issue_id) != issue:
            raise ValueError("issue cannot be closed by structural checks")
    candidate = document.model_copy(deep=True)
    candidate.fields[patch.target_field] = patch.replacement.model_copy(deep=True)
    candidate.revision += 1
    after = validate_document(candidate, requirements, catalog)
    after_ids = {issue.issue_id for issue in after.issues}
    if after_ids.intersection(patch.issue_ids):
        raise ValueError("no_progress: required issue still open")
    if after_ids.difference(current_by_id):
        raise ValueError("regression: new structural issue")
    if any(issue.target_field == patch.target_field for issue in after.issues):
        raise ValueError("no_progress: target still has unmet requirements")
    return candidate
