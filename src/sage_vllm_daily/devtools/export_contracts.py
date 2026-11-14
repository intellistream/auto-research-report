"""Export concrete, validated examples alongside schemas; no network/model calls."""

import hashlib
import json
from datetime import date
from pathlib import Path

from sage_vllm_daily.contracts.improvement import (
    ArtifactRef,
    ChangeCandidate,
    EvaluationInput,
    EvaluationResult,
    FeedbackBatch,
    PromotionDecision,
    PromotionInput,
)
from sage_vllm_daily.contracts.research import (
    AnalysisRevision,
    CollectionCheckpoint,
    Decision,
    DecisionInput,
    ReportCheckInput,
    ReportCheckResult,
    ReportDraft,
    ReportInput,
    ResearchInput,
    ResearchTask,
    RetrievalTask,
    SupplementInput,
    SupplementResult,
    TaskBatch,
    VerificationResult,
    VerifyInput,
)
from sage_vllm_daily.retrieval.contracts import (
    ArxivSource,
    CollectionBundle,
    GitHubSource,
    RetrievalRequest,
    SourceOutcome,
    Window,
)


def operator_contracts():
    return {
        "SourceRetrieval": (RetrievalRequest, CollectionBundle),
        "PersistCollectionCheckpoint": (CollectionBundle, CollectionCheckpoint),
        "RequireComplete": (CollectionCheckpoint, CollectionCheckpoint),
        "BuildResearchTasks": (CollectionBundle, TaskBatch),
        "Research": (ResearchInput, AnalysisRevision),
        "Verify": (VerifyInput, VerificationResult),
        "DecideNextAction": (DecisionInput, Decision),
        "PlanSupplement": (SupplementInput, RetrievalTask),
        "TargetedRetrieval": (RetrievalTask, SupplementResult),
        "ComposeReport": (ReportInput, ReportDraft),
        "ReportCheck": (ReportCheckInput, ReportCheckResult),
        "ProposeImprovement": (FeedbackBatch, ChangeCandidate),
        "EvaluateCandidate": (EvaluationInput, EvaluationResult),
        "PlanPromotion": (PromotionInput, PromotionDecision),
    }


def examples_by_type():
    window = Window.for_day(date(2026, 10, 24))
    request = RetrievalRequest(window=window)
    bundle = CollectionBundle(
        run_id="synthetic-example",
        request=request,
        started_at="2026-10-25T00:00:00Z",
        finished_at="2026-10-25T00:00:01Z",
        coverage_limitations=["Synthetic contract example, not a real collection"],
    )
    task = ResearchTask(
        task_id="t1",
        record_id="github:pull:vllm-project/vllm:1",
        event_ids=["opened:1"],
        material_ids=[],
        window=window,
        questions=["What is supported by the original evidence?"],
    )
    quote = "Synthetic example: a kernel optimization is proposed. No benchmark is supplied."
    claim = dict(
        text="A kernel optimization is proposed.", basis="author_statement", evidence_ids=["e1"]
    )
    analysis = AnalysisRevision(
        task_id="t1",
        revision=1,
        claim_ids={"/problem": "c1", "/mechanism/0": "c2"},
        card={
            "card_id": "synthetic-card",
            "title": "Synthetic contract example",
            "origin": {
                "kind": "github_pr",
                "repository": "vllm-project/vllm",
                "pr_number": 1,
                "url": "https://github.com/vllm-project/vllm/pull/1",
                "head_sha": "a" * 40,
                "base_sha": "b" * 40,
                "status_observed": "open",
            },
            "observed_at": "2026-10-25T00:00:00Z",
            "event": {
                "kind": "opened",
                "time": {"precision": "exact", "timestamp": "2026-10-24T01:00:00Z"},
                "evidence_ids": ["e1"],
                "date_note": "Synthetic date",
            },
            "evidence_temporality": "captured_state_only",
            "relevant": True,
            "relevance_reason": "Synthetic kernel proposal",
            "category": "kernel",
            "problem": claim,
            "mechanism": [claim],
            "effects": [],
            "measurements": [],
            "no_measurement_reason": "No benchmark supplied",
            "limitations": ["Synthetic example"],
            "unknowns": [],
            "sources": [
                {
                    "source_id": "s1",
                    "url": "https://github.com/vllm-project/vllm/pull/1",
                    "kind": "pr_body",
                    "version": "synthetic-v1",
                    "captured_at": "2026-10-25T00:00:00Z",
                    "scope": "full_text",
                    "content": quote,
                    "sha256": hashlib.sha256(quote.encode()).hexdigest(),
                }
            ],
            "evidence": [
                {"evidence_id": "e1", "source_id": "s1", "locator": "/body", "quote": quote}
            ],
            "annotation_origin": "llm",
            "review_status": "needs_review",
        },
    )
    review = VerificationResult(
        task_id="t1",
        analysis_revision=1,
        verdict="needs_evidence",
        findings=[
            {
                "finding_id": "f1",
                "claim_id": "c2",
                "category": "missing_conditions",
                "severity": "blocking",
                "reason": "Check for benchmark evidence",
                "suggested_action": "retrieve",
                "resolution_criteria": "Find benchmark or explicitly retain no-measurement limitation",
            }
        ],
    )
    decision = Decision(
        task_id="t1",
        analysis_revision=1,
        action="retrieve",
        finding_ids=["f1"],
        reason="Evidence needed",
    )
    retrieval = RetrievalTask(
        retrieval_id="r1",
        task_id="t1",
        finding_ids=["f1"],
        record_id=task.record_id,
        question="Is there benchmark evidence?",
        material_kinds=["issue_comment"],
        resolution_criteria="A linked benchmark, or an explicit not-found result",
    )
    report_input = ReportInput(
        run_id="synthetic-example",
        window=window,
        items=[],
        coverage_limitations=["Synthetic example"],
    )
    draft = ReportDraft(
        run_id="synthetic-example",
        markdown="# Synthetic example\nNo accepted items.",
        included_task_ids=[],
        unresolved_task_ids=["t1"],
    )
    models = [
        request,
        bundle,
        task,
        analysis,
        review,
        decision,
        retrieval,
        report_input,
        draft,
        TaskBatch(collection_run_id=bundle.run_id, tasks=[task]),
        CollectionCheckpoint(
            collection=bundle, artifact_directory="collections/example", manifest_sha256="0" * 64
        ),
        ResearchInput(task=task, materials=[]),
        VerifyInput(task=task, analysis=analysis, materials=[]),
        DecisionInput(review=review, round=0, remaining_requests=10, remaining_tokens=1000),
        SupplementInput(task=task, review=review, decision=decision),
        SupplementResult(
            retrieval_id="r1",
            task_id="t1",
            status="not_found",
            materials=[],
            notes=["No benchmark found"],
            requests_used=1,
        ),
        ReportCheckInput(draft=draft, source=report_input),
        ReportCheckResult(run_id="synthetic-example", passed=True, issues=[]),
    ]
    ref = ArtifactRef(
        artifact_id="synthetic-fixture", path="examples/synthetic.json", sha256="0" * 64
    )
    candidate = ChangeCandidate(
        candidate_id="candidate-1",
        baseline_version="policy-1",
        candidate_version="policy-2",
        component="prompt",
        change_artifact=ref,
        motivating_case_ids=["case-1"],
        hypothesis="Make experiment level explicit",
    )
    evaluation = EvaluationResult(
        evaluation_id="eval-1",
        candidate_id="candidate-1",
        baseline_version="policy-1",
        candidate_version="policy-2",
        dataset=ref,
        dataset_role="holdout",
        rubric=ref,
        status="complete",
        case_count=1,
        baseline_metrics={"unsupported_claim_rate": 1.0},
        candidate_metrics={"unsupported_claim_rate": 0.0},
        passed_thresholds=True,
        failures=[],
    )
    models.extend(
        [
            FeedbackBatch(baseline_version="policy-1", traces=[], reviewed_cases=[ref]),
            candidate,
            EvaluationInput(
                candidate=candidate,
                dataset=ref,
                dataset_role="holdout",
                evidence_manifest=ref,
                rubric=ref,
                max_model_requests=10,
            ),
            evaluation,
            PromotionInput(candidate=candidate, evaluation=evaluation, current_version="policy-1"),
            PromotionDecision(
                candidate_id="candidate-1",
                evaluation_id="eval-1",
                action="needs_review",
                reason="Synthetic example; no deployment performed",
                rollback_version="policy-1",
            ),
        ]
    )
    return {type(model): model for model in models}


def protocol_examples(window):
    """Validated 1.1 bundles: one single-source and one mixed-source example.

    The 1.0 example stays as the compatibility fixture; these show the new wire
    format that `collect_sources()` actually writes.
    """
    single = CollectionBundle(
        schema_version="1.1",
        run_id="synthetic-arxiv-1.1",
        request=RetrievalRequest(window=window, sources=[ArxivSource(queries=['all:"example"'])]),
        started_at="2026-10-25T00:00:00Z",
        finished_at="2026-10-25T00:00:01Z",
        status="complete",
        source_outcomes=[
            SourceOutcome(
                source_type="arxiv",
                status="complete",
                planned_scopes=1,
                completed_scopes=1,
                useful_records=0,
                requests=0,
                pages=0,
                raw_bytes=0,
            )
        ],
    )
    mixed = CollectionBundle(
        schema_version="1.1",
        run_id="synthetic-mixed-1.1",
        request=RetrievalRequest(
            window=window,
            sources=[GitHubSource(), ArxivSource(queries=['all:"example"'])],
        ),
        started_at="2026-10-25T00:00:00Z",
        finished_at="2026-10-25T00:00:01Z",
        status="partial",
        source_outcomes=[
            SourceOutcome(
                source_type="github",
                status="complete",
                planned_scopes=8,
                completed_scopes=8,
                useful_records=0,
                requests=0,
                pages=0,
                raw_bytes=0,
            ),
            SourceOutcome(
                source_type="arxiv",
                status="partial",
                planned_scopes=2,
                completed_scopes=1,
                useful_records=0,
                requests=0,
                pages=0,
                raw_bytes=0,
            ),
        ],
        coverage_limitations=["Synthetic protocol example, not a real collection"],
    )
    return {"1.1-single": single, "1.1-mixed": mixed}


def export_contracts(destination: Path):
    destination.mkdir(parents=True, exist_ok=True)
    examples = examples_by_type()
    index = {}
    for name, pair in operator_contracts().items():
        index[name] = {}
        for side, model in zip(("input", "output"), pair, strict=True):
            schema_file, example_file = (
                f"{model.__name__}.schema.json",
                f"{model.__name__}.example.json",
            )
            for filename, content in [
                (schema_file, model.model_json_schema()),
                (example_file, examples[model].model_dump(mode="json")),
            ]:
                (destination / filename).write_text(
                    json.dumps(content, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
            index[name][side] = {"schema": schema_file, "example": example_file}
    # The report assembler is not an operator. Keep its schema index separate.
    from sage_vllm_daily.contracts.daily_report import (
        DailyReport,
        DailyReportInput,
        GroupReply,
        ReportContent,
    )

    report_schemas = {}
    for model in (DailyReportInput, ReportContent, DailyReport, GroupReply):
        filename = f"{model.__name__}.schema.json"
        (destination / filename).write_text(
            json.dumps(model.model_json_schema(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        report_schemas[model.__name__] = filename
    (destination / "daily-report-schemas.json").write_text(
        json.dumps(report_schemas, indent=2) + "\n", encoding="utf-8"
    )
    window = Window.for_day(date(2026, 10, 24))
    protocol = {}
    for label, bundle in protocol_examples(window).items():
        filename = f"CollectionBundle.{label}.example.json"
        (destination / filename).write_text(
            json.dumps(bundle.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        protocol[label] = filename
    # Kept out of index.json so its keys stay exactly the operator names.
    (destination / "protocol-examples.json").write_text(
        json.dumps(protocol, indent=2) + "\n", encoding="utf-8"
    )
    (destination / "index.json").write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
