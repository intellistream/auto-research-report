"""Recovery routing is determined by the failed stage, never by repeated search."""

from sage_vllm_daily.schemas import ReviewIssue, card_pull_request


def writing_recovery(card, error_code):
    issues = []
    route = "human"
    reason = "保留失败材料，检查对应生产阶段；不能用搜索替代诊断。"
    if error_code in {"missing_primary_evidence", "incomplete_evidence"}:
        route = "search"
        reason = "原始材料缺失或截断；补齐后必须重新经过上游分析审查，旧正文凭据失效。"
        hints = {
            "pr_body": "pr_body",
            "diff": "diff",
            "review_comment": "pr_review_comments",
            "issue_comment": "pr_issue_comments",
            "arxiv_abstract": "paper_meta",
            "arxiv_section": "paper_sections",
            "arxiv_table": "paper_tables",
        }
        targets = (
            [
                (hints[item.source_type], item.locator)
                for item in card.evidence_items
                if item.truncated
            ]
            if error_code == "incomplete_evidence"
            else []
        )
        if not targets:
            targets = [("pr_body" if card_pull_request(card) else "paper_sections", "主来源正文")]
        for index, (hint, locator) in enumerate(dict.fromkeys(targets)):
            issues.append(
                ReviewIssue(
                    issue_id=f"writing-source-{index}",
                    card_id=card.card_id,
                    field="mechanism",
                    claim=f"补齐原始材料：{locator}",
                    reason=reason,
                    issue_type="evidence_gap",
                    target="search",
                    search_hint=hint,
                    severity="blocker",
                    source="rule",
                ).model_dump(mode="json")
            )
    elif error_code in {"semantic_rejected", "source_coverage_rejected", "source_coverage_unbound"}:
        route, reason = (
            "research",
            "原材料已提供；按拒绝目标修复事实或补齐遗漏，审稿误判须复核，禁止重复搜索。",
        )
    elif error_code in {
        "ValidationError",
        "JSONDecodeError",
        "semantic_coverage_missing",
        "unknown_source_alias",
        "unseen_review_span",
        "semantic_source_binding",
        "source_coverage_protocol",
        "source_coverage_unknown_unit",
        "untranslated_narrative",
        "unknown_span",
        "span_only_reference_required",
        "global_context_forbidden",
        "object_scope_mismatch",
        "packet_span_missing",
        "catalog_source_binding",
        "missing_unit_identity",
        "span_collision",
        "behavior_role_required",
        "object_review_coverage",
        "object_review_unknown_field",
        "translation_scope_mismatch",
        "translation_identifier_changed",
    }:
        route, reason = "protocol", "检查结构、别名、引用与审查协议；不属于原材料缺口。"
    elif error_code in {"unsupported_table", "unused_context"}:
        route, reason = "parser", "保留完整材料，修复表格或条件解析，不重复采集相同来源。"
    elif error_code in {
        "BudgetExceeded",
        "call_budget_exceeded",
        "source_budget_exceeded",
        "span_catalog_budget",
    }:
        route, reason = "budget", "预算不足；调整有界处理方案，不能靠搜索绕过预算。"
    return {
        "route": route,
        "reason": reason,
        "search_issues": issues,
        "requires_upstream_review": bool(issues),
    }
