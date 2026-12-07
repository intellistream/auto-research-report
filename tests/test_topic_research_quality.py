"""Offline, synthetic public-topic replays for the research delivery gate."""

from copy import deepcopy
from datetime import datetime, timezone

import httpx
import pytest

from sage_vllm_daily.topics import query
from sage_vllm_daily.topics.quality import apply_research_quality, evaluate_research_quality
from sage_vllm_daily.topics.reports import digest


def research_report():
    """Construct an illustrative #181 Prefill/Decode comparison, not a live finding."""
    paper = {
        "id": "paper-prefill-decode",
        "sourceId": "paper-prefill-decode",
        "url": "https://arxiv.org/abs/2401.00001",
        "title": "Synthetic Prefill and Decode comparison",
        "summary": "Prefill processes prompt tokens; decode reuses the KV cache for generation.",
        "relevance": "direct",
        "readStatus": "read",
        "readDepth": "abstract_only",
        "limitations": ["Only a synthetic abstract was read."],
    }
    paper["excerpts"] = [
        {"field": "summary", "start": 0, "end": len(paper["summary"]), "text": paper["summary"]}
    ]
    return {
        "query": "Prefill and Decode KV cache comparison",
        "abstract": "Prefill 处理提示词，Decode 复用 KV Cache；跨硬件差异仍需验证。",
        "abstractSourceIds": [paper["id"]],
        "researchQuestions": ["Prefill 与 Decode 如何使用 KV Cache？"],
        "queryPlan": {
            "questions": [{"id": "q1", "required": True}],
            "requestedOutputs": ["mechanism_comparison", "minimal_validation"],
            "requiresPapers": True,
        },
        "sections": [
            {
                "title": "Prefill/Decode 比较与最小验证",
                "paragraphs": [
                    "Prefill 写入提示词状态，Decode 在逐步生成时复用缓存。",
                    "待做验证：固定模型与请求长度，分别记录阶段时延和 KV Cache 占用。",
                ],
                "sourceIds": [paper["id"]],
                "questionIds": ["q1"],
            }
        ],
        "papers": [paper],
        "pullRequests": [],
        "prProgress": [],
        "prCoverage": {"direct": 0, "related": 0, "pending": 0},
        "taxonomy": [],
        "gaps": [],
        "references": [{**paper, "kind": "paper"}],
        "coverage": {
            "startDate": "2026-11-01",
            "endDate": "2026-11-22",
            "searchTerms": ["prefill decode"],
            "sources": [{"source": "arXiv", "status": "complete", "returned": 1}],
        },
        "review": {
            "status": "approved",
            "issues": [],
            "roundsUsed": 0,
            "revisionUsed": False,
            "checks": [],
            "questionAssessments": [
                {
                    "questionId": "q1",
                    "verdict": "supported",
                    "sourceIds": [paper["id"]],
                    "sectionIndexes": [0],
                }
            ],
            "requirementAssessments": [
                {
                    "requirementId": output,
                    "verdict": "supported",
                    "sourceIds": [paper["id"]],
                    "sectionIndexes": [0],
                }
                for output in ("mechanism_comparison", "minimal_validation")
            ],
        },
        "researchSynthesis": {"status": "generated"},
        "researchProcess": {"stopReason": "approved"},
    }


def test_related_pr_and_empty_research_cannot_pass_with_forged_approval():
    report = research_report()
    pr = {
        "id": "pr-acl-graph",
        "title": "Synthetic MoE ACL Graph background",
        "url": "https://github.com/vllm-project/vllm-ascend/pull/181",
        "summary": "This example mentions ACL Graph as background only.",
        "relevance": "related",
    }
    report.update(
        query="Public MoE offloading and ACL Graph constraints",
        papers=[],
        researchQuestions=["专家卸载时的地址稳定性如何约束 ACL Graph 回放？"],
        pullRequests=[pr],
        abstract="",
        abstractSourceIds=[],
        sections=[],
        prProgress=[{"sourceId": pr["id"], "relevance": "related"}],
        prCoverage={"direct": 0, "related": 1, "pending": 0},
        references=[{**pr, "kind": "pr"}],
        gaps=[
            {
                "id": f"gap-{index}",
                "observation": "Only background evidence is available.",
                "question": question,
                "sourceIds": [pr["id"]],
            }
            for index, question in enumerate(("Offload address stability?", "Graph replay bounds?"))
        ],
    )
    saved = deepcopy(report)
    apply_research_quality(report)
    assert report["quality"]["status"] == "insufficient"
    assert report["synthesisStatus"] == report["review"]["status"] == "insufficient_evidence"
    assert report["researchSynthesis"]["status"] == "insufficient_evidence"
    assert report["quality"]["bodyProduced"] is False
    assert report["quality"]["evidence"] == {
        "papersRetrieved": 0,
        "papersRead": 0,
        "directSources": 0,
        "relatedSources": 1,
    }
    assert {"no_papers", "empty_synthesis", "related_only_pr"} <= set(
        report["quality"]["reasonCodes"]
    )
    assert report["quality"]["questionCoverage"][0]["status"] == "unanswered"
    assert report["quality"]["questionCoverage"][0]["sourceIds"] == []
    for field in ("pullRequests", "prProgress", "gaps", "references", "coverage", "prCoverage"):
        assert report[field] == saved[field]
    assert len(report["pullRequests"]) == 1 and len(report["gaps"]) == 2
    assert report["review"]["issues"] and report["quality"]["nextActions"]


def test_complete_direct_evidence_and_bound_review_are_sufficient():
    report = research_report()
    saved = deepcopy(report)
    quality = evaluate_research_quality(report)
    assert report == saved
    assert quality["version"] == 1 and quality["status"] == "sufficient"
    assert quality["bodyProduced"] is True and quality["missingRequirements"] == []
    assert quality["evidence"]["papersRead"] == 1
    assert quality["questionCoverage"] == [
        {
            "questionId": "q1",
            "status": "answered",
            "sourceIds": ["paper-prefill-decode"],
            "sectionIndexes": [0],
            "reasonCode": "answered",
        }
    ]
    apply_research_quality(report)
    assert (report["synthesisStatus"], report["review"]["status"]) == ("generated", "approved")
    assert report["quality"]["nextActions"] == []
    once = deepcopy(report)
    assert apply_research_quality(report) == once


@pytest.mark.parametrize(
    "review_status", ["needs_revision", "needs_review", "rejected", "unavailable"]
)
def test_review_rejection_or_failure_cannot_be_overridden(review_status):
    report = research_report()
    report["review"]["status"] = review_status
    apply_research_quality(report)
    assert report["quality"]["status"] == "limited"
    assert report["review"]["status"] == "needs_revision"
    assert "review_not_approved" in report["quality"]["reasonCodes"]


@pytest.mark.parametrize("failure", ["deadline", "budget_exhausted", "source", "model", "review"])
def test_unfinished_work_without_a_reviewed_body_is_unavailable(failure):
    report = research_report()
    report.update(abstract="", abstractSourceIds=[], sections=[])
    if failure == "source":
        report["coverage"]["sources"][0]["status"] = "unavailable"
    elif failure == "model":
        report["researchSynthesis"]["status"] = "unavailable"
    elif failure == "review":
        report["review"]["status"] = "unavailable"
    else:
        report["researchProcess"]["stopReason"] = failure
    saved_papers = deepcopy(report["papers"])
    apply_research_quality(report)
    assert report["quality"]["status"] == "unavailable"
    assert report["synthesisStatus"] == report["review"]["status"] == "unavailable"
    assert report["papers"] == saved_papers


def test_partial_question_and_requested_output_coverage_is_limited():
    report = research_report()
    report["queryPlan"]["questions"].append({"id": "q2", "required": True})
    report["review"]["requirementAssessments"].pop()
    apply_research_quality(report)
    assert report["quality"]["status"] == "limited"
    assert (report["synthesisStatus"], report["review"]["status"]) == (
        "generated",
        "needs_revision",
    )
    assert {"question:q2", "minimal_validation"} <= set(report["quality"]["missingRequirements"])
    assert [row["status"] for row in report["quality"]["questionCoverage"]] == [
        "answered",
        "unanswered",
    ]
    assert report["quality"]["questionCoverage"][1]["sourceIds"] == []


@pytest.mark.parametrize(
    "fault", ["unknown_source", "empty_section", "status_only", "unbound_review", "no_papers"]
)
def test_flags_counts_or_reference_entries_cannot_substitute_for_evidence(fault):
    report = research_report()
    if fault == "unknown_source":
        report["sections"][0]["sourceIds"] = ["invented"]
        report["references"].append({"id": "invented"})
    elif fault == "empty_section":
        report["sections"][0]["paragraphs"] = [" \n "]
    elif fault == "status_only":
        report["review"] = {"status": "approved"}
    elif fault == "unbound_review":
        report["review"]["questionAssessments"][0]["sourceIds"] = []
    else:
        report["papers"] = []
        report["queryPlan"]["requiresPapers"] = False  # Model flags cannot bypass caller policy.
        report["prCoverage"]["direct"] = 100
    apply_research_quality(report)
    assert report["quality"]["status"] != "sufficient"
    assert report["review"]["status"] != "approved"
    assert report["quality"]["questionCoverage"][0]["status"] == "unanswered"


@pytest.mark.parametrize("failure", ["source_limited", "budget_exhausted", "model_unavailable"])
def test_reviewed_partial_results_remain_limited_with_materials(failure):
    report = research_report()
    if failure == "source_limited":
        report["coverage"]["sources"][0]["status"] = "limited"
    elif failure == "model_unavailable":
        report["researchSynthesis"]["status"] = "unavailable"
    else:
        report["researchProcess"]["stopReason"] = failure
    apply_research_quality(report)
    assert report["quality"]["status"] == "limited"
    assert report["quality"]["bodyProduced"] is True
    assert failure in report["quality"]["reasonCodes"]
    assert report["sections"] and report["papers"] and report["references"]
    assert apply_research_quality(report)["quality"]["status"] == "limited"


def test_public_moe_acl_graph_example_can_pass_with_direct_reviewed_material():
    report = research_report()
    report["query"] = "MoE offload address stability and ACL Graph replay"
    report["researchQuestions"] = ["专家卸载时的地址稳定性如何约束 ACL Graph 回放？"]
    report["papers"][0]["summary"] = (
        "Synthetic excerpt: stable buffer addresses constrain graph replay during expert offload."
    )
    report["papers"][0]["excerpts"] = [
        {
            "field": "summary",
            "start": 0,
            "end": len(report["papers"][0]["summary"]),
            "text": report["papers"][0]["summary"],
        }
    ]
    report["abstract"] = "固定缓冲区地址约束回放；专家搬运的同步开销需要另行测量。"
    report["sections"][0]["title"] = "地址稳定性与回放边界"
    report["sections"][0]["paragraphs"] = [
        "示例材料以固定缓冲区地址维持回放约束，专家搬运需要在复用前完成。",
        "待做验证：保持相同路由与设备，比较固定地址与地址变化条件下的回放有效性。",
    ]
    apply_research_quality(report)
    assert report["quality"]["status"] == "sufficient"
    assert report["review"]["status"] == "approved"


def test_nested_synthesis_review_does_not_hide_a_rejected_overall_receipt():
    report = research_report()
    report["researchSynthesis"]["review"] = deepcopy(report["review"])
    report["review"]["status"] = "rejected"
    apply_research_quality(report)
    assert report["quality"]["status"] == "limited"
    assert report["review"]["status"] == "needs_revision"


@pytest.mark.parametrize(
    "fault",
    [
        "duplicate_assessment",
        "rejected_boolean",
        "synthesis_rejected",
        "outer_review_issues",
    ],
)
def test_contradictory_or_ambiguous_review_receipts_do_not_approve(fault):
    report = research_report()
    if fault == "duplicate_assessment":
        report["review"]["questionAssessments"].append(
            deepcopy(report["review"]["questionAssessments"][0])
        )
    elif fault == "rejected_boolean":
        report["review"]["approved"] = False
    elif fault == "outer_review_issues":
        report["researchSynthesis"]["review"] = deepcopy(report["review"])
        report["review"]["issues"] = [{"reason": "A source limitation is unresolved."}]
    else:
        report["researchSynthesis"]["status"] = "rejected"
    apply_research_quality(report)
    assert report["quality"]["status"] == "limited"
    assert report["review"]["status"] == "needs_revision"


def test_aggregate_related_coverage_cannot_become_direct_evidence():
    report = research_report()
    paper = report["papers"].pop()
    report["pullRequests"] = [{**paper, "id": "related-pr"}]
    report["pullRequests"][0].pop("relevance")
    report["prCoverage"].update(direct=0, related=1)
    report["abstractSourceIds"] = []
    report["sections"] = []
    report["abstract"] = ""
    quality = evaluate_research_quality(report)
    assert quality["status"] == "insufficient"
    assert quality["evidence"]["relatedSources"] == 1
    assert quality["evidence"]["directSources"] == 0


def test_assembled_report_hash_includes_gate_and_keeps_legacy_fields():
    sample = research_report()
    synthesis = {
        key: deepcopy(sample[key])
        for key in (
            "abstract",
            "abstractSourceIds",
            "researchQuestions",
            "queryPlan",
            "sections",
            "taxonomy",
            "gaps",
            "references",
            "researchSynthesis",
        )
    }
    kwargs = {
        "receipts": {"review": sample["review"], "researchProcess": sample["researchProcess"]}
    }
    args = (sample["query"], 22, sample["coverage"], sample["papers"], [], synthesis)
    first = query._assemble_report(*deepcopy(args), **deepcopy(kwargs))
    second = query._assemble_report(*deepcopy(args), **deepcopy(kwargs))
    assert first["version"] == second["version"]
    assert isinstance(first["version"], str) and len(first["version"]) == 64
    assert first["version"] == digest(
        {key: value for key, value in first.items() if key != "version"}
    )
    assert first["researchContractVersion"] == 1 and first["quality"]["status"] == "sufficient"
    assert {
        "query",
        "title",
        "requestedDays",
        "asOf",
        "status",
        "synthesisStatus",
        "papers",
        "pullRequests",
        "prProgress",
        "prCoverage",
        "references",
        "coverage",
        "limitations",
        "methodology",
        "publication",
        "revision",
        "researchProcess",
        "review",
    } <= first.keys()
    without_gate = {
        key: value
        for key, value in first.items()
        if key
        not in (
            "version",
            "quality",
            "researchContractVersion",
        )
    }
    assert digest(without_gate) != first["version"]


def test_run_query_gates_after_final_receipts_and_before_digest(monkeypatch):
    sample = research_report()
    fields = (
        "abstract",
        "abstractSourceIds",
        "researchQuestions",
        "queryPlan",
        "sections",
        "taxonomy",
        "gaps",
        "references",
        "researchSynthesis",
    )

    def run(workflow):
        workflow.papers = deepcopy(sample["papers"])
        workflow.coverage = deepcopy(sample["coverage"])
        return {key: deepcopy(sample[key]) for key in fields}

    monkeypatch.setattr(query._ResearchWorkflow, "run", run)
    # This gate-only replay injects object() instead of a model client.
    monkeypatch.setattr(
        query,
        "generate_short_title",
        lambda *args, **kwargs: (
            "Prefill Decode",
            {"status": "fallback", "reason": "gate_fixture"},
        ),
    )
    monkeypatch.setattr(
        query._ResearchWorkflow,
        "receipts",
        lambda workflow: {
            "review": deepcopy(sample["review"]),
            "researchProcess": deepcopy(sample["researchProcess"]),
        },
    )
    report = query.run_query(
        "Prefill Decode",
        days=22,
        repositories=("vllm-project/vllm",),
        github_token="",
        model=object(),
        now=datetime(2026, 11, 22, tzinfo=timezone.utc),
        max_seconds=10,
        transport=httpx.MockTransport(lambda request: pytest.fail("Unexpected network request")),
    )
    assert report["quality"]["status"] == "sufficient"
    assert report["generation"]["status"] == "generated"
    assert report["version"] == digest(
        {key: value for key, value in report.items() if key != "version"}
    )
