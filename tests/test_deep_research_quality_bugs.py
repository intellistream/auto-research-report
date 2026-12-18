"""Offline business regressions; synthetic evidence, no paid requests or private keys."""

import os
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import test_topic_research_synthesis as fixture
from test_topic_research_quality import research_report

from sage_vllm_daily.agents.harness import Budget, HarnessError, LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import evidence_reading as reader
from sage_vllm_daily.topics import query, query_plan
from sage_vllm_daily.topics import research_synthesis as synthesis
from sage_vllm_daily.topics.agent_markdown import build_agent_report_json, render_agent_markdown
from sage_vllm_daily.topics.model_budget import CountedModel
from sage_vllm_daily.topics.pdf import render_pdf
from sage_vllm_daily.topics.quantities import extract_numbers
from sage_vllm_daily.topics.reports import html_report
from sage_vllm_daily.topics.verification import CitationError, Deadline


def draft(text, source="paper-1"):
    return {
        "abstract": "本研究比较机制与实现边界。",
        "abstractSourceIds": [source],
        "researchQuestions": ["方法和实现如何比较？"],
        "sections": [{"title": "机制", "paragraphs": [text], "sourceIds": [source]}],
        "taxonomy": [],
        "gaps": [],
    }


@pytest.mark.parametrize(
    "quantity,value,unit",
    [
        ("19,000", "19000", ""),
        ("3,559", "3559", ""),
        ("1,234.5", "1234.5", ""),
        ("１９，０００", "19000", ""),
        ("19.9 %", "19.9", "%"),
        ("28％", "28", "%"),
        ("82.7%", "82.7", "%"),
        ("69.6%", "69.6", "%"),
        ("2.5 ×", "2.5", "x"),
        ("2.5 倍", "2.5", "x"),
    ],
)
def test_quantities_are_atomic_and_normalized(quantity, value, unit):
    numbers = extract_numbers(quantity)
    assert [(n.value, n.unit) for n in numbers] == [(Decimal(value), unit)]
    assert len(list(synthesis._claims("实现约为 " + quantity + " 行 Python 代码。"))) == 1


@pytest.mark.parametrize(
    "written", ["12.65–13.18 ms", "12.65 - 13.18 毫秒", "１２．６５～１３．１８ ms"]
)
def test_explicit_range_shares_unit_and_keeps_source_offsets(written):
    numbers = extract_numbers(written)
    assert [(n.value, n.unit) for n in numbers] == [
        (Decimal("12.65"), "ms"),
        (Decimal("13.18"), "ms"),
    ]
    assert numbers[1].start > numbers[0].end
    assert written[numbers[1].start : numbers[1].end].strip().endswith(("ms", "毫秒"))


@pytest.mark.parametrize(
    "source,claim",
    [
        (
            "The implementation is about 19,000 lines of Python code.",
            "实现约为 19,000 行 Python 代码。",
        ),
        (
            "The implementation contains 3,559 lines of Python code.",
            "实现包含 3,559 行 Python 代码。",
        ),
        (
            "The implementation contains 1,234.5 lines of Rust code.",
            "实现包含 1,234.5 行 Rust 代码。",
        ),
        ("Goodput increases by 19.9%.", "有效吞吐量提高 19.9%。"),
        ("Goodput increases by 28%.", "goodput 提高 28%。"),
        (
            "First-token attainment rate is 82.7% versus 69.6%.",
            "首 token 达标率为 82.7% 对 69.6%。",
        ),
        ("ITL is 12.65–13.18 ms.", "ITL 为 12.65 - 13.18 毫秒。"),
        ("Latency is 28.0–29.6 seconds.", "延迟为 28.0–29.6 秒。"),
    ],
)
def test_same_source_numeric_binding_passes_but_forged_value_fails(source, claim):
    paper = {"id": "paper-1", "summary": source}
    readings = [fixture.reading(paper)]
    result = synthesis.validate_research_bindings(draft(claim), readings, [paper])
    assert result["sections"][0]["paragraphs"] == [claim]
    first = next(n for n in extract_numbers(claim))
    forged = claim[: first.start] + "999.123" + claim[first.end :]
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(draft(forged), readings, [paper])


def test_scope_metric_and_value_order_stay_strict():
    source = "On H100, goodput increases by 19.9% over Fixed baseline."
    for claim in [
        "On H100, goodput increases by 19.9% over Other baseline.",
        "On H100, throughput increases by 19.9% over Fixed baseline.",
        "On A100, goodput increases by 19.9% over Fixed baseline.",
    ]:
        paper = {"id": "paper-1", "summary": source}
        with pytest.raises(CitationError):
            synthesis.validate_research_bindings(draft(claim), [fixture.reading(paper)], [paper])
    source = "ITL is 12.65–13.18 ms."
    assert not synthesis._supported_claim(
        "ITL is 13.18–12.65 ms", "ITL is 13.18–12.65 ms", {"text": source, "context": source}
    )


@pytest.mark.parametrize(
    "source,claim",
    [
        (
            "The implementation contains 19,000 lines of Python code.",
            "The implementation contains 19,000 lines of Rust code.",
        ),
        (
            "The implementation contains 19,000 lines of Python code.",
            "A different implementation contains 19,000 RPCs.",
        ),
        (
            "The implementation contains 19,000 lines of Python code.",
            "实现包含 19,000 行 Python/Rust 代码。",
        ),
        (
            "The implementation contains 19,000 lines of Python code.",
            "实现包含 19,000 行 C++ 代码。",
        ),
        ("The implementation contains 19,000 lines of C++ code.", "实现包含 19,000 行 C 代码。"),
        (
            "The implementation contains 19,000 lines of Python code.",
            "CUDA 实现包含 19,000 行 Python 代码。",
        ),
        (
            "The CPU implementation contains 19,000 lines of Python code.",
            "GPU 实现包含 19,000 行 Python 代码。",
        ),
        (
            "The implementation contains 19,000 lines of Python code.",
            "实现包含 19,000 行 Python/CuTe DSL 代码。",
        ),
        (
            "Alpha implementation contains 19,000 lines of Python code.",
            "Beta implementation contains 19,000 lines of Python code.",
        ),
        (
            "The implementation contains 19,000 RPCs.",
            "The implementation contains 19,000 function calls.",
        ),
        (
            "The implementation contains 19,000 lines of Python code and 3,559 RPCs.",
            "The implementation contains 19,000 RPCs and 3,559 lines of Python code.",
        ),
    ],
)
def test_structural_counts_cannot_swap_counter_language_or_implementation(source, claim):
    paper = {"id": "paper-1", "summary": source}
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(draft(claim), [fixture.reading(paper)], [paper])
    _, warnings = synthesis._research_bindings(draft(claim), [fixture.reading(paper)], [paper])
    assert warnings and all(w["matchedSourceId"] is None for w in warnings)


@pytest.mark.parametrize(
    "source,claim",
    [
        (
            "The implementation contains 19,000 lines of Python code.",
            "The implementation contains 19,000 lines of Python code.",
        ),
        (
            "The implementation contains 19,000 lines of Python code.",
            "The implementation has 19,000 LOC of Python code.",
        ),
        (
            "The implementation contains about 19,000 lines of Python/CuTe DSL code.",
            "实现约为 19,000 行 Python/CuTe DSL 代码。",
        ),
        ("The implementation contains 19,000 lines of C++ code.", "实现包含 19,000 行 C++ 代码。"),
        ("The implementation contains 19,000 lines of Go code.", "实现包含 19,000 行 Go 代码。"),
        (
            "The CUDA implementation contains 19,000 lines of Python code.",
            "CUDA 实现包含 19,000 行 Python 代码。",
        ),
        (
            "The GPU implementation contains 19,000 lines of Python code.",
            "GPU 实现包含 19,000 行 Python 代码。",
        ),
        (
            "The implementation contains 19,000 RPC calls.",
            "The implementation contains 19,000 RPCs.",
        ),
        (
            "The implementation contains 19,000 function calls.",
            "The implementation contains 19,000 function calls.",
        ),
    ],
)
def test_faithful_structural_counts_keep_object_and_explicit_entities(source, claim):
    paper = {"id": "paper-1", "summary": source}
    assert synthesis.validate_research_bindings(draft(claim), [fixture.reading(paper)], [paper])


@pytest.mark.parametrize(
    "source,claim",
    [
        (
            "The implementation contains 19,000 lines of Python code and 3,559 lines of Rust code.",
            "The implementation contains 19,000 lines of Rust code and 3,559 lines of Python code.",
        ),
        (
            "The Alpha implementation contains 19,000 lines of Python code and the Beta implementation contains 3,559 lines of Python code.",
            "The Beta implementation contains 19,000 lines of Python code and the Alpha implementation contains 3,559 lines of Python code.",
        ),
        (
            "The implementation contains 19,000 lines of Python/Rust code.",
            "实现包含 19,000 行 Python 代码。",
        ),
        (
            "The implementation contains 19,000 lines of Python/CuTe DSL code.",
            "实现包含 19,000 行 Python 代码。",
        ),
        (
            "Alpha/Beta implementation contains 19,000 lines of Python code.",
            "Alpha 实现包含 19,000 行 Python 代码。",
        ),
        (
            "The implementation contains 19,000 lines of Python code and 3,559 lines of Rust code.",
            "实现包含 19,000 行 Rust 代码和 3,559 行 Python 代码。",
        ),
        (
            "The GPU implementation contains 19,000 lines of Python code and the CPU implementation contains 3,559 lines of Python code.",
            "The CPU implementation contains 19,000 lines of Python code and the GPU implementation contains 3,559 lines of Python code.",
        ),
    ],
)
def test_each_structural_quantity_keeps_its_own_entities_and_combined_scope(source, claim):
    paper = {"id": "paper-1", "summary": source}
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(draft(claim), [fixture.reading(paper)], [paper])
    _, warnings = synthesis._research_bindings(draft(claim), [fixture.reading(paper)], [paper])
    assert warnings and all(w["matchedSourceId"] is None for w in warnings)


@pytest.mark.parametrize(
    "source,claim",
    [
        (
            "The implementation contains 19,000 lines of Python code and 3,559 lines of Rust code.",
            "The implementation contains 19,000 lines of Python code and 3,559 lines of Rust code.",
        ),
        (
            "The Alpha implementation contains 19,000 lines of Python code and the Beta implementation contains 3,559 lines of Python code.",
            "The Alpha implementation contains 19,000 lines of Python code and the Beta implementation contains 3,559 lines of Python code.",
        ),
        (
            "The implementation contains 19,000 lines of Python code and 3,559 lines of Rust code.",
            "实现包含 19,000 行 Python 代码和 3,559 行 Rust 代码。",
        ),
        (
            "The Alpha implementation contains 19,000 lines of Python code and the Beta implementation contains 3,559 lines of Rust code.",
            "Alpha 实现包含 19,000 行 Python 代码和 Beta 实现包含 3,559 行 Rust 代码。",
        ),
        (
            "The implementation contains 19,000 lines of Python code and 3,559 lines of Rust code.",
            "The implementation has 19,000 LOC of Python code and 3,559 LOC of Rust code.",
        ),
        (
            "The implementation contains 19,000 lines of Python/Rust code.",
            "实现包含 19,000 行 Python/Rust 代码。",
        ),
        (
            "Alpha/Beta implementation contains 19,000 lines of Python code.",
            "Alpha/Beta implementation contains 19,000 lines of Python code.",
        ),
    ],
)
def test_faithful_local_and_combined_quantity_bindings_pass(source, claim):
    paper = {"id": "paper-1", "summary": source}
    assert synthesis.validate_research_bindings(draft(claim), [fixture.reading(paper)], [paper])


@pytest.mark.parametrize(
    "relation",
    [
        "to replace",
        "adapted from",
        "based on",
        "ported from",
        "compared to",
        "compared with",
        "for",
        "in",
        "beside",
    ],
)
@pytest.mark.parametrize("lowercase", [False, True])
def test_two_named_subjects_cannot_exchange_roles_in_one_quantity_window(relation, lowercase):
    source = f"The Alpha implementation contains 19,000 lines of Python code {relation} Beta."
    claim = f"The Beta implementation contains 19,000 lines of Python code {relation} Alpha."
    if lowercase:
        source, claim = source.lower(), claim.lower()
    paper = {"id": "paper-1", "summary": source}
    assert synthesis._ambiguous_structural_subjects(synthesis._structural_counts(source))
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(draft(claim), [fixture.reading(paper)], [paper])
    _, warnings = synthesis._research_bindings(draft(claim), [fixture.reading(paper)], [paper])
    assert warnings and all(w["matchedSourceId"] is None for w in warnings)


@pytest.mark.parametrize(
    "relation",
    ["to replace", "adapted from", "based on", "ported from", "compared to", "for", "in"],
)
@pytest.mark.parametrize("spacing_case", [False, True])
def test_two_subject_quantity_preserves_literal_quote_with_space_and_case_normalization(
    relation, spacing_case
):
    source = f"The Alpha implementation contains 19,000 lines of Python code {relation} Beta."
    claim = "  \t".join(source.lower().split()) if spacing_case else source
    paper = {"id": "paper-1", "summary": source}
    assert synthesis.validate_research_bindings(draft(claim), [fixture.reading(paper)], [paper])


@pytest.mark.parametrize(
    "qualifier",
    [
        "Python",
        "Rust",
        "C++",
        "C",
        "Go",
        "Java",
        "CuTe DSL",
        "CUDA",
        "ROCm",
        "CANN",
        "GPU",
        "NPU",
        "CPU",
        "Hopper",
        "H100",
        "H20",
        "A100",
    ],
)
def test_known_language_dsl_hardware_qualifiers_do_not_add_named_subjects(qualifier):
    source = f"The SiblingAttention implementation contains 19,000 lines of {qualifier} code."
    claim = f"SiblingAttention 实现包含 19,000 行 {qualifier} 代码。"
    counts = synthesis._structural_counts(source)
    assert counts[0][-1] == frozenset({"siblingattention"})
    assert not synthesis._ambiguous_structural_subjects(counts)
    paper = {"id": "paper-1", "summary": source}
    assert synthesis.validate_research_bindings(draft(claim), [fixture.reading(paper)], [paper])


@pytest.mark.parametrize("subject", ["SiblingAttention", "vLLM", "Alpha"])
def test_single_system_subject_with_combined_language_qualifiers_can_be_paraphrased(subject):
    source = f"The {subject} implementation contains about 19,000 lines of Python/CuTe DSL code."
    claim = f"{subject} 实现约为 19,000 行 Python/CuTe DSL 代码。"
    counts = synthesis._structural_counts(source)
    assert counts[0][-2] == frozenset({"python", "cute", "dsl"})
    assert counts[0][-1] == frozenset({subject.casefold()})
    paper = {"id": "paper-1", "summary": source}
    assert synthesis.validate_research_bindings(draft(claim), [fixture.reading(paper)], [paper])


@pytest.mark.parametrize(
    "claim",
    [
        "Alpha/Beta 实现包含 19,000 行 Python 代码。",
        "Alpha/Beta implementation has 19,000 LOC of Python code.",
        "Alpha/Beta implementation contains １９，０００ lines of Python code.",
    ],
)
def test_joint_two_subject_quantity_requires_literal_source_not_translation_or_alias(claim):
    # The former joint-subject translation positive is deliberately pending
    # under the owner's new >=2 named-subject invariant, not silently exempted.
    source = "Alpha/Beta implementation contains 19,000 lines of Python code."
    paper = {"id": "paper-1", "summary": source}
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(draft(claim), [fixture.reading(paper)], [paper])


def test_two_system_names_are_not_misclassified_as_language_or_hardware_qualifiers():
    source = (
        "SiblingAttention implementation contains 19,000 lines of Python/CuTe DSL code for vLLM."
    )
    counts = synthesis._structural_counts(source)
    assert counts[0][-1] == frozenset({"siblingattention", "vllm"})
    assert synthesis._ambiguous_structural_subjects(counts)


@pytest.mark.parametrize(
    "claim",
    [
        "The implementation contains 19,000/3,559 lines of Python/Rust code.",
        "The implementation contains 19,000 lines of Python code or 3,559 lines of Rust code.",
        "The implementation contains 19,000 lines of Python and Rust code and 3,559 lines of Go code.",
        "The batch size is 4 and the implementation contains 19,000/3,559 lines of Python/Rust code.",
    ],
)
def test_ambiguous_multiple_structural_quantities_are_not_automatically_bound(claim):
    paper = {"id": "paper-1", "summary": claim}
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(draft(claim), [fixture.reading(paper)], [paper])


def table_draft(title):
    body = draft("机制复用缓存状态。")
    body["comparisonTables"] = comparison_report()["comparisonTables"]
    body["comparisonTables"][0]["title"] = title
    body["comparisonTables"][0]["rows"][0]["sourceIds"] = ["paper-1"]
    return body


@pytest.mark.parametrize(
    "title",
    [
        "吞吐提升 999%，已在 A100 实测",
        "已在 A100 实测",
        "Throughput improves 999% over Other baseline.",
    ],
)
def test_unbound_table_title_has_precise_diagnostic_and_stops_all_exports(title, tmp_path):
    paper = {"id": "paper-1", "summary": "The mechanism reuses cache state."}
    body = table_draft(title)
    readings = [fixture.reading(paper)]
    _, warnings = synthesis._research_bindings(body, readings, [paper])
    assert warnings and {w["path"] for w in warnings} == {"comparisonTables.0.title"}
    outputs = {
        "html": html_report,
        "md": lambda report: render_agent_markdown(
            report, job_id="offline", source_commit="frozen"
        ),
        "pdf": lambda report: render_pdf(report, tmp_path / "unsafe.pdf"),
    }
    for kind, render in outputs.items():
        with pytest.raises(CitationError):
            checked = synthesis.validate_research_bindings(body, readings, [paper])
            render({**comparison_report(), **checked})
        assert not (tmp_path / f"unsafe.{kind}").exists()


@pytest.mark.parametrize("title", ["方法与工程边界", "On A100, throughput increases by 19.9%."])
def test_structure_only_or_same_source_factual_table_titles_pass(title):
    paper = {"id": "paper-1", "summary": "On A100, throughput increases by 19.9%."}
    assert synthesis.validate_research_bindings(
        table_draft(title), [fixture.reading(paper)], [paper]
    )


def test_table_title_cannot_borrow_an_unreferenced_source():
    paper = {"id": "paper-1", "summary": "The mechanism reuses cache state."}
    unrelated = {"id": "other", "summary": "On A100, throughput increases by 19.9%."}
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(
            table_draft(unrelated["summary"]),
            [fixture.reading(paper), fixture.reading(unrelated)],
            [paper, unrelated],
        )


def test_withdrawal_keeps_complete_prose_and_relocates_current_diagnostics():
    text = "另一结果段说明，goodput 提高 999%；futility test 保留能够达标的请求。"
    body = draft(text)
    body["sections"][0]["paragraphs"] += [
        "上述数字只适用于给定负载。",
        "因此，而不是全面优于基线。",
        "二者均有效。",
    ]
    warning = {
        "path": "sections.0.paragraphs.0",
        "context": text,
        "claim": "goodput 提高 999%",
        "sourceIds": ["paper-1"],
        "reasonCode": "numeric_binding_unverified",
    }
    result = synthesis._cohere_and_relocate(synthesis._retain_draft(body, [warning]))
    prose = "\n".join(result["sections"][0]["paragraphs"])
    assert "futility test 保留能够达标的请求" in prose
    for bad in ("另一结果段说明", "因此，而不是", "上述数字", "二者", "999%"):
        assert bad not in prose
    assert all(p != "待人工复核。" for p in result["sections"][0]["paragraphs"])
    assert all(w["relocationStatus"] != "unlocated" for w in result["needsReview"])
    assert any(w["claim"] == "goodput 提高 999%" for w in result["withdrawnClaims"])


def test_semantic_paraphrase_is_field_bound_not_falsely_resolved():
    previous = {
        "abstract": "旧的因果解释。",
        "needsReview": [
            {
                "path": "abstract",
                "claim": "旧的因果解释。",
                "sourceIds": ["p"],
                "reasonCode": "semantic_binding_unverified",
            }
        ],
    }
    revised = synthesis._retain_unresolved_semantic_warnings(
        {"abstract": "改写的因果解释。"}, previous
    )
    revised = synthesis._cohere_and_relocate(revised)
    assert revised["needsReview"][0]["relocationStatus"] == "field"
    assert revised["needsReview"][0]["claim"] == "旧的因果解释。"


def test_semantic_warning_relocates_when_a_paragraph_moves():
    original = draft("这一因果关系仍需复核。")
    warning = {
        "path": "sections.0.paragraphs.0",
        "claim": "这一因果关系仍需复核。",
        "sourceIds": ["paper-1"],
        "reasonCode": "semantic_binding_unverified",
    }
    original["needsReview"] = [warning]
    revised = draft("新增背景说明。")
    revised["sections"][0]["paragraphs"].append(warning["claim"])
    body = synthesis._retain_unresolved_semantic_warnings(revised, original)
    body = synthesis._cohere_and_relocate(body)
    assert body["needsReview"][0]["path"] == "sections.0.paragraphs.1"
    assert body["needsReview"][0]["relocationStatus"] == "matched"


def test_relocation_does_not_borrow_an_identical_claim_from_another_source():
    previous = draft("旧主张仍需复核。")
    warning = {
        "path": "sections.0.paragraphs.0",
        "claim": "旧主张仍需复核。",
        "sourceIds": ["paper-1"],
        "reasonCode": "semantic_binding_unverified",
    }
    previous["needsReview"] = [warning]
    revised = draft("本段已改写，仍需审阅。")
    revised["sections"].append(
        {"title": "另一来源", "paragraphs": [warning["claim"]], "sourceIds": ["other"]}
    )
    result = synthesis._retain_unresolved_semantic_warnings(revised, previous)
    assert result["needsReview"][0]["path"] == warning["path"]
    assert result["needsReview"][0]["relocationStatus"] == "field"


def test_background_search_uses_relevance_not_recency(monkeypatch):
    from test_topic_query_plan import atom

    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0)
    calls = []

    def respond(request):
        calls.append(request.url.params["sortBy"])
        return atom([])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        query._arxiv_page(
            client, "LLM cache scheduling", 0, Deadline(), None, None, background=True
        )
        query._arxiv_page(client, "LLM cache scheduling", 0, Deadline(), None, None)
    assert calls == ["relevance", "submittedDate"]


def sources():
    papers = [
        {
            "id": f"p{i}",
            "title": "LLM cache scheduling",
            "summary": "The scheduler reuses cache state.",
            "relevanceScore": 9,
            "track": "recent",
        }
        for i in range(12)
    ]
    prs = [
        {
            "id": f"pr{i}",
            "title": "LLM cache scheduling",
            "summary": "The implementation reuses cache state.",
            "repository": "vllm-project/vllm",
        }
        for i in range(6)
    ]
    return papers, prs


@pytest.mark.parametrize(
    "failure", ["schema", "unknown", "valueerror", "timeout", "unavailable", "not_sent"]
)
def test_pr_reserved_pool_survives_two_failures_and_paper_pressure(monkeypatch, failure):
    papers, prs = sources()
    stage = Budget("topic-evidence-reading", max_tokens=180000, max_seconds=120)
    deadline = Deadline(600)
    monkeypatch.setattr(deadline, "budget", lambda *args: stage)
    monkeypatch.setattr(reader, "READING_STAGE_TOKENS", 180000)
    sent = []

    class ModelRequestRejected(httpx.LocalProtocolError):
        delivery_state = {"stage": "not_sent", "usage": "none", "retry_safe": False}

    def respond(request):
        _, payload = fixture.unpack(request)
        ids = [s["sourceId"] for s in payload["sources"]]
        sent.extend(ids)
        if any(i in {"pr0", "pr1"} for i in ids):
            if failure == "unknown":
                raise httpx.RemoteProtocolError("synthetic unknown response", request=request)
            if failure == "timeout":
                raise httpx.ReadTimeout("synthetic timeout", request=request)
            if failure == "valueerror":
                raise ValueError("synthetic ambiguous send failure")
            if failure == "unavailable":
                return httpx.Response(503)
            if failure == "not_sent":
                raise ModelRequestRejected("synthetic local admission rejection", request=request)
            return fixture.response({"readings": []})
        data = fixture.response(
            {"readings": [fixture.reading(s) for s in payload["sources"]]}
        ).json()
        data["usage"] = {"prompt_tokens": 9000, "completion_tokens": 1000, "total_tokens": 10000}
        return httpx.Response(200, json=data)

    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(respond),
    ) as raw:
        model = CountedModel(raw, deadline, max_attempts=20)
        rows = reader.read_evidence(
            papers,
            prs,
            {"originalQuery": "compare cache methods and implementations"},
            model,
            deadline,
            pr_decisions=[{"sourceId": p["id"], "relevance": "direct"} for p in prs],
        )
        assert raw.trace.records[0].get("usage_unknown") is (
            True if failure in {"unknown", "timeout", "valueerror"} else None
        )
        if failure in {"unknown", "timeout", "valueerror", "unavailable"}:
            assert stage.tokens == 90000
        if failure == "not_sent":
            assert stage.tokens == 60000
            assert all(
                row["tokens"] == 0 and row["status"] == "request_rejected"
                for row in raw.trace.records[:2]
            )
            assert all(
                row["delivery_state"] == ModelRequestRejected.delivery_state
                and row["error_context"]["send_started"] is False
                for row in raw.trace.records[:2]
            )
    by_id = {r["sourceId"]: r for r in rows}
    assert all(by_id[f"pr{i}"]["readStatus"] == "read" for i in range(2, 6))
    assert all(sent.count(f"pr{i}") == 1 for i in range(6))
    assert any(by_id[p["id"]]["readStatus"] == "read" for p in papers[:6])
    assert stage.tokens <= stage.max_tokens
    assert reader.validate_excerpt_bindings(rows, papers, prs) == rows


@pytest.mark.parametrize(
    "state,records,unknown",
    [
        ({"stage": "not_sent", "usage": "none"}, [{"usage_unknown": True}], False),
        ({"stage": "sent_or_unknown"}, [], True),
        (
            {"stage": "server_rejected", "usage": "unknown"},
            [{"tokens": 0, "usage_estimated": False}],
            True,
        ),
        (None, [{"tokens": 1000, "usage_estimated": False, "status": "validation_error"}], False),
        (None, [{"tokens": 1000, "usage_estimated": True}], True),
        (None, [], False),
    ],
)
def test_local_reservation_uses_authoritative_state_not_zero_or_estimated_counters(
    state, records, unknown
):
    assert (
        reader._unknown_reading_usage(HarnessError("offline", delivery_state=state), records)
        is unknown
    )


def test_relevant_background_survives_candidate_and_reading_caps(monkeypatch):
    plan = query_plan.build_query_plan(
        "compare LLM cache scheduling methods and implementation"
    ).model_dump()
    plan["concepts"] = [{"id": "c1", "label": "Cache scheduling", "terms": ["cache scheduling"]}]
    for field in ("recentPaperQueries", "backgroundPaperQueries", "engineeringQueries"):
        for spec in plan[field]:
            spec["conceptIds"] = ["c1"]
    papers, _ = sources()
    papers = [{**p, "publishedAt": "2026-12-17T00:00:00Z", "categories": ["cs.DC"]} for p in papers]
    papers.append(
        {
            "id": "classic",
            "title": "Foundations of LLM cache scheduling",
            "summary": "A baseline scheduler reuses cache state.",
            "publishedAt": "2020-01-01T00:00:00Z",
            "track": "background",
            "relevanceScore": 1,
            "categories": ["cs.DC"],
        }
    )
    papers.append(
        {
            "id": "unrelated",
            "title": "Robot movements",
            "summary": "Robot training.",
            "publishedAt": "2020-01-01T00:00:00Z",
            "track": "background",
            "relevanceScore": 100,
        }
    )
    papers.extend(
        {
            "id": f"new-background-{i}",
            "title": "LLM cache scheduling simulation",
            "summary": "A simulated scheduler reuses cache state.",
            "track": "background",
            "categories": ["cs.DC"],
            "publishedAt": "2026-01-01T00:00:00Z",
            "relevanceScore": 10,
        }
        for i in range(8)
    )
    monkeypatch.setattr(query, "PAPER_LIMIT", 6)
    ranked = query._rank_papers(papers, query_plan.QueryPlanV1.model_validate(plan))
    assert "classic" in {p["id"] for p in ranked} and "unrelated" not in {p["id"] for p in ranked}
    selected = reader._select_sources(papers, [], plan, [], paper_limit=6)
    assert "classic" in {p["id"] for p in selected}
    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(
            lambda req: fixture.response(
                {"readings": [fixture.reading(s) for s in fixture.unpack(req)[1]["sources"]]}
            )
        ),
    ) as model:
        rows = reader.read_evidence(papers, [], plan, model, Deadline())
    assert next(r for r in rows if r["sourceId"] == "classic")["readStatus"] == "read"


def test_reading_pools_cannot_admit_calls_above_total_cap(monkeypatch):
    papers, prs = sources()
    stage = Budget("topic-evidence-reading", max_tokens=1000)
    deadline = Deadline(600)
    monkeypatch.setattr(deadline, "budget", lambda *args: stage)
    monkeypatch.setattr(reader, "READING_STAGE_TOKENS", 1000)
    sent = []
    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda request: sent.append(request)),
    ) as model:
        rows = reader.read_evidence(papers, prs, {}, model, deadline)
    assert not sent and stage.tokens == 0
    assert all(row["readStatus"] == "failed" for row in rows)


def test_new_draft_rechecks_numeric_warning_instead_of_carrying_old_unlocated_claim():
    paper = {"id": "paper-1", "summary": "Goodput increases by 19.9%."}
    current = draft("goodput 提高 19.9%。")
    previous = deepcopy(current)
    previous["needsReview"] = [
        {
            "path": "sections.0.paragraphs.0",
            "claim": "goodput 提高 999%",
            "sourceIds": ["paper-1"],
            "reasonCode": "numeric_binding_unverified",
            "relocationStatus": "unlocated",
        }
    ]
    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda request: fixture.response(current)),
    ) as model:
        body = synthesis.synthesize_research(
            {"questions": [{"id": "q1", "text": current["researchQuestions"][0]}]},
            [fixture.reading(paper)],
            [paper],
            [],
            {},
            model,
            Deadline(),
            previous=previous,
        )
    assert "19.9%" in body["sections"][0]["paragraphs"][0]
    assert not body.get("needsReview") and not body.get("withdrawnClaims")


def comparison_report():
    report = research_report()
    report["papers"][0]["publishedAt"] = "2026-12-17T00:00:00Z"
    source_id = report["papers"][0]["id"]
    report["comparisonTables"] = [
        {
            "title": "方法与工程边界",
            "rows": [
                {
                    "method": "缓存方法",
                    "mechanism": "复用缓存状态。",
                    "implementation": "未证实；暂无公开证据。",
                    "platform": "硬件适用条件未证实。",
                    "evidenceLevel": "abstract_only",
                    "sourceIds": [source_id],
                }
            ],
        }
    ]
    return report


def test_comparison_schema_binding_and_json_html_markdown_are_backward_compatible():
    old = draft("机制复用缓存状态。")
    assert synthesis.ResearchBody.model_validate(old).comparisonTables == []
    paper = {"id": "paper-1", "summary": "The mechanism reuses cache state."}
    new = deepcopy(old)
    new["comparisonTables"] = comparison_report()["comparisonTables"]
    row = new["comparisonTables"][0]["rows"][0]
    row["sourceIds"] = ["paper-1"]
    assert synthesis.validate_research_bindings(new, [fixture.reading(paper)], [paper])
    row["evidenceLevel"] = "full_text_sections"
    with pytest.raises(CitationError, match="evidence level"):
        synthesis.validate_research_bindings(new, [fixture.reading(paper)], [paper])
    row["evidenceLevel"] = "abstract_only"
    row["mechanism"] = "延迟降低 999%。"
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(new, [fixture.reading(paper)], [paper])
    report = comparison_report()
    snapshot = deepcopy(report)
    projected = build_agent_report_json(report, job_id="offline", source_commit="frozen")
    assert projected["comparisonTables"] == report["comparisonTables"]
    html = html_report(report)
    md = render_agent_markdown(report, job_id="offline", source_commit="frozen")
    assert "<table" in html and "工程实现状态" in html and "硬件适用条件未证实" in html
    assert "| 方法/路线 | 核心机制 |" in md and "| --- |" in md
    assert report == snapshot
    report.pop("comparisonTables")
    assert '<table class="comparison"' not in html_report(report)


def test_missing_model_table_uses_existing_findings_with_honest_unknowns():
    body = draft("机制复用缓存状态。")
    bound = {"paper-1": {"readDepth": "abstract_only"}}
    result = synthesis._ensure_comparison_tables(
        body, {"requestedOutputs": ["mechanism_comparison"]}, bound
    )
    row = result["comparisonTables"][0]["rows"][0]
    assert row["mechanism"] == body["sections"][0]["paragraphs"][0]
    assert "未证实" in row["implementation"] and row["evidenceLevel"] == "abstract_only"


def test_chinese_pdf_comparison_table_wraps_and_repeats_without_layout_error(tmp_path):
    font = os.environ.get("TOPIC_PDF_FONT")
    if not font or not Path(font).is_file():
        pytest.skip("Set TOPIC_PDF_FONT to an available CJK TrueType font")
    from pypdf import PdfReader

    report = comparison_report()
    row = report["comparisonTables"][0]["rows"][0]
    row["mechanism"] = "中文机制与证据边界。" * 170
    report["comparisonTables"][0]["rows"] = [deepcopy(row) for _ in range(12)]
    output = render_pdf(report, tmp_path / "comparison.pdf")
    pdf = PdfReader(output)
    assert len(pdf.pages) > 1
    text = "\n".join(page.extract_text() for page in pdf.pages)
    assert "工程实现状态" in text and "中文机制与证据边界" in text
