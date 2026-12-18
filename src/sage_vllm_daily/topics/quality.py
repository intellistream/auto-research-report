"""Deterministic delivery gate over saved research evidence and review receipts.

This module does no retrieval or model calls. A reviewer status alone is not a
receipt: answers need cited sections and source-bound independent assessments.
"""

from .evidence_reading import BINDING_FAILURE_CODES, validate_excerpt_bindings

_STATUS = {
    "sufficient": ("generated", "approved"),
    "limited": ("generated", "needs_revision"),
    "insufficient": ("insufficient_evidence", "insufficient_evidence"),
    "unavailable": ("unavailable", "unavailable"),
}
_REASONS = {
    "no_papers": "本次通用研究需要论文，但未检索到论文材料。",
    "no_papers_read": "尚无通过原文切片校验的论文阅读证据。",
    "papers_not_cited_in_body": "已读论文尚未被核心研究正文有效引用并获得独立审阅支持。",
    "paper_reading_unavailable": "论文阅读核查未完成，不能视为论文证据充分。",
    "empty_synthesis": "摘要和正文未形成带有效来源的实质研究内容。",
    "invalid_citations": "研究内容包含缺失、未知或无原始摘录的来源引用。",
    "no_direct_evidence": "现有材料没有直接支持研究问题的来源。",
    "related_only_pr": "仅有背景相关 PR，不能代替直接回答问题的研究证据。",
    "question_unanswered": "部分研究问题尚无带来源且获独立审阅支持的正文回答。",
    "missing_output": "尚未完成所要求的比较、边界说明或验证方案，详见缺项。",
    "review_not_approved": "研究正文的独立审阅尚未通过或缺少来源绑定回执。",
    "source_limited": "部分来源不可用、检索被截断或仍有材料待核查。",
    "budget_exhausted": "本次研究已达到预算或时间上限，不能视为完整完成。",
    "source_unavailable": "检索来源失败，尚未形成可核查的研究结论。",
    "model_unavailable": "综合或审阅未完成，尚不能确认研究结论。",
    "local_repair_limited": "局部修补受限；研究正文已生成并保留，撤回的局部结果仍需复核。",
    "evidence_binding_failed": "模型返回的证据未通过本地原文绑定校验，不能用于研究结论。",
    "synthesis_skipped_no_verified_evidence": "没有可验证的已读证据，正文综合未发起。",
    "local_claims_need_review": "局部结果或引文待复核；失效引用已隔离，正文保留供审阅，未核实内容不能作为结论。",
}
# Consumers retain only the first eight issues. Keep causes ahead of symptoms.
_REASON_PRIORITY = (
    "model_unavailable",
    "local_repair_limited",
    "evidence_binding_failed",
    "synthesis_skipped_no_verified_evidence",
    "no_papers_read",
    "budget_exhausted",
    "source_unavailable",
    "local_claims_need_review",
    "no_papers",
)


def _text(value):
    return isinstance(value, str) and any(character.isalnum() for character in value)


def _ids(row):
    return row.get("sourceIds", [])


def _bound(row, allowed):
    ids = _ids(row)
    return bool(ids) and len(ids) == len(set(ids)) and set(ids) <= allowed


def _prose(row):
    return any(_text(paragraph) for paragraph in row.get("paragraphs", []))


_SAMPLING_REASONS = {
    "result_limit",
    "page_limit",
    "filtered_candidates",
    "irrelevant_candidates",
}


def _sampling_only(row):
    """Bounded retrieval and relevance filtering describe scope, not missing evidence."""
    if row.get("status") != "limited" or row.get("reasonCode") not in {
        None,
        "",
        *_SAMPLING_REASONS,
    }:
        return False
    queries = row.get("queries", [])
    if queries:
        return (
            row.get("reasonCode") in _SAMPLING_REASONS
            or any(_sampling_only(item) for item in queries)
        ) and all(_complete_receipt(item) or _sampling_only(item) for item in queries)
    return row.get("reasonCode") in _SAMPLING_REASONS


def _complete_receipt(row):
    return (
        row.get("status") == "complete"
        and row.get("reasonCode") in {None, "", "complete"}
        and all(_complete_receipt(item) for item in row.get("queries", []))
    )


def _verified_readings(report):
    """Recheck exact slices; metadata flags and receipt counts are not evidence."""
    papers = report.get("papers", [])
    records = report.get("evidenceReadings")
    if records is None:
        records = [
            {
                key: row[key]
                for key in (
                    "sourceId",
                    "readDepth",
                    "relevance",
                    "readStatus",
                    "excerpts",
                    "limitations",
                )
                if key in row
            }
            for row in papers
            if "sourceId" in row
        ]
    try:
        readings = validate_excerpt_bindings(records, papers, report.get("pullRequests", []))
    except ValueError:
        return []
    return [row for row in readings if row["readStatus"] == "read"]


def _review(report):
    synthesis = report.get("researchSynthesis", {})
    return synthesis.get("review", report.get("review", {}))


def _review_status(review):
    # Keep repeated application stable without discarding the original receipt.
    return review.get("evidenceReviewStatus", review.get("status"))


def _coverage(question_id, sections, assessments, direct, allowed, *, single=False):
    matches = [row for row in assessments if row.get("questionId") == question_id]
    assessment = matches[0] if len(matches) == 1 else {}
    indexes = [
        index
        for index, section in enumerate(sections)
        if _prose(section)
        and _bound(section, allowed)
        and (
            question_id in section.get("questionIds", [])
            or index in assessment.get("sectionIndexes", [])
            or (single and not section.get("questionIds"))
        )
    ]
    sources = sorted({source for index in indexes for source in _ids(sections[index])})
    supported = (
        assessment.get("verdict") == "supported"
        and _bound(assessment, allowed)
        and set(sources) <= set(_ids(assessment))
    )
    if not set(sources) & direct:
        reason = "no_direct_evidence"
    elif not supported:
        reason = "review_not_approved"
    else:
        reason = "answered"
    return {
        "questionId": question_id,
        "status": "answered" if reason == "answered" else "unanswered",
        "sourceIds": sources,
        "sectionIndexes": indexes,
        "reasonCode": reason,
    }


def evaluate_research_quality(report: dict, *, requires_papers: bool = True) -> dict:
    """Return quality v1 without mutating report or trusting model success flags.

    ``requires_papers`` is caller policy, never read from model-produced plans.
    Question assessments use questionId/verdict/sourceIds/sectionIndexes; sections
    can also declare questionIds. Requested outputs use the same bindings in
    review.requirementAssessments (requirementId). Section indexes are zero based.
    """
    papers = report.get("papers", [])
    prs = report.get("pullRequests", [])
    readings = _verified_readings(report)
    verified_read_sources = {row["sourceId"] for row in readings}
    paper_ids = {row.get("id") for row in papers}
    read_papers = {
        row["sourceId"]
        for row in readings
        if row["sourceId"] in paper_ids
        and row["readDepth"] in {"abstract_only", "full_text_sections"}
    }
    sources = {
        row["id"]: row
        for row in [*papers, *prs]
        if row.get("id") and (_text(row.get("summary")) or _text(row.get("abstract")))
    }
    references = {row["id"] for row in report.get("references", []) if row.get("id")}
    # Collected PR author material stays available for display and PR review;
    # research prose and assessments require verified readings for every source.
    allowed = sources.keys() & references & verified_read_sources
    sections = report.get("sections", [])
    cited = {source for section in sections for source in _ids(section)}
    cited.update(report.get("abstractSourceIds", []))
    relevance = {
        row["sourceId"]: row.get("relevance")
        for row in [*report.get("prProgress", []), *report.get("prDecisions", [])]
        if row.get("sourceId")
    }
    direct, related = set(), set()
    pr_ids = {row.get("id") for row in prs}
    pr_coverage = report.get("prCoverage", {})
    for row in [*papers, *prs]:
        source_id = row.get("id")
        kind = relevance.get(source_id, row.get("relevance"))
        if kind is None and row in papers and source_id in cited:
            kind = "direct"
        if (
            kind is None
            and source_id in pr_ids
            and prs
            and pr_coverage.get("direct") == 0
            and pr_coverage.get("related") == len(prs)
        ):
            kind = "related"
        if source_id in sources:
            if kind == "direct" and not (
                requires_papers and source_id in paper_ids and source_id not in read_papers
            ):
                direct.add(source_id)
            elif kind == "related":
                related.add(source_id)

    abstract = report.get("abstract", "")
    abstract_bound = _text(abstract) and _bound(
        {"sourceIds": report.get("abstractSourceIds", [])}, allowed
    )
    body = bool(abstract_bound or any(_prose(row) and _bound(row, allowed) for row in sections))
    # Body presence and evidentiary approval are separate. Explicitly retained
    # prose stays visible even when one section has no valid citation left.
    body |= bool(report.get("needsReview")) and bool(
        _text(abstract) or any(_prose(row) for row in sections)
    )
    review = _review(report)
    review_status = _review_status(review)
    outer_review = report.get("review", {})
    outer_status = _review_status(outer_review)
    assessments = review.get("questionAssessments", [])
    plan = report.get("queryPlan", {})
    questions = plan.get("questions") or [
        {"id": f"q{index}", "required": True}
        for index, _ in enumerate(report.get("researchQuestions", []), 1)
    ]
    question_coverage = [
        _coverage(
            question["id"], sections, assessments, direct, allowed, single=len(questions) == 1
        )
        for question in questions
    ]
    core_citations = set(report.get("abstractSourceIds", [])) if abstract_bound else set()
    core_citations.update(
        source_id
        for section in sections
        if _prose(section) and _bound(section, allowed)
        for source_id in _ids(section)
    )
    supported_papers = set()
    for assessment in [*assessments, *review.get("requirementAssessments", [])]:
        indexes = assessment.get("sectionIndexes", [])
        if (
            assessment.get("verdict") == "supported"
            and _bound(assessment, allowed)
            and indexes
            and all(
                type(index) is int
                and 0 <= index < len(sections)
                and _prose(sections[index])
                and _bound(sections[index], allowed)
                for index in indexes
            )
            and all(set(_ids(sections[index])) <= set(_ids(assessment)) for index in indexes)
        ):
            supported_papers.update(set(_ids(assessment)) & read_papers & core_citations)
    missing, reasons = [], []

    def fail(requirement, code):
        if requirement not in missing:
            missing.append(requirement)
        if code not in reasons:
            reasons.append(code)

    if requires_papers and not papers:
        fail("papers", "no_papers")
    if requires_papers:
        if not read_papers:
            fail("papers_read", "no_papers_read")
        elif not supported_papers:
            fail("papers_cited_in_body", "papers_not_cited_in_body")
        if report.get("paperReview", {}).get("status") == "unavailable":
            fail("paper_reading_review", "paper_reading_unavailable")
    if not body:
        fail("substantive_body", "empty_synthesis")
    if not direct:
        fail("direct_evidence", "related_only_pr" if related and prs else "no_direct_evidence")
    # A reference entry alone cannot make an unknown ID into retrieved evidence.
    statements = [
        *sections,
        *report.get("taxonomy", []),
        *report.get("gaps", []),
        *(row for table in report.get("comparisonTables", []) for row in table.get("rows", [])),
    ]
    if any(not _bound(row, allowed) for row in statements) or (
        report.get("abstractSourceIds") and not abstract_bound
    ):
        fail("valid_citations", "invalid_citations")
    if not questions:
        fail("research_questions", "question_unanswered")
    for question, item in zip(questions, question_coverage):
        if question.get("required", True) and item["status"] != "answered":
            fail(f"question:{item['questionId']}", "question_unanswered")
    for output in plan.get("requestedOutputs", report.get("requestedOutputs", [])):
        output_assessments = [
            {**row, "questionId": row.get("requirementId")}
            for row in review.get("requirementAssessments", [])
        ]
        covered = _coverage(output, sections, output_assessments, direct, allowed)
        if covered["status"] != "answered":
            fail(output, "missing_output")
    reviewer_issues = [
        issue
        for receipt in (review, outer_review)
        for issue in receipt.get("issues", [])
        if issue.get("origin") != "quality_gate"
    ]
    reviewed_answer = any(item["status"] == "answered" for item in question_coverage)
    if (
        review_status != "approved"
        or outer_status not in {None, "approved"}
        or any(receipt.get("approved") is False for receipt in (review, outer_review))
        or reviewer_issues
        or not reviewed_answer
    ):
        fail("independent_review", "review_not_approved")

    coverage = report.get("coverage", {}).get("sources", [])
    source_failed = any(
        row.get("status") in {"unavailable", "failed", "error"}
        for source in coverage
        for row in [source, *source.get("queries", [])]
    )
    source_limited = any(not _complete_receipt(row) and not _sampling_only(row) for row in coverage)
    coverage_warnings = [
        {
            **{
                key: row[key]
                for key in ("source", "repository", "returned", "total", "queries")
                if key in row
            },
            "reasonCode": "result_limit",
            "notice": "检索采用有界采样，不代表穷尽覆盖。",
        }
        for row in coverage
        if row.get("status") == "limited" and _sampling_only(row)
    ]
    source_limited |= bool(report.get("prCoverage", {}).get("pending"))
    stop = report.get("researchProcess", {}).get("stopReason")
    synthesis = report.get("researchSynthesis", {})
    synthesis_state = synthesis.get("evidenceSynthesisStatus", synthesis.get("status"))
    if synthesis_state in {"needs_revision", "rejected", "insufficient_evidence", "limited"}:
        fail("research_synthesis", "review_not_approved")
    budget_exhausted = stop in {"deadline", "budget_exhausted", "budget_limit", "model_call_limit"}
    budget_exhausted |= synthesis_state == "budget_exhausted"
    process = report.get("researchProcess", {})
    skipped = stop == "synthesis_skipped_no_verified_evidence"
    binding_failed = stop == "citation_error" or (
        not read_papers
        and any(
            row.get("reasonCode") in BINDING_FAILURE_CODES
            for row in report.get("evidenceReadings", [])
        )
    )
    local_failure = skipped or binding_failed
    model_failed = not local_failure and (
        any(state in {"unavailable", "failed", "error"} for state in (review_status, outer_status))
        or stop
        in {
            "model_unavailable",
            "review_unavailable",
            "synthesis_unavailable",
            "citation_error",
        }
        or synthesis_state in {"unavailable", "failed", "error"}
    )
    # A successful schema receipt and a local citation failure are different
    # events. Preserve real failed calls even if evidence binding also failed.
    failed_calls = [
        row
        for row in [*process.get("modelCalls", []), *process.get("modelAttempts", [])]
        if row.get("status")
        in {
            "failed",
            "error",
            "unavailable",
            "budget_exceeded",
            "budget_exhausted",
            "remote_protocol_error",
            "transport_error",
        }
    ]
    model_failed |= any(
        row.get("reasonCode") == "evidence_reading_model_unavailable"
        for row in report.get("evidenceReadings", [])
    )
    local_repair_only = (
        body
        and bool(failed_calls)
        and all(
            (row.get("stage") or row.get("card_id")) == "topic-research-local-repair"
            for row in failed_calls
        )
        and not model_failed
    )
    model_failed |= bool(failed_calls)
    if binding_failed:
        fail("verified_evidence", "evidence_binding_failed")
    if skipped:
        fail("research_synthesis", "synthesis_skipped_no_verified_evidence")
    if source_limited:
        fail("complete_sources", "source_limited")
    if report.get("needsReview") or report.get("withdrawnClaims"):
        fail("local_claim_review", "local_claims_need_review")
    if budget_exhausted:
        fail("research_budget", "budget_exhausted")
    if source_failed:
        reasons.append("source_unavailable")
    if model_failed:
        fail(
            "research_synthesis",
            "local_repair_limited" if local_repair_only else "model_unavailable",
        )

    hard_failure = not body or not direct or (requires_papers and not papers)
    if body and missing:
        status = "limited"
    elif (hard_failure or not reviewed_answer) and (
        source_failed or model_failed or budget_exhausted or local_failure
    ):
        status = "unavailable"
    elif hard_failure:
        status = "insufficient"
    elif missing:
        status = "limited"
    else:
        status = "sufficient"
    actions = []
    if status != "sufficient":
        if source_failed or model_failed or budget_exhausted:
            actions.append({"action": "retry_later", "label": "稍后可手动重新发起研究"})
        if "no_papers" in reasons or not direct:
            actions.extend(
                [
                    {"action": "adjust_terms", "label": "调整检索词草稿"},
                    {"action": "expand_days", "label": "扩大检索时间范围草稿"},
                ]
            )
        elif missing:
            actions.append({"action": "adjust_terms", "label": "围绕缺项调整检索词草稿"})
    return {
        "version": 1,
        "status": status,
        "bodyProduced": body,
        "questionCoverage": question_coverage,
        "evidence": {
            "papersRetrieved": len(papers),
            "papersRead": len(read_papers),
            "directSources": len(direct),
            "relatedSources": len(related),
        },
        "missingRequirements": missing,
        "reasonCodes": [code for code in _REASON_PRIORITY if code in reasons]
        + [code for code in dict.fromkeys(reasons) if code not in _REASON_PRIORITY],
        "nextActions": actions,
        "coverageWarnings": coverage_warnings,
        "local_claims_need_review": report.get("needsReview", []),
    }


def apply_research_quality(report: dict, *, requires_papers: bool = True) -> dict:
    """Apply compatibility statuses in place; preserve all collected material."""
    quality = evaluate_research_quality(report, requires_papers=requires_papers)
    synthesis_status, review_status = _STATUS[quality["status"]]
    if report.get("synthesisBoundary") == "synthesis_unavailable":
        # A useful local evidence digest is not a successful model synthesis.
        synthesis_status, review_status = "unavailable", "unavailable"
    report["researchContractVersion"] = 1
    report["quality"] = quality
    report["synthesisStatus"] = synthesis_status
    review = report.setdefault("review", {})
    review.setdefault("evidenceReviewStatus", review.get("status", "missing"))
    review["status"] = review_status
    synthesis = report.setdefault("researchSynthesis", {})
    synthesis.setdefault("evidenceSynthesisStatus", synthesis.get("status", "missing"))
    synthesis["status"] = synthesis_status
    issues = review.setdefault("issues", [])
    for code in quality["reasonCodes"]:
        issue = {
            "kind": "missing_evidence",
            "claim": "研究质量门禁",
            "reason": _REASONS[code],
            "sourceIds": [],
            "reasonCode": code,
            "origin": "quality_gate",
        }
        if issue not in issues:
            issues.append(issue)
    if quality["status"] != "sufficient":
        review["notice"] = "研究质量门禁：" + "；".join(
            _REASONS[code] for code in quality["reasonCodes"]
        )
    return report
