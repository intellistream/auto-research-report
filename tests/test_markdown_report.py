"""Offline contracts for deterministic, slim agent Markdown and V2.6.1 fixtures."""

import json
import re
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest

from sage_vllm_daily.topics import markdown_report, report_schema, reports
from sage_vllm_daily.topics.markdown_report import render_agent_markdown
from sage_vllm_daily.topics.report_schema import (
    REPORT_CONTRACT_REVISION,
    EvidenceRef,
    ExcludedEvidenceItem,
    MergedCompanionItem,
    ResearchReportV2,
    RetrievalCoverageSummary,
    SecondaryPaperItem,
    SecondaryPRItem,
    VerificationIssueItem,
    evaluate_delivery_gate,
    serialize_report_v2,
)
from sage_vllm_daily.topics.reports import _unclosed_excerpt_brackets

SECTIONS = (
    "1. Executive Summary & Route Overview Matrix",
    "2. Problem Framing, Core Bottlenecks & Taxonomy",
    "3. Per-Route Deep Analysis",
    "4. vLLM & Ascend Engineering Roadmap & Open Gaps",
    "5. Supplementary References (Compact 1-Row Table)",
    "6. Evidence Provenance Summary",
    "7. Funnel Exclusion Totals & Unresolved Verification Failures",
    "8. Retrieval Coverage & Delivery Gate Details",
)
BRACKET_PAIRS = (("（", "）"), ("(", ")"), ("【", "】"), ("[", "]"))


def make_v26_report(
    *,
    core_papers=3,
    core_prs=4,
    secondary_papers=3,
    secondary_prs=3,
    excluded_papers=6,
    excluded_prs=4,
    merged_papers=2,
    merged_prs=2,
    routes=2,
):
    """Build real typed fixtures shared by the two renderer test modules only."""
    catalog = []

    def evidence(source_id):
        ref = EvidenceRef(
            ref_id=f"ref-{source_id}",
            source_id=source_id,
            section="Controlled evaluation",
            quote_excerpt=(
                f"{source_id}-RAW-QUOTE: A fixed synthetic request trace records the scheduling boundary under "
                "explicit hardware assumptions, with observations "
                + " ".join(f"sample{index:02d}" for index in range(36))
                + f" （固定负载）(fixed trace)【核查】[checked] {source_id}-QUOTE-TAIL-END."
            ),
            metrics=["fixed arrival rate"],
        )
        catalog.append(ref)
        return [ref]

    def light_summary(kind, index):
        return (
            "This synthetic candidate was checked against its declared scope, keeping "
            "request arrivals and hardware assumptions explicit while separating "
            "observations from portability claims; the recorded conditions are "
            + " ".join(f"condition{step:02d}" for step in range(24))
            + f" SECONDARY-{kind}-{index:02d}-TAIL-END."
        )

    chapters = [
        {
            "route_id": f"route-{index:02d}",
            "title": f"ROUTE-{index:02d}-END",
            "bottleneck_solved": "Separate request waiting from device execution costs.",
            "brief_lead": "Compare bounded scheduling under 条件（固定）(fixed)【核查】[checked].",
            "comparative_narrative": "Compare the mechanisms under the same arrival trace.",
            "tradeoff_summary": "Smaller scheduling units add bookkeeping overhead.",
            "vllm_ascend_summary": "Measure the portable scheduler on each target device.",
            "paper_ids": [],
            "pr_ids": [],
        }
        for index in range(routes)
    ]
    papers, prs = [], []
    for index in range(core_papers):
        source_id = f"core-paper-{index:02d}"
        route = chapters[index % routes]
        route["paper_ids"].append(source_id)
        papers.append(
            {
                "paper_id": source_id,
                "title": f"CORE-PAPER-{index:02d}-END",
                "venue_or_year": "Synthetic systems study / 2026",
                "read_depth": "fulltext",
                "route_id": route["route_id"],
                "authors": ["Fixture Author"],
                "problem": {
                    "scenario": f"PAPER-{index:02d}-PROBLEM-END: mixed requests share a batch.",
                    "existing_gap": "Long prefills delay decode requests.",
                    "impact": "Queueing increases latency at fixed arrival rates.",
                },
                "method": {
                    "key_idea": f"PAPER-{index:02d}-METHOD-END: separate scheduling units.",
                    "concrete_design": "Bound the prefill chunk and record decode waiting.",
                },
                "effects_and_limits": {
                    "performance_summary": f"PAPER-{index:02d}-RESULT-END: waiting is measured.",
                    "experimental_conditions": "Fixed model, device and request trace.",
                    "limitations": "Cross-device gains require separate measurements.",
                    "engineering_applicability": "Validate scheduler behavior on Ascend.",
                },
                "evidence_refs": evidence(source_id),
            }
        )
    for index in range(core_prs):
        source_id = f"core-pr-{index:02d}"
        route = chapters[index % routes]
        route["pr_ids"].append(source_id)
        prs.append(
            {
                "pr_id": source_id,
                # A synthetic repository name avoids live source URLs in CSP fixtures.
                "repository": "synthetic-vllm",
                "number": 41000 + index,
                "title": f"CORE-PR-{index:02d}-END",
                "route_id": route["route_id"],
                "problem": f"PR-{index:02d}-PROBLEM-END: prefills hold shared resources.",
                "optimization": f"PR-{index:02d}-METHOD-END: bound work per scheduling step.",
                "effects_and_limits": {
                    "result_summary": f"PR-{index:02d}-RESULT-END: scheduling is measured.",
                    "experimental_conditions": "Fixed requests and device configuration.",
                    "limitations": "Results apply to the measured workload.",
                },
                "vllm_status": "open_pr",
                "ascend_applicability": "portable_framework",
                "ascend_evidence": "The scheduler interface can be measured on Ascend.",
                "hardware_dependency": "Device operator support and memory bandwidth.",
                "evidence_refs": evidence(source_id),
            }
        )
    secondary_paper_items = [
        SecondaryPaperItem(
            paper_id=f"secondary-paper-{index:02d}",
            title=f"SECONDARY-PAPER-{index:02d}-END",
            venue_or_year="Synthetic background / 2026",
            route_id=chapters[index % routes]["route_id"],
            check_scope="abstract" if index % 2 == 0 else "fulltext_excerpt",
            check_status="verified",
            triage_decision="supplement",
            impact="Background context for scheduler latency.",
            support="Checked against the declared paper scope.",
            novelty="Related mechanism with limited additional evidence.",
            relevance_reason="Provides background on the scheduling boundary.",
            light_summary=light_summary("PAPER", index),
            evidence_refs=evidence(f"secondary-paper-{index:02d}"),
        )
        for index in range(secondary_papers)
    ]
    secondary_pr_items = [
        SecondaryPRItem(
            pr_id=f"secondary-pr-{index:02d}",
            repository="synthetic-vllm",
            number=42000 + index,
            title=f"SECONDARY-PR-{index:02d}-END",
            route_id=chapters[index % routes]["route_id"],
            check_scope="pr_body" if index % 2 == 0 else "metadata",
            check_status="verified",
            triage_decision="supplement",
            impact="Related scheduler interface behavior.",
            support="Checked against the declared PR scope.",
            novelty="An adjacent implementation worth tracking.",
            relevance_reason="Provides a related scheduler interface example.",
            light_summary=light_summary("PR", index),
            evidence_refs=evidence(f"secondary-pr-{index:02d}"),
        )
        for index in range(secondary_prs)
    ]

    def excluded(kind, count):
        return [
            ExcludedEvidenceItem(
                source_id=f"excluded-{kind}-{index:02d}",
                source_type=kind,
                title=f"EXCLUDED-{kind.upper()}-{index:02d}-END",
                repository="synthetic-vllm" if kind == "pr" else None,
                number=51000 + index if kind == "pr" else None,
                reason_code="outside_scope",
                reason="The checked mechanism does not address the target workload.",
            )
            for index in range(count)
        ]

    merged_items = []
    for kind, cards, count in (("paper", papers, merged_papers), ("pr", prs, merged_prs)):
        for index in range(count):
            card = cards[index % len(cards)]
            companion = MergedCompanionItem(
                source_id=f"merged-{kind}-{index:02d}",
                source_type=kind,
                title=f"MERGED-{kind.upper()}-{index:02d}-END",
                repository="synthetic-vllm" if kind == "pr" else None,
                number=43000 + index if kind == "pr" else None,
                relation_note="Same scheduling mechanism under fixed arrivals.",
                merged_into=card[f"{kind}_id"],
            )
            card.setdefault("merged_companions", []).append(companion)
            # The same record in both locations must render only once on its host card.
            merged_items.append(companion)

    paper_candidates = core_papers + merged_papers + secondary_papers + excluded_papers + 1 + 5
    pr_candidates = core_prs + merged_prs + secondary_prs + excluded_prs + 1 + 7
    coverage = RetrievalCoverageSummary(
        academic_classic_fetched=paper_candidates,
        academic_recent_fetched=7,
        accepted_venue_papers=2,
        ccf_a_papers_read=0,
        vllm_historical_fetched=0,
        vllm_recent_fetched=pr_candidates,
        ascend_fetched=11,
        daily_corpus_hits=13,
        fulltext_read_count=core_papers,
        direct_pr_total=core_prs,
        dropped_shell_pr_count=0,
        notes=["All fixture observations use a controlled synthetic trace."],
        checking_mode="tiered_full",
        uncapped_mode=True,
        verification_complete=True,
        paper_candidates_total=paper_candidates,
        # Each extra core candidate is accounted for by a typed verification issue below.
        core_papers_total=core_papers + 1,
        core_papers_read=core_papers,
        secondary_papers_total=secondary_papers,
        secondary_papers_verified=secondary_papers,
        excluded_papers_count=excluded_papers,
        pr_candidates_total=pr_candidates,
        core_prs_total=core_prs + 1,
        core_prs_carded=core_prs,
        secondary_prs_total=secondary_prs,
        secondary_prs_verified=secondary_prs,
        excluded_prs_count=excluded_prs,
        pr_window_days=30,
        pr_historical_backfill_used=False,
        paper_prefiltered_count=5,
        pr_prefiltered_count=7,
        merged_papers_count=merged_papers,
        merged_prs_count=merged_prs,
        budget_seconds_allocated=900.0,
        budget_seconds_used=123.5,
        max_graph_steps_allocated=400,
        max_graph_steps_used=125,
        stop_reason="all_candidates_verified",
    )
    model = ResearchReportV2(
        report_contract_revision=REPORT_CONTRACT_REVISION,
        audience="agent",
        query="Controlled vLLM and Ascend scheduling study",
        executive_summary={
            "direct_answer": "Compare scheduling mechanisms under a fixed request trace.",
            "key_takeaways": ["Keep workload assumptions attached to each observation."],
            "decision_matrix": [
                {
                    "route_id": route["route_id"],
                    "route_name": route["title"],
                    "method_name": "Bounded scheduling units",
                    "source_type": "paper_and_pr",
                    "source_ids": [*route["paper_ids"], *route["pr_ids"]],
                    "vllm_status": "open_pr",
                    "ascend_applicability": "portable_framework",
                    "key_gain": "Reduce decode queueing under fixed arrivals.",
                    "limitation": "Additional bookkeeping can offset the latency gain.",
                }
                for route in chapters
            ],
        },
        background_and_taxonomy={
            "problem_framing": "Separate compute contention from scheduling latency.",
            "bottleneck_analysis": "Prefill and decode compete for shared resources.",
            "taxonomy_overview": [
                {
                    "route_id": route["route_id"],
                    "name": route["title"],
                    "core_mechanism": "Bound the scheduling unit under fixed arrivals.",
                    "core_idea_summary": "Measure queueing independently of device execution.",
                    "vllm_ascend_status": "A portable scheduler still needs device measurements.",
                    "problem_addressed": "Long prefill work delays decode requests.",
                    "tradeoff": "Smaller units increase bookkeeping overhead.",
                    "source_ids": [*route["paper_ids"], *route["pr_ids"]],
                }
                for route in chapters
            ],
        },
        route_chapters=chapters,
        paper_cards=papers,
        pr_cards=prs,
        engineering_roadmap={
            "needs_porting_or_validation": [
                {
                    "title": "Validate the portable scheduler on Ascend",
                    "route_id": chapters[0]["route_id"],
                    "source_ids": [*chapters[0]["paper_ids"], *chapters[0]["pr_ids"]],
                    "rationale": "Scheduler changes can have device-specific costs.",
                    "action_or_blocker": "Measure latency and throughput on a fixed trace.",
                }
            ]
        },
        appendices={
            "merged_items": merged_items,
            "evidence_catalog": catalog,
            "retrieval_coverage_summary": coverage,
            "secondary_papers": secondary_paper_items,
            "secondary_prs": secondary_pr_items,
            "excluded_papers": excluded("paper", excluded_papers),
            "excluded_prs": excluded("pr", excluded_prs),
            "verification_issues": [
                VerificationIssueItem(
                    source_id="retry-paper",
                    source_type="paper",
                    stage="fulltext_fetch",
                    reason="The fulltext endpoint returned a synthetic timeout.",
                    retryable=True,
                ),
                VerificationIssueItem(
                    source_id="retry-pr",
                    source_type="pr",
                    stage="card_validation",
                    reason="The synthetic PR card needs an explicit workload condition.",
                    retryable=False,
                ),
            ],
        },
    )
    model.delivery_gate = evaluate_delivery_gate(model)
    assert model.delivery_gate.passed, model.delivery_gate.failures
    assert any(
        check.name == "exhaustive_coverage_complete" and check.passed
        for check in model.delivery_gate.checks
    )
    return model


def make_v261_realistic_report():
    """A normal report with a deliberately much larger JSON-only audit ledger."""
    model = make_v26_report(
        core_papers=6,
        core_prs=8,
        secondary_papers=8,
        secondary_prs=7,
        excluded_papers=100,
        excluded_prs=100,
        routes=3,
    )
    core = [*model.paper_cards, *model.pr_cards]
    secondary = [*model.appendices.secondary_papers, *model.appendices.secondary_prs]
    for items, total, namespace in ((core, 24, "core"), (secondary, 40, "secondary")):
        for index in range(total - len(items)):
            owner = items[index % len(items)]
            ref = owner.evidence_refs[0].model_copy(
                update={
                    "ref_id": f"ref-{namespace}-extra-{index:02d}",
                    "quote_excerpt": (
                        f"{namespace.upper()}-EXTRA-{index:02d}-RAW-QUOTE: "
                        + owner.evidence_refs[0].quote_excerpt
                    ),
                }
            )
            owner.evidence_refs.append(ref)
            model.appendices.evidence_catalog.append(ref)
    model.delivery_gate = evaluate_delivery_gate(model)
    assert model.delivery_gate.passed, model.delivery_gate.failures
    return model


@pytest.fixture
def v26_model():
    return make_v26_report()


@pytest.fixture
def agent_envelope(v26_model):
    return {
        "jobId": "agent-job-26",
        "title": "Agent scheduling report",
        "query": "Envelope scheduling query",
        "days": 30,
        "asOf": "2026-11-25",
        "generatedAt": "2026-11-25T01:02:03Z",
        "version": "V2.6-fixture",
        "audience": "human",
        "reportV2": serialize_report_v2(v26_model),
    }


@pytest.fixture
def degraded_v26_report(v26_model):
    appendix = serialize_report_v2(v26_model)["appendices"]
    appendix["retrievalCoverageSummary"].update(
        fulltextReadCount=0,
        directPrTotal=0,
        corePapersTotal=0,
        corePapersRead=0,
        corePrsTotal=0,
        corePrsCarded=0,
        verificationComplete=False,
        stopReason="hard_time_limit",
    )
    return {
        "title": "Degraded scheduling report",
        "query": "Controlled scheduling study",
        "requestedDays": 30,
        **{
            key: appendix[key]
            for key in (
                "secondaryPapers",
                "secondaryPrs",
                "excludedPapers",
                "excludedPrs",
                "verificationIssues",
                "retrievalCoverageSummary",
            )
        },
    }


def parse_frontmatter(document):
    yaml = pytest.importorskip("yaml")
    assert document.startswith("---\n")
    header, separator, body = document[4:].partition("\n---\n")
    assert separator and body.startswith("\n# ")
    metadata = yaml.safe_load(header)
    assert isinstance(metadata, dict)
    return metadata, body


def section(document, number):
    match = re.search(rf"(?ms)^## {number}\. [^\n]+\n(.*?)(?=^## |\Z)", document)
    assert match is not None, number
    return match[1]


def assert_agent_structure(document):
    assert re.findall(r"(?m)^## (.+)$", document) == list(SECTIONS)
    assert not re.search(r"</?[A-Za-z][^>]*>|@import\b|style=", document, re.I)
    assert "\r" not in document
    assert document.endswith("\n") and not document.endswith("\n\n")


def assert_markdown_brackets_balanced(document):
    for opener, closer in BRACKET_PAIRS:
        assert document.count(opener) == document.count(closer), (opener, closer)


def assert_markdown_tables_aligned(document):
    columns = None
    tables = 0
    for line in document.splitlines():
        if not line.startswith("| "):
            columns = None
            continue
        delimiters, escaped = 0, False
        for character in line:
            if character == "|" and not escaped:
                delimiters += 1
            escaped = character == "\\" and not escaped
        if columns is None:
            columns = delimiters
            tables += 1
            assert columns > 2
        assert delimiters == columns, line
    assert tables > 0


def assert_supplementary_markdown_tables(body, papers, prs):
    for index, items in enumerate((papers, prs), 1):
        subsection = body.split(f"### 5.{index} ", 1)[1].split("\n### ", 1)[0]
        rows = [line for line in subsection.splitlines() if line.startswith("| ")]
        assert rows[0] == "| 条目 | 状态 / 出处 | 一句话要点 | 链接 |"
        assert rows[1] == "| --- | --- | --- | --- |"
        assert len(rows) == len(items) + 2
        for row, item in zip(rows[2:], items, strict=True):
            item = (
                item.model_dump()
                if isinstance(item, (SecondaryPaperItem, SecondaryPRItem))
                else reports._normalize_v2(item)
            )
            cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", row)[1:-1]]
            assert len(cells) == 4 and item["title"] in cells[0]
            summary = cells[2]
            assert 0 < len(summary) <= 180
            assert item["light_summary"].startswith(summary.removesuffix("…"))
            if len(item["light_summary"]) > 180:
                assert summary.endswith("…") and item["light_summary"] not in row
            if index == 1:
                assert item["paper_id"] in cells[0]
                assert item["venue_or_year"] in cells[1]
            else:
                assert f"{item['repository']}#{item['number']}" in cells[0]
                assert cells[1] == "开放"
            url = item.get("url")
            assert cells[3] == (f"[{'source' if index == 1 else 'PR'}]({url})" if url else "—")
    assert "**light\\_summary:**" not in body and "#evidence-" not in body


def test_agent_frontmatter_has_every_contract_field(agent_envelope):
    metadata, _ = parse_frontmatter(render_agent_markdown(agent_envelope))
    assert metadata == {
        "format": "research-report-agent-markdown",
        "format_version": 1,
        "schema_version": "research-report-v2",
        "report_contract_revision": 3,
        "audience": "agent",
        "source_audience": "human",
        "job_id": "agent-job-26",
        "title": "Agent scheduling report",
        "query": "Envelope scheduling query",
        "days": 30,
        "as_of": "2026-11-25",
        "generated_at": "2026-11-25T01:02:03Z",
        "report_version": "V2.6-fixture",
        "legacy_mode": False,
        "checking_mode": "tiered_full",
        "uncapped_mode": True,
        "verification_complete": True,
        "delivery_gate_status": "passed",
        "delivery_gate_passed": True,
        "provenance_json_hint": "完整排除台账与原始引文目录已留存于同任务 report.json（Full exclusion ledger and raw evidence provenance catalog are stored in the sibling report.json）。",
        "counts": {
            "routes": 2,
            "core_papers": 3,
            "core_prs": 4,
            "evidence_refs": 7,
            "secondary_papers_verified": 3,
            "secondary_prs_verified": 3,
            "excluded_papers": 6,
            "excluded_prs": 4,
            "paper_prefiltered": 5,
            "pr_prefiltered": 7,
            "merged_papers": 2,
            "merged_prs": 2,
            "verification_issues": 2,
            "legacy_unread_papers": 0,
            "legacy_archived_prs": 0,
        },
        "funnel": {
            "prefiltered": 12,
            "include": 7,
            "merge": 4,
            "supplement": 6,
            "ledger": 10,
            "pr_window_days": 30,
            "pr_historical_backfill_used": False,
        },
        "budget": {
            "budget_seconds_allocated": 900.0,
            "budget_seconds_used": 123.5,
            "max_graph_steps_allocated": 400,
            "max_graph_steps_used": 125,
            "stop_reason": "all_candidates_verified",
        },
        "render_warnings": [],
    }


@pytest.mark.parametrize("report_kind", ["v2", "degraded", "legacy"])
@pytest.mark.parametrize("reverse_fields", [False, True])
@pytest.mark.parametrize(
    ("day_fields", "expected"),
    [
        ({"days": 14}, 14),
        ({"requestedDays": 30}, 30),
        ({"requested_days": 45}, 45),
        ({"days": 14, "requestedDays": 30}, 14),
        ({"days": 0, "requested_days": 45}, 0),
        ({"days": None, "requestedDays": 30}, 30),
        ({"days": "14", "requested_days": 45}, 45),
        ({"requestedDays": 30, "requested_days": 14}, 30),
        ({"requested_days": 14, "requestedDays": 30, "days": 7}, 7),
        *(
            ({"requestedDays": value, "requested_days": 14}, 14)
            for value in (None, "bad", True, 30.5)
        ),
        *(
            ({key: value}, None)
            for key in ("days", "requestedDays", "requested_days")
            for value in (True, "30", 30.5, None)
        ),
        ({}, None),
    ],
)
def test_frontmatter_days_compatibility(
    agent_envelope, degraded_v26_report, report_kind, day_fields, expected, reverse_fields
):
    report = {
        "v2": agent_envelope,
        "degraded": degraded_v26_report,
        "legacy": {"title": "Historical report"},
    }[report_kind]
    report.pop("days", None)
    report.pop("requestedDays", None)
    # A date span must never supply an implicit day count.
    report["coverage"] = {"startDate": "2026-11-01", "endDate": "2026-11-25"}
    report.update(reversed(day_fields.items()) if reverse_fields else day_fields)
    before = deepcopy(report)
    metadata, _ = parse_frontmatter(render_agent_markdown(report))
    assert metadata["days"] == expected
    assert metadata["days"] is None or type(metadata["days"]) is int
    assert report == before


@pytest.mark.parametrize("nested_key", ["reportV2", "report_v2"])
@pytest.mark.parametrize("degraded", [False, True])
@pytest.mark.parametrize("reverse_fields", [False, True])
@pytest.mark.parametrize(
    ("outer_fields", "nested_fields", "expected"),
    [
        ({}, {"days": 14}, 14),
        ({}, {"requestedDays": 30}, 30),
        ({}, {"requested_days": 45}, 45),
        ({"days": 14}, {"days": 7, "requestedDays": 60}, 14),
        ({"days": "14", "requestedDays": 30}, {"days": 7, "requested_days": 45}, 7),
        ({"days": None}, {"requestedDays": 21}, 21),
        ({"days": True}, {"requestedDays": 45}, 45),
        ({"requestedDays": 30}, {"days": 14}, 14),
        ({"requested_days": 30}, {"requestedDays": 45}, 45),
        ({}, {"requestedDays": 30, "requested_days": 14}, 30),
        ({}, {"requestedDays": None, "requested_days": 14}, 14),
        ({}, {"requestedDays": "bad", "requested_days": 14}, 14),
        ({"requestedDays": 30}, {"requestedDays": 45}, 30),
        ({"requested_days": 14}, {"requested_days": 45}, 14),
        ({"days": False}, {"days": "30", "requestedDays": 30.5}, None),
    ],
)
def test_frontmatter_days_priority_includes_nested_data(
    agent_envelope, outer_fields, nested_fields, expected, nested_key, degraded, reverse_fields
):
    agent_envelope.pop("days")
    payload = agent_envelope.pop("reportV2")
    if degraded:
        payload = {"schemaVersion": "research-report-v2"}
    agent_envelope.update(reversed(outer_fields.items()) if reverse_fields else outer_fields)
    payload.update(reversed(nested_fields.items()) if reverse_fields else nested_fields)
    agent_envelope[nested_key] = payload
    before = deepcopy(agent_envelope)
    metadata, _ = parse_frontmatter(render_agent_markdown(agent_envelope))
    assert metadata["days"] == expected
    assert metadata["days"] is None or type(metadata["days"]) is int
    assert metadata["legacy_mode"] is degraded
    assert agent_envelope == before


@pytest.mark.parametrize("enveloped", [False, True])
def test_typed_v26_and_envelope_are_pure_deterministic_and_do_not_evaluate_gate(
    v26_model, enveloped, monkeypatch
):
    assert REPORT_CONTRACT_REVISION == v26_model.report_contract_revision == 3
    appendix = v26_model.appendices
    for items, cls in (
        (appendix.secondary_papers, SecondaryPaperItem),
        (appendix.secondary_prs, SecondaryPRItem),
        (appendix.excluded_papers + appendix.excluded_prs, ExcludedEvidenceItem),
        (appendix.verification_issues, VerificationIssueItem),
        (appendix.merged_items, MergedCompanionItem),
    ):
        assert items and all(isinstance(item, cls) for item in items)
    assert isinstance(appendix.retrieval_coverage_summary, RetrievalCoverageSummary)
    for card in [*v26_model.paper_cards, *v26_model.pr_cards]:
        assert all(isinstance(item, MergedCompanionItem) for item in card.merged_companions)
    assert all(
        item.triage_decision == "supplement" and item.impact and item.support and item.novelty
        for item in [*appendix.secondary_papers, *appendix.secondary_prs]
    )
    report = (
        {
            "jobId": "typed-job",
            "days": 30,
            "audience": "agent",
            "reportV2": serialize_report_v2(v26_model),
        }
        if enveloped
        else v26_model
    )
    before = deepcopy(report)
    model_before = v26_model.model_dump(mode="json")
    evaluate = Mock(side_effect=AssertionError("Rendering must not reevaluate delivery"))
    for module in (report_schema, reports, markdown_report):
        monkeypatch.setattr(module, "evaluate_delivery_gate", evaluate, raising=False)
    first = render_agent_markdown(report)
    assert render_agent_markdown(report) == first
    assert report == before and v26_model.model_dump(mode="json") == model_before
    evaluate.assert_not_called()
    assert_agent_structure(first)
    metadata, _ = parse_frontmatter(first)
    assert metadata["source_audience"] == metadata["audience"] == "agent"
    assert metadata["job_id"] == ("typed-job" if enveloped else None)
    assert metadata["days"] == (30 if enveloped else None)
    assert metadata["delivery_gate_status"] == "passed"
    assert metadata["render_warnings"] == []


@pytest.mark.parametrize("number", [float("nan"), float("inf"), -float("inf"), 1e-20, 1e20])
def test_frontmatter_round_trips_controls_cjk_and_nonfinite_numbers(agent_envelope, number):
    special = '中文 "引号": C:\\bench\\report\n换行\r回车\t制表\x00\x01\x1f\x7f\x85\x9f\u2028\u2029 <script>'
    keys = ("title", "query", "jobId", "asOf", "generatedAt", "version")
    agent_envelope.update(dict.fromkeys(keys, special))
    coverage = agent_envelope["reportV2"]["appendices"]["retrievalCoverageSummary"]
    coverage["budgetSecondsAllocated"] = number
    before = json.dumps(agent_envelope, ensure_ascii=True, sort_keys=True)
    document = render_agent_markdown(agent_envelope)
    metadata, _ = parse_frontmatter(document)
    for key in ("title", "query", "job_id", "as_of", "generated_at", "report_version"):
        assert metadata[key] == special
    if number in (1e-20, 1e20):
        assert metadata["budget"]["budget_seconds_allocated"] == number
        assert metadata["render_warnings"] == []
    else:
        assert metadata["budget"]["budget_seconds_allocated"] is None
        assert metadata["render_warnings"] == [
            "Non-finite number at frontmatter.budget.budget_seconds_allocated; rendered as null."
        ]
    assert render_agent_markdown(agent_envelope) == document
    assert json.dumps(agent_envelope, ensure_ascii=True, sort_keys=True) == before
    assert_agent_structure(document)


@pytest.mark.parametrize(
    ("gate", "status", "passed"),
    [
        ({"passed": True, "checks": [{"name": "fixture", "passed": True}]}, "passed", True),
        (
            {"passed": False, "checks": [{"name": "fixture", "passed": False}]},
            "failed",
            False,
        ),
        (None, "unevaluated", None),
        ({}, "unevaluated", None),
        ({"passed": False}, "unevaluated", None),
        ({"passed": False, "checks": [], "failures": []}, "unevaluated", None),
    ],
)
def test_delivery_gate_states_are_preserved(agent_envelope, gate, status, passed):
    nested = agent_envelope["reportV2"]
    if gate is None:
        nested.pop("deliveryGate")
    else:
        nested["deliveryGate"] = gate
    metadata, body = parse_frontmatter(render_agent_markdown(agent_envelope))
    assert metadata["delivery_gate_status"] == status
    assert metadata["delivery_gate_passed"] is passed
    assert f"**Status:** {status}" in section(body, 8)


def test_markdown_table_cells_escape_pipes_backslashes_newlines_and_html(agent_envelope):
    payload = "left | C:\\bench\n<script>evil</script> > right"
    nested = agent_envelope["reportV2"]
    row = nested["executiveSummary"]["decisionMatrix"][0]
    for key in ("routeName", "methodName", "keyGain", "limitation"):
        row[key] = payload
    nested["appendices"]["verificationIssues"][0].update(stage=payload, reason=payload)
    nested["deliveryGate"]["checks"][0]["detail"] = payload
    document = render_agent_markdown(agent_envelope)
    table = [line for line in section(document, 1).splitlines() if line.startswith("| ")]
    assert len(table) == 4
    for line in table:
        delimiters, escaped = 0, False
        for character in line:
            if character == "|" and not escaped:
                delimiters += 1
            escaped = character == "\\" and not escaped
        assert delimiters == 10, line  # Nine columns, including both outer borders.
    escaped_payload = r"left \| C:\\bench ; &lt;script&gt;evil&lt;/script&gt; &gt; right"
    assert table[2].count(escaped_payload) == 4
    assert section(document, 7).count(escaped_payload) == 2
    assert escaped_payload in section(document, 8)
    assert_markdown_tables_aligned(document)
    assert_agent_structure(document)


@pytest.mark.parametrize(
    "url", ["javascript:alert(1)", "file:///etc/passwd", "data:text/html,untrusted"]
)
@pytest.mark.parametrize(
    "location", ["core_paper", "core_pr", "secondary_paper", "secondary_pr", "excluded", "ref"]
)
def test_unsafe_source_urls_are_plain_text_never_markdown_links(agent_envelope, url, location):
    nested = agent_envelope["reportV2"]
    appendix = nested["appendices"]
    targets = {
        "core_paper": nested["paperCards"][0],
        "core_pr": nested["prCards"][0],
        "secondary_paper": appendix["secondaryPapers"][0],
        "secondary_pr": appendix["secondaryPrs"][0],
        "excluded": appendix["excludedPapers"][0],
        "ref": appendix["evidenceCatalog"][0],
    }
    target = targets[location]
    if location == "ref":
        target["sourceUrl"] = url
        nested["paperCards"][0]["title"] = url
    else:
        target.update(title=url, url=url)
    document = render_agent_markdown(agent_envelope)
    assert (url in document) is (location != "excluded")
    destinations = re.findall(r"\]\(([^)]*)\)", document)
    assert all(destination.startswith("https://") for destination in destinations)
    assert "#evidence-" not in document
    assert_agent_structure(document)


def test_https_sources_are_links_and_core_evidence_uses_inline_ref_codes(agent_envelope):
    paper = agent_envelope["reportV2"]["paperCards"][0]
    paper.update(title="Safe source", url="https://example.test/paper")
    document = render_agent_markdown(agent_envelope)
    assert "[Safe source](https://example.test/paper)" in section(document, 3)
    ref_id = paper["evidenceRefs"][0]["refId"]
    assert f"- **Evidence:** `{ref_id}`" in section(document, 3)
    assert "#evidence-" not in document
    assert "Safe source" not in section(document, 6)
    assert "report.json" in section(document, 6)


@pytest.mark.parametrize("unsafe", [False, True])
def test_core_merged_companions_are_compact_deduplicated_and_url_safe(agent_envelope, unsafe):
    nested = agent_envelope["reportV2"]
    companion = nested["paperCards"][0]["mergedCompanions"][0]
    companion.update(title="javascript:alert(1)" if unsafe else "Merged scheduling study")
    companion["url"] = "javascript:alert(1)" if unsafe else "https://example.test/companion"
    before = deepcopy(agent_envelope)
    document = render_agent_markdown(agent_envelope)
    core = section(document, 3)
    lines = [line for line in core.splitlines() if line.startswith("- **同类合并项：** ")]
    assert len(lines) == 4
    assert sum(line.count(companion["title"]) for line in lines) == 1
    assert all("Same scheduling mechanism under fixed arrivals." in line for line in lines)
    for item in nested["appendices"]["mergedItems"]:
        if item["sourceType"] == "pr":
            assert core.count(f"{item['repository']}#{item['number']}") == 1
    if unsafe:
        assert "javascript:alert(1)" in core
        assert "](javascript:" not in core
    else:
        assert (
            "[Merged scheduling study（Same scheduling mechanism under fixed arrivals.）](https://example.test/companion)"
            in core
        )
    assert agent_envelope == before
    assert_markdown_tables_aligned(document)
    assert_agent_structure(document)


def test_shared_core_cards_are_rendered_once_and_unrouted_cards_are_kept(agent_envelope):
    nested = agent_envelope["reportV2"]
    routes = nested["routeChapters"]
    routes[1]["paperIds"].append("core-paper-00")
    routes[1]["prIds"].append("core-pr-00")
    for route in routes:
        route["paperIds"] = [key for key in route["paperIds"] if key != "core-paper-02"]
        route["prIds"] = [key for key in route["prIds"] if key != "core-pr-03"]
    body = section(render_agent_markdown(agent_envelope), 3)
    first, second = body.split("\n### 3.2. ROUTE-01-END\n", 1)
    second, unassigned = second.split("\n### 3.0. Unassigned Core Evidence\n", 1)
    for kind in ("PAPER", "PR"):
        for part in ("PROBLEM", "METHOD", "RESULT"):
            marker = f"{kind}-00-{part}-END"
            assert body.count(marker) == first.count(marker) == 1
            assert marker not in second and marker not in unassigned
    for kind in ("paper", "pr"):
        assert f"See full card: `core-{kind}-00`" in second
    assert second.count("rendered in Section 3.1") == 2
    assert "core-paper-02" in unassigned and "core-pr-03" in unassigned
    assert "PAPER-02-METHOD-END" in unassigned and "PR-03-RESULT-END" in unassigned
    assert len(re.findall(r"(?m)^#### .*Core Paper", body)) == 3
    assert len(re.findall(r"(?m)^#### .*Core PR", body)) == 4
    for heading in (
        "**1. Research problem**",
        "**2. Method and design**",
        "**3. Results, conditions and limitations**",
    ):
        assert body.count(heading) == 7


def test_supplementary_references_use_one_compact_row_per_item(v26_model):
    appendix = v26_model.appendices
    for index, item in enumerate([*appendix.secondary_papers, *appendix.secondary_prs]):
        item.url = f"https://example.test/supplement/{index}"
    document = render_agent_markdown(v26_model)
    assert_supplementary_markdown_tables(
        section(document, 5), appendix.secondary_papers, appendix.secondary_prs
    )
    assert_markdown_tables_aligned(document)


def test_provenance_summary_counts_core_refs_without_dumping_any_quotes(agent_envelope):
    catalog = agent_envelope["reportV2"]["appendices"]["evidenceCatalog"]
    clean_quotes = [item["quoteExcerpt"] for item in catalog]
    catalog.extend(
        [
            {
                "refId": "broken-table",
                "sourceId": "core-paper-00",
                "section": "Broken extraction",
                "quoteExcerpt": "| discarded | cells |\n| --- | --- |\n| B9999 | value |",
            },
            {
                "refId": "alias-ref",
                "sourceId": "core-paper-00",
                "section": "Alias extraction",
                "quoteExcerpt": "The block B9999 records fixed workload conditions.",
            },
        ]
    )
    document = render_agent_markdown(agent_envelope)
    metadata, _ = parse_frontmatter(document)
    body = section(document, 6)
    assert metadata["counts"]["evidence_refs"] == 9
    assert "Core evidence references indexed: 9" in body
    assert "report.json" in body
    for quote in clean_quotes:
        assert len(quote) > 350
        assert quote.split(":", 1)[0] not in body
    assert "discarded" not in body and "| --- |" not in body and "B9999" not in body
    assert "已过滤断表" not in body and "records fixed workload conditions." not in body
    assert "#### Evidence " not in body and "| " not in body


def test_exclusion_audit_issues_and_render_diagnostics_are_complete(agent_envelope):
    appendix = agent_envelope["reportV2"]["appendices"]
    appendix["secondaryPapers"].append(deepcopy(appendix["secondaryPapers"][0]))
    conflicting = deepcopy(appendix["evidenceCatalog"][0])
    conflicting.update(sourceId="core-pr-00", quoteExcerpt="Conflicting source quote.")
    appendix["evidenceCatalog"].append(conflicting)
    before = deepcopy(agent_envelope)
    document = render_agent_markdown(agent_envelope)
    metadata, _ = parse_frontmatter(document)
    audit = section(document, 7)
    diagnostics = section(document, 8).split("### 8.5 Rendering Diagnostics", 1)[1]
    for item in appendix["excludedPapers"] + appendix["excludedPrs"]:
        assert item["sourceId"] not in document and item["title"] not in document
        assert item["reason"] not in audit and item["reasonCode"] not in audit
    for row in (
        "| 预筛排除 (prefiltered) | 5 | 7 | 12 |",
        "| 核心入选 (include) | 4 | 5 | 9 |",
        "| 同类合并 (merge) | 2 | 2 | 4 |",
        "| 次要参考 (supplement) | 3 | 3 | 6 |",
        "| 初筛排除 (ledger) | 6 | 4 | 10 |",
    ):
        assert row in audit
    assert "report.json" in audit
    for issue in appendix["verificationIssues"]:
        assert all(issue[key] in audit for key in ("sourceId", "stage", "reason"))
        assert str(issue["retryable"]).lower() in audit
    warnings = metadata["render_warnings"]
    assert len(warnings) == 2
    assert any("Duplicate source ID 'secondary-paper-00'" in warning for warning in warnings)
    assert any("Conflicting ref_id 'ref-core-paper-00'" in warning for warning in warnings)
    for warning in warnings:
        assert warning.replace("_", r"\_") in diagnostics
    assert metadata["counts"]["secondary_papers_verified"] == 3
    assert "Conflicting source quote." not in section(document, 6)
    assert agent_envelope == before


@pytest.mark.parametrize("hard_stop", [False, True])
def test_coverage_tiered_counts_budget_and_gate_checks_are_explicit(v26_model, hard_stop):
    coverage = v26_model.appendices.retrieval_coverage_summary
    if hard_stop:
        coverage.verification_complete = False
        coverage.stop_reason = "hard_time_limit"
        v26_model.delivery_gate = evaluate_delivery_gate(v26_model)
    document = render_agent_markdown(v26_model)
    metadata, _ = parse_frontmatter(document)
    body = section(document, 8)
    for label in (
        "### 8.1 Retrieval Coverage",
        "### 8.2 Two-Stage Funnel & Verification Completeness",
        "### 8.3 Elastic Budget and Stop Reason",
        "### 8.4 Delivery Gate Checks",
        "### 8.5 Rendering Diagnostics",
        "经典学术",
        "论文候选总数",
        "核心入选论文数",
        "次要论文已核查数",
        "核心 PR 已成卡数",
        "次要 PR 已核查数",
        "初筛排除论文数",
        "初筛排除 PR 数",
        "分配预算（秒）",
        "已用图步骤数",
    ):
        assert label in body
    assert "tiered\\_full" in body
    assert "| 分配预算（秒） | 900.0 |" in body
    assert "| 已用预算（秒） | 123.5 |" in body
    for label, value in (
        ("PR 时间窗（天）", "30"),
        ("PR 历史补检", "否"),
        ("论文预筛排除数", "5"),
        ("PR 预筛排除数", "7"),
        ("同类合并论文数", "2"),
        ("同类合并 PR 数", "2"),
    ):
        assert f"| {label} | {value} |" in body
    for check in v26_model.delivery_gate.checks:
        assert f"`{check.name}`" in body
    assert "`exhaustive_coverage_complete`" in body
    assert metadata["verification_complete"] is (not hard_stop)
    assert metadata["delivery_gate_passed"] is (not hard_stop)
    assert metadata["budget"]["stop_reason"] == coverage.stop_reason
    assert coverage.stop_reason.replace("_", r"\_") in body
    if hard_stop:
        assert "exhaustive_coverage_complete" in v26_model.delivery_gate.failures


@pytest.mark.parametrize("nested_key", ["reportV2", "report_v2"])
@pytest.mark.parametrize("with_catalog", [False, True])
@pytest.mark.parametrize(
    "report_v2",
    [
        None,
        "missing",
        "invalid",
        True,
        [],
        {},
        {"schemaVersion": "research-report-v2"},
        {"executiveSummary": {}, "routeChapters": []},
        {"executiveSummary": None, "routeChapters": "bad"},
        {"executiveSummary": {"directAnswer": "x"}},
        {
            "appendices": {
                "secondaryPapers": [{"paperId": "stale-nested-paper", "title": "Stale paper"}],
                "retrievalCoverageSummary": {"checkingMode": "legacy"},
            }
        },
    ],
)
def test_degraded_v26_preserves_top_level_appendices_coverage_and_budget(
    degraded_v26_report, report_v2, nested_key, with_catalog
):
    report = degraded_v26_report
    if report_v2 != "missing":
        report[nested_key] = report_v2
    if with_catalog:
        report["evidenceCatalog"] = [
            {
                "refId": "catalog-only",
                "sourceId": report["secondaryPapers"][0]["paperId"],
                "quoteExcerpt": "Independent top-level catalog evidence.",
                "metrics": ["catalog metric"],
            }
        ]
    report["synthesisStatus"] = "no_core_items" if report_v2 == "missing" else "failed"
    before = deepcopy(report)
    document = render_agent_markdown(report)
    metadata, _ = parse_frontmatter(document)
    assert metadata["legacy_mode"] is True
    assert metadata["checking_mode"] == "tiered_full"
    assert metadata["uncapped_mode"] is True
    assert metadata["verification_complete"] is False
    assert metadata["days"] == 30
    assert metadata["counts"] == {
        "routes": 0,
        "core_papers": 0,
        "core_prs": 0,
        "evidence_refs": 0,
        "secondary_papers_verified": 3,
        "secondary_prs_verified": 3,
        "excluded_papers": 6,
        "excluded_prs": 4,
        "paper_prefiltered": 5,
        "pr_prefiltered": 7,
        "merged_papers": 2,
        "merged_prs": 2,
        "verification_issues": 2,
        "legacy_unread_papers": 0,
        "legacy_archived_prs": 0,
    }
    assert metadata["budget"] == {
        "budget_seconds_allocated": 900.0,
        "budget_seconds_used": 123.5,
        "max_graph_steps_allocated": 400,
        "max_graph_steps_used": 125,
        "stop_reason": "hard_time_limit",
    }
    secondary, provenance = section(document, 5), section(document, 6)
    assert metadata["funnel"] == {
        "prefiltered": 12,
        "include": 0,
        "merge": 4,
        "supplement": 6,
        "ledger": 10,
        "pr_window_days": 30,
        "pr_historical_backfill_used": False,
    }
    assert "report.json" in metadata["provenance_json_hint"]
    assert "Core evidence references indexed: 0" in provenance
    assert "report.json" in provenance and "| " not in provenance
    if with_catalog:
        assert "catalog-only" not in provenance
        assert "Independent top-level catalog evidence." not in document
        assert "catalog metric" not in document
    assert "Legacy report does not contain V2.6 verified secondary items." not in secondary
    assert_supplementary_markdown_tables(
        secondary, report["secondaryPapers"], report["secondaryPrs"]
    )
    for item in report["secondaryPapers"] + report["secondaryPrs"]:
        assert item["title"] not in provenance
        for ref in item["evidenceRefs"]:
            assert ref["refId"] not in provenance
            assert ref["quoteExcerpt"].split(":", 1)[0] not in document
    audit = section(document, 7)
    inventory = audit.split("### 7.3 Legacy Unverified Inventories", 1)[1]
    for item in report["excludedPapers"] + report["excludedPrs"]:
        assert all(item[key] not in document for key in ("sourceId", "title"))
        assert item["reasonCode"] not in audit and item["reason"] not in audit
    assert "| 预筛排除 (prefiltered) | 5 | 7 | 12 |" in audit
    assert "| 初筛排除 (ledger) | 6 | 4 | 10 |" in audit
    assert "report.json" in audit
    for issue in report["verificationIssues"]:
        assert all(issue[key] in audit for key in ("sourceId", "stage", "reason"))
        assert issue["sourceId"] not in inventory
    coverage = reports._normalize_v2(report["retrievalCoverageSummary"])
    coverage_body = section(document, 8)
    for key, label in (*reports._V2_COVERAGE, *reports._V26_COVERAGE, *reports._V26_BUDGET):
        value = coverage[key]
        if isinstance(value, bool):
            value = "\u662f" if value else "\u5426"
        value = str(value).replace("_", r"\_")
        assert f"| {label} | {value} |" in coverage_body
    assert all(note in coverage_body for note in coverage["notes"])
    assert report == before and render_agent_markdown(report) == document
    assert_agent_structure(document)


@pytest.mark.parametrize("nested_key", ["reportV2", "report_v2"])
@pytest.mark.parametrize("appendix_kind", ["valid", None, "invalid", [], True])
def test_invalid_v2_nested_appendices_fall_back_safely(
    degraded_v26_report, nested_key, appendix_kind
):
    report = degraded_v26_report
    report["evidenceCatalog"] = [{"refId": "catalog-only", "quoteExcerpt": "Catalog fallback."}]
    expected = render_agent_markdown(report)
    if appendix_kind == "valid":
        appendix = {
            key: report.pop(key)
            for key in (
                "secondaryPapers",
                "secondaryPrs",
                "excludedPapers",
                "excludedPrs",
                "verificationIssues",
                "evidenceCatalog",
                "retrievalCoverageSummary",
            )
        }
    else:
        appendix = appendix_kind
    report[nested_key] = {"schemaVersion": "research-report-v2", "appendices": appendix}
    before = deepcopy(report)
    document = render_agent_markdown(report)
    assert document == expected
    assert parse_frontmatter(document)[0]["legacy_mode"] is True
    assert report == before


@pytest.mark.parametrize("reverse_fields", [False, True])
@pytest.mark.parametrize("invalid_camel", [None, {}, {"schemaVersion": "research-report-v2"}])
def test_frontmatter_days_use_the_valid_nested_v2_alias(
    agent_envelope, invalid_camel, reverse_fields
):
    agent_envelope.pop("days")
    payload = agent_envelope.pop("reportV2")
    payload.update(requestedDays=None, requested_days=14)
    fields = {"reportV2": invalid_camel, "report_v2": payload}
    agent_envelope.update(reversed(fields.items()) if reverse_fields else fields)
    before = deepcopy(agent_envelope)
    metadata, _ = parse_frontmatter(render_agent_markdown(agent_envelope))
    assert metadata["legacy_mode"] is False
    assert metadata["days"] == 14
    assert agent_envelope == before


@pytest.mark.parametrize("in_unread", [False, True])
@pytest.mark.parametrize("relevance", ["direct", "related"])
def test_degraded_v26_classified_sources_do_not_leak_into_core_or_legacy_inventories(
    degraded_v26_report, in_unread, relevance
):
    report = degraded_v26_report
    paper_sources = [
        {"id": item.get("paperId") or item.get("sourceId"), "title": item["title"]}
        for item in report["secondaryPapers"] + report["excludedPapers"]
    ]
    pr_sources = [
        {"id": item.get("prId") or item.get("sourceId"), "title": item.get("title")}
        for item in report["secondaryPrs"]
        + report["excludedPrs"]
        + [issue for issue in report["verificationIssues"] if issue["sourceType"] == "pr"]
    ]
    report["papers"] = [
        *paper_sources,
        {"id": "kept-core-paper", "title": "Kept core paper"},
        {"id": "kept-unread-paper", "title": "Kept unread paper"},
    ]
    report["unreadPaperIndex"] = [
        *(paper_sources if in_unread else []),
        {"paperId": "kept-unread-paper", "title": "Kept unread paper"},
    ]
    report["pullRequests"] = [
        *pr_sources,
        {"id": "kept-core-pr", "title": "Kept core PR"},
        {"id": "kept-archive-pr", "title": "Kept archived PR"},
    ]
    report["prProgress"] = [
        *({"sourceId": item["id"], "relevance": relevance} for item in pr_sources),
        {"sourceId": "kept-core-pr", "relevance": "direct"},
        {"sourceId": "kept-archive-pr", "relevance": "related"},
    ]
    before = deepcopy(report)
    document = render_agent_markdown(report)
    metadata, _ = parse_frontmatter(document)
    core = section(document, 3)
    inventory = section(document, 7).split("### 7.3 Legacy Unverified Inventories", 1)[1]
    for source in paper_sources + pr_sources:
        assert source["id"] not in core and source["id"] not in inventory
    assert "Kept core paper" in core and "Kept core PR" in core
    assert "Kept unread paper" in inventory and "Kept archived PR" in inventory
    for key in ("core_papers", "core_prs", "legacy_unread_papers", "legacy_archived_prs"):
        assert metadata["counts"][key] == 1
    assert report == before


@pytest.mark.parametrize("nonempty_appendix", [False, True])
def test_degraded_v26_appendix_precedence_and_non_none_coverage_merge(
    degraded_v26_report, nonempty_appendix
):
    report = degraded_v26_report
    keys = (
        "secondaryPapers",
        "secondaryPrs",
        "excludedPapers",
        "excludedPrs",
        "verificationIssues",
    )
    appendix = {
        key: [dict(report[key][0], title=f"Appendix {key}")] if nonempty_appendix else []
        for key in keys
    }
    appendix["retrievalCoverageSummary"] = {
        "checkingMode": None,
        "uncappedMode": False,
        "verificationComplete": None,
        "budgetSecondsUsed": 0,
        "maxGraphStepsUsed": None,
        "stopReason": None,
        "notes": ["Appendix coverage note."],
    }
    report["evidenceCatalog"] = [{"refId": "outer-only", "quoteExcerpt": "Outer catalog."}]
    appendix["evidenceCatalog"] = (
        [{"refId": "appendix-only", "quoteExcerpt": "Appendix catalog."}]
        if nonempty_appendix
        else []
    )
    report["appendices"] = appendix
    before = deepcopy(report)
    context = markdown_report._legacy_context(report)
    assert context["is_v26"] is True
    for key in keys:
        normalized_key = next(iter(reports._normalize_v2({key: []})))
        expected = reports._normalize_v2(appendix[key] if nonempty_appendix else report[key])
        assert context[normalized_key] == context["data"]["appendices"][normalized_key] == expected
    expected_coverage = reports._normalize_v2(report["retrievalCoverageSummary"])
    expected_coverage.update(
        uncapped_mode=False, budget_seconds_used=0, notes=["Appendix coverage note."]
    )
    assert context["data"]["appendices"]["retrieval_coverage_summary"] == expected_coverage
    assert ("appendix-only" in context["evidence"]) is nonempty_appendix
    assert ("outer-only" in context["evidence"]) is (not nonempty_appendix)
    document = render_agent_markdown(report)
    metadata, _ = parse_frontmatter(document)
    assert metadata["checking_mode"] == "tiered_full"
    assert metadata["uncapped_mode"] is False
    assert metadata["verification_complete"] is False
    assert metadata["budget"]["budget_seconds_used"] == 0
    assert metadata["budget"]["max_graph_steps_used"] == 125
    assert "Appendix coverage note." in section(document, 8)
    assert report == before


def test_degraded_v26_deduplicates_collections_and_merges_evidence_without_clobbering(
    degraded_v26_report,
):
    report = degraded_v26_report
    for key in ("secondaryPapers", "secondaryPrs", "excludedPapers", "excludedPrs"):
        report[key].append(dict(report[key][0], title="Duplicate must be discarded"))
    first = report["secondaryPapers"][0]
    ref_id = first["evidenceRefs"][0]["refId"]
    report["evidenceCatalog"] = [
        {
            "refId": ref_id,
            "sourceId": first["paperId"],
            "quoteExcerpt": "Original catalog quote.",
            "metrics": ["catalog metric"],
        },
        {"refId": ref_id, "blockId": "merged-block", "metrics": ["catalog metric", "new metric"]},
        {
            "refId": ref_id,
            "sourceId": report["secondaryPrs"][0]["prId"],
            "quoteExcerpt": "Conflicting source quote.",
        },
    ]
    for collection, source_id in (("papers", "kept-core-paper"), ("pullRequests", "kept-core-pr")):
        report[collection] = [
            {
                "id": source_id,
                "title": source_id,
                "evidenceRefs": [
                    {"refId": f"ref-{source_id}", "quoteExcerpt": f"{source_id} quote."}
                ],
            }
        ]
    before = deepcopy(report)
    context = markdown_report._legacy_context(report)
    ref = context["evidence"][ref_id]
    assert ref["source_id"] == first["paperId"]
    assert ref["quote_excerpt"] == "Original catalog quote."
    assert ref["block_id"] == "merged-block"
    assert ref["section"] == first["evidenceRefs"][0]["section"]
    assert ref["metrics"] == ["catalog metric", "new metric", "fixed arrival rate"]
    for source_id in ("kept-core-paper", "kept-core-pr"):
        assert context["evidence"][f"ref-{source_id}"]["source_id"] == source_id
    document = render_agent_markdown(report)
    metadata, _ = parse_frontmatter(document)
    warnings = metadata["render_warnings"]
    assert len(warnings) == 5
    for key, id_key in (
        ("secondaryPapers", "paperId"),
        ("secondaryPrs", "prId"),
        ("excludedPapers", "sourceId"),
        ("excludedPrs", "sourceId"),
    ):
        assert any(
            f"Duplicate source ID {report[key][0][id_key]!r}" in warning for warning in warnings
        )
    assert any(f"Conflicting ref_id {ref_id!r}" in warning for warning in warnings)
    assert metadata["counts"]["secondary_papers_verified"] == 3
    assert metadata["counts"]["secondary_prs_verified"] == 3
    assert metadata["counts"]["excluded_papers"] == 6
    assert metadata["counts"]["excluded_prs"] == 4
    assert metadata["counts"]["evidence_refs"] == 2
    assert "Core evidence references indexed: 2" in section(document, 6)
    assert "Original catalog quote." not in section(document, 6)
    assert "Conflicting source quote." not in section(document, 6)
    assert "Duplicate must be discarded" not in document
    diagnostics = section(document, 8).split("### 8.5 Rendering Diagnostics", 1)[1]
    assert all(warning.replace("_", r"\_") in diagnostics for warning in warnings)
    assert report == before


@pytest.mark.parametrize("mode", [None, "unsupported", "legacy", "tiered_full"])
def test_degraded_v26_unknown_checking_mode_is_not_reported_as_legacy(degraded_v26_report, mode):
    degraded_v26_report["retrievalCoverageSummary"]["checkingMode"] = mode
    metadata, _ = parse_frontmatter(render_agent_markdown(degraded_v26_report))
    assert metadata["legacy_mode"] is True
    assert metadata["checking_mode"] == (mode if mode in {"legacy", "tiered_full"} else "unknown")


def test_legacy_inventories_are_explicitly_unverified_and_never_secondary():
    legacy = {
        "title": "Legacy scheduling report",
        "query": "Legacy mixed request scheduling",
        "papers": [
            {"id": "legacy-core", "title": "LEGACY-CORE-PAPER", "abstract": "Core context."},
            {"id": "legacy-unread", "title": "LEGACY-UNREAD-PAPER", "abstract": "Unread."},
        ],
        "pullRequests": [
            {"id": f"legacy-{kind}", "title": f"LEGACY-{kind.upper()}-PR"}
            for kind in ("direct", "related", "deferred")
        ],
        "prProgress": [
            {
                "sourceId": f"legacy-{kind}",
                "relevance": kind,
                "problem": "Long prefill delays decoding.",
                "optimization": "Bound prefill scheduling work.",
                "effects_and_limits": "Only a synthetic fixed trace was checked.",
            }
            for kind in ("direct", "related", "deferred")
        ],
        "unreadPaperIndex": [
            {
                "paperId": "legacy-unread",
                "title": "LEGACY-UNREAD-PAPER",
                "oneLineNote": "Awaiting a fulltext check.",
            }
        ],
    }
    before = deepcopy(legacy)
    document = render_agent_markdown(legacy)
    metadata, _ = parse_frontmatter(document)
    assert metadata["legacy_mode"] is True and metadata["schema_version"] == "legacy"
    assert metadata["counts"]["secondary_papers_verified"] is None
    assert metadata["counts"]["secondary_prs_verified"] is None
    assert metadata["funnel"] is None
    assert "report.json" in metadata["provenance_json_hint"]
    for key in ("paper_prefiltered", "pr_prefiltered", "merged_papers", "merged_prs"):
        assert metadata["counts"][key] is None
    secondary = section(document, 5)
    assert secondary.count("Legacy report does not contain V2.6 verified secondary items.") == 2
    inventory = section(document, 7).split("### 7.3 Legacy Unverified Inventories", 1)[1]
    for title in ("LEGACY-UNREAD-PAPER", "LEGACY-RELATED-PR", "LEGACY-DEFERRED-PR"):
        assert title in inventory and title not in secondary
    assert metadata["counts"]["legacy_unread_papers"] == 1
    assert metadata["counts"]["legacy_archived_prs"] == 2
    assert legacy == before
    assert_agent_structure(document)


def test_v25_markdown_keeps_new_funnel_metadata_explicitly_null(v26_model):
    report = serialize_report_v2(v26_model)
    report.pop("reportContractRevision")
    appendix = report["appendices"]
    for key in (
        "secondaryPapers",
        "secondaryPrs",
        "excludedPapers",
        "excludedPrs",
        "verificationIssues",
        "mergedItems",
    ):
        appendix[key] = []
    for card in report["paperCards"] + report["prCards"]:
        card["mergedCompanions"] = []
    coverage = reports._normalize_v2(appendix["retrievalCoverageSummary"])
    appendix["retrievalCoverageSummary"] = {key: coverage[key] for key, _ in reports._V2_COVERAGE}
    before = deepcopy(report)
    document = render_agent_markdown(report)
    metadata, _ = parse_frontmatter(document)
    assert metadata["legacy_mode"] is False
    assert metadata["checking_mode"] == "legacy" and metadata["funnel"] is None
    assert metadata["counts"]["evidence_refs"] == 13
    for key in ("paper_prefiltered", "pr_prefiltered", "merged_papers", "merged_prs"):
        assert metadata["counts"][key] is None
    assert "report.json" in metadata["provenance_json_hint"]
    assert "Core evidence references indexed: 13" in section(document, 6)
    assert (
        section(document, 5).count("V2/V2.5 report does not contain V2.6 verified secondary items.")
        == 2
    )
    assert_agent_structure(document)
    assert report == before


def test_large_uncapped_markdown_keeps_core_and_supplements_without_excluded_rows():
    model = make_v26_report(
        core_papers=25,
        core_prs=45,
        secondary_papers=40,
        secondary_prs=40,
        excluded_papers=60,
        excluded_prs=60,
        routes=8,
    )
    before = model.model_dump(mode="json")
    document = render_agent_markdown(model)
    metadata, _ = parse_frontmatter(document)
    assert metadata["counts"] == {
        "routes": 8,
        "core_papers": 25,
        "core_prs": 45,
        "evidence_refs": 70,
        "secondary_papers_verified": 40,
        "secondary_prs_verified": 40,
        "excluded_papers": 60,
        "excluded_prs": 60,
        "paper_prefiltered": 5,
        "pr_prefiltered": 7,
        "merged_papers": 2,
        "merged_prs": 2,
        "verification_issues": 2,
        "legacy_unread_papers": 0,
        "legacy_archived_prs": 0,
    }
    for cards, expected in ((model.paper_cards, 25), (model.pr_cards, 45)):
        assert len(cards) == expected
        for card in cards:
            assert card.title in section(document, 3)
    for items in (model.appendices.secondary_papers, model.appendices.secondary_prs):
        assert len(items) == 40
        for item in items:
            assert item.title in section(document, 5) and item.light_summary not in document
    assert_supplementary_markdown_tables(
        section(document, 5), model.appendices.secondary_papers, model.appendices.secondary_prs
    )
    for items in (model.appendices.excluded_papers, model.appendices.excluded_prs):
        assert len(items) == 60
        for item in items:
            assert item.title not in document and item.source_id not in document
    assert len(re.findall(r"(?m)^#### .*Core Paper", document)) == 25
    assert len(re.findall(r"(?m)^#### .*Core PR", document)) == 45
    assert all(opener in document and closer in document for opener, closer in BRACKET_PAIRS)
    assert_markdown_brackets_balanced(document)
    assert_markdown_tables_aligned(document)
    assert_agent_structure(document)
    assert model.model_dump(mode="json") == before


def test_v261_realistic_markdown_stays_slim_with_large_json_only_provenance():
    model = make_v261_realistic_report()
    before = model.model_dump(mode="json")
    appendix = model.appendices
    assert len(model.paper_cards) == 6 and len(model.pr_cards) == 8
    assert len(appendix.merged_items) == 4
    assert len(appendix.secondary_papers) + len(appendix.secondary_prs) == 15
    assert len(appendix.excluded_papers) + len(appendix.excluded_prs) == 200
    assert sum(len(card.evidence_refs) for card in [*model.paper_cards, *model.pr_cards]) == 24
    assert (
        sum(
            len(item.evidence_refs)
            for item in [*appendix.secondary_papers, *appendix.secondary_prs]
        )
        == 40
    )
    document = render_agent_markdown(model)
    metadata, _ = parse_frontmatter(document)
    assert len(document) <= 45_000
    assert metadata["counts"]["evidence_refs"] == 24
    assert metadata["funnel"]["merge"] == 4 and metadata["funnel"]["supplement"] == 15
    for item in [*appendix.excluded_papers, *appendix.excluded_prs]:
        assert item.source_id not in document and item.title not in document
    provenance = section(document, 6)
    assert "Core evidence references indexed: 24" in provenance
    assert "report.json" in provenance and "| " not in provenance
    for ref in appendix.evidence_catalog:
        assert ref.quote_excerpt.split(":", 1)[0] not in provenance
        assert "QUOTE-TAIL-END" not in provenance
    assert_supplementary_markdown_tables(
        section(document, 5), appendix.secondary_papers, appendix.secondary_prs
    )
    assert_markdown_brackets_balanced(document)
    assert_markdown_tables_aligned(document)
    assert_agent_structure(document)
    assert model.model_dump(mode="json") == before


def test_round9_real_report_markdown_replay_is_portable_and_read_only():
    path = Path(__file__).resolve().parents[1] / "outputs/v2-benchmark-verify-r9/report.json"
    if not path.is_file():
        pytest.skip("The local Round 9 report is optional in clean CI checkouts")
    original = path.read_bytes()
    original_mtime = path.stat().st_mtime_ns
    report = json.loads(original)
    before = deepcopy(report)
    document = render_agent_markdown(report)
    metadata, _ = parse_frontmatter(document)
    assert metadata["legacy_mode"] is False
    assert metadata["days"] == report["requestedDays"] == 30
    assert metadata["report_contract_revision"] is None
    assert metadata["counts"]["secondary_papers_verified"] is None
    assert metadata["funnel"] is None
    for key in ("paper_prefiltered", "pr_prefiltered", "merged_papers", "merged_prs"):
        assert metadata["counts"][key] is None
    assert render_agent_markdown(report) == document
    assert_agent_structure(document)
    # Raw quotes and PR bodies can contain numbered list markers such as 1).
    for opener, closer in (("（", "）"), ("【", "】"), ("[", "]")):
        assert document.count(opener) == document.count(closer), (opener, closer)
    assert _unclosed_excerpt_brackets(document) == []
    assert_markdown_tables_aligned(document)
    assert report == before and path.read_bytes() == original
    assert path.stat().st_mtime_ns == original_mtime
