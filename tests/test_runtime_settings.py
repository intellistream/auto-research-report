import json

import pytest

from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.reader_delivery import (
    bind_reader_review,
    replay_reader_review,
    review_passages,
)
from sage_vllm_daily.daily_report.runtime_settings import runtime_setting

_DIFF = "github:pull:org/repo:17:files:head:hash:vllm/worker.py"
_POLL_PATCH = (
    "@@ -5,1 +5,2 @@\n+NOTIFY_POLL_INTERVAL_S = 2.0\n\n"
    "@@ -12,1 +13,3 @@\n+    if elapsed >= NOTIFY_POLL_INTERVAL_S:\n"
    "+        if notify_socket.poll(timeout=0):\n+            consume()"
)
_BODY = "github:pull:org/repo:17:body:body"
_ROW_PATCH = (
    "@@ -1,2 +1,3 @@\n MAX_ROWS = 16\n+# Current hardware constraints\n"
    "@@ -32,2 +33,6 @@\n"
    "+    # In regular decode, steps wider than\n"
    "+    # min(configured_width, MAX_ROWS) use the generic path.\n"
    "     rows = min(MAX_ROWS, configured_width)\n"
    "+    use_supported_widths(rows)\n"
)
_ROW_BODY = (
    "Eligibility requires:\n- one regular-decode row per request;\n- launch width no greater than 16.\n\n"
    "Measurements were recorded on the earlier revision with an 8-row limit.\n\n"
    "Regular decode previously accepted launch width no greater than 8."
)


@pytest.mark.parametrize(
    ("method", "expected"),
    (
        ("读端最多每秒轮询一次通知。", "读端最多每 2 秒轮询一次通知。"),
        ("读端每隔一秒检查一次。", "读端最多每 2 秒检查一次。"),
        ("读端最多每 2000 毫秒轮询一次。", None),
    ),
)
def test_poll_duration_uses_the_added_constant_and_its_comparison(method, expected):
    issue = runtime_setting(method, {_DIFF: _POLL_PATCH})
    assert issue.corrected_method == expected
    assert all(_POLL_PATCH[ref["start"] : ref["end"]] == ref["quote"] for ref in issue.citations)


def test_timeout_duration_requires_a_unique_same_path_guard():
    patch = (
        "@@ -1,2 +1,5 @@\n+FETCH_TIMEOUT_MS = 1500\n"
        "+if elapsed_ms >= FETCH_TIMEOUT_MS:\n+    raise TimeoutError()"
    )
    method = "把超时设为 3 秒，超时后退回原路径。"
    result = runtime_setting(method, {_DIFF: patch})
    assert result.corrected_method == "把超时设为 1.5 秒，超时后退回原路径。"
    assert runtime_setting(method, {_DIFF: patch + "\n+RECOVERY_TIMEOUT_S = 5"}) is None
    assert runtime_setting(method, {_DIFF: patch.replace("elapsed_ms", "elapsed")}) is None
    assert (
        runtime_setting(method, {_DIFF: patch.replace("raise TimeoutError()", "do_more_work()")})
        is None
    )


@pytest.mark.parametrize(
    ("method", "patch", "source_id"),
    (
        ("实验中每秒轮询一次。", _POLL_PATCH, _DIFF),
        ("读端每秒轮询一次，另一读端每两秒轮询一次。", _POLL_PATCH, _DIFF),
        ("读端每秒轮询一次。", _POLL_PATCH.replace(">= NOTIFY_POLL_INTERVAL_S", ">= other"), _DIFF),
        ("读端每秒轮询一次。", _POLL_PATCH, _DIFF.replace("vllm/", "tests/")),
    ),
)
def test_unrelated_or_ambiguous_durations_are_left_to_the_normal_review(method, patch, source_id):
    assert runtime_setting(method, {source_id: patch}) is None


def test_scoped_current_count_binds_definition_applied_use_and_author_confirmation():
    sources = {_BODY: _ROW_BODY, _DIFF: _ROW_PATCH}
    method = "普通解码接入新路径，启动宽度不超过八行。配置推测解码时仍沿用验证路径。"
    issue = runtime_setting(method, sources)
    assert issue.kind == "integer_limit"
    assert issue.corrected_method == method.replace("八行", " 16 行")
    assert [row["source_id"] for row in issue.citations] == [_DIFF, _DIFF, _DIFF, _BODY]
    assert all(
        sources[row["source_id"]][row["start"] : row["end"]] == row["quote"]
        for row in issue.citations
    )
    assert runtime_setting(issue.corrected_method, sources).corrected_method is None


def test_current_count_uses_the_same_contract_for_prefill_request_limits():
    patch = _ROW_PATCH.replace("MAX_ROWS", "MAX_PREFILL_REQUESTS").replace(
        "    rows", "    requests"
    )
    patch = patch.replace("regular decode, steps wider than", "prefill, requests are capped at")
    body = "In prefill, the scheduler admits at most 16 requests."
    method = "预填充每步最多 8 个请求。"
    assert (
        runtime_setting(method, {_BODY: body, _DIFF: patch}).corrected_method
        == "预填充每步最多 16 个请求。"
    )


@pytest.mark.parametrize(
    ("method", "patch", "body"),
    (
        ("普通解码在旧版测试中最多八行。", _ROW_PATCH, _ROW_BODY),
        ("普通解码最多八行，推测验证另走旧路径。", _ROW_PATCH, _ROW_BODY),
        ("推测验证启动宽度最多八行。", _ROW_PATCH, _ROW_BODY),
        (
            "普通解码启动宽度最多八行。",
            _ROW_PATCH.replace(" MAX_ROWS = 16", "-MAX_ROWS = 16"),
            _ROW_BODY,
        ),
        (
            "普通解码启动宽度最多八行。",
            _ROW_PATCH.replace(" rows = min", " count = min"),
            _ROW_BODY,
        ),
        ("普通解码启动宽度最多八行。", _ROW_PATCH.replace("wider than", "bypasses"), _ROW_BODY),
        ("普通解码启动宽度最多八行。", _ROW_PATCH + "\n MAX_ROWS = 8", _ROW_BODY),
        (
            "普通解码启动宽度最多八行。",
            _ROW_PATCH,
            "Regular decode uses another route. Spec verification has launch width no greater than 16.",
        ),
        (
            "普通解码启动宽度最多八行。",
            _ROW_PATCH,
            "The earlier regular-decode benchmark used launch width no greater than 16.",
        ),
        (
            "普通解码启动宽度最多八行。",
            _ROW_PATCH,
            "Regular decode permits launch width no greater than 16 in the prior benchmark.",
        ),
    ),
)
def test_current_count_leaves_other_modes_historical_limits_and_ambiguous_evidence_unchanged(
    method, patch, body
):
    assert runtime_setting(method, {_BODY: body, _DIFF: patch}) is None


def test_count_limit_does_not_join_two_files_or_another_pr():
    declaration, usage = _ROW_PATCH.rsplit("@@ -32", 1)
    method = "普通解码启动宽度最多八行。"
    split = {
        _BODY: _ROW_BODY,
        _DIFF: declaration,
        _DIFF.replace("worker.py", "config.py"): "@@ -32" + usage,
    }
    assert runtime_setting(method, split) is None
    assert (
        runtime_setting(method, {_BODY.replace(":17:", ":19:"): _ROW_BODY, _DIFF: _ROW_PATCH})
        is None
    )


def test_reader_rechecks_the_current_setting_without_reassigning_the_measured_duration():
    sources = {
        "body": "The reader checks once per second. A 1s test observed no memory growth.",
        _DIFF: _POLL_PATCH,
    }
    fields = {
        "title_zh": "定期处理积压通知",
        "problem": "读端持续忙碌时，通知一直排队。",
        "optimization": "读端在处理数据时最多每秒轮询一次通知。",
        "effects_and_limits": "作者按一秒的间隔验证，内存没有继续增长。",
    }
    fixed = "读端在处理数据时最多每 2 秒轮询一次通知。"
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "citations": ["p1"],
                "display_refs": ["d4"],
                "fact": fields["effects_and_limits"],
            }
        ],
    }
    _, catalog = review_passages(sources)
    old = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert old["status"] == "needs_revision" and not old["fields"]["optimization"]["ok"]
    old["status"] = "verified"
    old["fields"]["optimization"]["ok"] = True
    with pytest.raises(ValueError, match="applied runtime setting"):
        replay_reader_review(old, fields, sources, current_provenance_check=True)

    class Reviewer(ModelGenerator):
        def _generate(self, prompt, payload, identity, **kwargs):
            assert prompt == "reader_delivery_review"
            assert payload["fields"] == {**fields, "optimization": fixed}
            assert payload["applied_runtime_setting"]["source_refs"] == ["p2", "p3"]
            return json.dumps(reply)

    final, receipt = Reviewer(None).audit_reader_entry("case", fields, sources)
    assert receipt["status"] == "verified"
    assert final == {**fields, "optimization": fixed}
    replay_reader_review(receipt, final, sources, current_provenance_check=True)
