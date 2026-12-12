"""Portable guards for retaining honest source-bound reader drafts."""

import re

READER_FILE_PATH = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z_][A-Za-z0-9_.-]*[/\\])+([A-Za-z_][A-Za-z0-9_.-]*\.[A-Za-z]+)(?![A-Za-z0-9_])"
)
READER_EXCEPTION_DETAIL = re.compile(
    r"(?<![A-Za-z0-9_])([A-Z][A-Za-z]*(?:Error|Exception))(?![A-Za-z0-9_])\s*[:：(]\s*[^\u3400-\u9fff，。；：\n]+"
)
READER_INTERNAL_DIAGNOSTIC = re.compile(
    r"(?<![A-Za-z0-9_])(?:reader_[a-z_]+|hybrid_[a-z_]+|paper_selection_[a-z_]+|priority_selection_skipped|budget[:：]\s*(?:tokens?|seconds?|tool_calls?)\s+limit reached)(?![A-Za-z0-9_])"
)


def reader_content_issue(text):
    """Evidence cannot authorize implementation coordinates or raw diagnostics."""
    if not isinstance(text, str):
        return None
    # A readable source URL is not a leaked local implementation coordinate.
    text = re.sub(r"https?://[^\s<>\u3400-\u9fff，。；：]+", "", text)
    if (
        READER_FILE_PATH.search(text)
        or READER_EXCEPTION_DETAIL.search(text)
        or re.search(r"Traceback \(most recent call last\)|File [\"'].*?, line \d+", text)
    ):
        return "源码路径、原始报错和堆栈不能进入读者正文，请改成可读的行为说明。"
    if READER_INTERNAL_DIAGNOSTIC.search(text):
        return "内部诊断信息不能进入读者正文。"
    return None


def confirmed_fact_conflict(record):
    """A known false current assertion cannot be retained as a written draft."""
    receipt = record.get("receipt") or {}
    codes = {
        "number_mismatch",
        "fact_conflict",
        "overclaim",
        "reader_review_metric_fact",
        "reader_review_source_mismatch",
        "source_mismatch",
        "device_mismatch",
        "direction_mismatch",
    }
    if receipt.get("reason", "").split(":", 1)[0] in codes:
        return True
    rows = [
        *receipt.get("fields", {}).values(),
        *receipt.get("key_facts", []),
        *receipt.get("claim_checks", []),
        *receipt.get("diagnostics", []),
    ]
    return any(
        row.get("diagnostic_code", row.get("code")) in codes
        or row.get("category") == "fact_conflict"
        and row.get("verdict") in {"failed", "contradicted"}
        for row in rows
    ) or any(
        row.get("verdict") == "contradicted"
        for row in receipt.get("paper_relations", {}).get("checks", {}).values()
    )
