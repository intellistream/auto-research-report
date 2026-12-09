"""Render only public verification receipts while preserving evidence links."""

from copy import deepcopy
from pathlib import Path

import httpx
import pytest

from sage_vllm_daily.topics import query, verification
from sage_vllm_daily.topics.pdf import render_pdf
from sage_vllm_daily.topics.report_title import fallback_short_title
from sage_vllm_daily.topics.reports import html_report, query_process_sections


@pytest.fixture(autouse=True)
def isolate_legacy_pr_replay(monkeypatch):
    monkeypatch.setattr(query, "read_evidence", lambda *args, **kwargs: [])
    # These PR-only cases inject object() as their model; A4's new full replay
    # exercises the actual counted title call instead.
    monkeypatch.setattr(
        query,
        "generate_short_title",
        lambda report, *args, **kwargs: (
            fallback_short_title(report["query"]),
            {"status": "fallback", "reason": "legacy_fixture"},
        ),
    )


def workflow_report():
    paper = {
        "id": "paper-one",
        "title": "Cache migration",
        "url": "https://arxiv.org/abs/2611.00001",
        "publishedAt": "2026-11-20T16:00:00Z",
        "summary": "The abstract studies cache migration.",
    }
    pr = {
        "id": "pr-one",
        "title": "Restore cache metadata",
        "url": "https://github.com/vllm-project/vllm/pull/100",
        "repository": "vllm-project/vllm",
        "number": 100,
        "state": "merged",
        "event": "merged",
        "eventAt": "2026-11-21T17:00:00Z",
        "summary": "The author describes metadata restoration.",
    }
    return {
        "title": "KV 缓存调研报告",
        "query": "KV cache",
        "revision": 1,
        "version": "a" * 64,
        "asOf": "2026-11-22",
        "abstract": "本报告比较缓存迁移的研究与工程证据。",
        "researchQuestions": ["迁移成本如何影响缓存复用？"],
        "methodology": {
            "type": "按需调研",
            "searchDate": "2026-11-22",
            "scope": "arXiv 与 vLLM",
            "searchStrategy": "KV cache",
            "synthesis": "按来源比较",
            "inclusionCriteria": ["主题相关"],
            "exclusionCriteria": ["重复条目"],
        },
        "publication": {"notice": "研究假设以本次证据为依据。"},
        "coverage": {
            "startDate": "2026-10-24",
            "endDate": "2026-11-22",
            "searchTerms": ["KV cache"],
            "sources": [],
        },
        "synthesisStatus": "generated",
        "papers": [paper],
        "pullRequests": [pr],
        "sections": [
            {
                "id": "finding-one",
                "title": "缓存迁移",
                "paragraphs": ["原文报告了有条件的缓存迁移结果。"],
                "sourceIds": ["paper-one"],
            }
        ],
        "taxonomy": [],
        "gaps": [
            {
                "id": "gap-one",
                "title": "迁移代价",
                "status": "待验证假设",
                "observation": "已有测量的硬件范围有限。",
                "question": "跨设备的迁移代价如何变化？",
                "validation": "固定请求分布，比较不同设备上的尾时延。",
                "sourceIds": ["paper-one"],
            }
        ],
        "references": [{**paper, "kind": "paper", "evidenceLevel": "预印本摘要", "year": 2026}],
        "limitations": ["本次依据摘要和作者说明进行综合。"],
    }


def with_verification(report):
    report = deepcopy(report)
    pr = report["pullRequests"][0]
    report["prProgress"] = [
        {
            "sourceId": pr["id"],
            "sourceIds": [pr["id"]],
            "title": pr["title"],
            "problem": "重复请求后需要恢复缓存元数据。",
            "optimization": "复用已保存的缓存元数据。",
            "effects_and_limits": "作者说明覆盖元数据恢复，跨设备性能仍待验证。",
            "status": "reviewed",
        }
    ]
    issue = {
        "kind": "overstated_gap",
        "claim": "<script>尚无缓存迁移研究</script>",
        "reason": "应将问题收窄到当前硬件范围。",
        "sourceIds": ["paper-one", "pr-one"],
    }
    assessment = {
        "gapId": "gap-one",
        "verdict": "supported",
        "reason": "本次来源支持把问题限定到未覆盖的设备配置。",
        "sourceIds": ["paper-one", "pr-one"],
    }
    report["generation"] = {
        "capturedAt": "2026-11-21T17:05:06Z",
        "provider": "test-provider",
        "model": "test-model",
        "rawPrompt": "private-prompt-do-not-export",
    }
    report["researchProcess"] = {
        "version": 2,
        "supplementRounds": [
            {
                "round": 1,
                "reason": "补充跨设备缓存迁移证据。",
                "queries": [
                    {
                        "source": "GitHub",
                        "repository": "vllm-project/vllm",
                        "query": "cache migration",
                        "returned": 1,
                        "status": "limited",
                    }
                ],
                "addedSourceIds": ["pr-one"],
            }
        ],
        "stopReason": "completed",
        "elapsedSeconds": 12,
        "deadlineSeconds": 240,
        "rawTrace": "private-trace-do-not-export",
    }
    report["review"] = {
        "status": "approved",
        "roundsUsed": 1,
        "revisionUsed": True,
        "issues": [],
        "gapAssessments": [assessment],
        "reviewedGapCount": 1,
        "checks": [
            {
                "pass": 1,
                "approved": False,
                "issues": [issue],
                "evidenceIds": ["paper-one", "pr-one"],
                "gapAssessments": [{**assessment, "verdict": "needs_evidence"}],
                "reviewedGapCount": 1,
            },
            {
                "pass": 2,
                "approved": True,
                "issues": [],
                "evidenceIds": ["paper-one", "pr-one"],
                "gapAssessments": [assessment],
                "reviewedGapCount": 1,
            },
        ],
        "evidenceIds": ["paper-one", "pr-one"],
        "notice": "自动证据审查覆盖本次提供的摘要与作者说明。",
        "privateLog": "private-log-do-not-export",
    }
    return report


def test_legacy_reports_render_without_verification_receipts():
    report = workflow_report()
    assert list(query_process_sections(report)) == []
    document = html_report(report)
    assert "自动证据审查" not in document
    assert "Restore cache metadata" in document
    assert "The author describes metadata restoration." in document


def test_reader_leads_with_research_and_keeps_private_audit_only_in_json():
    report = with_verification(workflow_report())
    report["prProgress"][0]["problem"] = "<script>来源文本</script>"
    document = html_report(report)
    assert document.index(report["abstract"]) < document.index('id="pull-requests"')
    assert "检索与综合方法" in document
    assert document.index('id="pull-requests"') < document.index('id="papers"')
    assert document.index("Restore cache metadata") < document.index('id="gaps"')
    assert "<dt>问题</dt>" in document
    assert "<dt>优化方法</dt>" in document
    assert "<dt>效果与边界</dt>" in document
    assert "2026-10-24 至 2026-11-22" in document
    assert 'href="https://arxiv.org/abs/2611.00001"' in document
    assert 'href="https://github.com/vllm-project/vllm/pull/100"' in document
    assert 'id="source-pr-one"' in document
    assert "<script>" not in document and "&lt;script&gt;" in document
    for audit_label in (
        "报告生成记录",
        "第 1 轮补查",
        "自动证据审查",
        "研究问题核验",
    ):
        assert audit_label not in document
    assert report["review"]["checks"] and report["researchProcess"]["supplementRounds"]
    assert "private-prompt" not in document
    assert "private-trace" not in document
    assert "private-log" not in document


@pytest.mark.parametrize(
    "status,expected",
    [
        ("needs_review", "研究缺口的依据仍需核查"),
        ("unavailable", "证据审查尚未完成"),
        ("insufficient_evidence", "现有材料不足以形成有证据支持的研究缺口"),
    ],
)
def test_gap_assessment_preserves_unfinished_states(status, expected):
    report = with_verification(workflow_report())
    report["gaps"] = []
    report["review"].update(status=status, checks=[], issues=[])
    report["review"]["gapAssessments"][0]["verdict"] = "needs_evidence"
    document = html_report(report)
    assert expected in document
    assert "本轮证据审查通过" not in document


def test_internal_review_diagnostics_do_not_appear_in_reader_output():
    report = with_verification(workflow_report())
    report["review"]["checks"][0]["issues"][0]["sourceIds"] = ["missing-source"]
    document = html_report(report)
    assert "missing-source" not in document
    assert 'href="#ref-missing-source"' not in document
    assert 'href="#source-missing-source"' not in document


def test_detailed_citation_receipt_remains_available_only_in_json():
    report = with_verification(workflow_report())
    report["review"]["checks"][0]["citationCheck"] = {
        "checkedStatements": 3,
        "sourceIds": ["paper-one", "pr-one"],
    }
    document = html_report(report)
    assert "程序引用检查" not in document
    assert report["review"]["checks"][0]["citationCheck"]["checkedStatements"] == 3
    del report["review"]["checks"][0]["citationCheck"]
    assert "程序引用检查" not in html_report(report)


def test_reviewed_prs_precede_compact_candidates_and_mobile_content_wraps():
    report = with_verification(workflow_report())
    candidate = {
        **report["pullRequests"][0],
        "id": "pr-two",
        "number": 101,
        "title": "Unreviewed related change",
        "url": "https://github.com/vllm-project/vllm/pull/101",
        "summary": "candidate-excerpt-should-stay-compact",
    }
    report["pullRequests"].insert(0, candidate)
    document = html_report(report)
    assert document.index("Restore cache metadata") < document.index("Unreviewed related change")
    assert "其他近期 PR" in document
    assert candidate["summary"] not in document
    assert "box-sizing:border-box" in document
    assert "overflow-wrap:anywhere" in document
    assert "width:100%;max-width:54rem" in document
    report["prProgress"] = []
    assert candidate["summary"] in html_report(report)


def classified_report():
    report = with_verification(workflow_report())
    report["prProgress"][0].update(relevance="direct", relevanceReason="直接改变缓存恢复路径。")
    for number, relevance, status, reason in (
        (101, "direct", "metadata_only", "直接影响缓存迁移，三段总结尚未完成。"),
        (102, "related", "metadata_only", "提供缓存迁移使用的外围工具。"),
        (103, "excluded", "metadata_only", "仅修改无关的日志格式。"),
        (104, "pending", "metadata_only", "相关性筛选未完成，需要人工核查。"),
    ):
        source = {
            **report["pullRequests"][0],
            "id": f"pr-{number}",
            "number": number,
            "title": f"Classified PR {number}",
            "url": f"https://github.com/vllm-project/vllm/pull/{number}",
        }
        report["pullRequests"].append(source)
        report["prProgress"].append(
            {
                "sourceId": source["id"],
                "sourceIds": [source["id"]],
                "title": source["title"],
                "status": status,
                "relevance": relevance,
                "relevanceReason": reason,
                "problem": f"problem-for-{number}",
                "optimization": f"optimization-for-{number}",
                "effects_and_limits": f"effects-for-{number}",
            }
        )
    report["prCoverage"] = {
        "fetched": 5,
        "screened": 4,
        "direct": 2,
        "related": 1,
        "excluded": 1,
        "pending": 1,
        "summarized": 1,
    }
    return report


def test_classified_coverage_distinguishes_summarized_and_unfinished_direct_prs():
    report = classified_report()
    document = html_report(report)
    assert "获取 5 条 PR 候选，已筛选 4 条" in document
    assert "直接相关 2 条（已总结 1 条，待总结 1 条）" in document
    assert "相关背景 1 条，已排除 1 条，待筛选 1 条" in document
    assert document.count("<dt>问题</dt>") == 2
    assert document.count("<dt>优化方法</dt>") == 2
    assert document.count("<dt>效果与边界</dt>") == 2
    assert "直接相关 · 三段总结待完成，需人工核查" in document
    assert "problem-for-101" in document and "effects-for-101" in document
    assert "problem-for-102" not in document and "problem-for-103" not in document
    assert "problem-for-104" not in document
    assert "提供缓存迁移使用的外围工具。" in document
    assert "仅修改无关的日志格式。" in document
    assert "相关性筛选未完成，需要人工核查。" in document
    assert 'class="pr-inventory"' in document
    assert document.index("Classified PR 101") < document.index("相关背景 PR")
    assert "报告生成记录" not in document


def test_failed_screening_keeps_pending_inventory_and_does_not_claim_full_coverage():
    report = with_verification(workflow_report())
    report["prProgress"][0].update(
        status="metadata_only",
        relevance="pending",
        relevanceReason="本次相关性筛选未完成，需要人工核查。",
    )
    report["review"]["status"] = "unavailable"
    report["prCoverage"] = {"fetched": 1, "screened": 0, "pending": 1}
    document = html_report(report)
    assert "获取 1 条 PR 候选，已筛选 0 条" in document
    assert "待筛选 1 条" in document
    assert "待筛选 PR（1 条）" in document
    assert "本次相关性筛选未完成，需要人工核查。" in document
    assert "<dt>问题</dt>" not in document
    assert "统计范围为本次检索返回的 PR 候选。" in document


@pytest.mark.parametrize("classified", [False, True])
def test_pdf_renders_review_sources_outside_main_bibliography(tmp_path, classified):
    pytest.importorskip("reportlab")
    font = next(
        (
            path
            for path in (
                Path("C:/Windows/Fonts/simhei.ttf"),
                Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
            )
            if path.is_file()
        ),
        None,
    )
    if font is None:
        pytest.skip("A Chinese TrueType font is required for this rendering regression")
    report = classified_report() if classified else with_verification(workflow_report())
    output = render_pdf(report, tmp_path / "verification.pdf", font_path=font)
    assert output.read_bytes().startswith(b"%PDF-")
    assert output.stat().st_size > 1000


def mock_searches(monkeypatch, *, missing_papers=0, empty=False):
    report = workflow_report()
    paper = {
        **report["papers"][0],
        "evidenceLevel": "预印本摘要",
        "categories": ["cs.DC"],
        "title": "KV cache migration",
        "summary": "KV cache migration during LLM inference.",
    }
    pr = {
        **report["pullRequests"][0],
        "evidenceLevel": "PR 作者说明",
        "createdAt": "2026-11-20T16:00:00Z",
        "workId": "github:vllm-project/vllm#100",
    }
    attempts = []

    def source_coverage(source, terms, count, repository=None):
        return {
            "source": source,
            **({"repository": repository} if repository else {}),
            "status": "complete",
            "returned": count,
            "note": "offline fixture",
            "queries": [
                {
                    "query": " ".join(term.terms) if hasattr(term, "terms") else term,
                    "returned": count,
                    "status": "complete",
                }
                for term in terms
            ],
        }

    def papers(client, spec, start, end, deadline, **kwargs):
        terms = [term for group in spec.groups for term in group]
        attempts.append(terms)
        rows = [] if empty or len(attempts) <= missing_papers else [deepcopy(paper)]
        for row in rows:
            row["track"] = kwargs["track"]
        return rows, {**source_coverage("arXiv", terms, len(rows)), "track": kwargs["track"]}

    def prs(client, repository, terms, start, end, token, deadline, **kwargs):
        rows = [] if empty else [deepcopy(pr)]
        return rows, source_coverage("GitHub", terms, len(rows), repository)

    monkeypatch.setattr(query, "_search_papers", papers)
    monkeypatch.setattr(query, "_search_prs", prs)
    return attempts


def run_offline_query(**kwargs):
    def forbidden_request(request):
        raise AssertionError("Mocked workflow attempted an external request")

    return query.run_query(
        "KV cache",
        model=object(),
        github_token="",
        repositories=("vllm-project/vllm",),
        transport=httpx.MockTransport(forbidden_request),
        **kwargs,
    )


def candidate_result():
    report = workflow_report()
    return {
        key: deepcopy(report[key])
        for key in ("abstract", "researchQuestions", "sections", "taxonomy", "gaps", "references")
    }


def review_result(approved=True, *, supplement_queries=None):
    return {
        "approved": approved,
        "issues": []
        if approved
        else [
            {
                "kind": "overstated_gap",
                "claim": "尚无相关设备实验",
                "reason": "将判断收窄到本次设备条件。",
                "sourceIds": ["paper-one"],
            }
        ],
        "supplementQueries": supplement_queries or [],
        "gapAssessments": [
            {
                "gapId": "gap-one",
                "verdict": "supported" if approved else "needs_evidence",
                "reason": "审查本次来源与设备范围。",
                "sourceIds": ["paper-one"],
            }
        ],
    }


def test_dated_pr_evidence_still_requires_independent_paper_supplements(monkeypatch):
    attempts = mock_searches(monkeypatch, missing_papers=2)
    stages = []
    monkeypatch.setattr(query, "plan_supplement", lambda *args: ["cache migration"])
    candidate = candidate_result()
    candidate["sections"][0]["sourceIds"] = ["pr-one"]
    candidate["gaps"] = []
    candidate["references"] = []
    review = review_result()
    review["gapAssessments"] = []
    monkeypatch.setattr(query, "_synthesize", lambda *args, **kwargs: deepcopy(candidate))
    monkeypatch.setattr(query, "review_candidate", lambda *args, **kwargs: deepcopy(review))
    report = run_offline_query(progress=stages.append)
    assert attempts[:2] == [["KV cache", "key value cache"]] * 2
    assert len(attempts) == 3 and {"KV cache", "inference", "LLM"} <= set(attempts[2])
    assert list(dict.fromkeys(stages)) == [
        "searching",
        "supplementing_1",
        "synthesizing",
        "reviewing",
        "reading_evidence",
    ]
    assert report["review"]["status"] == "unavailable"
    assert report["prReview"]["status"] == "approved"
    assert "no_papers" not in report["quality"]["reasonCodes"]
    assert report["review"]["roundsUsed"] == 1
    assert len(report["researchProcess"]["supplementRounds"]) == 1


def test_empty_sources_stop_after_two_supplements_without_conclusions(monkeypatch):
    attempts = mock_searches(monkeypatch, empty=True)
    terms = iter(["cache migration", "prefix caching"])
    monkeypatch.setattr(query, "plan_supplement", lambda *args: [next(terms)])
    report = run_offline_query()
    assert len(attempts) == 4
    assert len(report["researchProcess"]["supplementRounds"]) == 2
    assert report["review"]["status"] == "insufficient_evidence"
    assert report["gaps"] == report["sections"] == []


@pytest.mark.parametrize("second_approved", [True, False])
@pytest.mark.parametrize("supplement_mode", ["terms", "planner", "revision"])
def test_review_requests_one_revision_and_rechecks_its_evidence(
    monkeypatch, second_approved, supplement_mode
):
    attempts = mock_searches(monkeypatch)
    written, reviewed = [], []
    stages = []

    def write(*args, **kwargs):
        written.append(kwargs.get("previous") is not None)
        return candidate_result()

    def review(*args, **kwargs):
        reviewed.append(True)
        if len(reviewed) == 1:
            proposed = [] if supplement_mode == "planner" else ["cache bandwidth"]
            rejected = review_result(False, supplement_queries=proposed)
            if supplement_mode != "revision":
                rejected["issues"][0]["kind"] = "missing_evidence"
            return rejected
        return review_result(second_approved)

    monkeypatch.setattr(query, "_synthesize", write)
    monkeypatch.setattr(query, "review_candidate", review)
    monkeypatch.setattr(query, "plan_supplement", lambda *args: ["cache bandwidth"])
    report = run_offline_query(progress=stages.append)
    assert written == [False, True] and len(reviewed) == 2
    supplement = supplement_mode != "revision"
    assert attempts == [["KV cache", "key value cache"]] * 2 + (
        [["cache bandwidth"]] if supplement else []
    )
    assert [
        stage for index, stage in enumerate(stages) if index == 0 or stage != stages[index - 1]
    ] == [
        "searching",
        "synthesizing",
        "reviewing",
        *(["supplementing_1"] if supplement else []),
        "revising",
        "reviewing",
        "reading_evidence",
    ]
    assert report["review"]["revisionUsed"] is True
    assert len(report["review"]["checks"]) == 2
    if second_approved:
        assert report["review"]["status"] == "unavailable" and report["gaps"]
        assert report["quality"]["status"] == "unavailable"
        assert report["prReview"]["status"] == "approved"
    else:
        assert report["review"]["status"] == "unavailable"
        assert report["quality"]["bodyProduced"] is False
        assert report["prReview"]["status"] == "needs_review"
        assert report["researchProcess"]["stopReason"] == "synthesis_skipped_no_verified_evidence"
        assert report["gaps"] == report["sections"] == []


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        ("missing_gap", "review_gap_coverage"),
        ("duplicate_gap", "review_gap_coverage"),
        ("invented_source", "review_citations"),
        ("unsupported", "review_consistency"),
    ],
)
def test_reviewer_cannot_approve_unassessed_or_unbound_gaps(monkeypatch, failure, code):
    candidate = candidate_result()
    excerpts = [{"id": "paper-one"}, {"id": "pr-one"}]
    review = review_result()
    if failure == "missing_gap":
        review["gapAssessments"] = []
    elif failure == "duplicate_gap":
        review["gapAssessments"].append(deepcopy(review["gapAssessments"][0]))
    elif failure == "invented_source":
        review["gapAssessments"][0]["sourceIds"] = ["made-up"]
    else:
        review["gapAssessments"][0]["verdict"] = "unsupported"
    monkeypatch.setattr(
        verification, "run_structured", lambda *args, **kwargs: verification.ReviewResult(**review)
    )
    with pytest.raises(verification.ReviewFailure) as failed:
        verification.review_candidate(
            "KV cache", candidate, {}, excerpts, object(), verification.Deadline()
        )
    assert [row["code"] for row in failed.value.diagnostics] == [code, code]


def test_review_repairs_its_response_once_within_same_budget(monkeypatch):
    candidate = candidate_result()
    excerpts = [{"id": "paper-one"}, {"id": "pr-one"}]
    budgets = []

    def respond(role, system, payload, schema, budget, **kwargs):
        budgets.append(budget)
        review = review_result()
        if len(budgets) == 1:
            review["gapAssessments"] = []
        else:
            assert "formatCorrection" in payload
        return schema(**review)

    monkeypatch.setattr(verification, "run_structured", respond)
    result = verification.review_candidate(
        "KV cache", candidate, {}, excerpts, object(), verification.Deadline()
    )
    assert len(budgets) == 2 and budgets[0] is budgets[1]
    assert result["approved"] and result["_formatAttempts"] == 2
    assert result["_diagnostics"][0]["code"] == "review_gap_coverage"


def test_elapsed_workflow_budget_retains_a_failure_receipt(monkeypatch):
    attempts = mock_searches(monkeypatch)
    report = run_offline_query(max_seconds=1e-9)
    assert attempts == []
    assert report["researchProcess"]["stopReason"] == "deadline"
    assert report["review"]["status"] == "unavailable"
    assert report["gaps"] == report["sections"] == []
