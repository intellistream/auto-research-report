from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from sage_vllm_daily.daily_report.merged_method import archived_scope_correction
from sage_vllm_daily.daily_report.reader_delivery import (
    bind_reader_review,
    replay_reader_review,
    review_passages,
)

_RECORD = "github:pull:team/runtime:100"
_BODY = "The old pause path uses support_pause_retention.\n\nThe test reused the external cache."
_NOTE = "Rework retention after review:\n- Add reset_cache to release_buffers().\n- Drop support_pause_retention."
_CODE = "engine.py\n@@ -1 +1 @@\n-def release_buffers():\n+def release_buffers(reset_cache=True):"
_BODY_ID = _RECORD + ":body:old"
_CODE_ID = _RECORD + ":files:head:patch:engine.py"
_COMMIT_ID = _RECORD + ":commit:pre_merge:note"


def test_scope_correction_requires_matching_merged_head_and_added_runtime_names():
    merged_at = datetime(2026, 11, 8, 12, tzinfo=timezone.utc)
    metadata = SimpleNamespace(status_observed="merged", head_sha="head", merged_at=merged_at)
    record = SimpleNamespace(metadata=metadata, record_id=_RECORD, material_ids=[_COMMIT_ID])
    note = SimpleNamespace(
        record_id=_RECORD,
        kind="commit",
        temporality="versioned_record",
        created_at=merged_at - timedelta(minutes=1),
        content=_NOTE,
        material_id=_COMMIT_ID,
    )
    materials = {_COMMIT_ID: note}
    cutoff = merged_at + timedelta(hours=1)
    section = [(_CODE_ID, _CODE)]
    assert archived_scope_correction(record, materials, "head", _BODY, section, cutoff) == (
        _COMMIT_ID,
        _NOTE,
    )
    assert archived_scope_correction(record, materials, "other", _BODY, section, cutoff) is None
    assert (
        archived_scope_correction(record, materials, "head", "Ordinary PR body", section, cutoff)
        is None
    )
    comments = [(_CODE_ID, "+# release_buffers calls reset_cache")]
    assert archived_scope_correction(record, materials, "head", _BODY, comments, cutoff) is None
    note.created_at = merged_at + timedelta(seconds=1)
    assert archived_scope_correction(record, materials, "head", _BODY, section, cutoff) is None


@pytest.mark.parametrize(
    "citations, expected",
    (
        (["p1"], "needs_revision"),
        (["p4"], "needs_revision"),
        (["p3", "p4"], "verified"),
    ),
)
def test_method_review_requires_current_code_while_earlier_test_keeps_its_own_source(
    citations, expected
):
    sources = {_BODY_ID: _BODY, _CODE_ID: _CODE, _COMMIT_ID: _NOTE}
    fields = {
        "title_zh": "释放缓冲区时可选择保留缓存",
        "problem": "旧暂停路径会清空外部缓存。",
        "optimization": "释放缓冲区时增加重置选项，默认清理缓存。",
        "effects_and_limits": "早期对照中选择保留后仍能复用外部缓存。",
    }
    _, catalog = review_passages(sources)
    verdict = {
        "fields": {
            field: {
                "ok": True,
                "citations": citations if field in {"title_zh", "optimization"} else ["p2"],
            }
            for field in fields
        },
        "key_facts": [
            {
                "kind": "result",
                "fact": fields["effects_and_limits"],
                "present": True,
                "citations": ["p2"],
                "display_refs": ["d4"],
            }
        ],
    }
    if expected != "verified":
        verdict["fields"]["optimization"].update(
            ok=False, note="Bring back the obsolete connector check."
        )
    result = bind_reader_review(verdict, fields, sources, catalog=catalog)
    assert result["status"] == expected
    assert result["fields"]["effects_and_limits"]["citations"] == [catalog["p2"]]
    if expected == "verified":
        replay_reader_review(result, fields, sources, current_provenance_check=True)
        verdict["fields"]["effects_and_limits"]["citations"].append("p1")
        rejected = bind_reader_review(verdict, fields, sources, catalog=catalog)
        assert rejected["status"] == "needs_revision"
        assert catalog["p1"] not in rejected["fields"]["effects_and_limits"]["repair_citations"]
        result["fields"]["effects_and_limits"]["citations"].append(catalog["p1"])
        with pytest.raises(ValueError, match="retired implementation"):
            replay_reader_review(result, fields, sources, current_provenance_check=True)
    else:
        method = result["fields"]["optimization"]
        assert method["repair_citations"] == [catalog["p3"], catalog["p4"]]
        assert method["unbound_note"] == "Bring back the obsolete connector check."
        assert method["unbound_note"] not in method["note"]
