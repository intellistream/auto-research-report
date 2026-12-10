"""Offline reproductions of citation isolation, domain drift and failure semantics."""

import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from xml.sax.saxutils import escape

import httpx
import pytest
import test_topic_research_synthesis as fixture
from test_topic_research_quality import research_report

from sage_vllm_daily.agents.harness import LLMClient, run_structured
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import evidence_reading, query, query_plan, verification
from sage_vllm_daily.topics.evidence_reading import read_evidence, validate_excerpt_bindings
from sage_vllm_daily.topics.quality import apply_research_quality, evaluate_research_quality
from sage_vllm_daily.topics.reports import reader_pr_entries
from sage_vllm_daily.topics.verification import CitationError, Deadline

QUESTION = "ACL Graph 在卸载推理的过程中存在的问题：动态 shape、固定地址、CPU-NPU offload 与 KV cache offload"
NOW = datetime(2026, 12, 9, 1, tzinfo=timezone.utc)
START = NOW - timedelta(days=7)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0)


def sources():
    return [
        {
            "id": f"paper-{index}",
            "summary": f"来源 {index} 🙂\nKV cache offload preserves graph addresses.",
            "title": "LLM graph capture and KV cache offload",
            "url": f"https://arxiv.org/abs/2612.1000{index}",
            "publishedAt": "2026-12-08T00:00:00Z",
            "evidenceLevel": "Synthetic abstract",
            "track": "recent",
        }
        for index in range(6)
    ]


@pytest.mark.parametrize("field", ["summary", "abstract"])
@pytest.mark.parametrize("drift", [0, 2])
def test_exact_unicode_quotes_bind_and_unique_quotes_recover_offsets(field, drift):
    text = "前言🙂\n中文与 English\nKV cache offload 保持地址。结束"
    quote = "中文与 English\nKV cache offload 保持地址。"
    paper = {"id": "paper-1", "summary": text, field: text}
    reading = fixture.reading(paper)
    start = text.index(quote)
    reading["excerpts"] = [
        {"field": field, "start": start + drift, "end": start + len(quote) + drift, "text": quote}
    ]
    before = deepcopy(reading)
    bound = validate_excerpt_bindings([reading], [paper])[0]["excerpts"][0]
    assert bound == {"field": field, "start": start, "end": start + len(quote), "text": quote}
    assert reading == before


@pytest.mark.parametrize(
    "text,quote,code",
    [
        (
            "KV cache moves to CPU.",
            "The cache is transferred to the host.",
            "quote_not_found_in_source",
        ),
        ("KV cache. KV cache.", "KV cache", "ambiguous_quote_offset"),
        ("Only a useful sentence.", "a", "degenerate_quote"),
        ("prefix ........ suffix", "........", "degenerate_quote"),
        ("aaaaaaaaaaaa", "aaaaaaaa", "ambiguous_quote_offset"),
        ("Only a useful sentence.", " ", "empty_quote"),
        ("   ", "words", "invalid_field"),
    ],
)
def test_recovery_never_accepts_paraphrases_ambiguity_or_degenerate_quotes(text, quote, code):
    paper = {"id": "paper-1", "summary": text}
    reading = fixture.reading(paper)
    reading["excerpts"] = [{"field": "summary", "start": 2, "end": 3, "text": quote}]
    with pytest.raises(CitationError, match=code):
        validate_excerpt_bindings([reading], [paper])


def test_repeated_quote_with_exact_offsets_still_binds():
    paper = {"id": "paper-1", "summary": "KV cache. KV cache."}
    reading = fixture.reading(paper)
    reading["excerpts"] = [{"field": "summary", "start": 10, "end": 18, "text": "KV cache"}]
    assert validate_excerpt_bindings([reading], [paper]) == [reading]


def test_recovered_offsets_cannot_create_duplicate_excerpts():
    paper = sources()[0]
    reading = fixture.reading(paper)
    shifted = {**reading["excerpts"][0], "start": 2, "end": len(paper["summary"]) + 2}
    reading["excerpts"].append(shifted)
    with pytest.raises(CitationError, match="duplicate_excerpt"):
        validate_excerpt_bindings([reading], [paper])


def test_strict_binding_helper_rejects_non_object_readings_as_citation_errors():
    with pytest.raises(CitationError, match="invalid_reading_schema"):
        validate_excerpt_bindings([None], sources())


def test_empty_batch_marks_only_selected_sources_missing_and_keeps_requested_schema():
    schema = evidence_reading.ReadingBatch.model_json_schema()
    items = schema["properties"]["readings"]
    assert items["minItems"] == 1 and items["maxItems"] == 6
    assert items["items"] == {"$ref": "#/$defs/EvidenceReading"}
    assert schema["$defs"]["Excerpt"]["properties"]["field"]["enum"] == [
        "summary",
        "abstract",
        "fullText",
    ]
    papers = sources()
    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(lambda _: fixture.response({"readings": []})),
        api_key="public-fixture-key",
    ) as model:
        records = read_evidence(papers, [], {}, model, Deadline())
    assert len(records) == 6
    assert all(row["reasonCode"] == "missing_source_in_batch" for row in records)


@pytest.mark.parametrize(
    "fault,code",
    [
        ("quote", "quote_not_found_in_source"),
        ("missing", "missing_source_in_batch"),
        ("depth", "invalid_read_depth"),
        ("depth_schema", "invalid_read_depth"),
        ("field", "invalid_field"),
        ("field_schema", "invalid_field"),
        ("empty", "missing_excerpts"),
        ("duplicate", "duplicate_source_in_batch"),
        ("unknown", "missing_source_in_batch"),
        ("malformed", "missing_source_in_batch"),
        ("diagnostic_schema", "invalid_reading_schema"),
        ("quote_and_missing", "quote_not_found_in_source"),
    ],
)
def test_six_source_batch_keeps_every_other_valid_reading(fault, code):
    papers = sources()
    rows = [fixture.reading(paper) for paper in papers]
    if fault in {"quote", "quote_and_missing"}:
        rows[0]["excerpts"][0]["text"] = (
            "Invented private-looking source content must never be logged"
        )
    elif fault == "missing":
        rows.pop(0)
    elif fault.startswith("depth"):
        rows[0]["readDepth"] = "full_text" if fault == "depth_schema" else "metadata_excerpt"
    elif fault.startswith("field"):
        rows[0]["excerpts"][0]["field"] = "title" if fault == "field_schema" else "abstract"
    elif fault == "empty":
        rows[0]["excerpts"] = []
    elif fault == "duplicate":
        rows[-1] = deepcopy(rows[0])
    elif fault == "malformed":
        rows[0] = None
    elif fault == "diagnostic_schema":
        rows[0].update(readStatus="skipped", excerpts=[], reasonCode=[])
    else:
        rows[0]["sourceId"] = "unselected-source"
    if fault == "quote_and_missing":
        rows.pop()
    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(lambda _: fixture.response({"readings": rows})),
        api_key="public-fixture-key",
    ) as model:
        records = read_evidence(papers, [], {}, model, Deadline())
    by_id = {row["sourceId"]: row for row in records}
    assert by_id["paper-0"]["readStatus"] == "failed"
    assert by_id["paper-0"]["reasonCode"] == code
    failed_ids = (
        {"paper-0", "paper-5"} if fault in {"duplicate", "quote_and_missing"} else {"paper-0"}
    )
    for paper in papers:
        record = by_id[paper["id"]]
        assert record["readStatus"] == ("failed" if paper["id"] in failed_ids else "read")
        if paper["id"] not in failed_ids:
            assert record["excerpts"] == fixture.reading(paper)["excerpts"]
        else:
            assert record["excerpts"] == []
            assert paper["summary"] not in json.dumps(record["limitations"], ensure_ascii=False)
    if len(failed_ids) == 2:
        assert by_id["paper-5"]["reasonCode"] == "missing_source_in_batch"
    assert "Invented private-looking" not in json.dumps(records)
    assert [paper["readStatus"] for paper in papers] == [row["readStatus"] for row in records]


def graph_plan():
    # Model-generated plans put graph first, which caused the production fallback.
    plan = query_plan.build_query_plan("ACL Graph")
    return plan.model_copy(update={"originalQuery": QUESTION})


def test_zero_paper_fallback_preserves_mechanism_and_inference_anchors():
    specs = query_plan.build_zero_paper_fallback_queries(graph_plan())
    assert 1 <= len(specs) <= 2
    for spec in specs:
        expression = query_plan.compile_arxiv_query(spec)
        assert "(ti:Graph OR abs:Graph)" not in expression
        assert "(ti:graph OR abs:graph)" not in expression
        assert any(
            term in expression.lower()
            for term in ("graph capture", "acl graph", "cuda graph", "offload")
        )
        assert any(
            term in expression.lower() for term in ("llm", "inference", "language model", "serving")
        )
        assert "cat:cs.*" in expression and "cat:stat.ML" in expression
        assert not {"offload", "offloading"} & set(spec.groups[0]) & set(spec.groups[1])


@pytest.mark.parametrize(
    "word",
    [
        "graph",
        "model",
        "network",
        "system",
        "method",
        "inference",
        "memory",
        "cache",
        "performance",
    ],
)
def test_generic_word_never_becomes_a_bare_fallback(word):
    for spec in query_plan.build_zero_paper_fallback_queries(query_plan.build_query_plan(word)):
        assert spec.groups != [[word]]
        assert len({term.casefold() for group in spec.groups for term in group}) > 1


@pytest.mark.parametrize(
    "text,expected",
    [
        ("aclgraph", "ACL Graph"),
        ("Ascend graph", "Ascend graph"),
        ("CPU-NPU offload", "CPU NPU offload"),
        ("KV cache offload", "KV cache offload"),
        ("weight offload", "weight offload"),
    ],
)
def test_offline_vocabulary_supports_inference_system_synonyms(text, expected):
    plan = query_plan.build_query_plan(text)
    assert any(
        expected.casefold() == term.casefold()
        for concept in plan.concepts
        for term in concept.terms
    )


NEGATIVES = [
    (
        "2612.11708",
        "Operator-Graph Theory of Binary Black Hole Bayesian Networks",
        "Graph models of black holes and gravitational waves.",
        "astro-ph.HE",
    ),
    (
        "2612.11687",
        "MedNav: Graph Navigation for Surgical Procedure Coding",
        "A clinical language model uses a graph for surgical procedure coding.",
        "cs.AI",
    ),
]
POSITIVES = [
    (
        "2612.10001",
        "LLM inference graph capture with KV cache offload",
        "CUDA graph and ACL Graph execution support CPU-NPU offload and weight offload in vLLM serving.",
        "cs.DC",
    ),
    (
        "2612.10002",
        "Graph capture for language model inference",
        "KV cache offload supports graph replay during inference.",
        "cs.LG",
    ),
]


def atom(entries):
    rows = "".join(
        f"<entry><id>https://arxiv.org/abs/{identity}</id><title>{escape(title)}</title>"
        f"<summary>{escape(summary)}</summary><published>2026-12-08T00:00:00Z</published>"
        "<updated>2026-12-08T00:00:00Z</updated><author><name>Offline fixture</name></author>"
        f'<category term="{category}"/><arxiv:primary_category term="{category}"/></entry>'
        for identity, title, summary, category in entries
    )
    return httpx.Response(
        200,
        text=(
            '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom" '
            'xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">'
            f"<opensearch:totalResults>{len(entries)}</opensearch:totalResults><opensearch:startIndex>0</opensearch:startIndex>"
            f"<opensearch:itemsPerPage>24</opensearch:itemsPerPage>{rows}</feed>"
        ),
    )


SHORT_TOPICS = [
    ("LLM", "Efficient LLM Inference", "Language model serving.", "cs.LG"),
    (
        "inference",
        "Efficient Inference for Large Language Models",
        "Inference scheduling for production serving.",
        "cs.DC",
    ),
    ("language model", "Efficient language model inference", "Language models.", "cs.LG"),
]
OTHER_TOPICS = [
    (
        "database offloading",
        "Database Offloading to Smart Storage",
        "We offload SQL operators and joins to storage devices.",
        "cs.DB",
    ),
    (
        "graph",
        "Graph algorithms for shortest paths",
        "Algorithms for computing shortest paths in a graph.",
        "cs.DS",
    ),
    ("consensus", "Raft: A consensus algorithm", "Distributed replicated logs.", "cs.DC"),
    (
        "quantization",
        "Low Bit Quantization for Neural Networks",
        "Quantization enables efficient neural network execution.",
        "cs.LG",
    ),
]


@pytest.mark.parametrize("configured_model", [False, True])
@pytest.mark.parametrize("topic,title,summary,category", SHORT_TOPICS + OTHER_TOPICS)
def test_original_short_topics_keep_relevant_computing_papers(
    configured_model, topic, title, summary, category
):
    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(lambda _: pytest.fail("Short plans need no model call")),
        api_key="public-fixture-key",
    ) as model:
        plan = query_plan.build_query_plan(topic, model if configured_model else None)
    entry = ("2612.10006", title, summary, category)
    with httpx.Client(transport=httpx.MockTransport(lambda _: atom([entry]))) as client:
        papers, coverage = query._search_papers(
            client, plan.recentPaperQueries[0], START, NOW, Deadline(), query_plan=plan
        )
    assert [paper["id"] for paper in papers] == ["arxiv-2612.10006"]
    assert papers[0]["relevanceScore"] > 0
    assert coverage["returned"] == 1


@pytest.mark.parametrize("topic,title,summary,category", SHORT_TOPICS)
def test_short_inference_topics_have_bounded_zero_paper_supplements(
    topic, title, summary, category
):
    specs = query_plan.build_zero_paper_fallback_queries(query_plan.build_query_plan(topic))
    assert 1 <= len(specs) <= 2
    for spec in specs:
        terms = {term.casefold() for group in spec.groups for term in group}
        assert topic.casefold() in terms
        assert len(terms) > 1
        assert "cat:cs.*" in query_plan.compile_arxiv_query(spec)


@pytest.mark.parametrize("topic,title,summary,category", OTHER_TOPICS)
def test_non_inference_supplements_keep_the_original_domain(topic, title, summary, category):
    specs = query_plan.build_zero_paper_fallback_queries(query_plan.build_query_plan(topic))
    assert 1 <= len(specs) <= 2
    for spec in specs:
        terms = {term.casefold() for group in spec.groups for term in group}
        assert topic.casefold() in terms
        assert not terms & {term.casefold() for term in query_plan.SYSTEM_ANCHORS}
        assert not terms & {"graph capture", "graph execution", "cuda graph", "acl graph"}
        assert "cat:cs.*" in query_plan.compile_arxiv_query(spec)


@pytest.mark.parametrize(
    "intent",
    [
        "ACL Graph",
        "aclgraph",
        "Ascend",
        "vLLM",
        "KV cache",
        "CUDA graph",
        "LLM",
        "language model",
        "prefill",
        "decode",
        "serving",
        "推理",
    ],
)
@pytest.mark.parametrize("intent_in_concepts", [False, True])
def test_explicit_inference_intent_keeps_system_anchors(intent, intent_in_concepts):
    plan = query_plan.build_query_plan("offload")
    if intent_in_concepts:
        plan = plan.model_copy(
            update={
                "originalQuery": "graph offloading",
                "concepts": [
                    query_plan.Concept(
                        id="c1",
                        label="Mechanism",
                        terms=["inference" if intent == "推理" else intent, "offload"],
                    )
                ],
            }
        )
    else:
        plan = plan.model_copy(update={"originalQuery": f"{intent} offloading"})
    specs = query_plan.build_zero_paper_fallback_queries(plan)
    assert specs
    assert all(spec.groups[-1] == list(query_plan.SYSTEM_ANCHORS) for spec in specs)


@pytest.mark.parametrize(
    "entry",
    [
        *NEGATIVES,
        (
            "2612.10005",
            "Database graph query offload",
            "We offload SQL graph traversal to storage devices.",
            "cs.DB",
        ),
    ],
)
def test_acl_graph_still_rejects_cross_domain_and_sql_negatives(entry):
    with httpx.Client(transport=httpx.MockTransport(lambda _: atom([entry]))) as client:
        papers, _ = query._search_papers(
            client, ["graph", "offload"], START, NOW, Deadline(), query_plan=graph_plan()
        )
    assert papers == []


def mixed_reading_report(unread_status):
    report = research_report()
    unread = {**deepcopy(report["papers"][0]), "id": "paper-unread", "sourceId": "paper-unread"}
    report["papers"].append(unread)
    report["references"].append({**unread, "kind": "paper"})
    report["evidenceReadings"] = [
        fixture.reading(report["papers"][0]),
        {
            **fixture.reading(unread),
            "readStatus": unread_status,
            "excerpts": [],
            "reasonCode": "quote_not_found_in_source",
        },
    ]
    return report


@pytest.mark.parametrize("unread_status", ["failed", "skipped"])
def test_saved_mixed_report_passes_when_only_read_evidence_is_cited(unread_status):
    report = mixed_reading_report(unread_status)
    saved = deepcopy(report)
    quality = evaluate_research_quality(report)
    assert quality["status"] == "sufficient" and quality["reasonCodes"] == []
    assert quality["evidence"]["papersRead"] == 1
    assert quality["questionCoverage"][0]["sourceIds"] == [report["papers"][0]["id"]]
    assert report == saved


@pytest.mark.parametrize("unread_status", ["failed", "skipped"])
@pytest.mark.parametrize(
    "citation_location", ["body", "abstract", "question", "requirement", "all"]
)
def test_saved_report_blocks_unread_citations_and_assessments(unread_status, citation_location):
    report = mixed_reading_report(unread_status)
    if citation_location in {"body", "all"}:
        report["sections"][0]["sourceIds"].append("paper-unread")
    if citation_location in {"abstract", "all"}:
        report["abstractSourceIds"].append("paper-unread")
    for location, key in (
        ("question", "questionAssessments"),
        ("requirement", "requirementAssessments"),
    ):
        if citation_location in {location, "all"}:
            for assessment in report["review"][key]:
                assessment["sourceIds"].append("paper-unread")
    saved = deepcopy(report)
    apply_research_quality(report)
    quality = report["quality"]
    assert quality["status"] != "sufficient" and quality["reasonCodes"]
    assert quality["evidence"]["papersRead"] == 1
    assert all("paper-unread" not in row["sourceIds"] for row in quality["questionCoverage"])
    if citation_location in {"body", "abstract", "all"}:
        assert "invalid_citations" in quality["reasonCodes"]
    if citation_location in {"question", "all"}:
        assert quality["questionCoverage"][0]["status"] == "unanswered"
    if citation_location == "requirement":
        assert "missing_output" in quality["reasonCodes"]
    for key in ("papers", "pullRequests", "prProgress", "references", "evidenceReadings"):
        assert report[key] == saved[key]


def capped_pr_reading_report(*, include_read_pr=True):
    report = research_report()
    paper = report["papers"][0]
    paper["publishedAt"] = "2026-11-21T17:00:00Z"
    report["pullRequests"] = [
        {
            "id": f"pr-audit-{index}",
            "repository": "vllm-project/vllm",
            "number": 700 + index,
            "url": f"https://github.com/vllm-project/vllm/pull/{700 + index}",
            "title": f"Synthetic inference author material {index}",
            "summary": "Synthetic author description of KV cache buffer reuse.",
            "relevance": "direct",
            "state": "open",
            "event": "updated",
            "eventAt": "2026-11-21T17:00:00Z",
        }
        for index in range(6)
    ]
    report["sources"] = deepcopy([paper, *report["pullRequests"]])
    report["references"].extend({**row, "kind": "pr"} for row in report["pullRequests"])
    report["prProgress"] = [
        {"sourceId": row["id"], "relevance": "direct", "status": "reviewed"}
        for row in report["pullRequests"]
    ]
    report["prCoverage"].update(direct=6)
    report["prReview"] = {
        "status": "approved",
        "approved": True,
        "issues": [],
        "supplementQueries": [],
        "gapAssessments": [],
        "prAssessments": [
            {
                "sourceId": row["id"],
                "sourceIds": [row["id"]],
                "verdict": "supported",
                "relevanceSupported": True,
                "reason": "Only the corresponding PR author material was assessed.",
            }
            for row in report["pullRequests"]
        ],
    }
    selected = evidence_reading._select_sources(
        report["papers"], report["pullRequests"], report["queryPlan"], []
    )
    assert [row["id"] for row in selected] == [paper["id"], *[f"pr-audit-{i}" for i in range(6)]]
    # Freeze a historically saved six-source receipt for the compatibility
    # checks below; new independent PR quotas can read the sixth PR too.
    selected = selected[:6]
    report["evidenceReadings"] = [fixture.reading(row) for row in selected]
    assert (
        validate_excerpt_bindings(
            report["evidenceReadings"], report["papers"], report["pullRequests"]
        )
        == report["evidenceReadings"]
    )
    ids = [paper["id"], "pr-audit-0"] if include_read_pr else [paper["id"]]
    report["abstractSourceIds"] = ids.copy()
    for row in [
        *report["sections"],
        *report["review"]["questionAssessments"],
        *report["review"]["requirementAssessments"],
    ]:
        row["sourceIds"] = ids.copy()
    return report


@pytest.mark.parametrize("include_read_pr", [False, True])
def test_saved_capped_pr_report_allows_verified_read_sources(include_read_pr):
    report = capped_pr_reading_report(include_read_pr=include_read_pr)
    saved = deepcopy(report)
    quality = evaluate_research_quality(report)
    assert report == saved
    assert quality["status"] == "sufficient" and quality["reasonCodes"] == []
    assert quality["evidence"]["papersRead"] == 1
    assert quality["questionCoverage"][0]["sourceIds"] == sorted(report["abstractSourceIds"])


@pytest.mark.parametrize(
    "citation_location", ["body", "abstract", "question", "requirement", "all"]
)
def test_saved_capped_pr_report_blocks_unselected_pr_everywhere(citation_location):
    report = capped_pr_reading_report()
    unselected = "pr-audit-5"
    assert unselected not in {row["sourceId"] for row in report["evidenceReadings"]}
    if citation_location in {"body", "all"}:
        report["sections"][0]["sourceIds"].append(unselected)
    if citation_location in {"abstract", "all"}:
        report["abstractSourceIds"].append(unselected)
    for location, key in (
        ("question", "questionAssessments"),
        ("requirement", "requirementAssessments"),
    ):
        # Keep body assessments consistent so a different gate cannot hide M3.
        if citation_location in {location, "body", "all"}:
            for assessment in report["review"][key]:
                assessment["sourceIds"].append(unselected)
    saved = deepcopy(report)
    quality = evaluate_research_quality(report)
    assert report == saved
    apply_research_quality(report)
    assert report["quality"] == quality
    for key in (
        "papers",
        "pullRequests",
        "sources",
        "prProgress",
        "prCoverage",
        "references",
        "evidenceReadings",
        "prReview",
    ):
        assert report[key] == saved[key]
    assert len(report["sources"]) == len(report["references"]) == 7
    entries = reader_pr_entries(report)
    assert [source["id"] for source, _, _ in entries] == [f"pr-audit-{i}" for i in range(6)]
    assert all(progress["status"] == "reviewed" for _, _, progress in entries)
    assert entries[-1][0]["summary"] == saved["pullRequests"][-1]["summary"]
    assert (
        verification._validate_review(report["prReview"], report, report["sources"])
        == saved["prReview"]
    )
    assert quality["status"] != "sufficient" and quality["reasonCodes"]
    assert quality["evidence"]["papersRead"] == 1
    assert all(unselected not in row["sourceIds"] for row in quality["questionCoverage"])
    if citation_location in {"body", "abstract", "all"}:
        assert "invalid_citations" in quality["reasonCodes"]
    if citation_location in {"body", "question", "all"}:
        assert quality["questionCoverage"][0]["status"] == "unanswered"
    if citation_location == "requirement":
        assert "missing_output" in quality["reasonCodes"]


@pytest.mark.parametrize("receipt", ["read", "absent", "failed", "skipped", "invalid_quote"])
def test_saved_pr_receipts_are_verified_without_a_paper_requirement(receipt):
    report = capped_pr_reading_report()
    report["papers"] = []
    report["abstractSourceIds"] = ["pr-audit-0"]
    for row in [
        *report["sections"],
        *report["review"]["questionAssessments"],
        *report["review"]["requirementAssessments"],
    ]:
        row["sourceIds"] = ["pr-audit-0"]
    record = fixture.reading(report["pullRequests"][0])
    if receipt in {"failed", "skipped"}:
        record.update(readStatus=receipt, excerpts=[])
    elif receipt == "invalid_quote":
        record["excerpts"][0]["text"] = "This quote does not occur in the PR author material."
    report["evidenceReadings"] = [] if receipt == "absent" else [record]
    saved = deepcopy(report)
    quality = evaluate_research_quality(report, requires_papers=False)
    assert report == saved
    assert (quality["status"] == "sufficient") == (receipt == "read")
    assert bool(quality["reasonCodes"]) == (receipt != "read")


@pytest.mark.parametrize("explicit_empty_batch", [False, True])
@pytest.mark.parametrize("cite_pr", [False, True])
def test_legacy_reading_receipts_validate_embedded_papers_without_trusting_prs(
    explicit_empty_batch, cite_pr
):
    report = capped_pr_reading_report(include_read_pr=cite_pr)
    report.pop("evidenceReadings")
    if explicit_empty_batch:
        report["evidenceReadings"] = []
    saved = deepcopy(report)
    quality = evaluate_research_quality(report)
    assert report == saved
    valid_legacy = not explicit_empty_batch and not cite_pr
    assert (quality["status"] == "sufficient") == valid_legacy
    assert quality["evidence"]["papersRead"] == (0 if explicit_empty_batch else 1)
    assert bool(quality["reasonCodes"]) != valid_legacy


def test_category_metadata_and_question_relevance_filter_and_rank_candidates():
    entries = [
        *NEGATIVES,
        *POSITIVES,
        ("2612.10003", "Unrelated graph theory", "Networks and graph algorithms.", "cs.DM"),
    ]
    with httpx.Client(transport=httpx.MockTransport(lambda _: atom(entries))) as client:
        papers, coverage = query._search_papers(
            client, ["graph"], START, NOW, Deadline(), query_plan=graph_plan()
        )
    assert [paper["id"] for paper in papers] == ["arxiv-2612.10001", "arxiv-2612.10002"]
    assert papers[0]["categories"] == ["cs.DC"] and papers[0]["primary_category"] == "cs.DC"
    assert papers[0]["relevanceScore"] >= papers[1]["relevanceScore"] > 0
    assert coverage["returned"] == 2


def test_explicit_core_system_phrase_allows_truly_relevant_cross_category_paper():
    entry = (
        "2612.10004",
        "vLLM graph capture with KV cache offload",
        "CUDA graph execution during language model inference.",
        "physics.comp-ph",
    )
    with httpx.Client(transport=httpx.MockTransport(lambda _: atom([entry]))) as client:
        papers, _ = query._search_papers(
            client, ["graph"], START, NOW, Deadline(), query_plan=graph_plan()
        )
    assert len(papers) == 1 and papers[0]["primary_category"] == "physics.comp-ph"


def test_offload_alone_does_not_make_database_graphs_relevant_to_llm_graph_capture():
    entry = (
        "2612.10005",
        "Database graph query offload",
        "We offload SQL graph traversal to storage devices.",
        "cs.DB",
    )
    with httpx.Client(transport=httpx.MockTransport(lambda _: atom([entry]))) as client:
        papers, _ = query._search_papers(
            client, ["offload"], START, NOW, Deadline(), query_plan=graph_plan()
        )
    assert papers == []


@pytest.mark.parametrize("relevant_on_fallback", [False, True])
def test_irrelevant_candidates_never_stop_supplements_or_reach_reading(
    monkeypatch, relevant_on_fallback
):
    requests = []
    monkeypatch.setattr(query, "build_query_plan", lambda *args, **kwargs: graph_plan())

    def respond(request):
        if request.url.host == "api.github.com":
            return httpx.Response(
                200, json={"total_count": 0, "incomplete_results": False, "items": []}
            )
        assert request.url.host == "export.arxiv.org"
        requests.append(request.url.params["search_query"])
        entries = POSITIVES if relevant_on_fallback and len(requests) == 3 else NEGATIVES
        return atom(entries)

    report = query.run_query(
        QUESTION,
        now=NOW,
        days=7,
        repositories=("vllm-project/vllm",),
        github_token="",
        backend="none",
        transport=httpx.MockTransport(respond),
    )
    ids = {paper["id"] for paper in report["papers"]}
    assert ids == ({"arxiv-2612.10001", "arxiv-2612.10002"} if relevant_on_fallback else set())
    assert len(requests) == (3 if relevant_on_fallback else 4)
    assert len(report["researchProcess"]["supplementRounds"]) == (1 if relevant_on_fallback else 2)
    assert not report["evidenceReadings"]
    assert report["quality"]["status"] != "sufficient"
    if not relevant_on_fallback:
        assert "no_papers" in report["quality"]["reasonCodes"]


@pytest.mark.parametrize("transport_failure", [False, True])
@pytest.mark.parametrize("saturated", [False, True])
def test_batched_model_receipts_distinguish_local_binding_failure_from_model_failure(
    monkeypatch, transport_failure, saturated
):
    def prior_stages(self):
        self.plan = query_plan.build_query_plan("ACL Graph")
        self.papers = sources()
        self.review_status = "approved"
        for _ in range(6):
            run_structured(
                "search",
                "Offline prior stage",
                "fixture",
                query_plan.QueryPlanV1,
                self.deadline.budget("topic-query-plan", 15, 6000),
                client=self.model,
                max_retries=0,
            )
        return None

    def model_response(request):
        wire = json.loads(request.content)
        if evidence_reading.READING_PROMPT in wire["messages"][0]["content"]:
            if transport_failure:
                return httpx.Response(503)
            rows = [fixture.reading(paper) for paper in sources()]
            for row in rows:
                row["excerpts"][0]["text"] = "A paraphrase absent from the source."
            return fixture.response({"readings": rows})
        return fixture.response(query_plan.build_query_plan("ACL Graph").model_dump())

    monkeypatch.setattr(query._ResearchWorkflow, "_run_pr", prior_stages)
    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(model_response),
        api_key="public-fixture-key",
    ) as model:
        report = query.run_query(
            QUESTION,
            now=NOW,
            repositories=("vllm-project/vllm",),
            github_token="",
            model=model,
            transport=httpx.MockTransport(lambda _: pytest.fail("No real sources")),
        )
    if saturated:
        report["coverage"]["sources"].append({"status": "unavailable"})
        report["paperReview"] = {"status": "unavailable"}
        report["researchSynthesis"]["evidenceSynthesisStatus"] = "budget_exhausted"
        report["taxonomy"] = [{"sourceIds": ["unknown-source"]}]
    process, quality = report["researchProcess"], evaluate_research_quality(report)
    assert process["model_attempts"] == len(process["modelCalls"]) == 8
    assert quality["status"] == "unavailable" and quality["bodyProduced"] is False
    assert quality["evidence"]["papersRead"] == 0
    assert "research_draft" not in process["completedStages"]
    assert len(quality["reasonCodes"]) >= (12 if saturated else 9)
    # Website consumer contract: MAX_QUALITY_ISSUES=8 keeps only this prefix.
    website_reason_codes = quality["reasonCodes"][:8]
    assert "no_papers_read" in website_reason_codes
    if transport_failure:
        assert "model_unavailable" in website_reason_codes
    else:
        assert all(call["status"] == "validated" for call in process["modelCalls"])
        assert "evidence_binding_failed" in website_reason_codes
        assert "synthesis_skipped_no_verified_evidence" in website_reason_codes
        assert "model_unavailable" not in quality["reasonCodes"]


def test_model_receipts_keep_only_safe_scalar_metadata():
    workflow = query._ResearchWorkflow(
        "ACL Graph",
        None,
        None,
        start=START,
        end=NOW,
        repositories=(),
        token="",
        deadline=Deadline(),
        progress=None,
    )
    call = {
        "kind": "llm",
        "role": "research",
        "status": "validated",
        "elapsed_seconds": 1,
        "tokens": 123,
        "prompt_tokens": 100,
        "completion_tokens": 23,
        "reasoning_tokens": 5,
        "finish_reason": "stop",
        "http_status": 200,
        "error_code": "rate_limit_exceeded",
        "prompt": "PRIVATE",
        "reasoning_content": "PRIVATE",
        "headers": {"authorization": "PRIVATE"},
    }
    malformed = {
        **call,
        "finish_reason": {"secret": "PRIVATE"},
        "http_status": "PRIVATE",
        "error_code": "Bearer PRIVATE",
        "reasoning_tokens": ["PRIVATE"],
    }
    workflow.model = SimpleNamespace(
        blocked=False,
        attempts=[],
        trace_started=0,
        trace=SimpleNamespace(records=[call, malformed]),
    )
    receipts = workflow.receipts()["researchProcess"]["modelCalls"]
    for key in (
        "prompt_tokens",
        "completion_tokens",
        "reasoning_tokens",
        "finish_reason",
        "http_status",
        "error_code",
    ):
        assert receipts[0][key] == call[key]
    assert (
        not {"finish_reason", "http_status", "error_code", "reasoning_tokens"} & receipts[1].keys()
    )
    assert "PRIVATE" not in json.dumps(receipts)
